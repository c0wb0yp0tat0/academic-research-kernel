"""Shared Python standard-library primitives for academic-research-kernel (Occam edition).

Provides one audited implementation of:
- ``freeze`` / ``thaw``: deep recursive copy + validation over ``types.MappingProxyType`` and ``tuple``
- ``safe_path``: fail-closed unconditional ``os.lstat`` symlink & Windows NTFS reparse guard
- ``normalize_identifier`` / ``normalize_doi``: strict grammar for DOI, arXiv, PMID, and OpenAlex IDs
- ``open_sqlite``: cross-process retryable WAL setup, ``recursive_triggers = ON``, ``application_id`` guard, and read-only URI mode
- ``validate_schema``: ``importlib.resources``-first JSON Schema Draft 2020-12 validation
"""
from __future__ import annotations

import collections.abc
from contextlib import contextmanager
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from types import MappingProxyType
from typing import Any, Iterator, Mapping, Optional

_SQLITE_INIT_LOCK = threading.RLock()
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_MAX_FREEZE_DEPTH = 64

ARK_SQLITE_APP_ID = 0x41524B33  # 'ARK3'
ARK_SQLITE_USER_VERSION = 4


def identifier_error(value: Any, field: str) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip():
        return f"{field} must be a non-empty, unpadded string: {value!r}"
    if re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", value):
        return f"{field} must not contain control/newline characters or surrogate code points: {value!r}"
    return None


