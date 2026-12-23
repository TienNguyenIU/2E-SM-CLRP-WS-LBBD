from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from native_ipsp import NativeIPSP, NativeResult, PRICING_ERROR_RE, DEFAULT_EXE
import backend as backend_mod
from backend import NativeBCPBackend

INSTANCES = HERE / 'instances'


class FakeInstance:
    source_sha256 = 'abc'
    wps = ('WP1', 'WP2')
    dps = ('DP1', 'DP2')
    customers = ('C1', 'C2')
    scenarios = ('S1', 'S2')
    periods = (1,)


def bare_native(custom=True):
    n = object.__new__(NativeIPSP)
    n.custom_co2 = custom
    return n


def raw_response(status='OPTIMAL', **kw):
    raw = {'schema': 'A_JOINT_IP_SP_RESPONSE_V2', 'source_sha256': 'abc', 'period': 1,
           'scenario': 'S1', 'fleet_scope': 'UNLIMITED_E1_EXACT_ENUMERATED_PATTERNS',
           'status': status, 'e2_custom_resource_active': True, 'search_completed': True,
           'native_optimality_proven': status == 'OPTIMAL',
           'native_lower_bound_proven': status in ('OPTIMAL', 'FEASIBLE_BOUND', 'CUTOFF_BOUND'),
           'certified_lb': 100.0, 'primal_incumbent_objective': 100.0,
           'E1': [{'wp': 'WP1', 'path': ['WP1', 'DP1', 'WP1'], 'deliveries': {'DP1': 5.0}}],
           'E2': [{'dp': 'DP1', 'path': ['DP1', 'C1', 'DP1']}]}
    raw.update(kw)
    return raw


def ok_audit(objective=100.0):
    return lambda E1, E2: {'valid': True, 'objective': objective}


class InterpretTests(unittest.TestCase):
    I = FakeInstance()

    def interp(self, raw, audit=None, cutoff=None, custom=True):
        return bare_native(custom)._interpret(self.I, 1, 'S1', ['WP1'], ['DP1'], raw, 1.0,
                                              audit if audit is not None else ok_audit(), cutoff)

    def test_optimal_audited(self):
        r = self.interp(raw_response())
        self.assertEqual(r.status, 'OPTIMAL'); self.assertEqual(r.lb, 100.0); self.assertEqual(r.ub, 100.0)

    def test_optimal_without_completed_tree_is_downgraded(self):
        r = self.interp(raw_response(search_completed=False, certified_lb=90.0))
        self.assertEqual(r.status, 'FEASIBLE_BOUND'); self.assertEqual(r.lb, 90.0)

    def test_objective_mismatch_fails_closed(self):
        r = self.interp(raw_response(), audit=ok_audit(100.5))
        self.assertEqual(r.status, 'UNRESOLVED'); self.assertIsNone(r.lb)

    def test_invalid_audit_fails_closed(self):
        r = self.interp(raw_response(), audit=lambda E1, E2: {'valid': False})
        self.assertEqual(r.status, 'UNRESOLVED')

    def test_custom_resource_inactive_fails_closed(self):
        r = self.interp(raw_response(e2_custom_resource_active=False))
        self.assertEqual(r.status, 'UNRESOLVED'); self.assertEqual(r.reason, 'E2_CUSTOM_RESOURCE_INACTIVE')

    def test_provenance_mismatch(self):
        r = self.interp(raw_response(scenario='S2'))
        self.assertEqual(r.reason, 'RESPONSE_PROVENANCE')

    def test_infeasible_needs_no_cutoff(self):
        raw = raw_response('PROVEN_INFEASIBLE', infeasibility_certificate_valid=True)
        self.assertEqual(self.interp(raw).status, 'PROVEN_INFEASIBLE')
        self.assertEqual(self.interp(raw, cutoff=120.).status, 'UNRESOLVED')

    def test_no_better_than_cutoff_needs_cutoff(self):
        lb = 120. - (2e-6 + 2e-9 * 120.)          # what Main.cpp reports for this proof
        raw = raw_response('NO_BETTER_THAN_CUTOFF', no_better_than_cutoff=True, certified_lb=lb)
        self.assertEqual(self.interp(raw).status, 'UNRESOLVED')
        r = self.interp(raw, cutoff=120.)
        self.assertEqual(r.status, 'NO_BETTER_THAN_CUTOFF'); self.assertAlmostEqual(r.lb, lb)

    def test_cutoff_proof_must_sit_at_the_cutoff(self):
        for lb in (119.9, 125.0):
            raw = raw_response('NO_BETTER_THAN_CUTOFF', no_better_than_cutoff=True, certified_lb=lb)
            r = self.interp(raw, cutoff=120.)
            self.assertEqual(r.status, 'UNRESOLVED'); self.assertIn('CERTIFICATE_INCONSISTENT', r.reason)

    def test_lb_above_audited_ub_fails_closed(self):
        for status in ('OPTIMAL', 'FEASIBLE_BOUND'):
            r = self.interp(raw_response(status, certified_lb=150.0))
            self.assertEqual(r.status, 'FEASIBLE_PRIMAL_ONLY', status)
            self.assertIsNone(r.lb); self.assertEqual(r.ub, 100.0)
            self.assertIn('CERTIFICATE_INCONSISTENT', r.reason)

    def test_optimal_claim_with_open_gap_is_downgraded(self):
        r = self.interp(raw_response(certified_lb=90.0))      # completed tree, but gap 10
        self.assertEqual(r.status, 'FEASIBLE_BOUND'); self.assertEqual(r.lb, 90.0)
        r = self.interp(raw_response(certified_lb=100.0 - 1e-6))   # within BaPCod tolerance
        self.assertEqual(r.status, 'OPTIMAL')

    def test_nonfinite_numbers_are_never_bounds(self):
        r = self.interp(raw_response(certified_lb=float('nan')))
        self.assertEqual(r.status, 'FEASIBLE_PRIMAL_ONLY'); self.assertIsNone(r.lb)
        r = self.interp(raw_response(primal_incumbent_objective=float('inf')))
        self.assertEqual(r.status, 'UNRESOLVED')
        raw = raw_response('CUTOFF_BOUND', cutoff_bound=True, certified_lb=float('-inf'))
        self.assertEqual(self.interp(raw, cutoff=120.).status, 'UNRESOLVED')

    def test_cutoff_bound_must_not_exceed_cutoff(self):
        raw = raw_response('CUTOFF_BOUND', cutoff_bound=True, certified_lb=125.0)
        self.assertEqual(self.interp(raw, cutoff=120.).status, 'UNRESOLVED')
        raw['certified_lb'] = 110.0
        r = self.interp(raw, cutoff=120.)
        self.assertEqual(r.status, 'CUTOFF_BOUND'); self.assertEqual(r.lb, 110.0)

    def test_pricing_error_messages_detected(self):
        for msg in ('RCSP functor error: could not properly terminate the pricing',
                    'RCSP meta-solver error in recordPathSolution() : label'):
            self.assertTrue(PRICING_ERROR_RE.search(msg))
        self.assertIsNone(PRICING_ERROR_RE.search('RCSP WARNING: pure arc cost'))


