#include "../include/E2RcspSolver.h"
#include "../include/RuntimeUniverse.hpp"
#include "bcModelNetworkFlow.hpp"
#include <algorithm>
#include <cmath>
#include <iostream>
#include <vector>
#include <map>
#include <utility>


#ifdef BCP_RCSP_IS_FOUND
namespace {
std::map<
    std::pair<int,int>,
    std::pair<int,int>
> g_e2SingletonArcRefs;
}

namespace capstone_e2_seed_rcsp {
bool singletonArcIds(
    int dp, int customer,
    int &outgoingArc, int &returnArc
) {
    auto it = g_e2SingletonArcRefs.find(
        std::make_pair(dp, customer)
    );
    if (it == g_e2SingletonArcRefs.end())
        return false;

    outgoingArc = it->second.first;
    returnArc = it->second.second;

    return outgoingArc >= 0 && returnArc >= 0
        && outgoingArc != returnArc;
}
}
#endif

using namespace capstone;

E2RcspSolver::E2RcspSolver(BcFormulation spForm, int dpIndex)
    : _spForm(spForm), _dp(dpIndex)
#ifdef BCP_RCSP_IS_FOUND
      ,
      _oracle(nullptr)
#endif
{
#ifdef BCP_RCSP_IS_FOUND
    buildNetwork();
    _oracle = new BcRCSPFunctor(_spForm);
    std::cout << "[E2RcspSolver] dp=" << _dp
              << " FORWARD physical graph + YARC associations; beta CO2 model="
              << capstone::e2_cost_model_name() << std::endl;
#else
    std::cerr << "[E2RcspSolver] FATAL: BCP_RCSP_IS_FOUND not defined." << std::endl;
#endif
}

E2RcspSolver::~E2RcspSolver()
{
#ifdef BCP_RCSP_IS_FOUND
    _oracle = nullptr;
#endif
}

