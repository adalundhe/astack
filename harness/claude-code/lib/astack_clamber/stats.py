"""Exact stdlib-only performance statistics: Mann-Whitney U, Brown-Forsythe, Holm-Bonferroni, bootstrap CIs, Amdahl."""
from __future__ import annotations

import math
import random
import statistics
from typing import Any

_EPS = 1e-12


def _quantile(sorted_xs: list[float], q: float) -> float:
    n = len(sorted_xs)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_xs[0]
    pos = max(0.0, min(1.0, q)) * float(n - 1)
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - float(lo)
    return sorted_xs[lo] * (1.0 - frac) + sorted_xs[hi] * frac


def describe_samples(xs: list[float]) -> dict[str, Any]:
    """Summarize sample distribution (median, mean, sample sigma, MAD, IQR, p95, p99)."""
    vals = [float(x) for x in xs]
    if not vals:
        return {"n": 0, "median": None, "mean": None, "sigma": None, "mad": None, "iqr": None, "p95": None, "p99": None}
    svals = sorted(vals)
    med = statistics.median(svals)
    sig = statistics.stdev(svals) if len(svals) >= 2 else 0.0
    mad = statistics.median([abs(x - med) for x in svals])
    iqr = _quantile(svals, 0.75) - _quantile(svals, 0.25)
    return {
        "n": len(svals),
        "median": round(med, 6),
        "mean": round(statistics.fmean(svals), 6),
        "sigma": round(sig, 6),
        "mad": round(mad, 6),
        "iqr": round(iqr, 6),
        "p95": round(_quantile(svals, 0.95), 6),
        "p99": round(_quantile(svals, 0.99), 6),
        "min": round(svals[0], 6),
        "max": round(svals[-1], 6),
    }


def _rank_pooled(base: list[float], cand: list[float]) -> tuple[float, float, float]:
    """Return (rank_sum_base, rank_sum_cand, tie_term sum(t^3 - t)) using average mid-ranks."""
    tagged = sorted([(float(x), 0) for x in base] + [(float(y), 1) for y in cand], key=lambda p: p[0])
    n = len(tagged)
    r_base = 0.0
    r_cand = 0.0
    tie_term = 0.0
    idx = 0
    while idx < n:
        end = idx + 1
        while end < n and tagged[end][0] == tagged[idx][0]:
            end += 1
        avg_rank = 0.5 * (float(idx + 1) + float(end))
        cnt = end - idx
        if cnt > 1:
            tie_term += float(cnt * cnt * cnt - cnt)
        b_cnt = sum(1 for k in range(idx, end) if tagged[k][1] == 0)
        r_base += avg_rank * float(b_cnt)
        r_cand += avg_rank * float(cnt - b_cnt)
        idx = end
    return r_base, r_cand, tie_term


def mann_whitney_u(base: list[float], cand: list[float], direction: str = "lower_is_better") -> dict[str, Any]:
    """Tie-corrected Mann-Whitney U test (one-sided for cand beating base, plus two-sided)."""
    n1, n2 = len(base), len(cand)
    if n1 == 0 or n2 == 0:
        return {"u_better": 0.0, "z": 0.0, "p_one_sided": 1.0, "p_two_sided": 1.0}
    r_base, r_cand, tie_term = _rank_pooled(base, cand)
    if direction == "lower_is_better":
        u_better = r_base - float(n1 * (n1 + 1)) / 2.0
    else:
        u_better = r_cand - float(n2 * (n2 + 1)) / 2.0
    n_tot = n1 + n2
    mu = 0.5 * float(n1 * n2)
    denom_t = float(n_tot * (n_tot - 1)) if n_tot > 1 else 1.0
    var_u = (float(n1 * n2) / 12.0) * max(0.0, float(n_tot + 1) - (tie_term / denom_t))
    if var_u <= _EPS:
        return {"u_better": round(u_better, 6), "z": 0.0, "p_one_sided": 1.0, "p_two_sided": 1.0}
    sd_u = math.sqrt(var_u)
    diff = u_better - mu
    z_one = (diff - 0.5) / sd_u if diff > 0.5 else ((diff + 0.5) / sd_u if diff < -0.5 else 0.0)
    p_one = max(0.0, min(1.0, 0.5 * math.erfc(z_one / math.sqrt(2.0))))
    z_two = max(0.0, abs(diff) - 0.5) / sd_u
    p_two = max(0.0, min(1.0, math.erfc(z_two / math.sqrt(2.0))))
    return {
        "u_better": round(u_better, 6),
        "z": round(z_one, 6),
        "p_one_sided": round(p_one, 8),
        "p_two_sided": round(p_two, 8),
    }


