from __future__ import annotations
import argparse
import csv
import hashlib
import json
import math
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0,str(ROOT))
from tools.ws_supervise import atomic_json, run_supervised
from source.ws_runtime import utc_now


def read_plan(path):
    path=Path(path).resolve(); jobs=[]; seen=set()
    with path.open(encoding='utf-8-sig',newline='') as f:
        for row in csv.DictReader(f):
            key=(row.get('run_id') or '').strip()
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}',key) or key.lower() in seen:
                raise ValueError(f'Unique safe run_id required: {key!r}')
            seen.add(key.lower())
            raw=Path(row['instance'].strip())
            if not raw.is_absolute():
                raw=next((p for p in (path.parent/raw,ROOT/'instances'/raw,ROOT/raw) if p.is_file()),raw)
            if not raw.is_file(): raise FileNotFoundError(raw)
            wall=float(row['wall_seconds']); gap=float(row['gap'])
            if not math.isfinite(wall) or not math.isfinite(gap) or wall<=0 or not 0<gap<=1:
                raise ValueError(f'{key}: invalid wall_seconds/gap')
            algorithm=(row.get('algorithm') or 'FULL_MILP_GUROBI').strip().upper()
            if algorithm not in ('FULL_MILP_GUROBI','LBBD_GUROBI_BAPCOD'): raise ValueError(f'{key}: unknown algorithm {algorithm}')
            options=[]
            fields=('threads','node_file_start','soft_mem_limit','numeric_focus','feasibility_tol','int_feas_tol','seed') if algorithm=='FULL_MILP_GUROBI' else ('master_threads','lp_workers','native_workers','native_memory_gb')
            for name in fields:
                value=(row.get(name) or '').strip()
                if not value: continue
                v=float(value) if name in ('node_file_start','soft_mem_limit','feasibility_tol','int_feas_tol','native_memory_gb') else int(value)
                if not math.isfinite(v) or v<0 or (name=='numeric_focus' and v>3) or (name in ('feasibility_tol','int_feas_tol') and not 1e-9<=v<=1e-2): raise ValueError(f'{key}: invalid {name}')
                options.extend(['--'+name.replace('_','-'),str(v)])
            jobs.append({'algorithm':algorithm,'run_id':key,'instance':str(raw.resolve()),'instance_hash':hashlib.sha256(raw.read_bytes()).hexdigest(),
                         'wall_seconds':wall,'gap':gap,'options':options})
    if not jobs: raise ValueError('Empty experiment plan')
    return jobs


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--plan',type=Path,required=True); p.add_argument('--out-root',type=Path,required=True)
    p.add_argument('--license-file',type=Path); p.add_argument('--node-file-dir',type=Path)
    p.add_argument('--bapcod-root',type=Path,help='Optional: directory of the separately installed BaPCod WS_READY package')
    p.add_argument('--bapcod-python',type=Path,help='Python executable in BaPCod environment')
    p.add_argument('--watchdog-grace',type=float,default=120.)
    p.add_argument('--check-plan',action='store_true',help='Validate paths, IDs, numeric options and print plan; no runs')
    a=p.parse_args(); jobs=read_plan(a.plan)
    baproot=None;bappy=None
    if any(j['algorithm']=='LBBD_GUROBI_BAPCOD' for j in jobs):
        if not a.bapcod_root or not a.bapcod_python: p.error('Combined plans require --bapcod-root and --bapcod-python')
        baproot=a.bapcod_root.resolve();bappy=a.bapcod_python.resolve()
        if not (baproot/'run_direction2.py').is_file() or not bappy.is_file(): p.error('Invalid BaPCod root/Python')
    if a.check_plan:
        print(json.dumps(jobs,indent=2,ensure_ascii=False));return 0
    if not math.isfinite(a.watchdog_grace) or a.watchdog_grace<0: p.error('invalid watchdog grace')
    common=[]
    if a.license_file:
        import os
        if not a.license_file.is_file(): raise FileNotFoundError(a.license_file)
        os.environ['GRB_LICENSE_FILE']=str(a.license_file.resolve())
    for name in ('node_file_dir',):
        v=getattr(a,name)
        if v is not None: common+=['--'+name.replace('_','-'),str(v.resolve())]
    batch=a.out_root.resolve()/('batch_'+datetime.now().strftime('%Y%m%d_%H%M%S')+'_'+uuid.uuid4().hex[:8])
    batch.mkdir(parents=True,exist_ok=False)
    import shutil
    shutil.copyfile(a.plan,batch/'experiment_plan.csv')
    ledger={'started_utc':utc_now(),'status':'RUNNING','jobs':[{**j,'status':'PENDING'} for j in jobs]}
    atomic_json(batch/'batch_status.json',ledger)
    print('[BATCH]',batch,flush=True)
    for j in ledger['jobs']:
        if (batch/'CANCELLED').exists():
            ledger['status']='CANCELLED';break
        if not Path(j['instance']).is_file() or hashlib.sha256(Path(j['instance']).read_bytes()).hexdigest()!=j['instance_hash']:
            j['status']='FAILED_INPUT_CHANGED';ledger['status']='STOPPED_ON_FAILURE';break
        out=batch/j['run_id'];out.mkdir()
        j['status']='RUNNING';atomic_json(batch/'batch_status.json',ledger)
        if j['algorithm']=='LBBD_GUROBI_BAPCOD':
            cmd=[str(bappy),str(baproot/'run_direction2.py'),'--solve','--data',j['instance'],'--output',str(out),'--wall',str(j['wall_seconds']),'--gap',str(j['gap']),*j['options']]
            if a.license_file: cmd+=['--license-file',str(a.license_file.resolve())]
            cwd=baproot
        else:
            cmd=[sys.executable,str(ROOT/'full_milp.py'),'--data',j['instance'],'--output',str(out),'--time-limit',str(j['wall_seconds']),'--gap',str(j['gap']),*common,*j['options']]
            cwd=ROOT
        with (out/'console.log').open('w',encoding='utf-8') as log,(out/'console.err').open('w',encoding='utf-8') as err:
            result=run_supervised(cmd,out,j['wall_seconds'],grace_seconds=a.watchdog_grace,stdout=log,stderr=err,algorithm=j['algorithm'],cwd=cwd)
        j['supervisor_status']=result['status'];j['exit_code']=result['exit_code']
        try:
            solver=json.loads((out/'result.json').read_text(encoding='utf-8'))
            j['solver_status']=solver['status']
        except (OSError,ValueError,KeyError):
            j['solver_status']=None
        actual_hash=(solver.get('manifest') or {}).get('data_hash') if j['solver_status'] is not None else None
        ok=(result['status']=='PROCESS_EXITED' and j['solver_status'] not in (None,'ERROR','INTERRUPTED','CLEANUP_ERROR','AUDIT_FAILED','BOUND_INCONSISTENT','NUMERIC','AUDITED_GAP_NOT_MET','LOW_DISK_SPACE','LOW_MEMORY','MEM_LIMIT','INF_OR_UNBD','UNBOUNDED','SUBOPTIMAL')
            and actual_hash==j['instance_hash'])
        j['actual_instance_hash']=actual_hash
        ok=ok and not (solver.get('stop_reason') in ('LOW_DISK_SPACE','LOW_MEMORY','CALLBACK_ERROR') if j['solver_status'] else False)
        j['status']='FINISHED' if ok else 'FAILED'
        atomic_json(batch/'batch_status.json',ledger)
        if not ok:
            ledger['status']='STOPPED_ON_FAILURE';break
    else:
        ledger['status']='FINISHED'
    ledger['ended_utc']=utc_now();atomic_json(batch/'batch_status.json',ledger)
    return 0 if ledger['status']=='FINISHED' else 1

if __name__=='__main__': raise SystemExit(main())
