"""KiteHut knowledge tools for MCP clients (Claude Code, Codex, others).

Plain functions bound to one repository root: the root is fixed when the
server starts and no argument can widen it.  All tools are read-only and
return JSON-serializable dicts with ``success`` and, on failure, a
human-readable ``error``.  Output sizes are capped.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional

from app.code_graph.discovery import DEFAULT_MAX_FILES
from app.code_graph.models import EdgeKind, RelationshipResolution
from app.code_graph.queries import find_symbols
from app.knowledge import (
    KiteHutError,
    check_freshness,
    list_knowledge_pages,
    load_graph,
    load_metadata,
    read_knowledge_page,
)
from app.knowledge.context import retrieve_context
from app.knowledge.evidence import collect_evidence
from app.knowledge.index import GraphIndex, kind_label
from app.knowledge.safe_io import resolve_repository_root

MAX_RESULTS = 50
MAX_PAGE_CHARS = 60_000


def _clamp(value: Optional[int], default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value if value is not None else default)))
    except (TypeError, ValueError):
        return default


def _sym_dict(sym) -> Dict[str, Any]:
    return {
        "name": sym.name, "qualified_name": sym.qualified_name, "kind": kind_label(sym.kind),
        "path": sym.relative_path, "start_line": sym.start_line, "end_line": sym.end_line,
        "reference": f"{sym.relative_path}:{sym.start_line}-{sym.end_line}",
    }


class KnowledgeTools:
    """Read-only tool implementations bound to ``repository_path``."""

    def __init__(self, repository_path: str):
        self.root = resolve_repository_root(repository_path)

    # -- helpers -------------------------------------------------------------
    def _guard(self, fn: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        started = time.perf_counter()
        try:
            out = fn()
            out.setdefault("success", True)
        except KiteHutError as exc:
            out = {"success": False, "error": str(exc)}
        except Exception as exc:  # never leak a traceback into an MCP client
            out = {"success": False, "error": f"Unexpected error: {exc.__class__.__name__}: {exc}"}
        out["duration_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return out

    def _freshness_note(self) -> Dict[str, Any]:
        try:
            r = check_freshness(self.root)
            return {"state": r.state, "message": r.message}
        except KiteHutError as exc:
            return {"state": "unknown", "message": str(exc)}

    def _match(self, graph, name: str):
        matches = find_symbols(graph, name)
        exact = [m for m in matches if m.qualified_name == name or m.name == name]
        return exact or matches

    # -- tools ---------------------------------------------------------------
    def overview(self) -> Dict[str, Any]:
        def run():
            meta = load_metadata(self.root)
            graph = load_graph(self.root)
            idx = GraphIndex.from_graph(graph)
            top = sorted(graph.files, key=lambda f: (-idx.fan_in(f.id), f.relative_path))[:10]
            return {
                "repository": meta.repository_name, "kitehut_version": meta.kitehut_version,
                "generated_at": meta.generated_at, "generation_status": meta.generation_status,
                "files": meta.file_count, "symbols": meta.symbol_count, "relationships": meta.relationship_count,
                "unresolved_imports": meta.unresolved_import_count, "unresolved_calls": meta.unresolved_call_count,
                "most_imported_modules": [{"path": f.relative_path, "imported_by": idx.fan_in(f.id)} for f in top if idx.fan_in(f.id)],
                "knowledge_pages": len(list_knowledge_pages(self.root)),
                "freshness": self._freshness_note(),
                "language_coverage": "Python only",
            }
        return self._guard(run)

    def search_symbols(self, query: str, limit: Optional[int] = None) -> Dict[str, Any]:
        def run():
            n = _clamp(limit, 20, 1, MAX_RESULTS)
            found = self._match(load_graph(self.root), query)
            ordered = sorted(found, key=lambda s: (s.relative_path, s.start_line))
            return {"query": query, "total": len(ordered), "symbols": [_sym_dict(s) for s in ordered[:n]]}
        return self._guard(run)

    @staticmethod
    def _expression_name(expression: str) -> str:
        """Trailing name of a call expression (``self.charge`` -> ``charge``)."""
        return expression.rsplit(".", 1)[-1].strip()

    def _candidate_symbols(self, idx, relationship) -> List[Dict[str, Any]]:
        found = [
            idx.symbols_by_id[candidate]
            for candidate in relationship.candidate_ids
            if candidate in idx.symbols_by_id
        ]
        found.sort(key=lambda s: (s.relative_path, s.start_line, s.qualified_name))
        return [_sym_dict(s) for s in found[:10]]

    def _relation(self, symbol: str, key: str, depth: Optional[int]) -> Dict[str, Any]:
        def run():
            graph = load_graph(self.root)
            matches = self._match(graph, symbol)
            if not matches:
                return {"success": False, "error": f"No symbol matches '{symbol}'. Try kitehut_search_symbols."}
            if len(matches) > 1 and not any(m.qualified_name == symbol for m in matches):
                return {"success": False, "error": "Ambiguous symbol; use a qualified name.",
                        "candidates": [_sym_dict(m) for m in matches[:10]]}
            sym = next((m for m in matches if m.qualified_name == symbol), matches[0])
            idx = GraphIndex.from_graph(graph)
            table = idx.calls_in if key == "callers" else idx.calls_out
            seen, frontier, related = {sym.id}, [sym.id], []
            for level in range(1, _clamp(depth, 1, 1, 3) + 1):
                nxt = []
                for sid in frontier:
                    for other, _edge in table.get(sid, ()):
                        if other.id not in seen:
                            seen.add(other.id)
                            nxt.append(other.id)
                            related.append({**_sym_dict(other), "depth": level})
                frontier = nxt
            related.sort(key=lambda d: (d["depth"], d["path"], d["start_line"]))

            # Certainty-aware records: a candidate reachable only through an
            # ambiguous or unresolved call is never reported as a caller.
            records = getattr(graph, "relationships", [])
            potential: List[Dict[str, Any]] = []
            unresolved_refs: List[Dict[str, Any]] = []
            for relationship in records:
                if relationship.kind != EdgeKind.CALLS:
                    continue
                source = idx.symbols_by_id.get(relationship.source_id)
                if source is None:
                    continue
                record = {
                    **_sym_dict(source),
                    "line": relationship.start_line,
                    "target_expression": relationship.target_expression,
                    "resolution": relationship.resolution.value,
                    "reason": relationship.reason,
                    "detail": relationship.detail,
                    "relationship_id": relationship.id,
                }
                if key == "callers":
                    if (
                        relationship.resolution == RelationshipResolution.AMBIGUOUS
                        and sym.id in relationship.candidate_ids
                    ):
                        potential.append(
                            {
                                **record,
                                "candidate_targets": self._candidate_symbols(
                                    idx, relationship
                                ),
                            }
                        )
                    elif (
                        relationship.resolution == RelationshipResolution.UNRESOLVED
                        and self._expression_name(
                            relationship.target_expression
                        )
                        == sym.name
                    ):
                        unresolved_refs.append(
                            {**record, "matched_by": "callee_name"}
                        )
                else:
                    if relationship.source_id != sym.id:
                        continue
                    if relationship.resolution == RelationshipResolution.AMBIGUOUS:
                        potential.append(
                            {
                                **record,
                                "candidate_targets": self._candidate_symbols(
                                    idx, relationship
                                ),
                            }
                        )
                    elif (
                        relationship.resolution == RelationshipResolution.UNRESOLVED
                    ):
                        unresolved_refs.append(record)

            def _sort(records_to_sort):
                return sorted(
                    records_to_sort,
                    key=lambda d: (d["path"], d["line"], d["relationship_id"] or ""),
                )[:MAX_RESULTS]

            payload: Dict[str, Any] = {
                "symbol": _sym_dict(sym),
                key: related[:MAX_RESULTS],
                "total": len(related),
                "certainty": {
                    "confirmed": len(related),
                    "potential": len(potential),
                    "unresolved": len(unresolved_refs),
                },
                "note": (
                    "Confirmed callers/callees come from resolved edges only. "
                    "Potential entries are ambiguous call sites whose candidate "
                    "targets include this symbol. Unresolved entries are call "
                    "sites with no statically identified target."
                ),
            }
            if key == "callers":
                payload["potential_callers"] = _sort(potential)
                payload["unresolved_call_references"] = _sort(unresolved_refs)
            else:
                payload["potential_callees"] = _sort(potential)
                payload["unresolved_callees"] = _sort(unresolved_refs)
            return payload
        return self._guard(run)

    def find_callers(self, symbol: str, depth: Optional[int] = None) -> Dict[str, Any]:
        return self._relation(symbol, "callers", depth)

    def find_callees(self, symbol: str, depth: Optional[int] = None) -> Dict[str, Any]:
        return self._relation(symbol, "callees", depth)

    def find_dependencies(self, path: str, direction: Optional[str] = None) -> Dict[str, Any]:
        """Resolved in-repository imports of ``path`` (``imports``) or its importers (``imported_by``)."""
        def run():
            graph = load_graph(self.root)
            idx = GraphIndex.from_graph(graph)
            rel = (path or "").replace("\\", "/").lstrip("./")
            node = idx.files_by_path.get(rel)
            if node is None:
                return {"success": False, "error": f"File not in graph: {path}. Paths are repository-relative."}
            out = [{"path": f.relative_path} for f in idx.imports_out.get(node.id, ())]
            inc = [{"path": f.relative_path} for f in idx.imports_in.get(node.id, ())]
            want = (direction or "both").lower()
            res: Dict[str, Any] = {"path": rel}
            if want in ("imports", "both"):
                res["imports"] = out[:MAX_RESULTS]
            if want in ("imported_by", "both"):
                res["imported_by"] = inc[:MAX_RESULTS]
            records = [
                relationship
                for relationship in getattr(graph, "relationships", [])
                if relationship.kind == EdgeKind.IMPORTS
                and relationship.relative_path == rel
                and relationship.resolution != RelationshipResolution.RESOLVED
            ]
            records.sort(
                key=lambda r: (r.start_line, r.id or "")
            )
            res["external_imports"] = [
                {
                    "target_expression": r.target_expression,
                    "line": r.start_line,
                    "reason": r.reason,
                }
                for r in records
                if r.resolution == RelationshipResolution.EXTERNAL
            ][:MAX_RESULTS]
            res["uncertain_imports"] = [
                {
                    "target_expression": r.target_expression,
                    "line": r.start_line,
                    "resolution": r.resolution.value,
                    "reason": r.reason,
                    "detail": r.detail,
                    "candidate_paths": [
                        idx.files_by_id[cid].relative_path
                        for cid in r.candidate_ids
                        if cid in idx.files_by_id
                    ],
                    "relationship_id": r.id,
                }
                for r in records
                if r.resolution != RelationshipResolution.EXTERNAL
            ][:MAX_RESULTS]
            res["note"] = (
                "imports/imported_by list resolved in-repository imports only. "
                "external_imports are known dependencies outside the indexed "
                "repository; uncertain_imports are unresolved, ambiguous or "
                "dynamic targets and are never treated as confirmed."
            )
            return res
        return self._guard(run)

    def get_context(self, query: str, token_budget: Optional[int] = None, max_items: Optional[int] = None) -> Dict[str, Any]:
        def run():
            b = retrieve_context(self.root, query, token_budget=_clamp(token_budget, 4000, 100, 32000),
                                 max_items=_clamp(max_items, 10, 1, 30))
            return b.to_dict()
        return self._guard(run)

    def get_evidence(self, statement: str, file: Optional[str] = None, line: Optional[int] = None,
                     pattern: Optional[str] = None, verify: Optional[bool] = None) -> Dict[str, Any]:
        def run():
            return collect_evidence(self.root, statement, target_file=file, target_line=line,
                                    expected_pattern=pattern, verify=bool(verify)).to_dict()
        return self._guard(run)

    def read_knowledge(self, page: Optional[str] = None) -> Dict[str, Any]:
        """Read a generated Markdown page (default INDEX.md); lists pages when ``page`` is ``list``."""
        def run():
            if page == "list":
                pages = list_knowledge_pages(self.root)
                return {"pages": pages[:500], "total": len(pages)}
            text = read_knowledge_page(self.root, page or "INDEX.md")
            truncated = len(text) > MAX_PAGE_CHARS
            return {"page": page or "INDEX.md", "truncated": truncated, "content": text[:MAX_PAGE_CHARS]}
        return self._guard(run)

    def check_freshness(self) -> Dict[str, Any]:
        def run():
            r = check_freshness(self.root).to_dict()
            for k in ("added", "removed", "modified"):
                r[k] = r[k][:MAX_RESULTS]
            return r
        return self._guard(run)

    def impact(
        self,
        base: Optional[str] = None,
        working_tree: bool = True,
        staged_only: bool = False,
        untracked: bool = True,
        depth: int = -1,
        kinds: Optional[str] = None,
        exclusions: Optional[str] = None,
        max_results: int = 1000,
        max_ranked: int = 25,
        graph: str = "build",
        max_files: int = DEFAULT_MAX_FILES,
        exclude: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read-only impact analysis for this repository (Phase 3F).

        Runs the same :class:`app.git_ops.impact_service.ImpactWorkflow` as
        ``kitehut impact``: change detection, graph build or cache load,
        diff-to-symbol mapping, impact propagation and ranking.  The returned
        mapping is the complete Phase 3F report, including ranked and
        unconfirmed impacts with their evidence, provenance and truncation
        metadata; ``success`` and ``duration_ms`` are added by the tool wrapper.

        ``base`` forces a base-revision comparison (working-tree edits are then
        excluded).  ``working_tree=false`` analyses the index only (staged),
        and ``staged_only`` restricts detection to staged changes.  ``kinds``,
        ``exclusions`` and ``exclude`` are comma-separated lists.
        """
        from app.git_ops.impact_service import (
            ImpactWorkflow,
            ImpactWorkflowError,
            ImpactWorkflowOptions,
        )

        def _split(value: Optional[str]) -> tuple:
            if not value:
                return ()
            return tuple(part.strip() for part in value.split(",") if part.strip())

        def run():
            try:
                if base:
                    mode = "base"
                elif working_tree:
                    mode = "working_tree"
                else:
                    mode = "staged"
                options = ImpactWorkflowOptions(
                    mode=mode,
                    base_revision=base,
                    staged_only=staged_only,
                    include_untracked=untracked,
                    max_depth=depth,
                    max_results=max_results,
                    max_ranked=max_ranked,
                    kinds=_split(kinds) or None,
                    exclusions=_split(exclusions),
                    graph_source=graph,
                    max_files=max_files,
                    exclude_dirs=_split(exclude),
                )
                return ImpactWorkflow(
                    repository_path=str(self.root), options=options
                ).run().to_dict()
            except ImpactWorkflowError as exc:
                return {"success": False, "error": str(exc)}

        return self._guard(run)

    def traverse(
        self,
        start_node_id: str,
        direction: str = "out",
        depth: int = -1,
        kinds: Optional[str] = None,
        exclusions: Optional[str] = None,
        max_results: int = 1000,
        include_paths: bool = False,
        include_unresolved: bool = False,
    ) -> Dict[str, Any]:
        """Perform bounded, deterministic, read-only graph traversal.

        Args:
            start_node_id: Required graph node ID to start traversal from.
            direction: Traversal direction: out, in, or both.
            depth: Maximum traversal depth; -1 means unlimited.
            kinds: Optional comma-separated edge kinds.
            exclusions: Optional comma-separated node IDs to exclude.
            max_results: Maximum number of edges to return.
            include_paths: Include paths to visited nodes.
            include_unresolved: Include unresolved edges. Off by default;
                unresolved edges are then omitted and not traversed through.
                Ambiguous edges are always returned in their own list.

        Returns:
            Structured traversal results, including visited nodes, edges,
            optional paths, and edge provenance. ``data.truncated`` is true
            only when an eligible edge was actually omitted by ``max_results``.
        """
        from app.code_graph import CodeGraphBuilder
        from app.code_graph.traversal import (
            UnknownNodeError,
            parse_edge_kinds,
            parse_node_exclusions,
            traverse as _traverse,
        )

        def run() -> Dict[str, Any]:
            try:
                builder = CodeGraphBuilder(str(self.root))
                build_result = builder.build()
            except Exception as exc:
                return {
                    "success": False,
                    "error": f"Failed to build code graph: {exc}",
                }
            if build_result.graph is None:
                return {
                    "success": False,
                    "error": "Failed to build code graph for traversal.",
                }
            graph = build_result.graph

            try:
                result = _traverse(
                    graph,
                    start_node_id,
                    direction=direction,
                    depth=depth,
                    kinds=parse_edge_kinds(kinds),
                    exclusions=parse_node_exclusions(exclusions),
                    max_results=max_results,
                    include_paths=include_paths,
                    include_unresolved=include_unresolved,
                )
            except UnknownNodeError as exc:
                return {
                    "success": False,
                    "error": (
                        f"Unknown start node '{exc.node_id}'. Use "
                        "kitehut_search_symbols or kitehut_overview to find a "
                        "file or symbol ID."
                    ),
                }
            except ValueError as exc:
                return {"success": False, "error": f"Traversal error: {exc}"}

            def _edge_summary(te: Any) -> Dict[str, Any]:
                edge = te.edge
                return {
                    "edge_id": edge.id,
                    "kind": edge.kind.value,
                    "provenance_kind": edge.provenance_kind.value,
                    "resolution": edge.resolution.value,
                    "discovery_method": edge.discovery_method.value,
                    "source_id": edge.source_id,
                    "target_id": edge.target_id,
                    "source_file": edge.source_file,
                    "start_line": edge.start_line,
                    "end_line": edge.end_line,
                    "start_column": edge.start_column,
                    "end_column": edge.end_column,
                    "depth": te.depth,
                }

            return {
                "success": True,
                "data": {
                    "start_node_id": result.start_node_id,
                    "visited_nodes": result.visited_nodes,
                    "traversed_edges": [
                        _edge_summary(edge) for edge in result.traversed_edges
                    ],
                    "unresolved_edges": [
                        _edge_summary(edge) for edge in result.unresolved_edges
                    ],
                    "ambiguous_edges": [
                        _edge_summary(edge) for edge in result.ambiguous_edges
                    ],
                    "unresolved_relationships": [
                        relationship.to_summary()
                        for relationship in result.unresolved_relationships
                    ],
                    "ambiguous_relationships": [
                        relationship.to_summary()
                        for relationship in result.ambiguous_relationships
                    ],
                    "paths": list(result.paths or []) if include_paths else [],
                    "traversal_depth": result.traversal_depth,
                    "truncated": result.truncated,
                    "metadata": result.metadata,
                },
            }

        return self._guard(run)


