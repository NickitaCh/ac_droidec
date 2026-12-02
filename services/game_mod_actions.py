"""Fixed-purpose mod snapshot and UpdateMods executor; never a generic RPC proxy.

No automatic login or mutation retries. The caller owns a one-shot durable claim.
Every operation is verified against the game before the next one is sent.
"""
import base64
from collections import defaultdict
import hashlib

import httpx

from services import game_account as ga, game_account_readonly as accounts
from services import game_mod_inventory, mod_optimizer, mod_optimizer_plans as plans

STORAGE_LIMIT = 500
REMOVAL_COST = {1: 550, 2: 1050, 3: 1900, 4: 3000, 5: 4750, 6: 8000}


def credit_balance(inventory):
    for tag, wire, raw in inventory:
        if (tag, wire) == (9, 2):
            currency = {(n, w): v for n, w, v in ga.fields(raw)}
            if currency.get((1, 0)) == 1:  # GRIND (character credits)
                return currency.get((2, 0), 0)
    return None


class LockedModError(ga.AccountError):
    def __init__(self, mod, old, new, locked):
        super().__init__('План затрагивает заблокированного персонажа или модуль.')
        self.characters = sorted({base for base in (old, new) if base in locked})
        self.module_locked = bool(mod.get('locked'))
        self.holder = old


async def snapshot(user, code, *, read_only=False, personal=False, client=None):
    scope = (str(user['discord_id']), user['guild_id'], user['bot_profile'], user['tier'], code)
    if not read_only:
        ga.require_mod_actions(*scope[:4])
    connection, credentials, connection_current = accounts._load(*scope, optimizer_read=True, **({"personal": True} if personal else {}))
    def is_current():
        if not read_only:
            ga.require_mod_actions(*scope[:4])
        return connection_current()
    expected = connection[1]
    try:
        raw = base64.b64decode(credentials['read_request'], validate=True)
    except (KeyError, ValueError, TypeError):
        raise ga.ConnectionRequired('Подключите аккаунт через EA заново.') from None
    if not is_current():
        raise ga.AccountError('Подключение изменилось.')
    body = ga.read_request(raw, expected)
    payload = ga.fields(await ga._read_payload(body, 'PlayerRpc', 'GetInitialData',
                                               **({'client': client} if client is not None else {})))
    if ga._one(payload, 1, 2) != expected.encode() or not is_current():
        raise ga.AccountError('Игра вернула другой аккаунт или подключение изменилось.')
    inventory = ga.fields(ga._one(payload, 5, 2))
    bank = game_mod_inventory.read_inventory(inventory)
    if bank['unreadable'] or any(not m.get('csv_row') for m in bank['modules']):
        raise ga.AccountError('Не удалось прочитать все модули. Неполный инвентарь нельзя использовать для перестановки.')
    mods = []
    for m in bank['modules']:
        def stat(s):
            sid = s['stat_id']
            return {'unit_stat_id': sid, 'unscaled': s.get('unscaled', round(s['value'] * (1e6 if s['is_percent'] else 1e8))),
                    'value': s['value'], 'is_percent': s['is_percent'],
                    'name': game_mod_inventory.CSV_STATS.get(sid, s['name'])}
        row = {'id': m['id'], 'level': m['level'], 'rarity': m['rarity'], 'tier': m['tier'],
               'set_id': m['set_id'], 'set_name': mod_optimizer.MOD_SET_IDS[str(m['set_id'])],
               'slot_id': list(game_mod_inventory.CSV_SLOTS).index(m['slot_key']) + 1,
               'slot_name': game_mod_inventory.CSV_SLOTS[m['slot_key']], 'locked': m['locked'],
               'equipped_to': m['csv_row'][5] or None, 'primary': stat(m['primary']),
               'secondaries': [stat(s) for s in m['secondaries']]}
        for s, rolls in zip(row['secondaries'], m['secondary_rolls']):
            s['rolls'] = rolls
        mods.append(row)
    from services.mod_optimizer_v2 import validate_inventory
    validate_inventory(mods)
    units, progress, roster = {}, {}, {}
    for tag, wire, raw_unit in inventory:
        if (tag, wire) != (1, 2):
            continue
        fields = ga.fields(raw_unit)
        base = ga._one(fields, 2, 2).decode().split(':')[0]
        units[base] = ga._one(fields, 1, 2).decode()
        values = {n: v for n, w, v in fields if w == 0}
        skills, equipment, purchased = [], [], []
        relic = {'currentTier': 0}
        for n, w, value in fields:
            if w != 2:
                continue
            if n == 16:
                skill = ga.fields(value)
                skills.append({'id': ga._one(skill, 1, 2).decode(),
                               'tier': next((v for k, wire, v in skill if (k, wire) == (2, 0)), 0)})
            elif n == 18:
                piece = ga.fields(value)
                equipment.append({'equipmentId': ga._one(piece, 1, 2).decode(),
                                  'slot': next((v for k, wire, v in piece if (k, wire) == (2, 0)), 0)})
            elif n == 22:
                relic['currentTier'] = next((v for k, wire, v in ga.fields(value) if (k, wire) == (1, 0)), 0)
            elif n == 23:
                purchased.append(value.decode())
        roster[base] = {'id': units[base], 'definitionId': ga._one(fields, 2, 2).decode(),
                        'currentRarity': values.get(8, 1), 'currentLevel': values.get(9, 1),
                        'currentTier': values.get(19, 1), 'skill': skills, 'equipment': equipment,
                        'relic': relic, 'purchasedAbilityId': purchased}
        # Stable progression fields, excluding calculated stats and equipped mods.
        progress[base] = hashlib.sha256(ga.pack(row for row in fields if row[0] in (1, 2, 8, 9, 16, 18, 19, 22, 23))).hexdigest()
    return {'mods': mods, 'unit_ids': units, 'progress': progress, 'roster': roster,
            'credits': credit_balance(inventory),
            'fingerprint': plans.fingerprint(mods, progress),
            'connection': hashlib.sha256(connection[2]).hexdigest(),
            '_raw': raw, '_expected': expected, '_is_current': is_current}


