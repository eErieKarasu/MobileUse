"""Sample hidden tenpai hands consistent with public tiles, melds and dingque."""
from functools import lru_cache
from math import prod
from random import Random

from .rules import change, win_pattern
from .settlement import transfer_amount
from .state import INDEX, SUITS, TILES


@lru_cache(maxsize=3)
def _groups(missing):
    ids = [i for i, t in enumerate(TILES) if t[1] != missing]
    sets = [(i, i, i) for i in ids] + [(i,i+1,i+2) for i in ids if i%9 < 7]
    partial = ([(i,i) for i in ids] + [(i,i+1) for i in ids if i%9 < 8]
               + [(i,i+2) for i in ids if i%9 < 7])
    return sets, partial, [(i,i) for i in ids], [(i,) for i in ids]


def _hidden_ready(rng, unseen, opened, missing):
    sets, partial, pairs, singles = _groups(missing)
    left = 4 - opened
    if left == 4 and rng.random() < .12:
        groups = [pairs] * 6 + [singles]
    elif left == 0 or rng.random() < .22:
        groups = [sets] * left + [singles]
    else:
        groups = [sets] * (left-1) + [pairs, partial]
    counts = list(unseen)
    for options in groups:
        choices = []
        for group in options:
            # Ordered group tuples have adjacent repeats; check physical copies.
            if all(counts[tile] > group[:j].count(tile) for j, tile in enumerate(group)):
                choices.append(group)
        if not choices:
            return None
        for tile in rng.choice(choices):
            counts[tile] -= 1
    return tuple(a-b for a,b in zip(unseen, counts))


def discard_costs(board, unseen, samples):
    candidates = {INDEX[t] for t in board.hand}
    probabilities = {i: [] for i in candidates}
    cost = dict.fromkeys(candidates, 0.)
    progress = (56 - board.remaining) / 56
    for pos, seat in enumerate(board.seats[1:], 1):
        if seat.won:
            continue
        rng = Random(1399 + pos)
        eligible = [s for s in SUITS if all(m.tile[1] != s for m in seat.melds)]
        if seat.missing:
            eligible = [s for s in eligible if s == seat.missing]
        if not eligible:
            raise ValueError('对手定缺与副露矛盾')
        ready_prior = min(.95, .08 + .65*progress + .07*len(seat.melds))
        hits, units = dict.fromkeys(candidates, 0), dict.fromkeys(candidates, 0)
        accepted = 0
        for _ in range(max(32, samples)):
            missing = rng.choice(eligible)
            hidden = _hidden_ready(rng, unseen, len(seat.melds), missing)
            if hidden is None:
                continue
            accepted += 1
            for i in candidates:
                if TILES[i][1] == missing:
                    continue
                win = win_pattern(change(hidden, i, 1), seat.melds, missing)
                if win:
                    hits[i] += 1
                    units[i] += win['multiple']
        for i in candidates:
            if TILES[i][1] == seat.missing:
                continue
            # Weak prior reduces zero-hit noise in a small simulation.
            scale = ready_prior * (.78 ** seat.river.count(TILES[i])) / (accepted + 2)
            probabilities[i].append((hits[i] + .22) * scale)
            cost[i] += (units[i] + .44) * scale
    for i, chances in probabilities.items():
        single = sum(p * prod(1-q for j,q in enumerate(chances) if j != k)
                     for k,p in enumerate(chances))
        cost[i] += transfer_amount(board.last_kong_gain, 1) * single
    return cost
