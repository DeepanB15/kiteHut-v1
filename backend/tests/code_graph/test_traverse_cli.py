"""Tests for `kitehut traverse`.

Every test runs the real command through ``click.testing.CliRunner`` against a
throwaway directory, so exit codes, stdout/stderr separation and JSON output are
exercised exactly as a user sees them.

Exit-code contract under test::

    0  traversal completed (truncation is reported in the payload, not an error)
    1  graph build or traversal failure, including an unknown start node
    2  usage error (raised by click or by ``--kinds`` validation)

Before this fix the command raised ``NameError`` on every human-readable run
(missing ``print_bullet`` import), raised ``NameError`` whenever ``--kinds`` was
used (missing ``EdgeKind`` import) and silently ignored ``--json``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from app.cli.commands import traverse_cmd as traverse_module
from app.cli.main import cli
from app.code_graph.models import (
    DiagnosticSeverity,
    GraphBuildResult,
    GraphBuildStatus,
    GraphDiagnostic,
    ResolutionKind,
)


PACKAGE = {
    "pkg/__init__.py": "",
    "pkg/b.py": (
        "def helper():\n"
        "    return 1\n"
        "\n"
        "\n"
        "def unused():\n"
        "    return 2\n"
    ),
    "pkg/a.py": (
        "from pkg.b import helper\n"
        "\n"
        "\n"
        "def entry():\n"
        "    return helper()\n"
    ),
}


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A throwaway directory containing two intra-package imports."""
    root = tmp_path / "repo"
    for relative, text in PACKAGE.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    return root


def _build(root: Path):
    """Build a real graph for ``root`` (used to discover node IDs)."""
    return traverse_module.CodeGraphBuilder(str(root)).build().graph


def _invoke(runner: CliRunner, *args: str):
    return runner.invoke(cli, ["traverse", *args])


# ---------------------------------------------------------------------------
# Basic traversal
# ---------------------------------------------------------------------------


def test_basic_traversal_reports_nodes_and_edges(runner, repo):
    result = _invoke(runner, str(repo))

    assert result.exit_code == 0, result.stderr
    assert "Traversal:" in result.stdout
    assert "Visited nodes:" in result.stdout
    assert "Traversed edges:" in result.stdout
    assert "Unresolved edges:" in result.stdout
    assert "Ambiguous edges:" in result.stdout
    assert "Truncated: False" in result.stdout
    assert "Edge kind distribution:" in result.stdout
    # stderr stays clean on success
    assert result.stderr == ""


def test_traversal_from_explicit_file_id_honours_depth(runner, repo):
    graph = _build(repo)
    file_id = next(f.id for f in graph.files if f.relative_path == "pkg/b.py")

    result = _invoke(runner, str(repo), file_id, "--depth", "1")

    assert result.exit_code == 0, result.stderr
    assert f"Traversal: {file_id}" in result.stdout
    assert "Depth: 1" in result.stdout


def test_depth_zero_returns_only_the_start_node(runner, repo):
    result = _invoke(runner, str(repo), "--depth", "0", "--json")

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["traversal_depth"] == 0
    assert len(payload["visited_nodes"]) == 1
    assert payload["traversed_edges"] == []


def test_edge_kinds_filter_limits_the_distribution(runner, repo):
    graph = _build(repo)
    symbol_id = next(
        s.id for s in graph.symbols if s.qualified_name == "pkg/a.entry"
    )

    result = _invoke(runner, str(repo), symbol_id, "--kinds", "imports,calls")

    assert result.exit_code == 0, result.stderr
    assert "calls:" in result.stdout
    assert "contains:" not in result.stdout
    assert "defines:" not in result.stdout
    assert "imports:" not in result.stdout


def test_max_results_truncation_is_reported(runner, repo):
    result = _invoke(runner, str(repo), "--max-results", "2", "--json")

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["truncated"] is True
    total = (
        len(payload["traversed_edges"])
        + len(payload["unresolved_edges"])
        + len(payload["ambiguous_edges"])
    )
    assert total <= 2


def test_exact_limit_is_not_reported_as_truncation(runner, repo):
    """Returning exactly --max-results edges is not truncation."""
    # The fixture repository has three files, i.e. exactly three
    # repository -> file `contains` edges at depth 1.
    exact = _invoke(
        runner,
        str(repo),
        "--depth",
        "1",
        "--kinds",
        "contains",
        "--max-results",
        "3",
        "--json",
    )
    assert exact.exit_code == 0, exact.stderr
    payload = json.loads(exact.stdout)
    assert len(payload["traversed_edges"]) == 3
    assert payload["truncated"] is False

    short = _invoke(
        runner,
        str(repo),
        "--depth",
        "1",
        "--kinds",
        "contains",
        "--max-results",
        "2",
        "--json",
    )
    assert short.exit_code == 0, short.stderr
    capped = json.loads(short.stdout)
    assert len(capped["traversed_edges"]) == 2
    assert capped["truncated"] is True


