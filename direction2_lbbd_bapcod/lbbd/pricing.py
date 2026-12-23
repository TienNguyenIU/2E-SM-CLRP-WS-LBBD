from __future__ import annotations
from dataclasses import dataclass
from math import isfinite
from datetime import datetime, timezone
import json, os, re, time
from pathlib import Path
from .routes import make_e2_route,RoutingCut
from .rmp import feature_coeff

@dataclass
class PricingOutcome:
    status:str
    route:object|None=None
    reduced_cost:float|None=None
    certified_no_negative:bool=False
    certified_bound:float|None=None
    numeric_retry:bool=False
    routes:tuple=()
    engine:str='milp'


PRICING_ENGINE=os.environ.get('CAPSTONE_PRICING_ENGINE','labeling')
PRICING_MAX_COLUMNS=int(os.environ.get('CAPSTONE_PRICING_MAX_COLUMNS','20'))
MILP_MIN_SECONDS=.05
PRICING_STATS={'labeling_calls':0,'labeling_seconds':0.,'milp_calls':0,
               'milp_seconds':0.,'fallbacks':{},
               'heuristic_calls':0,'heuristic_seconds':0.,'heuristic_hits':0}


def price_e2_heuristic(I,t,s,dp,duals,branch,cuts,*,phase='cost',arc_k=6,
                       max_routes=None,tol=1e-6):
    from .labeling import price_e2_labeling
    tick=time.perf_counter()
    try:
        res=price_e2_labeling(I,t,s,dp,duals,branch,cuts,phase=phase,tol=tol,
                              max_routes=max_routes or PRICING_MAX_COLUMNS,
                              heuristic=True,arc_k=arc_k)
    finally:
        PRICING_STATS['heuristic_calls']+=1
        PRICING_STATS['heuristic_seconds']+=time.perf_counter()-tick
    if res.status!='OK' or not res.routes:
        return None
    PRICING_STATS['heuristic_hits']+=1
    best,value=res.routes[0]
    return PricingOutcome('NEGATIVE_COLUMN',best,value,False,None,False,
                          tuple(r for r,_ in res.routes),'heuristic')


def price_e2_mip(I,t,s,dp,duals,branch,cuts,*,phase='cost',time_limit=30.0,threads=1,tol=1e-6):
    deadline=time.monotonic()+max(0.,float(time_limit))
    if PRICING_ENGINE=='labeling':
        from .labeling import price_e2_labeling, NG_SIZE_LARGE, LARGE_CUSTOMERS
        large=len(I.customers)>LARGE_CUSTOMERS
        tick=time.perf_counter()
        res=price_e2_labeling(I,t,s,dp,duals,branch,cuts,phase=phase,tol=tol,
                              max_routes=PRICING_MAX_COLUMNS,
                              time_limit=max(.05,float(time_limit)),
                              ng_size=(NG_SIZE_LARGE if large else 0),completion=large)
        PRICING_STATS['labeling_calls']+=1
        PRICING_STATS['labeling_seconds']+=time.perf_counter()-tick
        PRICING_STATS['dssr_iterations']=PRICING_STATS.get('dssr_iterations',0)+res.dssr_iterations
        PRICING_STATS['labels_pruned']=PRICING_STATS.get('labels_pruned',0)+res.pruned
        if res.status=='OK':
            if res.min_rc is None:
                return PricingOutcome('PROVEN_NO_ROUTE',certified_no_negative=True,
                                      certified_bound=(-tol if res.pruned else 0.),
                                      engine='labeling')
            if res.routes:
                best,value=res.routes[0]
                return PricingOutcome('NEGATIVE_COLUMN',best,value,False,res.min_rc,False,
                                      tuple(r for r,_ in res.routes),'labeling')
            if res.min_rc>=-tol:
                return PricingOutcome('NO_NEGATIVE_CERTIFIED',None,res.min_rc,True,
                                      res.min_rc,False,(),'labeling')
            reason='NEGATIVE_MIN_WITHOUT_ROUTE'
        else:
            reason=res.reason
        PRICING_STATS['fallbacks'][reason]=PRICING_STATS['fallbacks'].get(reason,0)+1
    remaining=deadline-time.monotonic()
    if remaining<=MILP_MIN_SECONDS:
        PRICING_STATS['milp_skipped_no_time']=PRICING_STATS.get('milp_skipped_no_time',0)+1
        return PricingOutcome('PRICING_UNRESOLVED_BUILD_DEADLINE')
    tick=time.perf_counter()
    try:
        return price_e2_milp(I,t,s,dp,duals,branch,cuts,phase=phase,
                             time_limit=remaining,threads=threads,tol=tol)
    finally:
        PRICING_STATS['milp_calls']+=1
        PRICING_STATS['milp_seconds']+=time.perf_counter()-tick


