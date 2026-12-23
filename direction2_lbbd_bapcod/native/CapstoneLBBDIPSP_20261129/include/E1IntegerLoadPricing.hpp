#pragma once
#include <algorithm>
#include <deque>
#include <cstdint>
#include <cmath>
#include <cstddef>
#include <functional>
#include <limits>
#include <stdexcept>
#include <vector>

namespace capstone_e1_exact {
struct PricingData {
    int n = 0;              // number of DPs, indexed 0..n-1
    int capacity = 0;       // integer quantity ticks for one E1 trip
    std::vector<int> open;  // open DP indices; never visit a DP twice
    std::vector<double> fixed;   // (n+1)^2: depot=0, DP d = d+1
    std::vector<double> loaded;  // (n+1)^2: reduced cost per one load tick on arc
    std::vector<double> visit;   // n: additional reduced cost when visiting DP d
    std::vector<double> qty;     // n: reduced cost for one unit tick delivered at d
    std::vector<int> qty_min, qty_max;  // n; per-column branching bounds
    std::vector<int> arc_min, arc_max;  // (n+1)^2; load ticks on arcs to DP
    std::vector<int> required_visit, forbidden_visit; // n, boolean
    std::vector<int> required_arc, forbidden_arc;     // (n+1)^2, boolean
};
struct Candidate {
    std::vector<int> path;      // ordered zero-based DP indices
    std::vector<int> deliveries;// per visited DP (integer ticks)
    std::vector<int> loads;
    double reduced_cost = std::numeric_limits<double>::infinity();
    std::size_t patterns_checked = 0;
    bool feasible = false;
};
inline void validate(const PricingData &p) {
    const auto n=p.n, m=(n+1)*(n+1);
    if(n<1 || n>10 || p.capacity<1 || p.capacity>20000 ||
       p.fixed.size()!=static_cast<size_t>(m) ||
       p.loaded.size()!=static_cast<size_t>(m) ||
       p.visit.size()!=static_cast<size_t>(n) ||
       p.qty.size()!=static_cast<size_t>(n) ||
       p.qty_min.size()!=static_cast<size_t>(n) ||
       p.qty_max.size()!=static_cast<size_t>(n) ||
       p.arc_min.size()!=static_cast<size_t>(m) ||
       p.arc_max.size()!=static_cast<size_t>(m) ||
       p.required_visit.size()!=static_cast<size_t>(n) ||
       p.forbidden_visit.size()!=static_cast<size_t>(n) ||
       p.required_arc.size()!=static_cast<size_t>(m) ||
       p.forbidden_arc.size()!=static_cast<size_t>(m))
        throw std::invalid_argument("E1_PRICE_INVALID_SHAPE");
    for(int d=0;d<n;++d) {
        if(p.qty_min[d]<0 || p.qty_max[d]<p.qty_min[d] || p.qty_max[d]>p.capacity)
            throw std::invalid_argument("E1_PRICE_INVALID_Q_BOUNDS");
        if(!std::isfinite(p.visit[d]) || !std::isfinite(p.qty[d]))
            throw std::invalid_argument("E1_PRICE_NONFINITE_COEFFICIENT");
    }
    for(int a=0;a<m;++a) {
        if(p.arc_min[a]<0 || p.arc_max[a]<p.arc_min[a] || p.arc_max[a]>p.capacity ||
           !std::isfinite(p.fixed[a]) || !std::isfinite(p.loaded[a]))
            throw std::invalid_argument("E1_PRICE_BAD_ARC");
    }
    std::vector<bool> seen(n,false);
    for(int d:p.open) {
        if(d<0 || d>=n || seen[d]) throw std::invalid_argument("E1_PRICE_BAD_DP_LIST");
        seen[d]=true;
    }
}

namespace detail {
struct Limits {
    int m=0,n=0,Q=0,stride=0, requiredMask=0;
    std::vector<int> nodes, bitOf, forcedNext, forcedPrev;
    bool impossible=false;
};
inline Limits limits(const PricingData &p) {
    Limits z;
    z.n=p.n;z.Q=p.capacity;z.stride=p.n+1;
    z.bitOf.assign(p.n,-1);
    z.forcedNext.assign(p.n+1,-1);
    z.forcedPrev.assign(p.n+1,-1);
    for(int d:p.open) if(!p.forbidden_visit[d]) {
        z.bitOf[d]=z.m++;
        z.nodes.push_back(d);
    }
    if(z.m==0)return z;
    const auto force=[&](int u,int v) {
        if(u==v || (z.forcedNext[u]>=0 && z.forcedNext[u]!=v) ||
           (z.forcedPrev[v]>=0 && z.forcedPrev[v]!=u)) {
            z.impossible=true;return;
        }
        z.forcedNext[u]=v;z.forcedPrev[v]=u;
        if(p.forbidden_arc[u*z.stride+v])z.impossible=true;
        if(u>0) {
            if(z.bitOf[u-1]<0)z.impossible=true;
            else z.requiredMask |= 1<<z.bitOf[u-1];
        }
        if(v>0) {
            if(z.bitOf[v-1]<0)z.impossible=true;
            else z.requiredMask |= 1<<z.bitOf[v-1];
        }
    };
    for(int d=0;d<p.n;++d) if(p.required_visit[d] || p.qty_min[d]>0) {
        if(z.bitOf[d]<0) z.impossible=true;
        else z.requiredMask |= 1<<z.bitOf[d];
    }
    for(int u=0;u<=p.n;++u) for(int v=0;v<=p.n;++v) {
        const int a=u*z.stride+v;
        if(p.required_arc[a] || p.arc_min[a]>0) {
            if(v==0 && p.arc_min[a]>0)z.impossible=true;
            force(u,v);
        }
    }
    return z;
}
inline bool edge(const PricingData &p,const Limits &z,int u,int v,int load) {
    const int a=u*z.stride+v;
    return !p.forbidden_arc[a] &&
        (z.forcedNext[u]<0 || z.forcedNext[u]==v) &&
        (z.forcedPrev[v]<0 || z.forcedPrev[v]==u) &&
        load>=p.arc_min[a] && load<=p.arc_max[a];
}
inline bool freeQuantities(const PricingData &p,const Limits &z) {
    for(int d:z.nodes) if(p.qty_min[d]!=0 || p.qty_max[d]!=p.capacity)
        return false;
    for(int u=0;u<=p.n;++u)for(int v=1;v<=p.n;++v)if(u!=v) {
        const int a=u*(p.n+1)+v;
        if(p.arc_min[a]!=0 || p.arc_max[a]!=p.capacity)return false;
    }
    for(int d=0;d<p.n;++d) if(z.bitOf[d]<0 && p.qty_min[d]>0)
        return false;
    return true;
}
inline Candidate fast(const PricingData &p,const Limits &z,std::size_t budget) {
    Candidate result;
    const int m=z.m, stride=z.stride, count=1<<m;
    if(z.impossible || m==0)return result;
    const double INF=std::numeric_limits<double>::infinity();
    const auto id=[&](int mask,int last,int phase){return ((mask*m+last)*2+phase);};
    std::vector<double> cost(static_cast<std::size_t>(count)*m*2,INF);
    std::vector<int> predecessor(cost.size(),-2);
    std::size_t operations=0;
    for(int L : {1,p.capacity}) {
        std::fill(cost.begin(),cost.end(),INF);
        std::fill(predecessor.begin(),predecessor.end(),-2);
        for(int a=0;a<m;++a) {
            const int d=z.nodes[a], node=d+1,arc=node;
            if(!edge(p,z,0,node,L))continue;
            const double base=p.fixed[arc]+p.loaded[arc]*L+p.visit[d];
            for(int phase=0;phase<=1;++phase) {
                const int j=id(1<<a,a,phase);
                cost[j]=base+(phase==1 ? L*p.qty[d]:0.0);
                predecessor[j]=-1;
            }
        }
        for(int mask=1;mask<count;++mask) {
            for(int a=0;a<m;++a) {
                if(!(mask&(1<<a)))continue;
                const int u=z.nodes[a]+1;
                for(int phase=0;phase<=1;++phase) {
                    const int from=id(mask,a,phase);
                    if(!std::isfinite(cost[from]))continue;
                    for(int b=0;b<m;++b) {
                        if(mask&(1<<b))continue;
                        const int v=z.nodes[b]+1,carry=phase ? 0:L;
                        if(!edge(p,z,u,v,carry))continue;
                        const int arc=u*stride+v;
                        const double base=cost[from]+p.fixed[arc]+p.loaded[arc]*carry+p.visit[z.nodes[b]];
                        for(int nextPhase=phase;nextPhase<=1;++nextPhase) {
                            if(++operations>budget)throw std::runtime_error("E1_PRICING_DP_LIMIT_NOT_CERTIFIED");
                            const int to=id(mask|(1<<b),b,nextPhase);
                            const double val=base+((phase==0 && nextPhase==1)?L*p.qty[z.nodes[b]]:0);
                            if(val<cost[to]-1e-12) {
                                cost[to]=val;predecessor[to]=from;
                            }
                        }
                    }
                }
            }
        }
        for(int mask=1;mask<count;++mask) {
            if((mask&z.requiredMask)!=z.requiredMask)continue;
            for(int a=0;a<m;++a) {
                if(!(mask&(1<<a)))continue;
                const int end=id(mask,a,1);
                if(!std::isfinite(cost[end]))continue;
                const int u=z.nodes[a]+1;
                if(!edge(p,z,u,0,0))continue;
                const double val=cost[end]+p.fixed[u*stride];
                if(val>=result.reduced_cost-1e-10)continue;
                std::vector<int> backward;
                int anchor=-1,current=end;
                while(current>=0) {
                    const int phase=current%2;
                    const int a2=(current/2)%m;
                    const int previous=predecessor[current];
                    if(phase==1 && (previous<0 || previous%2==0))anchor=z.nodes[a2];
                    backward.push_back(z.nodes[a2]);
                    current=previous;
                }
                if(anchor<0)throw std::logic_error("E1_PRICING_FAST_ANCHOR_MISSING");
                result.path.assign(backward.rbegin(),backward.rend());
                result.deliveries.assign(result.path.size(),0);
                result.loads.clear();
                int load=L;
                for(std::size_t j=0;j<result.path.size();++j) {
                    result.loads.push_back(load);
                    if(result.path[j]==anchor) {result.deliveries[j]=L;load=0;}
                }
                result.reduced_cost=val;result.feasible=true;
            }
        }
        if(L==p.capacity)break; // avoid running identical L twice only when Q==1
    }
    result.patterns_checked=operations;
    return result;
}
inline Candidate bounded(const PricingData &p,const Limits &z,std::size_t budget) {
    Candidate result;
    if(z.impossible || z.m==0)return result;
    const int m=z.m,Q=p.capacity,stride=z.stride,count=1<<m;
    const std::size_t sz=static_cast<std::size_t>(count)*m*(Q+1);
    if(sz>6000000)throw std::runtime_error("E1_PRICING_EXACT_DP_MEMORY_LIMIT_NOT_CERTIFIED");
    const double INF=std::numeric_limits<double>::infinity();
    const auto id=[&](int mask,int last,int load)->std::size_t {
        return (static_cast<std::size_t>(mask)*m+last)*(Q+1)+load;
    };
    std::vector<double> cost(sz,INF);
    std::vector<int> predecessor(sz,-2);
    for(int a=0;a<m;++a) {
        const int d=z.nodes[a], node=d+1;
        if(!edge(p,z,node,0,0))continue;
        for(int load=p.qty_min[d];load<=p.qty_max[d];++load) {
            const auto idx=id(1<<a,a,load);
            cost[idx]=p.fixed[node*stride]+p.visit[d]+p.qty[d]*load;
            predecessor[idx]=-1;
        }
    }
    std::size_t operations=0;
    std::vector<int> deque(Q+1);
    for(int mask=1;mask<count;++mask) {
        for(int a=0;a<m;++a) {
            if(!(mask&(1<<a)))continue;
            const int v=z.nodes[a]+1;
            const auto base=id(mask,a,0);
            for(int b=0;b<m;++b) {
                if(mask&(1<<b))continue;
                const int u=z.nodes[b]+1, d=z.nodes[b];
                if(p.forbidden_arc[u*stride+v] ||
                   (z.forcedNext[u]>=0 && z.forcedNext[u]!=v) ||
                   (z.forcedPrev[v]>=0 && z.forcedPrev[v]!=u))continue;
                const int arc=u*stride+v;
                const int lowArc=p.arc_min[arc],hiArc=p.arc_max[arc];
                const int qlo=p.qty_min[d],qhi=p.qty_max[d];
                const double acoeff=p.loaded[arc]-p.qty[d];
                const auto newbase=id(mask|(1<<b),b,0);
                int head=0,tail=0,added=-1;
                for(int S=0;S<=Q;++S) {
                    if(++operations>budget)throw std::runtime_error("E1_PRICING_DP_LIMIT_NOT_CERTIFIED");
                    const int hi=std::min({S-qlo,hiArc,Q});
                    const int lo=std::max({0,S-qhi,lowArc});
                    while(added<hi) {
                        const int t=++added;
                        const double old=cost[base+t];
                        if(!std::isfinite(old))continue;
                        const double val=old+acoeff*t;
                        while(head<tail) {
                            const int back=deque[tail-1];
                            if(cost[base+back]+acoeff*back<val-1e-12)break;
                            --tail;
                        }
                        deque[tail++]=t;
                    }
                    while(head<tail && deque[head]<lo)++head;
                    if(head==tail || hi<lo)continue;
                    const int oldload=deque[head];
                    const double val=cost[base+oldload]+acoeff*oldload +
                        p.fixed[arc]+p.visit[d]+p.qty[d]*S;
                    if(val<cost[newbase+S]-1e-12) {
                        cost[newbase+S]=val;
                        predecessor[newbase+S]=static_cast<int>(base+oldload);
                    }
                }
            }
        }
    }
    for(int mask=1;mask<count;++mask) {
        if((mask&z.requiredMask)!=z.requiredMask)continue;
        for(int a=0;a<m;++a) {
            if(!(mask&(1<<a)))continue;
            const int v=z.nodes[a]+1,arc=v;
            if(p.forbidden_arc[arc] ||
               (z.forcedNext[0]>=0 && z.forcedNext[0]!=v) ||
               (z.forcedPrev[v]>=0 && z.forcedPrev[v]!=0))continue;
            for(int load=std::max(1,p.arc_min[arc]);load<=std::min(Q,p.arc_max[arc]);++load) {
                const auto state=id(mask,a,load);
                if(!std::isfinite(cost[state]))continue;
                const double val=cost[state]+p.fixed[arc]+p.loaded[arc]*load;
                if(val>=result.reduced_cost-1e-10)continue;
                std::vector<int> backward,backloads;
                std::size_t current=state;
                while(true) {
                    const int oldload=static_cast<int>(current%(Q+1));
                    const int ix=static_cast<int>((current/(Q+1))%m);
                    backward.push_back(z.nodes[ix]);
                    backloads.push_back(oldload);
                    const int before=predecessor[current];
                    if(before<0)break;
                    current=static_cast<std::size_t>(before);
                }
                result.path=std::move(backward);
                result.loads=std::move(backloads);
                result.deliveries.resize(result.loads.size());
                for(std::size_t k=0;k<result.loads.size();++k) {
                    const int next=(k+1<result.loads.size())?result.loads[k+1]:0;
                    result.deliveries[k]=result.loads[k]-next;
                    if(result.deliveries[k]<0)throw std::logic_error("E1_PRICING_BACKTRACK_NEGATIVE_Q");
                }
                result.reduced_cost=val;result.feasible=true;
            }
        }
    }
    result.patterns_checked=operations;
    return result;
}
} // namespace detail
inline Candidate price(const PricingData &p,std::size_t =200000,
                       std::size_t max_dp_operations=300000000) {
    validate(p);
    const auto z=detail::limits(p);
    if(z.impossible)return Candidate{};
    if(detail::freeQuantities(p,z))return detail::fast(p,z,max_dp_operations);
    return detail::bounded(p,z,max_dp_operations);
}

}
