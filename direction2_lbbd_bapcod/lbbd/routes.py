from __future__ import annotations
from dataclasses import dataclass
from itertools import permutations
from math import floor, ceil
from typing import Sequence

@dataclass(frozen=True)
class E1Pattern:
    wp: str
    stops: tuple[str,...]
    fixed_cost: float
    quantity_costs: tuple[float,...]

    @property
    def path(self): return (self.wp,)+self.stops+(self.wp,)

@dataclass(frozen=True)
class E2Route:
    dp: str
    stops: tuple[str,...]
    load: float
    cost: float

    @property
    def key(self): return (self.dp,self.stops)
    @property
    def path(self): return (self.dp,)+self.stops+(self.dp,)
    @property
    def arcs(self): return tuple(zip(self.path[:-1],self.path[1:]))
    def count_visits(self,subset): return len(set(self.stops)&set(subset))
    def entries(self,subset):
        s=set(subset)
        return sum(1 for a,b in self.arcs if a not in s and b in s)

@dataclass(frozen=True)
class RoutingCut:
    kind: str
    subset: tuple[str,...]
    rhs: int

    def coefficient(self, route:E2Route)->int:
        if self.kind=='RCC': return route.entries(self.subset)
        if self.kind=='R1': return route.count_visits(self.subset)//2
        raise ValueError(self.kind)
    def token(self):return (self.kind,self.subset)


def make_e1_pattern(I,t,w,stops):
    stops=tuple(stops)
    path=(w,)+stops+(w,)
    distance=sum(I.distance(a,b) for a,b in zip(path[:-1],path[1:]))
    fixed=I.w_c*I.f1(t)+distance*(I.w_c*I.e1_rates[t]+I.w_e*I.a1)
    delivery_coeff=tuple(I.w_e*I.b1*sum(I.distance(path[j],path[j+1]) for j in range(i+1))
                         for i in range(len(stops)))
    return E1Pattern(w,stops,fixed,delivery_coeff)


def e1_patterns(I,t,*,wp_filter=None,dp_filter=None):
    W=I.wps if wp_filter is None else tuple(wp_filter)
    D=I.dps if dp_filter is None else tuple(dp_filter)
    for w in W:
        for k in range(1,len(D)+1):
            for stops in permutations(D,k):
                yield make_e1_pattern(I,t,w,stops)


def direct_e1_patterns(I,t,wps,dps):
    return [make_e1_pattern(I,t,w,(d,)) for w in wps for d in dps]


def count_e1_patterns(n_wps,n_dps):
    total=0;term=1
    for k in range(1,n_dps+1):
        term*=n_dps-k+1
        total+=term
    return n_wps*total


def make_e2_route(I,t,s,dp,stops):
    stops=tuple(stops)
    if not stops or len(set(stops))!=len(stops) or any(x not in I.customers for x in stops):
        raise ValueError('Invalid E2 elementary route')
    total=sum(I.demand[t,s,j] for j in stops)
    if total>I.q2+1e-7: raise ValueError('E2 vehicle capacity exceeded')
    path=(dp,)+stops+(dp,)
    rem=total;cost=I.w_c*I.f2(t)  # one fixed E2 dispatch charge per trip
    for a,b in zip(path[:-1],path[1:]):
        d=I.distance(a,b)
        cost+=I.w_c*I.money2[t][a,b]+I.w_e*d*(I.a2+I.b2*rem)
        if b in I.customers: rem-=I.demand[t,s,b]
    return E2Route(dp,stops,total,cost)


def initial_routes(I,t,s,opened_dps,seed=None):
    routes={}
    for d in opened_dps:
        for j in I.customers:
            if I.demand[t,s,j]<=I.q2+1e-7:
                r=make_e2_route(I,t,s,d,(j,));routes[r.key]=r
    if seed and seed.get('status')=='VALIDATED_FEASIBLE_SEED':
        for source in seed['E2']:
            r=make_e2_route(I,t,s,source['dp'],source['path'][1:-1]);routes[r.key]=r
    return routes


def split_e1_solution(pattern:E1Pattern,n:int,quantities:dict[str,float]):
    if n<0:raise ValueError('Negative route count')
    if not n:return []
    return [{'wp':pattern.wp,'path':list(pattern.path),
             'deliveries':{d:max(0.,float(quantities[d])/n) for d in pattern.stops}}
            for _ in range(n)]
