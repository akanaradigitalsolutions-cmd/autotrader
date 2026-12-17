import asyncio
from typing import Optional

import pytest

import bot.engine as engine_mod
from bot.config import Settings
from bot.engine import TradingEngine
from bot.models import Direction, ExecutionResult, OpenPosition, TradeSignal
from bot.position_monitor import PositionMonitor
from bot.signal_parser import SignalParser


class FakeBroker:
    def __init__(self, bid: float, ask: float):
        self.bid = bid
        self.ask = ask
        self.placed_orders: list[tuple[TradeSignal, float, Optional[float]]] = []
        self.positions: list[OpenPosition] = []
        self.balance: float = 1000.0
        self.sl_modifications: list[tuple[str, float]] = []
        self.closed: list[str] = []
        self.closes: list[float] = []  # candle closes for the trend filter

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def count_open_positions(self, symbol: str) -> int:
        return len(self.positions)

    async def get_positions(self, symbol: str) -> list[OpenPosition]:
        return list(self.positions)

    async def get_account_balance(self) -> float:
        return self.balance

    async def modify_stop_loss(self, position_id: str, stop_loss: float) -> bool:
        self.sl_modifications.append((position_id, stop_loss))
        return True

    async def close_position(self, position_id: str) -> bool:
        self.closed.append(position_id)
        return True

    async def get_current_price(self, symbol: str) -> tuple[float, float]:
        return self.bid, self.ask

    async def get_closes(self, symbol, timeframe="H1", count=100):
        return list(self.closes)

    async def get_candles(self, symbol, timeframe="H1", count=50):
        return [{"t": 1700000000, "o": 4300.0, "h": 4305.0, "l": 4298.0, "c": 4302.0, "v": 5}]

    async def get_pending_orders(self, symbol):
        return []

    async def cancel_order(self, order_id):
        return True

    async def place_order(
        self, signal: TradeSignal, volume: float, entry_price: Optional[float] = None
    ) -> ExecutionResult:
        self.placed_orders.append((signal, volume, entry_price))
        order_id = str(len(self.placed_orders))
        return ExecutionResult(success=True, message="ok", order_id=order_id, signal=signal, dry_run=False)


def make_settings(**overrides) -> Settings:
    defaults = dict(
        telegram_api_id=1,
        telegram_api_hash="hash",
        telegram_channel="@channel",
        metaapi_token="token",
        metaapi_account_id="account",
        dry_run=False,
        trades_per_signal=3,
    )
    defaults.update(overrides)
    return Settings(**defaults)


SELL_SIGNAL = "gold sell 4314-18\nsl 4325.9\ntp 4309\ntp 4301\ntp 4200"
# A realistic BUY: stop below the entry zone, take-profits above it.
BUY_SIGNAL = "gold buy 4310-15\nsl 4300\ntp 4325\ntp 4335\ntp 4400"


@pytest.mark.asyncio
async def test_sell_signal_market_fills_when_price_already_inside_zone():
    broker = FakeBroker(bid=4316, ask=4316.2)  # inside 4314-4318
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(SELL_SIGNAL)

    assert len(broker.placed_orders) == 3
    assert all(entry_price is None for _, _, entry_price in broker.placed_orders)


@pytest.mark.asyncio
async def test_sell_signal_market_fills_when_price_better_than_zone():
    broker = FakeBroker(bid=4320, ask=4320.2)  # above 4318 - a better sell price
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(SELL_SIGNAL)

    assert all(entry_price is None for _, _, entry_price in broker.placed_orders)


@pytest.mark.asyncio
async def test_sell_signal_waits_as_pending_order_when_price_below_zone():
    broker = FakeBroker(bid=4300, ask=4300.2)  # below 4314 - hasn't reached the zone
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(SELL_SIGNAL)

    assert len(broker.placed_orders) == 3
    assert all(entry_price == 4314 for _, _, entry_price in broker.placed_orders)


@pytest.mark.asyncio
async def test_buy_signal_market_fills_when_price_already_inside_zone():
    broker = FakeBroker(bid=4311.8, ask=4312)  # inside 4310-4315
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(BUY_SIGNAL)

    assert all(entry_price is None for _, _, entry_price in broker.placed_orders)


@pytest.mark.asyncio
async def test_buy_signal_waits_as_pending_order_when_price_above_zone():
    broker = FakeBroker(bid=4319.8, ask=4320)  # above 4315 - hasn't dropped into the zone
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(BUY_SIGNAL)

    assert len(broker.placed_orders) == 3
    assert all(entry_price == 4315 for _, _, entry_price in broker.placed_orders)


@pytest.mark.asyncio
async def test_reposted_signal_is_not_traded_twice_while_still_open():
    broker = FakeBroker(bid=4316, ask=4316.2)
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(SELL_SIGNAL)
    first_count = len(broker.placed_orders)
    assert first_count == 3
    # Those positions are still open at the broker.
    broker.positions = [
        OpenPosition(id=str(i), symbol="XAUUSD", direction=Direction.SELL,
                     volume=0.01, open_price=4316.0)
        for i in range(1, first_count + 1)
    ]

    await engine.handle_message(SELL_SIGNAL)  # channel reposts while still open

    assert len(broker.placed_orders) == first_count  # no duplicate trades


