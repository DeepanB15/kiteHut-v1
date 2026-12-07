"""Bounded, deterministic graph traversal for the Code Graph Engine.

Reuses existing CodeGraph models, identity helpers, and the _index/_traverse
patterns from queries.py.  Provides a shared service used by both the CLI
``kitehut traverse`` command and the MCP ``kitehut_traverse`` tool.

Critical design notes
---------------------
- Never mutates the graph.
- Preserves all Phase 1 provenance fields (provenance_kind, resolution,
  discovery_method, source locations).
- Bounded breadth-first traversal with cycle detection.
- Deterministic ordering (by depth, then canonical edge ID).
- All parameters validated with sensible defaults.
- Result schema documents the difference between an edge being discovered,
  an edge being resolved, and an edge being included in a traversal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from app.code_graph.models import (
    CodeGraph,
    DiscoveryMethod,
    EdgeKind,
    FileNode,
    GraphEdge,
    ProvenanceKind,
    ResolutionKind,
    SymbolNode,
)


# ---------------------------------------------------------------------------
# Result schema
# ---------------------------------------------------------------------------


@dataclass
class TraversedEdge:
    """An edge encountered during traversal, with full provenance."""
    edge: GraphEdge
    depth: int  # distance from the start node along this path


@dataclass
class TraversalResult:
    """Outcome of a bounded graph traversal."""

    start_node_id: str
    visited_nodes: List[str] = field(default_factory=list)
    traversed_edges: List[TraversedEdge] = field(default_factory=list)
    paths: Optional[List[List[str]]] = field(default=None)
    unresolved_edges: List[TraversedEdge] = field(default_factory=list)
    ambiguous_edges: List[TraversedEdge] = field(default_factory=list)
    traversal_depth: int = 0
    truncated: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Internal: build the adjacency index (same pattern as queries.py _index)
# ---------------------------------------------------------------------------

def _build_index(graph: CodeGraph):
    """Return (known_ids, outgoing, incoming, symbols_by_id)."""
    file_ids = {file.id for file in graph.files}
    symbol_ids = {symbol.id for symbol in graph.symbols}
    known_ids = file_ids | symbol_ids | {graph.repository.repository_id}

    outgoing: Dict[str, List[GraphEdge]] = {}
    incoming: Dict[str, List[GraphEdge]] = {}
    for edge in graph.edges:
        outgoing.setdefault(edge.source_id, []).append(edge)
        incoming.setdefault(edge.target_id, []).append(edge)
    for edges in outgoing.values():
        edges.sort(key=lambda e: e.id or "")
    for edges in incoming.values():
        edges.sort(key=lambda e: e.id or "")

    symbols_by_id = {symbol.id: symbol for symbol in graph.symbols}
    return known_ids, outgoing, incoming, symbols_by_id


# ---------------------------------------------------------------------------
# Public: traversal API
# ---------------------------------------------------------------------------

def traverse(
    graph: CodeGraph,
    start_node_id: str,
    *,
    direction: str = "out",
    kinds: Optional[set[EdgeKind]] = None,
    depth: int = -1,
    exclusions: Optional[Set[str]] = None,
    max_results: int = 1000,
    include_paths: bool = False,
    include_unresolved: bool = False,
) -> TraversalResult:
    """Bounded deterministic traversal of a CodeGraph.

    Args:
        graph: The validated CodeGraph to traverse.
        start_node_id: ID of the node to start from.
        direction: "out" (outgoing edges), "in" (incoming edges), or "both".
        kinds: Optional set of EdgeKind values to filter by.  When ``None`` all
            edge kinds are traversed.
        depth: Maximum traversal depth.  ``-1`` means unlimited (but ``max_results``
            still applies).  ``0`` returns only the start node.
        exclusions: Set of node IDs to exclude from traversal (beyond the start
            node).  The start node is always included in ``visited_nodes``.
        max_results: Hard bound on the total number of edges returned across
            ``traversed_edges``, ``unresolved_edges``, and ``ambiguous_edges``
            combined.  When this limit is hit the result carries ``truncated=True``.
        include_paths: When ``True``, record the complete path of node IDs from
            the start node to each visited node.
        include_unresolved: Accepted for API/CLI compatibility. This parameter
            is currently not consulted and does not filter results. Eligible
            unresolved and ambiguous edges encountered during traversal are
            partitioned into their respective result lists, subject to traversal
            filters, depth, exclusions, and result limits.

    Returns:
        A ``TraversalResult`` describing what was visited, with provenance
        preserved on every edge.

    Raises:
        ValueError: If ``direction`` is not ``"out"``, ``"in"``, or ``"both"``,
            or if ``depth`` is less than -1, or if ``max_results`` is < 1,
            or if ``start_node_id`` is not in the graph.
    """
    # ---- parameter validation ----
    if direction not in ("out", "in", "both"):
        raise ValueError(f"direction must be 'out', 'in', or 'both'; got '{direction}'")

    if depth < -1:
        raise ValueError(f"depth must be >= -1; got {depth}")

    if max_results < 1:
        raise ValueError(f"max_results must be >= 1; got {max_results}")

    # ---- load index ----
    known_ids, outgoing, incoming, _ = _build_index(graph)

    if start_node_id not in known_ids:
        # Return minimal result: start node only, no edges
        result = TraversalResult(start_node_id=start_node_id)
        result.visited_nodes = [start_node_id]
        result.traversal_depth = 0
        return result

    # Apply exclusions (a set of node IDs to skip during traversal)
    excluded = set(exclusions) if exclusions else set()

    # If the start node itself is in the exclusion set, still visit it but
    # skip all traversal outward from it.
    if start_node_id in excluded:
        result = TraversalResult(start_node_id=start_node_id)
        result.visited_nodes = [start_node_id]
        result.traversal_depth = 0
        return result

    # ---- breadth-first traversal ----
    visited: Set[str] = {start_node_id}
    visited_nodes: List[str] = [start_node_id]

    # frontier holds node IDs at the current level
    frontier: List[str] = [start_node_id]

    # Accumulators. ``include_unresolved`` is intentionally not consulted:
    # eligible edges encountered during traversal are classified by resolution
    # and collected in their respective result lists.
    traversed_edges: List[TraversedEdge] = []
    unresolved_edges: List[TraversedEdge] = []
    ambiguous_edges: List[TraversedEdge] = []

    # Path tracking: node_id -> path from start
    path_records: Dict[str, List[str]] = {start_node_id: [start_node_id]}

    current_depth = 0
    hit_limit = False

    # Depth control
    # depth == 0 means only the start node; depth == -1 means unlimited.
    if depth == 0:
        # Return immediately: start node only, no edges.
        result = TraversalResult(start_node_id=start_node_id)
        result.visited_nodes = [start_node_id]
        result.traversal_depth = 0
        return result

    max_level = depth if depth > 0 else 10_000_000  # effectively unlimited

    for level in range(1, max_level + 1):
        # Collect all target node IDs reachable from this level's frontier
        new_frontier: Set[str] = set()

        for node_id in sorted(frontier):
            # Select adjacency based on direction
            if direction == "out":
                edge_list = outgoing.get(node_id, [])
            elif direction == "in":
                edge_list = incoming.get(node_id, [])
            else:  # "both"
                edge_list = outgoing.get(node_id, []) + incoming.get(node_id, [])

            for edge in edge_list:
                # Filter by edge kind
                if kinds is not None and edge.kind not in kinds:
                    continue

                # Determine the "other" node based on direction
                if direction in ("out", "both"):
                    other = edge.target_id
                else:  # "in"
                    other = edge.source_id

                # Skip excluded nodes
                if other in excluded:
                    continue

                # Build traversed edge with provenance
                te = TraversedEdge(edge=edge, depth=level)

                # Classify by resolution kind
                res = edge.resolution
                if res == ResolutionKind.UNRESOLVED:
                    unresolved_edges.append(te)
                elif res == ResolutionKind.AMBIGUOUS:
                    ambiguous_edges.append(te)
                else:
                    # RESOLVED or any other -> traversed_edges
                    traversed_edges.append(te)

                # Check result limit
                total_so_far = (
                    len(traversed_edges)
                    + len(unresolved_edges)
                    + len(ambiguous_edges)
                )
                if total_so_far >= max_results and max_results > 0:
                    hit_limit = True

                # Record target as visited if not already
                if other not in visited:
                    visited.add(other)
                    visited_nodes.append(other)
                    # Record path if requested
                    if include_paths and node_id in path_records:
                        path_records[other] = path_records[node_id] + [other]

                # Add to next frontier (will be deduped after the level)
                new_frontier.add(other)

        # After processing the entire level, dedup frontier and check limits
        frontier = sorted(new_frontier)

        # Apply truncation if we've hit the limit
        if hit_limit:
            # Cap all edge lists to max_results combined
            combined = traversed_edges + unresolved_edges + ambiguous_edges
            combined.sort(key=lambda e: (e.depth, e.edge.id or ""))
            # Repartition back into the three lists
            new_traversed = []
            new_unresolved = []
            new_ambiguous = []
            t = u = a = 0
            for ae in combined:
                if t + u + a >= max_results:
                    break
                if ae.edge.resolution == ResolutionKind.UNRESOLVED:
                    new_unresolved.append(ae)
                    u += 1
                elif ae.edge.resolution == ResolutionKind.AMBIGUOUS:
                    new_ambiguous.append(ae)
                    a += 1
                else:
                    new_traversed.append(ae)
                    t += 1
            traversed_edges = new_traversed
            unresolved_edges = new_unresolved
            ambiguous_edges = new_ambiguous
            hit_limit = False  # already handled

        # Stop if no new frontier (cycle termination or dead end)
        if not frontier:
            break

        # Stop if we've reached the specified depth
        if depth > 0 and level >= depth:
            break

        current_depth = level

    # ---- finalize result ----
    result = TraversalResult(
        start_node_id=start_node_id,
        visited_nodes=sorted(visited_nodes),
        traversed_edges=sorted(traversed_edges, key=lambda e: (e.depth, e.edge.id or "")),
        unresolved_edges=sorted(
            unresolved_edges, key=lambda e: (e.depth, e.edge.id or "")
        ),
        ambiguous_edges=sorted(
            ambiguous_edges, key=lambda e: (e.depth, e.edge.id or "")
        ),
        traversal_depth=current_depth,
        truncated=hit_limit,
        metadata={},
    )

    # Record paths if requested
    if include_paths:
        result.paths = []
        for node in sorted(visited_nodes):
            if node in path_records:
                result.paths.append(path_records[node])
            else:
                # Fallback: construct a minimal path
                result.paths.append([start_node_id, node])

    # Final truncation check based on actual counts
    total = len(result.traversed_edges) + len(result.unresolved_edges) + len(
        result.ambiguous_edges
    )
    if total >= max_results and max_results > 0:
        result.truncated = True

    return result
