"""Deterministic release verification, PyPI idempotency planner, and isolated package acceptance gate."""
from __future__ import annotations

import argparse
import ast
import base64
import configparser
import csv
from email.parser import BytesParser
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from typing import Any, Optional
from urllib.error import HTTPError
from urllib.request import Request
import venv
import zipfile

from ._stdlib import safe_path
from .research.sources import controlled_urlopen

PACKAGE = "academic-research-kernel"
DIST_PREFIX = "academic_research_kernel"
SIDECARS = frozenset({"release-manifest.json", "SHA256SUMS", "server.json"})


def require(condition: bool, message: str) -> None:
    """Release gates remain active even under python -O."""
    if not condition:
        raise ValueError(message)


def validate_version_tag(version: str, tag: str) -> tuple[str, str]:
    require(
        isinstance(version, str) and bool(re.fullmatch(r"\d+\.\d+\.\d+", version)),
        "version must be an explicit canonical stable X.Y.Z version",
    )
    require(
        all(str(int(part)) == part for part in version.split(".")),
        "version cannot contain leading zeroes",
    )
    require(tag == f"v{version}", "tag must equal v followed by the expected version")
    return version, tag


def package_filenames(version: str) -> set[str]:
    return {
        f"{DIST_PREFIX}-{version}-py3-none-any.whl",
        f"{DIST_PREFIX}-{version}.tar.gz",
    }


def _git(root: Path, *args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(root), *args],
            text=True,
            encoding="utf-8",
            stderr=subprocess.PIPE,
        ).strip()
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Git source identity unavailable: {args[-1]}") from exc


def _read_literal_version(src_text: str) -> str:
    tree = ast.parse(src_text)
    found = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    ]
    require(len(found) == 1, "source _version.py must declare exactly one literal __version__")
    return found[0]



_FORBIDDEN_PRIVATE_SEGMENT_SHA256: frozenset[str] = frozenset(['8ef4091ea30686929943b7734250a9d0e84c0e80fffe385f76b54ad88c9f5ac2', '9ac8758b7c37d00afb727ff09c0f141c33c8b576335c1d32a0db603e2529a97b', 'd69db26afa12005be9202f63499ebec6a2b79afa541ce0b1f3c5dc6384a1b8cc'])
_HYGIENE_SKIP_DIRS: frozenset[str] = frozenset({".git", ".venv", "__pycache__", ".pytest_cache", "dist", "build", ".mypy_cache", ".ruff_cache"})
_SLUG_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
_ALNUM_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


