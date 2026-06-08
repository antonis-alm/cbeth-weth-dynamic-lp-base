from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from almanak.framework.market import ILExposureUnavailableError

from strategy import CbethWethDynamicLpBaseStrategy


def make_strategy(**overrides) -> CbethWethDynamicLpBaseStrategy:
    config = {
        "chain": "base",
        "protocol": "aerodrome_slipstream",
        "pool": "CBETH/WETH/3000",
        "base_token": "CBETH",
        "quote_token": "WETH",
        "portfolio_pct": 0.04,
        "max_position_usd": 10000,
        "min_position_usd": 100,
        "stop_loss_pct": -0.15,
        "max_exposure_pct": 0.08,
        "max_slippage_bps": 50,
        "min_health_factor": 1.5,
        "take_profit_pcts": [0.2, 0.5],
        "time_horizon_hours": 168,
        "range_width_pct": 5,
        "force_action": "",
        "force_position_id": "",
    }
    config.update(overrides)
    return CbethWethDynamicLpBaseStrategy(
        config=config,
        chain="base",
        wallet_address="0x" + "1" * 40,
    )


def make_market(
    *,
    cbeth_price: Decimal = Decimal("1.05"),
    weth_price: Decimal = Decimal("1.00"),
    cbeth_balance: Decimal = Decimal("1000"),
    weth_balance: Decimal = Decimal("1000"),
    cbeth_balance_usd: Decimal = Decimal("10000"),
    weth_balance_usd: Decimal = Decimal("10000"),
    il_ratio: Decimal | None = None,
    net_pnl_ratio: Decimal | None = None,
    hf: Decimal | None = None,
    timestamp: datetime | None = None,
):
    market = SimpleNamespace()
    now = timestamp or datetime.now(UTC)
    market.timestamp = now

    def price(token: str):
        if token == "CBETH":
            return cbeth_price
        if token == "WETH":
            return weth_price
        raise ValueError("unknown token")

    def balance(token: str):
        if token == "CBETH":
            return SimpleNamespace(balance=cbeth_balance, balance_usd=cbeth_balance_usd)
        if token == "WETH":
            return SimpleNamespace(balance=weth_balance, balance_usd=weth_balance_usd)
        raise ValueError("unknown token")

    def estimate_slippage(*args, **kwargs):
        raise ValueError("slippage estimator unavailable")

    def il_exposure(*args, **kwargs):
        if il_ratio is None and net_pnl_ratio is None:
            raise ValueError("il unavailable")
        return SimpleNamespace(il_ratio=il_ratio, net_pnl_ratio=net_pnl_ratio)

    def aave_health_factor(*args, **kwargs):
        return hf

    market.price = price
    market.balance = balance
    market.estimate_slippage = estimate_slippage
    market.il_exposure = il_exposure
    market.aave_health_factor = aave_health_factor
    return market


def test_open_lp_when_idle_and_funded():
    strategy = make_strategy()
    market = make_market(
        cbeth_price=Decimal("1.0"),
        weth_price=Decimal("1.0"),
        cbeth_balance=Decimal("1000"),
        weth_balance=Decimal("1000"),
        cbeth_balance_usd=Decimal("1000"),
        weth_balance_usd=Decimal("1000"),
    )

    intent = strategy.decide(market)

    assert intent.intent_type.value == "LP_OPEN"
    assert intent.protocol == "aerodrome_slipstream"
    assert intent.pool == "CBETH/WETH/3000"
    assert intent.range_lower == int(intent.range_lower)
    assert intent.range_upper == int(intent.range_upper)
    assert intent.amount0 == Decimal("1000")
    assert intent.amount1 == Decimal("1000")


def test_hold_when_insufficient_balance():
    strategy = make_strategy(min_position_usd=100)
    market = make_market(
        cbeth_balance=Decimal("0.001"),
        weth_balance=Decimal("0.001"),
        cbeth_balance_usd=Decimal("1"),
        weth_balance_usd=Decimal("1"),
    )

    intent = strategy.decide(market)

    assert intent.intent_type.value == "HOLD"


def test_hold_when_price_unavailable():
    strategy = make_strategy()
    market = make_market()

    def broken_price(token: str):
        raise ValueError("price unavailable")

    market.price = broken_price
    intent = strategy.decide(market)

    assert intent.intent_type.value == "HOLD"


def test_close_on_time_horizon():
    strategy = make_strategy()
    strategy._position_id = "123"
    strategy._entry_time = datetime.now(UTC) - timedelta(hours=169)
    strategy._range_lower = Decimal("1.00")
    strategy._range_upper = Decimal("1.10")

    intent = strategy.decide(make_market())

    assert intent.intent_type.value == "LP_CLOSE"


def test_close_when_out_of_range():
    strategy = make_strategy()
    strategy._position_id = "123"
    strategy._entry_time = datetime.now(UTC)
    strategy._range_lower = Decimal("0.95")
    strategy._range_upper = Decimal("1.00")

    intent = strategy.decide(make_market(cbeth_price=Decimal("1.20"), weth_price=Decimal("1.00")))

    assert intent.intent_type.value == "LP_CLOSE"
    assert strategy._needs_rebalance is True


