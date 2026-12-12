"""Milestone 3 — relationship certainty and graph intelligence.

These tests pin the distinction between confirmed, unresolved, ambiguous,
external and dynamic relationships.  They use the real extractor and builder
so the contract is verified end to end, not against fabricated records.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.code_graph import CodeGraphBuilder
from app.code_graph.models import (
    EdgeKind,
    RelationshipObservation,
    RelationshipResolution,
    SourceFile,
    SymbolKind,
    compute_file_id,
    compute_symbol_id,
)
from app.code_graph.python_extractor import PythonASTExtractor
from app.code_graph.relationships import RelationshipExtractor
from app.code_graph.serialization import (
    deserialize_graph_json,
    serialize_graph_json,
)
from app.code_graph.traversal import traverse

REPO = "certainty-tests"


def _sf(relative_path: str, content: str) -> SourceFile:
    raw = content.encode("utf-8")
    return SourceFile(
        relative_path=relative_path,
        language="python",
        content=content,
        content_hash=hashlib.sha256(raw).hexdigest(),
        byte_size=len(raw),
        line_count=content.count("\n") + 1 if content else 0,
    )


def _extract(source_files):
    extractor = PythonASTExtractor()
    declarations = []
    for source_file in source_files:
        declarations.extend(extractor.extract(source_file))
    return declarations, RelationshipExtractor().extract(
        source_files, declarations, REPO
    )


def _of(result, kind, resolution):
    return [
        relationship
        for relationship in result.relationships
        if relationship.kind == kind and relationship.resolution == resolution
    ]


def _write_repo(root: Path) -> None:
    files = {
        "pkg/__init__.py": "",
        "pkg/util.py": (
            "def helper():\n"
            "    return 1\n"
            "\n"
            "def unused():\n"
            "    return 2\n"
        ),
        "pkg/core.py": (
            "import requests\n"
            "from . import util\n"
            "from pkg.util import missing\n"
            "\n"
            "def main():\n"
            "    return util.helper()\n"
        ),
    }
    for relative_path, content in files.items():
        target = root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# Import extraction
# ---------------------------------------------------------------------------


def test_external_import_is_recorded_without_an_edge() -> None:
    _, result = _extract([_sf("pkg/core.py", "import requests\n")])

    external = _of(result, EdgeKind.IMPORTS, RelationshipResolution.EXTERNAL)
    assert len(external) == 1
    assert external[0].target_expression == "requests"
    assert external[0].reason == "external_dependency"
    assert external[0].target_id is None
    assert not [e for e in result.edges if e.kind == EdgeKind.IMPORTS]


def test_relative_import_resolves_to_the_package_module() -> None:
    files = [
        _sf("pkg/__init__.py", ""),
        _sf("pkg/util.py", "def helper():\n    return 1\n"),
        _sf("pkg/core.py", "from . import util\n"),
    ]
    _, result = _extract(files)

    resolved = _of(result, EdgeKind.IMPORTS, RelationshipResolution.RESOLVED)
    assert len(resolved) == 1
    assert resolved[0].target_id == compute_file_id(REPO, "pkg/util.py")
    assert resolved[0].resolution_method == "submodule"
    assert resolved[0].target_expression == "from . import util"


def test_missing_internal_name_is_unresolved_not_external() -> None:
    files = [
        _sf("pkg/__init__.py", ""),
        _sf("pkg/util.py", "def helper():\n    return 1\n"),
        _sf("pkg/core.py", "from pkg.util import missing\n"),
    ]
    _, result = _extract(files)

    unresolved = _of(result, EdgeKind.IMPORTS, RelationshipResolution.UNRESOLVED)
    assert len(unresolved) == 1
    assert unresolved[0].reason == "name_not_bound"
    assert unresolved[0].target_expression == "from pkg.util import missing"
    assert not _of(result, EdgeKind.IMPORTS, RelationshipResolution.EXTERNAL)


def test_ambiguous_module_import_records_candidates() -> None:
    files = [
        _sf("pkg/__init__.py", ""),
        _sf("pkg/dup.py", "VALUE = 1\n"),
        _sf("pkg/dup/__init__.py", "VALUE = 2\n"),
        _sf("pkg/core.py", "import pkg.dup\n"),
    ]
    _, result = _extract(files)

    ambiguous = _of(result, EdgeKind.IMPORTS, RelationshipResolution.AMBIGUOUS)
    assert len(ambiguous) == 1
    assert ambiguous[0].reason == "multiple_modules"
    assert set(ambiguous[0].candidate_ids) == {
        compute_file_id(REPO, "pkg/dup.py"),
        compute_file_id(REPO, "pkg/dup/__init__.py"),
    }
    assert ambiguous[0].target_id is None
    assert not [
        edge
        for edge in result.edges
        if edge.kind == EdgeKind.IMPORTS
        and edge.source_id == compute_file_id(REPO, "pkg/core.py")
    ]


def test_dynamic_import_is_recorded_as_dynamic() -> None:
    _, result = _extract(
        [
            _sf(
                "pkg/core.py",
                "import importlib\n\n"
                "def load(name):\n"
                "    return importlib.import_module(name)\n",
            )
        ]
    )

    dynamic = _of(result, EdgeKind.IMPORTS, RelationshipResolution.DYNAMIC)
    assert len(dynamic) == 1
    assert dynamic[0].reason == "dynamic_import"
    assert "import_module" in dynamic[0].target_expression


# ---------------------------------------------------------------------------
# Call extraction
# ---------------------------------------------------------------------------


def test_ambiguous_call_records_candidates_and_no_edge() -> None:
    content = (
        "def compute():\n"
        "    return 1\n"
        "\n"
        "def compute():\n"
        "    return 2\n"
        "\n"
        "def caller():\n"
        "    return compute()\n"
    )
    declarations, result = _extract([_sf("pkg/dupes.py", content)])

    ambiguous = _of(result, EdgeKind.CALLS, RelationshipResolution.AMBIGUOUS)
    assert len(ambiguous) == 1
    assert ambiguous[0].reason == "ambiguous_call"
    assert ambiguous[0].target_expression == "compute"
    assert len(ambiguous[0].candidate_ids) == 2
    assert not [e for e in result.edges if e.kind == EdgeKind.CALLS]


def test_unresolved_call_preserves_expression_and_location() -> None:
    content = "def caller():\n    return unknown_helper()\n"
    _, result = _extract([_sf("pkg/calls.py", content)])

    unresolved = _of(result, EdgeKind.CALLS, RelationshipResolution.UNRESOLVED)
    assert len(unresolved) == 1
    assert unresolved[0].reason == "no_visible_target"
    assert unresolved[0].target_expression == "unknown_helper"
    assert unresolved[0].start_line == 2
    assert unresolved[0].target_id is None


def test_shadowed_call_is_unresolved() -> None:
    content = (
        "def target():\n"
        "    return 1\n"
        "\n"
        "def handler(target):\n"
        "    return target()\n"
    )
    _, result = _extract([_sf("pkg/shadow.py", content)])

    unresolved = _of(result, EdgeKind.CALLS, RelationshipResolution.UNRESOLVED)
    assert len(unresolved) == 1
    assert unresolved[0].reason == "shadowed_binding"


def test_resolved_call_observation_matches_the_edge() -> None:
    content = "def helper():\n    return 1\n\ndef caller():\n    return helper()\n"
    declarations, result = _extract([_sf("pkg/resolved.py", content)])

    resolved = _of(result, EdgeKind.CALLS, RelationshipResolution.RESOLVED)
    assert len(resolved) == 1
    caller = next(d for d in declarations if d.name == "caller")
    helper = next(d for d in declarations if d.name == "helper")
    assert resolved[0].source_id == compute_symbol_id(
        REPO, caller.relative_path, caller.qualified_name, caller.kind,
        caller.occurrence_ordinal,
    )
    assert resolved[0].target_id == compute_symbol_id(
        REPO, helper.relative_path, helper.qualified_name, helper.kind,
        helper.occurrence_ordinal,
    )
    assert [e for e in result.edges if e.kind == EdgeKind.CALLS]


# ---------------------------------------------------------------------------
# Graph construction and serialization
# ---------------------------------------------------------------------------


def test_builder_preserves_relationships_with_deterministic_ids(tmp_path) -> None:
    _write_repo(tmp_path)
    first = CodeGraphBuilder(str(tmp_path)).build()
    second = CodeGraphBuilder(str(tmp_path)).build()

    assert first.graph is not None and second.graph is not None
    assert first.graph.relationships
    assert [r.id for r in first.graph.relationships] == [
        r.id for r in second.graph.relationships
    ]
    assert len({r.id for r in first.graph.relationships}) == len(
        first.graph.relationships
    )
    assert all(r.id.startswith("relationship:v1:") for r in first.graph.relationships)
    # External imports stay records, never edges.
    assert not [
        edge
        for edge in first.graph.edges
        if edge.kind == EdgeKind.IMPORTS
        and edge.target_id == compute_file_id(REPO, "pkg/core.py")
    ]


def test_serialization_round_trip_preserves_relationships(tmp_path) -> None:
    _write_repo(tmp_path)
    graph = CodeGraphBuilder(str(tmp_path)).build().graph
    assert graph is not None

    payload = serialize_graph_json(graph)
    restored, validation = deserialize_graph_json(payload)

    assert validation.valid and restored is not None
    assert [r.to_summary() for r in restored.relationships] == [
        r.to_summary() for r in graph.relationships
    ]
    assert serialize_graph_json(restored) == payload


# ---------------------------------------------------------------------------
# Traversal integration
# ---------------------------------------------------------------------------


def _built_graph(tmp_path):
    _write_repo(tmp_path)
    graph = CodeGraphBuilder(str(tmp_path)).build().graph
    assert graph is not None
    return graph


def test_traversal_returns_records_without_inventing_destinations(tmp_path) -> None:
    graph = _built_graph(tmp_path)
    core_file = next(f for f in graph.files if f.relative_path == "pkg/core.py")

    result = traverse(
        graph, core_file.id, kinds={EdgeKind.IMPORTS}, depth=1,
        include_unresolved=True,
    )

    assert result.unresolved_relationships
    assert all(
        relationship.source_id == core_file.id
        for relationship in result.unresolved_relationships
    )
    # Only the confirmed import (pkg/util.py) becomes a destination; uncertain
    # records never add a visited node.
    util_file = next(f for f in graph.files if f.relative_path == "pkg/util.py")
    assert set(result.visited_nodes) == {core_file.id, util_file.id}


def test_traversal_include_unresolved_gates_uncertain_records(tmp_path) -> None:
    graph = _built_graph(tmp_path)
    core_file = next(f for f in graph.files if f.relative_path == "pkg/core.py")

    default = traverse(graph, core_file.id, kinds={EdgeKind.IMPORTS}, depth=1)
    included = traverse(
        graph, core_file.id, kinds={EdgeKind.IMPORTS}, depth=1,
        include_unresolved=True,
    )

    assert default.unresolved_relationships == []
    assert included.unresolved_relationships
    assert default.ambiguous_relationships == included.ambiguous_relationships


def test_traversal_depth_zero_returns_no_records(tmp_path) -> None:
    graph = _built_graph(tmp_path)
    core_file = next(f for f in graph.files if f.relative_path == "pkg/core.py")

    result = traverse(
        graph, core_file.id, depth=0, include_unresolved=True
    )

    assert result.visited_nodes == [core_file.id]
    assert result.unresolved_relationships == []
    assert result.ambiguous_relationships == []


# ---------------------------------------------------------------------------
# Downstream tools
# ---------------------------------------------------------------------------


def _tools_with_graph(tmp_path, monkeypatch, graph):
    from app.mcp import knowledge_tools

    monkeypatch.setattr(knowledge_tools, "load_graph", lambda _root: graph)
    return knowledge_tools.KnowledgeTools(str(tmp_path))


def test_find_callees_separates_confirmed_and_uncertain(tmp_path, monkeypatch) -> None:
    content = (
        "def compute():\n"
        "    return 1\n"
        "\n"
        "def compute():\n"
        "    return 2\n"
        "\n"
        "def caller():\n"
        "    return compute()\n"
    )
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "dupes.py").write_text(content, encoding="utf-8")
    graph = CodeGraphBuilder(str(tmp_path)).build().graph
    assert graph is not None
    tools = _tools_with_graph(tmp_path, monkeypatch, graph)

    payload = tools.find_callees("pkg/dupes.caller")

    assert payload["success"] is True
    assert payload["callees"] == []
    assert payload["potential_callees"]
    assert payload["potential_callees"][0]["resolution"] == "ambiguous"
    assert len(payload["potential_callees"][0]["candidate_targets"]) == 2
    assert payload["certainty"]["confirmed"] == 0


def test_find_callers_reports_unresolved_references(tmp_path, monkeypatch) -> None:
    content = (
        "def target():\n"
        "    return 1\n"
        "\n"
        "def handler(target):\n"
        "    return target()\n"
    )
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "shadow.py").write_text(content, encoding="utf-8")
    graph = CodeGraphBuilder(str(tmp_path)).build().graph
    assert graph is not None
    tools = _tools_with_graph(tmp_path, monkeypatch, graph)

    payload = tools.find_callers("pkg/shadow.target")

    assert payload["success"] is True
    assert payload["callers"] == []
    assert payload["unresolved_call_references"]
    reference = payload["unresolved_call_references"][0]
    assert reference["qualified_name"] == "pkg/shadow.handler"
    assert reference["matched_by"] == "callee_name"
    assert reference["resolution"] == "unresolved"


def test_find_callers_reports_potential_callers(tmp_path, monkeypatch) -> None:
    _write_repo(tmp_path)
    graph = CodeGraphBuilder(str(tmp_path)).build().graph
    assert graph is not None
    tools = _tools_with_graph(tmp_path, monkeypatch, graph)

    unused = next(s for s in graph.symbols if s.name == "unused")
    other = next(s for s in graph.symbols if s.name == "helper")
    source = next(s for s in graph.symbols if s.name == "main")
    graph.relationships.append(
        RelationshipObservation(
            repository_id=graph.repository.repository_id,
            kind=EdgeKind.CALLS,
            resolution=RelationshipResolution.AMBIGUOUS,
            source_id=source.id,
            relative_path=source.relative_path,
            target_expression="unused",
            candidate_ids=sorted([unused.id, other.id]),
            start_line=source.start_line,
            end_line=source.end_line,
            start_column=source.start_column,
            end_column=source.end_column,
            source_hash=source.source_hash,
            reason="ambiguous_call",
        )
    )

    payload = tools.find_callers("pkg/util.unused")

    assert payload["success"] is True
    assert payload["callers"] == []
    assert payload["potential_callers"]
    assert payload["potential_callers"][0]["qualified_name"] == "pkg/core.main"
    assert payload["certainty"]["potential"] == 1


def test_find_dependencies_reports_external_and_uncertain(tmp_path, monkeypatch) -> None:
    _write_repo(tmp_path)
    graph = CodeGraphBuilder(str(tmp_path)).build().graph
    assert graph is not None
    tools = _tools_with_graph(tmp_path, monkeypatch, graph)

    payload = tools.find_dependencies("pkg/core.py")

    assert payload["success"] is True
    assert payload["imports"] == [{"path": "pkg/util.py"}]
    assert [item["target_expression"] for item in payload["external_imports"]] == [
        "requests"
    ]
    assert payload["uncertain_imports"]
    assert payload["uncertain_imports"][0]["resolution"] == "unresolved"
