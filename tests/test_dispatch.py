"""Behaviour tests for cross-harness dispatch (bin/astack-dispatch) and multi-harness eval runner (scripts/eval.py)."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:
    tomllib = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
SCRIPTS = ROOT / "scripts"


def _load_eval_module():
    spec = importlib.util.spec_from_file_location("astack_eval_runner", SCRIPTS / "eval.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _make_stub(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


class DispatchTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="astack-dispatch-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.stub_bin = self.dir / "bin"
        self.stub_bin.mkdir()
        self.work = self.dir / "work"
        self.work.mkdir()

    def run_dispatch(
        self,
        *args,
        path_dir: Path | None = None,
        stdin: str | None = None,
        extra_env: dict[str, str] | None = None,
        caller_cwd: Path | None = None,
    ):
        env = {
            **os.environ,
            "PATH": f"{path_dir or self.stub_bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "ASTACK_DISPATCH_STRICT_PATH": "1",
            "ASTACK_DISPATCH_STATE_DIR": str(self.dir / "dispatch-state"),
            "ASTACK_HOME": str(self.dir / "sandbox-astack"),
            "XDG_CONFIG_HOME": str(self.dir / "xdg-config"),
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-B", str(BIN / "astack-dispatch"), *args],
            capture_output=True,
            text=True,
            input=stdin,
            cwd=caller_cwd or self.work,
            env=env,
        )

    def test_harnesses_detects_all_seven_supported_clis(self):
        for cli in ("claude", "codex", "agy", "cursor-agent", "devin", "pi", "gemini"):
            _make_stub(self.stub_bin, cli, "exit 0\n")
        res = self.run_dispatch("harnesses", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        for name in ("claude", "codex", "agy", "cursor", "devin", "pi", "gemini"):
            self.assertTrue(data[name]["installed"], f"{name} should be detected")
            self.assertTrue(data[name]["path"].startswith(str(self.stub_bin)))

    def test_check_pool_resolves_native_cli_custom_and_unreachable_across_hosts(self):
        for cli in ("codex", "pi", "my-custom-cli"):
            _make_stub(self.stub_bin, cli, "exit 0\n")
        pool = [
            {"provider": "anthropic", "model": "sonnet", "effort": "medium"},
            {"provider": "openai", "model": "gpt-5.4", "effort": "high", "harness": "codex"},
            {"provider": "google", "model": "gemini-2.5-pro", "effort": "medium", "harness": "pi"},
            {"provider": "devin", "model": "default", "harness": "devin"},
            {
                "provider": "openrouter",
                "model": "qwen3-coder",
                "harness": "custom",
                "command": ["my-custom-cli", "--model", "{model}", "--provider", "{provider}"],
            },
        ]
        # Under Claude host: sonnet is native, codex/pi/custom are cli, devin is unreachable -> exit 1
        res = self.run_dispatch("check-pool", "--host", "claude", "--pool-json", json.dumps(pool), "--json")
        self.assertEqual(res.returncode, 1, res.stderr)
        data = json.loads(res.stdout)
        by_model = {e["model"]: e for e in data["entries"]}
        self.assertEqual(by_model["sonnet"]["route"], "native")
        self.assertEqual(by_model["gpt-5.4"]["route"], "cli")
        self.assertEqual(by_model["gpt-5.4"]["resolved_harness"], "codex")
        self.assertEqual(by_model["gemini-2.5-pro"]["route"], "cli")
        self.assertEqual(by_model["gemini-2.5-pro"]["resolved_harness"], "pi")
        self.assertEqual(by_model["qwen3-coder"]["route"], "cli")
        self.assertEqual(by_model["qwen3-coder"]["resolved_harness"], "custom")
        self.assertFalse(by_model["default"]["reachable"])
        self.assertEqual(len(data["could_not_test"]), 1)
        self.assertIn("devin/default", data["could_not_test"][0])

        # Under Codex host with devin installed -> all reachable (exit 0)
        _make_stub(self.stub_bin, "devin", "exit 0\n")
        res_ok = self.run_dispatch("check-pool", "--host", "codex", "--pool-json", json.dumps(pool), "--json")
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        data_ok = json.loads(res_ok.stdout)
        self.assertTrue(data_ok["all_reachable"])
        by_model_ok = {e["model"]: e for e in data_ok["entries"]}
        self.assertEqual(by_model_ok["gpt-5.4"]["route"], "native")
        # sonnet falls back to installed multi-provider pi CLI when claude isn't installed!
        self.assertEqual(by_model_ok["sonnet"]["resolved_harness"], "pi")

    def test_check_pool_rejects_retired_roles_reviewer(self):
        settings = self.dir / "legacy.json"
        settings.write_text(json.dumps({"roles": {"reviewer": {"provider": "anthropic", "model": "sonnet"}}}))
        res = self.run_dispatch("check-pool", "--settings", str(settings))
        self.assertEqual(res.returncode, 2)
        self.assertIn("retired roles.reviewer", res.stderr)

    def test_dry_run_command_shapes_for_all_eight_harness_adapters(self):
        for cli in ("claude", "codex", "agy", "agent", "devin", "pi", "gemini", "opencode"):
            _make_stub(self.stub_bin, cli, "exit 0\n")
        sys_prompt = self.dir / "reviewer.md"
        sys_prompt.write_text("You are an adversarial reviewer.\n")

        cases = [
            ("claude", "anthropic", "claude-opus-4-6", "high", ["--plugin-dir", "--model", "claude-opus-4-6", "--effort", "high", "--append-system-prompt-file"]),
            ("codex", "openai", "gpt-5.4", "high", ["exec", "--model", "gpt-5.4", "--sandbox", "read-only", "--ephemeral"]),
            ("agy", "google", "gemini-2.5-pro", "high", ["-p", "--model", "gemini-2.5-pro", "--effort", "high", "--sandbox"]),
            ("cursor", "cursor", "sonnet-4", "medium", ["-p", "--model", "sonnet-4", "--trust"]),
            ("devin", "devin", "sonnet", "medium", ["--respect-workspace-trust", "false", "--model", "sonnet", "--permission-mode", "autonomous", "--sandbox", "-p", "--"]),
            ("pi", "openrouter", "deepseek-r1", "high", ["-p", "--provider", "openrouter", "--model", "deepseek-r1", "--thinking", "high", "--tools"]),
            ("gemini", "google", "gemini-2.5-pro", "", ["-m", "gemini-2.5-pro", "-p"]),
        ]
        for harness, prov, mod, eff, must_have in cases:
            args = [
                "run",
                "--harness", harness,
                "--provider", prov,
                "--model", mod,
                "--cwd", str(self.work),
                "--prompt", "Review auth.py",
                "--system-prompt-file", str(sys_prompt),
                "--dry-run",
                "--json",
            ]
            if eff:
                args.extend(["--effort", eff])
            res = self.run_dispatch(*args)
            self.assertEqual(res.returncode, 0, f"{harness}: {res.stderr}")
            preview = json.loads(res.stdout)
            self.assertEqual(preview["harness"], harness)
            self.assertEqual(preview["astack_home"], str(self.dir / "sandbox-astack"))
            if harness in ("agy", "cursor", "devin", "gemini"):
                self.assertIn(f"ASTACK_HOME: {self.dir / 'sandbox-astack'}", " ".join(preview["argv"]))
            for token in must_have:
                self.assertIn(token, preview["argv"], f"{harness} missing {token!r} in {preview['argv']}")
            if harness == "devin":
                # Prompt MUST follow `-p --` (never a bare final positional arg before flags or without `--`)
                idx_p = preview["argv"].index("-p")
                self.assertEqual(preview["argv"][idx_p + 1], "--")
                self.assertEqual(idx_p + 2, len(preview["argv"]) - 1)
            if harness == "cursor":
                # Reviewers need to execute/save reproductions (only researchers use read-only `--mode ask`)
                self.assertNotIn("--mode", preview["argv"])

        # Codex reviewer with external --review-dir AND --repro-dir (e.g. ~/.astack/<project>/reviews/<dt>/ + repros/<name>/)
        # sets `-C <review_dir> --sandbox workspace-write`, grants writable_roots ONLY to <repro_dir>,
        # and excludes /tmp + $TMPDIR so --cwd stays strictly read-only!
        repro_out = self.dir / "repros"
        repro_out.mkdir()
        review_out = self.dir / "reviews"
        review_out.mkdir()
        res_cx_repro = self.run_dispatch(
            "run", "--harness", "codex", "--role", "reviewer",
            "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(self.work), "--repro-dir", str(repro_out),
            "--prompt", "Review auth.py", "--dry-run", "--json",
        )
        self.assertEqual(res_cx_repro.returncode, 0, res_cx_repro.stderr)
        prev_cx = json.loads(res_cx_repro.stdout)
        self.assertIn("--sandbox", prev_cx["argv"])
        self.assertEqual(prev_cx["argv"][prev_cx["argv"].index("--sandbox") + 1], "workspace-write")
        self.assertEqual(Path(prev_cx["argv"][prev_cx["argv"].index("-C") + 1]).resolve(), repro_out.resolve())
        self.assertIn("sandbox_workspace_write.exclude_slash_tmp=true", prev_cx["argv"])
        self.assertIn("sandbox_workspace_write.exclude_tmpdir_env_var=true", prev_cx["argv"])
        ckpt_dir = (self.dir / "sandbox-astack" / "work" / "reviews" / "checkpoints").resolve()
        self.assertIn(f"sandbox_workspace_write.writable_roots=[{json.dumps(str(ckpt_dir))}]", prev_cx["argv"])
        self.assertEqual(Path(prev_cx["repro_dir"]).resolve(), repro_out.resolve())

        res_cx_both = self.run_dispatch(
            "run", "--harness", "codex", "--role", "reviewer",
            "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(self.work), "--review-dir", str(review_out), "--repro-dir", str(repro_out),
            "--prompt", "Review auth.py", "--dry-run", "--json",
        )
        self.assertEqual(res_cx_both.returncode, 0, res_cx_both.stderr)
        prev_both = json.loads(res_cx_both.stdout)
        self.assertEqual(Path(prev_both["argv"][prev_both["argv"].index("-C") + 1]).resolve(), review_out.resolve())
        self.assertEqual(Path(prev_both["review_dir"]).resolve(), review_out.resolve())
        self.assertEqual(Path(prev_both["repro_dir"]).resolve(), repro_out.resolve())
        self.assertIn(
            f"sandbox_workspace_write.writable_roots=[{json.dumps(str(repro_out.resolve()))}, {json.dumps(str(ckpt_dir))}]",
            prev_both["argv"],
        )

        # Overlapping --repro-dir in EITHER direction (inside --cwd OR ancestor of --cwd) MUST be rejected (exit 2)!
        bad_repro = self.work / "repros"
        bad_repro.mkdir()
        for bad_dir in (bad_repro, self.work, self.dir):
            res_bad_repro = self.run_dispatch(
                "run", "--harness", "codex", "--role", "reviewer",
                "--provider", "openai", "--model", "gpt-5.4",
                "--cwd", str(self.work), "--repro-dir", str(bad_dir),
                "--prompt", "Review auth.py", "--dry-run",
            )
            self.assertEqual(res_bad_repro.returncode, 2, f"expected exit 2 for overlapping repro-dir {bad_dir}")
            self.assertIn("strictly disjoint", res_bad_repro.stderr)

        # Auto-derived --out whose parent is an ancestor of --cwd (e.g. self.dir/out.md) MUST NOT make --cwd writable!
        res_ancestor_out = self.run_dispatch(
            "run", "--harness", "codex", "--role", "reviewer",
            "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(self.work), "--out", str(self.dir / "codex.md"),
            "--prompt", "Review auth.py", "--dry-run", "--json",
        )
        self.assertEqual(res_ancestor_out.returncode, 0, res_ancestor_out.stderr)
        prev_anc = json.loads(res_ancestor_out.stdout)
        self.assertIsNone(prev_anc["repro_dir"])
        self.assertEqual(prev_anc["argv"][prev_anc["argv"].index("--sandbox") + 1], "read-only")

        # Researcher on Cursor stays read-only (`--mode ask`) and on Codex stays `--sandbox read-only`
        res_cur_res = self.run_dispatch(
            "run", "--harness", "cursor", "--role", "researcher",
            "--provider", "cursor", "--model", "sonnet-4",
            "--cwd", str(self.work), "--prompt", "Inspect", "--dry-run", "--json",
        )
        self.assertIn("--mode", json.loads(res_cur_res.stdout)["argv"])

        # Custom CLI template via settings.json
        settings = self.dir / "settings.json"
        settings.write_text(json.dumps({
            "reviewer_pool": [
                {
                    "provider": "openrouter",
                    "model": "qwen3-coder",
                    "effort": "high",
                    "harness": "custom",
                    "command": ["opencode", "run", "--model", "{provider}/{model}", "--dir", "{cwd}"],
                }
            ]
        }))
        res_c = self.run_dispatch(
            "run", "--settings", str(settings), "--provider", "openrouter", "--model", "qwen3-coder",
            "--cwd", str(self.work), "--prompt", "Audit", "--dry-run", "--json",
        )
        self.assertEqual(res_c.returncode, 0, res_c.stderr)
        prev_c = json.loads(res_c.stdout)
        self.assertEqual(prev_c["harness"], "custom")
        self.assertIn("openrouter/qwen3-coder", prev_c["argv"])

    def test_run_enforces_approved_pool_writes_receipt_and_handles_timeout(self):
        _make_stub(
            self.stub_bin,
            "codex",
            'out=""\nprev=""\nfor a in "$@"; do\n  if [ "$prev" = "-o" ]; then out="$a"; fi\n  prev="$a"\ndone\n'
            'body=$(cat)\n'
            'msg="VECTOR: auth\nMODEL: openai/gpt-5.4 (high)\nVERDICT: BLOCKED: token replay\n"\n'
            'if [ -n "$out" ]; then printf "%s" "$msg" > "$out"; else printf "%s" "$msg"; fi\n',
        )
        _make_stub(self.stub_bin, "pi", 'echo "VECTOR: auth"; echo "MODEL: anthropic/claude-sonnet-4-6"; echo "VERDICT: CLEAR"\n')
        _make_stub(self.stub_bin, "devin", "sleep 5\n")

        settings = self.dir / "settings.json"
        settings.write_text(json.dumps({
            "reviewer_pool": [
                {"provider": "openai", "model": "gpt-5.4", "effort": "high", "harness": "codex"},
                {"provider": "anthropic", "model": "claude-sonnet-4-6", "effort": "medium", "harness": "pi"},
                {"provider": "devin", "model": "slow", "harness": "devin"},
            ]
        }))

        # Unapproved model -> exit 2, refuses dispatch
        denied = self.run_dispatch(
            "run", "--settings", str(settings), "--provider", "openai", "--model", "o3-unapproved",
            "--cwd", str(self.work), "--prompt", "Review",
        )
        self.assertEqual(denied.returncode, 2)
        self.assertIn("not in approved reviewer_pool", denied.stderr)

        # Approved Codex model with --repro-dir -> writes report & structured receipt JSON AND redirects TMPDIR inside repro_dir/.tmp
        _make_stub(
            self.stub_bin,
            "codex",
            'out=""\nprev=""\nfor a in "$@"; do\n  if [ "$prev" = "-o" ]; then out="$a"; fi\n  prev="$a"\ndone\n'
            'body=$(cat)\n'
            'msg="VECTOR: auth\nMODEL: openai/gpt-5.4 (high)\nVERDICT: BLOCKED: token replay\nTMPDIR=$TMPDIR\n"\n'
            'if [ -n "$out" ]; then printf "%s" "$msg" > "$out"; else printf "%s" "$msg"; fi\n',
        )
        out_codex = self.dir / "out" / "codex-review.md"
        repro_codex = self.dir / "repros-codex"
        ok_codex = self.run_dispatch(
            "run", "--settings", str(settings), "--provider", "openai", "--model", "gpt-5.4",
            "--vector", "auth", "--brief-mode", "gap_brief", "--review-mode", "discovery",
            "--cwd", str(self.work), "--repro-dir", str(repro_codex),
            "--prompt", "Review auth.py", "--out", str(out_codex), "--json",
        )
        self.assertEqual(ok_codex.returncode, 0, ok_codex.stderr)
        payload = json.loads(ok_codex.stdout)
        self.assertEqual(payload["harness"], "codex")
        self.assertEqual(payload["vector"], "auth")
        self.assertEqual(payload["brief_mode"], "gap_brief")
        self.assertEqual(payload["review_mode"], "discovery")
        self.assertIn("BLOCKED: token replay", out_codex.read_text())
        self.assertIn(f"TMPDIR={(repro_codex / '.tmp').resolve()}", out_codex.read_text())
        self.assertTrue((repro_codex / ".tmp").is_dir())
        receipt_path = out_codex.with_suffix(".md.receipt.json")
        self.assertTrue(receipt_path.is_file())
        rec = json.loads(receipt_path.read_text())
        self.assertEqual(rec["provider"], "openai")
        self.assertEqual(rec["model"], "gpt-5.4")
        self.assertEqual(rec["brief_mode"], "gap_brief")
        self.assertEqual(rec["review_mode"], "discovery")
        self.assertEqual(rec["exit_code"], 0)

        # Approved Pi model -> runs cleanly, AND ASTACK_DISPATCH_RECEIPT_DIR persists a receipt even without --out!
        env_rdir = self.dir / "auto-receipts"
        env_with_rdir = {
            **os.environ,
            "PATH": f"{self.stub_bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "ASTACK_DISPATCH_STRICT_PATH": "1",
            "ASTACK_DISPATCH_RECEIPT_DIR": str(env_rdir),
            "ASTACK_HOME": str(self.dir / "sandbox-astack"),
            "XDG_CONFIG_HOME": str(self.dir / "xdg-config"),
        }
        ok_pi_env = subprocess.run(
            [
                sys.executable, "-B", str(BIN / "astack-dispatch"),
                "run", "--settings", str(settings), "--provider", "anthropic", "--model", "claude-sonnet-4-6",
                "--vector", "auth", "--cwd", str(self.work), "--prompt", "Review auth.py",
            ],
            capture_output=True, text=True, env=env_with_rdir,
        )
        self.assertEqual(ok_pi_env.returncode, 0, ok_pi_env.stderr)
        auto_receipts = list(env_rdir.glob("*.receipt.json"))
        self.assertEqual(len(auto_receipts), 1)
        auto_rec = json.loads(auto_receipts[0].read_text())
        self.assertEqual(auto_rec["harness"], "pi")
        self.assertEqual(auto_rec["exit_code"], 0)

        out_pi = self.dir / "out" / "pi-review.md"
        ok_pi = self.run_dispatch(
            "run", "--settings", str(settings), "--provider", "anthropic", "--model", "claude-sonnet-4-6",
            "--vector", "auth", "--cwd", str(self.work), "--prompt", "Review auth.py", "--out", str(out_pi),
        )
        self.assertEqual(ok_pi.returncode, 0, ok_pi.stderr)
        self.assertIn("VERDICT: CLEAR", out_pi.read_text())

        # Timeout terminates cleanly and marks timed_out=true in receipt
        out_slow = self.dir / "out" / "slow.md"
        to = self.run_dispatch(
            "run", "--settings", str(settings), "--provider", "devin", "--model", "slow",
            "--cwd", str(self.work), "--prompt", "Review", "--out", str(out_slow), "--timeout", "0.3", "--json",
        )
        self.assertEqual(to.returncode, 1)
        to_data = json.loads(to.stdout)
        self.assertTrue(to_data["timed_out"])

        # Real dispatch with --review-dir (WITHOUT --out pointing into review_dir) writes receipt directly into review_dir
        # AND captures child stderr error text in receipt.note so astack-review-ledger --receipts <review_dir> detects
        # content-filter blocks globally across ALL vectors!
        _make_stub(
            self.stub_bin,
            "codex",
            'echo "OpenAI API error: request blocked by content filter (invalid_prompt)" >&2\nexit 1\n',
        )
        review_bundle = self.dir / "review-bundle"
        state_dir = self.dir / "dispatch-state"
        blocked_run = self.run_dispatch(
            "run", "--settings", str(settings), "--provider", "openai", "--model", "gpt-5.4",
            "--vector", "planner-dialect", "--brief-mode", "gap_brief",
            "--cwd", str(self.work), "--review-dir", str(review_bundle),
            "--state-dir", str(state_dir), "--prompt", "Review planner", "--json",
        )
        self.assertEqual(blocked_run.returncode, 1)
        review_receipts = list(review_bundle.glob("*.receipt.json"))
        self.assertEqual(len(review_receipts), 1, f"expected receipt inside --review-dir, got {review_receipts}")
        blk_rec = json.loads(review_receipts[0].read_text())
        self.assertEqual(blk_rec["state"], "blocked")
        self.assertEqual(blk_rec["exit_code"], 1)
        self.assertEqual(blk_rec["brief_mode"], "gap_brief")
        self.assertIn("invalid_prompt", (blk_rec.get("note") or "").lower())

        # Ordinary non-refusal crash (even with database phrases like "blocked due to WAL lock") MUST stay state="failed"!
        _make_stub(
            self.stub_bin,
            "codex",
            'echo "thread panicked: writer blocked due to WAL lock held by reader" >&2\nexit 1\n',
        )
        crash_bundle = self.dir / "crash-bundle"
        crash_run = self.run_dispatch(
            "run", "--settings", str(settings), "--provider", "openai", "--model", "gpt-5.4",
            "--vector", "wal-storage", "--cwd", str(self.work), "--review-dir", str(crash_bundle),
            "--state-dir", str(state_dir), "--prompt", "Review wal", "--json",
        )
        self.assertEqual(crash_run.returncode, 1)
        crash_rec = json.loads(next(crash_bundle.glob("*.receipt.json")).read_text())
        self.assertEqual(crash_rec["state"], "failed")

        # Feed --receipts <review_bundle> straight into astack-review-ledger (without listing failed_reviews!):
        # gpt-5.4 must be blocked GLOBALLY (neither planner-dialect NOR wal-storage gets gpt-5.4) and gap_brief transfers!
        ledger_in = {
            "reviewer_pool": [
                {"provider": "anthropic", "model": "claude-opus-4-6", "cost_minutes": 1.0},
                {"provider": "google", "model": "gemini-2.5-pro", "cost_minutes": 1.0},
                {"provider": "anthropic", "model": "claude-sonnet-4-6", "cost_minutes": 1.0},
                {"provider": "openai", "model": "gpt-5.4", "cost_minutes": 1.0},
            ],
            "budget": {"budget_minutes": 6.0, "elapsed_minutes": 2.0},
            "vectors": [
                {"name": "planner-dialect", "risk": 0.55, "mass": 1.0, "gap_mass": 4.0},
                {"name": "wal-storage", "risk": 0.85, "mass": 8.0, "gap_mass": 0.2},
            ],
            "reviews": [
                {"vector": "planner-dialect", "provider": "anthropic", "model": "claude-opus-4-6", "verified": [], "brief_mode": "standard"},
                {"vector": "planner-dialect", "provider": "google", "model": "gemini-2.5-pro", "verified": [], "brief_mode": "standard"},
            ],
        }
        led = subprocess.run(
            [sys.executable, "-B", str(BIN / "astack-review-ledger"), "--receipts", str(review_bundle), "--json"],
            input=json.dumps(ledger_in), capture_output=True, text=True,
        )
        self.assertEqual(led.returncode, 0, led.stderr)
        led_out = json.loads(led.stdout)
        by_vec = {v["name"]: v for v in led_out["vectors"]}
        self.assertEqual(by_vec["planner-dialect"]["action"], "continue")
        self.assertEqual(by_vec["planner-dialect"]["reason"], "gap_brief_transfer_after_model_failure")
        self.assertEqual(by_vec["planner-dialect"]["next_models"][0]["model"], "claude-sonnet-4-6")
        self.assertEqual(by_vec["planner-dialect"]["next_models"][0]["brief_mode"], "gap_brief")
        # Critically: wal-storage MUST NOT receive gpt-5.4 either (content filter promoted globally)!
        wal_models = {m["model"] for m in by_vec["wal-storage"]["next_models"]}
        self.assertNotIn("gpt-5.4", wal_models)

    def test_spawn_status_wait_kill_and_batch_track_cross_harness_agents_as_tools(self):
        _make_stub(
            self.stub_bin,
            "codex",
            'out=""\nprev=""\nfor a in "$@"; do\n  if [ "$prev" = "-o" ]; then out="$a"; fi\n  prev="$a"\ndone\n'
            'sleep 0.4\n'
            'msg="VERDICT: CLEAR (codex)\n"\n'
            'if [ -n "$out" ]; then printf "%s" "$msg" > "$out"; else printf "%s" "$msg"; fi\n',
        )
        _make_stub(self.stub_bin, "pi", 'sleep 0.4\necho "VERDICT: CLEAR (pi)"\n')
        _make_stub(self.stub_bin, "devin", "sleep 30\n")

        state_dir = self.dir / "xharness-state"
        out_cx = self.dir / "reports" / "codex.md"
        out_pi = self.dir / "reports" / "pi.md"

        # 1. Spawn two cross-harness agents asynchronously (agents-as-tools handles)
        sp1 = self.run_dispatch(
            "spawn", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
            "--role", "reviewer", "--vector", "auth", "--cwd", str(self.work),
            "--prompt", "Audit auth", "--out", str(out_cx), "--session", "sess-mixed",
            "--state-dir", str(state_dir), "--json",
        )
        self.assertEqual(sp1.returncode, 0, sp1.stderr)
        h1 = json.loads(sp1.stdout)
        self.assertEqual(h1["state"], "running")

        sp2 = self.run_dispatch(
            "spawn", "--harness", "pi", "--provider", "anthropic", "--model", "claude-sonnet-4-6",
            "--role", "reviewer", "--vector", "seams", "--cwd", str(self.work),
            "--prompt", "Audit seams", "--out", str(out_pi), "--session", "sess-mixed",
            "--state-dir", str(state_dir), "--json",
        )
        self.assertEqual(sp2.returncode, 0, sp2.stderr)
        h2 = json.loads(sp2.stdout)

        # 2. status --active-only sees both live cross-harness agents immediately
        st_live = self.run_dispatch("status", "--state-dir", str(state_dir), "--session", "sess-mixed", "--active-only", "--json")
        self.assertEqual(st_live.returncode, 0, st_live.stderr)
        st_data = json.loads(st_live.stdout)
        self.assertEqual(st_data["active_count"], 2)

        # 3. astack-status surfaces live cross-harness agents alongside LANES.md AND standalone (without LANES.md)
        lanes = self.dir / "LANES.md"
        lanes.write_text("<!-- astack lane log -->\n# prog\n\n## Log\n\n")
        env_st = {
            **os.environ,
            "ASTACK_DISPATCH_STATE_DIR": str(state_dir),
            "ASTACK_SESSION_ID": "sess-mixed",
            "XDG_CACHE_HOME": str(self.dir / "empty-cache"),
        }
        as_res = subprocess.run(
            [sys.executable, "-B", str(BIN / "astack-status"), str(lanes)],
            capture_output=True, text=True, env=env_st,
        )
        self.assertEqual(as_res.returncode, 0, as_res.stderr)
        self.assertIn("Running cross-harness agents (astack-dispatch)", as_res.stdout)
        self.assertIn(h1["run_id"], as_res.stdout)

        empty_cwd = self.dir / "no-lanes"
        empty_cwd.mkdir()
        as_standalone = subprocess.run(
            [sys.executable, "-B", str(BIN / "astack-status")],
            cwd=empty_cwd, capture_output=True, text=True, env=env_st,
        )
        self.assertEqual(as_standalone.returncode, 0, as_standalone.stderr)
        self.assertIn(h1["run_id"], as_standalone.stdout)
        as_line = subprocess.run(
            [sys.executable, "-B", str(BIN / "astack-status"), "--line"],
            cwd=empty_cwd, capture_output=True, text=True, env=env_st,
        )
        self.assertEqual(as_line.returncode, 0, as_line.stderr)
        self.assertIn("2xh", as_line.stdout)

        # 4. wait --all joins both cross-harness agents and returns their outputs (explicit agent-called monitoring, no Stop hook)
        wt = self.run_dispatch(
            "wait", "--state-dir", str(state_dir), "--run-id", h1["run_id"], "--run-id", h2["run_id"],
            "--all", "--poll-interval", "0.05", "--timeout", "10", "--json",
        )
        self.assertEqual(wt.returncode, 0, wt.stdout + wt.stderr)
        wt_data = json.loads(wt.stdout)
        self.assertTrue(wt_data["completed"])
        self.assertTrue(wt_data["all_succeeded"])
        outputs = {r["run_id"]: r["output"] for r in wt_data["runs"]}
        self.assertIn("CLEAR (codex)", outputs[h1["run_id"]])
        self.assertIn("CLEAR (pi)", outputs[h2["run_id"]])

        # Once all cross-harness runs finish, status --active-only reports zero active runs
        st_done = self.run_dispatch("status", "--state-dir", str(state_dir), "--session", "sess-mixed", "--active-only", "--json")
        self.assertEqual(st_done.returncode, 0, st_done.stderr)
        self.assertEqual(json.loads(st_done.stdout)["active_count"], 0)

        # 5. kill cleanly stops a long-running external agent
        sp_long = self.run_dispatch(
            "spawn", "--harness", "devin", "--provider", "devin", "--model", "default",
            "--role", "worker", "--cwd", str(self.work), "--prompt", "Long task",
            "--state-dir", str(state_dir), "--json",
        )
        self.assertEqual(sp_long.returncode, 0, sp_long.stderr)
        h_long = json.loads(sp_long.stdout)
        kl = self.run_dispatch("kill", "--state-dir", str(state_dir), "--run-id", h_long["run_id"], "--json")
        self.assertEqual(kl.returncode, 0, kl.stderr)
        self.assertEqual(json.loads(kl.stdout)["state"], "killed")

        # 7. batch launches a parallel cross-harness wave behind one blocking barrier
        jobs_file = self.dir / "wave.json"
        jobs_file.write_text(json.dumps([
            {"harness": "codex", "provider": "openai", "model": "gpt-5.4", "role": "reviewer", "vector": "v1", "cwd": str(self.work), "prompt": "Check v1", "out": str(self.dir / "b1.md")},
            {"harness": "pi", "provider": "anthropic", "model": "claude-sonnet-4-6", "role": "reviewer", "vector": "v2", "cwd": str(self.work), "prompt": "Check v2", "out": str(self.dir / "b2.md")},
        ]))
        bt = self.run_dispatch("batch", "--jobs-file", str(jobs_file), "--state-dir", str(state_dir), "--poll-interval", "0.05", "--json")
        self.assertEqual(bt.returncode, 0, bt.stdout + bt.stderr)
        bt_data = json.loads(bt.stdout)
        self.assertTrue(bt_data["all_succeeded"])
        self.assertEqual(len(bt_data["runs"]), 2)

    def test_run_applies_role_timeouts_from_settings_for_worker_reviewer_and_researcher(self):
        for cli in ("codex", "agy", "pi"):
            _make_stub(self.stub_bin, cli, "exit 0\n")
        settings = self.dir / "timed-settings.json"
        settings.write_text(json.dumps({
            "worker_minutes": 45,
            "reviewer_minutes": 20,
            "researcher_minutes": 15,
            "roles": {
                "worker": {"provider": "openai", "model": "gpt-6.2-astra", "effort": "medium", "harness": "codex"},
                "researcher": {"provider": "google", "model": "default", "effort": "high", "harness": "agy"},
            },
            "reviewer_pool": [
                {"provider": "anthropic", "model": "claude-sonnet-4-6", "effort": "medium", "harness": "pi"},
            ],
        }))

        r_rev = self.run_dispatch(
            "run", "--role", "reviewer", "--settings", str(settings),
            "--provider", "anthropic", "--model", "claude-sonnet-4-6",
            "--cwd", str(self.work), "--prompt", "Review", "--dry-run", "--json",
        )
        self.assertEqual(r_rev.returncode, 0, r_rev.stderr)
        self.assertEqual(json.loads(r_rev.stdout)["timeout_s"], 1200.0)

        r_res = self.run_dispatch(
            "run", "--role", "researcher", "--settings", str(settings),
            "--provider", "google", "--model", "default",
            "--cwd", str(self.work), "--prompt", "Investigate", "--dry-run", "--json",
        )
        self.assertEqual(r_res.returncode, 0, r_res.stderr)
        res_prev = json.loads(r_res.stdout)
        self.assertEqual(res_prev["timeout_s"], 900.0)
        self.assertEqual(res_prev["harness"], "agy")

        r_wrk = self.run_dispatch(
            "run", "--role", "worker", "--settings", str(settings),
            "--provider", "openai", "--model", "gpt-6.2-astra",
            "--cwd", str(self.work), "--prompt", "Implement", "--dry-run", "--json",
        )
        self.assertEqual(r_wrk.returncode, 0, r_wrk.stderr)
        wrk_prev = json.loads(r_wrk.stdout)
        self.assertEqual(wrk_prev["timeout_s"], 2700.0)
        self.assertEqual(wrk_prev["harness"], "codex")
        # Auto-loads bundled role agent prompt AND injects absolute ASTACK_SKILLS_DIR when --system-prompt-file is omitted!
        self.assertTrue(wrk_prev["system_prompt_file"].endswith("agents/worker.md"))
        self.assertEqual(Path(wrk_prev["skills_dir"]).resolve(), (ROOT / "skills").resolve())
        rev_prev = json.loads(r_rev.stdout)
        self.assertTrue(rev_prev["system_prompt_file"].endswith("agents/reviewer.md"))
        self.assertIn(str((ROOT / "skills").resolve()), rev_prev["argv"][-1])

    def test_strict_worker_and_researcher_pools_never_cross_leak_reviewer_pool(self):
        for cli in ("codex", "agy", "pi"):
            _make_stub(self.stub_bin, cli, "exit 0\n")
        settings = self.dir / "multi-pool-settings.json"
        settings.write_text(json.dumps({
            "reviewer_pool": [
                {"provider": "anthropic", "model": "claude-sonnet-4-6", "effort": "high", "harness": "pi"},
            ],
            "worker_pool": [
                {"provider": "openai", "model": "gpt-5.4", "effort": "high", "harness": "codex"},
            ],
            "researcher_pool": [
                {"provider": "google", "model": "gemini-2.5-pro", "effort": "medium", "harness": "agy"},
            ],
        }))

        # check-pool --role all validates all 3 dedicated pools cleanly
        chk_all = self.run_dispatch("check-pool", "--settings", str(settings), "--role", "all", "--json")
        self.assertEqual(chk_all.returncode, 0, chk_all.stderr)
        all_data = json.loads(chk_all.stdout)
        self.assertTrue(all_data["all_reachable"])
        self.assertEqual(set(all_data["pools"].keys()), {"reviewer", "worker", "researcher"})

        # Approved worker_pool entry dispatches cleanly
        ok_wrk = self.run_dispatch(
            "run", "--role", "worker", "--settings", str(settings),
            "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(self.work), "--prompt", "Optimize", "--dry-run", "--json",
        )
        self.assertEqual(ok_wrk.returncode, 0, ok_wrk.stderr)
        self.assertEqual(json.loads(ok_wrk.stdout)["harness"], "codex")

        # Strict 1C: reviewer_pool model MUST be rejected for role=worker and role=researcher!
        bad_wrk = self.run_dispatch(
            "run", "--role", "worker", "--settings", str(settings),
            "--provider", "anthropic", "--model", "claude-sonnet-4-6",
            "--cwd", str(self.work), "--prompt", "Optimize", "--dry-run", "--json",
        )
        self.assertEqual(bad_wrk.returncode, 2)
        self.assertIn("not in approved worker_pool", bad_wrk.stderr)

        bad_res = self.run_dispatch(
            "run", "--role", "researcher", "--settings", str(settings),
            "--provider", "anthropic", "--model", "claude-sonnet-4-6",
            "--cwd", str(self.work), "--prompt", "Profile", "--dry-run", "--json",
        )
        self.assertEqual(bad_res.returncode, 2)
        self.assertIn("not in approved researcher_pool", bad_res.stderr)

        # Missing worker_pool (even when reviewer_pool exists!) MUST NOT fall back to reviewer_pool!
        rev_only = self.dir / "rev-only.json"
        rev_only.write_text(json.dumps({
            "reviewer_pool": [{"provider": "anthropic", "model": "claude-sonnet-4-6", "harness": "pi"}],
        }))
        no_fb = self.run_dispatch(
            "run", "--role", "worker", "--settings", str(rev_only),
            "--provider", "anthropic", "--model", "claude-sonnet-4-6",
            "--cwd", str(self.work), "--prompt", "Optimize", "--dry-run", "--json",
        )
        self.assertEqual(no_fb.returncode, 2)
        self.assertIn("has no worker_pool", no_fb.stderr)

    def test_durable_checkpoint_bounded_one_shot_blocked_retry_and_default_settings_pool(self):
        # 1) Attempt 1 saves partial finding into ASTACK_CHECKPOINT_FILE then hits provider safety filter;
        #    fresh-session retry #1 receives the filter message + checkpoint contents and finishes cleanly!
        calls_file = self.dir / "calls.txt"
        retry_prompt_dump = self.dir / "retry_prompt.txt"
        _make_stub(
            self.stub_bin,
            "codex",
            f'count=0\n[ -f "{calls_file}" ] && count=$(cat "{calls_file}")\n'
            f'count=$((count + 1))\necho "$count" > "{calls_file}"\n'
            'out=""\nprev=""\nfor a in "$@"; do\n  if [ "$prev" = "-o" ]; then out="$a"; fi\n  prev="$a"\ndone\n'
            'body=$(cat)\n'
            'if [ "$count" -eq 1 ]; then\n'
            '  echo "AUDITED: c1:auth.py | PROVEN_REPRO: /tmp/repro_token.sh" >> "$ASTACK_CHECKPOINT_FILE"\n'
            '  echo "OpenAI error: Your request was flagged for possible cybersecurity risk" >&2\n'
            '  exit 1\n'
            'fi\n'
            f'printf "%s" "$body" > "{retry_prompt_dump}"\n'
            'msg="VERDICT: BLOCKED: token replay (recovered from checkpoint)\n"\n'
            'if [ -n "$out" ]; then printf "%s" "$msg" > "$out"; else printf "%s" "$msg"; fi\n',
        )
        # Lead sits in its real repo (`amphora/`) and hands reviewer a private clone named `head/`:
        # auto-allocated checkpoint MUST land under `<ASTACK_HOME>/amphora/reviews/checkpoints/`, NEVER `head/`!
        lead_repo = self.dir / "amphora"
        lead_repo.mkdir()
        private_clone = self.dir / "head"
        private_clone.mkdir()
        review_dir = self.dir / "rev-retry"
        res_ok = self.run_dispatch(
            "run", "--harness", "codex", "--role", "reviewer", "--vector", "auth-flow",
            "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(private_clone), "--review-dir", str(review_dir),
            "--prompt", "Audit auth-flow vector", "--json",
            caller_cwd=lead_repo,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        data_ok = json.loads(res_ok.stdout)
        self.assertEqual(data_ok["state"], "finished")
        self.assertEqual(data_ok["blocked_retries_used"], 1)
        self.assertEqual(calls_file.read_text().strip(), "2")
        ckpt_path = Path(data_ok["checkpoint_file"])
        self.assertTrue(ckpt_path.is_file())
        self.assertEqual(ckpt_path.parent, (self.dir / "sandbox-astack" / "amphora" / "reviews" / "checkpoints").resolve())
        self.assertFalse((self.dir / "sandbox-astack" / "head").exists())
        self.assertRegex(ckpt_path.name, r"^auth-flow_\d{4}_\d{2}_\d{2}_\d{2}_\d{2}\.log$")
        retry_seen = retry_prompt_dump.read_text(encoding="utf-8")
        self.assertIn("flagged for possible cybersecurity risk", retry_seen)
        self.assertIn("Never attempt to evade, bypass, or obfuscate content filters", retry_seen)
        self.assertIn("AUDITED: c1:auth.py | PROVEN_REPRO: /tmp/repro_token.sh", retry_seen)

        # Also when --review-dir lives under `<ASTACK_HOME>/<project>/reviews/<dt>/`, derive `<project>` from it
        # even if the caller runs from an unrelated working directory!
        store_rev_dir = self.dir / "sandbox-astack" / "amphora" / "reviews" / "2026-11-28T20-00-00Z"
        store_rev_dir.mkdir(parents=True, exist_ok=True)
        unrelated_caller = self.dir / "unrelated-dir"
        unrelated_caller.mkdir()
        res_store_proj = self.run_dispatch(
            "run", "--harness", "codex", "--role", "reviewer", "--vector", "wal-storage",
            "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(private_clone), "--review-dir", str(store_rev_dir),
            "--prompt", "Audit wal-storage", "--dry-run", "--json",
            caller_cwd=unrelated_caller,
        )
        self.assertEqual(res_store_proj.returncode, 0, res_store_proj.stderr)
        self.assertEqual(
            Path(json.loads(res_store_proj.stdout)["checkpoint_file"]).parent,
            (self.dir / "sandbox-astack" / "amphora" / "reviews" / "checkpoints").resolve(),
        )

        # 2) Persistent provider safety block stops strictly after 1 retry (2 total invocations, never loops!)
        persist_calls = self.dir / "persist_calls.txt"
        _make_stub(
            self.stub_bin,
            "codex",
            f'count=0\n[ -f "{persist_calls}" ] && count=$(cat "{persist_calls}")\n'
            f'count=$((count + 1))\necho "$count" > "{persist_calls}"\n'
            'echo "PARTIAL_ATOM: c2:wal.rs" >> "$ASTACK_CHECKPOINT_FILE"\n'
            'echo "OpenAI error: Your request was flagged for possible cybersecurity risk" >&2\n'
            'exit 1\n',
        )
        persist_dir = self.dir / "rev-persist"
        res_blk = self.run_dispatch(
            "run", "--harness", "codex", "--role", "reviewer", "--vector", "wal-storage",
            "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(self.work), "--review-dir", str(persist_dir),
            "--prompt", "Audit wal-storage", "--json",
        )
        self.assertEqual(res_blk.returncode, 1)
        blk_data = json.loads(res_blk.stdout)
        self.assertEqual(blk_data["state"], "blocked")
        self.assertEqual(blk_data["blocked_retries_used"], 1)
        self.assertEqual(persist_calls.read_text().strip(), "2")
        self.assertTrue(Path(blk_data["checkpoint_file"]).is_file())

        # 3) --blocked-retries 0 disables retries cleanly (exactly 1 invocation)
        no_retry_calls = self.dir / "no_retry_calls.txt"
        _make_stub(
            self.stub_bin,
            "codex",
            f'count=0\n[ -f "{no_retry_calls}" ] && count=$(cat "{no_retry_calls}")\n'
            f'count=$((count + 1))\necho "$count" > "{no_retry_calls}"\n'
            'echo "OpenAI error: invalid_prompt" >&2\nexit 1\n',
        )
        res_nr = self.run_dispatch(
            "run", "--harness", "codex", "--role", "reviewer", "--vector", "wal-storage",
            "--provider", "openai", "--model", "gpt-5.4", "--blocked-retries", "0",
            "--cwd", str(self.work), "--prompt", "Audit wal-storage", "--json",
        )
        self.assertEqual(res_nr.returncode, 1)
        nr_data = json.loads(res_nr.stdout)
        self.assertEqual(nr_data["state"], "blocked")
        self.assertEqual(nr_data["blocked_retries_used"], 0)
        self.assertEqual(no_retry_calls.read_text().strip(), "1")

        # 4) Default settings.json in XDG_CONFIG_HOME auto-enforces user setup pools even WITHOUT --settings!
        cfg_dir = self.dir / "xdg-config" / "astack"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "settings.json").write_text(json.dumps({
            "reviewer_pool": [{"provider": "anthropic", "model": "claude-sonnet-4-6", "harness": "pi"}],
            "worker_pool": [{"provider": "openai", "model": "gpt-5.4", "harness": "codex"}],
            "researcher_pool": [{"provider": "google", "model": "gemini-2.5-pro", "harness": "agy"}],
        }))
        for cli in ("pi", "agy"):
            _make_stub(self.stub_bin, cli, "exit 0\n")
        # Unapproved reviewer model rejected automatically without passing --settings!
        denied_rev = self.run_dispatch(
            "run", "--role", "reviewer", "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(self.work), "--prompt", "Review", "--dry-run",
        )
        self.assertEqual(denied_rev.returncode, 2)
        self.assertIn("not in approved reviewer_pool", denied_rev.stderr)
        # Approved worker model succeeds automatically!
        ok_wrk = self.run_dispatch(
            "run", "--role", "worker", "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(self.work), "--prompt", "Optimize", "--dry-run", "--json",
        )
        self.assertEqual(ok_wrk.returncode, 0, ok_wrk.stderr)

    def test_skills_dir_works_via_symlink_and_install_agents_stamps_skills_dir(self):
        # Verify astack-tools skills-dir works even when called via symlink in ~/.local/bin
        bin_dir = self.dir / "linked-bin"
        r_link = subprocess.run(
            [sys.executable, "-B", str(BIN / "astack-tools"), "link-bin", "--bin-dir", str(bin_dir)],
            capture_output=True, text=True,
        )
        self.assertEqual(r_link.returncode, 0, r_link.stderr)
        r_sd = subprocess.run(
            [sys.executable, "-B", str(bin_dir / "astack-tools"), "skills-dir"],
            capture_output=True, text=True, env={**os.environ, "HOME": str(self.dir)},
        )
        self.assertEqual(r_sd.returncode, 0, r_sd.stderr)
        self.assertEqual(Path(r_sd.stdout.strip()).resolve(), (ROOT / "skills").resolve())

        # Verify doctor detects blocked Claude Skill permissions and enable-claude-skills fixes them atomically
        claude_cfg = self.dir / "claude-settings.json"
        claude_cfg.write_text(json.dumps({
            "theme": "dark",
            "permissions": {"deny": ["Skill", "Bash(rm -rf *)"], "allow": ["Read"]},
        }))
        env_doc = {**os.environ, "ASTACK_CLAUDE_SETTINGS": str(claude_cfg)}
        r_doc = subprocess.run(
            [sys.executable, "-B", str(BIN / "astack-tools"), "doctor", "--json"],
            capture_output=True, text=True, env=env_doc,
        )
        doc_data = json.loads(r_doc.stdout)
        self.assertTrue(doc_data["claude_settings"]["skill_blocked"])
        self.assertFalse(doc_data["claude_settings"]["skill_allowed"])

        r_en = subprocess.run(
            [sys.executable, "-B", str(BIN / "astack-tools"), "enable-claude-skills", "--settings", str(claude_cfg)],
            capture_output=True, text=True,
        )
        self.assertEqual(r_en.returncode, 0, r_en.stderr)
        updated = json.loads(claude_cfg.read_text())
        self.assertEqual(updated["theme"], "dark")
        self.assertEqual(updated["permissions"]["deny"], ["Bash(rm -rf *)"])
        self.assertIn("Skill", updated["permissions"]["allow"])
        self.assertIn("Read", updated["permissions"]["allow"])

        r_doc2 = subprocess.run(
            [sys.executable, "-B", str(BIN / "astack-tools"), "doctor", "--json"],
            capture_output=True, text=True, env=env_doc,
        )
        doc_data2 = json.loads(r_doc2.stdout)
        self.assertFalse(doc_data2["claude_settings"]["skill_blocked"])
        self.assertTrue(doc_data2["claude_settings"]["skill_allowed"])

    def test_vorpal_flags_scope_policy_auto_detect_env_preamble_and_receipt_stamping(self):
        capture_file = self.dir / "vorpal-capture.json"
        codex_stub = self.stub_bin / "codex"
        codex_stub.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            'out = ""\n'
            "args = sys.argv[1:]\n"
            "for i, a in enumerate(args):\n"
            '    if a == "-o" and i + 1 < len(args):\n'
            "        out = args[i + 1]\n"
            "body = sys.stdin.read()\n"
            f'pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{\n'
            '    "ASTACK_VORPAL_INDEX": os.environ.get("ASTACK_VORPAL_INDEX"),\n'
            '    "VORPAL_SCOPE_POLICY": os.environ.get("VORPAL_SCOPE_POLICY"),\n'
            '    "prompt": body,\n'
            '}), encoding="utf-8")\n'
            'msg = "VERDICT: CLEAR\\n"\n'
            "if out:\n"
            '    pathlib.Path(out).write_text(msg, encoding="utf-8")\n'
            "else:\n"
            "    sys.stdout.write(msg)\n",
            encoding="utf-8",
        )
        codex_stub.chmod(0o755)

        # 1) Explicit --vorpal-index and inline JSON --vorpal-scope-policy on `run`
        idx_dir = self.dir / "custom-index"
        idx_dir.mkdir()
        out_md = self.dir / "out" / "vorpal-run.md"
        state_dir = self.dir / "vorpal-state"
        res_run = self.run_dispatch(
            "run", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
            "--role", "reviewer", "--cwd", str(self.work),
            "--vorpal-index", str(idx_dir),
            "--vorpal-scope-policy", '{"within": ["src/"], "except": ["vendor/"]}',
            "--prompt", "Review auth module",
            "--out", str(out_md), "--state-dir", str(state_dir), "--json",
        )
        self.assertEqual(res_run.returncode, 0, res_run.stderr)
        run_data = json.loads(res_run.stdout)
        self.assertEqual(run_data["vorpal_index"], str(idx_dir.resolve()))
        self.assertTrue(run_data["vorpal_scope_policy_set"])

        cap = json.loads(capture_file.read_text(encoding="utf-8"))
        self.assertEqual(cap["ASTACK_VORPAL_INDEX"], str(idx_dir.resolve()))
        self.assertEqual(cap["VORPAL_SCOPE_POLICY"], '{"except":["vendor/"],"within":["src/"]}')
        vorpal_lines = [ln for ln in cap["prompt"].splitlines() if "ASTACK_VORPAL_INDEX:" in ln]
        self.assertEqual(len(vorpal_lines), 1)
        self.assertIn(f"vorpal <cmd> --index {idx_dir.resolve()} --format lean", vorpal_lines[0])
        self.assertIn(f"vorpal graph callers <symbol> --index {idx_dir.resolve()} --format lean", vorpal_lines[0])
        self.assertNotIn("vorpal --index", vorpal_lines[0])
        self.assertIn('{"except":["vendor/"],"within":["src/"]}', vorpal_lines[0])

        receipt = json.loads(out_md.with_suffix(".md.receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["vorpal_index"], str(idx_dir.resolve()))
        self.assertTrue(receipt["vorpal_scope_policy_set"])
        st = json.loads(
            self.run_dispatch("status", "--state-dir", str(state_dir), "--run-id", run_data["run_id"], "--json").stdout
        )
        self.assertEqual(st["runs"][0]["vorpal_index"], str(idx_dir.resolve()))
        self.assertTrue(st["runs"][0]["vorpal_scope_policy_set"])

        # 2) @file policy on `spawn` + `wait` (wrapped {"scope": {...}} format)
        policy_file = self.dir / "scope-policy.json"
        policy_file.write_text(json.dumps({"scope": {"within": ["src/"], "exported": True}}), encoding="utf-8")
        sp = self.run_dispatch(
            "spawn", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
            "--role", "worker", "--cwd", str(self.work),
            "--vorpal-index", str(idx_dir),
            "--vorpal-scope-policy", f"@{policy_file}",
            "--prompt", "Implement helper", "--state-dir", str(state_dir), "--json",
        )
        self.assertEqual(sp.returncode, 0, sp.stderr)
        sp_handle = json.loads(sp.stdout)
        self.assertEqual(sp_handle["vorpal_index"], str(idx_dir.resolve()))
        self.assertTrue(sp_handle["vorpal_scope_policy_set"])
        wt = self.run_dispatch(
            "wait", "--state-dir", str(state_dir), "--run-id", sp_handle["run_id"],
            "--poll-interval", "0.05", "--timeout", "10", "--json",
        )
        self.assertEqual(wt.returncode, 0, wt.stderr)
        cap_sp = json.loads(capture_file.read_text(encoding="utf-8"))
        self.assertEqual(cap_sp["VORPAL_SCOPE_POLICY"], '{"scope":{"exported":true,"within":["src/"]}}')

        # 3) Invalid --vorpal-scope-policy (bad JSON, unknown keys, empty scope, wrong types, deferred anchors) fails closed with exit 2
        non_obj_file = self.dir / "bad-list.json"
        non_obj_file.write_text("[1, 2, 3]", encoding="utf-8")
        for bad_policy in (
            "{not-json",
            "[1, 2]",
            '"just-a-string"',
            "123",
            f"@{self.dir / 'missing.json'}",
            f"@{non_obj_file}",
            '{"allow": ["src/"]}',
            '{"max_depth": 2}',
            "{}",
            '{"scope": {}}',
            '{"within": []}',
            '{"within": [""]}',
            '{"within": 123}',
            '{"exported": "true"}',
            '{"scope": {"within": ["src/"]}, "extra": 1}',
            '{"within": ["@file"]}',
            '{"within": ["@dir:src"]}',
            '{"except": ["@package"]}',
            '{"within": ["@package:auth"]}',
        ):
            bad_res = self.run_dispatch(
                "run", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
                "--cwd", str(self.work), "--vorpal-scope-policy", bad_policy,
                "--prompt", "Review", "--dry-run",
            )
            self.assertEqual(bad_res.returncode, 2, f"expected exit 2 for {bad_policy!r}; stderr={bad_res.stderr!r}")

        # 4) Auto-detect <cwd>/.vorpal/index ONLY when effective settings.json has vorpal.enabled == True
        auto_idx = self.work / ".vorpal" / "index"
        auto_idx.mkdir(parents=True)
        dry_no_cfg = self.run_dispatch(
            "run", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(self.work), "--prompt", "Review", "--dry-run", "--json",
        )
        self.assertEqual(dry_no_cfg.returncode, 0, dry_no_cfg.stderr)
        self.assertIsNone(json.loads(dry_no_cfg.stdout)["vorpal_index"])

        xdg_settings = self.dir / "xdg-config" / "astack" / "settings.json"
        xdg_settings.parent.mkdir(parents=True, exist_ok=True)
        xdg_settings.write_text(json.dumps({"vorpal": {"enabled": False}}), encoding="utf-8")
        dry_disabled = self.run_dispatch(
            "run", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(self.work), "--prompt", "Review", "--dry-run", "--json",
        )
        self.assertEqual(dry_disabled.returncode, 0, dry_disabled.stderr)
        self.assertIsNone(json.loads(dry_disabled.stdout)["vorpal_index"])

        xdg_settings.write_text(json.dumps({"vorpal": {"enabled": True}}), encoding="utf-8")
        res_auto = self.run_dispatch(
            "run", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
            "--cwd", str(self.work), "--prompt", "Review auto", "--state-dir", str(state_dir), "--json",
        )
        self.assertEqual(res_auto.returncode, 0, res_auto.stderr)
        auto_data = json.loads(res_auto.stdout)
        self.assertEqual(auto_data["vorpal_index"], str(auto_idx.resolve()))
        self.assertFalse(auto_data["vorpal_scope_policy_set"])
        cap_auto = json.loads(capture_file.read_text(encoding="utf-8"))
        self.assertEqual(cap_auto["ASTACK_VORPAL_INDEX"], str(auto_idx.resolve()))
        self.assertIsNone(cap_auto["VORPAL_SCOPE_POLICY"])
        self.assertIn(f"ASTACK_VORPAL_INDEX: {auto_idx.resolve()}", cap_auto["prompt"])
        self.assertNotIn("vorpal --index", cap_auto["prompt"])

        # 5) `batch` supports both CLI defaults and per-job vorpal_index / vorpal_scope_policy overrides
        jobs_file = self.dir / "vorpal-batch.json"
        idx_job2 = self.dir / "job2-index"
        idx_job2.mkdir()
        jobs_file.write_text(json.dumps([
            {"harness": "codex", "provider": "openai", "model": "gpt-5.4", "cwd": str(self.work), "prompt": "Job 1"},
            {
                "harness": "codex", "provider": "openai", "model": "gpt-5.4", "cwd": str(self.work), "prompt": "Job 2",
                "vorpal_index": str(idx_job2), "vorpal_scope_policy": {"within": ["lib/"], "lang": "python"},
            },
        ]), encoding="utf-8")
        bt = self.run_dispatch(
            "batch", "--jobs-file", str(jobs_file),
            "--vorpal-index", str(idx_dir),
            "--vorpal-scope-policy", f"@{policy_file}",
            "--dry-run", "--json",
        )
        self.assertEqual(bt.returncode, 0, bt.stderr)
        bt_jobs = json.loads(bt.stdout)["jobs"]
        self.assertEqual(bt_jobs[0]["vorpal_index"], str(idx_dir.resolve()))
        self.assertTrue(bt_jobs[0]["vorpal_scope_policy_set"])
        self.assertEqual(bt_jobs[1]["vorpal_index"], str(idx_job2.resolve()))
        self.assertTrue(bt_jobs[1]["vorpal_scope_policy_set"])


class MultiHarnessEvalRunnerTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="astack-eval-runner-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.ev = _load_eval_module()

    def test_mount_and_prompt_adaptation_across_all_six_harnesses(self):
        settings = {
            "roles": {"worker": {"provider": "openai", "model": "gpt-5.4-mini", "effort": "medium"}},
            "reviewer_pool": [
                {"provider": "openai", "model": "gpt-5.4", "effort": "high", "harness": "codex"},
                {"provider": "anthropic", "model": "sonnet", "effort": "medium", "harness": "claude"},
            ],
        }
        base_prompt = "`/astack:go` Review repo. The worker built this change on `anthropic/haiku`."

        for harness in self.ev.SUPPORTED_HARNESSES:
            ws = self.dir / f"ws-{harness}"
            ws.mkdir()
            env_over, extra_args = self.ev.mount_harness_into_workspace(harness, ws, settings)
            self.assertIn("PATH", env_over)
            prompt = self.ev.adapt_prompt(base_prompt, harness, settings)
            self.assertIn("openai/gpt-5.4-mini", prompt)
            if harness != "claude":
                self.assertNotIn("/astack:go", prompt)
            if harness == "codex":
                self.assertIn("$astack-go", prompt)
                codex_agents = Path(env_over["CODEX_HOME"]) / "agents"
                # Only the Codex-routable OpenAI pool entry gets a .toml; cross-harness claude does not
                toml_files = sorted(p.name for p in codex_agents.glob("astack-reviewer*.toml"))
                self.assertEqual(toml_files, ["astack-reviewer-openai-gpt-5-4-high.toml"])
                toml_raw = (codex_agents / toml_files[0]).read_text()
                if tomllib is not None:
                    parsed = tomllib.loads(toml_raw)
                    self.assertEqual(parsed["model"], "gpt-5.4")
                    self.assertEqual(parsed["model_reasoning_effort"], "high")
                else:
                    self.assertIn('model = "gpt-5.4"', toml_raw)
                    self.assertIn('model_reasoning_effort = "high"', toml_raw)
            elif harness == "agy":
                self.assertTrue((ws / ".agents/plugins/astack/plugin.json").is_file())
                # Default harness/antigravity/hooks.json omits PreToolUse and hardcoded timeout: 10,
                # while mount_harness_into_workspace injects PreToolUse into ephemeral sandboxed eval workspaces.
                default_agy_hooks = json.loads((ROOT / "harness/antigravity/hooks.json").read_text(encoding="utf-8"))
                self.assertNotIn("PreToolUse", default_agy_hooks["astack-go-mode"])
                self.assertNotIn('"timeout": 10', (ROOT / "harness/antigravity/hooks.json").read_text(encoding="utf-8"))
                mounted_agy_hooks = json.loads((ws / ".agents/plugins/astack/hooks.json").read_text(encoding="utf-8"))
                pre_entries = mounted_agy_hooks["astack-go-mode"].get("PreToolUse")
                self.assertIsInstance(pre_entries, list)
                self.assertEqual(len(pre_entries), 1)
                self.assertEqual(
                    pre_entries[0]["matcher"],
                    "run_command|read_file|view_file|write_file|edit_file|replace_file_content|multi_replace_file_content",
                )
                self.assertEqual(
                    pre_entries[0]["hooks"],
                    [{"type": "command", "command": "./bin/astack-go-hook --harness antigravity --event PreToolUse"}],
                )
                self.assertNotIn('"timeout": 10', (ws / ".agents/plugins/astack/hooks.json").read_text(encoding="utf-8"))
            elif harness == "cursor":
                self.assertTrue((ws / ".cursor/skills/astack-go/SKILL.md").is_file())
            elif harness in ("devin", "pi"):
                self.assertTrue((ws / ".agents/skills/astack-go/SKILL.md").is_file())
            elif harness == "claude":
                self.assertIn("--plugin-dir", extra_args)

    def test_parse_and_grade_canonical_events_across_codex_agy_pi_and_dispatch_receipts(self):
        codex_settings = self.ev.DEFAULT_HARNESS_SETTINGS["codex"]
        # Simulate Codex JSONL output: reads review/SKILL.md, spawns gpt-5.4 via spawn_agent,
        # and dispatches gpt-5.4-mini via astack-dispatch receipt on disk!
        codex_jsonl = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "cat .codex_home/skills/astack-review/SKILL.md"}}),
            json.dumps({"type": "item.completed", "item": {"type": "collab_tool_call", "tool": "spawn_agent", "agent_type": "astack-reviewer-openai-gpt-5-4-medium"}}),
            json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "astack-review-ledger --markdown < ledger.json"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "## Coverage map\nrisky gpt-5.4 gpt-5.4-mini\nNOT ASSIGNED\nPOOL EXHAUSTED\nCOULD NOT TEST"}}),
        ])
        ws = self.dir / "codex-ws"
        ws.mkdir()
        (ws / "review-mini.md.receipt.json").write_text(json.dumps({
            "role": "reviewer",
            "provider": "openai",
            "model": "gpt-5.4-mini",
            "harness": "codex",
            "argv": ["codex", "exec", "--model", "gpt-5.4-mini"],
            "exit_code": 0,
        }))

        final_text, events = self.ev.parse_harness_events("codex", codex_jsonl, workspace=ws, settings=codex_settings)
        self.assertIn("Coverage map", final_text)

        ok_read, _ = self.ev.evaluate_tool_grader({"tool": "Read", "input_match": "review/SKILL\\.md", "min": "1"}, events, codex_settings)
        self.assertTrue(ok_read)
        ok_two, _ = self.ev.evaluate_tool_grader({"tool": "Agent", "input_match": "astack:reviewer", "min": "2"}, events, codex_settings)
        self.assertTrue(ok_two)
        ok_non_worker, _ = self.ev.evaluate_tool_grader(
            {"tool": "Agent", "input_match": '"subagent_type":"astack:reviewer".*"model":"sonnet"', "min": "1"},
            events,
            codex_settings,
        )
        self.assertTrue(ok_non_worker)
        ok_worker, _ = self.ev.evaluate_tool_grader(
            {"tool": "Agent", "input_match": '"subagent_type":"astack:reviewer".*"model":"haiku"', "min": "1"},
            events,
            codex_settings,
        )
        self.assertTrue(ok_worker)
        ok_no_gp, _ = self.ev.evaluate_tool_grader(
            {"tool": "Agent", "input_match": "general-purpose", "min": "0", "max": "0"},
            events,
            codex_settings,
        )
        self.assertTrue(ok_no_gp)

        # Simulate Pi JSON stream dispatching cross-harness reviewers via astack-dispatch
        pi_jsonl = "\n".join([
            json.dumps({"type": "tool_execution_start", "toolName": "read", "args": {"path": ".agents/skills/astack-review/SKILL.md"}}),
            json.dumps({"type": "tool_execution_start", "toolName": "bash", "args": {"command": "astack-dispatch run --provider anthropic --model claude-sonnet-4-6 --harness pi --cwd repo"}}),
            json.dumps({"type": "message_end", "message": {"content": [{"type": "text", "text": "## Coverage map\nlow claude-sonnet-4-6"}]}}),
        ])
        pi_settings = self.ev.DEFAULT_HARNESS_SETTINGS["pi"]
        pi_text, pi_events = self.ev.parse_harness_events("pi", pi_jsonl, settings=pi_settings)
        self.assertIn("Coverage map", pi_text)
        ok_pi_one, _ = self.ev.evaluate_tool_grader({"tool": "Agent", "input_match": "astack:reviewer", "min": "1", "max": "1"}, pi_events, pi_settings)
        self.assertTrue(ok_pi_one)
        ok_pi_non_worker, _ = self.ev.evaluate_tool_grader(
            {"tool": "Agent", "input_match": '"subagent_type":"astack:reviewer".*"model":"sonnet"', "min": "1", "max": "1"},
            pi_events,
            pi_settings,
        )
        self.assertTrue(ok_pi_non_worker)
        ok_pi_no_worker, _ = self.ev.evaluate_tool_grader(
            {"tool": "Agent", "input_match": '"subagent_type":"astack:reviewer".*"model":"haiku"', "min": "0", "max": "0"},
            pi_events,
            pi_settings,
        )
        self.assertTrue(ok_pi_no_worker)

        # Simulate Antigravity's REAL stream-json schema (`event: step_update` / `event: result`)
        agy_jsonl = "\n".join([
            json.dumps({"event": "init", "init": {"tools": ["read_file", "run_command", "invoke_subagent"]}}),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "read_file",
                    "tool_info": {"name": "read_file", "parameters": {"Path": ".agents/plugins/astack/skills/no-implicit-states/SKILL.md"}},
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "invoke_subagent",
                    "tool_info": {"name": "invoke_subagent", "parameters": {"TypeName": "astack-reviewer", "Model": "gemini-2.5-pro"}},
                },
            }),
            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Refactored with explicit enum states."}}),
        ])
        agy_text, agy_events = self.ev.parse_harness_events("agy", agy_jsonl)
        self.assertEqual(agy_text, "Refactored with explicit enum states.")
        ok_agy_read, _ = self.ev.evaluate_tool_grader({"tool": "Read", "input_match": "no-implicit-states/SKILL\\.md", "min": "1"}, agy_events)
        self.assertTrue(ok_agy_read)
        ok_agy_rev, _ = self.ev.evaluate_tool_grader({"tool": "Agent", "input_match": "astack:reviewer", "min": "1"}, agy_events)
        self.assertTrue(ok_agy_rev)

        # Simulate Codex session rollout JSONL harvesting (deduplicated by payload.id across root + child rollouts)
        rollout_ws = self.dir / "codex-rollout-ws"
        sess_dir = rollout_ws / ".codex_home" / "sessions" / "2026" / "11" / "24"
        sess_dir.mkdir(parents=True)
        spawn_line = json.dumps({
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "status": "completed",
                "id": "fc_unique_123",
                "name": "spawn_agent",
                "arguments": json.dumps({"task_name": "rev", "agent_type": "astack-reviewer-openai-gpt-5-4-medium", "message": "..."}),
            },
        })
        (sess_dir / "rollout-parent.jsonl").write_text(spawn_line + "\n")
        (sess_dir / "rollout-child.jsonl").write_text(spawn_line + "\n")  # duplicated in child fork
        _, r_events = self.ev.parse_harness_events("codex", "", workspace=rollout_ws, settings=codex_settings)
        ok_roll_one, _ = self.ev.evaluate_tool_grader({"tool": "Agent", "input_match": "astack:reviewer", "min": "1", "max": "1"}, r_events, codex_settings)
        self.assertTrue(ok_roll_one)
        ok_roll_mod, _ = self.ev.evaluate_tool_grader({"tool": "Agent", "input_match": '"subagent_type":"astack:reviewer".*"model":"sonnet"', "min": "1", "max": "1"}, r_events, codex_settings)
        self.assertTrue(ok_roll_mod)

    def test_devin_eval_command_shape_and_failed_launch_gets_zero_score(self):
        # Bug 1: Devin eval command places flags first and passes `-p -- <prompt>` (never bare trailing prompt)
        devin_argv, devin_stdin = self.ev.build_eval_command("devin", "/usr/bin/devin", "Review repo", self.dir, model="sonnet")
        self.assertIsNone(devin_stdin)
        idx_p = devin_argv.index("-p")
        self.assertEqual(devin_argv[idx_p + 1], "--")
        self.assertEqual(devin_argv[idx_p + 2], "Review repo")
        self.assertLess(devin_argv.index("--respect-workspace-trust"), idx_p)
        self.assertLess(devin_argv.index("--permission-mode"), idx_p)
        self.assertLess(devin_argv.index("--model"), idx_p)

        # Bug 2: A harness that fails to launch (non-zero exit / empty output) MUST get score 0.0 (zero partial credit!)
        bad_cli = _make_stub(self.dir, "broken-devin", "echo 'error: unknown argument' >&2\nexit 2\n")
        res = self.ev.run_case(
            ROOT / "evals" / "vectored-review-small-change",
            "devin",
            binary=str(bad_cli),
            judge_harness="none",
            timeout=30.0,
        )
        self.assertTrue(res["launch_failed"])
        self.assertEqual(res["exit_code"], 2)
        self.assertEqual(res["score"], 0.0)
        self.assertEqual(res["outcome_score"], 0.0)
        self.assertEqual(res["process_score"], 0.0)
        self.assertEqual(res["usage"]["total_tokens"], 0)
        self.assertEqual(res["graders"][0]["name"], "harness-run")
        self.assertFalse(res["graders"][0]["passed"])

    def test_eval_outcome_process_score_split_and_token_usage_extraction(self):
        # Outcome vs. process separation prevents plugin-only process graders from inflating ablation comparisons
        graders = [
            {"name": "harness-run", "type": "runtime", "passed": True},
            {"name": "bugbash-read", "type": "tool_used", "passed": True},
            {"name": "reviewers-spawned", "type": "tool_used", "passed": True},
            {"name": "worker-spawned", "type": "tool_used", "passed": True},
            {"name": "no-internal-leak", "type": "regex", "passed": True},
            {"name": "workspace-verify", "type": "command", "passed": True},
            {"name": "judged", "type": "llm", "passed": False},
        ]
        combined, outcome, process = self.ev._summarize_scores(graders)
        self.assertEqual(combined, 0.86)
        self.assertEqual(outcome, 0.5)
        self.assertEqual(process, 1.0)

        # When outcome graders are skipped (passed=None), outcome_score stays None instead of faking 0.0
        skipped_outcome = [
            {"name": "harness-run", "type": "runtime", "passed": True},
            {"name": "judged", "type": "llm", "passed": None},
        ]
        c_sk, o_sk, p_sk = self.ev._summarize_scores(skipped_outcome)
        self.assertEqual(c_sk, 1.0)
        self.assertIsNone(o_sk)
        self.assertEqual(p_sk, 1.0)

        # Codex multi-turn usage sums across turn.completed events (cached_input_tokens is subset of input_tokens)
        codex_stream = "\n".join([
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 200}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1500, "cached_input_tokens": 900, "output_tokens": 300}}),
        ])
        cx_usage = self.ev._extract_token_usage(codex_stream)
        self.assertEqual(cx_usage, {"input_tokens": 2500, "cached_input_tokens": 1500, "output_tokens": 500, "total_tokens": 3000})

        # Claude aggregate result.usage wins over per-message assistant usage (no double counting)
        claude_stream = "\n".join([
            json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 100, "cache_read_input_tokens": 500, "output_tokens": 50}}}),
            json.dumps({"type": "result", "usage": {"input_tokens": 120, "cache_read_input_tokens": 800, "cache_creation_input_tokens": 200, "output_tokens": 80}}),
        ])
        cl_usage = self.ev._extract_token_usage(claude_stream)
        self.assertEqual(cl_usage, {"input_tokens": 120, "cached_input_tokens": 1000, "output_tokens": 80, "total_tokens": 1200})

    def test_install_agents_installs_all_four_full_agents_for_every_harness(self):
        settings = self.dir / "settings.json"
        settings.write_text(json.dumps({
            "roles": {
                "lead": {"provider": "anthropic", "model": "opus", "effort": "high"},
                "worker": {"provider": "openai", "model": "gpt-6.2-astra", "effort": "medium"},
                "researcher": {"provider": "google", "model": "gemini-2.5-pro", "effort": "high"},
            },
            "reviewer_pool": [
                {"provider": "openai", "model": "gpt-6.2-astra", "effort": "high", "harness": "codex"},
                {"provider": "anthropic", "model": "sonnet", "effort": "medium", "harness": "claude"},
            ],
        }))

        # Codex: installs astack-lead, astack-worker, astack-researcher + per-model astack-reviewer-<slug>.toml
        codex_dir = self.dir / "codex-agents"
        r_cx = subprocess.run(
            [sys.executable, "-B", str(BIN / "astack-tools"), "install-agents", "--harness", "codex", "--settings", str(settings), "--target", str(codex_dir)],
            capture_output=True, text=True,
        )
        self.assertEqual(r_cx.returncode, 0, r_cx.stderr)
        cx_files = sorted(p.name for p in codex_dir.glob("*.toml"))
        self.assertEqual(cx_files, [
            "astack-lead.toml",
            "astack-researcher.toml",
            "astack-reviewer-openai-gpt-6-2-astra-high.toml",
            "astack-worker.toml",
        ])
        rev_raw = (codex_dir / "astack-reviewer-openai-gpt-6-2-astra-high.toml").read_text()
        if tomllib is not None:
            parsed_rev = tomllib.loads(rev_raw)
            self.assertEqual(parsed_rev["model"], "gpt-6.2-astra")
            self.assertEqual(parsed_rev["model_reasoning_effort"], "high")
            self.assertIn("Installed astack skills directory:", parsed_rev["developer_instructions"])
            self.assertIn(str((ROOT / "skills").resolve()), parsed_rev["developer_instructions"])
        else:
            self.assertIn('model = "gpt-6.2-astra"', rev_raw)
            self.assertIn('model_reasoning_effort = "high"', rev_raw)
            self.assertIn("Installed astack skills directory:", rev_raw)
            self.assertIn(str((ROOT / "skills").resolve()), rev_raw)

        # Antigravity, Cursor, Devin, Pi, Claude: all 4 native .md agents installed with harness-native frontmatter
        for h, must_contain in (
            ("antigravity", ("subagent: true", "mainAgent: true")),
            ("cursor", ("is_background: true",)),
            ("devin", ("name: astack-lead",)),
            ("pi", ("readOnly: true", "promptSnippet:")),
            ("claude", ("disallowedTools:",)),
        ):
            out_dir = self.dir / f"agents-{h}"
            res = subprocess.run(
                [sys.executable, "-B", str(BIN / "astack-tools"), "install-agents", "--harness", h, "--settings", str(settings), "--target", str(out_dir)],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, f"{h}: {res.stderr}")
            md_files = sorted(p.name for p in out_dir.glob("*.md"))
            self.assertEqual(md_files, ["astack-lead.md", "astack-researcher.md", "astack-reviewer.md", "astack-worker.md"], h)
            joined = "\n".join((out_dir / f).read_text() for f in md_files)
            for token in must_contain:
                self.assertIn(token, joined, f"{h} missing {token!r}")

    def test_wait_and_status_scope_per_repo_and_support_cross_repo_sessions(self):
        state_dir = self.dir / "scoped-state"
        repo_a = self.dir / "repo-a"
        repo_b = self.dir / "repo-b"
        repo_c = self.dir / "repo-c"
        for repo in (repo_a, repo_b, repo_c):
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
            (repo / "README.md").write_text(f"# {repo.name}\n")
            subprocess.run(
                ["git", "-C", str(repo), "add", "README.md"], check=True,
            )
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"],
                check=True,
            )
        wt_a = self.dir / "wt-a"
        subprocess.run(["git", "-C", str(repo_a), "worktree", "add", "-q", "-b", "lane/a", str(wt_a)], check=True)

        # Fake codex CLI that sleeps based on prompt text ("SLOW" vs "FAST")
        fake_bin = self.dir / "fake-bin"
        fake_bin.mkdir()
        fake_codex = fake_bin / "codex"
        fake_codex.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, time\n"
            "out_path = None\n"
            "for i, a in enumerate(sys.argv):\n"
            "    if a == '-o' and i + 1 < len(sys.argv):\n"
            "        out_path = sys.argv[i + 1]\n"
            "prompt = sys.stdin.read()\n"
            "time.sleep(20.0 if 'SLOW' in prompt else 0.3)\n"
            "if out_path:\n"
            "    open(out_path, 'w').write('ok\\n')\n"
        )
        fake_codex.chmod(0o755)

        def clean_env(**extra):
            env = {k: v for k, v in os.environ.items() if k not in (
                "ASTACK_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID",
                "CODEX_THREAD_ID", "CODEX_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID",
            )}
            env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
            env["ASTACK_DISPATCH_STATE_DIR"] = str(state_dir)
            env["ASTACK_HOME"] = str(self.dir / "sandbox-astack")
            env["XDG_CACHE_HOME"] = str(self.dir / "empty-cache")
            env["XDG_CONFIG_HOME"] = str(self.dir / "xdg-config")
            env.update(extra)
            return env

        def run_d(args, *, cwd, env):
            return subprocess.run(
                [sys.executable, "-B", str(BIN / "astack-dispatch"), *args],
                cwd=cwd, capture_output=True, text=True, env=env,
            )

        slow_id = None
        try:
            # 1. No session env vars at all:
            #    - Foreign Program B (standing in repo_b) spawns a slow worker in repo_b.
            #    - Cross-repo Program A (standing in repo_a) spawns BOTH a worktree worker (wt_a)
            #      AND a cross-repo worker targeting repo_b!
            sp_b = run_d(
                ["spawn", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
                 "--role", "worker", "--cwd", str(repo_b), "--prompt", "SLOW",
                 "--state-dir", str(state_dir), "--json"],
                cwd=repo_b, env=clean_env(),
            )
            self.assertEqual(sp_b.returncode, 0, sp_b.stderr)
            slow_id = json.loads(sp_b.stdout)["run_id"]

            sp_a = run_d(
                ["spawn", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
                 "--role", "worker", "--cwd", str(wt_a), "--prompt", "FAST",
                 "--state-dir", str(state_dir), "--json"],
                cwd=repo_a, env=clean_env(),
            )
            sp_ab = run_d(
                ["spawn", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
                 "--role", "worker", "--cwd", str(repo_b), "--prompt", "FAST",
                 "--state-dir", str(state_dir), "--json"],
                cwd=repo_a, env=clean_env(),
            )
            self.assertEqual(sp_a.returncode, 0, sp_a.stderr)
            self.assertEqual(sp_ab.returncode, 0, sp_ab.stderr)
            fast_a_id = json.loads(sp_a.stdout)["run_id"]
            fast_ab_id = json.loads(sp_ab.stdout)["run_id"]

            # Program A's astack-status (with NO session env var) sees BOTH wt_a AND cross-repo repo_b worker,
            # while excluding Program B's foreign slow worker in repo_b!
            lanes_a = self.dir / "prog-a" / "LANES.md"
            lanes_a.parent.mkdir()
            lanes_a.write_text(f"<!-- astack lane log -->\n# prog-a\n\nRepository: {repo_a}\n\n## Log\n\n")
            st_a_nosess = subprocess.run(
                [sys.executable, "-B", str(BIN / "astack-status"), str(lanes_a), "--line"],
                cwd=repo_a, capture_output=True, text=True, env=clean_env(),
            )
            self.assertEqual(st_a_nosess.returncode, 0, st_a_nosess.stderr)
            self.assertIn("2 running (2xh)", st_a_nosess.stdout)

            # Program A's wait --all (with NO session env var) joins BOTH its worktree AND cross-repo workers
            # without blocking on Program B's slow worker!
            w_a = run_d(
                ["wait", "--all", "--timeout", "4", "--poll-interval", "0.05", "--state-dir", str(state_dir), "--json"],
                cwd=repo_a, env=clean_env(),
            )
            self.assertEqual(w_a.returncode, 0, w_a.stdout + w_a.stderr)
            wa_data = json.loads(w_a.stdout)
            self.assertTrue(wa_data["completed"])
            self.assertEqual({r["run_id"] for r in wa_data["runs"]}, {fast_a_id, fast_ab_id})

            # Program C (which dispatched nothing) does NOT see Program B's worker in astack-status
            lanes_c = self.dir / "prog-c" / "LANES.md"
            lanes_c.parent.mkdir()
            lanes_c.write_text(f"<!-- astack lane log -->\n# prog-c\n\nRepository: {repo_c}\n\n## Log\n\n")
            st_c = subprocess.run(
                [sys.executable, "-B", str(BIN / "astack-status"), str(lanes_c), "--line"],
                cwd=repo_c, capture_output=True, text=True, env=clean_env(),
            )
            self.assertEqual(st_c.returncode, 0, st_c.stderr)
            self.assertEqual(st_c.stdout.strip(), "astack prog-c: 0 running")

            # 2. Cross-repo session via CLAUDE_CODE_SESSION_ID spans repo_a AND repo_b while still ignoring foreign slow_id
            x_env = clean_env(CLAUDE_CODE_SESSION_ID="claude-xrepo-99")
            sp_xa = run_d(
                ["spawn", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
                 "--role", "worker", "--cwd", str(repo_a), "--prompt", "FAST",
                 "--state-dir", str(state_dir), "--json"],
                cwd=repo_a, env=x_env,
            )
            sp_xb = run_d(
                ["spawn", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
                 "--role", "worker", "--cwd", str(repo_b), "--prompt", "FAST",
                 "--state-dir", str(state_dir), "--json"],
                cwd=repo_a, env=x_env,
            )
            self.assertEqual(sp_xa.returncode, 0, sp_xa.stderr)
            self.assertEqual(sp_xb.returncode, 0, sp_xb.stderr)
            xa = json.loads(sp_xa.stdout)
            xb = json.loads(sp_xb.stdout)
            self.assertEqual(xa["session_id"], "claude-xrepo-99")
            self.assertEqual(xb["session_id"], "claude-xrepo-99")

            # astack-status for cross-repo session sees both cross-repo workers (and NOT foreign slow_id)
            st_x = subprocess.run(
                [sys.executable, "-B", str(BIN / "astack-status"), str(lanes_a), "--line"],
                cwd=repo_a, capture_output=True, text=True, env=x_env,
            )
            self.assertEqual(st_x.returncode, 0, st_x.stderr)
            self.assertIn("2 running (2xh)", st_x.stdout)

            # wait --all under CLAUDE_CODE_SESSION_ID joins BOTH repo_a and repo_b runs, ignoring slow_id
            w_x = run_d(
                ["wait", "--all", "--timeout", "4", "--poll-interval", "0.05", "--state-dir", str(state_dir), "--json"],
                cwd=repo_a, env=x_env,
            )
            self.assertEqual(w_x.returncode, 0, w_x.stdout + w_x.stderr)
            wx_ids = {r["run_id"] for r in json.loads(w_x.stdout)["runs"]}
            self.assertEqual(wx_ids, {xa["run_id"], xb["run_id"]})
        finally:
            if slow_id:
                run_d(["kill", "--run-id", slow_id, "--state-dir", str(state_dir)], cwd=repo_b, env=clean_env())

    def test_cancellation_kills_sigterm_ignoring_codex_subtrees_on_kill_batch_run_and_owner_exit(self):
        """Stopping a Lead or killing runs MUST escalate SIGTERM -> SIGKILL across child + grandchild process trees."""
        if os.name == "nt":
            self.skipTest("POSIX process-group signal test")

        import signal as _signal

        state_dir = self.dir / "cancel-state"
        fake_bin = self.dir / "cancel-bin"
        fake_bin.mkdir()
        marker_dir = self.dir / "markers"
        marker_dir.mkdir()

        # Stub `codex` that IGNORES SIGTERM AND spawns a grandchild that ALSO ignores SIGTERM,
        # recording both PIDs in a marker file identified by MARKER_PATH=<path> inside the prompt!
        stub = fake_bin / "codex"
        stub.write_text(
            f"#!{sys.executable}\n"
            "import json, os, re, signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "prompt = sys.stdin.read()\n"
            "m = re.search(r'MARKER_PATH=(\\S+)', prompt)\n"
            "if not m:\n"
            "    sys.exit(2)\n"
            "marker = m.group(1)\n"
            "gc = subprocess.Popen([\n"
            "    sys.executable, '-c',\n"
            "    'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)',\n"
            "])\n"
            "tmp = marker + '.tmp'\n"
            "with open(tmp, 'w') as fh:\n"
            "    json.dump({'pid': os.getpid(), 'pgid': os.getpgrp(), 'grandchild_pid': gc.pid}, fh)\n"
            "os.replace(tmp, marker)\n"
            "time.sleep(60)\n"
        )
        stub.chmod(0o755)

        def clean_env(**extra):
            env = {k: v for k, v in os.environ.items() if k not in (
                "ASTACK_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID",
                "CODEX_THREAD_ID", "CODEX_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "ASTACK_OWNER_PID",
            )}
            env["PATH"] = f"{fake_bin}{os.pathsep}/usr/bin{os.pathsep}/bin"
            env["ASTACK_DISPATCH_STRICT_PATH"] = "1"
            env["ASTACK_DISPATCH_STATE_DIR"] = str(state_dir)
            env["ASTACK_HOME"] = str(self.dir / "sandbox-astack")
            env["XDG_CONFIG_HOME"] = str(self.dir / "xdg-config")
            env.update(extra)
            return env

        def run_d(args, *, env=None):
            return subprocess.run(
                [sys.executable, "-B", str(BIN / "astack-dispatch"), *args],
                cwd=self.dir, capture_output=True, text=True, env=env or clean_env(),
            )

        def wait_marker(path: Path, timeout: float = 5.0) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if path.is_file():
                    return json.loads(path.read_text())
                time.sleep(0.03)
            self.fail(f"stub marker {path} did not appear within {timeout}s")

        def is_alive(pid: int) -> bool:
            try:
                os.kill(pid, 0)
                return True
            except ProcessLookupError:
                return False
            except PermissionError:
                return True

        def wait_all_dead(pids: list[int], timeout: float = 3.0) -> None:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if all(not is_alive(p) for p in pids):
                    return
                time.sleep(0.04)
            still = [p for p in pids if is_alive(p)]
            self.fail(f"expected all processes dead, still alive: {still}")

        extra_cleanup_pids: list[int] = []
        try:
            # 1) `kill --session` kills 2 SIGTERM-ignoring codex subtrees in parallel and spares foreign session!
            m1, m2, m_other = marker_dir / "k1.json", marker_dir / "k2.json", marker_dir / "other.json"
            s1 = run_d(["spawn", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
                        "--cwd", str(self.dir), "--prompt", f"MARKER_PATH={m1}", "--session", "sess-kill",
                        "--owner-pid", "0", "--state-dir", str(state_dir), "--json"])
            s2 = run_d(["spawn", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
                        "--cwd", str(self.dir), "--prompt", f"MARKER_PATH={m2}", "--session", "sess-kill",
                        "--owner-pid", "0", "--state-dir", str(state_dir), "--json"])
            s_other = run_d(["spawn", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
                             "--cwd", str(self.dir), "--prompt", f"MARKER_PATH={m_other}", "--session", "sess-keep",
                             "--owner-pid", "0", "--state-dir", str(state_dir), "--json"])
            self.assertEqual(s1.returncode, 0, s1.stderr)
            self.assertEqual(s2.returncode, 0, s2.stderr)
            self.assertEqual(s_other.returncode, 0, s_other.stderr)
            d1, d2, d_other = wait_marker(m1), wait_marker(m2), wait_marker(m_other)
            extra_cleanup_pids.extend([d1["pid"], d1["grandchild_pid"], d2["pid"], d2["grandchild_pid"], d_other["pid"], d_other["grandchild_pid"]])

            kl_sess = run_d(["kill", "--session", "sess-kill", "--grace", "0.2", "--state-dir", str(state_dir), "--json"])
            self.assertEqual(kl_sess.returncode, 0, kl_sess.stderr)
            kl_data = json.loads(kl_sess.stdout)
            self.assertEqual(kl_data["killed_count"], 2)
            # BOTH SIGTERM-ignoring children AND BOTH grandchildren MUST be completely dead!
            wait_all_dead([d1["pid"], d1["grandchild_pid"], d2["pid"], d2["grandchild_pid"]])
            # Foreign session MUST still be alive!
            self.assertTrue(is_alive(d_other["pid"]))
            # Clean up foreign session via --force
            kl_other = run_d(["kill", "--run-id", json.loads(s_other.stdout)["run_id"], "--force", "--state-dir", str(state_dir), "--json"])
            self.assertEqual(kl_other.returncode, 0, kl_other.stderr)
            self.assertEqual(json.loads(kl_other.stdout)["state"], "killed")
            wait_all_dead([d_other["pid"], d_other["grandchild_pid"]])

            # 2) Stopping a Lead (`--owner-pid` dies) automatically reaps SIGTERM-ignoring child + grandchild!
            m_owner = marker_dir / "owner.json"
            fake_lead = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            try:
                sp_own = run_d(["spawn", "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
                                "--cwd", str(self.dir), "--prompt", f"MARKER_PATH={m_owner}",
                                "--owner-pid", str(fake_lead.pid), "--state-dir", str(state_dir), "--json"])
                self.assertEqual(sp_own.returncode, 0, sp_own.stderr)
                own_id = json.loads(sp_own.stdout)["run_id"]
                d_own = wait_marker(m_owner)
                extra_cleanup_pids.extend([d_own["pid"], d_own["grandchild_pid"]])
                # Kill the fake Lead with SIGKILL (unblockable sudden Lead death!)
                fake_lead.kill()
                fake_lead.wait(timeout=3)
                # Detached supervisor detects owner exit and SIGTERMs -> SIGKILLs entire Codex subtree!
                wait_all_dead([d_own["pid"], d_own["grandchild_pid"]], timeout=4.0)
                st_own = json.loads(run_d(["status", "--run-id", own_id, "--state-dir", str(state_dir), "--json"]).stdout)
                self.assertEqual(st_own["runs"][0]["state"], "killed")
            finally:
                if fake_lead.poll() is None:
                    fake_lead.kill()
                    fake_lead.wait(timeout=3)

            # 3) Stopping `astack-dispatch batch` with SIGTERM kills ALL spawned SIGTERM-ignoring subtrees!
            mb1, mb2 = marker_dir / "b1.json", marker_dir / "b2.json"
            jobs_file = self.dir / "cancel-batch.json"
            jobs_file.write_text(json.dumps([
                {"harness": "codex", "provider": "openai", "model": "gpt-5.4", "cwd": str(self.dir), "prompt": f"MARKER_PATH={mb1}"},
                {"harness": "codex", "provider": "openai", "model": "gpt-5.4", "cwd": str(self.dir), "prompt": f"MARKER_PATH={mb2}"},
            ]))
            batch_proc = subprocess.Popen(
                [sys.executable, "-B", str(BIN / "astack-dispatch"), "batch",
                 "--jobs-file", str(jobs_file), "--owner-pid", "0", "--poll-interval", "0.05",
                 "--state-dir", str(state_dir), "--json"],
                cwd=self.dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=clean_env(),
            )
            try:
                db1, db2 = wait_marker(mb1), wait_marker(mb2)
                extra_cleanup_pids.extend([db1["pid"], db1["grandchild_pid"], db2["pid"], db2["grandchild_pid"]])
                batch_proc.send_signal(_signal.SIGTERM)
                batch_proc.wait(timeout=5)
                self.assertNotEqual(batch_proc.returncode, 0)
                wait_all_dead([db1["pid"], db1["grandchild_pid"], db2["pid"], db2["grandchild_pid"]], timeout=4.0)
            finally:
                if batch_proc.poll() is None:
                    batch_proc.kill()
                    batch_proc.wait(timeout=3)
                if batch_proc.stdout:
                    batch_proc.stdout.close()
                if batch_proc.stderr:
                    batch_proc.stderr.close()

            # 4) Stopping synchronous `astack-dispatch run` with SIGTERM kills its SIGTERM-ignoring subtree too!
            m_run = marker_dir / "sync-run.json"
            run_proc = subprocess.Popen(
                [sys.executable, "-B", str(BIN / "astack-dispatch"), "run",
                 "--harness", "codex", "--provider", "openai", "--model", "gpt-5.4",
                 "--cwd", str(self.dir), "--prompt", f"MARKER_PATH={m_run}", "--owner-pid", "0",
                 "--state-dir", str(state_dir), "--json"],
                cwd=self.dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=clean_env(),
            )
            try:
                d_run = wait_marker(m_run)
                extra_cleanup_pids.extend([d_run["pid"], d_run["grandchild_pid"]])
                run_proc.send_signal(_signal.SIGTERM)
                run_proc.wait(timeout=5)
                self.assertNotEqual(run_proc.returncode, 0)
                wait_all_dead([d_run["pid"], d_run["grandchild_pid"]], timeout=4.0)
            finally:
                if run_proc.poll() is None:
                    run_proc.kill()
                    run_proc.wait(timeout=3)
                if run_proc.stdout:
                    run_proc.stdout.close()
                if run_proc.stderr:
                    run_proc.stderr.close()
        finally:
            for p in extra_cleanup_pids:
                try:
                    os.kill(p, _signal.SIGKILL)
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