def test_both_direction_follows_incoming_edges(runner, repo):
    graph = _build(repo)
    b_file = next(f.id for f in graph.files if f.relative_path == "pkg/b.py")
    a_file = next(f.id for f in graph.files if f.relative_path == "pkg/a.py")

    payload = json.loads(
        _invoke(
            runner,
            str(repo),
            b_file,
            "--direction",
            "both",
            "--kinds",
            "imports",
            "--depth",
            "1",
            "--json",
        ).stdout
    )

    # pkg/a.py imports pkg/b.py, so `both` must reach the importer.
    assert a_file in payload["visited_nodes"]
    assert payload["traversal_depth"] == 1


# ---------------------------------------------------------------------------
# Invalid node
# ---------------------------------------------------------------------------


def test_invalid_node_exits_1_and_reports_on_stderr(runner, repo):
    result = _invoke(runner, str(repo), "not:a:real:node")

    assert result.exit_code == 1
    assert "Unknown start node" in result.stderr
    assert "not:a:real:node" in result.stderr
    # nothing is printed to stdout for a failed traversal
    assert result.stdout == ""

    json_result = _invoke(runner, str(repo), "not:a:real:node", "--json")
    assert json_result.exit_code == 1
    assert json_result.stdout == ""
    assert "Unknown start node" in json_result.stderr


# ---------------------------------------------------------------------------
# JSON output
# ---------------------------------------------------------------------------


def test_json_output_is_valid_sorted_and_deterministic(runner, repo):
    first = _invoke(runner, str(repo), "--json")
    second = _invoke(runner, str(repo), "--json")

    assert first.exit_code == 0, first.stderr
    payload = json.loads(first.stdout)  # stdout must be JSON only

    assert set(payload) >= {
        "start_node_id",
        "traversal_depth",
        "visited_nodes",
        "traversed_edges",
        "unresolved_edges",
        "ambiguous_edges",
        "truncated",
    }
    # sorted keys: the first key of the object is the alphabetically first one
    assert list(payload)[0] == sorted(payload)[0]
    # no timestamps or machine paths: byte-identical across runs
    assert first.stdout == second.stdout
    assert "\\\\" not in first.stdout or "/" in first.stdout

    edge = payload["traversed_edges"][0]
    assert {
        "edge_id",
        "kind",
        "provenance_kind",
        "resolution",
        "discovery_method",
        "source_file",
        "depth",
    } <= set(edge)


def test_json_paths_are_emitted_when_requested(runner, repo):
    without_paths = json.loads(_invoke(runner, str(repo), "--json").stdout)
    assert "paths" not in without_paths

    payload = json.loads(
        _invoke(runner, str(repo), "--json", "--include-paths").stdout
    )
    assert payload["paths"]
    assert all(path[0] == payload["start_node_id"] for path in payload["paths"])


# ---------------------------------------------------------------------------
# Unresolved / ambiguous edges
# ---------------------------------------------------------------------------


def _stub_builder(monkeypatch, root: Path, *, unresolved: int, ambiguous: int):
    """Serve a real graph whose edges are re-labelled as unresolved/ambiguous."""
    build_result = traverse_module.CodeGraphBuilder(str(root)).build()
    assert build_result.graph is not None
    edges = build_result.graph.edges
    assert len(edges) >= unresolved + ambiguous

    for edge in edges[:unresolved]:
        edge.resolution = ResolutionKind.UNRESOLVED
    for edge in edges[unresolved : unresolved + ambiguous]:
        edge.resolution = ResolutionKind.AMBIGUOUS

    # Edge identities are unchanged, only their resolution state, so the build
    # result's own consistency validators still hold.
    stub_result = build_result

    class _StubBuilder:
        def __init__(self, _root: str) -> None:
            pass

        def build(self) -> GraphBuildResult:
            return stub_result

    monkeypatch.setattr(traverse_module, "CodeGraphBuilder", _StubBuilder)


