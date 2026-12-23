#pragma once
#include "bcModelingLanguageC.hpp"
#include "RuntimeUniverse.hpp"
#include "E1QuantityFlowAudit.hpp"
#include <algorithm>
#include <cmath>
#include <map>
#include <set>
#include <stdexcept>
#include <utility>
#include <vector>
struct E1QuantityColumn {
    int wp=-1;
    int multiplicity=0;
    std::vector<int> path;
    std::vector<double> per_trip_q;
    double per_trip_load=0.0;
};
inline std::vector<E1QuantityColumn> parseE1QuantityColumns(BcSolution &solution,
                                                            int scale) {
    if(scale<=0 || !solution.defined())
        throw std::runtime_error("E1_COLUMN_EXPORT_NO_SOLUTION_OR_GRID");
    std::vector<E1QuantityColumn> result;
    for(BcSolution sol=solution;sol.defined();sol=sol.next()) {
        const BcFormulation form=sol.formulation();
        if(!form.isDefined() || !form.isColGenSp())continue;
        std::set<BcVar> varset;sol.getVar(varset);
        bool isE1=false;
        for(const auto &v:varset)if(v.genericName()=="E1YARC" ||
                                    v.genericName()=="E1Q")isE1=true;
        if(!isE1)continue;
        E1QuantityColumn c;c.wp=form.id().first();
        c.multiplicity=sol.getMultiplicity();
        if(c.wp<0 || c.wp>=N_WP || c.multiplicity<1)
            throw std::runtime_error("E1_COLUMN_EXPORT_BAD_WP_OR_MULT");
        std::map<int,int> next;
        std::map<int,double> q;
        std::map<std::pair<int,int>,double> f;
        std::set<int> visited;
        for(const auto &v:varset) {
            const double value=sol.getVarVal(v);
            if(!std::isfinite(value))throw std::runtime_error("E1_COLUMN_NAN");
            const auto &name=v.genericName();
            const auto &idx=v.id();
            if(name=="E1YARC" && value>0.5) {
                if(std::fabs(value-1)>1e-6 || !next.emplace(idx.first(),idx.second()).second)
                    throw std::runtime_error("E1_COLUMN_BAD_ARCS");
            } else if(name=="E1Q" && std::fabs(value)>1e-8) {
                if(std::fabs(value-std::round(value))>1e-5 || value<0)
                    throw std::runtime_error("E1_COLUMN_Q_NOT_GRID_INTEGRAL");
                if (!q.emplace(idx.first(),value).second)
                    throw std::runtime_error("E1_COLUMN_DUPLICATE_Q");
            } else if(name=="E1FARC" && std::fabs(value)>1e-8) {
                if(std::fabs(value-std::round(value))>1e-5 || value<0)
                    throw std::runtime_error("E1_COLUMN_LOAD_NOT_GRID_INTEGRAL");
                if (!f.emplace(std::make_pair(idx.first(),idx.second()),value).second)
                    throw std::runtime_error("E1_COLUMN_DUPLICATE_FARC");
            } else if(name=="E1X" && value>0.5) {
                visited.insert(idx.first());
            }
        }
        int node=0;std::set<int> seen;bool returned=false;
        for(int k=0;k<=N_DP;++k) {
            auto it=next.find(node);
            if(it==next.end())break;
            const int v=it->second;
            if(v==0){returned=true;break;}
            if(v<1 || v>N_DP || !seen.insert(v-1).second)
                throw std::runtime_error("E1_COLUMN_NON_ELEMENTARY");
            c.path.push_back(v-1);node=v;
        }
        if(!returned || c.path.empty() || next.size()!=c.path.size()+1 ||
           seen!=visited)
            throw std::runtime_error("E1_COLUMN_UNVERIFIED_ROUTE");
        const auto audited=capstone_e1_audit::check_flow(
            c.path,q,f,N_DP,Q1*scale,scale);
        c.per_trip_q=audited.per_trip_q;
        c.per_trip_load=audited.load;
        result.push_back(std::move(c));
    }
    return result;
}
