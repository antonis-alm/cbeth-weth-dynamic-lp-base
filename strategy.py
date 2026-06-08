"""CBETH/WETH dynamic LP strategy on Base (Aerodrome Slipstream)."""

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from almanak.framework.intents import Intent
from almanak.framework.market import (
    ILExposureUnavailableError,
    MarketSnapshot,
    SlippageEstimateUnavailableError,
)
from almanak.framework.strategies import IntentStrategy, almanak_strategy


def _to_decimal(value: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(default)


def _to_fraction(value: Decimal) -> Decimal:
    if abs(value) > Decimal("1"):
        return value / Decimal("100")
    return value


MIN_TICK = -887272
MAX_TICK = 887272


def _price_to_tick(price: Decimal, decimals0: int = 18, decimals1: int = 18) -> int:
    if price <= 0:
        return MIN_TICK
    decimal_adjustment = 10 ** (decimals0 - decimals1)
    adjusted_price = float(price) / decimal_adjustment
    if adjusted_price <= 0:
        return MIN_TICK
    tick = math.floor(math.log(adjusted_price, 1.0001))
    return max(MIN_TICK, min(MAX_TICK, tick))


def _snap_tick_lower(tick: int, tick_spacing: int) -> int:
    if tick_spacing <= 0:
        return tick
    return (tick // tick_spacing) * tick_spacing


def _snap_tick_upper(tick: int, tick_spacing: int) -> int:
    if tick_spacing <= 0:
        return tick
    return math.ceil(tick / tick_spacing) * tick_spacing


@almanak_strategy(
    name="cbeth_weth_dynamic_lp_base",
    description="Dynamic CBETH/WETH LP strategy with risk exits on Aerodrome Slipstream",
    version="1.0.0",
    author="Almanak",
    tags=["dynamic_lp", "aerodrome_slipstream", "base"],
    supported_chains=["base"],
    supported_protocols=["aerodrome_slipstream"],
    intent_types=["LP_OPEN", "LP_CLOSE", "HOLD"],
    default_chain="base",
)
class CbethWethDynamicLpBaseStrategy(IntentStrategy):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        def cfg(key: str, default: Any) -> Any:
            if isinstance(self.config, dict):
                return self.config.get(key, default)
            return getattr(self.config, key, default)

        self.strategy_chain = str(cfg("chain", "base"))
        self.protocol = str(cfg("protocol", "aerodrome_slipstream"))
        self.pool = str(cfg("pool", "CBETH/WETH/3000"))
        self.base_token = str(cfg("base_token", "CBETH"))
        self.quote_token = str(cfg("quote_token", "WETH"))

        self.portfolio_pct = _to_decimal(cfg("portfolio_pct", "0.04"), "0.04")
        self.max_position_usd = _to_decimal(cfg("max_position_usd", "10000"), "10000")
        self.min_position_usd = _to_decimal(cfg("min_position_usd", "100"), "100")

        self.stop_loss_pct = _to_decimal(cfg("stop_loss_pct", "-0.15"), "-0.15")
        self.max_exposure_pct = _to_decimal(cfg("max_exposure_pct", "0.08"), "0.08")
        self.max_slippage_bps = _to_decimal(cfg("max_slippage_bps", "50"), "50")
        self.min_health_factor = _to_decimal(cfg("min_health_factor", "1.5"), "1.5")

        self.take_profit_pcts = [_to_decimal(v, "0") for v in cfg("take_profit_pcts", ["0.2", "0.5"])]
        self.time_horizon_hours = _to_decimal(cfg("time_horizon_hours", "168"), "168")
        self.range_width_pct = _to_decimal(cfg("range_width_pct", "5"), "5")

        self.force_action = str(cfg("force_action", "") or "").lower()
        self.force_position_id = str(cfg("force_position_id", "") or "")
        self.rebalance_tolerance_pct = _to_decimal(cfg("rebalance_tolerance_pct", "0.01"), "0.01")
        self.rebalance_protocol = str(cfg("rebalance_protocol", "uniswap_v3"))

        self._position_id: Optional[str] = None
        self._range_lower: Optional[Decimal] = None
        self._range_upper: Optional[Decimal] = None
        self._pending_range_lower: Optional[Decimal] = None
        self._pending_range_upper: Optional[Decimal] = None
        self._entry_time: Optional[datetime] = None
        self._entry_value_usd: Decimal = Decimal("0")
        self._tp_index: int = 0
        self._fees_earned_usd: Decimal = Decimal("0")
        self._needs_rebalance: bool = False

    def _price_ratio(self, market: MarketSnapshot) -> Decimal:
        base_price = _to_decimal(market.price(self.base_token))
        quote_price = _to_decimal(market.price(self.quote_token))
        if base_price <= 0 or quote_price <= 0:
            raise ValueError("Non-positive token price")
        return base_price / quote_price

    def _range_bounds(self, ratio: Decimal) -> tuple[Decimal, Decimal]:
        width = self.range_width_pct / Decimal("100")
        lower = ratio * (Decimal("1") - width)
        upper = ratio * (Decimal("1") + width)
        if lower <= 0 or upper <= lower:
            raise ValueError("Invalid LP range")
        return lower, upper

    def _tick_spacing(self) -> int:
        parts = [part.strip() for part in self.pool.split("/")]
        if len(parts) >= 3:
            try:
                spacing = int(parts[2])
                return spacing if spacing > 0 else 200
            except (TypeError, ValueError):
                return 200
        return 200

    def _tick_bounds(self, lower_price: Decimal, upper_price: Decimal) -> tuple[int, int]:
        tick_spacing = self._tick_spacing()
        lower_raw = _price_to_tick(lower_price, decimals0=18, decimals1=18)
        upper_raw = _price_to_tick(upper_price, decimals0=18, decimals1=18)

        tick_lower = _snap_tick_lower(lower_raw, tick_spacing)
        tick_upper = _snap_tick_upper(upper_raw, tick_spacing)

        if tick_lower >= tick_upper:
            tick_lower = tick_upper - tick_spacing
        tick_lower = max(MIN_TICK, tick_lower)
        tick_upper = min(MAX_TICK, tick_upper)
        return tick_lower, tick_upper

    def _extract_slippage_bps(self, raw: Any) -> Optional[Decimal]:
        data = getattr(raw, "data", raw)
        for key in ("slippage_bps", "price_impact_bps"):
            value = getattr(data, key, None)
            if value is not None:
                bps = _to_decimal(value)
                return bps * Decimal("10000") if abs(bps) <= Decimal("1") else bps
        return None

    def _usd_balances(self, base_balance: Any, quote_balance: Any) -> tuple[Decimal, Decimal, Decimal]:
        base_usd = _to_decimal(getattr(base_balance, "balance_usd", "0"))
        quote_usd = _to_decimal(getattr(quote_balance, "balance_usd", "0"))
        return base_usd, quote_usd, base_usd + quote_usd

    def _rebalance_intent(
        self,
        market: MarketSnapshot,
        base_balance: Any,
        quote_balance: Any,
        base_price: Decimal,
        quote_price: Decimal,
    ) -> Optional[Intent]:
        base_usd, quote_usd, total_usd = self._usd_balances(base_balance, quote_balance)
        if total_usd <= 0:
            return Intent.hold(reason="No capital available")

        target_side_usd = total_usd / Decimal("2")
        imbalance_usd = abs(base_usd - quote_usd)
        if imbalance_usd <= total_usd * self.rebalance_tolerance_pct:
            return None

        if base_usd > quote_usd:
            from_token, to_token = self.base_token, self.quote_token
            from_price = base_price
            amount = (base_usd - target_side_usd) / from_price
        else:
            from_token, to_token = self.quote_token, self.base_token
            from_price = quote_price
            amount = (quote_usd - target_side_usd) / from_price

        amount = max(Decimal("0"), amount)
        if amount <= 0:
            return None

        try:
            slippage = market.estimate_slippage(
                from_token,
                to_token,
                amount,
                chain=self.strategy_chain,
                protocol=self.rebalance_protocol,
            )
            slippage_bps = self._extract_slippage_bps(slippage)
        except (SlippageEstimateUnavailableError, ValueError, AttributeError, TypeError, KeyError):
            slippage_bps = None

        if slippage_bps is not None and slippage_bps > self.max_slippage_bps:
            return Intent.hold(reason="Rebalance slippage above max_slippage_bps")

        return Intent.swap(
            from_token=from_token,
            to_token=to_token,
            amount=amount,
            max_slippage=self.max_slippage_bps / Decimal("10000"),
            protocol=self.rebalance_protocol,
            chain=self.strategy_chain,
        )

    def _build_open_intent(self, market: MarketSnapshot, ratio: Decimal) -> Intent:
        base_balance = market.balance(self.base_token)
        quote_balance = market.balance(self.quote_token)

        base_price = _to_decimal(market.price(self.base_token))
        quote_price = _to_decimal(market.price(self.quote_token))
        if base_price <= 0 or quote_price <= 0:
            return Intent.hold(reason="Invalid token price")

        _, _, total_usd = self._usd_balances(base_balance, quote_balance)
        if total_usd < self.min_position_usd:
            return Intent.hold(reason="Target position below minimum")

        rebalance_intent = self._rebalance_intent(market, base_balance, quote_balance, base_price, quote_price)
        if rebalance_intent is not None:
            return rebalance_intent

        available_base = _to_decimal(getattr(base_balance, "balance", "0"))
        available_quote = _to_decimal(getattr(quote_balance, "balance", "0"))
        if available_base <= 0 or available_quote <= 0:
            return Intent.hold(reason="Insufficient token balances for LP")

        max_base_from_quote = (available_quote * quote_price) / base_price
        max_quote_from_base = (available_base * base_price) / quote_price
        required_base = min(available_base, max_base_from_quote)
        required_quote = min(available_quote, max_quote_from_base)
        if required_base <= 0 or required_quote <= 0:
            return Intent.hold(reason="Insufficient token balances for LP")

        lower, upper = self._range_bounds(ratio)
        tick_lower, tick_upper = self._tick_bounds(lower, upper)
        self._pending_range_lower = lower
        self._pending_range_upper = upper
        return Intent.lp_open(
            pool=self.pool,
            amount0=required_base,
            amount1=required_quote,
            range_lower=Decimal(tick_lower),
            range_upper=Decimal(tick_upper),
            protocol=self.protocol,
            chain=self.strategy_chain,
        )

    def _forced_open_intent(self, market: MarketSnapshot, ratio: Decimal) -> Intent:
        base_balance = market.balance(self.base_token)
        quote_balance = market.balance(self.quote_token)
        available_base = _to_decimal(getattr(base_balance, "balance", "0"))
        available_quote = _to_decimal(getattr(quote_balance, "balance", "0"))
        base_price = _to_decimal(market.price(self.base_token))
        quote_price = _to_decimal(market.price(self.quote_token))
        max_base_from_quote = (available_quote * quote_price) / base_price if base_price > 0 else Decimal("0")
        max_quote_from_base = (available_base * base_price) / quote_price if quote_price > 0 else Decimal("0")
        amount0 = min(available_base, max_base_from_quote)
        amount1 = min(available_quote, max_quote_from_base)
        lower, upper = self._range_bounds(ratio)
        tick_lower, tick_upper = self._tick_bounds(lower, upper)
        self._pending_range_lower = lower
        self._pending_range_upper = upper
        return Intent.lp_open(
            pool=self.pool,
            amount0=amount0,
            amount1=amount1,
            range_lower=Decimal(tick_lower),
            range_upper=Decimal(tick_upper),
            protocol=self.protocol,
            chain=self.strategy_chain,
        )

    def _close_intent(self, position_id: str, reason: str) -> Intent:
        _ = reason
        return Intent.lp_close(
            position_id=position_id,
            pool=self.pool,
            collect_fees=True,
            protocol=self.protocol,
            chain=self.strategy_chain,
        )

    def _extract_il_and_pnl(self, market: MarketSnapshot) -> tuple[Optional[Decimal], Optional[Decimal]]:
        if not self._position_id:
            return None, None

        try:
            exposure = market.il_exposure(position_id=self._position_id, fees_earned=self._fees_earned_usd)
        except (ILExposureUnavailableError, ValueError, KeyError, AttributeError, TypeError):
            return None, None

        data = getattr(exposure, "data", exposure)

        il_ratio = getattr(data, "il_ratio", None)
        if il_ratio is None:
            il_percent = getattr(data, "il_percent", None)
            il_ratio = _to_fraction(_to_decimal(il_percent)) if il_percent is not None else None
        il_loss_ratio = abs(_to_decimal(il_ratio)) if il_ratio is not None else None

        pnl_ratio = getattr(data, "net_pnl_ratio", None)
        if pnl_ratio is None:
            pnl_pct = getattr(data, "net_pnl_pct", None)
            if pnl_pct is not None:
                pnl_ratio = _to_fraction(_to_decimal(pnl_pct))
        if pnl_ratio is None and self._entry_value_usd > 0:
            pnl_usd = _to_decimal(getattr(data, "net_pnl_usd", "0"))
            pnl_ratio = pnl_usd / self._entry_value_usd

        return il_loss_ratio, _to_decimal(pnl_ratio) if pnl_ratio is not None else None

    def _forced_intent(self, market: MarketSnapshot) -> Intent:
        ratio = self._price_ratio(market)
        if self.force_action == "open":
            return self._forced_open_intent(market, ratio)
        if self.force_action == "close":
            position_id = self.force_position_id or self._position_id or "0"
            return self._close_intent(position_id, "forced close")
        raise ValueError(f"Unknown force_action: {self.force_action!r}")

    def decide(self, market: MarketSnapshot) -> Optional[Intent]:
        if self.force_action:
            return self._forced_intent(market)

        try:
            ratio = self._price_ratio(market)
        except (ValueError, KeyError, AttributeError, TypeError):
            return Intent.hold(reason="Price unavailable")

        now = getattr(market, "timestamp", None) or datetime.now(UTC)

        if self._position_id:
            if self._entry_time and now - self._entry_time >= timedelta(hours=float(self.time_horizon_hours)):
                return self._close_intent(self._position_id, "time horizon reached")

            if self._range_lower is not None and self._range_upper is not None:
                if ratio < self._range_lower or ratio > self._range_upper:
                    self._needs_rebalance = True
                    return self._close_intent(self._position_id, "price out of LP range")

            il_loss_ratio, pnl_ratio = self._extract_il_and_pnl(market)
            if il_loss_ratio is not None and il_loss_ratio >= abs(self.stop_loss_pct):
                return self._close_intent(self._position_id, "IL stop-loss triggered")

            if self._tp_index < len(self.take_profit_pcts) and pnl_ratio is not None:
                if pnl_ratio >= self.take_profit_pcts[self._tp_index]:
                    self._tp_index += 1
                    return self._close_intent(self._position_id, "take-profit triggered")

            try:
                hf = market.aave_health_factor(chain=self.strategy_chain)
            except (ValueError, KeyError, AttributeError, TypeError):
                hf = None
            if hf is not None and _to_decimal(hf) < self.min_health_factor:
                return self._close_intent(self._position_id, "health factor below minimum")

            return Intent.hold(reason="Position active")

        try:
            next_intent = self._build_open_intent(market, ratio)
            intent_type = getattr(getattr(next_intent, "intent_type", None), "value", "")
            if intent_type == "SWAP":
                self._needs_rebalance = True
            elif intent_type == "LP_OPEN":
                self._needs_rebalance = False
            return next_intent
        except (ValueError, KeyError, AttributeError, TypeError):
            return Intent.hold(reason="Data unavailable for LP open")

    def on_intent_executed(self, intent, success: bool, result):
        if not success:
            return

        intent_type = getattr(getattr(intent, "intent_type", None), "value", "")
        if intent_type == "LP_OPEN":
            position_id = getattr(result, "position_id", None)
            self._position_id = str(position_id) if position_id else None
            self._range_lower = self._pending_range_lower
            self._range_upper = self._pending_range_upper
            self._pending_range_lower = None
            self._pending_range_upper = None
            self._entry_time = datetime.now(UTC)
            self._tp_index = 0
            self._fees_earned_usd = Decimal("0")
            self._entry_value_usd = _to_decimal(getattr(result, "value_usd", "0"))
            self._needs_rebalance = False

        if intent_type == "SWAP":
            self._needs_rebalance = True

        if intent_type == "LP_CLOSE":
            self._position_id = None
            self._range_lower = None
            self._range_upper = None
            self._pending_range_lower = None
            self._pending_range_upper = None
            self._entry_time = None
            self._entry_value_usd = Decimal("0")
            self._tp_index = 0
            self._fees_earned_usd = Decimal("0")

    def get_persistent_state(self):
        return {
            "position_id": self._position_id,
            "range_lower": str(self._range_lower) if self._range_lower is not None else None,
            "range_upper": str(self._range_upper) if self._range_upper is not None else None,
            "entry_time": self._entry_time.isoformat() if self._entry_time else None,
            "entry_value_usd": str(self._entry_value_usd),
            "tp_index": self._tp_index,
            "fees_earned_usd": str(self._fees_earned_usd),
            "needs_rebalance": self._needs_rebalance,
        }

    def load_persistent_state(self, state):
        if not state:
            return

        self._position_id = state.get("position_id")
        self._range_lower = _to_decimal(state.get("range_lower")) if state.get("range_lower") is not None else None
        self._range_upper = _to_decimal(state.get("range_upper")) if state.get("range_upper") is not None else None

        entry_time = state.get("entry_time")
        if entry_time:
            try:
                self._entry_time = datetime.fromisoformat(entry_time)
            except (TypeError, ValueError):
                self._entry_time = None
        else:
            self._entry_time = None

        self._entry_value_usd = _to_decimal(state.get("entry_value_usd", "0"))
        self._tp_index = int(state.get("tp_index", 0) or 0)
        self._fees_earned_usd = _to_decimal(state.get("fees_earned_usd", "0"))
        self._needs_rebalance = bool(state.get("needs_rebalance", False))

    def get_open_positions(self):
        from datetime import UTC, datetime

        from almanak.framework.teardown import PositionInfo, PositionType, TeardownPositionSummary

        positions: list[PositionInfo] = []
        if self._position_id:
            positions.append(
                PositionInfo(
                    position_type=PositionType.LP,
                    position_id=str(self._position_id),
                    chain=self.strategy_chain,
                    protocol=self.protocol,
                    value_usd=self._entry_value_usd,
                    details={
                        "pool": self.pool,
                        "range_lower": str(self._range_lower) if self._range_lower is not None else None,
                        "range_upper": str(self._range_upper) if self._range_upper is not None else None,
                    },
                )
            )

        return TeardownPositionSummary(
            deployment_id=getattr(self, "deployment_id", "cbeth_weth_dynamic_lp_base"),
            timestamp=datetime.now(UTC),
            positions=positions,
        )

    def generate_teardown_intents(self, mode=None, market=None) -> list[Intent]:
        if not self._position_id:
            return []

        return [
            Intent.lp_close(
                position_id=self._position_id,
                pool=self.pool,
                collect_fees=True,
                protocol=self.protocol,
                chain=self.strategy_chain,
            )
        ]
