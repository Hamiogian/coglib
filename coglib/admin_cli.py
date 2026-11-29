"""Command-line administration through the local workspace daemon."""

import argparse
import json
import os
from pathlib import Path
from pprint import pprint
import sys

from . import contract, errors
from .daemon import DaemonClient, canonical_workspace, ensure_daemon_running, stop_daemon, workspace_status

_WRITE_FIELDS = ("action", "entry_ip", "belief", "confidence", "explanation", "evidence_chain")
_TERMINAL_ESCAPES = {
    **{code: f"\\x{code:02x}" for code in (*range(32), *range(0x7f, 0xa0))},
    ord("\r"): r"\r", ord("\n"): r"\n", ord("\t"): r"\t",
}


def _sanitize_terminal_text(value: str) -> str:
    return value.translate(_TERMINAL_ESCAPES)


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise contract.error(errors.INVALID_ARGUMENT, reason=message)


def _parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(prog="coglib-admin", description="Inspect and maintain a coglib workspace.")
    parser.add_argument("--workspace", default=os.environ.get("COGLIB_WORKSPACE", os.getcwd()))
    parser.add_argument("--json", action="store_true", help="Print one JSON result.")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("status", help="Show daemon and workspace status.")
    commands.add_parser("tool-schemas", help="Print the active MCP tool schemas as JSON.")
    thresholds = commands.add_parser("diary-thresholds", help="Show or set workspace diary thresholds in bytes.")
    thresholds.add_argument("--trigger-bytes", type=int)
    thresholds.add_argument("--buffer-bytes", type=int)
    thresholds.add_argument("--fallback-bytes", type=int)
    commands.add_parser("list", help="List active libraries.").add_argument("--query")
    requests = commands.add_parser("requests", help="Review pending takeover requests.")
    requests.add_argument("--request-id")
    requests.add_argument("--decision", choices=("yes", "no"))
    commands.add_parser("stop-daemon", help="Drain and stop the running workspace daemon.")
    commands.add_parser(
        "standing-section", help="Print the standing section that harness plugins place before any library is bound.",
    )

    for name, help_text in (
        ("inspect", "Show library metadata, index, and pending reviews."),
        ("brief", "Print the attention brief that harness adapters inject for this library."),
        ("entry", "Read a complete entry."),
        ("search", "Search entries."),
        ("log", "Show the library's change history."),
        ("snapshot", "Export a consistent SQLite snapshot."),
        ("rename", "Rename a library while keeping its ID and binding."),
        ("admin-write", "Create, update, or delete an entry."),
        ("force-unbind", "Revoke the library's current binding."),
        ("restore", "Restore library contents from a snapshot."),
        ("delete-library", "Back up and delete an entire library."),
    ):
        commands.add_parser(name, help=help_text).add_argument("library_id")

    commands.choices["brief"].add_argument(
        "--system-section", action="store_true",
        help="Print the full system-level section that harness plugins place, instead of the brief alone.",
    )
    commands.choices["entry"].add_argument("entry_ip")
    search = commands.choices["search"]
    search.add_argument("query")
    search.add_argument("--mode", choices=("literal", "all_terms"), default="literal")
    search.add_argument("--concept-ip")
    search.add_argument("--entry-ip")
    search.add_argument("--limit", type=int, default=5)
    commands.choices["log"].add_argument("--limit", type=int, default=50)
    commands.choices["snapshot"].add_argument("--out")
    commands.choices["rename"].add_argument("new_name")
    write = commands.choices["admin-write"]
    write.add_argument("--action", choices=("create", "update", "delete"), required=True)
    write.add_argument("--entry-ip", required=True)
    for field in _WRITE_FIELDS[2:]:
        write.add_argument("--" + field.replace("_", "-"))
    commands.choices["restore"].add_argument("snapshot_path")
    for name in ("admin-write", "force-unbind", "restore"):
        commands.choices[name].add_argument("--yes", action="store_true", help="Confirm the operation.")
    commands.choices["delete-library"].add_argument("--confirm-library-id")
    return parser


