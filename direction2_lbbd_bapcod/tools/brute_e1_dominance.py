import itertools
import random
import sys
import time


def main():
    d2, inst, mode, ks = sys.argv[1], sys.argv[2], sys.argv[3], [int(x) for x in sys.argv[4:]]
    sys.path.insert(0, d2)
    from lbbd.instance import read_instance
    from lbbd import e1_dominance as ed
    from lbbd.routes import make_e1_pattern
    I = read_instance(f'{d2}/instances/{inst}')
    t = I.periods[0]
    print(f'{inst}: {len(I.wps)} WP, {len(I.dps)} DP, M = {ed.dominance_ratio(I, t):.6f}, '
          f'rates {sorted(set(I.e1_rates.values()))}', flush=True)
    if mode == 'time':
        for k in ks:
            if k > len(I.dps):
                continue
            for w in I.wps[:2]:
                dps = sorted(I.dps, key=lambda d: I.distance(w, d))[:k]
                ed._CACHE.clear()
                t0 = time.perf_counter()
                c = ed.count_kept_patterns(I, t, [w], dps)
                print(f'  {w} {k} DPs: kept {c:,} of {ed.complete_universe(1, k):,} '
                      f'in {time.perf_counter() - t0:.2f} s', flush=True)
        return
    rng = random.Random(5)
    worst = 0.; checks = 0
    for k in ks:
        for w in I.wps[:2]:
            dps = sorted(I.dps, key=lambda d: I.distance(w, d))[:k]
            kept = ed.kept_orders(I, t, w, dps)
            n_kept = sum(len(v) for v in kept.values())
            assert n_kept == ed.count_kept_patterns(I, t, [w], dps), 'count != orders'
            for r in range(1, k + 1):
                for S in itertools.combinations(dps, r):
                    every = [make_e1_pattern(I, t, w, p) for p in itertools.permutations(S)]
                    ours = [make_e1_pattern(I, t, w, p) for p in kept[frozenset(S)]]
                    assert len(set(o.stops for o in ours)) == len(ours)
                    qs = [[I.q1 if j == i else 0. for j in range(r)] for i in range(r)]
                    for _ in range(30):
                        x = [rng.random() ** 3 for _ in range(r)]
                        s = sum(x) or 1.
                        qs.append([I.q1 * rng.random() * v / s for v in x])
                    for q in qs:
                        def cost(p):
                            by = dict(zip(p.stops, p.quantity_costs))
                            return p.fixed_cost + sum(by[d] * qq for d, qq in zip(S, q))
                        best_all = min(cost(p) for p in every)
                        best_kept = min(cost(p) for p in ours)
                        worst = max(worst, best_kept - best_all)
                        checks += 1
            print(f'  {w} k={k}: kept {n_kept:,} of {ed.complete_universe(1, k):,}', flush=True)
    print(f'{checks:,} (subset, q) checks; largest (kept optimum - true optimum) = {worst:.3e}')


if __name__ == '__main__':
    main()
