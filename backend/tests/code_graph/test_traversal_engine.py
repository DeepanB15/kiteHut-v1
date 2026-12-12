"""Contract tests for the shared Code Graph traversal engine.

These tests drive ``app.code_graph.traversal.traverse`` directly, so the
semantics every surface (CLI, MCP) depends on are pinned without going through
an adapter.  Adapter-level parsing/output is covered by ``test_traverse_cli.py``
and ``knowledge/test_mcp_cli.py``.

Fixture graph (all edges written in a fixed order, identities are computed):
    pkg/a.py  --imports--> pkg/b.py  --imports--> pkg/c.py  --imports--> pkg/a.py
    pkg/a.py  --defines--> a_entry   --calls----> b_helper
    pkg/b.py  --defines--> b_helper
    pkg/c.py  --defines--> c_helper
    repository --contains--> each file
"""

from __future__ import annotations

import pytest

from app.code_graph.models import (
    CodeGraph,
    EdgeKind,
    FileNode,
    GraphEdge,
    ProvenanceKind,
    RepositoryNode,
    ResolutionKind,
    SymbolKind,
    SymbolNode,
    compute_repository_id,
    sha256_hex,
)
from app.code_graph.traversal import (
    UnknownNodeError,
    known_node_ids,
    normalize_exclusions,
    parse_edge_kinds,
    parse_node_exclusions,
    traverse,
)


SOURCE_DIGEST = sha256_hex("engine-test-snapshot")
REPO_ID = compute_repository_id(repository_key="kitehut-traversal-tests")


def _file(repository: RepositoryNode, relative_path: str) -> FileNode:
    return FileNode(
        repository_id=repository.repository_id,
        relative_path=relative_path,
        language="python",
        content_hash=sha256_hex(f"contents of {relative_path}"),
        line_count=4,
        byte_size=40,
    )


def _symbol(file: FileNode, name: str) -> SymbolNode:
    return SymbolNode(
        repository_id=file.repository_id,
        file_id=file.id,
        relative_path=file.relative_path,
        name=name,
        qualified_name=f"{file.relative_path[:-3].replace('/', '.')}.{name}",
        kind=SymbolKind.FUNCTION,
        start_line=1,
        end_line=2,
        start_column=1,
        end_column=10,
        source_hash=file.content_hash,
    )


def _contains(repository: RepositoryNode, target: FileNode) -> GraphEdge:
    return GraphEdge(
        repository_id=repository.repository_id,
        source_id=repository.repository_id,
        target_id=target.id,
        kind=EdgeKind.CONTAINS,
        provenance_kind=ProvenanceKind.DISCOVERED_PATH,
        source_file=target.relative_path,
        source_hash=target.content_hash,
    )


def _defines(file: FileNode, symbol: SymbolNode) -> GraphEdge:
    return GraphEdge(
        repository_id=file.repository_id,
        source_id=file.id,
        target_id=symbol.id,
        kind=EdgeKind.DEFINES,
        provenance_kind=ProvenanceKind.DECLARATION,
        source_file=file.relative_path,
        start_line=symbol.start_line,
        end_line=symbol.end_line,
        source_hash=file.content_hash,
    )


def _imports(source: FileNode, target: FileNode) -> GraphEdge:
    return GraphEdge(
        repository_id=source.repository_id,
        source_id=source.id,
        target_id=target.id,
        kind=EdgeKind.IMPORTS,
        provenance_kind=ProvenanceKind.IMPORT_STATEMENT,
        source_file=source.relative_path,
        start_line=1,
        end_line=1,
        start_column=1,
        end_column=12,
        source_hash=source.content_hash,
    )


def _calls(caller: SymbolNode, callee: SymbolNode) -> GraphEdge:
    return GraphEdge(
        repository_id=caller.repository_id,
        source_id=caller.id,
        target_id=callee.id,
        kind=EdgeKind.CALLS,
        provenance_kind=ProvenanceKind.CALL_SITE,
        source_file=caller.relative_path,
        start_line=3,
        end_line=3,
        start_column=4,
        end_column=10,
        source_hash=caller.source_hash,
    )