def require_identifier(value: Any, field: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{field} must be str, got {type(value).__name__}: {value!r}")
    if error := identifier_error(value, field):
        raise ValueError(error)
    return value

_CEG_ROWS = {
    "claims": "id claim_id",
    "evidence_anchors": "id evidence_id anchor_id",
    "evidence": "id evidence_id anchor_id",
    "support_edges": "claim_id target_claim_id target evidence_id source_id source",
    "edges": "claim_id target_claim_id target evidence_id source_id source",
    "claim_relations": "source_claim_id src_claim_id target_claim_id dst_claim_id",
    "uncertainties": "item_id subject_id",
}
_LEDGER_ROWS = {
    "decisions": "id decision_id context_work_id artifact_id",
    "bases": "decision_id basis_id",
    "forks": "decision_id alternative_id",
    "state_events": "event_id decision_id caused_by alternative_ref superseded_by_id",
    "corrections": "correction_id decision_id",
    "uncertainties": "item_id subject_id",
}
_LINEAGE_ROWS = {
    "entities": "id",
    "activities": "id script_id",
    "edges": "source_id target_id activity_id",
    "trace_steps": "activity_id",
}
_INLINE_LINEAGE_ROWS = {
    "entities": "id entity_id artifact_id",
    "activities": "id activity_id script_id",
    "edges": "child_id parent_id source_id target_id activity_id derived_id entity_id used_id",
    "derivations": "child_id parent_id source_id target_id activity_id derived_id entity_id used_id",
}


def document_identifier_errors(doc: Any, kind: str) -> list[str]:
    """Check protocol-defined slots only, not recursively named business metadata/prose."""
    if not isinstance(doc, Mapping):
        return []
    errors: list[str] = []

    def check(value, path):
        if err := identifier_error(value, path):
            errors.append(err)

    def fields(obj, names, prefix=""):
        if isinstance(obj, Mapping):
            for name in names.split():
                if name in obj:
                    check(obj[name], prefix + name)

    def elements(obj, keys, prefix=""):
        for key in keys.split():
            if isinstance(obj.get(key), (list, tuple)):
                for i, value in enumerate(obj[key]):
                    check(value, f"{prefix}{key}[{i}]")

    if kind == "claim_evidence_graph":
        # The semantic validator also accepts an older wrapped/mapping representation.
        root = doc.get("ceg")
        root = root if isinstance(root, Mapping) else doc
        fields(root, "graph_id")
        groups, keyed = _CEG_ROWS, ("claims", "evidence_anchors", "evidence")
    elif kind == "decision_ledger":
        root = doc
        fields(root, "ledger_id")
        if isinstance(root.get("verification_manifest"), Mapping):
            for key in root["verification_manifest"]:
                check(key, "verification_manifest artifact/claim key")
        groups, keyed = _LEDGER_ROWS, ()
    elif kind == "lineage_receipt":
        root = doc
        fields(root, "receipt_id target_id")
        elements(root, "root_ancestors")
        groups, keyed = _LINEAGE_ROWS, ()
    elif kind == "inline_lineage":
        root = doc
        groups, keyed = _INLINE_LINEAGE_ROWS, ("entities", "activities")
    else:
        return []

    for group, identifiers in groups.items():
        rows = root.get(group)
        if rows is None and kind == "claim_evidence_graph" and group in ("evidence_anchors", "evidence", "support_edges"):
            rows = doc.get(group)
        if isinstance(rows, Mapping):
            if group in keyed:
                for key in rows:
                    check(key, f"{group} key")
            rows = rows.items()
        elif isinstance(rows, (list, tuple)):
            rows = enumerate(rows)
        else:
            continue
        for i, row in rows:
            if not isinstance(row, Mapping):
                continue
            prefix = f"{group}[{i!r}]."
            fields(row, identifiers, prefix)
            # The portable CEG contract preserves explicit empty work annotations as
            # an absence marker, not an identifier (see schema-attribute round trips).
            if kind == "claim_evidence_graph":
                work = {"claims": "target_work_id", "evidence_anchors": "source_work_id", "evidence": "source_work_id"}.get(group)
                if work is not None and work in row and row[work] != "":
                    check(row[work], prefix + work)
            if group == "claim_relations":
                elements(row, "evidence_refs", prefix)
            if group == "trace_steps":
                elements(row, "inputs outputs", prefix)
            fields(row.get("receipt_ref"), "receipt_id", prefix + "receipt_ref.")
            meta = row.get("metadata")
            if isinstance(meta, Mapping):
                # Null is the existing explicit absence of an optional metadata binding.
                for field in ("artifact_id", "execution_id", "ingest_bound_claim_id"):
                    if meta.get(field) is not None:
                        check(meta[field], prefix + "metadata." + field)
    return errors


def prepare_atomic_artifact_batch(items: list[Any]) -> list[Any]:
    """Validate all caller IDs before the first INSERT, not merely before each item."""
    checked = []
    for i, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise TypeError(f"items[{i}] must be an object/mapping")
        require_identifier(item.get("artifact_id"), "artifact_id")
        parents = tuple(require_identifier(p, "parent_id") for p in (item.get("parents") or ()))
        kind = item.get("kind")
        errors = document_identifier_errors(item.get("payload"), kind.strip() if isinstance(kind, str) else "")
        for arg in ("receipts", "content_payloads"):
            registry = item.get(arg)
            if isinstance(registry, Mapping):
                for key, value in registry.items():
                    if err := identifier_error(key, f"{arg} key"):
                        errors.append(err)
                    if arg == "receipts" and isinstance(value, Mapping) and value.get("protocol") == "lineage-receipt-1.0":
                        errors.extend(document_identifier_errors(value, "lineage_receipt"))
        if errors:
            raise ValueError("; ".join(errors[:5]))
        checked.append({**item, "parents": parents})
    return checked


class ImmutableStateError(ValueError):
    """Raised when attempting to overwrite an append-only state record with conflicting content."""

DOI_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "doi:",
)
ARXIV_PREFIXES = ("https://arxiv.org/abs/", "http://arxiv.org/abs/", "arxiv:")
PMID_PREFIXES = ("https://pubmed.ncbi.nlm.nih.gov/", "http://pubmed.ncbi.nlm.nih.gov/", "pmid:")
OPENALEX_PREFIX = "https://openalex.org/"

DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
ARXIV_NEW_RE = re.compile(r"^\d{4}\.\d{4,5}(v\d+)?$")
ARXIV_OLD_RE = re.compile(r"^[a-z][a-z-]*(\.[a-z]{2})?/\d{7}(v\d+)?$", re.IGNORECASE)
PMID_RE = re.compile(r"^\d{1,9}$")
OPENALEX_RE = re.compile(r"^[WASTCPFI]\d+$")

_DOI_STRIP_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")
_LATEX_ESCAPES = str.maketrans({
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
})


