"""Bounded self-draw rollouts with common random numbers across alternatives."""
from __future__ import annotations

from functools import lru_cache
from itertools import combinations
from random import Random

from .rules import change, effective, legal_discards, ready_multiple, shanten, win_pattern
from .opponents import discard_costs
from .settlement import hu_payments, kong_payments
from .state import Board, INDEX, Meld, NAMES, SUITS, TILES, counts, label


@lru_cache(maxsize=65000)
def _shape(hand, opened, missing):
    # Tie-break by sets/pairs and nearby sequential tiles, ignoring the missing suit.
    links = pairs = 0
    for i, n in enumerate(hand):
        if n and TILES[i][1] != missing:
            pairs += n // 2
            for distance, weight in ((1, 2), (2, 1)):
                if i % 9 + distance < 9:
                    links += weight * min(n, hand[i + distance])
    return (-shanten(hand, opened, missing), links + 3 * pairs, pairs)


def _opening(hand, phase, samples):
    candidates = []
    if phase == 'choose_missing':
        for suit in SUITS:
            quality = _shape(hand, 0, suit)
            n = sum(hand[SUITS.index(suit)*9:SUITS.index(suit)*9+9])
            candidates.append(((*quality[:1], -n, *quality[1:]), '定缺' + NAMES[suit],
                               f'缺门有 {n} 张，可用牌形为 {max(0, -quality[0])} 向听'))
    else:
        # The giver is a different seat from the receiver. The same possible
        # same-suit incoming triples are compared against every outgoing choice.
        rng = Random(1037)
        unseen = [[i for i in range(s*9, s*9+9) for _ in range(4-hand[i])] for s in range(3)]
        arrivals = [rng.sample(rng.choice(unseen), 3) for _ in range(samples)]
        for suit in SUITS:
            owned = [i for i, n in enumerate(hand) for _ in range(n) if TILES[i][1] == suit]
            for group in sorted(set(combinations(owned, 3))):
                keep = hand
                for i in group:
                    keep = change(keep, i, -1)
                totals = [0, 0, 0]
                for arrival in arrivals:
                    after = keep
                    for tile in arrival:
                        after = change(after, tile, 1)
                    quality = max(_shape(after, 0, missing) for missing in SUITS)
                    for i, val in enumerate(quality):
                        totals[i] += val
                candidates.append((tuple(totals),
                                   '换出' + '、'.join(label(TILES[i]) for i in group),
                                   f'模拟换入后平均 {-totals[0]/samples:.2f} 向听，保留 {sum(n//2 for n in keep)} 对牌'))
    return [{'action': action, 'reason': reason} for _, action, reason in sorted(candidates, reverse=True)]


@lru_cache(maxsize=50000)
def _policy(hand, opened, missing):
    return max((change(hand, i, -1) for i in legal_discards(hand, missing)),
               key=lambda after: _shape(after, opened, missing))


