#pragma once

#include <cmath>
#include <functional>
#include <set>
#include <string>
#include <vector>

namespace capstone_e1_multiplicity {
struct PatternCopy {
    int wp = -1;
    std::vector<int> dps;       // ordered 0-based DP indices
    std::vector<double> q;     // aggregated load to each matching dps[i]
    double multiplicity = 0.0; // integer number of route copies
};

struct Result {
    bool valid = false;
    std::string reason;
    std::vector<double> e1_inflow;
    std::vector<double> wp_load;
    double economic = 0.0;
    double co2 = 0.0;
    double weighted_objective = 0.0;
};

using Distance = std::function<double(int,int,int)>;

struct RepairResult {
    bool feasible = true;      // false: some residual too large / not absorbable (left as is)
    int shifts = 0;            // deliveries changed
    double max_shift = 0.0;    // largest |change| of one delivery
    std::string reason;
};

inline RepairResult repair_balance(std::vector<PatternCopy>& rows,
                                   const std::vector<double>& e2Out, double Q1,
                                   double maxAbs = 1e-4, double maxRel = 1e-6) {
    RepairResult out;
    for (auto& r : rows) {
        const double m = std::round(r.multiplicity);
        if (std::isfinite(r.multiplicity) && m >= 1.0 && std::fabs(r.multiplicity - m) <= 1e-6)
            r.multiplicity = m;
        for (auto& q : r.q)
            if (std::isfinite(q) && q < 0.0 && q >= -maxAbs) {
                out.max_shift = (std::max)(out.max_shift, -q);
                q = 0.0;
                ++out.shifts;
            }
    }
    for (int d = 0; d < static_cast<int>(e2Out.size()); ++d) {
        double inflow = 0.0;
        for (const auto& r : rows)
            for (size_t k = 0; k < r.dps.size() && k < r.q.size(); ++k)
                if (r.dps[k] == d) inflow += r.q[k];
        const double residual = e2Out[d] - inflow;
        if (residual == 0.0)
            continue;
        if (!std::isfinite(residual) || std::fabs(residual) > maxAbs + maxRel * std::fabs(e2Out[d])) {
            out.feasible = false;
            out.reason = "RESIDUAL_ABOVE_ROUNDOFF_DP_" + std::to_string(d);
            continue;
        }
        PatternCopy* best = nullptr;
        size_t bestK = 0;
        double bestQ = -1.0;
        for (auto& r : rows) {
            double total = 0.0;
            for (double q : r.q) total += q;
            for (size_t k = 0; k < r.dps.size() && k < r.q.size(); ++k) {
                if (r.dps[k] != d || r.q[k] + residual < 0.0 ||
                    total + residual > Q1 * r.multiplicity)
                    continue;
                if (r.q[k] > bestQ) { best = &r; bestK = k; bestQ = r.q[k]; }
            }
        }
        if (!best) {
            out.feasible = false;
            out.reason = "RESIDUAL_NOT_ABSORBABLE_DP_" + std::to_string(d);
            continue;
        }
        best->q[bestK] += residual;
        out.max_shift = (std::max)(out.max_shift, std::fabs(residual));
        ++out.shifts;
    }
    return out;
}

inline Result audit(const std::vector<PatternCopy>& rows, int nWp, int nDp,
                    double Q1, const std::vector<double>& wpCap,
                    const std::vector<double>& e2Out, const Distance& dist,
                    double econPerKm, double alpha, double beta,
                    double wC, double wE, double tol=1e-5) {
    Result a;
    a.e1_inflow.assign(nDp > 0 ? nDp : 0,0.0);
    a.wp_load.assign(nWp > 0 ? nWp : 0,0.0);
    const auto reject = [&](const std::string& message) {
        a.reason=message;
        a.valid=false;
        return a;
    };
    if (nWp <= 0 || nDp <= 0 || static_cast<int>(wpCap.size())!=nWp ||
        static_cast<int>(e2Out.size())!=nDp || !dist ||
        !std::isfinite(Q1) || Q1<=0 || !std::isfinite(econPerKm) ||
        !std::isfinite(alpha) || !std::isfinite(beta) ||
        !std::isfinite(wC) || !std::isfinite(wE) ||
        econPerKm<0 || alpha<0 || beta<0 || wC<0 || wE<0)
        return reject("INVALID_PARAMETERS");
    for (int w=0; w<nWp; ++w)
        if (!std::isfinite(wpCap[w]) || wpCap[w]<0)
            return reject("INVALID_WP_CAPACITY");
    for (int d=0; d<nDp; ++d)
        if (!std::isfinite(e2Out[d]) || e2Out[d]<0)
            return reject("INVALID_E2_LOAD");

    for (const auto& r:rows) {
        if (r.wp<0 || r.wp>=nWp || r.dps.empty() || r.dps.size()!=r.q.size())
            return reject("MALFORMED_PATTERN");
        if (!std::isfinite(r.multiplicity) || r.multiplicity<1.0-tol ||
            std::fabs(r.multiplicity-std::round(r.multiplicity))>tol)
            return reject("INVALID_INTEGER_MULTIPLICITY");
        std::set<int> seen;
        double totalLoad=0.0;
        for (size_t i=0; i<r.dps.size(); ++i) {
            const int d=r.dps[i];
            if (d<0 || d>=nDp || !seen.insert(d).second)
                return reject("DUPLICATE_OR_OUT_OF_RANGE_DP");
            if (!std::isfinite(r.q[i]) || r.q[i]<-tol)
                return reject("INVALID_DELIVERY_QUANTITY");
            totalLoad += r.q[i];
            a.e1_inflow[d] += r.q[i];
        }
        if (totalLoad>Q1*r.multiplicity+tol)
            return reject("PATTERN_CAPACITY_VIOLATED");
        a.wp_load[r.wp] += totalLoad;
        double distance=0.0;
        double loadRemaining=totalLoad;
        int u=0;
        for (size_t i=0; i<r.dps.size(); ++i) {
            int v=r.dps[i]+1;
            double km=dist(r.wp,u,v);
            if (!std::isfinite(km) || km<0)
                return reject("INVALID_DISTANCE");
            distance+=km;
            a.co2 += alpha*km*r.multiplicity + beta*km*loadRemaining;
            loadRemaining-=r.q[i];
            u=v;
        }
        const double kmBack=dist(r.wp,u,0);
        if (!std::isfinite(kmBack) || kmBack<0)
            return reject("INVALID_RETURN_DISTANCE");
        distance+=kmBack;
        a.co2+=alpha*kmBack*r.multiplicity;
        a.economic+=econPerKm*distance*r.multiplicity;
        if (std::fabs(loadRemaining)>tol)
            return reject("REMAINING_LOAD_NOT_ZERO");
    }
    for (int d=0; d<nDp; ++d)
        if (std::fabs(a.e1_inflow[d]-e2Out[d])>tol)
            return reject("C1_MISMATCH");
    for (int w=0; w<nWp; ++w)
        if (a.wp_load[w]>wpCap[w]+tol)
            return reject("WP_CAPACITY_VIOLATED");
    a.weighted_objective=wC*a.economic+wE*a.co2;
    if (!std::isfinite(a.weighted_objective))
        return reject("INVALID_OBJECTIVE");
    a.valid=true;
    a.reason="OK";
    return a;
}
} // namespace capstone_e1_multiplicity