def _betacf(a: float, b: float, x: float) -> float:
    """Lentz continued fraction for regularized incomplete beta I_x(a, b)."""
    fpmin = 1e-30
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    d = fpmin if abs(d) < fpmin else d
    d = 1.0 / d
    h = d
    for m in range(1, 201):
        m_f = float(m)
        m2 = 2.0 * m_f
        aa = m_f * (b - m_f) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = fpmin if abs(d) < fpmin else d
        c = 1.0 + aa / c
        c = fpmin if abs(c) < fpmin else c
        d = 1.0 / d
        h *= d * c
        aa = -(a + m_f) * (qab + m_f) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = fpmin if abs(d) < fpmin else d
        c = 1.0 + aa / c
        c = fpmin if abs(c) < fpmin else c
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-12:
            break
    return h


def _reg_incomplete_beta(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_bt = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)
    bt = math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return max(0.0, min(1.0, bt * _betacf(a, b, x) / a))
    return max(0.0, min(1.0, 1.0 - bt * _betacf(b, a, 1.0 - x) / b))


def brown_forsythe_sigma_test(base: list[float], cand: list[float]) -> dict[str, Any]:
    """Two-group Brown-Forsythe test on |x - median| (one-sided for sigma reduction: cand < base)."""
    n1, n2 = len(base), len(cand)
    if n1 < 2 or n2 < 2:
        return {"t_stat": 0.0, "df": 0, "p_one_sided": 1.0, "p_two_sided": 1.0, "sigma_ratio": None}
    med1, med2 = statistics.median(base), statistics.median(cand)
    z1 = [abs(float(x) - med1) for x in base]
    z2 = [abs(float(y) - med2) for y in cand]
    m1, m2 = statistics.fmean(z1), statistics.fmean(z2)
    s1, s2 = statistics.stdev(base), statistics.stdev(cand)
    sig_ratio = round(s2 / s1, 6) if s1 > _EPS else None
    df = n1 + n2 - 2
    ss = sum((v - m1) ** 2 for v in z1) + sum((v - m2) ** 2 for v in z2)
    sp2 = ss / float(df) if df > 0 else 0.0
    if sp2 <= _EPS:
        p_one = 0.0 if m1 > m2 + _EPS else 1.0
        p_two = 0.0 if abs(m1 - m2) > _EPS else 1.0
        return {"t_stat": 0.0, "df": df, "p_one_sided": p_one, "p_two_sided": p_two, "sigma_ratio": sig_ratio}
    se = math.sqrt(sp2 * (1.0 / float(n1) + 1.0 / float(n2)))
    t_stat = (m1 - m2) / se
    x = float(df) / (float(df) + t_stat * t_stat)
    p_two = _reg_incomplete_beta(0.5 * float(df), 0.5, x)
    p_one = (0.5 * p_two) if t_stat >= 0.0 else (1.0 - 0.5 * p_two)
    return {
        "t_stat": round(t_stat, 6),
        "df": df,
        "p_one_sided": round(max(0.0, min(1.0, p_one)), 8),
        "p_two_sided": round(max(0.0, min(1.0, p_two)), 8),
        "sigma_ratio": sig_ratio,
    }


def _sample_speedup(base_med: float, cand_med: float, direction: str) -> float | None:
    if direction == "lower_is_better":
        return (base_med / cand_med) if cand_med > _EPS else None
    return (cand_med / base_med) if base_med > _EPS else None