def build_graph() -> CodeGraph:
    repository = RepositoryNode(
        repository_id=REPO_ID,
        name="traversal-tests",
        source_digest=SOURCE_DIGEST,
    )
    file_a = _file(repository, "pkg/a.py")
    file_b = _file(repository, "pkg/b.py")
    file_c = _file(repository, "pkg/c.py")
    symbol_a = _symbol(file_a, "entry")
    symbol_b = _symbol(file_b, "helper")
    symbol_c = _symbol(file_c, "other")

    edges = [
        _contains(repository, file_a),
        _contains(repository, file_b),
        _contains(repository, file_c),
        _defines(file_a, symbol_a),
        _defines(file_b, symbol_b),
        _defines(file_c, symbol_c),
        _imports(file_a, file_b),
        _imports(file_b, file_c),
        _imports(file_c, file_a),
        _calls(symbol_a, symbol_b),
    ]
    return CodeGraph(
        repository=repository,
        files=[file_a, file_b, file_c],
        symbols=[symbol_a, symbol_b, symbol_c],
        edges=edges,
    )


@pytest.fixture
def graph() -> CodeGraph:
    return build_graph()


@pytest.fixture
def ids(graph) -> dict:
    """Stable access to the node and edge IDs used by the tests."""
    files = {file.relative_path: file.id for file in graph.files}
    symbols = {symbol.name: symbol.id for symbol in graph.symbols}
    edges = {
        (edge.kind.value, edge.source_id, edge.target_id): edge
        for edge in graph.edges
    }
    return {"files": files, "symbols": symbols, "edges": edges, "repo": REPO_ID}


def _edge_ids(collection) -> list:
    return [traversed.edge.id for traversed in collection]


# ---------------------------------------------------------------------------
# Direction
# ---------------------------------------------------------------------------


def test_out_traverses_only_outgoing_edges(graph, ids):
    result = traverse(
        graph,
        ids["files"]["pkg/b.py"],
        direction="out",
        kinds={EdgeKind.IMPORTS},
        depth=1,
    )

    assert result.visited_nodes == sorted([ids["files"]["pkg/b.py"], ids["files"]["pkg/c.py"]])
    assert len(result.traversed_edges) == 1
    assert result.traversed_edges[0].edge.target_id == ids["files"]["pkg/c.py"]
    assert result.traversal_depth == 1


def test_in_traverses_only_incoming_edges(graph, ids):
    result = traverse(
        graph,
        ids["files"]["pkg/b.py"],
        direction="in",
        kinds={EdgeKind.IMPORTS},
        depth=1,
    )

    assert ids["files"]["pkg/a.py"] in result.visited_nodes
    assert ids["files"]["pkg/c.py"] not in result.visited_nodes
    assert len(result.traversed_edges) == 1
    assert result.traversed_edges[0].edge.source_id == ids["files"]["pkg/a.py"]


def test_both_follows_incoming_and_outgoing_edges(graph, ids):
    result = traverse(
        graph,
        ids["files"]["pkg/b.py"],
        direction="both",
        kinds={EdgeKind.IMPORTS},
        depth=1,
    )

    assert {ids["files"]["pkg/a.py"], ids["files"]["pkg/c.py"]} <= set(
        result.visited_nodes
    )
    assert len(result.traversed_edges) == 2


def test_both_returns_each_shared_edge_once(graph, ids):
    """An edge reached from both endpoints is reported once, at the shallower depth."""
    result = traverse(graph, ids["files"]["pkg/a.py"], direction="both")

    edge_ids = _edge_ids(result.traversed_edges)
    assert len(edge_ids) == len(set(edge_ids))


def test_invalid_direction_is_rejected(graph, ids):
    with pytest.raises(ValueError, match="direction must be one of"):
        traverse(graph, ids["files"]["pkg/a.py"], direction="sideways")


# ---------------------------------------------------------------------------
# Depth
# ---------------------------------------------------------------------------


def test_depth_zero_returns_only_the_start_node(graph, ids):
    result = traverse(graph, ids["files"]["pkg/a.py"], depth=0)

    assert result.visited_nodes == [ids["files"]["pkg/a.py"]]
    assert result.traversed_edges == []
    assert result.traversal_depth == 0
    assert result.truncated is False
    assert result.paths is None


def test_depth_one_stops_after_one_hop(graph, ids):
    result = traverse(graph, ids["repo"], depth=1, kinds={EdgeKind.CONTAINS})

    assert len(result.traversed_edges) == 3
    assert result.traversal_depth == 1
    assert all(edge.depth == 1 for edge in result.traversed_edges)


