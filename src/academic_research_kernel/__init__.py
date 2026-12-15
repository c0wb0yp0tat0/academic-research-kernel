"""Installed deterministic academic research kernel (Occam stdlib edition)."""
from __future__ import annotations

import importlib
from typing import Any

from ._version import __version__

_LAZY_PUBLIC_EXPORTS: dict[str, tuple[str, str]] = {
    "ResearchStateDB": ("state_db", "ResearchStateDB"),
    "validate_ceg_semantics": ("_state_validators", "validate_ceg_semantics"),
    "validate_decision_ledger_semantics": ("_state_validators", "validate_decision_ledger_semantics"),
    "validate_lineage_receipt_semantics": ("_state_validators", "validate_lineage_receipt_semantics"),
    "validate_computation_artifact_semantics": ("_state_validators", "validate_computation_artifact_semantics"),
    "normalize_historical_export": ("interop", "normalize_historical_export"),
    "cohens_d": ("recompute", "cohens_d"),
    "p_from_t": ("recompute", "p_from_t"),
    "p_from_f": ("recompute", "p_from_f"),
    "p_from_chi2": ("recompute", "p_from_chi2"),
    "z_from_beta_se": ("recompute", "z_from_beta_se"),
    "check_ci_consistency": ("recompute", "check_ci_consistency"),
    "or_rr_from_2x2": ("recompute", "or_rr_from_2x2"),
    "achieved_power_ttest": ("recompute", "achieved_power_ttest"),
    "check_p_match": ("recompute", "check_p_match"),
    "check_percentage": ("recompute", "check_percentage"),
}

__all__ = ["__version__", *_LAZY_PUBLIC_EXPORTS.keys()]


def __getattr__(name: str) -> Any:
    target = _LAZY_PUBLIC_EXPORTS.get(name)
    if target is not None:
        mod_name, attr_name = target
        mod = importlib.import_module(f".{mod_name}", __name__)
        val = getattr(mod, attr_name)
        globals()[name] = val
        return val
    # Allow subpackage/module lazy access (e.g. `from academic_research_kernel import verify_work`)
    try:
        mod = importlib.import_module(f".{name}", __name__)
        globals()[name] = mod
        return mod
    except ModuleNotFoundError as exc:
        if exc.name in (f"{__name__}.{name}", name):
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
        raise


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))
