import json

import pytest

from app_automation.apps.sichuan_mahjong.advisor import advise
from app_automation.apps.sichuan_mahjong.rules import change, effective, shanten, win_pattern
from app_automation.apps.sichuan_mahjong.settlement import hu_payments, kong_payments, transfer_amount
from app_automation.apps.sichuan_mahjong.state import Board, INDEX, Meld, counts
from app_automation.apps.sichuan_mahjong.vision import RESOURCES
from cli.mahjong import watch
from core.settings import Settings
from tasks.runner import run_tasks


def tiles(text):
    return [rank + group[-1] for group in text.split() for rank in group[:-1]]


def snapshot(**overrides):
    data = json.loads((RESOURCES/'example-board.json').read_text())
    data.update(overrides)
    return Board.model_validate(data)


@pytest.mark.parametrize('name,fan,hand,sets', [
    ('平胡', 0, '123567m 44455678s', ''),
    ('碰碰胡', 1, '111333m 44455588s', ''),
    ('清一色', 2, '11123455666789m', ''),
    ('七对', 2, '112233m 44556688s', ''),
    ('金钩钓', 2, '55s', '1m 2m 3s 4s'),
    ('清碰', 3, '11122233344455m', ''),
    ('龙七对', 3, '11112233m 445566s', ''),
    ('清七对', 4, '11223344556677m', ''),
    ('双龙七对', 4, '11112222m 445566s', ''),
    ('清金钩钓', 4, '55m', '1m 2m 3m 4m'),
    ('清龙七对', 5, '11112233445566m', ''),
    ('三龙七对', 5, '11112222m 444466s', ''),
    ('清双龙七对', 6, '11112222334455m', ''),
    ('十八罗汉', 6, '55s', '1m 2m 3s 4s'),
    ('清三龙七对', 7, '11112222333344m', ''),
    ('清十八罗汉', 8, '55m', '1m 2m 3m 4m'),
])
def test_all_named_hands(name, fan, hand, sets):
    melds = [Meld(kind='gang' if '罗汉' in name else 'peng', tile=t) for t in sets.split()]
    assert win_pattern(counts(tiles(hand)), melds, 'p') == dict(name=name, fan=fan, multiple=2**fan)


def test_ukeire_subtracts_every_visible_copy_and_handles_quads_as_two_pairs():
    hand = counts(tiles('1111223344556m'))
    assert shanten(hand, 0, 'p') == 0
    unseen = [4 - n for n in hand]
    unseen[INDEX['6m']] = 1
    live = effective(hand, 0, 'p', unseen)
    assert live[INDEX['6m']] == 1 and INDEX['1m'] not in live
    assert not win_pattern(change(hand, INDEX['6p'], 1), [], 'p')


def test_four_sets_and_a_missing_suit_singleton_still_need_two_draws():
    holding = counts(tiles('123456m 123456s 1p'))
    assert shanten(holding, 0, 'p') == 1
    assert shanten(change(holding, INDEX['9m'], 1), 0, 'p') == 0


def test_bound_task_and_no_device_fallback():
    kwargs = dict(game_id='sichuan_mahjong', task_id='分析牌局',
                  projection={'board': snapshot().model_dump(), 'samples': 4})
    result, = run_tasks(None, None, None, Settings(), **kwargs)
    assert result['candidates'][0]['action'] == '自摸'
    with pytest.raises(ValueError):
        run_tasks(object(), None, None, Settings(), **kwargs)
    with pytest.raises(ValueError):
        run_tasks(None, None, None, Settings(), **{**kwargs, 'task_id':'点击'})


def test_response_calls_and_last_tile():
    data = snapshot().model_dump()
    data.update(phase='respond', drawn=None, incoming_seat=1, remaining=0,
                offers=['peng','hu','pass'], hand=tiles('123567m 4455678s'))
    data['seats'][1]['river'].append('4s')
    data['seats'][2]['won'] = data['seats'][3]['won'] = True
    options = advise(Board.model_validate(data), 8)
    assert options[0]['action'] == '胡' and options[0]['score'] == 1
    assert any(row['action'].startswith('碰4条后打') for row in options)
    assert next(row for row in options if row['action']=='过')['self_draw_rate'] == 0


def test_enforce_actual_offers_and_missing_suit():
    data = snapshot().model_dump()
    data['seats'][0]['missing'] = 's'
    actions = advise(Board.model_validate({**data, 'offers':[]}), 4)
    assert all(row['action'].endswith('条') for row in actions)
    with pytest.raises(ValueError, match='胡牌提示'):
        advise(Board.model_validate(data), 2)
    assert [row['action'] for row in advise(snapshot(offers=['hu']), 2)] == ['自摸']


def test_opening_options_are_legal_and_reproducible():
    data = snapshot().model_dump()
    data['seats'][0]['missing'] = None
    data.update(phase='exchange', offers=[], drawn=None)
    board = Board.model_validate(data)
    rows = advise(board, 6)
    assert rows == advise(board, 6)
    assert len({r['action'] for r in rows}) == len(rows)
    for row in rows:
        names = row['action'][2:].split('、')
        assert len(names) == 3 and len({t[-1] for t in names}) == 1
    assert advise(Board.model_validate({**data,'phase':'choose_missing'}), 4)[0]['action'] == '定缺筒'


