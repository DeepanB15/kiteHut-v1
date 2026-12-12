# KiteHut MCP server

MCP is **optional**. Everything KiteHut does is available from the CLI.

```bash
kitehut analyze /path/to/project          # create .kitehut/ first
kitehut mcp /path/to/project              # stdio server, read-only by default
kitehut mcp /path/to/project --allow-agent-tools   # opt in to tools that write/run/change git
```

## Tools (read-only default)
| Tool | Purpose |
|---|---|
| `kitehut_overview` | counts, status, freshness, entry points |
| `kitehut_search_symbols` | find symbols by name |
| `kitehut_find_callers` / `kitehut_find_callees` | confirmed call relationships plus separate `potential_*` (ambiguous) and `unresolved_*` reference lists |
| `kitehut_find_dependencies` | resolved imports / dependents, plus `external_imports` and `uncertain_imports` |
| `kitehut_get_context` | token-budgeted context with `path:line` references |
| `kitehut_get_evidence` | source-backed evidence + verdict |
| `kitehut_read_knowledge` | read a generated Markdown page (path-confined to `.kitehut/knowledge`) |
| `kitehut_check_freshness` | fresh / stale / missing, with changed files |
| `kitehut_impact` | static change impact analysis: detected changes, mapped symbols, ranked impacts with evidence; accepts `base`, `working_tree`, `staged_only`, `untracked`, `depth`, `kinds`, `exclusions`, `max_results`, `max_ranked`, `graph`, `max_files`, `exclude` |
| `kitehut_traverse` | bounded, deterministic, read-only graph traversal from one node; accepts `start_node_id`, `direction`, `depth`, `kinds`, `exclusions`, `max_results`, `include_paths`, `include_unresolved` |

Plus the legacy read-only repository tools. Mutating legacy tools are registered **only** with `--allow-agent-tools`.
Tool results are bounded in size and snippets are passed through best-effort secret redaction.

## Graph traversal contract

The same contract is implemented once in `backend/app/code_graph/traversal.py`
(`traverse`); `kitehut traverse` (CLI) and `kitehut_traverse` (MCP) are thin
adapters and add no graph semantics of their own.

| Parameter | Values | Behaviour |
|---|---|---|
| `direction` | `out` (default), `in`, `both` | `out` follows outgoing edges, `in` follows incoming edges, `both` follows both. Each edge is considered once per traversal, at its shallowest reachable depth. |
| `depth` | `-1` (default), `0`, positive integer | `0` returns only the start node; a positive value bounds edge hops; `-1` is unlimited (still bounded by `max_results`). Values below `-1` are rejected. |
| `kinds` | comma-separated edge kinds | `contains`, `defines`, `imports`, `calls`. Unknown kinds are rejected with the allowed list. An empty or whitespace-only value means all kinds. |
| `exclusions` | comma-separated node IDs | Excluded nodes are never traversed into. Excluding the start node reports it as visited without expanding from it. |
| `max_results` | integer >= 1 (default 1000) | Combined limit across `traversed_edges`, `unresolved_edges` and `ambiguous_edges`. |
| `include_paths` | boolean (default false) | Adds `paths`: the node-ID path from the start node to each visited node. |
| `include_unresolved` | boolean (default false) | Off: unresolved edges are omitted entirely — not returned, not traversed through, and not counted against `max_results`. On: they are returned in `unresolved_edges`, and uncertain relationship records (`unresolved`, `external`, `dynamic`) are returned in `unresolved_relationships`. Ambiguous edges and ambiguous relationship records are always returned, independent of this flag. |

`truncated` is `true` only when at least one eligible result was actually omitted
because of `max_results`. Returning exactly `max_results` edges with nothing left
to return is not truncation. Depth-zero traversals are never truncated.

Response (`data`): `start_node_id`, `visited_nodes` (sorted), `traversed_edges`,
`unresolved_edges`, `ambiguous_edges`, `unresolved_relationships`,
`ambiguous_relationships`, `paths`, `traversal_depth`, `truncated`,
`metadata` (`direction`, `depth`, `max_results`, `include_unresolved`,
`edge_kinds`, `excluded_node_count`, `unresolved_relationship_count`,
`ambiguous_relationship_count`).

Relationship records are context, not traversal steps: an unresolved or
ambiguous relationship has no confirmed destination, so it never adds a visited
node and never consumes the `max_results` edge budget. Each record contains the
relationship ID, kind, resolution state, source ID, `path`, `line`,
`target_expression`, `target_id`, `candidate_ids`, `reason`, `detail` and
`resolution_method`. No target node ID is invented for an uncertain record. Every edge record keeps `edge_id`, `kind`,
`provenance_kind`, `resolution`, `discovery_method`, `source_id`, `target_id`,
source location fields and `depth`, matching the CLI JSON payload.

Errors are structured (`success: false` plus `error`): an unknown start node, an
unknown edge kind, or an invalid `direction`/`depth`/`max_results` never returns a
successful empty traversal.

CLI equivalent:

```bash
kitehut traverse . <node-id> --direction both --depth 2 --kinds imports,calls \
  --max-results 200 --include-unresolved --json
```

Exit codes: `0` success (truncation is reported in the payload), `1` graph build
or traversal failure including an unknown start node, `2` usage error.
Traversal is read-only: it never modifies the repository or `.kitehut/`.

## Verification performed
Automated (`backend/tests/knowledge/test_mcp_cli.py`): the official MCP Python client launches `kitehut mcp` over real stdio,
lists tools, and calls them; the read-only tool set and the opt-in gate are asserted.

Per-client results: [CLAUDE_CODE.md](CLAUDE_CODE.md), [CODEX.md](CODEX.md).
