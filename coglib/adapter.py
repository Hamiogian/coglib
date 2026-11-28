"""Project installers and session hooks for coglib harnesses."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib

from .contract import ADAPTER_TEXTS, SERVER_VERSION

_BIN = Path(__file__).resolve().with_name("bin")
_ADAPTERS = _BIN.parents[1] / "adapters"
_BIND_TOOL = "mcp__coglib__bind_library"
_BOUND_LINE = re.compile(r"Bound to library (\S+) \(.*?\)\.(?:\r?\n|$)", re.DOTALL)
_PENDING_PREFIX = "Waiting for takeover approval:"
_AGY_TTL = 30 * 60
_HOOK_COMMANDS = {
    "claude-code": ("post-tool-use", "session-start", "pre-compact"),
    "codex": ("post-tool-use", "session-start"),
    "agy": ("post-tool-use", "pre-invocation"),
}
_PROJECT_FILES = {
    "claude-code": (".claude/settings.json", "CLAUDE.md"),
    "codex": (".codex/hooks.json", "AGENTS.md"),
    "agy": (".agent/hooks.json", "GEMINI.md"),
}
# Where each harness's plugin lives in a project. Claude Code loads a plugin from the project's skills folder; agy
# loads workspace plugins from .agent/plugins. Codex has no project-level plugin: its project hooks are the adapter.
_PLUGIN_DIRS = {"claude-code": ".claude/skills/coglib", "agy": ".agent/plugins/coglib"}
_AGY_GROUP = "coglib-adapter"
_RULES_BEGIN = "<!-- coglib:begin -->"
_RULES_END = "<!-- coglib:end -->"
_RULES_BLOCK = re.compile(rf"^{_RULES_BEGIN}\r?$.*?^{_RULES_END}(?=\r?$)", re.MULTILINE | re.DOTALL)


def parse_bind_result(result) -> str | None:
    """Return the library ID from a successful bind result."""
    if isinstance(result, dict):
        if result.get("isError"):
            return None
        if "status" in result:
            library_id = result.get("library_id")
            if result["status"] == "bound" and isinstance(library_id, str) and library_id.strip():
                return library_id
            return None
        structured = result.get("structuredContent")
        if isinstance(structured, dict) and "status" in structured:
            return parse_bind_result(structured)
        return parse_bind_result(result.get("content"))
    if isinstance(result, list):
        for block in result:
            if isinstance(block, dict) and block.get("type") == "text":
                line = block.get("text")
                if isinstance(line, str) and line.lstrip().startswith(("Bound to library ", _PENDING_PREFIX)):
                    return parse_bind_result(line)
    if isinstance(result, str) and (match := _BOUND_LINE.match(result.lstrip())):
        return match[1]
    return None


def _admin(workspace: Path, *args: str) -> dict:
    result = subprocess.run(
        [sys.executable, str(_BIN / "coglib-admin"), "--workspace", str(workspace), "--json", *args],
        stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", check=True, timeout=10,
    )
    return json.loads(result.stdout)


def get_brief(workspace: Path, library_id: str) -> dict:
    result = _admin(workspace, "brief", library_id)
    if not isinstance(result["brief"], str) or not isinstance(result["system_section"], str):
        raise ValueError("Invalid attention brief")
    return result


def list_libraries(workspace: Path) -> list[dict]:
    return _admin(workspace, "list")["libraries"]


def _session_path(workspace: Path, harness: str, key: str) -> Path:
    if not isinstance(key, str) or not key.strip():
        raise ValueError("Missing session key")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", key):
        key = "~" + hashlib.sha256(key.encode()).hexdigest()
    return workspace / ".coglib" / "adapters" / harness / "sessions" / f"{key}.json"


def _read_json(path: Path, default=None) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(record, output)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def record_binding(workspace: Path, harness: str, key: str, library_id: str) -> None:
    _write_record(_session_path(workspace, harness, key), {"library_id": library_id, "recorded_at": time.time()})


def lookup_binding(workspace: Path, harness: str, key: str) -> dict | None:
    return _read_json(_session_path(workspace, harness, key))


def _context(event: str, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def _session_hook(harness: str, command: str, workspace: Path, payload: dict) -> dict | str | None:
    if command == "post-tool-use":
        if payload.get("tool_name") != _BIND_TOOL or not (library_id := parse_bind_result(payload.get("tool_response"))):
            return None
        record_binding(workspace, harness, payload["session_id"], library_id)
        return _context("PostToolUse", get_brief(workspace, library_id)["system_section"])
    if command == "session-start" and payload.get("source") not in ("compact", "resume"):
        return None
    binding = lookup_binding(workspace, harness, payload["session_id"])
    if binding is None:
        return None
    library_id = binding["library_id"]
    brief = get_brief(workspace, library_id)
    if command == "pre-compact":
        identity = {"library_name": brief["library_name"] or library_id, "library_id": library_id}
        return ADAPTER_TEXTS["precompact"].format(**identity)
    return _context("SessionStart", brief["system_section"])


def _agy_pre_invocation(workspace: Path, path: Path) -> dict | None:
    record = _read_json(path)
    if record is None:
        return None
    if time.time() - record["recorded_at"] > _AGY_TTL:
        path.unlink()
        return None
    if record["injected"]:
        return None
    args = record["args"]
    library_id, name = args.get("library_id"), args.get("name")
    if not (library_id or name):
        return None
    libraries = list_libraries(workspace)
    if library_id:
        library = next((row for row in libraries if row["library_id"] == library_id), None)
    else:
        library = max(
            (row for row in libraries if row["library_name"] == name),
            key=lambda row: (row["created_at"], row["library_id"]), default=None,
        )
    if library is None or (library["binding_status"], library["session_liveness"]) != ("bound", "online"):
        return None
    section = get_brief(workspace, library["library_id"])["system_section"]
    _write_record(path, record | {"injected": True})
    return {"injectSteps": [{"systemMessage": {"systemMessage": section}}]}


def _agy_bind_args(tool: dict) -> dict | None:
    """Find bind_library arguments in a direct call or in a lazily loaded call_mcp_tool wrapper."""
    args = tool.get("args")
    if isinstance(args, str):
        args = json.loads(args)
    if not isinstance(args, dict):
        return None
    if "bind_library" in tool.get("name", ""):
        return args
    if not any(isinstance(value, str) and value.endswith("bind_library") for value in args.values()):
        return None
    for value in args.values():
        if isinstance(value, str) and value.lstrip().startswith("{"):
            value = json.loads(value)
        if isinstance(value, dict):
            return value
    return {}


def _agy_hook(command: str, workspace: Path, payload: dict) -> dict | None:
    path = _session_path(workspace, "agy", payload["conversationId"])
    if command == "post-tool-use":
        bind_args = None if payload.get("error") else _agy_bind_args(payload["toolCall"])
        if bind_args is None:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.parent.exists():
        return None
    # Serialize updates and the one-time injection across hook processes.
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if command == "post-tool-use":
            _write_record(path, {"args": bind_args, "recorded_at": time.time(), "injected": False})
            return None
        return _agy_pre_invocation(workspace, path)
    finally:
        os.close(directory)


def _merge_matcher(hooks: dict, event: str, matcher: str, handler: dict) -> None:
    groups = hooks.setdefault(event, [])
    matches = [group["hooks"] for group in groups if group.get("matcher") == matcher]
    if any(handler in handlers for handlers in matches):
        return
    if matches:
        matches[0].append(handler)
    else:
        groups.append({"matcher": matcher, "hooks": [handler]})


def _install_codex_hooks(path: Path, workspace: Path) -> None:
    config = _read_json(path, {})
    original = json.dumps(config, ensure_ascii=False, indent=2)
    hook = shlex.quote(str(_ADAPTERS / "codex" / "coglib-hook"))
    quoted_workspace = shlex.quote(str(workspace))

    def handler(command: str) -> dict:
        return {"type": "command", "command": f"{hook} {command} --workspace {quoted_workspace}"}

    hooks = config.setdefault("hooks", {})
    _merge_matcher(hooks, "PostToolUse", _BIND_TOOL, handler("post-tool-use"))
    _merge_matcher(hooks, "SessionStart", "resume|compact", handler("session-start"))
    updated = json.dumps(config, ensure_ascii=False, indent=2)
    if updated != original:
        path.write_text(updated + "\n", encoding="utf-8")


def _install_rules(path: Path) -> None:
    original = path.read_bytes().decode("utf-8") if path.exists() else ""
    block = f"{_RULES_BEGIN}\n{ADAPTER_TEXTS['rules_anchor']}\n{_RULES_END}"
    updated, count = _RULES_BLOCK.subn(lambda match: block, original, count=1)
    if not count:
        separator = "" if not original or original.endswith("\n\n") else "\n" if original.endswith("\n") else "\n\n"
        updated = original + separator + block + "\n"
    if updated != original:
        path.write_bytes(updated.encode("utf-8"))


def _remove_rules(path: Path) -> None:
    """Drop the coglib block from a rules file whose role a plugin has taken over, with the blank line before it."""
    if not path.exists():
        return
    original = path.read_bytes().decode("utf-8")
    updated = re.sub(rf"(?:\r?\n)?{_RULES_BLOCK.pattern}\r?\n?", "", original, count=1, flags=re.MULTILINE | re.DOTALL)
    if updated != original:
        path.write_bytes(updated.encode("utf-8"))


def _is_coglib_handler(handler, harness: str) -> bool:
    command = handler.get("command") if isinstance(handler, dict) else None
    try:
        return isinstance(command, str) and shlex.split(command)[:1] == [str(_ADAPTERS / harness / "coglib-hook")]
    except ValueError:
        return False


def _remove_claude_hooks(path: Path) -> None:
    """Remove the v2.0 coglib command hooks from Claude Code settings; the plugin replaces them."""
    config = _read_json(path)
    if not config or not isinstance(config.get("hooks"), dict):
        return
    hooks = config["hooks"]
    for event in list(hooks):
        groups = []
        for group in hooks[event]:
            handlers = [entry for entry in group.get("hooks", []) if not _is_coglib_handler(entry, "claude-code")]
            if handlers:
                groups.append(group | {"hooks": handlers})
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if not hooks:
        del config["hooks"]
    if config != _read_json(path):
        path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@contextmanager
def _replace_tree(source: Path, target: Path, skip):
    """Install a fresh copy of a plugin folder, swapping it in whole so a running host never sees half of it."""
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".coglib-", dir=target.parent))
    try:
        for item in sorted(source.rglob("*")):
            relative = item.relative_to(source)
            if skip(relative):
                continue
            destination = staging / relative
            if item.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(item.read_bytes())
        yield staging
        if target.exists():
            retired = Path(tempfile.mkdtemp(prefix=".coglib-old-", dir=target.parent))
            target.replace(retired / target.name)
            staging.replace(target)
            _remove_tree(retired)
        else:
            staging.replace(target)
    finally:
        if staging.exists():
            _remove_tree(staging)


def _remove_tree(path: Path) -> None:
    for item in sorted(path.rglob("*"), reverse=True):
        item.rmdir() if item.is_dir() and not item.is_symlink() else item.unlink()
    path.rmdir()


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _install_claude_plugin(project: Path, workspace: Path) -> None:
    source = _ADAPTERS / "claude-code" / "plugin"
    skip = lambda relative: relative.name.endswith(".test.ts") or relative.parts[:2] == (".claude-plugin", "types")
    config = {"admin": str(_BIN / "coglib-admin"), "workspace": str(workspace)}
    with _replace_tree(source, project / _PLUGIN_DIRS["claude-code"], skip) as staging:
        _write_text(staging / "coglib.json", json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    _remove_claude_hooks(project / _PROJECT_FILES["claude-code"][0])
    _remove_rules(project / _PROJECT_FILES["claude-code"][1])


def _install_agy_plugin(project: Path, workspace: Path) -> None:
    target = project / _PLUGIN_DIRS["agy"]
    hook = shlex.quote(str(_ADAPTERS / "agy" / "coglib-hook"))
    quoted_workspace = shlex.quote(str(workspace))

    def handler(command: str) -> dict:
        return {"type": "command", "command": f"{hook} {command} --workspace {quoted_workspace}"}

    hooks = {_AGY_GROUP: {
        "enabled": True,
        "PostToolUse": [{"matcher": "bind_library|call_mcp_tool", "hooks": [handler("post-tool-use")]}],
        "PreInvocation": [handler("pre-invocation")],
    }}
    mcp = {"mcpServers": {"coglib": {"command": str(_BIN / "coglib-mcp"), "args": ["--workspace", str(workspace)]}}}
    existing_mcp = _read_json(target / "mcp_config.json")
    if isinstance(existing_mcp, dict) and "coglib" in existing_mcp.get("mcpServers", {}):
        mcp = existing_mcp
    with _replace_tree(_ADAPTERS / "agy", target, lambda relative: True) as staging:
        manifest = {"name": "coglib", "version": SERVER_VERSION, "description": "coglib harness adapter for agy."}
        _write_text(staging / "plugin.json", json.dumps(manifest, indent=2) + "\n")
        _write_text(staging / "mcp_config.json", json.dumps(mcp, ensure_ascii=False, indent=2) + "\n")
        _write_text(staging / "hooks.json", json.dumps(hooks, ensure_ascii=False, indent=2) + "\n")
        _write_text(staging / "rules" / "AGENTS.md", ADAPTER_TEXTS["rules_anchor"] + "\n")
    # Retire the v2.0 workspace-level wiring that the plugin now carries.
    workspace_hooks = project / _PROJECT_FILES["agy"][0]
    config = _read_json(workspace_hooks)
    if isinstance(config, dict) and config.pop(_AGY_GROUP, None) is not None:
        workspace_hooks.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _remove_rules(project / _PROJECT_FILES["agy"][1])


def _install_codex_mcp(path: Path, workspace: Path) -> None:
    original = path.read_bytes() if path.exists() else b""
    if "coglib" in tomllib.loads(original.decode("utf-8")).get("mcp_servers", {}):
        return
    command = json.dumps(str(_BIN / "coglib-mcp"), ensure_ascii=False)
    args = json.dumps(["--workspace", str(workspace)], ensure_ascii=False)
    separator = "" if not original else "\n" if original.endswith(b"\n") else "\n\n"
    addition = f"{separator}[mcp_servers.coglib]\ncommand = {command}\nargs = {args}\n".encode("utf-8")
    tomllib.loads((original + addition).decode("utf-8"))
    with path.open("ab") as config:
        config.write(addition)


def _install(harness: str, project: Path, workspace: Path) -> None:
    if harness == "claude-code":
        return _install_claude_plugin(project, workspace)
    if harness == "agy":
        return _install_agy_plugin(project, workspace)
    config, rules = _PROJECT_FILES[harness]
    path = project / config
    path.parent.mkdir(parents=True, exist_ok=True)
    _install_codex_hooks(path, workspace)
    _install_codex_mcp(path.with_name("config.toml"), workspace)
    _install_rules(project / rules)


def main(harness: str, argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for command in (*_HOOK_COMMANDS[harness], "install"):
        subparser = commands.add_parser(command)
        subparser.add_argument("--workspace", type=Path, required=True)
        if command == "install":
            subparser.add_argument("--project", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "install":
        _install(harness, args.project.expanduser().absolute(), args.workspace.expanduser().absolute())
        return 0
    noop = "{}" if harness == "agy" else ""
    try:
        payload = json.load(sys.stdin)
        if harness == "agy":
            output = _agy_hook(args.command, args.workspace, payload)
        else:
            output = _session_hook(harness, args.command, args.workspace, payload)
        if isinstance(output, str):
            sys.stdout.write(output)
        else:
            sys.stdout.write(noop if output is None else json.dumps(output))
    except Exception:
        sys.stdout.write(noop)
    return 0
