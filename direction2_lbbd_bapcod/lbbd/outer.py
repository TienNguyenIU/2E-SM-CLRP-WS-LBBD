from __future__ import annotations
import argparse,csv,io,json,math,os,time,traceback,hashlib
from pathlib import Path
from .instance import read_instance, audit_sp, audit_global_solution
from .ws_runtime import Heartbeat, claim_run_dir, utc_now
from .ipsp_result import BCPResult, e1_dominance_bound
from .routes import initial_routes,direct_e1_patterns,count_e1_patterns
from .e1_pricing import price_e1
from .rmp import RestrictedMaster,BranchState
from . import pricing as _pricing
from .pricing import price_e2_mip, price_e2_heuristic
from .heuristics import greedy_initial_routes
from .lp_parallel import LPStageState, LPWorkerPool, lp_settings, stats_add

ROOT=Path(__file__).resolve().parents[1]

WRITE_RETRIES=8
WRITE_RETRY_BASE_SECONDS=.5

def _write_text_atomic(path,text,*,newline=None,retries=WRITE_RETRIES,
                       base_seconds=WRITE_RETRY_BASE_SECONDS,sleep=None,durable=False):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(path.suffix+'.tmp')
    for attempt in range(retries+1):
        try:
            if durable:
                with tmp.open('w', encoding='utf-8', newline=newline) as handle:
                    handle.write(text); handle.flush(); os.fsync(handle.fileno())
            else:
                tmp.write_text(text,encoding='utf-8',newline=newline)
            tmp.replace(path)
            return
        except PermissionError:
            if attempt>=retries:
                raise
            (sleep or time.sleep)(base_seconds*(attempt+1))

def _write_csv_atomic(path,rows,fieldnames=None):
    buf=io.StringIO(newline='')
    cw=csv.DictWriter(buf,fieldnames=list(fieldnames or rows[0]))
    cw.writeheader();cw.writerows(rows)
    _write_text_atomic(path,buf.getvalue(),newline='')

def dump(path,obj,*,durable=False):
    _write_text_atomic(path,json.dumps(obj,ensure_ascii=False,indent=2,allow_nan=False),durable=durable)

def num(x):
    try:
        x=float(x)
        return x if math.isfinite(x) else None
    except (ValueError,TypeError,OverflowError):return None

def gap(ub,lb):
    if ub is None or lb is None:return None
    if lb>ub+max(0.001,1e-6*abs(ub)):raise ValueError(f'Invalid bounds LB={lb}>UB={ub}')
    return max(0.,(ub-lb)/max(1.,abs(ub)))

def publish_incumbent(output,I,states,plans,value,lb,iteration,elapsed,first,manifest,*,freeze=False):
    audit=audit_global_solution(I,states,plans,freeze=freeze)
    if not audit['valid'] or abs(audit['objective']-value)>max(1e-3,1e-6*abs(value)):
        raise RuntimeError(f'GLOBAL_INCUMBENT_AUDIT_FAILED: {audit["errors"]}')
    dump(output/'best_incumbent.json',{
        'status':'AUDITED_FEASIBLE','iteration':iteration,'elapsed_seconds':elapsed,
        'first_feasible_seconds':first,'saved_utc':utc_now(),'UB':value,'LB':lb,
        'gap':gap(value,lb),'facility_design':states,'routes':plans,'audit':audit,
        'manifest':manifest,'checkpoint_resume_supported':False},durable=True)
    return audit

def classify_runtime_failure(exc):
    message = str(exc).lower()
    if ('sec_e_untrusted_root' in message
            or ('token.gurobi.com' in message
                and ('certificate chain' in message or 'untrusted root' in message))):
        return {
            'failure_category': 'WLS_TLS_UNTRUSTED_ROOT',
            'failure_origin': 'WINDOWS_TLS_CERTIFICATE_TRUST',
            'next_steps': (
                'Verify HTTPS certificate trust to token.gurobi.com (Gurobi WLS '
                'licence server). Check Windows update/root CA, system '
                'clock, VPN/proxy/antivirus HTTPS inspection, and consult IT '
                'for any organization-managed root certificate. Never turn '
                'off TLS verification or import an unverified root CA.'
            ),
        }
    return {'failure_category': 'UNCLASSIFIED_RUNTIME_ERROR'}


def snapshot_master_solve(mp, GRB):
    status = int(mp.Status)
    sol_count = int(mp.SolCount)
    bound = None
    bound_error = None
    if status in (GRB.OPTIMAL, GRB.TIME_LIMIT, GRB.SUBOPTIMAL, GRB.INTERRUPTED):
        try:
            bound = num(mp.ObjBound)
        except Exception as exc:
            bound_error = f'{type(exc).__name__}: {exc}'
        if bound is None and status == GRB.OPTIMAL and sol_count > 0:
            try:
                bound = num(mp.ObjVal)
                if bound is not None:
                    bound_error = None
            except Exception as exc:
                bound_error = f'{type(exc).__name__}: {exc}'
        if status == GRB.OPTIMAL and bound is None:
            raise RuntimeError('Master reported OPTIMAL but has no usable objective bound: '
                               + str(bound_error))
    return {'status': status, 'sol_count': sol_count, 'bound': bound,
            'bound_error': bound_error}


def stage1_cost(I,design):
    z=0.
    for f in I.wps+I.dps:
        prev=0
        for t in I.periods:
            now=int(design[t][f]);up=int(now and not prev);down=int(prev and not now)
            z+=I.facility_cost(f,'opening',t)*up+I.facility_cost(f,'operating',t)*now+I.facility_cost(f,'closing',t)*down
            prev=now
    return I.w_c*z

def master(I,*,freeze=False,threads=2):
    import gurobipy as gp
    from gurobipy import GRB
    m=gp.Model('WS_LBBD_Facility_Master');m.Params.OutputFlag=0;m.Params.Threads=threads
    m.Params.NumericFocus=1;m.Params.MIPGap=0
    y={};up={};down={};theta={};obj=gp.LinExpr()
    for f in I.wps+I.dps:
        for k,t in enumerate(I.periods):
            y[f,t]=m.addVar(vtype=GRB.BINARY,name=f'y[{f},{t}]')
            up[f,t]=m.addVar(vtype=GRB.BINARY,name=f'open[{f},{t}]')
            down[f,t]=m.addVar(vtype=GRB.BINARY,name=f'close[{f},{t}]')
            old=y[f,I.periods[k-1]] if k else 0
            m.addConstr(y[f,t]==old+up[f,t]-down[f,t]);m.addConstr(up[f,t]+down[f,t]<=1)
            obj+=I.w_c*(I.facility_cost(f,'opening',t)*up[f,t]
                        +I.facility_cost(f,'operating',t)*y[f,t]
                        +I.facility_cost(f,'closing',t)*down[f,t])
            if freeze:
                if not I.open_pattern:raise ValueError('No open_pattern in input')
                allow=I.open_pattern['wps' if f in I.wps else 'dps']
                m.addConstr(y[f,t]==int(f in allow),name=f'freeze_{f}_{t}')
        m.addConstr(gp.quicksum(up[f,t] for t in I.periods)<=1)
        m.addConstr(gp.quicksum(down[f,t] for t in I.periods)<=1)
    for t in I.periods:
        peak=max(I.total_demand(t,s) for s in I.scenarios)
        m.addConstr(gp.quicksum(y[w,t] for w in I.wps)>=1)
        m.addConstr(gp.quicksum(y[d,t] for d in I.dps)>=1)
        m.addConstr(gp.quicksum(I.cap(w)*y[w,t] for w in I.wps)>=peak)
        m.addConstr(gp.quicksum(I.cap(d)*y[d,t] for d in I.dps)>=peak)
        for s in I.scenarios:
            theta[t,s]=m.addVar(lb=0.,name=f'theta[{t},{s}]')
            obj+=I.probabilities[s]*theta[t,s]
    m.setObjective(obj,GRB.MINIMIZE);m.update()
    return m,y,theta