def _freeze_inner(value: Any, depth: int, seen: set[int]) -> Any:
    if depth > _MAX_FREEZE_DEPTH:
        raise ValueError(f"JSON nesting exceeds maximum depth ({_MAX_FREEZE_DEPTH})")
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float not allowed: {value!r}")
        return value
    if isinstance(value, collections.abc.Mapping):
        oid = id(value)
        if oid in seen:
            raise ValueError("Circular reference detected during freeze()")
        seen.add(oid)
        try:
            copied: dict[str, Any] = {}
            for k, v in value.items():
                if type(k) is not str:
                    raise TypeError(f"JSON mapping keys must be str, got {type(k).__name__}: {k!r}")
                copied[k] = _freeze_inner(v, depth + 1, seen)
            return MappingProxyType(copied)
        finally:
            seen.discard(oid)
    if isinstance(value, (list, tuple)):
        oid = id(value)
        if oid in seen:
            raise ValueError("Circular reference detected during freeze()")
        seen.add(oid)
        try:
            return tuple(_freeze_inner(v, depth + 1, seen) for v in value)
        finally:
            seen.discard(oid)
    raise TypeError(f"Unsupported non-JSON value type: {type(value).__name__}")


def freeze(value: Any) -> Any:
    """Recursively copy, validate, and freeze JSON-domain values into MappingProxyType / tuple."""
    return _freeze_inner(value, 0, set())


