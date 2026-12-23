#include "rcsp_custom_res_impl.hpp"

#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>

namespace capstone_e2_custom
{
long long g_extendCalls = 0;
long long g_dominanceCalls = 0;
long long g_concatenationCalls = 0;
long long g_paramArcs = 0;

static bool readLibraryDominance()
{
    const char * v = std::getenv("CAPSTONE_E2_CUSTOM_DOMINANCE");
    return v != nullptr && std::strcmp(v, "library") == 0;
}
const bool g_libraryDominance = readLibraryDominance();

[[noreturn]] static void badArc(int a, std::size_t m)
{
    std::fprintf(stderr, "[FATAL] E2 custom resource: arc id %d outside parameter table (%zu)\n",
                 a, m);
    std::fflush(stderr);
    std::abort();
}
} // namespace capstone_e2_custom

namespace rcsp_custom_res
{
using namespace capstone_e2_custom;

void CustomResParameters::setDimensions(int n, int m)
{
    (void)n;
    t.assign((std::size_t)(std::max)(m, 0), 0.0);
    w.assign((std::size_t)(std::max)(m, 0), 0.0);
}

void CustomResParameters::setArcParameter(int a, const CustomResArcParameters & value)
{
    if (a < 0)
        badArc(a, t.size());
    if ((std::size_t)a >= t.size())
    {
        t.resize((std::size_t)a + 1, 0.0);
        w.resize((std::size_t)a + 1, 0.0);
    }
    t[(std::size_t)a] = value.t;
    w[(std::size_t)a] = value.w;
    ++g_paramArcs;
}

void CustomResParameters::setVertexParameter(int v, const CustomResVertexParameters & value)
{
    (void)v;
    (void)value;
}

void CustomResParameters::setConstParameter(const CustomResConstParameters & value)
{
    Wmax = value.Wmax;
    Tmax = value.Tmax;
}

bool symmetric(const CustomResParameters & Rcc)
{
    (void)Rcc;
    return false;
}

void initState(const CustomResParameters & Rcc, ForwardState & state)
{
    (void)Rcc;
    state.S = 0.0;
    state.T = 0.0;
}

void initState(const CustomResParameters & Rcc, BackwardState & state)
{
    (void)Rcc;
    state.S = 0.0;
    state.W = 0.0;
}

double extendToVertex(const CustomResParameters & Rcc, ForwardState & state, int v)
{
    (void)Rcc;
    (void)state;
    (void)v;
    return 0.0;
}

double extendToVertex(const CustomResParameters & Rcc, BackwardState & state, int v)
{
    (void)Rcc;
    (void)state;
    (void)v;
    return 0.0;
}

double extendAlongArc(const CustomResParameters & Rcc, ForwardState & state, int a)
{
    if (a < 0 || (std::size_t)a >= Rcc.t.size())
        badArc(a, Rcc.t.size());
    ++g_extendCalls;
    state.T += Rcc.t[(std::size_t)a];
    const double increment = Rcc.w[(std::size_t)a] * state.T;
    state.S += increment;
    return increment;
}

double extendAlongArc(const CustomResParameters & Rcc, BackwardState & state, int a)
{
    if (a < 0 || (std::size_t)a >= Rcc.t.size())
        badArc(a, Rcc.t.size());
    ++g_extendCalls;
    state.W += Rcc.w[(std::size_t)a];
    const double increment = Rcc.t[(std::size_t)a] * state.W;
    state.S += increment;
    return increment;
}

double dominationCost(const CustomResParameters & Rcc, int v, const ForwardState & dominating,
                      const ForwardState & dominated)
{
    (void)v;
    ++g_dominanceCalls;
    const double diffS = dominating.S - dominated.S;
    const double future = (std::max)(0.0, dominating.T - dominated.T) * Rcc.Wmax;
    return (g_libraryDominance ? diffS : (std::max)(0.0, diffS)) + future;
}

double dominationCost(const CustomResParameters & Rcc, int v, const BackwardState & dominating,
                      const BackwardState & dominated)
{
    (void)v;
    ++g_dominanceCalls;
    const double diffS = dominating.S - dominated.S;
    const double prefix = (std::max)(0.0, dominating.W - dominated.W) * Rcc.Tmax;
    return (g_libraryDominance ? diffS : (std::max)(0.0, diffS)) + prefix;
}

double concatenationCost(const CustomResParameters & Rcc, int v, const ForwardState & fwd,
                         const BackwardState & bwd)
{
    (void)Rcc;
    (void)v;
    ++g_concatenationCalls;
    return fwd.T * bwd.W;
}

double concatenationCost(const CustomResParameters & Rcc, int v, const ForwardState & fwd,
                         const ForwardState & bwd)
{
    (void)Rcc;
    (void)v;
    (void)fwd;
    (void)bwd;
    std::fprintf(stderr, "[FATAL] E2 custom resource: symmetric concatenation requested\n");
    std::fflush(stderr);
    std::abort();
}

bool isCostResource()
{
    return true;
}
} // namespace rcsp_custom_res