def route_reduced_cost(route,duals,cuts,phase):
    dp=route.dp
    value=(route.cost if phase!='phase1' else 0.)
    value-=duals['e2_count'][dp]
    value-=duals.get('gamma_e2',0.)
    value-=duals.get('e2_veh',{}).get(dp,0.)
    value-=duals['dp_cap'][dp]*route.load
    value+=duals['balance'][dp]*route.load
    value-=sum(duals['cover'][j] for j in route.stops)
    for cut in cuts:
        if cut.kind=='RCC':value-=duals['rcc'][cut.token()]*cut.coefficient(route)
        else:value-=duals['rank1'][cut.token()]*cut.coefficient(route)
    for feat,pi in duals.get('branch',[]):value-=pi*feature_coeff(route,feat)
    value-=duals.get('forced',{}).get(route.key,0.)
    return float(value)


class PricingReducedCostMismatch(ArithmeticError):
    pass


def _pricing_agrees(solver_objective, reconstructed):
    return (isfinite(solver_objective) and isfinite(reconstructed)
            and abs(solver_objective-reconstructed)
            <= max(1e-4, abs(reconstructed)*1e-5))


def _configure_numeric_integrity(model, *, strict=False):
    model.Params.IntegralityFocus=1
    model.Params.IntFeasTol=1e-9
    model.Params.FeasibilityTol=1e-9 if strict else 1e-8
    model.Params.OptimalityTol=1e-9 if strict else 1e-8
    model.Params.NumericFocus=3 if strict else 2
    if strict:
        model.Params.Aggregate=0


def _extract_route_solution(model, I,t,s,dp,H,arcs,x,duals,cuts,phase):
    if model.SolCount<=0:
        return None,None
    nxt={a:b for a,b in arcs if float(x[a,b].X)>.5}
    stops=[];cur=dp
    for _ in range(len(H)+1):
        cur=nxt.get(cur)
        if cur==dp:break
        if cur is None or cur in stops:break
        stops.append(cur)
    if cur!=dp or not stops:
        return None,None
    best=make_e2_route(I,t,s,dp,stops)
    return best,route_reduced_cost(best,duals,cuts,phase)


def _numeric_retry_needed(model, value, bound, tol):
    if value is not None and not _pricing_agrees(float(model.ObjVal),value):
        return True
    if (model.SolCount>0 and value is None and bound is not None and bound < -tol):
        return True
    return False


def _can_certify_no_negative(bound, tol):
    return bound is not None and isfinite(bound) and bound>=-tol


def _safe_name(value):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value))


def _pricing_breakdown(route, duals, cuts, phase):
    dp=route.dp
    parts={
        'route_cost': float(route.cost if phase != 'phase1' else 0.),
        'e2_count': -float(duals['e2_count'][dp]),
        'gamma_e2': -float(duals.get('gamma_e2', 0.)),
        'e2_vehicle_branch': -float(duals.get('e2_veh', {}).get(dp, 0.)),
        'dp_capacity': -float(duals['dp_cap'][dp])*float(route.load),
        'dp_balance': float(duals['balance'][dp])*float(route.load),
        'customer_coverage': -sum(float(duals['cover'][j]) for j in route.stops),
        'rcc': -sum(float(duals['rcc'][c.token()])*c.coefficient(route)
                    for c in cuts if c.kind=='RCC'),
        'rank1': -sum(float(duals['rank1'][c.token()])*c.coefficient(route)
                      for c in cuts if c.kind=='R1'),
        'branch': -sum(float(pi)*feature_coeff(route, feat)
                       for feat,pi in duals.get('branch', [])),
        'forced': -float(duals.get('forced', {}).get(route.key, 0.)),
    }
    parts['sum']=float(sum(parts.values()))
    return parts


