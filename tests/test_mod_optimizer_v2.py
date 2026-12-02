import copy
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from services import mod_optimizer_browser as browser, mod_optimizer_v2 as engine, mod_optimizer_plans as plans
from services import game_mod_actions as actions, game_account as ga


def row(stat='Speed', value=150, op='>=', priority='required', skill='', slot='', other=None, scheme=None, plate='P'):
    return (1, plate, 'A', stat, op, value, priority, '', '', '', '', skill, slot, other, scheme)


def mod(mid, slot=1, owner=None, speed=10, set_id=1, locked=False, rarity=5):
    return {'id': mid, 'level': 15, 'tier': 1, 'rarity': rarity, 'set_id': set_id,
            'slot_id': slot, 'slot_name': engine.legacy.SHAPES[slot-1], 'set_name': str(set_id),
            'locked': locked, 'equipped_to': owner,
            'primary': {'unit_stat_id': 5, 'unscaled': speed * 100_000_000,
                        'value': speed, 'is_percent': False, 'name': 'Speed'}, 'secondaries': []}


def calc(_, unit):
    mods = unit.get('equippedStatMod', [])
    return {'Speed': 100 + sum(float(m['primaryStat']['stat']['unscaledDecimalValue']) / 1e8 for m in mods),
            'Health': 1000}


def candidate(mods, speed, baseline=False):
    return {'mods': mods, 'mod_ids': frozenset(m['id'] for m in mods), 'final_stats': {'Speed': speed},
            'baseline': baseline, 'plate_ok': {'P': speed >= 150}, 'full_pass': speed >= 150,
            'required_matched': int(speed >= 150), 'optional_matched': 0, 'deficit': max(0, 150-speed)/150,
            'moves': 0 if baseline else len(mods)}


class EvaluationTests(unittest.TestCase):
    def test_projection_respects_active_scheme_highest_required_target_and_never_downgrades(self):
        unit = {'relic': {'currentTier': 3}, 'currentTier': 13, 'currentLevel': 85, 'currentRarity': 7}
        mods = [mod(str(s), s, set_id=4 if s < 5 else 1) for s in range(1, 7)]
        rows = {'P': [row('ModSet', 1, skill='2', scheme=1), row('Relic', 9, scheme=1),
                      row('ModSet', 1, skill='4', scheme=2), row('Relic', 5, scheme=2),
                      row('Relic', 10, priority='optional')]}
        self.assertEqual(engine.stat_engine.get_current_relic_level(engine.evaluation_unit(unit, rows, mods, 'plate')), 5)
        rows['Q'] = [row('Relic', 8)]
        self.assertEqual(engine.stat_engine.get_current_relic_level(engine.evaluation_unit(unit, rows, mods, 'plate')), 8)
        r9 = {**unit, 'relic': {'currentTier': 11}}
        self.assertIs(engine.evaluation_unit(r9, rows, mods, 'plate'), r9)
        self.assertIs(engine.evaluation_unit(unit, {'P': [row('Speed', 200)]}, mods, 'plate'), unit)
        self.assertIs(engine.evaluation_unit(unit, rows, mods, 'current'), unit)

    def test_required_and_optional_thresholds_are_not_merged(self):
        result = engine.evaluate({'P': [row(value=150), row(value=180, priority='optional')]}, {}, [], {'Speed': 160}, {})
        self.assertTrue(result['full_pass'])
        self.assertEqual([r['ok'] for r in result['rows']], [True, False])
        self.assertEqual([r['row_index'] for r in result['rows']], [0, 1])

    def test_mod_sets_and_primaries_are_real_requirements(self):
        mods = [mod(str(i), i, set_id=4 if i < 5 else 1) for i in range(1, 7)]
        rows = [row('ModSet', 1, skill='4'), row('ModSetOnly', 1, skill='4,1'),
                row('ModSetAny', 1, skill='3,4'), row('ModPrimary', 55, skill='5,55', slot='arrow')]
        result = engine.evaluate({'P': rows}, {}, mods, {}, {})
        self.assertTrue(result['full_pass'])
        mods[1]['primary']['unit_stat_id'] = 56
        self.assertFalse(engine.evaluate({'P': rows}, {}, mods, {}, {})['full_pass'])

    def test_schemes_follow_set_then_primary_detection(self):
        mods = [mod(str(i), i, set_id=4 if i < 5 else 1) for i in range(1, 7)]
        rows = [row('ModSet', 1, skill='2', scheme=1), row(value=300, scheme=1),
                row('ModSet', 1, skill='4', scheme=2), row(value=150, scheme=2)]
        result = engine.evaluate({'P': rows}, {}, mods, {'Speed': 160}, {})
        self.assertTrue(result['full_pass'])
        self.assertEqual(len(result['rows']), 2)

    def test_nested_plate_schemes_are_independent(self):
        mods = [mod(str(i), i, set_id=4 if i < 5 else 1) for i in range(1, 7)]
        rows = [row('ModSet', 1, skill='2', scheme=1, plate='leaf1'),
                row('ModSet', 1, skill='4', scheme=2, plate='leaf1'),
                row(value=150, scheme=1, plate='leaf2'), row(value=900, scheme=2, plate='leaf2')]
        self.assertTrue(engine.evaluate({'P': rows}, {}, mods, {'Speed': 160}, {})['full_pass'])

    def test_comparison_offset_direction_and_missing_peer(self):
        rows = {'P': [row(value=10, op='<=', other='B')]}
        self.assertTrue(engine.evaluate(rows, {}, [], {'Speed': 150}, {'B': {'Speed': 160}})['full_pass'])
        self.assertFalse(engine.evaluate(rows, {}, [], {'Speed': 150}, {})['full_pass'])

    def test_omicron_and_relic_cannot_be_satisfied_by_mods(self):
        rows = {'P': [row('Relic', 8), row('Omicron', 1, skill='ability')]}
        result = engine.evaluate(rows, {'relic': {'currentTier': 7}, 'skill': [{'id': 'ability', 'tier': 6}]}, [], {}, {}, {'ability': 7})
        self.assertFalse(result['full_pass'])
        self.assertEqual(result['required_matched'], 0)

    def test_invalid_inventory_rejected(self):
        for mods in ([mod('x'), mod('x', 2)], [mod('a', owner='A'), mod('b', owner='A')], [mod('')]):
            with self.assertRaises(ValueError):
                engine.validate_inventory(mods)


