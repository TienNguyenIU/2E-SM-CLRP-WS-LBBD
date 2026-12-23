#include "../include/E2PricingOracle.h"
#include "bcModelBranchingConstrC.hpp"
#include "bcModelParameterC.hpp"
#include <algorithm>
#include <iomanip>
#include <iostream>
#include <list>
#include <string>
#include <vector>

using namespace capstone;

E2PricingOracle::E2PricingOracle(int dpIndex) : _dp(dpIndex), _nCalls(0), _nColsReturned(0) {}

static double routeCosts(int dp, const std::vector<int> & custOrder, double & econ, double & co2,
                         double & load)
{
    load = 0.0;
    for (int j : custOrder)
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
    for (int j : custOrder)
    {
        int cur = nid(-1, j);
        econ += E2_MONEY[prev][cur];
        double dist = e2_dist(prev, cur);
        co2 += dist * (ALPHA2 + BETA2 * rem);
        rem -= DEMAND[j];
        if (rem < 0)
            rem = 0;
        prev = cur;
    }
    int back = nid(dp, -1);
    econ += E2_MONEY[prev][back];
    double dist = e2_dist(prev, back);
    co2 += dist * (ALPHA2 + BETA2 * rem);
    return W_C * econ + W_E * co2;
}

static bool contains(const std::vector<int> & v, int j)
{
    return std::find(v.begin(), v.end(), j) != v.end();
}

static bool respectsRyanFoster(const std::vector<int> & order,
                               const std::vector<std::pair<int, int>> & together,
                               const std::vector<std::pair<int, int>> & separate)
{
    for (const auto & p : together)
    {
        bool a = contains(order, p.first);
        bool b = contains(order, p.second);
        if (a != b)
            return false;
    }
    for (const auto & p : separate)
    {
        if (contains(order, p.first) && contains(order, p.second))
            return false;
    }
    return true;
}

static bool mandatoryRfHardInfeasible(const std::vector<int> & mandatory,
                                      const std::vector<int> & forbidden,
                                      const std::vector<std::pair<int, int>> & together,
                                      const std::vector<std::pair<int, int>> & separate)
{
    for (const auto & p : separate)
    {
        if (contains(mandatory, p.first) && contains(mandatory, p.second))
            return true;
    }
    for (const auto & p : together)
    {
        const bool aMand = contains(mandatory, p.first);
        const bool bMand = contains(mandatory, p.second);
        const bool aForb = contains(forbidden, p.first);
        const bool bForb = contains(forbidden, p.second);
        if ((aMand && bForb) || (bMand && aForb))
            return true;
    }
    return false;
}

static void emitAudit(int dp, int call, const std::string & status, double bestRcOrNan,
                      bool bestRcNa, double zThresh, double fixedDual, BcVarArray & X,
                      BcVarArray & COST, const std::vector<int> * path, double ck)
{
    std::cout << std::setprecision(17) << "[E2OracleAudit] dp=" << dp << " call=" << call
              << " status=" << status << " bestRc=";
    if (bestRcNa)
        std::cout << "na";
    else
        std::cout << bestRcOrNan;
    std::cout << " zThresh=" << zThresh << " fixedDual=" << fixedDual
              << " COST_cur=" << COST[0].curCost();
    if (path != nullptr)
    {
        std::cout << " path=";
        for (size_t t = 0; t < path->size(); ++t)
            std::cout << (t ? "-" : "") << (*path)[t];
        std::cout << " ck=" << ck;
    }
    for (int j = 0; j < N_CUST; ++j)
        std::cout << " X" << j << "_cur=" << X[j].curCost() << "_lb=" << X[j].curLb()
                  << "_ub=" << X[j].curUb();
    std::cout << std::endl;
}