def _fold_ast_str_expr(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _fold_ast_str_expr(node.left)
        right = _fold_ast_str_expr(node.right)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
        return "".join(parts) if parts else None
    return None


def _find_forbidden_private_hash(text: str) -> Optional[str]:
    candidates = set(_SLUG_TOKEN_RE.findall(text)) | set(_ALNUM_TOKEN_RE.findall(text))
    for tok in candidates:
        h = hashlib.sha256(tok.lower().encode("utf-8")).hexdigest()
        if h in _FORBIDDEN_PRIVATE_SEGMENT_SHA256:
            return h
    return None


def _safe_hygiene_label(rel: str, *, suffix: str = "", force_redact: bool = False) -> str:
    if force_redact or _find_forbidden_private_hash(rel) is not None:
        red_h = hashlib.sha256(rel.encode("utf-8", errors="surrogateescape")).hexdigest()[:12]
        base = f"<redacted-path sha256={red_h}>"
    else:
        base = rel
    return f"{base}{suffix}"


def _scan_text_segments_for_private_hashes(text: str, rel_label: str) -> None:
    matched_h = _find_forbidden_private_hash(text)
    if matched_h is not None:
        raise ValueError(f"Privacy/hygiene violation in {rel_label} (matched forbidden SHA-256 segment {matched_h[:12]})")


def _scan_member_bytes_and_name(rel: str, raw_bytes: Optional[bytes]) -> None:
    _scan_text_segments_for_private_hashes(rel, _safe_hygiene_label(rel, suffix=" (filename)"))
    if raw_bytes is None:
        return
    safe_lbl = _safe_hygiene_label(rel)
    decoded = raw_bytes.decode("utf-8", errors="surrogateescape")
    _scan_text_segments_for_private_hashes(decoded, safe_lbl)
    if rel.lower().endswith(".py"):
        try:
            tree = ast.parse(decoded)
        except SyntaxError:
            tree = None
        if tree is not None:
            for node in ast.walk(tree):
                folded = _fold_ast_str_expr(node)
                if folded:
                    _scan_text_segments_for_private_hashes(folded, _safe_hygiene_label(rel, suffix=" (AST folded)"))


def _read_and_scan_archive(archive_path: Path) -> tuple[dict[str, object], dict[str, bytes], list[Any], bytes]:
    raw_label_name = Path(archive_path).name if isinstance(archive_path, (str, Path)) else "archive"
    ap: Optional[Path] = None
    pre_err: Optional[str] = None
    try:
        ap = safe_path(archive_path, must_exist=True)
    except Exception as exc:
        pre_err = f"Unreadable archive {_safe_hygiene_label(raw_label_name, force_redact=True)} ({type(exc).__name__})"
    if pre_err is not None or ap is None:
        raise ValueError(pre_err or "Unreadable archive") from None
    _scan_member_bytes_and_name(ap.name, None)
    name_low = ap.name.lower()
    is_zip = name_low.endswith((".whl", ".zip"))
    is_tar = name_low.endswith((".tar.gz", ".tgz"))
    if not (is_zip or is_tar):
        raise ValueError(f"Unsupported archive type for hygiene scan: {_safe_hygiene_label(ap.name, force_redact=True)}")
    err_msg: Optional[str] = None
    archive_bytes: Optional[bytes] = None
    try:
        archive_bytes = ap.read_bytes()
    except Exception as exc:
        kind_lbl = "zip" if is_zip else "tar"
        err_msg = f"Unreadable {kind_lbl} archive {_safe_hygiene_label(ap.name, force_redact=True)} ({type(exc).__name__})"
    if err_msg is not None or archive_bytes is None:
        raise ValueError(err_msg or "Unreadable archive") from None
    scanned = 0
    files_map: dict[str, bytes] = {}
    meta_entries: list[Any] = []
    if is_zip:
        try:
            zf_ctx = zipfile.ZipFile(io.BytesIO(archive_bytes), "r")
        except Exception as exc:
            err_msg = f"Unreadable zip archive {_safe_hygiene_label(ap.name, force_redact=True)} ({type(exc).__name__})"
            zf_ctx = None
        if err_msg is not None or zf_ctx is None:
            raise ValueError(err_msg or "Unreadable zip archive") from None
        with zf_ctx as zf:
            infos: list[zipfile.ZipInfo] = []
            try:
                infos = zf.infolist()
            except Exception as exc:
                err_msg = f"Unreadable zip archive {_safe_hygiene_label(ap.name, force_redact=True)} ({type(exc).__name__})"
            if err_msg is not None:
                raise ValueError(err_msg) from None
            meta_entries = infos
            for info in infos:
                _scan_member_bytes_and_name(info.filename, None)
            for info in infos:
                if not info.is_dir():
                    payload = None
                    try:
                        payload = zf.read(info)
                    except Exception as exc:
                        err_msg = f"Unreadable zip archive member {_safe_hygiene_label(info.filename, force_redact=True)} ({type(exc).__name__})"
                    if err_msg is not None or payload is None:
                        raise ValueError(err_msg or "Unreadable zip archive member") from None
                    _scan_member_bytes_and_name(info.filename, payload)
                    files_map[info.filename] = payload
                scanned += 1
    else:
        try:
            tf_ctx = tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz")
        except Exception as exc:
            err_msg = f"Unreadable tar archive {_safe_hygiene_label(ap.name, force_redact=True)} ({type(exc).__name__})"
            tf_ctx = None
        if err_msg is not None or tf_ctx is None:
            raise ValueError(err_msg or "Unreadable tar archive") from None
        with tf_ctx as tf:
            members = []
            try:
                members = tf.getmembers()
            except Exception as exc:
                err_msg = f"Unreadable tar archive {_safe_hygiene_label(ap.name, force_redact=True)} ({type(exc).__name__})"
            if err_msg is not None:
                raise ValueError(err_msg) from None
            meta_entries = members
            for m in members:
                if getattr(m, "linkname", ""):
                    _scan_member_bytes_and_name(m.linkname, None)
                _scan_member_bytes_and_name(m.name, None)
            for m in members:
                if m.isfile():
                    payload = None
                    try:
                        ex = tf.extractfile(m)
                        payload = ex.read() if ex is not None else None
                    except Exception as exc:
                        err_msg = f"Unreadable tar archive member {_safe_hygiene_label(m.name, force_redact=True)} ({type(exc).__name__})"
                    if err_msg is not None or payload is None:
                        raise ValueError(
                            err_msg or f"Unreadable tar archive member {_safe_hygiene_label(m.name, force_redact=True)}"
                        ) from None
                    _scan_member_bytes_and_name(m.name, payload)
                    files_map[m.name] = payload
                scanned += 1
    report = {
        "status": "ok",
        "archive_sha256_prefix": hashlib.sha256(archive_bytes).hexdigest()[:12],
        "members_scanned": scanned,
    }
    return report, files_map, meta_entries, archive_bytes


def verify_archive_privacy_and_hygiene(archive_path: Path) -> dict[str, object]:
    """Scan outer archive name, every member path first (before reading bytes), file payloads, and Python AST folding."""
    report, _, _, _ = _read_and_scan_archive(archive_path)
    return report


def verify_privacy_and_hygiene(root: Path) -> dict[str, object]:
    """Scan all non-gitignored workspace paths, directory names, symlink targets (without following), file bytes, and AST concatenations."""
    target_root = safe_path(root, must_exist=True)
    has_git = (target_root / ".git").exists()
    tracked_rels: set[str] = set()
    tracked_or_ancestors: set[str] = set()
    if has_git:
        git_err: Optional[str] = None
        try:
            ls_proc = subprocess.run(
                ["git", "-C", str(target_root), "--no-optional-locks", "ls-files", "-z", "--cached"],
                capture_output=True,
                check=False,
            )
        except Exception as exc:
            ls_proc = None
            git_err = f"Git index enumeration failed during hygiene scan for {_safe_hygiene_label(target_root.name, force_redact=True)} ({type(exc).__name__})"
        if git_err is not None or ls_proc is None or ls_proc.returncode != 0:
            code_note = f"exit {ls_proc.returncode}" if ls_proc is not None else "exec error"
            raise ValueError(
                git_err
                or f"Git index enumeration failed during hygiene scan for {_safe_hygiene_label(target_root.name, force_redact=True)} ({code_note})"
            )
        for raw_tr in ls_proc.stdout.split(b"\x00"):
            if raw_tr:
                tr_s = raw_tr.decode("utf-8", errors="surrogateescape").rstrip("/")
                tracked_rels.add(tr_s)
                parts = tr_s.split("/")
                for i in range(1, len(parts) + 1):
                    tracked_or_ancestors.add("/".join(parts[:i]))

    rel_entries: list[tuple[str, Path, str]] = []
    seen_rels: set[str] = set()
    for cur_root, dirs, files in os.walk(target_root, topdown=True, followlinks=False):
        cur_p = Path(cur_root)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            if d == ".git":
                continue
            dp = cur_p / d
            rel_d = dp.relative_to(target_root).as_posix()
            if d in _HYGIENE_SKIP_DIRS and rel_d not in tracked_or_ancestors:
                continue
            seen_rels.add(rel_d)
            if os.path.islink(dp):
                rel_entries.append((rel_d, dp, "symlink"))
            else:
                rel_entries.append((rel_d, dp, "dir"))
                kept_dirs.append(d)
        dirs[:] = kept_dirs
        for fname in sorted(files):
            fp = cur_p / fname
            rel_f = fp.relative_to(target_root).as_posix()
            seen_rels.add(rel_f)
            rel_entries.append((rel_f, fp, "symlink" if os.path.islink(fp) else "file"))

    for tr_rel in sorted(tracked_rels - seen_rels):
        tp = target_root / tr_rel
        if os.path.islink(tp):
            rel_entries.append((tr_rel, tp, "symlink"))
        elif tp.is_file():
            rel_entries.append((tr_rel, tp, "file"))

    ignored_rels: set[str] = set()
    if has_git and rel_entries:
        stdin_payload = b"".join(r.encode("utf-8", errors="surrogateescape") + b"\x00" for r, _, _ in rel_entries)
        ig_proc = subprocess.run(
            ["git", "-C", str(target_root), "--no-optional-locks", "check-ignore", "-z", "--stdin"],
            input=stdin_payload,
            capture_output=True,
            check=False,
        )
        if ig_proc.returncode in (0, 1):
            for raw_ig in ig_proc.stdout.split(b"\x00"):
                if raw_ig:
                    ignored_rels.add(raw_ig.decode("utf-8", errors="surrogateescape").rstrip("/"))

    def _is_git_ignored(rel_path: str) -> bool:
        if rel_path in tracked_or_ancestors:
            return False
        return rel_path in ignored_rels

    scanned = 0
    for rel, entry_p, kind in rel_entries:
        if _is_git_ignored(rel):
            continue
        if kind == "dir":
            _scan_member_bytes_and_name(rel, None)
        elif kind == "symlink":
            _scan_member_bytes_and_name(rel, None)
            link_target = str(os.readlink(entry_p))
            _scan_text_segments_for_private_hashes(link_target, _safe_hygiene_label(rel, suffix=" (symlink target)"))
            scanned += 1
        else:
            _scan_member_bytes_and_name(rel, entry_p.read_bytes())
            scanned += 1
    return {"status": "ok", "files_scanned": scanned}


def verify_sll_preserved_files(root: Path) -> dict[str, str]:
    sll_path = root / "SLL-APPLICATION.json"
    require(sll_path.is_file(), "SLL-APPLICATION.json missing from repository root")
    sll = json.loads(sll_path.read_text(encoding="utf-8"))
    lic_path = root / "LICENSE"
    require(lic_path.is_file(), "LICENSE missing from repository root")
    lic_sha = hashlib.sha256(lic_path.read_bytes()).hexdigest()
    require(lic_sha == sll.get("license_sha256"), "LICENSE SHA-256 differs from SLL-APPLICATION.json")
    preserved = sll.get("preserved_mit_files")
    require(isinstance(preserved, dict) and len(preserved) > 0, "SLL-APPLICATION.json preserved_mit_files empty")
    verified: dict[str, str] = {}
    for rel, expected_sha in preserved.items():
        fp = safe_path(root / rel, root=root, must_exist=True)
        actual_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
        require(actual_sha == expected_sha, f"Preserved MIT file hash mismatch: {rel}")
        verified[rel] = actual_sha
    return verified


def validate_target(
    version: str,
    tag: str,
    root: Path,
    expected_commit: str | None = None,
    *,
    require_head: bool = False,
    require_main_ancestry: bool = True,
) -> dict[str, str]:
    validate_version_tag(version, tag)
    tag_ref = f"refs/tags/{tag}"
    require(_git(root, "cat-file", "-t", tag_ref) == "tag", "release tag must be an annotated git tag")
    commit = _git(root, "rev-parse", f"{tag_ref}^{{commit}}")
    tree = _git(root, "rev-parse", f"{commit}^{{tree}}")
    require(
        bool(re.fullmatch(r"[0-9a-f]{40}", commit)) and bool(re.fullmatch(r"[0-9a-f]{40}", tree)),
        "invalid Git commit/tree identity",
    )
    if expected_commit is not None:
        require(commit == expected_commit, "release tag moved or differs from verified target commit")
    if require_main_ancestry:
        anc = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", commit, "origin/main"],
            capture_output=True,
            text=True,
        )
        require(anc.returncode == 0, "release tag commit must already be an ancestor of origin/main")
    ver_blob = _git(root, "show", f"{commit}:src/academic_research_kernel/_version.py")
    require(_read_literal_version(ver_blob) == version, "tagged _version.py differs from expected version")
    if require_head:
        require(_git(root, "rev-parse", "HEAD") == commit, "checkout HEAD differs from release tag commit")
        require(not _git(root, "status", "--porcelain", "--untracked-files=normal"), "release worktree must be clean")
        verify_sll_preserved_files(root)
    return {
        "version": version,
        "tag": tag,
        "commit": commit,
        "tree": tree,
        "tag_object": _git(root, "rev-parse", tag_ref),
    }


