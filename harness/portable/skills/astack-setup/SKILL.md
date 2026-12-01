---
name: astack-setup
description: "Configure role models, reviewer_pool, autonomy, timers, ~/.astack, PATH, Vorpal, and Python stack. Use for /astack-setup."
disable-model-invocation: true
---

# Setup

Configure role models, `reviewer_pool`, **autonomy**, role timers, CLI `PATH` links, optional **vorpal**, and automation runtime. Settings live in `~/.config/astack/settings.json` (or `$XDG_CONFIG_HOME/astack/settings.json`).

**Stay fast and in setup mode:**

- Never read repo source files, run `git diff`/`git status`, run `--dry-run` pre-checks, or edit repo files, because setup should finish in seconds.
- If a helper script fails, note it in one line and move straight to Step 2.

1. **Read current state (one command).**
   - Read `settings.json` if present. Defaults: `worker_minutes: 60`, `reviewer_minutes: 30`, `researcher_minutes: 30`, `wind_down_minutes: 5`, `check_in_minutes: 5`, session defaults for `roles`, empty `reviewer_pool`, `autonomy.mode: "supervised"`, and `automation.mode: "agentic-only"`. Note any retired `roles.reviewer` for conversion into `reviewer_pool` in Step 4.
   - Locate `astack-tools` (`PATH`, `~/.local/bin/astack-tools`, `../../bin/astack-tools`, or installed plugin roots) and run `astack-tools doctor --json`. Note: `doctor --json` exits `1` when the optional Python stack isn't installed—still parse its JSON stdout for OS/arch, `~/.astack`, detected harnesses, Claude `Skill` permission, `PATH`, `uv`, Python `>=3.11`, and venv packages. Check `doctor`'s offline `tls` block for warnings. Surface TLS setup only when warnings appear or the user mentions a corporate proxy.
   - If a skills-only loader omitted `bin/`, probe installed harnesses (`claude`, `codex`, `agy`, `antigravity`, `gemini`, `cursor-agent`, `agent`, `cursor`, `devin`, `pi`) and `uv` in one command. Offer to bootstrap `bin/astack-*` into `~/.local/bin` in Round 2.