@pytest.mark.asyncio
async def test_reposted_signal_reenters_after_prior_trade_closed():
    broker = FakeBroker(bid=4316, ask=4316.2)
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(SELL_SIGNAL, source=-1)
    assert len(broker.placed_orders) == 3
    broker.positions = []  # prior trade has CLOSED (hit TP or SL)

    await engine.handle_message(SELL_SIGNAL, source=-1)  # same levels, reposted

    assert len(broker.placed_orders) == 6  # fresh opportunity - re-entered


@pytest.mark.asyncio
async def test_no_reentry_when_disabled():
    broker = FakeBroker(bid=4316, ask=4316.2)
    engine = TradingEngine(
        make_settings(reenter_after_close=False), SignalParser(), broker
    )

    await engine.handle_message(SELL_SIGNAL, source=-1)
    broker.positions = []  # even though it closed...

    await engine.handle_message(SELL_SIGNAL, source=-1)

    assert len(broker.placed_orders) == 3  # strict dedup - no re-entry


@pytest.mark.asyncio
async def test_duplicate_guard_can_be_disabled():
    broker = FakeBroker(bid=4316, ask=4316.2)
    engine = TradingEngine(
        make_settings(duplicate_signal_window_minutes=0), SignalParser(), broker
    )

    await engine.handle_message(SELL_SIGNAL)
    await engine.handle_message(SELL_SIGNAL)

    assert len(broker.placed_orders) == 6  # guard off - both messages trade


@pytest.mark.asyncio
async def test_different_signals_are_not_treated_as_duplicates():
    broker = FakeBroker(bid=4316, ask=4316.2)
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(SELL_SIGNAL)
    await engine.handle_message(
        "gold sell 4330-35\nsl 4345\ntp 4325\ntp 4315\ntp 4200"
    )

    assert len(broker.placed_orders) == 6  # both traded - levels differ


def _open(direction, open_price=4300.0):
    return OpenPosition(
        id="99", symbol="XAUUSD", direction=direction, volume=0.01, open_price=open_price
    )


@pytest.mark.asyncio
async def test_conflict_guard_blocks_opposite_direction():
    broker = FakeBroker(bid=4316, ask=4316.2)
    broker.positions = [_open(Direction.BUY)]  # a BUY is already open
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(SELL_SIGNAL)  # opposite direction

    assert broker.placed_orders == []


@pytest.mark.asyncio
async def test_conflict_guard_allows_same_direction():
    broker = FakeBroker(bid=4316, ask=4316.2)
    broker.positions = [_open(Direction.SELL, open_price=4320.0)]
    # max_open_positions high so the slot cap doesn't mask the guard's decision.
    engine = TradingEngine(make_settings(max_open_positions=6), SignalParser(), broker)

    await engine.handle_message(SELL_SIGNAL)

    assert len(broker.placed_orders) == 3  # same direction - allowed


@pytest.mark.asyncio
async def test_conflict_guard_can_be_disabled():
    broker = FakeBroker(bid=4316, ask=4316.2)
    broker.positions = [_open(Direction.BUY)]
    engine = TradingEngine(
        make_settings(prevent_opposite_positions=False, max_open_positions=6),
        SignalParser(),
        broker,
    )

    await engine.handle_message(SELL_SIGNAL)

    assert len(broker.placed_orders) == 3


@pytest.mark.asyncio
async def test_daily_loss_limit_blocks_further_trades():
    broker = FakeBroker(bid=4316, ask=4316.2)
    engine = TradingEngine(
        make_settings(daily_loss_limit_percent=5.0), SignalParser(), broker
    )

    await engine.handle_message(SELL_SIGNAL)  # sets day-start balance 1000, trades
    assert len(broker.placed_orders) == 3

    broker.balance = 940.0  # -6% realized on the day
    await engine.handle_message("gold sell 4330-35\nsl 4345\ntp 4325\ntp 4315\ntp 4200")

    assert len(broker.placed_orders) == 3  # blocked - no new trades today


@pytest.mark.asyncio
async def test_breakeven_registered_for_multi_trade_market_fill():
    broker = FakeBroker(bid=4316, ask=4316.2)  # price in zone -> market fill
    monitor = PositionMonitor(broker, interval=0)
    engine = TradingEngine(
        make_settings(), SignalParser(), broker, position_monitor=monitor
    )

    await engine.handle_message(SELL_SIGNAL)  # 3 trades

    assert len(monitor._managed) == 1
    managed = monitor._managed[0]
    assert managed.tp1_id == "1"
    assert managed.runner_ids == ["2", "3"]


@pytest.mark.asyncio
async def test_breakeven_not_registered_for_pending_orders():
    broker = FakeBroker(bid=4300, ask=4300.2)  # below zone -> pending orders
    monitor = PositionMonitor(broker, interval=0)
    engine = TradingEngine(
        make_settings(), SignalParser(), broker, position_monitor=monitor
    )

    await engine.handle_message(SELL_SIGNAL)

    assert monitor._managed == []  # pending orders aren't positions yet