def _load_pyproject(source_root: Path) -> dict[str, object]:
    source_root = safe_path(source_root, must_exist=True)
    raw = (source_root / "pyproject.toml").read_bytes()
    if sys.version_info >= (3, 11):
        import tomllib

        return tomllib.loads(raw.decode("utf-8"))
    import tomli  # type: ignore[import-not-found]

    return tomli.loads(raw.decode("utf-8"))


def _norm_spec_clauses(spec_s: str) -> str:
    clauses: list[str] = []
    for raw_c in spec_s.split(","):
        c = re.sub(r"\s+", "", raw_c).lower()
        if not c:
            continue
        # Canonicalize trailing .0 segments only on inequality specifiers if needed? Keep exact PEP 440 tokens sorted.
        clauses.append(c)
    return ",".join(sorted(clauses))


def _norm_req_base(r_s: str) -> str:
    base, sep, marker = r_s.partition(";")
    m_pkg = re.match(r"^\s*([A-Za-z0-9_.\-]+(?:\[[^\]]*\])?)\s*(.*)$", base)
    if not m_pkg:
        return re.sub(r"\s+", "", r_s).lower()
    pkg_raw = m_pkg.group(1).strip().lower()
    if "[" in pkg_raw and pkg_raw.endswith("]"):
        p_name, p_ext = pkg_raw[:-1].split("[", 1)
        ext_norm = ",".join(sorted(re.sub(r"[-_.]+", "-", x.strip()) for x in p_ext.split(",") if x.strip()))
        pkg_part = f"{re.sub(r'[-_.]+', '-', p_name)}[{ext_norm}]"
    else:
        pkg_part = re.sub(r"[-_.]+", "-", pkg_raw)
    spec_part = _norm_spec_clauses(m_pkg.group(2))
    marker_part = (";" + re.sub(r"\s+", "", marker).lower().replace('"', "'")) if sep and marker.strip() else ""
    return f"{pkg_part}{spec_part}{marker_part}"


def _verify_parsed_pkg_metadata(parsed: Any, proj: dict[str, Any], *, label: str) -> None:
    exp_req_py = _norm_spec_clauses(str(proj.get("requires-python") or ""))
    act_req_py = _norm_spec_clauses(str(parsed.get("Requires-Python") or ""))
    if exp_req_py:
        require(act_req_py == exp_req_py, f"{label} Requires-Python {act_req_py!r} != pyproject {exp_req_py!r}")

    opt_deps = proj.get("optional-dependencies") if isinstance(proj.get("optional-dependencies"), dict) else {}
    exp_extras = {re.sub(r"[-_.]+", "-", str(k).strip().lower()) for k in opt_deps}
    act_provides = {re.sub(r"[-_.]+", "-", str(x).strip().lower()) for x in (parsed.get_all("Provides-Extra") or []) if str(x).strip()}
    require(
        act_provides == exp_extras,
        f"{label} Provides-Extra {sorted(act_provides)!r} != pyproject optional-dependencies {sorted(exp_extras)!r}",
    )

    act_core: list[str] = []
    act_by_extra: dict[str, list[str]] = {ext: [] for ext in exp_extras}
    for raw_r in (parsed.get_all("Requires-Dist") or []):
        r_str = str(raw_r)
        base, sep, marker = r_str.partition(";")
        marker_clean = marker.strip() if sep else ""
        if marker_clean:
            m_ext_end = re.fullmatch(
                r"""(?:(?:\(\s*(.+?)\s*\)|(.+?))\s+and\s+)?extra\s*==\s*['"]([A-Za-z0-9_.\-]+)['"]""",
                marker_clean,
                flags=re.I,
            )
            m_ext_start = (
                None
                if m_ext_end is not None
                else re.fullmatch(
                    r"""extra\s*==\s*['"]([A-Za-z0-9_.\-]+)['"]\s+and\s+(?:\(\s*(.+?)\s*\)|(.+?))""",
                    marker_clean,
                    flags=re.I,
                )
            )
            if m_ext_end is not None or m_ext_start is not None:
                if m_ext_end is not None:
                    sub_marker = m_ext_end.group(1) or m_ext_end.group(2)
                    ext_raw = m_ext_end.group(3)
                else:
                    assert m_ext_start is not None
                    ext_raw = m_ext_start.group(1)
                    sub_marker = m_ext_start.group(2) or m_ext_start.group(3)
                ext_key = re.sub(r"[-_.]+", "-", ext_raw.strip().lower())
                require(ext_key in act_by_extra, f"{label} undeclared extra in Requires-Dist: {r_str!r}")
                rebuilt = f"{base}; {sub_marker}" if sub_marker else base
                act_by_extra[ext_key].append(_norm_req_base(rebuilt))
                continue
            require("extra" not in re.sub(r"\s+", "", marker_clean).lower(), f"{label} malformed extra marker in Requires-Dist: {r_str!r}")
        act_core.append(_norm_req_base(r_str))

    exp_core = [_norm_req_base(str(d)) for d in (proj.get("dependencies") or [])]
    require(
        sorted(act_core) == sorted(exp_core),
        f"{label} core Requires-Dist {sorted(act_core)!r} != pyproject dependencies {sorted(exp_core)!r}",
    )
    for orig_k, dep_list in opt_deps.items():
        ext_key = re.sub(r"[-_.]+", "-", str(orig_k).strip().lower())
        exp_ext_reqs = [_norm_req_base(str(d)) for d in (dep_list or [])]
        act_ext_reqs = act_by_extra.get(ext_key, [])
        require(
            sorted(act_ext_reqs) == sorted(exp_ext_reqs),
            f"{label} extra[{ext_key!r}] Requires-Dist {sorted(act_ext_reqs)!r} != pyproject {sorted(exp_ext_reqs)!r}",
        )


