from __future__ import annotations

import contextlib
import csv
import io
import math
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from lbbd import outer
from lbbd.ipsp_result import BCPResult
from lbbd.outer import (auto_sp_wall, iteration_next_action, ip_sp_needs_more_budget,
                        lp_sp_needs_more_budget, master_needs_more_budget, parser, run)
import backend as backend_mod
from backend import (NativeBCPBackend, NATIVE_E1_PATTERN_LIMIT, NATIVE_MEM_SAFETY,
                     _MemoryGate, auto_e1_pattern_limit, auto_native_workers, more_budget_can_help,
                     native_memory_mb)
from native_ipsp import NativeResult, DEFAULT_EXE

TINY = HERE / 'instances' / 'instance_tiny_1_1_2_4_1.json'
TINY_OPTIMUM = 44255.29939317783
WALL = '3000'


def _rows(path):
    with open(path, newline='', encoding='utf-8') as handle:
        return list(csv.DictReader(handle))


class Rules(unittest.TestCase):
    def test_ip_sp_base_budget_follows_the_time_limit(self):
        self.assertEqual(auto_sp_wall(60), 900.)
        self.assertEqual(auto_sp_wall(25200), 900.)      # 7 h: the former default
        self.assertEqual(auto_sp_wall(77760), 900.)      # 21.6 h
        self.assertEqual(auto_sp_wall(172800), 2000.)    # 48 h
        self.assertEqual(auto_sp_wall(72 * 3600), 3000.)  # 72 h: Ben's protocol
        self.assertEqual(auto_sp_wall(604800), 3000.)

    def test_defaults_prove_optimality_without_an_iteration_cap(self):
        a = parser().parse_args([])
        self.assertEqual(a.gap, 1e-6)
        self.assertIsNone(a.sp_wall)                     # automatic from --wall
        self.assertGreaterEqual(a.iterations, 10**9)
        self.assertEqual((a.mp_wall, a.lp_wall, a.pricing_wall, a.max_cg_steps), (60, 240, 30, 500))
        self.assertEqual(parser().parse_args(['--sp-wall', '2']).sp_wall, 2.)
        for flag in ('--incomplete-retries', '--retry-lp-wall-factor'):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser().parse_args([flag, '1'])

    def test_which_outcomes_grow_a_budget(self):
        for status in ('TIME_LIMIT', 'MAX_CG_STEPS', 'PRICING_UNRESOLVED', 'E1_PRICING_UNRESOLVED',
                       'RMP_UNRESOLVED_9'):
            self.assertTrue(lp_sp_needs_more_budget(status), status)
        self.assertFalse(lp_sp_needs_more_budget('LP_DUAL_CERTIFIED'))
        self.assertTrue(ip_sp_needs_more_budget('NODE_LIMIT_OR_GLOBAL_TIME'))
        self.assertTrue(ip_sp_needs_more_budget('UNRESOLVED', {'more_budget_can_help': True}))
        self.assertTrue(ip_sp_needs_more_budget('UNRESOLVED', {}))      # unknown: the safe side
        self.assertFalse(ip_sp_needs_more_budget('UNRESOLVED', {'more_budget_can_help': False}))
        for status in ('OPTIMAL_CERTIFIED', 'PROVEN_INFEASIBLE', 'EARLY_ACCEPT_FEASIBLE',
                       'FAILED_INDEPENDENT_AUDIT'):
            self.assertFalse(ip_sp_needs_more_budget(status), status)
        self.assertTrue(master_needs_more_budget(False, 1, 0))     # time limit, no new cut
        self.assertTrue(master_needs_more_budget(True, 0, 0))      # no incumbent
        self.assertFalse(master_needs_more_budget(False, 1, 4))    # new cuts: just go on
        self.assertFalse(master_needs_more_budget(True, 1, 0))

    def test_only_the_gap_or_the_clock_stop_a_run(self):
        self.assertEqual(iteration_next_action(3, True, 10.), 'CONTINUE')
        self.assertEqual(iteration_next_action(0, True, 3 * 86400.), 'RETRY_INCOMPLETE')   # no cap
        self.assertEqual(iteration_next_action(0, False, 3 * 86400., master_unsettled=True),
                         'RETRY_INCOMPLETE')
        self.assertEqual(iteration_next_action(0, True, 4.), 'TIME_LIMIT_UNRESOLVED')
        self.assertEqual(iteration_next_action(0, False, 1000.), 'STALLED_NO_NEW_CUT')
        self.assertEqual(iteration_next_action(0, True, 1000., unfixable_repeat=True),
                         'STALLED_UNRESOLVED_NOT_A_BUDGET')
        self.assertEqual(iteration_next_action(2, True, 1000., unfixable_repeat=True), 'CONTINUE')

    def test_native_reasons_more_budget_cannot_fix(self):
        for reason in ('UNRESOLVED', 'NO_TIME_LEFT', 'NATIVE_PROCESS_TIMEOUT', 'FEASIBLE_PRIMAL_ONLY',
                       'OPTIMALITY_NOT_CERTIFIED', 'INFEASIBILITY_NOT_CERTIFIED',
                       'CUTOFF_BOUND_NOT_CERTIFIED', 'RCSP_PRICING_ERROR',
                       'OPTIMALITY_NOT_CERTIFIED;RCSP_PRICING_ERROR',
                       'NO_TIME_LEFT_WAITING_FOR_MEMORY', '', None):
            self.assertTrue(more_budget_can_help(reason), reason)
        for reason in ('E1_UNIVERSE_ABOVE_NATIVE_LIMIT', 'CERTIFICATE_INCONSISTENT',
                       'CERTIFICATE_INCONSISTENT_CUTOFF_LB',
                       'CERTIFICATE_INCONSISTENT_LB_ABOVE_AUDITED_UB;RCSP_PRICING_ERROR',
                       'PRIMAL_AUDIT_FAILED', 'OBJECTIVE_AUDIT_MISMATCH', 'RESPONSE_SCHEMA',
                       'RESPONSE_PROVENANCE', 'E2_CUSTOM_RESOURCE_INACTIVE', 'NO_AUDITOR',
                       'REQUEST_REJECTED', 'E1_ROUTE_MASTER_BUILD_FAILED',
                       'NATIVE_SOLVER_EXCEPTION_OR_EXACT_PRICING_FAILURE', 'NO_RESPONSE_EXIT_3'):
            self.assertFalse(more_budget_can_help(reason), reason)

    def test_manifest_records_the_budget_rule(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            m = run(parser().parse_args(['--data', str(TINY), '--output', tmp, '--wall', str(72 * 3600)]),
                    ip_sp=None)
        b = m['adaptive_budgets']
        self.assertEqual(m['target_gap'], 1e-6)
        self.assertEqual(m['time_limit_seconds'], 72 * 3600)
        self.assertEqual(b['ip_sp_wall_base'], 3000.)
        self.assertTrue(b['ip_sp_wall_source'].startswith('auto'))
        self.assertEqual((b['growth'], b['lp_sp_wall_base'], b['master_wall_base'],
                          b['pricing_wall_base'], b['max_cg_steps_base'], b['lp_rmp_wall_base']),
                         (2., 240, 60, 30, 500, 30.))
        self.assertNotIn('incomplete_retries', m)
        self.assertNotIn('retry_lp_wall_factor', m)
        self.assertIn('Tương đương', outer.NOT_CLAIMED)
        self.assertIn('Kiểm chứng', outer.NOT_CLAIMED)
        self.assertIn('full_milp_benchmark/README.md', outer.NOT_CLAIMED)

    def test_launchers_set_only_the_time_limit(self):
        for name in ('run_direction2.ps1', 'tools/launch_long_runs.ps1'):
            text = (HERE / name).read_text(encoding='utf-8')
            with self.subTest(launcher=name):
                self.assertIn('$WallSeconds', text)
                self.assertIn("if ($SpWall -gt 0)", text)
                self.assertRegex(text, r'\$Gap = 0\.000001')
                for gone in ('$IncompleteRetries', '$RetryLPWallFactor', '--incomplete-retries',
                             '--retry-lp-wall-factor'):
                    self.assertNotIn(gone, text, gone)
        self.assertIn('[switch]$DryRun', (HERE / 'run_direction2.ps1').read_text(encoding='utf-8'))


class MachineSizing(unittest.TestCase):
    def test_native_workers_from_cores_and_pairs(self):
        self.assertEqual(auto_native_workers(25, 12), 10)
        self.assertEqual(auto_native_workers(9, 12), 9)
        self.assertEqual(auto_native_workers(75, 64), 62)
        self.assertEqual(auto_native_workers(1, 64), 1)
        self.assertEqual(auto_native_workers(9, 2), 1)

    def test_e1_limit_grows_with_the_memory(self):
        self.assertEqual(auto_e1_pattern_limit(None, 8), NATIVE_E1_PATTERN_LIMIT)
        self.assertEqual(auto_e1_pattern_limit(2 * 2**30, 8), NATIVE_E1_PATTERN_LIMIT)   # floor
        limits = [auto_e1_pattern_limit(gb * 2**30, 12) for gb in (16, 64, 200)]
        self.assertEqual(limits, sorted(limits))
        for gb, limit in zip((16, 64, 200), limits):
            cap_mb = gb * 1024.
            self.assertLessEqual(native_memory_mb(limit, 12) * NATIVE_MEM_SAFETY, cap_mb + 1e-6)
            self.assertGreater(native_memory_mb(limit + 1, 12) * NATIVE_MEM_SAFETY, cap_mb)
        self.assertGreater(limits[-1], 986_409); self.assertLess(limits[-1], 39_456_400)

    def test_memory_gate_admits_what_fits(self):
        g = _MemoryGate(10.)
        self.assertTrue(g.acquire(6.))
        self.assertFalse(g.acquire(1., deadline=time.monotonic() + 0.05))
        self.assertTrue(g.acquire(4., priority=True))
        g.mark_warm()
        self.assertFalse(g.acquire(1., deadline=time.monotonic() + 0.05))   # full: waits, times out
        g.release(6.)
        self.assertTrue(g.acquire(5., deadline=time.monotonic() + 0.05))
        g.release(4.); g.release(5.)
        self.assertFalse(g.acquire(50.))         # too big even when idle
        self.assertEqual((g.running, g.reserved, g.peak_running), (0, 0., 2))

    def test_memory_gate_wakes_waiters_and_closes(self):
        g = _MemoryGate(10.); g.acquire(8.)
        got = []
        th = threading.Thread(target=lambda: got.append(g.acquire(5., deadline=time.monotonic() + 5)))
        th.start(); time.sleep(0.05); g.release(8.); th.join(2)
        self.assertEqual(got, [True])
        g2 = _MemoryGate(1.); g2.acquire(1.)
        th = threading.Thread(target=lambda: got.append(g2.acquire(1.)))
        th.start(); time.sleep(0.05); g2.close(); th.join(2)
        self.assertEqual(got, [True, False])


class RecordingNative:

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []; self.lock = threading.Lock()

    def solve(self, I, t, s, wps, dps, *, time_limit, cutoff=None, audit=None, trip_bounds=None, process_deadline=None):
        with self.lock:
            self.calls.append({'t': t, 's': s, 'time_limit': time_limit, 'cutoff': cutoff})
            return self.script[(t, s)].pop(0)


class TwoPeriods:
    source_sha256 = 'abc'
    wps = ('WP1', 'WP2'); dps = ('DP1', 'DP2'); customers = ('C1', 'C2')
    scenarios = ('S1', 'S2'); periods = (1, 2)


def optimal(v):
    return NativeResult('OPTIMAL', lb=v, ub=v, E1=['a'], E2=['b'])


def _wait_calls(fake, n, timeout=5.):
    end = time.monotonic() + timeout
    while len(fake.calls) < n and time.monotonic() < end:
        time.sleep(0.01)


class BackendBudgets(unittest.TestCase):
    state = {'WP1': 1, 'WP2': 0, 'DP1': 1, 'DP2': 0}

    def setUp(self):
        self._rb = backend_mod.route_lower_bounds
        self._audit = backend_mod.audit_sp
        backend_mod.route_lower_bounds = lambda I, t, s, state, **k: {
            'status': 'CERTIFIED_LOWER_BOUND_OR_VOLUME_FALLBACK', 'Gamma1': 1, 'Gamma2': 2}
        backend_mod.audit_sp = lambda I, t, s, wps, dps, E1, E2: {'valid': True, 'objective': 120.0}

    def tearDown(self):
        backend_mod.route_lower_bounds = self._rb
        backend_mod.audit_sp = self._audit

    def test_result_says_whether_more_budget_can_help(self):
        I = TwoPeriods()
        cases = [(NativeResult('FEASIBLE_BOUND', lb=100.0, ub=110.0, E1=['a'], E2=['b']), True),
                 (NativeResult('FEASIBLE_PRIMAL_ONLY', ub=110.0, E1=['a'], E2=['b']), True),
                 (NativeResult('UNRESOLVED', reason='UNRESOLVED'), True),
                 (NativeResult('UNRESOLVED', reason='NATIVE_PROCESS_TIMEOUT'), True),
                 (NativeResult('UNRESOLVED', reason='E1_ROUTE_MASTER_BUILD_FAILED'), False),
                 (NativeResult('UNRESOLVED', reason='NO_RESPONSE_EXIT_3'), False),
                 (NativeResult('FEASIBLE_PRIMAL_ONLY', ub=110.0, E1=['a'], E2=['b'],
                               reason='CERTIFICATE_INCONSISTENT_LB_ABOVE_AUDITED_UB'), False)]
        for k, (native_result, helps) in enumerate(cases):
            fake = RecordingNative({(1, 'S1'): [native_result]})
            be = NativeBCPBackend(fake)
            r = be(I, 1, 'S1', self.state, deadline=time.monotonic() + 100)
            with self.subTest(case=k, native=native_result.status, reason=native_result.reason):
                self.assertNotIn(r.status, ('OPTIMAL_CERTIFIED', 'PROVEN_INFEASIBLE'))
                self.assertIs(r.stats['more_budget_can_help'], helps)
                self.assertEqual(be.stats['unresolved_not_a_budget'], int(not helps))
        be = NativeBCPBackend(RecordingNative({}), e1_pattern_limit=0)
        r = be(I, 1, 'S1', self.state, deadline=time.monotonic() + 100)
        self.assertEqual(r.stats['reason'], 'E1_UNIVERSE_ABOVE_NATIVE_LIMIT')
        self.assertIs(r.stats['more_budget_can_help'], False)

    def test_prefetch_uses_each_pairs_own_wall_and_the_global_deadline(self):
        I = TwoPeriods()
        fake = RecordingNative({(t, s): [optimal(100.0)] for t in I.periods for s in I.scenarios})
        be = NativeBCPBackend(fake, workers=4)
        now = time.monotonic()
        be.observe_master({1: dict(self.state), 2: dict(self.state)},
                          walls={(1, 'S1'): 50., (1, 'S2'): 200., (2, 'S1'): 400., (2, 'S2'): 4000.},
                          deadline=now + 1000.)
        r = be(I, 1, 'S1', self.state, deadline=now + 50.)
        self.assertEqual(r.status, 'OPTIMAL_CERTIFIED')
        _wait_calls(fake, 4)
        for t, s in ((1, 'S2'), (2, 'S1'), (2, 'S2')):
            self.assertEqual(be(I, t, s, self.state, deadline=time.monotonic() + 100.).status,
                             'OPTIMAL_CERTIFIED')
        be.close()
        limits = {(c['t'], c['s']): c['time_limit'] for c in fake.calls}
        self.assertEqual(len(fake.calls), 4)
        self.assertAlmostEqual(limits[(1, 'S1')], 48.5, delta=1.)
        self.assertAlmostEqual(limits[(1, 'S2')], 198.5, delta=1.)
        self.assertAlmostEqual(limits[(2, 'S1')], 398.5, delta=1.)
        self.assertAlmostEqual(limits[(2, 'S2')], 998.5, delta=1.)   # capped by the global deadline

    def test_interrupted_prefetch_is_solved_again_with_a_longer_wall(self):
        I = TwoPeriods()
        interrupted = NativeResult('FEASIBLE_BOUND', lb=105.0, ub=115.0, E1=['p1'], E2=['p2'])
        fake = RecordingNative({(1, 'S1'): [optimal(100.0)],
                                (1, 'S2'): [interrupted, NativeResult('NO_BETTER_THAN_CUTOFF',
                                                                      lb=115.0 - 2e-6)]})
        be = NativeBCPBackend(fake, workers=2)
        be.observe_master({1: dict(self.state)}, walls={(1, 'S1'): 50., (1, 'S2'): 10.})
        be(I, 1, 'S1', self.state, deadline=time.monotonic() + 50.)
        _wait_calls(fake, 2)
        r = be(I, 1, 'S2', self.state, deadline=time.monotonic() + 100.)   # factor grew: 10 s -> 100 s
        be.close()
        s2 = [c for c in fake.calls if c['s'] == 'S2']
        self.assertEqual(len(s2), 2)
        self.assertIsNone(s2[0]['cutoff'])
        self.assertEqual(s2[1]['cutoff'], 115.0)
        self.assertGreater(s2[1]['time_limit'], 90.)
        self.assertEqual(r.status, 'OPTIMAL_CERTIFIED'); self.assertEqual(r.upper_bound, 115.0)
        self.assertEqual(r.E1, ['p1'])

    def test_interrupted_prefetch_with_the_same_wall_is_used_as_is(self):
        I = TwoPeriods()
        interrupted = NativeResult('FEASIBLE_BOUND', lb=105.0, ub=115.0, E1=['p1'], E2=['p2'])
        fake = RecordingNative({(1, 'S1'): [optimal(100.0)], (1, 'S2'): [interrupted]})
        be = NativeBCPBackend(fake, workers=2)
        be.observe_master({1: dict(self.state)}, walls={(1, 'S1'): 50., (1, 'S2'): 50.})
        be(I, 1, 'S1', self.state, deadline=time.monotonic() + 50.)
        _wait_calls(fake, 2)
        r = be(I, 1, 'S2', self.state, deadline=time.monotonic() + 50.)
        be.close()
        self.assertEqual(len([c for c in fake.calls if c['s'] == 'S2']), 1)
        self.assertEqual(r.status, 'NODE_LIMIT_OR_GLOBAL_TIME'); self.assertEqual(r.lower_bound, 105.0)
        self.assertIs(r.stats['more_budget_can_help'], True)


def _runtime_available():
    if not Path(DEFAULT_EXE).is_file():
        return False
    try:
        import gurobipy
    except Exception:
        return False
    return True


class Wrapped:

    def __init__(self, script=None):
        from native_ipsp import NativeIPSP
        self.backend = NativeBCPBackend(NativeIPSP(), workers=1)
        self.script = script or (lambda k: None)
        self.walls = []
        self.stats = self.backend.stats

    def observe_master(self, design, **kw):
        self.backend.observe_master(design, **kw)

    def __call__(self, I, t, s, state, *, deadline, **kw):
        self.walls.append(deadline - time.monotonic())
        forced = self.script(len(self.walls))
        return forced if forced is not None else self.backend(I, t, s, state, deadline=deadline, **kw)


def _tiny_run(tmp, ip_sp):
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return run(parser().parse_args(['--solve', '--data', str(TINY), '--output', tmp,
                                            '--wall', WALL, '--threads', '1']), ip_sp)
    finally:
        ip_sp.backend.close()


@unittest.skipUnless(_runtime_available(), 'native runtime or Gurobi unavailable')
class Runs(unittest.TestCase):
    def test_plain_tiny_run_certifies_with_base_budgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = _tiny_run(tmp, Wrapped())
        self.assertEqual(r['status'], 'CERTIFIED_GAP')
        self.assertAlmostEqual(r['UB'], TINY_OPTIMUM, delta=1e-6)
        self.assertEqual(r['budget_factors']['master'], 1.)
        self.assertTrue(all(f == 1. for f in r['budget_factors']['lp'].values()))
        self.assertTrue(all(f == 1. for f in r['budget_factors']['ip'].values()))

    def test_uncertified_subproblems_are_retried_with_doubled_budgets(self):
        lp_calls = []
        original_lp = outer.exact_lp_cg

        def lp(*args, **kwargs):
            lp_calls.append(dict(kwargs, budget=kwargs['deadline'] - time.monotonic()))
            if len(lp_calls) == 1:
                return {'status': 'TIME_LIMIT', 'steps': 1, 'pricing_by_dp': {}}
            return original_lp(*args, **kwargs)

        limit = BCPResult('UNRESOLVED', None, None, None, None,
                          {'reason': 'UNRESOLVED', 'more_budget_can_help': True})
        ip_sp = Wrapped(lambda k: limit if k == 1 else None)
        outer.exact_lp_cg = lp
        try:
            with tempfile.TemporaryDirectory() as tmp:
                r = _tiny_run(tmp, ip_sp)
                rows = _rows(Path(tmp) / 'iterations.csv')
                ip_rows = _rows(Path(tmp) / 'ip_calls.csv')
        finally:
            outer.exact_lp_cg = original_lp
        self.assertEqual(r['status'], 'CERTIFIED_GAP')
        self.assertAlmostEqual(r['UB'], TINY_OPTIMUM, delta=1e-6)
        self.assertEqual(r['counters']['LP_BUDGET_INCREASES'], 1)
        self.assertEqual(r['counters']['IP_BUDGET_INCREASES'], 1)
        self.assertGreaterEqual(r['counters']['RETRY_ITERATIONS'], 1)
        first, second = lp_calls[0], lp_calls[1]
        self.assertEqual((first['pricing_wall'], first['max_steps'], first['rmp_wall']), (30, 500, 30.))
        self.assertEqual((second['pricing_wall'], second['max_steps'], second['rmp_wall']), (60, 1000, 60.))
        self.assertAlmostEqual(first['budget'], 240., delta=2.)
        self.assertAlmostEqual(second['budget'], 480., delta=2.)
        self.assertAlmostEqual(ip_sp.walls[0], 900., delta=2.)
        self.assertAlmostEqual(ip_sp.walls[1], 1800., delta=2.)
        self.assertEqual(r['budget_factors']['ip'], {k: 2. for k in r['budget_factors']['ip']})
        self.assertEqual(r['budget_factors']['lp'], {k: 2. for k in r['budget_factors']['lp']})
        self.assertEqual(rows[0]['lp_budget_increases'], '1')
        self.assertEqual(rows[0]['incomplete_subproblem'], 'True')
        ip_increase_rows = [row for row in rows if row['ip_budget_increases'] == '1']
        self.assertEqual(len(ip_increase_rows), 1)
        self.assertEqual((ip_rows[0]['status'], ip_rows[0]['budget_factor'], ip_rows[0]['wall_seconds']),
                         ('UNRESOLVED', '1.0', '900.0'))
        solved = [row for row in ip_rows[1:] if row['cache_hit'] == 'False']
        self.assertTrue(solved)
        self.assertTrue(all(row['budget_factor'] == '2.0' and row['wall_seconds'] == '1800.0'
                            for row in solved), solved)

    def test_master_without_incumbent_gets_more_time_instead_of_stopping(self):
        original = outer.snapshot_master_solve
        calls = []

        def snapshot(mp, GRB):
            solve = dict(original(mp, GRB))
            calls.append(solve['status'])
            if len(calls) == 1:
                solve['sol_count'] = 0        # as if the 60 s ran out before any incumbent
            return solve

        outer.snapshot_master_solve = snapshot
        try:
            with tempfile.TemporaryDirectory() as tmp:
                r = _tiny_run(tmp, Wrapped())
                rows = _rows(Path(tmp) / 'iterations.csv')
        finally:
            outer.snapshot_master_solve = original
        self.assertEqual(r['status'], 'CERTIFIED_GAP')
        self.assertAlmostEqual(r['UB'], TINY_OPTIMUM, delta=1e-6)
        self.assertEqual(r['counters']['MASTER_BUDGET_INCREASES'], 1)
        self.assertEqual(r['budget_factors']['master'], 2.)
        self.assertEqual((rows[0]['master_budget_factor'], rows[0]['master_wall_seconds']), ('2.0', '120.0'))

    def test_failure_more_budget_cannot_fix_ends_the_run_after_one_repeat(self):
        fail = BCPResult('UNRESOLVED', None, None, None, None,
                         {'reason': 'E1_UNIVERSE_ABOVE_NATIVE_LIMIT', 'more_budget_can_help': False})
        ip_sp = Wrapped(lambda k: fail)
        with tempfile.TemporaryDirectory() as tmp:
            r = _tiny_run(tmp, ip_sp)
            rows = _rows(Path(tmp) / 'iterations.csv')
        self.assertEqual(r['status'], 'STALLED_UNRESOLVED_NOT_A_BUDGET')
        self.assertIsNone(r['UB'])
        self.assertLessEqual(r['LB'], TINY_OPTIMUM + 1e-6)
        self.assertEqual(r['counters']['IP_SP_NOT_A_BUDGET'], 2)
        self.assertEqual(r['counters']['IP_BUDGET_INCREASES'], 0)
        self.assertEqual(r['counters']['RETRY_ITERATIONS'], 1)
        self.assertEqual(r['budget_factors']['ip'], {k: 1. for k in r['budget_factors']['ip']})
        self.assertEqual([row['ip_not_budget_unresolved'] for row in rows[-2:]], ['1', '1'])
        self.assertAlmostEqual(ip_sp.walls[0], ip_sp.walls[-1], delta=2.)


if __name__ == '__main__':
    unittest.main()
