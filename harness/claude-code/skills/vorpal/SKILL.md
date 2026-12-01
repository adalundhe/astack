---
name: vorpal
description: "Query, scope, and safely rewrite code via the Vorpal knowledge graph, with clean rg/git fallback. Use before code search, impact analysis, review, or refactoring."
disable-model-invocation: true
---

# Vorpal code knowledge graph

[Vorpal](https://github.com/hyper-light/vorpal) (`v0.11.0+`) builds a fast local code knowledge graph over symbols, call edges, data flows, co-change history, and semantic similarity. Use it for precise impact tracing, scoped exploration, and graph-verified rewrites.

Prefer Vorpal when installed and healthy. Fall back immediately to `rg` and `git` when unavailable, because search tooling must never block work.

## Install and setup

Configure Vorpal in **setup** or install it directly in user space:

```sh
astack-tools install-vorpal                                           # always fetches latest GitHub release, SHA-256 verified
astack-tools vorpal configure-mcp --mode projects --enroll <repo>     # multi-project MCP; requires >=1 enrolled repo
astack-tools vorpal configure-mcp --mode per-repo --repo <repo>       # single-repo pinned MCP
```

- **Configure MCP flags:** pass `--mode <projects|per-repo|cli-only>`, optional `--harness <name>`, `--repo <path>` (for `per-repo`), and `--enroll <path>` (for `projects`). `vorpal mcp --projects` fails immediately on startup when zero projects are enrolled. Enroll each repo to expose via `--enroll <repo>` or `vorpal mcp allow <repo>`.
- **Harnesses wired by `configure-mcp`:** `claude`, `codex`, `cursor`/`cursor-agent`, `antigravity`/`agy`, `gemini`, `devin`, and `pi`.
- **Default semantic tier (`semantic_tier: "learned"`):** corpus-trained static embeddings with zero model download. Use `lexical` when you want pure symbol and token matching.
- **Optional neural encoder:** run `vorpal enable semantic-f16` (~274 MB) or `vorpal enable semantic-f32` (~547 MB) when conceptual search matters. Run `vorpal tune --queries <FILE>` to calibrate recall on large corpora.
- **Corporate TLS / Zscaler:** if `install-vorpal` fails on TLS certs (exit `1`), check `astack-tools doctor --json` and set `ASTACK_EXTRA_CA_CERTS`, `ASTACK_CA_BUNDLE`, `ASTACK_TLS_STRICT=0`, or `~/.config/astack/settings.json` `"tls"`.

## Dual-mode decision tree and clean fallback

Pick the lowest-overhead interface for the job:

| Task shape | Interface | Why |
|---|---|---|
| Single targeted lookup | CLI (`vorpal ... --format lean`) | Minimal tokens, zero session overhead |
| Multi-hop or scoped exploration | MCP (`vorpal mcp --projects`, enrolled) | Persistent daemon, live scopes, iterative traversal |
| `vorpal` absent or broken | `rg` + `git` fallback | Never stall waiting for installs or repairs |

1. **Check availability:** verify `vorpal` is in `PATH` (or `ASTACK_VORPAL_INDEX` / MCP tools are active).
2. **Fall back cleanly:** if `vorpal` is missing, below `v0.11.0`, or indexing fails, switch straight to `rg` and `git`. Log the fallback in one line and keep moving.

## Hybrid index layout

Match index location to whether the tree is editable or read-only:

- **Editable repos and worker lanes:** store the index at `<repo>/.vorpal/index` so Vorpal's live watcher tracks edits automatically. `astack-tools vorpal index` adds `.vorpal/` to `.git/info/exclude` and never touches tracked `.gitignore`.
- **Read-only review clones and detached worktrees:** build an external index under `$HOME/.astack/<project>/vorpal/<slug>` via `astack-tools vorpal index --external` (including **slates** review volumes). This keeps review targets untouched.
- **Detached clone flags:** CLI `vorpal graph impact` uses `--src <clone>` and ignores `--within`. Pass absolute paths on `--within` for CLI `graph callers`/`refs`/.../`dead` and `search`. MCP `impact` requires an in-tree `<src>/.vorpal/index`. Clean stale external indexes during **cleanup**.

```sh
astack-tools vorpal index                       # editable tree -> <repo>/.vorpal/index (.git/info/exclude)
astack-tools vorpal index --external            # read-only clone -> $HOME/.astack/<project>/vorpal/<slug>
```

## Filtering, scoping, and ceilings (`v0.11.0+`)

Always bound exploration to the lane, module, or review vector before ranking hits.

### Multi-facet `scope`

| Facet | Values and behavior |
|---|---|
| `within`, `except` | Segment-exact path prefixes, iterative globs (`**/`, `*`, `?`, `{a,b}`), and anchor bindings (`@file`, `@dir`, `@package`) |
| `classes`, `exclude_classes` | `source`, `test`, `vendored`, `generated` (CLI shorthand: `--no-tests`) |
| `kind`, `kinds`, `except_kinds` | Symbol kinds (`function`, `method`, `struct`, `class`, `interface`, etc.) |
| `lang`, `langs` | Target language filters |
| `exported` | Restrict to public/exported symbols (`true`/`false`) |
| `changed_since` | Any git ref (`origin/main`, commit SHA) or `"worktree"` for dirty edits |

- **Pre-ranking `ScopeRanges`:** Vorpal applies scope filters *before* top-`k` ranking. Passing `-k` returns `k` matches inside scope instead of empty post-filtered slices.

### Immutable scope ceilings

Enforce hard boundaries for scoped worker lanes and review vectors:

- **Policy ceiling (MCP-only):** set `VORPAL_SCOPE_POLICY` or `<index_dir>/scope.policy.json`. The MCP server (`vorpal mcp`) enforces this ceiling; CLI `vorpal graph` and `search` do not. Vorpal intersects every MCP request monotonically against the ceiling across queries, `data_flow`, `mentions: true`, `snippet`, and `fetch_span`.
- **Session ratchet:** call `scope(lock: true)` to lock an irreversible one-way ratchet. Later calls can only narrow the scope further.

### Honesty margins and parse health

Never mistake a silent filter or broken parse for proof of safety:

1. **Check `coverage` and MCP `health` first:** run CLI `vorpal graph coverage` or MCP `health` (`health` is MCP-only) to inspect parse errors and skipped files. Never treat damaged parses as proof that no caller exists.
2. **Read `outsideScope` and `outsideScopeByDir`:** these margins expose hidden cross-boundary impact without leaking out-of-scope source lines. `outsideScopeByDir` is MCP-only (`vorpal mcp`); CLI `vorpal graph` emits `outsideScope` count only, and CLI `vorpal graph impact` emits neither. Escalate or widen scope intentionally when cross-boundary callers appear.
3. **Watch traversal bounds:** MCP `impact` defaults to 1-ring hops with `frontier` expansion and `radius` drift telemetry (widen with `max_depth: 0`). CLI `vorpal graph impact` defaults to `--depth 0` (unbounded, no `frontier`).
4. **Prove unlinked references:** pass `mentions: true` on MCP `graph` (not `dead`/`dead_code`) to sweep dynamic names, strings, configs, and reflection alongside resolved graph edges.

## Query and rewrite surface

### Graph relations (14)

Traverse exact semantic edges via MCP `graph` or CLI:

| Category | Relations |
|---|---|
| Call and reference | `calls`, `references`, `imports`, `requests`, `notifies` |
| Type and structure | `implements`, `of_type`, `defines`, `has_method`, `has_field`, `overrides` |
| Flow and evolution | `data_flows`, `changes_with`, `similar_to` |

### Core commands

| Command / tool | Purpose |
|---|---|
| `architecture` | High-level module graph, entry points, and boundary map |
| `impact --since <ref>` | Transitive blast radius from a git diff (CLI: `--depth 0`, `--src <clone>`, ignores `--within`; MCP: 1-ring + `frontier`, requires `<src>/.vorpal/index`) |
| `dead` / `dead_code` | Unreferenced symbols (follow with MCP `graph(..., mentions: true)` before deleting) |
| `diff --from prev --to CURRENT` | Structural symbol and edge delta between index generations (`prev`, `CURRENT`, content id, or path; MCP: `compare_generations`)—not git refs |
| `flows` / `data_flow` | Trace value propagation across assignments, calls, and returns |
| `similar` | Graph verb / MCP relation for near-duplicate code and sibling bug sites (edge `similar_to` in `reachable --relations similar_to` / `query`) |
| `observed` | Inspect runtime-observed edges when telemetry is loaded |
| `snippet` / `fetch_span` | Read exact scoped source spans without dumping whole files |
| `why` | MCP-only: explain direct edge or absence evidence (`from_id` -> `to_id` or `name`), not multi-hop paths |

### Search modes

- **Conjunction search:** quote multi-term queries as `'"A" AND "B"'`. Inspect eliminator diagnostics to see which term dropped candidate files.
- **AST code search:** run `--code` to match structural patterns ranked by symbol in-degree.
- **Scoped text search:** use `text_search` to get enclosing `symbol` and `kind`, or restrict matches to a single `symbol` span.

### Read-only openCypher (`vorpal query`)

Run custom read-only openCypher queries when standard commands do not express a multi-hop invariant. `vorpal query` enforces deterministic work ceilings so pathological traversals fail fast instead of hanging.

### Graph-aware rules and audited rewrites (`vorpal scan --index`)

Author YAML rules with `graph:` predicates to catch semantic bugs or drive safe codemods:

- **Graph predicates:** `resolvesTo`, `sameBindingAs`, `calls`, `imports`, `implements`, and `minimumGrade`.
- **3-way `require` policy (`error|skip|ignore`):** predicates evaluate to proven true, proven false, or `Unavailable`. `require: error|skip|ignore` governs how `Unavailable` predicates behave—never silently rewrite unproven sites.
- **Unproven worklist:** `vorpal scan --index` emits uncertain captures to stderr as an explicit audit worklist. Verify every unproven capture before applying edits.

**Done when:** graph queries stayed within scope ceilings, CLI `coverage` / MCP `health` was checked, `outsideScope` / MCP `outsideScopeByDir` and `mentions: true` surfaced cross-boundary risks, or a clean `rg`/`git` fallback completed without blocking.

Referenced skills: `setup` (`${CLAUDE_SKILL_DIR}/../setup/SKILL.md`), `slates` (`${CLAUDE_SKILL_DIR}/../slates/SKILL.md`), `cleanup` (`${CLAUDE_SKILL_DIR}/../cleanup/SKILL.md`). Read any cited skill file before acting when its trigger applies.
