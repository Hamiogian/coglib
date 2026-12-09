"""Project installers and session hooks for coglib harnesses."""

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
from string import Formatter
import subprocess
import sys
import tempfile
import time
import tomllib

from .contract import ADAPTER_TEXTS, RENDER_TEXTS, SERVER_VERSION, build_standing_section


def _bind_pattern(template: str) -> re.Pattern:
    parts = []
    library_id_seen = False
    for literal, field, _, _ in Formatter().parse(template):
        parts.append(re.escape(literal))
        if field == "library_id":
            parts.append(r"(?P=library_id)" if library_id_seen else r"(?P<library_id>\S+)")
            library_id_seen = True
        elif field == "name":
            parts.append(".*?")
    return re.compile("".join(parts) + r"(?:\r?\n|$)", re.DOTALL)

_BIN = Path(__file__).resolve().with_name("bin")
_ADAPTERS = _BIN.parents[1] / "adapters"
_BIND_TOOL = "mcp__coglib__bind_library"
_BOUND_LINE = _bind_pattern(RENDER_TEXTS["bind_bound"])
_PENDING_LINE = _bind_pattern(RENDER_TEXTS["bind_pending"])
_BOUND_PREFIX = next(Formatter().parse(RENDER_TEXTS["bind_bound"]))[0]
_PENDING_PREFIX = next(Formatter().parse(RENDER_TEXTS["bind_pending"]))[0].rstrip()
_AGY_TTL = 30 * 60
_AGY_MAINTENANCE_TOOLS = (
    "view_index", "list_reviews", "create_entry", "update_entry", "delete_entry",
    "consolidate_entries", "ack_review", "write_diary", "edit_diary", "close_diary",
    "create_concept", "update_concept", "differentiate_concept", "merge_concept",
    "move_entry", "readdress_concept", "delete_concept", "relate_concepts",
    "unrelate_concepts", "set_goal", "set_focus", "rename_library",
)
_HOOK_COMMANDS = {
    "claude-code": ("post-tool-use", "session-start", "pre-compact"),
    "codex": ("post-tool-use", "session-start"),
    "agy": ("post-tool-use", "pre-invocation", "stop"),
}
_PROJECT_FILES = {
    "claude-code": (".claude/settings.json", "CLAUDE.md"),
    "codex": (".codex/hooks.json", "AGENTS.md"),
    "agy": (".agent/hooks.json", "GEMINI.md"),
}
# Claude Code's former mod is removed on install. Agy still loads its workspace plugin here.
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
                if not isinstance(line, str):
                    continue
                line = line.lstrip()
                if _PENDING_LINE.match(line):
                    return None
                if match := _BOUND_LINE.match(line):
                    return match["library_id"]
                if (_BOUND_PREFIX and line.startswith(_BOUND_PREFIX)) or (
                    _PENDING_PREFIX and line.startswith(_PENDING_PREFIX)
                ):
                    return None
    if isinstance(result, str) and (match := _BOUND_LINE.match(result.lstrip())):
        return match["library_id"]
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


def _agy_threshold(name: str, default: int | float) -> int | float:
    try:
        value = type(default)(os.getenv(f"COGLIB_AGY_{name}", str(default)))
    except ValueError:
        return default
    return value if 0 < value and (isinstance(value, int) or value < 1) else default


def _resolve_transcript(transcript_path: str | Path) -> Path:
    path = Path(transcript_path)
    if path.name == "transcript_full.jsonl":
        compact = path.with_name("transcript.jsonl")
        if compact.is_file():
            return compact
    return path


def _planner_responses(transcript_path: str | Path) -> Iterator[dict]:
    with _resolve_transcript(transcript_path).open(encoding="utf-8", errors="replace") as transcript:
        for line in transcript:
            if '"PLANNER_RESPONSE"' in line:
                record = json.loads(line)
                if isinstance(record, dict) and record.get("type") == "PLANNER_RESPONSE":
                    yield record


def _latest_planner_tokens(transcript_path: str | Path | None) -> tuple[int, int | None]:
    if not transcript_path:
        return 0, None
    latest: tuple[int, int | None] = (0, None)
    try:
        for record in _planner_responses(transcript_path):
            input_tokens = record.get("input_tokens")
            cache_read_tokens = record.get("cache_read_tokens")
            if input_tokens is not None or cache_read_tokens is not None:
                latest = (int(input_tokens or 0) + int(cache_read_tokens or 0), record.get("step_index"))
    except (OSError, ValueError, TypeError, OverflowError):
        return 0, None
    return latest


