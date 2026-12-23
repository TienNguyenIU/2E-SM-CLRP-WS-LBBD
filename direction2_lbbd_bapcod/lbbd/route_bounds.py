from __future__ import annotations
from math import ceil,isfinite

def conservative_ceil_lb(v):
    return max(0,ceil(float(v)-1e-6))

_BPP_CACHE={}


def _bpp_key(I,t,s):
    return (getattr(I,'source_sha256',None) or getattr(I,'name',None),t,s,
            round(float(I.q2),9),tuple(round(float(I.demand[t,s,j]),9) for j in I.customers))


def route_lower_bounds(I,t,s,state,*,threads=1,seconds=20.):
    import gurobipy as gp
    from gurobipy import GRB
    customers=tuple(I.customers);D=sum(I.demand[t,s,j] for j in customers)
    q1=I.q1;q2=I.q2
    volume1=conservative_ceil_lb(D/q1)
    volume2=conservative_ceil_lb(D/q2)
    if any(I.demand[t,s,j]>q2+1e-8 for j in customers):
        return {'status':'STRUCTURAL_CUSTOMER_EXCEEDS_E2','Gamma1':volume1,'Gamma2':volume2}
    active=[d for d in I.dps if state[d]]
    if sum(I.cap(d) for d in active)<D-1e-6:
        return {'status':'STRUCTURAL_DP_CAPACITY','Gamma1':volume1,'Gamma2':volume2}
    if sum(I.cap(w) for w in I.wps if state[w])<D-1e-6:
        return {'status':'STRUCTURAL_WP_CAPACITY','Gamma1':volume1,'Gamma2':volume2}
    bpp_lb=volume2
    key=_bpp_key(I,t,s)
    if key in _BPP_CACHE:
        bpp_lb=max(bpp_lb,_BPP_CACHE[key])
    elif seconds>1.:
        m=gp.Model('E2_Ben_BPP_lb');m.Params.OutputFlag=0;m.Params.Threads=threads
        m.Params.TimeLimit=max(.1,seconds/2);m.Params.MIPGap=0
        bins=range(len(customers));x=m.addVars(len(customers),len(customers),vtype=GRB.BINARY)
        u=m.addVars(len(customers),vtype=GRB.BINARY)
        for j in bins:m.addConstr(gp.quicksum(x[j,b] for b in bins)==1)
        for b in bins:
            m.addConstr(gp.quicksum(I.demand[t,s,customers[j]]*x[j,b] for j in bins)<=q2*u[b])
            if b:m.addConstr(u[b]<=u[b-1])
        m.setObjective(gp.quicksum(u[b] for b in bins),GRB.MINIMIZE)
        m.optimize()
        if m.Status not in (GRB.INFEASIBLE,GRB.INF_OR_UNBD,GRB.UNBOUNDED):
            try:
                v=float(m.ObjBound)
                if isfinite(v):bpp_lb=max(bpp_lb,conservative_ceil_lb(v))
            except (AttributeError,ValueError):pass
        m.dispose()
        _BPP_CACHE[key]=bpp_lb
    cap_lb=volume2
    if seconds>1. and active:
        m=gp.Model('BEN_A2_adapt_capacity_cover');m.Params.OutputFlag=0
        m.Params.Threads=threads;m.Params.TimeLimit=max(.1,seconds/2);m.Params.MIPGap=0
        vehicles={d:m.addVar(vtype=GRB.INTEGER,lb=0,ub=len(customers),name=f'm[{d}]') for d in active}
        flow={d:m.addVar(lb=0,ub=I.cap(d),name=f'h[{d}]') for d in active}
        for d in active:m.addConstr(flow[d]<=q2*vehicles[d])
        m.addConstr(gp.quicksum(flow.values())>=D)
        m.setObjective(gp.quicksum(vehicles.values()),GRB.MINIMIZE)
        m.optimize()
        if m.Status not in (GRB.INFEASIBLE,GRB.INF_OR_UNBD,GRB.UNBOUNDED):
            try:
                v=float(m.ObjBound)
                if isfinite(v):cap_lb=max(cap_lb,conservative_ceil_lb(v))
            except (AttributeError,ValueError):pass
        m.dispose()
    return {'status':'CERTIFIED_LOWER_BOUND_OR_VOLUME_FALLBACK','Gamma1':volume1,
            'Gamma2':max(volume2,bpp_lb,cap_lb),'GammaBPP':bpp_lb,'GammaCapacity':cap_lb}
