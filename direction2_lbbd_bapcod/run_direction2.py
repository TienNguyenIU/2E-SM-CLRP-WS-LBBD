from __future__ import annotations

import json
import math
import os
import sys
import shutil
import tempfile
from pathlib import Path

from lbbd import outer
from lbbd.ws_runtime import source_environment
from lbbd.instance import read_instance
from lbbd.lp_parallel import LP_RAM_FRACTION, LP_WORKER_RESERVE_MB, auto_lp_workers, lp_reserve_bytes
from native_ipsp import (NativeIPSP, DEFAULT_EXE, DEFAULT_CFG, ENV_NATIVE_EXE, ENV_CPLEX_BIN,
                         ENV_BOOST_LIB, memory_status, runtime_check, runtime_path)
from backend import (NativeBCPBackend, BACKEND_NAME, NATIVE_E1_PATTERN_LIMIT, RAM_FRACTION,
                     auto_e1_pattern_limit, auto_native_workers)

MASTER_THREADS_CAP = 16


def auto_master_threads(threads, cpus):
    return max(int(threads), min(MASTER_THREADS_CAP, max(1, int(cpus) - 2)))


def shared_budget(cpus, master_threads, lp_workers, native_workers, ram, lp_reserve, capacity):
    solver_cores = max(1, cpus - 2)          # 2 for the main process and the OS
    warnings = []
    if lp_workers > solver_cores:
        warnings.append(f'{lp_workers} LP workers > {solver_cores} cores for solvers')
    if native_workers > solver_cores:
        warnings.append(f'{native_workers} native workers > {solver_cores} cores for solvers')
    if master_threads > cpus:
        warnings.append(f'Master threads {master_threads} > {cpus} logical cores')
    gb = (lambda b: None if b is None else round(b / 2**30, 2))
    available = ram['available_bytes'] if ram else None
    if available is not None and capacity is not None and lp_reserve + capacity > available:
        warnings.append('LP workers reserve + native memory capacity > RAM available at start')
    return {'logical_cpus': cpus, 'cores_for_solvers': solver_cores,
            'master_gurobi_threads': master_threads,
            'lp_stage_worker_processes': lp_workers,
            'ip_stage_native_processes': native_workers,
            'peak_cores_by_phase': max(master_threads, lp_workers, native_workers),
            'peak_cores_if_a_v4_prefetch_overlaps': max(master_threads, lp_workers) + native_workers,
            'ram_available_gb_at_start': gb(available),
            'ram_lp_workers_reserve_gb': gb(lp_reserve),
            'ram_native_capacity_gb': gb(capacity),
            'ram_headroom_gb': (gb(available - lp_reserve - capacity)
                                if available is not None and capacity is not None else None),
            'warnings': warnings}