def test_depth_reports_the_deepest_traversed_level(graph, ids):
    result = traverse(graph, ids["repo"], depth=2, kinds={EdgeKind.CONTAINS, EdgeKind.DEFINES})

    assert result.traversal_depth == 2
    assert {edge.depth for edge in result.traversed_edges} == {1, 2}


def test_depth_below_minus_one_is_rejected(graph, ids):
    for depth in (-2, -100):
        with pytest.raises(ValueError, match="depth must be an integer"):
            traverse(graph, ids["files"]["pkg/a.py"], depth=depth)


def test_unlimited_depth_terminates_on_a_cycle(graph, ids):
    result = traverse(graph, ids["files"]["pkg/a.py"], direction="both")

    # The fixture imports form a three-file cycle; a bounded, single-visit BFS
    # returns promptly instead of looping until a synthetic level cap.
    assert set(result.visited_nodes) == set(ids["files"].values()) | set(
        ids["symbols"].values()
    ) | {ids["repo"]}
    assert result.truncated is False


# ---------------------------------------------------------------------------
# Truncation semantics
# ---------------------------------------------------------------------------


def test_zero_eligible_edges_is_not_truncated(graph, ids):
    result = traverse(
        graph, ids["symbols"]["helper"], kinds={EdgeKind.CALLS}, max_results=1
    )

    assert result.traversed_edges == []
    assert result.truncated is False


def test_fewer_results_than_the_limit_is_not_truncated(graph, ids):
    result = traverse(
        graph, ids["files"]["pkg/a.py"], kinds={EdgeKind.IMPORTS}, depth=1, max_results=50
    )

    assert len(result.traversed_edges) == 1
    assert result.truncated is False


def test_exact_limit_with_no_additional_results_is_not_truncated(graph, ids):
    """Returning exactly ``max_results`` edges is not truncation by itself."""
    result = traverse(
        graph, ids["repo"], depth=1, kinds={EdgeKind.CONTAINS}, max_results=3
    )

    assert len(result.traversed_edges) == 3
    assert result.truncated is False


def test_exact_limit_with_additional_results_is_truncated(graph, ids):
    result = traverse(
        graph, ids["files"]["pkg/a.py"], kinds={EdgeKind.IMPORTS}, depth=2, max_results=1
    )

    # a -> b is returned; b -> c is eligible but omitted.
    assert len(result.traversed_edges) == 1
    assert result.truncated is True


def test_more_results_than_the_limit_is_truncated(graph, ids):
    result = traverse(graph, ids["repo"], depth=1, kinds={EdgeKind.CONTAINS}, max_results=2)

    assert len(result.traversed_edges) == 2
    assert result.truncated is True


def test_filtered_results_at_the_boundary(graph, ids):
    # Only one CALLS edge exists in the fixture; asking for exactly one is exact.
    exact = traverse(
        graph, ids["symbols"]["entry"], kinds={EdgeKind.CALLS}, max_results=1
    )
    assert len(exact.traversed_edges) == 1
    assert exact.truncated is False

    # The repository has more eligible edges than one when kinds are unfiltered.
    unfiltered = traverse(graph, ids["repo"], max_results=1)
    assert len(unfiltered.traversed_edges) == 1
    assert unfiltered.truncated is True


def test_exclusions_at_the_boundary(graph, ids):
    excluded = ids["files"]["pkg/c.py"]
    result = traverse(
        graph,
        ids["repo"],
        depth=1,
        kinds={EdgeKind.CONTAINS},
        exclusions={excluded},
        max_results=2,
    )

    assert len(result.traversed_edges) == 2
    assert excluded not in result.visited_nodes
    assert result.truncated is False


def test_mixed_resolution_categories_share_one_limit(graph, ids):
    _mark(graph, ids, EdgeKind.IMPORTS, "pkg/a.py", "pkg/b.py", ResolutionKind.UNRESOLVED)
    _mark(graph, ids, EdgeKind.IMPORTS, "pkg/b.py", "pkg/c.py", ResolutionKind.AMBIGUOUS)

    result = traverse(
        graph,
        ids["files"]["pkg/a.py"],
        kinds={EdgeKind.IMPORTS},
        depth=2,
        include_unresolved=True,
        max_results=2,
    )

    total = (
        len(result.traversed_edges)
        + len(result.unresolved_edges)
        + len(result.ambiguous_edges)
    )
    assert total == 2
    assert len(result.unresolved_edges) == 1
    assert len(result.ambiguous_edges) == 1
    assert result.truncated is False