def _validate_pricing_cost(*, m, route, reconstructed, duals, cuts, branch,
                           I, t, s, dp, phase, arcs, x, flow, bound):
    solver_obj=float(m.ObjVal)
    tolerance=max(1e-4,abs(reconstructed)*1e-5)
    if isfinite(solver_obj) and isfinite(reconstructed) and abs(reconstructed-solver_obj)<=tolerance:
        return

    raw_arc_cost=0.0
    if phase!='phase1':
        raw_arc_cost=I.w_c*I.f2(t)+sum(
            (I.w_c*I.money2[t][a,b]+I.w_e*I.distance(a,b)*I.a2)*float(x[a,b].X)
            +I.w_e*I.distance(a,b)*I.b2*float(flow[a,b].X)
            for a,b in arcs
        )
    try:
        breakdown=_pricing_breakdown(route,duals,cuts,phase)
    except Exception as exc:
        breakdown={'error':repr(exc)}
    report={
        'error':'PRICING_REDUCED_COST_MISMATCH',
        'timestamp_utc':datetime.now(timezone.utc).isoformat(),
        'period':t,'scenario':s,'dp':dp,'phase':phase,
        'model_status':int(m.Status),'solver_objective':solver_obj,
        'reconstructed_reduced_cost':float(reconstructed),
        'signed_delta':float(reconstructed-solver_obj),
        'allowed_tolerance':tolerance,
        'maximum_arc_integrality_residual':max(
            (abs(float(x[a,b].X)-round(float(x[a,b].X))) for a,b in arcs),default=0.),
        'small_nonzero_arc_values':[
            {'a':a,'b':b,'x':float(x[a,b].X),'flow':float(flow[a,b].X)}
            for a,b in arcs if 0<float(x[a,b].X)<1e-5
        ],
        'solver_raw_arc_cost':float(raw_arc_cost),
        'route_raw_cost':float(route.cost),
        'route_path':list(route.path),'route_load':float(route.load),
        'route_breakdown':breakdown,
        'selected_arcs':[
            {'a':a,'b':b,'x':float(x[a,b].X),'flow':float(flow[a,b].X)}
            for a,b in arcs if float(x[a,b].X)>1e-6 or abs(float(flow[a,b].X))>1e-6
        ],
        'active_cuts':[
            {'kind':c.kind,'subset':list(c.subset),'rhs':c.rhs,
             'route_coefficient':c.coefficient(route),
             'dual':float(duals['rcc' if c.kind=='RCC' else 'rank1'][c.token()])}
            for c in cuts
        ],
        'branch_features':[list(f) for f in branch.features],
        'banned_routes':[[d,list(stops)] for d,stops in branch.banned_routes],
        'forced_routes':[[d,list(stops)] for d,stops in branch.forced_routes],
        'duals_repr':repr(duals),
        'solver_certified_bound':bound,
        'note':'Mismatch is NOT resolved by this diagnostic; no pricing certificate was issued.',
    }
    filepath='(diagnostic could not be written)'
    try:
        dest=Path(os.environ.get('CAPSTONE_DIAGNOSTIC_DIR') or
                  Path(__file__).resolve().parents[1]/'results')
        dest.mkdir(parents=True,exist_ok=True)
        stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')
        name=f'pricing_rc_mismatch_t{_safe_name(t)}_{_safe_name(s)}_{_safe_name(dp)}_{_safe_name(phase)}_{stamp}.json'
        path=dest/name
        tmp=path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report,indent=2,ensure_ascii=False,default=str),encoding='utf-8')
        tmp.replace(path)
        filepath=str(path)
    except Exception as exc:
        filepath=f'WRITE_FAILED: {exc!r}'
    finally:
        m.dispose()
    raise PricingReducedCostMismatch(
        f'pricing reduced-cost mismatch reconstructed={reconstructed:.12g}, '
        f'Gurobi={solver_obj:.12g}, delta={reconstructed-solver_obj:.12g}, '
        f'phase={phase}, t={t}, s={s}, dp={dp}; diagnostics={filepath}'
    )


