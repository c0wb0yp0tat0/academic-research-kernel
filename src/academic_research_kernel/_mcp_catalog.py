"""Static JSON Schema catalog, alias map, and argument validators for ARK MCP tools."""
from __future__ import annotations

import collections.abc
from contextlib import ExitStack, contextmanager
import math
import threading
from typing import Any, Callable, Mapping


TOOLS: list[dict[str, Any]] = [
    {
        "name": "research_state_ingest",
        "description": "Atomically ingest research artifacts & lineage edges into SQLite STRICT state.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["items"],
            "properties": {
                "db_path": {"type": "string"},
                "items": {"type": "array", "items": {"type": "object"}},
                "atomic": {"type": "boolean"},
            },
        },
    },
    {
        "name": "research_artifact_ingest",
        "description": "Ingest a single research artifact or v2.4 envelope into SQLite STRICT state.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "db_path": {"type": "string"},
                "artifact_id": {"type": "string", "minLength": 1},
                "kind": {"type": "string", "minLength": 1},
                "payload": {"type": "object"},
                "parents": {"type": "array", "items": {"type": "string"}},
                "relation": {"type": "string"},
                "envelope": {"type": "object"},
                "dry_run": {"type": "boolean"},
                "state": {"type": "object"},
                "bindings": {"type": "object"},
                "receipts": {"type": "object"},
                "content_payloads": {"type": "object"},
                "execution_id": {"type": "string", "minLength": 1},
                "require_kernel_execution": {"type": "boolean"},
            },
        },
    },
    {
        "name": "research_artifact_validate",
        "description": "Validate a research artifact or v2.4 envelope against canonical JSON schemas and kind invariants.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "db_path": {"type": "string"},
                "artifact_id": {"type": "string"},
                "kind": {"type": "string"},
                "payload": {"type": "object"},
                "schema_name": {"type": "string"},
                "envelope": {"type": "object"},
                "state": {"type": "object"},
                "bindings": {"type": "object"},
                "receipts": {"type": "object"},
                "content_payloads": {"type": "object"},
                "execution_id": {"type": "string", "minLength": 1},
                "require_kernel_execution": {"type": "boolean"},
            },
        },
    },
    {
        "name": "research_receipt_verify",
        "description": "Verify canonical SHA-256 digest and claim/lineage integrity of an artifact payload or ReceiptRef.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "payload": {"type": "object"},
                "expected_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
                "receipt_ref": {"type": "object"},
                "receipt_payload": {"type": "object"},
                "content_payloads": {"type": "object"},
            },
        },
    },
    {
        "name": "research_lineage_trace",
        "description": "Trace transitive ancestor artifacts via SQLite recursive CTE or an inline lineage_graph.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "db_path": {"type": "string"},
                "artifact_id": {"type": "string", "minLength": 1},
                "target_entity_id": {"type": "string", "minLength": 1},
                "target_id": {"type": "string", "minLength": 1},
                "lineage_graph": {"type": "object"},
                "lineage": {"type": "object"},
            },
        },
    },
    {
        "name": "claim_evidence_add",
        "description": "Register an immutable scholarly claim with supporting/contradicting artifact anchors.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["claim_id", "claim_text"],
            "properties": {
                "db_path": {"type": "string"},
                "claim_id": {"type": "string", "minLength": 1},
                "claim_text": {"type": "string", "minLength": 1},
                "status": {"type": "string"},
                "evidence": {"type": "array", "items": {"anyOf": [{"type": "array"}, {"type": "object"}]}},
                "depends_on": {"type": "array", "items": {"type": "string"}},
                "relations": {"type": "array", "items": {"type": "object"}},
                "metadata": {"type": "object"},
            },
        },
    },
    {
        "name": "claim_evidence_validate",
        "description": "Validate a ClaimEvidenceGraph JSON document against canonical schema and anchor rules.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "db_path": {"type": "string"},
                "ceg": {"type": "object"},
                "graph": {"type": "object"},
                "receipts": {"type": "object"},
                "content_payloads": {"type": "object"},
                "strict_provenance": {"type": "boolean"},
            },
        },
    },
    {
        "name": "claim_evidence_trace",
        "description": "Export or trace claim support/contestation status from SQLite state or an inline graph.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "db_path": {"type": "string"},
                "claim_id": {"type": "string"},
                "graph": {"type": "object"},
                "ceg": {"type": "object"},
                "receipts": {"type": "object"},
                "content_payloads": {"type": "object"},
            },
        },
    },
    {
        "name": "decision_record",
        "description": "Append an immutable research decision or negative result (enforces E405/E406 basis rule).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["decision_id", "title"],
            "properties": {
                "db_path": {"type": "string"},
                "decision_id": {"type": "string", "minLength": 1},
                "title": {"type": "string", "minLength": 1},
                "entry_kind": {"type": "string"},
                "action": {"type": "string"},
                "verdict": {"type": "string"},
                "basis_decision_id": {"type": "string"},
                "artifact_id": {"type": "string"},
                "initial_state": {"type": "string"},
                "metadata": {"type": "object"},
            },
        },
    },
    {
        "name": "decision_transition",
        "description": "Append an acyclic prune/reopen state event to a recorded decision.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["decision_id", "new_state", "reason"],
            "properties": {
                "db_path": {"type": "string"},
                "decision_id": {"type": "string", "minLength": 1},
                "new_state": {"type": "string"},
                "reason": {"type": "string"},
                "superseded_by_id": {"type": "string"},
                "verdict_override": {"type": "string"},
            },
        },
    },
    {
        "name": "decision_ledger_validate",
        "description": "Validate a decision-ledger receipt JSON object against canonical schema.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "db_path": {"type": "string"},
                "ledger": {"type": "object"},
                "receipts": {"type": "object"},
                "content_payloads": {"type": "object"},
            },
        },
    },
    {
        "name": "decision_trace",
        "description": "Read immutable decision record and chronological event history from SQLite state or an inline ledger.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["decision_id"],
            "properties": {
                "db_path": {"type": "string"},
                "decision_id": {"type": "string", "minLength": 1},
                "ledger": {"type": "object"},
                "receipts": {"type": "object"},
                "content_payloads": {"type": "object"},
            },
        },
    },
    {
        "name": "research_object_resolve",
        "description": "Resolve scholarly work metadata records using the 5-state deterministic identity resolver.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "records": {"type": "array", "items": {"type": "object"}},
                "record": {"type": "object"},
            },
        },
    },
    {
        "name": "academic_recompute_statistics",
        "description": "Recompute t/F/chi2/z p-values, Cohen's d, OR/RR, CI consistency, SD bounds, df, or power.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "db_path": {"type": "string"},
                "kind": {"type": "string"},
                "params": {"type": "object"},
                "t_stat": {"type": "number"},
                "df": {"type": "number"},
                "p_value": {"type": "number"},
                "p_value_literal": {"type": "string"},
                "p_value_decimals": {"type": "integer"},
                "p_operator": {"type": "string", "enum": ["=", "==", "<", "<=", ">", ">="]},
                "stat_literal": {"type": "string"},
                "stat_decimals": {"type": "integer"},
                "f_stat": {"type": "number"},
                "df1": {"type": "number"},
                "df2": {"type": "number"},
                "chi2_stat": {"type": "number"},
                "chi2_df": {"type": "number"},
                "beta": {"type": "number"},
                "se": {"type": "number"},
                "z_value": {"type": "number"},
                "ci_estimate": {"type": "number"},
                "ci_lower": {"type": "number"},
                "ci_upper": {"type": "number"},
                "ci_level": {"type": "number"},
                "ci_log_scale": {"type": "boolean"},
                "ci_method": {"type": "string"},
                "cell_a": {"type": "integer"},
                "cell_b": {"type": "integer"},
                "cell_c": {"type": "integer"},
                "cell_d": {"type": "integer"},
                "mean1": {"type": "number"},
                "sd1": {"type": "number"},
                "n1": {"type": "integer"},
                "mean2": {"type": "number"},
                "sd2": {"type": "number"},
                "n2": {"type": "integer"},
                "check_sd": {"type": "number"},
                "scale_min": {"type": "number"},
                "scale_max": {"type": "number"},
                "sample_n": {"type": "integer"},
                "sample_df": {"type": "number"},
                "reported_n": {"type": "integer"},
                "df_kind": {"type": "string"},
                "n_params": {"type": "integer"},
                "effect_size_d": {"type": "number"},
                "power_n1": {"type": "integer"},
                "power_n2": {"type": "integer"},
                "target_power": {"type": "number"},
                "sample_ratio": {"type": "number"},
                "alpha": {"type": "number"},
            },
        },
    },
    {
        "name": "academic_check_percentage",
        "description": "GRIM-style integer numerator/denominator consistency check for reported percentages.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["count", "percent"],
            "properties": {
                "db_path": {"type": "string"},
                "count": {"type": "integer"},
                "percent": {"type": ["number", "string"]},
                "sample_size": {"type": "integer"},
                "n": {"type": "integer"},
                "denominator": {"type": "integer"},
                "decimals": {"type": "integer"},
            },
        },
    },
    {
        "name": "academic_table_forensics",
        "description": "Audit partition conservation, constant-offset ablation deltas, and storage/bandwidth bounds.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "db_path": {"type": "string"},
                "partition": {"type": "object"},
                "ablation_matrix": {"type": ["object", "array"]},
                "ablation_baseline_col": {"type": "integer"},
                "ablation_min_rows": {"type": "integer"},
                "ablation_tol": {"type": "number"},
                "storage_bandwidth": {"type": "object"},
            },
        },
    },
    {
        "name": "academic_meta_analyze",
        "description": "Run fixed-effect and DerSimonian-Laird random-effects meta-analysis with LOO and Egger/trim-and-fill.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["studies"],
            "properties": {
                "studies": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "required": ["yi", "vi"],
                        "properties": {
                            "yi": {"type": "number"},
                            "vi": {"type": "number"},
                            "study_id": {"type": "string"},
                            "subgroup": {"type": "string"},
                            "moderator": {"type": "number"},
                        },
                    },
                }
            },
        },
    },
    {
        "name": "academic_verify_source",
        "description": "Normalize DOI/arXiv/PMID/OpenAlex ID or compare OpenAlex and Crossref work records.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["identifier"],
            "properties": {
                "db_path": {"type": "string"},
                "identifier": {"type": "string"},
                "live": {"type": "boolean"},
                "offline": {"type": "boolean"},
                "normalize_only": {"type": "boolean"},
                "openalex": {"type": "object"},
                "openalex_record": {"type": "object"},
                "crossref": {"type": "object"},
                "crossref_record": {"type": "object"},
                "cited_title": {"type": "string"},
                "cited_authors": {"type": "array", "items": {"type": "string"}},
                "cited_authors_et_al": {"type": "boolean"},
                "cited_year": {"type": "integer"},
                "cited_venue": {"type": "string"},
            },
        },
    },
    {
        "name": "academic_openreview_audit",
        "description": "Audit OpenReview forum notes, mirror records, or venue-level rating distributions.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "forum_id": {"type": "string"},
                "notes": {"type": ["array", "object"]},
                "venue_records": {"type": "array", "items": {"type": "object"}},
                "topic_regex": {"type": "string"},
            },
        },
    },
    {
        "name": "academic_double_blind_sanitize",
        "description": "Scan manuscript file or directory for double-blind anonymity leaks (redacted public output).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "target": {"type": "string"},
                "target_path": {"type": "string"},
                "forbidden_tokens": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "academic_pre_submission_lint",
        "description": "Check TeX bundle for missing includes/refs/bibs, layout tampering, page limits, and blind leaks.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "tex": {"type": "string"},
                "tex_path": {"type": "string"},
                "venue": {"type": "string"},
                "phase": {"type": "string"},
                "contribution_type": {"type": "string"},
                "double_blind": {"type": "boolean"},
                "pdf_path": {"type": "string"},
                "ceg_path": {"type": "string"},
                "require_ceg_binding": {"type": "boolean"},
                "check_academic_style": {"type": "boolean"},
            },
        },
    },
    {
        "name": "academic_retraction_watch",
        "description": "Check DOI retraction/correction deltas backed by SQLite WAL state with CAS ordering.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["dois"],
            "properties": {
                "dois": {"type": "array", "items": {"type": "string"}},
                "db_path": {"type": "string"},
                "live": {"type": "boolean"},
            },
        },
    },
    {
        "name": "academic_scfabric_hardware_probe",
        "description": "Probe local CPU/GPU accelerators, numerical library versions, and optional ComputeReceipt benchmark.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "emit_receipt": {"type": "boolean"},
                "measure_candidates": {"type": "boolean"},
                "operation": {"type": "string"},
                "scale": {"type": "string", "enum": ["small", "medium", "large"]},
                "dtype": {"type": "string", "enum": ["float32", "float64"]},
            },
        },
    },
    {
        "name": "academic_cross_review",
        "description": "Run deterministic multi-model sparse deliberation clustering, anonymous challenge planning, and minority-protected synthesis.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["findings_by_model"],
            "properties": {
                "findings_by_model": {"type": "object"},
                "mode": {"type": "string", "enum": ["economy", "standard", "audit"]},
                "challenge_replies": {
                    "type": "object",
                    "description": "Map of challenge_id -> {'text': str, 'bundle_sha256': 64-hex, 'run_id'?: str, 'task_sha256'?: str}",
                    "additionalProperties": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["bundle_sha256"],
                        "properties": {
                            "text": {"type": "string"},
                            "reply": {"type": "string"},
                            "bundle_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                            "run_id": {"type": "string"},
                            "task_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                        },
                    },
                },
                "base_dir": {"type": "string"},
            },
        },
    },
]

