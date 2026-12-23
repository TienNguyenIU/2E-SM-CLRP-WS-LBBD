#include <algorithm>
#include <cmath>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
#include <sstream>
#include <string>
#include <vector>
#include <tuple>
#include <boost/property_tree/json_parser.hpp>
#include <boost/property_tree/ptree.hpp>
#include "bcModelingLanguageC.hpp"
#include "../include/Model.h"
#include "../include/RuntimeUniverse.hpp"
#include "../include/RuntimeInstance.hpp"
#include "../include/ProtocolRouteJson.hpp"
#include "../include/E1RoutePattern.hpp"
#include "../include/E1QuantityColumnExport.hpp"
#pragma push_macro("Q1")
#undef Q1
#include "../include/E1RouteMultiplicityAudit.hpp"
#pragma pop_macro("Q1")

struct QDel
{
    int r;
    int d;
    double qty;
};

struct FarcExport
{
    int d;
    int u;
    int v;
    double val;
};

struct E2RouteExport
{
    int dp;
    double multiplicity;
    double cost;
    double load;
    double econ;
    double co2;
    std::vector<int> path;
    bool path_order_proven;
    std::string path_source;
};

static double recomputeE2(int dp, const std::vector<int> & path, double & econ, double & co2,
                          double & load)
{
    load = 0.0;
    for (int j : path)
        load += DEMAND[j];
    econ = 0.0;
    co2 = 0.0;
    double rem = load;
    auto nid = [](int dpOrNeg1, int custOrNeg1) -> int {
        if (custOrNeg1 >= 0)
            return N_DP + custOrNeg1;
        return dpOrNeg1;
    };
    int prev = nid(dp, -1);
    for (int j : path)
    {
        int cur = nid(-1, j);
        econ += E2_MONEY[prev][cur];
        double dist = capstone::e2_dist(prev, cur);
        co2 += dist * (ALPHA2 + BETA2 * rem);
        rem -= DEMAND[j];
        if (rem < 0)
            rem = 0;
        prev = cur;
    }
    int back = nid(dp, -1);
    econ += E2_MONEY[prev][back];
    double dist = capstone::e2_dist(prev, back);
    co2 += dist * (ALPHA2 + BETA2 * rem);
    econ += E2_DISPATCH;
    return W_C * econ + W_E * co2;
}

static bool collectE2FromSol(BcSolution & csol, double mult, std::vector<E2RouteExport> & e2routes,
                             int & nRejectedFractional)
{
    BcFormulation form = csol.formulation();
    if (!form.isDefined() || !form.isColGenSp())
        return false;
    const int dp = form.id().first();
    if (dp < 0 || dp >= N_DP)
        return false;

    if (std::fabs(mult) <= 1e-9)
        return false;
    const double rounded = std::round(mult);
    if (mult < 0.0 || std::fabs(mult - rounded) > 1e-5 || rounded < 1.0 - 1e-9)
    {
        ++nRejectedFractional;
        std::cout << "[Export] REJECT non-integer E2 multiplicity mult=" << mult << " dp=" << dp
                  << std::endl;
        return false;
    }

    std::set<BcVar> spVars;
    csol.getVar(spVars);
    std::vector<int> cover;
    double costVal = 0.0;
    std::vector<std::pair<int, int>> yArcs;
    for (const BcVar & v : spVars)
    {
        const double val = csol.getVarVal(v);
        if (std::fabs(val) < 1e-9)
            continue;
        const std::string & g = v.genericName();
        if (g == "X" || (!g.empty() && g[0] == 'X'))
        {
            if (val > 0.5)
                cover.push_back(v.id().first());
        }
        else if (g == "COST" || g.find("COST") != std::string::npos)
        {
            costVal = val;
        }
        else if (g == "YARC" || g.find("YARC") != std::string::npos)
        {
            if (val > 0.5)
                yArcs.push_back(std::make_pair(v.id().first(), v.id().second()));
        }
    }
    if (cover.empty())
        return false;

    std::vector<int> path;
    bool pathReliable = false;
    std::string pathSource = "unverified";
    if (!yArcs.empty())
    {
        std::map<int, int> next;
        bool multiOut = false;
        for (const auto & e : yArcs)
        {
            if (next.count(e.first))
                multiOut = true;
            next[e.first] = e.second;
        }
        if (!multiOut)
        {
            int cur = 0; // depot (YARC index)
            std::vector<int> custPath;
            std::set<int> seen;
            for (int step = 0; step <= N_CUST + 1; ++step)
            {
                auto it = next.find(cur);
                if (it == next.end())
                    break;
                const int nxt = it->second;
                if (nxt == 0)
                {
                    std::vector<int> orderedCover(cover.begin(), cover.end());
                    std::vector<int> orderedPath(custPath.begin(), custPath.end());
                    std::sort(orderedCover.begin(), orderedCover.end());
                    std::sort(orderedPath.begin(), orderedPath.end());
                    pathReliable = (orderedPath == orderedCover) &&
                        (yArcs.size() == custPath.size() + 1);
                    break;
                }
                if (nxt < 1 || nxt > N_CUST || !seen.insert(nxt).second)
                {
                    pathReliable = false;
                    break;
                }
                custPath.push_back(nxt - 1); // to 0-based customer
                cur = nxt;
            }
            if (pathReliable)
            {
                path = custPath;
                pathSource = "yarc";
                std::cout << "[Export] E2 path reconstructed from YARC (forward physical)"
                          << std::endl;
            }
        }
    }
    if (!pathReliable)
    {
        std::vector<int> ordered = csol.orderedIds();
        std::vector<int> cand;
        bool ok = !ordered.empty();
        for (int id : ordered)
        {
            if (id == 0 || id == N_CUST + 1)
                continue; // depot / sink vertices
            if (id >= 1 && id <= N_CUST)
                cand.push_back(id - 1);
            else if (id >= 0 && id < N_CUST)
                cand.push_back(id);
            else
            {
                ok = false;
                break;
            }
        }
        if (ok && cand.size() == cover.size())
        {
            std::vector<int> sortedCand = cand, sortedCover = cover;
            std::sort(sortedCand.begin(), sortedCand.end());
            std::sort(sortedCover.begin(), sortedCover.end());
            if (sortedCand == sortedCover)
            {
                bool yarcOk = true;
                if (!yArcs.empty())
                {
                    std::set<std::pair<int, int>> yset(yArcs.begin(), yArcs.end());
                    int prev = 0;
                    for (int j : cand)
                    {
                        if (!yset.count(std::make_pair(prev, j + 1)))
                        {
                            yarcOk = false;
                            break;
                        }
                        prev = j + 1;
                    }
                    if (yarcOk && !yset.count(std::make_pair(prev, 0)))
                        yarcOk = false;
                }
                if (yarcOk && !yArcs.empty())
                {
                    path = cand;
                    pathReliable = true;
                    pathSource = "orderedIds_verified";
                    std::cout << "[Export] E2 path from orderedIds (verified)" << std::endl;
                }
            }
        }
    }
    if (!pathReliable)
    {
        path.clear();
        pathSource = "unverified";
        std::cout << "[Export] REJECT unverified E2 order dp=" << dp
                  << " (no sorted-cover fallback)" << std::endl;
    }

    double econ = 0, co2 = 0, load = 0;
    double ws = 0.0;
    if (pathReliable)
        ws = recomputeE2(dp, path, econ, co2, load);
    else
    {
        for (int j : cover)
            load += DEMAND[j];
    }
    E2RouteExport er;
    er.dp = dp;
    er.multiplicity = rounded;
    er.cost = costVal > 1e-12 ? costVal : ws;
    er.load = load;
    er.econ = econ;
    er.co2 = co2;
    er.path = path;
    er.path_order_proven = pathReliable;
    er.path_source = pathSource;
    e2routes.push_back(er);
    return true;
}

