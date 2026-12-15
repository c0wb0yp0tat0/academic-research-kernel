"""Hardened JSON-RPC 2.0 stdio MCP server for academic-research-kernel (Occam edition)."""
from __future__ import annotations

import collections
import collections.abc
from dataclasses import asdict
import datetime as dt
import importlib, json, math, os, sys, threading
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from ._stdlib import canonical_json, normalize_identifier, safe_path, sha256_hex, thaw, validate_schema
from ._version import __version__
from .state_db import ALLOWED_ARTIFACT_KINDS, ResearchStateDB, compute_kernel_execution_id

if __name__ == "__main__":
    sys.modules.setdefault("academic_research_kernel.mcp_server", sys.modules[__name__])

MAX_MCP_FRAME_BYTES = 10 * 1024 * 1024
MAX_MCP_DRAIN_BYTES = 64 * 1024 * 1024
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

_LAZY_ATTRS = {
    "recompute": "recompute", "id_mod": "identity", "identity": "identity",
    "meta_core": "meta_core", "verify_work": "verify_work", "openreview_audit": "openreview_audit",
    "double_blind_sanitizer": "double_blind_sanitizer", "pre_submission_linter": "pre_submission_linter", "watch": "watch",
}


def __getattr__(name: str) -> Any:
    target = _LAZY_ATTRS.get(name)
    if target is not None:
        mod = importlib.import_module(f".{target}", __package__ or "academic_research_kernel")
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _mod(name: str) -> Any:
    if name in globals():
        return globals()[name]
    return importlib.import_module(f".{name}", __package__ or "academic_research_kernel")

_SESSION_LOCK = threading.RLock()
_SESSION_DB: Optional[ResearchStateDB] = None


def get_session_db() -> ResearchStateDB:
    global _SESSION_DB
    with _SESSION_LOCK:
        if _SESSION_DB is None or _SESSION_DB._closed:
            _SESSION_DB = ResearchStateDB(":memory:")
        return _SESSION_DB


def reset_session_db() -> None:
    global _SESSION_DB
    with _SESSION_LOCK:
        if _SESSION_DB is not None:
            _SESSION_DB.close()
            _SESSION_DB = None


def _register_kernel_execution(
    tool_name: str, args: Mapping[str, Any], result: dict[str, Any], *,
    verification_scope: str, consistent: Optional[bool], executed_at: Optional[str] = None,
) -> dict[str, Any]:
    clean_inputs = {k: thaw(v) for k, v in args.items() if k != "db_path"}
    clean_outputs = thaw(result)
    in_sha = sha256_hex(canonical_json(clean_inputs))
    out_sha = sha256_hex(canonical_json(clean_outputs))
    exec_at = executed_at or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    exec_id = compute_kernel_execution_id(tool_name, __version__, verification_scope, consistent, exec_at, in_sha, out_sha)
    raw_db = args.get("db_path")
    rec_args = (exec_id, tool_name, __version__, verification_scope, consistent, exec_at, clean_inputs, clean_outputs)
    if raw_db is not None and str(raw_db).strip() not in ("", ":memory:"):
        _with_db(args, lambda db: db.record_kernel_execution(*rec_args))
    else:
        get_session_db().record_kernel_execution(*rec_args)
    out = dict(result)
    out["execution_id"] = exec_id
    out["verification_scope"] = verification_scope
    return out


def _lookup_kernel_execution(args: Mapping[str, Any], execution_id: str) -> dict[str, Any]:
    eid = str(execution_id or "").strip()
    if not eid:
        raise ValueError("execution_id must be a non-empty string")
    raw_db = args.get("db_path")
    if raw_db is not None and str(raw_db).strip() not in ("", ":memory:"):
        ws = authorized_workspace_root()
        target_p = safe_path(str(raw_db), root=ws)
        if not target_p.is_file():
            raise ValueError(f"Unknown or unauthenticated kernel execution_id {eid!r}: target db_path does not exist")
        found_db = _with_db(args, lambda db: db.get_kernel_execution(eid), readonly=True)
        if found_db is not None:
            return found_db
        raise ValueError(f"Unknown or expired kernel execution_id in target db_path: {eid!r}")
    found_mem = get_session_db().get_kernel_execution(eid)
    if found_mem is not None:
        return found_mem
    raise ValueError(f"Unknown or expired kernel execution_id: {eid!r}")


