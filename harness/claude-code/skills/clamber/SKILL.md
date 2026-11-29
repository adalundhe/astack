---
name: clamber
description: "Climb performance and cut variance (sigma) via vectored, pooled waves and statistical gating. Use when optimizing latency, throughput, or jitter."
disable-model-invocation: true
---

# Clamber

Improve performance and tighten measured variance ($\sigma$) in bold, vectored, pooled waves. Size each rung to profiled headroom and hardware ceilings, not timid micro-tweaks. Let `astack-clamber-ledger` allocate pools and verify wins mechanically; commit verified wins and revert misses.

## Before the first wave

1. **Work, then robust, then fast.** Only optimize working code whose tests pass before and after every rung (`tests-assert-behaviour`).
2. **Read approved pools (`settings.json`):** read `worker_pool`, `researcher_pool`, `worker_minutes`, and `researcher_minutes`. Every pool strictly respects the choices set during `/astack:setup`. Run `astack-dispatch check-pool --role all` for cross-harness pools. Never dispatch outside the role's approved pool (`worker_pool` and `researcher_pool` never fall back to `reviewer_pool`). Log unreachable models in `unreachable_models` instead of substituting.
3. **Define targets and guardrails:** name the primary metric, direction, target number, secondary metric budgets (memory/RSS, allocs, p99, binary size), and exact measurement commands.
4. **Reproduce and baseline (`benchmarking`):** use realistic data sizes, state, and concurrency. Record baseline median, $\sigma$, p99/spread, 95% CI, host noise, and commands across all key metrics. Confirm the harness executes real work.
5. **Wave-0 blind pooled discovery (`researcher_pool`):** dispatch read-only `researcher_pool` models in parallel across distinct profiling lenses (CPU/off-CPU flamegraphs, hardware roofline ceiling, variance/alloc/lock jitter, prior-art algorithms via `find-it` and `research-this`). Cut **bottleneck vectors** with measured `wall_share`, `sigma_share`, `ceiling_headroom`, and disjoint `writable_paths` where possible. When **vorpal** is available, inspect hot paths before proposing optimizations. Use `graph callees`, `reachable`, and `observed` when traces are ingested. Fall back to `rg` and profiler stacks when absent.
6. **Keep an experiment log:** save `astack-clamber-ledger --markdown` scoreboards and record hypothesis, model, lever, before/after median, $\sigma$, CI, Amdahl check, parity, and kept/reverted outcome per rung.

## Each wave (vectored, pooled, $\sigma$-grounded)

Treat **cutting variance ($\sigma$)** as equal to moving the median, because jitter from allocations, GC pauses, lock convoys, or page faults caps p99 and blinds measurements.

1. **Allocate `worker_pool` by bottleneck concentration (`astack-clamber-ledger`):**
   - Pass `worker_pool`, `researcher_pool`, `unreachable_models`, baseline samples, `metric`, `guardrails`, and profiled `vectors` into `astack-clamber-ledger --settings ~/.config/astack/settings.json --receipts <clamber_dir> --json`. Omit `budget` unless the person or `settings.json` sets an explicit cap.
   - Concentrated profiles (one dominant hotspot) focus the full `worker_pool` on `#1`. Balanced profiles fan out proportionally across top disjoint bottleneck vectors.
   - Assign **orthogonal levers** across pooled models sharing a vector so models pursue distinct bold designs, not duplicate micro-tweaks:
     1. **Eliminate the work entirely** (`eliminate_work`): cut redundant passes, parses, copies, locks, or round trips.
     2. **Redesign the algorithm or data structure** (`algorithm_or_layout`): chase asymptotic wins, flat layouts, batching, indexing, or zero-copy.
     3. **Cut variance and jitter sources** (`cut_variance_jitter`): remove allocation spikes, lock contention, cache-line bouncing, or GC pauses.
     4. **Do remaining work faster** (`efficiency_scalar_or_simd`): cut cycles, allocs, page faults, or wire bytes (prove scalar before SIMD).
     5. **Move work off the hot path** (`defer_off_hot_path`): defer, precompute, amortize, or pipeline.
     6. **Parallelize cleanly** (`parallelize`): shard state, cut contention, and match hardware parallelism.
