#pragma once
#include <algorithm>
#include <array>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

namespace capstone_e1_route {
struct Pattern {
    int wp = -1;
    std::vector<int> dps;       // 0-based ordered DP indices
    std::vector<double> prefix; // distance traveled before delivery to dps[i]
    double distance = 0.0;     // includes return to WP
};

struct EnumerationReport {
    bool dominance_pruning = false;
    double dominance_ratio = -1.0;  // M (or -1 without pruning)
    std::size_t patterns = 0;       // patterns in the master
    double all_orders = 0.0;        // size of the complete universe (exact below 2^53)
    std::size_t peak_labels = 0;    // largest number of partial labels alive
};

inline EnumerationReport & last_report() {
    static EnumerationReport report;
    return report;
}

inline double all_orders_count(std::size_t nWps, int nDps) {
    double total = 0.0, term = 1.0;
    for (int k = 1; k <= nDps; ++k) {
        term *= static_cast<double>(nDps - k + 1);
        total += term;
    }
    return static_cast<double>(nWps) * total;
}

inline void validate_inputs(const std::vector<int>& openWps, const std::vector<int>& openDps,
                            const int nDp, const std::vector<std::vector<double>>& wpDp,
                            const std::vector<std::vector<double>>& dpDp,
                            std::size_t maxPatterns)
{
    if (nDp <= 0 || nDp > 20)
        throw std::runtime_error("E1_ENUM_INVALID_DIMENSIONS");
    if (maxPatterns == 0)
        throw std::runtime_error("E1_ENUM_INVALID_RESOURCE_BUDGET");
    for (int wp : openWps)
        if (wp < 0 || static_cast<std::size_t>(wp) >= wpDp.size() ||
            static_cast<int>(wpDp[wp].size()) != nDp)
            throw std::runtime_error("E1_ENUM_INVALID_WP_MATRIX");
    if (static_cast<int>(dpDp.size()) != nDp)
        throw std::runtime_error("E1_ENUM_INVALID_DP_MATRIX");
    for (const auto& row : dpDp)
        if (static_cast<int>(row.size()) != nDp)
            throw std::runtime_error("E1_ENUM_INVALID_DP_MATRIX");
    for (std::size_t i = 0; i < openDps.size(); ++i) {
        const int d = openDps[i];
        if (d < 0 || d >= nDp)
            throw std::runtime_error("E1_ENUM_INVALID_DP_INDEX");
        for (std::size_t j = 0; j < i; ++j)
            if (openDps[j] == d)
                throw std::runtime_error("E1_ENUM_DUPLICATE_DP_INDEX");
    }
    for (int i : openDps)
        for (int j : openDps)
            if (!std::isfinite(dpDp[i][j]) || dpDp[i][j] < 0)
                throw std::runtime_error("E1_ENUM_BAD_DISTANCE");
    for (int wp : openWps)
        for (int d : openDps)
            if (!std::isfinite(wpDp[wp][d]) || wpDp[wp][d] < 0)
                throw std::runtime_error("E1_ENUM_BAD_DISTANCE");
}

inline std::vector<Pattern> enumerate(
    const std::vector<int>& openWps, const std::vector<int>& openDps,
    const int nDp, const std::vector<std::vector<double>>& wpDp,
    const std::vector<std::vector<double>>& dpDp,
    std::size_t maxPatterns = 2000000)
{
    validate_inputs(openWps, openDps, nDp, wpDp, dpDp, maxPatterns);

    std::vector<Pattern> out;
    std::vector<char> used(nDp, 0);
    Pattern current;
    const auto dfs = [&](auto&& self, int previous, double traveled) -> void {
        if (!current.dps.empty()) {
            const double back = wpDp[current.wp][previous];
            if (!std::isfinite(back) || back < 0 ||
                !std::isfinite(traveled + back))
                throw std::runtime_error("E1_ENUM_BAD_DISTANCE");
            if (out.size() >= maxPatterns)
                throw std::runtime_error("E1_EXACT_ENUM_RESOURCE_LIMIT_NO_TRUNCATION");
            current.distance = traveled + back;
            out.push_back(current);
        }
        for (int d : openDps) {
            if (used[d]) continue;
            double edge = previous < 0 ? wpDp[current.wp][d] : dpDp[previous][d];
            if (!std::isfinite(edge) || edge < 0 ||
                !std::isfinite(traveled + edge))
                throw std::runtime_error("E1_ENUM_BAD_DISTANCE");
            used[d] = 1;
            current.dps.push_back(d);
            current.prefix.push_back(traveled + edge);
            self(self, d, traveled + edge);
            current.prefix.pop_back();
            current.dps.pop_back();
            used[d] = 0;
        }
    };
    for (int wp : openWps) {
        current = Pattern{};
        current.wp = wp;
        dfs(dfs, -1, 0.0);
    }
    auto & report = last_report();
    report = EnumerationReport{};
    report.patterns = out.size();
    report.all_orders = all_orders_count(openWps.size(), static_cast<int>(openDps.size()));
    return out;
}

constexpr double kDominanceMargin = 1e-9;

inline bool dominates(double La, const double * pa, double Lb, const double * pb,
                      int n, double M)
{
    const double diff = La - Lb;
    const double thr = -kDominanceMargin * (std::max)(1.0, Lb);
    if (diff > thr)
        return false;
    double gap = 0.0;
    for (int i = 0; i < n; ++i) {
        const double g = pa[i] - pb[i];
        if (g > gap) gap = g;
    }
    return diff + M * gap <= thr;
}

struct Label {
    double L = 0.0;                  // length so far (complete: with the return)
    std::array<double, 20> p{};      // prefix per open-DP position, 0 if not visited
    std::array<unsigned char, 20> seq{};
    unsigned char k = 0;
};

inline void insert_label(std::vector<Label>& front, const Label& lab, int n, double M)
{
    for (const auto& o : front)
        if (dominates(o.L, o.p.data(), lab.L, lab.p.data(), n, M))
            return;
    front.erase(std::remove_if(front.begin(), front.end(), [&](const Label& o) {
                    return dominates(lab.L, lab.p.data(), o.L, o.p.data(), n, M);
                }), front.end());
    front.push_back(lab);
}

inline std::vector<Pattern> enumerate_nondominated(
    const std::vector<int>& openWps, const std::vector<int>& openDps,
    const int nDp, const std::vector<std::vector<double>>& wpDp,
    const std::vector<std::vector<double>>& dpDp, const double M,
    std::size_t maxPatterns = 2000000, std::size_t maxLabels = 20000000)
{
    validate_inputs(openWps, openDps, nDp, wpDp, dpDp, maxPatterns);
    if (!std::isfinite(M) || M < 0)
        throw std::runtime_error("E1_ENUM_INVALID_DOMINANCE_RATIO");
    const int n = static_cast<int>(openDps.size());
    using Layer = std::unordered_map<std::uint32_t, std::vector<Label>>;
    std::vector<Pattern> out;
    std::size_t peakLabels = 0;
    for (int wp : openWps) {
        std::vector<Pattern> mine;
        Layer layer;
        for (int i = 0; i < n; ++i) {
            Label lab;
            lab.L = 0.0 + wpDp[wp][openDps[i]];
            lab.p[i] = lab.L;
            lab.seq[0] = static_cast<unsigned char>(i);
            lab.k = 1;
            layer[((1u << i) << 5) | static_cast<std::uint32_t>(i)].push_back(lab);
        }
        for (int k = 1; k <= n; ++k) {
            std::unordered_map<std::uint32_t, std::vector<Label>> complete; // by DP set
            Layer next;
            for (const auto& kv : layer) {
                const std::uint32_t mask = kv.first >> 5;
                const int last = static_cast<int>(kv.first & 31u);
                const double back = wpDp[wp][openDps[last]];
                auto& front = complete[mask];
                for (const auto& lab : kv.second) {
                    Label c = lab;
                    c.L = lab.L + back;
                    if (!std::isfinite(c.L))
                        throw std::runtime_error("E1_ENUM_BAD_DISTANCE");
                    insert_label(front, c, n, M);
                }
                if (k == n)
                    continue;
                const auto& row = dpDp[openDps[last]];
                for (int j = 0; j < n; ++j) {
                    if ((mask >> j) & 1u)
                        continue;
                    const double e = row[openDps[j]];
                    auto& f2 = next[((mask | (1u << j)) << 5) | static_cast<std::uint32_t>(j)];
                    for (const auto& lab : kv.second) {
                        Label x = lab;
                        x.L = lab.L + e;
                        x.p[j] = x.L;
                        x.seq[x.k++] = static_cast<unsigned char>(j);
                        insert_label(f2, x, n, M);
                    }
                }
            }
            std::size_t alive = 0;
            for (const auto& kv : next)
                alive += kv.second.size();
            peakLabels = (std::max)(peakLabels, alive);
            if (alive > maxLabels)
                throw std::runtime_error("E1_EXACT_ENUM_RESOURCE_LIMIT_NO_TRUNCATION");
            for (const auto& kv : complete)
                for (const auto& lab : kv.second) {
                    if (out.size() + mine.size() >= maxPatterns)
                        throw std::runtime_error("E1_EXACT_ENUM_RESOURCE_LIMIT_NO_TRUNCATION");
                    Pattern pat;
                    pat.wp = wp;
                    pat.distance = lab.L;
                    for (int s = 0; s < lab.k; ++s) {
                        pat.dps.push_back(openDps[lab.seq[s]]);
                        pat.prefix.push_back(lab.p[lab.seq[s]]);
                    }
                    mine.push_back(std::move(pat));
                }
            layer.swap(next);
        }
        std::sort(mine.begin(), mine.end(),
                  [](const Pattern& a, const Pattern& b) { return a.dps < b.dps; });
        for (auto& pat : mine)
            out.push_back(std::move(pat));
    }
    auto & report = last_report();
    report = EnumerationReport{};
    report.dominance_pruning = true;
    report.dominance_ratio = M;
    report.patterns = out.size();
    report.all_orders = all_orders_count(openWps.size(), n);
    report.peak_labels = peakLabels;
    return out;
}

inline std::vector<Pattern>& registry() {
    static std::vector<Pattern> patterns;
    return patterns;
}
}
