from __future__ import annotations
import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0,str(ROOT))
from lbbd.instance import read_instance,audit_global_solution
from lbbd.outer import dump,publish_incumbent
from lbbd.ws_runtime import Heartbeat,claim_run_dir
from lbbd.lp_parallel import LPWorkerPool
from backend import _MemoryGate
from native_ipsp import NativeIPSP
from tools.ws_supervise import run_supervised
from tools.run_experiments import read_plan
from tools.collect_results import collect_run

TINY=ROOT/'instances/instance_tiny_1_1_2_4_1.json'
ARCHIVE=ROOT/'results/instance_tiny_1_1_2_4_1_20261207_081150/result.json'

class Persistence(unittest.TestCase):
    def setUp(self):
        self.I=read_instance(TINY);self.r=json.loads(ARCHIVE.read_text(encoding='utf-8'))
        self.design={int(t):s for t,s in self.r['facility_design'].items()};self.plans=self.r['routes']
        self.ub=self.r['UB']; self.manifest={'data_hash':self.I.source_sha256,'data':str(TINY)}

    def test_global_audit_reconstructs_archived_objective(self):
        a=audit_global_solution(self.I,self.design,self.plans)
        self.assertTrue(a['valid'],a['errors']);self.assertAlmostEqual(a['objective'],self.ub,places=6)
        self.assertGreater(a['components']['total_cost'],0.)

    def test_audit_rejects_missing_block_and_closed_facility(self):
        self.assertFalse(audit_global_solution(self.I,self.design,{})['valid'])
        d=copy.deepcopy(self.design);d[1]={f:0 for f in d[1]}
        self.assertFalse(audit_global_solution(self.I,d,self.plans)['valid'])

    def test_publish_and_invalid_candidate_preserves_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)
            publish_incumbent(out,self.I,self.design,self.plans,self.ub,self.ub-1,2,10.,10.,self.manifest)
            f=out/'best_incumbent.json';before=f.read_bytes()
            self.assertTrue(json.loads(before)['audit']['valid'])
            with self.assertRaises(RuntimeError):
                publish_incumbent(out,self.I,self.design,{},1.,0.,3,20.,10.,self.manifest)
            self.assertEqual(f.read_bytes(),before)
            with self.assertRaises(ValueError):
                publish_incumbent(out,self.I,self.design,self.plans,self.ub,self.ub+100,3,20.,10.,self.manifest)
            self.assertEqual(f.read_bytes(),before)

    def test_interrupted_result_collection_without_final_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp);claim_run_dir(out);(out/'input_instance.json').write_bytes(TINY.read_bytes())
            dump(out/'manifest.json',self.manifest)
            publish_incumbent(out,self.I,self.design,self.plans,self.ub,self.ub-2,2,10.,10.,self.manifest)
            dump(out/'bounds.json',{'LB':self.ub-1,'elapsed_seconds':30,'completed_iterations':3})
            dump(out/'supervisor.json',{'status':'WATCHDOG_TIMEOUT'})
            row,tables=collect_run(out,'test')
            self.assertEqual(row['status'],'WATCHDOG_TIMEOUT');self.assertTrue(row['audit_valid'])
            self.assertEqual(row['validated_UB'],self.ub);self.assertAlmostEqual(row['gap'],1/self.ub)
            self.assertTrue(tables['facility_results']);self.assertTrue(tables['routing_results'])
            with self.assertRaises(FileExistsError): claim_run_dir(out)
            (out/'input_instance.json').write_bytes(b'{}')
            row,_=collect_run(out,'test');self.assertFalse(row['audit_valid']);self.assertIsNone(row['validated_UB'])

class Infrastructure(unittest.TestCase):
    def test_memory_reestimates_after_release_and_caps_workers(self):
        g=_MemoryGate(10,max_running=1);g.mark_warm();self.assertTrue(g.acquire(3))
        value=[2.];got=[];ready=threading.Event()
        def estimate(): ready.set();return value[0]
        t=threading.Thread(target=lambda:got.append(g.reserve(estimate,time.monotonic()+2)))
        t.start();self.assertTrue(ready.wait(1));value[0]=11.;g.release(3);t.join(2)
        self.assertEqual(got,[None]);self.assertFalse(g.acquire(1,deadline=time.monotonic()-1))
        self.assertEqual(g.peak_running,1)

    def test_lp_pending_future_cannot_supply_certificate(self):
        pool=object.__new__(LPWorkerPool);pool.owner={(1,'S'):0};pool._sent=[{}]
        f=Future();executor=mock.Mock();executor.submit.return_value=f;pool._executors=[executor]
        result=pool.solve_all([{'t':1,'s':'S'}],{},time.monotonic()+.01)
        self.assertEqual(result,{});self.assertTrue(f.cancelled())

    def test_heartbeat_independent_of_iteration(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp);h=Heartbeat(out/'heartbeat.json',lambda:{'iteration':1},dump,interval=.02)
            h.start();time.sleep(.08);h.close('FINISHED')
            self.assertEqual(json.loads((out/'heartbeat.json').read_text())['status'],'FINISHED')
            self.assertGreaterEqual(len((out/'resource_history.jsonl').read_text().splitlines()),2)

    def test_native_timeout_no_certificate_and_logs_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            n=object.__new__(NativeIPSP);n.exe=Path(sys.executable);n.env=os.environ.copy();n.keep_dir=None
            n.failure_dir=Path(tmp);n._children_lock=threading.Lock();n._children=set();n._closed=False
            n.request=lambda *args,**kwargs:{};n.config_text=lambda *args:''
            real=subprocess.Popen
            def popen(args,**kwargs):
                return real([sys.executable,'-u','-c','import time;print("native log",flush=True);time.sleep(15)'],**kwargs)
            with mock.patch('native_ipsp.subprocess.Popen',side_effect=popen):
                r=n.solve(None,1,'S',[],[],time_limit=5,process_deadline=time.monotonic()+2.0)
            self.assertEqual(r.status,'UNRESOLVED');self.assertEqual(r.reason,'NATIVE_PROCESS_TIMEOUT');self.assertIsNone(r.lb)
            files=list(Path(tmp).rglob('stdout.log'));self.assertEqual(len(files),1)
            self.assertIn('native log',files[0].read_text())

    def test_supervisor_watchdog_stops_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)
            r=run_supervised([sys.executable,'-c','import time;time.sleep(5)'],out,.2,grace_seconds=0)
            self.assertEqual(r['status'],'WATCHDOG_TIMEOUT');self.assertFalse(r['cleanup_errors'])
            with self.assertRaises(FileExistsError):run_supervised([sys.executable,'-c','pass'],out,1)

    def test_plan_requires_unique_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'plan.csv';p.write_text(f'run_id,instance,wall_seconds,gap\na,{TINY},10,0.001\na,{TINY},10,0.001\n')
            with self.assertRaises(ValueError):read_plan(p)
        self.assertEqual(len(read_plan(ROOT/'tools/experiment_plan.example.csv')),2)

if __name__=='__main__': unittest.main()
