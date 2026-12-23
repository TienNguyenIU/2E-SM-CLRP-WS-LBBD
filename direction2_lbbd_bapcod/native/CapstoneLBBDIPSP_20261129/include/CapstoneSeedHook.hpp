#pragma once
#include "E2RcspSolver.h"
#ifdef BCP_RCSP_IS_FOUND
#include "rcsp_interface.hpp"
#endif
#include "bcModelingLanguageC.hpp"
#include "RuntimeUniverse.hpp"
#include <boost/property_tree/json_parser.hpp>
#include <boost/property_tree/ptree.hpp>
#include <cmath>
#include <cstdlib>
#include <iostream>
#include <map>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>
#include <algorithm>
#include <cstdint>
#include <set>

namespace capstone_seed {
using boost::property_tree::ptree;
inline std::map<int, BcFormulation> &e1Forms() {
    static std::map<int, BcFormulation> forms;
    return forms;
}
inline void registerE1Form(int wp, const BcFormulation &form) {
    e1Forms()[wp] = form;
}
inline int indexOf(const std::vector<std::string> &ids, const std::string &id) {
    auto it = std::find(ids.begin(), ids.end(), id);
    if (it == ids.end()) throw std::runtime_error("SEED_UNKNOWN_ID:" + id);
    return static_cast<int>(it - ids.begin());
}
inline std::vector<std::string> pathStrings(const ptree &p) {
    std::vector<std::string> v;
    for (const auto &kv : p) v.push_back(kv.second.get_value<std::string>());
    return v;
}
inline long long ticks(double q, long long scale) {
    if (!std::isfinite(q) || q < 0 || scale <= 0)
        throw std::runtime_error("SEED_BAD_QUANTITY");
    const double t = q * static_cast<double>(scale);
    if (!std::isfinite(t) || t > 2.0e9 || std::fabs(t - std::round(t)) > 1e-6)
        throw std::runtime_error("SEED_QUANTITY_NOT_EXACT_GRID");
    return static_cast<long long>(std::llround(t));
}
inline bool enabled() {
    const char *p = std::getenv("CAPSTONE_BCP_SEED_FILE");
    return p && *p;
}
inline std::vector<std::unique_ptr<BcSolution>> &keepAlive() {
    static auto *holder = new std::vector<std::unique_ptr<BcSolution>>();
    return *holder;
}

inline void dumpSolutionChain(BcSolution &head, const char *label) {
    std::cout << "[BAPCOD_SEED_ADMISSION] CHAIN_DUMP_BEGIN label=" << label << std::endl;
    int idx = 0;
    int nonempty = 0;
    for (BcSolution cur = head; cur.defined(); cur = cur.next(), ++idx) {
        BcFormulation form = cur.formulation();
        std::set<BcVar> vars;
        cur.getVar(vars);
        double absSum = 0.0;
        int nonzero = 0;
        for (const BcVar &v : vars) {
            const double val = cur.getVarVal(v);
            if (std::fabs(val) > 1e-12) {
                ++nonzero;
                absSum += std::fabs(val);
            }
        }
        if (nonzero > 0) ++nonempty;
        const bool hasOrdered = !cur.orderedIds().empty();
        std::cout << "[BAPCOD_SEED_ADMISSION] node=" << idx
                  << " form=" << (form.isDefined() ? form.name() : std::string("<undef>"))
                  << " mult=" << cur.getMultiplicity()
                  << " nVar=" << vars.size()
                  << " nNonzero=" << nonzero
                  << " absSum=" << absSum
                  << " hasOrderedPath=" << (hasOrdered ? 1 : 0)
                  << " orderedLen=" << cur.orderedIds().size()
                  << " cost=" << cur.cost()
                  << std::endl;
        int printed = 0;
        for (const BcVar &v : vars) {
            const double val = cur.getVarVal(v);
            if (std::fabs(val) <= 1e-12) continue;
            std::cout << "[BAPCOD_SEED_ADMISSION]   var=" << v.name()
                      << " val=" << val << std::endl;
            if (++printed >= 12) {
                if (nonzero > printed)
                    std::cout << "[BAPCOD_SEED_ADMISSION]   ... +"
                              << (nonzero - printed) << " more nonzero vars" << std::endl;
                break;
            }
        }
    }
    std::cout << "[BAPCOD_SEED_ADMISSION] CHAIN_DUMP_END nodes=" << idx
              << " nonempty=" << nonempty << std::endl;
}

inline void initialize(BcMaster &master, BcColGenSpArray &e2Sp) {
    const char *seedPath = std::getenv("CAPSTONE_BCP_SEED_FILE");
    if (!seedPath || !*seedPath) return;
    if (!capstone::runtime_loaded()) throw std::runtime_error("SEED_RUNTIME_NOT_LOADED");
    const auto &rt = capstone::rt();
    if (!rt.e1_decimal_grid_verified || rt.e1_decimal_grid_scale <= 0)
        throw std::runtime_error("SEED_GRID_NOT_VERIFIED");
    ptree root;
    boost::property_tree::read_json(seedPath, root);
    if (root.get<std::string>("status", "") != "CONSTRUCTIVE_PRIMAL_AUDITED" ||
        !root.get<bool>("audit.valid", false))
        throw std::runtime_error("SEED_INDEPENDENT_AUDIT_REQUIRED");
    if (root.get<std::string>("source_sha256", "") != rt.source_sha256 ||
        root.get<std::string>("policy_sha256", "") != rt.policy_sha256 ||
        root.get<std::string>("scenario", "") != rt.scenario ||
        root.get<int>("period", -999) != rt.period)
        throw std::runtime_error("SEED_WRONG_INSTANCE_IDENTITY");
    auto &holder = keepAlive();
    if (!holder.empty()) throw std::runtime_error("SEED_ALREADY_INITIALIZED");
    holder.emplace_back(new BcSolution(master));
    BcSolution &aggregate = *holder.front();
    const long long scale = rt.e1_decimal_grid_scale;
    BcVarArray farc(master, "FARC");
    int nE1 = 0, nE2 = 0;
    double auditedNativeObjective = 0.0;
    std::vector<int> custVisits(N_CUST, 0);
    std::vector<double> dpIn(N_DP, 0.0), dpOut(N_DP, 0.0), wpOut(N_WP, 0.0);
    for (const auto &item : root.get_child("E1")) {
        const ptree &leg = item.second;
        const std::string wpId = leg.get<std::string>("wp");
        const int w = indexOf(rt.wp_ids, wpId);
        auto fIt = e1Forms().find(w);
        if (fIt == e1Forms().end()) throw std::runtime_error("SEED_E1_WP_FORM_MISSING");
        std::vector<std::string> path = pathStrings(leg.get_child("path"));
        if (path.size() < 3 || path.front() != wpId || path.back() != wpId)
            throw std::runtime_error("SEED_E1_BAD_PATH");
        BcFormulation sp = fIt->second;
        holder.emplace_back(new BcSolution(sp));
        BcSolution &col = *holder.back();
        BcVarArray x(sp,"E1X"), y(sp,"E1YARC"), q(sp,"E1Q"), f(sp,"E1FARC");
        std::map<int, long long> delivered;
        for (const auto &kv : leg.get_child("deliveries"))
            delivered[indexOf(rt.dp_ids, kv.first)] = ticks(kv.second.get_value<double>(), scale);
        long long remaining = 0;
        for (const auto &kv : delivered) remaining += kv.second;
        if (!rt.wp_open[w] || remaining <= 0 || remaining > rt.e1_decimal_capacity_ticks)
            throw std::runtime_error("SEED_E1_CAPACITY_OR_OPEN_WP_INVALID");
        const long long original = remaining;
        int from = 0;
        std::vector<bool> visited(N_DP, false);
        for (std::size_t k = 1; k + 1 < path.size(); ++k) {
            const int d = indexOf(rt.dp_ids, path[k]);
            if (visited[d] || !rt.dp_open[d]) throw std::runtime_error("SEED_E1_REPEAT_OR_CLOSED_DP");
            visited[d] = true;
            const double edgeDistance = rt.e1_dynamic_dist(w, from, d + 1);
            auditedNativeObjective += rt.w_c * rt.e1_money_rate * edgeDistance +
                rt.w_e * edgeDistance * (rt.a1 + rt.b1 * (static_cast<double>(remaining) / scale));
            col.updateVarVal((BcVar)x[d], 1.0);
            col.updateVarVal((BcVar)y[from][d + 1], 1.0);
            if (remaining > 0) col.updateVarVal((BcVar)f[from][d + 1], static_cast<double>(remaining));
            const long long amount = delivered.count(d) ? delivered.at(d) : 0;
            if (amount > 0) col.updateVarVal((BcVar)q[d], static_cast<double>(amount));
            dpIn[d] += static_cast<double>(amount) / scale;
            remaining -= amount;
            from = d + 1;
        }
        if (remaining != 0) throw std::runtime_error("SEED_E1_MISSING_DELIVERY");
        for (const auto &kv : delivered)
            if (!visited[kv.first]) throw std::runtime_error("SEED_E1_DELIVERY_OUTSIDE_PATH");
        const double returnDistance = rt.e1_dynamic_dist(w, from, 0);
        auditedNativeObjective += rt.w_c * rt.e1_money_rate * returnDistance +
            rt.w_e * rt.a1 * returnDistance;
        col.updateVarVal((BcVar)y[from][0], 1.0);
        wpOut[w] += static_cast<double>(original) / scale;
        aggregate.appendSol(col);
        ++nE1;
    }
    for (const auto &item : root.get_child("E2")) {
        const ptree &leg = item.second;
        const std::string dpId = leg.get<std::string>("dp");
        const int d = indexOf(rt.dp_ids, dpId);
        const auto path = pathStrings(leg.get_child("path"));
        if (path.size() != 3 || path.front() != dpId || path.back() != dpId)
            throw std::runtime_error("SEED_E2_EXPECTS_SINGLETON_PATH");
        const int j = indexOf(rt.cust_ids, path[1]);
        if (++custVisits[j] != 1) throw std::runtime_error("SEED_E2_DUPLICATE_CUSTOMER");
        if (!rt.dp_open[d] || rt.demand[j] > rt.q2 + 1e-7)
            throw std::runtime_error("SEED_E2_CAPACITY_OR_OPEN_DP");
        BcFormulation sp = e2Sp[d];
        holder.emplace_back(new BcSolution(sp));
        BcSolution &col = *holder.back();
#ifdef BCP_RCSP_IS_FOUND
        int outgoingArc = -1;
        int returnArc = -1;
        if (!capstone_e2_seed_rcsp::singletonArcIds(
                d, j, outgoingArc, returnArc))
            throw std::runtime_error(
                "SEED_E2_RCSP_ARC_MAPPING_MISSING");

        bcp_rcsp::Solution *rcspSol =
            new bcp_rcsp::Solution(sp.id().first());

        rcspSol->arcIds.push_back(outgoingArc);
        rcspSol->arcIds.push_back(returnArc);
        rcspSol->pureArcCost = 0.0;
        rcspSol->resCosts.push_back(rt.demand[j]);

        rcspSol->resConsumption.push_back(
            std::vector<double>(1, 0.0));
        rcspSol->resConsumption.push_back(
            std::vector<double>(1, rt.demand[j]));
        rcspSol->resConsumption.push_back(
            std::vector<double>(1, rt.demand[j]));

        col.setRCSPsolution(rcspSol);

        if (col.getRCSPsolution() != rcspSol)
            throw std::runtime_error(
                "SEED_E2_RCSP_ATTACH_FAILED");

        BcVarArray x(sp, "X"), y(sp, "YARC");

        if (std::fabs(
                col.getVarVal((BcVar)x[j]) - 1.0) > 1e-8 ||
            std::fabs(
                col.getVarVal((BcVar)y[0][j+1]) - 1.0) > 1e-8 ||
            std::fabs(
                col.getVarVal((BcVar)y[j+1][0]) - 1.0) > 1e-8)
            throw std::runtime_error(
                "SEED_E2_RCSP_VARIABLE_MAPPING_MISMATCH");
#else
        throw std::runtime_error(
            "SEED_E2_RCSP_SUPPORT_REQUIRED");
#endif
        const int customerNode = N_DP + j;
        const double outwardDistance = rt.e2_dist(d, customerNode);
        const double backwardDistance = rt.e2_dist(customerNode, d);
        auditedNativeObjective += rt.w_c * (
            rt.e2_money[d][customerNode] + rt.e2_money[customerNode][d]) +
            rt.w_e * (rt.a2 * (outwardDistance + backwardDistance) +
                       rt.b2 * outwardDistance * rt.demand[j]);
        aggregate.updateVarVal((BcVar)farc[d][0][j+1], rt.demand[j]);
        dpOut[d] += rt.demand[j];
        aggregate.appendSol(col);
        ++nE2;
    }
    if (nE1 == 0 || nE2 != N_CUST) throw std::runtime_error("SEED_INCOMPLETE_TRIPS");
    for (int j = 0; j < N_CUST; ++j)
        if (custVisits[j] != 1) throw std::runtime_error("SEED_E2_MISSING_CUSTOMER");
    for (int d = 0; d < N_DP; ++d)
        if (std::fabs(dpIn[d] - dpOut[d]) > 1e-6)
            throw std::runtime_error("SEED_C1_IMBALANCE");
    for (int w = 0; w < N_WP; ++w)
        if (wpOut[w] > rt.wp_cap[w] + 1e-6)
            throw std::runtime_error("SEED_WP_CAP");
    for (int d = 0; d < N_DP; ++d)
        if (dpOut[d] > rt.dp_cap[d] + 1e-6)
            throw std::runtime_error("SEED_DP_CAP");
    const double expectedObjective = root.get<double>("audit.objective");
    if (!std::isfinite(expectedObjective) || !std::isfinite(auditedNativeObjective) ||
        std::fabs(expectedObjective - auditedNativeObjective) >
            (1e-5 + 1e-8 * (std::max)(1.0, std::fabs(expectedObjective))))
        throw std::runtime_error("SEED_NATIVE_OBJECTIVE_MISMATCH");
    std::cout << "[BAPCOD_SEED] OBJECTIVE_RECONCILED native=" <<
        auditedNativeObjective << " independent=" << expectedObjective << std::endl;
    const char *modePtr = std::getenv("CAPSTONE_BCP_SEED_INIT_MODE");
    const std::string mode = modePtr ? modePtr : "solution";
    if (mode != "columns" && mode != "solution")
        throw std::runtime_error("SEED_INVALID_INIT_MODE");
    std::cout << "[BAPCOD_SEED] AUDITED_INPUT_ACCEPTED E1=" << nE1
              << " E2=" << nE2 << " mode=" << mode << std::endl;

    dumpSolutionChain(aggregate, "pre_initialize");

    std::cout << "[BAPCOD_SEED_ADMISSION] FRAMEWORK_NOTE "
              << "initializeWithSolution_PB_UPDATE=ProbConfig::updatePrimalIncSolution(Solution*)_EMPTY "
              << "file=bcProbConfigC.hpp:246 call_site=bcModelFormulationC.cpp:487 "
              << "active_columns_path=initializeWithColumns->recordInitialActiveSetOfColumns "
              << "file=bcModelFormulationC.cpp:461;bcMasterAlgorithms.cpp:75-82"
              << std::endl;

    BcSolution spChainHead = aggregate.next();
    if (!spChainHead.defined()) throw std::runtime_error("SEED_EMPTY_SP_CHAIN");
    int spNodes = 0;
    for (BcSolution c = spChainHead; c.defined(); c = c.next()) ++spNodes;
    std::cout << "[BAPCOD_SEED_ADMISSION] SP_CHAIN_HEAD form="
              << spChainHead.formulation().name() << " spNodes=" << spNodes << std::endl;

    master.initializeWithColumns(spChainHead, true);
    std::cout << "[BAPCOD_SEED] INITIALIZE_WITH_COLUMNS_RETURNED activeColumns=true" << std::endl;
    std::cout << "[BAPCOD_SEED_ADMISSION] COLUMNS_ACTIVE_VIA_AGGREGATE_NEXT spNodes="
              << spNodes << std::endl;

    const char *alsoSol = std::getenv("CAPSTONE_BCP_SEED_ALSO_SOLUTION_API");
    if (alsoSol && std::string(alsoSol) != "0" && std::string(alsoSol) != "false") {
        master.initializeWithSolution(aggregate);
        std::cout << "[BAPCOD_SEED] INITIALIZE_WITH_SOLUTION_RETURNED" << std::endl;
        std::cout << "[BAPCOD_SEED_ADMISSION] SOLUTION_API_RETURNED_BUT_PB_UPDATE_IS_NOOP=1"
                  << std::endl;
    } else {
        std::cout << "[BAPCOD_SEED_ADMISSION] SKIP_INITIALIZE_WITH_SOLUTION=1 "
                  << "reason=PB_noop_use_columns_API_instead" << std::endl;
    }
}
} // namespace capstone_seed
