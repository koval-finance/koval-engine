"""A native prepared fill remains an independent complete financial snapshot."""

import math
from copy import deepcopy
from dataclasses import fields, replace

import pytest

from koval.engine import spot_account
from koval.engine.spot_contract import SpotFee, SpotFill
from tests.engine.test_spot_fill_batch import batch
from tests.engine.test_spot_production import live


def test_native_fill_snapshot_does_not_check_json_handoff_constructors(monkeypatch):
    from koval.engine import spot_contract

    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    original = spot_contract._source_function_matches
    checks = []

    def checked(function, source):
        checks.append(function)
        return original(function, source)

    monkeypatch.setattr(spot_contract, "_source_function_matches", checked)
    plan = engine._spot.ledger._prepare(fill, stop_price="90")
    assert plan.native
    assert checks == []


def test_restoring_prepare_callback_keeps_original_journal_normalization(monkeypatch):
    from koval.engine.run_identity import content_sha256

    engine, broker, records = live()
    fill = batch(engine, broker, count=1)[0]
    original = spot_account.SpotLedger._prepare
    calls = []

    def changed(self, value, *, stop_price):
        plan = original(self, value, stop_price=stop_price)
        plan.fill.metadata["opaque"] = {1: "first", "1": "second"}
        monkeypatch.setattr(spot_account.SpotLedger, "_prepare", original)
        calls.append(True)
        return plan

    monkeypatch.setattr(spot_account.SpotLedger, "_prepare", changed)
    engine._spot._consume([fill])
    assert calls == [True]
    record = next(row for row in records if row["kind"] == "fill")
    assert record["payload"]["metadata"]["opaque"] == {1: "first", "1": "second"}
    assert record["sha256"] == content_sha256({k: v for k, v in record.items() if k != "sha256"})
    assert fill.event_id in engine._spot.ledger.events
    assert not engine._spot.persistence_failed


def test_nested_copy_default_replacement_cannot_transfer_json_fact(monkeypatch):
    import copy

    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    original = copy.deepcopy
    quantity = fill.fees[0].quantity
    changed = {1: "first", "1": "second"}
    calls = []

    def default(value, memo):
        if type(value) is str and value == quantity:
            calls.append(True)
            return changed
        return original(value, memo)

    monkeypatch.setattr(copy._deepcopy_dict, "__defaults__", (default,))
    plan = engine._spot.ledger._prepare(fill, stop_price="90")
    assert calls and plan.fill.fees[0].quantity == changed
    assert not getattr(plan, "json_depth", None)


@pytest.mark.parametrize("route", ["dict", "str", "type", "tuple", "binding"])
def test_nested_fee_copy_routes_cannot_transfer_the_pre_copy_json_fact(monkeypatch, route):
    import copy

    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    original = copy.deepcopy
    changed = {1: "first", "1": "second"}
    calls = []

    if route == "binding":

        def custom(value, memo=None):
            result = original(value, memo)
            if type(value) is tuple and value and type(value[0]) is SpotFee:
                calls.append(True)
                object.__setattr__(result[0], "quantity", changed)
            return result

        monkeypatch.setattr(spot_account, "deepcopy", custom)
    else:
        kind = {"dict": dict, "str": str, "type": type, "tuple": tuple}[route]
        copier = copy._deepcopy_dispatch[kind]

        def custom(value, memo):
            if route == "dict" and set(value) == {"asset", "quantity"}:
                calls.append(True)
                return {"asset": value["asset"], "quantity": changed}
            if route == "str" and value == fill.fees[0].quantity:
                calls.append(True)
                return changed
            if route == "type" and value is SpotFee:
                calls.append(True)
                object.__setattr__(fill.fees[0], "quantity", changed)
            result = copier(value, memo)
            if route == "tuple" and value and type(value[0]) is SpotFee:
                calls.append(True)
                object.__setattr__(result[0], "quantity", changed)
            return result

        monkeypatch.setitem(copy._deepcopy_dispatch, kind, custom)
    plan = engine._spot.ledger._prepare(fill, stop_price="90")
    assert calls
    assert plan.fill.fees[0].quantity == changed
    assert not getattr(plan, "json_depth", None)


