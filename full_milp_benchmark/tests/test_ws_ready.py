import copy
import csv
import hashlib
import json
import math
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0,str(ROOT))
import full_milp as fm
from source.baseline_contract import read_instance, audit_global_solution, audit_sp
from source.persistence import RunPersistence, candidate_audit, finite_bound, gap_value
from source.ws_runtime import claim_run_dir
from tools.collect_results import collect_run
from tools.run_experiments import read_plan
from tools.ws_supervise import run_supervised

TINY=ROOT/'instances/instance_tiny_1_1_2_4_1.json'
REF=json.loads((ROOT/'tests/tiny_reference.json').read_text())

def fixture():
    I=read_instance(TINY)
    design={int(t):st for t,st in REF['facility_design'].items()}
    plans=copy.deepcopy(REF['routes'])
    fs={str(t):{f:{'active':v,'opening':v,'closing':0} for f,v in st.items()} for t,st in design.items()}
    solution={'facility_state':fs,'stage2':{'T'+k:{'E1':v['E1'],'E2':v['E2']} for k,v in plans.items()}}
    return I,design,solution

def manifest(I):
    return {'algorithm':'FULL_MILP_GUROBI','mode':'FULL_BENCHMARK','data':str(TINY),'data_hash':I.source_sha256,'freeze':False}