class FakeNative:
    def __init__(self, results):
        self.results = list(results); self.calls = []

    def solve(self, I, t, s, wps, dps, *, time_limit, cutoff=None, audit=None, trip_bounds=None, process_deadline=None):
        self.calls.append({'t': t, 's': s, 'cutoff': cutoff, 'trip_bounds': trip_bounds})
        return self.results.pop(0)


class BackendTests(unittest.TestCase):
    I = FakeInstance()
    state = {'WP1': 1, 'WP2': 0, 'DP1': 1, 'DP2': 0}
    seed = {'E1': [{'wp': 'WP1'}], 'E2': [{'dp': 'DP1'}]}

    def setUp(self):
        self._rb = backend_mod.route_lower_bounds
        self._audit = backend_mod.audit_sp
        backend_mod.route_lower_bounds = lambda I, t, s, state, **k: {
            'status': 'CERTIFIED_LOWER_BOUND_OR_VOLUME_FALLBACK', 'Gamma1': 1, 'Gamma2': 2}
        backend_mod.audit_sp = lambda I, t, s, wps, dps, E1, E2: {'valid': True, 'objective': 120.0}

    def tearDown(self):
        backend_mod.route_lower_bounds = self._rb
        backend_mod.audit_sp = self._audit

    def call(self, be, s='S1', **kw):
        return be(self.I, 1, s, self.state, deadline=time.monotonic() + 100, **kw)

    def test_optimal_maps_to_certified(self):
        fake = FakeNative([NativeResult('OPTIMAL', lb=100.0 - 1e-6, ub=100.0, E1=['e1'], E2=['e2'])])
        r = self.call(NativeBCPBackend(fake))
        self.assertEqual(r.status, 'OPTIMAL_CERTIFIED'); self.assertEqual(r.upper_bound, 100.0)
        self.assertEqual(fake.calls[0]['trip_bounds'], (1, 2)); self.assertIsNone(fake.calls[0]['cutoff'])

    def test_seed_becomes_cutoff_and_proof(self):
        fake = FakeNative([NativeResult('NO_BETTER_THAN_CUTOFF', lb=120.0 - 2.24e-6)])
        r = self.call(NativeBCPBackend(fake), inherited_seed=self.seed)
        self.assertEqual(fake.calls[0]['cutoff'], 120.0)
        self.assertEqual(r.status, 'OPTIMAL_CERTIFIED'); self.assertEqual(r.upper_bound, 120.0)
        self.assertLessEqual(r.lower_bound, 120.0); self.assertEqual(r.E1, self.seed['E1'])

    def test_optimal_with_open_gap_is_not_certified(self):
        fake = FakeNative([NativeResult('OPTIMAL', lb=90.0, ub=100.0, E1=['e1'], E2=['e2']),
                           NativeResult('OPTIMAL', lb=100.0, ub=100.0, E1=['e1'], E2=['e2'])])
        be = NativeBCPBackend(fake)
        r = self.call(be)
        self.assertEqual(r.status, 'UNRESOLVED'); self.assertIsNone(r.lower_bound)
        self.assertEqual(be.stats['certificate_inconsistencies'], 1)
        r = self.call(be)
        self.assertEqual(len(fake.calls), 2); self.assertEqual(r.status, 'OPTIMAL_CERTIFIED')

    def test_bound_above_audited_seed_fails_closed(self):
        fake = FakeNative([NativeResult('OPTIMAL', lb=130.0, ub=130.0, E1=['a'], E2=['b'])])
        be = NativeBCPBackend(fake)
        r = self.call(be, inherited_seed=self.seed)
        self.assertEqual(r.status, 'UNRESOLVED'); self.assertIsNone(r.lower_bound)
        self.assertEqual(r.upper_bound, 120.0)
        self.assertEqual(be.stats['certificate_inconsistencies'], 1)
        self.assertEqual(be.stats['unresolved_reasons'], {'CERTIFICATE_INCONSISTENT': 1})

    def test_infeasible_contradicting_audited_seed(self):
        fake = FakeNative([NativeResult('PROVEN_INFEASIBLE')])
        be = NativeBCPBackend(fake)
        r = self.call(be, inherited_seed=self.seed)
        self.assertEqual(r.status, 'UNRESOLVED'); self.assertEqual(r.upper_bound, 120.0)
        self.assertEqual(be.stats['certificate_inconsistencies'], 1)

    def test_cached_cutoff_proof_keeps_its_plan(self):
        seed_a = {'E1': [{'wp': 'WP1', 'plan': 'a'}], 'E2': [{'dp': 'DP1'}]}
        seed_b = {'E1': [{'wp': 'WP1', 'plan': 'b'}], 'E2': [{'dp': 'DP1'}]}
        backend_mod.audit_sp = lambda I, t, s, wps, dps, E1, E2: {
            'valid': True, 'objective': 120.0 if E1 == seed_a['E1'] else 130.0}
        fake = FakeNative([NativeResult('NO_BETTER_THAN_CUTOFF', lb=120.0 - 2.24e-6)])
        be = NativeBCPBackend(fake)
        self.call(be, inherited_seed=seed_a)
        r = self.call(be, inherited_seed=seed_b)              # cached proof, another seed
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(r.status, 'OPTIMAL_CERTIFIED')
        self.assertEqual(r.upper_bound, 120.0); self.assertEqual(r.E1, seed_a['E1'])

    def test_cache_is_per_instance(self):
        class OtherInstance(FakeInstance):
            source_sha256 = 'other'
        fake = FakeNative([NativeResult('OPTIMAL', lb=100.0, ub=100.0, E1=['a'], E2=['b']),
                           NativeResult('OPTIMAL', lb=101.0, ub=101.0, E1=['c'], E2=['d'])])
        be = NativeBCPBackend(fake)
        be(self.I, 1, 'S1', self.state, deadline=time.monotonic() + 100)
        r = be(OtherInstance(), 1, 'S1', self.state, deadline=time.monotonic() + 100)
        self.assertEqual(len(fake.calls), 2); self.assertEqual(r.upper_bound, 101.0)

    def test_early_accept_skips_native(self):
        fake = FakeNative([])
        r = self.call(NativeBCPBackend(fake), inherited_seed=self.seed, theta=125.0)
        self.assertEqual(r.status, 'EARLY_ACCEPT_FEASIBLE'); self.assertIsNone(r.lower_bound)
        self.assertEqual(r.upper_bound, 120.0); self.assertEqual(fake.calls, [])

    def test_seed_above_theta_is_solved(self):
        fake = FakeNative([NativeResult('OPTIMAL', lb=110.0, ub=110.0, E1=['a'], E2=['b'])])
        r = self.call(NativeBCPBackend(fake), inherited_seed=self.seed, theta=100.0)
        self.assertEqual(r.status, 'OPTIMAL_CERTIFIED'); self.assertEqual(r.upper_bound, 110.0)

    def test_structural_infeasibility(self):
        backend_mod.route_lower_bounds = lambda I, t, s, state, **k: {
            'status': 'STRUCTURAL_DP_CAPACITY', 'Gamma1': 1, 'Gamma2': 2}
        fake = FakeNative([])
        r = self.call(NativeBCPBackend(fake))
        self.assertEqual(r.status, 'PROVEN_INFEASIBLE'); self.assertEqual(fake.calls, [])

    def test_time_limit_bound_and_seed_plan(self):
        fake = FakeNative([NativeResult('CUTOFF_BOUND', lb=105.0)])
        r = self.call(NativeBCPBackend(fake), inherited_seed=self.seed)
        self.assertEqual(r.status, 'NODE_LIMIT_OR_GLOBAL_TIME'); self.assertEqual(r.lower_bound, 105.0)
        self.assertEqual(r.upper_bound, 120.0)

    def test_primal_only_is_not_a_bound(self):
        fake = FakeNative([NativeResult('FEASIBLE_PRIMAL_ONLY', ub=130.0, E1=['x'], E2=['y'])])
        r = self.call(NativeBCPBackend(fake))
        self.assertEqual(r.status, 'UNRESOLVED'); self.assertIsNone(r.lower_bound)
        self.assertEqual(r.upper_bound, 130.0)

    def test_certified_result_is_cached(self):
        fake = FakeNative([NativeResult('OPTIMAL', lb=100.0, ub=100.0, E1=['a'], E2=['b'])])
        be = NativeBCPBackend(fake)
        self.call(be); r = self.call(be)
        self.assertEqual(len(fake.calls), 1); self.assertEqual(r.status, 'OPTIMAL_CERTIFIED')

    def test_large_e1_universe_is_unresolved_without_fallback(self):
        fake = FakeNative([])
        be = NativeBCPBackend(fake, e1_pattern_limit=0)
        r = self.call(be, inherited_seed=self.seed, theta=50.0)
        self.assertEqual(fake.calls, [])                       # BaPCod is not called
        self.assertEqual(r.status, 'UNRESOLVED'); self.assertIsNone(r.lower_bound)
        self.assertEqual(r.upper_bound, 120.0)
        self.assertEqual(r.stats['reason'], 'E1_UNIVERSE_ABOVE_NATIVE_LIMIT')
        self.assertEqual(be.stats['unresolved_reasons'], {'E1_UNIVERSE_ABOVE_NATIVE_LIMIT': 1})

    def test_native_failure_is_unresolved_without_fallback(self):
        fake = FakeNative([NativeResult('UNRESOLVED', reason='E1_ROUTE_MASTER_BUILD_FAILED')])
        be = NativeBCPBackend(fake)
        r = self.call(be)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(r.status, 'UNRESOLVED'); self.assertIsNone(r.lower_bound)
        self.assertIsNone(r.upper_bound)
        self.assertEqual(r.stats['reason'], 'E1_ROUTE_MASTER_BUILD_FAILED')
        self.assertEqual(be.stats['unresolved_reasons'], {'E1_ROUTE_MASTER_BUILD_FAILED': 1})

    def test_repeated_interrupted_solve_is_monotone(self):
        fake = FakeNative([NativeResult('FEASIBLE_BOUND', lb=105.0, ub=115.0, E1=['b1'], E2=['b2']),
                           NativeResult('CUTOFF_BOUND', lb=100.0)])
        be = NativeBCPBackend(fake)
        r1 = self.call(be, inherited_seed=self.seed)          # seed 120 -> native plan 115
        self.assertEqual(r1.status, 'NODE_LIMIT_OR_GLOBAL_TIME'); self.assertEqual(r1.upper_bound, 115.0)
        r2 = self.call(be, inherited_seed=self.seed)          # repeat of the same design
        self.assertEqual(fake.calls[1]['cutoff'], 115.0)
        self.assertEqual(r2.lower_bound, 105.0)               # monotone certified LB
        self.assertEqual(r2.upper_bound, 115.0); self.assertEqual(r2.E1, ['b1'])

    def test_full_design_prefetch(self):
        import threading

        class TwoPeriods(FakeInstance):
            periods = (1, 2)

        class ConstNative:
            def __init__(self):
                self.calls = []; self.lock = threading.Lock()

            def solve(self, I, t, s, wps, dps, *, time_limit, cutoff=None, audit=None, trip_bounds=None, process_deadline=None):
                with self.lock:
                    self.calls.append((t, s))
                return NativeResult('OPTIMAL', lb=100.0, ub=100.0, E1=['a'], E2=['b'])

        I = TwoPeriods(); fake = ConstNative()
        be = NativeBCPBackend(fake, workers=3)
        be.observe_master({1: dict(self.state), 2: dict(self.state)})
        for t in I.periods:
            for s in I.scenarios:
                r = be(I, t, s, self.state, deadline=time.monotonic() + 100)
                self.assertEqual(r.status, 'OPTIMAL_CERTIFIED')
        be.close()
        self.assertEqual(sorted(fake.calls), [(1, 'S1'), (1, 'S2'), (2, 'S1'), (2, 'S2')])
        self.assertEqual(be.stats['prefetch_submitted'], 3)   # every other (t, s) of the design
        self.assertEqual(be.stats['native_solves'], 4)

    def test_no_open_echelon(self):
        fake = FakeNative([])
        r = NativeBCPBackend(fake)(self.I, 1, 'S1', {'WP1': 0, 'WP2': 0, 'DP1': 1, 'DP2': 0},
                                   deadline=time.monotonic() + 10)
        self.assertEqual(r.status, 'PROVEN_INFEASIBLE')


