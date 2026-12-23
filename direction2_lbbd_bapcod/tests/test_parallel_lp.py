from __future__ import annotations

import contextlib
import csv
import io
import math
import multiprocessing
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from lbbd import pricing as _pricing
from lbbd.instance import read_instance
from lbbd.lp_parallel import (LP_RAM_FRACTION, LP_WORKER_RESERVE_MB, LPStageState,
                              LPWorkerPool, assign_pairs, auto_lp_workers, lp_reserve_bytes,
                              lp_settings, stats_add, stats_delta)
from lbbd.outer import GAP_MILESTONES, parser, run

INSTANCES = HERE / 'instances'
TINY = INSTANCES / 'instance_tiny_1_1_2_4_1.json'
SMALL = INSTANCES / 'instance_3_2_4_15_3.json'      # T = 3, S = 3: nine LP-SPs per stage
TINY_OPTIMUM = 44255.29939317783


def _gurobi_available():
    try:
        import gurobipy
    except Exception:
        return False
    return True


def _runtime_available():
    try:
        from native_ipsp import DEFAULT_EXE
    except Exception:
        return False
    return Path(DEFAULT_EXE).is_file() and _gurobi_available()


class Rules(unittest.TestCase):
    def test_pairs_are_pinned_round_robin(self):
        pairs = [(t, s) for t in (1, 2, 3) for s in ('a', 'b', 'c')]
        owner, n = assign_pairs(pairs, 4)
        self.assertEqual(n, 4)
        self.assertEqual([owner[p] for p in pairs], [0, 1, 2, 3, 0, 1, 2, 3, 0])
        owner, n = assign_pairs(pairs[:2], 8)                  # never more workers than pairs
        self.assertEqual((n, owner), (2, {pairs[0]: 0, pairs[1]: 1}))
        self.assertEqual(assign_pairs(pairs, 0)[1], 1)

    def test_auto_workers_follow_cores_pairs_and_ram(self):
        gb = 2**30
        self.assertEqual(auto_lp_workers(25, 64, 240 * gb), 25)   # one per (t, s)
        self.assertEqual(auto_lp_workers(25, 12, None), 10)       # logical cores - 2
        self.assertEqual(auto_lp_workers(9, 12, 100 * gb), 9)
        by_ram = int(LP_RAM_FRACTION * 1024 / LP_WORKER_RESERVE_MB)
        self.assertEqual(auto_lp_workers(25, 64, 1 * gb), max(1, by_ram))
        self.assertEqual(auto_lp_workers(25, 2, 240 * gb), 1)     # 2 cores: in the main process
        self.assertEqual(auto_lp_workers(1, 64, 240 * gb), 1)
        self.assertEqual(lp_reserve_bytes(1), 0.)                 # no workers, no reserve
        self.assertEqual(lp_reserve_bytes(4), 4 * LP_WORKER_RESERVE_MB * 2**20)

    def test_statistics_deltas_add_up(self):
        before = {'calls': 2, 'seconds': 1.5, 'flag': True, 'fallbacks': {'x': 1}}
        after = {'calls': 5, 'seconds': 2.0, 'flag': False, 'fallbacks': {'x': 1, 'y': 2}, 'new': 3,
                 'new_zero': 0}
        d = stats_delta(before, after)
        self.assertEqual(d, {'calls': 3, 'seconds': 0.5, 'fallbacks': {'y': 2}, 'new': 3, 'new_zero': 0})
        target = {'calls': 10, 'fallbacks': {'x': 4}}
        stats_add(target, d)
        self.assertEqual(target, {'calls': 13, 'seconds': 0.5, 'fallbacks': {'x': 4, 'y': 2}, 'new': 3,
                                  'new_zero': 0})

    def test_one_shared_budget_for_cores_and_ram(self):
        import run_direction2 as rd
        I = read_instance(INSTANCES / 'instance_5_4_8_15_5.json')       # T*S = 25
        gb = 2**30
        a = rd.build_parser().parse_args(['--data', 'x.json'])
        server = rd.resolve_resources(a, I, ram={'total_bytes': 256 * gb, 'available_bytes': 240 * gb},
                                      cpus=64)['shared_budget']
        self.assertEqual((server['lp_stage_worker_processes'], server['ip_stage_native_processes'],
                          server['master_gurobi_threads']), (25, 25, 16))
        self.assertEqual(server['peak_cores_by_phase'], 25)
        self.assertEqual(server['peak_cores_if_a_v4_prefetch_overlaps'], 50)   # <= 64: never oversubscribed
        self.assertEqual(server['warnings'], [])
        self.assertAlmostEqual(server['ram_lp_workers_reserve_gb'] + server['ram_native_capacity_gb']
                               + server['ram_headroom_gb'], 240., delta=0.05)
        laptop = rd.resolve_resources(a, I, ram={'total_bytes': 14 * gb, 'available_bytes': 4 * gb},
                                      cpus=12)['shared_budget']
        self.assertEqual((laptop['master_gurobi_threads'], laptop['ip_stage_native_processes']), (10, 10))
        self.assertLessEqual(laptop['peak_cores_by_phase'], laptop['cores_for_solvers'])
        self.assertEqual(laptop['peak_cores_if_a_v4_prefetch_overlaps'], 20)
        self.assertEqual(laptop['warnings'], [])
        forced = rd.resolve_resources(rd.build_parser().parse_args(
            ['--data', 'x.json', '--lp-workers', '30', '--master-threads', '16']), I,
            ram={'total_bytes': 14 * gb, 'available_bytes': 4 * gb}, cpus=12)['shared_budget']
        self.assertEqual(len(forced['warnings']), 3)
        self.assertTrue(forced['warnings'][0].startswith('30 LP workers'))
        self.assertIn('RAM', forced['warnings'][-1])

    def test_e1_merge_keeps_the_first_pattern_and_the_order(self):
        st = LPStageState(None, {})
        st.merge_e1(1, [('k1', 'p1'), ('k2', 'p2')])
        st.merge_e1(1, [('k2', 'other'), ('k3', 'p3')])
        self.assertEqual(list(st.e1_pools[1].items()), [('k1', 'p1'), ('k2', 'p2'), ('k3', 'p3')])

    def test_parser_defaults(self):
        a = parser().parse_args([])
        self.assertEqual((a.lp_workers, a.master_threads), (1, 0))   # outer alone: one process
        import run_direction2 as rd
        b = rd.build_parser().parse_args(['--data', 'x.json'])
        self.assertEqual((b.lp_workers, b.master_threads), (0, 0))   # launcher: auto
        self.assertEqual(rd.auto_master_threads(2, 12), 10)
        self.assertEqual(rd.auto_master_threads(2, 4), 2)            # never below --threads
        self.assertEqual(rd.auto_master_threads(1, 2), 1)
        self.assertEqual(rd.auto_master_threads(2, 64), 16)          # capped

    def test_manifest_records_parallel_stage_and_milestones(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            m = run(parser().parse_args(['--data', str(TINY), '--output', tmp, '--lp-workers', '3',
                                         '--master-threads', '4']), ip_sp=None)
        self.assertEqual((m['lp_workers'], m['master_threads']), (3, 4))
        self.assertTrue(m['lp_stage'].startswith('PARALLEL'))
        self.assertEqual(m['gap_milestones'], [f'{g:g}' for g in GAP_MILESTONES])
        self.assertIn('0.0005', m['gap_milestones'])                 # Ben et al. (2023): 0.05%


def _tasks(I, design, budget=120.):
    return [{'t': t, 's': s, 'state': design[t], 'budget': budget, 'pricing_wall': 30.,
             'max_steps': 500, 'rmp_wall': 30.} for t in I.periods for s in I.scenarios]


def _merge(state, I, out):
    for t in I.periods:
        for s in I.scenarios:
            res = out.get((t, s))
            if res is not None and res['e1_added']:
                state.merge_e1(t, res['e1_added'])


@unittest.skipUnless(_gurobi_available(), 'Gurobi unavailable')
class StageParity(unittest.TestCase):

    def test_same_certified_duals_and_pools(self):
        a = parser().parse_args(['--e1-enumeration-limit', '0', '--threads', '1'])
        _pricing.PRICING_ENGINE = a.pricing_engine
        _pricing.PRICING_MAX_COLUMNS = max(1, int(a.pricing_max_columns))
        settings = lp_settings(a)
        I = read_instance(SMALL)
        everything = {t: {f: 1 for f in I.wps + I.dps} for t in I.periods}
        few = {t: {f: int(f in (I.wps[0], I.dps[0], I.dps[1])) for f in I.wps + I.dps}
               for t in I.periods}
        local = LPStageState(I, settings)          # one process
        canonical = LPStageState(I, settings)      # merged pools of the workers
        pool = LPWorkerPool(SMALL, I.source_sha256, settings,
                            [(t, s) for t in I.periods for s in I.scenarios], 3,
                            a.pricing_engine, a.pricing_max_columns)
        try:
            for stage, design in enumerate((everything, few), start=1):
                deadline = time.monotonic() + 600.
                with contextlib.redirect_stdout(io.StringIO()):
                    one = local.solve_all(_tasks(I, design), deadline)
                many = pool.solve_all(_tasks(I, design), canonical.e1_pools, deadline)
                for pair in one:
                    r1, rn = one[pair]['rec'], many[pair]['rec']
                    with self.subTest(stage=stage, pair=pair):
                        self.assertEqual(r1['status'], 'LP_DUAL_CERTIFIED')
                        self.assertEqual(rn['status'], r1['status'])
                        self.assertTrue(math.isclose(rn['objective'], r1['objective'],
                                                     rel_tol=1e-9, abs_tol=1e-6))
                        self.assertTrue(math.isclose(rn['constant'], r1['constant'],
                                                     rel_tol=1e-9, abs_tol=1e-6))
                        for f in I.wps + I.dps:
                            self.assertTrue(math.isclose(rn['coefficients'][f], r1['coefficients'][f],
                                                         rel_tol=1e-9, abs_tol=1e-6))
                        self.assertEqual(rn['steps'], r1['steps'])
                        self.assertEqual(many[pair]['pool_hit'], one[pair]['pool_hit'])
                        self.assertEqual([k for k, _ in many[pair]['e1_added']],
                                         [k for k, _ in one[pair]['e1_added']])
                _merge(local, I, one)
                _merge(canonical, I, many)
                self.assertEqual({t: list(p) for t, p in local.e1_pools.items()},
                                 {t: list(p) for t, p in canonical.e1_pools.items()})
            self.assertTrue(any(local.e1_pools[t] for t in I.periods))   # the rule was exercised
            self.assertTrue(all(m is None or m > 0 for m in pool.peak_private_mb))
        finally:
            pool.close()
        self.assertEqual(multiprocessing.active_children(), [])

    def test_a_worker_that_cannot_start_stops_the_run(self):
        with self.assertRaises(Exception):
            LPWorkerPool(SMALL, 'not-the-instance-hash', {}, [(1, 's')], 2, 'labeling', 20)
        self.assertEqual(multiprocessing.active_children(), [])


def _rows(path):
    with open(path, newline='', encoding='utf-8') as handle:
        return list(csv.DictReader(handle))


@unittest.skipUnless(_runtime_available(), 'native runtime or Gurobi unavailable')
class Runs(unittest.TestCase):
    def _run(self, tmp, workers):
        from backend import NativeBCPBackend
        from native_ipsp import NativeIPSP
        ip_sp = NativeBCPBackend(NativeIPSP(), workers=1)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                return run(parser().parse_args(['--solve', '--data', str(TINY), '--output', tmp,
                                                '--wall', '3000', '--threads', '1',
                                                '--lp-workers', str(workers)]), ip_sp)
        finally:
            ip_sp.close()

    def test_workers_certify_the_same_optimum_along_the_same_iterations(self):
        keep = ('iteration', 'LB', 'UB', 'gap', 'new_cuts', 'lp_cuts', 'ip_cuts', 'lp_total_slack')
        out = {}
        for workers in (1, 2):
            with tempfile.TemporaryDirectory() as tmp:
                r = self._run(tmp, workers)
                out[workers] = (r, [{k: row[k] for k in keep} for row in _rows(Path(tmp) / 'iterations.csv')])
        for workers, (r, _) in out.items():
            with self.subTest(workers=workers):
                self.assertEqual(r['status'], 'CERTIFIED_GAP')
                self.assertAlmostEqual(r['UB'], TINY_OPTIMUM, delta=1e-6)
                self.assertIn('1e-06', r['gap_milestones'])
                self.assertLessEqual(r['gap_milestones']['1e-06']['elapsed_seconds'], r['time_seconds'])
        self.assertEqual(out[1][1], out[2][1])
        self.assertEqual((out[1][0]['lp_workers_used'], out[2][0]['lp_workers_used']), (1, 1))  # T*S = 1
        self.assertEqual(multiprocessing.active_children(), [])


if __name__ == '__main__':
    unittest.main()
