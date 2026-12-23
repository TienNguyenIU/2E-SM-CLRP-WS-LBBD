#include "../include/E1QuantityColumnOracle.h"
#include "../include/E1IntegerLoadPricing.hpp"
#include "../include/RuntimeUniverse.hpp"
#include "bcModelBranchingConstrC.hpp"
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdlib>
#include <iomanip>
#include <cmath>
#include <cstdint>
#include <iostream>
#include <list>
#include <stdexcept>
#include <vector>

namespace {
inline int intLower(double x, int cap) {
    if(!std::isfinite(x)) return x>0?cap+1:0;
    return std::max(0,static_cast<int>(std::ceil(x-1e-7)));
}
inline int intUpper(double x, int cap) {
    if(!std::isfinite(x)) return x>0?cap:-1;
    return std::min(cap,static_cast<int>(std::floor(x+1e-7)));
}
}

bool E1QuantityColumnOracle::operator()(BcFormulation sp, int colGenPhase,
    double &objVal,double &dualBound,BcSolution &primalSol) {
    const char * traceEnv=std::getenv("CAPSTONE_E1_TRACE");
    const bool tracing=traceEnv && traceEnv[0]=='1';
    static std::atomic<unsigned long long> callbackSeq{0};
    const auto callId=++callbackSeq;
    const auto started=std::chrono::steady_clock::now();
    auto emitTrace=[&](const char *kind, double rc, double threshold, int stops,
                       std::size_t checks, int branchBounds) {
        if (!tracing) return;
        const double elapsedMs=std::chrono::duration<double,std::milli>(
            std::chrono::steady_clock::now()-started).count();
        std::cerr<<std::setprecision(17)
                 <<"[E1_BCP_TRACE] callback="<<callId
                 <<" wp="<<_wp<<" colGenPhase="<<colGenPhase
                 <<" outcome="<<kind<<" rc="<<rc<<" threshold="<<threshold
                 <<" stops="<<stops<<" operations="<<checks
                 <<" bound_changes="<<branchBounds
                 <<" elapsed_ms="<<elapsedMs<<std::endl;
    };
    int boundChanges=0;
    std::list<BcRyanAndFosterBranchConstr> rfBranches;
    sp.getRyanAndFosterBranchingConstrsList(rfBranches);
    if (!rfBranches.empty())
        throw std::runtime_error("E1_UNSUPPORTED_RYAN_FOSTER_BRANCH_NO_CERTIFICATE");
    const int n=N_DP, Q=_capacityTicks;
    if(Q<=0 || Q>20000 || _gridScale<=0 || n<1 || n>10)
        throw std::runtime_error("EXACT_E1_DELIVERY_GRID_UNSUPPORTED_NO_CERTIFICATE");
    BcVarArray x(sp,"E1X"), y(sp,"E1YARC"), q(sp,"E1Q"), f(sp,"E1FARC");
    capstone_e1_exact::PricingData p;
    p.n=n;p.capacity=Q;
    const int stride=n+1, m=stride*stride;
    p.fixed.assign(m,0.0);p.loaded.assign(m,0.0);
    p.visit.resize(n);p.qty.resize(n);p.qty_min.resize(n);p.qty_max.resize(n);
    p.required_visit.assign(n,0);p.forbidden_visit.assign(n,0);
    p.arc_min.assign(m,0);p.arc_max.assign(m,Q);
    p.required_arc.assign(m,0);p.forbidden_arc.assign(m,0);
    for(int d=0;d<n;++d) {
        BcVar xv=x[d], qv=q[d];
        if(capstone::rt().dp_open[d])p.open.push_back(d);
        p.visit[d]=xv.curCost();
        p.qty[d]=qv.curCost();
        p.qty_min[d]=intLower(qv.curLb(),Q);
        p.qty_max[d]=intUpper(qv.curUb(),Q);
        if (qv.curLb()>1e-8 || qv.curUb()<Q-1e-8 ||
            xv.curLb()>1e-8 || xv.curUb()<1-1e-8) ++boundChanges;
        p.required_visit[d]=(xv.curLb()>0.5);
        p.forbidden_visit[d]=(xv.curUb()<0.5);
        if(p.qty_min[d]>Q || p.qty_max[d]<0)
            throw std::runtime_error("E1_COLUMN_INCOMPATIBLE_BRANCH_BOUNDS");
    }
    for(int u=0;u<=n;++u)for(int v=0;v<=n;++v) {
        if(u==v) continue;
        const int id=u*stride+v;
        BcVar yy=y[u][v];
        p.fixed[id]=yy.curCost();
        if(yy.curLb()>1e-8 || yy.curUb()<1-1e-8) ++boundChanges;
        p.required_arc[id]=(yy.curLb()>0.5);
        p.forbidden_arc[id]=(yy.curUb()<0.5);
        if(v!=0) {
            BcVar ff=f[u][v];
            p.loaded[id]=ff.curCost();
            if(ff.curLb()>1e-8 || ff.curUb()<Q-1e-8) ++boundChanges;
            p.arc_min[id]=intLower(ff.curLb(),Q);
            p.arc_max[id]=intUpper(ff.curUb(),Q);
            if(p.arc_min[id]>Q || p.arc_max[id]<0)
                throw std::runtime_error("E1_COLUMN_INCOMPATIBLE_LOAD_BRANCH_BOUNDS");
        }
    }
    const auto cand=capstone_e1_exact::price(p);
    const double threshold=sp.zeroReducedCostThreshold();
    if(!cand.feasible) {
        objVal=dualBound=BapcodInfinity;
        emitTrace("NO_FEASIBLE_COLUMN",objVal,sp.zeroReducedCostThreshold(),0,
                  cand.patterns_checked,boundChanges);
        return false;
    }
    objVal=dualBound=cand.reduced_cost;
    if(cand.reduced_cost>=threshold-1e-8) {
        emitTrace("NO_IMPROVEMENT",cand.reduced_cost,threshold,
                  static_cast<int>(cand.path.size()),cand.patterns_checked,boundChanges);
        return false;
    }
    double independentlyComputed=0.0;
    int predecessor=0, sumQty=0;
    for(std::size_t i=0;i<cand.path.size();++i) {
        const int dp=cand.path[i];
        const int a=predecessor*stride+(dp+1);
        independentlyComputed += p.fixed[a]+p.visit[dp]
                +p.qty[dp]*cand.deliveries[i]+p.loaded[a]*cand.loads[i];
        sumQty+=cand.deliveries[i];
        predecessor=dp+1;
    }
    independentlyComputed+=p.fixed[predecessor*stride];
    const double absTol=1e-6*std::max(1.0,std::fabs(cand.reduced_cost));
    if (!std::isfinite(independentlyComputed) ||
        std::fabs(independentlyComputed-cand.reduced_cost)>absTol ||
        sumQty<1 || sumQty>Q) {
        emitTrace("CANDIDATE_REDUCED_COST_RECOMPUTE_FAILED",
                  cand.reduced_cost,threshold,static_cast<int>(cand.path.size()),
                  cand.patterns_checked,boundChanges);
        throw std::runtime_error("E1_PRICING_CANDIDATE_AUDIT_FAILED");
    }
    int prev=0;
    for(std::size_t i=0;i<cand.path.size();++i) {
        const int d=cand.path[i];
        BcVar xx=x[d];xx.curVal(1);primalSol+=xx;
        BcVar yy=y[prev][d+1];yy.curVal(1);primalSol+=yy;
        if(cand.deliveries[i]>0) {
            BcVar qq=q[d];qq.curVal(cand.deliveries[i]);primalSol+=qq;
        }
        if(cand.loads[i]>0) {
            BcVar ff=f[prev][d+1];ff.curVal(cand.loads[i]);primalSol+=ff;
        }
        prev=d+1;
    }
    BcVar back=y[prev][0];back.curVal(1);primalSol+=back;
    emitTrace("PRICED_COLUMN",cand.reduced_cost,threshold,
              static_cast<int>(cand.path.size()),cand.patterns_checked,boundChanges);
    std::cout<<"[E1ExactQuantityColumn] wp="<<_wp
             <<" pathStops="<<cand.path.size()
             <<" rc="<<cand.reduced_cost
             <<" gridScale="<<_gridScale
             <<" checked="<<cand.patterns_checked<<"\n";
    return true;
}