class E1DominanceTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from lbbd.instance import read_instance
        cls.I = read_instance(INSTANCES / 'instance_5_4_8_15_5.json')

    def setUp(self):
        self._rb = backend_mod.route_lower_bounds
        self._audit = backend_mod.audit_sp
        backend_mod.route_lower_bounds = lambda I, t, s, state, **k: {
            'status': 'CERTIFIED_LOWER_BOUND_OR_VOLUME_FALLBACK', 'Gamma1': 1, 'Gamma2': 2}
        backend_mod.audit_sp = lambda I, t, s, wps, dps, E1, E2: {'valid': True, 'objective': 120.0}

    def tearDown(self):
        backend_mod.route_lower_bounds = self._rb
        backend_mod.audit_sp = self._audit

    def nearest(self, w, k):
        return sorted(self.I.dps, key=lambda d: self.I.distance(w, d))[:k]

    def test_kept_orders_reach_every_optimum(self):
        import itertools
        import random
        from lbbd.e1_dominance import kept_orders
        from lbbd.routes import make_e1_pattern
        I = self.I; t = I.periods[0]; rng = random.Random(3)
        for w in I.wps[:2]:
            dps = self.nearest(w, 5)
            kept = kept_orders(I, t, w, dps)
            self.assertLess(sum(map(len, kept.values())), 325)          # something was pruned
            for r in range(1, 6):
                for S in itertools.combinations(dps, r):
                    every = [make_e1_pattern(I, t, w, p) for p in itertools.permutations(S)]
                    ours = [make_e1_pattern(I, t, w, p) for p in kept[frozenset(S)]]
                    qs = [[I.q1 * (i == j) for j in range(r)] for i in range(r)]
                    for _ in range(8):
                        x = [rng.random() ** 3 for _ in range(r)]
                        qs.append([I.q1 * rng.random() * v / (sum(x) or 1.) for v in x])
                    for q in qs:
                        def cost(p):
                            by = dict(zip(p.stops, p.quantity_costs))
                            return p.fixed_cost + sum(by[d] * v for d, v in zip(S, q))
                        self.assertAlmostEqual(min(map(cost, ours)), min(map(cost, every)),
                                               delta=1e-9 * min(map(cost, every)))

    def test_kept_set_is_exactly_the_non_dominated_orders(self):
        import itertools
        from lbbd.e1_dominance import _distances, dominance_ratio, dominates, kept_orders, kept_orders_one_wp
        I = self.I; t = I.periods[0]; w = I.wps[0]; m = dominance_ratio(I, t)
        six = tuple(sorted(self.nearest(w, 6)))
        dw, dd = _distances(I, w, six)
        raw = kept_orders_one_wp(dw, dd, m, orders=True)

        def label(order):                     # the search's arithmetic, complete trip
            L = 0.; p = [0.] * len(six); prev = None
            for i in order:
                L = L + (dw[i] if prev is None else dd[prev][i]); p[i] = L; prev = i
            return L + dw[prev], tuple(p)
        for S, orders in raw.items():
            every = {o: label(o) for o in itertools.permutations(sorted(S))}
            kept = {o: every[o] for o in orders}
            for o, (L, p) in kept.items():
                self.assertFalse(any(dominates(L2, p2, L, p, m) for L2, p2 in every.values()), o)
            for o, (L, p) in every.items():
                if o not in kept:
                    self.assertTrue(any(dominates(L2, p2, L, p, m) for L2, p2 in kept.values()), o)
        dps = tuple(sorted(I.dps))
        kept = kept_orders(I, t, w, dps)
        perm = list(reversed(dps))
        dw, dd = _distances(I, w, perm)
        raw = kept_orders_one_wp(dw, dd, dominance_ratio(I, t), orders=True)
        other = {frozenset(perm[i] for i in s): sorted(tuple(perm[i] for i in o) for o in v)
                 for s, v in raw.items()}
        self.assertEqual(other, {s: sorted(v) for s, v in kept.items()})

    def test_counts_shortcuts_and_limit(self):
        from lbbd import e1_dominance as ed
        I = self.I; t = I.periods[0]
        self.assertEqual(ed.complete_universe(1, 8), 109_600)
        self.assertEqual(ed.count_kept_patterns(I, t, ['WP1'], ['DP1', 'DP2']), 4)   # nothing to prune
        n8 = ed.count_kept_patterns(I, t, ['WP1'], I.dps)
        self.assertEqual(n8, sum(map(len, ed.kept_orders(I, t, 'WP1', I.dps).values())))
        self.assertLess(n8, 1000)
        self.assertEqual(ed.count_kept_patterns(I, t, I.wps, I.dps),
                         sum(ed.count_kept_patterns(I, t, [w], I.dps) for w in I.wps))
        ed._CACHE.clear()
        self.assertGreater(ed.count_kept_patterns(I, t, ['WP1'], I.dps, limit=100), 100)  # stops early
        self.assertEqual(ed.count_kept_patterns(I, t, ['WP1'], I.dps), n8)              # then exact

        class NoKmCost:
            w_c = 0.; w_e = 0.; a1 = 0.72834; b1 = 2.0679e-05; q1 = 150.; e1_rates = {1: 3.35}
        self.assertIsNone(ed.dominance_ratio(NoKmCost(), 1))

    def test_backend_sizes_by_the_kept_patterns(self):
        from lbbd.e1_dominance import complete_universe, count_kept_patterns
        I = self.I; t = I.periods[0]; s = I.scenarios[0]
        state = {f: int(f == 'WP1' or f in I.dps) for f in list(I.wps) + list(I.dps)}
        kept = count_kept_patterns(I, t, ['WP1'], I.dps)
        fake = FakeNative([NativeResult('OPTIMAL', lb=100.0, ub=100.0, E1=['a'], E2=['b'],
                                        raw={'e1_route_patterns': kept})])
        fake.e1_pattern_set = backend_mod.NONDOMINATED_E1
        be = NativeBCPBackend(fake, e1_pattern_limit=kept)          # all 109 600 orders would not fit
        r = be(I, t, s, state, deadline=time.monotonic() + 100)
        self.assertEqual(r.status, 'OPTIMAL_CERTIFIED'); self.assertEqual(len(fake.calls), 1)
        self.assertLess(kept, complete_universe(1, len(I.dps)))
        be = NativeBCPBackend(fake, e1_pattern_limit=kept - 1)
        r = be(I, t, s, state, deadline=time.monotonic() + 100)
        self.assertEqual(r.stats['reason'], 'E1_UNIVERSE_ABOVE_NATIVE_LIMIT')
        self.assertEqual(len(fake.calls), 1)

    def test_pattern_count_mismatch_drops_the_certificate(self):
        I = FakeInstance(); state = {'WP1': 1, 'WP2': 0, 'DP1': 1, 'DP2': 0}
        fake = FakeNative([NativeResult('OPTIMAL', lb=100.0, ub=100.0, E1=['a'], E2=['b'],
                                        raw={'e1_route_patterns': 7}),
                           NativeResult('OPTIMAL', lb=100.0, ub=100.0, E1=['a'], E2=['b'],
                                        raw={'e1_route_patterns': 1})])
        be = NativeBCPBackend(fake)                       # every order: 1 WP + 1 DP = 1 pattern
        r = be(I, 1, 'S1', state, deadline=time.monotonic() + 100)
        self.assertEqual(r.status, 'UNRESOLVED'); self.assertIsNone(r.lower_bound)
        self.assertEqual(r.upper_bound, 100.0)
        self.assertIn('E1_PATTERN_COUNT_MISMATCH', r.stats['reason'])
        self.assertFalse(r.stats['more_budget_can_help'])
        self.assertEqual(be.stats['e1_count_mismatches'], 1)
        r = be(I, 1, 'S2', state, deadline=time.monotonic() + 100)
        self.assertEqual(r.status, 'OPTIMAL_CERTIFIED')

    def test_pruning_exe_must_report_its_pattern_count(self):
        I = FakeInstance(); state = {'WP1': 1, 'WP2': 0, 'DP1': 1, 'DP2': 0}
        fake = FakeNative([NativeResult('OPTIMAL', lb=100.0, ub=100.0, E1=['a'], E2=['b']),
                           NativeResult('PROVEN_INFEASIBLE'),
                           NativeResult('UNRESOLVED', reason='NATIVE_SOLVER_EXCEPTION',
                                        raw={'e1_route_patterns': 0}),
                           NativeResult('OPTIMAL', lb=100.0, ub=100.0, E1=['a'], E2=['b'],
                                        raw={'e1_route_patterns': 1})])
        fake.e1_pattern_set = backend_mod.NONDOMINATED_E1
        be = NativeBCPBackend(fake)
        r = be(I, 1, 'S1', state, deadline=time.monotonic() + 100)
        self.assertEqual(r.status, 'UNRESOLVED'); self.assertIsNone(r.lower_bound)
        self.assertEqual(r.upper_bound, 100.0)
        self.assertIn('E1_PATTERN_COUNT_MISMATCH', r.stats['reason'])
        r = be(I, 1, 'S2', state, deadline=time.monotonic() + 100)    # no infeasibility proof either
        self.assertEqual(r.status, 'UNRESOLVED')
        self.assertIn('E1_PATTERN_COUNT_MISMATCH', r.stats['reason'])
        self.assertEqual(be.stats['e1_count_mismatches'], 2)
        state2 = {'WP1': 0, 'WP2': 1, 'DP1': 1, 'DP2': 0}
        r = be(I, 1, 'S1', state2, deadline=time.monotonic() + 100)
        self.assertEqual(r.status, 'UNRESOLVED')
        self.assertNotIn('E1_PATTERN_COUNT_MISMATCH', r.stats['reason'])
        self.assertEqual(be.stats['e1_count_mismatches'], 2)
        r = be(I, 1, 'S2', state2, deadline=time.monotonic() + 100)
        self.assertEqual(r.status, 'OPTIMAL_CERTIFIED')