2. **Ask**, showing current values first (using your host's question tool or directly in your reply):
   Ask all choices up front in **two clean rounds** before writing files or installing packages. Never pick values on the person's behalf or assume a single vendor.
   - **Round 1 — Agent roles and approved model pools (`worker_pool`, `researcher_pool`, `reviewer_pool`):**
     - Ask `lead`, `worker` / `worker_pool`, `researcher` / `researcher_pool`, and `reviewer_pool` together. Build choices from detected harnesses (`claude`, `codex`, `agy`, `gemini`, `cursor`, `devin`, `pi`, or custom CLI) plus **Inherit session** and custom entries. Users may mix providers freely across roles.
     - For `reviewer_pool`, `worker_pool`, and `researcher_pool`, ask which `{provider, model, effort, harness?}` entries are approved per role. **Tell the person explicitly that each pool decides which vendors/providers see their code.** All pools strictly respect these setup choices and never cross-fall-back. Propose 4–5 diverse models for `reviewer_pool`, plus optional `worker_pool` and `researcher_pool` entries for `clamber` and `swarm-hypothesis`. Omit estimator math.
   - **Round 2 — Autonomy grant, timing, CLI `PATH`, and automation runtime:**
     1. **Autonomy grant (`autonomy`):** choose **`supervised`** (default) vs. **`unattended`** vs. custom `allow`/`deny`. Read-only and dry-run probes are always allowed. Show the default `unattended` `allow` and `deny` lists from Step 4 and let the person toggle any entry.
     2. **Timing:** hard limits for `worker_minutes`, `reviewer_minutes`, `researcher_minutes`, `wind_down_minutes`, and `check_in_minutes` (defaults `60 / 30 / 30 / 5 / 5`).
     3. **CLI `PATH` links (skip if already on `PATH`):** install `astack-*` launchers into `~/.local/bin` (updates never break them), copy them, bootstrap `bin/astack-*` if omitted, or skip.
     4. **`claude` `Skill` permission (only if `claude` is detected and `doctor` shows `Skill` blocked/missing):** ask whether to run `astack-tools enable-claude-skills`.
     5. **Automation stack:** choose **Pure-agentic (`agentic-only`)** vs. **Python stack via `uv`** (`core`, `standard`, or `all`, plus optional extra modules or `--from-github`).
     6. **Venv & Python (only if Python stack is chosen):** default isolated `uv` venv (`~/.local/share/astack/venv` or `%LOCALAPPDATA%\astack\venv`) with Python `>=3.11`, or a custom path/spec.
     7. **Vorpal code graph (optional):** choose binary, embeddings, encoder, and MCP wiring.
        - **Binary:** install or upgrade latest release (`astack-tools install-vorpal`), use existing (`>= 0.11.0`), or skip (`rg`/`git` fallback).
        - **Semantic tier (when enabled):** default `learned` (corpus-trained static embeddings, 0 MB download) or `lexical`.
        - **Neural encoder (optional when enabled):** `none` (default), `semantic-f16` (~274 MB), or `semantic-f32` (~547 MB) via `vorpal enable`.
        - **MCP wiring (when enabled):** choose `--mode <projects|per-repo|cli-only>` (optional `--harness <name>`) via `astack-tools vorpal configure-mcp`. Multi-project `--projects` fails on startup with zero enrolled repos; pass `--enroll <path>` or run `vorpal mcp allow <path>`. Use `--mode per-repo --repo <path>` to pin one repo. Supports `claude`, `codex`, `cursor`/`cursor-agent`, `antigravity`/`agy`, `gemini`, `devin`, and `pi`.
     8. **Corporate TLS / Zscaler (only on `doctor` `tls` warnings or user request):** skip on normal networks. Configure `extra_ca_certs`, `ca_bundle`, `strict_x509`, or `use_system_trust_store` only when behind an intercepting proxy.
3. **Validate.** Require positive integers (`wind_down_minutes < min(worker_minutes, reviewer_minutes, researcher_minutes)`), non-empty `provider`/`model` strings on explicit entries, disjoint `autonomy.allow`/`deny`, and a valid automation choice. Re-ask only what is invalid.
4. **Write `settings.json` and initialize `~/.astack`.**
   Create parent directories if needed and omit fields left on session default. Convert any retired `roles.reviewer` entry into `reviewer_pool` and remove `roles.reviewer`:

   ```json
   {
     "worker_minutes": 60,
     "reviewer_minutes": 30,
     "researcher_minutes": 30,
     "wind_down_minutes": 5,
     "check_in_minutes": 5,
     "roles": {
       "lead": {"provider": "<provider>", "model": "<model>", "effort": "<effort>"},
       "worker": {"provider": "<provider>", "model": "<model>", "effort": "<effort>"},
       "researcher": {"provider": "<provider>", "model": "<model>", "effort": "<effort>"}
     },
     "worker_pool": [
       {"provider": "<provider-1>", "model": "<model-1>", "effort": "<effort-1>"},
       {"provider": "<provider-2>", "model": "<model-2>", "effort": "<effort-2>"}
     ],
     "researcher_pool": [
       {"provider": "<provider-1>", "model": "<model-1>", "effort": "<effort-1>"}
     ],
     "reviewer_pool": [
       {"provider": "<provider-1>", "model": "<model-1>", "effort": "<effort-1>"},
       {"provider": "<provider-2>", "model": "<model-2>", "effort": "<effort-2>"}
     ],
     "autonomy": {
       "mode": "<supervised|unattended>",
       "allow": [
         "local_worktrees_and_experiments",
         "out_of_dir_work",
         "user_space_tool_install",
         "feature_branch_push",
         "feature_branch_rebase_force_with_lease",
         "open_and_update_pr",
         "watch_pr_and_fix_ci",
         "post_audited_pr_replies"
       ],
       "deny": [
         "merge_pr",
         "push_protected_branch",
         "close_or_delete_others_pr",
         "prod_deploy_or_destructive_migration",
         "spend_money_or_billing_changes",
         "publish_external_release",
         "weaken_verification_gates"
       ]
     },
     "automation": {
       "mode": "<agentic-only|python-stack>",
       "profile": "<core|standard|all>",
       "venv": "<~/.local/share/astack/venv>"
     },
     "vorpal": {
       "enabled": true,
       "binary": "~/.local/bin/vorpal",
       "mcp_mode": "projects",
       "mcp_profile": "full",
       "semantic_tier": "learned",
       "neural_encoder": "none"
     },
     "tls": {
       "ca_bundle": "/path/to/full-ca-bundle.pem",
       "extra_ca_certs": "/path/to/zscaler-root.pem",
       "strict_x509": true,
       "use_system_trust_store": true
     }
   }
   ```

   For the defaults: under `supervised`, set `"mode": "supervised"` and `"allow": []` (keeping `"deny"`). Under `agentic-only`, write `"automation": {"mode": "agentic-only"}` and omit `"profile"`/`"venv"`. When Vorpal is skipped, write `"vorpal": {"enabled": false}`.

   Omit `"tls"` unless behind a corporate TLS proxy. `extra_ca_certs` (path or list; `ASTACK_EXTRA_CA_CERTS`) appends proxy roots without breaking public hosts. `ca_bundle` (`ASTACK_CA_BUNDLE`) replaces the base CA store. Set `"strict_x509": false` (or `ASTACK_TLS_STRICT=0`) if a proxy CA fails Python 3.13+ strict checks. Full chain, signature, expiry, and hostname checks stay enforced—there is no `--insecure` bypass. `use_system_trust_store` defaults to `true` and uses `truststore` automatically when installed on Python 3.10+.

   Initialize `~/.astack` (`$HOME/.astack` on macOS/Linux; `%USERPROFILE%\.astack` on Windows) with `<astack-tools> init-home`. If `astack-tools` is absent, create `$HOME/.astack` (`0700` on POSIX) or `%USERPROFILE%\.astack` directly—never store lessons inside a git repo.
5. **Install the agents and verify reachability.** Run `astack-tools install-agents --harness all` (or `--harness antigravity` / `devin` / `pi` / `cursor` / `codex`) to install all four native agents (`astack-lead`, `astack-worker`, `astack-reviewer`, `astack-researcher`). Check every approved `reviewer_pool` model with `astack-dispatch check-pool` (passing `--host agy` / `cursor` / `devin` / `pi` as applicable). Native models dispatch via `agents/astack-reviewer.md`, and cross-harness models (`claude`, `codex`, `agy`, `cursor-agent`/`agent`, `devin`, `pi`, `gemini`, custom CLI) dispatch via `astack-dispatch`. Report any unreachable model instead of letting `review` substitute another.
   - If the person chose `PATH` links, run `<astack-tools> link-bin` (or `--copy`) before Step 6.
   - If `bin/` was omitted and they chose bootstrap, download the `adalundhe/astack` tarball into a temp dir, copy `bin/astack-*` and `lib/` into `~/.local/bin` (`_astack_lib/`), then run `astack-dispatch check-pool`.
   - If they enabled `claude` `Skill` permissions, run `<astack-tools> enable-claude-skills`.
   - If Vorpal is enabled, run `<astack-tools> install-vorpal` (add `--enable-encoder <semantic-f16|semantic-f32>` if chosen). Then wire MCP via `<astack-tools> vorpal configure-mcp --mode projects --enroll <repo>` (or `vorpal mcp allow <repo>` per repo), `--mode per-repo --repo <repo>`, or `--mode cli-only`, adding `--harness <name>` as chosen.
6. **Provision the `uv` Python environment (only if chosen).**
   - If `uv` is missing, ask before installing `uv` or use an existing Python `>=3.11` via `--python`.
   - Run `<astack-tools> install --profile <choice>` (with `--modules`, `--venv`, `--python`, or `--from-github` as chosen). If `astack-tools` is absent, run `uv python find '>=3.11'`, `uv venv`, and `uv pip install` directly.
   - Show how to run the venv (`astack-tools python <script.py>`, `astack-tools werkflow ...`, or `astack-tools env`).
7. **Confirm** in one short summary: saved roles, `worker_pool`, `researcher_pool`, `reviewer_pool`, autonomy, timing, settings path, `~/.astack`, `PATH` links, Vorpal, and automation. Note unreachable models via `astack-dispatch check-pool --role all`. Changes apply on the next run.

Referenced skills: `vorpal` (`../vorpal/SKILL.md`). Read any cited skill file before acting when its trigger applies.
