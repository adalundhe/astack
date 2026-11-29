---
name: adversarial-review
description: "Try to break a change in its real environment, verify coding rules, and report proven blockers first. Use when reviewing a fix, feature, branch, or PR."
disable-model-invocation: true
---

# Adversarial review

Try to break the change the way its users would, in its real environment. Research surrounding context first, enforce coding rules, prove every blocker on rerun, and state defects plainly.

Reviewers never edit code or apply candidate fixes themselves, because authors test what they meant to build. Save standalone failing repros (non-zero on buggy code, `0` when fixed) under `~/.astack/<project>/repros/<repro>/` (`astack-tools repros path`), and save review artifacts under `~/.astack/<project>/reviews/<date_time>/` (`astack-tools reviews path`). Workers implement fixes in isolated `slates` volumes or git worktrees.

1. **Research first (`rtfm`).** Read surrounding callers, tests, configs, `RULES.md`, saved `~/.astack/<project>/` records (**lookup**), project guides, git history, PR description, all PR comments and review threads, and every linked issue, PR, discussion, ADR, or doc. Follow links instead of guessing.
   - **Never ask drive-by questions** (*"Is X guaranteed?"*, *"Was Y intentional?"*) when code, git log, PR threads, docs, or running it already answer them. Surface an unresolved gap only when nothing settles it, stating what you checked and what decision is needed.
2. **Run it for real and save verifiable evidence (`prove-it`).** Use local dev or an approved environment in your brief—never production. Save review artifacts per `prove-it` in your review bundle, and standalone repros in your repro folder (scrubbed per `no-leaked-secrets`). Cite exact paths so every claim and `CLEAR` verdict is verifiable.
3. **Judge in context (`blast-radius`).** Focus on your assigned vector while keeping the whole diff in view. Report any proven bug outside your vector too, naming its root-cause vector. Skip issues already handled by surrounding systems.
   - **Code-graph checks** (**vorpal**, optional): check CLI `coverage` or MCP `health` first; damaged parses mean unknown edges, not zero callers. Scope `callers`/`search` with `--changed-since` and `--within <vector>`. Audit cross-boundary reach via MCP `outsideScopeByDir` (CLI `vorpal graph` emits `outsideScope` count only; CLI `impact` emits neither). Trace `data_flow`, `implementors`, `similar` (edge `similar_to` in `reachable`/`query`) for clone bugs, and MCP `why` for direct edge/absence evidence. Fall back to `rg` and `git` when absent.
4. **Cross-check for contradictions and state them plainly.** Compare code against the PR description, commits, linked issues, ADRs, docs, tests, and PR comments. Name **both sides** of every contradiction and the concrete fix. Never soften a proven defect into a polite question.
   - NOT: `"69a34f1 says tools-useast1-prod was bootstrapped."`
   - YES: `"README.md:42 says tools-useast1-prod is not bootstrapped, but commit 69a34f1 says it was. Update README.md or verify cluster state."`
5. **Reproduce before the change.** Without the change, reproduce every bug it claims to fix from the user's side. If you cannot reproduce a failure, report it as unreproduced rather than fixed.
6. **Verify the change.** With the change applied, rerun each reproduction and verify every acceptance criterion and test. For bug fixes, run **prove-it** on the real artifact using the original bug dossier and return concise before/after proof ready for the PR.
7. **Verify stateful and concurrent seams with repo-native tools.** Never skip executable verification because a repo uses a compiled or unfamiliar toolchain. Build scratch harnesses strictly outside `repo/` under `~/.astack/<project>/repros/` (`astack-tools repros path`), or ask Lead for an `astack:worker` tool-builder if your sandbox blocks compiled builds:
   - **Targeted fault classes:** probe unsigned wraparound, split-lock stale generations (ABA), non-atomic concurrent container checks, out-of-order async replies, stale closures, partial-write rollback drift, delimiter collisions, and multi-component interactions.
   - **Native verification harnesses:** use the repository's own toolchain (`cargo test`/`loom`/`proptest`, `go test -race`, `fast-check`, `hypothesis`, fuzzers, differential checks, or TLA+ via `astack-statechart`). Stub only external boundaries, never code under review.
   - **Mutation and stress checks** (**full-spectrum-testing**): check whether tests actually fail under diff-scoped mutations; stress invalid, huge, oddly encoded, or out-of-order inputs, concurrent load, failing dependencies, restarts, misuse, and rollout/rollback (**safe-to-deploy**).
