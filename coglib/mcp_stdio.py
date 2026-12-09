"""MCP JSON-RPC over stdio, with a persistent backend connection per session."""

import argparse
import hashlib
import json
import os
from queue import SimpleQueue
import re
import sys
from threading import Event, Lock, Thread

from . import contract, errors, render
from .daemon import DaemonClient, canonical_workspace, ensure_daemon_running
from .engine import DEFAULT_PART_BYTES, MIN_PART_BYTES

_PROTOCOL_VERSION = "2025-11-25"
_SUPPORTED_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", _PROTOCOL_VERSION)
_SESSION_META_KEYS = (("antigravity.google/conversation_id", "agy"), ("ai.opencode/sessionID", "opencode"))


def _logical_session_id(params: dict) -> str | None:
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return None
    for key, prefix in _SESSION_META_KEYS:
        raw = meta.get(key)
        if not isinstance(raw, str) or not (token := raw.strip()):
            continue
        if re.fullmatch(r"[A-Za-z0-9._:-]{1,95}", token):
            return f"{prefix}:{token}"
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
        return f"{prefix}:sha256:{digest}"
    return None


class _BadFrame(ValueError):
    pass


def _read_frame(stream):
    line = stream.readline()
    if not line:
        return None
    first_header = line.partition(b":")[0].strip().lower()
    if first_header not in (b"content-length", b"content-type"):
        return False, line

    content_length = None
    while line not in (b"\r\n", b"\n"):
        name, separator, value = line.partition(b":")
        if not separator:
            raise _BadFrame
        if name.strip().lower() == b"content-length":
            value = value.strip()
            if content_length is not None or not value.isdigit():
                raise _BadFrame
            try:
                content_length = int(value)
                if content_length > sys.maxsize:
                    raise _BadFrame
            except ValueError as exc:
                raise _BadFrame from exc
        line = stream.readline()
    if content_length is None:
        raise _BadFrame
    body = stream.read(content_length)
    if len(body) != content_length:
        raise _BadFrame
    return True, body


def _write_frame(stream, response: dict, framed: bool) -> None:
    body = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")
    if framed:
        stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def _rpc_error(code: int, message: str, request_id=None) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


RESULT_CHANNELS = ("text", "both")


def _tool_result(tool_name: str, result: dict, is_error: bool = False, *, channel: str = "text") -> dict:
    """Package a tool result; the rendered view is the channel every harness passes to the model."""
    packaged = {"content": [{"type": "text", "text": render.render_tool_result(tool_name, result, is_error=is_error)}]}
    if channel == "both":
        packaged["structuredContent"] = result
    packaged["isError"] = is_error
    return packaged