class SearchTests(unittest.TestCase):
    def test_future_relic_does_not_allow_equipping_six_dot_mods_at_current_g11(self):
        pool = [mod(str(s), s, rarity=6) for s in range(1, 7)]
        with patch.object(engine.stat_engine, 'calc_final_stats', calc):
            found = engine.search(None, 'A', {'currentTier': 11, 'currentLevel': 85},
                                  {'P': [row('Relic', 7)]}, pool, [], {}, relic_mode='plate')
        self.assertEqual(found[0]['mods'], [])
    def test_lock_keeps_incomplete_baseline(self):
        current = [mod('a', 1, 'A')]
        with patch.object(engine.stat_engine, 'calc_final_stats', calc):
            found = engine.search(None, 'A', {}, {'P': [row()]}, [], current, {}, locked=True)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['mod_ids'], {'a'})

    def test_upper_bound_and_locked_mod_and_six_dot_eligibility(self):
        current = [mod(f'old{s}', s, 'A', speed=20, locked=s == 1) for s in range(1, 7)]
        pool = current + [mod(f'slow{s}', s, speed=1) for s in range(1, 7)] + [mod('six', 2, speed=0, rarity=6)]
        with patch.object(engine.stat_engine, 'calc_final_stats', calc):
            found = engine.search(None, 'A', {'currentTier': 11}, {'P': [row(value=130, op='<=')]}, pool, current, {}, seconds=1)
        self.assertTrue(any(c['full_pass'] for c in found))
        self.assertTrue(any(c['baseline'] for c in found))
        self.assertTrue(all('old1' in c['mod_ids'] for c in found))
        self.assertTrue(all('six' not in c['mod_ids'] for c in found))

    def test_small_inventory_matches_exhaustive_feasibility(self):
        pool = [mod(f'{s}_{v}', s, speed=v, set_id=1 if s < 5 else 3) for s in range(1, 7) for v in (3, 12)]
        rows = {'P': [row(value=160), row(value=165, op='<=')]}
        feasible = any(160 <= 100 + sum(m['primary']['value'] for m in choice) <= 165
                       for choice in itertools.product(*[[m for m in pool if m['slot_id'] == s] for s in range(1, 7)]))
        with patch.object(engine.stat_engine, 'calc_final_stats', calc):
            found = engine.search(None, 'A', {}, rows, pool, [], {}, seconds=2)
        self.assertEqual(any(c['full_pass'] for c in found), feasible)