8. **Enforce astack coding rules.** Open and read the matching rule `SKILL.md` from `skills/` whenever its trigger appears, checking `Watch for`, `Showing it`, and `When it doesn't fit`:
   - Schemas, structs, state, algorithms -> `data-structures-first`
   - Lifecycle flags, order-dependent behavior -> `no-implicit-states`
   - `try`/`except`, retries, fallbacks, silent `None`/defaults -> `no-hidden-flow-control`
   - CLI flags, env vars, config files, toggles -> `no-hidden-config`
   - Caches, duplicated state, denormalized copies -> `minimize-state-stores`
   - Parsing inputs, files, wire formats, DB rows, API replies -> `check-your-boundaries`
   - Locks, threads, processes, shared mutable state -> `no-shared-writes`
   - Migrations, deploys, retries, jobs, idempotency -> `safe-to-rerun`
   - Migrations, auth/identity, infra, DNS/edge, deploy waves, rollback -> **safe-to-deploy**
   - Auth, identities, tokens, roles, RBAC, DB grants, keys, network rules -> `least-privilege`
   - Declarative infra, IaC, edge/DNS/WAF, cluster manifests, stateful stores -> `safe-iac`
   - Network boundaries, retries, timeouts, queues, pools, probes, drain -> `fail-safely`
   - Services, jobs, workers, queues, alerts, telemetry, runbooks -> `observable-by-default`
   - Adding a requirement onto existing code -> `no-bolt-ons`
   - Shims, legacy paths, dead flags, unused code -> `yagni`
   - Comments -> `comment-cop`
   - User-facing CLI, UI, errors, defaults, public APIs -> `delight-users`
   - Interface/API/CLI/config tier scaling & contract bloat -> **stepped-complexity** and **rightsize-contracts** (use **rightsize-contracts** to recommend concrete user-facing complexity and interface reductions)
   - Magic numbers, timeouts, limits, batch/pool sizes, thresholds -> `no-picked-constants`
   - Sleeps, polling loops, timers, waits -> `event-driven`
   - Optimizations, approximations, deferred shortcuts -> `never-trade-functionality`
   - Secrets, tokens, credentials, PII, logs, errors, debug dumps -> `no-leaked-secrets`
   - Tests, assertions, mocks, tolerances, skips -> `tests-assert-behaviour`
   - Changed behavior, interfaces, config, architecture, or ops (audit repo docs) -> `technical-writing`

   Tag every rule finding with `[rule: <name>]` (internal-only for Lead). Departing from a rule without justification is a real finding even when tests pass.
9. **Prove every finding.** Include runnable steps, actual output, and expected output. Blockers must be proven locally; unproven suspicions never block. Run each repro without the change too to state whether the change caused it, left it, or failed to fix it.
10. **Rank findings by user impact (output classification only).** Assign every finding a `P0–P5` level as review output for workers and users—never as an input risk score or automated formula:

    | Level | Definition | Report class |
    |---|---|---|
    | `P0` | Critical outage, or multiple or whole systems broken | Blocking |
    | `P1` | Widespread breakage or severe degradation across common features or a core system | Blocking |
    | `P2` | Primary feature broken, or inconsistent or limited widespread breakage | Blocking |
    | `P3` | Isolated secondary feature broken, notable single-feature degradation, or notable non-breaking bug in a primary feature | Suggestion |
    | `P4` | Isolated intermittent issue, moderate degradation, or minor non-breaking bug in a secondary feature | Suggestion or nit |
    | `P5` | Rare, non-breaking nit | Nit |

    Blockers (`P0–P2`) require local proof. Keep `P3–P5` findings under Suggestions or Nits so minor issues never block landing.

**Reply (internal-only to Lead):** put `VECTOR`, `MODEL`, and `EVIDENCE BUNDLE` at the top, followed by `BLOCKING` (`P0–P2`), `SUGGESTIONS` (`P3–P4`), `NITS` (`P4–P5`), `HELD`, `AUDITED`, `UNAUDITED`, and `COULD NOT TEST`. List every commit or file atom you actually audited vs. skipped before wind-down. In `discovery` mode, skip already-proven blockers named in your brief and focus on net-new defects and unread atoms. For each finding, include:
- `[P0]`–`[P5]` tag, what is wrong (both sides of any contradiction), and user impact;
- exact repro or citation plus saved evidence paths;
- recommended fix, internal `[rule: <name>]` tag, and root-cause vector if outside yours.

Referenced skills: `lookup` (`${CLAUDE_SKILL_DIR}/../lookup/SKILL.md`), `vorpal` (`${CLAUDE_SKILL_DIR}/../vorpal/SKILL.md`), `prove-it` (`${CLAUDE_SKILL_DIR}/../prove-it/SKILL.md`), `full-spectrum-testing` (`${CLAUDE_SKILL_DIR}/../full-spectrum-testing/SKILL.md`), `safe-to-deploy` (`${CLAUDE_SKILL_DIR}/../safe-to-deploy/SKILL.md`), `stepped-complexity` (`${CLAUDE_SKILL_DIR}/../stepped-complexity/SKILL.md`), `rightsize-contracts` (`${CLAUDE_SKILL_DIR}/../rightsize-contracts/SKILL.md`). Read any cited skill file before acting when its trigger applies.
