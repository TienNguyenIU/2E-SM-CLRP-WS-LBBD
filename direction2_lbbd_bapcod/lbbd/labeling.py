from __future__ import annotations

import bisect
from dataclasses import dataclass
from math import floor, isfinite
import time

from .routes import make_e2_route

NG_SIZE_LARGE = 8
LARGE_CUSTOMERS = 20
MAX_DSSR_ITERATIONS = 25
_NG_CACHE: dict = {}


@dataclass
class LabelingResult:
    status: str                 # 'OK' or 'UNSUPPORTED'
    reason: str = ''
    routes: tuple = ()          # (route, reduced_cost) sorted by rc, verified
    min_rc: float | None = None
    labels: int = 0
    seconds: float = 0.
    pruned: int = 0             # labels discarded by completion bounds
    dssr_iterations: int = 0
    node_labels: tuple | None = None   # surviving labels per customer (arc elimination)


class _Label:
    __slots__ = ('node', 'cost', 'load', 'mask', 'par', 'prev', 'alive', 'vis')

    def __init__(self, node, cost, load, mask, par, prev, vis=0):
        self.node = node; self.cost = cost; self.load = load
        self.mask = mask; self.par = par; self.prev = prev; self.alive = True
        self.vis = vis


def _depot_route_rows(branch, dp):
    banned = any(d == dp for d, _ in branch.banned_routes)
    return banned


class _Graph:
    pass


def _build_graph(I, t, s, dp, duals, branch, cuts, *, phase, heuristic=False):
    if not heuristic:
        if _depot_route_rows(branch, dp):
            return LabelingResult('UNSUPPORTED', 'BANNED_ROUTE_ROWS_AT_DEPOT')
        if any(key[0] == dp and abs(pi) > 0.0 for key, pi in duals.get('forced', {}).items()):
            return LabelingResult('UNSUPPORTED', 'FORCED_ROUTE_DUAL_AT_DEPOT')
    g = _Graph()
    g.dp = dp
    g.cost_on = cost_on = phase != 'phase1'
    wc, we, a2, b2, Q = I.w_c, I.w_e, I.a2, I.b2, I.q2
    g.Q = Q
    if cost_on and (we * b2 < 0 or not isfinite(we * b2)):
        return LabelingResult('UNSUPPORTED', 'NEGATIVE_LOAD_COEFFICIENT')
    forbidden_cust = {a for kind, d, a, b, side in branch.features
                      if kind == 'assign' and d == dp and side == 0}
    forbidden_arc = {(a, b) for kind, d, a, b, side in branch.features
                     if kind == 'arc' and d == dp and side == 0}
    forbidden_arc |= branch.eliminated_for(dp)   # reduced-cost fixing
    g.forbidden_arc = forbidden_arc
    g.cust = cust = [j for j in I.customers
                     if j not in forbidden_cust and I.demand[t, s, j] <= Q + 1e-8]
    g.idx = idx = {j: k for k, j in enumerate(cust)}
    g.dem = dem = [float(I.demand[t, s, j]) for j in cust]
    load_dual = float(duals['balance'][dp]) - float(duals['dp_cap'][dp])
    g.node_cost = node_cost = [-float(duals['cover'][j]) + load_dual * dem[k]
                               for k, j in enumerate(cust)]
    arc_extra = {}
    for (kind, d, a, b, side), pi in duals.get('branch', []):
        if d != dp or side != 1 or pi == 0.0:
            continue
        if kind == 'assign':
            if a in idx:
                node_cost[idx[a]] -= float(pi)
        elif kind == 'arc':
            arc_extra[a, b] = arc_extra.get((a, b), 0.0) - float(pi)
        else:
            return LabelingResult('UNSUPPORTED', 'UNKNOWN_BRANCH_FEATURE')
    r1_cuts = []
    for cut in cuts:
        table = duals['rcc'] if cut.kind == 'RCC' else duals['rank1']
        sigma = float(table[cut.token()])
        if sigma == 0.0:
            continue
        if cut.kind == 'RCC':
            S = set(cut.subset)
            for b in S:
                if b not in idx:
                    continue
                for a in [dp] + cust:
                    if a != b and a not in S:
                        arc_extra[a, b] = arc_extra.get((a, b), 0.0) - sigma
        elif cut.kind == 'R1':
            r1_cuts.append((frozenset(cut.subset), sigma))
        else:
            return LabelingResult('UNSUPPORTED', 'UNKNOWN_CUT')
    if len(r1_cuts) > 60:
        return LabelingResult('UNSUPPORTED', 'TOO_MANY_RANK1_DUALS')
    g.r1_cuts = r1_cuts
    r1_member = [0] * len(cust)
    for c, (S, _) in enumerate(r1_cuts):
        for j in S:
            if j in idx:
                r1_member[idx[j]] |= 1 << c
    g.r1_member = r1_member
    g.r1_pay = [-sig for _, sig in r1_cuts]          # added when parity 1 -> 0
    g.neg_bits = sum(1 << c for c, (_, sig) in enumerate(r1_cuts) if sig < 0)
    g.pos_bits = sum(1 << c for c, (_, sig) in enumerate(r1_cuts) if sig > 0)
    g.r1_abs = [abs(sig) for _, sig in r1_cuts]
    money = I.money2[t]
    g.arc_base = arc_base = {}
    g.arc_slope = arc_slope = {}
    nodes_all = [dp] + cust
    for a in nodes_all:
        for b in nodes_all:
            if a == b or (a == dp and b == dp):
                continue
            base = arc_extra.get((a, b), 0.0)
            slope = 0.0
            if cost_on:
                dist = I.distance(a, b)
                base += wc * money[a, b] + we * dist * a2
                slope = we * dist * b2
            arc_base[a, b] = base
            arc_slope[a, b] = slope
    const = (-float(duals['e2_count'][dp]) - float(duals.get('gamma_e2', 0.))
             - float(duals.get('e2_veh', {}).get(dp, 0.)))
    if cost_on:
        const += wc * I.f2(t)
    g.const = const
    return g