static bool writeNativeE1PrimalJson(const std::string & outPath, BcSolution & solution)
{
    using namespace capstone;
    const auto & patterns = capstone_e1_route::registry();
    std::ofstream ofs(outPath.c_str());
    ofs.precision(17);
    const bool quantityMode = []() {
        const char * mode = std::getenv("CAPSTONE_E1_MODE");
        return mode != nullptr && std::string(mode) == "quantity_columns";
    }();
    if (!solution.defined() || (!quantityMode && patterns.empty())) {
        ofs << "{\"solution_defined\":false,\"export_valid\":false}\n";
        return false;
    }
    std::map<int,double> lambdas;
    std::map<std::pair<int,int>,double> quantities;
    std::vector<FarcExport> e2Farcs;
    std::set<BcVar> variables;
    std::cerr << "[EXPORT_TRACE] MASTER_EXTRACT" << std::endl;
    solution.extractVar(variables);
    if (variables.empty()) solution.getVar(variables);
    bool ok = true;
    const double kQtyNoise = 1e-4;
    auto reject = [&ok](const std::string & why) {
        ok = false;
        std::cout << "[Export] REJECT " << why << std::endl;
    };
    for (const BcVar & v : variables) {
        const std::string & name = v.genericName();
        const double value = solution.getVarVal(v);
        const MultiIndex & index = v.id();
        if (!std::isfinite(value)) { reject("NONFINITE_VALUE " + name); continue; }
        if (name == "E1RLAM") {
            const int r = index.first();
            if (r < 0 || r >= static_cast<int>(patterns.size()) || value < -1e-7 ||
                std::fabs(value - std::round(value)) > 1e-5)
                reject("E1RLAM r=" + std::to_string(r) + " value=" + std::to_string(value));
            if (value > 1e-8 && std::round(value) >= 1.0) lambdas[r] += value;
        } else if (name == "E1RQ") {
            const int r = index.first(), d = index.second();
            if (r < 0 || r >= static_cast<int>(patterns.size()) ||
                d < 0 || d >= N_DP || value < -kQtyNoise)
                reject("E1RQ r=" + std::to_string(r) + " d=" + std::to_string(d) +
                       " value=" + std::to_string(value));
            if (value > 1e-8) quantities[{r,d}] += value;
        } else if (name == "FARC" && std::fabs(value) > 1e-8) {
            e2Farcs.push_back(FarcExport{
                index.first(), index.second(), index.third(), value});
        }
    }
    for (auto it = quantities.begin(); it != quantities.end();) {
        const int r = it->first.first, d = it->first.second;
        const bool onPath = r >= 0 && r < static_cast<int>(patterns.size()) &&
            std::find(patterns[r].dps.begin(), patterns[r].dps.end(), d) != patterns[r].dps.end();
        if (onPath && lambdas.count(r)) { ++it; continue; }
        if (it->second <= kQtyNoise) { it = quantities.erase(it); continue; }
        reject("E1RQ_ON_UNSELECTED_OR_OFF_PATH r=" + std::to_string(r) + " d=" + std::to_string(d) +
               " value=" + std::to_string(it->second));
        ++it;
    }
    std::vector<E2RouteExport> e2;
    int rejectedFractionalE2 = 0;
    std::cerr << "[EXPORT_TRACE] E2_COLUMN_WALK" << std::endl;
    for (BcSolution col = solution; col.defined(); col = col.next()) {
        BcFormulation formulation = col.formulation();
        if (!formulation.isDefined() || !formulation.isColGenSp()) continue;
        std::set<BcVar> spVariables;
        col.getVar(spVariables);
        bool isE1Column = false;
        for (const auto & v : spVariables)
            if (v.genericName() == "E1YARC" || v.genericName() == "E1Q")
                isE1Column = true;
        if (isE1Column) continue;
        if (!collectE2FromSol(col, (double)col.getMultiplicity(), e2,
                              rejectedFractionalE2)) reject("E2_COLUMN_COLLECT");
    }
    if (rejectedFractionalE2) reject("E2_FRACTIONAL_COLUMNS=" + std::to_string(rejectedFractionalE2));

    std::vector<double> e2out(N_DP, 0.0), customerCover(N_CUST, 0.0);
    double e2economic = 0.0, e2co2 = 0.0;
    std::map<std::tuple<int,int,int>,double> expectedE2Farc, actualE2Farc;
    for (const auto & r : e2) {
        if (!r.path_order_proven || r.dp < 0 || r.dp >= N_DP ||
            !std::isfinite(r.multiplicity) || r.multiplicity < 0.0 ||
            std::fabs(r.multiplicity - std::round(r.multiplicity)) > 1e-5) {
            reject("E2_ROUTE dp=" + std::to_string(r.dp) + " mult=" + std::to_string(r.multiplicity) +
                   " order_proven=" + std::to_string(r.path_order_proven ? 1 : 0));
            continue;
        }
        e2out[r.dp] += r.load * r.multiplicity;
        e2economic += r.econ * r.multiplicity;
        e2co2 += r.co2 * r.multiplicity;
        double remaining = r.load;
        int previous = 0;
        for (int j : r.path) {
            if (j < 0 || j >= N_CUST) { reject("E2_CUSTOMER_INDEX " + std::to_string(j)); continue; }
            customerCover[j] += r.multiplicity;
            expectedE2Farc[{r.dp,previous,j+1}] += remaining * r.multiplicity;
            remaining -= DEMAND[j];
            previous = j+1;
        }
        if (std::fabs(remaining)>1e-5) reject("E2_REMAINING_LOAD " + std::to_string(remaining));
    }
    if (!capstone::e2_cost_model_custom()) {
        for (const auto & f : e2Farcs) {
            if (f.d < 0 || f.d >= N_DP || f.u < 0 || f.u > N_CUST ||
                f.v < 1 || f.v > N_CUST || f.val < -1e-6) ok = false;
            actualE2Farc[{f.d,f.u,f.v}] += f.val;
        }
        for (const auto & i : expectedE2Farc)
            if (std::fabs(actualE2Farc[i.first]-i.second)>1e-5) ok=false;
        for (const auto & i : actualE2Farc)
            if (std::fabs(expectedE2Farc[i.first]-i.second)>1e-5) ok=false;
    } else if (!e2Farcs.empty()) {
        reject("FARC_IN_CUSTOM_MODEL"); // custom-resource model must not carry master FARC flows
    }
    for (int d=0; d<N_DP; ++d)
        if (e2out[d]>DP_CAP[d]+1e-5) reject("DP_CAPACITY d=" + std::to_string(d));
    for (int j=0; j<N_CUST; ++j)
        if (std::fabs(customerCover[j]-1.0)>1e-5)
            reject("CUSTOMER_COVER j=" + std::to_string(j) + " cover=" + std::to_string(customerCover[j]));

    std::vector<capstone_e1_multiplicity::PatternCopy> e1;
    if (quantityMode) {
        try {
            if (!rt().e1_decimal_grid_verified || rt().e1_decimal_grid_scale < 1)
                throw std::runtime_error("E1_JSON_LEXICAL_GRID_NOT_VERIFIED");
    std::cerr << "[EXPORT_TRACE] E1_PARSE" << std::endl;
            const auto columns = parseE1QuantityColumns(
                solution, (int)rt().e1_decimal_grid_scale);
            for (const auto & column : columns) {
                capstone_e1_multiplicity::PatternCopy row;
                row.wp = column.wp;
                row.dps = column.path;
                row.multiplicity = column.multiplicity;
                for (double q : column.per_trip_q)
                    row.q.push_back(q * column.multiplicity);
                e1.push_back(std::move(row));
            }
            if (e1.empty()) ok = false;
        } catch (const std::exception & ex) {
            std::cerr << "[E1Export] REJECT " << ex.what() << std::endl;
            ok = false;
        }
    }
    for (const auto & item : lambdas) {
        const int r = item.first;
        if (r < 0 || r >= static_cast<int>(patterns.size())) {
            ok = false; continue;
        }
        const auto & pattern = patterns[r];
        capstone_e1_multiplicity::PatternCopy row;
        row.wp = pattern.wp;
        row.dps = pattern.dps;
        row.multiplicity = item.second;
        for (int d : pattern.dps)
            row.q.push_back(quantities[{r,d}]);
        e1.push_back(std::move(row));
    }
    if (!quantityMode) {
        const auto repair = capstone_e1_multiplicity::repair_balance(e1, e2out, Q1);
        if (repair.shifts > 0)
            std::cout << "[E1Export] C1 round-off repaired: shifts=" << repair.shifts
                      << " max_shift=" << repair.max_shift << std::endl;
        if (!repair.feasible)
            std::cout << "[E1Export] C1 residual NOT repaired (audit decides): "
                      << repair.reason << std::endl;
    }
    std::cerr << "[EXPORT_TRACE] E1_GLOBAL_AUDIT" << std::endl;
    const auto e1audit = capstone_e1_multiplicity::audit(
        e1, N_WP, N_DP, Q1, WP_CAP, e2out,
        [](int w,int u,int v){return capstone::e1_dynamic_dist(w,u,v);},
        E1_MONEY_PER_KM_PROVISIONAL,E1_ALPHA,E1_BETA,W_C,W_E);
    if (!e1audit.valid) {
        ok = false;
        std::cout << "[E1Export] audit REJECT " << e1audit.reason << std::endl;
    }
    double e1Trips = 0.0;
    for (const auto & row : e1)
        e1Trips += row.multiplicity;
    const double reconstructed = e1audit.weighted_objective + W_C*E1_DISPATCH*e1Trips +
        W_C*e2economic + W_E*e2co2;
    if (!std::isfinite(reconstructed) ||
        std::fabs(solution.cost()-reconstructed) >
            1e-4 + 1e-7 * std::max(std::fabs(solution.cost()),std::fabs(reconstructed))) {
        ok = false;
        std::cout << "[Export] objective REJECT native=" << solution.cost()
                  << " reconstructed=" << reconstructed << std::endl;
    }

    std::cerr << "[EXPORT_TRACE] INTERNAL_JSON_WRITE" << std::endl;
    ofs << "{\"solver\":\"BaPCod_CapstoneJointBCP\","
        << "\"e1_pricing_mode\":\""
        << (quantityMode ? "EXPERIMENTAL_E1_QUANTITY_COLUMN_CG" : "EXACT_ROUTE_PATTERN_ENUMERATION_NOT_CG")
        << "\","
        << "\"solution_defined\":true,\"export_valid\":" << (ok?"true":"false")
        << ",\"obj_ub\":" << solution.cost()
        << ",\"reconstructed_ws_obj\":" << reconstructed
        << ",\"e1_route_patterns\":[";
    for (std::size_t i=0; i<e1.size(); ++i) {
        if (i) ofs << ',';
        const auto & row=e1[i];
        ofs << "{\"wp\":" << row.wp << ",\"lambda\":" << row.multiplicity
            << ",\"dps\":[";
        for (std::size_t k=0; k<row.dps.size(); ++k) ofs << (k?",":"") << row.dps[k];
        ofs << "],\"q_aggregate\":[";
        for (std::size_t k=0; k<row.q.size(); ++k) ofs << (k?",":"") << row.q[k];
        ofs << "]}";
    }
    ofs << "],\"e2_routes\":[";
    for (std::size_t i=0; i<e2.size(); ++i) {
        if (i) ofs << ',';
        const auto & row=e2[i];
        ofs << "{\"dp\":" << row.dp << ",\"mult\":" << row.multiplicity
            << ",\"load\":" << row.load << ",\"path\":[";
        for (std::size_t k=0; k<row.path.size(); ++k) ofs << (k?",":"") << row.path[k];
        ofs << "]}";
    }
    ofs << "]}" << std::endl;
    ofs.flush();
    if (!ofs.good()) ok = false;

    std::cerr << "[EXPORT_TRACE] PROTOCOL_JSON_WRITE" << std::endl;
    if (ok) {
        std::ofstream protocol((outPath + ".protocol_routes.json").c_str());
        protocol.precision(17);
        if (!protocol.good()) return false;
        protocol << "{\"E1\":[";
        bool first=true;
        for (const auto & row : e1) {
            const auto & wp=rt().wp_ids[row.wp];
            const int copies=static_cast<int>(std::llround(row.multiplicity));
            for (int c=0; c<copies; ++c) {
                if (!first) protocol << ',';
                first=false;
                protocol << "{\"wp\":" << protocolJsonString(wp)
                         << ",\"path\":[" << protocolJsonString(wp);
                for (int d : row.dps)
                    protocol << ',' << protocolJsonString(rt().dp_ids[d]);
                protocol << ',' << protocolJsonString(wp) << "],\"deliveries\":{";
                for (std::size_t k=0; k<row.dps.size(); ++k) {
                    if (k) protocol << ',';
                    protocol << protocolJsonString(rt().dp_ids[row.dps[k]]) << ':'
                             << row.q[k] / row.multiplicity;
                }
                protocol << "}}";
            }
        }
        protocol << "],\"E2\":[";
        bool firstE2=true;
        for (const auto & r : e2) {
            const auto & dp=rt().dp_ids[r.dp];
            std::vector<std::string> customers;
            for (int j : r.path) customers.push_back(rt().cust_ids[j]);
            for (int copy=0; copy<static_cast<int>(std::llround(r.multiplicity)); ++copy)
                writeProtocolE2Route(protocol,firstE2,dp,customers);
        }
        protocol << "]}" << std::endl;
        protocol.flush();
        if (!protocol.good()) return false;
    }
    return ok;
}

