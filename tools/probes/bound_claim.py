"""Probe: bind a kernel execution to a *claim* at ingest time.

The binding table records `ingest_bound_claim_id`, which is null when an execution is
bound to an artifact alone. `_resolve_bound_claim_stance` suggests that passing
`bindings.claim_id` on research_artifact_ingest binds the execution to a claim and infers
the stance (supports/contradicts/qualifies) from the recomputation result.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

ARK = shutil.which("academic-research-kernel") or "academic-research-kernel"
os.environ.setdefault("ARK_EXECUTION_KEY_HEX", "a" * 64)


class Server:
    def __init__(self):
        self.p = subprocess.Popen([ARK, "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.n = 1

    def _read(self):
        for line in self.p.stdout:
            try:
                self.q.put(json.loads(line))
            except Exception:
                pass

    def call(self, method, params, timeout=120):
        rid = self.n
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        end = time.time() + timeout
        while time.time() < end:
            try:
                msg = self.q.get(timeout=max(0.1, end - time.time()))
            except queue.Empty:
                break
            if msg.get("id") == rid:
                return msg
        raise TimeoutError(method)

    def stop(self):
        try:
            self.p.kill()
        except Exception:
            pass


def payload(msg):
    try:
        c = msg["result"]["content"]
        return json.loads(c[0]["text"]) if c and "text" in c[0] else c
    except Exception:
        return msg


def rows(db, table):
    con = sqlite3.connect(str(db))
    try:
        cur = con.execute(f"select * from {table}")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        con.close()


def main() -> int:
    work = Path.cwd() / f"_bound_{int(time.time())}"
    work.mkdir(parents=True, exist_ok=True)
    db = work / "bound.db"
    s = Server()
    steps = {}
    try:
        s.call("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                              "clientInfo": {"name": "probe", "version": "0"}})
        s.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n")
        s.p.stdin.flush()
        steps["ingest_plain"] = payload(s.call("tools/call", {
            "name": "research_artifact_ingest",
            "arguments": {"db_path": str(db), "artifact_id": "A1", "kind": "data_snapshot",
                          "payload": {"path": "repo", "n": 1}}}))
        steps["claim_first"] = payload(s.call("tools/call", {
            "name": "claim_evidence_add",
            "arguments": {"db_path": str(db), "claim_id": "c1",
                          "claim_text": "the recomputation agrees with the reported p",
                          "evidence": [["A1", "supports", "repo"]]}}))
        s.call("tools/call", {"name": "academic_recompute_statistics",
                              "arguments": {"db_path": str(db), "t_stat": 2.5, "df": 20, "p_value": 0.02}})
        execs = rows(db, "kernel_executions")
        steps["kernel_executions"] = len(execs)
        if execs:
            eid = execs[-1]["execution_id"]
            steps["ingest_bound"] = payload(s.call("tools/call", {
                "name": "research_artifact_ingest",
                "arguments": {"db_path": str(db), "artifact_id": "A2", "kind": "quantitative_audit",
                              "execution_id": eid, "require_kernel_execution": True,
                              "bindings": {"claim_id": "c1"}}}))
            steps["strict"] = payload(s.call("tools/call", {
                "name": "claim_evidence_validate",
                "arguments": {"db_path": str(db), "strict_provenance": True}}))
    finally:
        s.stop()

    summary = (steps.get("strict") or {}).get("provenance_summary") or {}
    bindings = [
        {k: b.get(k) for k in ("artifact_id", "execution_id", "provenance_tier", "ingest_bound_claim_id")}
        for b in rows(db, "artifact_execution_bindings")
    ]
    res = dict(steps=steps, bindings=bindings,
               kernel_executed_edges=summary.get("kernel_executed_support_edges", 0),
               tables={t: len(rows(db, t)) for t in ("kernel_executions", "artifact_execution_bindings", "claim_evidence")},
               platform=sys.platform)
    Path("bound.json").write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(json.dumps(res, indent=2)[:2600])
    return 0 if bindings and bindings[0].get("ingest_bound_claim_id") == "c1" else 1


if __name__ == "__main__":
    sys.exit(main())
