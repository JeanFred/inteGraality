"""Shared AST extraction of SPARQL queries from test files."""

import ast
import os

TESTS_DIR = os.path.dirname(__file__)

# Modules whose queries can run against live endpoints (used by functional tests).
FUNCTIONAL_MODULES = [
    "test_property_statistics.py",
    "test_column.py",
]

# Wider set for snapshotting: includes test_grouping.py whose queries use
# placeholder selectors (e.g. `?entity Q1 .`) that are not valid WDQS SPARQL,
# but are still generated queries worth tracking.
SNAPSHOT_MODULES = [
    *FUNCTIONAL_MODULES,
    "test_grouping.py",
]


def extract_queries_from_file(filepath):
    """Parse a test file's AST and yield (class_name, method, query) tuples."""
    with open(filepath) as f:
        tree = ast.parse(f.read())

    def _from_func(func_node, class_name=None):
        for child in ast.walk(func_node):
            if not isinstance(child, ast.Assign):
                continue
            for target in child.targets:
                if not isinstance(target, ast.Name):
                    continue
                if target.id not in ("query", "expected"):
                    continue
                value = child.value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    text = value.value.strip()
                    if text.upper().startswith("SELECT"):
                        yield (class_name or "", func_node.name, text)

    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.ClassDef):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield from _from_func(child, class_name=node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _from_func(node)


def collect_queries(modules):
    """Collect unique SPARQL queries as (class_name, method, test_id, query) tuples."""
    queries, seen = [], set()
    for module in modules:
        stem = os.path.basename(module).removesuffix(".py")
        filepath = os.path.join(TESTS_DIR, module)
        for class_name, method, query in extract_queries_from_file(filepath):
            if query not in seen:
                seen.add(query)
                test_id = (
                    f"{stem}/{class_name}/{method}"
                    if class_name
                    else f"{stem}/{method}"
                )
                queries.append((class_name, method, test_id, query))
    return queries