2. **Build blind candidates in parallel isolated workspaces:**
   - Dispatch assigned `worker_pool` models in parallel isolated **slates** volumes or git worktrees (`astack:worker` or `astack-dispatch spawn --settings ~/.config/astack/settings.json --role worker --vector <vec>`). Keep workers blind to peers in the same wave.
   - Give each slot a durable checkpoint (`$HOME/.astack/<project>/reviews/checkpoints/<vector>_YYYY_mm_dd_HH_MM.log`, or Windows equivalent; auto-allocated by `astack-dispatch` or via `astack-tools reviews checkpoint`). On a provider safety block, `astack-dispatch` runs one fresh defensive course-correction retry carrying that checkpoint.
   - Each rung ships **one coherent hypothesis** (a 5-line fix or a multi-file architectural redesign). Never stack *unrelated* ideas in one measurement.
   - Separate ambition from the statistical floor: aim at a major slice of profiled headroom, treating $\ge 1\sigma$ (sized for $\ge 80\%$ power per **benchmarking**) strictly as the minimum detectable effect (MDE), never an ambition cap.
   - Require unit tests and exact output parity (`never-trade-functionality`) in each worker's workspace before submission. Pass `--receipts` so `astack-clamber-ledger` transfers lost slots and surfaces `handoff_checkpoints` for replacement workers from `worker_pool`.
3. **Drain workers, benchmark quiesced, and gate mechanically:**
   - **Strictly drain all workers before timing** (`benchmarking` host-quiescence rule). Never benchmark while builds or peer workers run on the same host.
   - Run randomized alternating benchmark rounds across `base` and all passing candidate arms (`ab-test`, `benchmarking`).
   - Feed all raw run arrays into `astack-clamber-ledger --json`. Never compute Mann–Whitney U, Brown–Forsythe, Holm–Bonferroni, or Amdahl bounds in prose.
   - The ledger rejects failed parity/tests, flags any arm exceeding the Amdahl bound ($1/(1-f)$) as a suspect harness, rejects guardrail violations, and applies Holm–Bonferroni across all arms in the wave.
4. **Graft, commit in order, and re-profile:**
   - Check `graft_candidates` for losing arms that beat the winner on $\sigma$, p99, or secondary metrics. Graft worthwhile wins onto the winner, re-verify tests and benchmarks, and delete all losing variants and workspaces (`ab-test`).
   - Commit each kept winner alone with before/after median, $\sigma$, and 95% CI in the message for clean bisection. When multiple vectors win in one wave, apply in `compose_order` (largest speedup first) and re-measure the combined baseline before keeping the next vector.
   - **Re-profile after every kept wave (`reprofile_required: true`)**, because Amdahl shifts remaining shares once a bottleneck shrinks.

Run **redteam** or **review** strictly *after* benchmarking finishes.

## Finish

- **Agreed minimum attempt floor:** agree `attempt_floor` upfront or derive it from time budget and profiled headroom (`no-picked-constants`). Complete the floor unless profiles and **research-this** prove a hardware or algorithmic ceiling.
- **Break plateaus (`plateau_detected: true`):** dispatch `researcher_pool` + **swarm-hypothesis** to prototype radical new architectures across the pool.
- **Know when to stop:** stop once `target_met` and `attempt_floor_met` hold. Before claiming further gains require trading functionality, run **research-this** and **swarm-hypothesis**. Only then present the best compliant result and trade-off with numbers (**never-trade-functionality**, **decisions-in-plain-words**). Never relax the goal.

**Reply (`prove-it`):** report baseline vs. final median, $\sigma$, and 95% CI for every metric, kept/reverted rungs, experiment log, current bottleneck, and best next lead. Keep internal ledger files and model rosters internal.

Referenced skills: `vorpal` (`${CLAUDE_SKILL_DIR}/../vorpal/SKILL.md`), `slates` (`${CLAUDE_SKILL_DIR}/../slates/SKILL.md`), `benchmarking` (`${CLAUDE_SKILL_DIR}/../benchmarking/SKILL.md`), `redteam` (`${CLAUDE_SKILL_DIR}/../redteam/SKILL.md`), `review` (`${CLAUDE_SKILL_DIR}/../review/SKILL.md`), `research-this` (`${CLAUDE_SKILL_DIR}/../research-this/SKILL.md`), `swarm-hypothesis` (`${CLAUDE_SKILL_DIR}/../swarm-hypothesis/SKILL.md`), `never-trade-functionality` (`${CLAUDE_SKILL_DIR}/../never-trade-functionality/SKILL.md`), `decisions-in-plain-words` (`${CLAUDE_SKILL_DIR}/../decisions-in-plain-words/SKILL.md`). Read any cited skill file before acting when its trigger applies.

<!-- Adapts pstack's Hillclimb playbook (MIT, Copyright (c) 2026 Lauren Tan). See NOTICE.md. -->