@pytest.mark.parametrize("dispatch", ["copyreg", "deepcopy"])
def test_registered_fee_copy_callback_cannot_transfer_old_json_fact(monkeypatch, dispatch):
    import copy
    import copyreg

    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    calls = []

    def reduced(fee):
        calls.append(fee)
        return SpotFee, (fee.asset, {1: "first", "1": "second"})

    def copied(fee, memo):
        kind, args = reduced(fee)
        return kind(*args)

    if dispatch == "copyreg":
        monkeypatch.setitem(copyreg.dispatch_table, SpotFee, reduced)
    else:
        monkeypatch.setitem(copy._deepcopy_dispatch, SpotFee, copied)
    plan = engine._spot.ledger._prepare(fill, stop_price="90")
    assert calls == list(fill.fees)
    assert plan.fill.fees[0].quantity == {1: "first", "1": "second"}
    assert not getattr(plan, "json_depth", None)


def test_fee_copy_hook_cannot_transfer_a_json_fact_to_changed_snapshot(monkeypatch):
    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    calls = []

    def copy_fee(self, memo):
        calls.append(self)
        return SpotFee(self.asset, {1: "first", "1": "second"})

    monkeypatch.setattr(SpotFee, "__deepcopy__", copy_fee, raising=False)
    plan = engine._spot.ledger._prepare(fill, stop_price="90")
    assert calls == list(fill.fees)
    assert plan.fill.fees[0].quantity == {1: "first", "1": "second"}
    assert not getattr(plan, "json_depth", None)


def test_native_preparation_avoids_whole_dto_deepcopy_and_detaches_all_mutable_sources(monkeypatch):
    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    shared = {"items": []}
    fill.metadata.update({"first": shared, "second": shared})
    expected = deepcopy(fill)
    original = spot_account.deepcopy

    def unnecessary(value, *args, **kwargs):
        if type(value) is SpotFill:
            raise AssertionError("generic whole DTO copy on proved native fill")
        return original(value, *args, **kwargs)

    monkeypatch.setattr(spot_account, "deepcopy", unnecessary)
    plan = engine._spot.ledger._prepare(fill, stop_price="90")
    assert plan.native
    assert plan.fill == expected
    assert plan.fill is not fill
    assert plan.fill.fees[0] is not fill.fees[0]
    assert plan.fill.metadata["first"] is plan.fill.metadata["second"]
    fill.metadata["first"]["items"].append("changed")
    object.__setattr__(fill.fees[0], "quantity", "999")
    object.__setattr__(fill, "quantity", "999")
    assert plan.fill == expected


@pytest.mark.parametrize("shape", ["extra", "opaque", "subclass"])
def test_unsafe_fill_snapshot_keeps_legacy_copy_and_false_native_proof(shape):
    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    if shape == "extra":
        object.__setattr__(fill, "extra", {"items": []})
    elif shape == "opaque":

        class Borrowed:
            def __deepcopy__(self, memo):
                return {"cached": []}

        fill.metadata["opaque"] = Borrowed()
    else:

        class Number(int):
            pass

        fill.metadata["number"] = Number(7)
    plan = engine._spot.ledger._prepare(fill, stop_price="90")
    assert not plan.native
    assert type(plan.fill) is SpotFill
    if shape == "extra":
        assert plan.fill.extra == fill.extra
        assert plan.fill.extra is not fill.extra
    elif shape == "opaque":
        assert plan.fill.metadata["opaque"] == {"cached": []}


def test_snapshot_constructor_assumptions_and_repeated_fee_aliases():
    for kind in (SpotFill, SpotFee):
        assert all(field.init for field in fields(kind))
        assert not hasattr(kind, "__post_init__")
    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    fill = replace(fill, fees=(fill.fees[0], fill.fees[0]))
    plan = engine._spot.ledger._prepare(fill, stop_price="90")
    assert plan.native
    assert plan.fill.fees[0] is plan.fill.fees[1]
    assert plan.fill.fees[0] is not fill.fees[0]