def _expected_sdist_rels(source_root: Path, pyproj: dict[str, Any]) -> set[str]:
    source_root = safe_path(source_root, must_exist=True)
    tool_cfg = pyproj.get("tool") if isinstance(pyproj.get("tool"), dict) else {}
    hatch_cfg = tool_cfg.get("hatch") if isinstance(tool_cfg.get("hatch"), dict) else {}
    build_cfg = hatch_cfg.get("build") if isinstance(hatch_cfg.get("build"), dict) else {}
    targets_cfg = build_cfg.get("targets") if isinstance(build_cfg.get("targets"), dict) else {}
    sdist_cfg = targets_cfg.get("sdist") if isinstance(targets_cfg.get("sdist"), dict) else {}
    only_inc = sdist_cfg.get("only-include")
    require(isinstance(only_inc, list) and len(only_inc) > 0, "pyproject.toml missing [tool.hatch.build.targets.sdist].only-include")
    expected: set[str] = set()
    for raw_entry in only_inc:
        rel_entry = str(raw_entry).replace("\\", "/").strip("/")
        target_p = safe_path(source_root / rel_entry, root=source_root, must_exist=True)
        if target_p.is_file():
            expected.add(target_p.relative_to(source_root).as_posix())
        elif target_p.is_dir():
            for sub in target_p.rglob("*"):
                if (
                    sub.is_file()
                    and "__pycache__" not in sub.parts
                    and ".pytest_cache" not in sub.parts
                    and not sub.name.endswith((".pyc", ".pyo"))
                ):
                    expected.add(sub.relative_to(source_root).as_posix())
    return expected


def _verify_wheel_dist_info(
    files: dict[str, bytes],
    dist_info_prefix: str,
    version: str,
    *,
    source_root: Path | None = None,
) -> None:
    meta_key = f"{dist_info_prefix}METADATA"
    wheel_key = f"{dist_info_prefix}WHEEL"
    ep_key = f"{dist_info_prefix}entry_points.txt"
    rec_key = f"{dist_info_prefix}RECORD"
    for req_k in (meta_key, wheel_key, ep_key, rec_key):
        require(req_k in files, f"wheel missing required dist-info file: {req_k}")

    parsed = BytesParser().parsebytes(files[meta_key])
    require(parsed.get("Name") == PACKAGE and parsed.get("Version") == version, "wheel METADATA Name/Version mismatch")
    lic_expr = (parsed.get("License-Expression") or parsed.get("License") or "").strip()
    require(lic_expr == "LicenseRef-Source-Lineage-1.0", f"wheel METADATA license mismatch: {lic_expr!r}")

    wheel_meta = BytesParser().parsebytes(files[wheel_key])
    wheel_tags = [str(t).strip() for t in (wheel_meta.get_all("Tag") or [])]
    require(wheel_tags == ["py3-none-any"], f"wheel WHEEL Tag must be ['py3-none-any'], got {wheel_tags!r}")
    root_pure = str(wheel_meta.get("Root-Is-Purelib") or "").strip().lower()
    require(root_pure == "true", f"wheel Root-Is-Purelib must be 'true', got {root_pure!r}")

    cp = configparser.ConfigParser()
    cp.read_string(files[ep_key].decode("utf-8"))
    require(cp.has_section("console_scripts"), "wheel entry_points.txt missing [console_scripts]")
    actual_scripts = dict(cp.items("console_scripts"))
    require(
        actual_scripts.get("academic-research-kernel") == "academic_research_kernel.cli:main",
        f"wheel console_scripts mismatch: {actual_scripts!r}",
    )
    require(
        actual_scripts.get("academic-research-kernel-mcp") == "academic_research_kernel.mcp_server:main",
        f"wheel academic-research-kernel-mcp console_scripts mismatch: {actual_scripts!r}",
    )

    require(bool((parsed.get("Requires-Python") or "").strip()), "wheel METADATA missing Requires-Python")
    decl_pe = {re.sub(r"[-_.]+", "-", str(x).strip().lower()) for x in (parsed.get_all("Provides-Extra") or []) if str(x).strip()}
    for r_raw in (parsed.get_all("Requires-Dist") or []):
        for m_pe in re.finditer(r"""extra\s*==\s*['"]([A-Za-z0-9_.\-]+)['"]""", str(r_raw), flags=re.I):
            pe_name = re.sub(r"[-_.]+", "-", m_pe.group(1).strip().lower())
            require(pe_name in decl_pe, f"wheel METADATA Requires-Dist references undeclared Provides-Extra {pe_name!r}")

    if source_root is not None and (source_root / "pyproject.toml").is_file():
        pyproj = _load_pyproject(source_root)
        proj = pyproj.get("project") if isinstance(pyproj.get("project"), dict) else {}
        exp_scripts = proj.get("scripts") if isinstance(proj.get("scripts"), dict) else {}
        require(actual_scripts == exp_scripts, f"wheel entry_points.txt {actual_scripts!r} != pyproject scripts {exp_scripts!r}")
        _verify_parsed_pkg_metadata(parsed, proj, label="wheel METADATA")

        exp_lic_rels = [str(lf).replace("\\", "/").lstrip("./") for lf in (proj.get("license-files") or [])]
        if exp_lic_rels:
            lic_prefix = f"{dist_info_prefix}licenses/"
            act_lic_files = {
                k[len(lic_prefix):]: v
                for k, v in files.items()
                if k.startswith(lic_prefix)
            }
            require(
                set(act_lic_files) == set(exp_lic_rels),
                f"wheel dist-info/licenses set {sorted(act_lic_files)!r} != pyproject license-files {sorted(exp_lic_rels)!r}",
            )
            for l_rel in exp_lic_rels:
                exp_lb = (source_root / l_rel).read_bytes()
                require(act_lic_files[l_rel] == exp_lb, f"wheel license file bytes mismatch on {l_rel}")

    # Verify RECORD integrity across all wheel files
    seen_rec: set[str] = set()
    reader = csv.reader(io.StringIO(files[rec_key].decode("utf-8")))
    for row in reader:
        require(len(row) == 3, f"malformed wheel RECORD row: {row!r}")
        r_name, r_hash, r_size = row
        require(r_name in files and r_name not in seen_rec, f"invalid or duplicate wheel RECORD entry: {r_name!r}")
        seen_rec.add(r_name)
        if r_name == rec_key:
            require(r_hash == "" and r_size == "", "RECORD self-entry must have empty hash and size")
        else:
            b = files[r_name]
            exp_h = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(b).digest()).decode("ascii").rstrip("=")
            require(r_hash == exp_h and r_size == str(len(b)), f"wheel RECORD digest/size mismatch on {r_name}")
    require(seen_rec == set(files), "wheel RECORD does not cover exact archive file set")