def opened_outside(gp,I,y,t,state):
    return gp.quicksum(y[f,t] for f in I.wps+I.dps if not state[f])

IP_SP_CACHE_FINAL=('OPTIMAL_CERTIFIED','PROVEN_INFEASIBLE')

def _ip_sp_cache_store(cache,I,key,state,result):
    t,s,_=key
    plan=None
    if result.E1 is not None and result.E2 is not None and result.upper_bound is not None:
        a=audit_sp(I,t,s,[w for w in I.wps if state[w]],[d for d in I.dps if state[d]],
                   result.E1,result.E2)
        if a['valid'] and abs(a['objective']-result.upper_bound)<=max(1e-3,1e-6*abs(result.upper_bound)):
            plan={'status':'VALIDATED_FEASIBLE_SEED','E1':result.E1,'E2':result.E2,
                  'objective':float(a['objective'])}
    if result.status=='PROVEN_INFEASIBLE' or (result.status=='OPTIMAL_CERTIFIED' and plan is not None):
        cache[key]={'status':result.status,'LB':result.lower_bound,'UB':result.upper_bound,
                    'E1':result.E1,'E2':result.E2,'seed':plan}
        return
    entry=cache.get(key)
    if plan is not None and (entry is None or entry.get('seed') is None
                             or plan['objective']<entry['seed']['objective']):
        cache[key]={'status':None,'seed':plan}

def exact_lp_cg(I,t,s,state,*,deadline,threads,pricing_wall,elastic_penalty=1000.,
                max_steps=500,reuse_pool=None,incremental=True,strengthened_counts=False,
                heuristic_pricing=False,heuristic_arc_k=6,e1_enumeration_limit=5000,
                e1_reuse_pool=None,rmp_wall=30.):
    from gurobipy import GRB
    pool = reuse_pool if reuse_pool is not None else initial_routes(I,t,s,I.dps)
    if reuse_pool is not None:
        for key,route in initial_routes(I,t,s,I.dps).items():
            pool.setdefault(key,route)
    e1_dynamic=count_e1_patterns(len(I.wps),len(I.dps))>e1_enumeration_limit
    e1_pool=None
    if e1_dynamic:
        e1_pool=e1_reuse_pool if e1_reuse_pool is not None else {}
        for p in direct_e1_patterns(I,t,I.wps,I.dps):
            e1_pool.setdefault((p.wp,p.stops),p)
    U=e1_dominance_bound(I,t,s)
    total_demand=I.total_demand(t,s)
    gamma1=math.ceil(max(0.,total_demand-1e-8)/I.q1)
    gamma2=math.ceil(max(0.,total_demand-1e-8)/I.q2)
    metrics={'status':'UNRESOLVED','steps':0,'columns':len(pool),'pricing_calls':0,
             'elastic_penalty':float(elastic_penalty),'rmp_seconds':0.,
             'pricing_seconds':0.,'total_seconds':0.,'slack_sum':None,
             'positive_slacks':None,'elastic_ceiling':len(I.customers)*float(elastic_penalty),
             'initial_pool_columns':len(pool),'columns_added':0,'rmp_builds':0,
             'rmp_build_seconds':0.,'lp_incremental':bool(incremental),
             'strengthened_counts':bool(strengthened_counts),
             'gamma1':gamma1 if strengthened_counts else None,
             'gamma2':gamma2 if strengthened_counts else None,
             'pricing_by_dp':{d:{'calls':0,'seconds':0.,'negative_columns':0,'unresolved':0}
                              for d in I.dps},
             'e1_dynamic':e1_dynamic,'e1_pricing_calls':0,'e1_pricing_seconds':0.,
             'e1_columns_added':0}
    stage_started=time.perf_counter()
    r=None
    try:
        for k in range(max_steps):
            metrics['steps']+=1
            if time.monotonic()>=deadline-1.:
                metrics['status']='TIME_LIMIT';return metrics
            if r is None:
                tick=time.perf_counter()
                r=RestrictedMaster(I,t,s,state,pool,e1_slots_per_wp=U,
                                   elastic_penalty=elastic_penalty,phase='elastic',
                                   outer_lp=True,threads=threads,
                                   outer_strengthened_counts=strengthened_counts,
                                   outer_gamma_e1=gamma1,outer_gamma_e2=gamma2,
                                   e1_pool=list(e1_pool.values()) if e1_dynamic else None)
                metrics['rmp_builds']+=1
                metrics['rmp_build_seconds']+=time.perf_counter()-tick
            tick=time.perf_counter()
            try:
                r.solve(min(rmp_wall,max(.1,deadline-time.monotonic()-1)))
            finally:
                metrics['rmp_seconds']+=time.perf_counter()-tick
            if r.model.Status!=GRB.OPTIMAL:
                metrics['status']='RMP_UNRESOLVED_'+str(r.model.Status)
                return metrics
            duals=r.duals();new=[]
            if heuristic_pricing:
                known=set()
                for d in I.dps:
                    if time.monotonic()>=deadline-1.:break
                    tick=time.perf_counter()
                    try:
                        hp=price_e2_heuristic(I,t,s,d,duals,BranchState(),(),phase='elastic',
                                              arc_k=heuristic_arc_k)
                    finally:
                        elapsed=time.perf_counter()-tick
                        metrics['pricing_seconds']+=elapsed
                        metrics['heur_pricing_seconds']=metrics.get('heur_pricing_seconds',0.)+elapsed
                        metrics['heur_pricing_calls']=metrics.get('heur_pricing_calls',0)+1
                    if hp is None:continue
                    for route in (hp.route,)+tuple(hp.routes or ()):
                        if route.key not in pool and route.key not in known:
                            new.append(route);known.add(route.key)
                if new:
                    metrics['heur_pricing_rounds']=metrics.get('heur_pricing_rounds',0)+1
                    for col in new:pool[col.key]=col
                    metrics['columns']=len(pool)
                    metrics['columns_added']+=len(new)
                    if incremental:
                        r.add_outer_lp_routes(new)
                    else:
                        r.dispose();r=None
                    continue
            for d in I.dps:  # closed depots MUST also be priced
                if time.monotonic()>=deadline-1.:
                    metrics['status']='TIME_LIMIT';return metrics
                dp_stats=metrics['pricing_by_dp'][d]
                tick=time.perf_counter()
                try:
                    p=price_e2_mip(I,t,s,d,duals,BranchState(),(),phase='elastic',
                                   threads=threads,
                                   time_limit=min(pricing_wall,max(.1,deadline-time.monotonic()-1)))
                finally:
                    elapsed=time.perf_counter()-tick
                    metrics['pricing_seconds']+=elapsed
                    dp_stats['seconds']+=elapsed
                metrics['pricing_calls']+=1
                dp_stats['calls']+=1
                if p.status=='NEGATIVE_COLUMN':
                    dp_stats['negative_columns']+=1
                    if p.route.key in pool:
                        metrics['status']='NEGATIVE_EXISTING_COLUMN_NUMERIC';return metrics
                    new.append(p.route)
                    known={r.key for r in new}
                    for extra in getattr(p,'routes',()) or ():
                        if extra.key not in pool and extra.key not in known:
                            new.append(extra);known.add(extra.key)
                elif not p.certified_no_negative:
                    dp_stats['unresolved']+=1
                    metrics['status']=p.status;return metrics
            if new:
                for col in new:pool[col.key]=col
                metrics['columns']=len(pool)
                metrics['columns_added']+=len(new)
                if incremental:
                    r.add_outer_lp_routes(new)
                else:
                    r.dispose();r=None
                continue
            if e1_dynamic:
                tick=time.perf_counter()
                try:
                    e1res=price_e1(I,t,duals,wps=I.wps,dps=I.dps,known=set(r.e1),
                                   phase='elastic',
                                   time_limit=max(.5,deadline-time.monotonic()-1))
                finally:
                    elapsed=time.perf_counter()-tick
                    metrics['e1_pricing_calls']+=1
                    metrics['e1_pricing_seconds']+=elapsed
                    metrics['pricing_seconds']+=elapsed
                if e1res.patterns:
                    added=[p for p,_ in e1res.patterns]
                    for p in added:e1_pool[(p.wp,p.stops)]=p
                    metrics['e1_columns_added']+=len(added)
                    if incremental:
                        r.add_e1_patterns(added)
                    else:
                        r.dispose();r=None
                    continue
                if e1res.status!='CERTIFIED':
                    metrics['status']='E1_PRICING_UNRESOLVED';return metrics
            const,coef=r.facility_affine_cut()
            positive_slacks={j:float(x.X) for j,x in r.slack.items() if x.X>1e-7}
            metrics.update({'slack_sum':sum(float(x.X) for x in r.slack.values()),
                            'positive_slacks':positive_slacks,
                            'elastic_slack_cost':float(elastic_penalty)*sum(float(x.X) for x in r.slack.values()),
                            'status':'LP_DUAL_CERTIFIED','objective':float(r.model.ObjVal),
                            'constant':const,'coefficients':coef,'columns':len(pool)})
            return metrics
        metrics['status']='MAX_CG_STEPS';return metrics
    finally:
        if r is not None:r.dispose()
        metrics['total_seconds']=time.perf_counter()-stage_started


