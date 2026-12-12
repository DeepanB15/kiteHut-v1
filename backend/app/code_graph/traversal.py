"""Bounded, deterministic graph traversal for the Code Graph Engine.

This module is the single authoritative source of traversal semantics.  The CLI
(``kitehut traverse``) and the MCP tool (``kitehut_traverse``) are thin adapters:
they parse interface-specific input, call :func:`traverse`, and format errors.
They must not implement their own graph behaviour.

Contract
--------
``direction``
    ``"out"`` follows edges whose source is the current node, ``"in"`` follows
    edges whose target is the current node, and ``"both"`` follows both.  Each
    edge is considered at most once per traversal, at the shallowest depth at
    which it is reachable.
``depth``
    ``0`` returns only the start node, a positive integer bounds the number of
    edge hops, and ``-1`` means unlimited.  Values below ``-1`` are rejected.
``kinds``
    An optional set of :class:`EdgeKind` values.  ``None`` or an empty set
    means "all kinds"; there is no distinction between them.
``exclusions``
    Node IDs that must not be traversed *into*.  Excluding the start node keeps
    it in ``visited_nodes`` but does not expand from it.
``max_results``
    Hard bound on the combined number of edges returned across
    ``traversed_edges``, ``unresolved_edges`` and ``ambiguous_edges``.
``include_unresolved``
    ``False`` (default) omits ``UNRESOLVED`` edges entirely: they are not
    returned, do not consume the result budget, and are not traversed through.
    ``True`` returns them in ``unresolved_edges``.  ``AMBIGUOUS`` edges have an
    independent contract: they are always returned in ``ambiguous_edges`` and
    are never affected by this flag.
``truncated``
    ``True`` only when at least one eligible result was actually omitted because
    of ``max_results``.  Returning exactly ``max_results`` eligible edges is not,
    by itself, truncation.

Other guarantees: never mutates the graph, preserves every provenance field on
returned edges, terminates on cycles, and repeats identically for identical
inputs and graph state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from app.code_graph.models import (
    CodeGraph,
    EdgeKind,
    GraphEdge,
    RelationshipObservation,
    RelationshipResolution,
    ResolutionKind,
)


VALID_DIRECTIONS: Tuple[str, ...] = ("out", "in", "both")
UNLIMITED_DEPTH = -1
DEFAULT_MAX_RESULTS = 1000


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class UnknownNodeError(ValueError):
    """Raised when a traversal start node is absent from the graph.

    Adapters may catch this to add interface-specific guidance; it remains a
    ``ValueError`` so existing ``except ValueError`` handlers keep working.
    """

    def __init__(self, node_id: str) -> None:
        self.node_id = node_id
        super().__init__(
            f"Unknown start node '{node_id}': it is not a repository, file or "
            "symbol ID present in this graph."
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
    #: Relationship records anchored at visited nodes that have no confirmed
    #: destination.  They are context, never traversal steps.
    unresolved_relationships: List[RelationshipObservation] = field(default_factory=list)
    ambiguous_relationships: List[RelationshipObservation] = field(default_factory=list)
    traversal_depth: int = 0
    truncated: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Shared input parsing / validation helpers
# ---------------------------------------------------------------------------


def parse_edge_kinds(value: Optional[str]) -> Optional[Set[EdgeKind]]:
    """Parse a comma-separated edge-kind filter.

    Whitespace around entries is ignored and empty entries are dropped, so an
    empty or whitespace-only value means "all kinds" (``None``).  An unknown
    kind raises ``ValueError`` naming the supported values.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("edge kinds filter must be a comma-separated string")

    parsed: Set[EdgeKind] = set()
    for raw in value.split(","):
        name = raw.strip()
        if not name:
            continue
        try:
            parsed.add(EdgeKind(name))
        except ValueError:
            allowed = ", ".join(kind.value for kind in EdgeKind)
            raise ValueError(
                f"unknown edge kind '{name}' (choose from: {allowed})"
            ) from None
    return parsed or None


