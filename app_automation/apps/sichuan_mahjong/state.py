"""One public snapshot. Seat zero is the user, then seats go counterclockwise."""
from __future__ import annotations

from collections import Counter
from typing import Annotated, Literal

from pydantic import Field, model_validator

from core.schemas import StrictModel

SUITS = 'msp'
TILES = tuple(f'{rank}{suit}' for suit in SUITS for rank in range(1, 10))
INDEX = {tile: i for i, tile in enumerate(TILES)}
NAMES = {'m': '万', 's': '条', 'p': '筒'}
Tile = Annotated[str, Field(pattern=r'^[1-9][msp]$')]
Suit = Literal['m', 's', 'p']
Offer = Literal['hu', 'peng', 'minggang', 'angang', 'bugang', 'pass']


def label(tile: str) -> str:
    return tile[0] + NAMES[tile[1]]


def counts(tiles) -> tuple[int, ...]:
    counter = Counter(tiles)
    return tuple(counter[tile] for tile in TILES)


class Meld(StrictModel):
    kind: Literal['peng', 'gang']
    tile: Tile


class Seat(StrictModel):
    missing: Suit | None
    won: bool
    river: list[Tile]
    melds: Annotated[list[Meld], Field(max_length=4)]
    revealed: list[Tile]  # Concealed tiles visible after a win, excluding melds.


class Board(StrictModel):
    phase: Literal['exchange', 'choose_missing', 'discard', 'respond', 'waiting']
    hand: Annotated[list[Tile], Field(max_length=14)]
    seats: Annotated[list[Seat], Field(min_length=4, max_length=4)]
    remaining: Annotated[int, Field(ge=0, le=56)]
    offers: list[Offer]
    incoming_seat: Literal[1, 2, 3] | None
    drawn: Tile | None
    # Optional ledger evidence, in base stakes. A snapshot may lack earlier receipts.
    last_kong_gain: Annotated[int, Field(ge=0)] = 0

    @property
    def me(self):
        return self.seats[0]

    @property
    def opponents(self):
        return [seat for seat in self.seats[1:] if not seat.won]

    @property
    def incoming(self):
        if self.incoming_seat is not None:
            return self.seats[self.incoming_seat].river[-1]
        return None

    def visible(self):
        tiles = list(self.hand)
        for seat in self.seats:
            tiles.extend(seat.river)
            tiles.extend(seat.revealed)
            for meld in seat.melds:
                tiles.extend([meld.tile] * (3 if meld.kind == 'peng' else 4))
        return counts(tiles)

    @model_validator(mode='after')
    def check_table(self):
        if max(self.visible()) > 4:
            raise ValueError('可见的同一张牌超过四张，请核对手牌、牌河和副露')
        if len(set(self.offers)) != len(self.offers):
            raise ValueError('操作提示重复')
        if self.last_kong_gain and self.phase != 'discard':
            raise ValueError('上次杠牌所得只在紧随该杠的出牌时使用')
        if self.drawn is not None and (self.drawn not in self.hand or self.phase != 'discard'):
            raise ValueError('摸入牌应在当前出牌阶段的手牌中')
        if self.phase == 'respond':
            if self.incoming_seat is None or not self.seats[self.incoming_seat].river:
                raise ValueError('响应时需要来源座位及其最新弃牌')
            if self.seats[self.incoming_seat].won:
                raise ValueError('已胡玩家不能出牌')
            allowed = {'hu', 'peng', 'minggang', 'pass'}
        elif self.incoming_seat is not None:
            raise ValueError('仅响应对手出牌时应有来源座位')
        else:
            allowed = {'hu', 'angang', 'bugang', 'pass'} if self.phase == 'discard' else set()
        if set(self.offers) - allowed:
            raise ValueError('当前阶段与操作提示矛盾')
        if self.phase == 'waiting':
            return self
        if self.me.won or not self.opponents:
            raise ValueError('已结束的牌局不应有待决策动作')
        structural = len(self.hand) + 3 * len(self.me.melds)
        if self.phase in ('exchange', 'choose_missing'):
            if self.me.melds or structural not in (13, 14) or self.me.missing:
                raise ValueError('开局的手牌数量、副露或定缺标识不符')
        elif structural != (14 if self.phase == 'discard' else 13) or self.me.missing is None:
            raise ValueError('手牌张数、副露数量、定缺与决策阶段不符')
        if self.me.revealed or any(seat.revealed and not seat.won for seat in self.seats):
            raise ValueError('亮出的胡牌仅计入已胡对手，自己的牌只计入手牌')
        if self.remaining + sum(self.visible()) > 108:
            raise ValueError('剩余牌与可见牌合计超过 108 张')
        return self