bool E2PricingOracle::operator()(BcFormulation spPtr, int colGenPhase, double & objVal,
                                 double & dualBound, BcSolution & primalSol)
{
    ++_nCalls;
    std::cout << "[E2OracleCall] dp=" << _dp << " call=" << _nCalls << std::endl;
    BcVarArray X(spPtr, "X");
    BcVarArray COST(spPtr, "COST");
    const double zThresh = spPtr.zeroReducedCostThreshold();
    const double fixedDual = -zThresh;

    std::vector<int> mandatory;
    std::vector<int> optional;
    std::vector<int> forbidden;
    for (int j = 0; j < N_CUST; ++j)
    {
        const double lb = X[j].curLb();
        const double ub = X[j].curUb();
        if (ub < 0.5)
        {
            forbidden.push_back(j);
            continue;
        }
        if (DEMAND[j] > Q2 + 1e-12)
        {
            if (lb > 0.5)
            {
                objVal = dualBound = BapcodInfinity;
                std::cout << "[E2Oracle] dp=" << _dp << " call=" << _nCalls
                          << " INFEASIBLE mandatory cust " << j << " demand>Q2" << std::endl;
                emitAudit(_dp, _nCalls, "INFEASIBLE", 0.0, true, zThresh, fixedDual, X, COST,
                          nullptr, 0.0);
                return false;
            }
            forbidden.push_back(j);
            continue;
        }
        if (lb > 0.5)
            mandatory.push_back(j);
        else
            optional.push_back(j);
    }

    std::list<BcRyanAndFosterBranchConstr> rfList;
    spPtr.getRyanAndFosterBranchingConstrsList(rfList);
    std::vector<std::pair<int, int>> together;
    std::vector<std::pair<int, int>> separate;
    for (const auto & rf : rfList)
    {
        int i = rf.bcVarI().id().first();
        int j = rf.bcVarJ().id().first();
        if (rf.together())
            together.emplace_back(i, j);
        else
            separate.emplace_back(i, j);
    }

    double mandLoad = 0.0;
    for (int j : mandatory)
        mandLoad += DEMAND[j];
    if (mandLoad > Q2 + 1e-9)
    {
        objVal = dualBound = BapcodInfinity;
        std::cout << "[E2Oracle] dp=" << _dp << " call=" << _nCalls
                  << " INFEASIBLE mandatory load=" << mandLoad << " > Q2" << std::endl;
        emitAudit(_dp, _nCalls, "INFEASIBLE", 0.0, true, zThresh, fixedDual, X, COST, nullptr,
                  0.0);
        return false;
    }
    if (mandatoryRfHardInfeasible(mandatory, forbidden, together, separate))
    {
        objVal = dualBound = BapcodInfinity;
        std::cout << "[E2Oracle] dp=" << _dp << " call=" << _nCalls
                  << " INFEASIBLE hard Ryan-Foster conflict on mandatory/forbidden" << std::endl;
        emitAudit(_dp, _nCalls, "INFEASIBLE", 0.0, true, zThresh, fixedDual, X, COST, nullptr,
                  0.0);
        return false;
    }

    if (_nCalls <= 5 || (_nCalls % 25 == 0) || !mandatory.empty() || !rfList.empty() ||
        !forbidden.empty())
    {
        std::cout << "[E2Oracle] dp=" << _dp << " call=" << _nCalls << " phase=" << colGenPhase
                  << " mand=" << mandatory.size() << " opt=" << optional.size()
                  << " forb=" << forbidden.size() << " rf=" << rfList.size()
                  << " zThresh=" << zThresh << " fixedDual=" << fixedDual << std::endl;
    }

    std::vector<int> freeCusts = optional;
    const int nFree = (int)freeCusts.size();
    const int full = 1 << nFree;

    double bestRc = 0.0;
    bool found = false;
    std::vector<int> bestOrder;
    double bestCk = 0.0, bestEcon = 0.0, bestCo2 = 0.0, bestLoad = 0.0;

    for (int mask = 0; mask < full; ++mask)
    {
        std::vector<int> subset = mandatory;
        double load = mandLoad;
        for (int i = 0; i < nFree; ++i)
        {
            if (mask & (1 << i))
            {
                subset.push_back(freeCusts[i]);
                load += DEMAND[freeCusts[i]];
            }
        }
        if (subset.empty())
            continue;
        if (load > Q2 + 1e-9)
            continue;
        if (!respectsRyanFoster(subset, together, separate))
            continue;

        std::sort(subset.begin(), subset.end());
        do
        {
            double econ = 0, co2 = 0, L = 0;
            double ck = routeCosts(_dp, subset, econ, co2, L);
            double rc = COST[0].curCost() * ck;
            for (int j : subset)
                rc += X[j].curCost();
            if (!found || rc < bestRc - 1e-15)
            {
                found = true;
                bestRc = rc;
                bestOrder = subset;
                bestCk = ck;
                bestEcon = econ;
                bestCo2 = co2;
                bestLoad = L;
            }
        } while (std::next_permutation(subset.begin(), subset.end()));
    }

    const double eps = 1e-8;

    if (!found)
    {
        if (!mandatory.empty())
        {
            objVal = dualBound = BapcodInfinity;
            std::cout << "[E2Oracle] dp=" << _dp << " call=" << _nCalls
                      << " INFEASIBLE no feasible route covering mandatory" << std::endl;
            emitAudit(_dp, _nCalls, "INFEASIBLE", 0.0, true, zThresh, fixedDual, X, COST, nullptr,
                      0.0);
            return false;
        }
        objVal = dualBound = zThresh;
        emitAudit(_dp, _nCalls, "NO_FEASIBLE", 0.0, true, zThresh, fixedDual, X, COST, nullptr,
                  0.0);
        return false;
    }

    const bool improving = (bestRc < zThresh - eps);
    emitAudit(_dp, _nCalls, improving ? "IMPROVING" : "NO_NEG", bestRc, false, zThresh, fixedDual,
              X, COST, &bestOrder, bestCk);

    if (!improving)
    {
        objVal = dualBound = bestRc;
        return false;
    }

    COST[0] = bestCk;
    primalSol += COST[0];
    for (int j : bestOrder)
    {
        X[j] = 1.0;
        primalSol += X[j];
    }
    {
        std::vector<double> zeroRes(1, 0.0);
        primalSol.initializeOrderedSolution(zeroRes);
        for (int j : bestOrder)
            primalSol.addToOrderedSolution(j, zeroRes);
    }

    objVal = dualBound = bestRc;
    ++_nColsReturned;
    std::cout << "[E2Oracle] dp=" << _dp << " IMPROVING rc=" << bestRc << " ck=" << bestCk
              << " zThresh=" << zThresh << " fixedDual=" << fixedDual << " load=" << bestLoad
              << " nCust=" << bestOrder.size() << " econ=" << bestEcon << " co2=" << bestCo2
              << " path=";
    for (size_t t = 0; t < bestOrder.size(); ++t)
        std::cout << (t ? "-" : "") << bestOrder[t];
    std::cout << " colsReturned=" << _nColsReturned << std::endl;
    return true;
}