# ---------------------------------------------------------------------------
# include_unresolved and ambiguous edges
# ---------------------------------------------------------------------------


def _mark(graph, ids, kind, source, target, resolution):
    """Re-label an existing edge's resolution state in place (test-only)."""

    def node_id(name: str) -> str:
        return ids["files"].get(name) or ids["symbols"][name]

    ids["edges"][(kind.value, node_id(source), node_id(target))].resolution = (
        resolution
    )


def test_unresolved_edges_are_omitted_by_default(graph, ids):
    _mark(graph, ids, EdgeKind.IMPORTS, "pkg/a.py", "pkg/b.py", ResolutionKind.UNRESOLVED)

    result = traverse(
        graph, ids["files"]["pkg/a.py"], kinds={EdgeKind.IMPORTS}, depth=1
    )

    assert result.unresolved_edges == []
    assert result.traversed_edges == []
    # An unresolved edge is not traversed through.
    assert result.visited_nodes == [ids["files"]["pkg/a.py"]]


def test_include_unresolved_returns_unresolved_edges(graph, ids):
    _mark(graph, ids, EdgeKind.IMPORTS, "pkg/a.py", "pkg/b.py", ResolutionKind.UNRESOLVED)

    result = traverse(
        graph,
        ids["files"]["pkg/a.py"],
        kinds={EdgeKind.IMPORTS},
        depth=1,
        include_unresolved=True,
    )

    assert _edge_ids(result.unresolved_edges) == [
        ids["edges"][
            (
                EdgeKind.IMPORTS.value,
                ids["files"]["pkg/a.py"],
                ids["files"]["pkg/b.py"],
            )
        ].id
    ]
    assert result.traversed_edges == []
    assert ids["files"]["pkg/b.py"] in result.visited_nodes


def test_ambiguous_edges_are_always_returned(graph, ids):
    _mark(graph, ids, EdgeKind.IMPORTS, "pkg/a.py", "pkg/b.py", ResolutionKind.AMBIGUOUS)

    without_flag = traverse(
        graph, ids["files"]["pkg/a.py"], kinds={EdgeKind.IMPORTS}, depth=1
    )
    with_flag = traverse(
        graph,
        ids["files"]["pkg/a.py"],
        kinds={EdgeKind.IMPORTS},
        depth=1,
        include_unresolved=True,
    )

    assert len(without_flag.ambiguous_edges) == 1
    assert without_flag.traversed_edges == []
    assert _edge_ids(without_flag.ambiguous_edges) == _edge_ids(with_flag.ambiguous_edges)


def test_omitted_unresolved_edges_are_not_traversed_or_counted(graph, ids):
    """A skipped unresolved edge consumes neither the budget nor the frontier."""
    _mark(graph, ids, EdgeKind.IMPORTS, "pkg/a.py", "pkg/b.py", ResolutionKind.UNRESOLVED)

    result = traverse(
        graph,
        ids["files"]["pkg/a.py"],
        kinds={EdgeKind.IMPORTS},
        max_results=1,
    )

    assert result.traversed_edges == []
    assert result.visited_nodes == [ids["files"]["pkg/a.py"]]
    assert result.traversal_depth == 0
    assert result.truncated is False


# ---------------------------------------------------------------------------
# Start node, exclusions and validation
# ---------------------------------------------------------------------------


def test_unknown_start_node_raises(graph, ids):
    with pytest.raises(UnknownNodeError) as error:
        traverse(graph, "not:a:node")

    assert isinstance(error.value, ValueError)
    assert error.value.node_id == "not:a:node"
    assert "Unknown start node" in str(error.value)


def test_excluding_the_start_node_visits_but_does_not_expand(graph, ids):
    start = ids["files"]["pkg/a.py"]
    result = traverse(graph, start, exclusions={start})

    assert result.visited_nodes == [start]
    assert result.traversed_edges == []
    assert result.traversal_depth == 0