def bootstrap_cis(
    base: list[float],
    cand: list[float],
    direction: str = "lower_is_better",
    *,
    n_boot: int = 800,
    seed: int = 0,
) -> dict[str, Any]:
    """Deterministic seeded percentile bootstrap 95% CIs for median delta, speedup, and log(sigma_cand/sigma_base)."""
    n1, n2 = len(base), len(cand)
    if n1 < 2 or n2 < 2:
        return {"median_delta_ci": None, "speedup_ci": None, "log_sigma_ratio_ci": None}
    rng = random.Random(seed)
    deltas: list[float] = []
    speedups: list[float] = []
    log_sigs: list[float] = []
    for _ in range(max(100, int(n_boot))):
        b_s = [base[rng.randrange(n1)] for _ in range(n1)]
        c_s = [cand[rng.randrange(n2)] for _ in range(n2)]
        bm, cm = statistics.median(b_s), statistics.median(c_s)
        deltas.append(cm - bm)
        sp = _sample_speedup(bm, cm, direction)
        if sp is not None and math.isfinite(sp):
            speedups.append(sp)
        bs, cs = statistics.stdev(b_s), statistics.stdev(c_s)
        if bs > _EPS and cs > _EPS:
            log_sigs.append(math.log(cs / bs))
    deltas.sort()
    speedups.sort()
    log_sigs.sort()
    return {
        "median_delta_ci": [round(_quantile(deltas, 0.025), 6), round(_quantile(deltas, 0.975), 6)],
        "speedup_ci": [round(_quantile(speedups, 0.025), 6), round(_quantile(speedups, 0.975), 6)] if speedups else None,
        "log_sigma_ratio_ci": [round(_quantile(log_sigs, 0.025), 6), round(_quantile(log_sigs, 0.975), 6)] if log_sigs else None,
    }


def holm_bonferroni(p_values: list[float]) -> list[float]:
    """Exact Holm-Bonferroni step-down adjusted p-values preserving original index order."""
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda pair: pair[1])
    out = [1.0] * m
    prev = 0.0
    for rank, (orig_idx, p_val) in enumerate(indexed):
        adj = min(1.0, max(prev, float(m - rank) * max(0.0, float(p_val))))
        out[orig_idx] = round(adj, 8)
        prev = adj
    return out


def check_amdahl(
    speedup_point: float | None,
    speedup_ci: list[float] | None,
    touched_fraction: float | None,
) -> dict[str, Any]:
    """Verify measured speedup against Amdahl bound 1/(1 - f); CI lower bound > max flags suspect harness."""
    if touched_fraction is None or touched_fraction <= 0.0 or touched_fraction >= 1.0 - _EPS:
        return {"max_speedup": None, "amdahl_ok": True, "amdahl_warning": False, "amdahl_violation": False}
    max_sp = 1.0 / (1.0 - float(touched_fraction))
    ci_lo = speedup_ci[0] if (speedup_ci and len(speedup_ci) == 2) else None
    violation = bool(ci_lo is not None and ci_lo > max_sp + 1e-6)
    if ci_lo is None and speedup_point is not None and speedup_point > max_sp + 1e-6:
        violation = True
    warning = bool((not violation) and speedup_point is not None and speedup_point > max_sp + 1e-6)
    return {
        "max_speedup": round(max_sp, 6),
        "amdahl_ok": not violation,
        "amdahl_warning": warning,
        "amdahl_violation": violation,
    }


def min_samples_for_1sigma_mde(alpha: float = 0.05, power: float = 0.80) -> int:
    """Derive exact per-arm n for 1-sigma MDE under Mann-Whitney (ARE=3/pi) without magic constants."""
    nd = statistics.NormalDist()
    z_a = nd.inv_cdf(1.0 - max(_EPS, min(0.5, alpha)) / 2.0)
    z_b = nd.inv_cdf(max(0.5, min(1.0 - _EPS, power)))
    n_t = 2.0 * ((z_a + z_b) ** 2)
    return int(math.ceil(n_t * (math.pi / 3.0)))