static std::string find_bc_cfg()
{
    const char * env = std::getenv("CAPSTONE_BC_CFG");
    if (env && *env)
        return std::string(env);
    const char * cands[] = {
        "config/bc.cfg",
        "Demos/CapstoneJointBCPDemoRuntime/config/bc.cfg",
        "C:/opt/bapcodframework/Demos/CapstoneJointBCPDemoRuntime/config/bc.cfg",
        nullptr};
    for (int i = 0; cands[i]; ++i)
    {
        std::ifstream f(cands[i]);
        if (f.good())
            return std::string(cands[i]);
    }
    return "config/bc.cfg";
}

static void write_capabilities_json()
{
    const char * mode = std::getenv("CAPSTONE_E1_MODE");
    const bool dynamic = mode != nullptr && std::string(mode) == "quantity_columns";
    const char * allOrdersEnv = std::getenv("CAPSTONE_E1_ALL_ORDERS");
    const bool allOrders = allOrdersEnv != nullptr && allOrdersEnv[0] == '1';
    std::cout << "{"
              << "\"runtime_instance\":true,"
              << "\"runtime_build\":\"CapstoneLBBDIPSP_20261129\","
              << "\"request_schemas\":[\"A_JOINT_IP_SP_REQUEST_V1\",\"A_JOINT_IP_SP_REQUEST_V2\"],"
              << "\"fixed_dispatch_per_trip\":true,"
              << "\"initial_primal_bound_cutoff\":true,"
              << "\"tree_completion_source\":\"bcFailToSolveModel==0 (gap closed, VRPSolver rule)\","
              << "\"native_dynamic_e1_e2\":" << (dynamic ? "true" : "false") << ","
              << "\"e1_rcsp\":false,"
              << "\"e1_route_pattern_master\":true,"
              << "\"e1_pattern_set\":\"" << (allOrders ? "ALL_ORDERS" : "NONDOMINATED_ORDERS_BOUNDED_LOAD") << "\","
              << "\"e1_dynamic_column_pricing\":" << (dynamic ? "true" : "false") << ","
              << "\"e1_dynamic_pricing_validation\":\"" << (dynamic ? "EXPERIMENTAL_NOT_BCP_CERTIFIED" : "OFF") << "\","
              << "\"e2_rcsp\":true,"
              << "\"continuous_e1_q\":" << (dynamic ? "false" : "true") << ","
              << "\"e1_integer_quantity_columns\":" << (dynamic ? "true" : "false") << ","
              << "\"load_dependent_co2\":true,"
              << "\"e2_cost_model\":\"" << capstone::e2_cost_model_name() << "\","
              << "\"e2_load_cost_exact_in_pricing\":" << (capstone::e2_cost_model_custom() ? "true" : "false") << ","
              << "\"rcsp_meta_solver_required\":" << (capstone::e2_cost_model_custom() ? "true" : "false") << ","
              << "\"trip_count_floors\":true,"
              << "\"aggregated_branching\":" << (capstone_agg_branching_enabled() ? "true" : "false") << ","
              << "\"joint_c1\":true,"
              << "\"lb_certificate\":true,"
              << "\"lb_certificate_source\":\"BcInitialisation::getStatisticValue(bcRecBestDb)\","
              << "\"independent_routes_export\":true,"
              << "\"supported_cuts\":[\"off\",\"rcc\",\"rank1\",\"both\"],"
              << "\"model_policy_sha256\":\"*\","
              << "\"accept_any_policy_sha\":true,"
              << "\"fleet_scope\":\"" << (dynamic ? "E1_QUANTITY_COLUMNS_EXPERIMENTAL" : "UNLIMITED_E1_EXACT_ENUMERATED_PATTERNS") << "\","
              << "\"unrestricted_e1_routesp_cg\":false,"
              << "\"full_a_certification_ready\":" << (dynamic ? "false" : "true") << ","
              << "\"bcp_tree_completion_api_verified\":" << (dynamic ? "false" : "true")
              << "}\n";
}