def _changes(mods, results, locked):
    by_id = {m['id']: m for m in mods}
    desired, targets, slots = {}, set(), set()
    for result in results:
        if not result.get('owned'):
            continue
        base = result['base_id']
        targets.add(base)
        for mod in result.get('used_mods', []):
            mid = mod['id']
            if mid not in by_id or mid in desired:
                raise ga.AccountError('План содержит неизвестные или повторяющиеся модули.')
            slot = (base, by_id[mid]['slot_id'])
            if slot in slots:
                raise ga.AccountError('План назначает несколько модулей в один слот персонажа.')
            slots.add(slot)
            desired[mid] = base
    changes = {}
    for mid, mod in by_id.items():
        old = mod.get('equipped_to') or None
        new = desired.get(mid, None if old in targets else old)
        if old == new:
            continue
        if old in locked or new in locked or mod.get('locked'):
            raise LockedModError(mod, old, new, locked)
        changes[mid] = new
    return changes


def _growing_paths(pending, occupied, slots):
    """Identify chains that use one extra storage slot even after they finish."""
    growing = {}
    for mid in pending:
        path = set()
        current = mid
        while current is not None and current not in growing and current not in path:
            path.add(current)
            target = pending[current]
            if target is None:
                growing[current] = True
                break
            current = occupied.get((target, slots[current]))
        # A closed cycle or a path into an empty slot returns its temporary space.
        grows = growing.get(current, False)
        growing.update(dict.fromkeys(path, grows))
    return growing


def _batch_operation(available, removals, pending, used, capacity):
    """Prefer finishing a character in one request, including donor-only requests."""
    incoming = defaultdict(int)
    for target in pending.values():
        if target:
            incoming[target] += 1

    best = score = None
    for unit in sorted(available.keys() | removals.keys()):
        equip = available.get(unit, ())
        remove = removals.get(unit, ())
        growth = len(remove) - len(equip)
        if used + growth > capacity and growth >= 0:
            continue
        rank = (len(equip) == incoming[unit], len(equip) + len(remove), -growth)
        if score is None or rank > score:
            best, score = (unit, sorted(remove), sorted(equip)), rank
    return best