def iteration_next_action(new_cuts, incomplete, seconds_left, master_unsettled=False,
                          unfixable_repeat=False):
    if new_cuts:
        return 'CONTINUE'
    if seconds_left<=5.:
        return 'TIME_LIMIT_UNRESOLVED'
    if unfixable_repeat:
        return 'STALLED_UNRESOLVED_NOT_A_BUDGET'
    if incomplete or master_unsettled:
        return 'RETRY_INCOMPLETE'
    return 'STALLED_NO_NEW_CUT'


BUDGET_GROWTH=2.
SP_WALL_MIN,SP_WALL_MAX,SP_WALL_DIVISOR=900.,3000.,86.4
LP_SP_CERTIFIED='LP_DUAL_CERTIFIED'
IP_SP_SETTLED=('OPTIMAL_CERTIFIED','PROVEN_INFEASIBLE','EARLY_ACCEPT_FEASIBLE')
IP_SP_NOT_A_BUDGET=('FAILED_INDEPENDENT_AUDIT',)
GAP_MILESTONES=(1e-2,5e-3,1e-3,5e-4,1e-4,1e-5,1e-6)


def auto_sp_wall(wall):
    return min(SP_WALL_MAX,max(SP_WALL_MIN,round(float(wall)/SP_WALL_DIVISOR,3)))


def lp_sp_needs_more_budget(status):
    return status!=LP_SP_CERTIFIED


def ip_sp_needs_more_budget(status, stats=None):
    if status in IP_SP_SETTLED or status in IP_SP_NOT_A_BUDGET:
        return False
    return (stats or {}).get('more_budget_can_help') is not False


def master_needs_more_budget(optimal, sol_count, new_cuts):
    return (not optimal or sol_count==0) and not new_cuts


NOT_CLAIMED=('Not claimed: equality with an E1 model outside assumptions 1-5 ("Giả thiết đã dùng") of the '
             'proof in Capstone Coding/full_milp_benchmark/README.md, section "Tương đương: mô hình '
             'route-pattern của LBBD và mô hình cung đội xe không giới hạn" (for example CO2 nonlinear '
             'in load or a time limit per trip). Under those assumptions the route-pattern optimum is '
             'the optimum of the E1 unlimited-fleet arc model; numerical checks: the "Kiểm chứng" table '
             'of the same README.')


