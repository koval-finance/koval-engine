"""Native selector audits and exports retain original alias and class lifetimes."""

import subprocess
import sys
import textwrap

import pytest


def _run_isolated_audit(source, *arguments):
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(source), *map(str, arguments)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_native_copy_keeps_exact_depth_first_identity_audits_for_repeated_aliases():
    _run_isolated_audit("""
        import json
        import sys
        from koval.engine import run_identity

        leaf = []
        shared = {"leaf": leaf}
        pair = (shared, shared)
        source = {"one": shared, "two": pair}
        names = {id(source): "root", id(shared): "shared", id(leaf): "leaf", id(pair): "pair"}
        seen = []
        recording = True

        def hook(event, arguments):
            if recording and event == "builtins.id" and arguments[0] in names:
                seen.append(names[arguments[0]])

        sys.addaudithook(hook)
        accepted = run_identity._native_copy_projection(
            source, record_types=(), finite=True, json_keys=True
        )
        recording = False
        print(json.dumps({"accepted": accepted, "audit_sequence": seen}))
        assert accepted
        assert seen == [
            "root", "root",
            "shared", "shared", "leaf", "leaf", "leaf", "shared",
            "pair", "pair",
            "shared", "shared", "leaf", "leaf", "leaf", "shared",
            "shared", "shared", "leaf", "leaf", "leaf", "shared",
            "pair", "root",
        ]
    """)


@pytest.mark.parametrize("ordinal", [1, 2, 3])
@pytest.mark.parametrize("error", ["RuntimeError", "MemoryError", "RecursionError"])
def test_native_copy_preserves_identity_audit_failure_at_membership_insert_and_remove(
    ordinal, error
):
    _run_isolated_audit(
        """
        import builtins
        import json
        import sys
        from koval.engine import run_identity

        ordinal = int(sys.argv[1])
        error = getattr(builtins, sys.argv[2])
        source = [7]
        watched = id(source)
        seen = 0
        recording = True

        def hook(event, arguments):
            global seen
            if recording and event == "builtins.id" and arguments == (watched,):
                seen += 1
                if seen == ordinal:
                    raise error("original identity audit failure")

        sys.addaudithook(hook)
        try:
            accepted = run_identity._native_copy_projection(source, record_types=(), finite=True)
        except error as exc:
            assert error is not RecursionError
            assert str(exc) == "original identity audit failure"
            outcome = type(exc).__name__
        else:
            assert error is RecursionError and accepted is False
            outcome = "declined"
        recording = False
        print(json.dumps({"ordinal": ordinal, "seen": seen, "outcome": outcome}))
        assert seen == ordinal
        """,
        ordinal,
        error,
    )


_HEAP_CLASS_EXPORT_SOURCE = """
    import gc
    import json
    import sys
    import weakref
    from tests.engine.test_spot_fill_batch import batch
    from tests.engine.test_spot_production import live

    engine, broker, _ = live()
    batch(engine, broker, count=1)
    engine.observe_spot()
    execution = engine._spot
    metadata = next(iter(execution.ledger.events.values())).metadata

    class Replacement:
        def __deepcopy__(self, memo):
            return "opaque fallback copied"

    class Ephemeral:
        pass

    child = Ephemeral()
    metadata["heap_class_lifetime"] = "before"
    metadata["opaque"] = child
    released = []

    def class_released(reference):
        released.append("Ephemeral collected")
        metadata["heap_class_lifetime"] = "after"

    original_class = weakref.ref(Ephemeral, class_released)
    del Ephemeral
    watched_child = id(child)
    watched_parent = id(metadata)
    child_hits = 0
    parent_hits = 0
    gc.disable()

    def hook(event, arguments):
        global child_hits, parent_hits
        if event != "builtins.id":
            return
        if arguments == (watched_child,):
            child_hits += 1
            if child_hits == 1:
                child.__class__ = Replacement
        if arguments == (watched_parent,):
            parent_hits += 1
            if parent_hits == 3:
                gc.collect()

    sys.addaudithook(hook)
    result = execution.export_state()
    print(json.dumps({
        "source_marker": metadata["heap_class_lifetime"],
        "export_marker": result["events"][0]["metadata"]["heap_class_lifetime"],
        "original_class_released": original_class() is None,
        "released_callbacks": released,
        "child_audits": child_hits,
        "parent_audits": parent_hits,
        "export_state": result,
    }))
    assert child_hits >= 1 and parent_hits >= 3
    assert original_class() is None
    assert released == ["Ephemeral collected"]
    assert metadata["heap_class_lifetime"] == "after"
    assert result["events"][0]["metadata"]["heap_class_lifetime"] == "after"
    assert result["events"][0]["metadata"]["opaque"] == "opaque fallback copied"
"""


def test_export_keeps_original_unknown_class_lifetime_before_parent_removal_audit():
    _run_isolated_audit(_HEAP_CLASS_EXPORT_SOURCE)