@pytest.mark.asyncio
async def test_cancellation_closes_the_positions_opened_for_that_signal():
    broker = FakeBroker(bid=4057, ask=4057)  # in the 4055-59 sell zone
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message("gold sell 4055-59\nsl 4067\ntp 4050\ntp 4034\ntp 3955")
    assert len(broker.placed_orders) >= 1

    # The channel then quotes the same signal and says don't trade it.
    await engine.handle_message(
        "gold sell 4055-59 sl 4067 tp 4050 tp 4034 tp 3955\ndon't trade it"
    )

    assert len(broker.closed) == len(broker.placed_orders)  # every position closed


@pytest.mark.asyncio
async def test_cancellation_arriving_first_blocks_the_signal():
    broker = FakeBroker(bid=4057, ask=4057)
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    # "don't trade it" seen before the signal is ever executed.
    await engine.handle_message(
        "gold sell 4055-59 sl 4067 tp 4050 tp 4034 tp 3955\ndon't trade it"
    )
    await engine.handle_message("gold sell 4055-59\nsl 4067\ntp 4050\ntp 4034\ntp 3955")

    assert broker.placed_orders == []  # never opened


@pytest.mark.asyncio
async def test_cancellation_of_a_different_signal_does_not_close_positions():
    broker = FakeBroker(bid=4057, ask=4057)
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message("gold sell 4055-59\nsl 4067\ntp 4050\ntp 4034\ntp 3955")
    # Cancellation quotes a DIFFERENT signal (different levels).
    await engine.handle_message(
        "gold sell 4061-65 sl 4075 tp 4054 tp 4041 tp 3955\ndon't trade it"
    )

    assert broker.closed == []  # the open position is left alone


@pytest.mark.asyncio
async def test_paused_engine_skips_new_trades(tmp_path):
    broker = FakeBroker(bid=4316, ask=4316.2)  # in-zone -> would normally fill
    engine = TradingEngine(
        make_settings(pause_state_file=str(tmp_path / "pause.json")),
        SignalParser(), broker,
    )
    engine.pause.pause(None)

    await engine.handle_message(SELL_SIGNAL)

    assert broker.placed_orders == []  # nothing opened while paused


@pytest.mark.asyncio
async def test_paused_engine_still_closes_on_cancellation(tmp_path):
    broker = FakeBroker(bid=4057, ask=4057)
    engine = TradingEngine(
        make_settings(pause_state_file=str(tmp_path / "pause.json")),
        SignalParser(), broker,
    )
    # Open a trade BEFORE pausing, then pause, then the channel cancels it.
    await engine.handle_message("gold sell 4055-59\nsl 4067\ntp 4050\ntp 4034\ntp 3955")
    assert len(broker.placed_orders) >= 1
    engine.pause.pause(None)

    await engine.handle_message(
        "gold sell 4055-59 sl 4067 tp 4050 tp 4034 tp 3955\ndon't trade it"
    )

    # Cancellations must still work while paused - you can always get flat.
    assert len(broker.closed) == len(broker.placed_orders)


@pytest.mark.asyncio
async def test_resumed_engine_trades_again(tmp_path):
    broker = FakeBroker(bid=4316, ask=4316.2)
    engine = TradingEngine(
        make_settings(pause_state_file=str(tmp_path / "pause.json")),
        SignalParser(), broker,
    )
    engine.pause.pause(None)
    engine.pause.resume()

    await engine.handle_message(SELL_SIGNAL)

    assert len(broker.placed_orders) >= 1


@pytest.mark.asyncio
async def test_close_at_entry_with_no_levels_closes_the_last_signal():
    broker = FakeBroker(bid=4057, ask=4057)  # in the 4055-59 sell zone -> filled
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message("gold sell 4055-59\nsl 4067\ntp 4050\ntp 4034\ntp 3955")
    assert len(broker.placed_orders) >= 1

    # A follow-up message with NO price levels, just the instruction.
    await engine.handle_message("close at entry")

    assert len(broker.closed) == len(broker.placed_orders)  # the last trade flattened


@pytest.mark.asyncio
async def test_close_at_entry_prefers_the_same_channels_last_signal():
    broker = FakeBroker(bid=4057, ask=4057)
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    # Channel A opens a trade, then channel B opens a different one.
    await engine.handle_message(
        "gold sell 4055-59\nsl 4067\ntp 4050\ntp 4034\ntp 3955", source=-100
    )
    a_orders = len(broker.placed_orders)
    await engine.handle_message(
        "gold sell 4056-60\nsl 4068\ntp 4051\ntp 4035\ntp 3956", source=-200
    )

    # Channel A says "close at entry" - only A's positions must close.
    await engine.handle_message("close at entry", source=-100)

    assert len(broker.closed) == a_orders
    assert broker.closed == [str(i) for i in range(1, a_orders + 1)]