def run(args,ip_sp,manifest_extra=None):
    _pricing.PRICING_ENGINE=args.pricing_engine
    _pricing.PRICING_MAX_COLUMNS=max(1,int(args.pricing_max_columns))
    I=read_instance(args.data)
    expected=(manifest_extra or {}).get('expected_input_hash')
    if expected is not None and expected!=I.source_sha256:
        raise RuntimeError('Instance changed between resource resolution and solver initialization')
    sp_wall_base=args.sp_wall if args.sp_wall is not None else auto_sp_wall(args.wall)
    manifest={'direction':2,
              'algorithm':('WS-LBBD: Gurobi Master + exact LP-SP column generation (E.1 LP-dual cuts) + '
                           'BaPCod/VRPSolver native BCP IP-SP (F.1 no-good, F.2 conditional cuts)'),
              'data':str(I.source),'data_hash':I.source_sha256,'freeze':bool(args.freeze),
              'T':len(I.periods),'S':len(I.scenarios),'WP':len(I.wps),'DP':len(I.dps),'Customers':len(I.customers),
              'weights':{'cost':I.w_c,'emissions':I.w_e},'q1':I.q1,'q2':I.q2,
              'e1_representation':'ordered DP routes, integer multiplicities, per-pattern consolidation bound',
              'e2_representation':'elementary depot-customer tours; exact LP-SP pricing engine='+args.pricing_engine,
              'pricing_engine':args.pricing_engine,
              'pricing_max_columns':args.pricing_max_columns,
              'license_path':os.environ.get('GRB_LICENSE_FILE','Gurobi default search'),
              'experimental_parameters':list(I.warnings),
              'limits':'Does not imply exactness of any different physical route model or unapproved Q1/rates',
              'elastic_penalty':args.elastic_penalty,
              'lp_incremental':args.lp_incremental,
              'lp_route_cache':args.lp_route_cache,
              'lp_certificate_cache':args.lp_certificate_cache,
              'time_limit_seconds':args.wall,
              'adaptive_budgets':{
                  'stop_rule':('gap <= target_gap or time limit (retries are unlimited); earlier only '
                               'when repeating cannot change anything: STALLED_NO_NEW_CUT, '
                               'STALLED_UNRESOLVED_NOT_A_BUDGET'),
                  'growth':BUDGET_GROWTH,
                  'ip_sp_wall_base':sp_wall_base,
                  'ip_sp_wall_source':('--sp-wall' if args.sp_wall is not None else
                                       f'auto clamp(wall/{SP_WALL_DIVISOR}, {SP_WALL_MIN:g}, {SP_WALL_MAX:g})'),
                  'lp_sp_wall_base':args.lp_wall,'master_wall_base':args.mp_wall,
                  'pricing_wall_base':args.pricing_wall,'max_cg_steps_base':args.max_cg_steps,
                  'lp_rmp_wall_base':30.,
                  'lp_sp_scaled':'wall, pricing wall, max CG steps, RMP wall',
                  'ip_sp_scaled':'native wall (BaPCod GlobalTimeLimit); no native node limit',
                  'ip_sp_not_a_budget':('E1 universe above the native limit, inconsistent certificate, '
                                        'failed audit, native crash or rejection: same budget, '
                                        'counted in IP_SP_NOT_A_BUDGET'),
                  'iteration_cap':args.iterations},
              'e1_enumeration_limit':args.e1_enumeration_limit,
              'enhance_v2_lp_counts':True,
              'enhance_v4':'EARLY_ACCEPT: audited seed plan with cost <= Master theta, no cut',
              'ip_stage':'ONLY_WHEN_NO_NEW_LP_CUT',
              'ip_cut_form':'MONOTONE: sum_{f outside S} y',
              'method':'EXACT',
              'accelerators':[name for name,on in (
                  ('heuristic_first_lp_pricing',args.heuristic_pricing),
                  ('greedy_initial_lp_columns',args.initial_greedy)) if on],
              'heuristic_arc_k':args.heuristic_arc_k,
              'target_gap':args.gap,
              'gap_milestones':[f'{g:g}' for g in GAP_MILESTONES],
              'ip_sp_cache':args.ip_sp_cache,
              'lp_workers':args.lp_workers,
              'lp_stage':(f'PARALLEL: {args.lp_workers} worker processes, each (t,s) pinned to one; '
                          'cuts added in (t,s) order; E1 pools merged in (t,s) order after the stage'
                          if args.lp_workers>1 else
                          'ONE_PROCESS: E1 pools merged in (t,s) order after the stage'),
              'master_threads':args.master_threads or args.threads,
              **(manifest_extra or {})}
    args.output.mkdir(parents=True,exist_ok=True)
    if args.solve:
        claim_run_dir(args.output)
        args._run_claimed=True
        raw_input=Path(I.source).read_bytes()
        if hashlib.sha256(raw_input).hexdigest()!=I.source_sha256:
            raise RuntimeError('Instance changed while preparing run')
        with (args.output/'input_instance.json').open('xb') as handle:
            handle.write(raw_input);handle.flush();os.fsync(handle.fileno())
        manifest['input_snapshot']='input_instance.json'
    elif (args.output/'run_started.json').exists() or (args.output/'result.json').exists():
        raise FileExistsError(f'Output already contains a solver run: {args.output}')
    manifest['pid']=os.getpid();manifest['started_utc']=utc_now()
    dump(args.output/'manifest.json',manifest,durable=True)
    print('[PREFLIGHT] '+json.dumps({k:manifest[k] for k in ('T','S','WP','DP','Customers','weights','q1','q2')},ensure_ascii=False),flush=True)
    if not args.solve:return {'status':'PREFLIGHT_PASS',**manifest}
    import gurobipy as gp
    from gurobipy import GRB
    started=time.monotonic();deadline=started+args.wall
    mp,y,theta=master(I,freeze=args.freeze,threads=args.master_threads or args.threads)
    counters={'LP_DUAL':0,'IP_FEASIBILITY':0,'IP_OPTIMALITY':0,
              'BCP_NODES':0,'E2_COLUMNS':0,'RCC':0,'RANK1':0,
              'LP_RMP_SECONDS':0.,'LP_PRICING_SECONDS':0.,
              'MASTER_SECONDS':0.,
              'LP_PRICING_BY_DP':{d:{'calls':0,'seconds':0.,'negative_columns':0,'unresolved':0}
                                  for d in I.dps},
              'LP_HEUR_PRICING_ROUNDS':0,'LP_HEUR_PRICING_SECONDS':0.,
              'IP_EARLY_ACCEPTS':0,
              'IP_SP_CALLS':0,'IP_SP_REPEATS':0,'IP_SP_SUBSETS':0,
              'IP_SP_CACHE_HITS':0,'IP_SP_CACHE_SEEDS':0,
              'IP_SP_INCOMPLETE':0,
              'LP_BUDGET_INCREASES':0,'IP_BUDGET_INCREASES':0,'MASTER_BUDGET_INCREASES':0,
              'RETRY_ITERATIONS':0,'IP_SP_NOT_A_BUDGET':0}
    ub,design,plans=(None,None,None)
    incumbent_audit=None; first_feasible_seconds=None
    lb=None;seen=set();iters=[];reason='RUNNING';last_groups={}
    ip_call_log=[];ip_solved_sets={}   # per-call IP-SP record -> ip_calls.csv
    ip_sp_cache={}                     # (t, s, open set) -> certified result / seed
    lp_local=LPStageState(I,lp_settings(args))
    lp_e1_pools=lp_local.e1_pools
    lp_pool=None
    lp_certificates={}  # keyed by period, scenario, *full* facility state
    gap_milestones={}   # first time each GAP_MILESTONES value was reached
    lp_cache_stats={'pool_hits':0,'certificate_hits':0,'route_columns_added':0,
                    'rmp_builds':0,'rmp_build_seconds':0.}
    lp_factor={(t,s):1. for t in I.periods for s in I.scenarios}
    ip_factor={(t,s):1. for t in I.periods for s in I.scenarios}
    mp_factor=1.
    unfixable_design=None
    active_context={'stage':'INITIALIZATION','completed_iterations':0}
    partial_records={}
    error_details=None
    observe_master=getattr(ip_sp,'observe_master',None)

    def backend_stats():
        return dict(getattr(ip_sp,'stats',None) or {})

    def note_gap(iteration,where):
        g=gap(ub,lb)
        if g is None:return
        for target in GAP_MILESTONES:
            key=f'{target:g}'
            if g<=target and key not in gap_milestones:
                gap_milestones[key]={'elapsed_seconds':round(time.monotonic()-started,2),
                                     'iteration':iteration,'at':where,'LB':lb,'UB':ub,'gap':g}
    def bounds_snapshot():
        return {'iteration':active_context.get('iteration', 0),
                'stage':active_context.get('stage'), 'completed_iterations':len(iters),
                'elapsed_seconds':time.monotonic()-started, 'LB':lb, 'UB':ub,
                'gap':gap(ub,lb), 'first_feasible_seconds':first_feasible_seconds}

    last_bound_event=None
    def persist_bounds(status='RUNNING'):
        nonlocal last_bound_event
        record={**bounds_snapshot(), 'status':status, 'updated_utc':utc_now()}
        dump(args.output/'bounds.json', record, durable=True)
        key=(record['LB'],record['UB'],status)
        if key!=last_bound_event:
            with (args.output/'bounds_history.jsonl').open('a',encoding='utf-8') as handle:
                handle.write(json.dumps(record,allow_nan=False)+'\n');handle.flush();os.fsync(handle.fileno())
            last_bound_event=key

    heartbeat=Heartbeat(args.output/'heartbeat.json',bounds_snapshot,dump)
    try:
        heartbeat.start()
        persist_bounds()
        if args.lp_workers>1:
            active_context['stage']='LP_WORKERS_START'
            lp_pool=LPWorkerPool(args.data,I.source_sha256,lp_settings(args),
                                 [(t,s) for t in I.periods for s in I.scenarios],args.lp_workers,
                                 args.pricing_engine,max(1,int(args.pricing_max_columns)))
        for iteration in range(1,args.iterations+1):
            active_context={'iteration':iteration,'stage':'MASTER_OPTIMIZE',
                            'completed_iterations':len(iters)}
            partial_records={}
            if deadline-time.monotonic()<=2.:break
            mp_factor_used=mp_factor
            master_wall=min(args.mp_wall*mp_factor,max(.1,deadline-time.monotonic()-1))
            mp.Params.TimeLimit=master_wall
            master_started=time.perf_counter()
            mp.optimize()
            master_seconds=time.perf_counter()-master_started
            counters['MASTER_SECONDS']+=master_seconds
            master_solve = snapshot_master_solve(mp, GRB)
            master_status = master_solve['status']
            master_bound = master_solve['bound']
            if master_status==GRB.INFEASIBLE:
                reason='MP_PROVEN_INFEASIBLE';break
            if master_status in (GRB.INF_OR_UNBD,GRB.UNBOUNDED):
                reason='MP_INVALID_STATUS';break
            if master_status not in (GRB.OPTIMAL,GRB.TIME_LIMIT,GRB.SUBOPTIMAL,GRB.INTERRUPTED):
                reason=f'MP_UNRESOLVED_STATUS_{master_status}';break
            if master_bound is not None:
                lb=max(master_bound,lb) if lb is not None else master_bound
            elif master_solve['bound_error'] is not None:
                print('[MASTER] Certified bound not available; no global LB update: '
                      + master_solve['bound_error'],flush=True)
            note_gap(iteration,'master')
            persist_bounds()
            if gap(ub,lb) is not None and gap(ub,lb)<=args.gap:
                reason='CERTIFIED_GAP';break
            if master_solve['sol_count']==0:
                if deadline-time.monotonic()<=5.:
                    reason='TIME_LIMIT_UNRESOLVED';break
                mp_factor*=BUDGET_GROWTH;counters['MASTER_BUDGET_INCREASES']+=1
                print(f'[MASTER] No incumbent after {master_wall:.1f} s; next Master '
                      f'budget {args.mp_wall*mp_factor:g} s',flush=True)
                continue
            states={t:{f:int(y[f,t].X>0.5) for f in I.wps+I.dps} for t in I.periods}
            theta_at={(t,s):float(theta[t,s].X) for t in I.periods for s in I.scenarios}
            if observe_master is not None:
                observe_master(states,walls={(t,s):sp_wall_base*ip_factor[t,s]
                                             for t in I.periods for s in I.scenarios},
                               deadline=deadline-1.)
            all_records={};partial_records=all_records
            active_context.update({'facility_design':states,
                                   'master_best_bound':master_bound,
                                   'master_status':master_status,
                                   'theta_values':{f'{t}|{s}':theta_at[t,s]
                                                   for t in I.periods for s in I.scenarios}})
            new=0;lp_found=False;incomplete=False
            iteration_lp_started=time.perf_counter()
            iteration_bcp_elapsed=0.
            iteration_rcc=0;iteration_rank1=0;iteration_lp_slack=0.
            iteration_lp_cut_violation=0.;iteration_ip_cut_violation=0.
            iteration_feasibility_cuts=0
            iteration_lp_factor=None;iteration_ip_factor=None
            iteration_lp_increases=0;iteration_ip_increases=0;iteration_ip_not_budget=0
            lp_jobs=[];lp_tasks=[]
            for t in I.periods:
                for s in I.scenarios:
                    if deadline-time.monotonic()<=2.:incomplete=True;break
                    lpf=lp_factor[t,s]
                    facility_key=tuple(states[t][f] for f in I.wps+I.dps)
                    certificate_key=(t,s,facility_key)
                    cached=lp_certificates.get(certificate_key) if args.lp_certificate_cache else None
                    task=None
                    if cached is None:
                        task={'t':t,'s':s,'state':states[t],'budget':args.lp_wall*lpf,
                              'pricing_wall':args.pricing_wall*lpf,
                              'max_steps':int(math.ceil(args.max_cg_steps*lpf)),'rmp_wall':30.*lpf}
                        lp_tasks.append(task)
                    lp_jobs.append((t,s,lpf,certificate_key,cached,task))
                if deadline-time.monotonic()<=2.:break
            active_context.update({'stage':'LP_CG','lp_subproblems':len(lp_tasks),
                                   'lp_workers':lp_pool.n if lp_pool is not None else 1})
            active_context['stage']='LP_SP_SOLVING'
            if lp_pool is not None:
                lp_out=lp_pool.solve_all(lp_tasks,lp_e1_pools,deadline)
            else:
                lp_out=lp_local.solve_all(lp_tasks,deadline)
            for t,s,lpf,certificate_key,cached,task in lp_jobs:
                active_context.update({'stage':'LP_CG','period':t,'scenario':s,
                                       'completed_group_records':len(all_records)})
                if cached is not None:
                    rec=dict(cached)
                    rec.update({'cache_hit':True,'steps':0,'pricing_calls':0,
                                'rmp_seconds':0.,'pricing_seconds':0.,
                                'rmp_build_seconds':0.,'rmp_builds':0,'total_seconds':0.,
                                'columns_added':0})
                    lp_cache_stats['certificate_hits']+=1
                else:
                    out=lp_out.get((t,s))
                    if out is None:
                        # Not started: the clock ran out.
                        incomplete=True;continue
                    rec=out['rec']
                    if out['pool_hit']:
                        lp_cache_stats['pool_hits']+=1
                    if lp_pool is not None and out.get('pricing_stats'):
                        stats_add(_pricing.PRICING_STATS,out['pricing_stats'])
                    rec['cache_hit']=False
                    rec.update({'budget_factor':lpf,'budget_seconds':round(out['budget_seconds'],3),
                                'pricing_wall':task['pricing_wall'],'max_cg_steps':task['max_steps']})
                    iteration_lp_factor=max(lpf,iteration_lp_factor or lpf)
                    if lp_sp_needs_more_budget(rec['status']):
                        lp_factor[t,s]=lpf*BUDGET_GROWTH
                        counters['LP_BUDGET_INCREASES']+=1;iteration_lp_increases+=1
                    lp_cache_stats['route_columns_added']+=rec.get('columns_added',0)
                    lp_cache_stats['rmp_builds']+=rec.get('rmp_builds',0)
                    lp_cache_stats['rmp_build_seconds']+=rec.get('rmp_build_seconds',0.)
                    if rec['status']=='LP_DUAL_CERTIFIED' and args.lp_certificate_cache:
                        lp_certificates[certificate_key]=dict(rec)
                all_records[f'{t}|{s}']={'lp':rec}
                counters['LP_RMP_SECONDS']+=rec.get('rmp_seconds',0.)
                counters['LP_PRICING_SECONDS']+=rec.get('pricing_seconds',0.)
                if not rec['cache_hit']:
                    for d,dp_metrics in rec.get('pricing_by_dp',{}).items():
                        for metric in counters['LP_PRICING_BY_DP'][d]:
                            counters['LP_PRICING_BY_DP'][d][metric]+=dp_metrics.get(metric,0)
                if rec.get('slack_sum') is not None:
                    iteration_lp_slack+=rec['slack_sum']
                counters['LP_HEUR_PRICING_ROUNDS']+=rec.get('heur_pricing_rounds',0)
                counters['LP_HEUR_PRICING_SECONDS']+=rec.get('heur_pricing_seconds',0.)
                if rec['status']!='LP_DUAL_CERTIFIED':
                    incomplete=True;continue
                if rec['objective']>theta_at[t,s]+args.cut_tol:
                    const=rec['constant'];coeff=rec['coefficients']
                    key=('LP',t,s,tuple((f,round(coeff[f],7)) for f in I.wps+I.dps),round(const,7))
                    if key not in seen:
                        mp.addConstr(theta[t,s]>=const+gp.quicksum(coeff[f]*y[f,t] for f in I.wps+I.dps),
                                     name=f'LP_OC_{iteration}_{t}_{s}')
                        seen.add(key);counters['LP_DUAL']+=1;new+=1;lp_found=True
                        iteration_lp_cut_violation+=rec['objective']-theta_at[t,s]
            for t,s,lpf,certificate_key,cached,task in lp_jobs:
                out=lp_out.get((t,s)) if task is not None else None
                if out is not None and out['e1_added']:
                    lp_local.merge_e1(t,out['e1_added'])
            iteration_lp_elapsed=time.perf_counter()-iteration_lp_started
            if not lp_found:
                candidate_plans={};candidate_full=True
                for t in I.periods:
                    for s in I.scenarios:
                        if deadline-time.monotonic()<=2.:candidate_full=False;break
                        ipf=ip_factor[t,s]
                        wall=min(sp_wall_base*ipf,deadline-time.monotonic()-1)
                        state=states[t]
                        state_key=(t,s,tuple(state[f] for f in I.wps+I.dps))
                        seed=None
                        active_context.update({'stage':'IP_BCP','period':t,'scenario':s,
                                               'completed_group_records':len(all_records)})
                        bcp_started=time.perf_counter()
                        cached=ip_sp_cache.get(state_key) if args.ip_sp_cache else None
                        cache_hit=cached is not None and cached['status'] in IP_SP_CACHE_FINAL
                        if cache_hit:
                            result=BCPResult(cached['status'],cached['LB'],cached['UB'],
                                             cached['E1'],cached['E2'],{'ip_sp_cache_hit':True})
                            counters['IP_SP_CACHE_HITS']+=1
                        else:
                            if cached is not None and cached.get('seed') is not None:
                                seed=cached['seed'];counters['IP_SP_CACHE_SEEDS']+=1
                            iteration_ip_factor=max(ipf,iteration_ip_factor or ipf)
                            result=ip_sp(I,t,s,state,deadline=min(deadline-1.,time.monotonic()+wall),
                                         inherited_seed=seed,theta=theta_at[t,s],tol=args.cut_tol)
                            if args.ip_sp_cache:
                                _ip_sp_cache_store(ip_sp_cache,I,state_key,state,result)
                        iteration_bcp_elapsed+=time.perf_counter()-bcp_started
                        open_set=tuple(state[f] for f in I.wps+I.dps)
                        solved_before=ip_solved_sets.setdefault((t,s),set())
                        repeat=open_set in solved_before
                        subset=(not repeat) and any(all(a<=b for a,b in zip(open_set,other))
                                                    for other in solved_before)
                        solved_before.add(open_set)
                        counters['IP_SP_CALLS']+=1
                        counters['IP_SP_REPEATS']+=int(repeat)
                        counters['IP_SP_SUBSETS']+=int(subset)
                        ip_call_log.append({'iteration':iteration,'period':t,'scenario':s,
                                            'open_set':'+'.join(f for f in I.wps+I.dps if state[f]),
                                            'repeat':repeat,'subset_of_solved':subset,
                                            'cache_hit':cache_hit,
                                            'status':result.status,'LB':result.lower_bound,
                                            'UB':result.upper_bound,'theta':theta_at[t,s],
                                            'seconds':round(time.perf_counter()-bcp_started,3),
                                            'nodes':result.stats.get('nodes',0),
                                            'budget_factor':None if cache_hit else ipf,
                                            'wall_seconds':None if cache_hit else round(wall,3),
                                            'reason':result.stats.get('reason'),
                                            'native_peak_private_mb':result.stats.get('native_peak_private_mb')})
                        rec={'status':result.status,'LB':result.lower_bound,'UB':result.upper_bound,'stats':result.stats}
                        if result.status not in ('OPTIMAL_CERTIFIED','PROVEN_INFEASIBLE','EARLY_ACCEPT_FEASIBLE'):
                            incomplete=True
                            counters['IP_SP_INCOMPLETE']+=1
                        all_records.setdefault(f'{t}|{s}',{})['ip']=rec
                        counters['IP_EARLY_ACCEPTS']+=int(result.status=='EARLY_ACCEPT_FEASIBLE')
                        counters['BCP_NODES']+=result.stats.get('nodes',0)
                        counters['E2_COLUMNS']+=result.stats.get('generated_columns',0)
                        counters['RCC']+=result.stats.get('rcc_cuts',0)
                        counters['RANK1']+=result.stats.get('rank1_cuts',0)
                        iteration_rcc+=result.stats.get('rcc_cuts',0)
                        iteration_rank1+=result.stats.get('rank1_cuts',0)
                        if result.status=='PROVEN_INFEASIBLE':
                            key=('NO_GOOD',t,tuple(state[f] for f in I.wps+I.dps))
                            if key not in seen:
                                mp.addConstr(opened_outside(gp,I,y,t,state)>=1,
                                             name=f'IP_FC_{iteration}_{t}_{s}')
                                seen.add(key);counters['IP_FEASIBILITY']+=1;new+=1
                                iteration_feasibility_cuts+=1
                            candidate_full=False
                        else:
                            if result.lower_bound is not None and result.lower_bound>theta_at[t,s]+args.cut_tol:
                                key=('IP_OC',t,s,tuple(state[f] for f in I.wps+I.dps),round(result.lower_bound,7))
                                if key not in seen:
                                    mp.addConstr(theta[t,s]>=max(0.,result.lower_bound)*(1-opened_outside(gp,I,y,t,state)),
                                                 name=f'IP_OC_{iteration}_{t}_{s}')
                                    seen.add(key);counters['IP_OPTIMALITY']+=1;new+=1
                                    iteration_ip_cut_violation+=result.lower_bound-theta_at[t,s]
                            if result.upper_bound is None or result.E1 is None or result.E2 is None:
                                candidate_full=False
                            else:
                                aud=audit_sp(I,t,s,[w for w in I.wps if state[w]],[d for d in I.dps if state[d]],
                                             result.E1,result.E2)
                                if not aud['valid'] or abs(aud['objective']-result.upper_bound)>max(1e-3,1e-6*abs(result.upper_bound)):
                                    candidate_full=False;rec['status']='FAILED_INDEPENDENT_AUDIT';incomplete=True
                                else:
                                    candidate_plans[f'{t}|{s}']={'E1':result.E1,'E2':result.E2,
                                                                  'objective':aud['objective']}
                        if not cache_hit and rec['status'] not in IP_SP_SETTLED:
                            if ip_sp_needs_more_budget(rec['status'],result.stats):
                                ip_factor[t,s]=ipf*BUDGET_GROWTH
                                counters['IP_BUDGET_INCREASES']+=1;iteration_ip_increases+=1
                            else:
                                counters['IP_SP_NOT_A_BUDGET']+=1;iteration_ip_not_budget+=1
                    if deadline-time.monotonic()<=2.:break
                if candidate_full and len(candidate_plans)==len(I.periods)*len(I.scenarios):
                    value=stage1_cost(I,states)+sum(I.probabilities[s]*candidate_plans[f'{t}|{s}']['objective']
                                                    for t in I.periods for s in I.scenarios)
                    if ub is None or value<ub:
                        elapsed=time.monotonic()-started
                        first=elapsed if first_feasible_seconds is None else first_feasible_seconds
                        audit=publish_incumbent(args.output,I,states,candidate_plans,value,lb,
                                                iteration,elapsed,first,manifest,freeze=args.freeze)
                        ub=value;design=states;plans=candidate_plans
                        incumbent_audit=audit;first_feasible_seconds=first
                        persist_bounds()
            mp.update();last_groups=all_records
            last_groups_meta={
                'completed_iteration':iteration,
                'facility_design':states,
                'master_status':master_status,
                'master_best_bound':master_bound,
                'global_lower_bound':lb,'global_upper_bound':ub,
                'theta_values':{f'{t}|{s}':theta_at[t,s]
                                for t in I.periods for s in I.scenarios},
                'note':'These groups belong to this candidate Master facility design, not necessarily to the global incumbent UB.'
            }
            row={'iteration':iteration,'elapsed':round(time.monotonic()-started,2),'LB':lb,'UB':ub,
                 'gap':gap(ub,lb),'new_cuts':new,'lp_cuts':counters['LP_DUAL'],
                 'ip_cuts':counters['IP_OPTIMALITY']+counters['IP_FEASIBILITY'],
                 'master_seconds':round(master_seconds,3),
                 'lp_stage_seconds':round(iteration_lp_elapsed,3),
                 'bcp_stage_seconds':round(iteration_bcp_elapsed,3),
                 'lp_total_slack':round(iteration_lp_slack,7),
                 'rcc_added':iteration_rcc,'rank1_added':iteration_rank1,
                 'benders_lp_cut_violation_sum':round(iteration_lp_cut_violation,5),
                 'benders_ip_cut_violation_sum':round(iteration_ip_cut_violation,5),
                 'benders_feasibility_cuts':iteration_feasibility_cuts,
                 'incomplete_subproblem':bool(incomplete),
                 'master_status':master_status,
                 'master_budget_factor':mp_factor_used,
                 'master_wall_seconds':round(master_wall,3),
                 'lp_budget_factor':iteration_lp_factor,
                 'ip_budget_factor':iteration_ip_factor,
                 'lp_budget_increases':iteration_lp_increases,
                 'ip_budget_increases':iteration_ip_increases,
                 'ip_not_budget_unresolved':iteration_ip_not_budget,
                 'lp_cache_pool_hits':lp_cache_stats['pool_hits'],
                 'lp_cache_certificate_hits':lp_cache_stats['certificate_hits'],
                 'lp_reused_columns_added':lp_cache_stats['route_columns_added'],
                 'lp_rmp_builds':lp_cache_stats['rmp_builds']}
            iters.append(row)
            note_gap(iteration,'iteration')
            dump(args.output/'progress.json',{'status':'RUNNING','latest':row,'counters':counters,'lp_cache_stats':lp_cache_stats,
                                              'gap_milestones':gap_milestones,
                                              'direction2_backend_stats':backend_stats(),'manifest':manifest})
            dump(args.output/'last_groups.json',all_records)
            dump(args.output/'last_groups_meta.json',last_groups_meta)
            active_context.update({'stage':'ITERATION_COMPLETED',
                                   'completed_iterations':len(iters)})
            _write_csv_atomic(args.output/'iterations.csv',iters,fieldnames=list(row))
            if ip_call_log:
                _write_csv_atomic(args.output/'ip_calls.csv',ip_call_log)
            gap_text=(f'{100*row["gap"]:.4f}%' if row['gap'] is not None else 'N/A')
            print(f'[LBBD] #{iteration} LB={lb} UB={ub} '
                  f'gap={row["gap"]} gap_percent={gap_text} '
                  f'cuts+{new}',flush=True)
            if gap(ub,lb) is not None and gap(ub,lb)<=args.gap:
                reason='CERTIFIED_GAP';break
            master_optimal=master_status==GRB.OPTIMAL
            if master_needs_more_budget(master_optimal,master_solve['sol_count'],new):
                mp_factor*=BUDGET_GROWTH;counters['MASTER_BUDGET_INCREASES']+=1
            unfixable=(not new and incomplete and master_optimal and iteration_ip_not_budget>0
                       and iteration_lp_increases==0 and iteration_ip_increases==0)
            unfixable_repeat=unfixable and unfixable_design==states
            unfixable_design=states if unfixable else None
            action=iteration_next_action(new,incomplete,deadline-time.monotonic(),
                                         master_unsettled=not master_optimal,
                                         unfixable_repeat=unfixable_repeat)
            if action=='RETRY_INCOMPLETE':
                counters['RETRY_ITERATIONS']+=1
                print('[LBBD] No new cut; '+('a subproblem is not certified' if incomplete
                                             else 'the Master hit its time limit')
                      +f': retry with larger budgets (LP factor max {max(lp_factor.values()):g}, '
                      f'IP factor max {max(ip_factor.values()):g}, Master factor {mp_factor:g})'
                      +(f'; {iteration_ip_not_budget} IP-SP not fixable by budget' if iteration_ip_not_budget else ''),
                      flush=True)
                continue
            if action!='CONTINUE':
                reason=action
                break
        else:reason='ITERATION_LIMIT'
    except BaseException as exc:
        reason='INTERRUPTED' if isinstance(exc,KeyboardInterrupt) else 'ERROR'
        error_details={
            'status':reason,'exception_type':type(exc).__name__,
            **classify_runtime_failure(exc),
            'exception_message':str(exc),'traceback':traceback.format_exc(),
            'active_context':active_context,
            'completed_iterations':len(iters),
            'elapsed_seconds':time.monotonic()-started,
            'diagnostic_directory':os.environ.get('CAPSTONE_DIAGNOSTIC_DIR',str(args.output)),
            'note':'No successful subproblem certificate was asserted for the interrupted group.'
        }
        if error_details.get('failure_category') == 'WLS_TLS_UNTRUSTED_ROOT':
            print('[WLS_TLS_ERROR] Windows does not trust the HTTPS certificate '
                  'chain for token.gurobi.com (Gurobi WLS licence server). '
                  'No pricing certificate was issued.', flush=True)
        raise
    finally:
        if reason=='RUNNING':
            reason='TIME_LIMIT' if deadline-time.monotonic()<=2. else 'UNRESOLVED_EARLY_STOP'
        try:
            recorded_gap=gap(ub,lb)
        except Exception as bound_exc:
            recorded_gap=None
            if error_details is None:
                reason='ERROR'
                error_details={'status':reason,'exception_type':type(bound_exc).__name__,
                               'exception_message':str(bound_exc),
                               'active_context':active_context,
                               'completed_iterations':len(iters)}
        result={'status':reason,'time_seconds':time.monotonic()-started,'UB':ub,'LB':lb,'gap':recorded_gap,
                'facility_design':design,'routes':plans,'audit':incumbent_audit,
                'first_feasible_seconds':first_feasible_seconds,
                'sampled_peak_tree_rss_bytes':heartbeat.peak_rss,
                'counters':counters,'iterations':len(iters),
                'scope':'SOURCE_ROUTE_PATTERN_MODEL_WITH_E1_PER_PATTERN_DOMINANCE_BOUND',
                'not_claimed':NOT_CLAIMED,
                'manifest':manifest,
                'completed_iterations':len(iters),
                'active_context_at_stop':active_context,
                'checkpoint_resume_supported':False,
                'lp_cache_stats':lp_cache_stats,
                'gap_milestones':gap_milestones,
                'lp_workers_used':lp_pool.n if lp_pool is not None else 1,
                'lp_workers_peak_private_mb':lp_pool.peak_private_mb if lp_pool is not None else None,
                'lp_workers_peak_working_set_mb':lp_pool.peak_working_set_mb if lp_pool is not None else None,
                'budget_factors':{'master':mp_factor,
                                  'lp':{f'{t}|{s}':f for (t,s),f in lp_factor.items()},
                                  'ip':{f'{t}|{s}':f for (t,s),f in ip_factor.items()}},
                'pricing_engine_stats':dict(_pricing.PRICING_STATS),
                'direction2_backend_stats':backend_stats(),
                'bound_certification_note':(
                    'Bounds remain provisional after a runtime exception; the interrupted group has no certificate.'
                    if error_details else 'Bounds apply only to the route-pattern model encoded by this solver.'
                )}
        if error_details is not None:
            result['error_type']=error_details.get('exception_type')
            result['error_message']=error_details.get('exception_message')
        try:
            if error_details is not None:
                dump(args.output/'error.json',error_details)
                dump(args.output/'partial_groups_error.json',{
                    'active_context':active_context,
                    'partial_group_records':partial_records,
                    'note':'Partial groups do NOT constitute a completed LBBD iteration.'
                })
            dump(args.output/'result.json',result,durable=True)
            if recorded_gap is not None or ub is None or lb is None:
                persist_bounds(reason)
            dump(args.output/'progress.json',{
                'status':reason,
                'latest':iters[-1] if iters else None,
                'LB':lb,'UB':ub,'gap':recorded_gap,
                'counters':counters,'lp_cache_stats':lp_cache_stats,
                'gap_milestones':gap_milestones,
                'direction2_backend_stats':backend_stats(),'manifest':manifest,
                'active_context_at_stop':active_context,
                'error_type':error_details.get('exception_type') if error_details else None,
                'error_message':error_details.get('exception_message') if error_details else None,
                'result_file':str(args.output/'result.json'),
            })
        except Exception as report_exc:
            print(f'[REPORT_WRITE_FAILED] {report_exc!r}',flush=True)
            if error_details is None:raise
        finally:
            heartbeat.close(reason)
            if lp_pool is not None:
                try:lp_pool.close()
                except Exception as close_exc:print(f'[LP_WORKERS_CLOSE_WARNING] {close_exc!r}',flush=True)
            try:mp.dispose()
            except Exception as dispose_exc:print(f'[MASTER_DISPOSE_WARNING] {dispose_exc!r}',flush=True)
    print('[FINISH]',json.dumps({k:result[k] for k in ('status','UB','LB','gap','time_seconds')},ensure_ascii=False),flush=True)
    return result

