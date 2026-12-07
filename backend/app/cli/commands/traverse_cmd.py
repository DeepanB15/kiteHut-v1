"""`kitehut traverse` command.

Runs a bounded, deterministic graph traversal on the CodeGraph engine.

Exit codes: 0 success · 1 failure (graph build or traversal error) · 2 usage error
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import click

from app.cli.ui import (
    print_bullet,
    print_error,
    print_header,
    print_info,
)
from app.code_graph import CodeGraph, CodeGraphBuilder, EdgeKind
from app.code_graph.traversal import traverse, TraversalResult

EXIT_OK = 0
EXIT_TRAVERSAL_ERROR = 1


def _clamp(value: Optional[int], default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value if value is not None else default)))
    except (TypeError, ValueError):
        return default


def _parse_kinds(kinds: Optional[str]) -> Optional[set]:
    """Parse a comma-separated ``--kinds`` value into a set of ``EdgeKind``.

    An unknown kind is a usage error (exit code 2 via ``click.BadParameter``)
    rather than a traceback.
    """
    if not kinds:
        return None

    parsed: set = set()
    for raw in kinds.split(","):
        name = raw.strip()
        if not name:
            continue
        try:
            parsed.add(EdgeKind(name))
        except ValueError:
            allowed = ", ".join(kind.value for kind in EdgeKind)
            raise click.BadParameter(
                f"unknown edge kind '{name}' (choose from: {allowed})",
                param_hint="--kinds",
            )
    return parsed or None


def _parse_exclusions(exclusions: Optional[str]) -> Optional[set]:
    if not exclusions:
        return None
    parsed = {part.strip() for part in exclusions.split(",") if part.strip()}
    return parsed or None


def _known_node_ids(graph: CodeGraph) -> set:
    """All node IDs the traversal engine considers valid."""
    ids = {file.id for file in graph.files}
    ids.update(symbol.id for symbol in graph.symbols)
    if graph.repository:
        ids.add(graph.repository.repository_id)
        if graph.repository.id:
            ids.add(graph.repository.id)
    return {node_id for node_id in ids if node_id}


def _find_start_node(graph: CodeGraph) -> Optional[str]:
    """Heuristically find a start node ID if none provided.

    Prefers the repository node, then the first file, then the first symbol.
    """
    if graph.repository and graph.repository.id:
        return graph.repository.id

    if graph.files:
        return graph.files[0].id

    if graph.symbols:
        return graph.symbols[0].id

    return None


def _edge_record(traversed_edge: Any) -> Dict[str, Any]:
    """Deterministic JSON record for one traversed edge.

    Mirrors the ``kitehut_traverse`` MCP payload so both surfaces describe an
    edge with the same fields and provenance.
    """
    edge = traversed_edge.edge
    return {
        "edge_id": edge.id,
        "kind": edge.kind.value,
        "provenance_kind": edge.provenance_kind.value,
        "resolution": edge.resolution.value,
        "discovery_method": edge.discovery_method.value,
        "source_id": edge.source_id,
        "target_id": edge.target_id,
        "source_file": edge.source_file,
        "start_line": edge.start_line,
        "end_line": edge.end_line,
        "start_column": edge.start_column,
        "end_column": edge.end_column,
        "depth": traversed_edge.depth,
    }


def _result_payload(
    traversal_result: TraversalResult, *, direction: str, depth: int
) -> Dict[str, Any]:
    """JSON-serialisable view of a ``TraversalResult`` (sorted keys on output)."""
    payload: Dict[str, Any] = {
        "start_node_id": traversal_result.start_node_id,
        "direction": direction,
        "depth": depth,
        "traversal_depth": traversal_result.traversal_depth,
        "visited_nodes": list(traversal_result.visited_nodes),
        "traversed_edges": [
            _edge_record(te) for te in traversal_result.traversed_edges
        ],
        "unresolved_edges": [
            _edge_record(te) for te in traversal_result.unresolved_edges
        ],
        "ambiguous_edges": [
            _edge_record(te) for te in traversal_result.ambiguous_edges
        ],
        "truncated": traversal_result.truncated,
        "metadata": dict(traversal_result.metadata or {}),
    }
    if traversal_result.paths is not None:
        payload["paths"] = [list(path) for path in traversal_result.paths]
    return payload


def _print_human(
    traversal_result: TraversalResult,
    *,
    direction: str,
    depth: int,
    max_results: int,
) -> None:
    """Print the traversal result as human-readable text."""
    print_header(f"Traversal: {traversal_result.start_node_id}")
    print_bullet(f"Direction: {direction}")
    print_bullet(f"Depth: {depth if depth >= 0 else 'unlimited'}")
    print_bullet(f"Visited nodes: {len(traversal_result.visited_nodes)}")
    print_bullet(f"Traversed edges: {len(traversal_result.traversed_edges)}")
    print_bullet(f"Unresolved edges: {len(traversal_result.unresolved_edges)}")
    print_bullet(f"Ambiguous edges: {len(traversal_result.ambiguous_edges)}")
    print_bullet(f"Truncated: {traversal_result.truncated}")

    if traversal_result.paths:
        print_bullet(f"Paths recorded: {len(traversal_result.paths)}")

    if traversal_result.truncated:
        print_info(f"Traversal was truncated at max_results={max_results}.")
    else:
        print_info("Traversal completed without truncation.")

    kind_counts: Dict[str, int] = {}
    for collection in (
        traversal_result.traversed_edges,
        traversal_result.unresolved_edges,
        traversal_result.ambiguous_edges,
    ):
        for traversed_edge in collection:
            kind = traversed_edge.edge.kind.value
            kind_counts[kind] = kind_counts.get(kind, 0) + 1

    if kind_counts:
        print_info("Edge kind distribution:")
        for kind, count in sorted(kind_counts.items()):
            print_bullet(f"  {kind}: {count}")


def _traverse_command(
    repository_path: str,
    start_node: Optional[str],
    direction: str,
    depth: int,
    kinds: Optional[str],
    exclusions: Optional[str],
    max_results: int,
    include_paths: bool,
    include_unresolved: bool,
    as_json: bool = False,
) -> None:
    """Execute the traversal and print the result."""
    root = Path(repository_path).resolve()

    kinds_set = _parse_kinds(kinds)
    exclusions_set = _parse_exclusions(exclusions)

    try:
        builder = CodeGraphBuilder(str(root))
        build_result = builder.build()
        graph = build_result.graph
    except Exception as exc:
        print_error(f"Failed to build code graph: {exc}")
        sys.exit(EXIT_TRAVERSAL_ERROR)

    if graph is None:
        print_error("Failed to build code graph; no graph available for traversal.")
        sys.exit(EXIT_TRAVERSAL_ERROR)

    known_ids = _known_node_ids(graph)
    start_id = start_node or _find_start_node(graph)

    if start_id is None:
        print_error(
            "Could not determine a start node. Pass a start_node argument "
            "(a repository, file or symbol ID)."
        )
        sys.exit(EXIT_TRAVERSAL_ERROR)

    if start_id not in known_ids:
        print_error(
            f"Unknown start node '{start_id}'. Use `kitehut graph` or "
            f"`kitehut search` to find a file or symbol ID."
        )
        sys.exit(EXIT_TRAVERSAL_ERROR)

    try:
        traversal_result = traverse(
            graph,
            start_id,
            direction=direction,
            depth=depth,
            kinds=kinds_set,
            exclusions=exclusions_set,
            max_results=max_results,
            include_paths=include_paths,
            include_unresolved=include_unresolved,
        )
    except ValueError as exc:
        print_error(f"Traversal error: {exc}")
        sys.exit(EXIT_TRAVERSAL_ERROR)

    if as_json:
        # stdout carries JSON only; diagnostics go to stderr.
        payload = _result_payload(traversal_result, direction=direction, depth=depth)
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
        sys.exit(EXIT_OK)

    _print_human(
        traversal_result,
        direction=direction,
        depth=depth,
        max_results=max_results,
    )
    sys.exit(EXIT_OK)


@click.command(
    name="traverse",
    help="Run a bounded graph traversal on the code graph.",
    epilog=(
        "Exit codes: 0 success; 1 graph build or traversal failure; "
        "2 usage error."
    ),
)
@click.argument(
    "path",
    default=".",
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
)
@click.argument("start_node", default=None, required=False, type=str)
@click.option(
    "--direction",
    "direction",
    type=click.Choice(["out", "in", "both"]),
    default="out",
    show_default=True,
    help="Traversal direction: outgoing, incoming, or both.",
)
@click.option(
    "--depth",
    "depth",
    type=click.IntRange(min=-1),
    default=-1,
    show_default=True,
    help=(
        "Maximum traversal depth. -1 means unlimited (max_results still "
        "applies). 0 returns only the start node."
    ),
)
@click.option(
    "--kinds",
    "kinds",
    type=str,
    default=None,
    help=(
        "Comma-separated list of edge kinds to follow (e.g. imports,calls). "
        "Default: all kinds."
    ),
)
@click.option(
    "--exclusions",
    "exclusions",
    type=str,
    default=None,
    help="Comma-separated list of node IDs to exclude from traversal.",
)
@click.option(
    "--max-results",
    "max_results",
    type=click.IntRange(min=1),
    default=1000,
    show_default=True,
    help=(
        "Hard bound on total edges returned. When hit, result carries "
        "truncated=true."
    ),
)
@click.option(
    "--include-paths/--no-include-paths",
    "include_paths",
    default=False,
    show_default=True,
    help="Record complete paths from start node to each visited node.",
)
@click.option(
    "--include-unresolved/--no-include-unresolved",
    "include_unresolved",
    default=False,
    show_default=True,
    help=(
        "Accepted for compatibility; currently has no filtering effect. "
        "Eligible unresolved and ambiguous edges encountered during traversal "
        "are returned in their respective result sets, subject to traversal "
        "filters, depth, exclusions, and result limits."
    ),
)
@click.option(
    "--json/--no-json",
    "as_json",
    default=False,
    show_default=True,
    help="Output result as deterministic JSON (sorted keys, no timestamps).",
)
def traverse_command(
    path: str,
    start_node: Optional[str],
    direction: str,
    depth: int,
    kinds: Optional[str],
    exclusions: Optional[str],
    max_results: int,
    include_paths: bool,
    include_unresolved: bool,
    as_json: bool,
) -> None:
    """Run a bounded graph traversal on the code graph."""
    _traverse_command(
        repository_path=path,
        start_node=start_node,
        direction=direction,
        depth=depth,
        kinds=kinds,
        exclusions=exclusions,
        max_results=max_results,
        include_paths=include_paths,
        include_unresolved=include_unresolved,
        as_json=as_json,
    )


if __name__ == "__main__":  # pragma: no cover - manual invocation
    traverse_command()  # type: ignore[undefined]
