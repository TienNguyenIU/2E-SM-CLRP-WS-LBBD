#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any


def positive(x: Any, name: str, *, allow_zero: bool = False) -> float:
    try:
        v = float(x)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{name}: nonnumeric") from exc
    if not math.isfinite(v) or (v < 0 if allow_zero else v <= 0):
        raise ValueError(f"{name}: expected finite {'nonnegative' if allow_zero else 'positive'} number, got {x}")
    return v


@dataclass(frozen=True)
class Instance:
    source: Path
    source_sha256: str
    name: str
    periods: tuple[int, ...]
    scenarios: tuple[str, ...]
    probabilities: dict[str, float]
    wps: tuple[str, ...]
    dps: tuple[str, ...]
    customers: tuple[str, ...]
    coords: dict[str, tuple[float, float]]
    facilities: dict[str, dict]
    demand: dict[tuple[int, str, str], float]
    money2: dict[int, dict[tuple[str, str], float]]
    w_c: float
    w_e: float
    a1: float
    b1: float
    a2: float
    b2: float
    beta_basis: str
    q1: float
    q2: float
    e1_rates: dict[int, float]
    rate_status: str
    open_pattern: dict[str, tuple[str, ...]] | None
    warnings: tuple[str, ...]
    e1_dispatch: dict[int, float] = field(default_factory=dict)
    e2_dispatch: dict[int, float] = field(default_factory=dict)

    def f1(self, t: int) -> float:
        return float(self.e1_dispatch.get(t, 0.0))

    def f2(self, t: int) -> float:
        return float(self.e2_dispatch.get(t, 0.0))

    def distance(self, i: str, j: str) -> float:
        xi, yi = self.coords[i]
        xj, yj = self.coords[j]
        return math.hypot(xi - xj, yi - yj)

    def cap(self, fac: str) -> float:
        return float(self.facilities[fac]["capacity"])

    def facility_cost(self, fac: str, event: str, t: int) -> float:
        idx = self.periods.index(t)
        vals = self.facilities[fac][event + "_cost"]
        if len(vals) != len(self.periods):
            raise ValueError(f"{fac} {event}_cost missing period")
        return float(vals[idx])

    def total_demand(self, t: int, s: str) -> float:
        return sum(self.demand[t, s, j] for j in self.customers)

    def audit_metadata(self) -> dict:
        return {
            "source": str(self.source), "source_sha256": self.source_sha256,
            "instance": self.name, "T": len(self.periods), "S": len(self.scenarios),
            "WP": len(self.wps), "DP": len(self.dps), "J": len(self.customers),
            "weights": {"w_C": self.w_c, "w_E": self.w_e},
            "Q1_homogeneous": self.q1, "Q2": self.q2,
            "beta_basis_input": self.beta_basis, "beta_per_kg": {"E1": self.b1, "E2": self.b2},
            "E1_money_per_km_by_period": self.e1_rates,
            "E1_fixed_dispatch_per_trip_by_period": self.e1_dispatch,
            "E2_fixed_dispatch_per_trip_by_period": self.e2_dispatch,
            "E1_rate_status": self.rate_status, "warnings": list(self.warnings),
        }


