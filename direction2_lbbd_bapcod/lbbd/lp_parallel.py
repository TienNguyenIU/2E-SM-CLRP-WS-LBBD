from __future__ import annotations

import copy
import multiprocessing
import os
import time
from concurrent.futures import ProcessPoolExecutor, wait

from .heuristics import greedy_initial_routes
from .routes import initial_routes

SETTING_KEYS = ('threads', 'elastic_penalty', 'lp_incremental', 'heuristic_pricing',
                'heuristic_arc_k', 'e1_enumeration_limit', 'initial_greedy', 'lp_route_cache')

LP_WORKER_RESERVE_MB = 150.
LP_RAM_FRACTION = 0.5     # at most this share of the RAM available at start


def lp_settings(args):
    return {k: getattr(args, k) for k in SETTING_KEYS}


def auto_lp_workers(pairs, cpus, available_bytes=None):
    n = max(1, min(int(pairs), int(cpus) - 2))
    if available_bytes is not None:
        n = min(n, max(1, int(LP_RAM_FRACTION * available_bytes / (LP_WORKER_RESERVE_MB * 2**20))))
    return n


def lp_reserve_bytes(workers):
    return LP_WORKER_RESERVE_MB * 2**20 * workers if workers > 1 else 0.


def assign_pairs(pairs, workers):
    n = max(1, min(int(workers), len(pairs)))
    return {pair: i % n for i, pair in enumerate(pairs)}, n


def peak_memory_mb():
    try:
        if os.name == 'nt':
            import ctypes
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
            current = ctypes.WinDLL('kernel32').GetCurrentProcess
            current.restype = wintypes.HANDLE
            fn = ctypes.WinDLL('psapi').GetProcessMemoryInfo
            fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
            fn.restype = wintypes.BOOL
            if not fn(current(), ctypes.byref(c), c.cb):
                return None, None
            return round(c.PeakPagefileUsage / 2**20, 1), round(c.PeakWorkingSetSize / 2**20, 1)
        import resource
        rss = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024., 1)   # KB on Linux
        return None, rss
    except Exception:
        return None, None


def _stats_snapshot():
    from . import pricing
    return copy.deepcopy(pricing.PRICING_STATS)


def stats_delta(before, after):
    out = {}
    for k, v in after.items():
        b = before.get(k)
        if isinstance(v, dict):
            d = stats_delta(b if isinstance(b, dict) else {}, v)
            if d:
                out[k] = d
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            diff = v - (b if isinstance(b, (int, float)) and not isinstance(b, bool) else 0)
            if diff or k not in before:   # a new key is kept even at 0 (same keys as one process)
                out[k] = diff
    return out


def stats_add(target, delta):
    for k, v in delta.items():
        if isinstance(v, dict):
            stats_add(target.setdefault(k, {}), v)
        else:
            target[k] = target.get(k, 0) + v


class LPStageState:

    def __init__(self, I, settings):
        self.I = I
        self.settings = dict(settings)
        self.route_pools = {}   # (t, s) -> {route key: E2Route}
        self.e1_pools = {}      # t -> {(wp, stops): E1Pattern}, insertion order = merge order

    def merge_e1(self, t, items):
        pool = self.e1_pools.setdefault(t, {})
        for key, pattern in items:
            pool.setdefault(key, pattern)

    def solve(self, task, global_deadline):
        from . import outer  # late import: outer imports this module
        left = global_deadline - time.monotonic()
        if left <= 2.:
            return None
        I = self.I; cfg = self.settings
        t, s = task['t'], task['s']
        budget = min(task['budget'], left - 1.)
        pool = None; pool_hit = False
        if cfg['lp_route_cache']:
            if (t, s) in self.route_pools:
                pool_hit = True
            else:
                fresh = initial_routes(I, t, s, I.dps)
                if cfg['initial_greedy']:
                    # Accelerator: greedy/savings starting columns.
                    fresh.update(greedy_initial_routes(I, t, s, I.dps))
                self.route_pools[(t, s)] = fresh
            pool = self.route_pools[(t, s)]
        snap = self.e1_pools.setdefault(t, {})
        work = dict(snap)   # this call's copy: what it adds is merged after the stage
        rec = outer.exact_lp_cg(
            I, t, s, task['state'], deadline=time.monotonic() + budget,
            threads=cfg['threads'], pricing_wall=task['pricing_wall'],
            elastic_penalty=cfg['elastic_penalty'], max_steps=task['max_steps'],
            reuse_pool=pool, incremental=cfg['lp_incremental'],
            strengthened_counts=True,   # V2: always on
            heuristic_pricing=cfg['heuristic_pricing'], heuristic_arc_k=cfg['heuristic_arc_k'],
            e1_enumeration_limit=cfg['e1_enumeration_limit'], e1_reuse_pool=work,
            rmp_wall=task['rmp_wall'])
        added = [(k, p) for k, p in work.items() if k not in snap]
        return {'rec': rec, 'pool_hit': pool_hit, 'budget_seconds': budget, 'e1_added': added}

    def solve_all(self, tasks, global_deadline):
        return {(task['t'], task['s']): self.solve(task, global_deadline) for task in tasks}