class RealStatCalcTests(unittest.TestCase):
    # Public calculator tables (VADER only), fetched 2026-11-16 from
    # https://github.com/swgoh-utils/gamedata/blob/main/gameData.json
    @classmethod
    def setUpClass(cls):
        from swgoh_comlink import StatCalc
        cls.calc = StatCalc(json.loads((Path(__file__).parent / 'fixtures/mod_optimizer_statcalc.json').read_text()))
        cls.unit = {'definitionId': 'VADER:SEVEN_STAR', 'currentRarity': 7, 'currentLevel': 85,
                    'currentTier': 13, 'relic': {'currentTier': 9}, 'skill': [], 'equipment': []}

    def test_real_base_and_percent_secondary_scaling(self):
        base = engine.stat_engine.calc_final_stats(self.calc, self.unit)
        self.assertEqual(base['Speed'], 141)
        self.assertEqual(base['Health'], 51902)
        one = mod('one', speed=10)
        one['secondaries'] = [{'unit_stat_id': 55, 'unscaled': 10_000_000, 'value': 10,
                               'is_percent': True, 'name': 'Health'}]
        raw = engine.legacy._to_equipped_stat_mod(one)
        final = engine.stat_engine.calc_final_stats(self.calc, {**self.unit, 'equippedStatMod': [raw]})
        self.assertEqual(final['Speed'], 151)
        self.assertGreater(final['Health'], base['Health'])
        self.assertEqual(raw['secondaryStat'][0]['stat']['unscaledDecimalValue'], 10_000_000)

    def test_r1_to_r7_uses_real_projected_base_including_percent_mods(self):
        unit = copy.deepcopy(self.unit)
        unit['relic']['currentTier'] = 3
        original = copy.deepcopy(unit)
        one = mod('hp')
        one['primary'] = {'unit_stat_id': 55, 'unscaled': 10_000_000, 'value': 10,
                          'is_percent': True, 'name': 'Health'}
        r1 = engine.final_stats(self.calc, unit, [one])
        r7 = engine.final_stats(self.calc, self.unit, [one])
        self.assertGreater(r7['Health'], r1['Health'])
        target = (r1['Health'] + r7['Health']) / 2
        rows = {'P': [row('Relic', 7), row('Health', target)]}
        current, = engine.search(self.calc, 'VADER', unit, rows, [], [one], {}, locked=True)
        forecast, = engine.search(self.calc, 'VADER', unit, rows, [], [one], {}, locked=True, relic_mode='plate')
        self.assertFalse(current['full_pass'])
        self.assertTrue(forecast['full_pass'])
        self.assertEqual(forecast['final_stats'], r7)
        self.assertEqual(forecast['mods'], [one])
        self.assertEqual(unit, original)

    def test_real_search_matches_exhaustive_small_inventory_and_sets(self):
        pool = [mod(f'{s}_{v}', s, speed=v, set_id=4 if s < 5 else 1)
                for s in range(1, 7) for v in (3, 12)]
        for m in pool:
            m['primary'] = {'unit_stat_id': 55, 'value': 5, 'unscaled': 5_000_000, 'is_percent': True, 'name': 'Health'}
            m['secondaries'] = [{'unit_stat_id': 5, 'value': int(m['id'].split('_')[1]),
                                'unscaled': int(m['id'].split('_')[1]) * 100_000_000, 'is_percent': False, 'name': 'Speed'}]
        rows = {'P': [row(value=210), row(value=230, op='<='), row('ModSet', 1, skill='4')]}
        exhaustive = []
        for choice in itertools.product(*[[m for m in pool if m['slot_id'] == s] for s in range(1, 7)]):
            stats = engine.stat_engine.calc_final_stats(self.calc, {**self.unit, 'equippedStatMod': [engine.legacy._to_equipped_stat_mod(m) for m in choice]})
            if engine.evaluate(rows, self.unit, choice, stats, {})['full_pass']:
                exhaustive.append(choice)
        self.assertTrue(exhaustive)
        found = engine.search(self.calc, 'VADER', self.unit, rows, pool, [], {}, seconds=2)
        self.assertTrue(any(c['full_pass'] for c in found))
        for c in found:
            exact = engine.stat_engine.calc_final_stats(self.calc, {**self.unit, 'equippedStatMod': [engine.legacy._to_equipped_stat_mod(m) for m in c['mods']]})
            self.assertEqual({k: c['final_stats'][k] for k in exact}, exact)
            self.assertEqual(c['final_stats']['Total Life'], exact['Health'] + exact['Protection'])