def inspect_artifact(path: Path, version: str, *, source_root: Path | None = None) -> dict[str, object]:
    if source_root is not None:
        source_root = safe_path(source_root, must_exist=True)
    validate_version_tag(version, f"v{version}")
    require(path.name in package_filenames(version), f"unexpected package filename: {_safe_hygiene_label(path.name)}")
    require(path.is_file() and not path.is_symlink(), "package must be a regular file")
    _, files, meta_entries, raw_bytes = _read_and_scan_archive(path)
    if source_root is not None:
        verify_privacy_and_hygiene(source_root)
    sha = hashlib.sha256(raw_bytes).hexdigest()

    if path.suffix == ".whl":
        infos = meta_entries
        names = [i.filename for i in infos]
        require(len(names) == len(set(names)), "duplicate wheel archive member")
        require(
            all(((i.external_attr >> 16) & 0o170000) != 0o120000 for i in infos),
            "wheel archive symlinks are forbidden",
        )
        dist_info_prefix = f"{DIST_PREFIX}-{version}.dist-info/"
        _verify_wheel_dist_info(files, dist_info_prefix, version, source_root=source_root)
        ver_key = "academic_research_kernel/_version.py"
        require(ver_key in files and _read_literal_version(files[ver_key].decode("utf-8")) == version, "wheel _version.py mismatch")
        for core_mod in ("__init__.py", "__main__.py", "cli.py", "mcp_server.py", "state_db.py"):
            require(f"academic_research_kernel/{core_mod}" in files, f"wheel missing core module {core_mod}")
        schema_files = [k for k in files if k.startswith("academic_research_kernel/schemas/") and k.endswith(".schema.json")]
        require(len(schema_files) == 26, f"wheel must bundle all 26 schemas, found {len(schema_files)}")
        require(
            any(k.startswith("academic_research_kernel/portable_skills/") and k.endswith("/SKILL.md") for k in files),
            "wheel missing portable SKILL.md",
        )
        if source_root is not None:
            src_pkg = source_root / "src"
            expected_pkg_files = {
                p.relative_to(src_pkg).as_posix(): p.read_bytes()
                for p in src_pkg.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts and not p.name.endswith(".pyc")
            }
            actual_pkg_files = {k: v for k, v in files.items() if not k.startswith(dist_info_prefix)}
            require(
                set(actual_pkg_files) == set(expected_pkg_files),
                "wheel package member set differs from tagged source tree",
            )
            for rel_k, exp_b in expected_pkg_files.items():
                require(actual_pkg_files[rel_k] == exp_b, f"wheel member bytes differ from tagged source: {_safe_hygiene_label(rel_k)}")
    else:
        members = meta_entries
        mnames = [m.name for m in members]
        require(len(mnames) == len(set(mnames)), "duplicate sdist archive member")
        require(all(m.isfile() or m.isdir() for m in members), "sdist links or special files are forbidden")
        prefix = f"{DIST_PREFIX}-{version}/"
        pkg_info_key = f"{prefix}PKG-INFO"
        require(pkg_info_key in files, f"sdist missing {pkg_info_key}")
        parsed = BytesParser().parsebytes(files[pkg_info_key])
        require(parsed.get("Name") == PACKAGE and parsed.get("Version") == version, "sdist PKG-INFO Name/Version mismatch")
        sdist_lic_expr = (parsed.get("License-Expression") or parsed.get("License") or "").strip()
        require(sdist_lic_expr == "LicenseRef-Source-Lineage-1.0", f"sdist PKG-INFO license mismatch: {sdist_lic_expr!r}")
        for req_rel in (
            "pyproject.toml",
            "README.md",
            "README.zh-CN.md",
            "REPOSITORY-IDENTITY.md",
            "LICENSE",
            "LICENSE-APPLICATION.md",
            "LICENSE-HISTORY.md",
            "SOURCE-LINEAGE.md",
            "LICENSES/MIT-pre-SLL.txt",
            "requirements-qa.txt",
            "server.json",
            "plugin.json",
            "mcp.json",
            "SLL-APPLICATION.json",
            "CHANGELOG.md",
            "uv.lock",
            "src/academic_research_kernel/__init__.py",
            "src/academic_research_kernel/__main__.py",
            "src/academic_research_kernel/_version.py",
            "src/academic_research_kernel/cli.py",
            "src/academic_research_kernel/mcp_server.py",
            "src/academic_research_kernel/state_db.py",
        ):
            require(f"{prefix}{req_rel}" in files, f"sdist missing required asset or source module: {req_rel}")

        # Even without source_root, validate PKG-INFO against the sdist's own pyproject.toml and require skills/ + tests/
        try:
            import tomllib as _tomllib
        except ModuleNotFoundError:  # pragma: no cover - Python 3.10
            import tomli as _tomllib  # type: ignore[import-not-found]
        embedded_pyproj = _tomllib.loads(files[f"{prefix}pyproject.toml"].decode("utf-8"))
        embedded_proj = embedded_pyproj.get("project") if isinstance(embedded_pyproj.get("project"), dict) else {}
        _verify_parsed_pkg_metadata(parsed, embedded_proj, label="sdist PKG-INFO")

        sdist_ver = _read_literal_version(files[f"{prefix}src/academic_research_kernel/_version.py"].decode("utf-8"))
        require(sdist_ver == version, "sdist _version.py mismatch")
        sdist_schemas = [
            k for k in files if k.startswith(f"{prefix}src/academic_research_kernel/schemas/") and k.endswith(".schema.json")
        ]
        require(len(sdist_schemas) == 26, f"sdist must include all 26 schemas, found {len(sdist_schemas)}")
        portable_skill_rels = {
            k[len(f"{prefix}src/academic_research_kernel/portable_skills/") :]: v
            for k, v in files.items()
            if k.startswith(f"{prefix}src/academic_research_kernel/portable_skills/")
        }
        top_skill_rels = {
            k[len(f"{prefix}skills/") :]: v
            for k, v in files.items()
            if k.startswith(f"{prefix}skills/")
        }
        require(
            any(k.endswith("/SKILL.md") for k in portable_skill_rels),
            "sdist missing portable SKILL.md",
        )
        require(
            set(top_skill_rels) == set(portable_skill_rels),
            f"sdist skills/ set differs from portable_skills/ ({sorted(set(portable_skill_rels) ^ set(top_skill_rels))[:5]})",
        )
        for sk_rel, sk_bytes in portable_skill_rels.items():
            require(top_skill_rels[sk_rel] == sk_bytes, f"sdist skills/{sk_rel} bytes differ from portable_skills/{sk_rel}")
        require(
            any(k.startswith(f"{prefix}tests/test_") and k.endswith(".py") for k in files),
            "sdist missing tests/test_*.py suite",
        )

        if source_root is not None:
            pyproj = _load_pyproject(source_root)
            proj = pyproj.get("project") if isinstance(pyproj.get("project"), dict) else {}
            _verify_parsed_pkg_metadata(parsed, proj, label="sdist PKG-INFO (vs source_root)")
            expected_all_rels = _expected_sdist_rels(source_root, pyproj)
            actual_rels = set()
            for member_name, member_bytes in files.items():
                require(member_name.startswith(prefix), f"unexpected top-level sdist member: {_safe_hygiene_label(member_name)}")
                rel_s = member_name[len(prefix) :]
                if rel_s == "PKG-INFO":
                    continue
                actual_rels.add(rel_s)
                src_fp = safe_path(source_root / rel_s, root=source_root, must_exist=True)
                require(src_fp.read_bytes() == member_bytes, f"sdist member bytes differ from tagged source: {_safe_hygiene_label(rel_s)}")
            missing_rels = sorted(expected_all_rels - actual_rels)
            extra_rels = sorted(actual_rels - expected_all_rels - {".gitignore"})
            require(
                not missing_rels and not extra_rels,
                "sdist member set differs from pyproject only-include "
                f"(missing_count={len(missing_rels)}, extra_count={len(extra_rels)})",
            )

    return {
        "filename": path.name,
        "sha256": sha,
        "size_bytes": len(raw_bytes),
        "file_count": len(files),
    }