def authorized_workspace_root() -> Path:
    env_root = (os.environ.get("ARK_WORKSPACE_ROOT") or "").strip()
    base = Path(env_root) if env_root else Path.cwd()
    return safe_path(base)


def _with_db(args: Mapping[str, Any], fn: Callable[[ResearchStateDB], Any], *, readonly: bool = False) -> Any:
    raw_db = args.get("db_path")
    if raw_db is None or str(raw_db).strip() in ("", ":memory:"):
        return thaw(fn(get_session_db()))
    root = authorized_workspace_root()
    with ResearchStateDB(str(raw_db), readonly=readonly, root=root) as db:
        return thaw(fn(db))


def _optional_auth_artifacts(
    args: Mapping[str, Any],
    *,
    allow_missing_file: bool = False,
) -> Optional[dict[str, tuple[str, str, Any]]]:
    raw_db = args.get("db_path")
    if raw_db is None or str(raw_db).strip() == "":
        return None
    if str(raw_db).strip() == ":memory:":
        return get_session_db().extract_authoritative_artifacts()
    if allow_missing_file:
        root = authorized_workspace_root()
        resolved = safe_path(str(raw_db), root=root)
        if not resolved.is_file():
            return None
    return _with_db(args, lambda db: db.extract_authoritative_artifacts(), readonly=True)


def _optional_verified_execution_bindings(args: Mapping[str, Any]) -> Optional[dict[str, dict[str, Any]]]:
    raw_db = args.get("db_path")
    if raw_db is None or str(raw_db).strip() in ("", ":memory:"):
        if _SESSION_DB is None:
            return None
        binds = _SESSION_DB.extract_verified_execution_bindings()
        return binds if (binds or _SESSION_DB.extract_authoritative_artifacts()) else None
    return _with_db(args, lambda db: db.extract_verified_execution_bindings(), readonly=True)


from ._mcp_catalog import (
    TOOLS, TOOL_ALIASES, _TOOL_MAP, _TextStdioFrameError, _TextStdioPuller,
    _call_with_deadline, _cancel_stream_chain, _check_finite, _drain_prebuffered_chain, _invoke_deadline,
    _posix_ready_read, _probe_underlying_fd, _reap_deadline_worker, _validate_tool_arguments, _win_cancel_fd_io, _win_poll_pipe_fd, _windows_socket_reader,
)
from ._mcp_quant_handlers import _canonical_payload_from_execution, _resolve_executed_artifact_payload
from ._mcp_handlers import (
    _ALLOWED_BINDING_KEYS, _ALLOWED_INLINE_STATE_KEYS, _UNSUPPORTED_BINDING_HINTS,
    _redact_blind_scan_report, _resolve_bound_claim_stance, _trace_inline_lineage_graph,
    _validate_mcp_state_and_bindings, _validate_receipt_registry_map, dispatch_mcp_tool,
)


