#pragma once
#include <map>
#include <string>
#include <vector>

namespace capstone {

struct RuntimeInstance {
    int n_wp = 0;
    int n_dp = 0;
    int n_cust = 0;
    double w_c = 1.0;
    double w_e = 100.0;
    double q1 = 0.0;
    double q2 = 0.0;
    double a1 = 0.72834;
    double b1 = 2.0679e-05;
    double a2 = 0.45872;
    double b2 = 1.9276e-05;
    double e1_money_rate = 0.0;
    double e1_dispatch = 0.0;
    double e2_dispatch = 0.0;
    int schema_version = 1;
    bool has_cutoff = false;
    double cutoff_ub = 0.0;
    double e1_trip_lb = 0.0;
    double e2_route_lb = 0.0;
    bool e1_decimal_grid_verified = false;
    long long e1_decimal_grid_scale = 0;
    long long e1_decimal_capacity_ticks = 0;
    long long e1_decimal_total_ticks = 0;

    std::vector<double> demand;
    std::vector<double> wp_cap;
    std::vector<double> dp_cap;
    std::vector<double> coord_x; // size n_dp + n_cust (money-node order)
    std::vector<double> coord_y;
    std::vector<std::vector<double>> e2_money; // (n_dp+n_cust)^2
    std::vector<std::vector<double>> e1_wp_dp; // n_wp x n_dp
    std::vector<std::vector<double>> e1_dp_dp; // n_dp x n_dp

    std::vector<std::string> wp_ids;
    std::vector<std::string> dp_ids;
    std::vector<std::string> cust_ids;
    std::vector<char> wp_open;  // 0/1
    std::vector<char> dp_open;

    std::string source_sha256;
    std::string policy_sha256;
    int period = 0;
    std::string scenario;
    std::string cuts = "both";
    std::string request_hash;

    void clear();
    void load_from_request_json(const std::string & path);
    void validate() const;
    int money_nodes() const { return n_dp + n_cust; }
    double e2_dist(int a, int b) const;
    double e1_dynamic_dist(int wp, int u, int v) const;
};

RuntimeInstance & rt();
void set_runtime_instance(const RuntimeInstance & inst);
bool runtime_loaded();

} // namespace capstone