def read_instance(
    path: str | Path, *,
    e1_rate: float | None = None,
    q1: float | None = None,
    beta_basis: str | None = None,
    w_e: float | None = None,
    period_limit: int | None = None,
    scenario_limit: int | None = None,
) -> Instance:
    path = Path(path).resolve()
    raw = path.read_bytes()
    d = json.loads(raw.decode("utf-8"))
    md = d.get("metadata", {})
    full_t = int(md.get("planning_periods", len(d.get("routing_e2_by_period", []))))
    if full_t <= 0:
        raise ValueError("No periods")
    t_all = tuple(range(1, full_t + 1))
    if period_limit is not None and not (1 <= period_limit <= full_t):
        raise ValueError("period-limit outside available periods")
    periods = t_all[:period_limit]

    ss = d["scenarios"]
    if scenario_limit is not None and not (1 <= scenario_limit <= len(ss)):
        raise ValueError("scenario-limit outside available scenarios")
    ss = ss[:scenario_limit]
    names = tuple(str(x["scenario_id"]) for x in ss)
    if len(set(names)) != len(names):
        raise ValueError("Duplicate scenario IDs")
    probs = {str(x["scenario_id"]): positive(x["probability"], "scenario probability") for x in ss}
    p_sum = sum(probs.values())
    if scenario_limit is not None:
        probs = {k: v / p_sum for k, v in probs.items()}
    elif abs(p_sum - 1.0) > 1e-6:
        raise ValueError(f"Scenario probabilities sum to {p_sum}, not 1")

    facilities: dict[str, dict] = {}
    coords: dict[str, tuple[float, float]] = {}
    wps, dps = [], []
    for f in d["facilities"]:
        name = str(f["facility_id"])
        if name in facilities:
            raise ValueError(f"Duplicate facility {name}")
        typ = f["facility_type"]
        if typ not in ("WP", "DP"):
            raise ValueError(f"Unknown facility_type {typ}")
        (wps if typ == "WP" else dps).append(name)
        ff = dict(f)
        ff["capacity"] = positive(f["capacity"], f"facility {name} capacity")
        for event in ("opening", "operating", "closing"):
            vals = ff.get(event + "_cost")
            if not isinstance(vals, list) or len(vals) < full_t:
                raise ValueError(f"Missing full {event} cost array for {name}")
            for v in vals:
                if not isinstance(v, (int, float)) or not math.isfinite(v):
                    raise ValueError(f"Nonfinite {name} {event} cost")
        facilities[name] = ff
        coords[name] = (float(f["x"]), float(f["y"]))
    customers = []
    for c in d["customers"]:
        j = str(c["customer_id"])
        if j in coords:
            raise ValueError(f"Duplicate node {j}")
        customers.append(j)
        coords[j] = (float(c["x"]), float(c["y"]))
    if not wps or not dps or not customers:
        raise ValueError("Need WP/DP/customers")
    if not all(math.isfinite(z) for xy in coords.values() for z in xy):
        raise ValueError("Nonfinite coordinate")
    dem = {}
    for scen in ss:
        s = scen["scenario_id"]
        ps = {int(p["period"]): p for p in scen["periods"]}
        for t in periods:
            if t not in ps:
                raise ValueError(f"Scenario {s} missing period {t}")
            dv = ps[t]["demand"]
            if set(dv) != set(customers):
                raise ValueError(f"Scenario {s} period {t} customer demand keys mismatch")
            for j in customers:
                dem[t, s, j] = positive(dv[j], f"demand {t}/{s}/{j}", allow_zero=True)

    mats = {int(x["period"]): x for x in d["routing_e2_by_period"]}
    money2 = {}
    required_nodes = set(dps + customers)
    for t in periods:
        if t not in mats:
            raise ValueError(f"Missing E2 matrix period {t}")
        block = mats[t]
        nodes = [str(x) for x in block["nodes"]]
        if set(nodes) != required_nodes or len(nodes) != len(required_nodes):
            raise ValueError(f"Period {t}: E2 matrix nodes mismatch")
        idx = {node: n for n, node in enumerate(nodes)}
        mat = block["matrix"]
        if len(mat) != len(nodes) or any(len(row) != len(nodes) for row in mat):
            raise ValueError("E2 money matrix dimensions mismatch")
        money2[t] = {}
        for a in nodes:
            for b in nodes:
                if a != b:
                    money2[t][a, b] = positive(mat[idx[a]][idx[b]], f"money E2 {t} {a}->{b}", allow_zero=True)

    ws = d["weighted_sum"]
    wc = positive(ws["w_C"], "w_C", allow_zero=True)
    we = positive(ws["w_E"] if w_e is None else w_e, "w_E", allow_zero=True)
    ec = d["co2_load_dependent"]
    inferred = (ec.get("beta_input_basis") or md.get("units", {}).get("co2_beta_source"))
    if beta_basis is None:
        if inferred is None:
            raise ValueError("E1/E2 beta units missing: supply --beta-basis tonne or kg explicitly")
        bb = str(inferred).lower()
        basis = "tonne" if "tonne" in bb or "ton" in bb else "kg" if "kg" in bb else None
        if basis is None:
            raise ValueError(f"Unrecognized beta basis {inferred!r}")
    else:
        basis = beta_basis
        if basis not in ("tonne", "kg"):
            raise ValueError("beta basis must be tonne|kg")
    beta_divisor = 1000.0 if basis == "tonne" else 1.0
    a1 = positive(ec["E1"]["alpha"], "alpha E1", allow_zero=True)
    a2 = positive(ec["E2"]["alpha"], "alpha E2", allow_zero=True)
    b1 = positive(ec["E1"]["beta"], "beta E1", allow_zero=True) / beta_divisor
    b2 = positive(ec["E2"]["beta"], "beta E2", allow_zero=True) / beta_divisor
    v = d.get("vehicle_capacities") or {}
    given_q1 = v.get("Q1_uniform_kg")
    if q1 is not None:
        Q1 = positive(q1, "Q1")
    elif given_q1 is not None:
        Q1 = positive(given_q1, "Q1_uniform_kg")
    else:
        possible = {float(x["Q1_truck_capacity"]) for x in d.get("transfers", [])}
        if len(possible) != 1:
            raise ValueError(
                "Frozen model requires homogeneous Q1, but transfer table is heterogeneous. "
                "Explicit --q1 is required; do not silently use min/max."
            )
        Q1 = positive(next(iter(possible)), "Q1")
    Q2 = positive(v.get("Q2_kg", d["second_echelon_vehicle_parameters"]["Q2"]), "Q2")

    rates = d.get("transport_rates") or {}
    if e1_rate is not None:
        rt = {t: positive(e1_rate, "E1 monetary rate", allow_zero=True) for t in periods}
        rate_status = "CLI_EXPLICIT_PROVISIONAL_UNLESS_USER_CERTIFIES"
    elif isinstance(rates.get("E1_money_per_km_by_period"), list):
        xs = rates["E1_money_per_km_by_period"]
        if len(xs) < full_t:
            raise ValueError("E1_money_per_km_by_period too short")
        rt = {t: positive(xs[t - 1], "E1 monetary rate", allow_zero=True) for t in periods}
        rate_status = str(rates.get("E1_rate_status") or "INPUT_UNVERIFIED")
    elif rates.get("E1_money_per_km") is not None:
        rt = {t: positive(rates["E1_money_per_km"], "E1 monetary rate", allow_zero=True) for t in periods}
        rate_status = str(rates.get("E1_rate_status") or "INPUT_UNVERIFIED")
    else:
        raise ValueError("E1 distance monetary rate absent: use --e1-rate explicitly (C1_truck_cost is not c1/km)")

    def dispatch(key: str, label: str) -> dict[int, float]:
        xs = rates.get(key)
        if xs is None:
            return {t: 0.0 for t in periods}
        if not isinstance(xs, list) or len(xs) < full_t:
            raise ValueError(f"{key} must list one value per period")
        return {t: positive(xs[t - 1], label, allow_zero=True) for t in periods}

    f1 = dispatch("E1_fixed_dispatch_per_trip_by_period", "E1 fixed dispatch cost")
    f2 = dispatch("E2_fixed_dispatch_per_trip_by_period", "E2 fixed dispatch cost")

    op = d.get("open_pattern")
    open_pattern = None
    if op is not None:
        open_pattern = {
            "wps": tuple(str(x) for x in op.get("wps", wps)),
            "dps": tuple(str(x) for x in op.get("dps", dps)),
        }
        if not set(open_pattern["wps"]).issubset(wps) or not set(open_pattern["dps"]).issubset(dps):
            raise ValueError("open_pattern not subset of facilities")

    warnings = []
    if abs(we - 100.0) > 1e-8:
        warnings.append(f"w_E={we} differs from frozen tiny reference weight 100; input/CLI value preserved")
    if rate_status != "FINAL_OFFICIAL":
        warnings.append("E1 rate unfinalized; this benchmark is a parameterized experiment")
    if md.get("derivation", "").startswith("DERIVED_"):
        warnings.append("DERIVED_SUBSET_NOT_OFFICIAL_BEN_INSTANCE")
    if period_limit is not None or scenario_limit is not None:
        warnings.append("TRUNCATED_DATA_DIAGNOSTIC_NOT_FULL_CANONICAL_MODEL")
    if q1 is not None:
        warnings.append("Q1 supplied by CLI; source transfer Q1 values may differ")
    if beta_basis is not None:
        warnings.append("beta input basis set by CLI override")

    for (t, s, j), vj in dem.items():
        if vj > Q2 + 1e-8:
            raise ValueError(f"E2 no-split demand {vj} > Q2={Q2}: customer {j}, period {t}, scenario {s}")
    return Instance(
        source=path, source_sha256=hashlib.sha256(raw).hexdigest(),
        name=str(md.get("instance_id") or path.stem), periods=periods, scenarios=names,
        probabilities=probs, wps=tuple(wps), dps=tuple(dps), customers=tuple(customers),
        coords=coords, facilities=facilities, demand=dem, money2=money2,
        w_c=wc, w_e=we, a1=a1, b1=b1, a2=a2, b2=b2, beta_basis=basis,
        q1=Q1, q2=Q2, e1_rates=rt, rate_status=rate_status,
        open_pattern=open_pattern, warnings=tuple(warnings),
        e1_dispatch=f1, e2_dispatch=f2,
    )


