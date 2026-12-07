"""Paired, four-seat discard-policy evaluation using only a player's observations."""
from __future__ import annotations

from collections import Counter, deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from math import sqrt
from random import Random
from statistics import mean, stdev

from .advisor import advise
from .rules import change, effective, legal_discards, ready_multiple, shanten, win_pattern
from .settlement import Payment, hu_payments, kong_payments, transfer_amount
from .state import Board, INDEX, Meld, SUITS, Seat, TILES, counts


def efficiency_discard(board):
    hand = counts(board.hand)
    opened = len(board.me.melds)
    missing = board.me.missing
    unseen = tuple(4-n for n in board.visible())

    def rank(tile):
        after = change(hand, tile, -1)
        live = effective(after, opened, missing, unseen)
        return shanten(after, opened, missing), -sum(live.values()), tile

    return TILES[min(legal_discards(hand, missing), key=rank)]


def _exchange(hand):
    grouped = [[t for t in hand if t[1] == s] for s in SUITS]
    # All four use the shortest eligible suit, sending isolated tiles first.
    suit = min((group for group in grouped if len(group) >= 3), key=len)

    def links(tile):
        rank = int(tile[0])
        return (suit.count(tile), sum(1 for t in suit if 0 < abs(int(t[0])-rank) <= 2), tile)

    return sorted(suit, key=links)[:3]


CATEGORIES = ('hu', 'kong', 'transfer', 'flower', 'ready', 'refund')


@dataclass
class Result:
    units: dict = field(default_factory=lambda: {key: [0]*4 for key in CATEGORIES})
    won: list = field(default_factory=lambda: [False]*4)
    deals_in: list = field(default_factory=lambda: [0]*4)
    won_units: list = field(default_factory=lambda: [0]*4)
    deal_in_paid: list = field(default_factory=lambda: [0]*4)
    self_draw_paid: list = field(default_factory=lambda: [0]*4)

    def pay(self, category, payments):
        balance = self.units[category]
        for event in payments:
            balance[event.payer] -= event.amount
            balance[event.winner] += event.amount

    def net(self, seat):
        return sum(vector[seat] for vector in self.units.values())


