"""Tests for lean `bin/astack-review-ledger` and `lib/astack_ledger/` (gates, capture-recapture, risk & catch-table contracts)."""
from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin" / "astack-review-ledger"
sys.path.insert(0, str(ROOT / "lib"))

from astack_ledger import (  # noqa: E402
    atom_mass,
    bucket_feature_value,
    build_catch_table,
    catch_miss_at,
    change_residual_risk_with_bracket,
    check_finder_diagnostics,
    compose_change_risk,
    compose_vector_risk,
    fit_atom_risk_mixture,
    fit_clustering_phi,
    invert_risk_to_mass,
    merge_vorpal_impact_features,
    parse_vorpal_impact,
    residual_risk_with_bracket,
    score_vectors,
)

POOL_4 = [
    {"provider": "anthropic", "model": "claude-opus-4-6", "effort": "high", "harness": "claude", "cost_minutes": 2.0},
    {"provider": "openai", "model": "gpt-5.4", "effort": "high", "harness": "codex", "cost_minutes": 2.0},
    {"provider": "google", "model": "gemini-2.5-pro", "effort": "high", "harness": "agy", "cost_minutes": 2.0},
    {"provider": "anthropic", "model": "claude-sonnet-4-6", "effort": "medium", "harness": "claude", "cost_minutes": 2.0},
]


def run_ledger(payload: dict, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(BIN), "-", *extra_args],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
    )


def eval_json(payload: dict, *extra_args: str) -> dict:
    proc = run_ledger(payload, "--json", *extra_args)
    assert proc.returncode == 0, f"ledger failed ({proc.returncode}): {proc.stderr}"
    return json.loads(proc.stdout)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