def write_release_bundle(dist_dir: Path, out_dir: Path, version: str, tag: str, root: Path, *, require_main_ancestry: bool = True) -> dict[str, object]:
    target = validate_target(version, tag, root, require_head=True, require_main_ancestry=require_main_ancestry)
    expected = package_filenames(version)
    out_dir.mkdir(parents=True, exist_ok=True)
    require(not list(out_dir.iterdir()), "release bundle output directory must be empty")
    records = []
    sums_lines = []
    for fname in sorted(expected):
        src = dist_dir / fname
        info = inspect_artifact(src, version, source_root=root)
        shutil.copyfile(src, out_dir / fname)
        records.append(info)
        sums_lines.append(f"{info['sha256']}  {fname}")
    shutil.copyfile(root / "server.json", out_dir / "server.json")
    plugin = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    manifest = {
        "package": PACKAGE,
        "version": version,
        "git_tag": tag,
        "intended_tag": tag,
        "source_dirty": False,
        "source_commit": target["commit"],
        "source_tree": target["tree"],
        "tag_object": target["tag_object"],
        "plugin": {"name": plugin.get("name"), "version": plugin.get("version")},
        "artifacts": records,
    }
    (out_dir / "release-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (out_dir / "SHA256SUMS").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")
    return manifest


def verify_release_directory(
    directory: Path,
    version: str,
    tag: str,
    dist: Path,
    root: Path,
    expected_commit: str | None = None,
    *,
    require_main_ancestry: bool = True,
) -> dict[str, object]:
    target = validate_target(
        version,
        tag,
        root,
        expected_commit,
        require_head=True,
        require_main_ancestry=require_main_ancestry,
    )
    expected_names = package_filenames(version)
    entries = list(directory.iterdir())
    require(all(p.is_file() and not p.is_symlink() for p in entries), "release input contains non-regular entries")
    require(
        {p.name for p in entries} == (expected_names | SIDECARS),
        "release input must contain exact wheel, sdist, release-manifest.json, SHA256SUMS, and server.json",
    )
    manifest = json.loads((directory / "release-manifest.json").read_text(encoding="utf-8"))
    require(manifest.get("package") == PACKAGE and manifest.get("version") == version, "manifest package/version mismatch")
    require(manifest.get("git_tag") == tag and manifest.get("intended_tag") == tag, "manifest tag mismatch")
    require(manifest.get("source_dirty") is False, "manifest source_dirty must be False")
    require(manifest.get("source_commit") == target["commit"], "manifest source_commit mismatch")
    require(manifest.get("source_tree") == target["tree"], "manifest source_tree mismatch")
    require(manifest.get("tag_object") == target["tag_object"], "manifest tag_object mismatch")
    require(manifest.get("plugin") == {"name": "academic-skills", "version": version}, "manifest plugin version mismatch")
    artifacts = manifest.get("artifacts")
    require(isinstance(artifacts, list) and len(artifacts) == 2, "manifest must list exactly 2 artifacts")
    require({a.get("filename") for a in artifacts if isinstance(a, dict)} == expected_names, "manifest filenames mismatch")

    verified = {}
    for art in artifacts:
        p = directory / art["filename"]
        actual = inspect_artifact(p, version, source_root=root)
        for k in ("sha256", "size_bytes", "file_count"):
            require(art.get(k) == actual[k], f"manifest {k} mismatch for {p.name}")
        verified[p.name] = actual

    sums: dict[str, str] = {}
    for line in (directory / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        m = re.fullmatch(r"([0-9a-f]{64}) [ *]([^/\\]+)", line)
        require(m is not None and m.group(2) not in sums, "invalid or duplicate SHA256SUMS line")
        sums[m.group(2)] = m.group(1)
    require(sums == {n: str(v["sha256"]) for n, v in verified.items()}, "SHA256SUMS differs from verified packages")

    server = json.loads((directory / "server.json").read_text(encoding="utf-8"))
    require(
        server.get("name") == "io.github.xngg1021/academic-research-kernel" and server.get("version") == version,
        "server.json name/version mismatch",
    )
    pkgs = server.get("packages")
    require(isinstance(pkgs, list) and len(pkgs) == 1, "server.json must declare 1 PyPI package")
    pkg0 = pkgs[0]
    require(
        pkg0.get("registryType") == "pypi"
        and pkg0.get("identifier") == PACKAGE
        and pkg0.get("version") == version
        and pkg0.get("transport", {}).get("type") == "stdio",
        "server.json PyPI package or stdio transport mismatch",
    )
    tagged_server = json.loads(_git(root, "show", f"{target['commit']}:server.json"))
    require(server == tagged_server, "server.json differs from tagged commit")

    require(dist.resolve() != directory.resolve(), "verified dist must differ from input directory")
    dist.mkdir(parents=True, exist_ok=True)
    require(not list(dist.iterdir()), "verified dist directory must be empty")
    for name in sorted(expected_names):
        shutil.copyfile(directory / name, dist / name)
    return manifest


def fetch_pypi_version(version: str) -> dict | None:
    validate_version_tag(version, f"v{version}")
    req = Request(
        f"https://pypi.org/pypi/{PACKAGE}/{version}/json",
        headers={"User-Agent": f"{PACKAGE}/release-gate", "Accept": "application/json"},
    )
    try:
        with controlled_urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def plan_pypi_upload(
    manifest: dict[str, object],
    verified_dist: Path,
    upload_dist: Path,
    published: dict | None,
    *,
    verify_only: bool = False,
) -> dict[str, object]:
    version = str(manifest["version"])
    validate_version_tag(version, str(manifest["git_tag"]))
    expected = {a["filename"]: a for a in manifest["artifacts"]}  # type: ignore[index]
    require(set(expected) == package_filenames(version), "upload plan filenames mismatch")
    require(verified_dist.resolve() != upload_dist.resolve(), "upload staging must differ from verified dist")
    require({p.name for p in verified_dist.iterdir()} == set(expected), "verified dist file set mismatch")
    for name, item in expected.items():
        p = verified_dist / name
        require(
            p.is_file()
            and not p.is_symlink()
            and hashlib.sha256(p.read_bytes()).hexdigest() == item["sha256"]
            and p.stat().st_size == item["size_bytes"],
            f"verified package mutated before upload planning: {name}",
        )

    remote: dict[str, dict] = {}
    if published is not None:
        info = published.get("info") or {}
        require(info.get("name") == PACKAGE and info.get("version") == version, "PyPI returned unexpected package/version")
        urls = published.get("urls")
        require(isinstance(urls, list), "PyPI urls list invalid")
        for u in urls:
            fn = u.get("filename")
            require(fn in expected and fn not in remote, f"PyPI has unexpected/duplicate file: {fn!r}")
            require(
                (u.get("digests") or {}).get("sha256") == expected[fn]["sha256"]
                and u.get("size") == expected[fn]["size_bytes"],
                f"PyPI same-version byte conflict for {fn}",
            )
            remote[fn] = u

    missing = sorted(set(expected) - set(remote))
    require((not verify_only) or (not missing), "verify-only requires both release artifacts already published on PyPI")
    upload_dist.mkdir(parents=True, exist_ok=True)
    require(not list(upload_dist.iterdir()), "upload staging directory must be empty")
    for fn in missing:
        shutil.copyfile(verified_dist / fn, upload_dist / fn)
    return {
        "version": version,
        "already_published": sorted(remote),
        "missing": missing,
        "upload_count": len(missing),
    }


def _scrubbed_env() -> dict[str, str]:
    env = dict(os.environ)
    for k in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        env.pop(k, None)
    return env


def run_command_smoke(cmd_prefix: list[str], expected_version: str) -> dict[str, object]:
    require(bool(cmd_prefix), "smoke command prefix cannot be empty")
    # Each uncached uvx invocation provisions a fresh environment before starting the CLI.
    cold_uvx = Path(cmd_prefix[0]).name.lower() in {"uvx", "uvx.exe"} and "--no-cache" in cmd_prefix
    with tempfile.TemporaryDirectory() as td:
        cwd = Path(td)
        opts = dict(cwd=cwd, env=_scrubbed_env(), text=True, encoding="utf-8", timeout=180.0 if cold_uvx else 30.0)
        v_out = subprocess.check_output([*cmd_prefix, "--version"], **opts).strip()
        require(expected_version in v_out, f"--version output {v_out!r} did not match {expected_version!r}")

        doc_out = subprocess.check_output([*cmd_prefix, "doctor", "--json"], **opts)
        doc = json.loads(doc_out)
        require(doc.get("status") == "ok" and doc.get("version") == expected_version, f"doctor failed: {doc}")
        require(doc.get("schema_resources", {}).get("count") == 26, "doctor schema count != 26")

        skill_dir = cwd / "exported-skill"
        sk_out = subprocess.check_output(
            [*cmd_prefix, "research", "skill", "--output", str(skill_dir)],
            **opts,
        )
        sk = json.loads(sk_out)
        require((skill_dir / "SKILL.md").is_file() and sk.get("version") == expected_version, "skill export smoke failed")

        # Real JSON-RPC 2.0 round-trip over stdio MCP
        rpc_reqs = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "release-gate", "version": "1.0"}}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "academic_check_percentage", "arguments": {"count": 8, "percent": 25.0, "n": 32}}}),
        ]) + "\n"
        mcp_proc = subprocess.run(
            [*cmd_prefix, "mcp"],
            input=rpc_reqs,
            capture_output=True,
            check=True,
            **opts,
        )
        lines = [json.loads(ln) for ln in mcp_proc.stdout.splitlines() if ln.strip()]
        require(len(lines) == 3, f"expected 3 JSON-RPC responses, got {len(lines)}")
        tools = lines[1]["result"]["tools"]
        require(len(tools) == 24, f"expected 24 MCP tools, got {len(tools)}")
        call_res = json.loads(lines[2]["result"]["content"][0]["text"])
        require(call_res.get("consistent") is True, f"MCP tool call check failed: {call_res}")
    return {"status": "ok", "version": expected_version, "mcp_tools": 24}


