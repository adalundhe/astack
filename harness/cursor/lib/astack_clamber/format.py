"""Markdown scoreboard formatter for `astack-clamber-ledger`."""
from __future__ import annotations

from typing import Any


def format_markdown(result: dict[str, Any]) -> str:
    lines: list[str] = []
    hdr = f"# Clamber Scoreboard — {result['target']}" if result.get("target") else "# Clamber Scoreboard"
    lines.append(hdr)
    lines.append("")
    m = result.get("metric") or {}
    base = result.get("baseline") or {}
    b_med = f"{base['median']} {m.get('unit', '')}".strip() if base.get("median") is not None else "unmeasured"
    b_sig = f"{base['sigma']}" if base.get("sigma") is not None else "—"
    lines.append(
        f"Overall: `{result['overall']}` | Metric: `{m.get('name', 'primary')}` ({m.get('direction', '')}) | "
        f"Baseline median: `{b_med}` (sigma `{b_sig}`, n=`{base.get('n', 0)}`) | "
        f"Attempts: `{result.get('total_attempts', 0)}/{result.get('attempt_floor', 0)}`"
    )
    if result.get("amdahl_violation_detected"):
        lines.append("")
        lines.append("**AMDAHL VIOLATION FLAGGED** — one or more candidates exceeded the physical $1/(1-f)$ bound; inspect benchmark harness.")
    if result.get("plateau_detected"):
        lines.append("")
        lines.append("**PLATEAU DETECTED** — dispatch `researcher_pool` + `swarm-hypothesis` for architectural redesign.")
    lines.append("")

    if result.get("vectors"):
        lines.append("| Vector | Wall | Sigma | Share | Winner | Speedup | Grafts | Next Workers |")
        lines.append("|---|---:|---:|---:|---|---:|---:|---:|")
        for v in result["vectors"]:
            sp = f"{v['winner_speedup']:.3f}x" if v.get("winner_speedup") else "—"
            lines.append(
                f"| {v['name']} | {v['wall_share']:.2f} | {v['sigma_share']:.2f} | {v['allocation_share']:.3f} | "
                f"{v.get('winner') or '—'} | {sp} | {len(v.get('graft_candidates') or [])} | {len(v.get('next_models') or [])} |"
            )
        lines.append("")

    if result.get("candidates"):
        lines.append("## Candidates (Holm-Bonferroni Adjusted)")
        lines.append("| ID | Vector | Model | Lever | Speedup | p_loc_adj | p_sig_adj | Verdict | Reason |")
        lines.append("|---|---|---|---|---:|---:|---:|---|---|")
        for c in result["candidates"]:
            sp = f"{c['speedup']:.3f}x" if c.get("speedup") else "—"
            lines.append(
                f"| {c['id']} | {c['vector']} | {c['model']} | {c.get('lever') or '—'} | {sp} | "
                f"{c['p_location_adj']:.4f} | {c['p_sigma_adj']:.4f} | {c['verdict']} | {c['reason']} |"
            )
        lines.append("")

    if result.get("next_actions"):
        lines.append("## Next Actions")
        for act in result["next_actions"]:
            lines.append(f"- {act}")
        lines.append("")

    if result.get("could_not_test"):
        lines.append("## Could Not Run")
        for item in result["could_not_test"]:
            lines.append(f"- `{item.get('model', item.get('vector', 'unknown'))}`: {item.get('reason', '')}")
        lines.append("")
    return "\n".join(lines)