class WSReadyTests(unittest.TestCase):
    def test_reference_and_shared_audit(self):
        I,d,sol=fixture();a,p=candidate_audit(I,d,sol,REF['UB'])
        self.assertTrue(a['valid'],a['errors']); self.assertAlmostEqual(a['objective'],REF['UB'],places=6)
        self.assertTrue(audit_global_solution(I,d,p)['valid'])
    def test_objective_mismatch(self):
        I,d,sol=fixture(); a,_=candidate_audit(I,d,sol,REF['UB']-1)
        self.assertFalse(a['valid']);self.assertIn('SOLVER_OBJECTIVE_MISMATCH',a['errors'])
    def test_missing_customer(self):
        I,d,sol=fixture();next(iter(sol['stage2'].values()))['E2'].pop()
        a,_=candidate_audit(I,d,sol,REF['UB']);self.assertFalse(a['valid'])
    def test_bounds_sentinels(self):
        for x in (None,1e100,-1e100,float('inf'),float('nan')): self.assertIsNone(finite_bound(x))
        self.assertIsNone(gap_value(101,100));self.assertAlmostEqual(gap_value(99,100),.01)
    def test_incumbent_persistence_and_no_overwrite(self):
        I,d,sol=fixture();a,p=candidate_audit(I,d,sol,REF['UB'])
        with tempfile.TemporaryDirectory() as td:
            r=Path(td);claim_run_dir(r);store=RunPersistence(r,manifest(I),time.perf_counter())
            store.event(40000,1e100,0,'MIP',1);self.assertIsNone(store.ub)
            self.assertTrue(store.consider(d,p,sol,a,REF['UB'],40000,'MIPSOL'))
            original=(r/'best_incumbent.json').read_bytes()
            store.consider(d,p,sol,{'valid':False,'objective':1,'errors':['C1']},1,40000,'MIPSOL')
            self.assertEqual(original,(r/'best_incumbent.json').read_bytes())
            store.event(44000,REF['UB'],5,'MIP',2)
            self.assertEqual(json.loads((r/'bounds.json').read_text())['LB'],44000)
            self.assertEqual(json.loads(original)['LB'],40000)
            with self.assertRaises(FileExistsError): claim_run_dir(r)
    def test_interrupted_collection_without_final(self):
        I,d,sol=fixture();a,p=candidate_audit(I,d,sol,REF['UB'])
        with tempfile.TemporaryDirectory() as td:
            r=Path(td);claim_run_dir(r);m=manifest(I)
            (r/'input_instance.json').write_bytes(TINY.read_bytes());(r/'manifest.json').write_text(json.dumps(m))
            store=RunPersistence(r,m,time.perf_counter());store.event(44000,1e100,0,'MIP',0)
            store.consider(d,p,sol,a,REF['UB'],44000,'MIPSOL')
            summary,tables=collect_run(r,'test');self.assertTrue(summary['audit_valid']);self.assertAlmostEqual(summary['validated_UB'],REF['UB'],places=6)
            self.assertIsNotNone(summary['gap']);self.assertTrue(tables['routing_results']);self.assertFalse((r/'result.json').exists())
            (r/'input_instance.json').write_bytes(TINY.read_bytes()+b' ')
            summary,_=collect_run(r,'test');self.assertFalse(summary['audit_valid'])
    def test_fixed_design_not_benchmark(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td);(p/'manifest.json').write_text(json.dumps({'algorithm':'FULL_MILP_GUROBI','mode':'FIXED_BLOCK'}))
            self.assertEqual(collect_run(p,'fixed')[0]['status'],'EXCLUDED_NON_BENCHMARK')
    def test_resources(self):
        with patch.object(fm.os,'cpu_count',return_value=96),patch.object(fm,'memory_gb',return_value=(256,240)):
            self.assertEqual(fm.auto_threads(0),94);self.assertEqual(fm.auto_threads(32),32)
            p=fm.memory_plan();self.assertEqual(p['node_file_start_gb'],144);self.assertEqual(p['soft_mem_limit_gb'],192)
    def test_plan(self):
        jobs=read_plan(ROOT/'tools/experiment_plan.example.csv');self.assertEqual(len(jobs),2);self.assertIn('0',jobs[0]['options'])
        self.assertEqual(jobs[0]['instance_hash'],hashlib.sha256(TINY.read_bytes()).hexdigest())
    def test_comparison_plan(self):
        jobs=read_plan(ROOT/'tools/experiment_plan.comparison.csv')
        self.assertEqual([j['algorithm'] for j in jobs],['LBBD_GUROBI_BAPCOD','FULL_MILP_GUROBI'])
        self.assertEqual(jobs[0]['instance_hash'],jobs[1]['instance_hash'])
        self.assertIn('--native-workers',jobs[0]['options']);self.assertNotIn('--native-workers',jobs[1]['options'])
    def test_bapcod_compatible_collector(self):
        I,d,sol=fixture();a,plans=candidate_audit(I,d,sol,REF['UB'])
        with tempfile.TemporaryDirectory() as td:
            r=Path(td);m={'direction':2,'data_hash':I.source_sha256,'freeze':False,'data':str(TINY)}
            (r/'manifest.json').write_text(json.dumps(m));(r/'input_instance.json').write_bytes(TINY.read_bytes())
            (r/'best_incumbent.json').write_text(json.dumps({'manifest':m,'UB':REF['UB'],'facility_design':REF['facility_design'],'routes':plans}))
            (r/'bounds.json').write_text(json.dumps({'LB':44000,'elapsed_seconds':10}))
            summary,tables=collect_run(r,'bap');self.assertEqual(summary['algorithm'],'LBBD_GUROBI_BAPCOD');self.assertTrue(summary['audit_valid']);self.assertTrue(tables['routing_results'])

    def test_supervisor_watchdog(self):
        with tempfile.TemporaryDirectory() as td:
            r=Path(td);result=run_supervised([sys.executable,'-c','import time;time.sleep(20)'],r,.1,grace_seconds=.1)
            self.assertEqual(result['status'],'WATCHDOG_TIMEOUT');self.assertIsNotNone(result['exit_code'])
    def test_old_block_audit(self):
        instances={I.source_sha256:I for I in (read_instance(p) for p in (ROOT/'instances').glob('*.json'))};good=bad=0
        for p in (ROOT/'results').glob('*/block*/result.json'):
            r=json.loads(p.read_text());I=instances[r['source_sha256']];sol=json.loads(p.with_name('solution.json').read_text())
            d={int(t):{f:int(v['active']) for f,v in st.items()} for t,st in sol['facility_state'].items()};b=r['block']
            a,_=candidate_audit(I,d,sol,r['UB'],only={(b['period'],b['scenario'])})
            if a['valid']:good+=1
            else:
                bad+=1;self.assertTrue(any('C1_DP6' in x for x in a['errors']))
        self.assertEqual((good,bad),(40,3))

    def test_mock_solver_callback_and_final_audit(self):
        I,d,sol=fixture(); v=lambda x:NS(X=x)
        H={'y':{(f,t):v(a) for t,st in d.items() for f,a in st.items()},'e1':{},'e2':{},'slots':{}}
        for t in I.periods:
            for s in I.scenarios:
                block=sol['stage2'][f'T{t}|{s}'];x2={}
                for r in block['E2']:
                    for a,b in zip(r['path'],r['path'][1:]):x2[r['dp'],a,b]=v(1)
                H['e2'][t,s]=(x2,{})
                for w in I.wps:
                    routes=[r for r in block['E1'] if r['wp']==w];H['slots'][t,s,w]=len(routes)
                    for k,r in enumerate(routes):
                        H['e1'][t,s,w,k]=(v(1),{(a,b):v(1) for a,b in zip(r['path'],r['path'][1:])},{j:v(q) for j,q in r['deliveries'].items()})
        cb_names=['MIP','MIPSOL','RUNTIME','MIP_OBJBND','MIP_OBJBST','MIP_NODCNT','MIPSOL_OBJ','MIPSOL_OBJBND','MIPSOL_OBJBST','MIPSOL_NODCNT']
        CB=NS(**{n:n for n in cb_names});GRB=NS(Callback=CB,OPTIMAL=2)
        class MockModel:
            Params=NS(); Status=2; SolCount=1;Runtime=1.;NodeCount=2;ObjVal=REF['UB'];ObjBound=REF['UB'];MIPGap=0.;MaxMemUsed=.01;NumVars=20;NumBinVars=10;NumConstrs=20;NumNZs=50
            def cbGet(self,key): return REF['UB'] if 'OBJ' in key else 1.
            def cbGetSolution(self,vs): return [x.X for x in vs]
            def optimize(self,callback): callback(self,CB.MIP);callback(self,CB.MIPSOL)
            def terminate(self): pass
            def dispose(self): pass
        def fake_build(*args,configure,check,**kwargs):
            m=MockModel();configure(m);check();return m,H
        with tempfile.TemporaryDirectory() as td,patch.dict(sys.modules,{'gurobipy':NS(GRB=GRB,gurobi=NS(version=lambda:(14,0,0)))}),patch.object(fm,'build',fake_build),patch.object(fm,'memory_gb',return_value=(256,240)):
            p=Path(td);r=fm.solve(TINY,p,time_limit=30,threads=2,min_free_disk_gb=0)
            self.assertEqual(r['status'],'CERTIFIED_GAP',r.get('error'));self.assertTrue(r['audit']['pass']);self.assertAlmostEqual(r['UB'],REF['UB'],places=6)
            self.assertTrue((p/'best_incumbent.json').is_file());self.assertTrue((p/'trajectory.csv').is_file());self.assertTrue(r['resources']['nodefiles_removed'])
            self.assertTrue(collect_run(p,'test')[0]['audit_valid'])

if __name__=='__main__': unittest.main()
