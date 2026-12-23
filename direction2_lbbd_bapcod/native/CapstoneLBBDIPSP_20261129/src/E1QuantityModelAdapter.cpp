#include "../include/E1QuantityModelAdapter.h"
#include "../include/E1QuantityColumnOracle.h"
#include "../include/E1ExactDecimalGrid.hpp"
#include "../include/CapstoneSeedHook.hpp"
#include "../include/RuntimeUniverse.hpp"
#include <cmath>
#include <climits>
#include <stdexcept>
#include <vector>

E1QuantityModelInfo addE1QuantityColumns(BcModel &model,BcMaster &master,
    BcObjective &objective,BcConstrArray &wpCap,BcConstrArray &c1) {
  const auto &instance = capstone::rt();
  if (!instance.e1_decimal_grid_verified || instance.e1_decimal_grid_scale <= 0 ||
      instance.e1_decimal_capacity_ticks > 20000 ||
      instance.e1_decimal_total_ticks > INT_MAX)
    throw std::runtime_error("E1_JSON_LEXICAL_GRID_NOT_ESTABLISHED_NO_CERTIFICATE");
  const auto scale = instance.e1_decimal_grid_scale;
  const int C=static_cast<int>(instance.e1_decimal_capacity_ticks);
  const int maxTrips=static_cast<int>(instance.e1_decimal_total_ticks);
  if(maxTrips<=0)throw std::runtime_error("E1_NO_POSITIVE_DEMAND");
  BcColGenSpArray sp(model,"E1LOADSP");
  for(int w=0;w<N_WP;++w) {
    if(!capstone::rt().wp_open[w])continue;
    capstone_seed::registerE1Form(w, sp[w]);
    sp[w] <= maxTrips; // global column multiplicity bound, not a per-vehicle slot
    sp[w] >= 0;
    BcVarArray x(sp[w],"E1X");x.type('B');
    x.defineIndexName(MultiIndexNames('d'));
    x.priorityForMasterBranching(1);
    BcVarArray y(sp[w],"E1YARC");y.type('B');
    y.defineIndexName(MultiIndexNames('u','v'));
    y.priorityForMasterBranching(1);
    BcVarArray q(sp[w],"E1Q");q.type('I');
    q.defineIndexName(MultiIndexNames('d'));
    q.priorityForMasterBranching(2);
    BcVarArray f(sp[w],"E1FARC");f.type('I');
    f.defineIndexName(MultiIndexNames('u','v'));
    f.priorityForMasterBranching(1);
    for(int d=0;d<N_DP;++d) {
      BcVar qd=q(d);qd>=0;qd<=C;
      BcVar xd=x(d);xd>=0;xd<=1;
      const double unit=1.0/static_cast<double>(scale);
      c1[d] += unit * qd;
      wpCap[w] += unit * qd;
    }
    auto arcDist=[&](int u,int v){return capstone::e1_dynamic_dist(w,u,v);};
    auto addY=[&](int u,int v) {
      BcVar vv=y(u,v);vv>=0;vv<=1;
      const double distance=arcDist(u,v);
      objective += distance*(W_C*E1_MONEY_PER_KM_PROVISIONAL+W_E*E1_ALPHA)*vv;
    };
    auto addF=[&](int u,int v) {
      BcVar fv=f(u,v);fv>=0;fv<=C;
      const double distance=arcDist(u,v);
      objective += distance*(W_E*E1_BETA/static_cast<double>(scale))*fv;
    };
    for(int d=1;d<=N_DP;++d) {
      addY(0,d);addF(0,d);
      addY(d,0);
    }
    for(int i=1;i<=N_DP;++i)for(int j=1;j<=N_DP;++j)
      if(i!=j){addY(i,j);addF(i,j);}
    auto *oracle=new E1QuantityColumnOracle(w,scale,C);
    sp(w).attach(oracle);
  }
  return E1QuantityModelInfo{scale,C,maxTrips};
}
