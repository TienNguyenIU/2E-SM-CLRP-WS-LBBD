from __future__ import annotations

import math
from operator import sub

MARGIN = 1e-9

_CACHE: dict = {}


def dominance_ratio(I, t):
    per_km = I.w_c * I.e1_rates[t] + I.w_e * I.a1
    if not (math.isfinite(per_km) and per_km > 0.):
        return None
    m = I.w_e * I.b1 * I.q1 / per_km
    return m if math.isfinite(m) and m >= 0. else None


def complete_universe(n_wps, n_dps):
    total = 0; term = 1
    for k in range(1, n_dps + 1):
        term *= n_dps - k + 1
        total += term
    return n_wps * total


def _euclid(a, b):
    dx = a[0] - b[0]; dy = a[1] - b[1]
    return math.sqrt(dx * dx + dy * dy)


def dominates(La, pa, Lb, pb, m):
    diff = La - Lb
    thr = -MARGIN * max(1., Lb)
    if diff > thr:
        return False
    gap = max(0., max(map(sub, pa, pb)))
    return diff + m * gap <= thr


def _insert(front, lab, m):
    L, p = lab[0], lab[1]
    for o in front:
        if dominates(o[0], o[1], L, p, m):
            return
    if front:
        front[:] = [o for o in front if not dominates(L, p, o[0], o[1], m)]
    front.append(lab)


def kept_orders_one_wp(dw, dd, m, *, orders=False, limit=None):
    n = len(dw)
    layer = {}
    for i in range(n):
        p = [0.] * n
        p[i] = dw[i]
        layer[(1 << i) << 5 | i] = [(dw[i], tuple(p), (i,)) if orders else (dw[i], tuple(p))]
    total = 0
    kept = {} if orders else None
    for k in range(1, n + 1):
        complete = {}
        nxt = {}
        for key, labs in layer.items():
            mask, last = key >> 5, key & 31
            back = dw[last]
            front = complete.get(mask)
            if front is None:
                front = complete[mask] = []
            for lab in labs:
                _insert(front, (lab[0] + back,) + lab[1:], m)
            if k == n:
                continue
            row = dd[last]
            for j in range(n):
                if mask >> j & 1:
                    continue
                e = row[j]
                nk = (mask | 1 << j) << 5 | j
                f2 = nxt.get(nk)
                if f2 is None:
                    f2 = nxt[nk] = []
                for lab in labs:
                    L2 = lab[0] + e
                    p = lab[1]
                    new = (L2, p[:j] + (L2,) + p[j + 1:])
                    _insert(f2, new + (lab[2] + (j,),) if orders else new, m)
        for mask, front in complete.items():
            total += len(front)
            if orders:
                kept[frozenset(i for i in range(n) if mask >> i & 1)] = [lab[2] for lab in front]
        if limit is not None and total > limit:
            return kept if orders else total
        layer = nxt
    return kept if orders else total


def _distances(I, w, dps):
    cw = I.coords[w]
    dw = [_euclid(cw, I.coords[d]) for d in dps]
    dd = [[_euclid(I.coords[a], I.coords[b]) for b in dps] for a in dps]
    return dw, dd


def count_kept_patterns(I, t, wps, dps, *, limit=None):
    dps = tuple(sorted(dps))
    m = None if len(dps) <= 2 else dominance_ratio(I, t)
    if m is None:
        return complete_universe(len(wps), len(dps))
    total = 0
    for w in sorted(wps):
        key = (getattr(I, 'source_sha256', None), m, w, dps)
        hit = _CACHE.get(key)
        if hit is None or (hit[1] and (limit is None or hit[0] <= limit - total)):
            dw, dd = _distances(I, w, dps)
            room = None if limit is None else limit - total
            c = kept_orders_one_wp(dw, dd, m, limit=room)
            early = room is not None and c > room
            if hit is None or not early or c > hit[0]:
                hit = _CACHE[key] = (c, early)
        total += hit[0]
        if limit is not None and total > limit:
            return total
    return total


def kept_orders(I, t, w, dps):
    dps = tuple(sorted(dps))
    m = dominance_ratio(I, t)
    dw, dd = _distances(I, w, dps)
    if m is None:
        from itertools import permutations
        out = {}
        for k in range(1, len(dps) + 1):
            for order in permutations(range(len(dps)), k):
                out.setdefault(frozenset(dps[i] for i in order), []).append(tuple(dps[i] for i in order))
        return out
    raw = kept_orders_one_wp(dw, dd, m, orders=True)
    return {frozenset(dps[i] for i in s): [tuple(dps[i] for i in o) for o in v] for s, v in raw.items()}