class CommandLineTests(unittest.TestCase):

    def test_final_configuration_defaults(self):
        import run_direction2 as rd
        a = rd.build_parser().parse_args(['--data', str(INSTANCES / 'instance_tiny_1_1_2_4_1.json')])
        self.assertEqual(a.elastic_penalty, 1e5); self.assertTrue(a.ip_sp_cache)
        self.assertEqual(a.native_cuts, 'both')
        self.assertEqual(a.gap, 1e-6); self.assertIsNone(a.sp_wall)
        self.assertEqual((a.native_workers, a.native_e1_pattern_limit, a.native_memory_gb), (0, 0, 0.))
        self.assertEqual(a.data.parent, INSTANCES)
        self.assertEqual(rd.validate(a), {})

    def test_machine_sized_settings(self):
        import run_direction2 as rd
        from lbbd.instance import read_instance
        I = read_instance(INSTANCES / 'instance_5_4_8_15_5.json')
        ram = {'total_bytes': 256 * 2**30, 'available_bytes': 240 * 2**30}
        a = rd.build_parser().parse_args(['--data', 'x.json', '--wall', '259200'])
        res = rd.resolve_resources(a, I, ram=ram, cpus=64)
        self.assertEqual(res['ip_sp_wall_base'], 3000.)
        self.assertEqual(res['native_workers'], 25)                  # T*S = 25 < 62 cores
        from lbbd.lp_parallel import LP_WORKER_RESERVE_MB
        self.assertEqual((res['lp_workers'], res['master_threads']), (25, 16))
        self.assertAlmostEqual(res['native_memory_capacity_gb'],
                               0.8 * (240. - 25 * LP_WORKER_RESERVE_MB / 1024.), delta=0.01)
        self.assertGreater(res['native_e1_pattern_limit'], 438_400)  # 4 WPs + 8 DPs fit
        laptop = rd.resolve_resources(a, I, ram={'total_bytes': 14 * 2**30,
                                                 'available_bytes': 4 * 2**30}, cpus=12)
        self.assertEqual((laptop['native_workers'], laptop['native_e1_pattern_limit']), (10, 50_000))
        self.assertEqual(laptop['lp_workers'], min(10, int(0.5 * 4096 / LP_WORKER_RESERVE_MB)))
        self.assertEqual(laptop['master_threads'], 10)
        one = rd.resolve_resources(rd.build_parser().parse_args(
            ['--data', 'x.json', '--lp-workers', '1', '--master-threads', '4']), I, ram=ram, cpus=64)
        self.assertEqual((one['lp_workers'], one['master_threads'], one['lp_workers_reserve_gb']), (1, 4, 0.))
        self.assertAlmostEqual(one['native_memory_capacity_gb'], 192., delta=0.01)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            rd.validate(rd.build_parser().parse_args(['--data', 'x.json', '--lp-workers', '-1']))
        b = rd.build_parser().parse_args(['--data', 'x.json', '--native-workers', '3',
                                          '--native-e1-pattern-limit', '7000', '--native-memory-gb', '8',
                                          '--sp-wall', '600'])
        res = rd.resolve_resources(b, I, ram=ram, cpus=64)
        self.assertEqual((res['native_workers'], res['native_e1_pattern_limit'], res['ip_sp_wall_base']),
                         (3, 7000, 600.))
        self.assertAlmostEqual(res['native_memory_capacity_gb'], 8.)

    def test_removed_switches_are_rejected(self):
        import run_direction2 as rd
        for flag in (['--enhance-v4-progressive'], ['--v4-ub-gap', '0.02'], ['--hamming-ip-cuts'],
                     ['--monotone-ip-cuts'], ['--ip-stage-every', '3'], ['--no-python-fallback'],
                     ['--strong-branching', '8'], ['--max-nodes', '10'], ['--no-lp'],
                     ['--rmp-heuristic-seconds', '5'], ['--no-early-accept'], ['--no-trip-floors'],
                     ['--native-time-cap', '60'], ['--no-native-prefetch'],
                     ['--enhance-v2-lp-counts'], ['--lp-sp-cuts'],
                     ['--incomplete-retries', '1'], ['--retry-lp-wall-factor', '2.0']):
            with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    rd.build_parser().parse_args(['--data', 'x.json'] + flag)