void E2RcspSolver::buildNetwork()
{
#ifdef BCP_RCSP_IS_FOUND
    const int srcId = 0;
    const int sinkId = N_CUST + 1;

    BcNetwork network(_spForm, N_CUST, N_CUST, N_CUST);

    BcNetworkResource loadRes(network, 0);
    loadRes.setAsMainResource();

    BcVarArray xVar(_spForm, "X");
    BcVarArray yArc(_spForm, "YARC");

    auto moneyNode = [&](int uDepot0Cust1) -> int {
        if (uDepot0Cust1 == 0)
            return _dp;
        return N_DP + (uDepot0Cust1 - 1);
    };

    const int loadScale = capstone::e2_exact_integer_scale();
    auto loadUnits = [&](double kg) -> double {
        return loadScale > 0 ? (double)std::llround(kg * (double)loadScale) : kg;
    };
    const double capacityUnits = loadUnits(Q2);
    std::cout << "[E2RcspSolver] dp=" << _dp << " load resource scale="
              << loadScale << " capacity_units=" << capacityUnits << std::endl;

    int nZero = 0;
    double qMinPos = Q2;
    for (int j = 0; j < N_CUST; ++j)
    {
        if (DEMAND[j] <= 1e-12 || loadUnits(DEMAND[j]) <= 0.0)
            ++nZero;
        else
            qMinPos = (std::min)(qMinPos, DEMAND[j]);
    }
    const double maxPositiveVisits = (nZero < N_CUST)
        ? std::floor(Q2 / (std::max)(qMinPos, 1e-9) + 1e-9) : 0.0;
    const bool visitResource = nZero > 0;
    const double maxVisits = visitResource
        ? (std::min)((double)N_CUST, maxPositiveVisits + (double)nZero)
        : maxPositiveVisits;

    const bool customCo2 = capstone::e2_cost_model_custom();
    BcNetworkResource co2Res;
    if (customCo2)
    {
        double dMax = 0.0;
        for (int u = 0; u <= N_CUST; ++u)
            for (int v = 0; v <= N_CUST; ++v)
                if (u != v)
                    dMax = (std::max)(dMax, e2_dist(moneyNode(u), moneyNode(v)));
        const double tMax = (std::max)(1.0, (maxVisits + 1.0) * dMax) * (1.0 + 1e-9);
        const double wMax = (std::max)(0.0, W_E * BETA2 * Q2) * (1.0 + 1e-9);
        co2Res = BcNetworkResource(network, 1);
        co2Res.setAsCustomResource();
        rcsp_custom_res::CustomResConstParameters constParams(wMax, tMax);
        co2Res.setCustomResourceConstParams(constParams);
        BcVarArray co2Var(_spForm, "CO2L");
        co2Res.setAssociatedVar((BcVar)co2Var[0]);
        std::cout << "[E2RcspSolver] dp=" << _dp
                  << " custom cumulative CO2 resource Wmax=" << wMax << " Tmax=" << tMax
                  << " max_visits=" << maxVisits << " zero_demand_customers=" << nZero
                  << " beta2=" << BETA2 << " w_E=" << W_E << std::endl;
    }

    BcNetworkResource visitRes;
    if (visitResource)
    {
        visitRes = BcNetworkResource(network, customCo2 ? 2 : 1);
        visitRes.setAsMainResource();
        std::cout << "[E2RcspSolver] dp=" << _dp << " visit-count main resource ON (zero-demand customers="
                  << nZero << ", max visits=" << maxVisits << ")" << std::endl;
    }

    for (int v = 0; v <= sinkId; ++v)
    {
        BcVertex vertex = network.createVertex();
        loadRes.setVertexConsumptionLB(vertex, 0);
        loadRes.setVertexConsumptionUB(vertex, capacityUnits);
        if (visitResource)
        {
            visitRes.setVertexConsumptionLB(vertex, 0);
            visitRes.setVertexConsumptionUB(vertex, maxVisits);
        }
        if (customCo2)
        {
            rcsp_custom_res::CustomResVertexParameters vertexParams;
            co2Res.setVertexCustomResourceParams(vertex, vertexParams);
        }
        if (v == srcId)
            network.setPathSource(vertex);
        else if (v == sinkId)
            network.setPathSink(vertex);
        else
        {
            const int cust = v - 1; // 0-based customer
            vertex.setElementaritySet(cust);
            vertex.setPackingSet(cust);
        }
    }

    auto addPhysicalArc = [&](int tailV, int headV, int yU, int yV, double demandIntoHead,
                              int assocCust) {
        BcArc arc = network.createArc(tailV, headV, 0.0);
        if (customCo2)
        {
            const double length = e2_dist(moneyNode(yU), moneyNode(yV));
            const double weight = W_E * BETA2 * demandIntoHead;
            rcsp_custom_res::CustomResArcParameters arcParams(weight, length);
            co2Res.setArcCustomResourceParams(arc, arcParams);
        }
        if (tailV == srcId &&
            headV > 0 && headV < sinkId) {
            auto it = g_e2SingletonArcRefs.emplace(
                std::make_pair(_dp, headV - 1),
                std::make_pair(-1, -1)
            ).first;
            it->second.first = arc.ref();
        }
        if (tailV > 0 && tailV < sinkId &&
            headV == sinkId) {
            auto it = g_e2SingletonArcRefs.emplace(
                std::make_pair(_dp, tailV - 1),
                std::make_pair(-1, -1)
            ).first;
            it->second.second = arc.ref();
        }

        loadRes.setArcConsumption(arc, loadUnits(demandIntoHead));
        if (visitResource)
            visitRes.setArcConsumption(arc, assocCust >= 0 ? 1.0 : 0.0);
        arc.addVarAssociation((BcVar)yArc[yU][yV], 1.0);
        if (assocCust >= 0)
            arc.addVarAssociation((BcVar)xVar[assocCust], 1.0);
        (void)moneyNode; // geometry used in Model objective coeffs
    };

    // DP -> customer j
    for (int j = 0; j < N_CUST; ++j)
        addPhysicalArc(srcId, j + 1,  0,  j + 1, DEMAND[j], j);

    // customer i -> customer j
    for (int i = 0; i < N_CUST; ++i)
        for (int j = 0; j < N_CUST; ++j)
        {
            if (i == j)
                continue;
            addPhysicalArc(i + 1, j + 1, i + 1, j + 1, DEMAND[j], j);
        }

    // customer i -> DP (return); load consumption 0
    for (int i = 0; i < N_CUST; ++i)
        addPhysicalArc(i + 1, sinkId, i + 1,  0, 0.0, -1);

    std::vector<std::vector<double>> distMat(N_CUST, std::vector<double>(N_CUST, 1e12));
    for (int i = 0; i < N_CUST; ++i)
        for (int j = 0; j < N_CUST; ++j)
            distMat[i][j] = e2_dist(moneyNode(i + 1), moneyNode(j + 1));
    network.setElemSetsDistanceMatrix(distMat);

    std::cout << "[E2RcspSolver] dp=" << _dp << " vertices=" << (sinkId + 1) << " Q2=" << Q2
              << " YARC indices depot=0,cust=1..N" << std::endl;
#endif
}