def _prompt(message: str) -> str:
    print(_sanitize_terminal_text(message), end="", file=sys.stderr, flush=True)
    try:
        return input()
    except EOFError:
        return ""


def _confirm(args) -> None:
    if args.command == "delete-library":
        if sys.stdin.isatty():
            confirmation = _prompt(f"To delete this library, type its full ID ({args.library_id}). ")
        else:
            confirmation = args.confirm_library_id
        if confirmation != args.library_id:
            raise contract.error(
                errors.INVALID_ARGUMENT, field="confirm_library_id",
                reason="confirmation must match the full library ID",
            )
    elif args.command in ("admin-write", "force-unbind", "restore") and not args.yes:
        if not sys.stdin.isatty():
            raise contract.error(errors.INVALID_ARGUMENT, reason="Use --yes to confirm the operation in scripts.")
        answer = _prompt(f"Run {args.command} on {args.library_id}? [yes/no] ")
        if answer.strip().lower() != "yes":
            raise contract.error(errors.INVALID_ARGUMENT, reason="Operation requires confirmation.")


def _request_summary(request: dict) -> str:
    request = {key: _sanitize_terminal_text(value) if isinstance(value, str) else value
               for key, value in request.items()}
    library = request["library_name"] or "(unnamed)"
    return (
        f'{request["request_id"]}  {request["library_id"]}  {library}\n'
        f'  Requester {request["requester_session_id"]}  |  Current owner {request["session_liveness"] or "unbound"}\n'
        f'  Created {request["created_at"]}\n'
        f'  Reason {request["reason"] or "(none provided)"}'
    )


def _requests(args, socket_path: Path) -> dict:
    if args.request_id is not None:
        method = "admin_approve_request" if args.decision == "yes" else "admin_deny_request"
        with DaemonClient(socket_path) as client:
            return client.request(method, request_id=args.request_id)

    with DaemonClient(socket_path) as client:
        result = client.request("admin_requests")
    if not sys.stdin.isatty() or not result["requests"]:
        return result
    for request in result["requests"]:
        print(_request_summary(request), file=sys.stderr)
    decisions = []
    for request in result["requests"]:
        while True:
            decision = _prompt(f'{request["request_id"]} [yes/no/skip] ').strip().lower()
            if decision in ("yes", "no", "skip", ""):
                break
        if decision in ("yes", "no"):
            method = "admin_approve_request" if decision == "yes" else "admin_deny_request"
            with DaemonClient(socket_path) as client:
                decisions.append(client.request(method, request_id=request["request_id"]))
    return {"decisions": decisions}


def _absolute_path(value: str) -> str:
    return str(Path(value).expanduser().absolute())


def _run(args, workspace: Path):
    command = args.command
    if command == "status":
        return workspace_status(workspace)
    if command == "tool-schemas":
        return {"locale": contract.LOCALE, "tools": contract.tool_schemas()}
    if command == "stop-daemon":
        return stop_daemon(workspace)
    if command == "standing-section":
        return {"standing_section": contract.build_standing_section()}
    if command == "requests" and (args.request_id is None) != (args.decision is None):
        raise contract.error(errors.INVALID_ARGUMENT, reason="supply --request-id and --decision together")
    if command == "rename":
        contract.validate_tool_args("rename_library", {"name": args.new_name})
    if command == "diary-thresholds":
        thresholds = {key: getattr(args, key) for key in contract.DEFAULT_DIARY_THRESHOLDS}
        if any(value is not None for value in thresholds.values()):
            contract.validate_diary_thresholds(**thresholds)
    _confirm(args)

    socket_path = ensure_daemon_running(workspace, admin=True)
    if command == "requests":
        return _requests(args, socket_path)

    params = {}
    if hasattr(args, "library_id"):
        params["library_id"] = args.library_id
    if command in ("list", "search"):
        params["query"] = args.query
        if command == "search":
            params.update(mode=args.mode, concept_ip=args.concept_ip, entry_ip=args.entry_ip, limit=args.limit)
    elif command == "entry":
        params["entry_ip"] = args.entry_ip
    elif command == "log":
        params["limit"] = args.limit
    elif command == "snapshot" and args.out is not None:
        params["path"] = _absolute_path(args.out)
    elif command == "rename":
        params["name"] = args.new_name
    elif command == "restore":
        params["snapshot_path"] = _absolute_path(args.snapshot_path)
    elif command == "admin-write":
        params.update({field: value for field in _WRITE_FIELDS if (value := getattr(args, field)) is not None})
    elif command == "diary-thresholds":
        params.update(thresholds)

    method = {
        "admin-write": "admin_write", "force-unbind": "admin_force_unbind", "delete-library": "admin_delete_library",
        "diary-thresholds": "admin_diary_thresholds",
    }.get(command, f"admin_{command}")
    with DaemonClient(socket_path) as client:
        return client.request(method, **{key: value for key, value in params.items() if value is not None})