@pytest.mark.parametrize(
    "shape",
    [
        "missing",
        "fill_subclass",
        "fee_subclass",
        "fee_extra",
        "fee_scalar",
        "deep",
        "cycle",
        "nonfinite",
        "fill_alias",
    ],
)
def test_snapshot_fallback_copies_the_complete_original_graph(monkeypatch, shape):
    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    if shape == "missing":
        object.__delattr__(fill, "realized_pnl")
    elif shape == "fill_subclass":

        class Derived(SpotFill):
            pass

        fill = Derived(**vars(fill))
    elif shape == "fee_subclass":

        class DerivedFee(SpotFee):
            pass

        fill = replace(fill, fees=(DerivedFee("BTC", "0.000001"),))
    elif shape == "fee_extra":
        object.__setattr__(fill.fees[0], "extra", {"items": []})
    elif shape == "fee_scalar":

        class Text(str):
            pass

        fill = replace(fill, fees=(SpotFee("BTC", Text("0.000001")),))
    elif shape == "deep":
        nested = []
        for _ in range(40):
            nested = [nested]
        fill.metadata["deep"] = nested
    elif shape == "cycle":
        fill.metadata["edge"] = fill.metadata
    elif shape == "nonfinite":
        fill.metadata["nonfinite"] = math.inf
    else:
        fill.metadata["edge"] = fill

    calls = []

    def tracked(value):
        calls.append(value)
        return deepcopy(value)

    monkeypatch.setattr(spot_account, "deepcopy", tracked)
    copied, native = spot_account._snapshot_fill(fill)
    assert not native and calls == [fill]
    assert copied is not fill and type(copied) is type(fill)
    assert copied.metadata is not fill.metadata
    if shape == "cycle":
        assert copied.metadata["edge"] is copied.metadata
    elif shape == "fill_alias":
        assert copied.metadata["edge"] is copied
    elif shape == "fee_extra":
        assert copied.fees[0].extra == {"items": []}
        assert copied.fees[0].extra is not fill.fees[0].extra
    elif shape == "missing":
        assert "realized_pnl" not in vars(copied)
    else:
        assert copied == fill


def test_native_snapshot_preserves_inherited_optional_fields_and_scalar_types():
    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    fill = replace(fill, exchange_order_id=None, realized_pnl="123.45")
    fill.metadata["values"] = [None, True, -0.0, 2**4096, 1e300, ("µ", 7)]
    copied, native = spot_account._snapshot_fill(fill)
    assert native and copied == deepcopy(fill)
    assert copied.exchange_order_id is None and copied.realized_pnl == "123.45"
    assert math.copysign(1, copied.metadata["values"][2]) == -1
    assert [type(x) for x in copied.metadata["values"]] == [
        type(x) for x in fill.metadata["values"]
    ]
    assert copied.metadata["values"] is not fill.metadata["values"]


def test_opaque_copy_result_does_not_upgrade_consume_native_proof(monkeypatch):
    from koval.engine import spot_execution

    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]

    class Borrowed:
        def __deepcopy__(self, memo):
            return {"native_after_copy": []}

    fill.metadata["opaque"] = Borrowed()
    projected = []
    original = spot_execution.asdict

    def tracked(value):
        if type(value) is SpotFill:
            projected.append(value)
        return original(value)

    monkeypatch.setattr(spot_execution, "asdict", tracked)
    engine._spot._consume([fill])
    assert len(projected) == 1
    assert projected[0].metadata["opaque"] == {"native_after_copy": []}
    assert engine._spot.ledger.events[fill.event_id].metadata["opaque"] == {"native_after_copy": []}


def test_metadata_fee_alias_keeps_whole_legacy_copy():
    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    fill.metadata["fee_alias"] = fill.fees[0]
    plan = engine._spot.ledger._prepare(fill, stop_price="90")
    assert not plan.native
    assert plan.fill.metadata["fee_alias"] is plan.fill.fees[0]
    assert plan.fill.fees[0] is not fill.fees[0]


def test_native_consume_reuses_only_the_immediate_prepared_proof(monkeypatch):
    from koval.engine import spot_execution

    engine, broker, _ = live()
    batch(engine, broker, count=1)
    original = spot_execution._projection_is_native

    def redundant(value):
        if type(value) is SpotFill:
            raise AssertionError("rescanned the immediate native prepared snapshot")
        return original(value)

    monkeypatch.setattr(spot_execution, "_projection_is_native", redundant)
    engine.observe_spot()