def _schedule(mods, changes, capacity, *, combine_removals=False, batch=False):
    holders = {m['id']: m.get('equipped_to') or None for m in mods}
    slots = {m['id']: m['slot_id'] for m in mods}
    occupied = {(base, slots[mid]): mid for mid, base in holders.items() if base}
    used = peak = sum(base is None for base in holders.values())
    pending = dict(changes)
    moves = []
    while pending:
        available = defaultdict(list)
        removals = defaultdict(list)
        for mid, target in pending.items():
            holder = holders[mid]
            if holder:
                removals[holder].append(mid)
            elif target:
                available[target].append(mid)

        batched = _batch_operation(available, removals, pending, used, capacity) if batch else None
        if batched is not None:
            unit, remove, equip = batched
        elif available:
            # Model the net storage change of a mixed request. The executor checks
            # the resulting arrangement against a fresh game snapshot.
            unit = max(sorted(available), key=lambda base: (
                sum((base, slots[mid]) not in occupied for mid in available[base]),
                len(available[base])))
            equip = sorted(available[unit])
            remove = sorted(occupied[unit, slots[mid]] for mid in equip if (unit, slots[mid]) in occupied)
            if used > capacity and len(remove) == len(equip):
                return None, peak
            if combine_removals:
                spare = capacity - used + len(equip) - len(remove)
                extra = sorted(set(removals[unit]) - set(remove))
                remove = sorted(remove + extra[:max(0, spare)])
        elif used < capacity:
            # Finish chains that return their temporary space before starting any
            # chain whose last module remains in storage.
            growing = _growing_paths(pending, occupied, slots)
            priority = {mid for mid, grows in growing.items() if not grows}
            if not priority:
                # Starting in the middle of a growing chain would consume the last
                # free slot before its remaining predecessors can reach their targets.
                successors = {occupied.get((target, slots[mid])) for mid, target in pending.items() if target}
                priority = pending.keys() - successors
            candidates = {base: [mid for mid in ids if mid in priority] for base, ids in removals.items()}
            unit = max(sorted(candidates), key=lambda base: len(candidates[base]))
            remove = sorted(candidates[unit])[:capacity - used]
            equip = []
        else:
            return None, peak

        moves.append({'unit': unit, 'remove': remove, 'equip': equip})
        used += len(remove) - len(equip)
        peak = max(peak, used)
        for mid in remove:
            del occupied[unit, slots[mid]]
            holders[mid] = None
            if pending[mid] is None:
                del pending[mid]
        for mid in equip:
            occupied[unit, slots[mid]] = mid
            holders[mid] = unit
            del pending[mid]
    return moves, peak


def plan_operations(mods, results, locked, credits):
    changes = _changes(mods, results, locked)
    by_id = {m['id']: m for m in mods}
    used = sum(not m.get('equipped_to') for m in mods)
    final = used + sum(
        int(target is None) - int(not by_id[mid].get('equipped_to')) for mid, target in changes.items())
    try:
        cost = sum(REMOVAL_COST[by_id[mid]['rarity']] for mid in changes if by_id[mid].get('equipped_to'))
    except KeyError:
        raise ga.AccountError('Не удалось определить стоимость снятия одного из модулей.') from None
    moves, peak = _schedule(mods, changes, STORAGE_LIMIT) if not changes or final <= STORAGE_LIMIT else (None, None)
    if changes and final <= STORAGE_LIMIT:
        for batch in (False, True):
            candidate, candidate_peak = _schedule(mods, changes, STORAGE_LIMIT, combine_removals=True, batch=batch)
            if candidate is not None and (moves is None or len(candidate) < len(moves)):
                moves, peak = candidate, candidate_peak
    errors = []
    if moves is None:
        if final > STORAGE_LIMIT:
            errors.append(f'После переноса на складе будет {final} из {STORAGE_LIMIT}. Освободите хотя бы {final - STORAGE_LIMIT} мест.')
        else:
            errors.append('Для промежуточной перестановки не хватает места. Освободите хотя бы один слот на складе и обновите проверку.')
    if cost and credits is None:
        errors.append('Игра не передала баланс кредитов. Обновите проверку перед применением.')
    elif cost and credits < cost:
        errors.append(f'Не хватает кредитов: {cost - credits:,}.'.replace(',', ' '))
    return moves or [], dict(used=used, peak=peak if moves is not None else None, final=final,
                             limit=STORAGE_LIMIT, cost=cost, credits=credits, errors=errors,
                             units=len({m['unit'] for m in moves or []}), modules=len(changes))