@pytest.mark.asyncio
async def test_close_at_entry_cancels_a_still_pending_order():
    # Price below the zone -> pending limit orders, nothing filled yet.
    broker = FakeBroker(bid=4300, ask=4300.2)
    broker.pending = []

    async def get_pending_orders(symbol):
        return list(broker.pending)

    async def cancel_order(order_id):
        broker.cancelled.append(order_id)
        return True

    broker.cancelled = []
    broker.get_pending_orders = get_pending_orders
    broker.cancel_order = cancel_order

    engine = TradingEngine(make_settings(), SignalParser(), broker)
    await engine.handle_message("gold sell 4314-18\nsl 4325.9\ntp 4309\ntp 4301\ntp 4200")
    # Every placed order is still pending (unfilled).
    broker.pending = [str(i) for i in range(1, len(broker.placed_orders) + 1)]

    await engine.handle_message("close at entry")

    # Pending orders were CANCELLED, not market-closed.
    assert broker.cancelled == broker.pending
    assert broker.closed == []


UPTREND_CLOSES = [float(x) for x in range(4000, 4100)]  # rising -> price > EMA


@pytest.mark.asyncio
async def test_trend_filter_shadow_logs_but_still_trades():
    broker = FakeBroker(bid=4099, ask=4099)
    broker.closes = UPTREND_CLOSES  # uptrend
    engine = TradingEngine(make_settings(trend_filter="shadow"), SignalParser(), broker)

    # A SELL in an uptrend is counter-trend, but shadow mode still trades it.
    await engine.handle_message("gold sell 4098-4100\nsl 4110\ntp 4090\ntp 4080")

    assert len(broker.placed_orders) >= 1


@pytest.mark.asyncio
async def test_trend_filter_on_skips_counter_trend_signal():
    broker = FakeBroker(bid=4099, ask=4099)
    broker.closes = UPTREND_CLOSES
    engine = TradingEngine(make_settings(trend_filter="on"), SignalParser(), broker)

    await engine.handle_message("gold sell 4098-4100\nsl 4110\ntp 4090\ntp 4080")

    assert broker.placed_orders == []  # counter-trend sell blocked


@pytest.mark.asyncio
async def test_trend_filter_on_allows_with_trend_signal():
    broker = FakeBroker(bid=4099, ask=4099)
    broker.closes = UPTREND_CLOSES
    engine = TradingEngine(make_settings(trend_filter="on"), SignalParser(), broker)

    # A BUY in an uptrend is with the trend - allowed.
    await engine.handle_message("gold buy 4098-4100\nsl 4088\ntp 4110\ntp 4120")

    assert len(broker.placed_orders) >= 1


@pytest.mark.asyncio
async def test_no_sl_signal_refused_by_default():
    broker = FakeBroker(bid=4450, ask=4450)
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    # "SL: VIP" style - no numeric stop.
    await engine.handle_message("#XAUUSD SELL 4450\ntp 4445\ntp 4440\ntp 4435")

    assert broker.placed_orders == []


@pytest.mark.asyncio
async def test_fallback_stop_loss_lets_a_no_sl_signal_trade():
    broker = FakeBroker(bid=4450, ask=4450)
    engine = TradingEngine(
        make_settings(fallback_stop_loss_pips=120, skip_reward_risk_below=0.0),
        SignalParser(), broker,
    )

    await engine.handle_message("#XAUUSD SELL 4450\ntp 4445\ntp 4440\ntp 4435")

    assert len(broker.placed_orders) >= 1
    # synthetic stop is 120 pips = $12 ABOVE entry for a sell
    placed_signal = broker.placed_orders[0][0]
    assert placed_signal.stop_loss == 4462.0


@pytest.mark.asyncio
async def test_immediate_entry_market_fills_instead_of_pending():
    # Price below a SELL zone would normally place a pending limit; with
    # immediate_entry it markets in now instead.
    broker = FakeBroker(bid=4312, ask=4312)
    engine = TradingEngine(
        make_settings(immediate_entry=True), SignalParser(), broker
    )

    await engine.handle_message(SELL_SIGNAL)  # price below zone

    assert len(broker.placed_orders) == 3
    assert all(entry_price is None for _, _, entry_price in broker.placed_orders)


@pytest.mark.asyncio
async def test_misparsed_signal_with_levels_on_wrong_side_is_refused():
    # A mangled SELL: entry ~420 but stop/TPs are ~4100 (real levels), so
    # the take-profits sit ABOVE the entry - impossible for a sell.
    broker = FakeBroker(bid=4120, ask=4120)
    alerts = []

    async def notify(text):
        alerts.append(text)

    engine = TradingEngine(make_settings(), SignalParser(), broker, notify=notify)

    # Build the broken signal directly (the parser mangles some channels'
    # formatting into exactly this shape).
    from bot.models import TradeSignal

    bad = TradeSignal(
        symbol="XAUUSD", direction=Direction.SELL, entry=420.0,
        entry_low=418.0, entry_high=422.0, stop_loss=4129.0,
        take_profits=[4113.0, 4105.0, 4010.0], raw_text="x",
    )
    engine.parser = _StubParser(bad)

    await engine.handle_message("anything")

    assert broker.placed_orders == []
    assert len(alerts) == 1
    assert "misparsed" in alerts[0].lower()


class _StubParser:
    def __init__(self, signal):
        self._signal = signal

    def parse(self, text):
        return self._signal


