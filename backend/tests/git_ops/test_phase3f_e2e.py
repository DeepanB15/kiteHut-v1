"""Phase 3F-E: end-to-end verification of the repository intelligence workflow.

Every scenario runs against a real temporary Git repository (``repo_factory``)
and, where applicable, through **both** entry points:

* CLI   -- ``kitehut impact <path> ... --json`` via ``click.testing.CliRunner``
* MCP   -- ``KnowledgeTools(<root>).impact(...)`` (the read-only tool)

The suite does not change ranking weights, propagation semantics, validation or
recursion handling.  It asserts the existing contract and records genuine
defects as ``xfail(strict=True)`` cases with a reproducible description.

Scenario map
------------
01 clean repository                      08 direct vs transitive impact
02 single-file modification              09 unresolved / ambiguous relationships
03 multiple-file modification            10 cached vs fresh graph
04 staged changes                        11 CLI/MCP parity
05 unstaged changes                      12 deterministic output
06 untracked files                       13 truncation / degraded build
07 deleted and renamed files             14 safety flags
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from app.cli.main import cli
from app.code_graph import CodeGraphBuilder
from app.code_graph.serialization import write_graph_file
from app.git_ops.impact_service import SCHEMA_VERSION
from app.mcp.knowledge_tools import KnowledgeTools

pytestmark = pytest.mark.usefixtures("repo_factory")

#: ``success`` and ``duration_ms`` are transport metadata, never report data.
ENVELOPE = {"success", "duration_ms"}

SAFETY_FLAGS = {
    "navigation_only": True,
    "static_impact_only": True,
    "runtime_failure_verified": False,
}

#: core <- mid <- top dependency chain, plus an unrelated module and a legacy one.
CHAIN_FILES = {
    "pkg/__init__.py": "",
    "pkg/core.py": "def helper():\n    return 1\n",
    "pkg/mid.py": "from pkg.core import helper\n\n\ndef mid():\n    return helper()\n",
    "pkg/top.py": "from pkg.mid import mid\n\n\ndef top():\n    return mid()\n",
    "pkg/unrelated.py": "def solo():\n    return 0\n",
    "pkg/legacy.py": "def old():\n    return -1\n",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def run_cli(*args: str, as_json: bool = True):
    """Invoke ``kitehut impact``; ``args`` come after the command name."""
    command = ["impact", *args]
    if as_json:
        command.append("--json")
    return CliRunner().invoke(cli, command)


def cli_report(*args: str):
    result = run_cli(*args)
    assert result.exit_code in (0, 3), result.output
    assert result.stdout.strip(), result.output
    return result, json.loads(result.stdout)


def mcp_report(root, **options):
    payload = KnowledgeTools(str(root)).impact(**options)
    assert payload["success"] is True, payload.get("error")
    return payload


def report_only(payload):
    return {key: value for key, value in payload.items() if key not in ENVELOPE}


def impact_paths(records):
    return {record.get("node_relative_path") for record in records}


def ranked_paths(records):
    return {
        (record.get("original_impact") or {}).get("node_relative_path")
        for record in records
    }


def all_evidence_records(report):
    return list((report.get("evidence") or {}).get("edge_records") or [])


def modify(repo, relative, needle, replacement):
    text = (repo.root / relative).read_text(encoding="utf-8")
    assert needle in text, f"{needle!r} not present in {relative}"
    repo.write(relative, text.replace(needle, replacement, 1))


def write_cached_graph(repo):
    """Serialize a real graph to ``.kitehut/graph/repository.json``."""
    graph = CodeGraphBuilder(repo.root).build().graph
    assert graph is not None
    destination = repo.root / ".kitehut" / "graph" / "repository.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    ok, diagnostics = write_graph_file(graph, destination, validate=True)
    assert ok, [diagnostic.message for diagnostic in diagnostics]
    return graph


def assert_report_contract(report):
    """Sections and safety flags every successful report must carry."""
    for section in (
        "schema_version",
        "policy",
        "mode",
        "workflow",
        "repository",
        "graph",
        "change_detection",
        "changeset_summary",
        "changed_files",
        "changes_outside_scope",
        "changed_symbols",
        "symbol_mapping",
        "mapped_changes",
        "unmapped_changes",
        "direct_impacts",
        "transitive_impacts",
        "dependency_paths",
        "ranked_impacts",
        "unconfirmed_impacts",
        "evidence",
        "ranking",
        "analysis_warnings",
        "truncation",
        "summary",
        "limitations",
    ):
        assert section in report, f"missing report section {section!r}"
    assert report["schema_version"] == SCHEMA_VERSION
    assert report["workflow"]["read_only"] is True
    for key, value in SAFETY_FLAGS.items():
        assert report[key] is value, f"{key} must be {value!r}"


def assert_evidence_paths_are_repository_relative(repo, report):
    records = all_evidence_records(report)
    assert records, "a modified repository must produce evidence records"
    for record in records:
        source_file = record.get("source_file")
        assert source_file and not Path(source_file).is_absolute(), record
        assert "\\" not in source_file, record
        assert (repo.root / source_file).is_file(), record


def assert_ranking_is_ordered(report):
    scores = [record["priority_score"] for record in report["ranked_impacts"]]
    assert scores == sorted(scores, reverse=True)
    for record in report["ranked_impacts"]:
        assert record["priority_tier"]
        assert record["explanation"]
        assert record["evidence_paths"]
        assert record["original_impact"]["node_id"] == record["node_id"]


# ---------------------------------------------------------------------------
# 01. Clean Git repository
# ---------------------------------------------------------------------------


class TestScenario01CleanRepository:
    def test_clean_repository_reports_no_changes(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)

        result, report = cli_report(str(repo.root))
        assert result.exit_code == 0
        assert_report_contract(report)
        assert report["changeset_summary"]["unit_count"] == 0
        assert report["changeset_summary"]["has_changes"] is False
        assert report["changed_files"] == []
        assert report["changed_symbols"] == []
        assert report["summary"]["changed_file_count"] == 0
        assert report["summary"]["confirmed_impact_count"] == 0
        assert report["ranked_impacts"] == []
        assert report["truncation"]["analysis_truncated"] is False
        assert report["truncation"]["ranking_truncated"] is False

        mcp = mcp_report(repo.root)
        assert report_only(mcp) == report

    def test_clean_repository_is_read_only(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        before = repo.git("status", "--porcelain")
        snapshot = {
            path.relative_to(repo.root).as_posix(): path.read_bytes()
            for path in repo.root.rglob("*")
            if path.is_file() and ".git" not in path.parts
        }

        mcp_report(repo.root)

        assert repo.git("status", "--porcelain") == before
        after = {
            (path.relative_to(repo.root).as_posix()): path.read_bytes()
            for path in repo.root.rglob("*")
            if path.is_file() and ".git" not in path.parts
        }
        assert after == snapshot


# ---------------------------------------------------------------------------
# 02. Single-file modification
# ---------------------------------------------------------------------------


class TestScenario02SingleFileModification:
    def test_single_file_change_maps_symbols_and_impacts_dependents(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 2")

        result, report = cli_report(str(repo.root))
        assert result.exit_code == 0
        assert_report_contract(report)

        assert [record["path"] for record in report["changed_files"]] == [
            "pkg/core.py"
        ]
        unit = report["changed_files"][0]
        assert unit["status"] == "modified"
        assert unit["is_unstaged"] is True
        assert unit["is_deleted"] is False

        assert report["symbol_mapping"]["symbol_level_file_count"] == 1
        assert report["symbol_mapping"]["file_level_only_file_count"] == 0
        assert "pkg/core.py::helper" in {
            record["qualified_name"]
            for record in report["changed_symbols"]
            if record["path"] == "pkg/core.py"
        } or "helper" in {record["name"] for record in report["changed_symbols"]}

        dependencies = impact_paths(report["direct_impacts"])
        assert "pkg/mid.py" in dependencies
        assert "pkg/core.py" not in dependencies

        evidence = all_evidence_records(report)
        assert_evidence_paths_are_repository_relative(repo, report)
        assert any(record["kind"] in {"imports", "calls"} for record in evidence)
        assert_ranking_is_ordered(report)

        assert report_only(mcp_report(repo.root)) == report


# ---------------------------------------------------------------------------
# 03. Multiple-file modification
# ---------------------------------------------------------------------------


class TestScenario03MultipleFileModification:
    def test_multiple_files_are_all_reported_in_deterministic_order(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 3")
        modify(repo, "pkg/unrelated.py", "return 0", "return 4")
        modify(repo, "pkg/top.py", "return mid()", "return mid() + 1")

        result, report = cli_report(str(repo.root))
        assert result.exit_code == 0
        paths = [record["path"] for record in report["changed_files"]]
        assert paths == sorted(paths)
        assert paths == ["pkg/core.py", "pkg/top.py", "pkg/unrelated.py"]
        assert report["changeset_summary"]["unit_count"] == 3
        assert report["summary"]["changed_file_count"] == 3

        # The dependency chain still resolves: core -> mid -> top.
        ranked = ranked_paths(report["ranked_impacts"])
        assert {"pkg/mid.py", "pkg/top.py"} <= ranked
        # The unrelated file contributes no new dependents.
        assert "pkg/unrelated.py" not in impact_paths(report["direct_impacts"])
        assert_ranking_is_ordered(report)

        assert report_only(mcp_report(repo.root)) == report


# ---------------------------------------------------------------------------
# 04. Staged changes
# ---------------------------------------------------------------------------


class TestScenario04StagedChanges:
    def test_staged_only_reports_the_index_and_ignores_unstaged(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 5")
        repo.git("add", "pkg/core.py")
        modify(repo, "pkg/unrelated.py", "return 0", "return 6")

        result, report = cli_report(str(repo.root), "--staged-only")
        assert result.exit_code == 0
        assert report["mode"]["detection"] == "working_tree"
        assert report["workflow"]["staged_only"] is True
        assert report["changeset_summary"]["staging"]["staged"] == 1
        assert {record["path"] for record in report["changed_files"]} == {
            "pkg/core.py"
        }
        assert report["changed_files"][0]["is_staged"] is True
        assert report["changed_files"][0]["is_unstaged"] is False

        assert report_only(mcp_report(repo.root, staged_only=True)) == report

        # Staged units are still traversed: mid.py depends on core.py.
        assert "pkg/mid.py" in impact_paths(report["direct_impacts"])

    def test_no_working_tree_selects_staged_detection(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 7")
        repo.git("add", "pkg/core.py")

        _, report = cli_report(str(repo.root), "--no-working-tree")
        assert report["mode"]["detection"] == "staged"
        assert report["workflow"]["staged_only"] is True
        assert report["changed_files"][0]["is_staged"] is True


# ---------------------------------------------------------------------------
# 05. Unstaged changes
# ---------------------------------------------------------------------------


class TestScenario05UnstagedChanges:
    def test_unstaged_changes_are_detected_in_working_tree_mode(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 8")
        repo.git("add", "pkg/core.py")
        modify(repo, "pkg/core.py", "return 8", "return 9")

        _, report = cli_report(str(repo.root))
        unit = report["changed_files"][0]
        assert unit["path"] == "pkg/core.py"
        assert unit["is_unstaged"] is True
        assert unit["is_staged"] is True  # staged copy also differs from HEAD
        assert report["changeset_summary"]["staging"]["unstaged"] >= 1

        # Index-only detection sees the staged baseline (return 8).
        _, staged = cli_report(str(repo.root), "--no-working-tree")
        assert staged["changed_files"][0]["is_unstaged"] is False
        assert staged["changed_files"][0]["path"] == "pkg/core.py"

        assert report_only(mcp_report(repo.root)) == report


# ---------------------------------------------------------------------------
# 06. Untracked files
# ---------------------------------------------------------------------------


class TestScenario06UntrackedFiles:
    def test_untracked_file_is_reported_and_can_be_excluded(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/fresh.py", "from pkg.core import helper\n\n\ndef fresh():\n    return helper()\n")

        result, report = cli_report(str(repo.root))
        assert result.exit_code == 0
        assert "pkg/fresh.py" in {record["path"] for record in report["changed_files"]}
        fresh_unit = next(
            record for record in report["changed_files"] if record["path"] == "pkg/fresh.py"
        )
        assert fresh_unit["status"] == "untracked"
        assert fresh_unit["is_untracked"] is True
        # A new file expands to every extracted symbol (file_expansion).
        assert any(
            record["path"] == "pkg/fresh.py" and record["resolution"] == "file_expansion"
            for record in report["changed_symbols"]
        )

        _, without = cli_report(str(repo.root), "--no-untracked")
        assert "pkg/fresh.py" not in {
            record["path"] for record in without["changed_files"]
        }
        assert report_only(mcp_report(repo.root, untracked=False)) == without


# ---------------------------------------------------------------------------
# 07. Deleted and renamed files
# ---------------------------------------------------------------------------


class TestScenario07DeletedAndRenamedFiles:
    def test_deleted_and_renamed_units_are_reported_without_traversal(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.git("mv", "pkg/unrelated.py", "pkg/renamed.py")
        repo.git("rm", "pkg/legacy.py")

        result, report = cli_report(str(repo.root))
        assert result.exit_code == 0
        units = {record["path"]: record for record in report["changed_files"]}

        assert set(units) == {"pkg/renamed.py", "pkg/legacy.py"}
        assert units["pkg/renamed.py"]["status"] == "renamed"
        assert units["pkg/renamed.py"]["previous_path"] == "pkg/unrelated.py"
        assert units["pkg/renamed.py"]["is_renamed"] is True
        assert units["pkg/legacy.py"]["status"] == "deleted"
        assert units["pkg/legacy.py"]["is_deleted"] is True
        assert report["summary"]["deleted_change_count"] == 1

        # Deleted files are never traversed, and the report says so.
        assert "pkg/legacy.py" not in impact_paths(report["direct_impacts"])
        reasons = {
            (record.get("path"), record.get("reason"))
            for record in report["unmapped_changes"]
        }
        assert ("pkg/legacy.py", "deleted") in reasons
        assert any("deleted file" in limitation for limitation in report["limitations"])

        assert_report_contract(report)
        assert report_only(mcp_report(repo.root)) == report

    def test_rename_only_change_has_no_hunks(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.git("mv", "pkg/unrelated.py", "pkg/renamed.py")

        _, report = cli_report(str(repo.root))
        info = next(
            record
            for record in report["symbol_mapping"]["files"]
            if record["path"] == "pkg/renamed.py"
        )
        assert info["precision"] == "file_level_only"
        assert info["reason"]


# ---------------------------------------------------------------------------
# 08. Direct and transitive impact
# ---------------------------------------------------------------------------


class TestScenario08DirectAndTransitiveImpact:
    def test_depth_one_is_direct_and_depth_two_is_transitive(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 10")

        _, report = cli_report(str(repo.root))
        direct = report["direct_impacts"]
        transitive = report["transitive_impacts"]

        assert impact_paths(direct) and "pkg/mid.py" in impact_paths(direct)
        assert "pkg/top.py" in impact_paths(transitive)
        assert all(record["depth"] == 1 for record in direct)
        assert all(record["depth"] > 1 for record in transitive)
        assert report["summary"]["direct_impact_count"] == len(direct)
        assert report["summary"]["transitive_impact_count"] == len(transitive)
        assert report["summary"]["confirmed_impact_count"] == (
            report["summary"]["direct_impact_count"]
            + report["summary"]["transitive_impact_count"]
        )

        # Evidence paths run changed node -> impacted node.
        top_records = [
            record
            for record in transitive
            if record["node_relative_path"] == "pkg/top.py"
        ]
        assert top_records
        for record in top_records:
            assert len(record["path"]) == record["depth"] + 1
            assert record["resolution"] == "resolved"

        # The dependency map is keyed by impacted node and sorted deterministically.
        assert report["dependency_paths"]
        assert list(report["dependency_paths"]) == sorted(report["dependency_paths"])

        assert_ranking_is_ordered(report)
        assert report_only(mcp_report(repo.root)) == report

    def test_depth_limit_bounds_propagation(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 11")

        _, report = cli_report(str(repo.root), "--depth", "1")
        assert report["workflow"]["max_depth"] == 1
        assert "pkg/mid.py" in impact_paths(report["direct_impacts"])
        assert report["transitive_impacts"] == []
        assert report["summary"]["transitive_impact_count"] == 0

        assert report_only(mcp_report(repo.root, depth=1)) == report


# ---------------------------------------------------------------------------
# 09. Unresolved and ambiguous relationships
# ---------------------------------------------------------------------------


class TestScenario09UnresolvedAndAmbiguousRelationships:
    def test_change_outside_the_graph_is_unmapped_not_guessed(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("docs/notes.txt", "unrelated documentation\n")

        result, report = cli_report(str(repo.root))
        assert result.exit_code == 0
        assert report["changeset_summary"]["unit_count"] == 1
        assert report["summary"]["unmapped_change_count"] == 1
        unmapped = report["unmapped_changes"][0]
        assert unmapped["path"] == "docs/notes.txt"
        assert unmapped["reason"] == "not_in_graph"

        # Nothing is fabricated from an unmapped change.
        assert report["direct_impacts"] == []
        assert report["transitive_impacts"] == []
        assert report["ranked_impacts"] == []
        assert report["summary"]["confirmed_impact_count"] == 0

    def test_unresolved_import_is_diagnosed_and_never_impact(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        # An in-repository module that does not bind the imported name is
        # diagnosed as an unresolved import.  (Imports of *external* packages
        # are intentionally not diagnosed.)
        repo.write(
            "pkg/broken_import.py",
            "from pkg.core import nonexistent_name\n\n\ndef call_thing():\n    return nonexistent_name()\n",
        )

        build = CodeGraphBuilder(repo.root).build()
        assert build.unresolved_imports
        assert build.unresolved_calls
        assert build.unresolved_imports[0].code == "unresolved_import"
        assert build.unresolved_calls[0].code == "call_unresolved_no_target"

        _, report = cli_report(str(repo.root))
        # The safety property under test: an unresolved relationship never
        # becomes a confirmed impact and is never guessed.
        assert report["summary"]["unresolved_impact_count"] == 0
        assert report["summary"]["ambiguous_impact_count"] == 0
        assert report["unconfirmed_impacts"] == []
        assert "pkg/broken_import.py" not in impact_paths(report["direct_impacts"])
        assert report_only(mcp_report(repo.root)) == report

    def test_report_surfaces_unresolved_relationship_counts(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write(
            "pkg/broken_import.py",
            "from pkg.core import nonexistent_name\n\n\ndef call_thing():\n    return nonexistent_name()\n",
        )

        _, report = cli_report(str(repo.root))
        assert report["graph"].get("unresolved_import_count", 0) >= 1
        assert report["graph"].get("unresolved_call_count", 0) >= 1
        imports = report["graph"]["unresolved_imports"]
        assert imports and imports[0]["kind"] == "import"
        assert imports[0]["resolution"] == "unresolved"
        assert imports[0]["path"] == "pkg/broken_import.py"

    def test_ambiguous_bucket_is_empty_because_builder_emits_only_resolved_edges(
        self, repo_factory
    ):
        """Documents a coverage gap, not a passing behaviour guarantee.

        ``relationships.py`` only constructs edges with ``resolution="resolved"``
        (no ``ResolutionKind.AMBIGUOUS`` is ever emitted), so the ambiguous
        safety path is unreachable end-to-end and only covered by component
        tests in ``tests/test_impact_analysis.py``.
        """
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 12")

        graph = _build(repo.root)
        resolutions = {
            getattr(edge.resolution, "value", edge.resolution) for edge in graph.edges
        }
        assert resolutions == {"resolved"}

        _, report = cli_report(str(repo.root))
        assert report["unconfirmed_impacts"] == []
        assert report["summary"]["ambiguous_impact_count"] == 0


def _build(root):
    result = CodeGraphBuilder(root).build()
    assert result.graph is not None
    return result.graph


# ---------------------------------------------------------------------------
# 10. Cached and fresh graph modes
# ---------------------------------------------------------------------------


class TestScenario10CachedAndFreshGraphModes:
    def test_fresh_build_is_the_default_and_reports_its_source(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 13")

        _, report = cli_report(str(repo.root))
        assert report["repository"]["graph_source"] == "build"
        assert report["graph"]["source"] == "build"
        assert report["graph"]["fresh"] is True
        assert report["graph"]["file_count"] >= len(CHAIN_FILES)

    def test_cached_graph_produces_the_same_impacts_and_declares_its_source(
        self, repo_factory
    ):
        repo = repo_factory(CHAIN_FILES)
        write_cached_graph(repo)
        modify(repo, "pkg/core.py", "return 1", "return 14")

        _, fresh = cli_report(str(repo.root))
        result, cached = cli_report(str(repo.root), "--graph", "cached")
        assert result.exit_code == 0
        assert cached["graph"]["source"] == "cached"
        assert cached["repository"]["graph_source"] == "cached"
        assert cached["graph"]["cache_path"] == ".kitehut/graph/repository.json"
        assert any(
            "graph was loaded from" in warning and "working tree" in warning
            for warning in cached["analysis_warnings"]
        )
        assert any("loaded from cache" in limitation for limitation in cached["limitations"])

        # Graph structure is unchanged by the edit, so impacts must match.
        assert cached["summary"]["direct_impact_count"] == fresh["summary"]["direct_impact_count"]
        assert cached["summary"]["transitive_impact_count"] == fresh["summary"]["transitive_impact_count"]
        assert ranked_paths(cached["ranked_impacts"]) == ranked_paths(fresh["ranked_impacts"])

        assert report_only(mcp_report(repo.root, graph="cached")) == cached

    def test_cached_mode_without_a_cache_fails_cleanly(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 15")

        result = run_cli(str(repo.root), "--graph", "cached")
        assert result.exit_code == 1
        assert "cache" in result.output.lower() or "graph" in result.output.lower()
        payload = KnowledgeTools(str(repo.root)).impact(graph="cached")
        assert payload["success"] is False
        assert "Traceback" not in payload["error"]


# ---------------------------------------------------------------------------
# 11. CLI and MCP parity
# ---------------------------------------------------------------------------


class TestScenario11CliMcpParity:
    @pytest.mark.parametrize(
        "options",
        [
            {},
            {"depth": 1},
            {"kinds": "imports"},
            {"exclusions": "pkg/top.py"},
            {"max_ranked": 1},
            {"untracked": False},
        ],
        ids=["defaults", "depth1", "imports-only", "exclusions", "max-ranked", "no-untracked"],
    )
    def test_report_payloads_are_identical(self, repo_factory, options):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 16")
        repo.write("pkg/extra.py", "def extra():\n    return 0\n")

        cli_args = [str(repo.root)]
        if "depth" in options:
            cli_args += ["--depth", str(options["depth"])]
        if "kinds" in options:
            cli_args += ["--kinds", options["kinds"]]
        if "exclusions" in options:
            cli_args += ["--exclusions", options["exclusions"]]
        if "max_ranked" in options:
            cli_args += ["--max-ranked", str(options["max_ranked"])]
        if options.get("untracked") is False:
            cli_args += ["--no-untracked"]

        _, cli_payload = cli_report(*cli_args)
        mcp_payload = report_only(mcp_report(repo.root, **options))
        assert mcp_payload == cli_payload

    def test_error_shape_matches_between_cli_and_mcp(self, tmp_path):
        plain = tmp_path / "not-a-repo"
        plain.mkdir()

        result = run_cli(str(plain))
        assert result.exit_code == 1
        assert "git repository" in result.output.lower()

        payload = KnowledgeTools(str(plain)).impact()
        assert payload["success"] is False
        assert "git repository" in payload["error"].lower()
        assert "Traceback" not in payload["error"]

    def test_human_readable_output_states_the_static_only_contract(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 17")

        result = run_cli(str(repo.root), as_json=False)
        assert result.exit_code == 0
        for flag in (
            "navigation_only: true",
            "static_impact_only: true",
            "runtime_failure_verified: false",
        ):
            assert flag in result.output
        assert "not verified runtime failures" in result.output


# ---------------------------------------------------------------------------
# 12. Deterministic output
# ---------------------------------------------------------------------------


class TestScenario12DeterministicOutput:
    def test_repeated_cli_runs_are_byte_identical(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 18")
        repo.write("pkg/extra.py", "def extra():\n    return 1\n")

        first = run_cli(str(repo.root))
        second = run_cli(str(repo.root))
        assert first.exit_code == second.exit_code == 0
        assert first.stdout == second.stdout

    def test_repeated_mcp_runs_are_identical_apart_from_timing(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 19")

        first = mcp_report(repo.root)
        second = mcp_report(repo.root)
        assert report_only(first) == report_only(second)

    def test_report_contains_no_absolute_paths_or_timestamps(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 20")

        result, report = cli_report(str(repo.root))
        assert str(repo.root) not in result.stdout
        assert "\\\\" not in result.stdout

        def walk(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    yield key
                    yield from walk(item)
            elif isinstance(value, list):
                for item in value:
                    yield from walk(item)

        keys = set(walk(report))
        assert "generated_at" not in keys
        assert "timestamp" not in keys

    def test_two_equivalent_repositories_produce_equivalent_impact_sets(
        self, repo_factory
    ):
        first = repo_factory(dict(CHAIN_FILES), name="first")
        second = repo_factory(dict(CHAIN_FILES), name="second")
        for repo in (first, second):
            modify(repo, "pkg/core.py", "return 1", "return 21")

        _, one = cli_report(str(first.root))
        _, two = cli_report(str(second.root))
        assert ranked_paths(one["ranked_impacts"]) == ranked_paths(two["ranked_impacts"])
        assert one["summary"] == two["summary"]
        assert [
            (record["node_id"] == record["node_id"], record["priority_score"])
            for record in one["ranked_impacts"]
        ] == [
            (record["node_id"] == record["node_id"], record["priority_score"])
            for record in two["ranked_impacts"]
        ]


# ---------------------------------------------------------------------------
# 13. Truncation and degraded-build behaviour
# ---------------------------------------------------------------------------


class TestScenario13TruncationAndDegradedBuild:
    def test_ranking_truncation_is_deterministic_and_surfaces_as_a_caveat(
        self, repo_factory
    ):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 22")

        result, report = cli_report(str(repo.root), "--max-ranked", "1")
        assert result.exit_code == 3
        truncation = report["truncation"]
        assert truncation["ranking_truncated"] is True
        assert truncation["components_found"] > 1
        assert truncation["components_returned"] == 1
        assert truncation["max_ranked"] == 1
        assert len(report["ranked_impacts"]) == 1

        # The retained component is the highest-priority one.
        _, full = cli_report(str(repo.root))
        assert (
            report["ranked_impacts"][0]["node_id"]
            == full["ranked_impacts"][0]["node_id"]
        )

        mcp_payload = mcp_report(repo.root, max_ranked=1)
        assert report_only(mcp_payload)["truncation"] == truncation

        human = run_cli(str(repo.root), "--max-ranked", "1", as_json=False)
        assert human.exit_code == 3
        assert "truncated" in human.output.lower()

    def test_analysis_truncation_reports_discovered_versus_returned(
        self, repo_factory
    ):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 23")

        result, report = cli_report(str(repo.root), "--max-results", "1")
        assert result.exit_code == 3
        truncation = report["truncation"]
        assert truncation["analysis_truncated"] is True
        assert truncation["impacts_discovered"] > truncation["impacts_returned"]
        assert truncation["impacts_returned"] == 1
        assert report["truncation"]["max_results"] == 1

    def test_syntax_error_degrades_the_graph_build_but_still_reports(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken.py", "def broken(:\n    return 0\n")
        modify(repo, "pkg/core.py", "return 1", "return 24")

        result, report = cli_report(str(repo.root))
        # F3F-E-01 corrected: a partial build is a caveat (exit 3) even though
        # the usable graph still produces a report.
        assert result.exit_code == 3
        assert report["graph"]["build_status"] == "partial"
        assert report["graph"]["diagnostic_count"] >= 1
        assert any(
            "graph build" in warning.lower() and "syntax error" in warning.lower()
            for warning in report["analysis_warnings"]
        )
        # The rest of the graph is still usable.
        assert "pkg/mid.py" in impact_paths(report["direct_impacts"])
        assert report_only(mcp_report(repo.root)) == report

    def test_partial_detection_failure_is_reported_as_degraded(
        self, repo_factory, monkeypatch
    ):
        """A per-file diff failure must surface as degraded, not as "no change"."""
        from app.git_ops.change_detection import ChangeDetector

        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 31")

        original = ChangeDetector._unit_diff

        def failing(self, entry, *, args, description):
            if entry.path == "pkg/core.py":
                self.errors.append(
                    f"Could not read the {description} diff for {entry.path}: induced failure"
                )
                return None
            return original(self, entry, args=args, description=description)

        monkeypatch.setattr(ChangeDetector, "_unit_diff", failing)

        result, report = cli_report(str(repo.root))
        assert result.exit_code == 3
        assert report["change_detection"]["degraded"] is True
        assert report["change_detection"]["errors"]
        assert any("degraded" in line.lower() for line in report["limitations"])
        assert "pkg/core.py" in {
            record["path"] for record in report["changed_files"]
        }
        info = next(
            record
            for record in report["symbol_mapping"]["files"]
            if record["path"] == "pkg/core.py"
        )
        assert info["precision"] == "file_level_only"
        assert report_only(mcp_report(repo.root)) == report

    def test_degraded_graph_build_should_set_the_caveat_exit_code(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken.py", "def broken(:\n    return 0\n")
        modify(repo, "pkg/core.py", "return 1", "return 25")

        result = run_cli(str(repo.root))
        assert result.exit_code == 3


# ---------------------------------------------------------------------------
# 14. Safety flags
# ---------------------------------------------------------------------------


class TestScenario14SafetyFlags:
    def test_every_mode_carries_the_static_only_flags(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 26")
        repo.git("add", "pkg/core.py")

        for args, options in (
            ((), {}),
            (("--staged-only",), {"staged_only": True}),
            (("--no-untracked",), {"untracked": False}),
            (("--depth", "1"), {"depth": 1}),
        ):
            _, report = cli_report(str(repo.root), *args)
            assert report_only(mcp_report(repo.root, **options)) == report
            for key, value in SAFETY_FLAGS.items():
                assert report[key] is value

        _, report = cli_report(str(repo.root))
        assert all(
            record["confirmed"] is True for record in report["ranked_impacts"]
        )
        assert all(
            any("not a runtime failure" in text.lower() or "runtime" in text.lower()
                for text in record["confidence_limitations"])
            for record in report["ranked_impacts"]
        )

    def test_human_output_prints_safety_flags(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 27")

        result = run_cli(str(repo.root), as_json=False)
        assert "navigation_only: true" in result.output
        assert "static_impact_only: true" in result.output
        assert "runtime_failure_verified: false" in result.output


# ---------------------------------------------------------------------------
# Known presentation defect
# ---------------------------------------------------------------------------


def test_no_ranked_flag_suppresses_the_ranked_section(repo_factory):
    repo = repo_factory(CHAIN_FILES)
    modify(repo, "pkg/core.py", "return 1", "return 30")

    result = run_cli(str(repo.root), "--no-ranked", as_json=False)
    assert result.exit_code == 0
    assert "=== Ranked Impacts" not in result.output


# ---------------------------------------------------------------------------
# Exit-code contract
# ---------------------------------------------------------------------------


class TestExitCodes:
    def test_clean_and_modified_runs_exit_zero(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        assert run_cli(str(repo.root)).exit_code == 0
        modify(repo, "pkg/core.py", "return 1", "return 28")
        assert run_cli(str(repo.root)).exit_code == 0

    def test_caveat_runs_exit_three(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 29")
        assert run_cli(str(repo.root), "--max-ranked", "1").exit_code == 3

    def test_workflow_errors_exit_one(self, repo_factory, tmp_path):
        repo = repo_factory(CHAIN_FILES)
        assert run_cli(str(repo.root), "--base", "no-such-revision").exit_code == 1

        plain = tmp_path / "plain"
        plain.mkdir()
        assert run_cli(str(plain)).exit_code == 1

    def test_usage_errors_exit_two(self):
        assert run_cli("/definitely/not/a/repository").exit_code == 2
        assert run_cli(".", "--depth", "-2").exit_code == 2
        assert run_cli(".", "--max-results", "0").exit_code == 2
