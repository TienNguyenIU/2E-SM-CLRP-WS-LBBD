#pragma once
#include <cmath>
#include <map>
#include <set>
#include <stdexcept>
#include <utility>
#include <vector>

namespace capstone_e1_audit {
struct TripFlow {
    std::vector<double> per_trip_q;
    double load = 0.0;
};
inline TripFlow check_flow(const std::vector<int>& path,
                           const std::map<int,double>& quantity_ticks,
                           const std::map<std::pair<int,int>,double>& farc_ticks,
                           int n_dp,double capacity_ticks,int scale) {
    if (path.empty() || scale<=0 || !std::isfinite(capacity_ticks) || capacity_ticks<=0)
        throw std::runtime_error("E1_COLUMN_FLOW_BAD_ARGUMENTS");
    std::set<int> seen;
    for (int d:path) {
        if (d<0 || d>=n_dp || !seen.insert(d).second)
            throw std::runtime_error("E1_COLUMN_FLOW_BAD_PATH");
    }
    double remaining=0.0;
    for (const auto &q:quantity_ticks) {
        if (!seen.count(q.first))throw std::runtime_error("E1_COLUMN_Q_OUTSIDE_ROUTE");
        if (!std::isfinite(q.second) || q.second < 0.0 ||
            std::fabs(q.second-std::round(q.second))>1e-5)
            throw std::runtime_error("E1_COLUMN_Q_NOT_GRID_INTEGRAL");
        remaining+=q.second;
    }
    if (!std::isfinite(remaining) || remaining<1-1e-7 || remaining>capacity_ticks+1e-6)
        throw std::runtime_error("E1_COLUMN_TRIP_CAPACITY");
    TripFlow result;
    result.load=remaining/scale;
    std::set<std::pair<int,int>> used_positive_farc;
    int u=0;
    for (int d:path) {
        const int v=d+1;
        const auto key=std::make_pair(u,v);
        const auto it=farc_ticks.find(key);
        const double observed=it==farc_ticks.end()?0.0:it->second;
        if (!std::isfinite(observed) || observed < -1e-7 ||
            std::fabs(observed-std::round(observed))>1e-5 ||
            std::fabs(observed-remaining)>1e-5)
            throw std::runtime_error("E1_COLUMN_LOAD_MISMATCH");
        if (observed>1e-8)used_positive_farc.insert(key);
        const auto q=quantity_ticks.find(d);
        const double delivered=q==quantity_ticks.end()?0.0:q->second;
        result.per_trip_q.push_back(delivered/scale);
        remaining-=delivered;
        if (remaining<-1e-6)throw std::runtime_error("E1_COLUMN_NEGATIVE_REMAINING_LOAD");
        u=v;
    }
    if (std::fabs(remaining)>1e-6)
        throw std::runtime_error("E1_COLUMN_LOAD_NOT_ZERO_ON_RETURN");
    for (const auto &f:farc_ticks) {
        if (!std::isfinite(f.second) || f.second < -1e-7 ||
            std::fabs(f.second-std::round(f.second))>1e-5)
            throw std::runtime_error("E1_COLUMN_LOAD_NOT_GRID_INTEGRAL");
        if (f.second>1e-8 && !used_positive_farc.count(f.first))
            throw std::runtime_error("E1_COLUMN_EXTRA_LOAD_ARC");
    }
    return result;
}
} // namespace capstone_e1_audit