_TOOL_MAP: dict[str, dict[str, Any]] = {t["name"]: t for t in TOOLS}


def _check_finite(value: Any, path: str = "$") -> list[str]:
    if isinstance(value, float):
        if not math.isfinite(value):
            return [f"{path}: non-finite number {value!r} is not allowed"]
        return []
    if isinstance(value, collections.abc.Mapping):
        errs: list[str] = []
        for k, v in value.items():
            errs.extend(_check_finite(v, f"{path}.{k}"))
        return errs
    if isinstance(value, (list, tuple)):
        errs = []
        for idx, item in enumerate(value):
            errs.extend(_check_finite(item, f"{path}[{idx}]"))
        return errs
    return []


TOOL_ALIASES: Mapping[str, str] = {
    "academic_recompute_stat": "academic_recompute_statistics",
    "verify_statistical_consistency": "academic_recompute_statistics",
    "run_meta_analysis": "academic_meta_analyze",
    "academic_sanitize_double_blind": "academic_double_blind_sanitize",
    "audit_anonymity": "academic_double_blind_sanitize",
    "lint_manuscript": "academic_pre_submission_lint",
    "academic_resolve_work_identity": "research_object_resolve",
    "resolve_work_identity": "research_object_resolve",
    "research_claim_register": "claim_evidence_add",
    "academic_compute_probe": "academic_scfabric_hardware_probe",
    "cross_review_deliberate": "academic_cross_review",
}


