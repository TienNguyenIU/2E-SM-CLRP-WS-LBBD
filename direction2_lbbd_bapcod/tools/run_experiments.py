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
from lbbd.ws_runtime import utc_now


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
            options=[]
            for name in ('master_threads','lp_workers','native_workers','native_memory_gb','threads'):
                value=(row.get(name) or '').strip()
                if not value: continue
                v=float(value) if name=='native_memory_gb' else int(value)
                if not math.isfinite(v) or v<0 or (name=='threads' and v<1): raise ValueError(f'{key}: invalid {name}')
                options.extend(['--'+name.replace('_','-'),str(v)])
            jobs.append({'run_id':key,'instance':str(raw.resolve()),'instance_hash':hashlib.sha256(raw.read_bytes()).hexdigest(),
                         'wall_seconds':wall,'gap':gap,'options':options})
    if not jobs: raise ValueError('Empty experiment plan')
    return jobs


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--plan',type=Path,required=True); p.add_argument('--out-root',type=Path,required=True)
    p.add_argument('--license-file',type=Path); p.add_argument('--native-exe',type=Path)
    p.add_argument('--native-cplex-bin',type=Path); p.add_argument('--native-boost-lib',type=Path)
    p.add_argument('--watchdog-grace',type=float,default=120.)
    p.add_argument('--check-plan',action='store_true',help='Validate paths, IDs, numeric options and print plan; no runs')
    a=p.parse_args(); jobs=read_plan(a.plan)
    if a.check_plan:
        print(json.dumps(jobs,indent=2,ensure_ascii=False));return 0
    if not math.isfinite(a.watchdog_grace) or a.watchdog_grace<0: p.error('invalid watchdog grace')
    common=[]
    for name in ('license_file','native_exe','native_cplex_bin','native_boost_lib'):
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
        if not Path(j['instance']).is_file() or hashlib.sha256(Path(j['instance']).read_bytes()).hexdigest()!=j['instance_hash']:
            j['status']='FAILED_INPUT_CHANGED';ledger['status']='STOPPED_ON_FAILURE';break
        out=batch/j['run_id'];out.mkdir()
        j['status']='RUNNING';atomic_json(batch/'batch_status.json',ledger)
        cmd=[sys.executable,str(ROOT/'run_direction2.py'),'--solve','--data',j['instance'],
             '--output',str(out),'--wall',str(j['wall_seconds']),'--gap',str(j['gap']),*common,*j['options']]
        with (out/'console.log').open('w',encoding='utf-8') as log,(out/'console.err').open('w',encoding='utf-8') as err:
            result=run_supervised(cmd,out,j['wall_seconds'],grace_seconds=a.watchdog_grace,stdout=log,stderr=err)
        j['supervisor_status']=result['status'];j['exit_code']=result['exit_code']
        try:
            solver=json.loads((out/'result.json').read_text(encoding='utf-8'))
            j['solver_status']=solver['status']
        except (OSError,ValueError,KeyError):
            j['solver_status']=None
        actual_hash=(solver.get('manifest') or {}).get('data_hash') if j['solver_status'] is not None else None
        ok=(result['status']=='PROCESS_EXITED' and j['solver_status'] not in (None,'ERROR','INTERRUPTED')
            and actual_hash==j['instance_hash'])
        j['actual_instance_hash']=actual_hash
        j['status']='FINISHED' if ok else 'FAILED'
        atomic_json(batch/'batch_status.json',ledger)
        if not ok:
            ledger['status']='STOPPED_ON_FAILURE';break
    else:
        ledger['status']='FINISHED'
    ledger['ended_utc']=utc_now();atomic_json(batch/'batch_status.json',ledger)
    return 0 if ledger['status']=='FINISHED' else 1

if __name__=='__main__': raise SystemExit(main())