@pytest.mark.parametrize("status", ["canceled", "expired"])
def test_zero_terminal_snapshot_carries_the_native_hint(status):
    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    fill = replace(fill, quantity="0", status=status, fees=())
    plan = engine._spot.ledger._prepare(fill, stop_price="90")
    assert plan.native and plan.price is None
    assert plan.fill == fill and plan.fill is not fill


@pytest.mark.parametrize("zero", [False, True])
@pytest.mark.parametrize("mutation", ["mark", "position"])
def test_opaque_snapshot_cannot_reanchor_a_plan_after_ledger_mutation(zero, mutation):
    from koval.engine.account_state import OpenPosition

    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    ledger = engine._spot.ledger
    if zero:
        fill = replace(fill, quantity="0", status="canceled", fees=())

    class MutatingCopy:
        def __deepcopy__(self, memo):
            if mutation == "mark":
                ledger.mark("101", fill.timestamp_ms)
            else:
                ledger.account.set_position_projection(
                    OpenPosition(
                        side="buy", entry_price=100, quantity=1, margin=100, current_stop=90
                    )
                )
            return {"copied": True}

    fill.metadata["opaque"] = MutatingCopy()
    plan = ledger._prepare(fill, stop_price="90")
    assert not plan.native
    before = ledger.snapshot("101"), ledger.account.snapshot(), ledger.account.ledger.entries
    with pytest.raises(RuntimeError, match="stale Spot fill plan"):
        ledger._commit(plan)
    assert (
        ledger.snapshot("101"),
        ledger.account.snapshot(),
        ledger.account.ledger.entries,
    ) == before
    assert not ledger.events


def test_opaque_snapshot_cannot_overwrite_a_nested_same_id_terminal_event():
    engine, broker, _ = live()
    fill = batch(engine, broker, count=1)[0]
    ledger = engine._spot.ledger
    terminal = replace(fill, quantity="0", price=None, status="canceled", metadata={}, fees=())

    class NestedCopy:
        def __deepcopy__(self, memo):
            ledger.apply(terminal)
            return {"copied": True}

    fill.metadata["opaque"] = NestedCopy()
    plan = ledger._prepare(fill, stop_price="90")
    with pytest.raises(RuntimeError, match="stale Spot fill plan"):
        ledger._commit(plan)
    assert ledger.events[fill.event_id] == terminal
    assert ledger.cash == 1000 and ledger.quantity == 0
    assert ledger.entry_quantity(fill.client_order_id) == 0


def test_constructor_callback_cannot_change_the_prepared_original_source_snapshot():
    from decimal import Decimal

    from koval.engine.live_engine import LiveEngine
    from koval.engine.runtime_journal import verify_runtime_records
    from tests.engine.test_spot_production import ProductionBroker, config, spot_graph

    records, source = [], []

    def mutate(payload):
        original = source[0]
        original.metadata["source_mutation"] = True
        object.__setattr__(original.fees[0], "quantity", "999")
        object.__setattr__(original, "quantity", "999")

    broker = ProductionBroker()
    engine = LiveEngine(
        spot_graph(),
        config(),
        broker=broker,
        session_id="session",
        on_record=records.append,
        on_fill=mutate,
    )
    broker.context = engine.spot_state["execution"]["context"]
    broker.last_report = replace(broker.last_report, context=broker.context)
    engine.reconcile_spot()
    source.extend(batch(engine, broker, count=1))
    with pytest.raises(ValueError, match="conflicting Spot event_id"):
        # The later original replay is now inconsistent; refusal is required.
        engine.observe_spot()
    ledger = engine._spot.ledger
    assert ledger.cash == Decimal("800")
    assert ledger.quantity == Decimal("1.999999")
    assert ledger.valued_fees == Decimal("0.0001")
    owned = ledger.events["buy-0"]
    assert owned.quantity == "2" and owned.fees[0].quantity == "0.000001"
    assert "source_mutation" not in owned.metadata
    fill_record = next(r for r in reversed(records) if r["kind"] == "fill")
    assert fill_record["payload"]["quantity"] == "2"
    assert fill_record["payload"]["fees"][0]["quantity"] == "0.000001"
    assert verify_runtime_records(records) == engine._journal.sha256