def test_excluded_nodes_are_not_visited(graph, ids):
    excluded = ids["files"]["pkg/b.py"]
    result = traverse(
        graph, ids["files"]["pkg/a.py"], direction="out", exclusions={excluded}
    )

    assert excluded not in result.visited_nodes
    assert all(
        edge.edge.target_id != excluded for edge in result.traversed_edges
    )


def test_max_results_must_be_positive(graph, ids):
    for value in (0, -1):
        with pytest.raises(ValueError, match="max_results must be an integer >= 1"):
            traverse(graph, ids["files"]["pkg/a.py"], max_results=value)


def test_invalid_kind_value_is_rejected(graph, ids):
    with pytest.raises(ValueError):
        traverse(graph, ids["files"]["pkg/a.py"], kinds={"not-a-kind"})


def test_empty_kind_filter_means_all_kinds(graph, ids):
    assert traverse(graph, ids["repo"], kinds=set()) == traverse(graph, ids["repo"])


# ---------------------------------------------------------------------------
# Determinism and provenance
# ---------------------------------------------------------------------------


def test_repeated_calls_are_identical(graph, ids):
    first = traverse(graph, ids["repo"], include_paths=True)
    second = traverse(graph, ids["repo"], include_paths=True)

    assert first == second


def test_ordering_is_deterministic_and_sorted(graph, ids):
    result = traverse(graph, ids["repo"], include_paths=True)

    assert result.visited_nodes == sorted(result.visited_nodes)
    assert result.traversed_edges == sorted(
        result.traversed_edges, key=lambda te: (te.depth, te.edge.id or "")
    )


def test_paths_start_at_the_start_node_and_cover_visited_nodes(graph, ids):
    result = traverse(graph, ids["repo"], include_paths=True)

    assert result.paths
    assert all(path[0] == ids["repo"] for path in result.paths)
    assert {node for path in result.paths for node in path} == set(result.visited_nodes)


def test_edge_provenance_is_preserved(graph, ids):
    result = traverse(graph, ids["files"]["pkg/a.py"], kinds={EdgeKind.IMPORTS})

    edge = result.traversed_edges[0].edge
    assert edge.source_file == "pkg/a.py"
    assert edge.provenance_kind == ProvenanceKind.IMPORT_STATEMENT
    assert edge.start_line == 1 and edge.end_column == 12
    assert edge.resolution == ResolutionKind.RESOLVED
    assert edge.id == ids["edges"][
        (EdgeKind.IMPORTS.value, ids["files"]["pkg/a.py"], ids["files"]["pkg/b.py"])
    ].id


def test_traversal_does_not_mutate_the_graph(graph, ids):
    before = (
        [edge.id for edge in graph.edges],
        [edge.resolution for edge in graph.edges],
        len(graph.files),
        len(graph.symbols),
    )
    traverse(graph, ids["repo"])
    after = (
        [edge.id for edge in graph.edges],
        [edge.resolution for edge in graph.edges],
        len(graph.files),
        len(graph.symbols),
    )

    assert before == after


# ---------------------------------------------------------------------------
# Shared parsing helpers
# ---------------------------------------------------------------------------


def test_parse_edge_kinds_trims_and_drops_empty_entries():
    assert parse_edge_kinds(" imports , calls ") == {
        EdgeKind.IMPORTS,
        EdgeKind.CALLS,
    }
    assert parse_edge_kinds("") is None
    assert parse_edge_kinds(" , ") is None
    assert parse_edge_kinds(None) is None


def test_parse_edge_kinds_rejects_unknown_values_with_guidance():
    with pytest.raises(ValueError) as error:
        parse_edge_kinds("imports,bogus")

    message = str(error.value)
    assert "unknown edge kind 'bogus'" in message
    assert "contains, defines, imports, calls" in message


def test_parse_node_exclusions_trims_and_drops_empty_entries():
    assert parse_node_exclusions(" a , ,b ") == {"a", "b"}
    assert parse_node_exclusions("") is None
    assert parse_node_exclusions(" , ") is None


def test_normalize_exclusions_accepts_iterables():
    assert normalize_exclusions(None) == set()
    assert normalize_exclusions({" a ", "", "b"}) == {"a", "b"}


def test_known_node_ids_covers_repository_files_and_symbols(graph, ids):
    known = known_node_ids(graph)

    assert ids["repo"] in known
    assert set(ids["files"].values()) <= known
    assert set(ids["symbols"].values()) <= known
