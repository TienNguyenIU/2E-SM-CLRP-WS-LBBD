#pragma once
#include "bcModelingLanguageC.hpp"
#ifdef BCP_RCSP_IS_FOUND
#include "bcModelRCSPSolver.hpp"
#endif

class E2RcspSolver
{
  public:
    explicit E2RcspSolver(BcFormulation spForm, int dpIndex);
    ~E2RcspSolver();

    int dp() const { return _dp; }

#ifdef BCP_RCSP_IS_FOUND
    BcRCSPFunctor * getOracle() const { return _oracle; }
#endif

  private:
    BcFormulation _spForm;
    int _dp;
#ifdef BCP_RCSP_IS_FOUND
    BcRCSPFunctor * _oracle;
#endif

    void buildNetwork();
};


#ifdef BCP_RCSP_IS_FOUND
namespace capstone_e2_seed_rcsp {
bool singletonArcIds(
    int dp, int customer,
    int &outgoingArc, int &returnArc
);
}
#endif