def completion_table(g):
    import numpy as np
    n = len(g.cust)
    if n == 0:
        return None
    dem = g.dem
    if all(abs(d * 10 - round(d * 10)) < 1e-7 for d in dem) and abs(g.Q * 10 - round(g.Q * 10)) < 1e-7:
        delta = 0.1
    elif all(abs(d - round(d)) < 1e-7 for d in dem) and abs(g.Q - round(g.Q)) < 1e-7:
        delta = 1.0
    else:
        delta = g.Q / 1000.
    def units(x):
        r = round(x / delta)
        return int(r) if abs(x / delta - r) < 1e-6 else int(floor(x / delta))
    du = np.array([units(d) for d in dem], dtype=np.int64)
    if du.min() < 1:
        return None
    K = units(g.Q)
    inf = float('inf')
    cust = g.cust; dp = g.dp; fa = g.forbidden_arc
    base = np.full((n, n), inf); slope = np.zeros((n, n))
    for u, a in enumerate(cust):
        for k, b in enumerate(cust):
            if u != k and (a, b) not in fa:
                base[u, k] = g.arc_base[a, b]; slope[u, k] = g.arc_slope[a, b]
    dbase = np.array([g.arc_base[dp, b] if (dp, b) not in fa else inf for b in cust])
    dslope = np.array([g.arc_slope[dp, b] for b in cust])
    node = np.array(g.node_cost)
    H = np.full((K + 1, n), inf)
    cols = np.arange(n)
    for L in range(K, -1, -1):
        load = L * delta
        best = dbase + dslope * load
        Lu = L + du
        ok = Lu <= K
        if ok.any():
            prev = np.where(ok, node + H[np.minimum(Lu, K), cols], inf)
            cand = (base + slope * load + prev[:, None]).min(axis=0)
            best = np.minimum(best, cand)
        H[L] = best
    return H, delta


def _label_units(load, delta):
    return max(0, int(floor(load / delta - 1e-7)))