@pytest.mark.asyncio
async def test_low_reward_risk_signal_warns_but_still_trades():
    # BUY 4139, SL 4129 (risk 10), TP1 4146 (reward 7) -> R:R 0.7, below 1.0
    broker = FakeBroker(bid=4139, ask=4139)
    warnings = []

    async def risk_notify(text):
        warnings.append(text)

    engine = TradingEngine(
        make_settings(skip_reward_risk_below=0.0), SignalParser(), broker,
        risk_notify=risk_notify,
    )

    await engine.handle_message(
        "GOLD BUY NOW : 4139\nSL : 4129\nTP 1st: 70PIPS\nTP 2nd: 150PIPS"
    )

    assert len(warnings) == 1
    assert "reward:risk" in warnings[0].lower()
    assert len(broker.placed_orders) >= 1  # warned, not blocked (filter off)


@pytest.mark.asyncio
async def test_rr_filter_skips_low_reward_risk_signals():
    # BUY 4139/SL 4129/TP1 4146 -> R:R 0.70, below the 1.0 filter.
    broker = FakeBroker(bid=4139, ask=4139)
    skipped = []

    async def risk_notify(text):
        skipped.append(text)

    engine = TradingEngine(
        make_settings(skip_reward_risk_below=1.0), SignalParser(), broker,
        risk_notify=risk_notify,
    )

    await engine.handle_message(
        "GOLD BUY NOW : 4139\nSL : 4129\nTP 1st: 70PIPS\nTP 2nd: 150PIPS"
    )

    assert broker.placed_orders == []  # skipped, not traded
    assert len(skipped) == 1
    assert "Skipped" in skipped[0]


@pytest.mark.asyncio
async def test_rr_filter_allows_good_reward_risk_signals():
    broker = FakeBroker(bid=4120, ask=4120)
    engine = TradingEngine(
        make_settings(skip_reward_risk_below=1.0), SignalParser(), broker
    )

    # SELL 4118-22/SL 4128/TP1 4099 -> R:R ~2.6, above the filter.
    await engine.handle_message("gold sell 4118-22\nsl 4128\ntp 4099\ntp 4090")

    assert len(broker.placed_orders) >= 1


@pytest.mark.asyncio
async def test_rr_filter_disabled_trades_everything():
    broker = FakeBroker(bid=4139, ask=4139)
    engine = TradingEngine(
        make_settings(skip_reward_risk_below=0.0), SignalParser(), broker
    )

    await engine.handle_message(
        "GOLD BUY NOW : 4139\nSL : 4129\nTP 1st: 70PIPS\nTP 2nd: 150PIPS"
    )

    assert len(broker.placed_orders) >= 1  # filter off - low R:R still trades


@pytest.mark.asyncio
async def test_good_reward_risk_signal_does_not_warn():
    broker = FakeBroker(bid=4120, ask=4120)
    warnings = []

    async def risk_notify(text):
        warnings.append(text)

    engine = TradingEngine(
        make_settings(), SignalParser(), broker, risk_notify=risk_notify
    )

    # SELL 4120, SL 4128 (risk 8), TP1 4099 (reward 21) -> R:R 2.6
    await engine.handle_message("gold sell 4118-22\nsl 4128\ntp 4099\ntp 4090")

    assert warnings == []


@pytest.mark.asyncio
async def test_signal_without_stop_loss_is_refused():
    broker = FakeBroker(bid=4316, ask=4316.2)
    alerts = []

    async def notify(text):
        alerts.append(text)

    engine = TradingEngine(make_settings(), SignalParser(), broker, notify=notify)

    await engine.handle_message("gold sell 4314-18\ntp 4309\ntp 4301")

    assert broker.placed_orders == []  # naked position must never be opened
    assert len(alerts) == 1
    assert "stop loss" in alerts[0]


@pytest.mark.asyncio
async def test_signal_retries_after_metaapi_cancels_a_call(monkeypatch):
    # The MetaApi SDK cancels its own in-flight calls when its socket
    # reconnects; the first attempts fail that way, then it recovers.
    monkeypatch.setattr(engine_mod, "RETRY_DELAY_SECONDS", 0)
    broker = FakeBroker(bid=4316, ask=4316.2)
    original_get_price = broker.get_current_price
    remaining_failures = {"n": engine_mod.EXECUTE_ATTEMPTS - 1}
    reconnects = []

    async def flaky_get_price(symbol):
        if remaining_failures["n"] > 0:
            remaining_failures["n"] -= 1
            raise asyncio.CancelledError()
        return await original_get_price(symbol)

    async def fake_reconnect():
        reconnects.append(1)

    broker.get_current_price = flaky_get_price
    broker.reconnect = fake_reconnect
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(SELL_SIGNAL)

    assert len(broker.placed_orders) == 3  # retried and eventually traded
    # A fresh connection is built before each retry instead of hammering
    # the dead one.
    assert len(reconnects) == engine_mod.EXECUTE_ATTEMPTS - 1


@pytest.mark.asyncio
async def test_failed_signal_sends_alert_and_does_not_crash(monkeypatch):
    monkeypatch.setattr(engine_mod, "RETRY_DELAY_SECONDS", 0)
    broker = FakeBroker(bid=4316, ask=4316.2)

    async def always_cancelled(symbol):
        raise asyncio.CancelledError()

    broker.get_current_price = always_cancelled
    alerts = []

    async def notify(text):
        alerts.append(text)

    engine = TradingEngine(make_settings(), SignalParser(), broker, notify=notify)

    await engine.handle_message(SELL_SIGNAL)  # must not raise

    assert broker.placed_orders == []
    assert len(alerts) == 1
    assert "could NOT execute" in alerts[0]


