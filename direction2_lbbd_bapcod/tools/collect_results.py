from __future__ import annotations
import argparse
import csv
import json
import math
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0,str(ROOT))
from lbbd.instance import read_instance, audit_global_solution


def read_json(p):
    if not p.is_file(): return None
    return json.loads(p.read_text(encoding='utf-8'))


def read_events(p):
    if p.is_file():
        with p.open(encoding='utf-8') as f:
            for line in f:
                try: yield json.loads(line)
                except ValueError: pass


def route_metrics(I,t,s,echelon,route):
    path=route['path']
    if echelon=='E1':
        quantities=route['deliveries']; money=I.f1(t); a,b=I.a1,I.b1
    else:
        quantities={j:I.demand[t,s,j] for j in path[1:-1]}; money=I.f2(t); a,b=I.a2,I.b2
    initial=sum(quantities.values()); remaining=initial; distance=co2=0.
    for u,v in zip(path,path[1:]):
        d=I.distance(u,v);distance+=d;co2+=d*(a+b*remaining)
        money+=I.e1_rates[t]*d if echelon=='E1' else I.money2[t][u,v]
        remaining-=quantities.get(v,0.)
    return {'path':' -> '.join(path),'load':initial,'distance':distance,'cost':money,'co2':co2,
            'vehicle_capacity':I.q1 if echelon=='E1' else I.q2,
            'vehicle_utilization':initial/(I.q1 if echelon=='E1' else I.q2)}