def build_parser():
    p = outer.parser()
    p.set_defaults(lp_workers=0, master_threads=0)
    for action in p._actions:
        if action.dest == 'lp_workers':
            action.help = ('Worker processes for the LP-SPs of an iteration, each (t, s) pinned to one; '
                           f'0 = auto: min(T*S, logical cores - 2, {LP_RAM_FRACTION:g} x RAM available / '
                           f'{LP_WORKER_RESERVE_MB:g} MB); 1 = in the main process')
        elif action.dest == 'master_threads':
            action.help = ('Gurobi threads of the Master; 0 = auto: max(--threads, '
                           f'min({MASTER_THREADS_CAP}, logical cores - 2))')
    p.add_argument('--check', action='store_true',
                   help='Print the resolved settings and the preflight (exe, DLLs, gurobipy, licence), '
                        'then exit without solving or writing files')
    p.add_argument('--license-file', type=Path, default=None,
                   help='Gurobi licence file (sets GRB_LICENSE_FILE; default: Gurobi search)')
    g = p.add_argument_group('BaPCod native IP-SP')
    g.add_argument('--native-exe', type=Path, default=DEFAULT_EXE,
                   help=f'BaPCod runtime exe (default: environment variable {ENV_NATIVE_EXE}, '
                        'else native\\bin of this folder)')
    g.add_argument('--native-cplex-bin', type=Path, default=None,
                   help=f'Folder holding cplex2220.dll (sets {ENV_CPLEX_BIN}; default: that '
                        'variable, else native\\bin of this folder)')
    g.add_argument('--native-boost-lib', type=Path, default=None,
                   help=f'Boost DLL folder (sets {ENV_BOOST_LIB}; the exe links Boost statically: not needed)')
    g.add_argument('--native-cfg', type=Path, default=DEFAULT_CFG)
    g.add_argument('--native-cuts', choices=('off', 'rcc', 'rank1', 'both'), default='both')
    g.add_argument('--native-workers', type=int, default=0,
                   help='Parallel native processes; 0 = auto: min(T*S, logical cores - 2). '
                        '> 1 prefetches the other (t, s) IP-SPs of the current design')
    g.add_argument('--native-keep-dir', type=Path, default=None,
                   help='Keep request/config/response/logs of every native solve here')
    g.add_argument('--native-param', action='append', default=[], metavar='KEY=VALUE',
                   help='Extra BaPCod parameter (repeatable), e.g. RCSPrankOneCutsMaxNumRows=3')
    g.add_argument('--native-memory-gb', type=float, default=0.,
                   help=f'RAM the parallel native solves may use together (GB); 0 = auto: '
                        f'{RAM_FRACTION:g} x the RAM available at start')
    g.add_argument('--native-e1-pattern-limit', type=int, default=0,
                   help='Designs with more native E1 patterns (orders not dominated under '
                        'bounded load) than this are not solved (UNRESOLVED, no cut); 0 = auto '
                        f'from the native memory (never below {NATIVE_E1_PATTERN_LIMIT})')
    return p


def validate(a):
    if min(a.wall, a.gap, a.threads, a.mp_wall, a.pricing_wall, a.lp_wall,
           a.max_cg_steps, a.iterations) <= 0:
        raise SystemExit('positive parameters required')
    if a.sp_wall is not None and not (math.isfinite(a.sp_wall) and a.sp_wall > 0):
        raise SystemExit('--sp-wall must be positive (omit it for the automatic budget)')
    if not math.isfinite(a.elastic_penalty) or a.elastic_penalty <= 0:
        raise SystemExit('Elastic penalty must be positive')
    if a.e1_enumeration_limit < 0:
        raise SystemExit('--e1-enumeration-limit must be >= 0')
    if a.native_workers < 0 or a.native_e1_pattern_limit < 0 or not (a.native_memory_gb >= 0):
        raise SystemExit('--native-workers, --native-e1-pattern-limit and --native-memory-gb '
                         'must be >= 0 (0 = auto)')
    if a.lp_workers < 0 or a.master_threads < 0:
        raise SystemExit('--lp-workers and --master-threads must be >= 0 (0 = auto)')
    params = {}
    for item in a.native_param:
        if '=' not in item:
            raise SystemExit(f'--native-param expects KEY=VALUE, got {item!r}')
        k, v = item.split('=', 1)
        params[k.strip()] = v.strip()
    return params


