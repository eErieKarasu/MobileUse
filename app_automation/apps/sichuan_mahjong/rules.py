"""Exact hand structure for the 108-tile, missing-suit Sichuan variant."""
from functools import lru_cache
from itertools import product

from .state import SUITS, TILES


@lru_cache(maxsize=16384)
def _suit_shapes(suit):
    """Non-dominated (melds, incomplete sets, head) for each possible head."""
    if not any(suit):
        return ((0, 0, 0),)
    i = next(i for i, n in enumerate(suit) if n)
    options = [((i,), (0, 0, 0))]
    if suit[i] >= 3:
        options.append(((i, i, i), (1, 0, 0)))
    if suit[i] >= 2:
        options.extend([((i, i), (0, 1, 0)), ((i, i), (0, 0, 1))])
    if i < 7 and suit[i + 1] and suit[i + 2]:
        options.append(((i, i + 1, i + 2), (1, 0, 0)))
    for j in (i + 1, i + 2):
        if j < 9 and suit[j]:
            options.append(((i, j), (0, 1, 0)))
    best = {}
    for used, (dm, dt, dp) in options:
        rest = list(suit)
        for tile in used:
            rest[tile] -= 1
        for m, t, p in _suit_shapes(tuple(rest)):
            if p + dp <= 1:
                key = (m + dm, p + dp)
                best[key] = max(best.get(key, 0), t + dt)
    return tuple((m, t, p) for (m, p), t in best.items())


@lru_cache(maxsize=90000)
def shanten(hand, opened, missing):
    """-1 complete, 0 tenpai. Tiles in the declared suit cannot make sets."""
    suits = [hand[i*9:i*9+9] for i, suit in enumerate(SUITS) if suit != missing]
    best = 8
    if opened == 0:
        best = 6 - sum(n // 2 for suit in suits for n in suit)
    for shapes in product(*(_suit_shapes(suit) for suit in suits)):
        melds = opened + sum(s[0] for s in shapes)
        head = sum(s[2] for s in shapes)
        if head <= 1 and melds <= 4:
            partial = min(4 - melds, sum(s[1] for s in shapes))
            best = min(best, 8 - 2 * melds - partial - head)
    # Even four complete sets cannot be tenpai if the thirteenth tile is
    # forced out: a legal eye still needs two draws of the same face.
    usable = sum(sum(suit) for suit in suits)
    return max(best, 13 - 3 * opened - usable)


def change(hand, index, delta):
    return hand[:index] + (hand[index] + delta,) + hand[index+1:]


def legal_discards(hand, missing):
    occupied = [i for i, n in enumerate(hand) if n]
    return [i for i in occupied if TILES[i][1] == missing] or occupied


def effective(hand, opened, missing, unseen):
    start = shanten(hand, opened, missing)
    return {i: n for i, n in enumerate(unseen)
            if n and TILES[i][1] != missing and hand[i] < 4
            and shanten(change(hand, i, 1), opened, missing) < start}


def win_pattern(hand, melds, missing):
    """Return the single best named table entry. No duplicate component scoring."""
    if sum(hand) + 3 * len(melds) != 14 or shanten(hand, len(melds), missing) != -1:
        return None
    suits = {TILES[i][1] for i, n in enumerate(hand) if n}
    suits.update(m.tile[1] for m in melds)
    if missing in suits:
        return None
    pure = len(suits) == 1
    candidates = [(2, '清一色') if pure else (0, '平胡')]
    if not melds and all(n % 2 == 0 for n in hand):
        roots = hand.count(4)
        kind = ('七对', '龙七对', '双龙七对', '三龙七对')[roots]
        candidates.append((2 + roots + 2 * pure, ('清' if pure else '') + kind))
    if hand.count(2) == 1 and all(n in (0, 2, 3) for n in hand):
        candidates.append((3, '清碰') if pure else (1, '碰碰胡'))
    if len(melds) == 4:
        candidates.append((4, '清金钩钓') if pure else (2, '金钩钓'))
        if all(m.kind == 'gang' for m in melds):
            candidates.append((8, '清十八罗汉') if pure else (6, '十八罗汉'))
    fan, name = max(candidates)
    return {'name': name, 'fan': fan, 'multiple': 2 ** fan}


def ready_multiple(hand, melds, missing):
    """Highest legal wait for draw settlement; a fifth physical copy cannot win."""
    if shanten(hand, len(melds), missing) != 0:
        return 0
    committed = {m.tile: 4 if m.kind == 'gang' else 3 for m in melds}
    best = 0
    for i, tile in enumerate(TILES):
        if tile[1] != missing and hand[i] + committed.get(tile, 0) < 4:
            pattern = win_pattern(change(hand, i, 1), melds, missing)
            if pattern:
                best = max(best, pattern['multiple'])
    return best
