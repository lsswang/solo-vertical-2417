"""Graph analysis and exact rational linear solving for fund cross-holdings."""
from __future__ import annotations

from fractions import Fraction
from typing import Iterable, Sequence

from .fracutil import F


def kosaraju_scc(nodes: Sequence[str], adj: dict[str, list[str]]) -> list[list[str]]:
    """Return strongly connected components of a directed graph (Kosaraju)."""
    visited: set[str] = set()
    order: list[str] = []

    def dfs1(u: str) -> None:
        stack = [(u, 0)]
        while stack:
            node, idx = stack[-1]
            if idx == 0 and node not in visited:
                visited.add(node)
            if idx < len(adj.get(node, [])):
                v = adj[node][idx]
                stack[-1] = (node, idx + 1)
                if v not in visited:
                    stack.append((v, 0))
            else:
                order.append(node)
                stack.pop()

    for n in nodes:
        if n not in visited:
            dfs1(n)

    radj: dict[str, list[str]] = {n: [] for n in nodes}
    for u in nodes:
        for v in adj.get(u, []):
            if v in radj:
                radj[v].append(u)

    comp_of: dict[str, int] = {}
    comps: list[list[str]] = []
    for start in reversed(order):
        if start in comp_of:
            continue
        cid = len(comps)
        comp: list[str] = []
        stack = [start]
        comp_of[start] = cid
        while stack:
            u = stack.pop()
            comp.append(u)
            for v in radj.get(u, []):
                if v not in comp_of:
                    comp_of[v] = cid
                    stack.append(v)
        comps.append(comp)
    return comps


def solve_linear(a: list[list[Fraction]], b: list[list[Fraction]]) -> list[list[Fraction]]:
    """Solve ``A X = B`` over :class:`Fraction` via Gauss-Jordan elimination.

    ``A`` is n×n, ``B`` is n×k; returns X as n×k. Raises :class:`ZeroDivisionError`
    (wrapped as ``SingularSystem``) if A is singular.
    """
    n = len(a)
    if n == 0:
        return []
    k = len(b[0]) if b and b[0] else 0
    m = [row[:] + [b[i][j] for j in range(k)] for i, row in enumerate(a)]

    for col in range(n):
        pivot = next((r for r in range(col, n) if m[r][col] != 0), None)
        if pivot is None:
            raise SingularSystem(f"singular matrix at column {col}")
        if pivot != col:
            m[col], m[pivot] = m[pivot], m[col]
        pv = m[col][col]
        m[col] = [x / pv for x in m[col]]
        for r in range(n):
            if r != col and m[r][col] != 0:
                factor = m[r][col]
                m[r] = [m[r][c] - factor * m[col][c] for c in range(n + k)]
    return [[m[i][n + j] for j in range(k)] for i in range(n)]


class SingularSystem(RuntimeError):
    pass


def reachable(start: str, adj: dict[str, list[str]], *, positive_edges: dict[tuple[str, str], Fraction] | None = None) -> set[str]:
    """BFS reachability. If ``positive_edges`` given, only edges with weight>0 count."""
    seen = {start}
    stack = [start]
    while stack:
        u = stack.pop()
        for v in adj.get(u, []):
            if positive_edges is not None and positive_edges.get((u, v), F(0)) <= 0:
                continue
            if v not in seen:
                seen.add(v)
                stack.append(v)
    return seen


def path_exists(start: str, goal_predicate, adj: dict[str, list[str]]) -> bool:
    seen = {start}
    stack = [start]
    while stack:
        u = stack.pop()
        if goal_predicate(u):
            return True
        for v in adj.get(u, []):
            if v not in seen:
                seen.add(v)
                stack.append(v)
    return False
