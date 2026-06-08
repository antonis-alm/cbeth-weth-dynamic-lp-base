from unittest.mock import patch

from dashboard.ui import _build_config, render_custom_dashboard


def test_build_config_uses_slipstream_base_and_pool_tokens():
    strategy_config = {
        "chain": "base",
        "protocol": "aerodrome_slipstream",
        "pool": "CBETH/WETH/1",
        "token_funding": [
            {"symbol": "CBETH", "address": "0xcbeth"},
            {"symbol": "WETH", "address": "0xweth"},
        ],
    }

    config = _build_config(strategy_config)

    assert config.protocol == "aerodrome_slipstream"
    assert config.chain == "base"
    assert config.token0 == "CBETH"
    assert config.token1 == "WETH"
    assert config.fee_tier == "Slipstream"
    assert config.token0_address == "0xcbeth"
    assert config.token1_address == "0xweth"


def test_render_custom_dashboard_calls_template_helpers():
    strategy_config = {
        "chain": "base",
        "protocol": "aerodrome_slipstream",
        "pool": "CBETH/WETH/1",
    }
    session_state = {"position_id": "123"}
    api_client = object()

    with (
        patch("dashboard.ui.prepare_lp_session_state", return_value={"prepared": True}) as prepare_mock,
        patch("dashboard.ui.render_lp_dashboard") as render_mock,
    ):
        render_custom_dashboard("dep-1", strategy_config, api_client, session_state)

    prepare_mock.assert_called_once()
    args, kwargs = prepare_mock.call_args
    assert args[0] is api_client
    assert kwargs["session_state"] == session_state
    assert kwargs["config"].protocol == "aerodrome_slipstream"
    assert kwargs["config"].token0 == "CBETH"
    assert kwargs["config"].token1 == "WETH"
    assert kwargs["config"].chain == "base"

    render_mock.assert_called_once()
    r_args, r_kwargs = render_mock.call_args
    assert r_args[0] == "dep-1"
    assert r_args[1] == strategy_config
    assert r_args[2] == {"prepared": True}
    assert r_args[3].fee_tier == "Slipstream"
    assert r_kwargs["api_client"] is api_client
