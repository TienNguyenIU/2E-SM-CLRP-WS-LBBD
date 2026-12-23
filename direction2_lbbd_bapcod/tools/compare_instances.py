#!/usr/bin/env python3
from __future__ import annotations
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from lbbd.instance import read_instance


def differences(a, b, tol=1e-9):
    out = []
    def same(x, y):
        if isinstance(x, float) or isinstance(y, float):
            return abs(float(x) - float(y)) <= tol * max(1., abs(float(x)))
        return x == y
    for name in ('periods', 'scenarios', 'wps', 'dps', 'customers'):
        if getattr(a, name) != getattr(b, name):
            out.append(name)
    for name in ('w_c', 'w_e', 'a1', 'b1', 'a2', 'b2', 'q1', 'q2'):
        if not same(getattr(a, name), getattr(b, name)):
            out.append(name)
    for name in ('probabilities', 'e1_rates', 'e1_dispatch', 'e2_dispatch', 'demand', 'coords'):
        da, db = getattr(a, name), getattr(b, name)
        if set(da) != set(db):
            out.append(name + ' keys'); continue
        for k in da:
            va, vb = da[k], db[k]
            if isinstance(va, tuple):
                if any(not same(x, y) for x, y in zip(va, vb)):
                    out.append(f'{name}[{k}]'); break
            elif not same(va, vb):
                out.append(f'{name}[{k}]'); break
    for t in a.periods:
        ma, mb = a.money2[t], b.money2[t]
        if set(ma) != set(mb) or any(not same(ma[k], mb[k]) for k in ma):
            out.append(f'money2[{t}]')
    for f in a.wps + a.dps:
        if not same(a.cap(f), b.cap(f)):
            out.append(f'capacity[{f}]')
        for ev in ('opening', 'operating', 'closing'):
            for t in a.periods:
                if not same(a.facility_cost(f, ev, t), b.facility_cost(f, ev, t)):
                    out.append(f'{ev}[{f},{t}]')
    return out


if __name__ == '__main__':
    A = read_instance(sys.argv[1]); B = read_instance(sys.argv[2])
    diff = differences(A, B)
    print('IDENTICAL_MODEL_DATA' if not diff else 'DIFFERENT: ' + ', '.join(diff[:20]))
    sys.exit(1 if diff else 0)