class Round:
    """The referee owns the wall and all hands. Discard policies only receive Board."""
    def __init__(self, seed):
        rng = Random(seed)
        tiles = list(TILES) * 4
        rng.shuffle(tiles)
        self.wall = deque(tiles)
        self.dealer = rng.randrange(4)
        self.hands = [[self.wall.popleft() for _ in range(13)] for _ in range(4)]
        outgoing = [_exchange(hand) for hand in self.hands]
        for player, hand in enumerate(self.hands):
            for tile in outgoing[player]:
                hand.remove(tile)
            hand.extend(outgoing[(player-1) % 4])
        self.public = []
        for hand in self.hands:
            missing = min(SUITS, key=lambda suit: sum(t[1] == suit for t in hand))
            self.public.append(Seat(missing=missing, won=False, river=[], melds=[], revealed=[]))
        self.result = Result()
        self.refundable = []
        self.last_kong = []

    def active(self):
        return [i for i, seat in enumerate(self.public) if not seat.won]

    def following(self, player):
        return [(player+i) % 4 for i in (1,2,3,4) if not self.public[(player+i)%4].won]

    def board(self, player, drawn):
        seats = self.public[player:] + self.public[:player]
        return Board(phase='discard', hand=self.hands[player].copy(), seats=seats,
                     drawn=drawn, incoming_seat=None, remaining=len(self.wall), offers=[],
                     last_kong_gain=sum(p.amount for p in self.last_kong))

    def win(self, player, extra=None):
        hand = counts(self.hands[player])
        if extra is not None:
            hand = change(hand, INDEX[extra], 1)
        s = self.public[player]
        return win_pattern(hand, s.melds, s.missing)

    def record_wins(self, winners, discarder=None):
        payments = hu_payments(winners, self.active(), discarder)
        self.result.pay('hu', payments)
        costs = self.result.self_draw_paid if discarder is None else self.result.deal_in_paid
        for p in payments:
            self.result.won_units[p.winner] += p.amount
            costs[p.payer] += p.amount
        if discarder is not None:
            self.result.deals_in[discarder] += 1
            amount = transfer_amount(sum(p.amount for p in self.last_kong), len(winners))
            if amount:
                self.result.pay('transfer', [Payment(discarder, next(iter(winners)), amount)])
                # This particular kong income has already left its original earner.
                del self.refundable[-len(self.last_kong):]
        for player in winners:
            self.public[player].won = self.result.won[player] = True
        self.last_kong = []

    def kong(self, kind, tile, player, discarder=None):
        hand, seat = self.hands[player], self.public[player]
        take = {'minggang': 3, 'angang': 4, 'bugang': 1}[kind]
        for _ in range(take):
            hand.remove(tile)
        if kind == 'bugang':
            seat.melds.remove(Meld(kind='peng', tile=tile))
        seat.melds.append(Meld(kind='gang', tile=tile))
        self.last_kong = kong_payments(kind, player, self.active(), discarder=discarder,
                                       just_drawn=kind == 'bugang')
        self.refundable.extend(self.last_kong)
        self.result.pay('kong', self.last_kong)

    def own_kong(self, player, drawn):
        hand, seat = self.hands[player], self.public[player]
        if not self.wall or any(t[1] == seat.missing for t in hand):
            return False
        if any(m.kind == 'peng' and m.tile == drawn for m in seat.melds):
            self.kong('bugang', drawn, player)
            return True
        for tile, n in sorted(Counter(hand).items()):
            if n == 4:
                self.kong('angang', tile, player)
                return True
        return False

    def claim(self, player, tile):
        """Resolve all wins before any meld. Return next actor and their draw source."""
        order = [p for p in self.following(player) if p != player]
        winners = {}
        for p in order:
            if pattern := self.win(p, tile):
                winners[p] = pattern['fan']
        if winners:
            self.record_wins(winners, player)
            return next(reversed(winners)), 'after_win'
        self.last_kong = []
        if self.wall:
            for p in order:
                hand, seat = self.hands[p], self.public[p]
                qty = hand.count(tile)
                if qty < 2 or tile[1] == seat.missing or any(t[1] == seat.missing for t in hand):
                    continue
                if qty == 3:
                    self.public[player].river.pop()
                    self.kong('minggang', tile, p, player)
                    return p, 'replacement'
                before = counts(hand)
                after = change(before, INDEX[tile], -2)
                opened = len(seat.melds)
                best = min(shanten(change(after,i,-1), opened+1, seat.missing)
                           for i in legal_discards(after, seat.missing))
                if best < shanten(before, opened, seat.missing):
                    self.public[player].river.pop()
                    hand.remove(tile)
                    hand.remove(tile)
                    seat.melds.append(Meld(kind='peng', tile=tile))
                    return p, 'claimed'
        return order[0], 'normal'

    def settle_draw(self):
        active = self.active()
        pigs = {p for p in active if any(t[1] == self.public[p].missing for t in self.hands[p])}
        ready = {p: ready_multiple(counts(self.hands[p]), self.public[p].melds, self.public[p].missing)
                 for p in active if p not in pigs}
        self.result.pay('flower', [Payment(p, q, 16) for p in pigs for q in range(4) if q not in pigs])
        self.result.pay('ready', [Payment(p,q,n) for p in ready if not ready[p] for q,n in ready.items() if n])
        self.result.pay('refund', [Payment(e.winner, e.payer, e.amount) for e in self.refundable
                                   if e.winner in active and not ready.get(e.winner, 0)])

    def play(self, policies):
        player, source = self.dealer, 'normal'
        while len(self.active()) > 1 and self.wall:
            drawn = None
            if source != 'claimed':
                drawn = self.wall.pop() if source == 'replacement' else self.wall.popleft()
                self.hands[player].append(drawn)
                if win := self.win(player):
                    self.record_wins({player: win['fan']})
                    player, source = self.following(player)[0], 'normal'
                    continue
                if self.own_kong(player, drawn):
                    source = 'replacement'
                    continue
            board = self.board(player, drawn)
            allowed = legal_discards(counts(board.hand), board.me.missing)
            tile = TILES[allowed[0]] if len(allowed) == 1 else policies[player](board)
            if INDEX[tile] not in allowed:
                raise ValueError('策略返回非法弃牌')
            self.hands[player].remove(tile)
            self.public[player].river.append(tile)
            player, source = self.claim(player, tile)
            if source == 'after_win':
                player, source = self.following(player)[0], 'normal'
        if len(self.active()) > 1:
            self.settle_draw()
        return self.result