def run_standalone_mcp_smoke(mcp_cmd: list[str], expected_version: str) -> dict[str, object]:
    """Exercise the standalone `academic-research-kernel-mcp` executable over LSP Content-Length framing."""
    require(bool(mcp_cmd), "MCP command cannot be empty")
    env = _scrubbed_env()

    def _lsp_frame(obj: object) -> bytes:
        raw = json.dumps(obj).encode("utf-8")
        return (
            b"traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01\r\n"
            + f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
            + raw
        )

    reqs = (
        _lsp_frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        + _lsp_frame({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + _lsp_frame([
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "academic_check_percentage", "arguments": {"count": 8, "percent": 25.0, "n": 32}}},
        ])
    )
    with tempfile.TemporaryDirectory() as td:
        proc = subprocess.run(
            mcp_cmd,
            input=reqs,
            cwd=Path(td),
            env=env,
            capture_output=True,
            timeout=30,
            check=True,
        )
    raw_out = proc.stdout
    require(b"\r\r\n" not in raw_out, "standalone MCP server emitted malformed CR-CR-LF headers")
    require(raw_out.startswith(b"Content-Length: "), "standalone MCP server did not reply with Content-Length header")
    frames: list[object] = []
    pos = 0
    while pos < len(raw_out):
        sep = raw_out.find(b"\r\n\r\n", pos)
        require(sep != -1, "standalone MCP server emitted truncated LSP header")
        hdr = raw_out[pos:sep].decode("ascii")
        clen = int(hdr.split(":", 1)[1].strip())
        body_start = sep + 4
        frames.append(json.loads(raw_out[body_start : body_start + clen].decode("utf-8")))
        pos = body_start + clen
    require(len(frames) == 2, f"expected 2 LSP response frames, got {len(frames)}")
    init_resp, batch_resp = frames
    require(
        isinstance(init_resp, dict) and init_resp.get("result", {}).get("serverInfo", {}).get("version") == expected_version,
        "standalone MCP server version mismatch",
    )
    require(isinstance(batch_resp, list) and len(batch_resp) == 2, "standalone MCP batch did not return 2 items")
    require(len(batch_resp[0]["result"]["tools"]) == 24, "standalone MCP tools/list did not return 24 tools")
    tool_pay = json.loads(batch_resp[1]["result"]["content"][0]["text"])
    require(tool_pay.get("consistent") is True, f"standalone MCP batch tool call failed: {tool_pay}")
    return {"status": "ok", "version": expected_version}


def _venv_console_script(venv_dir: Path, script_name: str = "academic-research-kernel") -> Path:
    if os.name == "nt":
        for cand in (f"Scripts/{script_name}.exe", f"Scripts/{script_name}.cmd", f"Scripts/{script_name}"):
            p = venv_dir / cand
            if p.is_file():
                return p
        return venv_dir / f"Scripts/{script_name}.exe"
    return venv_dir / f"bin/{script_name}"