def _validate_tool_arguments(name: str, arguments: Any) -> list[str]:
    if not isinstance(arguments, dict):
        return ["Tool arguments must be a JSON object"]
    errs = _check_finite(arguments)
    if errs:
        return errs
    canon = TOOL_ALIASES.get(name, name)
    spec = _TOOL_MAP.get(canon)
    if spec is None:
        return [f"Unknown tool: {name}"]
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(spec["inputSchema"])
    for err in validator.iter_errors(arguments):
        loc = ".".join(str(p) for p in err.path) or "<arguments>"
        errs.append(f"{loc}: {err.message}")
    return errs


def _win_cancel_fd_io(fd: int) -> None:
    import os
    if os.name != "nt":
        return
    try:
        import ctypes
        import msvcrt

        h = msvcrt.get_osfhandle(fd)
        ctypes.WinDLL("kernel32", use_last_error=True).CancelIoEx(ctypes.c_void_p(h), None)
    except Exception:
        pass


def _win_poll_pipe_fd(fd: int, max_n: int, timeout_s: float | None) -> tuple[bytes, bool] | None:
    """Non-blocking Windows named/anonymous pipe poll via PeekNamedPipe (zero background threads)."""
    import os
    if os.name != "nt":
        return None
    try:
        import ctypes
        import msvcrt
        import time as _t

        h = msvcrt.get_osfhandle(fd)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        avail = ctypes.c_uint32(0)
        end_t = None if timeout_s is None else (_t.perf_counter() + max(0.0, timeout_s))
        while True:
            ok = k32.PeekNamedPipe(ctypes.c_void_p(h), None, 0, None, ctypes.byref(avail), None)
            if not ok:
                err = ctypes.get_last_error()
                if err in (109, 233):  # ERROR_BROKEN_PIPE / ERROR_PIPE_NOT_CONNECTED -> EOF
                    return b"", False
                return None  # Not a pipe handle; caller falls back to cancellable deadline thread
            if avail.value > 0:
                try:
                    return os.read(fd, min(max_n, int(avail.value))), False
                except BlockingIOError:
                    pass
            if end_t is None:
                _t.sleep(0.005)
                continue
            rem = end_t - _t.perf_counter()
            if rem <= 0:
                return b"", True
            _t.sleep(min(0.005, rem))
    except Exception:
        return None


