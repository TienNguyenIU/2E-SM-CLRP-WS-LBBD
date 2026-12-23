# 2E-SM-CLRP-WS-LBBD

Implementation and experimental data for the Two-Echelon Stochastic Multi-Period Capacitated Location-Routing Problem with load-dependent CO2 emissions, developed for the capstone project in Logistics and Supply Chain Management at International University, VNU-HCM.

## Structure

- `direction2_lbbd_bapcod/` — Weighted-sum logic-based Benders decomposition (WS-LBBD) using Gurobi for the master/LP subproblems and BaPCod/RCSP (C++) for integer routing subproblems.
- `full_milp_benchmark/` — Monolithic Gurobi MILP benchmark.
- `data/` — Primary test instances (`data/instances/`), paired N5/N25 scalability instances (`data/supplemental_n25/`), and batch run plans.
- `results/` — Computational experiment outputs and summary table (`results/index.csv`).
- `plots/` — Scripts and Jupyter notebook for generating baseline, scalability, and sensitivity figures.

## Requirements

- Python 3.10+ (`gurobipy`, `numpy`, `psutil`) with a valid Gurobi license.
- For the WS-LBBD native subproblem solver: MSVC (C++17), CMake/Ninja, Boost 1.85, LEMON, BaPCod 0.77 + RCSP 0.6.16, and IBM ILOG CPLEX runtime (`cplex2220.dll`). Third-party solver binaries and licenses are not included.
- For plotting: `numpy`, `pandas`, `matplotlib`, `openpyxl`, `jupyterlab`.

## Quick Start (Windows PowerShell)

### Setup Python environments

```powershell
cd direction2_lbbd_bapcod
powershell -ExecutionPolicy Bypass -File setup_python_env.ps1

cd ..\full_milp_benchmark
powershell -ExecutionPolicy Bypass -File setup_python_env.ps1
```

### Build native BaPCod solver

Place the local BaPCod, RCSP, LEMON, and CPLEX libraries under `direction2_lbbd_bapcod/native/third_party/`, then run:

```cmd
direction2_lbbd_bapcod\native\build_native.bat
```

### Run an instance

```powershell
cd direction2_lbbd_bapcod
.\run_direction2.ps1 -Data '..\data\instances\small+5-4-8-15-5.json' -WallSeconds 259200 -Gap 0.0005 -OutRoot '..\runs\lbbd'

cd ..\full_milp_benchmark
.\run_full_milp.ps1 -Data '..\data\instances\small+5-4-8-15-5.json' -WallSeconds 259200 -Gap 0.0005 -OutRoot '..\runs\milp'
```

### Generate figures

```bash
pip install -r plots/requirements.txt
python plots/scalability/plot_scalability_final.py --root results --out figures/scalability
jupyter lab plots/Capstone_Final_All_Charts_Period_Notation.ipynb
```

## References

- Ben Mohamed, I., Klibi, W., Sadykov, R., Şen, H., & Vanderbeck, F. (2023). The two-echelon stochastic multi-period capacitated location-routing problem. *European Journal of Operational Research*, 306(2), 645–667. https://doi.org/10.1016/j.ejor.2022.07.022
- Zheng, X., Shi, X., Li, C., Zhang, Y., & Qin, S. (2026). Stochastic autonomous vehicle-assisted two-echelon location-routing problem: A logic-based Benders decomposition approach. *Computers & Operations Research*, 194, 107558. https://doi.org/10.1016/j.cor.2026.107558
- Li, Y., Zhao, Q., & Lin, Q. (2026). Multi-objective green location-routing problem for drone-assisted delivery under uncertain demand. *Computers & Industrial Engineering*, 221, 112302. https://doi.org/10.1016/j.cie.2026.112302
- Sadykov, R., & Vanderbeck, F. (2021). *BaPCod — a generic branch-and-price code*. Technical Report HAL-03340548, Inria Bordeaux Sud-Ouest. https://hal.inria.fr/hal-03340548
- Pessoa, A., Sadykov, R., Uchoa, E., & Vanderbeck, F. (2020). A generic exact solver for vehicle routing and related problems. *Mathematical Programming*, 183(1–2), 483–523. https://doi.org/10.1007/s10107-020-01523-z