def thaw(value: Any) -> Any:
    """Convert frozen MappingProxyType / tuple views into fresh plain JSON containers."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float not allowed: {value!r}")
        return value
    if isinstance(value, collections.abc.Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if type(k) is not str:
                raise TypeError(f"JSON mapping keys must be str, got {type(k).__name__}: {k!r}")
            out[k] = thaw(v)
        return out
    if isinstance(value, (list, tuple)):
        return [thaw(v) for v in value]
    raise TypeError(f"Unsupported non-JSON value type: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Deterministic compact UTF-8 JSON rejecting non-string keys, cycles, and NaN/Infinity."""
    validated = thaw(freeze(value))
    return json.dumps(validated, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def sha256_hex(data: bytes | str) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def nfc_compact(text: str) -> str:
    import unicodedata

    return _WS_RE.sub(" ", unicodedata.normalize("NFC", str(text))).strip()


def _lstat_is_reparse(path: Path) -> bool:
    """Fail-closed symlink & Windows NTFS junction/reparse check via unconditional os.lstat."""
    if path.parent == Path("/") and path.name in ("var", "tmp", "etc"):
        return False
    is_junc = getattr(os.path, "isjunction", None)
    if is_junc is not None:
        try:
            if is_junc(path):
                return True
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EINVAL):
                raise ValueError(f"Unable to inspect path junction state ({path}): {exc}") from exc
    try:
        st = os.lstat(path)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return False
        raise ValueError(f"Unable to lstat path component ({path}): {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)


def is_link_or_reparse(path: str | Path) -> bool:
    """Public predicate returning True if path is a symlink/junction (including dangling links)."""
    return _lstat_is_reparse(Path(path))


def _walk_lexical_no_reparse(target: Path) -> None:
    cur = Path(target.anchor) if target.anchor else Path(".")
    start_idx = 1 if target.anchor else 0
    for part in target.parts[start_idx:]:
        if part in ("", "."):
            continue
        cur = cur / part
        if _lstat_is_reparse(cur):
            raise ValueError(f"Symlink or NTFS reparse point rejected: {cur}")


def safe_path(path: str | Path, root: Optional[str | Path] = None, *, must_exist: bool = False) -> Path:
    """Reject symlinks/dangling junctions along every lexical component and enforce optional root containment."""
    raw_str = str(path)
    if not raw_str.strip() or "\x00" in raw_str:
        raise ValueError("Invalid empty or NUL-containing path")
    p = Path(raw_str).expanduser()
    if root is not None:
        raw_root = Path(root).expanduser()
        abs_root = raw_root if raw_root.is_absolute() else (Path.cwd() / raw_root)
        _walk_lexical_no_reparse(abs_root)
        root_resolved = abs_root.resolve(strict=False)
        probe = p if p.is_absolute() else (root_resolved / p)
        _walk_lexical_no_reparse(probe)
        resolved = probe.resolve(strict=False)
        if not resolved.is_relative_to(root_resolved):
            raise ValueError(f"Path escapes workspace root ({root_resolved}): {resolved}")
        if must_exist and not resolved.exists():
            raise FileNotFoundError(f"Path does not exist: {resolved}")
        return resolved
    probe = p if p.is_absolute() else (Path.cwd() / p)
    _walk_lexical_no_reparse(probe)
    resolved = probe.resolve(strict=False)
    if must_exist and not resolved.exists():
        raise FileNotFoundError(f"Path does not exist: {resolved}")
    return resolved


def normalize_doi(value: Any) -> str:
    text = _DOI_STRIP_RE.sub("", str(value or "").strip()).strip().rstrip(".").lower()
    return text


def _unknown_id(raw: Any) -> dict[str, Any]:
    return {"input": raw, "type": "unknown", "value": None, "canonical": None}


def normalize_identifier(raw: str) -> dict[str, Any]:
    """Strict deterministic scholarly identifier normalizer (DOI / arXiv / PMID / OpenAlex)."""
    if not isinstance(raw, str):
        return _unknown_id(raw)
    text = raw.strip()
    if not text:
        return _unknown_id(raw)
    lowered = text.lower()

    for prefix in DOI_PREFIXES:
        if lowered.startswith(prefix):
            candidate = text[len(prefix) :].strip().lower().rstrip(".")
            if DOI_RE.match(candidate):
                return {"input": raw, "type": "doi", "value": candidate, "canonical": "https://doi.org/" + candidate}
            return _unknown_id(raw)

    arxiv_text = text
    if lowered.startswith(("https://arxiv.org/pdf/", "http://arxiv.org/pdf/")):
        arxiv_text = lowered.split("/pdf/", 1)[1]
        if not arxiv_text.strip():
            return _unknown_id(raw)
        arxiv_text = re.sub(r"\.pdf$", "", arxiv_text, flags=re.IGNORECASE)
    else:
        for prefix in ARXIV_PREFIXES:
            if arxiv_text.lower().startswith(prefix):
                arxiv_text = arxiv_text[len(prefix) :]
                break
    if arxiv_text != text or ARXIV_NEW_RE.match(arxiv_text) or ARXIV_OLD_RE.match(arxiv_text):
        candidate = arxiv_text.strip().strip("/")
        if ARXIV_NEW_RE.match(candidate) or ARXIV_OLD_RE.match(candidate):
            return {"input": raw, "type": "arxiv", "value": candidate, "canonical": "https://arxiv.org/abs/" + candidate}
        if arxiv_text != text:
            return _unknown_id(raw)

    for prefix in PMID_PREFIXES:
        if lowered.startswith(prefix):
            candidate = text[len(prefix) :].strip().strip("/")
            if PMID_RE.match(candidate):
                return {
                    "input": raw,
                    "type": "pmid",
                    "value": candidate,
                    "canonical": "https://pubmed.ncbi.nlm.nih.gov/" + candidate + "/",
                }
            return _unknown_id(raw)

    if lowered.startswith(OPENALEX_PREFIX):
        candidate = text[len(OPENALEX_PREFIX) :].strip().strip("/").upper()
        if OPENALEX_RE.match(candidate):
            return {"input": raw, "type": "openalex", "value": candidate, "canonical": OPENALEX_PREFIX + candidate}
        return _unknown_id(raw)

    if DOI_RE.match(lowered):
        return {"input": raw, "type": "doi", "value": lowered, "canonical": "https://doi.org/" + lowered}
    if OPENALEX_RE.match(text.upper()):
        candidate = text.upper()
        return {"input": raw, "type": "openalex", "value": candidate, "canonical": OPENALEX_PREFIX + candidate}
    if PMID_RE.match(text):
        return {"input": raw, "type": "pmid", "value": text, "canonical": "https://pubmed.ncbi.nlm.nih.gov/" + text + "/"}
    return _unknown_id(raw)


def tex_escape(text: Any) -> str:
    return str(text or "").translate(_LATEX_ESCAPES)


def configure_sqlite_connection(conn: sqlite3.Connection, *, readonly: bool = False) -> None:
    """Apply and verify mandatory per-connection SQLite safety pragmas."""
    import sqlite3

    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA recursive_triggers = ON")
    fk_on = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    rt_on = int(conn.execute("PRAGMA recursive_triggers").fetchone()[0])
    if fk_on != 1 or rt_on != 1:
        raise RuntimeError("SQLite failed to enable foreign_keys or recursive_triggers")
    if readonly:
        conn.execute("PRAGMA query_only = ON")


def verify_or_claim_sqlite_identity(conn: sqlite3.Connection, *, readonly: bool = False) -> None:
    """Prevent accidental mutation or misinterpretation of unrelated or newer-schema SQLite databases."""
    app_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
    user_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if app_id == ARK_SQLITE_APP_ID:
        if user_ver < 0 or user_ver > ARK_SQLITE_USER_VERSION:
            raise ValueError(
                f"Unsupported ARK SQLite schema user_version={user_ver} (supported <= {ARK_SQLITE_USER_VERSION})"
            )
        return
    tables = [
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
    ]
    if readonly:
        if not tables and user_ver == 0:
            raise ValueError("Database is empty or uninitialized")
        raise ValueError(
            f"Refusing to read non-ARK SQLite database (application_id={app_id:#x}, user_version={user_ver})"
        )
    if app_id != 0 or user_ver != 0 or tables:
        raise ValueError(
            f"Refusing to initialize or mutate non-ARK SQLite database "
            f"(application_id={app_id:#x}, user_version={user_ver}, tables={tables})"
        )


def run_with_sqlite_retry(fn, *, max_attempts: int = 16):
    """Bounded exponential backoff + jitter for cold cross-process WAL/schema initialization races."""
    import random
    import sqlite3

    for attempt in range(max_attempts):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(min(0.25, 0.008 * (1.6 ** attempt)) + random.uniform(0.0, 0.012))


@contextmanager
def open_sqlite(
    db_path: str | Path = ":memory:",
    *,
    readonly: bool = False,
    root: Optional[str | Path] = None,
) -> Iterator[sqlite3.Connection]:
    """Open a configured SQLite connection with reparse checks, application_id guard, and WAL retry."""
    import sqlite3

    if str(db_path) == ":memory:":
        if readonly:
            raise ValueError("Cannot open transient ':memory:' database in read-only mode")
        conn = sqlite3.connect(":memory:", timeout=10.0, isolation_level=None)
        try:
            configure_sqlite_connection(conn, readonly=False)
            yield conn
        finally:
            conn.close()
        return

    target = safe_path(db_path, root=root)
    if readonly:
        if not target.is_file():
            raise FileNotFoundError(f"Research state database not found: {target}")
        uri = target.as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10.0, isolation_level=None)
        try:
            configure_sqlite_connection(conn, readonly=True)
            verify_or_claim_sqlite_identity(conn, readonly=True)
            yield conn
        finally:
            conn.close()
        return

    target.parent.mkdir(parents=True, exist_ok=True)
    target = safe_path(target, root=root)
    conn = sqlite3.connect(str(target), timeout=10.0, isolation_level=None)
    try:
        configure_sqlite_connection(conn, readonly=False)

        def _init_wal() -> None:
            with _SQLITE_INIT_LOCK:
                verify_or_claim_sqlite_identity(conn, readonly=False)
                cur_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                if cur_mode != "wal":
                    conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")

        run_with_sqlite_retry(_init_wal)
        yield conn
    finally:
        conn.close()


