"""Quantitative audit, statistical recomputation, table forensics, and meta-analysis MCP handlers."""
from __future__ import annotations

from dataclasses import asdict
import math
from typing import Any, Callable, Mapping, Optional

from ._stdlib import safe_path, thaw


def _canonical_payload_from_execution(eff_kind: str, exec_rec: Mapping[str, Any]) -> dict[str, Any]:
    from .state_db import canonical_payload_from_execution

    return canonical_payload_from_execution(eff_kind, exec_rec)


def _resolve_executed_artifact_payload(
    kind: Optional[str],
    exec_rec: Mapping[str, Any],
    caller_payload: Any = None,
    *,
    _has_caller_payload: bool = True,
) -> tuple[str, dict[str, Any]]:
    from .state_db import OMIT_PAYLOAD, resolve_executed_artifact_payload

    return resolve_executed_artifact_payload(kind, exec_rec, caller_payload if _has_caller_payload else OMIT_PAYLOAD)


def _tool_academic_check_percentage(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    rec_mod = srv._mod("recompute")
    denom = a.get("sample_size", a.get("n", a.get("denominator")))
    if isinstance(a["count"], bool) or isinstance(denom, bool):
        raise TypeError("count and sample_size must be integers, not booleans")
    pct_res = rec_mod.check_percentage(a["count"], a["percent"], denominator=denom, decimals=a.get("decimals"))
    pct_cons = pct_res.get("consistent") if isinstance(pct_res.get("consistent"), bool) else None
    return srv._register_kernel_execution(
        "academic_check_percentage",
        a,
        pct_res,
        verification_scope="statistical_numerical_consistency",
        consistent=pct_cons,
    )


def _tool_academic_recompute_statistics(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    rec_mod = srv._mod("recompute")
    if "params" in a:
        if "kind" not in a or a["kind"] is None:
            raise ValueError("Dispatch mode with 'params' requires 'kind'")
        extra_stat_keys = set(a) - {"params", "kind", "db_path"}
        if extra_stat_keys:
            raise ValueError(f"Cannot mix kind+params dispatch with flat statistical fields: {sorted(extra_stat_keys)}")
        p = dict(a["params"] or {})
        dispatch = {
            "t": rec_mod.p_from_t,
            "f": rec_mod.p_from_f,
            "chi2": rec_mod.p_from_chi2,
            "z": rec_mod.z_from_beta_se,
            "cohens_d": rec_mod.cohens_d,
            "ci": rec_mod.check_ci_consistency,
            "power": rec_mod.achieved_power_ttest,
            "required_sample_size": rec_mod.required_n_ttest,
            "required-sample-size": rec_mod.required_n_ttest,
            "required_n": rec_mod.required_n_ttest,
            "stat_p_consistency": rec_mod.check_stat_p_consistency,
        }
        if a["kind"] not in dispatch:
            raise ValueError(f"Unsupported statistics kind: {a['kind']!r}")
        res_k = dispatch[a["kind"]](**p)
        cons_k = res_k.get("consistent") if isinstance(res_k.get("consistent"), bool) else None
        return srv._register_kernel_execution(
            "academic_recompute_statistics",
            a,
            res_k,
            verification_scope="statistical_numerical_consistency",
            consistent=cons_k,
        )

    if "df" in a and "t_stat" not in a and "chi2_stat" not in a:
        raise ValueError("'df' requires 't_stat' or 'chi2_stat'")

    out_stat: dict[str, Any] = {}
    partial_errors: dict[str, str] = {}
    verdict_flags: list[Optional[bool]] = []

    def _agg_tri_bool(vals: Any) -> Optional[bool]:
        items = list(vals)
        if False in items:
            return False
        if None in items:
            return None
        return True
    has_reported_p = ("p_value" in a and a["p_value"] is not None) or (
        "p_value_literal" in a and a["p_value_literal"] is not None
    )
    p_op_raw = a.get("p_operator")
    p_op = "=" if p_op_raw in (None, "==") else str(p_op_raw).strip()

    def _attach_stat_consistency(kind_tag: str, stat_val: Any, df1_val: Any, df2_val: Any = None, *, recomputed_p: float) -> None:
        import re as _re
        from decimal import Decimal, InvalidOperation

        raw_lit = a.get("p_value_literal")
        eff_op = p_op
        clean_lit: Optional[str] = None
        if isinstance(raw_lit, str) and raw_lit.strip():
            s_lit = _re.sub(r"^\s*[pP]\s*", "", raw_lit.strip())
            m_op = _re.match(r"^(<=|>=|==|<|>|=)\s*(.+)$", s_lit)
            if m_op:
                parsed_op_raw, num_part = m_op.group(1), m_op.group(2).strip()
                parsed_op = "=" if parsed_op_raw == "==" else parsed_op_raw
                if p_op_raw is not None and p_op != parsed_op:
                    raise ValueError(
                        f"Conflicting p_operator={p_op_raw!r} and operator in p_value_literal={raw_lit!r}"
                    )
                eff_op = parsed_op
                clean_lit = ("0" + num_part) if num_part.startswith(".") else num_part
            else:
                clean_lit = ("0" + s_lit) if s_lit.startswith(".") else s_lit

        has_num_p = "p_value" in a and a["p_value"] is not None
        if has_num_p:
            if isinstance(a["p_value"], bool):
                raise TypeError("p_value must be a number, not bool")
            num_p = float(a["p_value"])
            if not math.isfinite(num_p) or not (0.0 <= num_p <= 1.0):
                raise ValueError("报告 p 值须在 [0,1]")
        if clean_lit is not None:
            try:
                lit_dec = Decimal(clean_lit)
            except InvalidOperation as exc:
                raise ValueError(f"Invalid p_value_literal: {raw_lit!r}") from exc
            if not lit_dec.is_finite() or not (Decimal(0) <= lit_dec <= Decimal(1)):
                raise ValueError("报告 p_value_literal 须在 [0,1]")
            if has_num_p and Decimal(str(a["p_value"])) != lit_dec:
                spc_num = rec_mod.check_stat_p_consistency(
                    kind_tag,
                    stat_val,
                    df1_val,
                    df2_val,
                    reported_p=a["p_value"],
                    p_decimals=a.get("p_value_decimals"),
                    stat_literal=a.get("stat_literal"),
                    stat_decimals=a.get("stat_decimals"),
                    op=p_op,
                )
                spc_lit = rec_mod.check_stat_p_consistency(
                    kind_tag,
                    stat_val,
                    df1_val,
                    df2_val,
                    reported_p=clean_lit,
                    reported_p_literal=clean_lit,
                    stat_literal=a.get("stat_literal"),
                    stat_decimals=a.get("stat_decimals"),
                    op=eff_op,
                )
                both_ok = bool(spc_num["consistent"] is True and spc_lit["consistent"] is True)
                conflict_entry = {
                    "consistent": False,
                    "dual_p_input_conflict": True,
                    "numeric_check": spc_num,
                    "literal_check": spc_lit,
                    "note": "Numeric p_value and p_value_literal disagree",
                    "both_individually_consistent": both_ok,
                }
                by_t_conf = out_stat.setdefault("stat_p_consistency_by_test", {})
                by_t_conf[kind_tag] = conflict_entry
                out_stat["stat_p_consistency"] = (
                    conflict_entry
                    if len(by_t_conf) == 1
                    else {"consistent": False, "by_test": dict(by_t_conf)}
                )
                pm_conf = out_stat.setdefault("p_match_by_test", {})
                pm_conf[kind_tag] = {
                    "consistent": False,
                    "error": "p_value conflicts with p_value_literal",
                }
                out_stat["p_match"] = (
                    pm_conf[kind_tag]
                    if len(pm_conf) == 1
                    else {"consistent": False, "by_test": dict(pm_conf)}
                )
                verdict_flags.append(False)
                return

        rep_val = a["p_value"] if has_num_p else clean_lit
        spc = rec_mod.check_stat_p_consistency(
            kind_tag,
            stat_val,
            df1_val,
            df2_val,
            reported_p=rep_val,
            reported_p_literal=clean_lit,
            p_decimals=a.get("p_value_decimals"),
            stat_literal=a.get("stat_literal"),
            stat_decimals=a.get("stat_decimals"),
            op=eff_op,
        )
        by_test = out_stat.setdefault("stat_p_consistency_by_test", {})
        by_test[kind_tag] = spc
        if len(by_test) == 1:
            out_stat["stat_p_consistency"] = spc
        else:
            out_stat["stat_p_consistency"] = {
                "consistent": _agg_tri_bool(v.get("consistent") for v in by_test.values()),
                "by_test": dict(by_test),
            }
        if eff_op == "=":
            if recomputed_p is None:
                pm_res = {
                    "consistent": None,
                    "status": spc.get("status", "unsupported_domain"),
                    "confidence": "low",
                    "reported": float(rep_val) if isinstance(rep_val, (int, float)) else str(rep_val),
                    "recomputed": None,
                }
            else:
                pm_res = rec_mod.check_p_match(
                    rep_val,
                    recomputed_p,
                    decimals=a.get("p_value_decimals"),
                    reported_literal=clean_lit,
                )
                if recomputed_p < 1e-300:
                    pm_res = dict(pm_res)
                    pm_res["consistent"] = spc.get("point_consistent")
                    pm_res["confidence"] = spc.get("confidence", "low")
            pm_by = out_stat.setdefault("p_match_by_test", {})
            pm_by[kind_tag] = pm_res
            if len(pm_by) == 1:
                out_stat["p_match"] = pm_res
            else:
                out_stat["p_match"] = {
                    "consistent": _agg_tri_bool(v.get("consistent") for v in pm_by.values()),
                    "by_test": dict(pm_by),
                }
        verdict_flags.append(spc.get("consistent"))

    def _run_part(label: str, fn: Callable[[], None]) -> None:
        try:
            fn()
        except (ValueError, TypeError):
            raise
        except Exception as exc:
            partial_errors[label] = f"{type(exc).__name__}: {exc}"

    if "t_stat" in a:
        def _do_t() -> None:
            if "df" not in a:
                raise ValueError("'t_stat' requires 'df'")
            r = rec_mod.p_from_t(a["t_stat"], a["df"], reported=a.get("p_value"))
            out_stat.update(recomputed_p=r["recomputed"], p_receipt=r)
            if has_reported_p:
                _attach_stat_consistency("t", a["t_stat"], a["df"], recomputed_p=r["recomputed"])
        _run_part("t_test", _do_t)

    if "f_stat" in a:
        def _do_f() -> None:
            if "df1" not in a or "df2" not in a:
                raise ValueError("'f_stat' requires 'df1' and 'df2'")
            r = rec_mod.p_from_f(a["f_stat"], a["df1"], a["df2"], reported=a.get("p_value"))
            out_stat.update(f_receipt=r, recomputed_f_p=r["recomputed"])
            if has_reported_p:
                _attach_stat_consistency("f", a["f_stat"], a["df1"], a["df2"], recomputed_p=r["recomputed"])
        _run_part("f_test", _do_f)

    if "chi2_stat" in a:
        def _do_chi2() -> None:
            chi_df = a.get("chi2_df", a.get("df"))
            if chi_df is None:
                raise ValueError("'chi2_stat' requires 'chi2_df' or 'df'")
            r = rec_mod.p_from_chi2(a["chi2_stat"], chi_df, reported=a.get("p_value"))
            out_stat.update(chi2_receipt=r, recomputed_chi2_p=r["recomputed"])
            if has_reported_p:
                _attach_stat_consistency("chi2", a["chi2_stat"], chi_df, recomputed_p=r["recomputed"])
        _run_part("chi2_test", _do_chi2)

    if "beta" in a or "se" in a:
        def _do_z() -> None:
            r = rec_mod.z_from_beta_se(a["beta"], a["se"], reported=a.get("z_value"))
            out_stat.update(recomputed_z=r["recomputed"]["z"], recomputed_z_p=r["recomputed"]["p"], z_receipt=r)
            if has_reported_p:
                _attach_stat_consistency("z", r["recomputed"]["z"], None, recomputed_p=r["recomputed"]["p"])
        _run_part("z_test", _do_z)

    if "ci_estimate" in a:
        def _do_ci() -> None:
            ci_r = rec_mod.check_ci_consistency(
                a["ci_estimate"],
                a["ci_lower"],
                a["ci_upper"],
                level=a.get("ci_level", 0.95),
                log_scale=a.get("ci_log_scale", False),
                ci_method=a.get("ci_method"),
            )
            out_stat["ci_consistency"] = ci_r
            if "consistent" in ci_r:
                verdict_flags.append(ci_r.get("consistent"))
        _run_part("ci_consistency", _do_ci)

    if "cell_a" in a:
        _run_part(
            "or_rr",
            lambda: out_stat.update(
                or_rr=rec_mod.or_rr_from_2x2(
                    a["cell_a"], a["cell_b"], a["cell_c"], a["cell_d"], level=a.get("ci_level", 0.95)
                )
            ),
        )

    if any(k in a for k in ("mean1", "sd1", "n1", "mean2", "sd2", "n2")):
        def _do_d() -> None:
            r = rec_mod.cohens_d(a["mean1"], a["sd1"], a["n1"], a["mean2"], a["sd2"], a["n2"])
            out_stat.update(r["recomputed"] if isinstance(r.get("recomputed"), dict) else r)
        _run_part("effect_size", _do_d)

    if "check_sd" in a:
        def _do_sd() -> None:
            sd_r = rec_mod.check_sd_possible(a["check_sd"], a["scale_min"], a["scale_max"], n=a.get("sample_n"))
            out_stat["sd_possible"] = sd_r
            if "consistent" in sd_r:
                verdict_flags.append(sd_r.get("consistent"))
        _run_part("sd_possible", _do_sd)

    if "sample_df" in a:
        def _do_sdf() -> None:
            sdf_r = rec_mod.check_sample_size_from_df(
                a["sample_df"], a["reported_n"], kind=a.get("df_kind", "ttest_2sample"), n_params=a.get("n_params")
            )
            out_stat["sample_size_from_df"] = sdf_r
            if "consistent" in sdf_r:
                verdict_flags.append(sdf_r.get("consistent"))
        _run_part("sample_size_from_df", _do_sdf)

    if "effect_size_d" in a:
        if "power_n1" in a:
            _run_part(
                "achieved_power",
                lambda: out_stat.update(
                    achieved_power=rec_mod.achieved_power_ttest(
                        a["effect_size_d"], a["power_n1"], n2=a.get("power_n2"), alpha=a.get("alpha", 0.05)
                    )
                ),
            )
        if "target_power" in a or "power_n1" not in a:
            def _do_req_n() -> None:
                rn = rec_mod.required_n_ttest(
                    a["effect_size_d"],
                    power=a.get("target_power", 0.8),
                    alpha=a.get("alpha", 0.05),
                    ratio=a.get("sample_ratio", 1.0),
                )
                out_stat["required_sample_size"] = rn
                out_stat["required_n"] = rn

            _run_part("required_sample_size", _do_req_n)

    if not out_stat and not partial_errors:
        raise ValueError("No statistical parameters provided to academic_recompute_statistics")
    if partial_errors:
        if not out_stat:
            raise ValueError("; ".join(f"{k}: {v}" for k, v in partial_errors.items()))
        out_stat["partial_failure"] = partial_errors
    eff_cons: Optional[bool] = None
    if partial_errors:
        eff_cons = False if (False in verdict_flags) else None
        if eff_cons is False:
            out_stat["consistent"] = False
    elif verdict_flags:
        eff_cons = _agg_tri_bool(verdict_flags)
        out_stat["consistent"] = eff_cons
    return srv._register_kernel_execution(
        "academic_recompute_statistics",
        a,
        out_stat,
        verification_scope="statistical_numerical_consistency",
        consistent=eff_cons,
    )


def _tool_academic_table_forensics(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    rec_mod = srv._mod("recompute")
    out: dict[str, Any] = {}
    if a.get("partition") is not None:
        pt = a["partition"]
        out["partition_conservation"] = rec_mod.check_partition_conservation(
            pt["total"],
            pt["parts"],
            reported_shares=pt.get("reported_shares"),
            tol=pt.get("tol", 0),
            share_tol_pct=pt.get("share_tol_pct", 0.5),
            share_unit=pt.get("share_unit", "auto"),
        )
    if a.get("ablation_matrix") is not None:
        ab = a["ablation_matrix"]
        mat = ab["matrix"] if isinstance(ab, dict) else ab
        out["ablation_delta_regularity"] = rec_mod.check_ablation_delta_regularity(
            mat,
            baseline_col=a.get("ablation_baseline_col", ab.get("baseline_col", 0) if isinstance(ab, dict) else 0),
            min_rows=a.get("ablation_min_rows", ab.get("min_rows", 3) if isinstance(ab, dict) else 3),
            tol=a.get("ablation_tol", ab.get("tol", 1e-9) if isinstance(ab, dict) else 1e-9),
        )
    if a.get("storage_bandwidth") is not None:
        sb = a["storage_bandwidth"]
        out["storage_bandwidth_bounds"] = rec_mod.check_storage_bandwidth_bounds(**sb)
    if not out:
        raise ValueError("Provide at least one of: partition, ablation_matrix, storage_bandwidth")
    tf_vals = [v.get("consistent") for v in out.values() if isinstance(v, dict) and "consistent" in v]
    tf_cons: Optional[bool] = False if (False in tf_vals) else (None if (None in tf_vals) else True)
    out["consistent"] = tf_cons
    return srv._register_kernel_execution(
        "academic_table_forensics",
        a,
        out,
        verification_scope="table_arithmetic_conservation",
        consistent=tf_cons,
    )


def _tool_academic_meta_analyze(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    mc = srv._mod("meta_core")
    studies = a["studies"]
    if not studies:
        raise ValueError("studies must be a non-empty list")
    yi: list[float] = []
    vi: list[float] = []
    for idx, s in enumerate(studies):
        ry, rv = s["yi"], s["vi"]
        if isinstance(ry, bool) or isinstance(rv, bool):
            raise TypeError(f"studies[{idx}] yi/vi must be numbers, not booleans")
        yv, vv = float(ry), float(rv)
        if not (math.isfinite(yv) and math.isfinite(vv)) or vv <= 0:
            raise ValueError(f"studies[{idx}] requires finite yi and positive finite vi")
        yi.append(yv)
        vi.append(vv)
    loo = [asdict(r) for r in mc.leave_one_out(yi, vi)] if len(yi) >= 2 else []
    bias = None
    if len(yi) >= 3:
        try:
            icp, tv, pv = mc.egger_test(yi, vi)
            egger_out = {
                "status": "ok",
                "intercept": icp,
                "t": tv if math.isfinite(tv) else None,
                "p": pv if math.isfinite(pv) else None,
            }
        except (ValueError, ZeroDivisionError) as exc:
            egger_out = {"status": "not_estimable", "reason": str(exc)}
        try:
            tf_out = mc.trim_and_fill(yi, vi)
        except (ValueError, ZeroDivisionError) as exc:
            tf_out = {"status": "not_estimable", "reason": str(exc)}
        bias = {"egger": egger_out, "trim_and_fill": tf_out}
    out_meta: dict[str, Any] = {
        "study_count": len(yi),
        "fixed_effect": asdict(mc.pool_fixed(yi, vi)),
        "random_effects_dl": asdict(mc.pool_random(yi, vi)),
        "leave_one_out": loo,
        "publication_bias": bias,
    }
    if all(isinstance(s.get("subgroup"), str) and s["subgroup"].strip() for s in studies):
        groups = [s["subgroup"].strip() for s in studies]
        if len(set(groups)) >= 2:
            out_meta["subgroup_analysis"] = mc.subgroup_analysis(yi, vi, groups)
    if len(yi) >= 3 and all(isinstance(s.get("moderator"), (int, float)) and not isinstance(s.get("moderator"), bool) for s in studies):
        mods = [float(s["moderator"]) for s in studies]
        if len(set(mods)) >= 2:
            out_meta["meta_regression"] = mc.meta_regression(yi, vi, mods)
    return out_meta


QUANT_TOOL_HANDLERS = {
    "academic_check_percentage": _tool_academic_check_percentage,
    "academic_recompute_statistics": _tool_academic_recompute_statistics,
    "academic_table_forensics": _tool_academic_table_forensics,
    "academic_meta_analyze": _tool_academic_meta_analyze,
}