@pytest.mark.asyncio
async def test_no_retry_after_an_order_was_attempted(monkeypatch):
    # If the failure happens after an order may have reached the broker,
    # retrying could duplicate trades - the engine must stop and alert.
    monkeypatch.setattr(engine_mod, "RETRY_DELAY_SECONDS", 0)
    broker = FakeBroker(bid=4316, ask=4316.2)
    original_place = broker.place_order

    async def place_then_die(signal, volume, entry_price=None):
        result = await original_place(signal, volume, entry_price)
        raise asyncio.CancelledError()  # dies after the first order went out
        return result

    broker.place_order = place_then_die
    alerts = []

    async def notify(text):
        alerts.append(text)

    engine = TradingEngine(make_settings(), SignalParser(), broker, notify=notify)

    await engine.handle_message(SELL_SIGNAL)

    assert len(broker.placed_orders) == 1  # NOT retried into duplicates
    assert len(alerts) == 1


SELL_NOW_SIGNAL = "gold sell now : 4138\nsl : 4148\ntp 1st: 4128\ntp 2nd: 4118"


@pytest.mark.asyncio
async def test_sell_now_fires_at_market_even_below_entry():
    # Price 4135 is BELOW entry 4138. With zone entry this would wait as a
    # pending limit; "sell now" must fire at market instead.
    broker = FakeBroker(bid=4135, ask=4135.2)
    engine = TradingEngine(make_settings(immediate_entry=False), SignalParser(), broker)

    await engine.handle_message(SELL_NOW_SIGNAL)

    assert len(broker.placed_orders) >= 1
    # entry_price None == market order (not a pending limit).
    assert all(entry is None for _sig, _vol, entry in broker.placed_orders)


@pytest.mark.asyncio
async def test_market_entry_skipped_when_price_at_the_stop():
    # Price 4148 has already reached the sell stop (4148) - entering now would
    # be an instant loss, so the safety guard must skip it.
    broker = FakeBroker(bid=4148, ask=4148.2)
    engine = TradingEngine(make_settings(immediate_entry=False), SignalParser(), broker)

    await engine.handle_message(SELL_NOW_SIGNAL)

    assert broker.placed_orders == []


@pytest.mark.asyncio
async def test_market_entry_allowed_with_room_to_the_stop():
    # Price 4140 leaves ~8 pips... actually 80 pips ($8) to the 4148 stop -
    # plenty of room, so the guard allows it.
    broker = FakeBroker(bid=4140, ask=4140.2)
    engine = TradingEngine(make_settings(immediate_entry=False), SignalParser(), broker)

    await engine.handle_message(SELL_NOW_SIGNAL)

    assert len(broker.placed_orders) >= 1


@pytest.mark.asyncio
async def test_zero_buffer_still_rejects_crossed_stop():
    broker = FakeBroker(bid=4148, ask=4148.2)  # at the stop
    engine = TradingEngine(
        make_settings(immediate_entry=False, market_entry_min_stop_pips=0),
        SignalParser(), broker,
    )

    await engine.handle_message(SELL_NOW_SIGNAL)

    # Zero removes the extra buffer, not the stop-direction check.
    assert not broker.placed_orders


class FakeSimulator:
    def __init__(self):
        self.added = []

    def add(self, source, symbol, direction, entry, stop_loss, take_profit, reason):
        self.added.append((source, symbol, direction, entry, stop_loss, take_profit, reason))


@pytest.mark.asyncio
async def test_simulate_only_channel_is_paper_traded_not_executed():
    broker = FakeBroker(bid=4316, ask=4316.2)  # in-zone -> would normally fill
    sim = FakeSimulator()
    engine = TradingEngine(
        make_settings(simulate_only_channels="-100"),
        SignalParser(), broker, simulator=sim,
    )

    await engine.handle_message(SELL_SIGNAL, source=-100)

    assert broker.placed_orders == []        # never executed for real
    assert len(sim.added) == 1               # paper-traded instead
    assert sim.added[0][0] == -100


@pytest.mark.asyncio
async def test_non_simulate_channel_still_trades_for_real():
    broker = FakeBroker(bid=4316, ask=4316.2)
    sim = FakeSimulator()
    engine = TradingEngine(
        make_settings(simulate_only_channels="-100"),
        SignalParser(), broker, simulator=sim,
    )

    # A DIFFERENT channel must still trade live and not be simulated.
    await engine.handle_message(SELL_SIGNAL, source=-200)

    assert len(broker.placed_orders) >= 1
    assert sim.added == []


@pytest.mark.asyncio
async def test_simulate_only_works_even_with_skipped_sim_disabled():
    # simulate_skipped_signals defaults off; simulate-only must still run.
    broker = FakeBroker(bid=4316, ask=4316.2)
    sim = FakeSimulator()
    engine = TradingEngine(
        make_settings(simulate_only_channels="-100", simulate_skipped_signals=False),
        SignalParser(), broker, simulator=sim,
    )

    await engine.handle_message(SELL_SIGNAL, source=-100)

    assert len(sim.added) == 1