def test_unresolved_and_ambiguous_edges_are_counted(runner, repo, monkeypatch):
    _stub_builder(monkeypatch, repo, unresolved=1, ambiguous=2)

    result = _invoke(runner, str(repo), "--include-unresolved")

    assert result.exit_code == 0, result.stderr
    assert "Unresolved edges: 0" not in result.stdout
    assert "Ambiguous edges: 0" not in result.stdout

    # Human-readable counts agree with the JSON payload.
    payload = json.loads(
        _invoke(runner, str(repo), "--json", "--include-unresolved").stdout
    )
    assert f"Unresolved edges: {len(payload['unresolved_edges'])}" in result.stdout
    assert f"Ambiguous edges: {len(payload['ambiguous_edges'])}" in result.stdout


def test_include_unresolved_flag_controls_only_unresolved_edges(
    runner, repo, monkeypatch
):
    """The flag is meaningful: unresolved edges need it; ambiguous ones do not.

    ``--include-unresolved`` is off by default, so unresolved edges are omitted
    from the payload.  Ambiguous edges have an independent contract and are
    always returned in ``ambiguous_edges``.
    """
    _stub_builder(monkeypatch, repo, unresolved=1, ambiguous=2)

    without_flag = _invoke(runner, str(repo), "--json")
    with_flag = _invoke(runner, str(repo), "--json", "--include-unresolved")

    assert without_flag.exit_code == 0, without_flag.stderr
    assert with_flag.exit_code == 0, with_flag.stderr

    off = json.loads(without_flag.stdout)
    on = json.loads(with_flag.stdout)

    # Unresolved edges require the flag; ambiguous edges never do.
    assert off["unresolved_edges"] == []
    assert off["ambiguous_edges"]
    assert {edge["resolution"] for edge in off["ambiguous_edges"]} == {
        "ambiguous"
    }

    assert on["unresolved_edges"]
    assert {edge["resolution"] for edge in on["unresolved_edges"]} == {
        "unresolved"
    }
    assert on["ambiguous_edges"] == off["ambiguous_edges"]


def test_unresolved_and_ambiguous_edges_appear_in_json(runner, repo, monkeypatch):
    _stub_builder(monkeypatch, repo, unresolved=1, ambiguous=2)

    result = _invoke(runner, str(repo), "--json", "--include-unresolved")

    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["unresolved_edges"]
    assert payload["ambiguous_edges"]
    assert {
        edge["resolution"] for edge in payload["unresolved_edges"]
    } == {"unresolved"}
    assert {
        edge["resolution"] for edge in payload["ambiguous_edges"]
    } == {"ambiguous"}
    assert all(
        edge["resolution"] == "resolved" for edge in payload["traversed_edges"]
    )


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


def test_unknown_edge_kind_is_a_usage_error(runner, repo):
    result = _invoke(runner, str(repo), "--kinds", "bogus")

    assert result.exit_code == 2
    assert "unknown edge kind 'bogus'" in result.stderr
    assert "contains, defines, imports, calls" in result.stderr


def test_invalid_direction_is_a_usage_error(runner, repo):
    result = _invoke(runner, str(repo), "--direction", "sideways")

    assert result.exit_code == 2
    assert "sideways" in result.stderr


def test_missing_directory_is_a_usage_error(runner, tmp_path):
    result = _invoke(runner, str(tmp_path / "does-not-exist"))

    assert result.exit_code == 2
    assert "does not exist" in result.stderr


def test_graph_build_exception_exits_1(runner, repo, monkeypatch):
    class _ExplodingBuilder:
        def __init__(self, _root: str) -> None:
            pass

        def build(self):
            raise RuntimeError("scanner exploded")

    monkeypatch.setattr(traverse_module, "CodeGraphBuilder", _ExplodingBuilder)

    result = _invoke(runner, str(repo))

    assert result.exit_code == 1
    assert "Failed to build code graph" in result.stderr
    assert "scanner exploded" in result.stderr
    assert result.stdout == ""


def test_graph_build_returning_no_graph_exits_1(runner, repo, monkeypatch):
    class _EmptyBuilder:
        def __init__(self, _root: str) -> None:
            pass

        def build(self):
            return GraphBuildResult(
                status=GraphBuildStatus.FAILED,
                graph=None,
                errors=[
                    GraphDiagnostic(
                        code="test_failure",
                        message="build failed",
                        severity=DiagnosticSeverity.FATAL,
                    )
                ],
            )

    monkeypatch.setattr(traverse_module, "CodeGraphBuilder", _EmptyBuilder)

    result = _invoke(runner, str(repo))

    assert result.exit_code == 1
    assert "no graph available for traversal" in result.stderr