_STATE = None


def _worker_init(data_path, sha256, settings, pricing_engine, pricing_max_columns):
    global _STATE
    for var in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
        os.environ.setdefault(var, '1')
    from . import pricing
    from .instance import read_instance
    pricing.PRICING_ENGINE = pricing_engine
    pricing.PRICING_MAX_COLUMNS = int(pricing_max_columns)
    I = read_instance(data_path)
    if sha256 is not None and I.source_sha256 != sha256:
        raise RuntimeError(f'instance changed on disk since the run started: {data_path}')
    _STATE = LPStageState(I, settings)


def _worker_ping():
    return os.getpid()


def _worker_batch(sync, tasks, global_deadline_wall):
    for t, items in sync.items():
        _STATE.merge_e1(t, items)
    deadline = time.monotonic() + (global_deadline_wall - time.time())
    out = []
    for task in tasks:
        before = _stats_snapshot()
        res = _STATE.solve(task, deadline)
        if res is not None:
            res['pricing_stats'] = stats_delta(before, _stats_snapshot())
        out.append(((task['t'], task['s']), res))
    private, working_set = peak_memory_mb()
    return {'results': out, 'peak_private_mb': private, 'peak_working_set_mb': working_set}


class LPWorkerPool:

    def __init__(self, data_path, sha256, settings, pairs, workers, pricing_engine,
                 pricing_max_columns):
        self.owner, self.n = assign_pairs(list(pairs), workers)
        ctx = multiprocessing.get_context('spawn')
        args = (str(data_path), sha256, dict(settings), pricing_engine, int(pricing_max_columns))
        self._executors = [ProcessPoolExecutor(max_workers=1, mp_context=ctx,
                                               initializer=_worker_init, initargs=args)
                           for _ in range(self.n)]
        self._sent = [dict() for _ in range(self.n)]   # slot -> {t: canonical E1 entries sent}
        self.peak_private_mb = [None] * self.n          # per worker, telemetry only
        self.peak_working_set_mb = [None] * self.n
        try:
            self.pids = [f.result() for f in [ex.submit(_worker_ping) for ex in self._executors]]
        except BaseException:
            self.close()
            raise

    def solve_all(self, tasks, canonical_e1, global_deadline):
        by_slot = {}
        for task in tasks:
            by_slot.setdefault(self.owner[(task['t'], task['s'])], []).append(task)
        wall_deadline = time.time() + (global_deadline - time.monotonic())
        futures = []
        for slot, batch in sorted(by_slot.items()):
            sync = {}
            for t in dict.fromkeys(task['t'] for task in batch):
                items = list(canonical_e1.get(t, {}).items())
                start = self._sent[slot].get(t, 0)
                if len(items) > start:
                    sync[t] = items[start:]
                self._sent[slot][t] = len(items)
            futures.append((slot, self._executors[slot].submit(_worker_batch, sync, batch, wall_deadline)))
        out = {}
        completed, _ = wait([fut for _, fut in futures],
                            timeout=max(0., global_deadline - time.monotonic()))
        for slot, fut in futures:
            if fut not in completed:
                fut.cancel()
                continue
            done = fut.result()   # a worker exception ends the run (as in one process)
            for pair, res in done['results']:
                out[pair] = res
            for name in ('peak_private_mb', 'peak_working_set_mb'):
                peak = done.get(name); seen = getattr(self, name)
                if peak is not None:
                    seen[slot] = max(peak, seen[slot] or 0.)
        return out

    def close(self, grace_seconds=10.):
        procs = [p for ex in self._executors
                 for p in list((getattr(ex, '_processes', None) or {}).values())]
        for ex in self._executors:
            ex.shutdown(wait=False, cancel_futures=True)
        until = time.monotonic() + grace_seconds
        for p in procs:
            p.join(timeout=max(0., until - time.monotonic()))
            if p.is_alive():
                p.terminate()
        for ex in self._executors:
            try:
                ex.shutdown(wait=True)
            except Exception:
                pass