def parse_node_exclusions(value: Optional[str]) -> Optional[Set[str]]:
    """Parse a comma-separated node-exclusion filter.

    Whitespace is trimmed and empty entries are dropped; a value with no usable
    entries means "no exclusions" (``None``).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("node exclusions must be a comma-separated string")
    parsed = {part.strip() for part in value.split(",") if part.strip()}
    return parsed or None


def normalize_exclusions(values: Optional[Iterable[str]]) -> Set[str]:
    """Normalize an iterable of node IDs into a trimmed, non-empty set."""
    if not values:
        return set()
    return {str(value).strip() for value in values if str(value).strip()}


def known_node_ids(graph: CodeGraph) -> Set[str]:
    """Return every node ID the traversal engine accepts as a start node."""
    ids = {file.id for file in graph.files}
    ids.update(symbol.id for symbol in graph.symbols)
    repository = getattr(graph, "repository", None)
    if repository is not None:
        if getattr(repository, "id", None):
            ids.add(repository.id)
        if getattr(repository, "repository_id", None):
            ids.add(repository.repository_id)
    return {node_id for node_id in ids if node_id}


# ---------------------------------------------------------------------------
# Internal: adjacency index (same pattern as queries.py _index)
# ---------------------------------------------------------------------------


def _build_adjacency(
    graph: CodeGraph,
) -> Tuple[Dict[str, List[GraphEdge]], Dict[str, List[GraphEdge]]]:
    """Return ``(outgoing, incoming)`` adjacency maps with deterministic order."""
    outgoing: Dict[str, List[GraphEdge]] = {}
    incoming: Dict[str, List[GraphEdge]] = {}
    for edge in graph.edges:
        outgoing.setdefault(edge.source_id, []).append(edge)
        incoming.setdefault(edge.target_id, []).append(edge)
    for edges in outgoing.values():
        edges.sort(key=lambda e: e.id or "")
    for edges in incoming.values():
        edges.sort(key=lambda e: e.id or "")
    return outgoing, incoming


def _build_index(graph: CodeGraph):
    """Return ``(known_ids, outgoing, incoming, symbols_by_id)``.

    Kept as the shared index contract used by ``git_ops.impact_analysis``;
    traversal itself only needs the adjacency maps.
    """
    outgoing, incoming = _build_adjacency(graph)
    symbols_by_id = {symbol.id: symbol for symbol in graph.symbols}
    return known_node_ids(graph), outgoing, incoming, symbols_by_id


def _edges_from(
    node_id: str,
    direction: str,
    outgoing: Dict[str, List[GraphEdge]],
    incoming: Dict[str, List[GraphEdge]],
) -> List[GraphEdge]:
    """Deterministic edge list to follow from ``node_id`` in ``direction``."""
    if direction == "out":
        return outgoing.get(node_id, [])
    if direction == "in":
        return incoming.get(node_id, [])
    merged: Dict[str, GraphEdge] = {}
    for edge in outgoing.get(node_id, []):
        merged[edge.id or ""] = edge
    for edge in incoming.get(node_id, []):
        merged[edge.id or ""] = edge
    return [merged[key] for key in sorted(merged)]


def _other_endpoint(edge: GraphEdge, node_id: str, direction: str) -> str:
    """Return the neighbour reached by following ``edge`` from ``node_id``."""
    if direction == "out":
        return edge.target_id
    if direction == "in":
        return edge.source_id
    # "both": step to whichever endpoint is not the current node.  A self-loop
    # has no distinct neighbour, so it stays on the current node.
    if edge.source_id == node_id and edge.target_id == node_id:
        return node_id
    return edge.target_id if edge.source_id == node_id else edge.source_id


def _edge_sort_key(traversed: TraversedEdge) -> Tuple[int, str]:
    return (traversed.depth, traversed.edge.id or "")


# ---------------------------------------------------------------------------
# Public: traversal API
# ---------------------------------------------------------------------------


def traverse(
    graph: CodeGraph,
    start_node_id: str,
    *,
    direction: str = "out",
    kinds: Optional[Set[EdgeKind]] = None,
    depth: int = UNLIMITED_DEPTH,
    exclusions: Optional[Set[str]] = None,
    max_results: int = DEFAULT_MAX_RESULTS,
    include_paths: bool = False,
    include_unresolved: bool = False,
) -> TraversalResult:
    """Bounded deterministic traversal of a ``CodeGraph``.

    See the module docstring for the full contract.  Every parameter is
    validated here; adapters do not restate these rules.

    Raises:
        ValueError: for an invalid ``direction``, a ``depth`` below ``-1``, or
            ``max_results`` below ``1``.
        UnknownNodeError: when ``start_node_id`` is not in the graph.
    """
    # ---- parameter validation (authoritative) ----
    if direction not in VALID_DIRECTIONS:
        allowed = ", ".join(f"'{value}'" for value in VALID_DIRECTIONS)
        raise ValueError(
            f"direction must be one of {allowed}; got '{direction}'"
        )
    if not isinstance(depth, int) or isinstance(depth, bool) or depth < UNLIMITED_DEPTH:
        raise ValueError(f"depth must be an integer >= {UNLIMITED_DEPTH}; got {depth!r}")
    if (
        not isinstance(max_results, int)
        or isinstance(max_results, bool)
        or max_results < 1
    ):
        raise ValueError(f"max_results must be an integer >= 1; got {max_results!r}")

    kind_filter: Optional[Set[EdgeKind]] = None
    if kinds:
        kind_filter = {
            kind if isinstance(kind, EdgeKind) else EdgeKind(kind) for kind in kinds
        }

    excluded = normalize_exclusions(exclusions)

    if start_node_id not in known_node_ids(graph):
        raise UnknownNodeError(start_node_id)

    metadata: Dict[str, Any] = {
        "direction": direction,
        "depth": depth,
        "max_results": max_results,
        "include_unresolved": include_unresolved,
        "edge_kinds": sorted(kind.value for kind in kind_filter) if kind_filter else None,
        "excluded_node_count": len(excluded),
    }

    result = TraversalResult(start_node_id=start_node_id, metadata=metadata)

    # ---- depth zero and start-node exclusion short-circuit ----
    if depth == 0 or start_node_id in excluded:
        result.visited_nodes = [start_node_id]
        result.traversal_depth = 0
        return result

    outgoing, incoming = _build_adjacency(graph)

    visited: Set[str] = {start_node_id}
    visited_nodes: List[str] = [start_node_id]
    path_records: Dict[str, List[str]] = (
        {start_node_id: [start_node_id]} if include_paths else {}
    )
    frontier: List[str] = [start_node_id]

    traversed_edges: List[TraversedEdge] = []
    unresolved_edges: List[TraversedEdge] = []
    ambiguous_edges: List[TraversedEdge] = []

    seen_edge_ids: Set[str] = set()
    returned_edges = 0
    traversal_depth = 0
    truncated = False
    level = 0
    max_level = depth if depth > 0 else None

    while frontier and (max_level is None or level < max_level):
        level += 1
        remaining = max_results - returned_edges

        # Collect this level's eligible edges in a deterministic order.  The
        # scan stops as soon as one more eligible edge than the remaining
        # budget exists, so a very wide level never materializes in full.
        candidates: List[Tuple[GraphEdge, str, str]] = []
        overflow = False
        for node_id in sorted(frontier):
            for edge in _edges_from(node_id, direction, outgoing, incoming):
                edge_id = edge.id or ""
                if edge_id in seen_edge_ids:
                    continue
                if kind_filter is not None and edge.kind not in kind_filter:
                    continue
                if (
                    edge.resolution == ResolutionKind.UNRESOLVED
                    and not include_unresolved
                ):
                    continue
                other = _other_endpoint(edge, node_id, direction)
                if other in excluded:
                    continue

                seen_edge_ids.add(edge_id)
                if len(candidates) >= remaining:
                    # One eligible edge beyond the budget: real truncation.
                    overflow = True
                    break
                candidates.append((edge, other, node_id))
            if overflow:
                break

        candidates.sort(key=lambda item: item[0].id or "")
        new_frontier: Set[str] = set()

        for edge, other, parent in candidates:
            traversed = TraversedEdge(edge=edge, depth=level)
            if edge.resolution == ResolutionKind.UNRESOLVED:
                unresolved_edges.append(traversed)
            elif edge.resolution == ResolutionKind.AMBIGUOUS:
                ambiguous_edges.append(traversed)
            else:
                traversed_edges.append(traversed)

            if other not in visited:
                visited.add(other)
                visited_nodes.append(other)
                new_frontier.add(other)
                if include_paths:
                    path_records[other] = path_records.get(parent, [parent]) + [other]

        returned_edges += len(candidates)
        if candidates:
            traversal_depth = level

        if overflow:
            truncated = True
            break

        frontier = sorted(new_frontier)

    result.visited_nodes = sorted(visited_nodes)
    result.traversed_edges = sorted(traversed_edges, key=_edge_sort_key)
    result.unresolved_edges = sorted(unresolved_edges, key=_edge_sort_key)
    result.ambiguous_edges = sorted(ambiguous_edges, key=_edge_sort_key)
    # Relationship records for visited nodes.  An unresolved or ambiguous
    # relationship has no confirmed destination, so it is returned as a
    # record and never used to expand the frontier.
    visited_set = set(visited_nodes)
    relationship_records = [
        relationship
        for relationship in getattr(graph, "relationships", [])
        if relationship.source_id in visited_set
    ]
    result.ambiguous_relationships = sorted(
        (
            relationship
            for relationship in relationship_records
            if relationship.resolution == RelationshipResolution.AMBIGUOUS
        ),
        key=lambda relationship: (relationship.start_line, relationship.id or ""),
    )
    if include_unresolved:
        result.unresolved_relationships = sorted(
            (
                relationship
                for relationship in relationship_records
                if relationship.resolution
                in (
                    RelationshipResolution.UNRESOLVED,
                    RelationshipResolution.EXTERNAL,
                    RelationshipResolution.DYNAMIC,
                )
            ),
            key=lambda relationship: (relationship.start_line, relationship.id or ""),
        )
    metadata["unresolved_relationship_count"] = len(
        result.unresolved_relationships
    )
    metadata["ambiguous_relationship_count"] = len(
        result.ambiguous_relationships
    )

    result.traversal_depth = traversal_depth
    result.truncated = truncated
    if include_paths:
        result.paths = [
            path_records[node]
            for node in sorted(visited_nodes)
            if node in path_records
        ]
    return result
