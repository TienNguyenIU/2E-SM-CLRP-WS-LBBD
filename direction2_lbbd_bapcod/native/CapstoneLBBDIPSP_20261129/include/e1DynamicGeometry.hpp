#pragma once
namespace capstone {
static const double E1_ALPHA = 0.72834;
static const double E1_BETA = 2.0679e-05;
static const double E1_MONEY_PER_KM_PROVISIONAL = 4.041233798206039;
static const double E1_WP_DP_DIST[2][1] = {
    {43.246387132337425},
    {36.56036104854546},
};
static const double E1_DP_DP_DIST[1][1] = {
    {0.0},
};
inline double e1_dynamic_dist(int wp,int u,int v) {
    // Local route nodes: 0 = WP, 1..N_DP = DPs
    if (u==0 && v==0) return 0.0;
    if (u==0) return E1_WP_DP_DIST[wp][v-1];
    if (v==0) return E1_WP_DP_DIST[wp][u-1];
    return E1_DP_DP_DIST[u-1][v-1];
}
} // namespace capstone