def request(snapshot, op):
    """UpdateModsRequest: UnitId=1, ModEquippedId=2, ModUnequippedId=3.

    Verified in Android 0.41.2115745 ProtoOutput.dll ProtoMember attributes:
    UnitId field 0x04000e2e -> 1; properties 0x17000178 -> 2 and
    0x17000179 -> 3. AutoAssigned is tag 5, omitted (false).
    No upgrade, sale or calibration operation.
    """
    unit_id = snapshot['unit_ids'].get(op['unit'])
    if not unit_id or not snapshot['_is_current']():
        raise ga.AccountError('Персонаж недоступен или подключение изменилось.')
    args = [(1, 2, unit_id.encode())]
    args.extend((2, 2, mid.encode()) for mid in op['equip'])
    args.extend((3, 2, mid.encode()) for mid in op['remove'])
    rows = ga.fields(ga.read_request(snapshot['_raw'], snapshot['_expected']))
    return ga.pack([r for r in rows if r[0] not in (4, 5, 6)] + [
        (4, 2, b'StatModRpc'), (5, 2, b'UpdateMods'), (6, 2, ga.pack(args))])


async def apply(user, code, data, save):
    async with httpx.AsyncClient(timeout=25, follow_redirects=False) as client:
        return await _apply(user, code, data, save, client)


async def _apply(user, code, data, save, client):
    options = {'client': client}
    if data.get('external_account'):
        options['personal'] = True
    fresh = await snapshot(user, code, **options)
    if fresh['connection'] != data['connection'] or fresh['fingerprint'] != data['fingerprint']:
        raise ga.AccountError('Инвентарь, прокачка или подключение изменились. Выполните новый Dry run.')
    ops, estimate = plan_operations(fresh['mods'], data['results'], set(data.get('locked', [])), fresh.get('credits'))
    data['transfer'] = estimate
    data['operation_count'] = len(ops)
    if estimate['errors']:
        raise ga.AccountError(' '.join(estimate['errors']))
    expected = {m['id']: dict(m) for m in fresh['mods']}
    current = fresh
    for index, op in enumerate(ops):
        # The last verified inventory is also the precondition for the next request.
        cost = sum(REMOVAL_COST[expected[mid]['rarity']] for mid in op['remove'])
        if cost and (current.get('credits') is None or current['credits'] < cost):
            raise ga.AccountError('Баланс кредитов изменился. Проверьте оставшиеся переносы.')
        body = request(current, op)
        data['in_flight'] = {'step': index + 1, 'total': len(ops), **op}
        save(data)
        try:
            await ga._read_payload(body, 'StatModRpc', 'UpdateMods', allow_empty=True, client=client)
        except ga.SessionExpired:
            raise
        except ga.AccountError as error:
            raise ga.AccountError(str(error).replace('отклонила чтение', 'отклонила перестановку')) from None
        for mid in op['remove']:
            expected[mid]['equipped_to'] = None
        for mid in op['equip']:
            expected[mid]['equipped_to'] = op['unit']
        actual = await snapshot(user, code, **options)
        if (actual['connection'] != data['connection'] or
                actual['fingerprint'] != plans.fingerprint(expected.values(), fresh['progress'])):
            raise ga.AccountError('Итог операции отличается от плана. Остановлено; проверьте текущую расстановку в игре.')
        current = actual
        data['completed_steps'] = index + 1
        data['in_flight'] = None
        save(data)
    data['completed_steps'] = len(ops)
    data['verified'] = True
    return data