class ReviewLedgerTest(unittest.TestCase):
    def test_boundary_validation_rejects_legacy_strings_out_of_range_and_unapproved_models(self):
        for bad in (
            {"roles": {"reviewer": {"provider": "anthropic", "model": "opus"}}, "reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": 0.0}]},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": "low"}]},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": "risky"}]},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": "extreme"}]},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": -0.05}]},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": 1.0}]},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": True}]},
            {"reviewer_pool": POOL_4[:1], "vectors": [{"name": "a", "risk": 0.0}], "reviews": [{"vector": "a", "provider": "openai", "model": "unapproved", "verified": []}]},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": 0.0}], "equivalence_checks": [{"vector": "a", "root_cause": "r", "fix_verified": "yes"}]},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": 0.0}], "miss_risk_target": 1.5},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": 0.0}], "model_catch_rates": {"anthropic/claude-opus-4-6": {"detected": 6, "planted": 5}}},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": 0.0}], "model_catch_rates": {"anthropic/claude-opus-4-6": {"detected": 0, "planted": 0}}},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": 0.5}], "catch_table": {"provenance": "bogus"}},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": 0.5}], "catch_table": {"provenance": "measured"}},
            {"reviewer_pool": POOL_4, "vectors": [{"name": "a", "risk": 0.5}], "catch_table": {"provenance": "anchored"}},
        ):
            res = run_ledger(bad)
            self.assertEqual(res.returncode, 2, f"expected exit 2 for {bad}")

    def test_structural_gates_zero_risk_seams_duplicates_worker_only_and_unreachable(self):
        # Zero-risk stops on 1 clean non-worker review; worker-only review flagged structurally
        w_only = eval_json({
            "worker_model": POOL_4[3],
            "reviewer_pool": [POOL_4[0], POOL_4[3]],
            "vectors": [{"name": "docs", "risk": 0.0}],
            "reviews": [{"vector": "docs", "provider": "anthropic", "model": "claude-sonnet-4-6", "verified": []}],
        })
        self.assertEqual(w_only["vectors"][0]["action"], "continue")
        self.assertEqual(w_only["vectors"][0]["reason"], "non_worker_model_required")
        self.assertIn("worker_model_only", w_only["vectors"][0]["rule_violations"])

        clean_zero = eval_json({
            "worker_model": POOL_4[3],
            "reviewer_pool": [POOL_4[0], POOL_4[3]],
            "vectors": [{"name": "docs", "risk": 0.0}],
            "reviews": [{"vector": "docs", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []}],
        })
        self.assertEqual(clean_zero["overall"], "complete")
        self.assertEqual(clean_zero["vectors"][0]["reason"], "zero_risk_single_clean")

        # Verified native seam lets positive-risk vector stop after 1 clean reading-lane review; failed seam blocks
        seam_ok = eval_json({
            "reviewer_pool": POOL_4[:2],
            "seams": [{"seam": "wal-loom", "verdict": "clean", "cases_run": 64, "cases_failed": 0}],
            "vectors": [{"name": "wal", "risk": 0.65, "seams": ["wal-loom"]}],
            "reviews": [{"vector": "wal", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []}],
        })
        self.assertEqual(seam_ok["overall"], "complete")
        self.assertEqual(seam_ok["vectors"][0]["reason"], "seam_verified_single_clean")

        seam_fail = eval_json({
            "reviewer_pool": POOL_4[:2],
            "seams": [{"seam": "wal-loom", "verdict": "failed", "cases_run": 64, "cases_failed": 2}],
            "vectors": [{"name": "wal", "risk": 0.65, "seams": ["wal-loom"]}],
            "reviews": [],
        })
        self.assertTrue(seam_fail["landing_blocked"])
        self.assertEqual(seam_fail["overall"], "flagged")

        # Duplicate model flagged + unreachable model blocks risky landing and prints LANDING BLOCKED
        unreach = eval_json({
            "target": "auth-refresh",
            "reviewer_pool": POOL_4[:2],
            "unreachable_models": [{"provider": "openai", "model": "gpt-5.4", "harness": "codex", "reason": "codex CLI missing"}],
            "vectors": [{"name": "auth", "risk": 0.63}],
            "reviews": [
                {"vector": "auth", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["rc-1"]},
                {"vector": "auth", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["rc-1"]},
            ],
        })
        vec = unreach["vectors"][0]
        self.assertEqual(vec["action"], "flag")
        self.assertEqual(vec["reason"], "remaining_pool_models_unreachable")
        self.assertTrue(any("duplicate_model_on_vector" in v for v in vec["rule_violations"]))
        self.assertTrue(unreach["landing_blocked"])
        md = run_ledger({
            "target": "auth-refresh",
            "reviewer_pool": POOL_4[:2],
            "unreachable_models": [{"provider": "openai", "model": "gpt-5.4", "reason": "codex CLI missing"}],
            "vectors": [{"name": "auth", "risk": 0.63}],
            "reviews": [{"vector": "auth", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["rc-1"]}],
        }, "--markdown").stdout
        self.assertIn("LANDING BLOCKED", md)
        self.assertIn("codex CLI missing", md)

    def test_capture_recapture_unanimous_small_count_reason_and_jackknife_mh(self):
        # 2 models unanimously find the exact same single bug with unused pool models remaining:
        # MUST emit unanimous_small_count_needs_capture_recapture_check (NOT models_still_finding_new_bugs!)
        unanimous = eval_json({
            "reviewer_pool": POOL_4,
            "vectors": [{"name": "wal", "risk": 0.63}],
            "reviews": [
                {"vector": "wal", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["rc-1"]},
                {"vector": "wal", "provider": "openai", "model": "gpt-5.4", "verified": ["rc-1"]},
            ],
        })
        v_un = unanimous["vectors"][0]
        self.assertEqual(v_un["action"], "continue")
        self.assertEqual(v_un["reason"], "unanimous_small_count_needs_capture_recapture_check")
        self.assertEqual(v_un["estimate"]["estimator"], "chapman_hypergeometric")
        # Default mode uses ZERO arbitrary confidence_alpha/Z_95 cutoff: reports exact p_at_least_one_unfound!
        self.assertIsNone(v_un["estimate"]["confidence_alpha"])
        self.assertAlmostEqual(v_un["estimate"]["p_at_least_one_unfound"], 0.5, places=4)
        self.assertIsNone(v_un["estimate"]["estimated_unfound_upper"])

        # Explicit confidence_alpha derives quantiles dynamically via statistics.NormalDist (no hardcoded Z_95!)
        explicit_alpha = eval_json({
            "reviewer_pool": POOL_4,
            "confidence_alpha": 0.05,
            "vectors": [{"name": "wal", "risk": 0.63}],
            "reviews": [
                {"vector": "wal", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [f"b{i}" for i in range(20)]},
                {"vector": "wal", "provider": "openai", "model": "gpt-5.4", "verified": [f"b{i}" for i in range(20)]},
            ],
        })
        self.assertTrue(explicit_alpha["vectors"][0]["estimate"]["can_stop"])
        self.assertEqual(explicit_alpha["vectors"][0]["estimate"]["confidence_alpha"], 0.05)

        # Structural hygiene: zero hardcoded Z_95 magic floats and max control-flow nesting depth <= 2 in lib/astack_ledger/
        import ast

        def _depth(node: ast.AST, d: int = 0) -> int:
            nd = d + (1 if isinstance(node, (ast.If, ast.For, ast.While, ast.With, ast.Try)) else 0)
            return max([nd] + [_depth(c, nd) for c in ast.iter_child_nodes(node)])

        for py_file in sorted((ROOT / "lib" / "astack_ledger").glob("*.py")):
            src = py_file.read_text(encoding="utf-8")
            self.assertNotIn("Z_95", src, f"hardcoded Z_95 constant in {py_file.name}")
            tree = ast.parse(src)
            for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef)):
                self.assertLessEqual(_depth(fn), 2, f"{py_file.name}:{fn.name} nesting depth > 2")

        # Distinct singletons MUST emit models_still_finding_new_bugs
        distinct = eval_json({
            "reviewer_pool": POOL_4,
            "vectors": [{"name": "wal", "risk": 0.63}],
            "reviews": [
                {"vector": "wal", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["rc-1"]},
                {"vector": "wal", "provider": "openai", "model": "gpt-5.4", "verified": ["rc-2"]},
            ],
        })
        self.assertEqual(distinct["vectors"][0]["reason"], "models_still_finding_new_bugs")

        # 3 reviewers with strong unanimous overlap -> jackknife_mh
        three = eval_json({
            "reviewer_pool": POOL_4[:3],
            "vectors": [{"name": "wal", "risk": 0.63}],
            "reviews": [
                {"vector": "wal", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["b1", "b2", "b3"]},
                {"vector": "wal", "provider": "openai", "model": "gpt-5.4", "verified": ["b1", "b2", "b3"]},
                {"vector": "wal", "provider": "google", "model": "gemini-2.5-pro", "verified": ["b1", "b2", "b3"]},
            ],
        })
        self.assertEqual(three["vectors"][0]["estimate"]["estimator"], "jackknife_mh")
        self.assertEqual(three["vectors"][0]["action"], "stop")
        self.assertEqual(three["vectors"][0]["verdict"], "fix_and_rereview")

    def test_pinned_scorer_invariants_power_of_two_closed_horizon_and_commit_grouping(self):
        # 3a) Power-of-two bucketing for finite numeric features (bools untouched)
        self.assertEqual(bucket_feature_value(0), "0")
        self.assertEqual(bucket_feature_value(1), "2^0")
        self.assertEqual(bucket_feature_value(2), "2^1")
        self.assertEqual(bucket_feature_value(3), "2^1")
        self.assertEqual(bucket_feature_value(4), "2^2")
        self.assertEqual(bucket_feature_value(7), "2^2")
        self.assertEqual(bucket_feature_value(True), "true")
        self.assertEqual(bucket_feature_value(False), "false")

        # Raw varied integers (100..159 vs 1..3) MUST be bucketed so size feature is selected and beats constant!
        train = []
        for i in range(60):
            big = (i % 2 == 0)
            train.append({
                "atom_id": f"a{i}",
                "order": i,
                "commit": f"c{i}",
                "file": "f.rs",
                "features": {"lines_changed": (100 + i) if big else (1 + (i % 2))},
                "fault_within_horizon": big,
            })
        # 3b) Closed horizon enforced directly by scorer: horizon=10 drops orders 50..59!
        mix = fit_atom_risk_mixture(
            train,
            [
                {"atom_id": "big", "commit": "c99", "file": "f.rs", "features": {"lines_changed": 120}},
                {"atom_id": "small", "commit": "c99", "file": "f.rs", "features": {"lines_changed": 2}},
            ],
            horizon=10,
        )
        self.assertEqual(mix["train_atoms_count"], 50)
        self.assertEqual(mix["dropped_open_horizon_atoms"], 10)
        self.assertTrue(mix["beats_constant"])
        self.assertIn("lines_changed", mix["selected_features"])
        by_id = {a["atom_id"]: a for a in mix["scored_atoms"]}
        self.assertGreater(by_id["big"]["q"], by_id["small"]["q"] * 3.0)

        # 3c) Whole-change risk MUST group by commit ID across vectors before clustering!
        phi = 1.5
        scored = score_vectors(
            [
                {"name": "v_lock", "commit_masses": {"c1": 0.6, "c2": 0.4}},
                {"name": "v_wal", "commit_masses": {"c1": 0.6, "c2": 0.4}},
            ],
            phi=phi,
        )
        expected_grouped = 1.0 - ((1.0 + phi * 1.2) ** (-1.0 / phi)) * ((1.0 + phi * 0.8) ** (-1.0 / phi))
        wrong_ungrouped = 1.0 - (((1.0 + phi * 0.6) ** (-1.0 / phi)) ** 2) * (((1.0 + phi * 0.4) ** (-1.0 / phi)) ** 2)
        self.assertAlmostEqual(scored["change_risk"], expected_grouped, places=5)
        self.assertLess(scored["change_risk"], wrong_ungrouped - 0.01)

        # Exact inverse round-trip & unbounded phi MLE (no 64.0 cap!)
        m_orig = 1.75
        p_val = compose_vector_risk({"c1": m_orig}, phi)
        self.assertAlmostEqual(invert_risk_to_mass(p_val, phi), m_orig, places=6)
        self.assertGreaterEqual(fit_clustering_phi([({"c1": 2.0}, False), ({"c1": 2.0}, False), ({"c1": 2.0}, True)]), 0.0)
        # Heavy overdispersion where true MLE phi >> 64 (must not clip at 64.0!)
        heavy_past = [({"c1": 50.0}, False)] * 19 + [({"c1": 50.0}, True)]
        self.assertGreater(fit_clustering_phi(heavy_past), 64.0)
        # Huge mass must STILL round strictly < 1.0 so score output always pipes cleanly into ledger!
        huge = score_vectors([{"name": "mega", "commit_masses": {"c1": 200.0}}], phi=0.0)
        self.assertLess(huge["change_risk"], 1.0)
        self.assertLess(huge["vectors"][0]["risk"], 1.0)
        piped = eval_json({"reviewer_pool": POOL_4[:2], "vectors": huge["vectors"], "reviews": []})
        self.assertEqual(piped["overall"], "continue")

    def test_anchored_catch_table_sharp_exchangeable_brackets_no_optimistic_point(self):
        # Amphora anchor: k0=2, caught=5, total=26 -> m0 = 21.5/27 = 0.796296
        ct = build_catch_table("anchored", anchor={"k": 2, "caught": 5, "total": 26}, max_k=16)
        m0 = 21.5 / 27.0
        self.assertEqual(ct["provenance"], "anchored")
        self.assertAlmostEqual(ct["miss_by_k"]["2"], m0, places=5)
        self.assertEqual(ct["miss_bracket_by_k"]["2"], [round(m0, 6), round(m0, 6)])

        # Off-anchor k in {1, 4, 8, 16}: point MUST be None (NEVER optimistic geometric m0^(k/k0)!)
        self.assertIsNone(ct["miss_by_k"]["1"])
        self.assertAlmostEqual(ct["miss_bracket_by_k"]["1"][0], m0, places=4)
        self.assertAlmostEqual(ct["miss_bracket_by_k"]["1"][1], m0 ** 0.5, places=4)
        for k in (4, 8, 16):
            self.assertIsNone(ct["miss_by_k"][str(k)], f"k={k} must not report optimistic point")
            lo, hi = ct["miss_bracket_by_k"][str(k)]
            self.assertAlmostEqual(lo, m0 ** (k / 2.0), places=4)
            self.assertAlmostEqual(hi, m0, places=4)
            # Internal allocation curve MUST lie strictly inside (lo, hi) with diminishing returns
            pt_k, alloc_k, lo_k, hi_k = catch_miss_at(ct, k)
            self.assertIsNone(pt_k)
            self.assertGreater(alloc_k, lo_k)
            self.assertLess(alloc_k, hi_k)

        # Ledger surfaces residual_risk=None off-anchor and commit-grouped residual bracket across vectors!
        res = eval_json({
            "reviewer_pool": POOL_4,
            "catch_table": {"provenance": "anchored", "anchor": {"k": 2, "caught": 5, "total": 26}},
            "vectors": [
                {"name": "v1", "risk": compose_vector_risk({"c1": 1.0}, 1.0), "phi": 1.0, "commit_masses": {"c1": 1.0}},
                {"name": "v2", "risk": compose_vector_risk({"c1": 1.0}, 1.0), "phi": 1.0, "commit_masses": {"c1": 1.0}},
            ],
            "reviews": [
                {"vector": "v1", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []},
                {"vector": "v1", "provider": "openai", "model": "gpt-5.4", "verified": []},
                {"vector": "v1", "provider": "google", "model": "gemini-2.5-pro", "verified": []},
                {"vector": "v2", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []},
                {"vector": "v2", "provider": "openai", "model": "gpt-5.4", "verified": []},
            ],
        })
        by_v = {v["name"]: v for v in res["vectors"]}
        self.assertIsNone(by_v["v1"]["residual_risk"])
        self.assertIsNotNone(by_v["v1"]["residual_risk_bracket"])
        self.assertIsNotNone(by_v["v2"]["residual_risk"])  # at exact anchor k=2
        self.assertIsNone(res["change_residual_risk"])     # v1 is off-anchor -> whole change point is None
        ch_lo, ch_hi = res["change_residual_risk_bracket"]
        self.assertLess(ch_lo, ch_hi)
        # Whole-change bracket must match commit-grouped computation
        expected = change_residual_risk_with_bracket([({"c1": 1.0}, 3), ({"c1": 1.0}, 2)], 1.0, ct)
        self.assertEqual(res["change_residual_risk_bracket"], expected["change_residual_risk_bracket"])

    def test_level_invariant_wave1_mass_allocation_plenty_tight_and_overrun_budgets(self):
        pool_1m = [{**m, "cost_minutes": 1.0} for m in POOL_4]
        validated_outcomes = [
            {
                "review_id": f"past-{i}",
                "vectors": [
                    {"name": "v_hot", "hist_share": 0.78, "reviewers_completed": 3, "observed_blockers": 2},
                    {"name": "v_mid", "hist_share": 0.18, "reviewers_completed": 2, "observed_blockers": 0},
                    {"name": "v_low", "hist_share": 0.04, "reviewers_completed": 1, "observed_blockers": 0},
                ],
            }
            for i in range(6)
        ]

        def _wave1(scale: float, budget_min: float, outcomes: list[dict] | None = None) -> dict:
            payload = {
                "reviewer_pool": pool_1m,
                "budget": {"budget_minutes": budget_min, "elapsed_minutes": 0.0},
                "vectors": [
                    {"name": "v_hot", "risk": compose_vector_risk({"c1": 17.6 * scale}, 1.0), "phi": 1.0, "mass": 17.6 * scale},
                    {"name": "v_mid", "risk": compose_vector_risk({"c2": 4.0 * scale}, 1.0), "phi": 1.0, "mass": 4.0 * scale},
                    {"name": "v_low", "risk": compose_vector_risk({"c3": 1.0 * scale}, 1.0), "phi": 1.0, "mass": 1.0 * scale},
                ],
                "reviews": [],
            }
            if outcomes is not None:
                payload["past_review_outcomes"] = outcomes
            return eval_json(payload)

        # 1a) Greedy risk-scaled Wave 1 on skewed vectors (17.6 / 4.0 / 1.0) with plenty budget (30m):
        # Never capped at 2 AND never blasts all 12! Validated -> 4 / 1 / 1 (6 slots); cold start -> 4 / 2 / 2 (8 slots), both 100% level-invariant!
        val_30 = _wave1(1.0, 30.0, validated_outcomes)
        val_30_10x = _wave1(10.0, 30.0, validated_outcomes)
        cold_30 = _wave1(1.0, 30.0)
        cold_30_10x = _wave1(10.0, 30.0)
        self.assertEqual({v["name"]: len(v["next_models"]) for v in val_30["vectors"]}, {"v_hot": 4, "v_mid": 1, "v_low": 1})
        self.assertEqual(
            {v["name"]: len(v["next_models"]) for v in val_30["vectors"]},
            {v["name"]: len(v["next_models"]) for v in val_30_10x["vectors"]},
        )
        self.assertEqual({v["name"]: len(v["next_models"]) for v in cold_30["vectors"]}, {"v_hot": 4, "v_mid": 2, "v_low": 2})
        self.assertEqual(
            {v["name"]: len(v["next_models"]) for v in cold_30["vectors"]},
            {v["name"]: len(v["next_models"]) for v in cold_30_10x["vectors"]},
        )
        self.assertEqual(val_30["risk_allocation"]["wave_stop_reason"], "risk_scaled_wave_capacity")
        self.assertEqual(val_30["risk_allocation"]["unused_budget"], 24.0)
        self.assertLess(val_30["risk_allocation"]["dynamic_gap_share"], 0.25)
        self.assertFalse(val_30["risk_allocation"]["budget_exceeded"])
        self.assertLess(val_30_10x["change_risk"], 1.0)

        # 1b) User's 3-vector scenario (store=2.7, dialect=5.6, memory-budget=0.56+gap=3.0) at B=6, 8, 12, AND with wave_budget_minutes=30:
        # Pure greedy reflects risk across all budgets; wave_budget_minutes=30 is a CEILING (never overrides risk_demand=9!);
        # gap_brief strictly targets ONLY vectors lifted above their historical share (memory-budget ONLY, NOT dialect/store!)
        u_vecs = [
            {"name": "store", "risk": 0.70, "mass": 2.7},
            {"name": "dialect", "risk": 0.85, "mass": 5.6},
            {"name": "memory-budget", "risk": 0.43, "mass": 0.56, "gap_mass": 3.0},
        ]
        u6 = eval_json({"reviewer_pool": pool_1m, "budget": {"budget_minutes": 6.0, "elapsed_minutes": 0.0}, "vectors": u_vecs, "reviews": []})
        u8 = eval_json({"reviewer_pool": pool_1m, "budget": {"budget_minutes": 8.0, "elapsed_minutes": 0.0}, "vectors": u_vecs, "reviews": []})
        u12 = eval_json({"reviewer_pool": pool_1m, "budget": {"budget_minutes": 12.0, "elapsed_minutes": 0.0}, "vectors": u_vecs, "reviews": []})
        u_wcap30 = eval_json({"reviewer_pool": pool_1m, "budget": {"budget_minutes": 30.0, "elapsed_minutes": 0.0, "wave_budget_minutes": 30.0}, "vectors": u_vecs, "reviews": []})
        self.assertEqual(u6["risk_allocation"]["planned_reviewers"], 6)
        self.assertEqual(u8["risk_allocation"]["planned_reviewers"], 8)  # uses ALL 8 slots!
        self.assertEqual(max(len(v["next_models"]) for v in u8["vectors"]), 3)
        self.assertEqual(u12["risk_allocation"]["planned_reviewers"], 9)  # risk-scaled 4 / 3 / 2, NOT flat 4/4/4!
        self.assertEqual(u_wcap30["risk_allocation"]["planned_reviewers"], 9)  # Bug 1 regression: wave cap NEVER overrides risk scaling!
        self.assertEqual(sorted(len(v["next_models"]) for v in u12["vectors"]), [2, 3, 4])
        self.assertEqual(u12["risk_allocation"]["wave_stop_reason"], "risk_scaled_wave_capacity")
        # Bug 3 + per-reviewer brief_mode regression: gap lift singles out memory-budget (NOT all vectors),
        # and assigns gap_brief to ONLY ONE reviewer while the other runs standard!
        self.assertEqual(
            u12["risk_allocation"]["brief_modes_by_vector"],
            {"store": "standard", "dialect": "standard", "memory-budget": "standard_plus_gap_brief"},
        )
        u12_by_v = {v["name"]: v for v in u12["vectors"]}
        self.assertEqual([m["brief_mode"] for m in u12_by_v["store"]["next_models"]], ["standard"] * 2)
        self.assertEqual([m["brief_mode"] for m in u12_by_v["dialect"]["next_models"]], ["standard"] * 3)
        mb_u12_modes = [m["brief_mode"] for m in u12_by_v["memory-budget"]["next_models"]]
        self.assertEqual(len(mb_u12_modes), 4)
        self.assertEqual(mb_u12_modes.count("gap_brief"), 1)
        self.assertEqual(mb_u12_modes.count("standard"), 3)

        # 1-reviewer gap-lifted vector (e.g. gates-standards getting 1 reviewer) MUST NOT drop standard review:
        # it gets standard_with_gap_focus in Wave 1, then gap_brief for its 2nd reviewer in Wave 2!
        one_rev_gap = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 12.0, "elapsed_minutes": 0.0},
            "vectors": [
                {"name": "bench-gauntlet", "risk": 0.90, "mass": 12.0, "gap_mass": 0.2},
                {"name": "store", "risk": 0.85, "mass": 10.0, "gap_mass": 0.2},
                {"name": "wal", "risk": 0.80, "mass": 8.0, "gap_mass": 0.2},
                {"name": "memory-budget", "risk": 0.45, "mass": 1.0, "gap_mass": 5.0},
                {"name": "gates-standards", "risk": 0.10, "mass": 0.1, "gap_mass": 0.2},
            ],
            "reviews": [],
        })
        by_1r = {v["name"]: v for v in one_rev_gap["vectors"]}
        self.assertEqual(len(by_1r["gates-standards"]["next_models"]), 1)
        self.assertTrue(by_1r["gates-standards"]["gap_lifted"])
        self.assertEqual(by_1r["gates-standards"]["brief_mode"], "standard_with_gap_focus")
        self.assertEqual(by_1r["gates-standards"]["next_models"][0]["brief_mode"], "standard_with_gap_focus")
        self.assertTrue(any("gates-standards" in a and "[standard_with_gap_focus]" in a for a in one_rev_gap["next_actions"]))
        # Multi-reviewer gap-lifted memory-budget gets standard for primary reviewer(s) + 1 gap_brief infielder
        mb_modes = [m["brief_mode"] for m in by_1r["memory-budget"]["next_models"]]
        self.assertGreaterEqual(len(mb_modes), 2)
        self.assertEqual(mb_modes.count("gap_brief"), 1)
        self.assertEqual(mb_modes.count("standard"), len(mb_modes) - 1)
        # Wave 2 on gates-standards (k=1 standard_with_gap_focus completed, 1 more reviewer needed): 2nd reviewer gets standard
        # because standard_with_gap_focus already covered gap focus; if Wave 1 only ran standard, Wave 2 gets gap_brief!
        wave2_gates_after_std = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 10.0, "elapsed_minutes": 1.0},
            "vectors": [
                {"name": "bench-gauntlet", "risk": 0.90, "mass": 12.0, "gap_mass": 0.2},
                {"name": "gates-standards", "risk": 0.10, "mass": 0.1, "gap_mass": 0.4},
            ],
            "reviews": [
                {"vector": "gates-standards", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
            ],
        })
        gs_w2 = {v["name"]: v for v in wave2_gates_after_std["vectors"]}["gates-standards"]
        self.assertEqual([m["brief_mode"] for m in gs_w2["next_models"]], ["gap_brief"])
        self.assertEqual(gs_w2["brief_mode"], "gap_brief")
        # If a dedicated gap_brief already ran in Wave 1, Wave 2 stays standard instead of repeating gap_brief
        wave2_after_gap = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 10.0, "elapsed_minutes": 2.0},
            "vectors": [
                {"name": "bench-gauntlet", "risk": 0.90, "mass": 12.0, "gap_mass": 0.2},
                {"name": "memory-budget", "risk": 0.45, "mass": 1.0, "gap_mass": 5.0},
            ],
            "reviews": [
                {"vector": "memory-budget", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["b1"], "brief_mode": "standard"},
                {"vector": "memory-budget", "provider": "openai", "model": "gpt-5.4", "verified": ["b2"], "brief_mode": "gap_brief"},
            ],
        })
        mb_w2 = {v["name"]: v for v in wave2_after_gap["vectors"]}["memory-budget"]
        self.assertEqual([m["brief_mode"] for m in mb_w2["next_models"]], ["standard", "standard"])
        self.assertEqual(mb_w2["brief_mode"], "standard")
        # Hard max_budget_minutes trimming a 2-reviewer gap vector down to 1 reviewer in Wave 1 converts it to standard_with_gap_focus
        trimmed_gap = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 5.0, "elapsed_minutes": 0.0, "max_budget_minutes": 2.0},
            "vectors": [
                {"name": "store", "risk": 0.85, "mass": 10.0, "gap_mass": 0.1},
                {"name": "memory-budget", "risk": 0.45, "mass": 1.0, "gap_mass": 5.0},
            ],
            "reviews": [],
        })
        mb_trim = {v["name"]: v for v in trimmed_gap["vectors"]}["memory-budget"]
        self.assertEqual(len(mb_trim["next_models"]), 1)
        self.assertEqual(mb_trim["next_models"][0]["brief_mode"], "standard_with_gap_focus")

        # Model failover & provider rotation for gap_brief:
        # 1) Multi-vector gap_brief rotates across different non-worker models (no single-vendor concentration!)
        rot = eval_json({
            "reviewer_pool": pool_1m,
            "worker_model": {"provider": "anthropic", "model": "claude-sonnet-4-6"},
            "budget": {"budget_minutes": 20.0, "elapsed_minutes": 0.0},
            "vectors": [
                {"name": "store", "risk": 0.90, "mass": 12.0, "gap_mass": 0.1},
                {"name": "wal-storage", "risk": 0.50, "mass": 1.0, "gap_mass": 3.0},
                {"name": "planner-dialect", "risk": 0.50, "mass": 1.0, "gap_mass": 3.0},
            ],
            "reviews": [],
        })
        rot_v = {v["name"]: v for v in rot["vectors"]}
        wal_gap_models = [f"{m['provider']}/{m['model']}" for m in rot_v["wal-storage"]["next_models"] if m["brief_mode"] == "gap_brief"]
        plan_gap_models = [f"{m['provider']}/{m['model']}" for m in rot_v["planner-dialect"]["next_models"] if m["brief_mode"] == "gap_brief"]
        self.assertEqual(len(wal_gap_models), 1)
        self.assertEqual(len(plan_gap_models), 1)
        self.assertNotEqual(wal_gap_models[0], plan_gap_models[0])
        self.assertNotEqual(wal_gap_models[0], "anthropic/claude-sonnet-4-6")
        self.assertNotEqual(plan_gap_models[0], "anthropic/claude-sonnet-4-6")

        # 2) Content-filter block on a gap_brief model (failed_reviews / status="blocked") transfers gap_brief
        # to another reachable approved model AND recharges the replacement slot even when k=2 clean standard reviews finished!
        transfer_fail = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 3.0, "elapsed_minutes": 3.0},
            "vectors": [
                {"name": "store", "risk": 0.90, "mass": 12.0, "gap_mass": 0.1},
                {"name": "wal-storage", "risk": 0.50, "mass": 1.0, "gap_mass": 3.0},
            ],
            "reviews": [
                {"vector": "store", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "store", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "openai", "model": "gpt-5.4", "status": "blocked", "reason": "content_filter", "brief_mode": "gap_brief"},
            ],
        })
        wal_tf = {v["name"]: v for v in transfer_fail["vectors"]}["wal-storage"]
        self.assertEqual(wal_tf["action"], "continue")
        self.assertEqual(wal_tf["reason"], "gap_brief_transfer_after_model_failure")
        self.assertEqual(wal_tf["failed_reviews"], 1)
        self.assertEqual(len(wal_tf["next_models"]), 1)
        self.assertEqual(wal_tf["next_models"][0]["model"], "claude-sonnet-4-6")
        self.assertEqual(wal_tf["next_models"][0]["brief_mode"], "gap_brief")
        self.assertEqual(transfer_fail["risk_allocation"]["recharged_slots"], 1)
        self.assertEqual(transfer_fail["risk_allocation"]["recharge_reason"], "model_failure_transfer")
        self.assertTrue(any("content_filter" in c.get("reason", "") for c in transfer_fail["could_not_test"]))

        # 3) Marking the blocked model in unreachable_models (with standard brief_mode logged on completed reviews)
        # ALSO transfers gap_brief automatically even without explicit failed_reviews!
        transfer_unreach = eval_json({
            "reviewer_pool": pool_1m,
            "unreachable_models": [{"provider": "openai", "model": "gpt-5.4", "reason": "content_filter"}],
            "budget": {"budget_minutes": 4.0, "elapsed_minutes": 2.0},
            "vectors": [
                {"name": "store", "risk": 0.90, "mass": 12.0, "gap_mass": 0.1},
                {"name": "wal-storage", "risk": 0.50, "mass": 1.0, "gap_mass": 3.0},
            ],
            "reviews": [
                {"vector": "store", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "store", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
            ],
        })
        wal_tu = {v["name"]: v for v in transfer_unreach["vectors"]}["wal-storage"]
        self.assertEqual(wal_tu["action"], "continue")
        self.assertEqual(wal_tu["reason"], "gap_brief_transfer_after_model_failure")
        self.assertEqual(wal_tu["next_models"][0]["model"], "claude-sonnet-4-6")
        self.assertEqual(wal_tu["next_models"][0]["brief_mode"], "gap_brief")

        # 4) If NO unused reachable approved model remains when gap_brief fails, ledger flags honestly!
        no_transfer = eval_json({
            "reviewer_pool": pool_1m[:3],
            "budget": {"budget_minutes": 3.0, "elapsed_minutes": 3.0},
            "vectors": [
                {"name": "store", "risk": 0.90, "mass": 12.0, "gap_mass": 0.1},
                {"name": "wal-storage", "risk": 0.50, "mass": 1.0, "gap_mass": 3.0},
            ],
            "reviews": [
                {"vector": "wal-storage", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
            ],
            "failed_reviews": [
                {"vector": "wal-storage", "provider": "openai", "model": "gpt-5.4", "reason": "content_filter", "brief_mode": "gap_brief"},
            ],
        })
        wal_nt = {v["name"]: v for v in no_transfer["vectors"]}["wal-storage"]
        self.assertEqual(wal_nt["action"], "flag")
        self.assertEqual(wal_nt["reason"], "gap_brief_unrun_pool_exhausted")
        self.assertTrue(wal_nt["landing_blocked"])
        self.assertTrue(any("gap_brief could not transfer" in c.get("reason", "") for c in no_transfer["could_not_test"]))
        # Conservation & failed-slot return on flagged vectors:
        ra_nt = no_transfer["risk_allocation"]
        self.assertEqual(ra_nt["failed_reviewers"], 1)
        self.assertEqual(ra_nt["failed_slots_returned"], 1)
        self.assertEqual(ra_nt["flagged_vectors"], 2)  # store (0 reviews, budget done) + wal-storage (gap_brief unrun)
        self.assertEqual(ra_nt["closed_vectors"] + ra_nt["flagged_vectors"] + ra_nt["open_vectors"], 2)

        # 5) Capacity tracking never suffers phantom slots, double-counted failures, or stale recharge after recovery:
        # 5a) Duplicate failure logged in BOTH reviews(status=failed) and failed_reviews dedupes to 1;
        #     per-vector available pool caps at 2 remaining models so extra slots flow to store instead of burning phantom slots!
        #     (Non-blocked transient failure stays vector-scoped so store can still use gpt-5.4;
        #      content-filter 'blocked' promotes globally to unreachable across ALL vectors!)
        dedupe_cap = eval_json({
            "reviewer_pool": pool_1m[:3],
            "budget": {"budget_minutes": 5.0, "elapsed_minutes": 0.0},
            "vectors": [
                {"name": "wal-storage", "risk": 0.85, "mass": 8.0, "gap_mass": 4.0},
                {"name": "store", "risk": 0.85, "mass": 8.0, "gap_mass": 4.0},
            ],
            "reviews": [
                {"vector": "wal-storage", "provider": "openai", "model": "gpt-5.4", "status": "failed", "reason": "exit_1", "brief_mode": "gap_brief"},
            ],
            "failed_reviews": [
                {"vector": "wal-storage", "provider": "openai", "model": "gpt-5.4", "status": "failed", "reason": "exit_1", "brief_mode": "gap_brief"},
            ],
        })
        ra_dc = dedupe_cap["risk_allocation"]
        self.assertEqual(ra_dc["failed_reviewers"], 1)  # deduped, NOT 2!
        self.assertEqual(ra_dc["returned_slots"], 1)    # failed slot returned immediately!
        dc_by_v = {v["name"]: v for v in dedupe_cap["vectors"]}
        self.assertEqual(len(dc_by_v["wal-storage"]["next_models"]), 2)  # capped at 2 remaining non-failed models!
        self.assertEqual(len(dc_by_v["store"]["next_models"]), 3)        # non-blocked vector failure still lets store use gpt-5.4!
        self.assertEqual(ra_dc["wave_stop_reason"], "pool_saturated")

        # Global content-filter block promotion: a 'blocked' failure on planner-dialect MUST exclude that model
        # from EVERY OTHER vector (e.g. wal-storage) just like unreachable_models!
        global_block = eval_json({
            "reviewer_pool": pool_1m[:3],
            "budget": {"budget_minutes": 6.0, "elapsed_minutes": 0.0},
            "vectors": [
                {"name": "planner-dialect", "risk": 0.85, "mass": 8.0, "gap_mass": 4.0},
                {"name": "wal-storage", "risk": 0.85, "mass": 8.0, "gap_mass": 4.0},
            ],
            "failed_reviews": [
                {"vector": "planner-dialect", "provider": "openai", "model": "gpt-5.4", "status": "blocked", "reason": "content filter", "brief_mode": "gap_brief"},
            ],
        })
        for vo in global_block["vectors"]:
            assigned = {m["model"] for m in vo["next_models"]}
            self.assertNotIn("gpt-5.4", assigned, f"globally blocked model must not be dispatched to {vo['name']}")
            self.assertEqual(len(vo["next_models"]), 2)

        # OpenAI cybersecurity-risk phrasing ("This content was flagged for possible cybersecurity risk...")
        # in a failed receipt MUST classify as blocked and promote globally across ALL vectors (including wave 2)!
        cyber_block = eval_json({
            "reviewer_pool": pool_1m[:3],
            "budget": {"budget_minutes": 6.0, "elapsed_minutes": 0.0},
            "vectors": [
                {"name": "planner-dialect", "risk": 0.85, "mass": 8.0, "gap_mass": 4.0},
                {"name": "wal-storage", "risk": 0.85, "mass": 8.0, "gap_mass": 4.0},
            ],
            "dispatch_receipts": [
                {
                    "run_id": "r-cyber-1", "state": "failed", "role": "reviewer", "vector": "planner-dialect",
                    "provider": "openai", "model": "gpt-5.4", "exit_code": 1, "timed_out": False,
                    "note": "This content was flagged for possible cybersecurity risk and cannot be processed.",
                    "timestamp": "2026-11-28T08:00:00Z", "finished_at": "2026-11-28T08:00:05Z",
                },
            ],
        })
        for vo in cyber_block["vectors"]:
            assigned = {m["model"] for m in vo["next_models"]}
            self.assertNotIn("gpt-5.4", assigned, f"cybersecurity-flagged model must be globally unreachable on {vo['name']}")
        self.assertTrue(any(c.get("model") == "openai/gpt-5.4" and "blocked:" in c.get("reason", "") for c in cyber_block["could_not_test"]))

        # Structural defense: even an unrecognized vendor error failing across >=2 distinct vectors with 0 completions
        # MUST promote globally so Wave 2 never keeps feeding doomed slots to a broken/filtered model!
        unseen_sys = eval_json({
            "reviewer_pool": pool_1m[:3],
            "budget": {"budget_minutes": 9.0, "elapsed_minutes": 0.0},
            "vectors": [
                {"name": "v1", "risk": 0.85, "mass": 4.0},
                {"name": "v2", "risk": 0.85, "mass": 4.0},
                {"name": "v3", "risk": 0.85, "mass": 4.0},
            ],
            "dispatch_receipts": [
                {"run_id": "r-u1", "state": "failed", "role": "reviewer", "vector": "v1", "provider": "openai", "model": "gpt-5.4", "exit_code": 1, "note": "upstream automated screening rejected request"},
                {"run_id": "r-u2", "state": "failed", "role": "reviewer", "vector": "v2", "provider": "openai", "model": "gpt-5.4", "exit_code": 1, "note": "upstream automated screening rejected request"},
            ],
        })
        v3_assigned = {m["model"] for m in {v["name"]: v for v in unseen_sys["vectors"]}["v3"]["next_models"]}
        self.assertNotIn("gpt-5.4", v3_assigned)
        self.assertTrue(any("failed across 2 vectors with 0 completions" in c.get("reason", "") for c in unseen_sys["could_not_test"]))

        # Negative filter-marker test: ordinary database/code error strings (even with 'blocked due to',
        # 'policy violation', 'request was flagged', 'output blocked', etc.) MUST stay vector-scoped (NOT globally banned)!
        for benign_note in (
            "thread panicked: writer blocked due to WAL lock held by reader",
            "eviction policy violation: page 12 pinned",
            "request was flagged stale by checkpoint",
            "test output blocked on pipe; SIGPIPE",
            "test blocked_reader_wakes ... FAILED",
            "no method named policy on moderation_queue; cybersecurity_risk field",
            "retry_policy assertion failed",
            "row was flagged as dirty during compaction",
            "guardrail_check exited with status 1",
            "libsql namespace config keys: block_reads, block_writes, block_reason",
        ):
            benign_fail = eval_json({
                "reviewer_pool": pool_1m[:3],
                "budget": {"budget_minutes": 6.0, "elapsed_minutes": 0.0},
                "vectors": [
                    {"name": "planner-dialect", "risk": 0.85, "mass": 8.0},
                    {"name": "wal-storage", "risk": 0.85, "mass": 8.0},
                ],
                "dispatch_receipts": [
                    {
                        "run_id": "r-benign", "state": "failed", "role": "reviewer", "vector": "planner-dialect",
                        "provider": "openai", "model": "gpt-5.4", "exit_code": 1, "note": benign_note,
                    },
                ],
            })
            wal_assigned = {m["model"] for m in {v["name"]: v for v in benign_fail["vectors"]}["wal-storage"]["next_models"]}
            self.assertIn("gpt-5.4", wal_assigned, f"benign note {benign_note!r} must NOT globally ban gpt-5.4")

        # Real verbatim provider filter messages across OpenAI, Anthropic, Google, and Bedrock MUST classify as blocked!
        for real_refusal in (
            "This content was flagged for possible cybersecurity risk and cannot be processed.",
            "OpenAI API error: invalid_prompt (potentially violating our usage policy)",
            "finish_reason: content_filter",
            "Output blocked by content filtering policy",
            "FinishReason.PROHIBITED_CONTENT",
            "stopReason: guardrail_intervened",
        ):
            refusal_res = eval_json({
                "reviewer_pool": pool_1m[:3],
                "budget": {"budget_minutes": 6.0, "elapsed_minutes": 0.0},
                "vectors": [
                    {"name": "planner-dialect", "risk": 0.85, "mass": 8.0},
                    {"name": "wal-storage", "risk": 0.85, "mass": 8.0},
                ],
                "dispatch_receipts": [
                    {
                        "run_id": "r-refusal", "state": "failed", "role": "reviewer", "vector": "planner-dialect",
                        "provider": "openai", "model": "gpt-5.4", "exit_code": 1, "note": real_refusal,
                    },
                ],
            })
            wal_assigned = {m["model"] for m in {v["name"]: v for v in refusal_res["vectors"]}["wal-storage"]["next_models"]}
            self.assertNotIn("gpt-5.4", wal_assigned, f"provider refusal {real_refusal!r} MUST globally block gpt-5.4")

        # 5b) Explicit contradictory input (same model BOTH completed AND failed on one vector) MUST raise exit 2 (R8 regression)!
        contradictory = run_ledger({
            "reviewer_pool": pool_1m[:3],
            "budget": {"budget_minutes": 6.0, "elapsed_minutes": 2.0},
            "vectors": [{"name": "wal-storage", "risk": 0.50, "mass": 2.0}],
            "reviews": [
                {"vector": "wal-storage", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []},
                {"vector": "wal-storage", "provider": "openai", "model": "gpt-5.4", "verified": []},
            ],
            "failed_reviews": [
                {"vector": "wal-storage", "provider": "openai", "model": "gpt-5.4", "status": "blocked", "reason": "content_filter"},
            ],
        })
        self.assertEqual(contradictory.returncode, 2)
        self.assertIn("contradictory status", contradictory.stderr)

        # 5c) Direct dispatch receipt ingestion (--receipts <dir>):
        # - Unrecorded GPT failure receipt auto-ingests and transfers gap_brief to working model (R10 regression!)
        # - Older failed receipt superseded by completed review on retry does NOT raise contradiction or stale failure!
        rec_dir = Path(tempfile.mkdtemp(prefix="astack-receipts-"))
        self.addCleanup(shutil.rmtree, rec_dir, ignore_errors=True)
        (rec_dir / "wal-gpt.md.receipt.json").write_text(json.dumps({
            "run_id": "r-wal-gpt", "state": "failed", "role": "reviewer", "vector": "wal-storage",
            "provider": "openai", "model": "gpt-5.4", "brief_mode": "gap_brief",
            "exit_code": 1, "timed_out": False, "note": "OpenAI content_filter stopped run",
            "timestamp": "2026-11-27T20:00:00Z", "finished_at": "2026-11-27T20:01:00Z",
        }), encoding="utf-8")
        (rec_dir / "store-opus-fail.md.receipt.json").write_text(json.dumps({
            "run_id": "r-store-opus-1", "state": "timed_out", "role": "reviewer", "vector": "store",
            "provider": "anthropic", "model": "claude-opus-4-6", "brief_mode": "standard",
            "exit_code": 124, "timed_out": True,
            "timestamp": "2026-11-27T20:00:00Z", "finished_at": "2026-11-27T20:02:00Z",
        }), encoding="utf-8")
        r10_auto = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 4.0, "elapsed_minutes": 4.0},
            "vectors": [
                {"name": "store", "risk": 0.90, "mass": 12.0, "gap_mass": 0.1},
                {"name": "wal-storage", "risk": 0.50, "mass": 1.0, "gap_mass": 3.0},
            ],
            "reviews": [
                # Lead forgot to list wal-storage's GPT failure in failed_reviews, AND store's opus retry succeeded!
                {"vector": "store", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "store", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
            ],
        }, "--receipts", str(rec_dir))
        r10_v = {v["name"]: v for v in r10_auto["vectors"]}
        self.assertEqual(r10_v["store"]["failed_reviews"], 0)
        self.assertEqual(r10_v["store"]["action"], "stop")
        self.assertEqual(r10_v["wal-storage"]["failed_reviews"], 1)
        self.assertEqual(r10_v["wal-storage"]["action"], "continue")
        self.assertEqual(r10_v["wal-storage"]["reason"], "gap_brief_transfer_after_model_failure")
        self.assertEqual(r10_v["wal-storage"]["next_models"][0]["model"], "claude-sonnet-4-6")
        self.assertEqual(r10_v["wal-storage"]["next_models"][0]["brief_mode"], "gap_brief")

        # 5d) Label regression R5: k=1 (only 1 model completed, zero unused models left, budget done) ->
        # MUST report gap_brief_unrun_pool_exhausted (NOT budget_exhausted)!
        r5_only_one = eval_json({
            "reviewer_pool": pool_1m[:2],
            "budget": {"budget_minutes": 2.0, "elapsed_minutes": 2.0},
            "vectors": [
                {"name": "store", "risk": 0.90, "mass": 12.0, "gap_mass": 0.1},
                {"name": "wal-storage", "risk": 0.50, "mass": 1.0, "gap_mass": 3.0},
            ],
            "reviews": [
                {"vector": "wal-storage", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
            ],
            "failed_reviews": [
                {"vector": "wal-storage", "provider": "openai", "model": "gpt-5.4", "status": "blocked", "reason": "content_filter", "brief_mode": "gap_brief"},
            ],
        })
        wal_r5 = {v["name"]: v for v in r5_only_one["vectors"]}["wal-storage"]
        self.assertEqual(wal_r5["action"], "flag")
        self.assertEqual(wal_r5["verdict"], "pool_exhausted")
        self.assertEqual(wal_r5["reason"], "gap_brief_unrun_pool_exhausted")
        self.assertTrue(wal_r5["landing_blocked"])

        # 5e) Label regression R7: when max_budget_minutes prevents recharging even 1 full slot (0 recharged slots),
        # recharge_reason MUST read capped_by_max_budget (NEVER model_failure_transfer)!
        pool_10m = [{**m, "cost_minutes": 10.0} for m in POOL_4]
        r7_capped = eval_json({
            "reviewer_pool": pool_10m,
            "budget": {"budget_minutes": 40.0, "elapsed_minutes": 40.0, "max_budget_minutes": 42.0},
            "vectors": [
                {"name": "store", "risk": 0.90, "mass": 12.0, "gap_mass": 0.1},
                {"name": "wal-storage", "risk": 0.50, "mass": 1.0, "gap_mass": 3.0},
            ],
            "reviews": [
                {"vector": "store", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "store", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
            ],
            "failed_reviews": [
                {"vector": "wal-storage", "provider": "openai", "model": "gpt-5.4", "status": "blocked", "reason": "content_filter", "brief_mode": "gap_brief"},
            ],
        })
        self.assertEqual(r7_capped["risk_allocation"]["recharged_slots"], 0)
        self.assertEqual(r7_capped["risk_allocation"]["recharge_reason"], "capped_by_max_budget")
        self.assertTrue(r7_capped["risk_allocation"]["recharge_capped_by_max_budget"])

        # 5f) Once a failed gap_brief has ALREADY been recovered by another model, keeping the historical failure
        # in failed_reviews MUST NOT trigger stale recharge on later clean waves!
        recovered = eval_json({
            "reviewer_pool": pool_1m,
            "residual_target": 0.01,
            "budget": {"budget_minutes": 3.0, "elapsed_minutes": 3.0},
            "vectors": [
                {"name": "store", "risk": 0.90, "mass": 12.0, "gap_mass": 0.1},
                {"name": "wal-storage", "risk": 0.50, "mass": 1.0, "gap_mass": 3.0},
            ],
            "reviews": [
                {"vector": "store", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "store", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
                {"vector": "wal-storage", "provider": "anthropic", "model": "claude-sonnet-4-6", "verified": [], "brief_mode": "gap_brief"},
            ],
            "failed_reviews": [
                {"vector": "wal-storage", "provider": "openai", "model": "gpt-5.4", "reason": "content_filter", "brief_mode": "gap_brief"},
            ],
        })
        self.assertEqual(recovered["risk_allocation"]["recharged_slots"], 0)
        self.assertEqual(recovered["risk_allocation"]["recharge_reason"], "none")
        self.assertEqual({v["name"]: v["action"] for v in recovered["vectors"]}["wal-storage"], "stop")
        md_u12 = run_ledger({"reviewer_pool": pool_1m, "budget": {"budget_minutes": 12.0, "elapsed_minutes": 0.0}, "vectors": u_vecs, "reviews": []}, "--markdown").stdout
        self.assertIn("RISK-SCALED WAVE 1", md_u12)

        # 1c) Evidence-driven post-wave parallel expansion + recharge + returned capacity:
        # Wave 1 exhausts 6/6 budget; store & dialect close clean (returning 4 slots!), while memory-budget finds
        # disjoint singletons (m=0 -> informative=False!) -> expands to ALL 2 remaining unused models in parallel,
        # recharges +2 slots automatically, and refreshes gap weights inline!
        recharged = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 6.0, "elapsed_minutes": 6.0},
            "vectors": u_vecs,
            "reviews": [
                {"vector": "store", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []},
                {"vector": "store", "provider": "openai", "model": "gpt-5.4", "verified": []},
                {"vector": "dialect", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []},
                {"vector": "dialect", "provider": "openai", "model": "gpt-5.4", "verified": []},
                {"vector": "memory-budget", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["b1"]},
                {"vector": "memory-budget", "provider": "openai", "model": "gpt-5.4", "verified": ["b2"]},
            ],
        })
        ra_rc = recharged["risk_allocation"]
        self.assertEqual(ra_rc["returned_slots"], 4)
        self.assertEqual(ra_rc["closed_vectors"], 2)
        self.assertEqual(ra_rc["open_vectors"], 1)
        self.assertEqual(ra_rc["recharged_slots"], 2)
        self.assertEqual(ra_rc["recharged_minutes"], 2.0)
        self.assertEqual(ra_rc["effective_budget_minutes"], 8.0)
        self.assertEqual(ra_rc["recharge_reason"], "active_blockers_unsaturated")
        self.assertFalse(ra_rc["budget_exceeded"])
        self.assertEqual({v["name"]: len(v["next_models"]) for v in recharged["vectors"]}, {"store": 0, "dialect": 0, "memory-budget": 2})
        self.assertGreater(recharged["scorer_calibration"]["weights"]["gap"], recharged["scorer_calibration"]["weights"]["hist"])
        md_rc = run_ledger({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 6.0, "elapsed_minutes": 6.0},
            "vectors": u_vecs,
            "reviews": [
                {"vector": "store", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []},
                {"vector": "store", "provider": "openai", "model": "gpt-5.4", "verified": []},
                {"vector": "dialect", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []},
                {"vector": "dialect", "provider": "openai", "model": "gpt-5.4", "verified": []},
                {"vector": "memory-budget", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["b1"]},
                {"vector": "memory-budget", "provider": "openai", "model": "gpt-5.4", "verified": ["b2"]},
            ],
        }, "--markdown").stdout
        self.assertIn("BUDGET RECHARGED", md_rc)
        self.assertIn("4` slot(s) returned", md_rc)

        # Unanimous small count (zero_singletons=True) vs bounded partial overlap (estimated_unfound=0.0):
        # BOTH stay efficient and dispatch only 1 confirming model (NOT over-expanding to all remaining models!)
        unanimous_1 = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 2.0, "elapsed_minutes": 2.0},
            "vectors": [{"name": "mem", "risk": 0.6, "mass": 2.0}],
            "reviews": [
                {"vector": "mem", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["b1"]},
                {"vector": "mem", "provider": "openai", "model": "gpt-5.4", "verified": ["b1"]},
            ],
        })
        self.assertEqual(len(unanimous_1["vectors"][0]["next_models"]), 1)
        self.assertEqual(unanimous_1["risk_allocation"]["recharged_slots"], 1)

        bounded_1 = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 2.0, "elapsed_minutes": 2.0},
            "vectors": [{"name": "mem", "risk": 0.6, "mass": 2.0}],
            "reviews": [
                {"vector": "mem", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["b1", "b2"]},
                {"vector": "mem", "provider": "openai", "model": "gpt-5.4", "verified": ["b1"]},
            ],
        })
        self.assertEqual(len(bounded_1["vectors"][0]["next_models"]), 1)
        self.assertEqual(bounded_1["risk_allocation"]["recharged_slots"], 1)

        # Bounded large unfound estimate (m=1, n1=4, n2=3 -> Chapman estimated_unfound=3.0): expands to both remaining models!
        bounded_2 = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 2.0, "elapsed_minutes": 2.0},
            "vectors": [{"name": "mem", "risk": 0.6, "mass": 2.0}],
            "reviews": [
                {"vector": "mem", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["b1", "b2", "b3", "b4"]},
                {"vector": "mem", "provider": "openai", "model": "gpt-5.4", "verified": ["b1", "b5", "b6"]},
            ],
        })
        self.assertEqual(len(bounded_2["vectors"][0]["next_models"]), 2)
        self.assertEqual(bounded_2["risk_allocation"]["recharged_slots"], 2)

        # Bug 2 regression: hard max_budget_minutes TRIMS next_models & next_actions strictly to fit eff_rem!
        capped_rc = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 6.0, "elapsed_minutes": 6.0, "max_budget_minutes": 7.0},
            "vectors": [
                {"name": "store", "risk": 0.7, "mass": 4.0},
                {"name": "wal", "risk": 0.6, "mass": 2.0},
            ],
            "reviews": [
                {"vector": "store", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["s1"]},
                {"vector": "store", "provider": "openai", "model": "gpt-5.4", "verified": ["s2"]},
                {"vector": "wal", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["w1"]},
                {"vector": "wal", "provider": "openai", "model": "gpt-5.4", "verified": ["w1"]},
            ],
        })
        # store wanted 2 + wal wanted 1 = 3 slots, hard max_budget_minutes=7 allows only +1 recharge -> strictly 1 dispatch kept!
        self.assertEqual(capped_rc["risk_allocation"]["recharged_slots"], 1)
        self.assertEqual(capped_rc["risk_allocation"]["planned_reviewers"], 1)
        self.assertEqual(len(capped_rc["next_actions"]), 1)
        self.assertEqual(capped_rc["risk_allocation"]["trimmed_by_max_budget_slots"], 2)
        self.assertTrue(capped_rc["risk_allocation"]["recharge_capped_by_max_budget"])
        self.assertFalse(capped_rc["risk_allocation"]["budget_exceeded"])
        self.assertTrue(any("max_budget_minutes" in c.get("reason", "") for c in capped_rc["could_not_test"]))

        # Bug 4 regression: lead/test-proven known_blockers trigger recharge & inline gap learning even when reviewers found 0!
        lead_proven = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 6.0, "elapsed_minutes": 6.0},
            "vectors": [
                {"name": "store", "risk": 0.70, "mass": 5.6},
                {"name": "memory-budget", "risk": 0.43, "mass": 0.56, "gap_mass": 3.0, "known_blockers": ["deadline-before-room"]},
            ],
            "reviews": [
                {"vector": "store", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []},
                {"vector": "store", "provider": "openai", "model": "gpt-5.4", "verified": []},
                {"vector": "memory-budget", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []},
                {"vector": "memory-budget", "provider": "openai", "model": "gpt-5.4", "verified": []},
            ],
        })
        by_lp = {v["name"]: v for v in lead_proven["vectors"]}
        self.assertEqual(by_lp["memory-budget"]["action"], "continue")
        self.assertEqual(by_lp["memory-budget"]["reason"], "known_blockers_need_deeper_review")
        self.assertTrue(by_lp["memory-budget"]["landing_blocked"])
        self.assertEqual(lead_proven["risk_allocation"]["recharged_slots"], 1)
        self.assertEqual(lead_proven["risk_allocation"]["returned_slots"], 2)
        self.assertGreater(lead_proven["scorer_calibration"]["weights"]["gap"], lead_proven["scorer_calibration"]["weights"]["hist"])

        # 1d) Single risky vector (M=1): scales cleanly to full pool!
        single_v = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 10.0, "elapsed_minutes": 0.0},
            "vectors": [{"name": "solo", "risk": 0.95, "mass": 5.0}],
            "reviews": [],
        })
        self.assertEqual(len(single_v["vectors"][0]["next_models"]), 4)
        self.assertEqual(single_v["risk_allocation"]["wave_stop_reason"], "pool_saturated")

        # 2) Tight budget (6m): cold start hedges (3 / 2 / 1), validated sharpens to (4 / 1 / 1), level-invariant!
        cold_6 = _wave1(1.0, 6.0)
        val_6 = _wave1(1.0, 6.0, validated_outcomes)
        self.assertEqual({v["name"]: len(v["next_models"]) for v in cold_6["vectors"]}, {"v_hot": 3, "v_mid": 2, "v_low": 1})
        self.assertEqual({v["name"]: len(v["next_models"]) for v in val_6["vectors"]}, {"v_hot": 4, "v_mid": 1, "v_low": 1})
        self.assertFalse(val_6["risk_allocation"]["budget_exceeded"])

        # 3) Very tight budget (3m for 3 vectors): 1 per vector = 3m, zero overspend!
        three_m = _wave1(1.0, 3.0)
        self.assertEqual({v["name"]: len(v["next_models"]) for v in three_m["vectors"]}, {"v_hot": 1, "v_mid": 1, "v_low": 1})
        self.assertFalse(three_m["risk_allocation"]["budget_exceeded"])

        # 4) Sub-minimum budget (2m for 3 vectors): minimum 1-per-vector floor exceeds budget -> explicitly flagged!
        over = _wave1(1.0, 2.0)
        self.assertTrue(over["risk_allocation"]["budget_exceeded"])
        self.assertEqual(over["risk_allocation"]["planned_cost"], 3.0)
        self.assertEqual(over["risk_allocation"]["budget_overrun"], 1.0)
        md_over = run_ledger({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 2.0, "elapsed_minutes": 0.0},
            "vectors": [
                {"name": "v_hot", "risk": 0.8, "mass": 17.6},
                {"name": "v_mid", "risk": 0.5, "mass": 4.0},
                {"name": "v_low", "risk": 0.3, "mass": 1.0},
            ],
            "reviews": [],
        }, "--markdown").stdout
        self.assertIn("BUDGET OVERRUN", md_over)

    def test_additive_model_no_starvation_multi_commit_files_and_dynamic_gap_learning(self):
        # 1) Additive Bayesian model learns BOTH lines_changed AND file_prior_faults without Cartesian starvation!
        train = []
        for i in range(120):
            big_lines = (i % 2 == 0)
            hot_file = ((i // 2) % 2 == 0)
            fault = big_lines and hot_file
            train.append({
                "atom_id": f"a{i}",
                "order": i,
                "commit": f"c{i}",
                "file": f"f{i % 4}.rs",
                "features": {
                    "lines_changed": (512 + i) if big_lines else (2 + (i % 2)),
                    "file_prior_faults": (8 + (i % 3)) if hot_file else 0,
                    "files_in_commit": 1 + (i % 8),
                    "is_new_file": (i % 5 == 0),
                },
                "fault_within_horizon": fault,
            })
        mix = fit_atom_risk_mixture(
            train,
            [
                {"atom_id": "both", "commit": "c1", "file": "m.rs", "features": {"lines_changed": 600, "file_prior_faults": 9, "files_in_commit": 3, "is_new_file": False}},
                {"atom_id": "neither", "commit": "c2", "file": "m.rs", "features": {"lines_changed": 2, "file_prior_faults": 0, "files_in_commit": 3, "is_new_file": False}},
            ],
            horizon=0,
        )
        self.assertTrue(mix["beats_constant"])
        self.assertIn("lines_changed", mix["selected_features"])
        self.assertIn("file_prior_faults", mix["selected_features"])
        by_id = {a["atom_id"]: a for a in mix["scored_atoms"]}
        self.assertGreater(by_id["both"]["q"], by_id["neither"]["q"] * 2.5)
        self.assertGreater(by_id["both"]["epistemic_var"], 0.0)
        self.assertGreater(by_id["both"]["gap_mass"], 0.0)
        self.assertIn("lines_changed", by_id["both"]["feature_contributions"])

        # 2) Multi-commit file indexing: vector with files=["m.rs"] MUST sum ALL commits touching m.rs (not drop after 1st!)
        scored_multi = score_vectors(
            [{"name": "mem", "files": ["m.rs"]}],
            train_atoms=train,
            candidate_atoms=[
                {"atom_id": "c1:m.rs", "commit": "c1", "file": "m.rs", "features": {"lines_changed": 600, "file_prior_faults": 9, "files_in_commit": 3, "is_new_file": False}},
                {"atom_id": "c2:m.rs", "commit": "c2", "file": "m.rs", "features": {"lines_changed": 600, "file_prior_faults": 9, "files_in_commit": 3, "is_new_file": False}},
            ],
            horizon=0,
        )
        self.assertEqual(sorted(scored_multi["vectors"][0]["commit_masses"].keys()), ["c1", "c2"])
        self.assertGreater(scored_multi["vectors"][0]["gap_mass"], 0.0)
        self.assertEqual(len(scored_multi["gap_atoms"]), 2)

        # 3) Dynamic gap learning via --outcomes JSONL: when bugs hit low-hist/high-gap vectors, gap share surges & tags gap_brief!
        tmp = Path(tempfile.mkdtemp(prefix="astack-outcomes-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        outcomes_file = tmp / "scorer_outcomes.jsonl"
        gap_miss_outcomes = [
            {
                "review_id": f"pr-{i}",
                "vectors": [
                    {"name": "store", "hist_share": 0.75, "gap_share": 0.10, "reviewers_completed": 4, "observed_blockers": 0},
                    {"name": "memory-budget", "hist_share": 0.05, "gap_share": 0.75, "reviewers_completed": 1, "observed_blockers": 2},
                    {"name": "docs", "hist_share": 0.20, "gap_share": 0.15, "reviewers_completed": 1, "observed_blockers": 0},
                ],
            }
            for i in range(4)
        ]
        outcomes_file.write_text("\n".join(json.dumps(r) for r in gap_miss_outcomes) + "\n", encoding="utf-8")

        pool_1m = [{**m, "cost_minutes": 1.0} for m in POOL_4]
        payload = {
            "target": "amphora-branch",
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 30.0, "elapsed_minutes": 0.0},
            "vectors": [
                {"name": "store", "risk": 0.85, "mass": 17.6, "gap_mass": 0.2},
                {"name": "memory-budget", "risk": 0.25, "mass": 1.0, "gap_mass": 5.0},
                {"name": "docs", "risk": 0.30, "mass": 2.0, "gap_mass": 0.3},
            ],
            "reviews": [],
        }
        res_gap = eval_json(payload, "--outcomes", str(outcomes_file))
        self.assertTrue(res_gap["scorer_calibration"]["miscalibrated_on_gaps"])
        self.assertGreater(res_gap["risk_allocation"]["dynamic_gap_share"], 0.75)
        by_v = {v["name"]: v for v in res_gap["vectors"]}
        self.assertGreater(len(by_v["memory-budget"]["next_models"]), len(by_v["store"]["next_models"]))
        self.assertEqual(by_v["memory-budget"]["brief_mode"], "standard_plus_gap_brief")
        self.assertEqual([m["brief_mode"] for m in by_v["memory-budget"]["next_models"]].count("gap_brief"), 1)
        self.assertTrue(any("memory-budget" in a and "[gap_brief]" in a and "[standard]" in a for a in res_gap["next_actions"]))
        self.assertIn("outcome_record", res_gap)
        md_gap = run_ledger(payload, "--outcomes", str(outcomes_file), "--markdown").stdout
        self.assertIn("SCORER MISCALIBRATED ON GAPS", md_gap)

        # 4) Confirmation-bias debiasing: equal true bug rate across k=4 vs k=1 (proportional to c(k)) must NOT falsely crown hist!
        # With prior catch_table: c(1)=0.50, c(4)=1 - 35/128 = 0.7265625.
        # If hist gives 0.80 to A and 0.20 to B, while true bugs are equal (50/50 -> observed ~ 73 vs 50), unif beats hist!
        debiased = eval_json({
            "reviewer_pool": pool_1m,
            "vectors": [
                {"name": "a", "risk": 0.7, "mass": 4.0},
                {"name": "b", "risk": 0.3, "mass": 1.0},
            ],
            "past_review_outcomes": [
                {
                    "review_id": "debias-1",
                    "vectors": [
                        {"name": "a", "hist_share": 0.80, "reviewers_completed": 4, "observed_blockers": 3},
                        {"name": "b", "hist_share": 0.20, "reviewers_completed": 1, "observed_blockers": 2},
                    ],
                }
            ],
            "reviews": [],
        })
        self.assertGreater(debiased["scorer_calibration"]["weights"]["unif"], debiased["scorer_calibration"]["weights"]["hist"])

    def test_git_baseline_score_subcommand_and_raw_finder_diagnostics_without_boolean_cutoff(self):
        tmp = Path(tempfile.mkdtemp(prefix="astack-git-baseline-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        _git(tmp, "init", "-q")
        _git(tmp, "config", "user.email", "test@example.com")
        _git(tmp, "config", "user.name", "Tester")

        (tmp / "core.rs").write_text("fn a() -> i32 { 1 }\nfn b() -> i32 { 2 }\n")
        _git(tmp, "add", ".")
        _git(tmp, "commit", "-q", "-m", "initial")
        c0 = _git(tmp, "rev-parse", "HEAD")

        # Buggy commit + real git revert
        (tmp / "core.rs").write_text("fn a() -> i32 { 999 }\nfn b() -> i32 { 2 }\n")
        _git(tmp, "add", ".")
        _git(tmp, "commit", "-q", "-m", "change a")
        c_bug = _git(tmp, "rev-parse", "HEAD")
        _git(tmp, "revert", "--no-edit", c_bug)

        # Several filler commits (including single-tab lines inside commit bodies — regression for numstat parsing!)
        for i in range(6):
            (tmp / "util.rs").write_text(f"fn u() -> i32 {{ {i} }}\n")
            _git(tmp, "add", ".")
            _git(tmp, "commit", "-q", "-m", f"update util {i}\n\ncol_a\tcol_b\n1\t2\tfake_body.rs")
        base_sha = _git(tmp, "rev-parse", "HEAD")

        # Candidate change touching core.rs and util.rs
        (tmp / "core.rs").write_text("fn a() -> i32 { 1 }\nfn b() -> i32 { 3 }\n")
        (tmp / "util.rs").write_text("fn u() -> i32 { 99 }\n")
        _git(tmp, "add", ".")
        _git(tmp, "commit", "-q", "-m", "candidate diff")

        proc = subprocess.run(
            [sys.executable, "-B", str(BIN), "score", "--repo", str(tmp), "--base", base_sha, "--head", "HEAD", "--horizon", "2", "--json"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["source"], "baseline_git")
        self.assertGreaterEqual(data["change_risk"], 0.0)
        self.assertLess(data["change_risk"], 1.0)

        # Raw finder diagnostics: NO boolean level_trusted or fix_rate_stable cutoffs!
        fc = data["finder_checks"]
        self.assertEqual(fc["reverts_checked"], 1)
        self.assertEqual(fc["reverts_recovered"], 1)
        self.assertEqual(fc["revert_recovery_rate"], 1.0)
        self.assertEqual(fc["level_status"], "unverified")
        self.assertNotIn("level_trusted", fc)
        self.assertNotIn("fix_rate_stable", fc)
        self.assertTrue(len(fc["slice_fix_rates"]) >= 1)

        # Direct check_finder_diagnostics agrees
        diag = check_finder_diagnostics(tmp, [{"introducing_commit": c0, "fix_commit": c_bug}])
        self.assertEqual(diag["level_status"], "unverified")
        self.assertNotIn("level_trusted", diag)
        self.assertNotIn("fix_rate_stable", diag)

    def test_large_changeset_branch_hazard_atom_coverage_discovery_cohorts_and_adaptive_splitting(self):
        pool_1m = [{**m, "cost_minutes": 1.0} for m in POOL_4]

        # --- Branch 1A: Branch-calibrated D=0 stopping (level-invariant, 0 overhead on clean branches) ---
        def _branch_payload(scale: float, sibling_bugs: list[str], budget_spent: bool = False) -> dict:
            return {
                "reviewer_pool": pool_1m,
                "budget": {"budget_minutes": 6.0, "elapsed_minutes": 6.0 if budget_spent else 2.0},
                "vectors": [
                    {
                        "name": "store", "risk": 0.90, "phi": 0.25,
                        "commit_masses": {f"s{i}": 0.6 * scale for i in range(10)},
                    },
                    {
                        "name": "wal-storage", "risk": 0.85, "phi": 0.25,
                        "commit_masses": {f"w{i}": 0.4 * scale for i in range(10)},
                    },
                    {
                        "name": "gates-standards", "risk": 0.20, "phi": 0.25,
                        "commit_masses": {"g0": 0.1 * scale, "g1": 0.1 * scale},
                    },
                ],
                "reviews": [
                    {"vector": "store", "provider": "anthropic", "model": "claude-opus-4-6", "verified": sibling_bugs[:5]},
                    {"vector": "store", "provider": "openai", "model": "gpt-5.4", "verified": sibling_bugs[5:]},
                    {"vector": "wal-storage", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []},
                    {"vector": "wal-storage", "provider": "openai", "model": "gpt-5.4", "verified": []},
                    {"vector": "gates-standards", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []},
                    {"vector": "gates-standards", "provider": "openai", "model": "gpt-5.4", "verified": []},
                ],
            }

        # Clean branch (D_branch = 0): zero extra spend!
        clean_res = eval_json(_branch_payload(1.0, []))
        self.assertEqual(clean_res["overall"], "complete")
        for vo in clean_res["vectors"]:
            self.assertEqual(vo["action"], "stop")
            self.assertEqual(vo["branch_expected_unfound"], 0.0)

        # Bug-heavy branch (D_branch = 10 on store): large sibling wal-storage stays open (U_hat >= 1) and recharges
        # even when budget is spent, while tiny gates-standards (U_hat < 1) closes clean! 100% level-invariant!
        bugs10 = [f"GT{i}" for i in range(1, 11)]
        hot_1x = eval_json(_branch_payload(1.0, bugs10, budget_spent=True))
        hot_10x = eval_json(_branch_payload(10.0, bugs10, budget_spent=True))
        v1 = {v["name"]: v for v in hot_1x["vectors"]}
        v10 = {v["name"]: v for v in hot_10x["vectors"]}
        self.assertGreaterEqual(v1["wal-storage"]["branch_expected_unfound"], 1.0)
        self.assertAlmostEqual(v1["wal-storage"]["branch_expected_unfound"], v10["wal-storage"]["branch_expected_unfound"], places=5)
        self.assertEqual(v1["wal-storage"]["action"], "continue")
        self.assertEqual(v1["wal-storage"]["reason"], "branch_empirical_hazard_above_one_bug")
        self.assertEqual(v1["wal-storage"]["next_models"][0]["review_mode"], "discovery")
        self.assertLess(v1["gates-standards"]["branch_expected_unfound"], 1.0)
        self.assertEqual(v1["gates-standards"]["action"], "stop")
        self.assertFalse(v1["gates-standards"]["branch_hazard_held"])
        self.assertTrue(v1["wal-storage"]["branch_hazard_held"])
        self.assertGreaterEqual(hot_1x["risk_allocation"]["recharged_slots"], 1)

        # Partition invariance (v10 GT1/GT6 regression): slicing wal-storage into 3 smaller vectors (each u_hat < 1.0,
        # sum >= 1.0) MUST STILL hold all 3 symmetric slices open while closing tiny gates-standards (0.08 < 1.0)!
        sliced_payload = {
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 10.0, "elapsed_minutes": 10.0},
            "vectors": [
                {"name": "store", "risk": 0.90, "phi": 0.25, "commit_masses": {f"s{i}": 0.6 for i in range(10)}},
                {"name": "wal-a", "risk": 0.70, "phi": 0.25, "commit_masses": {f"wa{i}": 0.4 for i in range(4)}},
                {"name": "wal-b", "risk": 0.70, "phi": 0.25, "commit_masses": {f"wb{i}": 0.4 for i in range(4)}},
                {"name": "wal-c", "risk": 0.70, "phi": 0.25, "commit_masses": {f"wc{i}": 0.4 for i in range(4)}},
                {"name": "gates-standards", "risk": 0.20, "phi": 0.25, "commit_masses": {"g0": 0.1, "g1": 0.1}},
            ],
            "reviews": [
                {"vector": "store", "provider": "anthropic", "model": "claude-opus-4-6", "verified": bugs10[:5]},
                {"vector": "store", "provider": "openai", "model": "gpt-5.4", "verified": bugs10[5:]},
                *[
                    {"vector": vn, "provider": prov, "model": mod, "verified": []}
                    for vn in ("wal-a", "wal-b", "wal-c", "gates-standards")
                    for prov, mod in (("anthropic", "claude-opus-4-6"), ("openai", "gpt-5.4"))
                ],
            ],
        }
        sliced_res = eval_json(sliced_payload)
        sv_map = {v["name"]: v for v in sliced_res["vectors"]}
        for wn in ("wal-a", "wal-b", "wal-c"):
            self.assertLess(sv_map[wn]["branch_expected_unfound"], 1.0)
            self.assertTrue(sv_map[wn]["branch_hazard_held"])
            self.assertEqual(sv_map[wn]["action"], "continue")
            self.assertEqual(sv_map[wn]["reason"], "branch_empirical_hazard_above_one_bug")
        self.assertEqual(sv_map["gates-standards"]["action"], "stop")
        self.assertFalse(sv_map["gates-standards"]["branch_hazard_held"])
        self.assertGreaterEqual(sliced_res["risk_allocation"]["branch_empirical_hazard"]["branch_clean_expected_unfound"], 1.0)

        # Wave-1 executable oracle advisory: top above-mean risky vectors AND small stateful_seam=True vectors
        # emit wave1_oracle_recommended=True in advisory_actions (without polluting next_actions), while small non-stateful
        # or already oracle_checked / seam-backed vectors stay silent!
        w1_oracle_res = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 12.0, "elapsed_minutes": 0.0},
            "seams": [{"seam": "verified-seam", "verdict": "clean", "cases_run": 100, "cases_failed": 0}],
            "vectors": [
                {"name": "core-engine", "risk": 0.90, "mass": 8.0},
                {"name": "sqlite-format", "risk": 0.45, "mass": 1.0, "stateful_seam": True},
                {"name": "small-cli", "risk": 0.30, "mass": 1.0},
                {"name": "already-checked", "risk": 0.85, "mass": 6.0, "oracle_checked": True},
                {"name": "seam-vec", "risk": 0.85, "mass": 6.0, "seams": ["verified-seam"]},
            ],
            "reviews": [],
        })
        w1_by_v = {v["name"]: v for v in w1_oracle_res["vectors"]}
        self.assertTrue(w1_by_v["core-engine"]["wave1_oracle_recommended"])
        self.assertTrue(w1_by_v["sqlite-format"]["wave1_oracle_recommended"])
        self.assertFalse(w1_by_v["small-cli"]["wave1_oracle_recommended"])
        self.assertFalse(w1_by_v["already-checked"]["wave1_oracle_recommended"])
        self.assertFalse(w1_by_v["seam-vec"]["wave1_oracle_recommended"])
        self.assertTrue(any("core-engine: run parallel Wave-1" in a for a in w1_oracle_res["advisory_actions"]))
        self.assertTrue(any("sqlite-format: run parallel Wave-1" in a for a in w1_oracle_res["advisory_actions"]))
        self.assertEqual(len(w1_oracle_res["next_actions"]), 5)  # strictly 1:1 with dispatchable vectors!

        # --- Branch 1B: audited_atoms coverage (Pick 1A + Pick 2A) ---
        # With measured catch table M(2)=0.0, M(0)=1.0, unread commits keep residual_risk > 0 and block clean stop!
        unread_payload = {
            "reviewer_pool": pool_1m,
            "catch_table": {"provenance": "measured", "miss_by_k": {"1": 0.2, "2": 0.0, "3": 0.0, "4": 0.0}},
            "budget": {"budget_minutes": 6.0, "elapsed_minutes": 2.0},
            "vectors": [
                {"name": "wal-storage", "risk": 0.80, "commit_masses": {"c1": 0.5, "c2": 0.5, "c3": 0.5, "c4": 0.5}},
            ],
            "reviews": [
                {"vector": "wal-storage", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "audited_atoms": ["c1", "c2"]},
                {"vector": "wal-storage", "provider": "openai", "model": "gpt-5.4", "verified": [], "audited_atoms": ["c1", "c2"]},
            ],
        }
        un_open = eval_json(unread_payload)
        w_un = un_open["vectors"][0]
        self.assertEqual(w_un["atom_coverage"], 0.5)
        self.assertEqual(w_un["unaudited_atoms"], ["c3", "c4"])
        self.assertGreater(w_un["residual_risk"], 0.5)  # c3, c4 stay at M(0)=1.0!
        self.assertEqual(w_un["action"], "continue")
        self.assertEqual(w_un["reason"], "unaudited_atoms_remaining")
        self.assertTrue(any("unaudited=c3,c4" in a for a in un_open["next_actions"]))

        # Pick 2A: on a D_branch=0 branch with budget_done, unread atoms NEVER mint free recharge AND never close clean!
        unread_done = eval_json({**unread_payload, "budget": {"budget_minutes": 2.0, "elapsed_minutes": 2.0}})
        self.assertEqual(unread_done["risk_allocation"]["recharged_slots"], 0)
        self.assertEqual(unread_done["vectors"][0]["action"], "flag")
        self.assertEqual(unread_done["vectors"][0]["reason"], "unaudited_atoms_budget_exhausted")
        self.assertTrue(unread_done["vectors"][0]["landing_blocked"])

        # --- Branch 2A & 2B: blind -> discovery cohort isolation (Option 2-A) + oracle amplification ---
        # Disjoint Wave-1 singletons switch Wave 2 to discovery skipping proven bugs; unanimous stays blind!
        disjoint_w1 = eval_json({
            "reviewer_pool": pool_1m,
            "vectors": [{"name": "planner", "risk": 0.80, "commit_masses": {"c1": 1.0, "c2": 1.0}}],
            "reviews": [
                {"vector": "planner", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["GT19"]},
                {"vector": "planner", "provider": "openai", "model": "gpt-5.4", "verified": ["GT20"]},
            ],
        })
        p_w1 = disjoint_w1["vectors"][0]
        self.assertEqual(p_w1["next_review_mode"], "discovery")
        self.assertEqual(p_w1["exclude_known_blockers"], ["GT19", "GT20"])
        self.assertTrue(all(m["review_mode"] == "discovery" for m in p_w1["next_models"]))
        self.assertTrue(p_w1["oracle_amplification_recommended"])
        self.assertTrue(any("amplify 2 proven blocker(s)" in a for a in disjoint_w1["advisory_actions"]))
        self.assertEqual(len(disjoint_w1["next_actions"]), 1)  # advisory_actions never pollutes next_actions!

        # Unanimous small count stays blind!
        unanimous_w1 = eval_json({
            "reviewer_pool": pool_1m,
            "vectors": [{"name": "planner", "risk": 0.80, "oracle_checked": True, "commit_masses": {"c1": 1.0, "c2": 1.0}}],
            "reviews": [
                {"vector": "planner", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["GT19"]},
                {"vector": "planner", "provider": "openai", "model": "gpt-5.4", "verified": ["GT19"]},
            ],
        })
        self.assertEqual(unanimous_w1["vectors"][0]["next_review_mode"], "blind")
        self.assertEqual(unanimous_w1["vectors"][0]["exclude_known_blockers"], [])
        self.assertFalse(unanimous_w1["vectors"][0]["oracle_amplification_recommended"])
        self.assertEqual(unanimous_w1["advisory_actions"], [])

        # 2 clean discovery runs skipping GT19/GT20 close cleanly (no overlap corruption!)
        disc_clean = eval_json({
            "reviewer_pool": pool_1m,
            "vectors": [{"name": "planner", "risk": 0.80, "oracle_checked": True, "commit_masses": {"c1": 1.0, "c2": 1.0}}],
            "reviews": [
                {"vector": "planner", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["GT19"], "review_mode": "blind"},
                {"vector": "planner", "provider": "openai", "model": "gpt-5.4", "verified": ["GT20"], "review_mode": "blind"},
                {"vector": "planner", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "review_mode": "discovery", "excluded_blockers": ["GT19", "GT20"]},
                {"vector": "planner", "provider": "anthropic", "model": "claude-sonnet-4-6", "verified": [], "review_mode": "discovery", "excluded_blockers": ["GT19", "GT20"]},
            ],
        })
        self.assertEqual(disc_clean["vectors"][0]["observed_blockers"], 2)
        self.assertEqual(disc_clean["vectors"][0]["action"], "stop")
        self.assertEqual(disc_clean["vectors"][0]["verdict"], "fix_and_rereview")
        self.assertEqual(disc_clean["vectors"][0]["reason"], "discovery_cohort_clean_fix_and_rereview")

        # 2 discovery runs finding disjoint net-new GT21/GT22 saturate the 4-model pool -> flags & recommends split!
        disc_hot = eval_json({
            "reviewer_pool": pool_1m,
            "vectors": [{"name": "planner", "risk": 0.80, "oracle_checked": True, "commit_masses": {"c1": 1.0, "c2": 1.0, "c3": 1.0}}],
            "reviews": [
                {"vector": "planner", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["GT19"], "review_mode": "blind", "audited_atoms": ["c1"]},
                {"vector": "planner", "provider": "openai", "model": "gpt-5.4", "verified": ["GT20"], "review_mode": "blind", "audited_atoms": ["c1"]},
                {"vector": "planner", "provider": "google", "model": "gemini-2.5-pro", "verified": ["GT21"], "review_mode": "discovery", "excluded_blockers": ["GT19", "GT20"], "audited_atoms": ["c2"]},
                {"vector": "planner", "provider": "anthropic", "model": "claude-sonnet-4-6", "verified": ["GT22"], "review_mode": "discovery", "excluded_blockers": ["GT19", "GT20"], "audited_atoms": ["c2"]},
            ],
        })
        dh = disc_hot["vectors"][0]
        self.assertEqual(dh["observed_blockers"], 4)
        self.assertEqual(dh["action"], "flag")
        self.assertEqual(dh["reason"], "pool_exhausted_with_open_singletons")
        self.assertTrue(dh["split_recommended"])
        self.assertEqual(dh["split_focus_atoms"], ["c3"])  # prioritizes unread atom c3!
        self.assertTrue(any("split into disjoint sub-vectors" in a for a in disc_hot["advisory_actions"]))

        # 1-atom saturated vector CANNOT split -> split_recommended=False!
        one_atom_sat = eval_json({
            "reviewer_pool": pool_1m[:2],
            "vectors": [{"name": "tiny", "risk": 0.70, "commit_masses": {"only_c": 1.0}}],
            "reviews": [
                {"vector": "tiny", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["b1"]},
                {"vector": "tiny", "provider": "openai", "model": "gpt-5.4", "verified": ["b2"]},
            ],
        })
        self.assertFalse(one_atom_sat["vectors"][0]["split_recommended"])

        # --- Branch 3A: split_into lineage (zero double-counting + Pick 3-A child review_mode + strict validation) ---
        split_res = eval_json({
            "reviewer_pool": pool_1m,
            "vectors": [
                {"name": "planner", "risk": 0.90, "commit_masses": {"c1": 1.0, "c2": 1.0, "c3": 1.0}, "split_into": ["planner/read", "planner/unread"]},
                {"name": "planner/read", "risk": 0.80, "commit_masses": {"c1": 1.0, "c2": 1.0}},
                {"name": "planner/unread", "risk": 0.60, "commit_masses": {"c3": 1.0}},
            ],
            "reviews": [
                {"vector": "planner", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["GT19"], "audited_atoms": ["c1"]},
                {"vector": "planner", "provider": "openai", "model": "gpt-5.4", "verified": ["GT20"], "audited_atoms": ["c2"]},
            ],
        })
        sp_by_v = {v["name"]: v for v in split_res["vectors"]}
        self.assertEqual(sp_by_v["planner"]["action"], "stop")
        self.assertEqual(sp_by_v["planner"]["verdict"], "split")
        self.assertTrue(sp_by_v["planner"]["landing_blocked"])  # parent's GT19/GT20 still block landing until fixed!
        # Zero double-counting: change_mass equals children alone (2.0 + 1.0 = 3.0, NOT 6.0!)
        self.assertAlmostEqual(split_res["change_mass"], 3.0, places=5)
        self.assertEqual(split_res["risk_allocation"]["branch_empirical_hazard"]["branch_observed_blockers"], 2)
        # Bug 4 (S1/K3): outcome_record rolls up split subtree so parent bugs NEVER vanish from calibration!
        oc_by_v = {v["name"]: v for v in split_res["outcome_record"]["vectors"]}
        self.assertEqual(list(oc_by_v.keys()), ["planner"])
        self.assertEqual(oc_by_v["planner"]["observed_blockers"], 2)
        self.assertGreaterEqual(oc_by_v["planner"]["reviewers_completed"], 1)
        # Pick 3-A: unread child starts blind; partially-read child starts discovery excluding parent bugs!
        self.assertEqual(sp_by_v["planner/unread"]["next_review_mode"], "blind")
        self.assertEqual(sp_by_v["planner/unread"]["exclude_known_blockers"], [])
        self.assertEqual(sp_by_v["planner/read"]["next_review_mode"], "discovery")
        self.assertEqual(sp_by_v["planner/read"]["exclude_known_blockers"], ["GT19", "GT20"])
        self.assertGreaterEqual(len(sp_by_v["planner/read"]["next_models"]), 1)

        # Bug 3 (K3): after 1st discovery review on split child, child STAYS discovery (never flips back to blind!)
        # with parent's skip list intact, and re-reporting a parent bug without excluded_blockers does NOT count as net-new!
        k3_w1 = eval_json({
            "reviewer_pool": pool_1m,
            "budget": {"budget_minutes": 4.0, "elapsed_minutes": 4.0, "max_budget_minutes": 8.0},
            "vectors": [
                {"name": "amphora", "risk": 0.90, "commit_masses": {"c1": 1.0, "c2": 1.0, "c3": 1.0}, "split_into": ["amphora/a", "amphora/b"]},
                {"name": "amphora/a", "risk": 0.70, "commit_masses": {"c1": 1.0, "c2": 1.0}},
                {"name": "amphora/b", "risk": 0.50, "commit_masses": {"c3": 1.0}},
            ],
            "reviews": [
                {"vector": "amphora", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["GT1", "GT2"], "audited_atoms": ["c1", "c2"]},
                {"vector": "amphora", "provider": "openai", "model": "gpt-5.4", "verified": ["GT3", "GT4"], "audited_atoms": ["c1", "c2"]},
                # 1st discovery run on amphora/a re-reports GT1 WITHOUT filling excluded_blockers
                {"vector": "amphora/a", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["GT1"], "review_mode": "discovery", "audited_atoms": ["c1", "c2"]},
            ],
        })
        k3_by_v = {v["name"]: v for v in k3_w1["vectors"]}
        self.assertEqual(k3_by_v["amphora/a"]["action"], "continue")
        self.assertEqual(k3_by_v["amphora/a"]["reason"], "second_discovery_model_required")
        self.assertEqual(k3_by_v["amphora/a"]["next_review_mode"], "discovery")
        self.assertEqual(k3_by_v["amphora/a"]["exclude_known_blockers"], ["GT1", "GT2", "GT3", "GT4"])
        self.assertGreaterEqual(k3_w1["risk_allocation"]["recharged_slots"], 1)
        # 2nd discovery run on amphora/a also re-reports GT2 (omitting excluded_blockers) -> closes discovery cleanly!
        k3_w2 = eval_json({
            "reviewer_pool": pool_1m,
            "vectors": [
                {"name": "amphora", "risk": 0.90, "commit_masses": {"c1": 1.0, "c2": 1.0, "c3": 1.0}, "split_into": ["amphora/a", "amphora/b"]},
                {"name": "amphora/a", "risk": 0.70, "commit_masses": {"c1": 1.0, "c2": 1.0}},
                {"name": "amphora/b", "risk": 0.50, "commit_masses": {"c3": 1.0}},
            ],
            "reviews": [
                {"vector": "amphora", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["GT1", "GT2"], "audited_atoms": ["c1", "c2"]},
                {"vector": "amphora", "provider": "openai", "model": "gpt-5.4", "verified": ["GT3", "GT4"], "audited_atoms": ["c1", "c2"]},
                {"vector": "amphora/a", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["GT1"], "review_mode": "discovery", "audited_atoms": ["c1", "c2"]},
                {"vector": "amphora/a", "provider": "openai", "model": "gpt-5.4", "verified": ["GT2"], "review_mode": "discovery", "audited_atoms": ["c1", "c2"]},
                {"vector": "amphora/b", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["GT5"], "review_mode": "blind", "audited_atoms": ["c3"]},
                {"vector": "amphora/b", "provider": "openai", "model": "gpt-5.4", "verified": ["GT5"], "review_mode": "blind", "audited_atoms": ["c3"]},
            ],
        })
        k3_w2_v = {v["name"]: v for v in k3_w2["vectors"]}
        self.assertEqual(k3_w2_v["amphora/a"]["action"], "stop")
        self.assertEqual(k3_w2_v["amphora/a"]["reason"], "discovery_cohort_clean_fix_and_rereview")
        # outcome_record rolls up ALL 4 parent bugs + 1 child bug = 5 deduplicated bugs on amphora!
        k3_oc = {v["name"]: v for v in k3_w2["outcome_record"]["vectors"]}
        self.assertEqual(k3_oc["amphora"]["observed_blockers"], 5)

        # Bug 2 (K1 vs K2): discovery reviewer re-reporting a lead-proven known_blocker WITHOUT excluded_blockers
        # matches clean discovery identically (never flips closed -> flagged/split)!
        k1_payload = {
            "reviewer_pool": pool_1m[:2],
            "vectors": [{"name": "mem", "risk": 0.70, "known_blockers": ["LEAD-1"], "commit_masses": {"c1": 1.0, "c2": 1.0}}],
            "reviews": [
                {"vector": "mem", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["LEAD-1"], "review_mode": "discovery", "excluded_blockers": ["LEAD-1"]},
                {"vector": "mem", "provider": "openai", "model": "gpt-5.4", "verified": [], "review_mode": "discovery", "excluded_blockers": ["LEAD-1"]},
            ],
        }
        k2_payload = {
            "reviewer_pool": pool_1m[:2],
            "vectors": [{"name": "mem", "risk": 0.70, "known_blockers": ["LEAD-1"], "commit_masses": {"c1": 1.0, "c2": 1.0}}],
            "reviews": [
                {"vector": "mem", "provider": "anthropic", "model": "claude-opus-4-6", "verified": ["LEAD-1"], "review_mode": "discovery"},
                {"vector": "mem", "provider": "openai", "model": "gpt-5.4", "verified": [], "review_mode": "discovery"},
            ],
        }
        k1_res, k2_res = eval_json(k1_payload), eval_json(k2_payload)
        self.assertEqual(k1_res["vectors"][0]["action"], "stop")
        self.assertEqual(k1_res["vectors"][0]["reason"], "discovery_cohort_clean_fix_and_rereview")
        self.assertEqual(k2_res["vectors"][0]["action"], "stop")
        self.assertEqual(k2_res["vectors"][0]["reason"], "discovery_cohort_clean_fix_and_rereview")
        self.assertFalse(k2_res["vectors"][0]["split_recommended"])

        # Bug 1 (C2): canonical atom_masses (<sha>:<file>) resolves bare file paths, short-SHA commit:file, and commit SHAs,
        # enables splitting a 1-commit multi-file vector, and rejects unmatched atom names with exit 2 (never silent 0%)!
        scored_atoms_res = score_vectors(
            [{"name": "wal", "atoms": ["abcdef1234:src/wal.rs", "abcdef1234:src/lock.rs", "9876543210:src/wal.rs"]}],
            train_atoms=[
                {"atom_id": "t1:src/wal.rs", "order": 0, "commit": "t1", "file": "src/wal.rs", "features": {"lines_changed": 50}, "fault_within_horizon": True},
                {"atom_id": "t2:src/lock.rs", "order": 1, "commit": "t2", "file": "src/lock.rs", "features": {"lines_changed": 10}, "fault_within_horizon": False},
            ],
            candidate_atoms=[
                {"atom_id": "abcdef1234:src/wal.rs", "commit": "abcdef1234", "file": "src/wal.rs", "features": {"lines_changed": 80}},
                {"atom_id": "abcdef1234:src/lock.rs", "commit": "abcdef1234", "file": "src/lock.rs", "features": {"lines_changed": 40}},
                {"atom_id": "9876543210:src/wal.rs", "commit": "9876543210", "file": "src/wal.rs", "features": {"lines_changed": 30}},
            ],
        )
        sv = scored_atoms_res["vectors"][0]
        self.assertEqual(set(sv["atom_masses"]), {"abcdef1234:src/wal.rs", "abcdef1234:src/lock.rs", "9876543210:src/wal.rs"})
        # Reviewer reporting bare file paths closes cleanly at 100% coverage!
        c2_ok = eval_json({
            "reviewer_pool": pool_1m,
            "vectors": [sv],
            "reviews": [
                {"vector": "wal", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "audited_atoms": ["./src/wal.rs", "abcdef12:src/lock.rs"]},
                {"vector": "wal", "provider": "openai", "model": "gpt-5.4", "verified": [], "audited_atoms": ["src/wal.rs", "src/lock.rs"]},
            ],
        })
        self.assertEqual(c2_ok["vectors"][0]["atom_coverage"], 1.0)
        self.assertEqual(c2_ok["vectors"][0]["action"], "stop")
        self.assertEqual(c2_ok["vectors"][0]["reason"], "independent_models_clean")
        # Passing file path against a bare-commit vector (no atom_masses) fails fast with exit 2 instead of silent 0%!
        c2_mismatch = run_ledger({
            "reviewer_pool": pool_1m,
            "vectors": [{"name": "wal", "risk": 0.70, "commit_masses": {"abcdef1234": 0.6, "9876543210": 0.4}}],
            "reviews": [
                {"vector": "wal", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "audited_atoms": ["src/wal.rs"]},
            ],
        })
        self.assertEqual(c2_mismatch.returncode, 2)
        self.assertIn("matches no atom", c2_mismatch.stderr)

        # Bug 6 (C4): multi-atom vector flagged gap_brief_unrun_pool_exhausted with unread atoms sets split_recommended=True!
        c4_res = eval_json({
            "reviewer_pool": pool_1m[:3],
            "vectors": [
                {"name": "store", "risk": 0.90, "mass": 12.0, "gap_mass": 0.1},
                {"name": "wal", "risk": 0.60, "gap_mass": 4.0, "commit_masses": {"c1": 0.5, "c2": 0.5, "c3": 0.5}},
            ],
            "reviews": [
                {"vector": "wal", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard", "audited_atoms": ["c1"]},
                {"vector": "wal", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard", "audited_atoms": ["c1"]},
            ],
            "failed_reviews": [
                {"vector": "wal", "provider": "openai", "model": "gpt-5.4", "status": "blocked", "reason": "content_filter", "brief_mode": "gap_brief"},
            ],
        })
        c4_wal = {v["name"]: v for v in c4_res["vectors"]}["wal"]
        self.assertEqual(c4_wal["reason"], "gap_brief_unrun_pool_exhausted")
        self.assertTrue(c4_wal["split_recommended"])
        self.assertEqual(c4_wal["split_focus_atoms"], ["c2", "c3"])

        # Bug 5 (S2 & S3) + overlap / non-shrinking split validations ALL exit 2!
        bad_overlap = run_ledger({
            "reviewer_pool": pool_1m,
            "vectors": [
                {"name": "p", "risk": 0.8, "commit_masses": {"c1": 1.0, "c2": 1.0, "c3": 1.0}, "split_into": ["p/a", "p/b"]},
                {"name": "p/a", "risk": 0.6, "commit_masses": {"c1": 1.0, "c2": 1.0}},
                {"name": "p/b", "risk": 0.6, "commit_masses": {"c2": 1.0, "c3": 1.0}},
            ],
            "reviews": [],
        })
        self.assertEqual(bad_overlap.returncode, 2)
        self.assertIn("overlapping atom", bad_overlap.stderr)

        bad_noshrink = run_ledger({
            "reviewer_pool": pool_1m,
            "vectors": [
                {"name": "p", "risk": 0.8, "commit_masses": {"c1": 1.0, "c2": 1.0}, "split_into": ["p/a", "p/b"]},
                {"name": "p/a", "risk": 0.6, "commit_masses": {"c1": 1.0, "c2": 1.0}},
                {"name": "p/b", "risk": 0.6, "commit_masses": {"c3": 1.0}},
            ],
            "reviews": [],
        })
        self.assertEqual(bad_noshrink.returncode, 2)
        self.assertIn("strictly shrink", bad_noshrink.stderr)

        # S2: children silently dropping parent atoms MUST exit 2!
        bad_drop = run_ledger({
            "reviewer_pool": pool_1m,
            "vectors": [
                {"name": "p", "risk": 0.8, "commit_masses": {f"c{i}": 0.5 for i in range(16)}, "split_into": ["p/a", "p/b"]},
                {"name": "p/a", "risk": 0.4, "commit_masses": {"c0": 0.5}},
                {"name": "p/b", "risk": 0.4, "commit_masses": {"c1": 0.5}},
            ],
            "reviews": [],
        })
        self.assertEqual(bad_drop.returncode, 2)
        self.assertIn("drop 14 parent atom", bad_drop.stderr)

        # S3: child smuggling an atom outside parent MUST exit 2!
        bad_foreign = run_ledger({
            "reviewer_pool": pool_1m,
            "vectors": [
                {"name": "p", "risk": 0.8, "commit_masses": {"c1": 1.0, "c2": 1.0, "c3": 1.0}, "split_into": ["p/a", "p/b"]},
                {"name": "p/a", "risk": 0.6, "commit_masses": {"c1": 1.0, "c2": 1.0}},
                {"name": "p/b", "risk": 0.6, "commit_masses": {"c3": 1.0, "foreign_c": 1.0}},
            ],
            "reviews": [],
        })
        self.assertEqual(bad_foreign.returncode, 2)
        self.assertIn("not in parent", bad_foreign.stderr)

    def test_checkpoint_handoff_and_settings_pool_enforcement(self):
        with tempfile.TemporaryDirectory(prefix="astack-rl-ckpt-") as td:
            tmp = Path(td)
            ckpt = str(tmp / "auth_2026_11_28_20_45.log")
            receipts_dir = tmp / "receipts"
            receipts_dir.mkdir()
            (receipts_dir / "blocked.receipt.json").write_text(json.dumps({
                "role": "reviewer",
                "vector": "auth",
                "provider": "openai",
                "model": "gpt-5.4",
                "state": "blocked",
                "exit_code": 1,
                "note": "flagged for possible cybersecurity risk",
                "checkpoint_file": ckpt,
            }))
            settings_path = tmp / "settings.json"
            settings_path.write_text(json.dumps({
                "reviewer_pool": [
                    {"provider": "anthropic", "model": "claude-opus-4-6"},
                    {"provider": "openai", "model": "gpt-5.4"},
                    {"provider": "google", "model": "gemini-2.5-pro"},
                ]
            }))

            # --settings loads user's setup reviewer_pool when omitted AND --receipts surfaces handoff_checkpoints!
            res = run_ledger({
                "vectors": [{"name": "auth", "risk": 0.70, "mass": 3.0}],
                "reviews": [{"vector": "auth", "provider": "anthropic", "model": "claude-opus-4-6", "verified": []}],
            }, "--settings", str(settings_path), "--receipts", str(receipts_dir), "--json")
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            v = out["vectors"][0]
            self.assertEqual(v["handoff_checkpoints"], [ckpt])
            self.assertEqual(v["next_models"][0]["model"], "gemini-2.5-pro")
            self.assertIn(f"checkpoint={ckpt}", out["next_actions"][0])
            self.assertTrue(any(item.get("checkpoint_file") == ckpt for item in out["could_not_test"]))

            # Trying to inject a model not chosen during setup into reviewer_pool MUST exit 2!
            bad = run_ledger({
                "reviewer_pool": [{"provider": "openrouter", "model": "unapproved-model"}],
                "vectors": [{"name": "auth", "risk": 0.70, "mass": 3.0}],
                "reviews": [],
            }, "--settings", str(settings_path), "--json")
            self.assertEqual(bad.returncode, 2)
            self.assertIn("not approved in", bad.stderr)

    def test_vorpal_impact_scoring_repo_direct_atoms_and_validation(self):
        with tempfile.TemporaryDirectory(prefix="astack-rl-vorpal-") as td:
            tmp = Path(td)
            repo = tmp / "repo"
            repo.mkdir()
            git_env = {
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@example.invalid",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@example.invalid",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "commit.gpgsign",
                "GIT_CONFIG_VALUE_0": "false",
            }

            def g(*args: str) -> str:
                import os as _os
                proc = subprocess.run(
                    ["git", "-C", str(repo), *args],
                    capture_output=True, text=True, env={**_os.environ, **git_env}, check=True,
                )
                return proc.stdout.strip()

            g("init", "-q", "-b", "main")
            (repo / "src").mkdir()
            (repo / "src" / "auth.py").write_text("def check(x):\n    return x > 0\n", encoding="utf-8")
            (repo / "src" / "util.py").write_text("def helper(x):\n    return x\n", encoding="utf-8")
            g("add", ".")
            g("commit", "-q", "-m", "initial commit")
            for idx in range(4):
                (repo / "src" / "auth.py").write_text(f"def check(x):\n    return x > {idx}\n", encoding="utf-8")
                (repo / "src" / "util.py").write_text(f"def helper(x):\n    return x + {idx}\n", encoding="utf-8")
                g("add", ".")
                g("commit", "-q", "-m", f"fix auth check {idx}" if idx % 2 else f"update util {idx}")
            base_sha = g("rev-parse", "HEAD~1")

            raw_impact = {
                "outcome": "hits",
                "total": 4,
                "changedFiles": 1,
                "missingFiles": 0,
                "seeds": 2,
                "frontier": [{"id": 99, "path": "src/deep.py"}],
                "outsideScope": 3,
                "outsideByDir": {"tests": 2, "scripts": 1},
                "truncated": False,
                "records": [
                    {"path": str((repo / "src" / "auth.py").resolve()), "depth": 1, "relation": "calls", "kind": "Function"},
                    {"path": "./src/auth.py", "depth": 1, "relation": "requests", "kind": "Route"},
                    {"path": "src/auth.py", "depth": 2, "relation": "changes_with", "kind": "File"},
                    {"path": "src/util.py", "depth": 3, "relation": "imports", "kind": "Module"},
                ],
            }

            # 1) Direct library parser + non-overriding merge
            parsed = parse_vorpal_impact(raw_impact, repo_root=repo)
            self.assertEqual(parsed["file_features"]["src/auth.py"], {
                "vorpal_impact_hits": 3,
                "vorpal_impact_direct": 2,
                "vorpal_impact_routes": 1,
                "vorpal_impact_cochange": 1,
                "vorpal_impact_min_depth": 1,
            })
            self.assertEqual(parsed["file_features"]["src/util.py"], {
                "vorpal_impact_hits": 1,
                "vorpal_impact_direct": 0,
                "vorpal_impact_routes": 0,
                "vorpal_impact_cochange": 0,
                "vorpal_impact_min_depth": 3,
            })
            self.assertEqual(parsed["summary"]["total"], 4)
            self.assertEqual(parsed["summary"]["changed_files"], 1)
            self.assertEqual(parsed["summary"]["missing_files"], 0)
            self.assertEqual(parsed["summary"]["seeds"], 2)
            self.assertEqual(parsed["summary"]["frontier"], 1)
            self.assertEqual(parsed["summary"]["outside_scope"], 3)
            self.assertEqual(parsed["summary"]["outside_by_dir"], {"scripts": 1, "tests": 2})

            merged = merge_vorpal_impact_features(
                {"src/auth.py": {"vorpal_impact_hits": 99, "custom_flag": True}},
                parsed,
            )
            self.assertEqual(merged["src/auth.py"]["vorpal_impact_hits"], 99)
            self.assertTrue(merged["src/auth.py"]["custom_flag"])
            self.assertEqual(merged["src/auth.py"]["vorpal_impact_direct"], 2)
            self.assertEqual(merged["src/util.py"]["vorpal_impact_min_depth"], 3)

            impact_file = tmp / "impact.json"
            impact_file.write_text(json.dumps(raw_impact), encoding="utf-8")

            # 2) --repo mode: zero regression when omitted, features + summary block when provided
            no_imp = subprocess.run(
                [sys.executable, "-B", str(BIN), "score", "--repo", str(repo), "--base", base_sha, "--head", "HEAD", "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(no_imp.returncode, 0, no_imp.stderr)
            no_imp_data = json.loads(no_imp.stdout)
            self.assertNotIn("vorpal_impact", no_imp_data)

            with_imp = subprocess.run(
                [
                    sys.executable, "-B", str(BIN), "score",
                    "--repo", str(repo), "--base", base_sha, "--head", "HEAD",
                    "--vorpal-impact", str(impact_file), "--json",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(with_imp.returncode, 0, with_imp.stderr)
            with_imp_data = json.loads(with_imp.stdout)
            self.assertIn("vorpal_impact", with_imp_data)
            self.assertEqual(with_imp_data["vorpal_impact"]["outside_scope"], 3)
            self.assertEqual(with_imp_data["vorpal_impact"]["outside_by_dir"], {"scripts": 1, "tests": 2})
            self.assertEqual(with_imp_data["vorpal_impact"]["impacted_files"], ["src/auth.py", "src/util.py"])
            contribs = with_imp_data["gap_atoms"][0]["feature_contributions"]
            for fk in ("vorpal_impact_hits", "vorpal_impact_direct", "vorpal_impact_routes", "vorpal_impact_cochange", "vorpal_impact_min_depth"):
                self.assertIn(fk, contribs)

            # 3) Direct candidate_atoms JSON mode: merges Vorpal features without overriding caller features
            train = []
            for i in range(40):
                hot = (i % 2 == 0)
                train.append({
                    "atom_id": f"t{i}:src/auth.py" if hot else f"t{i}:src/util.py",
                    "order": i,
                    "commit": f"t{i}",
                    "file": "src/auth.py" if hot else "src/util.py",
                    "features": {"vorpal_impact_hits": 3 if hot else 0, "vorpal_impact_direct": 2 if hot else 0},
                    "fault_within_horizon": hot,
                })
            direct_payload = {
                "train_atoms": train,
                "candidate_atoms": [
                    {"atom_id": "c1:src/auth.py", "commit": "c1", "file": "src/auth.py", "features": {"lines_changed": 10}},
                    {"atom_id": "c1:src/util.py", "commit": "c1", "file": "src/util.py", "features": {"vorpal_impact_hits": 0, "vorpal_impact_direct": 0}},
                ],
                "vectors": [
                    {"name": "auth", "atoms": ["c1:src/auth.py"]},
                    {"name": "util", "atoms": ["c1:src/util.py"]},
                ],
            }
            direct_in = tmp / "direct.json"
            direct_in.write_text(json.dumps(direct_payload), encoding="utf-8")
            direct_res = subprocess.run(
                [sys.executable, "-B", str(BIN), "score", str(direct_in), "--vorpal-impact", str(impact_file), "--json"],
                capture_output=True, text=True,
            )
            self.assertEqual(direct_res.returncode, 0, direct_res.stderr)
            direct_data = json.loads(direct_res.stdout)
            self.assertEqual(direct_data["vorpal_impact"]["total"], 4)
            by_vec = {v["name"]: v for v in direct_data["vectors"]}
            # auth received vorpal_impact_hits=3, vorpal_impact_direct=2; util kept caller's vorpal_impact_hits=0 override!
            self.assertGreater(by_vec["auth"]["risk"], by_vec["util"]["risk"])

            # 4) Invalid JSON / bad impact schema fails closed with exit 2
            bad_json = tmp / "bad.json"
            bad_json.write_text("{broken", encoding="utf-8")
            missing_recs = tmp / "no-records.json"
            missing_recs.write_text(json.dumps({"total": 0}), encoding="utf-8")
            for bad_path in (bad_json, missing_recs, tmp / "nonexistent.json"):
                res_bad = subprocess.run(
                    [sys.executable, "-B", str(BIN), "score", str(direct_in), "--vorpal-impact", str(bad_path), "--json"],
                    capture_output=True, text=True,
                )
                self.assertEqual(res_bad.returncode, 2, f"expected exit 2 for {bad_path}")

    def test_parse_vorpal_impact_mcp_base_prefix_and_outside_scope_by_dir(self):
        mcp_payload = {
            "outcome": "hits",
            "base": "/repo/src/auth/",
            "total": 2,
            "outsideScope": 4,
            "outsideScopeByDir": {"billing": 4},
            "outsideByDir": {"legacy_ignored": 99},
            "records": [
                {"path": "login.py", "depth": 1, "relation": "calls", "kind": "Function"},
                {"path": "./login.py", "depth": 2, "relation": "changes_with", "kind": "File"},
                {"path": "/repo/src/shared.py", "depth": 1, "relation": "imports", "kind": "Module"},
            ],
        }
        parsed = parse_vorpal_impact(mcp_payload, repo_root=Path("/repo"))
        self.assertEqual(parsed["file_features"]["src/auth/login.py"], {
            "vorpal_impact_hits": 2,
            "vorpal_impact_direct": 1,
            "vorpal_impact_routes": 0,
            "vorpal_impact_cochange": 1,
            "vorpal_impact_min_depth": 1,
        })
        self.assertEqual(parsed["file_features"]["src/shared.py"], {
            "vorpal_impact_hits": 1,
            "vorpal_impact_direct": 1,
            "vorpal_impact_routes": 0,
            "vorpal_impact_cochange": 0,
            "vorpal_impact_min_depth": 1,
        })
        self.assertEqual(parsed["summary"]["outside_by_dir"], {"billing": 4})

        # Fallback to legacy outsideByDir when outsideScopeByDir is absent
        legacy = parse_vorpal_impact(
            {"base": "src/auth/", "outsideByDir": {"ops": 2}, "records": [{"path": "login.py", "depth": 1}]},
            repo_root=Path("/repo"),
        )
        self.assertIn("src/auth/login.py", legacy["file_features"])
        self.assertEqual(legacy["summary"]["outside_by_dir"], {"ops": 2})


if __name__ == "__main__":
    unittest.main()
