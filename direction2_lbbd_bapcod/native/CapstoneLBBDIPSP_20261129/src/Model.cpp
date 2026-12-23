#include "../include/Model.h"
#include "../include/E2PricingOracle.h"
#include "../include/E2RcspSolver.h"
#include "../include/E1RoutePattern.hpp"
#include "../include/E1QuantityModelAdapter.h"
#include "../include/CapstoneSeedHook.hpp"
#include "../include/RuntimeUniverse.hpp"
#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <limits>
#include <string>
#include <vector>
#ifdef BCP_RCSP_IS_FOUND
#include "bcModelRCSPSolver.hpp"
#endif

using namespace capstone;

static bool useNativeRcspE2()
{
    const char * v = std::getenv("CAPSTONE_USE_E2_RCSP");
    return (v != nullptr && v[0] == '1');
}

static bool useAggregatedBranching()
{
    return capstone_agg_branching_enabled();
}

static bool e1AllOrdersRequested()
{
    const char * v = std::getenv("CAPSTONE_E1_ALL_ORDERS");
    return v != nullptr && v[0] == '1';
}

static void addNativeE1RouteMaster(BcMaster & master, BcObjective & objective,
                                   BcConstrArray & wpcap, BcConstrArray & c1)
{
    std::vector<int> openWps, openDps;
    for (int w = 0; w < N_WP; ++w)
        if (capstone::rt().wp_open[w]) openWps.push_back(w);
    for (int d = 0; d < N_DP; ++d)
        if (capstone::rt().dp_open[d]) openDps.push_back(d);
    if (openWps.empty() || openDps.empty())
        throw std::runtime_error("E1_ROUTE_MASTER_NO_OPEN_FACILITIES");
    const double perKm = W_C * E1_MONEY_PER_KM_PROVISIONAL + W_E * E1_ALPHA;
    const double ratio = (std::isfinite(perKm) && perKm > 0.0)
        ? W_E * E1_BETA * Q1 / perKm : -1.0;
    const bool prune = !e1AllOrdersRequested() && std::isfinite(ratio) && ratio >= 0.0;
    capstone_e1_route::registry() = prune
        ? capstone_e1_route::enumerate_nondominated(
              openWps, openDps, N_DP, capstone::rt().e1_wp_dp, capstone::rt().e1_dp_dp, ratio)
        : capstone_e1_route::enumerate(
              openWps, openDps, N_DP, capstone::rt().e1_wp_dp, capstone::rt().e1_dp_dp);
    const auto & patterns = capstone_e1_route::registry();
    BcVarArray lam(master,"E1RLAM");
    lam.type('I');
    lam.defineIndexName(MultiIndexNames('r'));
    lam.priorityForMasterBranching(2);
    BcVarArray qty(master,"E1RQ");
    qty.type('C');
    qty.defineIndexName(MultiIndexNames('r','d'));
    BcConstrArray cap(master,"E1RCAP");
    const double gamma1 = capstone::runtime_loaded() ? capstone::rt().e1_trip_lb : 0.0;
    BcConstrArray e1cnt(master, "E1CNT");
    if (gamma1 > 0.5)
        e1cnt(0) >= gamma1;

    const bool agg = useAggregatedBranching();
    BcVarArray e1nw(master, "E1NW");
    BcConstrArray e1nwdef(master, "E1NWDEF");
    if (agg) {
        e1nw.type('I');
        e1nw.defineIndexName(MultiIndexNames('w'));
        e1nw.priorityForMasterBranching(3);
        for (int w : openWps) {
            BcVar nw = e1nw(w);
            nw >= 0.0;
            e1nwdef(w) == 0;
            e1nwdef[w] += 1.0 * nw;
        }
    }

    for (int r = 0; r < static_cast<int>(patterns.size()); ++r) {
        const auto & route = patterns[r];
        BcVar lr = lam(r);
        lr >= 0.0;
        if (gamma1 > 0.5)
            e1cnt[0] += 1.0 * lr;
        if (agg)
            e1nwdef[route.wp] += (-1.0) * lr;
        const double fixed = W_C * E1_DISPATCH + route.distance *
            (W_C * E1_MONEY_PER_KM_PROVISIONAL + W_E * E1_ALPHA);
        objective += fixed * lr;
        cap(r) <= 0.0;
        cap[r] += (-Q1) * lr;
        for (std::size_t j = 0; j < route.dps.size(); ++j) {
            const int d = route.dps[j];
            BcVar q = qty(r,d);
            q >= 0.0;
            const double coefficient = W_E * E1_BETA * route.prefix[j];
            objective += coefficient * q;
            cap[r] += 1.0 * q;
            c1[d] += 1.0 * q;
            wpcap[route.wp] += 1.0 * q;
        }
    }
    const auto & report = capstone_e1_route::last_report();
    const auto oldPrecision = std::cout.precision(17);
    std::cout << "[E1RouteMaster] EXACT_ENUMERATED_ROUTE_PATTERNS count="
              << patterns.size() << " all_orders=" << report.all_orders
              << " pattern_set=" << (report.dominance_pruning
                                     ? "NONDOMINATED_ORDERS_BOUNDED_LOAD" : "ALL_ORDERS")
              << " dominance_ratio=" << report.dominance_ratio
              << " peak_labels=" << report.peak_labels
              << " open_wps=" << openWps.size()
              << " open_dps=" << openDps.size()
              << " integer_lambda=1 continuous_pattern_q=1"
              << " vehicle_slots=0 dynamic_E1_pricing=0" << std::endl;
    std::cout.precision(oldPrecision);
}