def parser():
    p=argparse.ArgumentParser(description='Direction 2: WS-LBBD + BaPCod native BCP IP-SP')
    p.add_argument('--data',type=Path,default=ROOT/'instances'/'instance_3_2_4_15_3.json')
    p.add_argument('--output',type=Path,default=ROOT/'results')
    p.add_argument('--solve',action='store_true',help='Without this flag, preflight only (no license needed)')
    p.add_argument('--freeze',action='store_true',help='Fix facility status to input open_pattern')
    p.add_argument('--wall',type=float,default=25200,
                   help='Total time limit (s); the only budget a run needs (72 h = 259200)')
    p.add_argument('--gap',type=float,default=1e-6,
                   help='Stop when (UB-LB)/max(1,|UB|) <= this (default 1e-6; 0.0005 = 0.05%%)')
    p.add_argument('--threads',type=int,default=2,help='Gurobi threads (Master, LP-SP)')
    p.add_argument('--lp-workers',type=int,default=1,
                   help='Worker processes for the LP-SPs of an iteration (1 = in this process); '
                        'each (t, s) stays on one worker')
    p.add_argument('--master-threads',type=int,default=0,
                   help='Gurobi threads of the Master (0 = --threads)')
    p.add_argument('--mp-wall',type=float,default=60,help='Master base time limit (s)')
    p.add_argument('--lp-wall',type=float,default=240,help='LP-SP column generation base time limit (s)')
    p.add_argument('--sp-wall',type=float,default=None,
                   help='IP-SP (BaPCod) base time limit (s); default auto clamp(wall/86.4, 900, 3000): '
                        '900 s up to 21.6 h, 3000 s at 72 h (Ben protocol)')
    p.add_argument('--pricing-wall',type=float,default=30,help='Base time limit of one exact LP-SP pricing call (s)')
    p.add_argument('--pricing-engine',choices=('labeling','milp'),default='labeling',
                   help='Exact LP-SP E2 pricing: backward ESPPRC labeling (MILP fallback) or original MILP')
    p.add_argument('--pricing-max-columns',type=int,default=20,
                   help='Verified negative E2 columns returned per exact pricing call')
    p.add_argument('--e1-enumeration-limit',type=int,default=5000,
                   help='LP-SP: complete E1 universe up to this many patterns; above it '
                        'E1 patterns are generated by exact E1 pricing (any DP count)')
    p.add_argument('--max-cg-steps',type=int,default=500,help='Base CG step limit of one LP-SP call')
    p.add_argument('--elastic-penalty',type=float,default=100000.,
                   help='Auxiliary elastic-LP penalty, NOT original objective (default 100000)')
    p.add_argument('--heuristic-pricing',dest='heuristic_pricing',action='store_true',default=True,
                   help='Heuristic-first / exact-last E2 pricing in the LP-SP column generation (default)')
    p.add_argument('--no-heuristic-pricing',dest='heuristic_pricing',action='store_false')
    p.add_argument('--heuristic-arc-k',type=int,default=6,
                   help='Predecessors kept per customer by the heuristic pricing network')
    p.add_argument('--initial-greedy',dest='initial_greedy',action='store_true',default=True,
                   help='Nearest-neighbour + savings starting E2 columns of the LP-SP (default)')
    p.add_argument('--no-initial-greedy',dest='initial_greedy',action='store_false')
    p.add_argument('--cut-tol',type=float,default=1e-5)
    p.add_argument('--lp-incremental',dest='lp_incremental',action='store_true',default=True,
                   help='Keep one Gurobi LP RMP and add E2 columns incrementally within CG')
    p.add_argument('--no-lp-incremental',dest='lp_incremental',action='store_false',
                   help='Legacy: rebuild outer LP RMP after every new column batch')
    p.add_argument('--lp-route-cache',dest='lp_route_cache',action='store_true',default=True)
    p.add_argument('--no-lp-route-cache',dest='lp_route_cache',action='store_false')
    p.add_argument('--lp-certificate-cache',dest='lp_certificate_cache',action='store_true',default=True)
    p.add_argument('--no-lp-certificate-cache',dest='lp_certificate_cache',action='store_false')
    p.add_argument('--iterations',type=int,default=10**9)
    p.add_argument('--ip-sp-cache',dest='ip_sp_cache',action='store_true',default=True,
                   help='Reuse certified IP-SP results per (t,s,open set) (default)')
    p.add_argument('--no-ip-sp-cache',dest='ip_sp_cache',action='store_false')
    return p
