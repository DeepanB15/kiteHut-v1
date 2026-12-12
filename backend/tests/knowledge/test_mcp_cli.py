import asyncio
import json
import shutil
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from app.cli.main import cli
from app.mcp.knowledge_tools import KnowledgeTools, TOOL_SPECS
from app.mcp.server import KiteHutMCPServer, RepoLensMCPServer


# ---- CLI (in-process, temporary repos only) -------------------------------------
def invoke(*args):
    return CliRunner().invoke(cli, list(args))


def test_cli_full_journey(repo):
    r = invoke("analyze", str(repo)); assert r.exit_code == 0, r.output
    assert (repo / ".kitehut/knowledge/INDEX.md").exists() and (repo / ".kitehut/visualization/graph.html").exists()
    r = invoke("status", str(repo), "--knowledge-only"); assert r.exit_code == 0 and "FRESH" in r.output
    (repo / "pkg/util.py").write_text("def helper(x):\n    return x\n", encoding="utf-8")
    r = invoke("status", str(repo), "-k", "--strict"); assert r.exit_code == 3 and "STALE" in r.output
    r = invoke("refresh", str(repo)); assert r.exit_code == 0, r.output
    assert invoke("status", str(repo), "-k", "--strict").exit_code == 0
    r = invoke("refresh", str(repo)); assert r.exit_code == 0 and "Already up to date" in r.output


def test_cli_subcommands_generate_only_their_parts(repo):
    assert invoke("graph", str(repo)).exit_code == 0
    assert (repo / ".kitehut/graph/repository.json").exists() and not (repo / ".kitehut/knowledge").exists()
    assert invoke("knowledge", str(repo)).exit_code == 0 and (repo / ".kitehut/knowledge/INDEX.md").exists()
    assert not (repo / ".kitehut/visualization").exists()
    assert invoke("visualize", str(repo)).exit_code == 0 and (repo / ".kitehut/visualization/graph.html").exists()
    meta = json.loads((repo / ".kitehut/metadata.json").read_text(encoding="utf-8"))
    assert set(meta["outputs"]) == {"graph", "knowledge", "visualization"}


def test_cli_errors_have_human_message_and_exit_code_1(tmp_path, repo):
    r = invoke("analyze", str(tmp_path / "nope")); assert r.exit_code == 1 and "does not exist" in r.output
    assert "Traceback" not in r.output
    r = invoke("analyze", str(repo / "pkg/core.py")); assert r.exit_code == 1 and "not a directory" in r.output
    r = invoke("refresh", str(repo)); assert r.exit_code == 1 and "analyze" in r.output
    r = invoke("context", str(repo), "x"); assert r.exit_code == 1 and "analyze" in r.output


def test_cli_context_and_evidence(analyzed):
    repo, _ = analyzed
    r = invoke("context", str(repo), "Engine run", "--format", "json")
    data = json.loads(r.output); assert r.exit_code == 0 and data["items"] and data["items"][0]["reference"]
    r = invoke("evidence", str(repo), "main exists", "--file", "pkg/core.py", "--verify", "--json")
    assert r.exit_code == 0 and json.loads(r.output)["status"] == "SUPPORTED"


def test_cli_help_lists_new_commands():
    out = invoke("--help").output
    for name in ("analyze", "graph", "knowledge", "visualize", "refresh", "status", "context", "evidence", "mcp"):
        assert name in out


def test_cli_does_not_modify_repo_sources(repo):
    before = {p: p.read_bytes() for p in repo.rglob("*.py")}
    invoke("analyze", str(repo)); invoke("refresh", str(repo), "--force")
    assert before == {p: p.read_bytes() for p in repo.rglob("*.py") if ".kitehut" not in p.parts}


# ---- MCP: direct tool functions -------------------------------------------------
def test_mcp_tools_direct(analyzed):
    repo, _ = analyzed
    t = KnowledgeTools(str(repo))
    o = t.overview(); assert o["success"] and o["files"] == 3 and o["freshness"]["state"] == "fresh"
    assert t.search_symbols("helper")["symbols"][0]["reference"] == "pkg/util.py:1-2"
    assert [c["qualified_name"] for c in t.find_callers("pkg/core.Engine")["callers"]] == ["pkg/core.main"]
    assert [c["qualified_name"] for c in t.find_callees("pkg/core.main")["callees"]][:1] == ["pkg/core.Engine"]
    assert t.find_dependencies("pkg/core.py")["imports"] == [{"path": "pkg/util.py"}]
    assert t.find_dependencies("pkg/util.py")["imported_by"] == [{"path": "pkg/core.py"}]
    assert not t.find_dependencies("../../etc/passwd")["success"]
    assert t.get_context("Engine run")["items"]
    assert t.get_evidence("m", file="pkg/core.py", verify=True)["status"] == "SUPPORTED"
    assert t.read_knowledge()["content"].startswith("<!--")
    assert not t.read_knowledge("../metadata.json")["success"]
    assert t.check_freshness()["state"] == "fresh"
    assert not t.find_callers("nonexistent_symbol")["success"]


