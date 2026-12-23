#pragma once
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <vector>
namespace capstone_e1_exact {
struct Grid {
  std::int64_t scale=0; // one tick = 1/scale physical quantity units
  std::int64_t capacity_ticks=0;
  std::int64_t total_demand_ticks=0;
  bool valid=false;
};
inline Grid detect_grid(double q1, const std::vector<double>& demand,
                        const std::vector<double>& wp_cap,
                        const std::vector<double>& dp_cap,
                        std::int64_t max_units=20000) {
  if(!std::isfinite(q1) || !(q1>0) || max_units<1)
    throw std::invalid_argument("BAD_E1_Q1");
  std::vector<double> rhs;rhs.push_back(q1);
  rhs.insert(rhs.end(),demand.begin(),demand.end());
  rhs.insert(rhs.end(),wp_cap.begin(),wp_cap.end());
  rhs.insert(rhs.end(),dp_cap.begin(),dp_cap.end());
  for(double x:rhs)if(!std::isfinite(x)||x<0)
    throw std::invalid_argument("BAD_E1_QUANTITY_INPUT");
  for(std::int64_t scale=1;scale<=1000000;scale*=10) {
    if(q1*scale>max_units)break;
    bool ok=true;
    for(double x:rhs) {
      double y=x*static_cast<double>(scale);
      if(y>9e15 || std::fabs(y-std::round(y))>1e-8) {ok=false;break;}
    }
    if(!ok)continue;
    double total=0;for(double d:demand)total+=std::round(d*scale);
    if(total>9e15)throw std::overflow_error("E1_TOTAL_TICKS_OVERFLOW");
    return Grid{scale,static_cast<std::int64_t>(std::llround(q1*scale)),
                static_cast<std::int64_t>(std::llround(total)),true};
  }
  return Grid{};
}
}