def _rollouts(board, unseen, samples):
    wall = [i for i, n in enumerate(unseen) for _ in range(n)]
    active = 1 + len(board.opponents)
    # Responding out of turn changes who gets the next draw. Normal continuations
    # use the number of intervening active seats in counterclockwise play.
    before_me = len(board.opponents)
    if board.phase == 'respond':
        before_me = sum(not board.seats[i].won for i in range(board.incoming_seat + 1, 4))
    draws = max(0, (board.remaining + active - 1 - before_me) // active)
    rng = Random(71039)
    paths = [rng.sample(wall, min(len(wall), draws + 1)) for _ in range(samples)]
    return draws, paths


def _project(hand, melds, board, paths, turns, kong_credit=0):
    opened, missing = len(melds), board.me.missing
    wins = 0
    returns = []
    # Opponents' end states are hidden. These priors are used only for the
    # estimated draw penalty, never to declare that someone is actually ready.
    opposing_ready = [min(.9, .55 + .08*len(seat.melds)) for seat in board.opponents]
    expected_not_ready_loss = sum(opposing_ready)
    expected_payers = len(opposing_ready) - sum(opposing_ready)
    max_waits = {}
    for path in paths:
        current = hand
        payout = 0.
        for tile in path[:turns]:
            drawn = change(current, tile, 1)
            if shanten(drawn, opened, missing) == -1:
                pattern = win_pattern(drawn, melds, missing)
                if pattern:
                    wins += 1
                    payout = pattern['multiple'] * len(board.opponents) + kong_credit
                    break
            current = _policy(drawn, opened, missing)
        else:
            if any(n and TILES[i][1] == missing for i, n in enumerate(current)):
                payout = -16 * len(board.opponents)
            else:
                if current not in max_waits:
                    max_waits[current] = ready_multiple(current, melds, missing)
                if max_waits[current]:
                    payout = max_waits[current] * expected_payers + kong_credit
                else:
                    payout = -expected_not_ready_loss
        returns.append(payout)
    n = len(paths)
    return wins/n, returns


def _last_discard(rest, discard, board, unseen):
    """At an exhausted wall the last opponent's entire hand may be deducible."""
    if discard is None or board.phase != 'discard' or board.remaining or len(board.opponents) != 1:
        return None
    other, = board.opponents
    if other.missing is None or sum(unseen) != 13 - 3 * len(other.melds):
        return None
    # Without the earlier receipts, outstanding kong refunds are unknown.
    if any(m.kind == 'gang' for seat in board.seats for m in seat.melds):
        return None
    if any(n and TILES[i][1] == other.missing for i, n in enumerate(unseen)) or any(
            n and TILES[i][1] == board.me.missing for i, n in enumerate(rest)):
        return None
    ours = ready_multiple(rest, board.me.melds, board.me.missing)
    theirs = ready_multiple(unseen, other.melds, other.missing)
    draw_result = (ours if not theirs else 0) - (theirs if not ours else 0)
    win = win_pattern(change(unseen, discard, 1), other.melds, other.missing)
    # The other player may pass. Assume they take the more profitable legal
    # response; any undisclosed temporary ron lock makes this conservative.
    if win and -win['multiple'] <= draw_result:
        return -win['multiple'], f'余牌可还原对手手牌，若其可荣胡，将支付{win["name"]} {win["multiple"]} 倍'
    return draw_result, f'余牌可还原对手手牌，流局查叫净额 {draw_result:+d} 倍'


def advise(board: Board, samples: int = 40, *, discard_returns=None):
    if not 1 <= samples <= 512:
        raise ValueError('模拟次数必须在 1 到 512 之间')
    if board.phase == 'waiting':
        return []
    hand = counts(board.hand)
    if board.phase in ('exchange', 'choose_missing'):
        return _opening(hand, board.phase, samples)
    opened = board.me.melds
    missing = board.me.missing
    unseen = tuple(4 - n for n in board.visible())
    draws, paths = _rollouts(board, unseen, samples)
    risks = discard_costs(board, unseen, samples)
    rows = []
    active = [i for i, seat in enumerate(board.seats) if not seat.won]

    def continuation(title, rest, melds, *, discard=None, credit=0, turns=draws):
        live = effective(rest, len(melds), missing, unseen)
        distance = shanten(rest, len(melds), missing)
        win_rate, returns = _project(rest, melds, board, paths, turns, credit)
        projected = sum(returns) / len(returns)
        risk = risks[discard] if discard is not None else 0.
        rows.append({'action': title, 'shanten': distance, 'ukeire': sum(live.values()),
                     'effective': {label(TILES[i]): n for i, n in live.items()},
                     'self_draw_rate': round(win_rate, 3), 'risk_cost': round(risk, 3),
                     'score': round(projected - risk, 3)})
        if discard is not None:
            rows[-1]['discard_tile'] = TILES[discard]
        end = _last_discard(rest, discard, board, unseen)
        if end:
            rows[-1].update(score=end[0], reason=end[1], risk_cost=None)
        if discard_returns is not None and board.phase == 'discard' and discard is not None:
            discard_returns[TILES[discard]] = ([end[0]] * len(returns) if end
                                                else [v-risk for v in returns])

    def after_discard(title, holding, melds):
        for i in legal_discards(holding, missing):
            continuation(title + '打' + label(TILES[i]), change(holding, i, -1), melds, discard=i,
                         turns=board.remaining // len(active))

    if board.phase == 'discard':
        if 'hu' not in board.offers or 'pass' in board.offers:
            after_discard('过胡后' if 'hu' in board.offers else '', hand, opened)
    elif 'pass' in board.offers:
        continuation('过', hand, opened)

    incoming = board.incoming
    if 'hu' in board.offers:
        complete = change(hand, INDEX[incoming], 1) if incoming else hand
        pattern = win_pattern(complete, opened, missing)
        if pattern is None:
            raise ValueError('胡牌提示与手牌不符，请核对定缺、来牌及副露')
        payments = hu_payments({0: pattern['fan']}, active, board.incoming_seat)
        rows.append({'action': '胡' if incoming else '自摸', 'pattern': pattern, 'shanten': -1,
                     'score': sum(p.amount for p in payments), 'reason': f'{pattern["name"]}，{len(payments)} 家支付'})

    can_claim = incoming and incoming[1] != missing
    if 'peng' in board.offers:
        if not can_claim or hand[INDEX[incoming]] < 2:
            raise ValueError('碰牌提示与可见牌不符')
        after_discard('碰' + label(incoming) + '后', change(hand, INDEX[incoming], -2),
                      opened + [Meld(kind='peng', tile=incoming)])
    for kind in ('minggang', 'angang', 'bugang'):
        if kind not in board.offers:
            continue
        options = []
        for i, n in enumerate(hand):
            tile = TILES[i]
            if tile[1] == missing or board.remaining == 0:
                continue
            if kind == 'minggang' and n == 3 and incoming == tile:
                options.append((i, 3, '明杠'))
            elif kind == 'angang' and n == 4:
                options.append((i, 4, '暗杠'))
            elif kind == 'bugang' and n and any(m.tile == tile and m.kind == 'peng' for m in opened):
                options.append((i, 1, '补杠'))
        if not options:
            raise ValueError('杠牌提示与手牌、副露或剩余张数不符')
        for i, take, name in options:
            tile = TILES[i]
            credit = sum(p.amount for p in kong_payments(kind, 0, active, discarder=board.incoming_seat,
                                                         just_drawn=board.drawn == tile))
            melds = [m for m in opened if m.tile != tile] + [Meld(kind='gang', tile=tile)]
            after = change(hand, i, -take)
            # First draw after claiming a kong is the replacement; no extra turn
            # may be created beyond the last wall tile.
            turns = 1 + (board.remaining - 1) // (len(board.opponents) + 1)
            continuation(name + label(tile), after, melds, credit=credit, turns=turns)
    if not rows:
        raise ValueError('当前决策阶段缺少可用操作')
    # If hu is mandatory on this screen, ordinary discards do not waive it.
    if board.phase == 'discard' and 'hu' in board.offers and 'pass' not in board.offers:
        rows = [row for row in rows if row['action'] == '自摸']
    return sorted(rows, key=lambda row: (-row['score'], row['shanten'], -row.get('ukeire', 0)))
