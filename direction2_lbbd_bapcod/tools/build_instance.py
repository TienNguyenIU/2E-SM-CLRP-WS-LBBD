#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WORKBOOK = ROOT.parents[1] / 'Tài liệu' / '2E_SM_CLRP_All_Uploaded_Data.xlsx'
NS = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
RNS = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'

CO2 = {'E1': {'alpha': 0.72834, 'beta': 0.020679},
       'E2': {'alpha': 0.45872, 'beta': 0.019276}}


def _col(ref):
    n = 0
    for ch in re.match(r'[A-Z]+', ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


class Workbook:
    def __init__(self, path):
        self.path = Path(path)
        self.zip = zipfile.ZipFile(self.path)
        names = set(self.zip.namelist())
        self.shared = []
        if 'xl/sharedStrings.xml' in names:
            root = ET.fromstring(self.zip.read('xl/sharedStrings.xml'))
            for si in root.iter(NS + 'si'):
                self.shared.append(''.join(t.text or '' for t in si.iter(NS + 't')))
        wb = ET.fromstring(self.zip.read('xl/workbook.xml'))
        rels = ET.fromstring(self.zip.read('xl/_rels/workbook.xml.rels'))
        target = {r.get('Id'): r.get('Target') for r in rels}
        self.sheets = {}
        for s in wb.iter(NS + 'sheet'):
            t = target[s.get(RNS + 'id')].lstrip('/')
            self.sheets[s.get('name')] = t if t.startswith('xl/') else 'xl/' + t

    def rows(self, sheet):
        header = None
        with self.zip.open(self.sheets[sheet]) as fh:
            for _, el in ET.iterparse(fh):
                if el.tag != NS + 'row':
                    continue
                vals = {}
                for c in el.findall(NS + 'c'):
                    typ = c.get('t'); v = c.find(NS + 'v')
                    if typ == 'inlineStr':
                        text = ''.join(t.text or '' for t in c.iter(NS + 't'))
                    elif v is None:
                        continue
                    elif typ == 's':
                        text = self.shared[int(v.text)]
                    else:
                        text = v.text
                    vals[_col(c.get('r'))] = text
                el.clear()
                if not vals:
                    continue
                row = [vals.get(k, '') for k in range(max(vals) + 1)]
                if header is None:
                    header = row
                    continue
                yield {h: (row[k] if k < len(row) else '') for k, h in enumerate(header)}


def _num(x):
    v = float(x)
    if not math.isfinite(v):
        raise ValueError(f'nonfinite value {x!r}')
    return v


def _r(x, nd=6):
    return round(float(x), nd)


def list_instances(book):
    out = []
    for r in book.rows('InstanceMaster'):
        out.append((r['InstanceID'], r['Configuration'], int(r['PlanningPeriods']),
                    int(r['WPCount']), int(r['DPCount']), int(r['ShipToCount']),
                    int(r['DemandSampleCount']), r['SourceFile']))
    return out


def build(book, *, instance, config='LT', periods=None, wps=None, dps=None, customers=None,
          scenarios=3, sample_indices=None, seed=2026, q1=150.0, f1=626.0, c1=3.35,
          f2=None, q2=None, w_c=1.0, w_e=100.0, calibrate_e1=False, skip_oversize=False):
    key = (config, instance)
    master = [r for r in book.rows('InstanceMaster')
              if (r['Configuration'], r['InstanceID']) == key]
    if not master:
        raise SystemExit(f'Instance {instance} / configuration {config} not in workbook')
    m = master[0]
    T_all, W_all, D_all, C_all = (int(m['PlanningPeriods']), int(m['WPCount']),
                                  int(m['DPCount']), int(m['ShipToCount']))
    n_samples = int(m['DemandSampleCount'])
    T = T_all if periods is None else int(periods)
    nW = W_all if wps is None else int(wps)
    nD = D_all if dps is None else int(dps)
    nC = C_all if customers is None else int(customers)
    for name, got, cap in (('periods', T, T_all), ('wps', nW, W_all), ('dps', nD, D_all),
                           ('customers', nC, C_all)):
        if not 1 <= got <= cap:
            raise SystemExit(f'--{name} must be in 1..{cap} for {instance}')

    def mine(sheet):
        return [r for r in book.rows(sheet) if (r['Configuration'], r['InstanceID']) == key]

    fac_rows = mine('FacilityMaster')
    wp_ids = [r['FacilityID'] for r in fac_rows if r['FacilityType'] == 'WP'][:nW]
    dp_ids = [r['FacilityID'] for r in fac_rows if r['FacilityType'] == 'DP'][:nD]
    fac_info = {r['FacilityID']: r for r in fac_rows}
    costs = {}
    for r in mine('FacilityCost'):
        costs[r['FacilityID'], int(r['Period'])] = (_num(r['OpeningCost']), _num(r['OperatingCost']),
                                                     _num(r['ClosingCost']))
    cust_rows = mine('CustomerMaster')[:nC]
    cust_ids = [r['ShipToID'] for r in cust_rows]
    coords = {r['FacilityID']: (_num(r['XCoordinate']), _num(r['YCoordinate'])) for r in fac_rows}
    coords.update({r['ShipToID']: (_num(r['XCoordinate']), _num(r['YCoordinate'])) for r in cust_rows})
    veh = mine('VehicleMaster')[0]
    Q2 = _num(veh['VehicleCapacity']) if q2 is None else float(q2)
    F2 = _num(veh['FixedVehicleCost']) if f2 is None else float(f2)

    samples = {}
    means = {}
    for r in mine('Demand'):
        j = r['ShipToID']
        if j not in cust_ids:
            continue
        t = int(r['Period'])
        means[j, t] = _num(r['MeanDemand'])
        col = next(k for k in r if k.startswith('DemandSamples'))
        samples[j, t] = [float(x) for x in str(r[col]).split()]
        if len(samples[j, t]) != n_samples:
            raise SystemExit(f'{j} period {t}: expected {n_samples} samples, got {len(samples[j, t])}')

    if sample_indices:
        chosen = [int(x) for x in sample_indices]
    else:
        chosen = random.Random(seed).sample(range(1, n_samples + 1), n_samples)
    picked = []
    rejected = []
    for idx in chosen:
        if not 1 <= idx <= n_samples:
            raise SystemExit(f'sample index {idx} outside 1..{n_samples}')
        too_big = [(j, t) for j in cust_ids for t in range(1, T + 1)
                   if samples[j, t][idx - 1] > Q2 + 1e-9]
        if too_big:
            if sample_indices and not skip_oversize:
                raise SystemExit(f'sample {idx}: demand above Q2={Q2} at {too_big[:3]} '
                                 '(E2 is no-split); use --skip-oversize or other indices')
            rejected.append(idx)
            continue
        picked.append(idx)
        if not sample_indices and len(picked) == scenarios:
            break
    if sample_indices:
        scenarios = len(picked)
    else:
        picked.sort()
    if len(picked) < scenarios or not picked:
        raise SystemExit(f'only {len(picked)} admissible samples (demand <= Q2)')
    prob = 1.0 / len(picked)

    routing = {}
    for r in mine('RoutingCost'):
        t = int(r['Period'])
        if t > T:
            continue
        dest = str(r['DestinationNodeOrder']).split()
        vals = [float(x) for x in str(r['RoutingCostRow']).split()]
        if len(dest) != len(vals):
            raise SystemExit(f'RoutingCost row length mismatch ({r["FromNode"]}, period {t})')
        routing[t, r['FromNode']] = dict(zip(dest, vals))
    nodes = dp_ids + cust_ids
    matrices = []
    for t in range(1, T + 1):
        mat = []
        for a in nodes:
            row = routing.get((t, a))
            if row is None:
                raise SystemExit(f'RoutingCost missing row {a} period {t}')
            mat.append([0.0 if a == b else _r(row[b]) for b in nodes])
        matrices.append({'period': t, 'nodes': nodes, 'matrix': mat})

    transfers = {}
    for r in mine('TransferCost'):
        t = int(r['Period'])
        if r['FromWP'] in wp_ids and r['ToDP'] in dp_ids and t <= T:
            item = transfers.setdefault((r['FromWP'], r['ToDP']), {
                'from_wp': r['FromWP'], 'to_dp': r['ToDP'],
                'Q1_truck_capacity': _num(r['TruckloadCapacity']), 'C1_truck_cost': [],
                'euclidean_km': _r(math.dist(coords[r['FromWP']], coords[r['ToDP']]), 3)})
            item['C1_truck_cost'].append((t, _num(r['TransferCost'])))
    for item in transfers.values():
        item['C1_truck_cost'] = [c for _, c in sorted(item['C1_truck_cost'])]

    xs = [it['euclidean_km'] for it in transfers.values() for _ in it['C1_truck_cost']]
    ys = [c for it in transfers.values() for c in it['C1_truck_cost']]
    fit = None
    if len(xs) >= 2 and max(xs) > min(xs):
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
        fit = {'intercept': my - slope * mx, 'slope_per_oneway_km': slope, 'links': len(transfers)}
    if calibrate_e1:
        if fit is None:
            raise SystemExit('cannot calibrate E1 rates: fewer than two distinct WP-DP distances')
        f1, c1 = round(fit['intercept'], 3), round(fit['slope_per_oneway_km'] / 2, 4)

    facilities = []
    for fid in wp_ids + dp_ids:
        r = fac_info[fid]
        facilities.append({
            'facility_id': fid, 'facility_type': r['FacilityType'],
            'x': coords[fid][0], 'y': coords[fid][1], 'capacity': _num(r['Capacity']),
            'opening_cost': [costs[fid, t][0] for t in range(1, T + 1)],
            'operating_cost': [costs[fid, t][1] for t in range(1, T + 1)],
            'closing_cost': [costs[fid, t][2] for t in range(1, T + 1)]})
    customers_json = [{'customer_id': j, 'x': coords[j][0], 'y': coords[j][1],
                       'mean_demand': [means[j, t] for t in range(1, T + 1)]} for j in cust_ids]
    scen_json = []
    for idx in picked:
        per = []
        for t in range(1, T + 1):
            dem = {j: samples[j, t][idx - 1] for j in cust_ids}
            per.append({'period': t, 'total_demand': _r(sum(dem.values())), 'demand': dem})
        scen_json.append({'scenario_id': f'SAA_{idx}', 'probability': prob,
                          'source_sample_index_1_based': idx, 'periods': per})
    label = f'{T}-{nW}/{nD}/{nC}-{len(picked)}'
    data = {
        'metadata': {
            'instance_class': 'ben_workbook_subset',
            'problem': 'Capstone Bi-Objective 2E-SM-CLRP with load-dependent CO2 (WS-LBBD)',
            'paper_size_label': label, 'configuration': config,
            'instance_id': f'{instance}_{config}_{label}', 'ben_instance': instance,
            'source_file': m['SourceFile'], 'source_workbook': book.path.name,
            'source_workbook_sha256': hashlib.sha256(book.path.read_bytes()).hexdigest(),
            'planning_periods': T, 'wp_count': nW, 'dp_count': nD, 'customer_count': nC,
            'saa_N': len(picked), 'selected_scenario_ids': [f'SAA_{i}' for i in picked],
            'sample_selection': ('explicit indices' if sample_indices else f'random seed {seed}'),
            'rejected_samples_demand_above_Q2': rejected,
            'selection_rule': (f'First {T} periods, first {nW} WPs, first {nD} DPs, first {nC} '
                               'customers; scenarios are original Ben demand samples'),
            'derivation': ('BEN_ORIGINAL_SIZE' if (T, nW, nD, nC) == (T_all, W_all, D_all, C_all)
                           else 'DERIVED_SUBSET_NOT_OFFICIAL_BEN_INSTANCE'),
            'e1_cost_fit_from_ben_C1_truck_cost': fit,
        },
        'second_echelon_vehicle_parameters': {'LBV': int(_num(veh['NumberOfVehicles'])),
                                              'Q2': Q2, 'CPV2': F2},
        'weighted_sum': {'w_C': float(w_c), 'w_E': float(w_e)},
        'co2_load_dependent': {**CO2, 'model': 'CO2 = d*(alpha + beta*q)', 'beta_input_basis': 'tonne'},
        'facilities': facilities,
        'transfers': list(transfers.values()),
        'customers': customers_json,
        'scenarios': scen_json,
        'routing_e2_by_period': matrices,
        'vehicle_capacities': {'Q1_uniform_kg': float(q1), 'Q2_kg': Q2},
        'transport_rates': {
            'E1_money_per_km_by_period': [float(c1)] * T,
            'E1_fixed_dispatch_per_trip_by_period': [float(f1)] * T,
            'E2_fixed_dispatch_per_trip_by_period': [float(F2)] * T,
            'E1_rate_status': (('APPROX_CALIBRATED_FROM_THIS_INSTANCE_C1_TRUCK_COST' if calibrate_e1
                                else 'APPROX_CALIBRATED_FROM_BEN_C1_TRUCK_COST')
                               + '_NOT_BEN_LT_HT_COST_RATIOS'),
            'calibration_note': (('F1 = intercept, c1 = slope/2 of a linear fit of Ben C1_truck_cost '
                                  'vs one-way km' if calibrate_e1 else
                                  'Ben C1_truck_cost ~= 626 + 6.70*one-way km: F1=626, c1=3.35 per route km')
                                 + '. Approximate calibration only: it does not reproduce Ben\'s '
                                   'LT/HT cost ratios.'),
        },
        'experimental_model_policy': {
            'Q1_status': 'CAPSTONE_HOMOGENEOUS_PROVISIONAL_FROM_BEN_RANGE_LOWER_EDGE',
            'E1_vehicle_fixed_charge': f'F1_{f1:g}_PER_EXECUTED_E1_TRIP',
            'E2_vehicle_fixed_charge': f'F2_{F2:g}_PER_EXECUTED_E2_TRIP_BEN_CPV2',
            'vehicle_count': 'UNLIMITED_FLEET_CONCEPTUAL'},
    }
    return data


def default_name(data):
    md = data['metadata']
    cfg = '' if md['configuration'] == 'LT' else '_' + md['configuration']
    return (f"instance_{md['planning_periods']}_{md['wp_count']}_{md['dp_count']}_"
            f"{md['customer_count']}_{md['saa_N']}{cfg}.json")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--workbook', type=Path, default=DEFAULT_WORKBOOK)
    ap.add_argument('--list', action='store_true', help='List Ben instances in the workbook')
    ap.add_argument('--instance', help='Ben InstanceID, e.g. R4_5-4-12-20')
    ap.add_argument('--config', default='LT', help='Ben configuration: LT, HT, LC, NVT, I2')
    ap.add_argument('--periods', type=int); ap.add_argument('--wps', type=int)
    ap.add_argument('--dps', type=int); ap.add_argument('--customers', type=int)
    ap.add_argument('--scenarios', type=int, default=3)
    ap.add_argument('--sample-indices', help='Comma-separated 1-based Ben sample indices')
    ap.add_argument('--seed', type=int, default=2026)
    ap.add_argument('--skip-oversize', action='store_true',
                    help='Skip samples with a customer demand above Q2 instead of failing')
    ap.add_argument('--q1', type=float, default=150.); ap.add_argument('--f1', type=float, default=626.)
    ap.add_argument('--c1', type=float, default=3.35)
    ap.add_argument('--f2', type=float, help='E2 fixed cost per trip (default: Ben FixedVehicleCost)')
    ap.add_argument('--q2', type=float, help='E2 capacity (default: Ben VehicleCapacity)')
    ap.add_argument('--w-c', type=float, default=1.); ap.add_argument('--w-e', type=float, default=100.)
    ap.add_argument('--calibrate-e1', action='store_true',
                    help='Fit F1/c1 to this instance\'s C1_truck_cost instead of 626/3.35')
    ap.add_argument('--output', type=Path)
    a = ap.parse_args(argv)
    book = Workbook(a.workbook)
    if a.list:
        print('InstanceID      Config  T WP DP  C samples')
        for inst, cfg, T, W, D, C, n, _ in list_instances(book):
            print(f'{inst:15s} {cfg:6s} {T:2d} {W:2d} {D:2d} {C:3d} {n}')
        return 0
    if not a.instance:
        ap.error('--instance is required (see --list)')
    data = build(book, instance=a.instance, config=a.config, periods=a.periods, wps=a.wps,
                 dps=a.dps, customers=a.customers, scenarios=a.scenarios,
                 sample_indices=a.sample_indices.split(',') if a.sample_indices else None,
                 seed=a.seed, q1=a.q1, f1=a.f1, c1=a.c1, f2=a.f2, q2=a.q2, w_c=a.w_c, w_e=a.w_e,
                 calibrate_e1=a.calibrate_e1, skip_oversize=a.skip_oversize)
    out = a.output or (ROOT / 'instances' / default_name(data))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    md = data['metadata']
    print(json.dumps({'written': str(out), 'label': md['paper_size_label'],
                      'scenarios': md['selected_scenario_ids'],
                      'e1_fit': md['e1_cost_fit_from_ben_C1_truck_cost']}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
