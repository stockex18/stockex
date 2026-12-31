"""A MARKET order fills at the market: Fyers' quote when it is there.

Our Zerodha quote is up to a second old (Kite ticks about once a second). On
25-26 Nov CL23171371's GOLD26DECFUT market orders filled on our last tick
while the market had moved: BUY 1,20,430 with the real ask at 1,20,494 (32
points under the bid, 100 qty), SELL 1,20,585 with the real bid at 1,20,544.
Fyers' quote taken at placement matched our NEXT tick every time, so the fill
uses it (operator, 26 Nov). The order panel's price no longer moves a MARKET
fill either way: within the old 1 % cap it was a free ~1,200 a unit on gold.

4 Dec (operator): Fyers only in the broker's favour. A BUY fills at the higher
of ours and Fyers' ask, a SELL at the lower of ours and Fyers' bid.
"""

import asyncio
import inspect
import types
from decimal import Decimal as D

from app.models._base import OrderAction
from app.services import matching_engine as me


def _task(bid, ask, delay=0.0):
    async def snap():
        if delay:
            await asyncio.sleep(delay)
        return types.SimpleNamespace(fyers=types.SimpleNamespace(bid=bid, ask=ask))

    return snap


def side(action, kite, bid=None, ask=None, delay=0.0, none=False):
    async def go():
        t = None if none else asyncio.ensure_future(_task(bid, ask, delay)())
        return await me._fyers_live_side(t, action, kite)

    return asyncio.run(go())


def test_the_25_nov_buy_fills_at_the_real_ask():
    # Our ask 1,20,430 was a second old; Fyers 1,20,462 - 1,20,494.
    assert side(OrderAction.BUY, D("120430"), D("120462"), D("120494")) == D("120494")


def test_the_25_nov_sell_fills_at_the_real_bid():
    assert side(OrderAction.SELL, D("120585"), D("120544"), D("120578")) == D("120544")


def test_fyers_is_taken_only_in_the_brokers_favour():
    # BUY: ours 1000, Fyers 1003 -> 1003; Fyers 997 -> ours, 1000.
    assert side(OrderAction.BUY, D("1000"), D("1002"), D("1003")) == D("1003")
    assert side(OrderAction.BUY, D("1000"), D("996"), D("997")) == D("1000")
    # SELL: ours 1000, Fyers 997 -> 997; Fyers 1003 -> ours, 1000.
    assert side(OrderAction.SELL, D("1000"), D("997"), D("998")) == D("997")
    assert side(OrderAction.SELL, D("1000"), D("1003"), D("1004")) == D("1000")


def test_no_fyers_keeps_our_quote():
    assert side(OrderAction.BUY, D("120430"), none=True) is None


def test_a_slow_fyers_keeps_our_quote():
    assert side(OrderAction.BUY, D("120430"), D("120462"), D("120494"), delay=me.FYERS_FILL_WAIT_SEC + 0.2) is None


def test_a_crossed_or_zero_fyers_quote_is_ignored():
    assert side(OrderAction.BUY, D("120430"), D("120500"), D("120490")) is None  # bid > ask
    assert side(OrderAction.BUY, D("120430"), D("0"), D("0")) is None


# 31 Dec (operator): the 0.5 % cap is gone. On 24 / 30 Dec our feed was late
# or our bid/ask stuck, Fyers was right, and the cap threw Fyers away: every
# one of these filled 0.5-0.9 % in the client's favour.
def test_fyers_is_taken_at_any_distance_in_the_brokers_favour():
    # (action, our fill base, Fyers bid, Fyers ask, the fill it should be)
    cases = [
        (S, "461.95", "458.00", "464.95", "458.00"),  # DELHIVERY 24 Dec
        (S, "1218.80", "1209.90", "1211.00", "1209.90"),  # POLICYBZR 24 Dec
        (S, "412.50", "410.35", "410.70", "410.35"),  # BEL 24 Dec
        (B, "1336.10", "1343.00", "1346.50", "1346.50"),  # UNITDSPR 24 Dec
        (B, "1338.80", "1343.00", "1346.50", "1346.50"),  # UNITDSPR 24 Dec (button)
        (B, "1694.70", "1699.40", "1703.50", "1703.50"),  # PRESTIGE 30 Dec
        (B, "3277.30", "3290.70", "3296.00", "3296.00"),  # ENRIN 30 Dec
        (B, "239.75", "240.70", "241.05", "241.05"),  # MANAPPURAM 30 Dec
    ]
    for action, ours, bid, ask, fill in cases:
        assert side(action, D(ours), D(bid), D(ask)) == D(fill), (action, ours)
    # Still never in the client's favour, however far.
    assert side(B, D("1000"), D("900"), D("950")) == D("1000")
    assert side(S, D("1000"), D("1050"), D("1100")) == D("1000")