def speed_tiebreak(ranked, returns):
    """Keep the wider, faster hand when the apparent gain is within sampling noise."""
    first = ranked[0]
    fast = min(ranked, key=lambda r: (r['shanten'], -r['ukeire'], INDEX[r['discard_tile']]))
    if (fast['shanten'], fast['ukeire']) == (first['shanten'], first['ukeire']):
        return first
    differences = [a-b for a,b in zip(returns[first['discard_tile']], returns[fast['discard_tile']], strict=True)]
    if len(differences) < 2 or mean(differences) <= 2 * stdev(differences) / sqrt(len(differences)):
        return fast
    return first


def _paired_wall(seed, samples, policy):
    base = Round(seed).play([efficiency_discard]*4)
    rows = []
    for seat in range(4):
        decisions = Counter()

        def trial_discard(board):
            returns = {} if policy == 'tempo' else None
            ranked = advise(board, samples, discard_returns=returns)
            first = speed_tiebreak(ranked, returns) if returns is not None else ranked[0]
            best_shanten = min(r['shanten'] for r in ranked)
            widest = max(r['ukeire'] for r in ranked if r['shanten'] == best_shanten)
            decisions['choices'] += 1
            if first['shanten'] > best_shanten:
                decisions['higher_shanten'] += 1
            elif first['ukeire'] < widest:
                decisions['narrower_ukeire'] += 1
            return first['discard_tile']

        policies = [efficiency_discard]*4
        policies[seat] = trial_discard
        trial = Round(seed).play(policies)
        rows.append({'seat': seat, 'net': trial.net(seat), 'baseline': base.net(seat),
                     'won': trial.won[seat], 'baseline_won': base.won[seat],
                     'deals_in': trial.deals_in[seat], 'baseline_deals_in': base.deals_in[seat],
                     'choices': dict(decisions),
                     'hu_breakdown': {k: getattr(trial,k)[seat] - getattr(base,k)[seat] for k in
                                      ('won_units','deal_in_paid','self_draw_paid')},
                     'difference_by_type': {key: trial.units[key][seat] - base.units[key][seat]
                                            for key in CATEGORIES}})
    return {'seed': seed, 'seats': rows}


def benchmark(walls, seed, samples, workers=1, policy='current'):
    if policy not in ('current', 'tempo'):
        raise ValueError('未知的评测策略')
    if not 1 <= walls <= 10000 or not 1 <= workers <= 8 or not 1 <= samples <= 512:
        raise ValueError('牌墙数应为 1–10000，并行数为 1–8，决策样本数为 1–512')
    paired = partial(_paired_wall, samples=samples, policy=policy)
    seeds = range(seed, seed+walls)
    if workers == 1:
        results = list(map(paired, seeds))
    else:
        with ProcessPoolExecutor(max_workers=min(workers, walls)) as pool:
            results = list(pool.map(paired, seeds))
    rows = [r for w in results for r in w['seats']]
    deltas = [mean(r['net'] - r['baseline'] for r in w['seats']) for w in results]
    interval = None
    if walls >= 2:
        rng = Random(1149)
        means = sorted(mean(rng.choices(deltas, k=walls)) for _ in range(2000))
        interval = [means[49], means[1949]]
    return {'policy': policy, 'walls': walls, 'games': walls*5, 'paired_seats': len(rows), 'seed': seed, 'samples': samples,
            'net_gain_per_game': mean(deltas), 'wall_bootstrap_95': interval,
            'win_rate': mean(r['won'] for r in rows), 'baseline_win_rate': mean(r['baseline_won'] for r in rows),
            'deals_in_per_game': mean(r['deals_in'] for r in rows),
            'baseline_deals_in_per_game': mean(r['baseline_deals_in'] for r in rows),
            'difference_by_type': {key: mean(r['difference_by_type'][key] for r in rows) for key in CATEGORIES},
            'choices': dict(sum((Counter(r['choices']) for r in rows), Counter())),
            'hu_breakdown': {key: mean(r['hu_breakdown'][key] for r in rows)
                             for key in ('won_units','deal_in_paid','self_draw_paid')},
            'results': results}