class SelfContainedTests(unittest.TestCase):
    PATTERNS = (r'Capstone_Full_WS_LBBD', r'D1_snapshot', r'\bfull_bcp\b', r'\bbaseline_contract\b',
                r'^\s*(from|import)\s+(outer|source|full_bcp)\b', r'solve_bcp')

    def test_no_direction1_code_or_paths(self):
        files = list(HERE.glob('*.py')) + list(HERE.glob('*.ps1'))
        for sub in ('lbbd', 'tests', 'tools'):
            files += list((HERE / sub).glob('*.py')) + list((HERE / sub).glob('*.ps1'))
        me = Path(__file__).resolve()
        hits = [f'{p.relative_to(HERE)}: {m.group(0)!r}'
                for p in files if p.resolve() != me
                for pat in self.PATTERNS
                for m in re.finditer(pat, p.read_text(encoding='utf-8'), flags=re.M)]
        self.assertEqual(hits, [])

    def test_no_python_bcp_modules(self):
        for name in ('engine.py', 'enumeration.py', 'separation.py'):
            self.assertFalse((HERE / 'lbbd' / name).exists(), name)
        import lbbd.labeling as labeling, lbbd.heuristics as heuristics
        self.assertFalse(hasattr(labeling, 'eliminable_arcs') or hasattr(labeling, 'enumerate_routes'))
        self.assertFalse(hasattr(heuristics, 'restricted_master_ip'))