def _run(I, t, s, g, branch, cuts, duals, *, phase, tol, max_routes, max_labels, time_limit,
         heuristic, arc_k, ng=None, table=None, accept=None, dominance=True,
         enumerate_routes=False, max_enum=None, keep_labels=False, started=None):
    started = time.perf_counter() if started is None else started
    cust = g.cust; dem = g.dem; node_cost = g.node_cost
    arc_base = g.arc_base; arc_slope = g.arc_slope
    forbidden_arc = g.forbidden_arc; dp = g.dp; Q = g.Q
    r1_member = g.r1_member; r1_pay = g.r1_pay; r1_abs = g.r1_abs
    neg_bits = g.neg_bits; pos_bits = g.pos_bits
    const = g.const

    def r1_margin(par1, par2):
        bad = (par1 & ~par2 & neg_bits) | (~par1 & par2 & pos_bits)
        m = 0.0
        while bad:
            low = bad & -bad
            m += r1_abs[low.bit_length() - 1]
            bad ^= low
        return m

    def visit(par, k):
        mem = r1_member[k]
        if not mem:
            return par, 0.0
        pay = 0.0
        hit = par & mem
        while hit:
            low = hit & -hit
            pay += r1_pay[low.bit_length() - 1]
            hit ^= low
        return par ^ mem, pay

    def arc_cost(a, b, load):
        return arc_base[a, b] + arc_slope[a, b] * load

    order = sorted(range(len(cust)), key=lambda k: dem[k])
    sorted_dem = [dem[k] for k in order]
    suffix = [0] * (len(order) + 1)
    for pos in range(len(order) - 1, -1, -1):
        suffix[pos] = suffix[pos + 1] | (1 << order[pos])

    def closed_mask(mask, load):
        room = Q - load + 1e-8
        return mask | suffix[bisect.bisect_right(sorted_dem, room)]

    H = delta = None
    if table is not None:
        H, delta = table
    limit = None if accept is None else float(accept) + 1e-6 * max(1., abs(float(accept)))
    pruned = 0

    def bound_ok(k, cost, load):
        nonlocal pruned
        if H is None or limit is None:
            return True
        if cost + float(H[_label_units(load, delta), k]) + const > limit:
            pruned += 1
            return False
        return True

    buckets = [[] for _ in cust]
    alive_count = [0] * len(cust)
    labels_made = 0
    has_r1 = bool(g.r1_cuts)
    EPS = 1e-12
    relaxed = bool(heuristic)          # heuristic: dominance ignores visited sets
    allowed_pred = None
    if heuristic:
        allowed_pred = []
        for jj, j in enumerate(cust):
            ranked = sorted((arc_base[cust[k], j] + node_cost[k], k)
                            for k in range(len(cust)) if k != jj)
            allowed_pred.append({k for _, k in ranked[:max(1, int(arc_k))]})

    def dominated_insert(lab):
        nonlocal labels_made
        node = lab.node
        bucket = buckets[node]
        if not dominance:
            bucket.append(lab); alive_count[node] += 1; labels_made += 1
            return True
        lc, ll, lm, lp = lab.cost, lab.load, lab.mask, lab.par
        killed = 0
        if has_r1:
            for o in bucket:
                if not o.alive:
                    continue
                if o.load <= ll + EPS and (relaxed or not (o.mask & ~lm)) \
                        and o.cost + r1_margin(o.par, lp) <= lc + EPS:
                    alive_count[node] -= killed
                    return False
                if ll <= o.load + EPS and (relaxed or not (lm & ~o.mask)) \
                        and lc + r1_margin(lp, o.par) <= o.cost + EPS:
                    o.alive = False; killed += 1
        else:
            for o in bucket:
                if not o.alive:
                    continue
                oc = o.cost; ol = o.load
                if oc <= lc + EPS and ol <= ll + EPS and (relaxed or not (o.mask & ~lm)):
                    alive_count[node] -= killed
                    return False
                if lc <= oc + EPS and ll <= ol + EPS and (relaxed or not (lm & ~o.mask)):
                    o.alive = False; killed += 1
        alive_count[node] += 1 - killed
        bucket.append(lab)
        if len(bucket) > 32 and len(bucket) > 2 * alive_count[node]:
            bucket[:] = [o for o in bucket if o.alive]
        labels_made += 1
        return True

    def result(status, reason):
        return LabelingResult(status, reason, labels=labels_made, pruned=pruned,
                              seconds=time.perf_counter() - started)

    queue = []
    for k, j in enumerate(cust):
        if (j, dp) in forbidden_arc:
            continue
        par, pay = visit(0, k)
        cost0 = arc_cost(j, dp, 0.0) + node_cost[k] + pay
        if not bound_ok(k, cost0, dem[k]):
            continue
        lab = _Label(k, cost0, dem[k], closed_mask(1 << k, dem[k]), par, None, 1 << k)
        if dominated_insert(lab):
            queue.append(lab)

    n = len(cust)
    pbase = [[0.0] * n for _ in range(n)]
    pslope = [[0.0] * n for _ in range(n)]
    for kk in range(n):
        a = cust[kk]; rowb = pbase[kk]; rows = pslope[kk]
        for jj in range(n):
            if kk != jj:
                rowb[jj] = arc_base[a, cust[jj]]; rows[jj] = arc_slope[a, cust[jj]]
    preds_of = []
    for jj in range(n):
        allowed = allowed_pred[jj] if allowed_pred is not None else None
        preds_of.append([kk for kk in range(n) if kk != jj
                         and (cust[kk], cust[jj]) not in forbidden_arc
                         and (allowed is None or kk in allowed)])
    use_bound = H is not None and limit is not None
    Hcol = [H[:, kk].tolist() for kk in range(n)] if use_bound else None

    deadline = None if time_limit is None else started + float(time_limit)
    head = 0
    while head < len(queue):
        if labels_made > max_labels:
            return result('UNSUPPORTED', 'LABEL_LIMIT'), (), None
        if deadline is not None and (head & 255) == 0 and time.perf_counter() > deadline:
            return result('UNSUPPORTED', 'TIME_LIMIT'), (), None
        lab = queue[head]; head += 1
        if not lab.alive:
            continue
        jj = lab.node
        lmask = lab.mask; lload = lab.load; lcost = lab.cost; lpar = lab.par; lvis = lab.vis
        for k in preds_of[jj]:
            if (lmask >> k) & 1:
                continue
            new_load = lload + dem[k]
            if new_load > Q + 1e-8:
                continue
            par, pay = visit(lpar, k)
            cost = lcost + (pbase[k][jj] + pslope[k][jj] * lload) + node_cost[k] + pay
            if use_bound:
                u = int(new_load / delta - 1e-7)
                if u < 0:
                    u = 0
                if cost + Hcol[k][u] + const > limit:
                    pruned += 1
                    continue
            if ng is None:
                mem = lmask | (1 << k)
            else:
                mem = (lmask & ng[k]) | (1 << k)
            new = _Label(k, cost, new_load, closed_mask(mem, new_load), par, lab, lvis | (1 << k))
            if dominated_insert(new):
                queue.append(new)

    candidates = []
    for bucket in buckets:
        for lab in bucket:
            if not lab.alive:
                continue
            first = cust[lab.node]
            if (dp, first) in forbidden_arc:
                continue
            candidates.append((lab.cost + arc_cost(dp, first, lab.load) + const, lab))
    candidates.sort(key=lambda x: x[0])
    extra = None
    if keep_labels:
        extra = tuple(tuple((o.cost, o.load, o.mask) for o in bucket if o.alive)
                      for bucket in buckets)
    return result('OK', 'SOLVED'), candidates, extra


