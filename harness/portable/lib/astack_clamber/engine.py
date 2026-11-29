"""Vectored, pooled, concentration-scaled optimization ledger engine (`astack-clamber-ledger`)."""
from __future__ import annotations

import math
import statistics
from typing import Any

from astack_ledger.engine import (
    ModelSpec,
    ValidationError,
    _is_blocked_text,
    _receipt_failure_status,
    load_dispatch_receipts,
)

from .stats import (
    bootstrap_cis,
    brown_forsythe_sigma_test,
    check_amdahl,
    describe_samples,
    holm_bonferroni,
    mann_whitney_u,
    min_samples_for_1sigma_mde,
)

_EPS = 1e-12
_SQRT_EPS = 1e-9
_VALID_DIRECTIONS = ("lower_is_better", "higher_is_better")
_FAILED_STATUSES = frozenset({"failed", "blocked", "timed_out", "unreachable"})
_ORTHOGONAL_LEVERS = (
    "eliminate_work",
    "algorithm_or_layout",
    "cut_variance_jitter",
    "efficiency_scalar_or_simd",
    "defer_off_hot_path",
    "parallelize",
)
_RESEARCH_LENSES = (
    "cpu_and_offcpu_flamegraph",
    "hardware_roofline_and_ceiling",
    "variance_alloc_and_lock_jitter",
    "prior_art_algorithms_and_layouts",
)


def _req_str(val: Any, ctx: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValidationError(f"{ctx} must be a non-empty string")
    return val.strip()


def _parse_finite_float(val: Any, ctx: str, default: float) -> float:
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValidationError(f"{ctx} must be a finite number")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{ctx} must be a finite number") from exc
    if not math.isfinite(num):
        raise ValidationError(f"{ctx} must be a finite number")
    return num


def _parse_nonneg_int(val: Any, ctx: str, default: int = 0) -> int:
    if val is None:
        return default
    if isinstance(val, bool) or isinstance(val, float):
        raise ValidationError(f"{ctx} must be a non-negative integer")
    try:
        num = int(val)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{ctx} must be a non-negative integer") from exc
    if num < 0:
        raise ValidationError(f"{ctx} must be a non-negative integer")
    return num


def _parse_nonneg_float(val: Any, ctx: str) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) < 0.0:
        raise ValidationError(f"{ctx} must be a finite number >= 0")
    return float(val)


def _parse_unit_float(val: Any, ctx: str, default: float) -> float:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or not (0.0 <= float(val) <= 1.0):
        raise ValidationError(f"{ctx} must be a finite number in [0.0, 1.0]")
    return float(val)


def _parse_float_list(raw: Any, ctx: str) -> list[float]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValidationError(f"{ctx} must be a list of numbers")
    out: list[float] = []
    for i, x in enumerate(raw):
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(float(x)):
            raise ValidationError(f"{ctx}[{i}] must be a finite number")
        out.append(float(x))
    return out


def _parse_model(raw: Any, ctx: str) -> ModelSpec:
    if not isinstance(raw, dict):
        raise ValidationError(f"{ctx} must be an object with provider and model")
    prov = _req_str(raw.get("provider"), f"{ctx}.provider")
    mod = _req_str(raw.get("model"), f"{ctx}.model")
    eff = str(raw.get("effort") or "").strip() or None
    cost = _parse_nonneg_float(raw.get("cost_minutes"), f"{ctx}.cost_minutes")
    if cost is not None and cost <= 0.0:
        raise ValidationError(f"{ctx}.cost_minutes must be > 0")
    return ModelSpec(prov, mod, eff, cost)