def test_mcp_tools_report_missing_knowledge_cleanly(repo):
    r = KnowledgeTools(str(repo)).overview()
    assert r["success"] is False and "analyze" in r["error"]


def test_mcp_server_default_is_read_only_and_optin_exposes_agent_tools(analyzed):
    repo, _ = analyzed
    default = set(KiteHutMCPServer(str(repo)).get_registered_tool_names())
    assert {n for n, _, _ in TOOL_SPECS} <= default
    assert not default & {"write_file", "edit_file", "delete_file", "run_command", "git_commit", "git_checkout"}
    registered = {t.name for t in KiteHutMCPServer(str(repo)).mcp._tool_manager.list_tools()}
    assert registered == default
    opted = set(KiteHutMCPServer(str(repo), allow_agent_tools=True).get_registered_tool_names())
    assert {"write_file", "run_command"} <= opted
    legacy = set(RepoLensMCPServer(str(repo)).get_registered_tool_names())  # deprecated, behavior unchanged
    assert {"write_file", "run_command"} <= legacy and len(legacy) == 31 and not any(n.startswith("kitehut_") for n in legacy)


def test_mcp_discover_is_kitehut_branded(analyzed):
    d = KiteHutMCPServer(str(analyzed[0])).discover()
    assert d["server"] == "KiteHut MCP" and d["allow_agent_tools"] is False


# ---- MCP: real stdio protocol smoke test ----------------------------------------
def _stdio_server_params(repo):
    from mcp import StdioServerParameters

    exe = shutil.which("kitehut")
    return StdioServerParameters(command=exe, args=["mcp", str(repo)]) if exe else \
        StdioServerParameters(command=sys.executable, args=["-m", "app.cli.main", "mcp", str(repo)])


def test_mcp_stdio_advertises_application_version(analyzed):
    """The initialize handshake must report KiteHut 0.1.0, not the MCP SDK version."""
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client
    repo, _ = analyzed
    params = _stdio_server_params(repo)

    async def go():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                return await s.initialize()

    init = asyncio.run(asyncio.wait_for(go(), 60))
    assert init.serverInfo.name == "KiteHut"
    assert init.serverInfo.version == "0.1.0"


def test_mcp_stdio_protocol_smoke(analyzed):
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client
    repo, _ = analyzed
    params = _stdio_server_params(repo)

    async def go():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                names = {t.name for t in (await s.list_tools()).tools}
                res = await s.call_tool("kitehut_search_symbols", {"query": "Engine"})
                ctx = await s.call_tool("kitehut_get_context", {"query": "Engine run"})
                return names, json.loads(res.content[0].text), json.loads(ctx.content[0].text)

    names, search, ctx = asyncio.run(asyncio.wait_for(go(), 60))
    assert "kitehut_overview" in names and "write_file" not in names
    assert search["total"] >= 1 and ctx["items"]


def test_cli_version_matches_package_version():
    from app import __version__
    r = invoke("--version")
    assert r.exit_code == 0 and __version__ in r.output and "2.0.0" not in r.output


# ---- MCP: kitehut_traverse direct tool functions -------------------------------
def _node_id(repo, name):
    """Deterministic graph node ID for a symbol, resolved with the real builder."""
    from app.code_graph import CodeGraphBuilder

    graph = CodeGraphBuilder(str(repo)).build().graph
    return next(symbol.id for symbol in graph.symbols if symbol.name == name)


def _data(response):
    assert response["success"] is True, response
    return response["data"]