SP_AUDIT_TOL=1e-5

def audit_sp(I,t,s,open_wps,open_dps,E1,E2):
    er=[]
    def bad(m):
        if len(er)<60:er.append(m)
    ows,ods=set(open_wps),set(open_dps)
    if not ows or not ods:bad('EMPTY_OPEN_SET')
    if not ows.issubset(I.wps) or not ods.issubset(I.dps):bad('UNKNOWN_FACILITY')
    wpout={w:0. for w in I.wps};dpin={d:0. for d in I.dps};dpout={d:0. for d in I.dps};seen={j:0 for j in I.customers}
    m1=m2=c1=c2=0.0
    for n,r in enumerate(E1):
        w=r.get('wp');path=r.get('path',[]);qs=r.get('deliveries',{})
        if w not in ows or len(path)<3 or path[0]!=w or path[-1]!=w or len(set(path[1:-1]))!=len(path)-2 or any(d not in ods for d in path[1:-1]):
            bad(f'E1_PATH_INVALID_{n}');continue
        if any(d not in path[1:-1] for d in qs):bad(f'E1_Q_OUTSIDE_ROUTE_{n}');continue
        if any(not isinstance(v,(int,float)) or not math.isfinite(v) or v < -SP_AUDIT_TOL for v in qs.values()):bad(f'E1_Q_INVALID_{n}');continue
        initial=sum(qs.values())
        if initial>I.q1+SP_AUDIT_TOL:bad(f'E1_CAPACITY_{n}')
        m1+=I.f1(t)  # one fixed dispatch charge per executed E1 trip
        wpout[w]+=initial
        for d,v in qs.items():dpin[d]+=v
        rem=initial
        for u,v in zip(path,path[1:]):
            dist=I.distance(u,v);m1+=I.e1_rates[t]*dist;c1+=dist*(I.a1+I.b1*rem)
            if v in qs:rem-=qs[v]
        if abs(rem)>SP_AUDIT_TOL:bad(f'E1_REMAINING_LOAD_{n}')
    for n,r in enumerate(E2):
        d=r.get('dp');path=r.get('path',[])
        if d not in ods or len(path)<3 or path[0]!=d or path[-1]!=d or len(set(path[1:-1]))!=len(path)-2 or any(j not in I.customers for j in path[1:-1]):
            bad(f'E2_PATH_INVALID_{n}');continue
        custs=path[1:-1]
        for j in custs:seen[j]+=1
        load=sum(I.demand[t,s,j] for j in custs)
        if load>I.q2+SP_AUDIT_TOL:bad(f'E2_CAPACITY_{n}')
        m2+=I.f2(t)  # one fixed dispatch charge per executed E2 trip
        dpout[d]+=load;rem=load
        for u,v in zip(path,path[1:]):
            m2+=I.money2[t][u,v]; c2+=I.distance(u,v)*(I.a2+I.b2*rem)
            if v in I.customers:rem-=I.demand[t,s,v]
        if abs(rem)>SP_AUDIT_TOL:bad(f'E2_REMAINING_LOAD_{n}')
    for j,v in seen.items():
        if v!=1:bad(f'COVER_{j}_{v}')
    for w,v in wpout.items():
        if v>I.cap(w)*(w in ows)+SP_AUDIT_TOL:bad(f'WP_CAPACITY_{w}')
    for d in I.dps:
        if dpout[d]>I.cap(d)*(d in ods)+SP_AUDIT_TOL:bad(f'DP_CAPACITY_{d}')
        if abs(dpin[d]-dpout[d])>SP_AUDIT_TOL:bad(f'C1_{d}')
    objective=I.w_c*(m1+m2)+I.w_e*(c1+c2)
    return {'valid':not er,'errors':er,'objective':objective,'components':{'E1money':m1,'E2money':m2,'E1CO2':c1,'E2CO2':c2},'period':t,'scenario':s}