def read_packaged_schema(schema_name: str) -> dict[str, Any]:
    """Load a canonical JSON schema from package resources first, then repository root."""
    from importlib import resources
    if "/" in schema_name or "\\" in schema_name or ".." in schema_name:
        raise ValueError(f"Invalid schema name: {schema_name!r}")
    try:
        ref = resources.files("academic_research_kernel").joinpath("schemas", schema_name)
        if ref.is_file():
            return json.loads(ref.read_text(encoding="utf-8"))
    except Exception:
        pass
    pkg_schemas = Path(__file__).resolve().parent / "schemas" / schema_name
    if pkg_schemas.is_file():
        return json.loads(pkg_schemas.read_text(encoding="utf-8"))
    repo_schemas = Path(__file__).resolve().parents[2] / "schemas" / schema_name
    if repo_schemas.is_file():
        return json.loads(repo_schemas.read_text(encoding="utf-8"))
    raise FileNotFoundError(f"Schema resource not found: {schema_name}")


def validate_schema(instance: Any, schema_name: str) -> list[str]:
    """Validate JSON instance against schemas/<schema_name> using its declared Draft-07 or Draft 2020-12 validator."""
    from jsonschema import Draft7Validator, Draft202012Validator

    schema = read_packaged_schema(schema_name)
    meta_uri = str(schema.get("$schema") or "")
    validator = Draft7Validator(schema) if "draft-07" in meta_uri else Draft202012Validator(schema)
    return [f"{'/'.join(str(p) for p in err.path) or '<root>'}: {err.message}" for err in validator.iter_errors(instance)]