def handle_tool_call(name: str, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return dispatch_mcp_tool(name, args, sys.modules[__name__])


MAX_BLANK_PREAMBLE_BYTES = 64
MAX_HEADER_LINES = 32
MAX_HEADER_LINE_BYTES = 4096
MAX_RPC_ID_CHARS = 128
MAX_MCP_BATCH_ITEMS = 64
BATCH_ALLOWED_PROTOCOLS = ("2025-03-26",)


class MCPSessionState:
    """Per-connection MCP protocol negotiation and initialization tracker."""

    def __init__(self, *, enforce_handshake: bool = False) -> None:
        self.negotiated_protocol: Optional[str] = None
        self.initialized_notified: bool = False
        self.enforce_handshake: bool = enforce_handshake


def _rpc_error(msg_id: Any, code: int, message: str, data: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


def _process_single_rpc(
    msg: Any,
    *,
    session: Optional[MCPSessionState] = None,
    in_batch: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _rpc_error(None, -32600, "Invalid Request")
    if "id" in msg:
        raw_id = msg["id"]
        if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
            return _rpc_error(None, -32600, "Invalid request ID")
        if isinstance(raw_id, str) and len(raw_id) > MAX_RPC_ID_CHARS:
            return _rpc_error(None, -32600, f"Request ID exceeds {MAX_RPC_ID_CHARS} chars")
    if "params" in msg and not isinstance(msg["params"], (dict, list)):
        return _rpc_error(None, -32600, "Invalid Request params")
    if "id" not in msg:
        if msg["method"] == "notifications/initialized" and session is not None and session.negotiated_protocol is not None:
            session.initialized_notified = True
        return None

    method = msg["method"]
    msg_id = msg["id"]
    params = msg.get("params", {})
    if not isinstance(params, dict):
        return _rpc_error(msg_id, -32602, "MCP params must be an object")

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "initialize":
        if in_batch:
            return _rpc_error(msg_id, -32600, "initialize cannot be sent inside a JSON-RPC batch")
        client_ver = params.get("protocolVersion", DEFAULT_PROTOCOL_VERSION)
        if not isinstance(client_ver, str):
            return _rpc_error(msg_id, -32602, "protocolVersion must be a string")
        negotiated = client_ver if client_ver in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL_VERSION
        if session is not None:
            session.negotiated_protocol = negotiated
        res_init = {"protocolVersion": negotiated, "capabilities": {"tools": {}}, "serverInfo": {"name": "academic-research-kernel", "version": __version__}}
        return {"jsonrpc": "2.0", "id": msg_id, "result": res_init}

    if session is not None and session.enforce_handshake and (session.negotiated_protocol is None or not session.initialized_notified):
        return _rpc_error(msg_id, -32002, "Server not initialized")

    if method == "server/discover":
        res_disc = {"supportedVersions": list(SUPPORTED_PROTOCOLS), "resultType": "complete", "capabilities": {"tools": {}}, "serverInfo": {"name": "academic-research-kernel", "version": __version__}, "tools": TOOLS}
        return {"jsonrpc": "2.0", "id": msg_id, "result": res_disc}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": []}}
    if method == "resources/templates/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"resourceTemplates": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}}
    if method == "tools/call":
        tname = params.get("name")
        canon_name = TOOL_ALIASES.get(tname, tname) if isinstance(tname, str) else None
        if not isinstance(canon_name, str) or canon_name not in _TOOL_MAP:
            return _rpc_error(msg_id, -32602, f"Unknown or missing tool name: {tname!r}")
        targs = params.get("arguments", {})
        arg_errs = _validate_tool_arguments(tname, targs)
        if arg_errs:
            payload: dict[str, Any] = {"error": "Invalid tool arguments", "details": arg_errs}
            is_err = True
        else:
            try:
                payload = handle_tool_call(tname, targs)
                is_err = "error" in payload
            except Exception as exc:
                payload = {"error": str(exc)}
                is_err = True
        if _check_finite(payload):
            payload = {"error": "Execution produced a non-finite result"}
            is_err = True
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, allow_nan=False)}],
                "isError": is_err,
            },
        }
    return _rpc_error(msg_id, -32601, f"Method not found: {method}")