def test_close_on_il_stop_loss():
    strategy = make_strategy()
    strategy._position_id = "123"
    strategy._entry_time = datetime.now(UTC)
    strategy._range_lower = Decimal("0.9")
    strategy._range_upper = Decimal("1.3")

    intent = strategy.decide(make_market(il_ratio=Decimal("0.20"), net_pnl_ratio=Decimal("-0.20")))

    assert intent.intent_type.value == "LP_CLOSE"


def test_close_on_take_profit():
    strategy = make_strategy()
    strategy._position_id = "123"
    strategy._entry_time = datetime.now(UTC)
    strategy._range_lower = Decimal("0.9")
    strategy._range_upper = Decimal("1.3")

    intent = strategy.decide(make_market(il_ratio=Decimal("0.01"), net_pnl_ratio=Decimal("0.25")))

    assert intent.intent_type.value == "LP_CLOSE"
    assert strategy._tp_index == 1


def test_hold_with_active_position_no_exit_signal():
    strategy = make_strategy()
    strategy._position_id = "123"
    strategy._entry_time = datetime.now(UTC)
    strategy._range_lower = Decimal("0.9")
    strategy._range_upper = Decimal("1.3")

    intent = strategy.decide(make_market(il_ratio=Decimal("0.01"), net_pnl_ratio=Decimal("0.05"), hf=Decimal("2.0")))

    assert intent.intent_type.value == "HOLD"


def test_hold_when_il_exposure_is_unavailable():
    strategy = make_strategy()
    strategy._position_id = "71837371"
    strategy._entry_time = datetime.now(UTC)
    strategy._range_lower = Decimal("0.9")
    strategy._range_upper = Decimal("1.3")

    market = make_market(hf=Decimal("2.0"))

    def il_unavailable(*args, **kwargs):
        raise ILExposureUnavailableError(position="71837371", reason="Position not found")

    market.il_exposure = il_unavailable

    intent = strategy.decide(market)

    assert intent.intent_type.value == "HOLD"


def test_rebalance_before_lp_open_returns_swap():
    strategy = make_strategy(rebalance_tolerance_pct=0.01)
    market = make_market(
        cbeth_price=Decimal("1.0"),
        weth_price=Decimal("1.0"),
        cbeth_balance=Decimal("2000"),
        weth_balance=Decimal("100"),
        cbeth_balance_usd=Decimal("2000"),
        weth_balance_usd=Decimal("100"),
    )

    intent = strategy.decide(market)

    assert intent.intent_type.value == "SWAP"
    assert intent.from_token == "CBETH"
    assert intent.to_token == "WETH"


def test_force_open_returns_lp_open():
    strategy = make_strategy(force_action="open")

    intent = strategy.decide(make_market())

    assert intent.intent_type.value == "LP_OPEN"
    assert intent.range_lower == int(intent.range_lower)
    assert intent.range_upper == int(intent.range_upper)


def test_force_close_returns_lp_close():
    strategy = make_strategy(force_action="close", force_position_id="999")

    intent = strategy.decide(make_market())

    assert intent.intent_type.value == "LP_CLOSE"
    assert intent.position_id == "999"


def test_teardown_and_open_positions():
    strategy = make_strategy()
    strategy._position_id = "777"
    strategy._range_lower = Decimal("0.9")
    strategy._range_upper = Decimal("1.1")

    summary = strategy.get_open_positions()
    intents = strategy.generate_teardown_intents()

    assert len(summary.positions) == 1
    assert summary.positions[0].position_id == "777"
    assert len(intents) == 1
    assert intents[0].intent_type.value == "LP_CLOSE"


def test_out_of_range_close_then_rebalance_next_cycle():
    strategy = make_strategy(rebalance_tolerance_pct=0.01)
    strategy._position_id = "123"
    strategy._entry_time = datetime.now(UTC)
    strategy._range_lower = Decimal("0.95")
    strategy._range_upper = Decimal("1.00")

    close_intent = strategy.decide(make_market(cbeth_price=Decimal("1.20"), weth_price=Decimal("1.00")))
    assert close_intent.intent_type.value == "LP_CLOSE"

    strategy.on_intent_executed(close_intent, True, SimpleNamespace())

    rebalance_intent = strategy.decide(
        make_market(
            cbeth_price=Decimal("1.0"),
            weth_price=Decimal("1.0"),
            cbeth_balance=Decimal("2000"),
            weth_balance=Decimal("100"),
            cbeth_balance_usd=Decimal("2000"),
            weth_balance_usd=Decimal("100"),
        )
    )
    assert rebalance_intent.intent_type.value == "SWAP"


def test_persistent_state_round_trip():
    strategy = make_strategy()
    strategy._position_id = "abc"
    strategy._range_lower = Decimal("0.95")
    strategy._range_upper = Decimal("1.05")
    strategy._entry_time = datetime.now(UTC)
    strategy._entry_value_usd = Decimal("800")
    strategy._tp_index = 1
    strategy._fees_earned_usd = Decimal("5")
    strategy._needs_rebalance = True

    state = strategy.get_persistent_state()

    fresh = make_strategy()
    fresh.load_persistent_state(state)

    restored = fresh.get_persistent_state()
    assert restored["position_id"] == "abc"
    assert restored["range_lower"] == "0.95"
    assert restored["range_upper"] == "1.05"
    assert restored["entry_value_usd"] == "800"
    assert restored["tp_index"] == 1
    assert restored["fees_earned_usd"] == "5"
    assert restored["needs_rebalance"] is True