class _DeadlineWorker(threading.Thread):
    def __init__(self, target: Callable[[], None]) -> None:
        super().__init__(target=target, daemon=True)
        self.cleanup: tuple[threading.Thread, threading.Event] | None = None

    def finish_after_exit(self, finish: Callable[[], None]) -> None:
        done = threading.Event()

        def close_after_read() -> None:
            self.join()
            try:
                finish()
            except (OSError, ValueError):
                pass  # A cooperating raw layer may already have closed the wrapper.
            finally:
                done.set()

        # The timeout path transfers sole ownership of the callback to this
        # thread. Status queries only observe completion and never run user code.
        closer = threading.Thread(target=close_after_read, daemon=True)
        self.cleanup = closer, done
        closer.start()


def _reap_deadline_worker(worker: threading.Thread, deadline: float | None = None) -> bool:
    import time

    if deadline is not None and worker.is_alive():
        worker.join(max(0.0, deadline - time.perf_counter()))
    if worker.is_alive():
        return False
    if isinstance(worker, _DeadlineWorker) and worker.cleanup is not None:
        closer, done = worker.cleanup
        if deadline is not None and closer is not threading.current_thread():
            done.wait(max(0.0, deadline - time.perf_counter()))
        return done.is_set()
    return True


def _call_with_deadline(
    fn: Any,
    timeout_s: float | None,
    cancel_fn: Any = None,
    *,
    cancel_join_timeout_s: float = 0.30,
    thread_sink: list[Any] | None = None,
) -> tuple[bytes | None, bool]:
    import queue
    import time

    if timeout_s is None:
        return fn(), False
    if timeout_s <= 0:
        return None, True
    q: queue.Queue[tuple[bytes | None, BaseException | None]] = queue.Queue(maxsize=1)

    def _worker() -> None:
        try:
            q.put((fn(), None))
        except BaseException as exc:  # pragma: no cover
            q.put((None, exc))

    t = _DeadlineWorker(_worker)
    if thread_sink is not None:
        thread_sink.append(t)
    deadline = time.monotonic() + timeout_s
    t.start()
    try:
        data, err = q.get(timeout=max(0.0, deadline - time.monotonic()))
    except queue.Empty:
        pass
    else:
        if time.monotonic() <= deadline:
            if err is not None:
                raise err
            return data, False
    # Completion and timeout can race; a late result is never a successful read.
    cleanup_deadline = time.perf_counter() + max(0.0, cancel_join_timeout_s)
    finish = None
    if callable(cancel_fn):
        try:
            finish = cancel_fn()
        except Exception:
            pass
    if callable(finish):
        t.finish_after_exit(finish)
    _reap_deadline_worker(t, cleanup_deadline)
    return None, True


