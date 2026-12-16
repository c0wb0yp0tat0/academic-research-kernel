"""Collect run-emitted claims: artifacts in, one federated ledger out.

Each probe run uploads its own ark-runner.db beside the result it measured. This script
downloads those artifacts from a run, exports each database to CEG, imports them into one
collector ledger, and proves the result with both validators. No transcription, no retyping:
the runner wrote the claim, this only moves it.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ARK = os.environ.get("ARK_BIN") or "academic-research-kernel"
API = "https://api.github.com"


def gh(url: str, token: str, raw: bool = False):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token,
                                              "Accept": "application/vnd.github+json",
                                              "User-Agent": "hermes"})
    with urllib.request.urlopen(req, timeout=180) as r:
        if raw:
            return r.read()
        return json.loads(r.read() or b"{}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def download_zip(url: str, token: str, dest: Path) -> None:
    """Ask for the artifact with auth, take the signed Location, fetch it WITHOUT the header.

    Forwarding Authorization to the signed blob URL is what produced a 401 the first time
    this pattern was used, so the redirect is handled by hand.
    """
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token,
                                              "Accept": "application/vnd.github+json",
                                              "User-Agent": "hermes"})
    try:
        with opener.open(req, timeout=300) as r:
            location = r.geturl()
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise
        location = e.headers["Location"]
    req2 = urllib.request.Request(location, headers={"User-Agent": "hermes"})
    with urllib.request.urlopen(req2, timeout=300) as r2:
        dest.write_bytes(r2.read())


def ark(*args, cwd=None):
    return subprocess.run([ARK, "ledger", *args], capture_output=True, text=True, cwd=cwd)


def main() -> int:
    repo = sys.argv[1] if len(sys.argv) > 1 else "c0wb0yp0tat0/hermes-agent"
    run_id = sys.argv[2] if len(sys.argv) > 2 else None
    out_db = Path(sys.argv[3] if len(sys.argv) > 3 else "ark-runners.db")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print("GH_TOKEN missing")
        return 2
    if not run_id:
        runs = gh(f"{API}/repos/{repo}/actions/runs?per_page=20", token)["workflow_runs"]
        cands = [r for r in runs if "copycat" in r["name"] and r["conclusion"] == "success"]
        if not cands:
            print("no successful copycat run")
            return 1
        run_id = str(cands[0]["id"])
    arts = gh(f"{API}/repos/{repo}/actions/runs/{run_id}/artifacts", token)["artifacts"]
    arts = [a for a in arts if "copycat" in a["name"]]
    if not arts:
        print("no copycat artifacts on run", run_id)
        return 1

    collected = []
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for a in arts:
            zp = tmp / (a["name"] + ".zip")
            download_zip(a["archive_download_url"], token, zp)
            with zipfile.ZipFile(zp) as z:
                names = z.namelist()
                dbs = [n for n in names if n.endswith(".db")]
                if not dbs:
                    print("no db in", a["name"], names)
                    continue
                for n in dbs:
                    target = tmp / f"{a['name']}__{Path(n).name}"
                    target.write_bytes(z.read(n))
                    collected.append((a["name"], target))
        print("downloaded", len(collected), "ledger databases from run", run_id)

        if out_db.exists():
            out_db.unlink()
        first = True
        for name, db in collected:
            exp = ark("--db", str(db), "--action", "export-ceg")
            if exp.returncode != 0:
                print("export failed", name, (exp.stderr or exp.stdout)[-200:])
                continue
            ceg = tmp / (name + ".ceg.json")
            ceg.write_text(exp.stdout, encoding="utf-8")
            imp = ark("--db", str(out_db), "--action", "import-ceg", "--payload-file", str(ceg))
            print("import", name, imp.returncode, (imp.stdout or imp.stderr).strip()[:120])
            first = False

        for action in ("validate-ceg", "validate-decisions"):
            v = ark("--db", str(out_db), "--action", action)
            ok = '"valid": true' in (v.stdout or "")
            print(action, "valid" if ok else "INVALID")
            if not ok:
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
