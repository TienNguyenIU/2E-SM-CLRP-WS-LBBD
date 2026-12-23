from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENV_NATIVE_EXE = 'CAPSTONE_D2_NATIVE_EXE'
ENV_CPLEX_BIN = 'CAPSTONE_D2_CPLEX_BIN'
ENV_BOOST_LIB = 'CAPSTONE_D2_BOOST_LIB'
NATIVE_BIN = HERE / 'native' / 'bin'
BUNDLED_NATIVE_EXE = NATIVE_BIN / 'CapstoneLBBDIPSP_20261129.exe'


def native_exe_path():
    return Path(os.environ.get(ENV_NATIVE_EXE) or BUNDLED_NATIVE_EXE)


def runtime_path():
    out = [os.environ.get(ENV_CPLEX_BIN) or str(NATIVE_BIN)]
    if os.environ.get(ENV_BOOST_LIB):
        out.append(os.environ[ENV_BOOST_LIB])
    return out


DEFAULT_EXE = native_exe_path()
DEFAULT_CFG = HERE / 'config' / 'bc_base.cfg'
RUNTIME_PATH = runtime_path()
POLICY = 'DIRECTION2_LBBD_BAPCOD_V1_CONSOLIDATED_F1_F2'
PROCESS_GRACE_SECONDS = 120.
PROCESS_GRACE_FRACTION = 0.1
_DLL_NAME_RE = re.compile(rb'[A-Za-z0-9_\-\.]+\.dll')
_SYSTEM_DLL_RE = re.compile(r'^(api-ms-win-.*|kernel32|user32|advapi32|ws2_32|shell32|ole32|'
                            r'oleaut32|gdi32|bcrypt|crypt32|rpcrt4|shlwapi|psapi|dbghelp|'
                            r'iphlpapi|secur32|winmm|version|ntdll)\.dll$', re.I)


def required_dlls(exe):
    try:
        names = {m.decode('ascii') for m in _DLL_NAME_RE.findall(Path(exe).read_bytes())}
    except OSError:
        return []
    return sorted({n for n in names if not _SYSTEM_DLL_RE.match(n)}, key=str.lower)


def linker_version(exe):
    try:
        with open(exe, 'rb') as f:
            head = f.read(4096)
        pe = int.from_bytes(head[0x3C:0x40], 'little')
        if head[pe:pe + 4] != b'PE\0\0':
            return None
        return head[pe + 26], head[pe + 27]
    except (OSError, IndexError):
        return None


def file_version(path):
    if os.name != 'nt':
        return None
    try:
        ver = ctypes.WinDLL('version')
        size_fn, info_fn, query_fn = (ver.GetFileVersionInfoSizeW, ver.GetFileVersionInfoW,
                                      ver.VerQueryValueW)
        size_fn.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]; size_fn.restype = ctypes.c_uint32
        info_fn.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        info_fn.restype = ctypes.c_int
        query_fn.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p),
                             ctypes.POINTER(ctypes.c_uint)]
        query_fn.restype = ctypes.c_int
        size = size_fn(str(path), None)
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        if not info_fn(str(path), 0, size, buf):
            return None
        ptr, n = ctypes.c_void_p(), ctypes.c_uint()
        if not query_fn(buf, '\\', ctypes.byref(ptr), ctypes.byref(n)) or n.value < 16:
            return None
        sig, _, ms, ls = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint32 * 4)).contents
        if sig != 0xFEEF04BD:  # VS_FIXEDFILEINFO signature
            return None
        return ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF
    except (OSError, AttributeError, ValueError):
        return None


