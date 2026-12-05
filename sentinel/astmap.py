"""AST call-graph builder and deterministic log-to-node fault mapper."""

import ast
from pathlib import Path
import re
from typing import Any

TRACEBACK_HEADER_RE = re.compile(r"Traceback \(most recent call last\):")
TRACEBACK_FRAME_RE = re.compile(
    r'File\s+"([^"]+)",\s+line\s+\d+,\s+in\s+([A-Za-z_][A-Za-z0-9_]*)'
)
NODE_MARKER_RE = re.compile(r"\bnode=([A-Za-z_][A-Za-z0-9_]*)")
_STDLIB_PATH_RE = re.compile(r"/lib/python\d+(?:\.\d+)?/")


def _call_name(expr: ast.AST) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _parse_file(
    py_file: Path,
    root: Path,
) -> tuple[list[dict[str, str]], list[tuple[str, str]], list[str]]:
    source = py_file.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_file))
    rel_path = py_file.relative_to(root).as_posix()
    functions: list[dict[str, str]] = []
    raw_calls: list[tuple[str, str]] = []
    entrypoints: list[str] = []

    def visit_fn(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        fn_name = fn_node.name
        doc = (ast.get_docstring(fn_node) or "").strip()
        functions.append(
            {
                "id": f"func:{fn_name}",
                "name": fn_name,
                "doc": doc,
                "kind": "function",
                "file": rel_path,
            }
        )
        if fn_node.decorator_list:
            entrypoints.append(fn_name)
        for child in ast.walk(fn_node):
            if isinstance(child, ast.Call):
                callee = _call_name(child.func)
                if callee and callee != fn_name:
                    raw_calls.append((fn_name, callee))
                for arg in child.args:
                    if isinstance(arg, ast.Name) and arg.id != fn_name:
                        raw_calls.append((fn_name, arg.id))
                for kw in child.keywords:
                    if isinstance(kw.value, ast.Name) and kw.value.id != fn_name:
                        raw_calls.append((fn_name, kw.value.id))

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            visit_fn(stmt)
        elif isinstance(stmt, ast.ClassDef):
            for item in stmt.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    visit_fn(item)

    return functions, raw_calls, entrypoints


def build(source_dir: str) -> dict[str, Any]:
    """Build an AST function and service dependency graph from `source_dir`."""
    nodes: list[dict[str, str]] = [
        {
            "id": "service:api",
            "name": "api",
            "doc": "FastAPI demo application service",
            "kind": "service",
        },
        {
            "id": "service:postgres",
            "name": "postgres",
            "doc": "PostgreSQL database service",
            "kind": "service",
        },
    ]
    edges: list[list[str]] = [["service:api", "service:postgres"]]
    seen_edges: set[tuple[str, str]] = {("service:api", "service:postgres")}

    def add_edge(src: str, dst: str) -> None:
        pair = (src, dst)
        if pair not in seen_edges:
            seen_edges.add(pair)
            edges.append([src, dst])

    root = Path(source_dir)
    if root.exists():
        all_funcs: dict[str, dict[str, str]] = {}
        all_calls: list[tuple[str, str]] = []
        entrypoints: list[str] = []

        for py_file in sorted(root.rglob("*.py")):
            funcs, calls, entries = _parse_file(py_file, root)
            for fn in funcs:
                if fn["name"] not in all_funcs:
                    all_funcs[fn["name"]] = fn
                    nodes.append(fn)
            all_calls.extend(calls)
            entrypoints.extend(entries)

        for ep in entrypoints:
            if ep in all_funcs:
                add_edge("service:api", all_funcs[ep]["id"])

        for caller, callee in all_calls:
            if caller in all_funcs and callee in all_funcs:
                add_edge(all_funcs[caller]["id"], all_funcs[callee]["id"])

    return {"nodes": nodes, "edges": edges, "source_dir": str(root)}


def _is_external_path(norm_path: str) -> bool:
    if not norm_path or norm_path.startswith("<"):
        return True
    parts = set(norm_path.split("/"))
    if "site-packages" in parts or "dist-packages" in parts:
        return True
    if _STDLIB_PATH_RE.search(norm_path):
        return True
    return False


def _frame_matches_node(
    frame_path: str, node: dict[str, Any], source_dir: str | None
) -> bool:
    norm = frame_path.replace("\\", "/")
    if _is_external_path(norm):
        return False
    rel_file = node.get("file")
    if not rel_file:
        return True
    rel_norm = str(rel_file).replace("\\", "/").lstrip("./")
    if norm.lstrip("./") == rel_norm or norm == f"/app/{rel_norm}":
        return True
    if source_dir:
        src_root = Path(source_dir)
        resolved = src_root.resolve().as_posix().rstrip("/")
        raw_src = src_root.as_posix().rstrip("/")
        if norm == f"{resolved}/{rel_norm}" or (raw_src and norm == f"{raw_src}/{rel_norm}"):
            return True
        if src_root.name and norm.endswith(f"/{src_root.name}/{rel_norm}"):
            return True
    return False


def locate_fault(graph: dict[str, Any], log_lines: list[str] | str) -> str:
    """Return the innermost api function node id from a traceback or `node=<fn>` marker."""
    if isinstance(log_lines, str):
        lines = log_lines.splitlines()
    else:
        lines = list(log_lines or [])

    func_nodes = {
        n["name"]: n
        for n in (graph.get("nodes") or [])
        if n.get("kind") == "function" and n.get("name") and n.get("id")
    }
    source_dir = graph.get("source_dir")

    last_match: str | None = None
    in_traceback = False
    tb_match: str | None = None

    for line in lines:
        if TRACEBACK_HEADER_RE.search(line):
            in_traceback = True
            tb_match = None
            last_match = None
            continue

        frame_m = TRACEBACK_FRAME_RE.search(line)
        if frame_m:
            if not in_traceback:
                in_traceback = True
                tb_match = None
                last_match = None
            frame_path = frame_m.group(1)
            fn_name = frame_m.group(2)
            node = func_nodes.get(fn_name)
            if node is not None and _frame_matches_node(frame_path, node, source_dir):
                tb_match = node["id"]
                last_match = tb_match
            continue

        if in_traceback and not line.startswith((" ", "\t")):
            in_traceback = False
            last_match = tb_match
            tb_match = None

        node_m = NODE_MARKER_RE.search(line)
        if node_m:
            fn_name = node_m.group(1)
            node = func_nodes.get(fn_name)
            if node is not None:
                last_match = node["id"]

    return last_match or "service:api"


def locate_faults(graph: dict[str, Any], log_lines: list[str] | str) -> list[str]:
    """Return every distinct api function node implicated by tracebacks or `node=` markers (multi-node failures)."""
    lines = log_lines.splitlines() if isinstance(log_lines, str) else list(log_lines or [])
    func_names = {
        n["name"] for n in (graph.get("nodes") or []) if n.get("kind") == "function" and n.get("name")
    }
    found: dict[str, None] = {}
    block: list[str] = []
    for line in lines + [""]:
        starts_tb = bool(TRACEBACK_HEADER_RE.search(line)) or (not block and bool(TRACEBACK_FRAME_RE.search(line)))
        in_tb = bool(block) and (line.startswith((" ", "\t")) or bool(TRACEBACK_FRAME_RE.search(line)))
        if block and not in_tb:
            node_id = locate_fault(graph, block + [line])  # innermost frame of this traceback
            if node_id != "service:api":
                found[node_id] = None
            block = []
        if starts_tb or in_tb:
            block.append(line)
        m = NODE_MARKER_RE.search(line)
        if m and m.group(1) in func_names:
            node_id = locate_fault(graph, [line])
            if node_id != "service:api":
                found[node_id] = None
    return list(found) or ["service:api"]