@unittest.skipUnless(Path(DEFAULT_EXE).is_file(), 'native runtime unavailable')
class PreflightTests(unittest.TestCase):
    def test_preflight_writes_direction2_manifest(self):
        import run_direction2 as rd
        with tempfile.TemporaryDirectory(prefix='d2_preflight_') as tmp, \
                contextlib.redirect_stdout(io.StringIO()):
            r = rd.main(['--data', str(INSTANCES / 'instance_tiny_1_1_2_4_1.json'), '--output', tmp])
            m = json.loads((Path(tmp) / 'manifest.json').read_text(encoding='utf-8'))
            self.assertTrue((Path(tmp) / 'direction2_backend.json').is_file())
        self.assertEqual(r['status'], 'PREFLIGHT_PASS')
        self.assertEqual(m['direction'], 2); self.assertEqual(m['ip_sp_backend'], 'BAPCOD_NATIVE_BCP')
        self.assertTrue(m['ip_sp_fallback'].startswith('NONE'))
        self.assertEqual(m['ip_cut_form'], 'MONOTONE: sum_{f outside S} y')
        self.assertEqual(m['ip_stage'], 'ONLY_WHEN_NO_NEW_LP_CUT')


@unittest.skipUnless(Path(DEFAULT_EXE).is_file() and sys.platform == 'win32',
                     'native exe unavailable')