def runtime_check(exe=None):
    exe = Path(exe) if exe else native_exe_path()
    folders = [exe.parent] + [Path(p) for p in runtime_path()]
    windir = Path(os.environ.get('SystemRoot', r'C:\Windows'))
    folders += [windir / 'System32'] + [Path(p) for p in os.environ.get('PATH', '').split(';') if p]
    out = {'exe': str(exe), 'search_path': [str(f) for f in runtime_path()], 'dlls': {},
           'vc_runtime': {}, 'missing': []}
    if not exe.is_file():
        out['missing'].append(f'native exe not found: {exe} (set {ENV_NATIVE_EXE} or -NativeExe)')
        return out
    built = linker_version(exe)
    if built:
        out['vc_runtime']['built_with'] = '%d.%d' % built
    vc_folders = [exe.parent, windir / 'System32'] + folders[1:]
    for name in required_dlls(exe):
        found = next((str(f) for f in folders if (f / name).is_file()), None)
        out['dlls'][name] = found
        is_vc = name.lower().startswith(('msvcp', 'vcruntime'))
        if found is None:
            hint = (f'set {ENV_CPLEX_BIN} or -CplexBin to the folder holding it'
                    if name.lower().startswith('cplex') else
                    'install the latest Visual C++ v14 Redistributable (x64)' if is_vc else
                    f'set {ENV_BOOST_LIB} or -BoostLib' if name.lower().startswith('boost') else
                    'put its folder on PATH')
            out['missing'].append(f'{name} not found ({hint})')
        elif is_vc:
            used = next(f / name for f in vc_folders if (f / name).is_file())
            have = file_version(used)
            out['vc_runtime'][name] = {'path': str(used),
                                       'version': '.'.join(map(str, have)) if have else None}
            if built and have and have[:2] < tuple(built):
                out['missing'].append(
                    f'{name} at {used} is version {".".join(map(str, have))}, older than the '
                    f'Visual C++ toolset {built[0]}.{built[1]} that built the native exe (install '
                    f'the latest Visual C++ v14 Redistributable (x64))')
    return out


def process_peak_memory(popen):
    if os.name != 'nt' or getattr(popen, '_handle', None) is None:
        return None
    try:
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
                        ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),
                        ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
                        ('QuotaPagedPoolUsage', ctypes.c_size_t),
                        ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
                        ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                        ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t)]
        c = PMC(); c.cb = ctypes.sizeof(PMC)
        fn = ctypes.WinDLL('psapi', use_last_error=True).GetProcessMemoryInfo
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        fn.restype = wintypes.BOOL
        if not fn(wintypes.HANDLE(int(popen._handle)), ctypes.byref(c), c.cb):
            return None
        return {'peak_working_set_bytes': int(c.PeakWorkingSetSize),
                'peak_private_bytes': int(c.PeakPagefileUsage)}
    except Exception:
        return None


def memory_status():
    try:
        if os.name == 'nt':
            from ctypes import wintypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [('dwLength', wintypes.DWORD), ('dwMemoryLoad', wintypes.DWORD),
                            ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                            ('ullTotalPageFile', ctypes.c_ulonglong),
                            ('ullAvailPageFile', ctypes.c_ulonglong),
                            ('ullTotalVirtual', ctypes.c_ulonglong),
                            ('ullAvailVirtual', ctypes.c_ulonglong),
                            ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]
            m = MEMORYSTATUSEX(); m.dwLength = ctypes.sizeof(m)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return None
            return {'total_bytes': int(m.ullTotalPhys), 'available_bytes': int(m.ullAvailPhys)}
        page = os.sysconf('SC_PAGE_SIZE')
        return {'total_bytes': page * os.sysconf('SC_PHYS_PAGES'),
                'available_bytes': page * os.sysconf('SC_AVPHYS_PAGES')}
    except Exception:
        return None


PRICING_ERROR_RE = re.compile(r'RCSP functor error|RCSP meta-solver error|RCSP solver error')
CERT_TOL_ABS = 1e-4
CERT_TOL_REL = 1e-7


def cert_tol(value):
    return CERT_TOL_ABS + CERT_TOL_REL * abs(float(value))


def finite_number(x):
    if isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


class NativeNotReady(RuntimeError):
    pass