def _path(g, lab):
    stops = []
    cur = lab
    while cur is not None:
        stops.append(g.cust[cur.node]); cur = cur.prev
    return tuple(stops)


def price_e2_labeling(I, t, s, dp, duals, branch, cuts, *, phase='cost', tol=1e-6,
                      max_routes=20, max_labels=2_000_000, time_limit=None,
                      heuristic=False, arc_k=6, ng_size=0, completion=False):
    started = time.perf_counter()
    g = _build_graph(I, t, s, dp, duals, branch, cuts, phase=phase, heuristic=heuristic)
    if isinstance(g, LabelingResult):
        return g
    from .pricing import route_reduced_cost
    table = completion_table(g) if (completion and not heuristic) else None
    accept = -float(tol) if table is not None else None
    use_ng = (ng_size and ng_size > 0 and not heuristic)
    ng_sets = None
    if use_ng:
        key = (I.name, t, s, dp, int(ng_size))
        ng_sets = _NG_CACHE.get(key)
        if ng_sets is None:
            ng_sets = {}
            for j in I.customers:
                near = sorted((I.distance(j, k), k) for k in I.customers if k != j)
                ng_sets[j] = {j} | {k for _, k in near[:max(0, int(ng_size) - 1)]}
            _NG_CACHE[key] = ng_sets
    iterations = 0
    total_labels = 0
    while True:
        iterations += 1
        ng_masks = None
        if use_ng:
            ng_masks = [sum(1 << g.idx[m] for m in ng_sets[j] if m in g.idx) for j in g.cust]
        res, candidates, _ = _run(I, t, s, g, branch, cuts, duals, phase=phase, tol=tol,
                                  max_routes=max_routes, max_labels=max_labels,
                                  time_limit=None if time_limit is None
                                  else max(.01, time_limit - (time.perf_counter() - started)),
                                  heuristic=heuristic, arc_k=arc_k, ng=ng_masks,
                                  table=table, accept=accept, started=started)
        total_labels += res.labels
        if res.status != 'OK':
            res.labels = total_labels
            res.dssr_iterations = iterations
            return res
        seconds = time.perf_counter() - started
        if not candidates:
            if heuristic:
                return LabelingResult('OK', 'HEURISTIC', (), None, total_labels, seconds)
            return LabelingResult('OK', 'NO_ADMISSIBLE_ROUTE', (), None, total_labels, seconds,
                                  res.pruned, iterations)
        min_rc = candidates[0][0]
        out = []
        seen = set()
        cycles = []
        for value, lab in candidates:
            if value >= -tol or len(out) >= max_routes:
                break
            stops = _path(g, lab)
            if len(set(stops)) != len(stops):
                if len(cycles) < 2 * max_routes:
                    cycles.append(stops)
                continue
            if stops in seen:
                continue
            seen.add(stops)
            route = make_e2_route(I, t, s, dp, stops)
            exact = route_reduced_cost(route, duals, cuts, phase)
            if heuristic:
                if exact < -tol and branch.permits_route(route):
                    out.append((route, exact))
                continue
            if abs(exact - value) > max(1e-6, 1e-7 * abs(exact)):
                return LabelingResult('UNSUPPORTED', 'LABEL_COST_MISMATCH', labels=total_labels,
                                      seconds=time.perf_counter() - started)
            out.append((route, exact))
        if heuristic:
            out.sort(key=lambda x: x[1])
            return LabelingResult('OK', 'HEURISTIC', tuple(out), None, total_labels,
                                  time.perf_counter() - started)
        if out or min_rc >= -tol or not use_ng:
            return LabelingResult('OK', 'SOLVED', tuple(out), min_rc, total_labels,
                                  time.perf_counter() - started, res.pruned, iterations)
        if iterations >= MAX_DSSR_ITERATIONS or not cycles:
            return LabelingResult('UNSUPPORTED', 'DSSR_LIMIT', labels=total_labels,
                                  seconds=time.perf_counter() - started,
                                  dssr_iterations=iterations)
        grown = False
        for stops in cycles:
            last = {}
            for pos, c in enumerate(stops):
                if c in last:
                    for v in stops[last[c] + 1:pos]:
                        if c not in ng_sets[v]:
                            ng_sets[v].add(c); grown = True
                last[c] = pos
        if not grown:
            return LabelingResult('UNSUPPORTED', 'DSSR_NO_PROGRESS', labels=total_labels,
                                  seconds=time.perf_counter() - started,
                                  dssr_iterations=iterations)