def price_e2_milp(I,t,s,dp,duals,branch,cuts,*,phase='cost',time_limit=30.0,threads=1,tol=1e-6):
    import gurobipy as gp
    from gurobipy import GRB
    H=tuple(I.customers)
    arcs=[(dp,j) for j in H]+[(j,dp) for j in H]+[(i,j) for i in H for j in H if i!=j]
    started_at=time.monotonic()
    hard_deadline=started_at+max(0.,float(time_limit))
    m=gp.Model(f'E2_pricing_{dp}_{t}_{s}')
    m.Params.OutputFlag=0;m.Params.Threads=int(threads);m.Params.TimeLimit=max(.001,time_limit)
    m.Params.MIPGap=0.;m.Params.MIPGapAbs=1e-8
    _configure_numeric_integrity(m)
    x=m.addVars(arcs,vtype=GRB.BINARY,name='arc')
    v=m.addVars(H,vtype=GRB.BINARY,name='visit')
    flow=m.addVars(arcs,lb=0.,name='load')
    order=m.addVars(H,lb=0,ub=len(H),name='order')
    Q=gp.quicksum
    m.addConstr(Q(x[dp,j] for j in H)==1)
    m.addConstr(Q(x[j,dp] for j in H)==1)
    m.addConstr(Q(I.demand[t,s,j]*v[j] for j in H)<=I.q2)
    for j in H:
        if I.demand[t,s,j]>I.q2+1e-8:
            m.addConstr(v[j]==0, name=f'oversized_demand_{j}')
        m.addConstr(Q(x[a,j] for a in (dp,)+tuple(i for i in H if i!=j))==v[j])
        m.addConstr(Q(x[j,b] for b in (dp,)+tuple(i for i in H if i!=j))==v[j])
        m.addConstr(Q(flow[a,j] for a in (dp,)+tuple(i for i in H if i!=j))
                    -Q(flow[j,b] for b in H if b!=j)==I.demand[t,s,j]*v[j])
        m.addConstr(order[j]>=v[j]);m.addConstr(order[j]<=len(H)*v[j])
        m.addConstr(flow[j,dp]==0)
    for a,b in arcs:
        m.addConstr(flow[a,b]<=I.q2*x[a,b])
        if a in H and b in H:
            m.addConstr(order[b]>=order[a]+1-len(H)*(1-x[a,b]))
    for kind,bdep,a,b,side in branch.features:
        if bdep!=dp or side!=0:continue
        if kind=='assign':m.addConstr(v[a]==0)
        if kind=='arc':m.addConstr(x[a,b]==0)
    for a,b in branch.eliminated_for(dp):
        if (a,b) in x:m.addConstr(x[a,b]==0)
    for bdep,stops in branch.banned_routes:
        if bdep!=dp:continue
        path=(dp,)+tuple(stops)+(dp,)
        edge_set=list(zip(path[:-1],path[1:]))
        m.addConstr(Q(x[a,b] for a,b in edge_set)<=len(edge_set)-1)
    obj=gp.LinExpr()
    if phase!='phase1':
        obj+=I.w_c*I.f2(t)
    for a,b in arcs:
        if phase!='phase1':
            obj+=(I.w_c*I.money2[t][a,b]+I.w_e*I.distance(a,b)*I.a2)*x[a,b]
            obj+=I.w_e*I.distance(a,b)*I.b2*flow[a,b]
    obj-=duals['e2_count'][dp]
    obj-=duals.get('gamma_e2',0.)
    obj-=duals.get('e2_veh',{}).get(dp,0.)
    for j in H:obj-=duals['cover'][j]*v[j]
    for j in H:obj+=(duals['balance'][dp]-duals['dp_cap'][dp])*I.demand[t,s,j]*v[j]
    for cut in cuts:
        dual=(duals['rcc'] if cut.kind=='RCC' else duals['rank1'])[cut.token()]
        if dual==0.0:
            continue
        sub=set(cut.subset)
        if cut.kind=='RCC':
            c=Q(x[a,b] for a,b in arcs if a not in sub and b in sub)
            obj-=dual*c
        else:
            k=Q(v[j] for j in cut.subset)
            count=m.addVar(vtype=GRB.INTEGER,lb=0,ub=len(cut.subset)//2,name=f'r1_cnt_{len(m.getVars())}')
            # count == floor(k/2) exactly, including k odd.
            m.addConstr(2*count<=k)
            m.addConstr(2*count>=k-1)
            obj-=dual*count
    for feat,pi in duals.get('branch',[]):
        kind,d,a,b,side=feat
        if d!=dp or side!=1:continue
        obj-=pi*(v[a] if kind=='assign' else x[a,b])
    for key,pi in duals.get('forced',{}).items():
        d,stops=key
        if d!=dp:continue
        path=(dp,)+stops+(dp,)
        edges=list(zip(path[:-1],path[1:]))
        equal=m.addVar(vtype=GRB.BINARY,name=f'forced_pattern_{len(m.getVars())}')
        for a,b in edges:m.addConstr(equal<=x[a,b])
        m.addConstr(equal>=Q(x[a,b] for a,b in edges)-len(edges)+1)
        obj-=pi*equal
    m.setObjective(obj,GRB.MINIMIZE)

    def deadline_callback(model,where):
        if where in (GRB.Callback.MIP, GRB.Callback.MIPNODE,
                     GRB.Callback.MIPSOL) and time.monotonic()>=hard_deadline:
            model.terminate()

    remaining=hard_deadline-time.monotonic()
    if remaining<=MILP_MIN_SECONDS:
        m.dispose()
        return PricingOutcome('PRICING_UNRESOLVED_BUILD_DEADLINE')
    m.Params.TimeLimit=remaining
    m.optimize(deadline_callback)

    def current_bound():
        if m.Status in (GRB.INFEASIBLE,GRB.UNBOUNDED,GRB.INF_OR_UNBD):
            return None
        try:
            return float(m.ObjBound)
        except (AttributeError,gp.GurobiError):
            return None

    bound=current_bound()
    if m.Status==GRB.INFEASIBLE:
        m.dispose()
        return PricingOutcome('PROVEN_NO_ROUTE',certified_no_negative=True,certified_bound=0.)

    best,value=_extract_route_solution(m,I,t,s,dp,H,arcs,x,duals,cuts,phase)
    numeric_retry=False
    if _numeric_retry_needed(m,value,bound,tol):
        remaining=max(0.,hard_deadline-time.monotonic())
        if remaining>=.5:
            numeric_retry=True
            _configure_numeric_integrity(m,strict=True)
            m.Params.TimeLimit=remaining
            m.reset()
            m.optimize(deadline_callback)
            bound=current_bound()
            best,value=_extract_route_solution(m,I,t,s,dp,H,arcs,x,duals,cuts,phase)
            if m.Status==GRB.INFEASIBLE:
                m.dispose()
                return PricingOutcome('PROVEN_NO_ROUTE',certified_no_negative=True,
                                      certified_bound=0.,numeric_retry=True)

    if best is not None and value is not None:
        _validate_pricing_cost(m=m,route=best,reconstructed=value,duals=duals,
                               cuts=cuts,branch=branch,I=I,t=t,s=s,dp=dp,
                               phase=phase,arcs=arcs,x=x,flow=flow,bound=bound)

    if best is not None and value is not None and value < -tol:
        m.dispose()
        return PricingOutcome('NEGATIVE_COLUMN',best,value,False,bound,numeric_retry)

    if _can_certify_no_negative(bound,tol):
        m.dispose()
        return PricingOutcome('NO_NEGATIVE_CERTIFIED',None,value,True,bound,numeric_retry)

    if m.SolCount and best is None:
        status='PRICING_UNRESOLVED_ROUTE_EXTRACTION'
    elif numeric_retry and (best is None or bound is None or bound < -tol):
        status='PRICING_UNRESOLVED_NUMERIC_RETRY'
    else:
        status='PRICING_UNRESOLVED_'+str(m.Status)
    m.dispose()
    return PricingOutcome(status,best,value,False,bound,numeric_retry)
