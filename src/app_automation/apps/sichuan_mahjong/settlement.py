"""Payments in units of the table's base stake; fan multipliers are uncapped."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Payment:
    payer: int
    winner: int
    amount: int


def hu_payments(winners, active, discarder=None):
    """winners maps seat -> named-hand fan. A discard may pay multiple seats."""
    if not winners or not set(winners) <= set(active) or discarder in winners:
        raise ValueError('胡牌玩家或点炮者不符')
    if discarder is None and len(winners) != 1 or discarder is not None and discarder not in active:
        raise ValueError('自摸只有一位赢家，点炮者必须仍在场')
    return [Payment(payer, winner, 2 ** fan) for winner, fan in winners.items()
            for payer in ([discarder] if discarder is not None else active) if payer != winner]


def kong_payments(kind, player, active, *, discarder=None, just_drawn=False):
    if player not in active:
        raise ValueError('已胡玩家不能杠')
    if kind == 'minggang':
        if discarder not in active or discarder == player:
            raise ValueError('明杠应由出牌者支付')
        return [Payment(discarder, player, 2)]
    if kind not in ('angang', 'bugang'):
        raise ValueError('未知杠型')
    if kind == 'bugang' and not just_drawn:
        return []
    rate = 2 if kind == 'angang' else 1
    return [Payment(other, player, rate) for other in active if other != player]


def transfer_amount(last_kong_gain, winner_count):
    """Apply only to the discard immediately following this kong."""
    return last_kong_gain if winner_count == 1 else 0
