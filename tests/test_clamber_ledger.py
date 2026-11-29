"""Unit tests for `astack-clamber-ledger` (`lib/astack_clamber/`)."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin" / "astack-clamber-ledger"
sys.path.insert(0, str(ROOT / "lib"))

from astack_clamber import (  # noqa: E402
    brown_forsythe_sigma_test,
    check_amdahl,
    holm_bonferroni,
    mann_whitney_u,
    min_samples_for_1sigma_mde,
)


POOL_4 = [
    {"provider": "anthropic", "model": "claude-opus-4-6", "cost_minutes": 10.0},
    {"provider": "openai", "model": "gpt-5.4", "cost_minutes": 10.0},
    {"provider": "google", "model": "gemini-2.5-pro", "cost_minutes": 10.0},
    {"provider": "anthropic", "model": "claude-sonnet-4-6", "cost_minutes": 10.0},
]

RES_POOL = [
    {"provider": "anthropic", "model": "claude-sonnet-4-6"},
    {"provider": "google", "model": "gemini-2.5-pro"},
]


def run_clamber(payload: dict, *extra_args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", str(BIN), "-", *extra_args],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
    )


def eval_clamber(payload: dict, *extra_args: str) -> dict:
    proc = run_clamber(payload, "--json", *extra_args)
    if proc.returncode != 0:
        raise AssertionError(f"astack-clamber-ledger exited {proc.returncode}: {proc.stderr}")
    return json.loads(proc.stdout)


class ClamberLedgerTest(unittest.TestCase):
    def test_stats_primitives_mann_whitney_brown_forsythe_holm_and_amdahl(self):
        base = [100.0 + (i % 5) - 2.0 for i in range(20)]
        faster = [82.0 + (i % 5) - 2.0 for i in range(20)]
        mw = mann_whitney_u(base, faster, "lower_is_better")
        self.assertLess(mw["p_one_sided"], 1e-4)

        # Pure variance cut (same median 100.0, sigma cut ~5x) clears Brown-Forsythe!
        noisy = [100.0 + ((-1) ** i) * (10.0 + (i % 4)) for i in range(24)]
        tight = [100.0 + ((-1) ** i) * (1.5 + 0.2 * (i % 4)) for i in range(24)]
        bf = brown_forsythe_sigma_test(noisy, tight)
        self.assertLess(bf["p_one_sided"], 1e-4)
        self.assertLess(bf["sigma_ratio"], 0.3)

        # Holm-Bonferroni rejects a single lucky p=0.03 among 10 arms (0.03 * 10 = 0.30 > 0.05)
        raw_ps = [0.03] + [0.40 + 0.05 * i for i in range(9)]
        adj_ps = holm_bonferroni(raw_ps)
        self.assertAlmostEqual(adj_ps[0], 0.30, places=5)
        self.assertTrue(all(p > 0.05 for p in adj_ps))

        # Amdahl bound: f=0.40 -> max speedup 1.6667x; 3.0x CI lower bound flags violation!
        bad_am = check_amdahl(3.0, [2.8, 3.2], 0.40)
        self.assertFalse(bad_am["amdahl_ok"])
        self.assertTrue(bad_am["amdahl_violation"])
        good_am = check_amdahl(1.4, [1.3, 1.5], 0.40)
        self.assertTrue(good_am["amdahl_ok"])
        self.assertGreaterEqual(min_samples_for_1sigma_mde(0.05, 0.80), 16)

    def test_concentration_scaled_allocation_wave0_research_and_orthogonal_levers(self):
        base_s = [50.0 + 0.3 * (i % 6) for i in range(20)]

        # Wave 0 (unprofiled / no baseline samples): dispatches researcher_pool, holds workers!
        w0 = eval_clamber({
            "target": "amphora-query",
            "worker_pool": POOL_4,
            "researcher_pool": RES_POOL,
            "vectors": [{"name": "parse-cpu", "wall_share": 0.5, "profiled": False}],
        })
        self.assertEqual(w0["allocation"]["planned_workers"], 0)
        self.assertEqual(len(w0["allocation"]["researcher_assignments"]), 2)
        self.assertIn("Wave-0 profiling", w0["next_actions"][0])

        # Concentrated profile (0.85 / 0.08 / 0.07): puts ALL 4 worker_pool models on #1 with orthogonal levers!
        conc = eval_clamber({
            "target": "amphora-query",
            "worker_pool": POOL_4,
            "baseline": {"samples": base_s},
            "vectors": [
                {"name": "parse-cpu", "wall_share": 0.85, "ceiling_headroom": 1.0},
                {"name": "wal-lock", "wall_share": 0.08, "ceiling_headroom": 1.0},
                {"name": "misc", "wall_share": 0.07, "ceiling_headroom": 1.0},
            ],
        })
        c_by_v = {v["name"]: v for v in conc["vectors"]}
        self.assertEqual(len(c_by_v["parse-cpu"]["next_models"]), 4)
        self.assertEqual(len(c_by_v["misc"]["next_models"]), 0)
        levers = [m["lever"] for m in c_by_v["parse-cpu"]["next_models"]]
        self.assertEqual(len(set(levers)), 4)

        # Balanced profile (0.45 / 0.32 / 0.16): fans out proportionally across all 3 vectors (scale-invariant!)
        bal = eval_clamber({
            "target": "amphora-query",
            "worker_pool": POOL_4,
            "baseline": {"samples": base_s},
            "vectors": [
                {"name": "parse-cpu", "wall_share": 0.45},
                {"name": "wal-lock", "wall_share": 0.32},
                {"name": "alloc-p99", "wall_share": 0.16},
            ],
        })
        bal_scaled = eval_clamber({
            "target": "amphora-query",
            "worker_pool": POOL_4,
            "baseline": {"samples": base_s},
            "vectors": [
                {"name": "parse-cpu", "wall_share": 0.225},
                {"name": "wal-lock", "wall_share": 0.16},
                {"name": "alloc-p99", "wall_share": 0.08},
            ],
        })
        b_counts = {v["name"]: len(v["next_models"]) for v in bal["vectors"]}
        bs_counts = {v["name"]: len(v["next_models"]) for v in bal_scaled["vectors"]}
        self.assertEqual(b_counts, bs_counts)
        self.assertGreaterEqual(b_counts["parse-cpu"], 3)
        self.assertGreaterEqual(b_counts["wal-lock"], 2)
        self.assertGreaterEqual(b_counts["alloc-p99"], 1)

    def test_holm_bonferroni_amdahl_guardrails_graft_detection_and_sigma_wins(self):
        # Baseline: median ~100ms, noisy sigma ~6ms, rss ~200MB
        base = [100.0 + ((-1) ** i) * (5.0 + (i % 3)) for i in range(20)]
        base_rss = [200.0 + (i % 3) for i in range(20)]

        # 1) Real winner (1.35x speedup on f=0.45 -> within Amdahl max 1.818x, rss 230 <= 300 guardrail)
        # 2) Amdahl-violating arm (3.0x speedup on f=0.45 -> flagged amdahl_violation_suspect_harness!)
        # 3) Guardrail-blowing arm (1.5x speedup, rss 420 > 300 max -> rejected guardrail_exceeded!)
        # 4) Variance- & memory-winning loser (1.15x speedup, 4x tighter sigma + rss 140MB -> graft_candidates!)
        # 5) Failed parity arm -> rejected_failed_tests_or_parity!
        win_s = [74.0 + ((-1) ** i) * (4.0 + (i % 3)) for i in range(20)]
        amdahl_s = [33.0 + 0.1 * (i % 3) for i in range(20)]
        guard_s = [66.0 + 0.5 * (i % 3) for i in range(20)]
        graft_s = [87.0 + ((-1) ** i) * (0.4 + 0.1 * (i % 3)) for i in range(20)]
        res = eval_clamber({
            "target": "amphora-query",
            "metric": {"name": "query_p50_ms", "unit": "ms", "direction": "lower_is_better", "target_value": 50.0},
            "guardrails": {"rss_mb": {"direction": "lower_is_better", "max_value": 300.0}},
            "worker_pool": POOL_4,
            "baseline": {"samples": base, "secondary": {"rss_mb": base_rss}},
            "vectors": [{"name": "parse-cpu", "wall_share": 0.45}],
            "candidates": [
                {"id": "c-win", "vector": "parse-cpu", "provider": "anthropic", "model": "claude-opus-4-6", "lever": "algorithm_or_layout", "samples": win_s, "secondary": {"rss_mb": [230.0] * 20}},
                {"id": "c-amdahl", "vector": "parse-cpu", "provider": "openai", "model": "gpt-5.4", "lever": "eliminate_work", "samples": amdahl_s, "secondary": {"rss_mb": [200.0] * 20}},
                {"id": "c-guard", "vector": "parse-cpu", "provider": "google", "model": "gemini-2.5-pro", "lever": "parallelize", "samples": guard_s, "secondary": {"rss_mb": [420.0] * 20}},
                {"id": "c-graft", "vector": "parse-cpu", "provider": "anthropic", "model": "claude-sonnet-4-6", "lever": "cut_variance_jitter", "samples": graft_s, "secondary": {"rss_mb": [140.0] * 20}},
                {"id": "c-broken", "vector": "parse-cpu", "provider": "anthropic", "model": "claude-opus-4-6", "parity_verified": False, "samples": amdahl_s},
            ],
        })
        by_c = {c["id"]: c for c in res["candidates"]}
        self.assertEqual(by_c["c-win"]["verdict"], "keep")
        self.assertEqual(by_c["c-amdahl"]["verdict"], "flag")
        self.assertEqual(by_c["c-amdahl"]["reason"], "amdahl_violation_suspect_harness")
        self.assertEqual(by_c["c-guard"]["verdict"], "revert")
        self.assertEqual(by_c["c-guard"]["reason"], "guardrail_exceeded")
        self.assertEqual(by_c["c-broken"]["verdict"], "revert")
        self.assertEqual(by_c["c-broken"]["reason"], "rejected_failed_tests_or_parity")
        self.assertEqual(res["vectors"][0]["winner"], "c-win")
        self.assertTrue(res["reprofile_required"])
        graft_by_id = {g["candidate_id"]: g for g in res["vectors"][0]["graft_candidates"]}
        self.assertIn("c-graft", graft_by_id)
        graft_entry = graft_by_id["c-graft"]
        self.assertTrue(any("sigma" in w for w in graft_entry["secondary_wins"]))
        self.assertTrue(any("rss_mb" in w for w in graft_entry["secondary_wins"]))

        # Pure variance-reduction win (identical median, 5x tighter sigma) clears via Brown-Forsythe!
        tight_only = [100.0 + ((-1) ** i) * (0.8 + 0.1 * (i % 3)) for i in range(20)]
        sig_res = eval_clamber({
            "target": "amphora-jitter",
            "worker_pool": POOL_4,
            "baseline": {"samples": base},
            "vectors": [{"name": "wal-jitter", "sigma_share": 0.70}],
            "candidates": [
                {"id": "c-sigma", "vector": "wal-jitter", "provider": "anthropic", "model": "claude-opus-4-6", "samples": tight_only},
            ],
        })
        self.assertEqual(sig_res["candidates"][0]["verdict"], "keep")
        self.assertEqual(sig_res["candidates"][0]["reason"], "sigma_reduction_win")

    def test_receipt_failover_plateau_detection_markdown_and_unapproved_model_rejection(self):
        base = [100.0 + (i % 4) for i in range(20)]
        # Blocked GPT worker receipt promotes openai/gpt-5.4 globally -> excluded from ALL vectors!
        failover = eval_clamber({
            "target": "amphora-query",
            "worker_pool": POOL_4[:3],
            "baseline": {"samples": base},
            "vectors": [
                {"name": "parse-cpu", "wall_share": 0.50},
                {"name": "wal-lock", "wall_share": 0.50},
            ],
            "dispatch_receipts": [
                {
                    "run_id": "w-1", "state": "blocked", "role": "worker", "vector": "parse-cpu",
                    "provider": "openai", "model": "gpt-5.4", "exit_code": 1,
                    "note": "This content was flagged for possible cybersecurity risk.",
                },
            ],
        })
        for vo in failover["vectors"]:
            self.assertNotIn("gpt-5.4", {m["model"] for m in vo["next_models"]})
        self.assertTrue(any(c.get("model") == "openai/gpt-5.4" for c in failover["could_not_test"]))

        # Consecutive 0-win waves -> plateau_detected=True + researcher_pool redesign assignments!
        plateau = eval_clamber({
            "target": "amphora-query",
            "worker_pool": POOL_4,
            "researcher_pool": RES_POOL,
            "consecutive_zero_win_waves": 1,
            "baseline": {"samples": base},
            "vectors": [{"name": "parse-cpu", "wall_share": 0.60}],
            "candidates": [
                {"id": "c-noop", "vector": "parse-cpu", "provider": "anthropic", "model": "claude-opus-4-6", "samples": base},
            ],
        })
        self.assertEqual(plateau["overall"], "plateau")
        self.assertTrue(plateau["plateau_detected"])
        self.assertEqual(len(plateau["allocation"]["researcher_assignments"]), 2)
        self.assertIn("swarm-hypothesis", plateau["next_actions"][0])

        # Markdown scoreboard renders cleanly
        md = run_clamber({
            "target": "amphora-query",
            "worker_pool": POOL_4,
            "baseline": {"samples": base},
            "vectors": [{"name": "parse-cpu", "wall_share": 0.60}],
        }, "--markdown")
        self.assertEqual(md.returncode, 0, md.stderr)
        self.assertIn("# Clamber Scoreboard", md.stdout)

        # Unapproved model outside worker_pool exits 2!
        bad = run_clamber({
            "worker_pool": POOL_4[:1],
            "baseline": {"samples": base},
            "vectors": [{"name": "parse-cpu", "wall_share": 0.60}],
            "candidates": [
                {"id": "c-unapproved", "vector": "parse-cpu", "provider": "openai", "model": "gpt-5.4", "samples": base},
            ],
        })
        self.assertEqual(bad.returncode, 2)
        self.assertIn("not in worker_pool", bad.stderr)

    def test_checkpoint_handoff_and_settings_pool_enforcement(self):
        base = [100.0 + (i % 5) * 0.5 for i in range(18)]
        with tempfile.TemporaryDirectory(prefix="astack-cl-ckpt-") as td:
            tmp = Path(td)
            ckpt = str(tmp / "parse-cpu_2026_11_28_20_45.log")
            rdir = tmp / "receipts"
            rdir.mkdir()
            (rdir / "blocked-worker.receipt.json").write_text(json.dumps({
                "role": "worker",
                "vector": "parse-cpu",
                "provider": "openai",
                "model": "gpt-5.4",
                "state": "blocked",
                "exit_code": 1,
                "note": "flagged for possible cybersecurity risk",
                "checkpoint_file": ckpt,
            }))
            settings = tmp / "settings.json"
            settings.write_text(json.dumps({
                "reviewer_pool": [{"provider": "anthropic", "model": "claude-sonnet-4-6"}],
                "worker_pool": [
                    {"provider": "openai", "model": "gpt-5.4"},
                    {"provider": "anthropic", "model": "claude-opus-4-6"},
                ],
                "researcher_pool": [{"provider": "google", "model": "gemini-2.5-pro"}],
            }))

            # --settings auto-loads worker_pool + researcher_pool AND --receipts surfaces handoff_checkpoints!
            res = run_clamber({
                "baseline": {"samples": base},
                "vectors": [{"name": "parse-cpu", "wall_share": 0.80}],
            }, "--settings", str(settings), "--receipts", str(rdir), "--json")
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            v = out["vectors"][0]
            self.assertEqual(v["handoff_checkpoints"], [ckpt])
            self.assertEqual([m["model"] for m in v["next_models"]], ["claude-opus-4-6"])
            self.assertIn(f"checkpoint={ckpt}", out["next_actions"][0])
            self.assertTrue(any(item.get("checkpoint_file") == ckpt for item in out["could_not_test"]))

            # Smuggling a reviewer_pool model into worker_pool MUST exit 2 under --settings!
            bad_w = run_clamber({
                "worker_pool": [{"provider": "anthropic", "model": "claude-sonnet-4-6"}],
                "baseline": {"samples": base},
                "vectors": [{"name": "parse-cpu", "wall_share": 0.80}],
            }, "--settings", str(settings), "--json")
            self.assertEqual(bad_w.returncode, 2)
            self.assertIn("not approved in", bad_w.stderr)

            # Smuggling an unapproved researcher into researcher_pool MUST exit 2 under --settings!
            bad_r = run_clamber({
                "worker_pool": [{"provider": "anthropic", "model": "claude-opus-4-6"}],
                "researcher_pool": [{"provider": "openai", "model": "gpt-5.4"}],
                "baseline": {"samples": base},
                "vectors": [{"name": "parse-cpu", "wall_share": 0.80}],
            }, "--settings", str(settings), "--json")
            self.assertEqual(bad_r.returncode, 2)
            self.assertIn("not approved in", bad_r.stderr)

    def test_zero_median_guardrails_speedup_and_invalid_numeric_config_validation(self):
        from astack_clamber.engine import evaluate_clamber_ledger
        from astack_ledger.engine import ValidationError

        # 1) lower_is_better guardrail: baseline median 0 -> candidate median 5 MUST flag infinite regression;
        #    baseline median 0 -> candidate median 0 stays clean.
        base_ok = [100.0 + (i % 4) for i in range(20)]
        faster = [70.0 + (i % 4) for i in range(20)]
        res_low = eval_clamber({
            "worker_pool": POOL_4,
            "guardrails": {"errors": {"direction": "lower_is_better", "max_regression_ratio": 1.1}},
            "baseline": {"samples": base_ok, "secondary": {"errors": [0.0] * 20}},
            "vectors": [{"name": "core", "wall_share": 0.80}],
            "candidates": [
                {"id": "c-reg", "vector": "core", "provider": "anthropic", "model": "claude-opus-4-6", "samples": faster, "secondary": {"errors": [5.0] * 20}},
                {"id": "c-zero", "vector": "core", "provider": "openai", "model": "gpt-5.4", "samples": faster, "secondary": {"errors": [0.0] * 20}},
            ],
        })
        by_low = {c["id"]: c for c in res_low["candidates"]}
        self.assertFalse(by_low["c-reg"]["guardrails_ok"])
        self.assertEqual(by_low["c-reg"]["verdict"], "revert")
        self.assertEqual(by_low["c-reg"]["reason"], "guardrail_exceeded")
        self.assertTrue(by_low["c-zero"]["guardrails_ok"])

        # 2) higher_is_better guardrail: baseline median 10 -> candidate median 0 MUST flag regression;
        #    baseline median 0 -> candidate median 0 stays clean.
        res_hi = eval_clamber({
            "worker_pool": POOL_4,
            "guardrails": {
                "cache_hit": {"direction": "higher_is_better", "max_regression_ratio": 1.1},
                "zero_hi": {"direction": "higher_is_better", "max_regression_ratio": 1.1},
            },
            "baseline": {"samples": base_ok, "secondary": {"cache_hit": [10.0] * 20, "zero_hi": [0.0] * 20}},
            "vectors": [{"name": "core", "wall_share": 0.80}],
            "candidates": [
                {
                    "id": "c-drop", "vector": "core", "provider": "anthropic", "model": "claude-opus-4-6",
                    "samples": faster, "secondary": {"cache_hit": [0.0] * 20, "zero_hi": [0.0] * 20},
                },
                {
                    "id": "c-ok", "vector": "core", "provider": "openai", "model": "gpt-5.4",
                    "samples": faster, "secondary": {"cache_hit": [10.0] * 20, "zero_hi": [0.0] * 20},
                },
            ],
        })
        by_hi = {c["id"]: c for c in res_hi["candidates"]}
        self.assertFalse(by_hi["c-drop"]["guardrails_ok"])
        self.assertEqual(by_hi["c-drop"]["reason"], "guardrail_exceeded")
        self.assertTrue(by_hi["c-ok"]["guardrails_ok"])

        # 3) Zero-median speedup -> None in BOTH directions (never inverted 0.0!)
        res_sp_low = eval_clamber({
            "worker_pool": POOL_4,
            "metric": {"direction": "lower_is_better"},
            "baseline": {"samples": [10.0] * 20},
            "vectors": [{"name": "core", "wall_share": 0.80}],
            "candidates": [
                {"id": "c-zero-med", "vector": "core", "provider": "anthropic", "model": "claude-opus-4-6", "samples": [0.0] * 20},
            ],
        })
        self.assertIsNone(res_sp_low["candidates"][0]["speedup"])

        res_sp_hi = eval_clamber({
            "worker_pool": POOL_4,
            "metric": {"direction": "higher_is_better"},
            "baseline": {"samples": [0.0] * 20},
            "vectors": [{"name": "core", "wall_share": 0.80}],
            "candidates": [
                {"id": "c-pos-med", "vector": "core", "provider": "anthropic", "model": "claude-opus-4-6", "samples": [10.0] * 20},
            ],
        })
        self.assertIsNone(res_sp_hi["candidates"][0]["speedup"])

        # 4) Invalid numeric config raises ValidationError and exits non-zero cleanly (exit 2, no traceback)
        invalid_payloads = [
            {"worker_pool": POOL_4, "metric": {"alpha": "not-a-float"}, "vectors": [{"name": "v", "wall_share": 0.5}]},
            {"worker_pool": POOL_4, "metric": {"alpha": True}, "vectors": [{"name": "v", "wall_share": 0.5}]},
            {"worker_pool": POOL_4, "attempt_floor": "three", "vectors": [{"name": "v", "wall_share": 0.5}]},
            {"worker_pool": POOL_4, "attempt_floor": True, "vectors": [{"name": "v", "wall_share": 0.5}]},
            {"worker_pool": POOL_4, "completed_attempts": -2, "vectors": [{"name": "v", "wall_share": 0.5}]},
            {"worker_pool": POOL_4, "consecutive_zero_win_waves": 1.5, "vectors": [{"name": "v", "wall_share": 0.5}]},
        ]
        for bad_payload in invalid_payloads:
            with self.assertRaises(ValidationError):
                evaluate_clamber_ledger(bad_payload)
            proc = run_clamber(bad_payload)
            self.assertEqual(proc.returncode, 2, f"expected exit 2 for {bad_payload!r}, got {proc.returncode}")
            self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