def test_a_market_order_fills_at_the_live_side_not_the_screen():
    src = inspect.getsource(me.execute_market_order)
    assert "fyers_task, order.action, btn or side or (ltp" in src
    i = src.index('not in ("SL_HIT", "TP_HIT") and live_side is not None:')
    assert "fill_price = live_side" in src[i : i + 120]
    assert "_never_worse_than_live" not in inspect.getsource(me)


def test_the_order_path_hands_the_fyers_quote_to_the_engine():
    from app.services import order_service

    assert "fyers_task=fyers_check" in inspect.getsource(order_service.place_order)


def test_demo_accounts_get_the_fyers_price_too():
    # 7 Dec: demo was skipped, so the broker-favour rule looked broken there.
    from app.services import order_service

    src = inspect.getsource(order_service.place_order)
    gate = src[src.index("fyers_check = None") : src.index("fyers_price_check.start(instrument)")]
    assert "is_demo" not in gate
    assert "order_type == OrderType.MARKET and not is_amo and force_fill_price is None" in gate


# 7 Dec (operator, SILVER27MARFUT video): "jo price button me chalta user click
# kare to wahi fill ho". The fill starts from the clicked button price; our
# quote is a tick newer than the screen and pulled a BUY below the button.
B, S = OrderAction.BUY, OrderAction.SELL


def test_the_button_price_is_the_base():
    # Button BUY 161118; our book has since moved down to 161040 / 161090.
    assert me._button_price(B, D("161118"), D("161040"), D("161090"), D("161090")) == D("161118")
    assert me._button_price(S, D("161068"), D("161090"), D("161140"), D("161090")) == D("161068")


def test_a_stale_or_hand_edited_button_cant_beat_the_market():
    # 31 Dec 2026: never below our ask on a BUY, never above our bid on a SELL
    # (it used to allow down to the bid / up to the ask).
    assert me._button_price(B, D("161000"), D("161040"), D("161090"), D("161090")) == D("161090")
    assert me._button_price(S, D("161200"), D("161090"), D("161140"), D("161090")) == D("161090")
    # UNITDSPR 24 Dec: screen 1,338.80, our book 1,338.80 / 1,342.00 -> 1,342.00.
    assert me._button_price(B, D("1338.80"), D("1338.80"), D("1342.00"), D("1342.00")) == D("1342.00")


def test_no_button_when_far_off_missing_or_the_book_is_gone():
    assert me._button_price(B, D("163000"), D("161040"), D("161090"), D("161090")) is None  # >1 %
    assert me._button_price(B, None, D("161040"), D("161090"), D("161090")) is None
    assert me._button_price(B, D("161118"), None, None, None) is None  # crossed / no book


def test_fyers_moves_the_button_only_in_the_brokers_favour():
    # BUY button 161118: Fyers ask 161130 -> 161130; Fyers 161100 -> 161118.
    assert side(B, D("161118"), D("161090"), D("161130")) == D("161130")
    assert side(B, D("161118"), D("161060"), D("161100")) == D("161118")
    # SELL button 161068: Fyers bid 161050 -> 161050; Fyers 161080 -> 161068.
    assert side(S, D("161068"), D("161050"), D("161100")) == D("161050")
    assert side(S, D("161068"), D("161080"), D("161120")) == D("161068")


def test_sl_tp_and_manual_fills_skip_the_button():
    src = inspect.getsource(me.execute_market_order)
    i = src.index("market_fill = (")
    gate = src[i : src.index("may_refuse = ")]
    assert '("SL_HIT", "TP_HIT")' in gate and "force_fill_price" in gate
    assert "_button_price(order.action, expected_price, b, a, side) if market_fill else None" in src
    assert "live_side = _fy or button" in src
