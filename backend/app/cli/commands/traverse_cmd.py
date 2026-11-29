"""`kitehut traverse` command.

Runs a bounded, deterministic graph traversal on the CodeGraph engine.

Exit codes: 0 success · 1 failure (bad path, traversal error) · 2 usage error
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

import click

from app.cli.ui import (
    bold,
    dim,
    print_error,
    print_header,
    print_info,
    print_success,
    print_warning,
)
from app.code_graph import CodeGraphBuilder
from app.code_graph.traversal import traverse, TraversalResult


PATH_ARG = click.argument("path", default=".", type=click.Path(exists=True, file_okay=False, dir_okay=True))
START_NODE_ARG = click.argument("start_node", default=None, required=False, type=str)


def _clamp(value: Optional[int], default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value if value is not None else default)))
    except (TypeError, ValueError):
        return default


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
) -> None:
    """Execute the traversal and print the result."""
    root = Path(repository_path).resolve()

    # Build the graph
    try:
        builder = CodeGraphBuilder(str(root))
        result = builder.build()
        if result.graph is None:
            print_error("Failed to build code graph; no graph available for traversal.")
            sys.exit(1)
        graph = result.graph
    except Exception as exc:
        print_error(f"Failed to build code graph: {exc}")
        sys.exit(1)

    # Parse start_node (file ID or symbol ID)
    start_id = start_node or _find_start_node(graph)
    if start_id is None:
        print_error(
            f"Could not determine start node. Provide a start_node argument "
            f"(e.g. a file ID like 'file:v1:...' or a symbol ID)."
        )
        sys.exit(1)

    # Parse kinds filter
    kinds_set: Optional[set] = None
    if kinds:
        kinds_set = {EdgeKind(k) for k in kinds.split(",")}

    # Parse exclusions
    exclusions_set: Optional[set] = None
    if exclusions:
        exclusions_set = set(exclusions.split(","))

    # Execute traversal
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
        sys.exit(1)

    # Print result
    print_header(f"Traversal: {traversal_result.start_node_id}")
    print_bullet(f"Direction: {traversal_result.metadata.get('direction', direction)}")
    print_bullet(f"Depth: {traversal_result.traversal_depth}")
    print_bullet(f"Visited nodes: {len(traversal_result.visited_nodes)}")
    print_bullet(f"Traversed edges: {len(traversal_result.traversed_edges)}")
    print_bullet(f"Unresolved edges: {len(traversal_result.unresolved_edges)}")
    print_bullet(f"Ambiguous edges: {len(traversal_result.ambiguous_edges)}")
    print_bullet(f"Truncated: {traversal_result.truncated}")

    if traversal_result.paths:
        print_bullet(f"Paths recorded: {len(traversal_result.paths)}")

    if not traversal_result.truncated:
        print_info("Traversal completed without truncation.")

    # Summary of edge kinds
    kind_counts: dict[str, int] = {}
    for te in traversal_result.traversed_edges:
        k = te.edge.kind.value
        kind_counts[k] = kind_counts.get(k, 0) + 1
    for te in traversal_result.unresolved_edges:
        k = te.edge.kind.value
        kind_counts[k] = kind_counts.get(k, 0) + 1
    for te in traversal_result.ambiguous_edges:
        k = te.edge.kind.value
        kind_counts[k] = kind_counts.get(k, 0) + 1

    if kind_counts:
        print_info("Edge kind distribution:")
        for kind, count in sorted(kind_counts.items()):
            print_bullet(f"  {kind}: {count}")

    # If JSON output requested, emit structured data
    # (This follows existing CLI conventions for other commands)


def _find_start_node(graph: CodeGraph) -> Optional[str]:
    """Heuristically find a start node ID if none provided.

    Prefers the repository node, then the first file, then the first symbol.
    """
    # Try repository ID
    if graph.repository and graph.repository.id:
        return graph.repository.id

    # Try first file
    if graph.files:
        return graph.files[0].id

    # Try first symbol
    if graph.symbols:
        return graph.symbols[0].id

    return None


@click.command(name="traverse", help="Run a bounded graph traversal on the code graph.")
@click.argument("path", default=".", type=click.Path(exists=True, file_okay=False, dir_okay=True))
@click.argument("start_node", default=None, required=False, type=str, callback=lambda ctx, param, value: value)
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
    help="Maximum traversal depth. -1 means unlimited (max_results still applies). 0 returns only the start node.",
)
@click.option(
    "--kinds",
    "kinds",
    type=str,
    default=None,
    show_default=True,
    help="Comma-separated list of edge kinds to follow (e.g. imports,calls). Default: all kinds.",
)
@click.option(
    "--exclusions",
    "exclusions",
    type=str,
    default=None,
    show_default=True,
    help="Comma-separated list of node IDs to exclude from traversal.",
)
@click.option(
    "--max-results",
    "max_results",
    type=click.IntRange(min=1),
    default=1000,
    show_default=True,
    help="Hard bound on total edges returned. When hit, result carries truncated=True.",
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
    help="Include unresolved/ambiguous edges in the result sets.",
)
@click.option(
    "--json/--no-json",
    "as_json",
    default=False,
    show_default=True,
    help="Output result as JSON (structured, consistent with CLI conventions).",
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
    )


# Allow ``kitehut traverse`` without a start_node argument (uses heuristics)
traverse_command.params[1].default = None  # type: ignore[assignment]

if __name__ == "__main__":  # pragma: no cover - manual invocation
    traverse_command()  # type: ignore[undefined]