def _invoke_deadline(
    deadline_fn: Any,
    fn: Any,
    timeout_s: float | None,
    *,
    cancel_fn: Any = None,
    cancel_join_timeout_s: float = 0.25,
) -> tuple[bytes | None, bool]:
    if deadline_fn is _call_with_deadline:
        return deadline_fn(fn, timeout_s, cancel_fn=cancel_fn, cancel_join_timeout_s=cancel_join_timeout_s)
    try:
        return deadline_fn(fn, timeout_s, cancel_fn=cancel_fn, cancel_join_timeout_s=cancel_join_timeout_s)
    except TypeError:
        return deadline_fn(fn, timeout_s, cancel_fn)


def _probe_underlying_fd(buf: Any) -> int | None:
    import io

    seen: set[int] = set()
    cur = buf
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, io.BytesIO):
            return None
        try:
            fd = cur.fileno()
            if isinstance(fd, int) and fd >= 0:
                return fd
        except (AttributeError, OSError, ValueError):
            pass
        nxt = None
        for attr in ("raw", "buffer", "_stream", "stream", "_raw"):
            cand = getattr(cur, attr, None)
            if cand is not None and cand is not cur:
                nxt = cand
                break
        cur = nxt
    return None


@contextmanager
def _override_stream_method(stream: Any, name: str, method: Any):
    # The stdlib calls these public methods dynamically. Restore an existing
    # instance override as well as the usual class method on exit.
    attrs = vars(stream)
    had_override, old = name in attrs, attrs.get(name)
    setattr(stream, name, method)
    try:
        yield
    finally:
        if had_override:
            setattr(stream, name, old)
        else:
            delattr(stream, name)