def _parse_secondary_map(raw: Any, ctx: str) -> dict[str, list[float]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValidationError(f"{ctx} must be an object mapping metric -> sample list")
    return {str(k).strip(): _parse_float_list(v, f"{ctx}.{k}") for k, v in raw.items() if str(k).strip()}


def _parse_guardrails(raw: Any) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValidationError("guardrails must be an object")
    out: dict[str, dict[str, Any]] = {}
    for k, spec in raw.items():
        if not isinstance(spec, dict):
            raise ValidationError(f"guardrails.{k} must be an object")
        direction = str(spec.get("direction") or "lower_is_better").strip()
        if direction not in _VALID_DIRECTIONS:
            raise ValidationError(f"guardrails.{k}.direction must be one of {_VALID_DIRECTIONS}")
        out[str(k).strip()] = {
            "direction": direction,
            "max_value": _parse_nonneg_float(spec.get("max_value"), f"guardrails.{k}.max_value"),
            "min_value": _parse_nonneg_float(spec.get("min_value"), f"guardrails.{k}.min_value"),
            "max_regression_ratio": _parse_nonneg_float(spec.get("max_regression_ratio"), f"guardrails.{k}.max_regression_ratio"),
        }
    return out


def _parse_config(payload: dict[str, Any]) -> dict[str, Any]:
    raw_wp = payload.get("worker_pool")
    if not isinstance(raw_wp, list) or not raw_wp:
        raise ValidationError("worker_pool must be a non-empty list")
    worker_pool = [_parse_model(m, f"worker_pool[{i}]") for i, m in enumerate(raw_wp)]
    raw_rp = payload.get("researcher_pool") or []
    if not isinstance(raw_rp, list):
        raise ValidationError("researcher_pool must be a list")
    researcher_pool = [_parse_model(m, f"researcher_pool[{i}]") for i, m in enumerate(raw_rp)]

    unreach_raw = payload.get("unreachable_models") or []
    if not isinstance(unreach_raw, list):
        raise ValidationError("unreachable_models must be a list")
    unreachable = {
        _parse_model(u, f"unreachable_models[{i}]").key: str(u.get("reason") or "unreachable").strip()
        for i, u in enumerate(unreach_raw)
    }

    metric_raw = payload.get("metric") if isinstance(payload.get("metric"), dict) else {}
    direction = str(metric_raw.get("direction") or "lower_is_better").strip()
    if direction not in _VALID_DIRECTIONS:
        raise ValidationError(f"metric.direction must be one of {_VALID_DIRECTIONS}")
    alpha = _parse_finite_float(metric_raw.get("alpha"), "metric.alpha", 0.05)
    if not (0.0 < alpha < 0.5):
        raise ValidationError("metric.alpha must be in (0, 0.5)")
    target_val = _parse_nonneg_float(metric_raw.get("target_value"), "metric.target_value")

    budget_raw = payload.get("budget")
    if budget_raw is not None and not isinstance(budget_raw, dict):
        raise ValidationError("budget must be an object")
    budget_minutes = _parse_nonneg_float(budget_raw.get("budget_minutes"), "budget.budget_minutes") if isinstance(budget_raw, dict) else None
    elapsed_minutes = (_parse_nonneg_float(budget_raw.get("elapsed_minutes"), "budget.elapsed_minutes") or 0.0) if isinstance(budget_raw, dict) else 0.0
    max_budget = _parse_nonneg_float(budget_raw.get("max_budget_minutes"), "budget.max_budget_minutes") if isinstance(budget_raw, dict) else None
    max_wave = budget_raw.get("max_wave_workers") if isinstance(budget_raw, dict) else None
    if max_wave is not None and (isinstance(max_wave, bool) or not isinstance(max_wave, int) or max_wave < 1):
        raise ValidationError("budget.max_wave_workers must be a positive integer")

    base_raw = payload.get("baseline") if isinstance(payload.get("baseline"), dict) else {}
    base_samples = _parse_float_list(base_raw.get("samples"), "baseline.samples")
    base_secondary = _parse_secondary_map(base_raw.get("secondary"), "baseline.secondary")

    attempt_floor = _parse_nonneg_int(payload.get("attempt_floor"), "attempt_floor", 0)
    completed_attempts = _parse_nonneg_int(payload.get("completed_attempts"), "completed_attempts", 0)
    zero_win_waves = _parse_nonneg_int(payload.get("consecutive_zero_win_waves"), "consecutive_zero_win_waves", 0)
    return {
        "target": str(payload.get("target") or "").strip(),
        "metric_name": str(metric_raw.get("name") or "primary_metric").strip(),
        "metric_unit": str(metric_raw.get("unit") or "").strip(),
        "direction": direction,
        "alpha": alpha,
        "target_value": target_val,
        "guardrails": _parse_guardrails(payload.get("guardrails")),
        "worker_pool": worker_pool,
        "worker_by_key": {m.key: m for m in worker_pool},
        "reachable_workers": [m for m in worker_pool if m.key not in unreachable],
        "researcher_pool": researcher_pool,
        "researcher_by_key": {m.key: m for m in researcher_pool},
        "reachable_researchers": [m for m in researcher_pool if m.key not in unreachable],
        "unreachable": unreachable,
        "budget_minutes": budget_minutes,
        "elapsed_minutes": elapsed_minutes,
        "max_budget_minutes": max_budget,
        "max_wave_workers": max_wave,
        "base_samples": base_samples,
        "base_secondary": base_secondary,
        "attempt_floor": max(0, attempt_floor),
        "completed_attempts": max(0, completed_attempts),
        "zero_win_waves": max(0, zero_win_waves),
    }


def _parse_vectors(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw = payload.get("vectors")
    if not isinstance(raw, list) or not raw:
        raise ValidationError("vectors must be a non-empty list")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, vr in enumerate(raw):
        if not isinstance(vr, dict):
            raise ValidationError(f"vectors[{idx}] must be an object")
        name = _req_str(vr.get("name"), f"vectors[{idx}].name")
        if name in seen:
            raise ValidationError(f"duplicate vector name {name!r}")
        seen.add(name)
        wall = _parse_unit_float(vr.get("wall_share"), f"vectors[{name}].wall_share", 0.0)
        sig = _parse_unit_float(vr.get("sigma_share"), f"vectors[{name}].sigma_share", 0.0)
        headroom = _parse_unit_float(vr.get("ceiling_headroom"), f"vectors[{name}].ceiling_headroom", 1.0)
        paths = [str(p).strip() for p in (vr.get("writable_paths") or []) if str(p).strip()]
        out.append({
            "name": name,
            "wall_share": wall,
            "sigma_share": sig,
            "ceiling_headroom": headroom,
            "raw_weight": max(wall, sig) * headroom,
            "writable_paths": paths,
            "profiled": bool(vr.get("profiled", True)),
        })
    return out


def _parse_candidates_and_failures(
    payload: dict[str, Any],
    vec_names: set[str],
    worker_by_key: dict[tuple[str, str], ModelSpec],
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    raw_cands = payload.get("candidates") or []
    if not isinstance(raw_cands, list):
        raise ValidationError("candidates must be a list")
    cands: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, cr in enumerate(raw_cands):
        if not isinstance(cr, dict):
            raise ValidationError(f"candidates[{idx}] must be an object")
        cid = _req_str(cr.get("id") or f"cand-{idx + 1}", f"candidates[{idx}].id")
        if cid in seen_ids:
            raise ValidationError(f"duplicate candidate id {cid!r}")
        seen_ids.add(cid)
        vname = _req_str(cr.get("vector"), f"candidates[{idx}].vector")
        if vname not in vec_names:
            raise ValidationError(f"candidates[{idx}] references unknown vector {vname!r}")
        ms = _parse_model(cr, f"candidates[{idx}]")
        if ms.key not in worker_by_key:
            raise ValidationError(f"candidates[{idx}] uses unapproved model {ms.label} not in worker_pool")
        cands.append({
            "id": cid,
            "vector": vname,
            "model": ms,
            "lever": str(cr.get("lever") or "").strip() or None,
            "tests_passed": bool(cr.get("tests_passed", True)),
            "parity_verified": bool(cr.get("parity_verified", True)),
            "samples": _parse_float_list(cr.get("samples"), f"candidates[{idx}].samples"),
            "secondary": _parse_secondary_map(cr.get("secondary"), f"candidates[{idx}].secondary"),
            "touched_fraction": _parse_unit_float(cr.get("touched_fraction"), f"candidates[{idx}].touched_fraction", 0.0) or None,
        })

    failed_by_vec: dict[str, list[dict[str, Any]]] = {vn: [] for vn in vec_names}
    raw_failed = payload.get("failed_workers") or []
    if not isinstance(raw_failed, list):
        raise ValidationError("failed_workers must be a list")
    for idx, fr in enumerate(raw_failed):
        if not isinstance(fr, dict):
            raise ValidationError(f"failed_workers[{idx}] must be an object")
        vname = _req_str(fr.get("vector"), f"failed_workers[{idx}].vector")
        if vname not in failed_by_vec:
            raise ValidationError(f"failed_workers[{idx}] references unknown vector {vname!r}")
        ms = _parse_model(fr, f"failed_workers[{idx}]")
        if ms.key not in worker_by_key:
            raise ValidationError(f"failed_workers[{idx}] uses unapproved model {ms.label} not in worker_pool")
        status = str(fr.get("status") or "failed").strip().lower()
        if status not in _FAILED_STATUSES:
            raise ValidationError(f"failed_workers[{idx}].status must be one of {sorted(_FAILED_STATUSES)}")
        reason = str(fr.get("reason") or status).strip()
        if status == "failed" and _is_blocked_text(reason):
            status = "blocked"
        ckpt = str(fr.get("checkpoint_file") or "").strip() or None
        failed_by_vec[vname].append({"model": ms, "status": status, "reason": reason, "checkpoint_file": ckpt})
    return cands, failed_by_vec


def _collect_receipts(payload: dict[str, Any], external_receipts: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out = list(external_receipts or [])
    if isinstance(payload.get("dispatch_receipts"), list):
        out.extend(r for r in payload["dispatch_receipts"] if isinstance(r, dict))
    raw_dir = payload.get("receipts_dir")
    if isinstance(raw_dir, str) and raw_dir.strip():
        out.extend(load_dispatch_receipts([raw_dir.strip()]))
    elif isinstance(raw_dir, list):
        out.extend(load_dispatch_receipts([str(p) for p in raw_dir if str(p).strip()]))
    return out


def _record_latest_receipt(
    latest: dict[tuple[str, str, tuple[str, str]], tuple[str, dict[str, Any]]],
    slot: tuple[str, str, tuple[str, str]],
    rec: dict[str, Any],
) -> None:
    stamp = str(rec.get("finished_at") or rec.get("timestamp") or "")
    if slot not in latest or stamp >= latest[slot][0]:
        latest[slot] = (stamp, rec)


def _ingest_receipt_failures(
    receipts: list[dict[str, Any]],
    cands: list[dict[str, Any]],
    failed_by_vec: dict[str, list[dict[str, Any]]],
    cfg: dict[str, Any],
) -> None:
    completed_slots = {(c["vector"], c["model"].key) for c in cands}
    latest: dict[tuple[str, str, tuple[str, str]], tuple[str, dict[str, Any]]] = {}
    for rec in receipts:
        role = str(rec.get("role") or "worker").strip().lower()
        vname = str(rec.get("vector") or "").strip()
        key = (str(rec.get("provider") or "").strip(), str(rec.get("model") or "").strip())
        if role == "worker" and vname in failed_by_vec and key in cfg["worker_by_key"]:
            _record_latest_receipt(latest, (role, vname, key), rec)
        if role == "researcher" and key in cfg["researcher_by_key"]:
            _record_latest_receipt(latest, (role, vname or "research", key), rec)

    for (role, vname, key), (_, rec) in latest.items():
        fail_info = _receipt_failure_status(rec)
        if fail_info is None:
            continue
        status, reason = fail_info
        ckpt = str(rec.get("checkpoint_file") or "").strip() or None
        if role == "worker" and (vname, key) not in completed_slots:
            failed_by_vec[vname].append({"model": cfg["worker_by_key"][key], "status": status, "reason": reason, "checkpoint_file": ckpt})
        if role == "researcher" and status in ("blocked", "unreachable"):
            cfg["unreachable"].setdefault(key, f"{status}: {reason}")


def _promote_blocked_workers(
    cfg: dict[str, Any],
    cands: list[dict[str, Any]],
    failed_by_vec: dict[str, list[dict[str, Any]]],
) -> None:
    completed_keys = {c["model"].key for c in cands}
    fail_vecs: dict[tuple[str, str], set[str]] = {}
    fail_sample: dict[tuple[str, str], str] = {}
    flat = ((vn, f) for vn, entries in failed_by_vec.items() for f in entries)
    for vn, f in flat:
        mk = f["model"].key
        if f["status"] in ("blocked", "unreachable"):
            cfg["unreachable"].setdefault(mk, f"{f['status']}: {f['reason']}")
            continue
        if f["status"] == "failed" and mk not in completed_keys:
            fail_vecs.setdefault(mk, set()).add(vn)
            fail_sample.setdefault(mk, f["reason"])
    for mk, vset in fail_vecs.items():
        if len(vset) >= 2 and mk not in cfg["unreachable"]:
            cfg["unreachable"][mk] = f"blocked: failed across {len(vset)} vectors with 0 completions ({fail_sample[mk]})"
    cfg["reachable_workers"] = [m for m in cfg["worker_pool"] if m.key not in cfg["unreachable"]]
    cfg["reachable_researchers"] = [m for m in cfg["researcher_pool"] if m.key not in cfg["unreachable"]]


def _guardrail_regression_ratio(direction: str, c_med: float, b_med: float) -> float:
    if direction == "lower_is_better":
        if b_med <= _EPS:
            return 1.0 if c_med <= _EPS else math.inf
        return c_med / b_med
    if c_med <= _EPS:
        return 1.0 if b_med <= _EPS else math.inf
    return b_med / c_med


def _compute_speedup(direction: str, b_med: float | None, c_med: float | None) -> float | None:
    if b_med is None or c_med is None or b_med <= _EPS or c_med <= _EPS:
        return None
    return round(b_med / c_med, 6) if direction == "lower_is_better" else round(c_med / b_med, 6)


def _check_one_guardrail(
    mname: str,
    spec: dict[str, Any],
    c_vals: list[float],
    b_vals: list[float],
) -> list[str]:
    if not c_vals:
        return []
    viols: list[str] = []
    c_med = statistics.median(c_vals)
    if spec["max_value"] is not None and c_med > spec["max_value"] + _SQRT_EPS:
        viols.append(f"{mname} median {c_med:.4g} > max {spec['max_value']:.4g}")
    if spec["min_value"] is not None and c_med < spec["min_value"] - _SQRT_EPS:
        viols.append(f"{mname} median {c_med:.4g} < min {spec['min_value']:.4g}")
    if spec["max_regression_ratio"] is not None and b_vals:
        b_med = statistics.median(b_vals)
        ratio = _guardrail_regression_ratio(spec["direction"], c_med, b_med)
        if ratio > spec["max_regression_ratio"] + _SQRT_EPS:
            viols.append(f"{mname} regressed {ratio:.3f}x > {spec['max_regression_ratio']:.3f}x")
    return viols


def _check_guardrails(
    cand_sec: dict[str, list[float]],
    base_sec: dict[str, list[float]],
    guardrails: dict[str, dict[str, Any]],
) -> tuple[bool, list[str]]:
    violations = [
        v for mname, spec in guardrails.items()
        for v in _check_one_guardrail(mname, spec, cand_sec.get(mname) or [], base_sec.get(mname) or [])
    ]
    return (not violations), violations


def _evaluate_one_candidate(
    cand: dict[str, Any],
    vec: dict[str, Any],
    cfg: dict[str, Any],
    base_desc: dict[str, Any],
    min_n_mde: int,
) -> dict[str, Any]:
    c_desc = describe_samples(cand["samples"])
    valid_behavior = bool(cand["tests_passed"] and cand["parity_verified"])
    has_samples = bool(cfg["base_samples"] and cand["samples"])
    mw = mann_whitney_u(cfg["base_samples"], cand["samples"], cfg["direction"]) if has_samples else {"p_one_sided": 1.0, "p_two_sided": 1.0, "u_better": 0.0, "z": 0.0}
    bf = brown_forsythe_sigma_test(cfg["base_samples"], cand["samples"]) if has_samples else {"p_one_sided": 1.0, "p_two_sided": 1.0, "sigma_ratio": None, "t_stat": 0.0, "df": 0}
    cis = bootstrap_cis(cfg["base_samples"], cand["samples"], cfg["direction"], seed=sum(ord(ch) for ch in cand["id"])) if has_samples else {"median_delta_ci": None, "speedup_ci": None, "log_sigma_ratio_ci": None}

    b_med, c_med = base_desc.get("median"), c_desc.get("median")
    speedup = _compute_speedup(cfg["direction"], b_med, c_med)
    b_sig = base_desc.get("sigma") or 0.0
    effect_d = round(abs(c_med - b_med) / b_sig, 4) if (b_med is not None and c_med is not None and b_sig > _EPS) else None
    touched_f = cand["touched_fraction"] if cand["touched_fraction"] is not None else (vec["wall_share"] if vec["wall_share"] > 0.0 else None)
    amdahl = check_amdahl(speedup, cis["speedup_ci"], touched_f)
    guard_ok, guard_viols = _check_guardrails(cand["secondary"], cfg["base_secondary"], cfg["guardrails"])
    underpowered = bool(has_samples and (len(cfg["base_samples"]) < min_n_mde or len(cand["samples"]) < min_n_mde))
    return {
        "id": cand["id"],
        "vector": cand["vector"],
        "model": cand["model"].label,
        "lever": cand["lever"],
        "tests_passed": cand["tests_passed"],
        "parity_verified": cand["parity_verified"],
        "valid_behavior": valid_behavior,
        "stats": c_desc,
        "speedup": speedup,
        "effect_size_sigma": effect_d,
        "mann_whitney": mw,
        "brown_forsythe": bf,
        "bootstrap_ci": cis,
        "amdahl": amdahl,
        "guardrails_ok": guard_ok,
        "guardrail_violations": guard_viols,
        "underpowered": underpowered,
        "p_location_adj": 1.0,
        "p_sigma_adj": 1.0,
        "location_significant": False,
        "sigma_significant": False,
        "eligible": False,
        "verdict": "pending",
        "reason": "",
    }


def _verdict_for_candidate(ce: dict[str, Any]) -> tuple[bool, str, str]:
    if not ce["valid_behavior"]:
        return False, "revert", "rejected_failed_tests_or_parity"
    if ce["amdahl"]["amdahl_violation"]:
        return False, "flag", "amdahl_violation_suspect_harness"
    if not ce["guardrails_ok"]:
        return False, "revert", "guardrail_exceeded"
    if ce["location_significant"] and ce["sigma_significant"]:
        return True, "eligible", "location_and_sigma_win"
    if ce["location_significant"]:
        return True, "eligible", "location_win"
    if ce["sigma_significant"]:
        return True, "eligible", "sigma_reduction_win"
    reason = "inconclusive_underpowered" if ce["underpowered"] else "not_statistically_significant_after_holm"
    return False, "revert", reason


def _apply_holm_and_verdicts(cand_evals: list[dict[str, Any]], cfg: dict[str, Any]) -> None:
    testable = [ce for ce in cand_evals if ce["valid_behavior"] and ce["stats"]["n"] > 0 and cfg["base_samples"]]
    loc_adj = holm_bonferroni([ce["mann_whitney"]["p_one_sided"] for ce in testable])
    sig_adj = holm_bonferroni([ce["brown_forsythe"]["p_one_sided"] for ce in testable])
    for ce, pl, ps in zip(testable, loc_adj, sig_adj):
        ce["p_location_adj"] = pl
        ce["p_sigma_adj"] = ps
        med_ok = ce["speedup"] is not None and ce["speedup"] >= 1.0 - _SQRT_EPS
        ce["location_significant"] = bool(pl <= cfg["alpha"] and ce["speedup"] is not None and ce["speedup"] > 1.0 + _SQRT_EPS)
        ce["sigma_significant"] = bool(ps <= cfg["alpha"] and med_ok and (ce["brown_forsythe"]["sigma_ratio"] or 1.0) < 1.0 - _SQRT_EPS)
    for ce in cand_evals:
        elig, verdict, reason = _verdict_for_candidate(ce)
        ce["eligible"], ce["verdict"], ce["reason"] = elig, verdict, reason


def _secondary_wins_vs_winner(
    winner_cand: dict[str, Any],
    cand: dict[str, Any],
    cfg: dict[str, Any],
) -> list[str]:
    wins_on: list[str] = []
    bf_vs_win = brown_forsythe_sigma_test(winner_cand["samples"], cand["samples"])
    if bf_vs_win["p_one_sided"] <= cfg["alpha"] and (bf_vs_win["sigma_ratio"] or 1.0) < 1.0 - _SQRT_EPS:
        wins_on.append(f"sigma ({bf_vs_win['sigma_ratio']:.2f}x of winner)")
    for mname, c_sec in cand["secondary"].items():
        w_sec = winner_cand["secondary"].get(mname) or []
        if not c_sec or not w_sec:
            continue
        g_dir = cfg["guardrails"].get(mname, {}).get("direction", "lower_is_better")
        if mann_whitney_u(w_sec, c_sec, g_dir)["p_one_sided"] <= cfg["alpha"]:
            wins_on.append(f"{mname} ({statistics.median(c_sec):.4g} vs {statistics.median(w_sec):.4g})")
    return wins_on


def _find_graft_candidates(
    winner_cand: dict[str, Any],
    vector_cands: list[dict[str, Any]],
    eval_by_id: dict[str, dict[str, Any]],
    cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    grafts: list[dict[str, Any]] = []
    for cand in vector_cands:
        ce = eval_by_id[cand["id"]]
        if cand["id"] == winner_cand["id"] or (not ce["valid_behavior"]) or ce["amdahl"]["amdahl_violation"] or (not cand["samples"]):
            continue
        wins_on = _secondary_wins_vs_winner(winner_cand, cand, cfg)
        if wins_on:
            grafts.append({"candidate_id": cand["id"], "model": cand["model"].label, "lever": cand["lever"], "secondary_wins": wins_on})
    return grafts


def _pick_models_for_vector(
    pool: list[ModelSpec],
    used_keys: set[tuple[str, str]],
    count: int,
    lever_offset: int,
) -> list[dict[str, Any]]:
    avail = [m for m in pool if m.key not in used_keys]
    picked: list[dict[str, Any]] = []
    seen_prov: set[str] = set()
    idx = 0
    while len(picked) < count and avail:
        avail.sort(key=lambda m: (1 if m.provider in seen_prov else 0, m.cost_minutes or 1.0, m.provider, m.model))
        chosen = avail.pop(0)
        seen_prov.add(chosen.provider)
        lever = _ORTHOGONAL_LEVERS[(lever_offset + idx) % len(_ORTHOGONAL_LEVERS)]
        picked.append({**chosen.to_dict(), "lever": lever})
        idx += 1
    return picked


def _allocate_worker_wave(
    vectors: list[dict[str, Any]],
    used_by_vec: dict[str, set[tuple[str, str]]],
    cfg: dict[str, Any],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, float], dict[str, Any]]:
    pool = cfg["reachable_workers"]
    active = [v for v in vectors if v["raw_weight"] > 0.0]
    tot_w = sum(v["raw_weight"] for v in active)
    shares = {v["name"]: (v["raw_weight"] / tot_w if tot_w > 0.0 else 0.0) for v in vectors}
    if not active or not pool:
        return {v["name"]: [] for v in vectors}, shares, {"concentration": 0.0, "wave_demand": 0, "planned_workers": 0}

    peak = max(shares[v["name"]] for v in active)
    conc = sum(shares[v["name"]] / peak for v in active) if peak > 0.0 else float(len(active))
    avail_by_vec = {v["name"]: sum(1 for m in pool if m.key not in used_by_vec[v["name"]]) for v in active}
    max_slots = sum(avail_by_vec.values())
    demand = max(1, min(max_slots, int(math.ceil(len(pool) * conc - _SQRT_EPS))))

    unit_cost = statistics.fmean([m.cost_minutes for m in pool if m.cost_minutes is not None] or [1.0])
    cap = demand
    if cfg["budget_minutes"] is not None:
        rem = max(0.0, cfg["budget_minutes"] - cfg["elapsed_minutes"])
        cap = min(cap, int((rem + _SQRT_EPS * max(1.0, unit_cost)) // unit_cost))
    if cfg["max_wave_workers"] is not None:
        cap = min(cap, int(cfg["max_wave_workers"]))

    alloc_counts = {v["name"]: 0 for v in active}
    for _ in range(max(0, cap)):
        eligible = [v["name"] for v in active if alloc_counts[v["name"]] < avail_by_vec[v["name"]]]
        if not eligible:
            break
        best = max(eligible, key=lambda vn: (shares[vn] / float(alloc_counts[vn] + 1), shares[vn], vn))
        alloc_counts[best] += 1

    assignments: dict[str, list[dict[str, Any]]] = {v["name"]: [] for v in vectors}
    for v_idx, v in enumerate(active):
        vn = v["name"]
        assignments[vn] = _pick_models_for_vector(pool, used_by_vec[vn], alloc_counts[vn], v_idx)
    meta = {
        "concentration": round(conc, 6),
        "wave_demand": demand,
        "planned_workers": sum(len(ms) for ms in assignments.values()),
    }
    return assignments, shares, meta


def _allocate_researchers(cfg: dict[str, Any], need_profile: bool, plateau: bool) -> list[dict[str, Any]]:
    if not (need_profile or plateau) or not cfg["reachable_researchers"]:
        return []
    purpose = "wave0_profile_and_ceiling" if need_profile else "plateau_redesign_prior_art"
    return [
        {**m.to_dict(), "lens": _RESEARCH_LENSES[idx % len(_RESEARCH_LENSES)], "purpose": purpose}
        for idx, m in enumerate(cfg["reachable_researchers"])
    ]


def _check_target_met(kept_winners: list[dict[str, Any]], base_desc: dict[str, Any], cfg: dict[str, Any]) -> bool:
    if cfg["target_value"] is None:
        return False
    meds = [w["stats"]["median"] for w in kept_winners if w["stats"]["median"] is not None]
    if base_desc["median"] is not None:
        meds.append(base_desc["median"])
    if not meds:
        return False
    best_med = min(meds) if cfg["direction"] == "lower_is_better" else max(meds)
    return (best_med <= cfg["target_value"] + _SQRT_EPS) if cfg["direction"] == "lower_is_better" else (best_med >= cfg["target_value"] - _SQRT_EPS)


def _select_vector_winners(
    vectors: list[dict[str, Any]],
    cands_by_vec: dict[str, list[dict[str, Any]]],
    eval_by_id: dict[str, dict[str, Any]],
    cfg: dict[str, Any],
) -> tuple[dict[str, dict[str, Any] | None], dict[str, list[dict[str, Any]]]]:
    vec_winners: dict[str, dict[str, Any] | None] = {}
    grafts_by_vec: dict[str, list[dict[str, Any]]] = {}
    for v in vectors:
        vn = v["name"]
        elig = [eval_by_id[c["id"]] for c in cands_by_vec[vn] if eval_by_id[c["id"]]["eligible"]]
        if not elig:
            vec_winners[vn], grafts_by_vec[vn] = None, []
            continue
        elig.sort(key=lambda ce: (ce["speedup"] or 0.0, -(ce["brown_forsythe"]["sigma_ratio"] or 1.0)), reverse=True)
        win = elig[0]
        win["verdict"] = "keep"
        for loser in elig[1:]:
            loser["verdict"], loser["reason"] = "revert", "beaten_by_stronger_winner"
        win_raw = next(c for c in cands_by_vec[vn] if c["id"] == win["id"])
        vec_winners[vn] = win
        grafts_by_vec[vn] = _find_graft_candidates(win_raw, cands_by_vec[vn], eval_by_id, cfg)
    return vec_winners, grafts_by_vec


def _format_worker_action(vo: dict[str, Any]) -> str:
    models_s = ", ".join(f"{m['provider']}/{m['model']} [{m['lever']}]" for m in vo["next_models"])
    ckpts = vo.get("handoff_checkpoints") or []
    suffix = f" (checkpoint={','.join(ckpts)})" if ckpts else ""
    return f"{vo['name']}: dispatch {models_s}{suffix}"


def _build_next_actions(
    need_profile: bool,
    kept_winners: list[dict[str, Any]],
    compose_order: list[dict[str, Any]],
    plateau_detected: bool,
    vec_outputs: list[dict[str, Any]],
) -> list[str]:
    if need_profile:
        return ["run Wave-0 profiling, hardware-ceiling analysis, and baseline measurements before dispatching workers"]
    if kept_winners:
        order_s = ", ".join(f"{c['vector']}:{c['candidate_id']} ({c['speedup']}x)" for c in compose_order)
        return [f"graft secondary wins, commit in order [{order_s}] (verifying combined baseline), then re-profile for next wave"]
    if plateau_detected:
        return ["plateau detected across consecutive waves: dispatch researcher_pool + swarm-hypothesis for architectural redesign"]
    return [_format_worker_action(vo) for vo in vec_outputs if vo["next_models"]]


def _classify_overall(any_amdahl_flag: bool, kept_winners: list[dict[str, Any]], target_met: bool, floor_met: bool, plateau: bool) -> str:
    if any_amdahl_flag and not kept_winners:
        return "flagged"
    if target_met and floor_met:
        return "complete"
    if plateau:
        return "plateau"
    return "continue"


def evaluate_clamber_ledger(
    payload: dict[str, Any],
    *,
    external_receipts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate pooled clamber optimization waves: allocation, Holm-Bonferroni stats, Amdahl, guardrails, grafting."""
    if not isinstance(payload, dict):
        raise ValidationError("clamber ledger input must be a JSON object")
    cfg = _parse_config(payload)
    vectors = _parse_vectors(payload)
    vec_by_name = {v["name"]: v for v in vectors}
    cands, failed_by_vec = _parse_candidates_and_failures(payload, set(vec_by_name), cfg["worker_by_key"])
    receipts = _collect_receipts(payload, external_receipts)
    if receipts:
        _ingest_receipt_failures(receipts, cands, failed_by_vec, cfg)
    _promote_blocked_workers(cfg, cands, failed_by_vec)

    base_desc = describe_samples(cfg["base_samples"])
    min_n_mde = min_samples_for_1sigma_mde(cfg["alpha"], 0.80)
    cand_evals = [_evaluate_one_candidate(c, vec_by_name[c["vector"]], cfg, base_desc, min_n_mde) for c in cands]
    _apply_holm_and_verdicts(cand_evals, cfg)
    eval_by_id = {ce["id"]: ce for ce in cand_evals}
    cands_by_vec: dict[str, list[dict[str, Any]]] = {v["name"]: [] for v in vectors}
    for c in cands:
        cands_by_vec[c["vector"]].append(c)

    vec_winners, grafts_by_vec = _select_vector_winners(vectors, cands_by_vec, eval_by_id, cfg)
    kept_winners = [w for w in vec_winners.values() if w is not None]
    any_amdahl_flag = any(ce["amdahl"]["amdahl_violation"] for ce in cand_evals)
    target_met = _check_target_met(kept_winners, base_desc, cfg)

    total_attempts = cfg["completed_attempts"] + len(cands)
    floor_met = total_attempts >= cfg["attempt_floor"]
    need_profile = bool((not cfg["base_samples"]) or any(not v["profiled"] for v in vectors))
    zero_win_streak = 0 if kept_winners else (cfg["zero_win_waves"] + (1 if cands else 0))
    plateau_detected = bool((not kept_winners) and zero_win_streak >= 2)
    reprofile_required = bool(kept_winners)

    used_by_vec = {
        v["name"]: {c["model"].key for c in cands_by_vec[v["name"]]} | {f["model"].key for f in failed_by_vec[v["name"]]}
        for v in vectors
    }
    should_alloc_workers = not (target_met and floor_met) and (not need_profile) and (not reprofile_required) and (not plateau_detected)
    tot_raw_w = max(_EPS, sum(x["raw_weight"] for x in vectors))
    worker_alloc, shares, alloc_meta = (
        _allocate_worker_wave(vectors, used_by_vec, cfg)
        if should_alloc_workers
        else ({v["name"]: [] for v in vectors}, {v["name"]: round(v["raw_weight"] / tot_raw_w, 6) for v in vectors}, {"concentration": 0.0, "wave_demand": 0, "planned_workers": 0})
    )
    researcher_alloc = _allocate_researchers(cfg, need_profile, plateau_detected)

    vec_outputs = [
        {
            "name": v["name"],
            "wall_share": v["wall_share"],
            "sigma_share": v["sigma_share"],
            "ceiling_headroom": v["ceiling_headroom"],
            "allocation_share": round(shares[v["name"]], 6),
            "writable_paths": v["writable_paths"],
            "profiled": v["profiled"],
            "candidates_evaluated": len(cands_by_vec[v["name"]]),
            "failed_workers": len(failed_by_vec[v["name"]]),
            "handoff_checkpoints": sorted({str(f["checkpoint_file"]) for f in failed_by_vec[v["name"]] if f.get("checkpoint_file")}),
            "winner": vec_winners[v["name"]]["id"] if vec_winners[v["name"]] else None,
            "winner_speedup": vec_winners[v["name"]]["speedup"] if vec_winners[v["name"]] else None,
            "graft_candidates": grafts_by_vec[v["name"]],
            "next_models": worker_alloc[v["name"]],
        }
        for v in vectors
    ]
    compose_order = [
        {"vector": w["vector"], "candidate_id": w["id"], "speedup": w["speedup"]}
        for w in sorted(kept_winners, key=lambda x: -(x["speedup"] or 0.0))
    ]
    next_actions = _build_next_actions(need_profile, kept_winners, compose_order, plateau_detected, vec_outputs)
    overall = _classify_overall(any_amdahl_flag, kept_winners, target_met, floor_met, plateau_detected)

    could_not_test = [
        *[{"model": f"{mk[0]}/{mk[1]}", "reason": r} for mk, r in sorted(cfg["unreachable"].items())],
        *[
            {
                "vector": vn,
                "model": f["model"].label,
                "reason": f"{f['status']}: {f['reason']}",
                **({"checkpoint_file": f["checkpoint_file"]} if f.get("checkpoint_file") else {}),
            }
            for vn, entries in failed_by_vec.items()
            for f in entries
        ],
    ]
    lanes_lines = [
        f"clamber: {vo['name']} share={vo['allocation_share']:.4f} cands={vo['candidates_evaluated']} winner={vo['winner'] or 'none'} speedup={vo['winner_speedup'] or 1.0:.3f}x"
        for vo in vec_outputs
    ]
    return {
        "target": cfg["target"],
        "overall": overall,
        "metric": {
            "name": cfg["metric_name"], "unit": cfg["metric_unit"],
            "direction": cfg["direction"], "alpha": cfg["alpha"], "target_value": cfg["target_value"],
        },
        "baseline": base_desc,
        "min_samples_for_1sigma_mde": min_n_mde,
        "target_met": target_met,
        "attempt_floor": cfg["attempt_floor"],
        "total_attempts": total_attempts,
        "attempt_floor_met": floor_met,
        "reprofile_required": reprofile_required,
        "plateau_detected": plateau_detected,
        "consecutive_zero_win_waves": zero_win_streak,
        "amdahl_violation_detected": any_amdahl_flag,
        "allocation": {
            **alloc_meta,
            "worker_pool_reachable": len(cfg["reachable_workers"]),
            "researcher_pool_reachable": len(cfg["reachable_researchers"]),
            "researcher_assignments": researcher_alloc,
        },
        "compose_order": compose_order,
        "vectors": vec_outputs,
        "candidates": cand_evals,
        "next_actions": next_actions,
        "could_not_test": could_not_test,
        "lanes_log_lines": lanes_lines,
    }
