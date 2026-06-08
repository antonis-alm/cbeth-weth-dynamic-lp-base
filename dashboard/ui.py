"""CBETH/WETH Aerodrome Slipstream LP dashboard."""

from __future__ import annotations

from typing import Any

from almanak.framework.dashboard.templates import (
    get_aerodrome_config,
    prepare_lp_session_state,
    render_lp_dashboard,
)


def _parse_pool_tokens(pool: str) -> tuple[str, str]:
    parts = [part.strip() for part in pool.split("/") if part.strip()]
    if len(parts) >= 2:
        return parts[0], parts[1]
    return "CBETH", "WETH"


def _token_address(strategy_config: dict[str, Any], symbol: str) -> str | None:
    for token in strategy_config.get("token_funding", []):
        if not isinstance(token, dict):
            continue
        if str(token.get("symbol", "")).upper() != symbol.upper():
            continue
        address = token.get("address")
        return str(address) if address else None
    return None


def _build_config(strategy_config: dict[str, Any]):
    token0, token1 = _parse_pool_tokens(str(strategy_config.get("pool", "CBETH/WETH/1")))
    chain = str(strategy_config.get("chain", "base"))
    timeframe = str(strategy_config.get("data_granularity", "1h"))

    config = get_aerodrome_config(
        token0=token0,
        token1=token1,
        pool_type="Slipstream",
        chain=chain,
        timeframe=timeframe,
    )

    config.protocol = str(strategy_config.get("protocol", config.protocol))
    config.fee_tier = str(strategy_config.get("fee_tier") or strategy_config.get("pool_type") or "Slipstream")
    config.token0_address = _token_address(strategy_config, token0)
    config.token1_address = _token_address(strategy_config, token1)
    return config


def render_custom_dashboard(
    deployment_id: str,
    strategy_config: dict[str, Any],
    api_client: Any,
    session_state: dict[str, Any],
) -> None:
    config = _build_config(strategy_config)
    prepared_state = prepare_lp_session_state(api_client, session_state=session_state, config=config)
    render_lp_dashboard(deployment_id, strategy_config, prepared_state, config, api_client=api_client)
