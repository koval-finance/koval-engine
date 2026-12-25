"""Deterministic synthetic markets and sessions for long multi-order Spot runs."""

from decimal import Decimal

from tests.engine.test_spot_multi_contract import api, binding, instrument, policy
from tests.strategy.graph.test_spot_recipes import graph


def costs(**updates):
    fee = {"maker_fee_bps": 10, "taker_fee_bps": 10, "buy_quote_fee_cap_bps": 10}
    return policy().model_copy(
        update={key: Decimal(value) for key, value in {**fee, **updates}.items()}
    )


def rules(**updates):
    steps = {
        "price_tick": "0.01",
        "quantity_step": "0.0001",
        "market_quantity_step": "0.0001",
        "minimum_quantity": "0.0001",
    }
    return instrument().model_copy(
        update={key: Decimal(value) for key, value in {**steps, **updates}.items()}
    )


def grid_inputs(slots=20, *, session="s", mode="paper", **params):
    recipe = {
        "budget_quote": "20000",
        "fee_reserve_quote": "10",
        "lower_price": "80",
        "upper_price": "120",
        "intervals": slots,
        "quantity_per_slot": "1",
        "stop_price": "50",
    }
    return _inputs("grid", {**recipe, **params}, "20000", session, mode)


def dca_inputs(*, session="s", mode="paper", **params):
    recipe = {
        "budget_quote": "1000",
        "fee_reserve_quote": "5",
        "base_quote": "100",
        "addition_quote": "100",
        "max_additions": 2,
        "deviation_pct": "3",
        "take_profit_pct": "2",
        "stop_loss_pct": "20",
    }
    return _inputs("dca", {**recipe, **params}, "1000", session, mode)


def _inputs(kind, params, cash, session, mode):
    strategy = graph(kind)
    strategy["blocks"][-1]["params"].update(params)
    fees, evidence = costs(), rules()
    bound = binding(cash, session=session, graph=strategy, costs=fees, rules=evidence)
    return bound.model_copy(update={"mode": mode}), strategy, evidence, fees


def paper(inputs, on_record=lambda record: None):
    return api().SpotPaperSessionV1(*inputs, on_record=on_record)


def wave(count, *, low="83", high="119", start="113.9", step="1.7", volume="1000"):
    """A sawtooth that crosses about one level of a 20-slot Grid in each candle."""
    price, step, candles = Decimal(start), Decimal(step), []
    for index in range(count):
        close = price + step
        if not Decimal(low) <= close <= Decimal(high):
            step = -step
            close = price + step
        top, bottom = max(price, close) + Decimal("0.3"), min(price, close) - Decimal("0.3")
        candles.append([index * 60000, *map(str, (price, top, bottom, close)), volume])
        price = close
    return candles


def feed(session, candles):
    for candle in candles:
        session.on_candle(candle)
    return session
