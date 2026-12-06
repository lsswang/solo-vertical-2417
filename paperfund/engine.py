"""Penetration engine: settle every fund's value into named terminals / closed mass.

The settlement is exact (``Fraction``). For a received period batch the fund
holding graph is solved as an absorption system:

* funds that can reach a registered terminal (asset or explicit cash) form the
  open subsystem ``O``; ``(I - W_OO) X = D`` gives terminal fractions;
* funds from which no terminal is reachable belong to the closed region ``C``;
  pure internal SCCs with no terminal/outside exit are listed as closed groups
  and their mass is reported as unattributable quality, never assigned to an
  industry;
* the residual ``u_i = 1 - sum(terminal fractions)`` is solved directly and
  equals the fraction trapped in closed groups.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from .fracutil import F, fstr
from .graph import kosaraju_scc, solve_linear
from .model import (
    CLOSED_LOOP_UNATTRIBUTABLE,
    KIND_CASH,
    KIND_FUND,
    KIND_ASSET,
    TERMINAL_KINDS,
    ClosedGroupInfo,
    ClosedTrace,
    LookThroughResult,
    QuarterReport,
)

ENGINE_VERSION = "paperfund-lt/1.0"


class ReportShapeError(ValueError):
    """A received share table is not a valid settled share table."""


class NecessaryReportMissing(RuntimeError):
    """A fund needed (directly or recursively) has no received quarterly table."""

    def __init__(self, fund_id: str, missing_chain: list[str]):
        self.fund_id = fund_id
        self.missing_chain = missing_chain
        super().__init__(
            f"fund {fund_id!r} cannot be penetrated: missing received reports along "
            f"chain {missing_chain}"
        )


@dataclass
class _Edge:
    src: str
    dst: str
    weight: Fraction
    kind: str
    ref: str = ""


class LookThroughEngine:
    def __init__(
        self,
        reports: dict[str, QuarterReport],
        terminal_names: dict[str, str] | None = None,
    ):
        self.reports = reports
        self.terminal_names = dict(terminal_names or {})
        self.funds = sorted(reports)
        self.fund_adj: dict[str, list[str]] = {f: [] for f in self.funds}
        self.fund_edge_w: dict[tuple[str, str], Fraction] = {}
        self.terminal_direct: dict[str, dict[str, Fraction]] = {f: {} for f in self.funds}
        self.terminal_kinds: dict[str, str] = {}
        self.edges: list[_Edge] = []
        self._build()

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        for fid, rep in self.reports.items():
            total = rep.weight_sum()
            if not rep.rows:
                raise ReportShapeError(f"{rep.period}/{fid}: empty constituent table")
            if total != 1:
                raise ReportShapeError(
                    f"{rep.period}/{fid}: share weights sum to {fstr(total)} != 1 "
                    f"(table must be settled shares, non-negative and totalling 1)"
                )
            for row in rep.rows:
                w = F(row.weight)
                self.edges.append(_Edge(fid, row.target, w, row.kind, row.ref))
                if row.kind == KIND_FUND:
                    if row.target not in self.fund_adj:
                        self.fund_adj.setdefault(row.target, [])
                    if row.target not in self.fund_adj[fid]:
                        self.fund_adj[fid].append(row.target)
                    key = (fid, row.target)
                    self.fund_edge_w[key] = self.fund_edge_w.get(key, Fraction(0)) + w
                else:
                    self.terminal_kinds[row.target] = row.kind
                    d = self.terminal_direct[fid]
                    d[row.target] = d.get(row.target, Fraction(0)) + w
                    if row.target not in self.terminal_names:
                        self.terminal_names[row.target] = row.target

    # ------------------------------------------------------------- completeness
    def missing_targets(self) -> list[str]:
        """Fund ids referenced by rows but absent from the received batch."""
        out = set()
        for (src, dst) in self.fund_edge_w:
            if dst not in self.reports:
                out.add(dst)
        return sorted(out)

    def resolution_chain(self, fund_id: str) -> list[str]:
        """Return a readable chain ending at the first unreceived fund target."""
        if fund_id not in self.reports:
            return [fund_id]
        seen = {fund_id}
        stack: list[tuple[str, list[str]]] = [(fund_id, [fund_id])]
        while stack:
            u, chain = stack.pop()
            for v in self.fund_adj.get(u, []):
                nxt = chain + [v]
                if v not in self.reports:
                    return nxt
                if v not in seen:
                    seen.add(v)
                    stack.append((v, nxt))
        return []

    def ensure_resolvable(self, fund_id: str) -> None:
        if fund_id not in self.reports:
            raise NecessaryReportMissing(fund_id, [fund_id])
        chain = self.resolution_chain(fund_id)
        if chain:
            raise NecessaryReportMissing(fund_id, chain)

    # ------------------------------------------------------------------ graph
    def sccs(self) -> list[list[str]]:
        adj = {f: [v for v in self.fund_adj.get(f, []) if v in self.reports] for f in self.funds}
        return kosaraju_scc(self.funds, adj)

    def closed_groups(self) -> list[ClosedGroupInfo]:
        """Pure internal closed SCCs: no terminal/cash exit and no fund exit out."""
        raw: list[ClosedGroupInfo] = []
        for comp in self.sccs():
            members = set(comp)
            terminal_exit = False
            outside_fund_exit = False
            internal_edges: list[dict] = []
            for f in comp:
                for t, w in self.terminal_direct[f].items():
                    if w > 0:
                        terminal_exit = True
                for (src, dst), w in self.fund_edge_w.items():
                    if src != f or w <= 0:
                        continue
                    if dst in members:
                        internal_edges.append({"src": src, "dst": dst, "weight": fstr(w)})
                    else:
                        outside_fund_exit = True
            if not terminal_exit and not outside_fund_exit:
                internal_edges.sort(key=lambda e: (e["src"], e["dst"]))
                raw.append(
                    ClosedGroupInfo(
                        group_id="",  # assigned after stable ordering
                        member_funds=sorted(comp),
                        edges=internal_edges,
                    )
                )
        raw.sort(key=lambda g: g.member_funds[0])
        groups = [
            ClosedGroupInfo(
                group_id=f"CG{i:02d}",
                member_funds=g.member_funds,
                edges=g.edges,
                note=g.note,
            )
            for i, g in enumerate(raw, start=1)
        ]
        return groups

    def terminal_reachable_set(self) -> set[str]:
        """Funds from which at least one registered terminal is reachable."""
        can: dict[str, bool] = {f: bool(self.terminal_direct[f]) for f in self.funds}
        changed = True
        while changed:
            changed = False
            for f in self.funds:
                if can[f]:
                    continue
                for v in self.fund_adj.get(f, []):
                    if v in can and can[v]:
                        can[f] = True
                        changed = True
                        break
        return {f for f, ok in can.items() if ok}

    # ------------------------------------------------------------------ solve
    def _w_matrix(self, nodes: list[str]) -> list[list[Fraction]]:
        idx = {f: i for i, f in enumerate(nodes)}
        n = len(nodes)
        w = [[Fraction(0) for _ in range(n)] for _ in range(n)]
        for (src, dst), weight in self.fund_edge_w.items():
            if src in idx and dst in idx:
                w[idx[src]][idx[dst]] += weight
        return w

    def look_through(self, fund_id: str) -> LookThroughResult:
        self.ensure_resolvable(fund_id)
        groups = self.closed_groups()
        group_members = {m for g in groups for m in g.member_funds}

        open_funds = sorted(self.terminal_reachable_set())
        closed_funds = [f for f in self.funds if f not in set(open_funds)]
        oidx = {f: i for i, f in enumerate(open_funds)}
        n = len(open_funds)

        # Terminal absorption system over the open subsystem.
        terminals = sorted(self.terminal_kinds)
        w_oo = self._w_matrix(open_funds)
        identity = [
            [Fraction(1 if i == j else 0) for j in range(n)] for i in range(n)
        ]
        a_mat = [[identity[i][j] - w_oo[i][j] for j in range(n)] for i in range(n)]

        d_mat: list[list[Fraction]] = [
            [self.terminal_direct[f].get(t, Fraction(0)) for t in terminals]
            for f in open_funds
        ]
        x_mat = solve_linear(a_mat, d_mat) if n else []

        terminal_fractions: dict[str, Fraction] = {}
        if fund_id in oidx:
            i = oidx[fund_id]
            for j, t in enumerate(terminals):
                val = x_mat[i][j]
                if val != 0:
                    terminal_fractions[t] = val
        # Funds in the closed region have zero terminal attribution.

        # Total unattributable mass u = 1 - attributed, solved directly.
        c_vec = [
            sum(
                (w for (s, d), w in self.fund_edge_w.items() if s == f and d in set(closed_funds)),
                Fraction(0),
            )
            for f in open_funds
        ]
        u_vec = solve_linear(a_mat, [[c] for c in c_vec]) if n else []
        if fund_id in oidx:
            unattributable = u_vec[oidx[fund_id]][0]
        else:
            unattributable = Fraction(1)

        # Per-closed-group trap fractions for the requested fund.
        group_trap = self._group_trap_for(fund_id, groups, group_members)

        result = LookThroughResult(
            period=next(iter(self.reports.values())).period,
            fund_id=fund_id,
            terminal_fractions=terminal_fractions,
            terminal_kinds=dict(self.terminal_kinds),
            terminal_names=dict(self.terminal_names),
            unattributable=unattributable,
            closed_groups=groups,
            group_trap=group_trap,
            resolvable=True,
        )
        if not result.check_sums_to_one():
            raise RuntimeError(
                f"settlement identity failed for {fund_id}: "
                f"attributed={fstr(result.attributed_total())} u={fstr(unattributable)}"
            )
        return result

    def _group_trap_for(
        self,
        fund_id: str,
        groups: list[ClosedGroupInfo],
        group_members: set[str],
    ) -> dict[str, Fraction]:
        """Fraction of ``fund_id`` value permanently trapped in each group."""
        trap: dict[str, Fraction] = {}
        member_to_group = {m: g.group_id for g in groups for m in g.member_funds}
        if fund_id in member_to_group:
            for g in groups:
                trap[g.group_id] = Fraction(1) if fund_id in g.member_funds else Fraction(0)
            return trap

        # Variables are all funds that are not members of any detected group;
        # group members are fixed boundaries (q=1 for their own group, else 0).
        var_nodes = [f for f in self.funds if f not in group_members]
        vidx = {f: i for i, f in enumerate(var_nodes)}
        nv = len(var_nodes)
        w_vv = self._w_matrix(var_nodes)
        a_mat = [
            [Fraction(1 if i == j else 0) - w_vv[i][j] for j in range(nv)]
            for i in range(nv)
        ]
        for g in groups:
            rhs = [
                sum(
                    (w for (s, d), w in self.fund_edge_w.items() if s == f and d in set(g.member_funds)),
                    Fraction(0),
                )
                for f in var_nodes
            ]
            if nv:
                q_vec = solve_linear(a_mat, [[r] for r in rhs])
                trap[g.group_id] = q_vec[vidx[fund_id]][0] if fund_id in vidx else Fraction(0)
            else:
                trap[g.group_id] = Fraction(0)
        return trap

    def settle_all(self) -> dict[str, LookThroughResult]:
        """Batch settlement: every fund in the received batch, all portfolios."""
        return {fid: self.look_through(fid) for fid in self.funds}

    # ------------------------------------------------------------- trace
    def unknown_trace(
        self,
        account_id: str,
        fund_id: str,
        amount,
        result: LookThroughResult | None = None,
    ) -> ClosedTrace:
        """Trace unattributable mass from an account subscription into groups."""
        amount = F(amount)
        result = result or self.look_through(fund_id)
        group_traces: list[dict] = []

        groups_by_id = {g.group_id: g for g in result.closed_groups}
        member_union = {m for g in result.closed_groups for m in g.member_funds}
        var_nodes = [f for f in self.funds if f not in member_union]
        vidx = {f: i for i, f in enumerate(var_nodes)}
        nv = len(var_nodes)
        w_vv = self._w_matrix(var_nodes)
        a_mat = [
            [Fraction(1 if i == j else 0) - w_vv[i][j] for j in range(nv)]
            for i in range(nv)
        ]

        for gid, q in result.group_trap.items():
            if q <= 0:
                continue
            g = groups_by_id[gid]
            mass = amount * q
            entry_records: list[dict] = []
            # Each positive edge entering the group is a possible entry channel.
            entry_edges = [
                (s, d, w)
                for (s, d), w in self.fund_edge_w.items()
                if d in set(g.member_funds) and w > 0
            ]
            for p, gate, w in entry_edges:
                if p in g.member_funds:
                    continue  # internal circulation, not an entry from outside
                # Solve fraction of root fund value crossing THIS entry edge.
                if nv and p in vidx and fund_id in vidx:
                    b = [Fraction(0) for _ in range(nv)]
                    b[vidx[p]] = w
                    r = solve_linear(a_mat, [[x] for x in b])
                    root_frac = r[vidx[fund_id]][0]
                else:
                    root_frac = Fraction(0)
                if root_frac <= 0:
                    continue
                # Representative simple route from the subscribed fund to the
                # entry source, then across the entry edge into the group.
                route = self._representative_path(fund_id, p)
                if route[-1] != gate:
                    route = route + [gate]
                path_product = Fraction(1)
                for a, bnode in zip(route, route[1:]):
                    path_product *= self.fund_edge_w.get((a, bnode), Fraction(0))
                entry_records.append(
                    {
                        "src": p,
                        "dst": gate,
                        "weight": fstr(w),
                        "root_cross_fraction": fstr(root_frac),
                        "flow_amount": fstr(amount * root_frac),
                        "representative_path": route,
                        "path_product": fstr(path_product),
                    }
                )
            internal = [
                {
                    "src": e["src"],
                    "dst": e["dst"],
                    "weight": e["weight"],
                    "circulating_amount": fstr(mass * F(e["weight"])),
                    "note": "封闭组内永久循环，无终端出口",
                }
                for e in g.edges
            ]
            group_traces.append(
                {
                    "group": g.to_dict(),
                    "trapped_mass": fstr(mass),
                    "entry_channels": entry_records,
                    "internal_circulation": internal,
                }
            )

        return ClosedTrace(
            account_id=account_id,
            fund_id=fund_id,
            amount=amount,
            total_unknown=amount * result.unattributable,
            group_traces=group_traces,
        )

    def _representative_path(self, start: str, goal: str) -> list[str]:
        """Shortest hop path over positive fund edges (representative route)."""
        if start == goal:
            return [start]
        prev = {start: None}
        q = [start]
        while q:
            u = q.pop(0)
            for v in self.fund_adj.get(u, []):
                if self.fund_edge_w.get((u, v), Fraction(0)) <= 0:
                    continue
                if v not in prev:
                    prev[v] = u
                    if v == goal:
                        path = [v]
                        while prev[path[-1]] is not None:
                            path.append(prev[path[-1]])
                        return list(reversed(path))
                    q.append(v)
        return [start, goal]
