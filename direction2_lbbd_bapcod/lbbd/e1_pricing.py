from __future__ import annotations

from dataclasses import dataclass
import time

from .routes import make_e1_pattern


@dataclass
class E1PricingResult:
    status: str                 # CERTIFIED | NEGATIVE | UNRESOLVED
    patterns: tuple = ()        # ((pattern, rc), ...) best first, exactly re-priced
    nodes: int = 0
    seconds: float = 0.
    reason: str = ''


def e1_reduced_cost(pattern, duals, phase, q1):
    cost_on = phase != 'phase1'
    w = pattern.wp
    a = ((pattern.fixed_cost if cost_on else 0.) - float(duals.get('gamma_e1', 0.))
         - float(duals.get('e1_wp', {}).get(w, 0.)))
    cap = float(duals.get('wp_cap', {}).get(w, 0.))
    m = min((qc if cost_on else 0.) - float(duals['balance'][d]) - cap
            for d, qc in zip(pattern.stops, pattern.quantity_costs))
    return a + float(q1) * min(0., m)


def price_e1(I, t, duals, *, wps, dps, known, banned=frozenset(), phase='cost', tol=1e-6,
             threshold=None, max_patterns=30, max_nodes=2_000_000, time_limit=None):
    started = time.perf_counter()
    deadline = None if time_limit is None else started + float(time_limit)
    cost_on = phase != 'phase1'
    q1 = float(I.q1)
    per_km = (I.w_c * I.e1_rates[t] + I.w_e * I.a1) if cost_on else 0.
    f1 = I.w_c * I.f1(t) if cost_on else 0.
    bq = I.w_e * I.b1 if cost_on else 0.
    limit = -float(tol) if threshold is None else float(threshold)
    enumerate_all = threshold is not None
    eps = 1e-7 * max(1., abs(limit))
    gamma = float(duals.get('gamma_e1', 0.))
    e1wp = duals.get('e1_wp', {})
    caps = duals.get('wp_cap', {})
    bal = duals['balance']
    D = tuple(dps)
    nodes_all = tuple(wps) + D
    dist = {(a, b): I.distance(a, b) for a in nodes_all for b in nodes_all if a != b}
    found = []
    nodes = 0
    status = 'CERTIFIED'
    reason = ''
    early_stop = False
    for w in wps:
        a0 = f1 - gamma - float(e1wp.get(w, 0.))
        capw = float(caps.get(w, 0.))
        pi = {d: float(bal[d]) + capw for d in D}
        stack = [((), w, 0.0, float('inf'))]
        while stack:
            seq, last, L, m = stack.pop()
            nodes += 1
            if nodes > max_nodes:
                status, reason = 'UNRESOLVED', 'NODE_LIMIT'
                break
            if deadline is not None and (nodes & 1023) == 0 and time.perf_counter() > deadline:
                status, reason = 'UNRESOLVED', 'TIME_LIMIT'
                break
            lb = float('inf')
            if seq:
                here = a0 + per_km * (L + dist[last, w]) + q1 * min(0., m)
                lb = here
                key = (w, seq)
                if here <= limit + eps and key not in known and key not in banned:
                    found.append((here, w, seq))
            children = []
            for e in D:
                if e in seq:
                    continue
                le = L + dist[last, e]
                ce = bq * le - pi[e]
                val = a0 + per_km * (le + dist[e, w]) + q1 * min(0., m, ce)
                if val < lb:
                    lb = val
                children.append((ce, e, le))
            if lb > limit + eps:
                continue
            children.sort(key=lambda x: -x[0])
            for ce, e, le in children:
                stack.append((seq + (e,), e, le, min(m, ce)))
            if not enumerate_all and len(found) >= max_patterns:
                early_stop = True
                break
        if status == 'UNRESOLVED' or early_stop:
            break
    out = []
    for value, w, seq in sorted(found):
        p = make_e1_pattern(I, t, w, seq)
        exact = e1_reduced_cost(p, duals, phase, q1)
        if abs(exact - value) > max(1e-6, 1e-8 * abs(exact)):
            return E1PricingResult('UNRESOLVED', (), nodes, time.perf_counter() - started,
                                   'E1_COST_MISMATCH')
        if exact <= (limit + eps if enumerate_all else limit):
            out.append((p, exact))
        if not enumerate_all and len(out) >= max_patterns:
            break
    seconds = time.perf_counter() - started
    if enumerate_all:
        return E1PricingResult('UNRESOLVED' if status == 'UNRESOLVED' else 'CERTIFIED',
                               tuple(out), nodes, seconds, reason)
    if out:
        return E1PricingResult('NEGATIVE', tuple(out), nodes, seconds, reason)
    if status == 'UNRESOLVED' or early_stop:
        return E1PricingResult('UNRESOLVED', (), nodes, seconds, reason or 'TRUNCATED')
    return E1PricingResult('CERTIFIED', (), nodes, seconds, reason)