def process_message(
    msg: Any,
    session: Optional[MCPSessionState] = None,
) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Validate JSON-RPC 2.0 single or `2025-03-26`-gated batch messages."""
    if isinstance(msg, list):
        if not msg:
            return _rpc_error(None, -32600, "Empty JSON-RPC 2.0 batch")
        if len(msg) > MAX_MCP_BATCH_ITEMS:
            return _rpc_error(None, -32600, f"JSON-RPC 2.0 batch exceeds maximum item count ({MAX_MCP_BATCH_ITEMS})")
        if session is None or session.negotiated_protocol is None or not session.initialized_notified:
            return _rpc_error(None, -32600, "JSON-RPC batching requires an initialized `2025-03-26` MCP session")
        if session.negotiated_protocol not in BATCH_ALLOWED_PROTOCOLS:
            return _rpc_error(None, -32600, f"JSON-RPC batching is not supported in negotiated MCP protocol {session.negotiated_protocol}")
        responses: list[dict[str, Any]] = []
        for item in msg:
            r = _process_single_rpc(item, session=session, in_batch=True)
            if r is not None:
                responses.append(r)
        return responses if responses else None
    return _process_single_rpc(msg, session=session, in_batch=False)


# Keep alias for existing internal/test callers
handle_rpc = process_message

import io, re, time

_RFC_HEADER_LINE_RE = re.compile(rb"^[0-9A-Za-z!#$%&'*+.^_`|~-]+[ \t]*:")


class _RawDeadlineByteReader:
    """Read raw OS file descriptors directly when available so timed-out reads never lock CPython's BufferedReader."""

    def __init__(self, buf: Any, *, raw_fd: Optional[int], cancel_join_timeout_s: float = 0.25, text_idle_timeout: Optional[float] = None) -> None:
        self._buf, self._fd, self._eof = buf, raw_fd, False
        fd_reader = _windows_socket_reader(buf) or self._pull_fd
        self._text = _TextStdioPuller(buf, raw_fd, fd_reader, self._exec_buf_op, text_idle_timeout) if isinstance(buf, io.TextIOWrapper) else None
        self._pull = self._text.pull if self._text is not None else fd_reader
        self._stash = bytearray() if self._text is not None else _drain_prebuffered_chain(buf, raw_fd)
        self._cancel_join_s, self._workers, self.cancel_requested = cancel_join_timeout_s, [], False

    def _reap_workers(self) -> None:
        self._workers[:] = [t for t in self._workers if not _reap_deadline_worker(t)]

    @property
    def worker_still_alive(self) -> bool:
        self._reap_workers()
        return any(t.is_alive() for t in self._workers)

    def wait_worker_exit(self, timeout_s: float = 0.25) -> bool:
        end_t = time.perf_counter() + max(0.0, timeout_s)
        for t in list(self._workers):
            _reap_deadline_worker(t, end_t)
        return not self.worker_still_alive

    def _cancel_buf(self):
        self.cancel_requested = True
        return _cancel_stream_chain(self._buf, read_pending=True)

    def _exec_buf_op(self, fn: Callable[[], bytes], timeout_s: Optional[float]) -> tuple[Optional[bytes], bool]:
        self._reap_workers()
        if self._workers:  # A read or its deferred wrapper close still owns the stream.
            return b"", True
        poll_fn = getattr(self._buf, "poll", None)
        if timeout_s is not None and callable(poll_fn) and not poll_fn(timeout_s):
            return b"", True
        caller_t = threading.current_thread()

        def _tracked() -> bytes:
            cur = threading.current_thread()
            if cur is not caller_t:
                self._workers.append(cur)
            return fn()

        res, timed_out = _invoke_deadline(_call_with_deadline, _tracked, timeout_s, cancel_fn=self._cancel_buf, cancel_join_timeout_s=self._cancel_join_s)
        if not timed_out:
            for t in list(self._workers):
                t.join(timeout=0.05)
        self._reap_workers()
        return res, timed_out

    def _pull_fd(self, max_n: int, timeout_s: Optional[float]) -> tuple[bytes, bool]:
        if self._eof or self._fd is None:
            return b"", False
        if timeout_s is not None and timeout_s <= 0:
            return b"", True
        fd = self._fd
        if os.name != "nt" and timeout_s is not None:
            return _posix_ready_read(self._buf, fd, max_n, timeout_s, os.read)
        if os.name == "nt" and (polled := _win_poll_pipe_fd(fd, max_n, timeout_s)) is not None:
            return polled
        cancel = (lambda: _win_cancel_fd_io(fd)) if os.name == "nt" else None
        try:
            chunk, timed_out = _invoke_deadline(_call_with_deadline, lambda: os.read(fd, max_n), timeout_s,
                                               cancel_fn=cancel, cancel_join_timeout_s=self._cancel_join_s)
        except (BlockingIOError, InterruptedError):
            if os.name == "nt":
                raise
            return _posix_ready_read(self._buf, fd, max_n, timeout_s, os.read)
        return chunk or b"", timed_out

    def _take_stash(self, n: int) -> bytes:
        out = bytes(self._stash[:n])
        del self._stash[:n]
        if self._text is not None:
            self._text.consume(len(out))
        return out

    def _run_step(self, op: Callable[[Optional[float]], tuple[Optional[bytes], bool]], deadline: Optional[float]) -> tuple[bytes, bool]:
        rem_t = None if deadline is None else (deadline - time.monotonic())
        if rem_t is not None and rem_t <= 0:
            return b"", True
        chunk, timed_out = op(rem_t)
        if timed_out or (deadline is not None and time.monotonic() > deadline):
            return b"", True
        return chunk or b"", False

    def read_exact(self, n: int, timeout_s: Optional[float], *, lsp_body: bool = False) -> tuple[bytes, bool]:
        if timeout_s is not None and timeout_s <= 0:
            return b"", True
        deadline = (time.monotonic() + timeout_s) if timeout_s is not None else None
        if self._fd is None and self._text is None:
            acc = bytearray()
            while len(acc) < n:
                chunk, timed_out = self._run_step(lambda rt, want=n - len(acc): self._exec_buf_op(lambda: self._buf.read(want), rt), deadline)
                if timed_out:
                    return b"", True
                if not chunk:
                    break
                acc.extend(chunk)
            return bytes(acc), False
        while True:
            if lsp_body and self._text is not None:
                self._text.check_body(n)
            if len(self._stash) >= n or self._eof:
                return self._take_stash(n), False
            chunk, timed_out = self._run_step(lambda rt: self._pull(max(4096, min(65536, n - len(self._stash))), rt), deadline)
            if timed_out:
                return b"", True
            self._eof = not chunk
            self._stash.extend(chunk)

    def readline_capped(self, limit: int, timeout_s: Optional[float]) -> tuple[bytes, bool]:
        if timeout_s is not None and timeout_s <= 0:
            return b"", True
        deadline = (time.monotonic() + timeout_s) if timeout_s is not None else None
        if self._fd is None and self._text is None:
            acc = bytearray()
            rl_fn = getattr(self._buf, "readline", None)
            while len(acc) < limit and not acc.endswith(b"\n"):
                fn = (lambda want=limit - len(acc): rl_fn(want)) if callable(rl_fn) else (lambda: self._buf.read(1))
                part, timed_out = self._run_step(lambda rt, f=fn: self._exec_buf_op(f, rt), deadline)
                if timed_out:
                    return b"", True
                if not part:
                    break
                acc.extend(part)
            return bytes(acc), False
        while True:
            nl_idx = self._stash.find(b"\n")
            if nl_idx != -1 and nl_idx + 1 <= limit:
                return self._take_stash(nl_idx + 1), False
            if len(self._stash) >= limit or self._eof:
                return self._take_stash(limit), False
            chunk, timed_out = self._run_step(lambda rt: self._pull(min(65536, max(4096, limit - len(self._stash))), rt), deadline)
            if timed_out:
                return b"", True
            self._eof = not chunk
            self._stash.extend(chunk)


