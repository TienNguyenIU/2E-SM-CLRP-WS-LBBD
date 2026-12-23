from __future__ import annotations
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from source.ws_runtime import utc_now


def atomic_json(path, data):
    tmp = path.with_suffix(path.suffix + '.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, allow_nan=False); f.flush(); os.fsync(f.fileno())
    tmp.replace(path)


def run_supervised(command, output, wall_seconds, *, grace_seconds=120., stdout=None, stderr=None, algorithm="FULL_MILP_GUROBI", cwd=None):
    import psutil
    output = Path(output).resolve(); output.mkdir(parents=True, exist_ok=True)
    if any((output / name).exists() for name in ('run_started.json', 'manifest.json', 'result.json', 'best_incumbent.json')):
        raise FileExistsError(f'Run output is not fresh: {output}')
    with (output / 'supervisor_started.json').open('x', encoding='utf-8') as f:
        json.dump({'algorithm':algorithm,'supervisor_pid': os.getpid(), 'started_utc': utc_now()}, f)
        f.flush(); os.fsync(f.fileno())
    start = time.monotonic(); stamp = utc_now()
    tracked = {}; child = None; root = None; status = 'ERROR'; cleanup_errors = []
    failure = None
    def discover():
        if root is None: return
        try:
            for p in root.children(recursive=True):
                tracked[p.pid] = p
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied as exc:
            if str(exc) not in cleanup_errors: cleanup_errors.append(str(exc))
    def alive(p):
        try:
            return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False
        except psutil.AccessDenied:
            return True
    try:
        child = subprocess.Popen(command, cwd=str(cwd or ROOT), stdout=stdout, stderr=stderr)
        try:
            root = psutil.Process(child.pid)
        except psutil.NoSuchProcess:
            root = None
        atomic_json(output/'supervisor.json', {'algorithm':algorithm,'status':'RUNNING', 'pid':child.pid,
            'supervisor_pid':os.getpid(), 'started_utc':stamp, 'wall_seconds':wall_seconds,
            'watchdog_grace_seconds':grace_seconds})
        while child.poll() is None:
            discover()
            if time.monotonic()-start >= wall_seconds+grace_seconds:
                status = 'WATCHDOG_TIMEOUT'; break
            time.sleep(.5)
        else:
            status = 'PROCESS_EXITED' if child.returncode == 0 else 'ERROR'
    except KeyboardInterrupt:
        status = 'INTERRUPTED'
    except Exception as exc:
        status = 'ERROR'; failure = repr(exc)
    finally:
        discover()
        if child is not None and child.poll() is None:
            try:
                child.kill(); child.wait(timeout=10.)
            except (OSError, subprocess.TimeoutExpired) as exc:
                cleanup_errors.append(f'root {child.pid}: {exc}')
        residual = [p for p in tracked.values() if alive(p)]
        for p in residual:
            try: p.kill()
            except psutil.NoSuchProcess: pass
            except psutil.Error as exc: cleanup_errors.append(f'child {p.pid}: {exc}')
        if residual:
            psutil.wait_procs(residual, timeout=10.)
        survivors = [p.pid for p in residual if alive(p)]
        if survivors: cleanup_errors.append(f'Observed surviving process IDs: {survivors}')
        if cleanup_errors: status = 'CLEANUP_ERROR'
        result = {'algorithm':algorithm,'status':status, 'pid':child.pid if child else None, 'supervisor_pid':os.getpid(),
                  'started_utc':stamp, 'ended_utc':utc_now(), 'process_wall_seconds':time.monotonic()-start,
                  'wall_seconds':wall_seconds, 'watchdog_grace_seconds':grace_seconds,
                  'exit_code':child.returncode if child else None, 'failure':failure,
                  'observed_children':list(tracked), 'cleanup_errors':cleanup_errors,
                  'forced_cleanup_observed_children':len(residual)}
        atomic_json(output/'supervisor.json', result)
    return result


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--output',type=Path,required=True)
    ap.add_argument('--wall',type=float,required=True)
    ap.add_argument('--grace',type=float,default=120.)
    ap.add_argument('command',nargs=argparse.REMAINDER)
    a=ap.parse_args(); cmd=a.command
    if cmd and cmd[0]=='--': cmd=cmd[1:]
    if not cmd or a.wall<=0 or a.grace<0: ap.error('command, positive wall and nonnegative grace required')
    result=run_supervised(cmd,a.output,a.wall,grace_seconds=a.grace)
    print('[SUPERVISOR]',json.dumps(result,ensure_ascii=False),flush=True)
    return 0 if result['status']=='PROCESS_EXITED' else 1

if __name__=='__main__':
    raise SystemExit(main())
