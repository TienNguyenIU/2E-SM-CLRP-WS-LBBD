#include "../include/RuntimeUniverse.hpp"
#include "../include/E1LexicalGrid.hpp"
#include <boost/property_tree/json_parser.hpp>
#include <boost/property_tree/ptree.hpp>
#include <cmath>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>

namespace capstone {


namespace {
RuntimeInstance g_rt;
bool g_loaded = false;

std::string file_sha256_stub(const std::string & )
{
    return "";
}

int index_of(const std::vector<std::string> & ids, const std::string & id)
{
    for (int i = 0; i < (int)ids.size(); ++i)
        if (ids[i] == id)
            return i;
    return -1;
}
} // namespace

RuntimeInstance & rt()
{
    if (!g_loaded)
    {
        std::cerr << "[FATAL] RuntimeInstance not loaded" << std::endl;
        std::exit(3);
    }
    return g_rt;
}

bool runtime_loaded() { return g_loaded; }

void set_runtime_instance(const RuntimeInstance & inst)
{
    g_rt = inst;
    g_loaded = true;
}

void RuntimeInstance::clear()
{
    *this = RuntimeInstance();
}

double RuntimeInstance::e2_dist(int a, int b) const
{
    const double dx = coord_x[a] - coord_x[b];
    const double dy = coord_y[a] - coord_y[b];
    return std::sqrt(dx * dx + dy * dy);
}

double RuntimeInstance::e1_dynamic_dist(int wp, int u, int v) const
{
    if (u == 0 && v == 0)
        return 0.0;
    if (u == 0)
        return e1_wp_dp[wp][v - 1];
    if (v == 0)
        return e1_wp_dp[wp][u - 1];
    return e1_dp_dp[u - 1][v - 1];
}

void RuntimeInstance::validate() const
{
    if (n_wp < 1 || n_dp < 1 || n_cust < 1)
        throw std::runtime_error("INVALID_DIMENSIONS");
    if (!(std::isfinite(q1) && q1 > 0) || !(std::isfinite(q2) && q2 > 0)
        || !(std::isfinite(w_c) && w_c >= 0)
        || !(std::isfinite(w_e) && w_e >= 0)
        || !(std::isfinite(e1_money_rate) && e1_money_rate >= 0)
        || !(std::isfinite(a1) && a1 >= 0) || !(std::isfinite(b1) && b1 >= 0)
        || !(std::isfinite(a2) && a2 >= 0) || !(std::isfinite(b2) && b2 >= 0))
        throw std::runtime_error("INVALID_CAPS_WEIGHTS_EMISSIONS_RATE");
    if (!(std::isfinite(e1_dispatch) && e1_dispatch >= 0)
        || !(std::isfinite(e2_dispatch) && e2_dispatch >= 0))
        throw std::runtime_error("INVALID_FIXED_DISPATCH");
    if (has_cutoff && !std::isfinite(cutoff_ub))
        throw std::runtime_error("INVALID_CUTOFF");
    auto badCount = [](double g) {
        return !std::isfinite(g) || g < 0 || std::fabs(g - std::round(g)) > 1e-9 || g > 9.0e15;
    };
    if (badCount(e1_trip_lb) || badCount(e2_route_lb))
        throw std::runtime_error("INVALID_TRIP_LOWER_BOUND");
    if ((int)demand.size() != n_cust)
        throw std::runtime_error("DEMAND_SIZE");
    for (double d : demand)
        if (!std::isfinite(d) || d < 0)
            throw std::runtime_error("NEGATIVE_OR_NONFINITE_DEMAND");
    for (double d : demand)
        if (d > q2 + 1e-9)
            throw std::runtime_error("SINGLE_CUSTOMER_OVER_Q2");
    if ((int)wp_cap.size() != n_wp || (int)dp_cap.size() != n_dp)
        throw std::runtime_error("CAP_SIZE");
    for (double c : wp_cap)
        if (!std::isfinite(c) || c < 0)
            throw std::runtime_error("INVALID_WP_CAPACITY");
    for (double c : dp_cap)
        if (!std::isfinite(c) || c < 0)
            throw std::runtime_error("INVALID_DP_CAPACITY");
    if ((int)coord_x.size() != money_nodes() || (int)coord_y.size() != money_nodes())
        throw std::runtime_error("COORD_SIZE");
    for (double c : coord_x)
        if (!std::isfinite(c)) throw std::runtime_error("INVALID_COORD_X");
    for (double c : coord_y)
        if (!std::isfinite(c)) throw std::runtime_error("INVALID_COORD_Y");
    if ((int)e2_money.size() != money_nodes())
        throw std::runtime_error("MONEY2_SIZE");
    int openW = 0, openD = 0;
    for (char c : wp_open)
        openW += (c ? 1 : 0);
    for (char c : dp_open)
        openD += (c ? 1 : 0);
    if (openW < 1 || openD < 1)
        throw std::runtime_error("EMPTY_OPEN_SET");
    if (cuts != "off" && cuts != "rcc" && cuts != "rank1" && cuts != "both")
        throw std::runtime_error("INVALID_CUTS");
}

void RuntimeInstance::load_from_request_json(const std::string & path)
{
    clear();
    using boost::property_tree::ptree;
    ptree root;
    boost::property_tree::read_json(path, root);

    const std::string schema = root.get<std::string>("schema", "");
    if (schema == "A_JOINT_IP_SP_REQUEST_V1")
        schema_version = 1;
    else if (schema == "A_JOINT_IP_SP_REQUEST_V2")
        schema_version = 2;
    else
        throw std::runtime_error("UNSUPPORTED_SCHEMA");
    if (schema_version >= 2)
    {
        e1_dispatch = root.get<double>("e1_fixed_dispatch_per_trip");
        e2_dispatch = root.get<double>("e2_fixed_dispatch_per_trip");
        if (auto c = root.get_optional<double>("cutoff_ub"))
        {
            has_cutoff = true;
            cutoff_ub = *c;
        }
        if (auto g = root.get_optional<double>("e1_trip_lower_bound"))
            e1_trip_lb = *g;
        if (auto g = root.get_optional<double>("e2_route_lower_bound"))
            e2_route_lb = *g;
    }

    source_sha256 = root.get<std::string>("source_sha256");
    policy_sha256 = root.get<std::string>("policy_sha256");
    period = root.get<int>("period");
    scenario = root.get<std::string>("scenario");
    cuts = root.get<std::string>("cuts", "both");
    for (char & c : cuts)
        c = (char)std::tolower((unsigned char)c);

    w_c = root.get<double>("weights.w_C");
    w_e = root.get<double>("weights.w_E");
    q1 = root.get<double>("q1");
    q2 = root.get<double>("q2");
    e1_money_rate = root.get<double>("e1_money_rate_km");
    if (root.get_optional<int>("e1_slots_per_wp") ||
        root.get_optional<int>("e2_slots_global"))
        throw std::runtime_error("LEGACY_SLOT_REQUEST_NOT_SUPPORTED");

    a1 = root.get<double>("co2.a1");
    b1 = root.get<double>("co2.b1");
    a2 = root.get<double>("co2.a2");
    b2 = root.get<double>("co2.b2");

    std::map<std::string, ptree> facMap;
    for (const auto & kv : root.get_child("facilities"))
    {
        const ptree & f = kv.second;
        std::string id = kv.first;
        if (id.empty() || id == "")
        {
            if (f.get_optional<std::string>("facility_id"))
                id = f.get<std::string>("facility_id");
            else if (f.get_optional<std::string>("id"))
                id = f.get<std::string>("id");
        }
        if (f.get_optional<std::string>("facility_id"))
            id = f.get<std::string>("facility_id");
        facMap[id] = f;
    }

    auto read_xy = [](const ptree & c) -> std::pair<double, double> {
        if (c.get_optional<double>("x"))
            return {c.get<double>("x"), c.get<double>("y")};
        auto it = c.begin();
        if (it == c.end())
            throw std::runtime_error("EMPTY_COORD");
        const double x = it->second.get_value<double>();
        ++it;
        if (it == c.end())
            throw std::runtime_error("COORD_NEED_XY");
        const double y = it->second.get_value<double>();
        return {x, y};
    };

    std::map<std::string, std::pair<double, double>> coords;
    if (root.get_child_optional("coordinates"))
    {
        for (const auto & kv : root.get_child("coordinates"))
            coords[kv.first] = read_xy(kv.second);
    }
    // Prefer explicit facility x/y when present.
    for (const auto & kv : facMap)
    {
        if (kv.second.get_optional<double>("x"))
            coords[kv.first] = {kv.second.get<double>("x"), kv.second.get<double>("y")};
    }

    auto isWp = [&](const std::string & id, const ptree & f) {
        const std::string t = f.get<std::string>("facility_type", f.get<std::string>("type", ""));
        if (t == "WP" || t == "wp")
            return true;
        if (t == "DP" || t == "dp")
            return false;
        return id.rfind("WP", 0) == 0;
    };

    for (const auto & kv : facMap)
    {
        if (isWp(kv.first, kv.second))
        {
            wp_ids.push_back(kv.first);
            wp_cap.push_back(kv.second.get<double>("capacity", kv.second.get<double>("cap", 0)));
        }
    }
    for (const auto & kv : facMap)
    {
        if (!isWp(kv.first, kv.second))
        {
            dp_ids.push_back(kv.first);
            dp_cap.push_back(kv.second.get<double>("capacity", kv.second.get<double>("cap", 0)));
        }
    }
    n_wp = (int)wp_ids.size();
    n_dp = (int)dp_ids.size();

    // Customers from demands keys
    for (const auto & kv : root.get_child("demands"))
        cust_ids.push_back(kv.first);
    n_cust = (int)cust_ids.size();
    demand.assign(n_cust, 0.0);
    for (int j = 0; j < n_cust; ++j)
        demand[j] = root.get_child("demands").get<double>(cust_ids[j]);

    std::vector<std::string> demandLex, wpLex, dpLex;
    for (const auto &id : cust_ids)
        demandLex.push_back(root.get_child("demands").get<std::string>(id));
    auto capacityLex = [&facMap](const std::string &id) -> std::string {
        const auto &f = facMap.at(id);
        if (f.get_optional<std::string>("capacity"))
            return f.get<std::string>("capacity");
        return f.get<std::string>("cap", "0");
    };
    for (const auto &id : wp_ids) wpLex.push_back(capacityLex(id));
    for (const auto &id : dp_ids) dpLex.push_back(capacityLex(id));
    const auto exactGrid = capstone_e1_exact::exact_grid_from_json_lexemes(
        root.get<std::string>("q1"), demandLex, wpLex, dpLex);
    e1_decimal_grid_verified = exactGrid.valid;
    e1_decimal_grid_scale = exactGrid.scale;
    e1_decimal_capacity_ticks = exactGrid.capacity_ticks;
    e1_decimal_total_ticks = exactGrid.total_demand_ticks;

    // Money-node coordinates: DPs then customers
    coord_x.assign(n_dp + n_cust, 0.0);
    coord_y.assign(n_dp + n_cust, 0.0);
    auto putCoord = [&](const std::string & id, int idx) {
        auto it = coords.find(id);
        if (it == coords.end())
            throw std::runtime_error("MISSING_COORD:" + id);
        coord_x[idx] = it->second.first;
        coord_y[idx] = it->second.second;
    };
    for (int d = 0; d < n_dp; ++d)
        putCoord(dp_ids[d], d);
    for (int j = 0; j < n_cust; ++j)
        putCoord(cust_ids[j], n_dp + j);

    // Also need WP coords for E1 distances
    std::vector<double> wp_x(n_wp, 0), wp_y(n_wp, 0);
    for (int w = 0; w < n_wp; ++w)
    {
        auto it = coords.find(wp_ids[w]);
        if (it == coords.end())
            throw std::runtime_error("MISSING_WP_COORD:" + wp_ids[w]);
        wp_x[w] = it->second.first;
        wp_y[w] = it->second.second;
    }

    for (double c : wp_x)
        if (!std::isfinite(c)) throw std::runtime_error("INVALID_WP_COORD_X");
    for (double c : wp_y)
        if (!std::isfinite(c)) throw std::runtime_error("INVALID_WP_COORD_Y");

    e1_wp_dp.assign(n_wp, std::vector<double>(n_dp, 0));
    e1_dp_dp.assign(n_dp, std::vector<double>(n_dp, 0));
    for (int w = 0; w < n_wp; ++w)
        for (int d = 0; d < n_dp; ++d)
        {
            const double dx = wp_x[w] - coord_x[d];
            const double dy = wp_y[w] - coord_y[d];
            e1_wp_dp[w][d] = std::sqrt(dx * dx + dy * dy);
        }
    for (int i = 0; i < n_dp; ++i)
        for (int j = 0; j < n_dp; ++j)
        {
            const double dx = coord_x[i] - coord_x[j];
            const double dy = coord_y[i] - coord_y[j];
            e1_dp_dp[i][j] = std::sqrt(dx * dx + dy * dy);
        }

    const int M = n_dp + n_cust;
    e2_money.assign(M, std::vector<double>(M, 0.0));
    std::vector<std::vector<char>> money_seen(M, std::vector<char>(M, 0));
    for (const auto & kv : root.get_child("money2"))
    {
        const std::string key = kv.first;
        const auto bar = key.find('|');
        if (bar == std::string::npos)
            throw std::runtime_error("BAD_MONEY2_KEY:" + key);
        const std::string u = key.substr(0, bar);
        const std::string v = key.substr(bar + 1);
        int iu = index_of(dp_ids, u);
        int iv = index_of(dp_ids, v);
        if (iu < 0)
        {
            iu = index_of(cust_ids, u);
            if (iu >= 0)
                iu += n_dp;
        }
        if (iv < 0)
        {
            iv = index_of(cust_ids, v);
            if (iv >= 0)
                iv += n_dp;
        }
        if (iu < 0 || iv < 0)
            throw std::runtime_error("UNKNOWN_MONEY2_NODE:" + key);
        const double cost = kv.second.get_value<double>();
        if (!std::isfinite(cost) || cost < 0)
            throw std::runtime_error("INVALID_E2_MONEY_COST:" + key);
        if (money_seen[iu][iv])
            throw std::runtime_error("DUPLICATE_E2_MONEY_ARC:" + key);
        money_seen[iu][iv] = 1;
        e2_money[iu][iv] = cost;
    }
    for (int u = 0; u < M; ++u)
        for (int v = 0; v < M; ++v)
            if (u != v && !money_seen[u][v])
                throw std::runtime_error("MISSING_E2_MONEY_ARC");

    wp_open.assign(n_wp, 0);
    dp_open.assign(n_dp, 0);
    for (const auto & kv : root.get_child("open_wps"))
    {
        const std::string id = kv.second.get_value<std::string>();
        const int i = index_of(wp_ids, id);
        if (i < 0)
            throw std::runtime_error("UNKNOWN_OPEN_WP:" + id);
        wp_open[i] = 1;
    }
    for (const auto & kv : root.get_child("open_dps"))
    {
        const std::string id = kv.second.get_value<std::string>();
        const int i = index_of(dp_ids, id);
        if (i < 0)
            throw std::runtime_error("UNKNOWN_OPEN_DP:" + id);
        dp_open[i] = 1;
    }

    // request hash (stable-ish)
    std::ostringstream oss;
    oss << source_sha256 << '|' << policy_sha256 << '|' << period << '|' << scenario;
    request_hash = oss.str();

    validate();
}

} // namespace capstone