#: (mcp tool name, method name, description)
TOOL_SPECS: List[tuple] = [
    ("kitehut_overview", "overview", "Repository overview from .kitehut/: counts, most-imported modules, freshness. Start here."),
    ("kitehut_search_symbols", "search_symbols", "Find classes/functions/methods by name. Returns file path and line range."),
    ("kitehut_find_callers", "find_callers", "Symbols that call the given symbol (resolved relationships only)."),
    ("kitehut_find_callees", "find_callees", "Symbols called by the given symbol (resolved relationships only)."),
    ("kitehut_find_dependencies", "find_dependencies", "In-repository imports of a file and the files that import it."),
    ("kitehut_get_context", "get_context", "Ranked, de-duplicated, token-budgeted source snippets for a question, with path:line references."),
    ("kitehut_get_evidence", "get_evidence", "Source-backed evidence (path, lines, hashes, stale flags) for a statement; verify=true runs the verifier."),
    ("kitehut_read_knowledge", "read_knowledge", "Read a generated knowledge page (INDEX.md, architecture.md, modules/..., symbols/...). Use page='list' to list pages."),
    ( "kitehut_check_freshness", "check_freshness", "Check whether .kitehut/ is stale relative to the source tree."),
    ("kitehut_impact", "impact", "Read-only change impact analysis: detected changes, mapped symbols, ranked impacts with evidence and truncation, and the full Phase 3F report. Supports base-revision, working-tree, staged-only and untracked modes plus cached or freshly built graphs. Static analysis only: a dependency path means a component could be affected, never that it fails at runtime."),
    ("kitehut_traverse", "traverse", "Bounded deterministic graph traversal. Returns visited nodes, edges, paths, and provenance data."),
]