def _library_activity_mtime(workspace: Path, library_id: str) -> float:
    libraries = workspace / ".coglib" / "libraries"
    mtimes = []
    for suffix in (".db", ".db-wal"):
        try:
            mtimes.append((libraries / f"{library_id}{suffix}").stat().st_mtime)
        except FileNotFoundError:
            pass
    return max(mtimes, default=0.0)


def _has_coglib_maintenance_since(transcript_path: str | None, since_step: int | None) -> bool:
    if not transcript_path:
        return False
    floor = -1 if since_step is None else since_step
    for record in _planner_responses(transcript_path):
        step = record.get("step_index")
        if step is not None and step > floor:
            calls = json.dumps(record.get("tool_calls"))
            if "coglib" in calls and any(tool in calls for tool in _AGY_MAINTENANCE_TOOLS):
                return True
    return False


def _agy_maintenance_done(guard: dict, transcript_path: str | None, coglib_mtime: float) -> bool:
    return coglib_mtime > guard.get("warned_mtime", 0.0) or _has_coglib_maintenance_since(
        transcript_path, guard.get("warned_step"),
    )


def _agy_find_library(workspace: Path, args: dict) -> dict | None:
    library_id, name = args.get("library_id"), args.get("name")
    if not (library_id or name):
        return None
    libraries = list_libraries(workspace)
    if library_id:
        return next((row for row in libraries if row["library_id"] == library_id), None)
    return max(
        (row for row in libraries if row["library_name"] == name),
        key=lambda row: (row["created_at"], row["library_id"]), default=None,
    )


def _agy_context_guard(
    workspace: Path, record: dict, transcript_path: str | None, messages: list[str], brief: dict | None,
) -> None:
    current_tokens, step_idx = _latest_planner_tokens(transcript_path)
    if current_tokens <= 0:
        return
    library_id = record["bound_library_id"]
    library_name = record.get("bound_library_name") or library_id
    guard = dict(record.get("context_guard") or {})
    coglib_mtime = _library_activity_mtime(workspace, library_id)
    if guard.get("needs_coglib_update") and _agy_maintenance_done(guard, transcript_path, coglib_mtime):
        guard["needs_coglib_update"] = False

    prev_tokens = guard.get("last_observed_tokens", 0)
    compact_min_prev = _agy_threshold("COMPACT_MIN_PREV_TOKENS", 80000)
    compact_drop_ratio = _agy_threshold("COMPACT_DROP_RATIO", 0.6)
    if (prev_tokens >= compact_min_prev and current_tokens < prev_tokens * compact_drop_ratio
            and step_idx != guard.get("last_recovery_step")):
        if brief is None:
            brief = get_brief(workspace, library_id)
            messages.append(brief["system_section"])
        library_name = record["bound_library_name"] = brief.get("library_name") or library_id
        messages.append(ADAPTER_TEXTS["compaction_recovery"].format(
            prev_tokens=prev_tokens, current_tokens=current_tokens, library_name=library_name, library_id=library_id,
        ))
        guard.update(last_warned_tokens=0, needs_coglib_update=False, last_recovery_step=step_idx)

    warn_tokens = _agy_threshold("WARN_TOKENS", 400000)
    repeat_delta = _agy_threshold("REPEAT_DELTA_TOKENS", 25000)
    last_warned = guard.get("last_warned_tokens", 0)
    if current_tokens >= warn_tokens and (last_warned < warn_tokens or current_tokens >= last_warned + repeat_delta):
        messages.append(ADAPTER_TEXTS["context_budget"].format(
            current_tokens=current_tokens, warn_tokens=warn_tokens, library_name=library_name, library_id=library_id,
        ))
        guard.update(
            last_warned_tokens=current_tokens, warned_step=step_idx, warned_mtime=coglib_mtime, needs_coglib_update=True,
        )
    guard.update(last_observed_tokens=current_tokens, last_observed_step=step_idx)
    record["context_guard"] = guard


