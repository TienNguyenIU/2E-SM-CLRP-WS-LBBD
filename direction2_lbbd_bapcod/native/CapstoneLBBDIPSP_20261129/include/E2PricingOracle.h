#pragma once
#include "bcModelingLanguageC.hpp"
#include "RuntimeUniverse.hpp"

class E2PricingOracle : public BcSolverOracleFunctor
{
  public:
    explicit E2PricingOracle(int dpIndex);
    virtual ~E2PricingOracle() {}

    virtual bool operator()(BcFormulation spPtr,
                            int colGenPhase,
                            double & objVal,
                            double & dualBound,
                            BcSolution & primalSol) override;

    int nCalls() const { return _nCalls; }
    int nColsReturned() const { return _nColsReturned; }

  private:
    int _dp;
    int _nCalls;
    int _nColsReturned;
};
