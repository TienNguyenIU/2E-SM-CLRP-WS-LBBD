from __future__ import annotations

import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

from lbbd.e1_dominance import complete_universe, count_kept_patterns
from lbbd.instance import audit_sp
from lbbd.ipsp_result import BCPResult
from lbbd.route_bounds import route_lower_bounds

from native_ipsp import NativeResult, cert_tol, finite_number, memory_status

BACKEND_NAME = 'BAPCOD_NATIVE_BCP'
CERTIFIED_COMPLETE = ('OPTIMAL', 'NO_BETTER_THAN_CUTOFF', 'PROVEN_INFEASIBLE')
NONDOMINATED_E1 = 'NONDOMINATED_ORDERS_BOUNDED_LOAD'
NATIVE_E1_PATTERN_LIMIT = 50_000
NATIVE_MEM_BASE_MB = 30.
NATIVE_MEM_PER_DP_MB = 150.
NATIVE_MEM_PER_KPATTERN_MB = 30.
NATIVE_MEM_SAFETY = 1.5        # margin on the model (trees, cuts and columns vary)
RAM_FRACTION = 0.8             # of the RAM available at start, for native solves
NOT_A_BUDGET_REASONS = ('E1_UNIVERSE_ABOVE_NATIVE_LIMIT', 'E1_PATTERN_COUNT_MISMATCH',
                        'CERTIFICATE_INCONSISTENT',
                        'PRIMAL_AUDIT_FAILED', 'OBJECTIVE_AUDIT_MISMATCH', 'RESPONSE_',
                        'E2_CUSTOM_RESOURCE', 'NO_AUDITOR', 'REQUEST_REJECTED',
                        'E1_ROUTE_MASTER_BUILD_FAILED', 'NATIVE_SOLVER_EXCEPTION',
                        'NO_RESPONSE_EXIT_', 'NATIVE_MEMORY_ESTIMATE_EXCEEDS_CAPACITY',
                        'NATIVE_INVALID_RESPONSE', 'NATIVE_PROCESS_START_FAILED')


def more_budget_can_help(reason):
    parts = [p.strip() for p in str(reason or '').split(';') if p.strip()]
    return not any(p.startswith(NOT_A_BUDGET_REASONS) for p in parts)


def native_memory_mb(e1_patterns, n_dps):
    return (NATIVE_MEM_BASE_MB + NATIVE_MEM_PER_DP_MB * n_dps
            + NATIVE_MEM_PER_KPATTERN_MB * e1_patterns / 1000.)


def auto_e1_pattern_limit(capacity_bytes, n_dps):
    if capacity_bytes is None or not math.isfinite(capacity_bytes):
        return NATIVE_E1_PATTERN_LIMIT
    room_mb = capacity_bytes / 2**20 / NATIVE_MEM_SAFETY - native_memory_mb(0, n_dps)
    return max(NATIVE_E1_PATTERN_LIMIT, int(1000. * room_mb / NATIVE_MEM_PER_KPATTERN_MB))


def auto_native_workers(pairs, cpus=None):
    cpus = int(cpus or os.cpu_count() or 2)
    return max(1, min(int(pairs), cpus - 2))


def native_memory_capacity(fraction=RAM_FRACTION):
    m = memory_status()
    return None if m is None else fraction * m['available_bytes']


