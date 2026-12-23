from __future__ import annotations

from .routes import make_e2_route


def _base_cost(I, t, a, b):
    return I.w_c * I.money2[t][a, b] + I.w_e * I.distance(a, b) * I.a2


def _nearest_neighbour(I, t, s, dp, customers):
    left = [j for j in customers if I.demand[t, s, j] <= I.q2 + 1e-8]
    tours = []
    while left:
        tour, load, cur = [], 0.0, dp
        while True:
            options = [j for j in left if load + I.demand[t, s, j] <= I.q2 + 1e-8]
            if not options:
                break
            j = min(options, key=lambda c: (_base_cost(I, t, cur, c), c))
            tour.append(j); load += I.demand[t, s, j]; left.remove(j); cur = j
        if not tour:
            break
        tours.append(tuple(tour))
    return tours


def _savings(I, t, s, dp, customers):
    cust = [j for j in customers if I.demand[t, s, j] <= I.q2 + 1e-8]
    routes = {j: [j] for j in cust}                 # route id -> sequence
    owner = {j: j for j in cust}
    load = {j: float(I.demand[t, s, j]) for j in cust}
    f2 = I.w_c * I.f2(t)
    pairs = []
    for i in cust:
        for j in cust:
            if i != j:
                sav = (_base_cost(I, t, i, dp) + _base_cost(I, t, dp, j)
                       - _base_cost(I, t, i, j) + f2)
                pairs.append((sav, i, j))
    pairs.sort(reverse=True)
    for sav, i, j in pairs:
        if sav <= 0:
            break
        ri, rj = owner[i], owner[j]
        if ri == rj:
            continue
        # i must end its route, j must start its route.
        if routes[ri][-1] != i or routes[rj][0] != j:
            continue
        if load[ri] + load[rj] > I.q2 + 1e-8:
            continue
        routes[ri] = routes[ri] + routes[rj]
        load[ri] += load[rj]
        for c in routes[rj]:
            owner[c] = ri
        del routes[rj], load[rj]
    return [tuple(seq) for seq in routes.values()]


def greedy_initial_routes(I, t, s, dps):
    out = {}
    for dp in dps:
        for tour in _nearest_neighbour(I, t, s, dp, I.customers) + _savings(I, t, s, dp, I.customers):
            try:
                r = make_e2_route(I, t, s, dp, tour)
            except ValueError:
                continue
            out[r.key] = r
    return out