def resolve_resources(a, I, ram=None, cpus=None):
    ram = memory_status() if ram is None else ram
    cpus = int(cpus or os.cpu_count() or 2)
    pairs = len(I.periods) * len(I.scenarios)
    lp_workers = a.lp_workers or auto_lp_workers(pairs, cpus, ram['available_bytes'] if ram else None)
    lp_reserve = lp_reserve_bytes(lp_workers)
    if a.native_memory_gb:
        capacity = a.native_memory_gb * 2**30; cap_source = '--native-memory-gb'
    elif ram is not None:
        capacity = RAM_FRACTION * max(0., ram['available_bytes'] - lp_reserve)
        cap_source = (f'auto: {RAM_FRACTION:g} x (RAM available at start - '
                      f'{LP_WORKER_RESERVE_MB:g} MB per LP worker)')
    else:
        capacity = None; cap_source = 'RAM unknown: no memory gate'
    native_workers = a.native_workers or auto_native_workers(pairs, cpus)
    master_threads = a.master_threads or auto_master_threads(a.threads, cpus)
    if a.native_e1_pattern_limit:
        limit = a.native_e1_pattern_limit; limit_source = '--native-e1-pattern-limit'
    else:
        limit = auto_e1_pattern_limit(capacity, len(I.dps))
        limit_source = (f'auto: most E1 patterns whose estimated solve (all {len(I.dps)} DPs open) '
                        f'fits in the native memory, floor {NATIVE_E1_PATTERN_LIMIT}')
    gb = (lambda b: None if b is None else round(b / 2**30, 2))
    return {'logical_cpus': cpus, 'period_scenario_pairs': pairs,
            'ram_total_gb': gb(ram['total_bytes']) if ram else None,
            'ram_available_gb_at_start': gb(ram['available_bytes']) if ram else None,
            'native_workers': native_workers,
            'native_workers_source': ('--native-workers' if a.native_workers else
                                      'auto: min(T*S, logical cores - 2)'),
            'lp_workers': lp_workers,
            'lp_workers_source': ('--lp-workers' if a.lp_workers else
                                  f'auto: min(T*S, logical cores - 2, {LP_RAM_FRACTION:g} x RAM '
                                  f'available / {LP_WORKER_RESERVE_MB:g} MB)'),
            'lp_workers_reserve_gb': gb(lp_reserve),
            'master_threads': master_threads,
            'master_threads_source': ('--master-threads' if a.master_threads else
                                      f'auto: max(--threads, min({MASTER_THREADS_CAP}, '
                                      'logical cores - 2))'),
            'shared_budget': shared_budget(cpus, master_threads, lp_workers, native_workers,
                                           ram, lp_reserve, capacity),
            'native_memory_capacity_bytes': capacity, 'native_memory_capacity_gb': gb(capacity),
            'native_memory_capacity_source': cap_source,
            'native_e1_pattern_limit': int(limit), 'native_e1_pattern_limit_source': limit_source,
            'ip_sp_wall_base': a.sp_wall if a.sp_wall is not None else outer.auto_sp_wall(a.wall),
            'ip_sp_wall_source': '--sp-wall' if a.sp_wall is not None else 'auto clamp(wall/86.4, 900, 3000)'}


def preflight(a, need_licence):
    missing = []
    native = runtime_check(a.native_exe)
    missing += native['missing']
    if not Path(a.native_cfg).is_file():
        missing.append(f'BaPCod config not found: {a.native_cfg}')
    if not Path(a.data).is_file():
        missing.append(f'instance not found: {a.data}')
    if a.license_file is not None and not Path(a.license_file).is_file():
        missing.append(f'Gurobi licence file not found: {a.license_file}')
    gurobi = {'python': sys.executable}
    for mod in ('numpy', 'gurobipy', 'psutil'):
        try:
            __import__(mod)
        except Exception as exc:
            missing.append(f'{mod} not importable by {sys.executable}: {exc} '
                           f'(pip install -r requirements.txt in that venv)')
    if need_licence and 'gurobipy' in sys.modules:
        import gurobipy as gp
        gurobi['version'] = '.'.join(map(str, gp.gurobi.version()))
        gurobi['license_file'] = os.environ.get('GRB_LICENSE_FILE', 'Gurobi default search')
        try:
            env = gp.Env(empty=True); env.setParam('OutputFlag', 0); env.start(); env.dispose()
            gurobi['licence'] = 'OK'
        except Exception as exc:
            missing.append(f'Gurobi licence not usable ({gurobi["license_file"]}): {exc}')
    return {'missing': missing, 'native': native, 'gurobi': gurobi,
            'native_search_path': runtime_path()}


def apply_paths(a):
    for value, name in ((a.license_file, 'GRB_LICENSE_FILE'), (a.native_cplex_bin, ENV_CPLEX_BIN),
                        (a.native_boost_lib, ENV_BOOST_LIB)):
        if value is not None:
            os.environ[name] = str(Path(value).resolve())