class AllocationTests(unittest.TestCase):
    def test_optional_speed_does_not_replace_lukes_health_sets(self):
        unit = {'currentLevel': 85, 'currentTier': 13}
        current = [mod(f'health{s}', s, 'LUKE', speed=30 + (s >= 4)) for s in range(1, 7)]
        faster = [mod(f'offense{s}', s, speed=current[s - 1]['primary']['value'] + 3, set_id=2)
                  for s in range(1, 5)]
        rows = {'LUKE': {'P': [row(value=280), row(value=325, priority='optional'),
                               row('Health', 95000, priority='optional'),
                               row('ModSet', 1, skill='1', priority='optional'),
                               row('ModSet', 1, skill='4', priority='optional')]}}
        args = (None, {'P': ['LUKE']}, rows, {'LUKE': unit}, {}, current + faster, {})

        def modeled_stats(calc_instance, modeled_unit):
            stats = calc(calc_instance, modeled_unit)
            return {**stats, 'Health': 68653 + (stats['Speed'] - 283) * 2200}

        with patch.object(engine.stat_engine, 'calc_final_stats', modeled_stats):
            protected, passed, _, _ = engine.calculate(*args)
        self.assertEqual(passed, ['P'])
        speed = next(check for check in protected[0]['passed'] if check['stat_name'] == 'Speed')
        health_sets = next(check for check in protected[0]['passed'] if check['stat_name'] == 'ModSet')
        self.assertEqual((speed['current'], health_sets['current']), (283, 3))

    def test_set_preservation_protects_recipient_and_donor(self):
        unit = {'currentLevel': 85, 'currentTier': 13}
        mods = [mod(f'A{s}', s, 'A', speed=5, set_id=4 if s <= 4 else 1) for s in range(1, 7)]
        mods += [mod('donor', 1, 'B', speed=35), mod('pair', 2, 'B', speed=5),
                 mod('free', 1, speed=30)]
        args = (None, {'P': ['A']}, {'A': {'P': [row(value=158)]}}, {'A': unit, 'B': unit}, {}, mods, {})
        with patch.object(engine.stat_engine, 'calc_final_stats', calc):
            safe, passed, _, donors = engine.calculate(*args)
            self.assertEqual(passed, [])
            self.assertEqual({m['id'] for m in safe[0]['used_mods']}, {f'A{s}' for s in range(1, 7)})
            self.assertEqual(donors, [])
            loose, passed, _, donors = engine.calculate(*args, preserve_sets=False)
            prepared = dict(zip(('members', 'rows', 'units', 'tiers', 'mods', 'names'), args[1:]),
                            locked=[], relic_mode='current', preserve_sets=True)
            with self.assertRaisesRegex(ValueError, 'сет'):
                browser.assess(None, prepared, {'A': ['free', 'A2', 'A3', 'A4', 'A5', 'A6']})
        self.assertEqual(passed, ['P'])
        self.assertIn('donor', {m['id'] for m in loose[0]['used_mods']})
        self.assertEqual(donors[0]['lost_sets'], [engine.stat_engine.MOD_SET_NAMES_RU[1]])

    def test_only_spare_set_pieces_can_be_allocated_from_donor(self):
        unit = {'currentLevel': 85, 'currentTier': 13}
        mods = [mod(f'A{s}', s, 'A', speed=5) for s in range(1, 7)]
        mods += [mod(f'B{s}', s, 'B', speed=25) for s in range(1, 4)]
        units, rows = {'A': unit, 'B': unit}, {'A': {'P': [row(value=165)]}}
        prepared = dict(members={'P': ['A']}, rows=rows, units=units, tiers={}, mods=mods, names={},
                        locked=[], relic_mode='current', preserve_sets=True)
        with patch.object(engine.stat_engine, 'calc_final_stats', calc):
            _, passed, _, donors = engine.calculate(None, {'P': ['A']}, rows, units, {}, mods, {})
            with self.assertRaisesRegex(ValueError, 'донора'):
                browser.assess(None, prepared, {'A': ['B1', 'B2', 'A3', 'A4', 'A5', 'A6']})
        self.assertEqual(passed, [])
        self.assertEqual([(d['removed'], d['lost_sets']) for d in donors], [(1, [])])

    def test_every_numeric_row_constrains_the_allocation(self):
        candidates = {'A': [candidate([], 100, True), candidate([mod('fast')], 200), candidate([mod('balanced')], 160)]}
        rows = {'A': {'P': [row(value=150), row(value=170, op='<=')]}}
        chosen, _ = engine.solve(candidates, {'P': ['A']}, rows, {'A': {}}, {}, {})
        self.assertEqual(chosen['A']['mod_ids'], {'balanced'})

    def test_rare_mod_is_given_to_character_without_an_alternative(self):
        rare, alt = mod('rare'), mod('alt')
        candidates = {'A': [candidate([], 100, True), candidate([rare], 160), candidate([alt], 155)],
                      'B': [candidate([], 100, True), candidate([rare], 160)]}
        chosen, _ = engine.solve(candidates, {'P': ['A', 'B']}, {'A': {'P': [row()]}, 'B': {'P': [row()]}},
                                 {'A': {}, 'B': {}}, {}, {})
        self.assertEqual(chosen['A']['mod_ids'], {'alt'})
        self.assertEqual(chosen['B']['mod_ids'], {'rare'})

    def test_current_working_build_wins_over_unnecessary_move(self):
        candidates = {'A': [candidate([mod('old')], 160, True), candidate([mod('new')], 170)]}
        chosen, _ = engine.solve(candidates, {'P': ['A']}, {'A': {'P': [row()]}}, {'A': {}}, {}, {})
        self.assertTrue(chosen['A']['baseline'])

    def test_relative_speed_uses_both_selected_builds(self):
        candidates = {'A': [candidate([], 100, True), candidate([mod('a')], 180)],
                      'B': [candidate([], 100, True), candidate([mod('b')], 170)]}
        rows = {'A': {'P': [row(value=10, other='B'), row(value=170)]}, 'B': {'P': [row(value=160)]}}
        chosen, _ = engine.solve(candidates, {'P': ['A', 'B']}, rows, {'A': {}, 'B': {}}, {}, {})
        self.assertEqual(chosen['A']['final_stats']['Speed'], 180)
        self.assertEqual(chosen['B']['final_stats']['Speed'], 170)

    def test_unowned_character_does_not_crash_or_pass_plate(self):
        chosen, _ = engine.solve({'A': [candidate([], 160, True)]}, {'P': ['A', 'B']},
                                 {'A': {'P': [row()]}, 'B': {'P': [row()]}}, {'A': {}}, {}, {})
        self.assertEqual(set(chosen), {'A'})

    def test_scheme_two_numeric_rows_are_not_silently_skipped(self):
        mods = [mod(str(i), i, set_id=4 if i < 5 else 1) for i in range(1, 7)]
        c = candidate(mods, 160, True)
        rows = {'A': {'P': [row('ModSet', 1, skill='4', scheme=2), row(value=170, scheme=2)]}}
        chosen, _ = engine.solve({'A': [c]}, {'P': ['A']}, rows, {'A': {}}, {}, {})
        check = engine.evaluate(rows['A'], {}, chosen['A']['mods'], chosen['A']['final_stats'], {})
        self.assertFalse(check['full_pass'])


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = patch.object(plans.database, 'DB_NAME', str(Path(self.temp.name) / 'plans.db'))
        self.db.start()

    def tearDown(self):
        self.db.stop()
        self.temp.cleanup()

    def test_plan_is_owner_scoped_expiring_and_one_shot(self):
        token = plans.create('owner', 1, '123', {'game_source': True, 'dry_run': False})
        with self.assertRaises(ValueError):
            plans.get(token, 'stranger', 1)
        with self.assertRaises(ValueError):
            plans.create('owner', 1, '123', {})
        plans.finish(token, 'ready', {'game_source': True, 'dry_run': False})
        self.assertEqual(plans.claim(token, 'owner', 1), {'game_source': True, 'dry_run': False})
        with self.assertRaises(ValueError):
            plans.claim(token, 'owner', 1)

    def test_csv_and_expired_plan_cannot_be_applied(self):
        token = plans.create('o', 1, '123', {})
        plans.finish(token, 'ready', {'game_source': False})
        with self.assertRaises(ValueError):
            plans.claim(token, 'o', 1)
        plans.finish(token, 'ready', {'game_source': True}, expected='ready')
        with patch.object(plans.time, 'time', return_value=10**12), self.assertRaises(ValueError):
            plans.claim(token, 'o', 1)

    def test_fingerprint_detects_calibration_lock_and_progression(self):
        mods = [mod('a')]
        original = plans.fingerprint(mods, {'A': 'old'})
        mods[0]['locked'] = True
        self.assertNotEqual(original, plans.fingerprint(mods, {'A': 'old'}))
        self.assertNotEqual(original, plans.fingerprint([mod('a')], {'A': 'new'}))

    def test_locks_are_persistent_and_account_and_owner_scoped(self):
        plans.set_locks('owner', 1, '123', ['B', 'A', 'A'])
        self.assertEqual(plans.get_locks('owner', 1, '123'), ['A', 'B'])
        self.assertEqual(plans.get_locks('owner', 1, '456'), [])
        self.assertEqual(plans.get_locks('other', 1, '123'), [])

    def test_dry_run_plan_cannot_be_claimed_even_if_game_sourced(self):
        token = plans.create('owner', 1, '123', {})
        plans.finish(token, 'ready', {'game_source': True, 'dry_run': True})
        with self.assertRaises(ValueError):
            plans.claim(token, 'owner', 1)


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        unit_types = patch.object(engine.database, 'get_unit_types', return_value={})
        unit_types.start()
        self.addCleanup(unit_types.stop)

    async def test_ship_only_plate_does_not_enter_mod_calculation(self):
        with patch.object(engine.database, 'get_stat_requirement_characters', return_value=['SHIP']), \
                patch.object(engine.database, 'get_unit_types', return_value={'SHIP': 'ship'}), \
                patch.object(engine.database, 'get_stat_requirements', return_value=[row()]) as requirements, \
                patch.object(engine.database, 'get_skill_omicron_tiers', return_value={}), \
                patch.object(engine, 'final_stats', return_value={'Speed': 100}) as stats:
            with self.assertRaisesRegex(ValueError, 'В выбранных плейтах нет персонажей'):
                await engine.optimize(None, None, ['P'], '123', [], 1, units_override={'SHIP': {}})
            requirements.assert_not_called()
            stats.assert_not_called()

    async def test_turn_order_changes_allocation_and_keeps_plate_totals(self):
        mods = [mod(f'{b}{s}', s, b, speed=5) for b in ('A', 'B') for s in range(1, 7)]
        mods.append(mod('faster-arrow', 2, speed=20))
        units = {b: {'currentTier': 13} for b in ('A', 'B')}
        with patch.object(engine.database, 'get_stat_requirement_characters', return_value=['A', 'B']), \
                patch.object(engine.database, 'get_stat_requirements', side_effect=lambda *args, **kwargs: [row(value=120)]), \
                patch.object(engine.database, 'get_unit_types', return_value={}), \
                patch.object(engine.database, 'get_skill_omicron_tiers', return_value={}), \
                patch.object(engine.database, 'get_game_unit_name', side_effect=lambda b: b), \
                patch.object(engine.stat_engine, 'calc_final_stats', calc):
            results, passed, _, _ = await engine.optimize(
                None, None, ['P'], '123', mods, 1, units_override=units, turn_order=[('A', 'B')])
        self.assertEqual(passed, ['P'])
        faster = next(result for result in results if result['base_id'] == 'A')
        comparison = next(req for req in faster['passed'] if req['compare'] == 'B')
        self.assertGreaterEqual(comparison['current'], comparison['threshold'])
        self.assertEqual(comparison['before'], 130)

    async def test_project_order_distributes_scarce_mod_and_honors_locks(self):
        mods = [mod(f'{base}{slot}', slot, base, speed=5) for base in ('A', 'B') for slot in range(1, 7)]
        mods.append(mod('fast-arrow', 2, speed=20))
        units = {base: {'currentTier': 13} for base in ('A', 'B')}
        project = {'name': 'Priority', 'characters': [
            {'base': base, 'enabled': True, 'rules': [
                {'kind': 'num', 'char': base, 'stat': 'Speed', 'op': '>=', 'value': 145, 'priority': 'required'}]}
            for base in ('B', 'A')]}
        with patch.object(engine.database, 'get_unit_types', return_value={}), \
                patch.object(engine.database, 'get_skill_omicron_tiers', return_value={}), \
                patch.object(engine.database, 'get_game_unit_name', side_effect=lambda base: base), \
                patch.object(engine.stat_engine, 'calc_final_stats', calc):
            results, _, _, _ = await engine.optimize(None, None, [], '123', mods, 1, units_override=units, project=project)
            self.assertEqual([result['base_id'] for result in results if result['ok']], ['B'])
            results, _, _, _ = await engine.optimize(None, None, [], '123', mods, 1, units_override=units,
                                                     project=project, locked=['B'])
            self.assertEqual([result['base_id'] for result in results if result['ok']], ['A'])
            locked = next(result for result in results if result['base_id'] == 'B')
            self.assertEqual({mod['id'] for mod in locked['used_mods']}, {f'B{s}' for s in range(1, 7)})

    async def test_comparison_uses_each_characters_future_relic(self):
        from swgoh_comlink import StatCalc
        real_calc = StatCalc(json.loads((Path(__file__).parent / 'fixtures/mod_optimizer_statcalc.json').read_text()))
        unit = {'definitionId': 'VADER:SEVEN_STAR', 'currentRarity': 7, 'currentLevel': 85,
                'currentTier': 13, 'relic': {'currentTier': 3}, 'skill': [], 'equipment': []}
        groups = {'A': [row('Relic', 7), row('Health', 1, op='<=', other='B')], 'B': [row('Relic', 8)]}
        with patch.object(engine.database, 'get_stat_requirement_characters', return_value=['A', 'B']), \
                patch.object(engine.database, 'get_stat_requirements', side_effect=lambda p, b, **_: groups[b]), \
                patch.object(engine.database, 'get_skill_omicron_tiers', return_value={}), \
                patch.object(engine.database, 'get_game_unit_name', side_effect=lambda b: b):
            results, passed, _, _ = await engine.optimize(None, real_calc, ['P'], '123', [], 1,
                                                        units_override={'A': unit, 'B': copy.deepcopy(unit)}, relic_mode='plate')
        self.assertEqual(passed, ['P'])
        compare = next(r for r in results[0]['passed'] if r['compare'])
        self.assertTrue(compare['ok'])
        self.assertFalse(compare['now_ok'])

    async def test_projected_report_distinguishes_now_from_future_and_moves_no_relics(self):
        from swgoh_comlink import StatCalc
        real_calc = StatCalc(json.loads((Path(__file__).parent / 'fixtures/mod_optimizer_statcalc.json').read_text()))
        unit = {'definitionId': 'VADER:SEVEN_STAR', 'currentRarity': 7, 'currentLevel': 85,
                'currentTier': 13, 'relic': {'currentTier': 3}, 'skill': [], 'equipment': []}
        r1 = engine.final_stats(real_calc, unit, [])['Health']
        r7 = engine.final_stats(real_calc, engine.stat_engine.project_unit_relic(unit, 7), [])['Health']
        with patch.object(engine.database, 'get_stat_requirement_characters', return_value=['VADER']), \
                patch.object(engine.database, 'get_stat_requirements', return_value=[row('Relic', 7), row('Health', (r1+r7)/2)]), \
                patch.object(engine.database, 'get_skill_omicron_tiers', return_value={}), \
                patch.object(engine.database, 'get_game_unit_name', side_effect=lambda b: b):
            results, passed, _, _ = await engine.optimize(None, real_calc, ['P'], '123', [], 1,
                                                        units_override={'VADER': unit}, relic_mode='plate')
            self.assertEqual(passed, ['P'])
            result = results[0]
            self.assertTrue(result['projected'])
            self.assertEqual((result['current_relic'], result['target_relic']), (1, 7))
            health = next(r for r in result['passed'] if r['stat_name'] == 'Health')
            self.assertEqual((health['before'], health['now'], health['current']), (r1, r1, r7))
            self.assertFalse(health['now_ok'])
            self.assertEqual(actions.plan_operations([], results, set(), None)[0], [])
            _, current_passed, _, _ = await engine.optimize(None, real_calc, ['P'], '123', [], 1,
                                                          units_override={'VADER': unit}, relic_mode='current')
            self.assertEqual(current_passed, [])

    async def test_donor_damage_and_character_lock_end_to_end(self):
        mods = [mod(f'A{s}', s, 'A', speed=5) for s in range(1, 7)] + [mod(f'D{s}', s, 'D', speed=20) for s in range(1, 7)]
        units = {'A': {'currentTier': 13}, 'D': {'currentTier': 13}}
        with patch.object(engine.database, 'get_stat_requirement_characters', return_value=['A']), \
                patch.object(engine.database, 'get_stat_requirements', return_value=[row(value=190)]), \
                patch.object(engine.database, 'get_skill_omicron_tiers', return_value={}), \
                patch.object(engine.database, 'get_game_unit_name', side_effect=lambda b: b), \
                patch.object(engine.stat_engine, 'calc_final_stats', calc):
            results, passed, _, donors = await engine.optimize(
                None, None, ['P'], '123', mods, 1, units_override=units, preserve_sets=False)
            self.assertEqual(passed, ['P'])
            self.assertGreater(len(donors), 0)
            self.assertTrue(any(d['removed'] for d in donors))
            self.assertTrue(results[0]['ok'])
            results, passed, _, donors = await engine.optimize(
                None, None, ['P'], '123', mods, 1, locked=['D'], units_override=units, preserve_sets=False)
            self.assertEqual(passed, [])
            self.assertEqual(donors, [])
            self.assertTrue(all(m['equipped_to'] == 'A' for m in results[0]['used_mods']))
            results, passed, _, donors = await engine.optimize(
                None, None, ['P'], '123', mods, 1, locked=['A'], units_override=units, preserve_sets=False)
            self.assertTrue(results[0]['locked'])
            self.assertEqual({m['id'] for m in results[0]['used_mods']}, {f'A{s}' for s in range(1, 7)})
            self.assertEqual(donors, [])