def test_mcp_traverse_direct_is_structured_and_read_only(analyzed):
    repo, _ = analyzed
    before = {p: p.read_bytes() for p in repo.rglob("*.py")}
    start = _node_id(repo, "main")

    response = KnowledgeTools(str(repo)).traverse(start, kinds="calls")
    data = _data(response)

    assert set(data) == {
        "start_node_id", "visited_nodes", "traversed_edges", "unresolved_edges",
        "ambiguous_edges", "unresolved_relationships", "ambiguous_relationships",
        "paths", "traversal_depth", "truncated", "metadata",
    }
    assert data["start_node_id"] == start and start in data["visited_nodes"]
    assert data["paths"] == [] and data["unresolved_edges"] == [] and data["ambiguous_edges"] == []
    assert data["traversal_depth"] >= 1 and data["truncated"] is False
    assert data["traversed_edges"], data

    edge = data["traversed_edges"][0]
    assert set(edge) == {
        "edge_id", "kind", "provenance_kind", "resolution", "discovery_method",
        "source_id", "target_id", "source_file", "start_line", "end_line",
        "start_column", "end_column", "depth",
    }
    assert edge["kind"] == "calls" and edge["resolution"] == "resolved"
    assert edge["source_id"] == start and edge["target_id"] in data["visited_nodes"]
    assert edge["provenance_kind"] == "call_site" and edge["discovery_method"] == "extracted"
    assert edge["source_file"] == "pkg/core.py" and edge["start_line"] >= 1 and edge["depth"] >= 1
    assert response["duration_ms"] >= 0 and json.loads(json.dumps(response)) == response

    assert before == {p: p.read_bytes() for p in repo.rglob("*.py") if ".kitehut" not in p.parts}


def test_mcp_traverse_direct_depth_paths_and_determinism(analyzed):
    repo, _ = analyzed
    tools = KnowledgeTools(str(repo))
    start = _node_id(repo, "main")

    shallow = _data(tools.traverse(start, depth=0, include_paths=True))
    assert shallow["visited_nodes"] == [start] and shallow["paths"] == []
    assert shallow["traversed_edges"] == [] and shallow["traversal_depth"] == 0

    deep = _data(tools.traverse(start, include_paths=True))
    assert deep["paths"] and all(path[0] == start for path in deep["paths"])
    assert {node for path in deep["paths"] for node in path} == set(deep["visited_nodes"])
    assert _data(tools.traverse(start, include_paths=True)) == deep


def test_mcp_traverse_direct_filters_and_limits(analyzed):
    repo, _ = analyzed
    tools = KnowledgeTools(str(repo))
    start = _node_id(repo, "main")
    unfiltered = _data(tools.traverse(start))

    # Whitespace is trimmed and empty entries are dropped (an empty filter is no filter).
    assert _data(tools.traverse(start, kinds=" , ")) == unfiltered
    calls_only = _data(tools.traverse(start, kinds=" calls , "))["traversed_edges"]
    assert calls_only and all(edge["kind"] == "calls" for edge in calls_only)
    assert len(calls_only) < len(unfiltered["traversed_edges"])

    # Node exclusions drop the excluded node from the traversal.
    engine = _node_id(repo, "Engine")
    excluded = _data(tools.traverse(start, exclusions=f" {engine} ,"))
    assert engine not in excluded["visited_nodes"]

    limited = _data(tools.traverse(start, max_results=1))
    edges = limited["traversed_edges"] + limited["unresolved_edges"] + limited["ambiguous_edges"]
    assert len(edges) <= 1 and limited["truncated"] is True


def test_mcp_traverse_direct_rejects_invalid_input_structurally(analyzed):
    repo, _ = analyzed
    tools = KnowledgeTools(str(repo))
    start = _node_id(repo, "main")

    unknown = tools.traverse("not-a-node-id")
    assert unknown["success"] is False and "Unknown start node" in unknown["error"]

    invalid_kind = tools.traverse(start, kinds=" calls , bogus ")
    assert invalid_kind["success"] is False and "unknown edge kind 'bogus'" in invalid_kind["error"]
    # The message lists the allowed values so the caller can correct the filter.
    assert "contains, defines, imports, calls" in invalid_kind["error"]

    for bad in ({"direction": "sideways"}, {"depth": -2}, {"max_results": 0}):
        response = tools.traverse(start, **bad)
        assert response["success"] is False and "Traversal error" in response["error"]


# ---- MCP: kitehut_traverse contract details ----------------------------------
def _file_id(repo, relative_path):
    from app.code_graph import CodeGraphBuilder

    graph = CodeGraphBuilder(str(repo)).build().graph
    return next(f.id for f in graph.files if f.relative_path == relative_path)


