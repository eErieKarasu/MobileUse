from collections import Counter

import pytest

from app_automation.apps.sichuan_mahjong.benchmark import Round, benchmark, efficiency_discard, speed_tiebreak
from app_automation.apps.sichuan_mahjong.settlement import Payment
from app_automation.apps.sichuan_mahjong.state import TILES


def test_matched_rounds_conserve_all_tiles_and_payments():
    for seed in range(10):
        game = Round(seed)
        twin = Round(seed)
        assert (game.hands, game.wall, game.dealer) == (twin.hands, twin.wall, twin.dealer)
        result = game.play([efficiency_discard]*4)
        cards = Counter(game.wall)
        for hand, seat in zip(game.hands, game.public):
            cards.update(hand)
            cards.update(seat.river)
            assert seat.revealed == []
            for meld in seat.melds:
                cards[meld.tile] += 4 if meld.kind == 'gang' else 3
        assert cards == Counter({t:4 for t in TILES})
        assert all(sum(vector) == 0 for vector in result.units.values())
        assert all(result.units['hu'][i] == result.won_units[i] - result.deal_in_paid[i]
                   - result.self_draw_paid[i] for i in range(4))
        assert sum(result.won) >= 3 or not game.wall


def test_only_public_state_visible_and_seats_rotate():
    game = Round(209)
    for player in range(4):
        tile = game.wall.popleft()
        game.hands[player].append(tile)
        board = game.board(player, tile)
        assert board.hand == game.hands[player]
        assert board.remaining == len(game.wall)
        assert sum(board.visible()) == 14
        assert board.seats[1].missing == game.public[(player+1)%4].missing
        game.hands[player].remove(tile)
        game.wall.appendleft(tile)


def test_kong_transfer_is_not_refunded_twice_and_multiple_winners_keep_refund():
    payment = Payment(2,0,2)
    for winners in ({1:0}, {1:0, 3:0}):
        game = Round(876)
        game.refundable = [payment]
        game.last_kong = [payment]
        game.record_wins(winners,0)
        if len(winners) == 1:
            assert game.result.units['transfer'] == [-2,2,0,0]
            assert game.refundable == []
        else:
            assert game.result.units['transfer'] == [0]*4
            assert game.refundable == [payment]


def test_wall_exhaustion_charges_flower_ready_and_refund():
    game = Round(34)
    for seat in game.public:
        seat.missing = 'p'
    game.public[3].won = True
    game.hands[0] = ['1p']*2
    game.hands[1] = [str(n)+'m' for n in (1,1,2,2,3,3,4,4,5,5,6,6,7)]
    game.hands[2] = ['1s','2s','4m','8m','7s','8s','5m','1m','2m','4s','4s','7m','9s']
    game.refundable = [Payment(1,2,2)]
    game.settle_draw()
    assert game.result.units['flower'] == [-48,16,16,16]
    assert game.result.units['ready'] == [0,16,-16,0]
    assert game.result.units['refund'] == [0,2,-2,0]


def test_paired_report_runs_all_seats_without_changing_controls():
    result = benchmark(1, 3, 2)
    assert result['games'] == 5 and result['paired_seats'] == 4
    rows = result['results'][0]['seats']
    assert [r['seat'] for r in rows] == [0,1,2,3]
    assert sum(r['baseline'] for r in rows) == 0
    assert result['net_gain_per_game'] == sum(result['difference_by_type'].values())
    assert result['wall_bootstrap_95'] is None
    with pytest.raises(ValueError):
        benchmark(0,0,2)


def test_speed_tiebreak_resolves_noise_but_preserves_clear_benefits():
    slow = dict(shanten=2, ukeire=18, discard_tile='1m')
    fast = dict(shanten=1, ukeire=8, discard_tile='2m')
    ranked = [slow, fast]
    assert speed_tiebreak(ranked, {'1m': [10,0,0,0], '2m': [2,2,2,2]}) is fast
    assert speed_tiebreak(ranked, {'1m': [12,6,18,23], '2m': [10,4,16,21]}) is slow


def test_sample_returns_reproduce_scores_without_changing_default_advice():
    from app_automation.apps.sichuan_mahjong.advisor import advise
    from app_automation.apps.sichuan_mahjong.state import Board
    from app_automation.apps.sichuan_mahjong.vision import RESOURCES
    board = Board.model_validate_json((RESOURCES / 'example-board.json').read_bytes())
    sample_returns = {}
    rows = advise(board, 16, discard_returns=sample_returns)
    assert rows == advise(board, 16)
    for r in rows:
        if tile := r.get('discard_tile'):
            assert sum(sample_returns[tile])/16 == pytest.approx(r['score'], abs=.00051)