def test_four_copy_guard():
    data = snapshot().model_dump()
    data['seats'][1]['river'].extend(['4s','4s'])
    with pytest.raises(ValueError, match='超过四张'):
        Board.model_validate(data)


def test_real_kong_and_hu_payment_units():
    active = [0, 1, 3]
    assert [p.amount for p in hu_payments({0: 9}, active)] == [512,512]
    assert [(p.payer,p.winner,p.amount) for p in hu_payments({0: 1,3: 8}, active, 1)] == [(1,0,2),(1,3,256)]
    assert [p.amount for p in kong_payments('angang',0,active)] == [2,2]
    assert kong_payments('bugang',0,active) == []
    assert len(kong_payments('bugang',0,active,just_drawn=True)) == 2
    assert [p.payer for p in kong_payments('minggang',0,active,discarder=3)] == [3]
    assert transfer_amount(4,1) == 4 and transfer_amount(4,2) == 0


def test_example_hand_full_board_and_uncertainty():
    pytest.importorskip('cv2')
    from PIL import Image, ImageDraw
    from app_automation.apps.sichuan_mahjong.vision import TableReader, TileReader
    reader = TileReader()
    assert reader.read(Image.open(RESOURCES/'example-hand.png')) == snapshot().hand
    table = TableReader(RESOURCES/'example-layout.json')
    image = Image.open(RESOURCES/'example-table.png')
    assert table.observe(image) == snapshot()
    assert table.observe(image.resize((1200,760))) == snapshot()
    with pytest.raises(ValueError, match='宽高比'):
        table.observe(image.resize((600,400)))
    ImageDraw.Draw(image).rectangle((12,34,93,59),fill='red')
    with pytest.raises(ValueError, match='标记未知'):
        table.observe(image)


def test_changed_frame_withholds_previous_advice():
    first = snapshot()
    second = snapshot(offers=[])
    class Reader:
        def observe(self, board):
            return board
    frames = iter([first,second,second,second,None])
    messages = []
    with pytest.raises(StopIteration):
        watch(Reader(), lambda: next(frames), lambda b: str(b.offers), messages.append, interval=0)
    assert str(first.offers) not in messages and str(second.offers) in messages
    assert messages[-1] == '等待下一次决策'


def test_kong_options_and_win_eligibility_follow_current_prompt():
    data = snapshot(offers=[], remaining=4).model_dump()
    data.update(hand=tiles('111123567m 44455s'), offers=['angang','pass'], drawn='1m')
    assert any(r['action']=='暗杠1万' for r in advise(Board.model_validate(data), 6))
    data.update(hand=tiles('123567m 44455s'), offers=['bugang','pass'], drawn='1m')
    data['seats'][0]['melds'] = [dict(kind='peng', tile='1m')]
    assert any(r['action']=='补杠1万' for r in advise(Board.model_validate(data), 6))
    data.update(hand=tiles('11123567m 44455s'), phase='respond', drawn=None,
                incoming_seat=1, offers=['minggang','pass'])
    data['seats'][0]['melds'] = []
    data['seats'][1]['river'].append('1m')
    assert any(r['action']=='明杠1万' for r in advise(Board.model_validate(data), 6))


def test_opponents_declared_missing_suit_is_safe_even_after_kong():
    from app_automation.apps.sichuan_mahjong.opponents import discard_costs
    data = snapshot().model_dump()
    for seat in data['seats'][1:]:
        seat['missing'] = 'm'
    board = Board.model_validate({**data, 'last_kong_gain':6})
    risk = discard_costs(board, tuple(4-n for n in board.visible()), 8)
    assert risk[INDEX['5m']] == 0
    assert risk[INDEX['5s']] > 0


def test_draw_settlement_uses_highest_wait_and_rejects_a_fifth_copy():
    from app_automation.apps.sichuan_mahjong.rules import ready_multiple
    assert ready_multiple(counts(tiles('1111223344556m')), [], 'p') == 32
    melds = [Meld(kind='peng', tile=t) for t in ['1m','2m','3m','4m']]
    assert ready_multiple(counts(['1m']), melds, 'p') == 0


def test_last_opponent_can_be_reconstructed_exhaustively_on_last_discard():
    from app_automation.apps.sichuan_mahjong.state import TILES
    ours = tiles('123567m 44455678s')
    other = tiles('23m 11134566677p')
    revealed = [tiles('111222333s 77788m'), tiles('222888999p 34566m')]
    # Build the remaining public river directly from the 108 physical tiles.
    used = counts(ours + other + revealed[0] + revealed[1])
    assert max(used) <= 4
    discards = [tile for tile,n in zip(TILES,used) for _ in range(4-n)]
    seats = [dict(missing=suit, won=i>=2, river=discards[i::4], melds=[],
                  revealed=revealed[i-2] if i>=2 else []) for i,suit in enumerate(('p','s','p','s'))]
    board = Board(phase='discard', hand=ours, seats=seats, remaining=0, offers=[],
                  incoming_seat=None, drawn='8s')
    rows = {row['action']:row for row in advise(board, 2)}
    assert rows['打1万']['score'] == -1
    assert rows['打8条']['score'] == 0
    assert '还原' in rows['打8条']['reason']