class ApplicationTests(unittest.IsolatedAsyncioTestCase):
    def test_waits_for_both_donors_before_equipping_one_character(self):
        first = mod('first', owner='A')
        second = mod('second', owner='B', slot=2)
        mods = [first, second, *(mod(f'bank-{i}') for i in range(498))]
        results = [{'owned': True, 'base_id': 'C', 'used_mods': [first, second]}]

        ops, estimate = actions.plan_operations(mods, results, set(), 10_000)

        self.assertEqual(len(ops), 3)
        self.assertEqual(ops[-1], {'unit': 'C', 'remove': [], 'equip': ['first', 'second']})
        self.assertEqual((estimate['peak'], estimate['final'], estimate['errors']), (500, 498, []))

    def test_swap_cycle_fits_with_one_slot_and_batches_replacement(self):
        mods = [mod('a', owner='A'), mod('b', owner='B')]
        results = [{'owned': True, 'base_id': 'A', 'used_mods': [mods[1]]},
                   {'owned': True, 'base_id': 'B', 'used_mods': [mods[0]]}]
        mods.extend(mod(f'bank-{i}') for i in range(499))
        ops, estimate = actions.plan_operations(mods, results, set(), 20_000)
        self.assertEqual(ops, [
            {'unit': 'A', 'remove': ['a'], 'equip': []},
            {'unit': 'B', 'remove': ['b'], 'equip': ['a']},
            {'unit': 'A', 'remove': [], 'equip': ['b']},
        ])
        self.assertEqual((estimate['used'], estimate['peak'], estimate['final']), (499, 500, 499))
        self.assertEqual(estimate['cost'], 9500)
        self.assertFalse(estimate['errors'])
        ops, estimate = actions.plan_operations([*mods, mod('bank-499')], results, set(), 20_000)
        self.assertFalse(ops)
        self.assertIn('промежуточной перестановки', estimate['errors'][0])
        with self.assertRaises(ga.AccountError):
            actions.plan_operations(mods, results, {'B'}, 20_000)

    def test_independent_cycles_finish_before_a_transfer_that_fills_last_slot(self):
        mods = [mod('a', owner='A'), mod('b', owner='B'), mod('c', owner='C'),
                mod('d', owner='D'), mod('e', owner='E'), mod('f', owner='F')]
        results = [{'owned': True, 'base_id': base, 'used_mods': [mods[index]]}
                   for base, index in [('B', 0), ('C', 3), ('D', 2), ('E', 5), ('F', 4)]]
        mods.extend(mod(f'bank-{i}') for i in range(499))
        ops, estimate = actions.plan_operations(mods, results, set(), 50_000)
        self.assertEqual(len(ops), 8)
        self.assertEqual(ops[-2:], [
            {'unit': 'A', 'remove': ['a'], 'equip': []},
            {'unit': 'B', 'remove': ['b'], 'equip': ['a']},
        ])
        self.assertEqual((estimate['peak'], estimate['final'], estimate['errors']), (500, 500, []))

    def test_combines_removal_and_equip_on_different_slots_of_one_character(self):
        incoming = mod('incoming')
        outgoing = mod('outgoing', owner='A', slot=2)
        results = [{'owned': True, 'base_id': 'A', 'used_mods': [incoming]},
                   {'owned': True, 'base_id': 'B', 'used_mods': [outgoing]}]
        ops, estimate = actions.plan_operations([incoming, outgoing], results, set(), 10_000)
        self.assertEqual(ops, [
            {'unit': 'A', 'remove': ['outgoing'], 'equip': ['incoming']},
            {'unit': 'B', 'remove': [], 'equip': ['outgoing']},
        ])
        self.assertEqual((estimate['used'], estimate['peak'], estimate['final']), (1, 1, 0))

    def test_full_storage_can_replace_bank_mod_or_free_space(self):
        mods = [mod('old', owner='A'), mod('one'), mod('two', slot=2)]
        mods.extend(mod(f'bank-{i}') for i in range(498))
        results = [{'owned': True, 'base_id': 'A', 'used_mods': mods[1:3]}]
        ops, estimate = actions.plan_operations(mods, results, set(), 4750)
        self.assertEqual(ops, [{'unit': 'A', 'remove': ['old'], 'equip': ['one', 'two']}])
        self.assertEqual((estimate['used'], estimate['peak'], estimate['final']), (500, 500, 499))
        self.assertFalse(estimate['errors'])

    def test_growing_chain_starts_with_first_donor_even_when_it_sorts_last(self):
        mods = [mod('c', owner='C'), mod('b', owner='B'), mod('a', owner='A')]
        results = [{'owned': True, 'base_id': 'B', 'used_mods': [mods[0]]},
                   {'owned': True, 'base_id': 'A', 'used_mods': [mods[1]]}]
        mods.extend(mod(f'bank-{i}') for i in range(499))
        ops, estimate = actions.plan_operations(mods, results, set(), 20_000)
        self.assertEqual(ops, [
            {'unit': 'C', 'remove': ['c'], 'equip': []},
            {'unit': 'B', 'remove': ['b'], 'equip': ['c']},
            {'unit': 'A', 'remove': ['a'], 'equip': ['b']},
        ])
        self.assertEqual((estimate['peak'], estimate['final'], estimate['errors']), (500, 500, []))

    def test_capacity_and_credit_failures_include_amounts(self):
        old = mod('old', owner='A', rarity=6)
        mods = [old, *(mod(f'bank-{i}') for i in range(500))]
        results = [{'owned': True, 'base_id': 'A', 'used_mods': []}]
        ops, estimate = actions.plan_operations(mods, results, set(), 100)
        self.assertFalse(ops)
        self.assertEqual(estimate['final'], 501)
        self.assertIn('501', estimate['errors'][0])
        self.assertIn('7 900', estimate['errors'][1])

    def test_character_credit_balance_excludes_other_currency_and_bonus(self):
        def currency(kind, *rows):
            return (9, 2, ga.pack([(1, 0, kind), *rows]))
        self.assertIsNone(actions.credit_balance([currency(2, (2, 0, 1000))]))
        self.assertEqual(actions.credit_balance([currency(2, (2, 0, 1000)), currency(1, (2, 0, 12), (3, 0, 80))]), 12)
        self.assertEqual(actions.credit_balance([currency(1)]), 0)

    def test_locked_mod_cannot_be_displaced(self):
        old = mod('old', owner='A', locked=True)
        new = mod('new')
        with self.assertRaises(ga.AccountError):
            actions.plan_operations([old, new], [{'owned': True, 'base_id': 'A', 'used_mods': [new]}], set(), 20_000)

    def test_checks_slots_from_live_inventory_across_rows(self):
        mods = [mod('a'), mod('b')]
        results = [{'owned': True, 'base_id': 'A', 'used_mods': [mods[0]]},
                   {'owned': True, 'base_id': 'A', 'used_mods': [{**mods[1], 'slot_id': 2}]}]
        with self.assertRaisesRegex(ga.AccountError, 'в один слот'):
            actions.plan_operations(mods, results, set(), 20_000)

    def test_request_uses_instance_id_and_only_fixed_mod_rpc(self):
        raw = ga.pack([(4, 2, b'PlayerRpc'), (5, 2, b'GetInitialData'), (6, 2, b''), (7, 2, b'player'), (8, 2, b'token')])
        snap = {'unit_ids': {'A': 'instance'}, '_raw': raw, '_expected': 'player', '_is_current': lambda: True}
        fields = ga.fields(actions.request(snap, {'unit': 'A', 'equip': ['mod'], 'remove': ['old']}))
        self.assertEqual(ga._one(fields, 4, 2), b'StatModRpc')
        self.assertEqual(ga._one(fields, 5, 2), b'UpdateMods')
        self.assertEqual(ga.fields(ga._one(fields, 6, 2)), [(1, 2, b'instance'), (2, 2, b'mod'), (3, 2, b'old')])

    async def test_stale_plan_sends_no_mutation(self):
        with patch.object(actions, 'snapshot', AsyncMock(return_value={'connection': 'c', 'fingerprint': 'new'})), \
                patch.object(ga, '_read_payload', AsyncMock()) as transport:
            with self.assertRaises(ga.AccountError):
                await actions.apply({}, '123', {'connection': 'c', 'fingerprint': 'old'}, lambda _: None)
        transport.assert_not_awaited()

    async def test_success_and_unverified_response_stop_without_retry(self):
        initial = [mod('a', owner='A')]
        progress = {'A': 'p', 'B': 'p'}
        def snap(mods, credits=10_000):
            return {'mods': copy.deepcopy(mods), 'progress': progress, 'connection': 'c',
                    'fingerprint': plans.fingerprint(mods, progress), 'credits': credits}
        removed = copy.deepcopy(initial)
        removed[0]['equipped_to'] = None
        equipped = copy.deepcopy(removed)
        equipped[0]['equipped_to'] = 'B'
        data = {'connection': 'c', 'fingerprint': plans.fingerprint(initial, progress), 'locked': [],
                'results': [{'owned': True, 'base_id': 'B', 'used_mods': initial}]}
        with patch.object(actions, 'snapshot', AsyncMock(side_effect=[snap(initial), snap(removed), snap(equipped)])) as snapshot, \
                patch.object(actions, 'request', return_value=b'fixed'), patch.object(ga, '_read_payload', AsyncMock()) as transport:
            result = await actions.apply({}, '123', copy.deepcopy(data), lambda _: None)
        self.assertTrue(result['verified'])
        self.assertEqual(transport.await_count, 2)
        self.assertEqual(snapshot.await_count, 3)
        shared_client = snapshot.await_args.kwargs['client']
        self.assertTrue(all(call.kwargs['client'] is shared_client
                            for call in snapshot.await_args_list + transport.await_args_list))
        with patch.object(actions, 'snapshot', AsyncMock(return_value=snap(initial, credits=4749))), \
                patch.object(actions, 'request') as request, patch.object(ga, '_read_payload', AsyncMock()) as transport:
            with self.assertRaisesRegex(ga.AccountError, 'Не хватает кредитов'):
                await actions.apply({}, '123', copy.deepcopy(data), lambda _: None)
        request.assert_not_called()
        transport.assert_not_awaited()
        with patch.object(actions, 'snapshot', AsyncMock(side_effect=[snap(initial), snap(initial)])), \
                patch.object(actions, 'request', return_value=b'fixed'), patch.object(ga, '_read_payload', AsyncMock()) as transport:
            bad = copy.deepcopy(data)
            with self.assertRaises(ga.AccountError):
                await actions.apply({}, '123', bad, lambda _: None)
        self.assertEqual(transport.await_count, 1)
        self.assertTrue(bad['in_flight'])


if __name__ == '__main__':
    unittest.main()
