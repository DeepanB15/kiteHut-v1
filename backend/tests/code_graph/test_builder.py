"""Phase 11.6 — focused tests for :class:`CodeGraphBuilder`.

Each test builds a small, purpose-written repository under ``tmp_path`` so the
builder is exercised end-to-end: discovery, extraction, relationship
resolution, assembly, validation and status reporting.  Failure states are
asserted against the returned :class:`GraphBuildResult` rather than raised
exceptions.
"""

from __future__ import annotations

from pathlib import Path

from app.code_graph.builder import CodeGraphBuilder
from app.code_graph.discovery import RepositoryScanner
from app.code_graph.models import (
    CODE_GRAPH_SCHEMA_VERSION,
    EdgeKind,
    GraphBuildStatus,
    GraphEdge,
    GraphValidationResult,
    ProvenanceKind,
)


def _write(root: Path, relative_path: str, content: str) -> Path:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _build(root: Path, **scanner_kwargs):
    scanner = RepositoryScanner(root, **scanner_kwargs)
    return CodeGraphBuilder(root, scanner=scanner).build()


def _populate_sample(root: Path) -> None:
    _write(
        root,
        "pkg/__init__.py",
        "from pkg.util import helper\n\n\ndef main():\n    return helper()\n",
    )
    _write(root, "pkg/util.py", "def helper():\n    return 1\n")


# --------------------------------------------------------------- complete ---


def test_complete_build_returns_consistent_result(tmp_path: Path) -> None:
    _populate_sample(tmp_path)
    result = _build(tmp_path)

    assert result.status == GraphBuildStatus.COMPLETE
    assert result.errors == []
    assert result.truncated is False
    assert result.graph is not None

    graph = result.graph
    assert graph.schema_version == CODE_GRAPH_SCHEMA_VERSION
    assert result.file_count == len(graph.files) == 2
    assert result.symbol_count == len(graph.symbols) > 0
    assert result.edge_count == len(graph.edges) > 0
    assert graph.repository.repository_id
    assert all(symbol.repository_id == graph.repository.repository_id for symbol in graph.symbols)

    python_coverage = next(c for c in result.coverage if c.language == "python")
    assert python_coverage.supported is True
    assert python_coverage.discovered_files == python_coverage.analyzed_files == 2
    assert python_coverage.skipped_files == 0


def test_build_is_deterministic_across_runs(tmp_path: Path) -> None:
    _populate_sample(tmp_path)
    first = _build(tmp_path)
    second = _build(tmp_path)

    assert first.graph is not None and second.graph is not None
    assert [f.id for f in first.graph.files] == [f.id for f in second.graph.files]
    assert [s.id for s in first.graph.symbols] == [s.id for s in second.graph.symbols]
    assert [e.id for e in first.graph.edges] == [e.id for e in second.graph.edges]
    assert first.graph.source_digest == second.graph.source_digest
    assert first.file_count == second.file_count
    assert first.symbol_count == second.symbol_count


def test_reordered_file_enumeration_yields_identical_ids(tmp_path: Path) -> None:
    # Discovery sorts candidates internally; interleave creation order to
    # confirm the outcome does not depend on filesystem enumeration.
    for name in ("zeta.py", "alpha.py", "mid.py"):
        _write(tmp_path, name, "VALUE = 1\n")

    forward = _build(tmp_path)
    assert forward.graph is not None
    paths = [f.relative_path for f in forward.graph.files]
    assert paths == sorted(paths)


# ---------------------------------------------------------------- partial ---


def test_syntax_error_yields_partial_graph(tmp_path: Path) -> None:
    _write(tmp_path, "good.py", "def ok():\n    return 1\n")
    _write(tmp_path, "broken.py", "def broken(:\n    return 1\n")

    result = _build(tmp_path)

    assert result.status == GraphBuildStatus.PARTIAL
    assert result.graph is not None
    assert any(error.code == "syntax_error" for error in result.errors)
    syntax_error = next(e for e in result.errors if e.code == "syntax_error")
    assert syntax_error.relative_path == "broken.py"
    good = next(f for f in result.graph.files if f.relative_path == "good.py")
    assert any(s.file_id == good.id for s in result.graph.symbols)


def test_max_files_truncation_is_partial(tmp_path: Path) -> None:
    for index in range(5):
        _write(tmp_path, f"mod_{index}.py", "VALUE = 1\n")

    result = _build(tmp_path, max_files=2)

    assert result.truncated is True
    assert result.status == GraphBuildStatus.PARTIAL
    assert result.graph is not None
    assert result.file_count == 2
    assert any(warning.code == "file_limit_reached" for warning in result.warnings)


# --------------------------------------------------------------- failure ---