def main(argv=None):
    a = build_parser().parse_args(argv)
    extra = validate(a)
    apply_paths(a)
    check = preflight(a, need_licence=a.solve or a.check)
    if a.check and not check['missing']:
        try:
            probe = NativeIPSP(a.native_exe, base_cfg=a.native_cfg, cuts=a.native_cuts, extra_cfg=extra)
            check['native_capabilities'] = probe.caps
            probe.kill_all()
        except Exception as exc:
            check['missing'].append(f'Native capabilities check failed: {exc}')
    if a.check or check['missing']:
        I = read_instance(a.data) if Path(a.data).is_file() else None
        report = {'ready': not check['missing'], 'missing': check['missing'],
                  'data': str(a.data), 'time_limit_seconds': a.wall, 'target_gap': a.gap,
                  **(resolve_resources(a, I) if I is not None else {}),
                  'native_exe': check['native']['exe'], 'native_dlls': check['native']['dlls'],
                  'native_vc_runtime': check['native'].get('vc_runtime'),
                  'gurobi': check['gurobi'],
                  'native_capabilities': check.get('native_capabilities'),
                  'temp_disk_free_gb': round(shutil.disk_usage(tempfile.gettempdir()).free/2**30,2)}
        report.pop('native_memory_capacity_bytes', None)
        print('[PREFLIGHT] ' + json.dumps(report, indent=2, ensure_ascii=False), flush=True)
        if check['missing']:
            raise SystemExit('[PREFLIGHT_FAILED] missing: ' + '; '.join(check['missing']))
        return report
    I = read_instance(a.data)
    res = resolve_resources(a, I)
    for w in res['shared_budget']['warnings']:
        print(f'[RESOURCES_WARNING] {w} (explicit flags are kept)', flush=True)
    a.lp_workers = res['lp_workers']; a.master_threads = res['master_threads']
    for var in ('OPENBLAS_NUM_THREADS','OMP_NUM_THREADS','MKL_NUM_THREADS'):
        os.environ[var] = '1'
    native = NativeIPSP(a.native_exe, base_cfg=a.native_cfg, cuts=a.native_cuts,
                        keep_dir=a.native_keep_dir, extra_cfg=extra,
                        failure_dir=a.output/'native_failures' if a.solve else None)
    backend = NativeBCPBackend(native, workers=res['native_workers'],
                               e1_pattern_limit=res['native_e1_pattern_limit'],
                               memory_capacity=res['native_memory_capacity_bytes'])
    res.pop('native_memory_capacity_bytes')
    d2 = {'ip_sp_backend': BACKEND_NAME,
          'ip_sp_fallback': 'NONE: E1 patterns above the limit or native failure -> UNRESOLVED (no cut)',
          'native_exe': str(native.exe), 'native_exe_sha256': native.exe_sha256,
          'native_cfg': str(a.native_cfg), 'native_cfg_text': native.config_text(res['ip_sp_wall_base']),
          'native_cuts': a.native_cuts, 'native_e2_cost_model': native.caps.get('e2_cost_model'),
          'native_extra_params': extra, 'native_trip_floors': True,
          'native_search_path': check['native_search_path'],
          'environment': source_environment(Path(__file__).resolve().parent),
          'expected_input_hash': I.source_sha256,
          'lp_fallback_gurobi_threads_per_worker': a.threads,
          'resource_limits_note': 'Estimated memory admission and nominal worker counts; not OS hard caps. Native prefetch can overlap other phases.',
          'machine_resources': res, **backend.resources()}
    try:
        result = outer.run(a, backend, manifest_extra=d2)
    finally:
        backend.close()
        try:
            if (a.solve and getattr(a, '_run_claimed', False)) or (not a.solve and not (a.output/'run_started.json').exists()):
                outer._write_text_atomic(a.output / 'direction2_backend.json',
                                         json.dumps({**d2, 'stats': backend.stats}, indent=2, default=str))
        except Exception as exc:  # reporting must not hide a solver exception
            print(f'[DIRECTION2_REPORT_WRITE_FAILED] {exc!r}', flush=True)
    return result


if __name__ == '__main__':
    main()
