"""Phase 3F-F regression tests for the final backend corrections.

Covers F3F-E-01 (partial-build exit code), F3F-E-02 (unresolved relationship
diagnostics in the impact report), F3F-E-03 (``--no-ranked``) and F3F-E-04
(exit-code documentation).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from app.cli.commands import impact_cmd
from app.cli.main import cli
from app.git_ops.impact_service import SCHEMA_VERSION
from app.mcp.knowledge_tools import KnowledgeTools

pytestmark = pytest.mark.usefixtures("repo_factory")

ENVELOPE = {"success", "duration_ms"}

#: Top-level report keys that existed before Phase 3F-F.  Corrections must be
#: additive inside existing sections, never new top-level sections.
TOP_LEVEL_SECTIONS = {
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
}

SAFETY_KEYS = {
    "navigation_only",
    "static_impact_only",
    "runtime_failure_verified",
}

GRAPH_KEYS_BEFORE = {
    "source",
    "fresh",
    "cache_path",
    "build_status",
    "truncated",
    "file_count",
    "symbol_count",
    "edge_count",
    "diagnostic_count",
}

CHAIN_FILES = {
    "pkg/__init__.py": "",
    "pkg/core.py": "def helper():\n    return 1\n",
    "pkg/mid.py": "from pkg.core import helper\n\n\ndef mid():\n    return helper()\n",
    "pkg/top.py": "from pkg.mid import mid\n\n\ndef top():\n    return mid()\n",
}

UNRESOLVED_FILE = (
    "from pkg.core import nonexistent_name\n"
    "\n"
    "\n"
    "def call_thing():\n"
    "    return nonexistent_name()\n"
)


def run_cli(*args: str, as_json: bool = True):
    command = ["impact", *args]
    if as_json:
        command.append("--json")
    return CliRunner().invoke(cli, command)


def cli_report(*args: str):
    result = run_cli(*args)
    assert result.exit_code in (0, 3), result.output
    return result, json.loads(result.stdout)


def mcp_report(root, **options):
    payload = KnowledgeTools(str(root)).impact(**options)
    assert payload["success"] is True, payload.get("error")
    return payload


def report_only(payload):
    return {key: value for key, value in payload.items() if key not in ENVELOPE}


def modify(repo, relative, needle, replacement):
    text = (repo.root / relative).read_text(encoding="utf-8")
    assert needle in text
    repo.write(relative, text.replace(needle, replacement, 1))


def impact_paths(records):
    return {record.get("node_relative_path") for record in records}


# ---------------------------------------------------------------------------
# F3F-E-01 - exit codes
# ---------------------------------------------------------------------------


class TestPartialBuildExitCode:
    def test_partial_graph_build_exits_three(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken.py", "def broken(:\n    return 0\n")
        modify(repo, "pkg/core.py", "return 1", "return 2")

        result, report = cli_report(str(repo.root))

        assert result.exit_code == 3
        assert report["graph"]["build_status"] == "partial"
        assert report["graph"]["degraded"] is True
        assert report["graph"]["diagnostic_count"] >= 1
        # The usable part of the graph is still analysed.
        assert "pkg/mid.py" in impact_paths(report["direct_impacts"])

    def test_complete_graph_build_exits_zero(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 3")

        result, report = cli_report(str(repo.root))

        assert result.exit_code == 0
        assert report["graph"]["build_status"] == "complete"
        assert report["graph"]["degraded"] is False

    def test_workflow_errors_still_exit_one(self, repo_factory, tmp_path):
        repo = repo_factory(CHAIN_FILES)
        assert run_cli(str(repo.root), "--base", "no-such-revision").exit_code == 1

        plain = tmp_path / "plain"
        plain.mkdir()
        assert run_cli(str(plain)).exit_code == 1

    def test_partial_build_is_reported_in_human_output(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken.py", "def broken(:\n    return 0\n")
        modify(repo, "pkg/core.py", "return 1", "return 4")

        result = run_cli(str(repo.root), as_json=False)

        assert result.exit_code == 3
        assert "partial" in result.output.lower()

    def test_mcp_exposes_the_same_degraded_state(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken.py", "def broken(:\n    return 0\n")
        modify(repo, "pkg/core.py", "return 1", "return 5")

        payload = mcp_report(repo.root)

        assert payload["success"] is True
        assert payload["graph"]["build_status"] == "partial"
        assert payload["graph"]["degraded"] is True
        # Envelope contract unchanged: still success + duration_ms only.
        assert set(payload) - set(report_only(payload)) == ENVELOPE


# ---------------------------------------------------------------------------
# F3F-E-02 - unresolved relationship diagnostics
# ---------------------------------------------------------------------------


class TestUnresolvedDiagnostics:
    def test_unresolved_imports_are_preserved(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken_import.py", UNRESOLVED_FILE)

        _, report = cli_report(str(repo.root))
        graph = report["graph"]

        assert graph["relationship_diagnostics_available"] is True
        assert graph["unresolved_import_count"] == len(graph["unresolved_imports"])
        assert graph["unresolved_import_count"] >= 1

        record = graph["unresolved_imports"][0]
        assert record["kind"] == "import"
        assert record["code"] == "unresolved_import"
        assert record["resolution"] == "unresolved"
        assert record["path"] == "pkg/broken_import.py"
        assert record["line"] == 1
        assert "nonexistent_name" in record["message"]
        assert record["severity"] == "warning"
        assert Path(record["path"]).is_absolute() is False

    def test_unresolved_calls_are_preserved(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken_import.py", UNRESOLVED_FILE)

        _, report = cli_report(str(repo.root))
        calls = report["graph"]["unresolved_calls"]

        assert report["graph"]["unresolved_call_count"] == len(calls)
        assert calls, "the unresolved call to nonexistent_name() must be reported"
        record = calls[0]
        assert record["kind"] == "call"
        assert record["code"] == "call_unresolved_no_target"
        assert record["resolution"] == "unresolved"
        assert record["path"] == "pkg/broken_import.py"
        assert record["line"] == 5
        assert "nonexistent_name" in record["message"]

    def test_diagnostics_are_deterministic(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken_import.py", UNRESOLVED_FILE)
        repo.write("other/broken.py", "def nope(:\n    return 0\n")

        first = run_cli(str(repo.root))
        second = run_cli(str(repo.root))
        assert first.stdout == second.stdout

        graph = json.loads(first.stdout)["graph"]
        assert graph["unresolved_imports"] == json.loads(second.stdout)["graph"][
            "unresolved_imports"
        ]
        # Deterministic builder order: path, then line.
        keys = [
            (record["path"], record["line"] or 0)
            for record in graph["unresolved_imports"]
        ]
        assert keys == sorted(keys)

    def test_cli_and_mcp_diagnostics_match(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken_import.py", UNRESOLVED_FILE)
        modify(repo, "pkg/core.py", "return 1", "return 6")

        _, report = cli_report(str(repo.root))
        payload = mcp_report(repo.root)

        assert report_only(payload) == report
        assert payload["graph"]["unresolved_imports"] == report["graph"][
            "unresolved_imports"
        ]
        assert payload["graph"]["unresolved_calls"] == report["graph"][
            "unresolved_calls"
        ]

    def test_unresolved_diagnostics_are_not_confirmed_impacts(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken_import.py", UNRESOLVED_FILE)
        modify(repo, "pkg/core.py", "return 1", "return 7")

        _, report = cli_report(str(repo.root))

        assert report["graph"]["unresolved_import_count"] >= 1
        # Unresolved relationships are diagnostics, not impacts.
        assert report["summary"]["unresolved_impact_count"] == 0
        assert report["summary"]["ambiguous_impact_count"] == 0
        assert report["unconfirmed_impacts"] == []
        for bucket in ("direct_impacts", "transitive_impacts"):
            assert "pkg/broken_import.py" not in impact_paths(report[bucket])
        assert "pkg/broken_import.py" not in {
            (record.get("original_impact") or {}).get("node_relative_path")
            for record in report["ranked_impacts"]
        }
        # Evidence is edge provenance only; diagnostics never become evidence
        # for a confirmed impact.
        assert all(
            record["edge_id"]
            for record in report["evidence"]["edge_records"]
        )

    def test_cached_mode_does_not_claim_zero_unresolved_relationships(
        self, repo_factory
    ):
        from app.code_graph import CodeGraphBuilder
        from app.code_graph.serialization import write_graph_file

        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken_import.py", UNRESOLVED_FILE)
        graph = CodeGraphBuilder(repo.root).build().graph
        assert graph is not None
        destination = repo.root / ".kitehut" / "graph" / "repository.json"
        destination.parent.mkdir(parents=True, exist_ok=True)
        ok, diagnostics = write_graph_file(graph, destination, validate=True)
        assert ok, [item.message for item in diagnostics]

        _, report = cli_report(str(repo.root), "--graph", "cached")
        cached = report["graph"]

        assert cached["relationship_diagnostics_available"] is False
        assert cached["unresolved_imports"] == []
        assert cached["unresolved_calls"] == []


# ---------------------------------------------------------------------------
# F3F-E-03 - --no-ranked / --ranked
# ---------------------------------------------------------------------------


class TestRankedFlag:
    def test_no_ranked_hides_the_human_ranked_section(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 8")

        result = run_cli(str(repo.root), "--no-ranked", as_json=False)

        assert result.exit_code == 0
        assert "=== Ranked Impacts" not in result.output
        assert "=== Analysis Type" in result.output

    def test_ranked_displays_the_human_ranked_section(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 9")

        result = run_cli(str(repo.root), "--ranked", as_json=False)

        assert result.exit_code == 0
        assert "=== Ranked Impacts" in result.output

    def test_ranked_flag_does_not_change_json_output(self, repo_factory):
        repo = repo_factory(CHAIN_FILES)
        modify(repo, "pkg/core.py", "return 1", "return 10")

        with_ranked = run_cli(str(repo.root), "--ranked")
        without_ranked = run_cli(str(repo.root), "--no-ranked")

        assert with_ranked.exit_code == without_ranked.exit_code == 0
        assert with_ranked.stdout == without_ranked.stdout
        assert json.loads(without_ranked.stdout)["ranked_impacts"]


# ---------------------------------------------------------------------------
# F3F-E-04 - documentation consistency
# ---------------------------------------------------------------------------


class TestExitCodeDocumentation:
    def test_module_docstring_matches_the_exit_code_constants(self):
        documentation = (impact_cmd.__doc__ or "").lower()

        assert impact_cmd.EXIT_OK == 0
        assert impact_cmd.EXIT_WORKFLOW_ERROR == 1
        assert impact_cmd.EXIT_WITH_WARNINGS == 3

        assert "0 success" in documentation
        assert "1 workflow error" in documentation
        assert "2 usage error" in documentation
        assert "3" in documentation
        assert "warnings" in documentation
        # The inverted wording from Phase 3F must be gone.
        assert "1 analysis with warnings" not in documentation
        assert "3 workflow/error" not in documentation

    def test_cli_help_documents_the_exit_codes(self):
        result = CliRunner().invoke(cli, ["impact", "--help"])

        assert result.exit_code == 0
        # Click wraps the epilog; compare on normalised whitespace.
        help_text = " ".join(result.output.split())
        assert "Exit codes" in help_text
        assert "1 workflow error" in help_text
        assert "3 completed with warnings" in help_text


# ---------------------------------------------------------------------------
# Compatibility
# ---------------------------------------------------------------------------


class TestJsonSchemaCompatibility:
    def test_no_new_top_level_sections_and_graph_keys_are_additive(
        self, repo_factory
    ):
        repo = repo_factory(CHAIN_FILES)
        repo.write("pkg/broken_import.py", UNRESOLVED_FILE)
        modify(repo, "pkg/core.py", "return 1", "return 11")

        _, report = cli_report(str(repo.root))

        assert set(report) == TOP_LEVEL_SECTIONS | SAFETY_KEYS
        assert report["schema_version"] == SCHEMA_VERSION == 1
        assert GRAPH_KEYS_BEFORE <= set(report["graph"])
        assert {
            "degraded",
            "relationship_diagnostics_available",
            "unresolved_import_count",
            "unresolved_call_count",
            "unresolved_imports",
            "unresolved_calls",
        } <= set(report["graph"])
        # Existing values keep their meaning.
        assert report["graph"]["source"] == "build"
        assert report["graph"]["fresh"] is True
        assert report["repository"]["file_count"] == report["graph"]["file_count"]