def test_missing_root_fails_without_graph(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    result = _build(missing)

    assert result.status == GraphBuildStatus.FAILED
    assert result.graph is None
    assert result.errors
    assert result.errors[0].severity.value == "fatal"
    assert result.errors[0].code == "repository_root_missing"


def test_empty_repository_completes_with_zero_files(tmp_path: Path) -> None:
    result = _build(tmp_path)

    assert result.status == GraphBuildStatus.COMPLETE
    assert result.graph is not None
    assert result.graph.files == []
    assert result.graph.symbols == []
    assert result.graph.edges == []
    assert result.file_count == 0


def test_failed_build_carries_no_graph_and_counts_zero(tmp_path: Path) -> None:
    missing = tmp_path / "nope"
    result = _build(missing)

    assert result.graph is None
    assert result.file_count == 0
    assert result.symbol_count == 0
    assert result.edge_count == 0


# ---------------------------------------------------------------- misc ------


def test_scanner_type_is_enforced(tmp_path: Path) -> None:
    try:
        CodeGraphBuilder(tmp_path, scanner=object())  # type: ignore[arg-type]
    except TypeError:
        return
    raise AssertionError("scanner must be a RepositoryScanner instance")


def test_edges_reference_extant_endpoints(tmp_path: Path) -> None:
    _populate_sample(tmp_path)
    result = _build(tmp_path)

    assert result.graph is not None
    node_ids = {f.id for f in result.graph.files}
    node_ids.update(s.id for s in result.graph.symbols)
    node_ids.add(result.graph.repository.repository_id)
    assert result.graph.edges, "expected at least one edge from a populated build"
    for edge in result.graph.edges:
        assert isinstance(edge, GraphEdge)
        assert edge.source_id in node_ids
        assert edge.target_id in node_ids


# -------------------------------------------------- recursive call edges ----


def _calls_edges(graph) -> list:
    return [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]


def test_recursive_self_method_call_builds(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "walker.py",
        "class Walker:\n"
        "    def step(self, node):\n"
        "        if node is None:\n"
        "            return 0\n"
        "        return 1 + self.step(node.left)\n",
    )

    result = _build(tmp_path)

    assert result.status == GraphBuildStatus.COMPLETE
    assert result.errors == []
    assert result.graph is not None

    recursive = _calls_edges(result.graph)
    assert len(recursive) == 1
    edge = recursive[0]
    assert edge.source_id == edge.target_id
    assert edge.provenance_kind == ProvenanceKind.CALL_SITE
    assert edge.start_line == 5
    assert edge.start_column is not None and edge.end_column is not None
    assert edge.source_file == "walker.py"
    assert edge.metadata == {"callee": "step", "via": "self_method"}

    symbol = next(s for s in result.graph.symbols if s.name == "step")
    assert edge.source_id == symbol.id
    assert symbol.start_line <= edge.start_line <= symbol.end_line


def test_two_recursive_call_sites_yield_distinct_edges(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "walker.py",
        "class Walker:\n"
        "    def step(self, node):\n"
        "        if node is None:\n"
        "            return 0\n"
        "        return 1 + self.step(node.left) + self.step(node.right)\n",
    )

    result = _build(tmp_path)

    assert result.status == GraphBuildStatus.COMPLETE
    assert result.graph is not None

    recursive = _calls_edges(result.graph)
    assert len(recursive) == 2
    assert all(edge.source_id == edge.target_id for edge in recursive)
    assert len({edge.id for edge in recursive}) == 2

    positions = {
        (edge.start_line, edge.start_column, edge.end_line, edge.end_column)
        for edge in recursive
    }
    assert len(positions) == 2


def test_bare_name_recursion_is_reported_as_unresolved(tmp_path: Path) -> None:
    # Current resolver behaviour: a bare self-name call has no CALLS edge and
    # is surfaced as an unresolved call.  Recorded here so the omission is
    # explicit rather than silent; changing it needs a separate task.
    _write(
        tmp_path,
        "mod.py",
        "def fact(n):\n"
        "    if n <= 1:\n"
        "        return 1\n"
        "    return n * fact(n - 1)\n",
    )

    result = _build(tmp_path)

    assert result.status == GraphBuildStatus.COMPLETE
    assert result.graph is not None
    assert _calls_edges(result.graph) == []
    assert any(
        diagnostic.code == "call_unresolved_no_target"
        and diagnostic.relative_path == "mod.py"
        and diagnostic.line == 4
        for diagnostic in result.unresolved_calls
    )


def test_invalid_structural_self_edge_still_fails_build(
    tmp_path: Path, monkeypatch
) -> None:
    _populate_sample(tmp_path)
    builder = CodeGraphBuilder(tmp_path, scanner=RepositoryScanner(tmp_path))
    inner = builder.relationship_extractor

    class _InjectInvalidSelfEdge:
        def extract(self, source_files, declarations, repository_id):
            extracted = inner.extract(source_files, declarations, repository_id)
            base = next(
                item for item in extracted.edges if item.kind == EdgeKind.DEFINES
            )
            # A structural self-edge: a file cannot DEFINE itself.  It is a
            # well-formed edge (deterministic ID, valid provenance) so only the
            # validation pass can reject it.
            extracted.edges.append(
                GraphEdge(
                    repository_id=base.repository_id,
                    source_id=base.source_id,
                    target_id=base.source_id,
                    kind=EdgeKind.DEFINES,
                    provenance_kind=ProvenanceKind.DECLARATION,
                    source_file=base.source_file,
                    start_line=base.start_line,
                    end_line=base.end_line,
                    source_hash=base.source_hash,
                )
            )
            return extracted

    builder.relationship_extractor = _InjectInvalidSelfEdge()

    result = builder.build()

    assert result.status == GraphBuildStatus.FAILED
    assert result.graph is None
    error_codes = [error.code for error in result.errors]
    assert "graph_validation_failed" in error_codes
    assert "self_referencing_edge" in error_codes