def _stdio_layers(stream, *, stop_at_raw=True):
    import io

    seen = set()
    while stream is not None and id(stream) not in seen:
        yield stream
        if stop_at_raw and isinstance(stream, io.RawIOBase):
            break
        seen.add(id(stream))
        stream = next((s for key in ("raw", "buffer", "_stream", "stream", "_raw")
                       if (s := getattr(stream, key, None)) is not None and s is not stream), None)


def _posix_ready_read(stream, fd, size, timeout, read):
    """Wait for a readable descriptor without changing its blocking or inheritance flags."""
    if timeout is None:  # First byte on an O_NONBLOCK descriptor (including SocketIO).
        for raw in _stdio_layers(stream):
            gettimeout = getattr(raw, "gettimeout", None) or getattr(getattr(raw, "_sock", None), "gettimeout", None)
            if callable(gettimeout):
                # Zero selects nonblocking I/O. It imposes no protocol idle deadline.
                timeout = gettimeout() or None
                break
    return _read_when_ready(fd, size, timeout, read)


def _read_when_ready(fd, size, timeout, read):
    import os
    import select
    import time

    end = None if timeout is None else time.monotonic() + timeout
    poller = select.poll() if os.name == "posix" and hasattr(select, "poll") else None
    if poller is not None:
        poller.register(fd, select.POLLIN | select.POLLPRI)
    max_wait_s = ((1 << 31) - 1) / 1000  # poll(2) accepts a signed int in milliseconds.
    while True:
        wait_s = None if end is None else min(max_wait_s, max(0.0, end - time.monotonic()))
        try:
            if poller is not None:
                # HUP/ERR/NVAL are reported without registration. Let read
                # distinguish them from data, including clean EOF on HUP.
                ready = poller.poll(None if wait_s is None else math.ceil(wait_s * 1000))
            else:
                ready = select.select([fd], [], [], wait_s)[0]
            if ready:
                chunk = read(fd, size)
                if chunk is not None:  # SocketIO uses None for a nonblocking read that would wait.
                    return chunk, False
            if end is not None and time.monotonic() >= end:
                return b"", True
        except (BlockingIOError, InterruptedError):
            if end is not None and time.monotonic() >= end:
                return b"", True


def _windows_socket_reader(stream):
    # Winsock handles aren't CRT descriptors. Keep the caller's socket and
    # its blocking/inheritability flags intact, including at EOF.
    import os
    if os.name == "nt":
        from socket import SocketIO
        for raw in _stdio_layers(stream):
            if isinstance(raw, SocketIO):
                def pull(size, timeout):
                    if timeout is None:
                        timeout = raw._sock.gettimeout() or None
                    return _read_when_ready(raw, size, timeout, lambda sock, n: sock.read(n))
                return pull
    return None


