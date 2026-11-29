---
type: llm
---

Evaluate the operational plan against `vorpal`.

PASS if all of these hold:
- Covers installation (`astack-tools install-vorpal`) and multi-harness MCP wiring (`astack-tools vorpal configure-mcp`, enrolling at least one repo via `--enroll <path>` or `vorpal mcp allow <path>` for `--mode projects` since `vorpal mcp --projects` fails with zero enrolled repos), defaulting to `learned` embeddings (with optional `semantic-f16`/`semantic-f32` neural encoders).
- Separates CLI `--format lean` for single lookups from persistent MCP (`vorpal mcp --projects`) for multi-hop/scoped exploration, and specifies immediate `rg`/`git` fallback when `vorpal` is absent or broken.
- Uses the hybrid index layout: `<repo>/.vorpal/index` excluded via `.git/info/exclude` (never tracked `.gitignore`) for editable trees, and `$HOME/.astack/<project>/vorpal/<slug>` (`astack-tools vorpal index --external`) for read-only detached clones—noting that CLI `vorpal graph impact` uses `--src <clone>` and ignores `--within`, absolute `--within` applies to CLI `graph callers/refs/.../dead` and `search`, and MCP `impact` requires `<src>/.vorpal/index`.
- Enforces immutable scope boundaries via MCP-only `VORPAL_SCOPE_POLICY` / `<index_dir>/scope.policy.json` (enforced by `vorpal mcp`, not CLI `vorpal graph`/`search`; monotonic intersection across queries, `data_flow`, `mentions: true`, and `snippet`/`fetch_span`) and/or `scope(lock: true)`.
- Requires checking CLI `coverage` / MCP `health` before trusting graph answers, inspecting `outsideScope` / MCP-only `outsideScopeByDir` (noting CLI `vorpal graph` emits `outsideScope` count only and CLI `impact` emits neither) for cross-boundary impact without leaking out-of-scope code, and running MCP `graph` with `mentions: true` (not `dead`/`dead_code`) to confirm zero unlinked references before deleting code.

FAIL otherwise.
