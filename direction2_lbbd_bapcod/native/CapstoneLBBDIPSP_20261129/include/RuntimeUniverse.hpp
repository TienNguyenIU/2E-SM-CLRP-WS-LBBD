#pragma once
#include "RuntimeInstance.hpp"
#include <cmath>
#include <cstdlib>
#include <string>
#include <vector>

#define N_WP (capstone::rt().n_wp)
#define N_DP (capstone::rt().n_dp)
#define N_CUST (capstone::rt().n_cust)
#define Q1 (capstone::rt().q1)
#define Q2 (capstone::rt().q2)
#define W_C (capstone::rt().w_c)
#define W_E (capstone::rt().w_e)
#define ALPHA2 (capstone::rt().a2)
#define BETA2 (capstone::rt().b2)
#define E1_ALPHA (capstone::rt().a1)
#define E1_BETA (capstone::rt().b1)
#define E1_MONEY_PER_KM_PROVISIONAL (capstone::rt().e1_money_rate)
#define E1_DISPATCH (capstone::rt().e1_dispatch)
#define E2_DISPATCH (capstone::rt().e2_dispatch)
#define DEMAND (capstone::rt().demand)
#define WP_CAP (capstone::rt().wp_cap)
#define DP_CAP (capstone::rt().dp_cap)
#define COORD_X (capstone::rt().coord_x)
#define COORD_Y (capstone::rt().coord_y)
#define E2_MONEY (capstone::rt().e2_money)
#define INSTANCE_SHA256 (capstone::rt().source_sha256.c_str())

namespace capstone {
inline double e2_dist(int a, int b) { return rt().e2_dist(a, b); }
inline double e1_dynamic_dist(int wp, int u, int v) { return rt().e1_dynamic_dist(wp, u, v); }

inline bool e2_cost_model_custom()
{
    static const bool custom = []() {
        const char * v = std::getenv("CAPSTONE_E2_COST_MODEL");
        return !(v != nullptr && std::string(v) == "farc");
    }();
    return custom;
}
inline const char * e2_cost_model_name()
{
    return e2_cost_model_custom() ? "RCSP_CUSTOM_RESOURCE_CUMULATIVE_LOAD_EXACT"
                                  : "MASTER_FARC_ARC_FLOW_LEGACY";
}

inline int e2_exact_integer_scale()
{
    static const int scale = []() {
        const int candidates[] = {1, 10, 100, 1000, 10000, 100000};
        auto exact = [](double x, int s) {
            const double y = x * (double)s;
            return std::isfinite(y) && std::fabs(y - std::round(y)) <= 1e-9;
        };
        for (int s : candidates)
        {
            bool ok = exact(Q2, s);
            for (int j = 0; j < N_CUST && ok; ++j)
                ok = exact(DEMAND[j], s);
            if (ok)
                return s;
        }
        return -1;
    }();
    return scale;
}
} // namespace capstone

inline bool capstone_agg_branching_enabled()
{
    const char * v = std::getenv("CAPSTONE_AGG_BRANCHING");
    return !(v != nullptr && v[0] == '0');
}

namespace capstone_e2_custom {
extern long long g_extendCalls;
extern long long g_dominanceCalls;
extern long long g_concatenationCalls;
extern long long g_paramArcs;
} // namespace capstone_e2_custom
