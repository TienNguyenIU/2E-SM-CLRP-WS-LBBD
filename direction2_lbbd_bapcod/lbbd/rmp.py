from __future__ import annotations
from dataclasses import dataclass,field
from typing import Any
from .routes import e1_patterns, E2Route, E1Pattern, RoutingCut, count_e1_patterns

E1_ENUMERATION_GUARD=200_000


@dataclass
class BranchState:
    e1_lower: dict[tuple[str,tuple[str,...]],int]=field(default_factory=dict)
    e1_upper: dict[tuple[str,tuple[str,...]],int]=field(default_factory=dict)
    # E2 route-pattern branching.
    banned_routes: frozenset[tuple[str,tuple[str,...]]]=frozenset()
    forced_routes: frozenset[tuple[str,tuple[str,...]]]=frozenset()
    features: tuple[tuple[str,str,str,str,int],...]=()
    e2_veh_lower: dict[str,int]=field(default_factory=dict)
    e2_veh_upper: dict[str,int]=field(default_factory=dict)
    e1_wp_lower: dict[str,int]=field(default_factory=dict)
    e1_wp_upper: dict[str,int]=field(default_factory=dict)
    eliminated_arcs: frozenset[tuple[str,str,str]]=frozenset()

    def extend(self, *,e1_low=None,e1_high=None,banned=None,forced=None,feature=None,
               e2_veh_low=None,e2_veh_high=None,e1_wp_low=None,e1_wp_high=None,
               eliminate=None,e1_fix=None):
        c=BranchState(dict(self.e1_lower),dict(self.e1_upper),self.banned_routes,
                      self.forced_routes,self.features,
                      dict(self.e2_veh_lower),dict(self.e2_veh_upper),
                      dict(self.e1_wp_lower),dict(self.e1_wp_upper),
                      self.eliminated_arcs)
        if e1_low:
            key,value=e1_low;c.e1_lower[key]=max(c.e1_lower.get(key,0),value)
        if e1_high:
            key,value=e1_high;c.e1_upper[key]=min(c.e1_upper.get(key,10**9),value)
        if banned:c.banned_routes=frozenset(set(c.banned_routes)|{banned})
        if forced:c.forced_routes=frozenset(set(c.forced_routes)|{forced})
        if feature:c.features=c.features+(feature,)
        if e2_veh_low:
            dp,value=e2_veh_low;c.e2_veh_lower[dp]=max(c.e2_veh_lower.get(dp,0),int(value))
        if e2_veh_high:
            dp,value=e2_veh_high;c.e2_veh_upper[dp]=min(c.e2_veh_upper.get(dp,10**9),int(value))
        if e1_wp_low:
            wp,value=e1_wp_low;c.e1_wp_lower[wp]=max(c.e1_wp_lower.get(wp,0),int(value))
        if e1_wp_high:
            wp,value=e1_wp_high;c.e1_wp_upper[wp]=min(c.e1_wp_upper.get(wp,10**9),int(value))
        if eliminate:
            c.eliminated_arcs=frozenset(set(c.eliminated_arcs)|set(eliminate))
        if e1_fix:
            for key,(lo,hi) in e1_fix.items():
                c.e1_lower[key]=max(c.e1_lower.get(key,0),int(lo))
                c.e1_upper[key]=min(c.e1_upper.get(key,10**9),int(hi))
        return c

    def eliminated_for(self,dp):
        return {(a,b) for d,a,b in self.eliminated_arcs if d==dp}

    def permits_route(self,route:E2Route):
        if route.key in self.banned_routes:return False
        for kind,dp,a,b,v in self.features:
            if v!=0 or route.dp!=dp:continue
            if kind=='assign' and a in route.stops:return False
            if kind=='arc' and (a,b) in route.arcs:return False
        if self.eliminated_arcs:
            gone=self.eliminated_for(route.dp)
            if gone and any(arc in gone for arc in route.arcs):return False
        return True