@pytest.mark.asyncio
async def test_edit_of_already_traded_message_does_not_retrade():
    broker = FakeBroker(bid=4316, ask=4316.2)
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(SELL_SIGNAL, source=-1, message_id=5)
    opened = len(broker.placed_orders)
    assert opened >= 1

    # Admin edits the SAME message to different levels - must NOT open again.
    await engine.handle_message(
        "gold sell 4310-14\nsl 4320\ntp 4300", source=-1, message_id=5, is_edit=True
    )
    assert len(broker.placed_orders) == opened


@pytest.mark.asyncio
async def test_edit_that_fixes_a_rejected_signal_gets_traded():
    broker = FakeBroker(bid=4006, ask=4006.2)
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    # Original is a broken SELL (stop BELOW entry) - rejected, never traded.
    await engine.handle_message(
        "gold sell now 4006\nsl 3996\ntp 4016\ntp 4026", source=-1, message_id=9
    )
    assert broker.placed_orders == []

    # Admin edits it to the correct version - now it should trade.
    await engine.handle_message(
        "gold sell now 4006\nsl 4016\ntp 3996\ntp 3986",
        source=-1, message_id=9, is_edit=True,
    )
    assert len(broker.placed_orders) >= 1


@pytest.mark.asyncio
async def test_edit_to_cancel_closes_even_an_already_traded_message():
    broker = FakeBroker(bid=4057, ask=4057)
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(
        "gold sell 4055-59\nsl 4067\ntp 4050\ntp 4034\ntp 3955", source=-1, message_id=3
    )
    assert len(broker.placed_orders) >= 1

    # The channel edits the message to a cancellation - must still close.
    await engine.handle_message(
        "gold sell 4055-59 sl 4067 tp 4050 tp 4034 tp 3955\ndon't trade it",
        source=-1, message_id=3, is_edit=True,
    )
    assert len(broker.closed) == len(broker.placed_orders)


@pytest.mark.asyncio
async def test_sim_only_rr_filter_skips_low_rr_signals():
    broker = FakeBroker(bid=4316, ask=4316.2)
    sim = FakeSimulator()
    # SELL_SIGNAL R:R is ~0.71; a sim filter of 1.0 should skip it entirely.
    engine = TradingEngine(
        make_settings(simulate_only_channels="-100", sim_skip_reward_risk_below=1.0),
        SignalParser(), broker, simulator=sim,
    )

    await engine.handle_message(SELL_SIGNAL, source=-100)

    assert sim.added == []             # below sim R:R filter -> not paper-traded
    assert broker.placed_orders == []  # and never executed


@pytest.mark.asyncio
async def test_sim_only_rr_filter_allows_high_enough_rr():
    broker = FakeBroker(bid=4316, ask=4316.2)
    sim = FakeSimulator()
    engine = TradingEngine(
        make_settings(simulate_only_channels="-100", sim_skip_reward_risk_below=0.5),
        SignalParser(), broker, simulator=sim,
    )

    await engine.handle_message(SELL_SIGNAL, source=-100)

    assert len(sim.added) == 1         # 0.71 >= 0.5 -> paper-traded


@pytest.mark.asyncio
async def test_apply_setting_updates_live_trailing_monitor():
    broker = FakeBroker(bid=4316, ask=4316.2)
    monitor = PositionMonitor(
        broker, trailing_activate_pips=60, trailing_distance_pips=10, pip_size=0.1
    )
    engine = TradingEngine(
        make_settings(), SignalParser(), broker, position_monitor=monitor
    )

    engine.apply_setting("trailing_activate_pips", 80)
    engine.apply_setting("trailing_distance_pips", 20)

    assert monitor._activate == 80 * 0.1  # live monitor picked up the change
    assert monitor._distance == 20 * 0.1


@pytest.mark.asyncio
async def test_executed_signal_writes_a_market_snapshot(tmp_path):
    from bot.market_recorder import MarketRecorder
    broker = FakeBroker(bid=4316, ask=4316.2)
    settings = make_settings(
        record_market_data=True,
        market_data_file=str(tmp_path / "snap.jsonl"),
        market_data_timeframes="M5,H1",
        market_data_candles=1,
    )
    recorder = MarketRecorder(broker, settings)
    engine = TradingEngine(settings, SignalParser(), broker, market_recorder=recorder)

    await engine.handle_message(SELL_SIGNAL, source=-100)

    import json
    lines = (tmp_path / "snap.jsonl").read_text().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["action"] == "EXECUTED"
    assert row["source"] == -100
    assert len(row["position_ids"]) == len(broker.placed_orders)  # joinable to outcomes
    assert set(row["candles"].keys()) == {"M5", "H1"}


@pytest.mark.asyncio
async def test_recorder_off_writes_nothing(tmp_path):
    from bot.market_recorder import MarketRecorder
    broker = FakeBroker(bid=4316, ask=4316.2)
    settings = make_settings(
        record_market_data=False, market_data_file=str(tmp_path / "snap.jsonl")
    )
    engine = TradingEngine(
        settings, SignalParser(), broker,
        market_recorder=MarketRecorder(broker, settings),
    )

    await engine.handle_message(SELL_SIGNAL, source=-100)

    assert not (tmp_path / "snap.jsonl").exists()