struct NativeBoundCertificate
{
    bool lower_bound_proven = false;
    bool optimality_proven = false;
    bool db_finite = false;
    double certified_lb = 0.0;
    double dual_bound_raw = 0.0;
    double statistic_incumbent = 0.0;
    long nodes_processed = 0;
    long fail_counter = -1;
    bool search_completed = false;      // bcFailToSolveModel == 0 (gap closed)
    bool proven_infeasible = false;     // completed, no solution, no cutoff
    bool no_better_than_cutoff = false; // completed, no solution below cutoff
    bool cutoff_bound = false;          // interrupted, no solution below cutoff, bound valid
    bool status_optimum = false;
    double absolute_gap = 0.0;
    double relative_gap = 0.0;
    std::string status_text;
};

static NativeBoundCertificate certifyNativeBounds(BcInitialisation & bapcodInit,
                                                 BcModel & model,
                                                 BcSolution & solution,
                                                 bool exportOk)
{
    NativeBoundCertificate cert;
    BcFormulation master = model.master();
    BcSolutionStatus st = master.getStatus();
    cert.status_optimum = st.intersects(BcSolutionStatus(BcSolutionStatus::Optimum));
    {
        std::ostringstream oss;
        st.print(oss);
        cert.status_text = oss.str();
        for (char & c : cert.status_text)
            if (c == '\n' || c == '\r')
                c = ' ';
    }
    cert.dual_bound_raw = bapcodInit.getStatisticValue("bcRecBestDb");
    cert.statistic_incumbent = bapcodInit.getStatisticValue("bcRecBestInc");
    cert.nodes_processed = bapcodInit.getStatisticCounter("bcCountNodeProc");
    cert.fail_counter = bapcodInit.getStatisticCounter("bcFailToSolveModel");
    cert.search_completed = (cert.fail_counter == 0);
    const double db = cert.dual_bound_raw;
    cert.db_finite = std::isfinite(db) && (db > -1e100) && (db < 1e100);
    const bool hasSolution = solution.defined();
    const bool audited = hasSolution && exportOk;
    const double ub = hasSolution ? solution.cost() : 0.0;

    if (cert.search_completed)
    {
        if (audited && std::isfinite(ub))
        {
            cert.lower_bound_proven = true;
            cert.certified_lb = cert.db_finite ? (std::min)(db, ub) : ub;
            cert.optimality_proven = true;
        }
        else if (!hasSolution)
        {
            if (capstone::rt().has_cutoff)
            {
                const double c = capstone::rt().cutoff_ub;
                cert.no_better_than_cutoff = true;
                cert.lower_bound_proven = true;
                cert.certified_lb = c - (2e-6 + 2e-9 * std::fabs(c));
            }
            else
            {
                cert.proven_infeasible = true;
            }
        }
    }
    else if (audited && cert.db_finite && std::isfinite(ub) && db <= ub + 1e-4)
    {
        cert.lower_bound_proven = true;
        cert.certified_lb = db;
    }
    else if (!hasSolution && capstone::rt().has_cutoff && cert.db_finite)
    {
        const double c = capstone::rt().cutoff_ub;
        cert.cutoff_bound = true;
        cert.lower_bound_proven = true;
        cert.certified_lb = (std::min)(db, c - (2e-6 + 2e-9 * std::fabs(c)));
    }
    if (cert.lower_bound_proven && audited)
    {
        cert.absolute_gap = (std::max)(0.0, ub - cert.certified_lb);
        cert.relative_gap = cert.absolute_gap / (std::max)(1.0, std::fabs(ub));
    }
    return cert;
}