def _iter_bounded_stdio_frames(stream: Any, *, partial_frame_timeout_s: Optional[float] = None):
    """Yield (payload_str, err_kind, use_lsp_header) with strict 10 MiB frame cap, multi-header LSP support, and stall deadline."""
    try:
        yield from _read_stdio_frames(stream, partial_frame_timeout_s)
    except _TextStdioFrameError as exc:
        yield None, exc.kind, exc.is_lsp


def _read_stdio_frames(stream: Any, partial_frame_timeout_s: Optional[float]):
    buf = stream if isinstance(stream, io.TextIOWrapper) else getattr(stream, "buffer", None)
    if buf is None and (
        isinstance(stream, (io.RawIOBase, io.BufferedIOBase, io.BytesIO))
        or (not isinstance(stream, io.TextIOBase) and getattr(stream, "encoding", None) is None and callable(getattr(stream, "read", None)))
    ):
        buf = stream
    use_timeout = None if isinstance(buf, io.BytesIO) else partial_frame_timeout_s

    if buf is not None:
        reader = _RawDeadlineByteReader(buf, raw_fd=_probe_underlying_fd(buf), text_idle_timeout=use_timeout)

        while True:
            first_b, timed_out = reader.read_exact(1, None)
            if timed_out:
                yield None, "stall_timeout", False
                return
            if not first_b:
                break
            frame_deadline = (time.monotonic() + use_timeout) if use_timeout else None

            def _rem_timeout() -> Optional[float]:
                return None if frame_deadline is None else (frame_deadline - time.monotonic())

            blank_count = 0
            while first_b in (b"\r", b"\n", b" ", b"\t"):
                blank_count += 1
                if blank_count > MAX_BLANK_PREAMBLE_BYTES:
                    yield None, "invalid_header", False
                    first_b = b""
                    break
                first_b, timed_out = reader.read_exact(1, _rem_timeout())
                if timed_out:
                    yield None, "stall_timeout", False
                    return
                if not first_b:
                    return
            if not first_b:
                continue

            unambiguous_json_start = first_b in (b"{", b"[", b'"')
            prefetched_line = first_b
            if not unambiguous_json_start:
                peek_rest, timed_out = reader.readline_capped(MAX_HEADER_LINE_BYTES + 1, _rem_timeout())
                if timed_out:
                    yield None, "stall_timeout", False
                    return
                prefetched_line += peek_rest
                unambiguous_json_start = _RFC_HEADER_LINE_RE.match(prefetched_line) is None

            if unambiguous_json_start:
                line = prefetched_line
                if not line.endswith(b"\n"):
                    rest_line, timed_out = reader.readline_capped(MAX_MCP_FRAME_BYTES + 1, _rem_timeout())
                    if timed_out:
                        yield None, "stall_timeout", False
                        return
                    line += rest_line
                if len(line) > MAX_MCP_FRAME_BYTES or (len(line) == MAX_MCP_FRAME_BYTES and not line.endswith(b"\n")):
                    drained = 0
                    while not line.endswith(b"\n"):
                        more, timed_out = reader.readline_capped(65536, _rem_timeout())
                        if timed_out:
                            yield None, "stall_timeout", False
                            return
                        if not more:
                            break
                        drained += len(more)
                        line = more
                        if drained > MAX_MCP_DRAIN_BYTES:
                            yield None, "oversized", False
                            return
                    yield None, "oversized", False
                    continue
                try:
                    yield line.decode("utf-8", errors="strict"), None, False
                except UnicodeDecodeError:
                    yield None, "invalid_utf8", False
                continue

            if len(prefetched_line) > MAX_HEADER_LINE_BYTES:
                yield None, "invalid_header", True
                return
            if not prefetched_line.endswith(b"\n"):
                yield None, "truncated", True
                return

            header_lines = [prefetched_line]
            hdr_err: Optional[str] = None
            for _ in range(MAX_HEADER_LINES - 1):
                hline, timed_out = reader.readline_capped(MAX_HEADER_LINE_BYTES + 1, _rem_timeout())
                if timed_out:
                    yield None, "stall_timeout", True
                    return
                if not hline:
                    hdr_err = "truncated"
                    break
                if len(hline) > MAX_HEADER_LINE_BYTES:
                    hdr_err = "invalid_header"
                    break
                if hline in (b"\r\n", b"\n"):
                    break
                header_lines.append(hline)
            else:
                hdr_err = "invalid_header"

            if hdr_err is not None:
                yield None, hdr_err, True
                return

            length: Optional[int] = None
            for raw_h in header_lines:
                if b":" not in raw_h:
                    hdr_err = "invalid_header"
                    break
                h_name_b, h_val_b = raw_h.split(b":", 1)
                h_name = h_name_b.strip().lower()
                h_val = h_val_b.strip()
                if not h_name:
                    hdr_err = "invalid_header"
                    break
                if h_name == b"content-length":
                    if length is not None or not h_val.isdigit():
                        hdr_err = "invalid_header"
                        break
                    length = int(h_val)

            if hdr_err is not None or length is None:
                yield None, "invalid_header", True
                continue

            if length < 0 or length > MAX_MCP_FRAME_BYTES:
                if 0 < length <= MAX_MCP_DRAIN_BYTES:
                    _, drain_timed_out = reader.read_exact(length, _rem_timeout(), lsp_body=True)
                    if drain_timed_out:
                        yield None, "stall_timeout", True
                        return
                yield None, "oversized", True
                if length > MAX_MCP_DRAIN_BYTES:
                    return
                continue

            body, body_timed_out = reader.read_exact(length, _rem_timeout(), lsp_body=True)
            if body_timed_out:
                yield None, "stall_timeout", True
                return
            if len(body) < length:
                yield None, "truncated", True
                return
            try:
                yield body.decode("utf-8", errors="strict"), None, True
            except UnicodeDecodeError:
                yield None, "invalid_utf8", True
    else:
        for raw in stream:
            enc_len = len(raw.encode("utf-8", errors="replace"))
            if enc_len > MAX_MCP_FRAME_BYTES:
                yield None, "oversized", False
            else:
                yield raw, None, False


