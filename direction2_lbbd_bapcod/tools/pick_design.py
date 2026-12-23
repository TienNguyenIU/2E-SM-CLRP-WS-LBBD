import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from lbbd.instance import read_instance

p = Path(sys.argv[1])
if not p.is_absolute():
    p = next((c for c in (Path.cwd() / p, HERE / p, HERE / 'instances' / p) if c.exists()), p)
I = read_instance(p)
t = int(sys.argv[2]) if len(sys.argv) > 2 else I.periods[0]
s = sys.argv[3] if len(sys.argv) > 3 else I.scenarios[0]
D = sum(I.demand[t, s, j] for j in I.customers)
wp = max(I.wps, key=lambda w: I.cap(w))
dps, cap = [], 0.
for d in sorted(I.dps, key=lambda d: -I.cap(d)):
    if cap >= 1.2 * D:
        break
    dps.append(d); cap += I.cap(d)
print(f'{t} {s} {",".join([wp] + dps)} demand={D:.1f} dpcap={cap:.1f} wpcap={I.cap(wp):.1f} '
      f'customers={len(I.customers)} wps={len(I.wps)} dps={len(I.dps)}')
