import argparse, json, shutil, sys, tempfile
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0,str(ROOT))
from source.baseline_contract import read_instance
from source.ws_runtime import source_environment
from full_milp import auto_threads, memory_plan

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--data',type=Path);p.add_argument('--out-root',type=Path,default=ROOT/'results');p.add_argument('--node-file-dir',type=Path)
    a=p.parse_args()
    import gurobipy as gp, numpy, psutil
    if a.data: read_instance(a.data)
    for path in (a.out_root,a.node_file_dir or a.out_root):
        path.mkdir(parents=True,exist_ok=True)
        if shutil.disk_usage(path).free<5*2**30: raise RuntimeError('Less than 5 GiB disk space: '+str(path))
        with tempfile.TemporaryFile(dir=path) as f: f.write(b'write test');f.flush()
    with gp.Env(empty=True) as env:
        env.setParam('OutputFlag',0);env.start()
        with gp.Model(env=env) as m:
            m.Params.OutputFlag=0;m.Params.Threads=1;m.Params.TimeLimit=30
            x=m.addVar(vtype=gp.GRB.BINARY);m.setObjective(x,gp.GRB.MAXIMIZE);m.optimize()
            if m.Status!=gp.GRB.OPTIMAL or abs(x.X-1)>1e-8: raise RuntimeError('Gurobi runtime smoke test failed')
    print(json.dumps({'preflight':'PASS','gurobi':gp.gurobi.version(),'auto_threads':auto_threads(0),'memory':memory_plan(),'environment':source_environment(ROOT)},indent=2))
if __name__=='__main__': main()
