from __future__ import annotations

import argparse
import csv
import json
import math
import os
import platform
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


from source.baseline_contract import read_instance, audit_sp, audit_global_solution, SP_AUDIT_TOL
from source.ws_runtime import Heartbeat, claim_run_dir, source_environment, utc_now
from source.persistence import RunPersistence, candidate_audit, finite_bound, gap_value

MODEL_NAME = 'CAPSTONE_FULL_MILP_BENCHMARK_V1'
RUNNER = 'full_milp.py WS_READY: standalone, audited live persistence, sequential execution'


def memory_gb():
    try:
        import psutil  # optional
        vm = psutil.virtual_memory()
        return vm.total / 2 ** 30, vm.available / 2 ** 30
    except Exception:
        pass
    if sys.platform == 'win32':
        import ctypes

        class _MemStatus(ctypes.Structure):
            _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                        ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                        ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                        ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                        ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]

        st = _MemStatus()
        st.dwLength = ctypes.sizeof(_MemStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return st.ullTotalPhys / 2 ** 30, st.ullAvailPhys / 2 ** 30
        return None, None
    try:
        info = {}
        with open('/proc/meminfo', encoding='ascii') as fh:
            for line in fh:
                key, value = line.split(':', 1)
                info[key] = float(value.split()[0]) / 2 ** 20      # kB -> GiB
        return info.get('MemTotal'), info.get('MemAvailable')
    except Exception:
        return None, None


def free_disk_gb(path):
    return shutil.disk_usage(path).free / 2 ** 30


def remove_own_dir(path, attempts=6):
    path = Path(path)
    for k in range(attempts):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return True
        time.sleep(0.25 * 2 ** k)
    print(f'[NODEFILES] could not remove {path}; delete it by hand', flush=True)
    return False


def auto_threads(threads):
    if threads:
        return int(threads)
    return max(1, (os.cpu_count() or 1) - 2)


def memory_plan(node_file_start=None, soft_mem_limit=None, min_free_ram_gb=None):
    total, avail = memory_gb()
    if node_file_start is None:
        node_file_start = max(0.5, 0.6 * avail) if avail else 0.5
    if soft_mem_limit is None:
        soft_mem_limit = max(1.0, 0.8 * avail) if avail else 0.
    if min_free_ram_gb is None:
        min_free_ram_gb = max(1.0, 0.02 * total) if total else 1.0
    return {'ram_total_gb': round(total, 2) if total else None,
            'ram_available_at_start_gb': round(avail, 2) if avail else None,
            'node_file_start_gb': round(float(node_file_start), 2),
            'soft_mem_limit_gb': round(float(soft_mem_limit), 2),
            'min_free_ram_gb': round(float(min_free_ram_gb), 2)}


def e1_slot_bound(I, w, t, s):
    load = min(I.cap(w), I.total_demand(t, s))
    return int(math.floor(load / I.q1 + 1e-9)) + len(I.dps)


def build(I, *, e1_slots=None, symmetry=True, only=None, configure=None, check=None):
    import gurobipy as gp
    from gurobipy import GRB

    m = gp.Model(MODEL_NAME)
    if configure: configure(m)
    W, D, J, T, S = list(I.wps), list(I.dps), list(I.customers), list(I.periods), list(I.scenarios)
    F = W + D
    H = {'y': {}, 'e1': {}, 'e2': {}, 'slots': {}}

    y = m.addVars(F, T, vtype=GRB.BINARY, name='y')
    up = m.addVars(F, T, vtype=GRB.BINARY, name='open')
    dn = m.addVars(F, T, vtype=GRB.BINARY, name='close')
    stage1 = gp.LinExpr()
    for f in F:
        for k, t in enumerate(T):
            prev = y[f, T[k - 1]] if k else 0
            m.addConstr(y[f, t] == prev + up[f, t] - dn[f, t], name=f'state[{f},{t}]')
            m.addConstr(up[f, t] + dn[f, t] <= 1, name=f'one_change[{f},{t}]')
            stage1 += (I.facility_cost(f, 'opening', t) * up[f, t]
                       + I.facility_cost(f, 'operating', t) * y[f, t]
                       + I.facility_cost(f, 'closing', t) * dn[f, t])
        m.addConstr(gp.quicksum(up[f, t] for t in T) <= 1, name=f'open_once[{f}]')
        m.addConstr(gp.quicksum(dn[f, t] for t in T) <= 1, name=f'close_once[{f}]')
    for t in T:
        peak = max(I.total_demand(t, s) for s in S)
        m.addConstr(gp.quicksum(y[w, t] for w in W) >= 1, name=f'one_wp[{t}]')
        m.addConstr(gp.quicksum(y[d, t] for d in D) >= 1, name=f'one_dp[{t}]')
        m.addConstr(gp.quicksum(I.cap(w) * y[w, t] for w in W) >= peak, name=f'wp_screen[{t}]')
        m.addConstr(gp.quicksum(I.cap(d) * y[d, t] for d in D) >= peak, name=f'dp_screen[{t}]')
    H['y'] = y
    H['stage1'] = stage1

    money = gp.LinExpr()     # probability-weighted money of stage 2 (w_C applied at the end)
    co2 = gp.LinExpr()       # probability-weighted kg CO2 (w_E applied at the end)
    for t in T:
        for s in S:
            if only is not None and (t, s) not in only:
                continue
            if check: check()
            p = I.probabilities[s]
            tag = f'{t},{s}'
            dem = {j: float(I.demand[t, s, j]) for j in J}
            if any(v < 0 for v in dem.values()):
                raise ValueError('negative demand')
            zero_demand = any(v <= 1e-12 for v in dem.values())

            a2 = ([(d, d, j) for d in D for j in J]
                  + [(d, i, j) for d in D for i in J for j in J if i != j]
                  + [(d, j, d) for d in D for j in J])
            x2 = m.addVars(a2, vtype=GRB.BINARY, name=f'x2[{tag}]')
            fa2 = [a for a in a2 if a[2] != a[0]]            # arcs into a customer carry load
            f2 = m.addVars(fa2, lb=0., name=f'f2[{tag}]')
            for (d, i, j) in fa2:
                cap_arc = I.q2 if i == d else I.q2 - dem[i]
                m.addConstr(f2[d, i, j] <= cap_arc * x2[d, i, j])
                m.addConstr(f2[d, i, j] >= dem[j] * x2[d, i, j])
            assign = {}
            for d in D:
                for j in J:
                    inc = x2[d, d, j] + gp.quicksum(x2[d, i, j] for i in J if i != j)
                    out = x2[d, j, d] + gp.quicksum(x2[d, j, k] for k in J if k != j)
                    m.addConstr(inc == out, name=f'deg2[{tag},{d},{j}]')
                    m.addConstr(inc <= y[d, t], name=f'open2[{tag},{d},{j}]')
                    fin = f2[d, d, j] + gp.quicksum(f2[d, i, j] for i in J if i != j)
                    fout = gp.quicksum(f2[d, j, k] for k in J if k != j)
                    m.addConstr(fin - fout == dem[j] * inc, name=f'flow2[{tag},{d},{j}]')
                    assign[d, j] = inc
                if zero_demand and len(J) > 1:                # cycles of zero-demand customers
                    u2 = m.addVars(J, lb=1., ub=len(J), name=f'u2[{tag},{d}]')
                    for i in J:
                        for j in J:
                            if i != j:
                                m.addConstr(u2[i] - u2[j] + len(J) * x2[d, i, j] <= len(J) - 1)
            for j in J:
                m.addConstr(gp.quicksum(assign[d, j] for d in D) == 1, name=f'cover[{tag},{j}]')
            e2out = {d: gp.quicksum(f2[d, d, j] for j in J) for d in D}
            for d in D:
                m.addConstr(e2out[d] <= I.cap(d) * y[d, t], name=f'dpcap[{tag},{d}]')
            for (d, i, j) in a2:
                u = d if i == d else i
                v = d if j == d else j
                money += p * I.money2[t][u, v] * x2[d, i, j]
                co2 += p * I.a2 * I.distance(u, v) * x2[d, i, j]
            for (d, i, j) in fa2:
                u = d if i == d else i
                co2 += p * I.b2 * I.distance(u, j) * f2[d, i, j]
            money += p * I.f2(t) * gp.quicksum(x2[d, d, j] for d in D for j in J)
            H['e2'][t, s] = (x2, f2)

            e1in = {d: gp.LinExpr() for d in D}
            for w in W:
                K = e1_slots if e1_slots is not None else e1_slot_bound(I, w, t, s)
                H['slots'][t, s, w] = K
                loads, uses = [], []
                for k in range(K):
                    if check and k % 16 == 0: check()
                    st = f'{tag},{w},{k}'
                    use = m.addVar(vtype=GRB.BINARY, name=f'use1[{st}]')
                    m.addConstr(use <= y[w, t])
                    vis = m.addVars(D, vtype=GRB.BINARY, name=f'vis1[{st}]')
                    q = m.addVars(D, lb=0., ub=I.q1, name=f'q1[{st}]')
                    arcs = ([(w, d) for d in D] + [(d, w) for d in D]
                            + [(a, b) for a in D for b in D if a != b])
                    x = m.addVars(arcs, vtype=GRB.BINARY, name=f'x1[{st}]')
                    farcs = [a for a in arcs if a[1] != w]
                    f = m.addVars(farcs, lb=0., ub=I.q1, name=f'f1[{st}]')
                    m.addConstr(gp.quicksum(x[w, d] for d in D) == use)
                    m.addConstr(gp.quicksum(x[d, w] for d in D) == use)
                    for d in D:
                        inc = x[w, d] + gp.quicksum(x[a, d] for a in D if a != d)
                        out = x[d, w] + gp.quicksum(x[d, b] for b in D if b != d)
                        m.addConstr(inc == vis[d])
                        m.addConstr(out == vis[d])
                        m.addConstr(vis[d] <= y[d, t])
                        m.addConstr(q[d] <= I.q1 * vis[d])
                        fin = f[w, d] + gp.quicksum(f[a, d] for a in D if a != d)
                        fout = gp.quicksum(f[d, b] for b in D if b != d)
                        m.addConstr(fin - fout == q[d])
                        e1in[d] += q[d]
                    for a in farcs:
                        m.addConstr(f[a] <= I.q1 * x[a])
                    load = gp.quicksum(q[d] for d in D)
                    m.addConstr(gp.quicksum(f[w, d] for d in D) == load)
                    m.addConstr(load <= I.q1 * use)
                    if len(D) > 1:                            # one simple cycle through w
                        u1 = m.addVars(D, lb=1., ub=len(D), name=f'u1[{st}]')
                        for a in D:
                            for b in D:
                                if a != b:
                                    m.addConstr(u1[a] - u1[b] + len(D) * x[a, b] <= len(D) - 1)
                    if symmetry and loads:                    # slots ordered by load (valid)
                        m.addConstr(loads[-1] >= load)
                        m.addConstr(uses[-1] >= use)
                    loads.append(load); uses.append(use)
                    for (a, b) in arcs:
                        dist = I.distance(a, b)
                        money += p * I.e1_rates[t] * dist * x[a, b]
                        co2 += p * I.a1 * dist * x[a, b]
                    for (a, b) in farcs:
                        co2 += p * I.b1 * I.distance(a, b) * f[a, b]
                    money += p * I.f1(t) * use
                    H['e1'][t, s, w, k] = (use, x, q)
                m.addConstr(gp.quicksum(loads) <= I.cap(w) * y[w, t], name=f'wpcap[{tag},{w}]')
            for d in D:
                m.addConstr(e1in[d] == e2out[d], name=f'C1[{tag},{d}]')

    m.setObjective(I.w_c * (stage1 + money) + I.w_e * co2, GRB.MINIMIZE)
    m.update()
    return m, H


def stage1_cost_fixed(I, design):
    total = 0.
    for f in list(I.wps) + list(I.dps):
        prev = 0
        for t in I.periods:
            a = int(design[t][f])
            total += (I.facility_cost(f, 'opening', t) * int(a == 1 and prev == 0)
                      + I.facility_cost(f, 'operating', t) * a
                      + I.facility_cost(f, 'closing', t) * int(a == 0 and prev == 1))
            prev = a
    return total


def _walk(succ, start, limit):
    path, node = [start], start
    for _ in range(limit + 1):
        node = succ.get(node)
        if node is None:
            return None
        path.append(node)
        if node == start:
            return path
    return None


def decode(I, H, get=None):
    W, D, J, T = list(I.wps), list(I.dps), list(I.customers), list(I.periods)
    if get is None: get = lambda v: v.X
    y = H['y']
    design = {t: {f: int(get(y[f, t]) > 0.5) for f in W + D} for t in T}
    fs = {str(t): {} for t in T}
    for f in W + D:
        prev = 0
        for t in T:
            a = design[t][f]
            fs[str(t)][f] = {'active': a, 'opening': int(a and not prev), 'closing': int(prev and not a)}
            prev = a
    stage2 = {}
    for (t, s), (x2, _) in H['e2'].items():
        e2 = []
        successors = {d: {} for d in D}
        for (dd, i, j), var in x2.items():
            if get(var) > 0.5:
                successors[dd].setdefault(i, []).append(j)
        for d in D:
            nxt = successors[d]
            for first in nxt.get(d, []):
                path, node = [d, first], first
                for _ in range(len(J) + 1):
                    node = nxt[node][0]
                    path.append(node)
                    if node == d:
                        break
                if path[-1] != d: raise ValueError('E2 route does not return to depot')
                e2.append({'dp': d, 'path': path})
        e1 = []
        for w in W:
            for k in range(H['slots'][t, s, w]):
                use, x, q = H['e1'][t, s, w, k]
                if get(use) < 0.5:
                    continue
                succ = {a: b for (a, b), var in x.items() if get(var) > 0.5}
                path = _walk(succ, w, len(D))
                if path is None:
                    raise RuntimeError(f'E1 trip {t},{s},{w},{k} is not a single cycle')
                deliveries = {d: float(get(q[d])) for d in path[1:-1] if get(q[d]) > 1e-9}
                e1.append({'wp': w, 'path': path, 'deliveries': deliveries})
        stage2[f'T{t}|{s}'] = {'E1': e1, 'E2': e2}
    return design, {'facility_state': fs, 'stage2': stage2}


def _load_design(I, path):
    raw = json.loads(Path(path).read_text(encoding='utf-8'))['facility_design']
    return {t: {f: int(raw[str(t)][f]) for f in list(I.wps) + list(I.dps)} for t in I.periods}


class BuildStopped(RuntimeError):
    pass


def incumbent_variables(H):
    variables = list(H['y'].values())
    for x, _ in H['e2'].values(): variables.extend(x.values())
    for use, x, q in H['e1'].values():
        variables.append(use); variables.extend(x.values()); variables.extend(q.values())
    return variables


def solve(data, out_dir, *, time_limit, threads=None, gap=1e-6, e1_slots=None, symmetry=True, seed=0,
          node_file_start=None, soft_mem_limit=None, node_file_dir=None, min_free_disk_gb=5.,
          min_free_ram_gb=None, fix_design=None, only=None, log_to_console=True,
          numeric_focus=2, feasibility_tol=1e-8, int_feas_tol=1e-8):
    import gurobipy as gp
    from gurobipy import GRB
    from tools.ws_supervise import atomic_json

    started = time.perf_counter()
    out_dir = Path(out_dir).resolve(); claim_run_dir(out_dir)
    shutil.copyfile(Path(data), out_dir/'input_instance.json')
    I = read_instance(out_dir/'input_instance.json')
    threads = auto_threads(threads)
    mem = memory_plan(node_file_start, soft_mem_limit, min_free_ram_gb)
    if not all(math.isfinite(v) and v >= 0 for v in (mem['node_file_start_gb'],mem['soft_mem_limit_gb'],mem['min_free_ram_gb'],min_free_disk_gb)):
        raise ValueError('Invalid resource budget')
    if mem['soft_mem_limit_gb'] and mem['node_file_start_gb'] >= mem['soft_mem_limit_gb']:
        raise ValueError('NodefileStart must be below SoftMemLimit')
    node_parent = Path(node_file_dir).resolve() if node_file_dir else out_dir
    node_parent.mkdir(parents=True, exist_ok=True)
    import uuid
    node_dir = node_parent / ('nodefiles_'+uuid.uuid4().hex); node_dir.mkdir()
    restricted = e1_slots is not None and any(e1_slots < e1_slot_bound(I,w,t,s) for w in I.wps for t in I.periods for s in I.scenarios if only is None or (t,s) in only)
    mode = 'FIXED_BLOCK' if only is not None else 'FIXED_DESIGN' if fix_design else 'RESTRICTED_SLOTS' if restricted else 'FULL_BENCHMARK'
    if only is not None and fix_design is None: raise ValueError('Block solve requires fixed design')
    manifest = {'algorithm':'FULL_MILP_GUROBI','mode':mode,'benchmark_eligible':mode=='FULL_BENCHMARK',
                'data':str(Path(data).resolve()),'data_hash':I.source_sha256,'instance':I.name,
                'T':len(I.periods),'S':len(I.scenarios),'WP':len(I.wps),'DP':len(I.dps),'Customers':len(I.customers),
                'weights':{'w_C':I.w_c,'w_E':I.w_e},'target_gap':gap,'time_limit_seconds':time_limit,
                'environment':source_environment(HERE),'threads':threads,'resources':{**mem,'node_file_dir':str(node_dir)},
                'numeric_focus':numeric_focus,'feasibility_tol':feasibility_tol,'int_feas_tol':int_feas_tol,
                'audit_tolerance':SP_AUDIT_TOL,'seed':seed,'symmetry':symmetry,'e1_slots':e1_slots,
                'fixed_design_from':str(fix_design) if fix_design else None,'freeze':False,
                'pid':os.getpid(),'started_utc':utc_now()}
    atomic_json(out_dir/'manifest.json',manifest)
    record=RunPersistence(out_dir,manifest,started)
    state={'stage':'BUILD'}; stop={}; status='ERROR'; raw_status=None; raw_status_code=None; model_box=[]; H=None
    build_s=None; solve_limit=None; solver_runtime=0.; sol_count=0; raw_obj=None; raw_gap=None; nodes=0; max_mem=None
    size={}; fixed=None; error=None; last=[-1e9]
    beat=Heartbeat(out_dir/'heartbeat.json',lambda:{**state,**record.snapshot()},atomic_json)
    def guard():
        if time.perf_counter()-started >= time_limit: return 'TIME_LIMIT'
        if min(free_disk_gb(node_dir),free_disk_gb(out_dir)) < min_free_disk_gb: return 'LOW_DISK_SPACE'
        avail=memory_gb()[1]
        if avail is not None and avail < mem['min_free_ram_gb']: return 'LOW_MEMORY'
        return None
    def check_build():
        reason=guard()
        if reason: stop.update(reason=reason); raise BuildStopped(reason)
    def configure(m):
        model_box.append(m)
        m.Params.Threads=threads; m.Params.MIPGap=float(gap); m.Params.Seed=int(seed)
        m.Params.NumericFocus=numeric_focus; m.Params.FeasibilityTol=feasibility_tol; m.Params.IntFeasTol=int_feas_tol
        m.Params.NodefileStart=mem['node_file_start_gb']*2**30/1e9
        m.Params.NodefileDir=str(node_dir)
        if mem['soft_mem_limit_gb']>0: m.Params.SoftMemLimit=mem['soft_mem_limit_gb']*2**30/1e9
        m.Params.LogFile=str(out_dir/'gurobi.log')
        if not log_to_console: m.Params.LogToConsole=0
    def accept(get, raw, bound, event):
        design, sol=decode(I,H,get)
        a, plans=candidate_audit(I,design,sol,raw,only=only)
        record.consider(design,plans,sol,a,raw,bound,event)
    def cb(model, where):
        try:
            if where==GRB.Callback.MIP:
                rt=model.cbGet(GRB.Callback.RUNTIME)
                if rt-last[0]>=10.:
                    last[0]=rt
                    record.event(model.cbGet(GRB.Callback.MIP_OBJBND),model.cbGet(GRB.Callback.MIP_OBJBST),
                                 model.cbGet(GRB.Callback.MIP_NODCNT),'MIP',rt,free_disk_gb(node_dir),memory_gb()[1])
                    reason=guard()
                    if reason: stop.update(reason=reason); model.terminate()
            elif where==GRB.Callback.MIPSOL:
                raw=model.cbGet(GRB.Callback.MIPSOL_OBJ)
                bound=model.cbGet(GRB.Callback.MIPSOL_OBJBND)
                record.event(bound,model.cbGet(GRB.Callback.MIPSOL_OBJBST),model.cbGet(GRB.Callback.MIPSOL_NODCNT),
                             'MIPSOL',model.cbGet(GRB.Callback.RUNTIME))
                try:
                    values=model.cbGetSolution(variables)
                    accept(lambda v: values[var_index[id(v)]],raw,bound,'MIPSOL')
                except (KeyError,ValueError,RuntimeError,IndexError) as exc:
                    record.rejected(raw,{'valid':False,'errors':[repr(exc)]},'DECODE_ERROR')
                reason=guard()
                if reason: stop.update(reason=reason); model.terminate()
        except Exception as exc:
            stop.update(reason='CALLBACK_ERROR',detail=repr(exc)); model.terminate()
    beat.start()
    try:
        check_build()
        m,H=build(I,e1_slots=e1_slots,symmetry=symmetry,only=only,configure=configure,check=check_build)
        if fix_design is not None:
            fixed=_load_design(I,fix_design)
            for t in I.periods:
                for f in I.wps+I.dps: m.addConstr(H['y'][f,t]==fixed[t][f],name=f'fix[{f},{t}]')
            m.update()
        variables=incumbent_variables(H); var_index={id(v):i for i,v in enumerate(variables)}
        size={'vars':m.NumVars,'binaries':m.NumBinVars,'constraints':m.NumConstrs,'nonzeros':m.NumNZs}
        build_s=time.perf_counter()-started; solve_limit=time_limit-build_s
        check_build(); state['stage']='OPTIMIZE'
        m.Params.TimeLimit=max(0.001,time_limit-(time.perf_counter()-started))
        m.optimize(cb)
        state['stage']='FINAL_AUDIT'
        status_names={getattr(GRB,k):k for k in ('OPTIMAL','TIME_LIMIT','INFEASIBLE','INTERRUPTED','MEM_LIMIT','NODE_LIMIT','SUBOPTIMAL','NUMERIC','INF_OR_UNBD','UNBOUNDED','SOLUTION_LIMIT','WORK_LIMIT') if hasattr(GRB,k)}
        raw_status_code=int(m.Status); raw_status=status_names.get(raw_status_code,f'STATUS_{raw_status_code}'); status=raw_status
        sol_count=int(m.SolCount); solver_runtime=float(m.Runtime); nodes=float(m.NodeCount)
        try: bound=finite_bound(m.ObjBound)
        except Exception: bound=None
        if raw_status in ('INFEASIBLE','INF_OR_UNBD','UNBOUNDED'):
            bound=None; record.lb=None
        if sol_count:
            raw_obj=finite_bound(m.ObjVal); raw_gap=finite_bound(m.MIPGap)
            try: accept(lambda v:v.X,raw_obj,bound,'FINAL')
            except (KeyError,ValueError,RuntimeError,IndexError) as exc: record.rejected(raw_obj,{'valid':False,'errors':[repr(exc)]},'FINAL_DECODE_ERROR')
        record.event(bound,raw_obj,nodes,'FINAL',solver_runtime,free_disk_gb(node_dir),memory_gb()[1])
        try: max_mem=finite_bound(m.MaxMemUsed)
        except Exception: pass
        if stop.get('reason')=='CALLBACK_ERROR': status='ERROR'; error=stop['detail']
        elif record.best is None and sol_count: status='AUDIT_FAILED'
        elif record.best is not None and record.gap is None and record.lb is not None: status='BOUND_INCONSISTENT'
        elif stop.get('reason') in ('LOW_MEMORY','LOW_DISK_SPACE'): status=stop['reason']
        elif record.gap is not None and record.gap<=gap and raw_status not in ('NUMERIC','INFEASIBLE','INF_OR_UNBD','UNBOUNDED') and mode=='FULL_BENCHMARK': status='CERTIFIED_GAP'
        elif raw_status=='OPTIMAL' and (record.gap is None or record.gap>gap): status='AUDITED_GAP_NOT_MET'
    except BuildStopped:
        status='TIME_LIMIT_DURING_BUILD' if stop.get('reason')=='TIME_LIMIT' else stop.get('reason','INTERRUPTED')
    except KeyboardInterrupt:
        status='INTERRUPTED'
    except Exception as exc:
        error=repr(exc); status='ERROR'
    finally:
        state['stage']='CLEANUP'
        if model_box:
            try: model_box[0].dispose()
            except Exception as exc: error=repr(exc); status='ERROR'
        cleaned=remove_own_dir(node_dir)
        if not cleaned: status='CLEANUP_ERROR'
        state['stage']='FINISHED'; beat.close(status)
        wall=time.perf_counter()-started
        best=record.best or {}; audit=best.get('audit')
        res={'algorithm':'FULL_MILP_GUROBI','model':MODEL_NAME,'runner':RUNNER,'mode':mode,'benchmark_eligible':mode=='FULL_BENCHMARK',
             'data':str(data),'instance':I.name,'source_sha256':I.source_sha256,'status':status,'solver_status':raw_status,'gurobi_status':raw_status_code,
             'solver_objective':raw_obj,'solver_mip_gap':raw_gap,'solver_best_bound':record.last_solver_bound,'bounds_provisional':status in ('ERROR','CLEANUP_ERROR','NUMERIC','BOUND_INCONSISTENT','INFEASIBLE','INF_OR_UNBD','UNBOUNDED'),
             'validated_UB':record.ub,'UB':record.ub,'LB':record.lb,'gap':record.gap,'audit':audit,
             'runtime_s':solver_runtime,'time_seconds':wall,'wall_s':wall,'build_s':build_s,'nodes':nodes,'sol_count':sol_count,
             'first_feasible_seconds':best.get('first_feasible_seconds'),'stop_reason':stop.get('reason'),'stop_detail':stop or None,'error':error,
             'size':size,'params':{'time_limit_end_to_end':time_limit,'time_limit_solve':solve_limit,'threads':threads,'mip_gap':gap,'seed':seed,'symmetry_breaking':symmetry,'e1_slots':e1_slots,'numeric_focus':numeric_focus,'feasibility_tol':feasibility_tol,'int_feas_tol':int_feas_tol},
             'resources':{**mem,'node_file_dir':str(node_dir),'nodefiles_removed':cleaned,'min_free_disk_gb':min_free_disk_gb,'gurobi_max_mem_used_gb':max_mem,'logical_cores':os.cpu_count(),'sampled_peak_tree_rss_bytes':beat.peak_rss},
             'facility_design':best.get('facility_design'),'routes':best.get('routes'),'manifest':manifest,
             'gurobi_version':'.'.join(map(str,gp.gurobi.version())),'host':platform.node(),
             'fixed_design_from':str(fix_design) if fix_design else None,'lbbd_components_used':'NONE (local reader and independent auditor only)'}
        if H: res['e1_slots_per_wp']={f'{t}|{s}|{w}':k for (t,s,w),k in H['slots'].items()};res['blocks_built']=sorted(f'{t}|{s}' for t,s in H['e2'])
        if best: res['design']={t:[f for f,v in st.items() if v] for t,st in best['facility_design'].items()};atomic_json(out_dir/'solution.json',best['solution'])
        if only is not None and fixed is not None and len(only)==1:
            (bt,bs),=tuple(only); p=I.probabilities[bs]; s1=I.w_c*stage1_cost_fixed(I,fixed)
            res['block']={'period':bt,'scenario':bs,'probability':p,'value':(record.ub-s1)/p if record.ub is not None else None,'solver_value':(raw_obj-s1)/p if raw_obj is not None else None,'bound':(record.lb-s1)/p if record.lb is not None else None}
        record.publish('FINISHED');atomic_json(out_dir/'result.json',res)
    return res


def solve_blocks(data, out_dir, *, fix_design, time_limit, threads=None, gap=1e-9, **kw):
    out_dir = Path(out_dir)
    claim_run_dir(out_dir)
    I = read_instance(Path(data))
    lbbd = json.loads(Path(fix_design).read_text(encoding='utf-8'))
    design = _load_design(I, fix_design)
    plans = lbbd.get('routes') or {}
    rows, total = [], 0.
    for t in I.periods:
        wps = [w for w in I.wps if design[t][w]]
        dps = [d for d in I.dps if design[t][d]]
        for s in I.scenarios:
            plan = plans.get(f'{t}|{s}')
            ref = audit_sp(I, t, s, wps, dps, plan['E1'], plan['E2']) if plan else None
            lv = ref['objective'] if ref is not None and ref['valid'] else None
            r = solve(data, out_dir / f'block_T{t}_{s}', time_limit=time_limit, threads=threads, gap=gap,
                      fix_design=fix_design, only={(t, s)}, log_to_console=False, **kw)
            blk = r.get('block') or {}
            v, lb = blk.get('value'), blk.get('bound')
            aud = ((r.get('audit') or {}).get('blocks') or {}).get(f'{t}|{s}') or {}
            pv = aud.get('objective') if aud.get('valid') else None
            tol = 1e-6 * max(1., abs(lv)) if lv is not None else None
            if lv is None:
                verdict = 'NO_LBBD_PLAN'
            elif pv is not None and lb is not None and r['status'] not in ('ERROR','AUDIT_FAILED','NUMERIC','BOUND_INCONSISTENT','CLEANUP_ERROR') and abs(pv - lv) <= tol and abs(lb - lv) <= tol:
                verdict = 'MATCH'
            elif pv is not None and pv < lv - tol:
                verdict = 'MILP_BETTER_THAN_LBBD_PLAN'
            elif lb is not None and lb > lv + tol:
                verdict = 'LBBD_PLAN_BELOW_MILP_BOUND'
            elif blk.get('solver_value') is not None and blk['solver_value'] < lv - tol:
                verdict = 'MILP_OBJ_BELOW_LBBD_PLAN_NOT_CONFIRMED_BY_AUDIT'
            else:
                verdict = 'UNDECIDED_' + r['status']
            if pv is not None:
                total += I.probabilities[s] * pv
            rows.append({'period': t, 'scenario': s, 'open': '+'.join(wps + dps), 'status': r['status'],
                         'milp_value': v, 'milp_solver_value':blk.get('solver_value'), 'milp_bound': lb, 'lbbd_plan_value': lv,
                         'diff': (v - lv) if v is not None and lv is not None else None,
                         'milp_plan_audited': aud.get('objective'), 'milp_plan_valid': aud.get('valid'),
                         'verdict': verdict, 'runtime_s': round(r['runtime_s'], 2), 'nodes': r['nodes'],
                         'audit_pass': (r.get('audit') or {}).get('pass')})
            print(f"[BLOCK] T{t} {s} {verdict} milp={v} lbbd={lv} {r['status']} {r['runtime_s']:.1f}s", flush=True)
    s1 = stage1_cost_fixed(I, design)
    all_match = all(r['verdict'] == 'MATCH' for r in rows)
    summary = {'data': str(data), 'instance': I.name, 'lbbd_result': str(fix_design),
               'lbbd_status': lbbd.get('status'), 'lbbd_UB': lbbd.get('UB'), 'lbbd_LB': lbbd.get('LB'),
               'design': {str(t): [f for f, v in st.items() if v] for t, st in design.items()},
               'blocks': len(rows), 'blocks_matching': sum(r['verdict'] == 'MATCH' for r in rows),
               'verdict': 'ALL_BLOCKS_MATCH' if all_match else 'SEE_BLOCKS',
               'milp_total_with_design': I.w_c * s1 + total if all_match else None,
               'time_limit_per_block': time_limit, 'mip_gap': gap, 'runner': RUNNER}
    with open(out_dir / 'blocks.csv', 'w', newline='', encoding='utf-8') as fh:
        wr = csv.DictWriter(fh, fieldnames=list(rows[0]))
        wr.writeheader()
        wr.writerows(rows)
    (out_dir / 'summary.json').write_text(json.dumps(summary, indent=1, default=str), encoding='utf-8')
    return summary


def main():
    p = argparse.ArgumentParser(description='Full monolithic Gurobi MILP benchmark (no LBBD).')
    p.add_argument('--data', required=True)
    p.add_argument('--output', required=True)
    p.add_argument('--time-limit', type=float, default=3600.,
                   help='END-TO-END seconds, model build included (per block with --per-block)')
    p.add_argument('--threads', type=int, default=0, help='0 = auto: logical cores minus 2')
    p.add_argument('--gap', type=float, default=None,
                   help='relative MIP gap (default 1e-6 = LBBD target; 1e-9 with --per-block)')
    p.add_argument('--seed', type=int, default=0)
    p.add_argument('--numeric-focus', type=int, choices=range(4), default=2)
    p.add_argument('--feasibility-tol', type=float, default=1e-8)
    p.add_argument('--int-feas-tol', type=float, default=1e-8)
    p.add_argument('--e1-slots', type=int, default=None,
                   help='override E1 trip slots per WP (a restriction unless >= the proven bound)')
    p.add_argument('--no-symmetry', action='store_true')
    p.add_argument('--node-file-start', type=float, default=None,
                   help='GB of node data kept in RAM before node files (default: 60%% of the RAM available at start)')
    p.add_argument('--soft-mem-limit', type=float, default=None,
                   help='GB; Gurobi stops with MEM_LIMIT above it (default: 80%% of the available RAM; 0 = off)')
    p.add_argument('--node-file-dir', default=None,
                   help='folder for node files (default: the output folder); a per-run subfolder, deleted at the end')
    p.add_argument('--min-free-disk-gb', type=float, default=5.,
                   help='last resort: stop when the node-file drive has less free space')
    p.add_argument('--min-free-ram-gb', type=float, default=None,
                   help='last resort: stop when the machine has less available RAM (default: max(1, 2%% of total))')
    p.add_argument('--fix-design', default=None,
                   help='VALIDATION ONLY: result.json whose facility_design fixes stage 1')
    p.add_argument('--per-block', action='store_true',
                   help='VALIDATION ONLY (with --fix-design): each (t, s) block as its own MILP vs the LBBD plans')
    a = p.parse_args()
    if not 1e-9 <= a.feasibility_tol <= 1e-2 or not 1e-9 <= a.int_feas_tol <= 1e-2: p.error('Invalid numerical tolerance')
    if not math.isfinite(a.time_limit) or a.time_limit <= 0 or a.threads < 0 or (a.gap is not None and not 0 <= a.gap <= 1): p.error('Invalid time limit, threads or gap')
    if a.e1_slots is not None and a.e1_slots < 1: p.error('E1 slots must be positive')
    kw = dict(numeric_focus=a.numeric_focus, feasibility_tol=a.feasibility_tol, int_feas_tol=a.int_feas_tol, node_file_start=a.node_file_start, soft_mem_limit=a.soft_mem_limit,
              node_file_dir=a.node_file_dir, min_free_disk_gb=a.min_free_disk_gb,
              min_free_ram_gb=a.min_free_ram_gb, e1_slots=a.e1_slots, symmetry=not a.no_symmetry, seed=a.seed)
    if a.per_block:
        if not a.fix_design:
            p.error('--per-block needs --fix-design')
        r = solve_blocks(a.data, a.output, fix_design=a.fix_design, time_limit=a.time_limit,
                         threads=a.threads, gap=1e-9 if a.gap is None else a.gap, **kw)
        print(json.dumps({k: r[k] for k in ('verdict', 'blocks', 'blocks_matching', 'milp_total_with_design',
                                            'lbbd_UB')}, default=str))
        return
    r = solve(a.data, a.output, time_limit=a.time_limit, threads=a.threads,
              gap=1e-6 if a.gap is None else a.gap, fix_design=a.fix_design, **kw)
    print(json.dumps({k: r.get(k) for k in ('status', 'UB', 'LB', 'gap', 'runtime_s', 'build_s', 'nodes',
                                            'stop_reason', 'size')}, default=str))
    print('resources', json.dumps(r['resources'], default=str))
    if r.get('audit') and 'abs_diff_vs_UB' in r['audit']:
        print('audit pass', r['audit']['pass'], 'objective', r['audit']['objective'],
              'diff', r['audit']['abs_diff_vs_UB'])
    return 1 if r['status'] in ('ERROR','CLEANUP_ERROR','INTERRUPTED','AUDIT_FAILED','BOUND_INCONSISTENT','NUMERIC','AUDITED_GAP_NOT_MET','LOW_MEMORY','LOW_DISK_SPACE') or r.get('stop_reason') in ('CALLBACK_ERROR','LOW_MEMORY','LOW_DISK_SPACE') else 0


if __name__ == '__main__':
    raise SystemExit(main())
