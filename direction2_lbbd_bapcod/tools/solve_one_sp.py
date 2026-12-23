import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from lbbd.e1_dominance import complete_universe, count_kept_patterns
from lbbd.instance import read_instance, audit_sp
from lbbd.route_bounds import route_lower_bounds
from native_ipsp import NativeIPSP

ap = argparse.ArgumentParser(description='Solve one IP-SP (t, s, open facilities) with BaPCod')
ap.add_argument('instance'); ap.add_argument('period', type=int); ap.add_argument('scenario')
ap.add_argument('opened', help='open facilities, comma separated, e.g. WP2,DP1,DP4')
ap.add_argument('--limit', type=float, default=300.); ap.add_argument('--keep', type=Path, default=None)
ap.add_argument('--cutoff', type=float, default=None); ap.add_argument('--param', action='append', default=[])
ap.add_argument('--no-trip-floors', action='store_true', help='diagnostics: do not pass the trip-count floors')
ap.add_argument('--all-e1-orders', action='store_true',
                help='verification: every E1 order in the native master (no dominance)')
a = ap.parse_args()
path = Path(a.instance)
if not path.is_absolute():
    path = next((c for c in (Path.cwd() / path, HERE / path, HERE / 'instances' / path) if c.exists()), path)
I = read_instance(path)
opened = a.opened.split(',')
wps = [f for f in opened if f in I.wps]; dps = [f for f in opened if f in I.dps]
state = {f: int(f in opened) for f in list(I.wps) + list(I.dps)}
t, s = a.period, a.scenario
t0 = time.time()
extra = dict(kv.split('=', 1) for kv in a.param)
native = NativeIPSP(keep_dir=a.keep, extra_cfg=extra, all_e1_orders=a.all_e1_orders)
rb = route_lower_bounds(I, t, s, state, seconds=20.)
tb = None if a.no_trip_floors else (rb['Gamma1'], rb['Gamma2'])
r = native.solve(I, t, s, wps, dps, time_limit=a.limit, cutoff=a.cutoff, trip_bounds=tb,
                 audit=lambda E1, E2: audit_sp(I, t, s, wps, dps, E1, E2))
raw = r.raw
recount = (count_kept_patterns(I, t, wps, dps) if native.e1_pattern_set == 'NONDOMINATED_ORDERS_BOUNDED_LOAD'
           else complete_universe(len(wps), len(dps)))
print(json.dumps({'engine': 'native', 'status': r.status, 'lb': r.lb, 'ub': r.ub,
                  'sec': round(time.time() - t0, 1), 'nodes': raw.get('bapcod_nodes_processed'),
                  'db': raw.get('bapcod_dual_bound'), 'stats': raw.get('bapcod_stats'),
                  'gamma': tb, 'errors': raw.get('_pricing_errors'), 'reason': r.reason,
                  'e1_pattern_set': raw.get('e1_pattern_set'),
                  'e1_patterns': raw.get('e1_route_patterns'), 'e1_recount': recount,
                  'e1_all_orders': complete_universe(len(wps), len(dps)),
                  'memory': raw.get('_native_memory')}))