def audit_global_solution(I, design, plans, *, freeze=False):
    errors = []
    facilities = I.wps + I.dps
    expected_pairs = {f'{t}|{s}' for t in I.periods for s in I.scenarios}
    if set(design) != set(I.periods):
        errors.append('DESIGN_PERIODS_MISMATCH')
    if set(plans) != expected_pairs:
        errors.append('ROUTE_BLOCKS_MISMATCH')
    for t in I.periods:
        state = design.get(t, {})
        if set(state) != set(facilities) or any(v not in (0, 1) for v in state.values()):
            errors.append(f'DESIGN_INVALID_{t}')
    if errors:
        return {'valid': False, 'errors': errors, 'objective': None}
    facility_money = 0.
    for f in facilities:
        previous = openings = closings = 0
        for t in I.periods:
            now = int(design[t][f]); up = int(now and not previous); down = int(previous and not now)
            openings += up; closings += down
            facility_money += (I.facility_cost(f, 'opening', t) * up
                               + I.facility_cost(f, 'operating', t) * now
                               + I.facility_cost(f, 'closing', t) * down)
            previous = now
            if freeze and (not I.open_pattern or now != int(f in I.open_pattern['wps' if f in I.wps else 'dps'])):
                errors.append(f'FROZEN_DESIGN_{t}_{f}')
        if openings > 1 or closings > 1:
            errors.append(f'FACILITY_TRANSITIONS_{f}')
    components = dict(FacilityMoney=facility_money, E1money=0., E2money=0., E1CO2=0., E2CO2=0.)
    blocks = {}
    for t in I.periods:
        wps = [w for w in I.wps if design[t][w]]
        dps = [d for d in I.dps if design[t][d]]
        peak = max(I.total_demand(t, s) for s in I.scenarios)
        for name, active in (('WP', wps), ('DP', dps)):
            if not active or sum(I.cap(f) for f in active) < peak - SP_AUDIT_TOL:
                errors.append(f'STAGE1_{name}_CAPACITY_{t}')
        for s in I.scenarios:
            key = f'{t}|{s}'; plan = plans[key]
            try:
                a = audit_sp(I, t, s, wps, dps, plan['E1'], plan['E2'])
                blocks[key] = a
                if not a['valid']:
                    errors.append(f'BLOCK_{key}: {a["errors"]}')
                value = plan.get('objective')
                if value is None or not math.isfinite(value) or abs(value - a['objective']) > max(1e-3, 1e-6 * abs(value)):
                    errors.append(f'BLOCK_OBJECTIVE_{key}')
                for name, value in a['components'].items():
                    components[name] += I.probabilities[s] * value
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                errors.append(f'BLOCK_INVALID_{key}: {exc}')
    components['total_cost'] = sum(components[k] for k in ('FacilityMoney', 'E1money', 'E2money'))
    components['total_co2'] = components['E1CO2'] + components['E2CO2']
    objective = I.w_c * components['total_cost'] + I.w_e * components['total_co2']
    if not math.isfinite(objective):
        errors.append('NONFINITE_OBJECTIVE')
    return {'valid': not errors, 'errors': errors, 'objective': objective,
            'components': components, 'blocks': blocks}