def collect_run(run, run_id):
    summary={'run_id':run_id,'algorithm':'LBBD_GUROBI_BAPCOD','status':'UNKNOWN',
             'validated_UB':None,'LB':None,'gap':None,'audit_valid':None}
    tables={k:[] for k in ('objective_components','facility_results','routing_results','convergence','resource_usage')}
    for fname,key in (('bounds_history.jsonl','convergence'),('resource_history.jsonl','resource_usage')):
        tables[key]=[{'run_id':run_id,**r} for r in read_events(run/fname)]
    try:
        manifest=read_json(run/'manifest.json') or {}; result=read_json(run/'result.json') or {}
        supervisor=read_json(run/'supervisor.json') or {}; bounds=read_json(run/'bounds.json') or {}
        incumbent=read_json(run/'best_incumbent.json') or {}
        status=result.get('status') or ('INTERRUPTED_OR_RUNNING' if supervisor.get('status') in (None,'RUNNING') else 'INTERRUPTED')
        if supervisor.get('status') in ('WATCHDOG_TIMEOUT','INTERRUPTED','ERROR','CLEANUP_ERROR'):
            status=supervisor['status']
        summary.update(status=status, solver_status=result.get('status'), supervisor_status=supervisor.get('status'),
                       instance=Path(str(manifest.get('data','')).replace('\\','/')).name,
                       instance_hash=manifest.get('data_hash'), source_hash=(manifest.get('environment') or {}).get('source_sha256'),
                       periods=manifest.get('T'),scenarios=manifest.get('S'),wps=manifest.get('WP'),dps=manifest.get('DP'),
                       customers=manifest.get('Customers'),target_gap=manifest.get('target_gap'),
                       wall_limit=manifest.get('time_limit_seconds'),runtime=result.get('time_seconds',bounds.get('elapsed_seconds')),
                       process_wall_seconds=supervisor.get('process_wall_seconds'),
                       iterations=result.get('iterations',bounds.get('completed_iterations')),
                       first_feasible_seconds=incumbent.get('first_feasible_seconds',result.get('first_feasible_seconds')),
                       LB=bounds.get('LB',result.get('LB')), bounds_provisional=status in ('ERROR','CLEANUP_ERROR'),
                       sampled_peak_tree_rss_bytes=max((r.get('sampled_peak_tree_rss_bytes') or 0 for r in tables['resource_usage']),default=0) or None)
        if not incumbent:
            summary['audit_note']='No saved incumbent'; return summary,tables
        I=read_instance(run/'input_instance.json')
        if I.source_sha256!=manifest.get('data_hash') or (incumbent.get('manifest') or {}).get('data_hash')!=I.source_sha256:
            raise ValueError('Input hash does not match manifest/incumbent')
        design={int(t):state for t,state in incumbent['facility_design'].items()}; plans=incumbent['routes']
        audit=audit_global_solution(I,design,plans,freeze=bool(manifest.get('freeze',False)))
        ub=incumbent['UB']
        if not audit['valid'] or not math.isfinite(ub) or abs(audit['objective']-ub)>max(.001,1e-6*abs(ub)):
            raise ValueError(f'Global audit failed: {audit.get("errors")}')
        summary.update(audit_valid=True,validated_UB=ub,**audit['components'])
        lb=summary['LB']
        if lb is not None and math.isfinite(lb) and lb<=ub+max(.001,1e-6*abs(ub)) and not summary['bounds_provisional']:
            summary['gap']=max(0.,(ub-lb)/max(1.,abs(ub)))
        elif lb is not None:
            summary['bounds_provisional']=True
        tables['objective_components'].append({'run_id':run_id,'scope':'EXPECTED_TOTAL',**audit['components'],'objective':audit['objective']})
        prev={f:0 for f in I.wps+I.dps}
        for t in I.periods:
            for s in I.scenarios:
                key=f'{t}|{s}';block=plans[key];a=audit['blocks'][key]
                tables['objective_components'].append({'run_id':run_id,'scope':'SCENARIO_BLOCK','period':t,'scenario':s,
                    'probability':I.probabilities[s],**a['components'],'objective':a['objective']})
                loads={f:0. for f in I.wps+I.dps}
                for e in ('E1','E2'):
                    for n,r in enumerate(block[e],1):
                        f=r['wp' if e=='E1' else 'dp'];metrics=route_metrics(I,t,s,e,r);loads[f]+=metrics['load']
                        tables['routing_results'].append({'run_id':run_id,'period':t,'scenario':s,'probability':I.probabilities[s],
                            'echelon':e,'route_index':n,'facility':f,**metrics})
                for f in I.wps+I.dps:
                    now=design[t][f]; cap=I.cap(f)
                    tables['facility_results'].append({'run_id':run_id,'period':t,'scenario':s,'probability':I.probabilities[s],
                        'facility':f,'type':'WP' if f in I.wps else 'DP','opening':int(now and not prev[f]),
                        'operating':now,'closing':int(prev[f] and not now),'capacity':cap,'throughput':loads[f],
                        'utilization':loads[f]/cap if now else None})
            prev=design[t]
    except (OSError,ValueError,KeyError,TypeError,AttributeError,OverflowError) as exc:
        summary.update(audit_valid=False,audit_note=str(exc),validated_UB=None,gap=None)
        for key in ('objective_components','facility_results','routing_results'): tables[key]=[]
    return summary,tables


def export(path,rows):
    keys=list(dict.fromkeys(k for row in rows for k in row)) or ['run_id']
    tmp=path.with_suffix('.csv.tmp')
    with tmp.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=keys);w.writeheader();w.writerows(rows)
    tmp.replace(path)


def main():
    p=argparse.ArgumentParser();p.add_argument('--runs',type=Path,required=True);p.add_argument('--out',type=Path,required=True)
    a=p.parse_args();root=a.runs.resolve();a.out.mkdir(parents=True,exist_ok=True)
    paths={p.parent for name in ('run_started.json','supervisor_started.json') for p in root.rglob(name)}
    all_rows={k:[] for k in ('experiment_summary','objective_components','facility_results','routing_results','convergence','resource_usage')}
    for run in sorted(paths):
        summary,tables=collect_run(run,str(run.relative_to(root)));all_rows['experiment_summary'].append(summary)
        for key,rows in tables.items(): all_rows[key].extend(rows)
    for key,rows in all_rows.items(): export(a.out/(key+'.csv'),rows)
    print(f'Collected {len(paths)} new-format runs. Old archived runs intentionally excluded.')

if __name__=='__main__': main()