class VcRuntimeTests(unittest.TestCase):

    def test_this_machine_is_ready(self):
        import native_ipsp
        r = native_ipsp.runtime_check()
        self.assertEqual(r['missing'], [])
        built = tuple(map(int, r['vc_runtime']['built_with'].split('.')))
        self.assertEqual(built, native_ipsp.linker_version(DEFAULT_EXE))
        vc = [n for n in r['dlls'] if n.lower().startswith(('msvcp', 'vcruntime'))]
        self.assertTrue(vc)
        for name in vc:
            have = tuple(map(int, r['vc_runtime'][name]['version'].split('.')))
            self.assertGreaterEqual(have[:2], built)

    def test_older_runtime_is_named_missing(self):
        import native_ipsp
        from unittest import mock
        with mock.patch.object(native_ipsp, 'file_version', return_value=(14, 29, 30133, 0)):
            r = native_ipsp.runtime_check()
        vc = [n for n in r['dlls'] if n.lower().startswith(('msvcp', 'vcruntime'))]
        old = [m for m in r['missing'] if 'older than the Visual C++ toolset' in m]
        self.assertEqual(len(old), len(vc))
        self.assertTrue(all('14.29.30133.0' in m and 'Redistributable' in m for m in old))

    def test_unreadable_version_does_not_block(self):
        import native_ipsp
        from unittest import mock
        with mock.patch.object(native_ipsp, 'file_version', return_value=None):
            r = native_ipsp.runtime_check()
        self.assertEqual(r['missing'], [])