def _agy_pre_invocation(workspace: Path, path: Path, payload: dict) -> dict | None:
    record = _read_json(path)
    if record is None:
        return None
    updated = record.copy()
    messages = []
    brief = None
    if not updated.get("injected") and time.time() - updated["recorded_at"] > _AGY_TTL:
        if not updated.get("bound_library_id"):
            path.unlink()
            return None
        updated["injected"] = True

    if not updated.get("injected") or not updated.get("bound_library_id"):
        library = _agy_find_library(workspace, updated.get("args") or {})
        if library is not None:
            library_id = library["library_id"]
            if (not updated.get("injected")
                    and (library["binding_status"], library["session_liveness"]) == ("bound", "online")):
                brief = get_brief(workspace, library_id)
                messages.append(brief["system_section"])
                updated["injected"] = True
            if updated.get("injected"):
                updated.update(bound_library_id=library_id, bound_library_name=library["library_name"] or library_id)

    if updated.get("bound_library_id"):
        _agy_context_guard(workspace, updated, payload.get("transcriptPath"), messages, brief)
    if updated != record:
        _write_record(path, updated)
    if messages:
        return {"injectSteps": [{"systemMessage": {"systemMessage": msg}} for msg in messages]}
    return None


def _agy_stop(workspace: Path, path: Path, payload: dict) -> dict | None:
    if payload.get("terminationReason") != "NO_TOOL_CALL" or payload.get("error") or payload.get("continuationActive"):
        return None
    record = _read_json(path)
    if record is None or not (library_id := record.get("bound_library_id")):
        return None
    guard = record.get("context_guard") or {}
    if not guard.get("needs_coglib_update"):
        return None

    decision = None
    coglib_mtime = _library_activity_mtime(workspace, library_id)
    if not _agy_maintenance_done(guard, payload.get("transcriptPath"), coglib_mtime):
        decision = {"decision": "continue", "reason": ADAPTER_TEXTS["context_budget_stop"].format(
            current_tokens=guard.get("last_observed_tokens", guard.get("last_warned_tokens", 0)),
            warn_tokens=_agy_threshold("WARN_TOKENS", 400000),
            library_name=record.get("bound_library_name") or library_id,
            library_id=library_id,
        )}
    # A warning can request one continuation, even if maintenance never happens.
    guard["needs_coglib_update"] = False
    _write_record(path, record)
    return decision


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
    elif not path.exists():
        return None
    # Serialize updates and the one-time injection across hook processes.
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if command == "post-tool-use":
            record = _read_json(path) or {}
            record.update(args=bind_args, recorded_at=time.time(), injected=False)
            _write_record(path, record)
            return None
        if command == "stop":
            return _agy_stop(workspace, path, payload)
        return _agy_pre_invocation(workspace, path, payload)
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


def _install_rules(path: Path, text: str = ADAPTER_TEXTS["rules_anchor"]) -> None:
    original = path.read_bytes().decode("utf-8") if path.exists() else ""
    block = f"{_RULES_BEGIN}\n{text}\n{_RULES_END}"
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
    """Remove the v2.0 coglib command hooks from Claude Code settings."""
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


def _install_claude(project: Path) -> None:
    config, rules = _PROJECT_FILES["claude-code"]
    project.mkdir(parents=True, exist_ok=True)
    _install_rules(project / rules, build_standing_section())
    _remove_claude_hooks(project / config)
    mod = project / _PLUGIN_DIRS["claude-code"]
    if mod.is_symlink():
        mod.unlink()
    elif mod.is_dir():
        _remove_tree(mod)