def _print_result(command: str, result, *, system_section: bool = False) -> None:
    if command == "status":
        state = f'running (PID {result["pid"]})' if result["running"] else "stopped"
        print(_sanitize_terminal_text(result["workspace"]))
        print(f"Daemon {state}")
        print(f'Locale {result["locale"]}')
        if result["socket"] is not None:
            print(_sanitize_terminal_text(f'Socket {result["socket"]}'))
            print(_sanitize_terminal_text(f'Admin socket {result["admin_socket"]}'))
        print(f'Libraries {result["libraries_count"]}  |  Pending requests {result["pending_requests_count"]}')
    elif command == "list":
        for row in result["libraries"]:
            state = row["session_liveness"] or row["binding_status"]
            print(_sanitize_terminal_text(f'{row["library_id"]}  {row["library_name"] or "(unnamed)"}  ({state})'))
        if not result["libraries"]:
            print("No matching libraries.")
    elif command == "requests" and "requests" in result:
        print("\n\n".join(map(_request_summary, result["requests"])) or "No pending takeover requests.")
    elif command == "snapshot":
        print(_sanitize_terminal_text(f'Snapshot saved to {result["snapshot_path"]}'))
    elif command == "rename":
        previous = result["previous_name"] or "(unnamed)"
        print(_sanitize_terminal_text(f'{result["library_id"]}  {previous} -> {result["library_name"]}'))
        if "duplicate_name_library_ids" in result:
            ids = ", ".join(result["duplicate_name_library_ids"])
            print(_sanitize_terminal_text(f'Warning  {result["duplicate_name_warning"]} Libraries with this name: {ids}.'),
                  file=sys.stderr)
    elif command == "stop-daemon":
        print("Daemon stopped." if result["status"] == "stopped" else "Daemon is already stopped.")
    elif command in ("brief", "standing-section"):
        text = result["system_section"] if system_section else result[command.replace("-", "_")]
        print("\n".join(_sanitize_terminal_text(line) for line in text.split("\n")))
    else:
        pprint(result, sort_dicts=False)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    json_output = "--json" in argv
    try:
        args = _parser().parse_args(argv)
        json_output = args.json
        result = _run(args, canonical_workspace(args.workspace))
    except (errors.CoglibError, OSError, RuntimeError) as exc:
        if not isinstance(exc, errors.CoglibError):
            exc = contract.error(errors.STORAGE_ERROR, reason=str(exc))
        if json_output:
            print(json.dumps(exc.to_payload(), ensure_ascii=False))
        else:
            reason = exc.details.get("reason")
            suffix = f" ({reason})" if reason else ""
            print(_sanitize_terminal_text(f"{exc.code} — {exc.message}{suffix}"), file=sys.stderr)
        return 1
    if json_output or args.command == "tool-schemas":
        print(json.dumps(result, ensure_ascii=False))
    else:
        _print_result(args.command, result, system_section=getattr(args, "system_section", False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
