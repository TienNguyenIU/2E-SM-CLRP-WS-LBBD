from __future__ import annotations
import csv
import json
import math
import os
import time
from pathlib import Path
from source.baseline_contract import audit_sp, audit_global_solution
from source.ws_runtime import utc_now
from tools.ws_supervise import atomic_json


def finite_bound(value):
    if value is None: return None
    v=float(value)
    return v if math.isfinite(v) and abs(v)<1e99 else None


def gap_value(lb,ub):
    if lb is None or ub is None: return None
    if lb>ub+max(1e-7,1e-9*abs(ub)): return None
    return max(0.,ub-lb)/max(1.,abs(ub))


def candidate_audit(I,design,solution,raw_objective,*,only=None):
    plans={}
    pairs={(t,s) for t in I.periods for s in I.scenarios} if only is None else only
    for t,s in pairs:
        block=solution['stage2'][f'T{t}|{s}']
        a=audit_sp(I,t,s,[w for w in I.wps if design[t][w]],[d for d in I.dps if design[t][d]],block['E1'],block['E2'])
        plans[f'{t}|{s}']={**block,'objective':a['objective']}
    if only is None:
        audit=audit_global_solution(I,design,plans)
    else:
        components=dict(FacilityMoney=0.,E1money=0.,E2money=0.,E1CO2=0.,E2CO2=0.)
        for f in I.wps+I.dps:
            prev=0
            for t in I.periods:
                now=design[t][f]
                components['FacilityMoney']+=I.facility_cost(f,'opening',t)*int(now and not prev)+I.facility_cost(f,'operating',t)*now+I.facility_cost(f,'closing',t)*int(prev and not now)
                prev=now
        blocks={}; errors=[]
        for t,s in pairs:
            key=f'{t}|{s}'; b=plans[key]; a=audit_sp(I,t,s,[w for w in I.wps if design[t][w]],[d for d in I.dps if design[t][d]],b['E1'],b['E2']);blocks[key]=a
            if not a['valid']: errors.extend(f'{key}: {e}' for e in a['errors'])
            for k,v in a['components'].items(): components[k]+=I.probabilities[s]*v
        components['total_cost']=sum(components[k] for k in ('FacilityMoney','E1money','E2money'))
        components['total_co2']=components['E1CO2']+components['E2CO2']
        audit={'valid':not errors,'errors':errors,'blocks':blocks,'components':components,'objective':I.w_c*components['total_cost']+I.w_e*components['total_co2']}
    obj=audit.get('objective'); raw=finite_bound(raw_objective)
    diff=abs(obj-raw) if obj is not None and raw is not None and math.isfinite(obj) else None
    if diff is None or diff>max(1e-3,1e-6*abs(obj)):
        audit['valid']=False; audit['errors'].append('SOLVER_OBJECTIVE_MISMATCH')
    audit['pass']=audit['valid']; audit['abs_diff_vs_UB']=diff
    return audit,plans


class RunPersistence:
    def __init__(self,output,manifest,started):
        self.output=Path(output); self.manifest=manifest;self.started=started
        self.best=None;self.lb=None;self.last_solver_bound=None;self.raw_best=None;self.nodes=0
        self.first_feasible=None; self.rejections=0
        with (self.output/'trajectory.csv').open('x',encoding='utf-8',newline='') as f:
            csv.writer(f).writerow(['runtime_s','incumbent','bound','nodes','free_disk_gb','available_ram_gb','elapsed_seconds','validated_UB','certified_LB','validated_gap','event'])
        self.publish('STARTED')
    @property
    def ub(self): return self.best['UB'] if self.best else None
    @property
    def gap(self): return gap_value(self.lb,self.ub)
    def snapshot(self):
        return {'elapsed_seconds':time.perf_counter()-self.started,'LB':self.lb,'UB':self.ub,'gap':self.gap,
                'solver_best_bound':self.last_solver_bound,'solver_incumbent':self.raw_best,'nodes':self.nodes,
                'first_feasible_seconds':self.first_feasible,'audit_rejections':self.rejections}
    def append(self,name,data):
        with (self.output/name).open('a',encoding='utf-8') as f:
            f.write(json.dumps(data,allow_nan=False)+'\n'); f.flush();os.fsync(f.fileno())
    def publish(self,event):
        payload={**self.snapshot(),'event':event,'timestamp_utc':utc_now()}
        atomic_json(self.output/'bounds.json',payload)
        atomic_json(self.output/'progress.json',payload)
        self.append('bounds_history.jsonl',payload)
    def event(self,bound,raw,nodes,event,runtime,disk=None,ram=None):
        bound=finite_bound(bound); raw=finite_bound(raw)
        self.last_solver_bound=bound
        if bound is not None: self.lb=bound if self.lb is None else max(self.lb,bound)
        if raw is not None: self.raw_best=raw if self.raw_best is None else min(self.raw_best,raw)
        self.nodes=finite_bound(nodes)
        self.publish(event)
        with (self.output/'trajectory.csv').open('a',encoding='utf-8',newline='') as f:
            csv.writer(f).writerow([runtime,raw,bound,self.nodes,disk,ram,time.perf_counter()-self.started,self.ub,self.lb,self.gap,event]);f.flush();os.fsync(f.fileno())
    def rejected(self,raw,audit,event):
        self.rejections+=1
        self.append('audit_rejections.jsonl',{'event':event,'elapsed_seconds':time.perf_counter()-self.started,'solver_objective':finite_bound(raw),'errors':audit.get('errors',[])})
    def consider(self,design,plans,solution,audit,raw,bound,event):
        ub=finite_bound(audit.get('objective'))
        if not audit.get('valid') or ub is None:
            self.rejected(raw,audit,event);return False
        if self.ub is not None and ub>=self.ub: return False
        elapsed=time.perf_counter()-self.started
        first=self.first_feasible if self.first_feasible is not None else elapsed
        payload={'algorithm':'FULL_MILP_GUROBI','manifest':self.manifest,'UB':ub,'LB':self.lb,'gap':gap_value(self.lb,ub),
                 'solver_objective':finite_bound(raw),'elapsed_seconds':elapsed,'first_feasible_seconds':first,
                 'facility_design':{str(t):v for t,v in design.items()},'routes':plans,'solution':solution,'audit':audit,'event':event}
        atomic_json(self.output/'best_incumbent.json',payload)
        self.best=payload; self.first_feasible=first; self.publish('NEW_VALIDATED_UB')
        return True
