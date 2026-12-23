#pragma once
#include "bcModelingLanguageC.hpp"
#include <cstdint>
struct E1QuantityModelInfo {
  std::int64_t scale=0;
  int capacityTicks=0;
  int maxTripsPerWp=0;
};
E1QuantityModelInfo addE1QuantityColumns(BcModel &model, BcMaster &master,
                                         BcObjective &objective,
                                         BcConstrArray &wpCap,
                                         BcConstrArray &c1);