def _build_wheel_from_sdist(sdist_path: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    uv_bin = shutil.which("uv")
    if uv_bin:
        r = subprocess.run(
            [uv_bin, "build", "--wheel", "--no-create-gitignore", "--out-dir", str(out_dir), str(sdist_path)],
            env=_scrubbed_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        built = sorted(out_dir.glob("*.whl"))
        if r.returncode == 0 and len(built) == 1:
            return built[0]
    # Fallback: use current interpreter's pip wheel --no-deps (--no-build-isolation first when hatchling is present)
    for extra_flags in (["--no-deps", "--no-build-isolation"], ["--no-deps"]):
        for old_w in out_dir.glob("*.whl"):
            old_w.unlink()
        r_pip = subprocess.run(
            [sys.executable, "-m", "pip", "wheel", "--quiet", "--disable-pip-version-check", *extra_flags, str(sdist_path), "--wheel-dir", str(out_dir)],
            env=_scrubbed_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        built = sorted(out_dir.glob("*.whl"))
        if r_pip.returncode == 0 and len(built) == 1:
            return built[0]
    raise ValueError(f"Failed to build wheel from sdist {sdist_path}")


def run_package_acceptance(
    dist_dir: Path,
    *,
    source_root: Path | None = None,
    allow_unrooted: bool = False,
) -> dict[str, object]:
    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    require(len(wheels) == 1 and len(sdists) == 1, f"dist directory {dist_dir} must contain exactly 1 wheel and 1 sdist")
    m = re.match(rf"^{DIST_PREFIX}-(\d+\.\d+\.\d+)-py3-none-any\.whl$", wheels[0].name)
    require(m is not None, f"cannot parse version from wheel {wheels[0].name}")
    version = m.group(1)
    eff_root = safe_path(source_root, must_exist=True) if source_root is not None else None
    if eff_root is None and (Path.cwd() / "pyproject.toml").is_file() and (Path.cwd() / "src" / "academic_research_kernel").is_dir():
        eff_root = safe_path(Path.cwd(), must_exist=True)
    if not allow_unrooted:
        require(
            eff_root is not None and (eff_root / "pyproject.toml").is_file(),
            "run_package_acceptance requires a trusted source_root (--repo) unless allow_unrooted=True",
        )
    inspect_artifact(wheels[0], version, source_root=eff_root)
    inspect_artifact(sdists[0], version, source_root=eff_root)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        # 1. Isolated venv A: install published wheel and verify BOTH console script AND python -m
        venv_whl = tmp / "isolated-venv-wheel"
        venv.EnvBuilder(with_pip=True).create(venv_whl)
        py_whl = venv_whl / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run(
            [str(py_whl), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", str(wheels[0])],
            env=_scrubbed_env(),
            check=True,
        )
        cli_whl = _venv_console_script(venv_whl)
        mcp_whl = _venv_console_script(venv_whl, "academic-research-kernel-mcp")
        require(cli_whl.is_file(), f"installed wheel did not create console script {cli_whl}")
        require(mcp_whl.is_file(), f"installed wheel did not create MCP console script {mcp_whl}")
        res_whl = run_command_smoke([str(cli_whl)], version)
        run_standalone_mcp_smoke([str(mcp_whl)], version)
        run_command_smoke([str(py_whl), "-I", "-m", "academic_research_kernel"], version)

        # 2. Isolated venv B: build wheel from published sdist, inspect it, install it, and verify BOTH console scripts
        sdist_whl = _build_wheel_from_sdist(sdists[0], tmp / "sdist-built-wheel")
        inspect_artifact(sdist_whl, version, source_root=eff_root)
        venv_sd = tmp / "isolated-venv-sdist"
        venv.EnvBuilder(with_pip=True).create(venv_sd)
        py_sd = venv_sd / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run(
            [str(py_sd), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", str(sdist_whl)],
            env=_scrubbed_env(),
            check=True,
        )
        cli_sd = _venv_console_script(venv_sd)
        mcp_sd = _venv_console_script(venv_sd, "academic-research-kernel-mcp")
        require(cli_sd.is_file(), f"sdist-built wheel did not create console script {cli_sd}")
        require(mcp_sd.is_file(), f"sdist-built wheel did not create MCP console script {mcp_sd}")
        run_command_smoke([str(cli_sd)], version)
        run_standalone_mcp_smoke([str(mcp_sd)], version)
        return res_whl


def _write_github_outputs(path: Path | None, values: dict[str, object]) -> None:
    if path is not None:
        with path.open("a", encoding="utf-8") as fh:
            for k, v in values.items():
                fh.write(f"{k}={v}\n")


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    # Split '--' passthrough command for --distribution-smoke
    smoke_cmd: list[str] = []
    if "--" in argv:
        sep = argv.index("--")
        smoke_cmd = argv[sep + 1 :]
        argv = argv[:sep]

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("directory", nargs="?", type=Path)
    ap.add_argument("--version")
    ap.add_argument("--tag")
    ap.add_argument("--repo", type=Path, default=Path.cwd())
    ap.add_argument("--expected-commit")
    ap.add_argument("--validate-target", action="store_true")
    ap.add_argument("--allow-branch", action="store_true", help="skip origin/main ancestry check during local branch dry-runs")
    ap.add_argument("--write-bundle", type=Path, help="write release-manifest.json, SHA256SUMS, server.json, and packages to dir")
    ap.add_argument("--dist", type=Path, default=Path("dist"))
    ap.add_argument("--pypi-upload-dir", type=Path)
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--package-acceptance", action="store_true")
    ap.add_argument("--distribution-smoke", action="store_true")
    ap.add_argument("--expected-version")
    ap.add_argument("--github-output", type=Path)
    args = ap.parse_args(argv)

    if args.package_acceptance:
        res = run_package_acceptance(args.dist, source_root=args.repo)
        print(json.dumps(res))
        return 0

    if args.distribution_smoke:
        require(bool(args.expected_version), "--distribution-smoke requires --expected-version")
        cmd = smoke_cmd if smoke_cmd else [sys.executable, "-I", "-m", "academic_research_kernel"]
        res = run_command_smoke(cmd, args.expected_version)
        print(json.dumps(res))
        return 0

    require(bool(args.version and args.tag), "--version and --tag are required")
    req_main = not bool(args.allow_branch)

    if args.validate_target:
        target = validate_target(args.version, args.tag, args.repo, args.expected_commit, require_main_ancestry=req_main)
        _write_github_outputs(args.github_output, target)
        print(json.dumps(target))
        return 0

    if args.write_bundle is not None:
        manifest = write_release_bundle(args.dist, args.write_bundle, args.version, args.tag, args.repo, require_main_ancestry=req_main)
        print(json.dumps(manifest))
        return 0

    require(args.directory is not None, "release input directory is required")
    manifest = verify_release_directory(
        args.directory,
        args.version,
        args.tag,
        args.dist,
        args.repo,
        args.expected_commit,
        require_main_ancestry=req_main,
    )
    if args.pypi_upload_dir is not None:
        published = fetch_pypi_version(args.version)
        plan = plan_pypi_upload(manifest, args.dist, args.pypi_upload_dir, published, verify_only=args.verify_only)
        _write_github_outputs(args.github_output, {"upload_count": plan["upload_count"]})
        print(json.dumps(plan))
    else:
        print(json.dumps({"status": "verified", "version": args.version}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
