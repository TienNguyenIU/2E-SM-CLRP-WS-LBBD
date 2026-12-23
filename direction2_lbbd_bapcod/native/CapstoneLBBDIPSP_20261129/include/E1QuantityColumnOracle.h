#pragma once
#include "bcModelingLanguageC.hpp"
#include <cstdint>
class E1QuantityColumnOracle : public BcSolverOracleFunctor {
public:
    E1QuantityColumnOracle(int wp, std::int64_t gridScale, int capacityTicks)
      : _wp(wp), _gridScale(gridScale), _capacityTicks(capacityTicks) {}
    bool operator()(BcFormulation sp, int colGenPhase, double &objVal,
                    double &dualBound, BcSolution &primalSol) override;
private:
    int _wp;
    std::int64_t _gridScale;
    int _capacityTicks;
};