class _MemoryGate:

    def __init__(self, capacity, max_running=None):
        self.max_running = max_running
        self.capacity = math.inf if capacity is None else float(capacity)
        self.reserved = 0.; self.running = 0; self.priority_waiting = 0; self.closed = False
        self.warm = False
        self.waits = 0; self.wait_seconds = 0.; self.peak_reserved = 0.; self.peak_running = 0
        self._cv = threading.Condition()

    def mark_warm(self):
        with self._cv:
            if not self.warm:
                self.warm = True
                self._cv.notify_all()

    def acquire(self, need, deadline=None, priority=False):
        return self.reserve(lambda: need, deadline, priority) is not None

    def reserve(self, estimate, deadline=None, priority=False):
        with self._cv:
            started = time.monotonic(); waited = False
            if priority:
                self.priority_waiting += 1
            try:
                while True:
                    need = estimate()
                    if (self.closed or not math.isfinite(need) or need < 0 or need > self.capacity
                            or (deadline is not None and time.monotonic() >= deadline)):
                        return None
                    if (self.reserved + need <= self.capacity
                            and (self.max_running is None or self.running < self.max_running)
                            and not (self.running > 0 and not priority and (self.priority_waiting > 0 or not self.warm))):
                        break
                    left = None if deadline is None else deadline - time.monotonic()
                    waited = True
                    self._cv.wait(timeout=left)
                if waited:
                    self.waits += 1; self.wait_seconds += time.monotonic() - started
                self.reserved += need; self.running += 1
                self.peak_reserved = max(self.peak_reserved, self.reserved)
                self.peak_running = max(self.peak_running, self.running)
                return need
            finally:
                if priority:
                    self.priority_waiting -= 1
                    self._cv.notify_all()

    def release(self, need):
        with self._cv:
            self.reserved -= need; self.running -= 1
            self._cv.notify_all()

    def close(self):
        with self._cv:
            self.closed = True
            self._cv.notify_all()


def _open_lists(I, state):
    return ([w for w in I.wps if state[w]], [d for d in I.dps if state[d]])


def _state_key(I, state):
    return tuple(int(state[f]) for f in list(I.wps) + list(I.dps))


def _cache_key(I, t, s, state):
    return (getattr(I, 'source_sha256', None), t, s, _state_key(I, state))