static bool loadAuditedRouteMembers(const std::string & filePath, std::string & members)
{
    try
    {
        std::ifstream in(filePath.c_str());
        if (!in.good()) return false;
        std::ostringstream raw;
        raw << in.rdbuf();
        const std::string doc = raw.str();
        boost::property_tree::ptree tree;
        std::istringstream check(doc);
        boost::property_tree::read_json(check, tree);
        if (tree.size() != 2 || !tree.get_child_optional("E1") ||
            !tree.get_child_optional("E2")) return false;
        const auto l = doc.find('{');
        const auto r = doc.rfind('}');
        if (l == std::string::npos || r == std::string::npos || l >= r)
            return false;
        members = doc.substr(l + 1, r - l - 1);
        return true;
    }
    catch (const std::exception &)
    {
        return false;
    }
}

int main(int argc, char * argv[])
{
    std::string reqPath, resPath;
    bool caps = false;
    for (int i = 1; i < argc; ++i)
    {
        const std::string a = argv[i];
        if (a == "--capabilities")
            caps = true;
        else if (a == "--request" && i + 1 < argc)
            reqPath = argv[++i];
        else if (a == "--response" && i + 1 < argc)
            resPath = argv[++i];
        else if (a == "-b" || a == "--")
            break;
    }
    if (caps)
    {
        write_capabilities_json();
        return 0;
    }
    if (reqPath.empty() || resPath.empty())
    {
        std::cerr << "Usage:\n  CapstoneJointBCPDemoRuntime.exe --capabilities\n"
                     "  CapstoneJointBCPDemoRuntime.exe --request REQ.json --response RES.json\n";
        return 3;
    }

    try
    {
        capstone::RuntimeInstance inst;
        inst.load_from_request_json(reqPath);
        capstone::set_runtime_instance(inst);
    }
    catch (const std::exception & ex)
    {
        std::ofstream ofs(resPath.c_str());
        ofs << "{\"status\":\"UNRESOLVED\",\"reason\":\"REQUEST_REJECTED\"}\n";
        std::cerr << "[FATAL] request rejected: " << ex.what() << std::endl;
        return 3;
    }

#ifdef _WIN32
    _putenv_s("CAPSTONE_USE_E2_RCSP", "1");
    _putenv_s("CAPSTONE_E2_CUTS", capstone::rt().cuts.c_str());
    _putenv_s("CAPSTONE_RANK1_AUDIT", "1");
#else
    setenv("CAPSTONE_USE_E2_RCSP", "1", 1);
    setenv("CAPSTONE_E2_CUTS", capstone::rt().cuts.c_str(), 1);
    setenv("CAPSTONE_RANK1_AUDIT", "1", 1);
#endif


    try {
    const std::string cfg = find_bc_cfg();
    std::string arg0 = argv[0] ? argv[0] : "CapstoneJointBCPDemoRuntime";
    std::string dashb = "-b";
    std::string cfgCopy = cfg;
    char * bapArgv[] = {&arg0[0], &dashb[0], &cfgCopy[0], nullptr};
    int bapArgc = 3;

    BcInitialisation bapcodInit(bapArgc, bapArgv);
    if (capstone::e2_cost_model_custom() && bapcodInit.param().RCSPuseMetaSolver() <= 0)
    {
        std::cerr << "[FATAL] E2 custom CO2 resource requires RCSPuseMetaSolver >= 1" << std::endl;
        std::ofstream reject(resPath.c_str());
        reject << "{\"status\":\"UNRESOLVED\",\"reason\":\"E2_CUSTOM_RESOURCE_REQUIRES_RCSP_META_SOLVER\","
                  "\"native_lower_bound_proven\":false,"
                  "\"native_optimality_proven\":false,"
                  "\"full_a_certification_ready\":false}\n";
        return 3;
    }
    BcModel model(bapcodInit, "CapstoneJointBCPRuntime");
    try {
        buildJointBcpModel(model);
    } catch (const std::exception & ex) {
        std::cerr << "[FATAL] E1 route master failed: " << ex.what() << std::endl;
        std::ofstream reject(resPath.c_str());
        reject << "{\"status\":\"UNRESOLVED\",\"reason\":\"E1_ROUTE_MASTER_BUILD_FAILED\","
                  "\"native_lower_bound_proven\":false,"
                  "\"native_optimality_proven\":false,"
                  "\"full_a_certification_ready\":false}\n";
        return 3;
    }

    BcSolution solution = model.solve();
    const bool defined = solution.defined();
    std::cout << "CapstoneJointBCPRuntime solution defined=" << (defined ? 1 : 0);
    if (defined)
        std::cout << " cost=" << solution.cost();
    else
        std::cout << " cost=na (no incumbent; NOT INFEASIBLE_PROVEN)";
    std::cout << std::endl;
    const char *dumpEnv = std::getenv("CAPSTONE_DEBUG_FULL_SOLUTION_DUMP");
    const bool dumpFullSolution = dumpEnv && std::string(dumpEnv) == "1";
    if (defined && dumpFullSolution) {
        std::cerr << "[EXPORT_TRACE] BEFORE_FULL_BCSOLUTION_DUMP" << std::endl;
        std::cout << solution << std::endl;
        std::cerr << "[EXPORT_TRACE] AFTER_FULL_BCSOLUTION_DUMP" << std::endl;
    } else if (defined) {
        std::cerr << "[EXPORT_TRACE] SKIP_FULL_BCSOLUTION_DUMP" << std::endl;
    }
    std::cerr << "[EXPORT_TRACE] BEFORE_BAPCOD_STATISTICS" << std::endl;
    bapcodInit.outputBaPCodStatistics("CapstoneJointBCPRuntime");
    std::cerr << "[EXPORT_TRACE] AFTER_BAPCOD_STATISTICS" << std::endl;

    const std::string internalPath = resPath + ".internal.json";
#ifdef _WIN32
    _putenv_s("CAPSTONE_RESULT_JSON", internalPath.c_str());
#endif
    bool exportOk = false;
    if (defined) {
        std::cerr << "[EXPORT_TRACE] BEFORE_TYPED_EXPORT" << std::endl;
        exportOk = writeNativeE1PrimalJson(internalPath, solution);
        std::cerr << "[EXPORT_TRACE] AFTER_TYPED_EXPORT ok=" << (exportOk ? 1 : 0) << std::endl;
    }
    else
    {
        std::ofstream stub(internalPath.c_str());
        stub << "{\"solution_defined\":false}\n";
    }

    std::string auditedRouteMembers;
    if (exportOk && !loadAuditedRouteMembers(internalPath + ".protocol_routes.json",
                                              auditedRouteMembers))
    {
        std::cerr << "[Export] REJECT invalid/missing typed protocol routes" << std::endl;
        exportOk = false;
    }

    const bool customCo2 = capstone::e2_cost_model_custom();
    const bool customActive = !customCo2 ||
        (capstone_e2_custom::g_paramArcs > 0 && capstone_e2_custom::g_extendCalls > 0);
    std::cout << "[E2Custom] model=" << capstone::e2_cost_model_name()
              << " param_arcs=" << capstone_e2_custom::g_paramArcs
              << " extend_calls=" << capstone_e2_custom::g_extendCalls
              << " dominance_calls=" << capstone_e2_custom::g_dominanceCalls
              << " concatenation_calls=" << capstone_e2_custom::g_concatenationCalls
              << " active=" << (customActive ? 1 : 0) << std::endl;
    if (!customActive)
    {
        std::cerr << "[FATAL] E2 custom CO2 resource was never used by RCSP: fail closed" << std::endl;
        exportOk = false;
    }

    std::cerr << "[EXPORT_TRACE] BEFORE_BOUND_CERT" << std::endl;
    NativeBoundCertificate boundCert =
        certifyNativeBounds(bapcodInit, model, solution, exportOk);
    std::cerr << "[EXPORT_TRACE] AFTER_BOUND_CERT" << std::endl;
    if (!customActive)
    {
        boundCert.lower_bound_proven = false;
        boundCert.optimality_proven = false;
        boundCert.proven_infeasible = false;
        boundCert.no_better_than_cutoff = false;
        boundCert.cutoff_bound = false;
    }
    const char * requestedMode = std::getenv("CAPSTONE_E1_MODE");
    const bool experimentalE1 = requestedMode &&
        std::string(requestedMode) == "quantity_columns";
    if (experimentalE1) {
        boundCert.lower_bound_proven = false;
        boundCert.optimality_proven = false;
        boundCert.proven_infeasible = false;
        boundCert.no_better_than_cutoff = false;
        boundCert.cutoff_bound = false;
    }
    const bool provenUnrestricted = !experimentalE1 && defined && exportOk &&
        !capstone_e1_route::registry().empty();
    const char * fleetScope = experimentalE1
        ? "E1_QUANTITY_COLUMNS_EXPERIMENTAL"
        : "UNLIMITED_E1_EXACT_ENUMERATED_PATTERNS";
    std::cout << "[BoundCert] status_optimum=" << (boundCert.status_optimum ? 1 : 0)
              << " db_finite=" << (boundCert.db_finite ? 1 : 0)
              << " bcRecBestDb=" << boundCert.dual_bound_raw
              << " bcFailToSolveModel=" << boundCert.fail_counter
              << " search_completed=" << (boundCert.search_completed ? 1 : 0)
              << " infeasible=" << (boundCert.proven_infeasible ? 1 : 0)
              << " no_better_than_cutoff=" << (boundCert.no_better_than_cutoff ? 1 : 0)
              << " nodes=" << boundCert.nodes_processed
              << " lb_proven=" << (boundCert.lower_bound_proven ? 1 : 0)
              << " opt_proven=" << (boundCert.optimality_proven ? 1 : 0)
              << " abs_gap=" << boundCert.absolute_gap
              << " rel_gap=" << boundCert.relative_gap
              << " scope=" << fleetScope
              << " status_text=" << boundCert.status_text << std::endl;

    bool responseWritten = false;
    {
        using namespace capstone;
        const bool goodPrimal = defined && exportOk;
        std::string status = "UNRESOLVED";
        if (goodPrimal)
        {
            if (boundCert.optimality_proven)
                status = "OPTIMAL";
            else if (boundCert.lower_bound_proven)
                status = "FEASIBLE_BOUND";
            else
                status = "FEASIBLE_PRIMAL_ONLY";
        }
        else if (boundCert.proven_infeasible)
            status = "PROVEN_INFEASIBLE";
        else if (boundCert.no_better_than_cutoff)
            status = "NO_BETTER_THAN_CUTOFF";
        else if (boundCert.cutoff_bound)
            status = "CUTOFF_BOUND";
        auto jsonNumber = [](double v) -> std::string {
            if (!std::isfinite(v) || std::fabs(v) >= 1e100) return "null";
            std::ostringstream s; s.precision(17); s << v; return s.str();
        };

        std::ofstream out(resPath.c_str());
        if (out.good())
        {
            out.precision(17);
            out << "{\n"
                << "  \"schema\":\"A_JOINT_IP_SP_RESPONSE_V2\",\n"
                << "  \"source_sha256\":" << capstone::protocolJsonString(rt().source_sha256) << ",\n"
                << "  \"policy_sha256\":" << capstone::protocolJsonString(rt().policy_sha256) << ",\n"
                << "  \"period\":" << rt().period << ",\n"
                << "  \"scenario\":" << capstone::protocolJsonString(rt().scenario) << ",\n"
                << "  \"status\":" << capstone::protocolJsonString(status) << ",\n"
                << "  \"native_optimality_proven\":" << (boundCert.optimality_proven ? "true" : "false") << ",\n"
                << "  \"native_lower_bound_proven\":" << (boundCert.lower_bound_proven ? "true" : "false") << ",\n"
                << "  \"infeasibility_certificate_valid\":" << (boundCert.proven_infeasible ? "true" : "false") << ",\n"
                << "  \"no_better_than_cutoff\":" << (boundCert.no_better_than_cutoff ? "true" : "false") << ",\n"
                << "  \"search_completed\":" << (boundCert.search_completed ? "true" : "false") << ",\n"
                << "  \"bapcod_fail_counter\":" << boundCert.fail_counter << ",\n"
                << "  \"bapcod_dual_bound\":" << jsonNumber(boundCert.dual_bound_raw) << ",\n"
                << "  \"bapcod_primal_bound\":" << jsonNumber(boundCert.statistic_incumbent) << ",\n"
                << "  \"cutoff_ub\":" << (rt().has_cutoff ? jsonNumber(rt().cutoff_ub) : std::string("null")) << ",\n"
                << "  \"request_schema_version\":" << rt().schema_version << ",\n"
                << "  \"bapcod_master_status\":" << capstone::protocolJsonString(boundCert.status_text) << ",\n"
                << "  \"bapcod_nodes_processed\":" << boundCert.nodes_processed << ",\n"
                << "  \"lb_certificate_source\":\"BcInitialisation::getStatisticValue(bcRecBestDb)\",\n"
                << "  \"native_certification_scope\":" << capstone::protocolJsonString(fleetScope) << ",\n"
                << "  \"fleet_scope\":" << capstone::protocolJsonString(fleetScope) << ",\n"
                << "  \"unrestricted_e1_fleet_proven\":" << (provenUnrestricted ? "true" : "false") << ",\n"
                << "  \"unrestricted_e1_routesp_cg\":false,\n"
                << "  \"full_a_certification_ready\":" << (experimentalE1 ? "false" : "true") << ",\n"
                << "  \"bcp_tree_completion_api_verified\":" << (experimentalE1 ? "false" : "true") << ",\n"
                << "  \"export_ok\":" << (exportOk ? "true" : "false") << ",\n"
                << "  \"e2_cost_model\":" << capstone::protocolJsonString(capstone::e2_cost_model_name()) << ",\n"
                << "  \"e1_trip_lower_bound\":" << rt().e1_trip_lb << ",\n"
                << "  \"e2_route_lower_bound\":" << rt().e2_route_lb << ",\n"
                << "  \"e1_pattern_set\":" << capstone::protocolJsonString(
                       capstone_e1_route::last_report().dominance_pruning
                           ? "NONDOMINATED_ORDERS_BOUNDED_LOAD" : "ALL_ORDERS") << ",\n"
                << "  \"e1_route_patterns\":" << capstone_e1_route::registry().size() << ",\n"
                << "  \"e1_all_orders\":" << jsonNumber(capstone_e1_route::last_report().all_orders) << ",\n"
                << "  \"e1_dominance_ratio\":" << (capstone_e1_route::last_report().dominance_pruning
                       ? jsonNumber(capstone_e1_route::last_report().dominance_ratio)
                       : std::string("null")) << ",\n"
                << "  \"e1_peak_labels\":" << capstone_e1_route::last_report().peak_labels << ",\n"
                << "  \"e2_load_integer_scale\":" << capstone::e2_exact_integer_scale() << ",\n"
                << "  \"aggregated_branching\":" << (capstone_agg_branching_enabled() ? "true" : "false") << ",\n"
                << "  \"e2_custom_resource_active\":" << (customActive ? "true" : "false") << ",\n"
                << "  \"e2_custom_extend_calls\":" << capstone_e2_custom::g_extendCalls << ",\n"
                << "  \"e2_custom_dominance_calls\":" << capstone_e2_custom::g_dominanceCalls << ",\n"
                << "  \"e2_custom_concatenation_calls\":" << capstone_e2_custom::g_concatenationCalls << ",\n"
                << "  \"cutoff_bound\":" << (boundCert.cutoff_bound ? "true" : "false") << ",\n"
                << "  \"bapcod_stats\":{"
                << "\"root_db\":" << jsonNumber(bapcodInit.getStatisticValue("bcRecRootDb"))
                << ",\"root_lp\":" << jsonNumber(bapcodInit.getStatisticValue("bcRecRootLpVal"))
                << ",\"columns\":" << bapcodInit.getStatisticCounter("bcCountCol")
                << ",\"rcc_cuts\":" << bapcodInit.getStatisticCounter("bcCountCutCAP")
                << ",\"rank1_cuts\":" << bapcodInit.getStatisticCounter("bcCountCutR1C")
                << ",\"time_main_ticks\":" << jsonNumber(bapcodInit.getStatisticTime("bcTimeMain"))
                << "},\n";
            if (boundCert.lower_bound_proven)
                out << "  \"certified_lb\":" << boundCert.certified_lb << ",\n"
                    << "  \"native_absolute_gap\":" << boundCert.absolute_gap << ",\n"
                    << "  \"native_relative_gap\":" << boundCert.relative_gap << ",\n";
            else
                out << "  \"certified_lb\":null,\n"
                    << "  \"native_absolute_gap\":null,\n"
                    << "  \"native_relative_gap\":null,\n";
            if (goodPrimal)
                out << "  \"primal_incumbent_objective\":" << solution.cost() << ",\n";
            else
                out << "  \"primal_incumbent_objective\":null,\n";
            if (goodPrimal)
                out << auditedRouteMembers << "\n";
            else
                out << "  \"E1\":[],\n  \"E2\":[]\n";
            out << "}\n";
            out.flush();
            responseWritten = out.good();
        }
        std::cout << "Wrote protocol response: " << resPath << " status=" << status << std::endl;
        return (responseWritten && status != "UNRESOLVED") ? 0 : 2;
    }
    } catch (const std::exception & ex) {
        std::cerr << "[NATIVE_SOLVE] UNRESOLVED exception=" << ex.what() << std::endl;
        std::ofstream reject(resPath.c_str());
        reject << "{\"status\":\"UNRESOLVED\","
                  "\"reason\":\"NATIVE_SOLVER_EXCEPTION_OR_EXACT_PRICING_FAILURE\","
                  "\"native_lower_bound_proven\":false,"
                  "\"native_optimality_proven\":false,"
                  "\"full_a_certification_ready\":false}\n";
        return 3;
    }
}
