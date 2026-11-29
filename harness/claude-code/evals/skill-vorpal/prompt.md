---
description: "Atomic eval for vorpal: plans dual-mode CLI/MCP usage, hybrid local vs external indexing, immutable scope ceilings, parse-health and honesty-margin checks, unlinked reference verification, and clean rg/git fallback."
expected_outcome: "Reads vorpal/SKILL.md and delivers a concrete operational plan covering install-vorpal, configure-mcp (--mode projects --enroll <repo> / vorpal mcp allow <repo>), learned embeddings vs optional semantic-f16/semantic-f32, CLI --format lean vs MCP vorpal mcp --projects, <repo>/.vorpal/index (.git/info/exclude) vs $HOME/.astack/<project>/vorpal/<slug> (--external, --src for CLI impact, absolute --within for CLI graph/search, MCP impact requires <src>/.vorpal/index), MCP-only VORPAL_SCOPE_POLICY / scope.policy.json and scope(lock: true), CLI coverage / MCP health, outsideScope / MCP-only outsideScopeByDir, MCP graph mentions: true, and immediate rg/git fallback."
timeout_seconds: 360
---

`/astack:go` We want to use a local code knowledge graph (`vorpal`) for two workflows in our monorepo:
1. Fast day-to-day worker edits and single lookups inside an editable checkout, without dirtying tracked git ignore rules.
2. Read-only code reviews over a detached clone restricted to `services/billing/**`, where reviewers must verify parse completeness, detect cross-boundary callers outside `services/billing/` without leaking out-of-scope source lines, and confirm zero unlinked string or config references before removing a deprecated handler.

Write a concise operational plan covering: how to install and wire it across developer harnesses (including default embeddings vs optional neural models), when to use CLI vs persistent MCP, where each index should live and how detached clones are queried, how to lock the directory boundary as an immutable ceiling, how to verify parse health and cross-boundary impact, and what to do if the tool is not installed.