def _native_available():
    if not Path(DEFAULT_EXE).is_file():
        return False
    try:
        import gurobipy
    except Exception:
        return False
    return True


@unittest.skipUnless(_native_available(), 'native runtime or Gurobi unavailable')
class NativeOptimaTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from lbbd.instance import read_instance, audit_sp
        from lbbd.route_bounds import route_lower_bounds
        cls.read_instance = staticmethod(read_instance)
        cls.audit_sp = staticmethod(audit_sp)
        cls.rlb = staticmethod(route_lower_bounds)
        cls.native = NativeIPSP()

    def solve_on(self, I, t, s, opened, limit=300, cutoff=None):
        if t is None:
            t, s = I.periods[0], I.scenarios[0]
            wps, dps = list(I.wps), list(I.dps)
        else:
            wps = [f for f in opened if f in I.wps]; dps = [f for f in opened if f in I.dps]
        state = {f: int(f in wps or f in dps) for f in list(I.wps) + list(I.dps)}
        rb = self.rlb(I, t, s, state, seconds=20.)
        return self.native.solve(I, t, s, wps, dps, time_limit=limit, cutoff=cutoff,
                                 trip_bounds=(rb['Gamma1'], rb['Gamma2']),
                                 audit=lambda E1, E2: self.audit_sp(I, t, s, wps, dps, E1, E2))

    def solve(self, inst, t, s, opened, **kw):
        return self.solve_on(self.read_instance(INSTANCES / inst), t, s, opened, **kw)

    def check(self, r, expected, tol=1e-5):
        self.assertEqual(r.status, 'OPTIMAL', r.reason)
        self.assertTrue(r.raw.get('e2_custom_resource_active'))
        self.assertEqual(r.raw.get('_pricing_errors'), 0)
        self.assertAlmostEqual(r.ub, expected, delta=tol)
        self.assertLessEqual(r.lb, r.ub + 1e-9)
        self.assertGreaterEqual(r.lb, expected - tol)

    def test_tiny(self):
        self.check(self.solve('instance_tiny_1_1_2_4_1.json', None, None, None), 10496.952552402101)

    def test_15_customers_design_dp3(self):
        r = self.solve('instance_3_2_4_15_3.json', 2, 'SAA_11', ('WP2', 'DP1', 'DP3'))
        self.check(r, 22602.814, tol=6e-4)   # reference value reported to 3 decimals

    def test_15_customers_design_dp4(self):
        r = self.solve('instance_3_2_4_15_3.json', 1, 'SAA_8', ('WP2', 'DP1', 'DP4'))
        self.check(r, 25386.46220008631)

    def test_cutoff_at_optimum_proves_no_better(self):
        r = self.solve('instance_3_2_4_15_3.json', 2, 'SAA_11', ('WP2', 'DP1', 'DP3'))
        self.assertEqual(r.status, 'OPTIMAL')
        c = self.solve('instance_3_2_4_15_3.json', 2, 'SAA_11', ('WP2', 'DP1', 'DP3'), cutoff=r.ub)
        self.assertIn(c.status, ('NO_BETTER_THAN_CUTOFF', 'OPTIMAL'))
        self.assertLessEqual(c.lb, r.ub + 1e-9)
        self.assertGreaterEqual(c.lb, r.ub - 1e-4)

    def zero_demand(self, inst, t, s, opened, zero, expected):
        data = json.loads((INSTANCES / inst).read_text(encoding='utf-8'))
        for sc in data['scenarios']:
            if sc['scenario_id'] != s:
                continue
            for per in sc['periods']:
                if int(per['period']) == int(t):
                    for j in zero:
                        per['demand'][j] = 0.0
                    per['total_demand'] = round(sum(per['demand'].values()), 6)
        with tempfile.TemporaryDirectory(prefix='d2_zero_') as tmp:
            path = Path(tmp) / ('zero_' + inst)
            path.write_text(json.dumps(data), encoding='utf-8')
            I = self.read_instance(path)
        self.assertTrue(all(I.demand[t, s, j] == 0.0 for j in zero))
        r = self.solve_on(I, t, s, opened)
        self.assertEqual(r.status, 'OPTIMAL', r.reason)
        self.assertEqual(r.raw.get('_pricing_errors'), 0)
        self.assertAlmostEqual(r.ub, expected, delta=1e-5 + 1e-8 * abs(expected))
        self.assertLessEqual(r.lb, r.ub + 1e-9)

    def test_zero_demand_customers_tiny(self):
        self.zero_demand('instance_tiny_1_1_2_4_1.json', 1, 'SAA_8',
                         ('WP1', 'DP1', 'DP2'), ('SL1', 'SL4'), 10493.590888010498)

    def test_zero_demand_customers_15(self):
        self.zero_demand('instance_3_2_4_15_3.json', 1, 'SAA_8',
                         ('WP2', 'DP1', 'DP4'), ('SL2', 'SL7', 'SL11'), 21469.060784007226)


if __name__ == '__main__':
    unittest.main()