class _Frontend:
    def __init__(self, workspace, result_channel: str = "text", part_bytes: int = DEFAULT_PART_BYTES):
        self.workspace = workspace
        self.result_channel = result_channel
        self.part_bytes = part_bytes
        self._clients: dict[str | None, DaemonClient] = {}
        self._clients_lock = Lock()
        self.input_closed = Event()

    def close(self):
        with self._clients_lock:
            for client in self._clients.values():
                client.close()
            self._clients.clear()

    def disconnect(self):
        with self._clients_lock:
            self.input_closed.set()
            for client in self._clients.values():
                client.interrupt()

    def _call_tool(self, params: dict) -> dict:
        name, args = params.get("name"), params.get("arguments", {})
        logical_id = _logical_session_id(params)
        client = None
        try:
            contract.validate_tool_args(name, args)
            if name == "coglib_guide":
                result = contract.build_guide_payload()
            else:
                if self.input_closed.is_set():
                    raise contract.error(errors.STORAGE_ERROR, reason=contract.STORAGE_ERROR_REASONS["stdin_closed"])
                with self._clients_lock:
                    client = self._clients.get(logical_id)
                if client is None:
                    client = DaemonClient(ensure_daemon_running(self.workspace))
                    with self._clients_lock:
                        self._clients[logical_id] = client
                        if self.input_closed.is_set():
                            client.interrupt()
                result = client.call_tool(name, args, part_bytes=self.part_bytes, session_id=logical_id)
            return _tool_result(name, result, channel=self.result_channel)
        except errors.CoglibError as exc:
            if client is not None and client.session_id is None:
                with self._clients_lock:
                    client.close()
                    self._clients.pop(logical_id, None)
            return _tool_result(name, exc.to_payload(), is_error=True, channel=self.result_channel)

    def handle(self, message) -> dict | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _rpc_error(-32600, contract.RPC_ERRORS["invalid_request"])
        request_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str) or type(request_id) not in (str, int, type(None)):
            return _rpc_error(-32600, contract.RPC_ERRORS["invalid_request"])
        if "id" not in message or method in ("notifications/initialized", "notifications/cancelled"):
            return None
        params = message.get("params", {})
        if not isinstance(params, dict):
            if method == "tools/call":
                result = _tool_result(
                    "", contract.error(errors.INVALID_ARGUMENT, field="params").to_payload(), is_error=True,
                    channel=self.result_channel,
                )
                return {"jsonrpc": "2.0", "id": request_id, "result": result}
            return _rpc_error(-32602, contract.RPC_ERRORS["invalid_params"], request_id)

        if method == "initialize":
            version = params.get("protocolVersion")
            result = {
                "protocolVersion": version if version in _SUPPORTED_VERSIONS else _PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": contract.SERVER_NAME, "version": contract.SERVER_VERSION},
                "instructions": contract.INITIALIZE_INSTRUCTIONS,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [
                {
                    **tool,
                    **({"annotations": {"readOnlyHint": True}}
                       if tool["name"] in contract.STRICTLY_READONLY_TOOLS else {}),
                }
                for tool in contract.tool_schemas()
            ]}
        elif method == "tools/call":
            result = self._call_tool(params)
        else:
            return _rpc_error(-32601, contract.RPC_ERRORS["method_not_found"], request_id)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _reject_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def _read_input(fd, frames, frontend):
    try:
        with os.fdopen(fd, "rb") as source:
            while (frame := _read_frame(source)) is not None:
                frames.put(frame)
    except _BadFrame:
        frames.put((True, None))
    finally:
        frontend.disconnect()
        frames.put(None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve coglib MCP over stdio.")
    parser.add_argument("--workspace", default=os.environ.get("COGLIB_WORKSPACE", os.getcwd()))
    parser.add_argument("--part-bytes", type=int, default=DEFAULT_PART_BYTES,
                        help="UTF-8 byte budget for each view_index part (default %(default)s).")
    parser.add_argument(
        "--result-channel", choices=RESULT_CHANNELS, default=os.environ.get("COGLIB_RESULT_CHANNEL", "text"),
        help="text (default): rendered view only, which every harness shows the model; "
             "both: also structuredContent, for programmatic callers.",
    )
    args = parser.parse_args(argv)
    if args.part_bytes < MIN_PART_BYTES:
        parser.error("--part-bytes " + contract.INVALID_ARGUMENT_REASONS["below_minimum"].format(minimum=MIN_PART_BYTES))
    destination = sys.stdout.buffer
    frontend = _Frontend(canonical_workspace(args.workspace), result_channel=args.result_channel, part_bytes=args.part_bytes)
    frames = SimpleQueue()
    # Own a separate stream so interpreter shutdown cannot contend with a blocked stdin reader.
    Thread(target=_read_input, args=(os.dup(sys.stdin.fileno()), frames, frontend), daemon=True).start()
    try:
        while (frame := frames.get()) is not None:
            framed, body = frame
            if body is None:
                _write_frame(destination, _rpc_error(-32700, contract.RPC_ERRORS["parse_error"]), framed=True)
                break
            if not framed and not body.strip():
                continue
            try:
                message = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                response = _rpc_error(-32700, contract.RPC_ERRORS["parse_error"])
            else:
                response = frontend.handle(message)
            if response is not None:
                _write_frame(destination, response, framed)
    except BrokenPipeError:
        return 0
    finally:
        frontend.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