def _write_frame_to(out_stream: Any, resp: Any, *, lsp_framing: bool = False) -> None:
    encoded_str = json.dumps(resp, ensure_ascii=True, allow_nan=False)
    framed = f"Content-Length: {len(encoded_str.encode('ascii'))}\r\n\r\n{encoded_str}" if lsp_framing else (encoded_str + "\n")
    bin_buf = getattr(out_stream, "buffer", None)
    if bin_buf is not None:
        bin_buf.write(framed.encode("utf-8"))
        bin_buf.flush()
    elif isinstance(out_stream, (io.RawIOBase, io.BufferedIOBase, io.BytesIO)):
        out_stream.write(framed.encode("utf-8"))
        out_stream.flush()
    else:
        out_stream.write(framed)
        out_stream.flush()


def _write_frame(resp: Any, *, lsp_framing: bool = False) -> None:
    _write_frame_to(sys.stdout, resp, lsp_framing=lsp_framing)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Invalid non-finite JSON constant: {token}")


def serve_stream(
    in_stream: Any,
    out_stream: Any,
    *,
    partial_frame_timeout_s: Optional[float] = 30.0,
    enforce_session_handshake: bool = False,
) -> int:
    session = MCPSessionState(enforce_handshake=enforce_session_handshake)
    for frame_text, err_kind, is_lsp in _iter_bounded_stdio_frames(in_stream, partial_frame_timeout_s=partial_frame_timeout_s):
        if err_kind == "oversized":
            _write_frame_to(
                out_stream,
                _rpc_error(None, -32600, f"Request frame exceeds maximum transport budget ({MAX_MCP_FRAME_BYTES} bytes)"),
                lsp_framing=is_lsp,
            )
            continue
        if err_kind in ("invalid_utf8", "invalid_header", "truncated", "stall_timeout", "ambiguous_text_length"):
            reason = "unsupported newline-translated text stream: byte length is ambiguous" if err_kind == "ambiguous_text_length" else err_kind
            _write_frame_to(out_stream, _rpc_error(None, -32700, f"Parse error: {reason}"), lsp_framing=is_lsp)
            if err_kind in ("truncated", "stall_timeout", "ambiguous_text_length"):
                return 1
            continue
        line = (frame_text or "").strip()
        if not line:
            continue
        try:
            req = json.loads(line, parse_constant=_reject_json_constant)
            if _check_finite(req):
                raise ValueError("Numeric literal overflowed to non-finite float")
        except (ValueError, RecursionError) as exc:
            resp: Any = _rpc_error(None, -32700, f"Parse error: {exc}")
        else:
            try:
                resp = process_message(req, session=session)
            except Exception:
                req_id = req.get("id") if isinstance(req, dict) and isinstance(req.get("id"), (str, int)) and not isinstance(req.get("id"), bool) else None
                resp = _rpc_error(req_id, -32603, "Internal error")
        if resp is not None:
            _write_frame_to(out_stream, resp, lsp_framing=is_lsp)
    return 0


def main() -> int:
    if sys.platform == "win32":
        for s in (sys.stdin, sys.stdout):
            if s and hasattr(s, "reconfigure"):
                try:
                    s.reconfigure(encoding="utf-8")
                except Exception:
                    pass
    return serve_stream(sys.stdin, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main())