@dataclass
class NativeResult:
    status: str
    lb: float | None = None        # certified lower bound (None if not certified)
    ub: float | None = None
    E1: list | None = None
    E2: list | None = None
    seconds: float = 0.
    reason: str = ''
    raw: dict = field(default_factory=dict)


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class NativeIPSP:

    def __init__(self, exe=DEFAULT_EXE, *, base_cfg=DEFAULT_CFG, cuts='both',
                 keep_dir=None, extra_cfg=None, all_e1_orders=False, failure_dir=None):
        self.exe = Path(exe).resolve()
        if not self.exe.is_file():
            raise NativeNotReady(f'NATIVE_EXE_MISSING: {self.exe}')
        self.base_cfg = Path(base_cfg).read_text(encoding='utf-8')
        self.cuts = cuts
        self.keep_dir = Path(keep_dir) if keep_dir else None
        self.failure_dir = Path(failure_dir) if failure_dir else None
        self.extra_cfg = dict(extra_cfg or {})
        env = os.environ.copy()
        env['PATH'] = ';'.join(runtime_path()) + ';' + env.get('PATH', '')
        env.pop('CAPSTONE_E1_MODE', None)
        if all_e1_orders:
            env['CAPSTONE_E1_ALL_ORDERS'] = '1'
        else:
            env.pop('CAPSTONE_E1_ALL_ORDERS', None)
        for name in ('CAPSTONE_BCP_SEED_FILE', 'CAPSTONE_BCP_SEED_INIT_MODE',
                     'CAPSTONE_BCP_SEED_ALSO_SOLUTION_API', 'CAPSTONE_DEBUG_FULL_SOLUTION_DUMP'):
            env.pop(name, None)
        self.env = env
        r = subprocess.run([str(self.exe), '--capabilities'], capture_output=True, text=True,
                           timeout=60, env=env)
        if r.returncode != 0:
            missing = runtime_check(self.exe)['missing']
            raise NativeNotReady(f'NATIVE_CAPABILITIES_FAILED (exit {r.returncode}): '
                                 + ('; '.join(missing) if missing else r.stderr[-400:]))
        caps = json.loads(r.stdout)
        need = ('fixed_dispatch_per_trip', 'initial_primal_bound_cutoff', 'e2_rcsp',
                'load_dependent_co2', 'joint_c1', 'full_a_certification_ready',
                'bcp_tree_completion_api_verified')
        missing = [k for k in need if caps.get(k) is not True]
        if missing:
            raise NativeNotReady('NATIVE_RUNTIME_NOT_READY: ' + ','.join(missing))
        if caps.get('fleet_scope') != 'UNLIMITED_E1_EXACT_ENUMERATED_PATTERNS':
            raise NativeNotReady('NATIVE_E1_MODE_NOT_EXACT_ENUMERATED')
        if cuts not in caps.get('supported_cuts', []):
            raise NativeNotReady('NATIVE_CUT_MODE_UNSUPPORTED')
        self.custom_co2 = caps.get('e2_load_cost_exact_in_pricing') is True
        if not self.custom_co2 and env.get('CAPSTONE_E2_COST_MODEL') != 'farc':
            raise NativeNotReady('NATIVE_E2_COST_NOT_EXACT_IN_PRICING')
        if self.custom_co2 and not re.search(r'^\s*RCSPuseMetaSolver\s*=\s*[12]\s*$',
                                             self.config_text(60), flags=re.M):
            raise NativeNotReady('CUSTOM_CO2_REQUIRES_RCSP_META_SOLVER')
        self.caps = caps
        self.e1_pattern_set = caps.get('e1_pattern_set', 'ALL_ORDERS')
        self.exe_sha256 = sha256_file(self.exe)
        self._children = set()
        self._children_lock = threading.Lock()
        self._closed = False

    def kill_all(self):
        with self._children_lock:
            self._closed = True
            children = list(self._children)
        for p in children:
            try:
                p.kill()
            except Exception:
                pass

    def request(self, I, t, s, open_wps, open_dps, *, cutoff=None, trip_bounds=None):
        nodes = list(I.dps) + list(I.customers)
        req = {
            'schema': 'A_JOINT_IP_SP_REQUEST_V2',
            'source_sha256': I.source_sha256, 'policy_sha256': POLICY,
            'period': int(t), 'scenario': str(s), 'cuts': self.cuts,
            'weights': {'w_C': I.w_c, 'w_E': I.w_e},
            'q1': I.q1, 'q2': I.q2, 'e1_money_rate_km': I.e1_rates[t],
            'e1_fixed_dispatch_per_trip': I.f1(t), 'e2_fixed_dispatch_per_trip': I.f2(t),
            'co2': {'a1': I.a1, 'b1': I.b1, 'a2': I.a2, 'b2': I.b2},
            'facilities': {f: {'facility_id': f, 'facility_type': 'WP' if f in I.wps else 'DP',
                               'capacity': I.cap(f), 'x': I.coords[f][0], 'y': I.coords[f][1]}
                           for f in list(I.wps) + list(I.dps)},
            'coordinates': {j: {'x': I.coords[j][0], 'y': I.coords[j][1]} for j in I.customers},
            'demands': {j: I.demand[t, s, j] for j in I.customers},
            'money2': {f'{u}|{v}': I.money2[t][u, v] for u in nodes for v in nodes if u != v},
            'open_wps': sorted(open_wps), 'open_dps': sorted(open_dps),
        }
        if cutoff is not None:
            req['cutoff_ub'] = float(cutoff)
        if trip_bounds is not None:
            g1, g2 = trip_bounds
            req['e1_trip_lower_bound'] = int(g1)
            req['e2_route_lower_bound'] = int(g2)
        return req

    def config_text(self, time_limit):
        text = self.base_cfg
        params = {'GlobalTimeLimit': max(1, int(math.ceil(time_limit)))}
        params.update(self.extra_cfg)
        for key, value in params.items():
            line = f'{key} = {value}'
            if re.search(rf'^\s*{re.escape(key)}\s*=', text, flags=re.M):
                text = re.sub(rf'^\s*{re.escape(key)}\s*=.*$', line, text, flags=re.M)
            else:
                text += ('' if text.endswith('\n') else '\n') + line + '\n'
        return text

    def solve(self, I, t, s, open_wps, open_dps, *, time_limit, cutoff=None, audit=None,
              trip_bounds=None, process_deadline=None):
        started = time.perf_counter()
        if time_limit < 1.:
            return NativeResult('UNRESOLVED', reason='NO_TIME_LEFT')
        req = self.request(I, t, s, open_wps, open_dps, cutoff=cutoff, trip_bounds=trip_bounds)
        with tempfile.TemporaryDirectory(prefix='d2_ipsp_') as tmp:
            tmp = Path(tmp)
            req_path = tmp / 'request.json'; res_path = tmp / 'response.json'
            cfg_path = tmp / 'bc.cfg'
            req_path.write_text(json.dumps(req, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            cfg_path.write_text(self.config_text(time_limit), encoding='utf-8')
            env = dict(self.env); env['CAPSTONE_BC_CFG'] = str(cfg_path)
            stdout_path = tmp / 'stdout.log'; stderr_path = tmp / 'stderr.log'
            timed_out = False
            start_error = None
            popen = None
            with stdout_path.open('wb') as stdout, stderr_path.open('wb') as stderr:
                with self._children_lock:
                    if getattr(self, '_closed', False):
                        return NativeResult('UNRESOLVED', reason='NATIVE_CLOSED')
                    if process_deadline is not None and time.monotonic() >= process_deadline:
                        return NativeResult('UNRESOLVED', reason='NO_TIME_LEFT')
                    try:
                        popen = subprocess.Popen([str(self.exe), '--request', str(req_path),
                                                  '--response', str(res_path)],
                                                 stdout=stdout, stderr=stderr, env=env, cwd=str(tmp))
                    except OSError as exc:
                        start_error = repr(exc)
                    if popen is not None:
                        self._children.add(popen)
                if popen is not None:
                    try:
                        timeout = time_limit * (1. + PROCESS_GRACE_FRACTION) + PROCESS_GRACE_SECONDS
                        if process_deadline is not None:
                            timeout = min(timeout, max(0., process_deadline - time.monotonic()))
                        popen.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        popen.kill()
                        popen.wait()
                    finally:
                        with self._children_lock:
                            self._children.discard(popen)
            memory = process_peak_memory(popen) if popen is not None else None
            failure = ('NATIVE_PROCESS_START_FAILED' if start_error is not None else
                       'NATIVE_PROCESS_TIMEOUT' if timed_out else
                       f'NO_RESPONSE_EXIT_{popen.returncode}' if popen.returncode != 0 or not res_path.is_file() else None)
            raw = None
            if failure is None:
                try:
                    raw = json.loads(res_path.read_text(encoding='utf-8'))
                    if not isinstance(raw, dict):
                        raise ValueError('expected a JSON object')
                except (OSError, ValueError) as exc:
                    failure = 'NATIVE_INVALID_RESPONSE'; start_error = repr(exc)
            def tail(path, size=4000):
                with path.open('rb') as f:
                    f.seek(max(0, path.stat().st_size - size))
                    return f.read().decode('utf-8', errors='replace')
            errors = 0
            for path in (stdout_path, stderr_path):
                with path.open('r', encoding='utf-8', errors='replace') as f:
                    errors += sum(len(PRICING_ERROR_RE.findall(line)) for line in f)
            diagnostic_reason = failure or ('RCSP_PRICING_ERROR' if errors else None)
            if raw is not None and raw.get('status') == 'UNRESOLVED':
                diagnostic_reason = diagnostic_reason or str(raw.get('reason') or 'NATIVE_UNRESOLVED')
            dest = self.keep_dir or (self.failure_dir if diagnostic_reason else None)
            if dest is not None:
                try:
                    import shutil
                    dest.mkdir(parents=True, exist_ok=True)
                    outdir = Path(tempfile.mkdtemp(prefix=f'T{t}_', dir=str(dest)))
                    for src in (req_path, cfg_path, res_path, stdout_path, stderr_path):
                        if src.exists(): shutil.copyfile(src, outdir / src.name)
                    (outdir / 'attempt.json').write_text(json.dumps({'period':t, 'scenario':s,
                        'reason':diagnostic_reason, 'returncode':popen.returncode if popen is not None else None,
                        'error':start_error}), encoding='utf-8')
                except OSError as exc:
                    print(f'[NATIVE_LOG_WRITE_WARNING] {exc!r}', flush=True)
            if failure:
                return NativeResult('UNRESOLVED', seconds=time.perf_counter() - started,
                                    reason=failure, raw={'stderr':tail(stderr_path),
                                        'stdout':tail(stdout_path), 'error':start_error,
                                        '_native_memory':memory})
        raw['_native_memory'] = memory
        seconds = time.perf_counter() - started
        raw['_pricing_errors'] = errors
        try:
            res = self._interpret(I, t, s, open_wps, open_dps, raw, seconds, audit, cutoff)
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
            return NativeResult('UNRESOLVED', seconds=seconds, reason='NATIVE_INVALID_RESPONSE',
                                raw={'error':repr(exc), '_native_memory':memory})
        if errors:
            res.reason = (res.reason + ';' if res.reason else '') + 'RCSP_PRICING_ERROR'
            if res.status in ('OPTIMAL', 'FEASIBLE_BOUND'):
                res.status = 'FEASIBLE_PRIMAL_ONLY'; res.lb = None
            elif res.status in ('PROVEN_INFEASIBLE', 'NO_BETTER_THAN_CUTOFF', 'CUTOFF_BOUND'):
                res.status = 'UNRESOLVED'; res.lb = None
        return res

    def _interpret(self, I, t, s, open_wps, open_dps, raw, seconds, audit, cutoff):
        res = NativeResult(raw.get('status', 'UNRESOLVED'), seconds=seconds, raw=raw)
        if raw.get('status') == 'UNRESOLVED' and raw.get('reason'):
            return NativeResult('UNRESOLVED', seconds=seconds, reason=str(raw['reason']), raw=raw)
        if self.custom_co2 and raw.get('status') not in (None, 'UNRESOLVED') and \
                raw.get('e2_custom_resource_active') is not True:
            return NativeResult('UNRESOLVED', seconds=seconds, reason='E2_CUSTOM_RESOURCE_INACTIVE', raw=raw)
        if raw.get('schema') != 'A_JOINT_IP_SP_RESPONSE_V2':
            return NativeResult('UNRESOLVED', seconds=seconds, reason='RESPONSE_SCHEMA', raw=raw)
        if (raw.get('source_sha256') != I.source_sha256 or int(raw.get('period', -1)) != int(t)
                or raw.get('scenario') != str(s)):
            return NativeResult('UNRESOLVED', seconds=seconds, reason='RESPONSE_PROVENANCE', raw=raw)
        if raw.get('fleet_scope') != 'UNLIMITED_E1_EXACT_ENUMERATED_PATTERNS':
            return NativeResult('UNRESOLVED', seconds=seconds, reason='RESPONSE_E1_SCOPE', raw=raw)
        status = raw.get('status')
        if status == 'PROVEN_INFEASIBLE':
            if not (raw.get('infeasibility_certificate_valid') is True and raw.get('search_completed') is True
                    and cutoff is None):
                return NativeResult('UNRESOLVED', seconds=seconds, reason='INFEASIBILITY_NOT_CERTIFIED', raw=raw)
            res.lb = math.inf
            return res
        lb_raw = finite_number(raw.get('certified_lb'))
        if status == 'NO_BETTER_THAN_CUTOFF':
            if not (raw.get('no_better_than_cutoff') is True and raw.get('search_completed') is True
                    and cutoff is not None and lb_raw is not None):
                return NativeResult('UNRESOLVED', seconds=seconds, reason='CUTOFF_NOT_CERTIFIED', raw=raw)
            c = float(cutoff)
            if lb_raw > c + cert_tol(c) or lb_raw < c - cert_tol(c):
                return NativeResult('UNRESOLVED', seconds=seconds,
                                    reason='CERTIFICATE_INCONSISTENT_CUTOFF_LB', raw=raw)
            res.lb = min(lb_raw, c)
            return res
        if status == 'CUTOFF_BOUND':
            if not (raw.get('cutoff_bound') is True and raw.get('native_lower_bound_proven') is True
                    and cutoff is not None and lb_raw is not None
                    and lb_raw <= float(cutoff) + 1e-9):
                return NativeResult('UNRESOLVED', seconds=seconds, reason='CUTOFF_BOUND_NOT_CERTIFIED', raw=raw)
            res.lb = lb_raw
            return res
        if status not in ('OPTIMAL', 'FEASIBLE_BOUND', 'FEASIBLE_PRIMAL_ONLY'):
            res.status = 'UNRESOLVED'; res.reason = raw.get('reason', status or 'UNKNOWN')
            return res
        E1 = [{'wp': r['wp'], 'path': list(r['path']),
               'deliveries': {d: float(q) for d, q in r['deliveries'].items()}} for r in raw.get('E1', [])]
        E2 = [{'dp': r['dp'], 'path': list(r['path'])} for r in raw.get('E2', [])]
        if audit is None:
            return NativeResult('UNRESOLVED', seconds=seconds, reason='NO_AUDITOR', raw=raw)
        a = audit(E1, E2)
        native_obj = finite_number(raw.get('primal_incumbent_objective'))
        if not a.get('valid') or native_obj is None or finite_number(a.get('objective')) is None:
            return NativeResult('UNRESOLVED', seconds=seconds, reason='PRIMAL_AUDIT_FAILED', raw=raw)
        ub = float(a['objective'])
        if abs(ub - native_obj) > 1e-4 + 1e-7 * abs(ub):
            return NativeResult('UNRESOLVED', seconds=seconds, reason='OBJECTIVE_AUDIT_MISMATCH', raw=raw)
        res.ub = ub; res.E1 = E1; res.E2 = E2
        if status in ('OPTIMAL', 'FEASIBLE_BOUND') and raw.get('native_lower_bound_proven') is True \
                and lb_raw is not None:
            if lb_raw > ub + cert_tol(ub):
                res.status = 'FEASIBLE_PRIMAL_ONLY'; res.lb = None
                res.reason = 'CERTIFICATE_INCONSISTENT_LB_ABOVE_AUDITED_UB'
                return res
            res.lb = min(lb_raw, ub)
        if status == 'OPTIMAL':
            proven = (raw.get('search_completed') is True
                      and raw.get('native_optimality_proven') is True)
            if not proven or res.lb is None or ub - res.lb > cert_tol(ub):
                res.status = 'FEASIBLE_BOUND' if res.lb is not None else 'FEASIBLE_PRIMAL_ONLY'
                res.reason = 'OPTIMALITY_NOT_CERTIFIED'
        return res