static std::string e2CutsMode()
{
    if (capstone::runtime_loaded() && !capstone::rt().cuts.empty())
        return capstone::rt().cuts;
    const char * v = std::getenv("CAPSTONE_E2_CUTS");
    if (!v || !*v)
        return "off";
    std::string s(v);
    for (char & c : s)
        c = (char)std::tolower((unsigned char)c);
    if (s == "rcc" || s == "rank1" || s == "both" || s == "off")
        return s;
    std::cerr << "[FATAL] CAPSTONE_E2_CUTS must be off|rcc|rank1|both, got " << v << std::endl;
    std::exit(3);
}

static int moneyNodeGlobal(int dp, int uDepot0Cust1)
{
    if (uDepot0Cust1 == 0)
        return dp;
    return N_DP + (uDepot0Cust1 - 1);
}

void buildJointBcpModel(BcModel & model)
{
    double artCost = 1e5;
    BcObjective objective(model);
    objective.setStatus(BcObjStatus::minFloat);
    objective.setArtCostValue(artCost);

    BcMaster master(model);

    const bool nativeE1 = true;
    if (!useNativeRcspE2())
        throw std::runtime_error("E1_ROUTE_MASTER_REQUIRES_E2_RCSP");
    BcConstrArray cov(master, "COV");
    for (int j = 0; j < N_CUST; ++j)
        cov(j) == 1;
    BcConstrArray c1(master, "C1");
    for (int d = 0; d < N_DP; ++d)
        c1(d) == 0;
    BcConstrArray wpcap(master, "WPCAP");
    for (int w = 0; w < N_WP; ++w)
    {
        const double capW = (capstone::runtime_loaded() && !capstone::rt().wp_open[w]) ? 0.0 : WP_CAP[w];
        wpcap(w) <= capW;
    }

    const char * e1Mode = std::getenv("CAPSTONE_E1_MODE");
    const std::string requestedE1Mode = e1Mode ? e1Mode : "enumerated";
    if (requestedE1Mode == "quantity_columns") {
        const auto grid = addE1QuantityColumns(model, master, objective, wpcap, c1);
        std::cout << "[E1Dynamic] ENABLED_EXPERIMENTAL grid=" << grid.scale
                  << " Q_ticks=" << grid.capacityTicks
                  << " n_wp=" << N_WP
                  << " trip_upper=" << grid.maxTripsPerWp << std::endl;
    } else if (requestedE1Mode == "enumerated") {
        addNativeE1RouteMaster(master, objective, wpcap, c1);
    } else {
        throw std::runtime_error("INVALID_CAPSTONE_E1_MODE");
    }

    BcConstrArray dpcap(master, "DPCAP");
    for (int d = 0; d < N_DP; ++d)
    {
        const double capD = (capstone::runtime_loaded() && !capstone::rt().dp_open[d]) ? 0.0 : DP_CAP[d];
        dpcap(d) <= capD;
    }

    BcColGenSpArray e2Sp(model, "E2SP");
    const int maxRoutesPerDp = (std::max)(N_CUST, 4);
    const double gamma2 = capstone::runtime_loaded() ? capstone::rt().e2_route_lb : 0.0;
    BcConstrArray e2cnt(master, "E2CNT");
    if (gamma2 > 0.5)
        e2cnt(0) >= gamma2;
    const bool aggE2 = useAggregatedBranching();
    BcVarArray e2nv(master, "E2NV");
    BcConstrArray e2nvdef(master, "E2NVDEF");
    if (aggE2)
    {
        e2nv.type('I');
        e2nv.defineIndexName(MultiIndexNames('d'));
        e2nv.priorityForMasterBranching(3);
    }

    const bool wantRcsp = useNativeRcspE2();
#if !defined(BCP_RCSP_IS_FOUND)
    if (wantRcsp)
    {
        std::cerr << "[FATAL] CAPSTONE_USE_E2_RCSP=1 but BCP_RCSP_IS_FOUND not defined "
                     "(RCSP not linked). Refusing silent legacy fallback."
                  << std::endl;
        std::exit(3);
    }
    const bool useRcspE2 = false;
#else
    const bool useRcspE2 = wantRcsp;
#endif

    const bool customCo2 = capstone::e2_cost_model_custom();
    BcVarArray farc(master, "FARC");
    BcConstrArray fub(master, "FUB");
    BcConstrArray fcons(master, "FCONS");
    BcConstrArray fret(master, "FRET");
    if (useRcspE2 && !customCo2)
    {
        farc.type('C');
        farc.defineIndexName(MultiIndexNames('d', 'u', 'v'));
    }

    for (int d = 0; d < N_DP; ++d)
    {
        const bool dpOpen = !capstone::runtime_loaded() || capstone::rt().dp_open[d];
        e2Sp[d] <= (dpOpen ? maxRoutesPerDp : 0);
        e2Sp[d] >= 0;
        if (!dpOpen)
            continue; // closed DP: no E2 graph / columns

        BcVarArray xVar(e2Sp[d], "X");
        xVar.type('B');
        xVar.defineIndexName(MultiIndexNames('j'));
        xVar.priorityForMasterBranching(1);
        xVar.priorityForSubproblemBranching(-1);

        for (int j = 0; j < N_CUST; ++j)
        {
            xVar(j);
            cov[j] += 1 * ((BcVar)xVar[j]);
            c1[d] += (-DEMAND[j]) * ((BcVar)xVar[j]);
            dpcap[d] += DEMAND[j] * ((BcVar)xVar[j]);
        }

        if (useRcspE2 && aggE2)
        {
            BcVar nv = e2nv(d);
            nv >= 0.0;
            nv <= (double)maxRoutesPerDp;
            e2nvdef(d) == 0;
            e2nvdef[d] += 1.0 * nv;
        }
        if (useRcspE2)
        {
            BcVarArray yArc(e2Sp[d], "YARC");
            yArc.type('B');
            yArc.defineIndexName(MultiIndexNames('u', 'v'));
            yArc.priorityForMasterBranching(1);
            yArc.priorityForSubproblemBranching(-1);

            auto addYarc = [&](int u, int v) {
                if (u == v)
                    return;
                BcVar y = yArc(u, v);
                const int a = moneyNodeGlobal(d, u);
                const int b = moneyNodeGlobal(d, v);
                const double dist = e2_dist(a, b);
                const double money = E2_MONEY[a][b];
                double base = W_C * money + W_E * ALPHA2 * dist;
                if (u == 0)
                    base += W_C * E2_DISPATCH;
                objective += base * y;
                if (u == 0 && gamma2 > 0.5)
                    e2cnt[0] += 1.0 * y;
                if (u == 0 && aggE2)
                    e2nvdef[d] += (-1.0) * y;
            };
            if (customCo2)
            {
                BcVarArray co2Var(e2Sp[d], "CO2L");
                co2Var.type('C');
                co2Var.defineIndexName(MultiIndexNames('c'));
                co2Var.priorityForMasterBranching(-1);
                co2Var.priorityForSubproblemBranching(-1);
                co2Var(0);
                co2Var[0] >= 0;
                co2Var[0] <= 1e12;
                objective += 1.0 * ((BcVar)co2Var[0]);
            }
            auto addFarc = [&](int u, int v) {
                if (customCo2)
                    return; // load-dependent CO2 priced exactly inside RCSP
                if (u == v || v == 0)
                    return; // no load on return-to-depot
                BcVar y = yArc[u][v];
                BcVar f = farc(d, u, v);
                f >= 0;
                f <= Q2;
                const int a = moneyNodeGlobal(d, u);
                const int b = moneyNodeGlobal(d, v);
                const double dist = e2_dist(a, b);
                objective += (W_E * BETA2 * dist) * f;
                fub(d, u, v) <= 0;
                fub[d][u][v] += 1.0 * f;
                fub[d][u][v] += (-Q2) * y;
            };

            for (int j = 1; j <= N_CUST; ++j)
            {
                addYarc(0, j);
                addFarc(0, j);
            }
            for (int i = 1; i <= N_CUST; ++i)
                for (int j = 1; j <= N_CUST; ++j)
                    if (i != j)
                    {
                        addYarc(i, j);
                        addFarc(i, j);
                    }
            for (int i = 1; i <= N_CUST; ++i)
                addYarc(i, 0); // return: base cost only

            for (int j = 0; j < N_CUST && !customCo2; ++j)
            {
                const int u = j + 1;
                fcons(d, j) == 0;
                // incoming from depot
                fcons[d][j] += 1.0 * ((BcVar)farc[d][0][u]);
                for (int i = 1; i <= N_CUST; ++i)
                {
                    if (i == u)
                        continue;
                    fcons[d][j] += 1.0 * ((BcVar)farc[d][i][u]);
                    fcons[d][j] += (-1.0) * ((BcVar)farc[d][u][i]);
                }
                fcons[d][j] += (-DEMAND[j]) * ((BcVar)xVar[j]);
            }

#ifdef BCP_RCSP_IS_FOUND
            E2RcspSolver * rcsp = new E2RcspSolver(e2Sp[d], d);
            e2Sp(d).attach(rcsp->getOracle());
#endif
        }
        else
        {
            BcVarArray costVar(e2Sp[d], "COST");
            costVar.type('C');
            costVar.defineIndexName(MultiIndexNames('c'));
            costVar.priorityForMasterBranching(-1);
            costVar.priorityForSubproblemBranching(-1);
            costVar(0);
            costVar[0] >= 0;
            costVar[0] <= 1e7;
            objective += 1.0 * ((BcVar)costVar[0]);

            E2PricingOracle * oracle = new E2PricingOracle(d);
            e2Sp(d).attach(oracle);
        }
    }

    const std::string cuts = e2CutsMode();
    if (cuts != "off" && !useRcspE2)
    {
        std::cerr << "[FATAL] CAPSTONE_E2_CUTS!=" << cuts
                  << " requires CAPSTONE_USE_E2_RCSP=1" << std::endl;
        std::exit(3);
    }
    if (cuts != "off")
    {
        std::cout << "[Cuts] E2-scoped packing certificate:"
                  << " E1_numPackSets=0; E2_packing_ids=customers[0.." << (N_CUST - 1)
                  << "]; Rank-1=packing-only (RCSPrankOneCutsTypeToSeparate=1);"
                  << " covering Rank-1 disabled; nativeE1=" << (nativeE1 ? 1 : 0)
                  << std::endl;
    }
    {
        const char *forceFc = std::getenv("CAPSTONE_RANK1_FORCE_FAILCLOSED");
        const bool forceFailClosed =
            forceFc != nullptr && forceFc[0] != '\0' && std::strcmp(forceFc, "0") != 0;
        if (forceFailClosed && nativeE1 && (cuts == "rank1" || cuts == "both"))
        {
            std::cerr << "[FATAL] CAPSTONE_E2_CUTS=" << cuts
                      << " forced fail-closed (CAPSTONE_RANK1_FORCE_FAILCLOSED=1)."
                      << std::endl;
            std::exit(3);
        }
    }
    if (useRcspE2 && cuts != "off")
    {
#ifdef BCP_RCSP_IS_FOUND
        auto exactScaled = [](double x, int scale) -> bool {
            if (!std::isfinite(x))
                return false;
            const double y = x * (double)scale;
            if (!std::isfinite(y))
                return false;
            return std::fabs(y - std::round(y)) <= 1e-9;
        };
        auto safeScaledInt = [](double x, int scale, const char * name) -> int {
            const double y = x * (double)scale;
            if (!std::isfinite(y))
            {
                std::cerr << "[FATAL] RCC non-finite scaled " << name << "=" << x
                          << " scale=" << scale << std::endl;
                std::exit(3);
            }
            const long long v = (long long)std::llround(y);
            if (v < 0 || v > (long long)(std::numeric_limits<int>::max)())
            {
                std::cerr << "[FATAL] RCC int overflow " << name << "=" << x
                          << " scale=" << scale << " rounded=" << v << std::endl;
                std::exit(3);
            }
            return (int)v;
        };
        int scale = -1;
        const int scaleCand[] = {1, 10, 100, 1000, 10000, 100000};
        for (int s : scaleCand)
        {
            bool ok = exactScaled(Q2, s);
            for (int j = 0; j < N_CUST && ok; ++j)
                ok = exactScaled(DEMAND[j], s);
            if (ok)
            {
                scale = s;
                break;
            }
        }
        if ((cuts == "rcc" || cuts == "both") && scale < 0)
        {
            std::cerr << "[FATAL] RCC requested but no exact integer scale for DEMAND/Q2 "
                         "(refuse unsafe rounding that can invalidate feasible routes)."
                      << std::endl;
            std::exit(3);
        }
        if (cuts == "rcc" || cuts == "both")
        {
            std::vector<int> demands(N_CUST, 0);
            for (int j = 0; j < N_CUST; ++j)
                demands[j] = safeScaledInt(DEMAND[j], scale, "DEMAND");
            const int q2i = safeScaledInt(Q2, scale, "Q2");
            new BcCapacityCutConstrArray(master, q2i, demands, true, true, -1, 3.0, 1.0);
            std::cout << "[Cuts] RCC enabled exact_scale=" << scale << " Q2i=" << q2i
                      << std::endl;
        }
        if (cuts == "rank1" || cuts == "both")
        {
            new BcLimMemRankOneCutConstrArray(master, 1.0, 1.0, true);
            std::cout << "[Cuts] limited-memory Rank-1 packing-only "
                         "(RCSPrankOneCutsTypeToSeparate=1; covering Rank-1 disabled)"
                      << std::endl;
        }
#else
        std::cerr << "[FATAL] CAPSTONE_E2_CUTS set but RCSP not linked" << std::endl;
        std::exit(3);
#endif
    }

    if (requestedE1Mode == "quantity_columns" && capstone_seed::enabled())
        capstone_seed::initialize(master, e2Sp);
    if (capstone::runtime_loaded() && capstone::rt().has_cutoff)
    {
        objective <= capstone::rt().cutoff_ub;
        std::cout << "[Cutoff] initial primal bound=" << capstone::rt().cutoff_ub << std::endl;
    }
    std::cout << "CapstoneJointBCP: E1_mode=unlimited_E1_route_pattern_master_enumerated" << " route_patterns=" << capstone_e1_route::registry().size() << " N_DP=" << N_DP << " N_CUST=" << N_CUST
              << " w_C=" << W_C << " w_E=" << W_E << " Q2=" << Q2
              << (useRcspE2 ? (customCo2 ? " (E2 RCSP+YARC, exact load-dependent CO2 = custom RCSP resource)"
                                         : " (E2 RCSP+YARC+FARC legacy load-dependent CO2)")
                            : " (E2 LEGACY exhaustive E2PricingOracle)")
              << " cuts=" << cuts << std::endl;
}