@pytest.mark.asyncio
async def test_close_all_setup_guidance_is_not_a_cancellation():
    # A channel's take-profit guidance ("reach first entry close all this
    # setup") must NOT be read as a cancel and must not close the trade.
    broker = FakeBroker(bid=4061, ask=4061)  # inside the 4056-4066 buy zone
    engine = TradingEngine(make_settings(), SignalParser(), broker)

    await engine.handle_message(
        "Gold Buy Now @ 4066-4056\nStoploss: 4053\nTake profits: 4076",
        source=-100, message_id=1,
    )
    assert len(broker.placed_orders) >= 1

    await engine.handle_message(
        "Reach first entry close all this setup", source=-100, message_id=2,
    )

    assert broker.closed == []  # position left open - guidance, not a cancel


@pytest.mark.asyncio
async def test_trade_open_sends_a_notification():
    broker = FakeBroker(bid=4316, ask=4316.2)  # in-zone -> market fill
    sent = []

    async def trade_notify(text):
        sent.append(text)

    engine = TradingEngine(
        make_settings(), SignalParser(), broker, trade_notify=trade_notify
    )

    await engine.handle_message(SELL_SIGNAL, source=-100)

    assert len(sent) == 1
    msg = sent[0]
    assert "Trade OPENED" in msg
    assert "SELL" in msg
    assert "Channel: -100" in msg
    assert "SL:" in msg


@pytest.mark.asyncio
async def test_no_notification_when_nothing_opens():
    # Price at the stop -> market-entry safety guard skips, nothing opens.
    broker = FakeBroker(bid=4325.9, ask=4326.0)
    sent = []

    async def trade_notify(text):
        sent.append(text)

    engine = TradingEngine(
        make_settings(), SignalParser(), broker, trade_notify=trade_notify
    )
    # SELL_SIGNAL has sl 4325.9; price at the stop should block the entry.
    await engine.handle_message(SELL_SIGNAL, source=-100)

    assert sent == []  # no trade opened -> no notification


@pytest.mark.asyncio
async def test_slow_notification_cannot_prevent_breakeven_registration(monkeypatch):
    monkeypatch.setattr(engine_mod, "BROKER_CALL_TIMEOUT_SECONDS", 0.1)
    broker = FakeBroker(bid=4316, ask=4316.2)
    monitor = PositionMonitor(broker, interval=0)
    started = asyncio.Event()

    async def slow_notify(message):
        started.set()
        await asyncio.Event().wait()

    engine = TradingEngine(
        make_settings(), SignalParser(), broker,
        position_monitor=monitor, trade_notify=slow_notify,
    )
    await engine.handle_message(SELL_SIGNAL)
    assert started.is_set()
    assert len(broker.placed_orders) == 3
    assert monitor._managed[0].runner_ids == ["2", "3"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [-100, -200])
@pytest.mark.parametrize("message", [
    "Gold buy - 100+Pips", "Gold buy 130", "Gold sell 4316 SL 4320 TP 4300/100",
    "Gold sell 4316 SL 4310 TP 4300", "Gold buy 4316 SL 4300 TP 4320 TP 4310",
    "Gold buy 4316 SL 3000 TP 4320",
])
async def test_bad_levels_blocked_for_live_and_paper(source, message):
    broker = FakeBroker(4316, 4316.2)
    sim = FakeSimulator()
    engine = TradingEngine(
        make_settings(simulate_only_channels="-100", fallback_stop_loss_pips=120,
                      simulate_skipped_signals=True),
        SignalParser(), broker, simulator=sim,
    )
    await engine.handle_message(message, source=source)
    assert not broker.placed_orders and not sim.added


@pytest.mark.asyncio
async def test_immediate_entry_rejects_already_passed_target():
    broker = FakeBroker(4300, 4300)
    engine = TradingEngine(make_settings(immediate_entry=True), SignalParser(), broker)
    await engine.handle_message(SELL_SIGNAL)
    assert not broker.placed_orders


@pytest.mark.asyncio
async def test_reports_and_other_channels_cannot_flatten_trade():
    broker = FakeBroker(4316, 4316.2)
    engine = TradingEngine(make_settings(), SignalParser(), broker)
    await engine.handle_message(SELL_SIGNAL, source=-1)
    assert broker.placed_orders
    await engine.handle_message("Daily recap: close at entry", source=-1)
    await engine.handle_message("close at entry", source=-2)
    await engine.handle_message(SELL_SIGNAL + "\ncancel", source=-2)
    assert not broker.closed


@pytest.mark.asyncio
async def test_classifier_outage_skips_order(monkeypatch):
    from bot import message_filter

    def offline(*args):
        raise ConnectionError()

    monkeypatch.setattr(message_filter, "_classify", offline)
    broker = FakeBroker(4316, 4316.2)
    engine = TradingEngine(make_settings(local_signal_model="test"), SignalParser(), broker)
    await engine.handle_message(SELL_SIGNAL)
    assert not broker.placed_orders