def _stub_resolution_builder(monkeypatch, repo):
    """Serve the real graph with one CALLS edge unresolved and one IMPORTS edge ambiguous."""
    from app.code_graph import CodeGraphBuilder
    from app.code_graph.models import ResolutionKind

    build_result = CodeGraphBuilder(str(repo)).build()
    graph = build_result.graph
    calls = next(edge for edge in graph.edges if edge.kind.value == "calls")
    imports = next(edge for edge in graph.edges if edge.kind.value == "imports")
    calls.resolution = ResolutionKind.UNRESOLVED
    imports.resolution = ResolutionKind.AMBIGUOUS

    class _StubBuilder:
        def __init__(self, _root):
            pass

        def build(self):
            return build_result

    import app.code_graph as package

    monkeypatch.setattr(package, "CodeGraphBuilder", _StubBuilder)
    return graph


def test_mcp_traverse_include_unresolved_is_meaningful(analyzed, monkeypatch):
    repo, _ = analyzed
    graph = _stub_resolution_builder(monkeypatch, repo)
    tools = KnowledgeTools(str(repo))
    main = next(symbol.id for symbol in graph.symbols if symbol.name == "main")

    default = _data(tools.traverse(main, kinds="calls"))
    assert default["unresolved_edges"] == []
    assert default["traversed_edges"] == []
    assert default["visited_nodes"] == [main]
    assert default["metadata"]["include_unresolved"] is False

    included = _data(tools.traverse(main, kinds="calls", include_unresolved=True))
    assert included["unresolved_edges"]
    assert included["unresolved_edges"][0]["resolution"] == "unresolved"
    assert included["metadata"]["include_unresolved"] is True


def test_mcp_traverse_ambiguous_edges_are_always_returned(analyzed, monkeypatch):
    repo, _ = analyzed
    graph = _stub_resolution_builder(monkeypatch, repo)
    tools = KnowledgeTools(str(repo))
    imports = next(edge for edge in graph.edges if edge.kind.value == "imports")

    payload = _data(tools.traverse(imports.source_id, kinds="imports", depth=1))

    assert payload["ambiguous_edges"]
    assert all(
        edge["resolution"] == "ambiguous" for edge in payload["ambiguous_edges"]
    )


def test_mcp_traverse_exact_limit_is_not_truncated(analyzed):
    repo, _ = analyzed
    tools = KnowledgeTools(str(repo))
    start = _node_id(repo, "main")

    complete = _data(tools.traverse(start, kinds="calls"))
    total = len(complete["traversed_edges"])
    assert total >= 1 and complete["truncated"] is False

    exact = _data(tools.traverse(start, kinds="calls", max_results=total))
    assert len(exact["traversed_edges"]) == total
    assert exact["truncated"] is False


def test_mcp_traverse_both_direction_follows_incoming(analyzed):
    repo, _ = analyzed
    util_file = _file_id(repo, "pkg/util.py")
    core_file = _file_id(repo, "pkg/core.py")

    payload = _data(
        KnowledgeTools(str(repo)).traverse(
            util_file, direction="both", kinds="imports", depth=1
        )
    )

    # pkg/core.py imports pkg/util.py, so `both` must reach the importer.
    assert core_file in payload["visited_nodes"]
    assert payload["traversal_depth"] == 1


# ---- MCP: kitehut_traverse over real stdio ------------------------------------
def test_mcp_stdio_traverse_is_available_and_structured(analyzed):
    """End-to-end traversal through the MCP stdio protocol."""
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    repo, _ = analyzed
    start = _node_id(repo, "main")
    params = _stdio_server_params(repo)

    async def go():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                tools = (await s.list_tools()).tools
                ok = await s.call_tool(
                    "kitehut_traverse",
                    {"start_node_id": start, "include_paths": True, "kinds": "calls"},
                )
                bad = await s.call_tool(
                    "kitehut_traverse", {"start_node_id": start, "kinds": "not_a_kind"}
                )
                return tools, ok, bad

    tools, ok, bad = asyncio.run(asyncio.wait_for(go(), 120))
    by_name = {tool.name: tool for tool in tools}
    assert "kitehut_traverse" in by_name
    schema = by_name["kitehut_traverse"].inputSchema
    assert schema["required"] == ["start_node_id"]
    assert schema["properties"]["include_paths"]["default"] is False
    assert schema["properties"]["depth"]["default"] == -1

    data = _data(json.loads(ok.content[0].text))
    assert data["start_node_id"] == start and data["paths"]
    assert data["traversed_edges"] and all(e["kind"] == "calls" for e in data["traversed_edges"])
    assert all(e["source_file"] and e["resolution"] for e in data["traversed_edges"])

    failed = json.loads(bad.content[0].text)
    assert failed["success"] is False and "unknown edge kind" in failed["error"]
