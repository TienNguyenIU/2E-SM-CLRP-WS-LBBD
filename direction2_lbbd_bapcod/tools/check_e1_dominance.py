import argparse
import csv
import json
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from lbbd.e1_dominance import complete_universe, count_kept_patterns
from lbbd.instance import audit_sp, read_instance
from lbbd.route_bounds import route_lower_bounds
from native_ipsp import NativeIPSP, cert_tol

FIELDS = ['instance', 't', 's', 'wps', 'dps', 'n_wp', 'n_dp', 'all_orders', 'recount',
          'native_pruned', 'native_all', 'status_pruned', 'status_all', 'ub_pruned', 'ub_all',
          'lb_pruned', 'lb_all', 'sec_pruned', 'sec_all', 'peak_mb_pruned', 'peak_mb_all',
          'nodes_pruned', 'nodes_all', 'verdict']


def instance_path(name):
    p = Path(name)
    return p if p.is_absolute() else HERE / 'instances' / p


def sample_designs(I, n_dp, n_wp, count, rng):
    out, tries = [], 0
    while len(out) < count and tries < 2000:
        tries += 1
        t = rng.choice(I.periods); s = rng.choice(I.scenarios)
        dps = sorted(rng.sample(list(I.dps), n_dp)); wps = sorted(rng.sample(list(I.wps), n_wp))
        demand = I.total_demand(t, s)
        if sum(I.cap(d) for d in dps) < demand or sum(I.cap(w) for w in wps) < demand:
            continue
        case = (t, s, tuple(wps + dps))
        if case not in out:
            out.append(case)
    return out


def solve(native, I, t, s, wps, dps, limit):
    state = {f: int(f in wps or f in dps) for f in list(I.wps) + list(I.dps)}
    rb = route_lower_bounds(I, t, s, state, seconds=20.)
    if rb['status'].startswith('STRUCTURAL_'):
        return None, rb['status']
    r = native.solve(I, t, s, wps, dps, time_limit=limit, trip_bounds=(rb['Gamma1'], rb['Gamma2']),
                     audit=lambda E1, E2: audit_sp(I, t, s, wps, dps, E1, E2))
    return r, None


def verdict(row, pruned_only):
    if row['native_pruned'] != row['recount']:
        return 'COUNT_MISMATCH'
    if pruned_only:
        return 'PRUNED_ONLY_' + str(row['status_pruned'])
    if row['native_all'] != row['all_orders']:
        return 'ALL_ORDERS_COUNT_MISMATCH'
    a, b = row['status_pruned'], row['status_all']
    if a == b == 'OPTIMAL':
        ok = abs(row['ub_pruned'] - row['ub_all']) <= cert_tol(row['ub_all'])
        return 'SAME_OPTIMUM' if ok else 'DIFFERENT_OPTIMUM'
    if a == b == 'PROVEN_INFEASIBLE':
        return 'BOTH_INFEASIBLE'
    if 'OPTIMAL' in (a, b):
        opt = row['ub_pruned'] if a == 'OPTIMAL' else row['ub_all']
        lb = row['lb_all'] if a == 'OPTIMAL' else row['lb_pruned']
        ub = row['ub_all'] if a == 'OPTIMAL' else row['ub_pruned']
        if lb is not None and lb > opt + cert_tol(opt):
            return 'BOUND_CONTRADICTION'
        if ub is not None and ub < opt - cert_tol(opt):
            return 'PLAN_BELOW_OPTIMUM'
        return f'ONE_PROOF_{a}_{b}'
    return f'NO_PROOF_{a}_{b}'


def main():
    ap = argparse.ArgumentParser(description='Check E1 dominance')
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--limit', type=float, default=600.)
    ap.add_argument('--case', action='append', default=[])
    ap.add_argument('--sample', action='append', default=[])
    ap.add_argument('--seed', type=int, default=1)
    ap.add_argument('--pruned-only', action='store_true')
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    pruned = NativeIPSP()
    every = None if a.pruned_only else NativeIPSP(all_e1_orders=True)
    if pruned.e1_pattern_set != 'NONDOMINATED_ORDERS_BOUNDED_LOAD' or \
            (every is not None and every.e1_pattern_set != 'ALL_ORDERS'):
        sys.exit(f'native exe does not support the check: {pruned.e1_pattern_set}')
    rng = random.Random(a.seed)
    cases, instances = [], {}
    for spec in a.case:
        inst, t, s, facs = spec.split(':', 3)
        cases.append((inst, int(t), s, tuple(facs.split(','))))
    for spec in a.sample:
        inst, n_dp, n_wp, count = spec.split(':')
        I = instances.setdefault(inst, read_instance(instance_path(inst)))
        cases += [(inst,) + c for c in sample_designs(I, int(n_dp), int(n_wp), int(count), rng)]
    rows = []
    path = a.out / 'parity.csv'
    with open(path, 'w', newline='', encoding='utf-8') as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        for inst, t, s, facs in cases:
            I = instances.setdefault(inst, read_instance(instance_path(inst)))
            wps = sorted(f for f in facs if f in I.wps); dps = sorted(f for f in facs if f in I.dps)
            row = {'instance': inst, 't': t, 's': s, 'wps': '+'.join(wps), 'dps': '+'.join(dps),
                   'n_wp': len(wps), 'n_dp': len(dps), 'all_orders': complete_universe(len(wps), len(dps)),
                   'recount': count_kept_patterns(I, t, wps, dps)}
            for tag, native in (('pruned', pruned), ('all', every)):
                if native is None:
                    continue
                r, structural = solve(native, I, t, s, wps, dps, a.limit)
                if r is None:
                    row[f'status_{tag}'] = structural
                    continue
                mem = (r.raw.get('_native_memory') or {}).get('peak_private_bytes')
                row.update({f'native_{tag}': r.raw.get('e1_route_patterns'), f'status_{tag}': r.status,
                            f'ub_{tag}': r.ub, f'lb_{tag}': r.lb, f'sec_{tag}': round(r.seconds, 1),
                            f'peak_mb_{tag}': round(mem / 2**20) if mem else None,
                            f'nodes_{tag}': r.raw.get('bapcod_nodes_processed')})
            if str(row.get('status_pruned', '')).startswith('STRUCTURAL_'):
                row['verdict'] = 'STRUCTURAL_INFEASIBLE'
            else:
                row['verdict'] = verdict(row, a.pruned_only)
            rows.append(row)
            w.writerow(row); fh.flush()
            print(f"{inst} t={t} {s} {row['wps']} | {row['dps']}: patterns {row.get('native_pruned')} "
                  f"(recount {row['recount']}) vs {row.get('native_all')} of {row['all_orders']}; "
                  f"{row.get('status_pruned')} {row.get('ub_pruned')} in {row.get('sec_pruned')} s / "
                  f"{row.get('status_all')} {row.get('ub_all')} in {row.get('sec_all')} s -> {row['verdict']}",
                  flush=True)
    verdicts = {}
    for row in rows:
        verdicts[row['verdict']] = verdicts.get(row['verdict'], 0) + 1
    bad = [r for r in rows if r['verdict'] in ('COUNT_MISMATCH', 'ALL_ORDERS_COUNT_MISMATCH', 'DIFFERENT_OPTIMUM',
                                               'BOUND_CONTRADICTION', 'PLAN_BELOW_OPTIMUM')]
    summary = {'cases': len(rows), 'verdicts': verdicts, 'failures': len(bad), 'limit_seconds': a.limit,
               'exe_sha256': pruned.exe_sha256, 'csv': str(path)}
    (a.out / 'summary.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    print(json.dumps(summary, indent=2))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