def feature_coeff(route:E2Route,feature):
    kind,dp,a,b,_=feature
    if route.dp!=dp:return 0
    if kind=='assign':return int(a in route.stops)
    if kind=='arc':return int((a,b) in route.arcs)
    raise ValueError(kind)


class RestrictedMaster:
    def __init__(self,I,t,s,state,route_pool,*,e1_slots_per_wp:int,elastic_penalty:float, phase:str="elastic",
                 branch:BranchState|None=None,cuts=(),outer_lp:bool=False,threads=1,
                 gamma_e1=0,gamma_e2=0,
                 outer_strengthened_counts=False,outer_gamma_e1=0.,outer_gamma_e2=0.,
                 logfile=None,e1_pool=None):
        import gurobipy as gp
        from gurobipy import GRB
        self.I,self.t,self.s,self.state=I,t,s,state
        self.gp,self.GRB=gp,GRB
        self.outer_lp=outer_lp
        self.phase=phase
        if phase not in ("elastic","phase1","cost"): raise ValueError(phase)
        self.branch=branch or BranchState()
        self.cuts=tuple(cuts)
        self.cut_list=list(self.cuts)
        self.model=gp.Model('Capstone_RMP_Elastic_LP' if outer_lp else 'Capstone_BCP_Node_LP')
        m=self.model
        m.Params.OutputFlag=0
        m.Params.Threads=max(1,int(threads))
        m.Params.Method=1
        m.Params.NumericFocus=1
        if logfile:m.Params.LogFile=str(logfile)
        self.e1={};self.q={};self.e2={};self.slack={}
        self.rhs_couplings=[]
        self.row_cover={};self.row_balance={};self.row_dp_cap={}
        self.row_wp_cap={};self.row_e2_count={};self.row_rcc={};self.row_r1={}
        self.row_features=[];self.row_forced={}
        self.row_gamma_e2=None;self.row_gamma_e1=None;self.gamma_art=[]
        self.row_e2_veh={};self.row_e1_wp={};self.branch_art=[]
        self.outer_strengthened_counts=bool(outer_strengthened_counts)
        self.e1_patterns=[]
        C=gp.quicksum
        obj=gp.LinExpr()

        def rhs_link(expr,fac,mult,name):
            row=m.addConstr(expr<=mult*int(state[fac]),name=name)
            self.rhs_couplings.append((row,fac,float(mult)))
            return row

        W=I.wps if outer_lp else tuple(w for w in I.wps if state[w])
        D=I.dps if outer_lp else tuple(d for d in I.dps if state[d])
        self.e1_slots=e1_slots_per_wp
        if e1_pool is None:
            if count_e1_patterns(len(W),len(D))>E1_ENUMERATION_GUARD:
                raise ValueError('E1 universe too large to enumerate: pass a dynamic e1_pool '
                                 'and price E1 patterns exactly (lbbd.e1_pricing)')
            patterns=list(e1_patterns(I,t,wp_filter=W,dp_filter=D))
        else:
            Wset=set(W);Dset=set(D)
            patterns=[p for p in e1_pool if p.wp in Wset and all(d in Dset for d in p.stops)]
        self.e1_patterns=list(patterns)
        dp_qty={d:[] for d in D};wp_qty={w:[] for w in W};wp_count={w:[] for w in W}
        for pattern in patterns:
            key=(pattern.wp,pattern.stops)
            lower=max(0,self.branch.e1_lower.get(key,0))
            upper=min(e1_slots_per_wp,self.branch.e1_upper.get(key,e1_slots_per_wp))
            z=m.addVar(lb=lower,ub=upper,name=f'e1[{pattern.wp},{"_".join(pattern.stops)}]')
            self.e1[key]=z;wp_count[pattern.wp].append(z)
            quantities=[]
            for d,coeff in zip(pattern.stops,pattern.quantity_costs):
                q=m.addVar(lb=0.,name=f'q[{pattern.wp},{"_".join(pattern.stops)},{d}]')
                self.q[key,d]=q;quantities.append(q)
                dp_qty[d].append(q);wp_qty[pattern.wp].append(q)
                obj+= (0. if phase=="phase1" else coeff)*q
            m.addConstr(C(quantities)<=I.q1*z,name=f'E1_payload_{len(self.e1)}')
            if outer_lp:
                rhs_link(z,pattern.wp,e1_slots_per_wp,f'E1_WP_open_{len(self.e1)}')
                for d in pattern.stops:
                    rhs_link(z,d,e1_slots_per_wp,f'E1_DP_open_{len(self.e1)}_{d}')
            obj+=(0. if phase=="phase1" else pattern.fixed_cost)*z

        for w in W:
            if outer_lp:
                self.row_wp_cap[w]=rhs_link(C(wp_qty[w]),w,I.cap(w),f'WPcap_{w}')
            else:
                self.row_wp_cap[w]=m.addConstr(C(wp_qty[w])<=I.cap(w),name=f'WPcap_{w}')
        for j in I.customers:
            self.slack[j]=m.addVar(lb=0,name=f'elastic_customer_{j}')
            obj+=(1.0 if phase=="phase1" else elastic_penalty if phase=="elastic" else 0.0)*self.slack[j]
            if phase=="cost":self.slack[j].UB=0
        for d in D:
            self.row_balance[d]=None
        cover_terms={j:[] for j in I.customers}
        load_terms={d:[] for d in D};count_terms={d:[] for d in D}
        for key,r in route_pool.items():
            if r.dp not in D or not self.branch.permits_route(r):continue
            y=m.addVar(lb=0,name=f'e2[{r.dp},{"_".join(r.stops)}]')
            self.e2[key]=y
            obj+=(0. if phase=="phase1" else r.cost)*y
            for j in r.stops:cover_terms[j].append(y)
            load_terms[r.dp].append((r.load,y));count_terms[r.dp].append(y)
        for j in I.customers:
            self.row_cover[j]=m.addConstr(C(cover_terms[j])+self.slack[j]==1,name=f'cover_{j}')
        for d in D:
            out=gp.LinExpr([c for c,_ in load_terms[d]],[y for _,y in load_terms[d]])
            self.row_balance[d]=m.addConstr(C(dp_qty[d])-out==0,name=f'C1_{d}')
            if outer_lp:
                self.row_dp_cap[d]=rhs_link(out,d,I.cap(d),f'DPcap_{d}')
                self.row_e2_count[d]=rhs_link(C(count_terms[d]),d,len(I.customers),f'E2act_{d}')
            else:
                self.row_dp_cap[d]=m.addConstr(out<=I.cap(d),name=f'DPcap_{d}')
                self.row_e2_count[d]=m.addConstr(C(count_terms[d])<=len(I.customers),name=f'E2act_{d}')
        if outer_lp and self.outer_strengthened_counts:
            if phase!='elastic':raise ValueError('V2 outer rows only on elastic oracle')
            gamma1=float(outer_gamma_e1);gamma2=float(outer_gamma_e2)
            if gamma1<0 or gamma2<0:raise ValueError('Invalid strengthened count floor')
            self.row_gamma_e1=m.addConstr(
                C(self.e1.values())+gamma1*C(self.slack.values())>=gamma1,
                name='V2_E1_elastic_count')
            self.row_gamma_e2=m.addConstr(
                C(self.e2.values())+gamma2*C(self.slack.values())>=gamma2,
                name='V2_E2_elastic_count')
        if phase in ('cost','phase1') and not outer_lp:
            art1=art2=0
            if phase=='phase1' and gamma_e1:
                art1=m.addVar(lb=0,name='BEN_E1_phase1_art');self.gamma_art.append(art1);obj+=art1
            if phase=='phase1' and gamma_e2:
                art2=m.addVar(lb=0,name='BEN_E2_phase1_art');self.gamma_art.append(art2);obj+=art2
            if gamma_e1:
                self.row_gamma_e1=m.addConstr(C(self.e1.values())+art1>=int(gamma_e1),name='BEN_E1_count')
            if gamma_e2:
                self.row_gamma_e2=m.addConstr(C(self.e2.values())+art2>=int(gamma_e2),name='BEN_E2_count')
        for cut in self.cuts:
            lhs=C(cut.coefficient(route_pool[key])*y for key,y in self.e2.items())
            if cut.kind=='RCC':
                self.row_rcc[cut.token()]=m.addConstr(lhs>=cut.rhs,name=f'RCC_{len(self.row_rcc)}')
            elif cut.kind=='R1':
                self.row_r1[cut.token()]=m.addConstr(lhs<=cut.rhs,name=f'R1_{len(self.row_r1)}')
            else:raise ValueError(cut.kind)
        if not outer_lp:
            for key in self.branch.forced_routes:
                if key in self.e2:
                    art=m.addVar(lb=0,ub=0 if phase=='cost' else float('inf'),name=f'force_art_{len(self.row_forced)}');obj+=(1. if phase=='phase1' else elastic_penalty if phase=='elastic' else 0.)*art
                    self.row_forced[key]=(m.addConstr(self.e2[key]+art>=1,name=f'force_{len(self.row_forced)}'),art)
                else:
                    raise ValueError(f'Forced route absent in pool: {key}')
            for feat in self.branch.features:
                if feat[4]!=1:continue # feature=0 enforced by filtering columns/pricing
                art=m.addVar(lb=0,ub=0 if phase=='cost' else float('inf'),name=f'branch_art_{len(self.row_features)}');obj+=(1. if phase=='phase1' else elastic_penalty if phase=='elastic' else 0.)*art
                lhs=C(feature_coeff(route_pool[key],feat)*y for key,y in self.e2.items())
                row=m.addConstr(lhs+art>=1,name=f'branch_{len(self.row_features)}')
                self.row_features.append((feat,row,art))
            art_cost=(1. if phase=='phase1' else elastic_penalty if phase=='elastic' else 0.)
            def count_rows(tag,lower,upper,expr):
                nonlocal obj
                rows=[]
                if lower is not None and lower>0:
                    art=m.addVar(lb=0,ub=0 if phase=='cost' else float('inf'),name=f'{tag}_art')
                    self.branch_art.append(art)
                    rows.append(m.addConstr(expr+art>=int(lower),name=f'{tag}_lo'))
                    obj+=art_cost*art
                if upper is not None:
                    rows.append(m.addConstr(expr<=int(upper),name=f'{tag}_hi'))
                return rows
            for d in D:
                lo=self.branch.e2_veh_lower.get(d);hi=self.branch.e2_veh_upper.get(d)
                if lo is None and hi is None:continue
                rows=count_rows(f'E2veh_{d}',lo,hi,C(y for key,y in self.e2.items() if key[0]==d))
                if rows:self.row_e2_veh[d]=rows
            for w in W:
                lo=self.branch.e1_wp_lower.get(w);hi=self.branch.e1_wp_upper.get(w)
                if lo is None and hi is None:continue
                rows=count_rows(f'E1wp_{w}',lo,hi,C(z for key,z in self.e1.items() if key[0]==w))
                if rows:self.row_e1_wp[w]=rows
        m.setObjective(obj,GRB.MINIMIZE)
        m.update()
        self.route_pool=route_pool

    def add_outer_lp_routes(self, routes):
        if not self.outer_lp or self.phase != 'elastic' or self.cuts:
            raise RuntimeError('Incremental route insertion is only valid for outer elastic LP')
        inserted = 0
        for route in routes:
            key = route.key
            if key in self.e2:
                continue
            dp = route.dp
            if dp not in self.row_balance:
                raise ValueError(f'Unknown depot in generated route: {dp}')
            rows = [self.row_cover[j] for j in route.stops]
            coeff = [1.0] * len(route.stops)
            rows += [self.row_balance[dp], self.row_dp_cap[dp], self.row_e2_count[dp]]
            coeff += [-route.load, route.load, 1.0]
            if getattr(self,"outer_strengthened_counts",False):
                rows.append(self.row_gamma_e2);coeff.append(1.0)
            var = self.model.addVar(lb=0.0, obj=route.cost,
                                    column=self.gp.Column(coeff, rows),
                                    name=f'e2[{dp},{"_".join(route.stops)}]')
            self.e2[key] = var
            self.route_pool[key] = route
            inserted += 1
        if inserted:
            self.model.update()
        return inserted

    def add_node_routes(self, routes):
        if self.outer_lp:
            raise RuntimeError('Use add_outer_lp_routes for the outer LP')
        inserted=0
        for route in routes:
            key=route.key
            if key in self.e2 or route.dp not in self.row_balance:
                continue
            if not self.branch.permits_route(route):
                continue
            dp=route.dp
            rows=[self.row_cover[j] for j in route.stops]
            coeff=[1.0]*len(route.stops)
            rows+=[self.row_balance[dp],self.row_dp_cap[dp],self.row_e2_count[dp]]
            coeff+=[-route.load,route.load,1.0]
            if self.row_gamma_e2 is not None:
                rows.append(self.row_gamma_e2);coeff.append(1.0)
            for cut in self.cut_list:
                a=cut.coefficient(route)
                if a:
                    table=self.row_rcc if cut.kind=='RCC' else self.row_r1
                    rows.append(table[cut.token()]);coeff.append(float(a))
            for feat,row,_ in self.row_features:
                a=feature_coeff(route,feat)
                if a:
                    rows.append(row);coeff.append(float(a))
            if key in self.row_forced:
                rows.append(self.row_forced[key][0]);coeff.append(1.0)
            for row in self.row_e2_veh.get(dp,()):
                rows.append(row);coeff.append(1.0)
            var=self.model.addVar(lb=0.0,obj=(0. if self.phase=='phase1' else route.cost),
                                  column=self.gp.Column(coeff,rows),
                                  name=f'e2[{dp},{"_".join(route.stops)}]')
            self.e2[key]=var
            self.route_pool[key]=route
            inserted+=1
        if inserted:
            self.model.update()
        return inserted

    def add_cuts(self, cuts):
        if self.outer_lp:
            raise RuntimeError('Cuts are only used in BCP node RMPs')
        added=0
        for cut in cuts:
            tok=cut.token()
            if tok in self.row_rcc or tok in self.row_r1:
                continue
            coeffs=[];vars_=[]
            for key,y in self.e2.items():
                a=cut.coefficient(self.route_pool[key])
                if a:
                    coeffs.append(float(a));vars_.append(y)
            lhs=self.gp.LinExpr(coeffs,vars_)
            if cut.kind=='RCC':
                self.row_rcc[tok]=self.model.addConstr(lhs>=cut.rhs,name=f'RCC_{len(self.row_rcc)}')
            elif cut.kind=='R1':
                self.row_r1[tok]=self.model.addConstr(lhs<=cut.rhs,name=f'R1_{len(self.row_r1)}')
            else:
                raise ValueError(cut.kind)
            self.cut_list.append(cut)
            added+=1
        if added:
            self.cuts=tuple(self.cut_list)
            self.model.update()
        return added

    def add_e1_patterns(self, patterns):
        gp=self.gp;m=self.model;I=self.I
        cost_on=self.phase!='phase1'
        inserted=0
        for p in patterns:
            key=(p.wp,p.stops)
            if key in self.e1 or p.wp not in self.row_wp_cap:
                continue
            if any(d not in self.row_balance for d in p.stops):
                continue
            lower=max(0,self.branch.e1_lower.get(key,0))
            upper=min(self.e1_slots,self.branch.e1_upper.get(key,self.e1_slots))
            rows=[];coeff=[]
            if self.row_gamma_e1 is not None:
                rows.append(self.row_gamma_e1);coeff.append(1.0)
            for row in self.row_e1_wp.get(p.wp,()):
                rows.append(row);coeff.append(1.0)
            z=m.addVar(lb=lower,ub=upper,obj=(p.fixed_cost if cost_on else 0.),
                       column=gp.Column(coeff,rows) if rows else None,
                       name=f'e1[{p.wp},{"_".join(p.stops)}]')
            qs=[]
            for d,qc in zip(p.stops,p.quantity_costs):
                q=m.addVar(lb=0.,obj=(qc if cost_on else 0.),
                           column=gp.Column([1.0,1.0],[self.row_wp_cap[p.wp],self.row_balance[d]]),
                           name=f'q[{p.wp},{"_".join(p.stops)},{d}]')
                self.q[key,d]=q;qs.append(q)
            m.addConstr(gp.quicksum(qs)<=I.q1*z,name=f'E1_payload_dyn_{len(self.e1)}')
            if self.outer_lp:
                for fac in (p.wp,)+p.stops:
                    row=m.addConstr(z<=self.e1_slots*int(self.state[fac]),
                                    name=f'E1_open_dyn_{len(self.e1)}_{fac}')
                    self.rhs_couplings.append((row,fac,float(self.e1_slots)))
            self.e1[key]=z
            self.e1_patterns.append(p)
            inserted+=1
        if inserted:
            m.update()
        return inserted

    def solve(self,seconds=30):
        self.model.Params.TimeLimit=max(0.1,float(seconds))
        self.model.optimize()
        return self.model.Status

    def duals(self):
        if self.model.Status!=self.GRB.OPTIMAL:raise RuntimeError('RMP dual requires OPTIMAL')
        def d(rows):return {k:float(row.Pi) for k,row in rows.items()}
        return {'cover':d(self.row_cover),'balance':d(self.row_balance),
                'dp_cap':d(self.row_dp_cap),'e2_count':d(self.row_e2_count),
                'rcc':d(self.row_rcc),'rank1':d(self.row_r1),
                'branch':[(f,float(row.Pi)) for f,row,_ in self.row_features],
                'forced':{k:float(row.Pi) for k,(row,_) in self.row_forced.items()},
                'gamma_e2':float(self.row_gamma_e2.Pi) if self.row_gamma_e2 is not None else 0.,
                'e2_veh':{d:float(sum(r.Pi for r in rows)) for d,rows in self.row_e2_veh.items()},
                'wp_cap':d(self.row_wp_cap),
                'gamma_e1':float(self.row_gamma_e1.Pi) if self.row_gamma_e1 is not None else 0.,
                'e1_wp':{w:float(sum(r.Pi for r in rows)) for w,rows in self.row_e1_wp.items()}}

    def facility_affine_cut(self):
        if not self.outer_lp or self.model.Status!=self.GRB.OPTIMAL:raise RuntimeError('No certified LP dual')
        d={f:0. for f in self.I.wps+self.I.dps}
        for row,fac,k in self.rhs_couplings:d[fac]+=float(row.Pi)*k
        const=float(self.model.ObjVal)-sum(d[f]*int(self.state[f]) for f in d)
        return const,d

    def artificials_zero(self,tol=1e-5):
        return (all(x.X<=tol for x in self.slack.values())
                and all(v.X<=tol for _,v in self.row_forced.values())
                and all(v.X<=tol for _,_,v in self.row_features)
                and all(v.X<=tol for v in self.gamma_art)
                and all(v.X<=tol for v in self.branch_art))

    def route_values(self):return [(self.route_pool[k],v.X) for k,v in self.e2.items() if v.X>1e-8]

    def dispose(self):self.model.dispose()