def _install_agy_plugin(project: Path | None, workspace: Path, *, config_dir: Path | None = None) -> None:
    if project is None:
        config_dir = (config_dir or Path("~/.gemini/config")).expanduser().absolute()
        target = config_dir / "plugins" / "coglib"
        legacy_hooks = config_dir / "hooks.json"
    else:
        target = project / _PLUGIN_DIRS["agy"]
        legacy_hooks = project / _PROJECT_FILES["agy"][0]
    hook = shlex.quote(str(_ADAPTERS / "agy" / "coglib-hook"))
    quoted_workspace = shlex.quote(str(workspace))

    def handler(command: str) -> dict:
        return {"type": "command", "command": f"{hook} {command} --workspace {quoted_workspace}"}

    hooks = {_AGY_GROUP: {
        "enabled": True,
        "PostToolUse": [{"matcher": "bind_library|call_mcp_tool", "hooks": [handler("post-tool-use")]}],
        "PreInvocation": [handler("pre-invocation")],
        "Stop": [handler("stop")],
    }}
    mcp = _read_json(target / "mcp_config.json") or {}
    command = str(_BIN / "coglib-mcp")
    server = mcp.setdefault("mcpServers", {}).setdefault("coglib", {
        "command": command, "args": ["--workspace", str(workspace), "--part-bytes", "8192"],
    })
    if isinstance(server, dict) and server.get("command") == command:
        args = server.get("args")
        if isinstance(args, list) and "--workspace" in args:
            index = args.index("--workspace") + 1
            if index < len(args):
                if _legacy_mcp_registration(server):
                    args.extend(["--part-bytes", "8192"])
                args[index] = str(workspace)
    with _replace_tree(_ADAPTERS / "agy", target, lambda relative: True) as staging:
        manifest = {"name": "coglib", "version": SERVER_VERSION, "description": "coglib harness adapter for agy."}
        _write_text(staging / "plugin.json", json.dumps(manifest, indent=2) + "\n")
        _write_text(staging / "mcp_config.json", json.dumps(mcp, ensure_ascii=False, indent=2) + "\n")
        _write_text(staging / "hooks.json", json.dumps(hooks, ensure_ascii=False, indent=2) + "\n")
        _write_text(staging / "rules" / "AGENTS.md", ADAPTER_TEXTS["rules_anchor"] + "\n")
    config = _read_json(legacy_hooks)
    if isinstance(config, dict) and _AGY_GROUP in config:
        config.pop(_AGY_GROUP)
        _write_text(legacy_hooks, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    if project is not None:
        _remove_rules(project / _PROJECT_FILES["agy"][1])


def _legacy_mcp_registration(server: dict) -> bool:
    """Recognize the registration written by previous adapter installs."""
    args = server.get("args")
    return (server.get("command") == str(_BIN / "coglib-mcp") and isinstance(args, list)
            and len(args) == 2 and args[0] == "--workspace" and isinstance(args[1], str))


def _install_codex_mcp(path: Path, workspace: Path) -> None:
    original = path.read_bytes() if path.exists() else b""
    server = tomllib.loads(original.decode("utf-8")).get("mcp_servers", {}).get("coglib")
    if server is not None and not _legacy_mcp_registration(server):
        return
    command = json.dumps(str(_BIN / "coglib-mcp"), ensure_ascii=False)
    header = f"[mcp_servers.coglib]\ncommand = {command}\nargs = "
    args = server["args"] if server is not None else ["--workspace", str(workspace)]
    new_args = [*args, "--part-bytes", "36000"]
    stanza = (header + json.dumps(new_args, ensure_ascii=False) + "\n").encode("utf-8")
    if server is not None:
        # Upgrade the stanza emitted by the previous installer without reserializing the project TOML.
        old = (header + json.dumps(args, ensure_ascii=False) + "\n").encode("utf-8")
        if original.count(old) == 1:
            updated = original.replace(old, stanza)
            if tomllib.loads(updated.decode("utf-8"))["mcp_servers"]["coglib"]["args"] == new_args:
                path.write_bytes(updated)
        return
    separator = b"" if not original else b"\n" if original.endswith(b"\n") else b"\n\n"
    addition = separator + stanza
    tomllib.loads((original + addition).decode("utf-8"))
    with path.open("ab") as config:
        config.write(addition)


def _install(harness: str, project: Path, workspace: Path) -> None:
    if harness == "claude-code":
        return _install_claude(project)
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
        if command == "install" and harness == "agy":
            scope = subparser.add_mutually_exclusive_group(required=True)
            scope.add_argument("--project", type=Path)
            scope.add_argument("--global", action="store_true", dest="global_install")
            subparser.add_argument("--config-dir", type=Path, default=None)
        elif command == "install":
            subparser.add_argument("--project", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "install":
        if harness == "agy":
            if args.global_install:
                _install_agy_plugin(None, args.workspace.expanduser().absolute(), config_dir=args.config_dir)
                return 0
            if args.config_dir is not None:
                parser.error("--config-dir requires --global")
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