class NativeBCPBackend:

    def __init__(self, native, *, workers=1, e1_pattern_limit=NATIVE_E1_PATTERN_LIMIT, log=print,
                 memory_capacity='auto'):
        self.native = native
        self.workers = max(1, int(workers))
        self.prefetch = self.workers > 1
        self.e1_pattern_limit = int(e1_pattern_limit)
        self.e1_pattern_set = getattr(native, 'e1_pattern_set', 'ALL_ORDERS')
        self.log = log
        if memory_capacity == 'auto':
            memory_capacity = native_memory_capacity()
        self.memory_capacity = memory_capacity
        self._gate = _MemoryGate(memory_capacity, max_running=self.workers)
        self._mem_scale = 1.     # largest observed peak / model ratio so far
        self._closing = False
        self._pool = ThreadPoolExecutor(max_workers=self.workers) if self.workers > 1 else None
        self._lock = threading.Lock()
        self._done = {}      # (t, s, key) -> NativeResult of a certified-complete solve
        self._running = {}   # (t, s, key) -> (Future, wall) of a prefetch (no cutoff)
        self._bounds = {}    # (t, s, key) -> route_lower_bounds dict
        self._partial = {}   # (t, s, key) -> {'lb': float|None, 'ub': float, 'E1', 'E2'}
        self._design = None  # latest Master design {t: {facility: 0/1}} (prefetch only)
        self._walls = {}     # (t, s) -> adaptive native wall of the outer loop (prefetch)
        self._global_deadline = None   # time.monotonic() deadline of the run (prefetch)
        self.stats = {'calls': 0, 'native_solves': 0, 'native_seconds': 0., 'cache_hits': 0,
                      'prefetch_submitted': 0, 'prefetch_used': 0, 'early_accepts': 0,
                      'cutoff_solves': 0, 'cutoff_proofs': 0, 'structural_infeasible': 0,
                      'unresolved': 0, 'unresolved_reasons': {}, 'unresolved_not_a_budget': 0,
                      'pricing_errors': 0, 'certificate_inconsistencies': 0,
                      'e1_pattern_set': self.e1_pattern_set, 'e1_count_mismatches': 0,
                      'memory': {'capacity_gb': self._gb(memory_capacity),
                                 'model_mb': (f'{NATIVE_MEM_BASE_MB:g} + {NATIVE_MEM_PER_DP_MB:g} * open DPs + '
                                              f'{NATIVE_MEM_PER_KPATTERN_MB:g} * E1 patterns / 1000'),
                                 'safety': NATIVE_MEM_SAFETY, 'scale': 1.,
                                 'peak_private_mb_max': None, 'peak_e1_patterns': None,
                                 'largest_e1_universe_solved': 0, 'gate_waits': 0,
                                 'gate_wait_seconds': 0., 'peak_reserved_gb': 0.,
                                 'peak_parallel_solves': 0}}

    @staticmethod
    def _gb(nbytes):
        return None if nbytes is None or not math.isfinite(nbytes) else round(nbytes / 2**30, 2)

    def resources(self):
        return {'native_workers': self.workers, 'native_prefetch': self.prefetch,
                'native_e1_pattern_limit': self.e1_pattern_limit,
                'native_e1_pattern_set': self.e1_pattern_set,
                'native_memory_capacity_gb': self._gb(self.memory_capacity),
                'native_memory_model_mb': self.stats['memory']['model_mb'],
                'native_memory_safety': NATIVE_MEM_SAFETY, 'ram_fraction': RAM_FRACTION}

    def _inconsistent(self, what):
        self.stats['certificate_inconsistencies'] += 1
        self.log(f'[NativeBCPBackend] WARNING certificate inconsistency: {what}')

    def _count_unresolved(self, reason):
        self.stats['unresolved'] += 1
        key = str(reason or 'UNKNOWN').split(':', 1)[0].strip() or 'UNKNOWN'
        reasons = self.stats['unresolved_reasons']
        reasons[key] = reasons.get(key, 0) + 1
        if not more_budget_can_help(reason):
            self.stats['unresolved_not_a_budget'] += 1

    def close(self):
        self._closing = True
        self._gate.close()
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
        kill = getattr(self.native, 'kill_all', None)
        if kill is not None:
            kill()
        if self._pool is not None:
            self._pool.shutdown(wait=True)

    def _trip_bounds(self, I, t, s, state, seconds):
        k = _cache_key(I, t, s, state)
        if k not in self._bounds:
            self._bounds[k] = route_lower_bounds(I, t, s, state, threads=1, seconds=seconds)
        return self._bounds[k]

    def _audit(self, I, t, s, state, plan):
        wps, dps = _open_lists(I, state)
        return audit_sp(I, t, s, wps, dps, plan['E1'], plan['E2'])

    def _memory_need(self, patterns, n_dps):
        return native_memory_mb(patterns, n_dps) * NATIVE_MEM_SAFETY * self._mem_scale * 2**20

    def _observe_memory(self, res, patterns, n_dps):
        mem = (getattr(res, 'raw', None) or {}).get('_native_memory') or {}
        mstats = self.stats['memory']
        peak = mem.get('peak_private_bytes')
        if peak:
            peak_mb = peak / 2**20
            self._mem_scale = max(self._mem_scale, peak_mb / native_memory_mb(patterns, n_dps))
            mstats['scale'] = round(self._mem_scale, 3)
            if mstats['peak_private_mb_max'] is None or peak_mb > mstats['peak_private_mb_max']:
                mstats['peak_private_mb_max'] = round(peak_mb, 1); mstats['peak_e1_patterns'] = patterns
        if res.status in CERTIFIED_COMPLETE:
            mstats['largest_e1_universe_solved'] = max(mstats['largest_e1_universe_solved'], patterns)
        g = self._gate
        mstats.update(gate_waits=g.waits, gate_wait_seconds=round(g.wait_seconds, 1),
                      peak_reserved_gb=self._gb(g.peak_reserved), peak_parallel_solves=g.peak_running)

    def _solve(self, I, t, s, state, *, deadline=None, wall=None, cutoff=None, priority=True):
        if wall is not None:
            deadline = time.monotonic() + wall
            if self._global_deadline is not None:
                deadline = min(deadline, self._global_deadline)
        wps, dps = _open_lists(I, state)
        rb = self._bounds.get(_cache_key(I, t, s, state))
        tb = (rb['Gamma1'], rb['Gamma2']) if rb is not None else None
        patterns = self.e1_patterns(I, t, wps, dps)
        estimate = lambda: self._memory_need(patterns, len(dps))
        need = None if self._closing else self._gate.reserve(estimate, deadline - 2.5, priority=priority)
        if need is None:
            if self._closing:
                reason = 'BACKEND_CLOSED'
            elif estimate() > self._gate.capacity:
                reason = 'NATIVE_MEMORY_ESTIMATE_EXCEEDS_CAPACITY'
            else:
                reason = 'NO_TIME_LEFT_WAITING_FOR_MEMORY'
            return NativeResult('UNRESOLVED', reason=reason,
                                raw={'estimated_memory_bytes': estimate(),
                                     'capacity_bytes': self.memory_capacity})
        tick = time.perf_counter()
        try:
            res = self.native.solve(I, t, s, wps, dps, time_limit=deadline - time.monotonic() - 1.5,
                                    cutoff=cutoff, trip_bounds=tb,
                                    process_deadline=self._global_deadline if self._global_deadline is not None else deadline,
                                    audit=lambda E1, E2: audit_sp(I, t, s, wps, dps, E1, E2))
            with self._lock:
                self._observe_memory(res, patterns, len(dps))
            self._gate.mark_warm()
        finally:
            self._gate.release(need)
        built = finite_number((res.raw or {}).get('e1_route_patterns'))
        claims = res.lb is not None or res.status in CERTIFIED_COMPLETE + ('CUTOFF_BOUND', 'FEASIBLE_BOUND')
        mismatch = claims and (int(built) != patterns if built is not None
                               else self.e1_pattern_set == NONDOMINATED_E1)
        with self._lock:
            self.stats['native_solves'] += 1
            self.stats['native_seconds'] += time.perf_counter() - tick
            if res.raw.get('_pricing_errors'):
                self.stats['pricing_errors'] += 1
            if mismatch:
                self.stats['e1_count_mismatches'] += 1
        if mismatch:
            self.log(f'[NativeBCPBackend] WARNING E1 pattern count: native '
                     f'{"missing" if built is None else int(built)}, recount {patterns} '
                     f'(t={t}, s={s}, {wps} + {dps}); no certificate')
            res.lb = None
            res.reason = (res.reason + ';' if res.reason else '') + 'E1_PATTERN_COUNT_MISMATCH'
            res.status = 'FEASIBLE_PRIMAL_ONLY' if res.ub is not None and res.E1 is not None \
                else 'UNRESOLVED'
        return res

    def e1_patterns(self, I, t, wps, dps, limit=None):
        if self.e1_pattern_set == NONDOMINATED_E1:
            return count_kept_patterns(I, t, wps, dps, limit=limit)
        return complete_universe(len(wps), len(dps))

    def _native_ok(self, I, t, state):
        wps, dps = _open_lists(I, state)
        return self.e1_patterns(I, t, wps, dps, limit=self.e1_pattern_limit) <= self.e1_pattern_limit

    def observe_master(self, design, walls=None, deadline=None):
        self._design = {t: dict(st) for t, st in design.items()}
        if walls is not None:
            self._walls = {k: float(v) for k, v in walls.items()}
        if deadline is not None:
            self._global_deadline = float(deadline)

    def _prefetch_pairs(self, I, t0, s0, state):
        pairs = [(t0, s, state) for s in I.scenarios if s != s0]
        design = getattr(self, '_design', None)
        if (design and t0 == I.periods[0] and s0 == I.scenarios[0]
                and all(t in design for t in I.periods)
                and all(int(design[t0][f]) == int(state[f]) for f in list(I.wps) + list(I.dps))):
            pairs += [(t, s, design[t]) for t in I.periods if t != t0 for s in I.scenarios]
        return pairs

    def _submit_prefetch(self, I, t, s0, state, time_limit):
        if not self.prefetch:
            return
        for tt, s, st in self._prefetch_pairs(I, t, s0, state):
            if self._closing or (self._global_deadline is not None and self._global_deadline - time.monotonic() <= 2.):
                break
            if not any(st[d] for d in I.dps) or not any(st[w] for w in I.wps) \
                    or not self._native_ok(I, tt, st):
                continue
            k = _cache_key(I, tt, s, st)
            with self._lock:
                if k in self._done or k in self._running:
                    continue
            wall = float(self._walls.get((tt, s), time_limit))
            remaining = (self._global_deadline - time.monotonic() - 2.
                         if self._global_deadline is not None else math.inf)
            if remaining <= 0: break
            rb = self._trip_bounds(I, tt, s, st, seconds=min(20., max(1., wall / 4), remaining))
            if rb['status'].startswith('STRUCTURAL_'):
                continue
            fut = self._pool.submit(self._solve, I, tt, s, st, wall=wall, priority=False)
            with self._lock:
                self._running[k] = (fut, wall)
                self.stats['prefetch_submitted'] += 1

    def _cancel_pending(self, key):
        with self._lock:
            entry = self._running.get(key)
            if entry is not None and entry[0].cancel():
                self._running.pop(key, None)
                self.stats['prefetch_cancelled'] = self.stats.get('prefetch_cancelled', 0) + 1

    @staticmethod
    def _fold_interrupted(res, seed, seed_obj, part):
        if res.ub is not None and res.E1 is not None and res.E2 is not None \
                and (seed is None or res.ub < seed_obj):
            seed = {'E1': res.E1, 'E2': res.E2}; seed_obj = float(res.ub)
        if res.status in ('FEASIBLE_BOUND', 'CUTOFF_BOUND') and res.lb is not None \
                and math.isfinite(res.lb):
            part = dict(part or {})
            part['lb'] = max(part['lb'], float(res.lb)) if part.get('lb') is not None else float(res.lb)
        return seed, seed_obj, part

    def __call__(self, I, t, s, state, *, deadline, inherited_seed=None, theta=None, tol=1e-5):
        self.stats['calls'] += 1
        started = time.perf_counter()
        wps, dps = _open_lists(I, state)
        base = {'backend': BACKEND_NAME, 'nodes': 0}
        if not wps or not dps:
            return BCPResult('PROVEN_INFEASIBLE', None, None, None, None,
                             {**base, 'reason': 'NO_ACTIVE_ECHELON'})
        remaining = deadline - time.monotonic()
        rb = self._trip_bounds(I, t, s, state, seconds=min(20., max(0., remaining - 2.)))
        if rb['status'].startswith('STRUCTURAL_'):
            self.stats['structural_infeasible'] += 1
            return BCPResult('PROVEN_INFEASIBLE', None, None, None, None,
                             {**base, 'reason': rb['status'], 'ben_route_bounds': rb})

        seed = seed_obj = None
        if inherited_seed is not None and inherited_seed.get('E1') is not None \
                and inherited_seed.get('E2') is not None:
            a = self._audit(I, t, s, state, inherited_seed)
            if a.get('valid'):
                seed = {'E1': inherited_seed['E1'], 'E2': inherited_seed['E2']}
                seed_obj = float(a['objective'])
        if seed is not None and theta is not None and seed_obj <= float(theta) + tol:
            self.stats['early_accepts'] += 1
            self._cancel_pending(_cache_key(I, t, s, state))
            return BCPResult('EARLY_ACCEPT_FEASIBLE', None, seed_obj, seed['E1'], seed['E2'],
                             {**base, 'stopped_reason': 'EARLY_ACCEPT_FEASIBLE',
                              'progressive_certification': 'AUDITED_SEED_BELOW_THETA',
                              'native_status': None})

        if not self._native_ok(I, t, state):
            reason = 'E1_UNIVERSE_ABOVE_NATIVE_LIMIT'
            self._count_unresolved(reason)
            plan = (seed_obj, seed['E1'], seed['E2']) if seed is not None else (None, None, None)
            return BCPResult('UNRESOLVED', None, *plan,
                             {**base, 'stopped_reason': 'UNRESOLVED', 'reason': reason,
                              'more_budget_can_help': False,
                              # counting stops once above the limit: "at least"
                              'e1_patterns_at_least': self.e1_patterns(
                                  I, t, wps, dps, limit=self.e1_pattern_limit),
                              'e1_pattern_set': self.e1_pattern_set,
                              'native_e1_pattern_limit': self.e1_pattern_limit})

        key = _cache_key(I, t, s, state)
        part = self._partial.get(key)
        if part is not None and part.get('E1') is not None and (seed is None or part['ub'] < seed_obj):
            seed = {'E1': part['E1'], 'E2': part['E2']}
            seed_obj = float(part['ub'])
        time_limit = deadline - time.monotonic() - 1.5
        res = None
        with self._lock:
            cached = self._done.get(key)
            entry = self._running.pop(key, None)
        if cached is not None:
            self.stats['cache_hits'] += 1
            res = cached
        elif entry is not None:
            fut, prefetch_wall = entry
            if fut.cancel():
                self.stats['prefetch_cancelled'] = self.stats.get('prefetch_cancelled', 0) + 1
            else:
                wait_deadline = self._global_deadline if self._global_deadline is not None else deadline
                try:
                    res = fut.result(timeout=max(0., wait_deadline - time.monotonic()))
                except FutureTimeout:
                    if fut.done():  # a completed worker may itself have raised TimeoutError
                        res = fut.result()
                    else:
                        res = NativeResult('UNRESOLVED', reason='NATIVE_PROCESS_TIMEOUT')
                self.stats['prefetch_used'] += 1
                if res.status not in CERTIFIED_COMPLETE and \
                        (seed is not None or time_limit > prefetch_wall + 1.):
                    seed, seed_obj, part = self._fold_interrupted(res, seed, seed_obj, part)
                    res = None
        if res is None:
            self._submit_prefetch(I, t, s, state, time_limit)
            if deadline - time.monotonic() >= 2.5:
                cutoff = seed_obj if seed is not None else None
                if cutoff is not None:
                    self.stats['cutoff_solves'] += 1
                res = self._solve(I, t, s, state, deadline=deadline, cutoff=cutoff)
                if res is not None and res.status == 'NO_BETTER_THAN_CUTOFF' and seed is not None:
                    res.ub = seed_obj; res.E1 = seed['E1']; res.E2 = seed['E2']
        out = self._to_bcp(res, seed, seed_obj, base, rb, started)
        if res is not None and res.status in CERTIFIED_COMPLETE \
                and out.status in ('OPTIMAL_CERTIFIED', 'PROVEN_INFEASIBLE'):
            with self._lock:
                self._done[key] = res
        self._remember_partial(key, out, part)
        return out

    def _remember_partial(self, key, out, part):
        if out.status not in ('NODE_LIMIT_OR_GLOBAL_TIME', 'UNRESOLVED'):
            self._partial.pop(key, None)
            return
        if part is not None and part.get('lb') is not None and out.upper_bound is not None \
                and part['lb'] > out.upper_bound + cert_tol(out.upper_bound):
            self._inconsistent(f'previous LB {part["lb"]} > audited UB {out.upper_bound}')
            part = dict(part); part['lb'] = None
        if part is not None and part.get('lb') is not None and out.lower_bound is not None \
                and part['lb'] > out.lower_bound:
            out.lower_bound = min(part['lb'], out.upper_bound) if out.upper_bound is not None else part['lb']
            out.stats['lb_from_previous_solve'] = True
        rec = dict(part or {})
        if out.lower_bound is not None:
            rec['lb'] = max(out.lower_bound, rec.get('lb') or -math.inf)
        if out.upper_bound is not None and out.E1 is not None and \
                (rec.get('ub') is None or out.upper_bound < rec['ub']):
            rec.update(ub=out.upper_bound, E1=out.E1, E2=out.E2)
        if rec:
            self._partial[key] = rec

    def _to_bcp(self, res, seed, seed_obj, base, rb, started):
        if res is None:
            self._count_unresolved('NO_TIME_LEFT')
            plan = (seed_obj, seed['E1'], seed['E2']) if seed is not None else (None, None, None)
            return BCPResult('UNRESOLVED', None, *plan,
                             {**base, 'stopped_reason': 'UNRESOLVED', 'reason': 'NO_TIME_LEFT',
                              'more_budget_can_help': True})
        raw = res.raw or {}
        bstats = raw.get('bapcod_stats') or {}
        memory = raw.get('_native_memory') or {}
        stats = {**base, 'nodes': int(raw.get('bapcod_nodes_processed') or 0),
                 'rcc_cuts': int(bstats.get('rcc_cuts') or 0),
                 'rank1_cuts': int(bstats.get('rank1_cuts') or 0),
                 'generated_columns': int(bstats.get('columns') or 0),
                 'root_cost_lp_bound': bstats.get('root_db'),
                 'native_status': res.status, 'native_reason': res.reason,
                 'native_seconds': res.seconds, 'native_db': raw.get('bapcod_dual_bound'),
                 'native_cutoff': raw.get('cutoff_ub'), 'ben_route_bounds': rb,
                 'trip_floors': (raw.get('e1_trip_lower_bound'), raw.get('e2_route_lower_bound')),
                 'e2_cost_model': raw.get('e2_cost_model'),
                 'native_peak_private_mb': (round(memory['peak_private_bytes'] / 2**20, 1)
                                            if memory.get('peak_private_bytes') else None),
                 'backend_seconds': time.perf_counter() - started}
        st = res.status
        best = (res.ub, res.E1, res.E2) if res.ub is not None else (None, None, None)
        if seed is not None and (best[0] is None or seed_obj < best[0]):
            best = (seed_obj, seed['E1'], seed['E2'])

        def unresolved(reason):
            self._inconsistent(reason)
            self._count_unresolved('CERTIFICATE_INCONSISTENT')
            stats['stopped_reason'] = 'UNRESOLVED'
            stats['reason'] = 'CERTIFICATE_INCONSISTENT'
            stats['more_budget_can_help'] = False
            return BCPResult('UNRESOLVED', None, *best, stats)

        if st in ('OPTIMAL', 'NO_BETTER_THAN_CUTOFF', 'FEASIBLE_BOUND', 'CUTOFF_BOUND') \
                and res.lb is not None and best[0] is not None \
                and res.lb > best[0] + cert_tol(best[0]):
            return unresolved(f'{st} lb {res.lb} > audited plan {best[0]}')
        if st == 'OPTIMAL':
            if res.lb is None or res.ub is None or res.ub - res.lb > cert_tol(res.ub):
                return unresolved(f'OPTIMAL without a closed certified gap (lb={res.lb}, ub={res.ub})')
            stats['stopped_reason'] = 'GAP_CLOSED'
            return BCPResult('OPTIMAL_CERTIFIED', res.lb, res.ub, res.E1, res.E2, stats)
        if st == 'NO_BETTER_THAN_CUTOFF':
            plan = (res.ub, res.E1, res.E2) if res.ub is not None else \
                ((seed_obj, seed['E1'], seed['E2']) if seed is not None else None)
            if plan is None or res.lb is None or plan[0] - res.lb > cert_tol(plan[0]):
                return unresolved(f'NO_BETTER_THAN_CUTOFF without its plan (lb={res.lb})')
            self.stats['cutoff_proofs'] += 1
            stats['stopped_reason'] = 'GAP_CLOSED_AT_CUTOFF'
            return BCPResult('OPTIMAL_CERTIFIED', min(res.lb, plan[0]), *plan, stats)
        if st == 'PROVEN_INFEASIBLE':
            if best[0] is not None:
                return unresolved('PROVEN_INFEASIBLE although an audited feasible plan exists')
            stats['stopped_reason'] = 'TREE_EXHAUSTED_NO_SOLUTION'
            return BCPResult('PROVEN_INFEASIBLE', None, None, None, None, stats)
        if st in ('FEASIBLE_BOUND', 'CUTOFF_BOUND') and res.lb is not None and best[0] is not None:
            stats['stopped_reason'] = 'NODE_LIMIT_OR_GLOBAL_TIME'
            stats['more_budget_can_help'] = True
            return BCPResult('NODE_LIMIT_OR_GLOBAL_TIME', min(res.lb, best[0]), *best, stats)
        reason = res.reason or st
        self._count_unresolved(reason)
        stats['stopped_reason'] = 'UNRESOLVED'
        stats['reason'] = reason
        stats['more_budget_can_help'] = more_budget_can_help(reason)
        return BCPResult('UNRESOLVED', None, *best, stats)
