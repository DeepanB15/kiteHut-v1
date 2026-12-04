"""Tests for the read-only ``kitehut_impact`` MCP tool (Phase 3F Subphase D).

The tool must expose the existing :class:`app.git_ops.impact_service.ImpactWorkflow`
without adding analysis logic: every assertion here compares the MCP payload
with the same report the CLI emits.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from app.cli.main import cli
from app.git_ops.impact_service import SCHEMA_VERSION
from app.mcp.knowledge_tools import TOOL_SPECS, KnowledgeTools
from app.mcp.server import KiteHutMCPServer

pytestmark = pytest.mark.usefixtures("repo_factory")


SIMPLE_MODULE = (
    "def helper():\n"
    "    return 42\n"
    "\n"
    "\n"
    "def main():\n"
    "    return helper()\n"
)

CHAIN = {
    "pkg/a.py": "def a():\n    return 1\n",
    "pkg/b.py": "from pkg.a import a\n\ndef b():\n    return a()\n",
    "pkg/c.py": "from pkg.b import b\n\ndef c():\n    return b()\n",
}

REPORT_SECTIONS = (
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
)

#: Transport metadata added by ``KnowledgeTools._guard``; never part of the report.
ENVELOPE = {"success", "duration_ms"}

EXPECTED_PARAMETERS = {
    "base",
    "working_tree",
    "staged_only",
    "untracked",
    "depth",
    "kinds",
    "exclusions",
    "max_results",
    "max_ranked",
    "graph",
    "max_files",
    "exclude",
}


def mcp_report(repo, **options):
    """Run the MCP tool directly and require success."""
    payload = KnowledgeTools(str(repo.root)).impact(**options)
    assert payload["success"] is True, payload.get("error")
    return payload


def cli_report(*args: str):
    result = CliRunner().invoke(cli, ["impact", *args, "--json"])
    assert result.exit_code in (0, 3), result.output
    return json.loads(result.stdout)


class TestRegistration:
    def test_tool_is_registered_and_advertised(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        server = KiteHutMCPServer(str(repo.root))

        assert "kitehut_impact" in server.get_registered_tool_names()
        assert "kitehut_impact" in server.discover()["tools"]
        assert ("kitehut_impact" in {name for name, _, _ in TOOL_SPECS})

        # The default server stays read-only: no mutating agent tools.
        names = set(server.get_registered_tool_names())
        assert not names & {
            "write_file",
            "edit_file",
            "delete_file",
            "run_command",
            "git_commit",
            "git_checkout",
        }

    def test_tool_schema_matches_the_cli_options(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        server = KiteHutMCPServer(str(repo.root))

        spec = next(
            item
            for item in server.list_tool_specs()
            if item["function"]["name"] == "kitehut_impact"
        )
        function = spec["function"]
        assert function["description"]
        assert set(function["parameters"]["properties"]) == EXPECTED_PARAMETERS
        # Every option is optional: the tool defaults mirror the CLI defaults.
        assert function["parameters"].get("required", []) == []

        tool = next(
            item
            for item in server.mcp._tool_manager.list_tools()
            if item.name == "kitehut_impact"
        )
        assert set(tool.parameters["properties"]) == EXPECTED_PARAMETERS


class TestValidRepository:
    def test_report_matches_the_phase_3f_contract(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "43"))

        payload = mcp_report(repo)
        report = {key: value for key, value in payload.items() if key not in ENVELOPE}

        for section in REPORT_SECTIONS:
            assert section in report, f"missing report section {section!r}"
        assert report["schema_version"] == SCHEMA_VERSION
        assert report["navigation_only"] is True
        assert report["static_impact_only"] is True
        assert report["runtime_failure_verified"] is False
        assert report["workflow"]["read_only"] is True
        assert report["changeset_summary"]["unit_count"] == 1
        assert report["changed_files"][0]["path"] == "pkg/main.py"
        assert set(report) == set(REPORT_SECTIONS) | {
            "navigation_only",
            "static_impact_only",
            "runtime_failure_verified",
        }

    def test_tool_is_read_only_and_deterministic(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "44"))
        # Compare the working tree only: ``git status`` may refresh .git/index.
        def working_tree_bytes():
            return {
                path: path.read_bytes()
                for path in repo.root.rglob("*")
                if path.is_file() and ".git" not in path.parts
            }

        before = working_tree_bytes()
        status_before = repo.git("status", "--porcelain")

        first = mcp_report(repo)
        second = mcp_report(repo)

        after = working_tree_bytes()
        assert before == after
        assert repo.git("status", "--porcelain") == status_before
        assert (
            {key: value for key, value in first.items() if key not in ENVELOPE}
            == {key: value for key, value in second.items() if key not in ENVELOPE}
        )


class TestErrors:
    def test_invalid_repository_reports_a_clean_error(self, tmp_path):
        not_a_repo = tmp_path / "not-a-repo"
        not_a_repo.mkdir()

        payload = KnowledgeTools(str(not_a_repo)).impact()
        assert payload["success"] is False
        assert "git repository" in payload["error"].lower()
        assert "Traceback" not in payload["error"]

    def test_invalid_base_revision_reports_a_clean_error(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        payload = KnowledgeTools(str(repo.root)).impact(base="no-such-revision")
        assert payload["success"] is False
        assert payload["error"].strip()


class TestInputValidation:
    @pytest.mark.parametrize(
        "options, fragment",
        [
            ({"graph": "bogus"}, "graph_source"),
            ({"kinds": "contains"}, "never propagates impact"),
            ({"kinds": "not-a-kind"}, "unknown edge kind"),
            ({"depth": -5}, "max_depth"),
            ({"max_ranked": 0}, "max_ranked"),
            ({"max_results": 0}, "max_results"),
            ({"base": "HEAD", "staged_only": True}, "cannot be combined"),
        ],
    )
    def test_invalid_options_are_rejected_cleanly(self, repo_factory, options, fragment):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "55"))

        payload = KnowledgeTools(str(repo.root)).impact(**options)
        assert payload["success"] is False
        assert fragment in payload["error"].lower()
        assert "Traceback" not in payload["error"]

    def test_rejected_options_do_not_run_the_workflow(self, repo_factory, monkeypatch):
        from app.git_ops import impact_service

        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        calls = []

        class _Forbidden:
            def __init__(self, *args, **kwargs):
                calls.append(args)
                raise AssertionError("workflow must not run for invalid options")

        monkeypatch.setattr(impact_service, "ImpactWorkflow", _Forbidden)
        payload = KnowledgeTools(str(repo.root)).impact(graph="bogus")
        assert payload["success"] is False
        assert calls == []


class TestModes:
    def test_base_revision_mode(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/main.py", SIMPLE_MODULE + "\n\ndef later():\n    return 1\n")
        second = repo.commit("second")
        repo.write("pkg/main.py", SIMPLE_MODULE + "\n\ndef later():\n    return 2\n")
        repo.commit("third")

        payload = mcp_report(repo, base=second)
        assert payload["mode"]["detection"] == "base"
        assert payload["mode"]["base_revision"] == second
        assert payload["changeset_summary"]["unit_count"] == 1
        assert payload["workflow"]["base_comparison_excludes_working_tree"] is True

    def test_working_tree_is_the_default_mode(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "45"))

        payload = mcp_report(repo)
        assert payload["mode"]["detection"] == "working_tree"
        assert payload["changed_files"][0]["path"] == "pkg/main.py"

    def test_no_working_tree_selects_staged_detection(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "46"))
        repo.git("add", "pkg/main.py")

        payload = mcp_report(repo, working_tree=False)
        assert payload["mode"]["detection"] == "staged"
        assert payload["workflow"]["staged_only"] is True

    def test_staged_only_ignores_unstaged_edits(self, repo_factory):
        repo = repo_factory(
            {"pkg/main.py": SIMPLE_MODULE, "pkg/other.py": SIMPLE_MODULE}
        )
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "47"))
        repo.git("add", "pkg/main.py")
        repo.write("pkg/other.py", SIMPLE_MODULE.replace("42", "48"))

        payload = mcp_report(repo, staged_only=True)
        assert payload["workflow"]["staged_only"] is True
        paths = {record["path"] for record in payload["changed_files"]}
        assert paths == {"pkg/main.py"}

    def test_untracked_toggle(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/new.py", "def fresh():\n    return 1\n")

        with_untracked = mcp_report(repo, untracked=True)
        without_untracked = mcp_report(repo, untracked=False)

        assert "pkg/new.py" in {
            record["path"] for record in with_untracked["changed_files"]
        }
        assert "pkg/new.py" not in {
            record["path"] for record in without_untracked["changed_files"]
        }


class TestGraphModes:
    def test_fresh_build_is_the_default(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "49"))

        payload = mcp_report(repo)
        assert payload["graph"]["source"] == "build"
        assert payload["repository"]["graph_source"] == "build"

    def test_cached_graph_is_loaded_and_reported(self, repo_factory):
        from app.knowledge import generate

        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        result = generate(repo.root)
        assert result.ok, result.errors
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "50"))

        payload = mcp_report(repo, graph="cached")
        assert payload["graph"]["source"] == "cached"
        assert payload["repository"]["graph_source"] == "cached"
        assert any("cache" in line.lower() for line in payload["limitations"])

    def test_missing_cache_is_a_clean_error(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "51"))

        payload = KnowledgeTools(str(repo.root)).impact(graph="cached")
        assert payload["success"] is False
        assert "graph" in payload["error"].lower() or "cache" in payload["error"].lower()


class TestDegradedAndTruncation:
    def test_broken_source_is_reported_as_degraded(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/broken.py", "def broken(:\n    return 1\n")
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "52"))

        payload = mcp_report(repo)
        assert payload["analysis_warnings"], "a syntax error must surface as a warning"
        assert any(
            "syntax" in warning.lower() for warning in payload["analysis_warnings"]
        )
        assert payload["graph"]["diagnostic_count"] >= 1

    def test_ranking_truncation_is_preserved(self, repo_factory):
        repo = repo_factory(CHAIN)
        repo.write("pkg/a.py", "def a():\n    return 5\n")

        payload = mcp_report(repo, max_ranked=1)
        truncation = payload["truncation"]
        assert truncation["ranking_truncated"] is True
        assert truncation["max_ranked"] == 1
        assert truncation["components_found"] > truncation["components_returned"] == 1
        assert len(payload["ranked_impacts"]) == 1
        assert "unconfirmed_impacts" in payload
        assert payload["ranking"]["metadata"]["confirmed_truncated"] is True

    def test_ranking_evidence_and_provenance_are_preserved(self, repo_factory):
        repo = repo_factory(CHAIN)
        repo.write("pkg/a.py", "def a():\n    return 6\n")

        payload = mcp_report(repo)
        assert payload["ranked_impacts"], "fixture must rank at least one component"
        record = payload["ranked_impacts"][0]
        assert record["evidence_paths"]
        assert record["factor_contributions"]
        assert record["original_impact"]["node_id"] == record["node_id"]
        assert payload["evidence"], "edge provenance must be retained"
        weights = payload["ranking"]["factor_weights"]
        assert sum(weights.values()) == pytest.approx(1.0)


class TestCliParity:
    def test_report_schema_matches_cli_json(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "53"))

        mcp_payload = mcp_report(repo)
        report = {key: value for key, value in mcp_payload.items() if key not in ENVELOPE}
        cli_payload = cli_report(str(repo.root))

        assert report == cli_payload
        assert report["schema_version"] == cli_payload["schema_version"]
        assert set(report) == set(cli_payload)

    def test_equivalent_options_match_cli_json(self, repo_factory):
        repo = repo_factory(CHAIN)
        repo.write("pkg/a.py", "def a():\n    return 7\n")

        mcp_payload = mcp_report(repo, max_ranked=1, untracked=False)
        report = {key: value for key, value in mcp_payload.items() if key not in ENVELOPE}
        cli_payload = cli_report(str(repo.root), "--max-ranked", "1", "--no-untracked")

        assert report == cli_payload

    def test_staged_parity_with_cli(self, repo_factory):
        repo = repo_factory({"pkg/main.py": SIMPLE_MODULE})
        repo.write("pkg/main.py", SIMPLE_MODULE.replace("42", "54"))
        repo.git("add", "pkg/main.py")

        mcp_payload = mcp_report(repo, working_tree=False)
        report = {key: value for key, value in mcp_payload.items() if key not in ENVELOPE}
        cli_payload = cli_report(str(repo.root), "--no-working-tree")

        assert report == cli_payload