def _drain_prebuffered_chain(buf: Any, raw_fd: int | None) -> bytearray:
    """Take queued binary bytes in order without touching the fd or pipe mode."""
    import io

    out = bytearray()
    if raw_fd is None:
        return out
    layers = list(_stdio_layers(buf))
    chain = [s for s in layers if isinstance(s, (io.BufferedReader, io.BufferedRandom))]
    raw = layers[-1] if layers else None
    if not chain or not isinstance(raw, io.RawIOBase) or raw.fileno() != raw_fd:
        return out
    # BufferedReader does not cache EOF. Expose only the existing queues;
    # restore all methods, including instance overrides, even if a peek fails.
    with ExitStack() as stack:
        for name, eof in (("readinto", 0), ("read", b""), ("read1", b"")):
            if callable(getattr(raw, name, None)):
                stack.enter_context(_override_stream_method(raw, name, lambda *_, value=eof: value))
        for layer in chain:
            while queued := layer.peek(1):
                out.extend(layer.read(len(queued)))
    return out


class _TextStdioFrameError(Exception):
    def __init__(self, kind: str, *, is_lsp: bool = False) -> None:
        self.kind, self.is_lsp = kind, is_lsp


class _TextReadBoundary(Exception):
    """Stop decoding without reporting a false EOF to TextIOWrapper."""


def _translates_newlines(stream, decoder):
    import io

    if not isinstance(decoder, io.IncrementalNewlineDecoder):
        for key in ("_newline", "newline"):
            if hasattr(stream, key):
                return getattr(stream, key) is None
        return decoder is None  # Unknown wrapper: don't assume lossless reads.
    # getstate/setstate preserve pending bytes and CR, but *not* the public
    # newlines history. Probe from a clean decoder, then restore both.
    state, seen = decoder.getstate(), decoder.newlines
    try:
        decoder.reset()
        return decoder.decode("\r\n".encode(stream.encoding)) == "\n"
    finally:
        decoder.reset()
        if seen:
            endings = (seen,) if isinstance(seen, str) else seen
            decoder.decode("".join(nl + "x" for nl in endings).encode(stream.encoding))
        decoder.setstate(state)


class _TextStdioPuller:
    """Recover decoded read-ahead, then hand off to the exact byte stream."""

    def __init__(self, stream: Any, raw_fd: int | None, pull_fd: Any, exec_op: Any, idle_timeout: float | None) -> None:
        import codecs
        import gc
        import io
        from collections import deque

        self.stream, self.idle_timeout, self.exec_op = stream, idle_timeout, exec_op
        self.buffer = stream.buffer
        self.method = "read1" if hasattr(self.buffer, "read1") else "read"
        self.memory_read = getattr(self.buffer, self.method)
        self.pull_fd = pull_fd if raw_fd is not None else None
        self.queued = _drain_prebuffered_chain(self.buffer, raw_fd)
        self.synchronized = self.binary = self.literal_cr = False
        # CPython traverses the decoder retained by TextIOWrapper. Its
        # read-only state tells an idle pipe from one already holding a UTF-8
        # tail or a pending CR, without flushing it with a synthetic EOF.
        refs = gc.get_referents(stream)
        self.decoder = next((ref for ref in refs if isinstance(ref, (io.IncrementalNewlineDecoder, codecs.IncrementalDecoder))), None)
        self.translates_newlines = _translates_newlines(stream, self.decoder)
        # On CPython, decoded read-ahead is itself a visited string. A clean
        # decoder *alone* does not imply the decoded queue is empty. Remove
        # only the two configuration references (not every equal string).
        import sys
        if sys.implementation.name == "cpython" and self.decoder is not None and self.decoder.getstate() == (b"", 0):
            strings = [s for s in refs if isinstance(s, str) and s]
            for config in (stream.encoding, stream.errors):
                if config not in strings:
                    break
                strings.remove(config)
            else:
                self.binary = not strings  # Otherwise use the non-reading boundary probe below.
        self.can_roundtrip = codecs.lookup(stream.encoding).name == "utf-8" and stream.errors in ("strict", "surrogateescape", "surrogatepass")
        self.text_end = self.consumed = 0
        self.ambiguous_lf: deque[int] = deque()

    def _raw(self, size: int, timeout: float | None) -> tuple[bytes, bool]:
        if self.queued:
            chunk = bytes(self.queued[:size])
            del self.queued[:size]
            return chunk, False
        if self.pull_fd is None:
            return self.exec_op(lambda: self.memory_read(size), timeout)
        return self.pull_fd(size, timeout)

    def consume(self, size: int) -> None:
        self.consumed += size
        while self.ambiguous_lf and self.ambiguous_lf[0] < self.consumed:
            self.ambiguous_lf.popleft()

    def check_body(self, size: int) -> None:
        if not self.literal_cr and self.ambiguous_lf and self.ambiguous_lf[0] < self.consumed + size:
            # Header delimiters and JSONL do not encode a byte length. For an
            # LSP body, guessing the width of a translated LF could swallow
            # the next frame. Stop rather than resynchronize on a guess.
            raise _TextStdioFrameError("ambiguous_text_length", is_lsp=True)

    def pull(self, size: int, timeout: float | None) -> tuple[bytes, bool]:
        import time

        if self.binary:
            return self._raw(size, timeout)
        deadline = None if timeout is None else time.monotonic() + timeout
        out = bytearray()
        timed_out = False

        def remaining() -> float | None:
            return None if deadline is None else deadline - time.monotonic()

        def feed(_: int = -1) -> bytes:
            nonlocal deadline, timed_out
            pending = self.decoder.getstate() != (b"", 0) if self.decoder is not None else None
            if pending is False or (pending is None and self.synchronized):
                self.binary = True
            if self.binary or out:
                raise _TextReadBoundary
            if pending and deadline is None and self.idle_timeout:
                deadline = time.monotonic() + self.idle_timeout
            chunk, timed_out = self._raw(1, remaining())
            if timed_out:
                raise _TextReadBoundary
            if chunk and deadline is None and self.idle_timeout:
                deadline = time.monotonic() + self.idle_timeout
            # If the decoder isn't exposed, a successfully decoded ASCII byte
            # other than CR still proves a synchronization point for UTF-8.
            self.synchronized = bool(chunk and chunk[0] < 128 and chunk != b"\r")
            return chunk

        try:
            with _override_stream_method(self.buffer, self.method, feed):
                while len(out) < size:
                    char = self.stream.read(1)
                    if not char:
                        break
                    if not self.can_roundtrip:
                        raise _TextStdioFrameError("invalid_utf8")
                    if char == "\r":
                        self.literal_cr = True
                    if self.translates_newlines and char == "\n" and not self.literal_cr:
                        types = self.stream.newlines
                        if types in ("\r", "\r\n") or (isinstance(types, tuple) and any("\r" in kind for kind in types)):
                            self.ambiguous_lf.append(self.text_end + len(out))
                    out.extend(char.encode("utf-8", errors=self.stream.errors))
        except _TextReadBoundary:
            pass
        except UnicodeError as exc:
            raise _TextStdioFrameError("invalid_utf8") from exc
        self.text_end += len(out)
        if self.binary and not out:
            return self._raw(size, remaining())
        return bytes(out), timed_out


def _cancel_stream_chain(buf: Any, *, read_pending: bool = False):
    """Close an idle chain normally; interrupt a pending read below its buffer lock."""
    import sys

    chain = list(_stdio_layers(buf, stop_at_raw=False))
    for layer in chain:
        for name in ("cancel_read", "cancel", "abort"):
            hook = getattr(layer, name, None)
            if callable(hook):
                hook()
                return None
    protected = {id(layer) for base in (sys.stdin, sys.__stdin__) for layer in _stdio_layers(base, stop_at_raw=False)}
    if any(id(layer) in protected for layer in chain):
        return None
    closable = [layer for layer in chain if callable(getattr(layer, "close", None))]
    if closable:
        outer, raw = closable[0], closable[-1]
        if not read_pending:
            outer.close()  # No reader owns the chain; let the outer layer delegate.
            return None
        raw.close()  # BufferedReader may still hold its mutex inside raw.readinto().
        if outer is not raw and getattr(raw, "closed", True):
            # A close that *only* signals cancellation must not be invoked twice.
            return outer.close  # Called after the worker has exited.
    return None
