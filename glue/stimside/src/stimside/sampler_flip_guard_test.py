"""FlipsideSampler rejects skip-semantics decoders hidden in a CallableDecoder (WP-22 item 7)."""

from __future__ import annotations

import contextlib
import functools
import pickle
import signal
from unittest.mock import MagicMock

import pytest
import sinter  # type: ignore[import-untyped]
import stim  # type: ignore[import-untyped]

from stimside.dem_generators import (
    BaseDecoder,
    BranchAndBoundDecoder,
    CallableDecoder,
    MarginalDecoder,
    MarginalLeakageDemGenerator,
    bnb_decoder,
)
from stimside.dem_generators.leakage_decoder import CompiledLeakageDecoder, LeakageDecoder
from stimside.op_handlers.abstract_op_handler import OpHandler, TrivialOpHandler
from stimside.op_handlers.leakage_handlers.frame_exactness import FrameExactnessError
from stimside.op_handlers.leakage_handlers.leakage_uint8_flip import LeakageUint8Flip
from stimside.sampler_flip import (
    CompiledFlipsideSampler,
    FlipsideSampler,
    _needs_leakage_events,
    _reject_skip_semantics_decoder,
)

_LEAK_TASK = sinter.Task(
    circuit=stim.Circuit(
        "R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nM 0\nDETECTOR rec[-1]\n"
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 0] 0\nOBSERVABLE_INCLUDE(0) rec[-2]"
    )
)


class _CallableMarginalDecoder(MarginalDecoder):
    """A MarginalDecoder with `__call__`: the only kind a CallableDecoder can actually run."""

    def __call__(self, circuit, dets, records=None):
        raise AssertionError("never sampled")


@pytest.mark.parametrize(
    "wrap",
    [
        lambda d: CallableDecoder(d),
        lambda d: CallableDecoder(CallableDecoder(d)),
        lambda d: CallableDecoder(_CallableMarginalDecoder(d.dem_gen), needs_records=False),
    ],
    ids=["wrapped", "double_wrapped", "callable_subclass"],
)
def test_flipside_sampler_rejects_marginal_decoder_inside_a_callable_decoder(wrap) -> None:
    decoder = wrap(MarginalDecoder(MarginalLeakageDemGenerator()))
    sampler = FlipsideSampler(LeakageUint8Flip(), decoder)
    with pytest.raises(ValueError, match="skip"):
        sampler.compiled_sampler_for_task(_LEAK_TASK)


@contextlib.contextmanager
def _fail_instead_of_hanging(seconds: int = 3):
    def on_alarm(signum, frame):
        raise AssertionError(f"still running after {seconds} s: infinite loop")

    old = signal.signal(signal.SIGALRM, on_alarm)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def _noop(circuit, dets, records=None):
    return dets


def _cyclic_decoders() -> dict[str, CallableDecoder]:
    self_cycle = CallableDecoder(_noop)
    self_cycle.fn = self_cycle
    a, b = CallableDecoder(_noop), CallableDecoder(_noop)
    a.fn, b.fn = b, a
    tail = CallableDecoder(CallableDecoder(_noop))  # tail -> w -> tail
    tail.fn.fn = tail
    return {"self_cycle": self_cycle, "two_cycle": a, "cycle_behind_a_wrapper": tail}


@pytest.mark.parametrize("name", ["self_cycle", "two_cycle", "cycle_behind_a_wrapper"])
def test_cyclic_callable_decoder_does_not_hang_the_skip_semantics_guard(name: str) -> None:
    # A cycle holds no MarginalDecoder, so (as at the baseline) nothing is rejected: no hang.
    decoder = _cyclic_decoders()[name]
    with _fail_instead_of_hanging():
        _reject_skip_semantics_decoder(decoder)
        sampler = FlipsideSampler(LeakageUint8Flip(), decoder)
        assert sampler.compiled_sampler_for_task(_LEAK_TASK) is not None


def test_acyclic_callable_decoder_chain_ending_in_a_noop_is_still_accepted() -> None:
    with _fail_instead_of_hanging():
        _reject_skip_semantics_decoder(CallableDecoder(CallableDecoder(_noop)))


class _StubFlagHandler(OpHandler):
    """Minimal duck-typed OpHandler exposing an arbitrary ``skip_leaked_gates`` value."""

    def __init__(self, flag: object) -> None:
        self.skip_leaked_gates = flag

    def compile_op_handler(self, *, circuit: stim.Circuit, batch_size: int):
        return TrivialOpHandler().compile_op_handler(circuit=circuit, batch_size=batch_size)


class _NoFlagHandler(OpHandler):
    """Minimal OpHandler lacking a ``skip_leaked_gates`` attribute altogether."""

    def compile_op_handler(self, *, circuit: stim.Circuit, batch_size: int):
        return TrivialOpHandler().compile_op_handler(circuit=circuit, batch_size=batch_size)


class _OracleCallableWrapper(CallableDecoder):
    """Intermediate ``CallableDecoder`` subclass declaring ``needs_leakage_events = True``."""

    @property
    def needs_leakage_events(self) -> bool:
        return True


class _OracleLeakageDecoder(LeakageDecoder):
    """Custom ``LeakageDecoder`` subclass requiring per-shot leakage events."""

    @property
    def name(self) -> str:
        return "oracle_stub"

    @property
    def needs_leakage_events(self) -> bool:
        return True

    def compile_for_task(self, task: sinter.Task) -> CompiledLeakageDecoder:
        raise AssertionError("should have been rejected before compile_for_task")


_SWAP_TASK = sinter.Task(
    circuit=stim.Circuit(
        "R 0 1\nSWAP[LEAKAGE_SWAP] 0 1\nM 0 1\nDETECTOR rec[-1]\nOBSERVABLE_INCLUDE(0) rec[-2]"
    )
)


@pytest.mark.parametrize(
    "op_handler",
    [
        None,
        TrivialOpHandler(),
        _NoFlagHandler(),
        LeakageUint8Flip(),
        LeakageUint8Flip(skip_leaked_gates=False),
    ],
    ids=["none", "trivial", "no_attr", "flip_default", "flip_false"],
)
@pytest.mark.parametrize(
    "decoder_factory",
    [
        lambda: MarginalDecoder(MarginalLeakageDemGenerator()),
        lambda: CallableDecoder(BranchAndBoundDecoder()),
    ],
    ids=["marginal", "wrapped_bnb"],
)
def test_default_mode_rejects_skip_semantics_decoders_and_suggests_flag(
    op_handler: OpHandler | None, decoder_factory
) -> None:
    sampler = FlipsideSampler(op_handler, decoder_factory())
    with pytest.raises(ValueError, match="skip") as exc_info:
        sampler.compiled_sampler_for_task(_LEAK_TASK)
    msg = str(exc_info.value)
    assert "LeakageUint8Flip(skip_leaked_gates=True)" in msg
    assert "TablesideSampler or CosetsideSampler" in msg
    assert "BaseDecoder with FlipsideSampler" in msg


@pytest.mark.parametrize(
    "bad_flag",
    [False, None, 0, 1, "false", "true", object(), MagicMock()],
    ids=["false", "none", "zero", "one", "str_false", "str_true", "object", "magic_mock"],
)
def test_non_bool_skip_leaked_gates_flag_fails_closed(bad_flag: object) -> None:
    handler = _StubFlagHandler(bad_flag)
    sampler = FlipsideSampler(handler, MarginalDecoder(MarginalLeakageDemGenerator()))
    with pytest.raises(ValueError, match="skip"):
        sampler.compiled_sampler_for_task(_LEAK_TASK)


def test_exact_bool_true_duck_typed_handler_allows_marginal_decoder() -> None:
    sampler = FlipsideSampler(
        _StubFlagHandler(True), MarginalDecoder(MarginalLeakageDemGenerator())
    )
    compiled = sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert isinstance(compiled, CompiledFlipsideSampler)


def test_skip_mode_allows_direct_marginal_decoder_and_samples() -> None:
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True),
        MarginalDecoder(MarginalLeakageDemGenerator()),
        batch_size=16,
        seed=7,
    )
    compiled = sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert isinstance(compiled, CompiledFlipsideSampler)
    assert compiled.simulator.masked_frame is not None
    stats = compiled.sample(16)
    assert stats.shots >= 16


@pytest.mark.parametrize(
    "wrap",
    [
        lambda d: CallableDecoder(d),
        lambda d: CallableDecoder(CallableDecoder(d)),
        lambda d: CallableDecoder(_CallableMarginalDecoder(d.dem_gen), needs_records=False),
    ],
    ids=["wrapped", "double_wrapped", "callable_subclass"],
)
def test_skip_mode_allows_wrapped_marginal_decoder(wrap) -> None:
    decoder = wrap(MarginalDecoder(MarginalLeakageDemGenerator()))
    sampler = FlipsideSampler(LeakageUint8Flip(skip_leaked_gates=True), decoder, batch_size=16)
    compiled = sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert isinstance(compiled, CompiledFlipsideSampler)


@pytest.mark.parametrize("name", ["self_cycle", "two_cycle", "cycle_behind_a_wrapper"])
def test_skip_mode_cyclic_callable_decoder_does_not_hang(name: str) -> None:
    decoder = _cyclic_decoders()[name]
    with _fail_instead_of_hanging():
        sampler = FlipsideSampler(
            LeakageUint8Flip(skip_leaked_gates=True), decoder, batch_size=16
        )
        assert sampler.compiled_sampler_for_task(_LEAK_TASK) is not None


def test_wrapped_bnb_decoder_rejected_default_and_accepted_skip_mode() -> None:
    wrapped_bnb = CallableDecoder(BranchAndBoundDecoder())
    default_sampler = FlipsideSampler(LeakageUint8Flip(), wrapped_bnb, batch_size=16)
    with pytest.raises(ValueError, match="skip"):
        default_sampler.compiled_sampler_for_task(_LEAK_TASK)

    skip_sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True), wrapped_bnb, batch_size=16
    )
    compiled = skip_sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert isinstance(compiled, CompiledFlipsideSampler)


@pytest.mark.parametrize("skip", [False, True], ids=["default", "skip"])
def test_direct_bnb_without_fork_raises_import_error_in_both_modes(skip: bool) -> None:
    if bnb_decoder._has_fork_matching():
        pytest.skip("PyMatching fork is installed; ImportError path cannot fire")
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=skip), BranchAndBoundDecoder(), batch_size=16
    )
    with pytest.raises(ImportError):
        sampler.compiled_sampler_for_task(_LEAK_TASK)


def test_skip_mode_allows_direct_bnb_decoder_when_fork_present(monkeypatch) -> None:
    monkeypatch.setattr(bnb_decoder, "_has_fork_matching", lambda: True)
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True), BranchAndBoundDecoder(), batch_size=16
    )
    with pytest.warns(UserWarning):
        compiled = sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert isinstance(compiled, CompiledFlipsideSampler)


@pytest.mark.parametrize("skip", [False, True], ids=["default", "skip"])
@pytest.mark.parametrize(
    "build_decoder",
    [
        lambda: MarginalDecoder(MarginalLeakageDemGenerator(loss_oracle=True)),
        lambda: CallableDecoder(MarginalDecoder(MarginalLeakageDemGenerator(loss_oracle=True))),
        lambda: CallableDecoder(
            CallableDecoder(MarginalDecoder(MarginalLeakageDemGenerator(loss_oracle=True)))
        ),
        lambda: CallableDecoder(
            _CallableMarginalDecoder(MarginalLeakageDemGenerator(loss_oracle=True)),
            needs_records=False,
        ),
        lambda: CallableDecoder(_OracleCallableWrapper(_noop)),
        lambda: _OracleLeakageDecoder(),
    ],
    ids=[
        "direct_marginal",
        "wrapped_marginal",
        "double_wrapped_marginal",
        "wrapped_subclass",
        "intermediate_callable_wrapper",
        "custom_leakage_decoder",
    ],
)
def test_loss_oracle_rejected_unconditionally_even_in_skip_mode(
    skip: bool, build_decoder
) -> None:
    with pytest.raises(ValueError, match="leakage events"):
        FlipsideSampler(LeakageUint8Flip(skip_leaked_gates=skip), build_decoder())


def test_cyclic_wrapper_containing_loss_oracle_is_rejected_without_hanging() -> None:
    oracle_node = _OracleCallableWrapper(_noop)
    head = CallableDecoder(oracle_node)
    oracle_node.fn = head
    with _fail_instead_of_hanging():
        with pytest.raises(ValueError, match="leakage events"):
            FlipsideSampler(LeakageUint8Flip(skip_leaked_gates=True), head)


@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "wrapped"])
def test_post_init_loss_oracle_mutation_rejected_in_skip_mode(wrapped: bool) -> None:
    inner = MarginalDecoder(MarginalLeakageDemGenerator(loss_oracle=False))
    decoder = CallableDecoder(inner) if wrapped else inner
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True), decoder, batch_size=16
    )
    inner.dem_gen.loss_oracle = True
    with pytest.raises(ValueError, match="leakage events"):
        sampler.compiled_sampler_for_task(_LEAK_TASK)


def test_compiled_flipside_sampler_rejects_loss_oracle_in_skip_mode() -> None:
    circuit = _LEAK_TASK.circuit
    assert circuit is not None
    compiled_handler = LeakageUint8Flip(skip_leaked_gates=True).compile_op_handler(
        circuit=circuit, batch_size=8
    )
    compiled_decoder = MarginalDecoder(
        MarginalLeakageDemGenerator(loss_oracle=True)
    ).compile_for_task(_LEAK_TASK)
    with pytest.raises(ValueError, match="leakage events"):
        CompiledFlipsideSampler(
            circuit=circuit,
            compiled_op_handler=compiled_handler,
            batch_size=8,
            compiled_dem_decoder=compiled_decoder,
            needs_records=True,
            needs_leakage_events=True,
        )


@pytest.mark.parametrize("skip", [False, True], ids=["default", "skip"])
def test_callable_decoder_wrapping_magic_mock_not_false_positive_for_loss_oracle(
    skip: bool,
) -> None:
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=skip),
        CallableDecoder(MagicMock()),
        batch_size=8,
    )
    assert sampler.compiled_sampler_for_task(_LEAK_TASK) is not None


@pytest.mark.parametrize(
    "circuit_text, code",
    [
        ("R 0\nS 0\nM 0\nDETECTOR rec[-1]\nOBSERVABLE_INCLUDE(0) rec[-1]", "NON_CSS_GATE"),
        ("R 0\nMY 0\nDETECTOR rec[-1]\nOBSERVABLE_INCLUDE(0) rec[-1]", "Y_BASIS"),
        (
            "R 0 1\nCX 0 1\nCZ 0 1\nM 0 1\nDETECTOR rec[-1]\nOBSERVABLE_INCLUDE(0) rec[-2]",
            "LABEL_CONFLICT",
        ),
    ],
    ids=["non_css_s", "y_basis_my", "odd_cycle_cz"],
)
@pytest.mark.parametrize(
    "decoder_factory",
    [BaseDecoder, MarginalDecoder, BranchAndBoundDecoder],
    ids=["base", "marginal", "bnb"],
)
def test_skip_mode_uncertified_circuit_raises_frame_exactness_error_first(
    circuit_text: str, code: str, decoder_factory
) -> None:
    task = sinter.Task(circuit=stim.Circuit(circuit_text))
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True), decoder_factory(), batch_size=8
    )
    with pytest.raises(FrameExactnessError, match=code) as exc_info:
        sampler.compiled_sampler_for_task(task)
    assert isinstance(exc_info.value, ValueError)


def test_skip_mode_leakage_swap_with_marginal_decoder_raises_not_implemented() -> None:
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True), MarginalDecoder(), batch_size=8
    )
    with pytest.raises(NotImplementedError, match=r"SWAP\[LEAKAGE_SWAP\]"):
        sampler.compiled_sampler_for_task(_SWAP_TASK)


@pytest.mark.parametrize(
    "kind, decoder_factory",
    [
        ("base", BaseDecoder),
        ("marginal", lambda: MarginalDecoder(MarginalLeakageDemGenerator())),
        ("bnb", BranchAndBoundDecoder),
    ],
    ids=["base", "marginal", "bnb"],
)
def test_skip_mode_sampler_pickle_round_trip(kind: str, decoder_factory) -> None:
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True),
        decoder_factory(),
        batch_size=32,
        seed=7,
    )
    seen_keys: set[tuple[int, ...]] = set()
    for proto in range(pickle.HIGHEST_PROTOCOL + 1):
        restored = pickle.loads(pickle.dumps(sampler, protocol=proto))
        assert isinstance(restored, FlipsideSampler)
        assert restored.op_handler is not None
        assert restored.op_handler.skip_leaked_gates is True
        assert restored.batch_size == 32
        assert restored.seed == 7
        assert restored._spawn_key not in seen_keys
        seen_keys.add(restored._spawn_key)
    if kind in ("base", "marginal"):
        compiled = restored.compiled_sampler_for_task(_LEAK_TASK)
        stats = compiled.sample(32)
        assert stats.shots >= 32


class _HybridMargCall(MarginalDecoder, CallableDecoder):
    """Multiple-inheritance ``(MarginalDecoder, CallableDecoder)`` decoder."""

    def __init__(self, fn, dem_gen: MarginalLeakageDemGenerator | None = None) -> None:
        MarginalDecoder.__init__(self, dem_gen)
        self.fn = fn


class _HybridCallMarg(CallableDecoder, MarginalDecoder):
    """Multiple-inheritance ``(CallableDecoder, MarginalDecoder)`` decoder."""

    def __init__(self, fn, dem_gen: MarginalLeakageDemGenerator | None = None) -> None:
        MarginalDecoder.__init__(self, dem_gen)
        self.fn = fn


class _HybridBnBCall(BranchAndBoundDecoder, CallableDecoder):
    """Multiple-inheritance ``(BranchAndBoundDecoder, CallableDecoder)`` decoder."""

    def __init__(self, fn) -> None:
        BranchAndBoundDecoder.__init__(self)
        self.fn = fn


class _HybridCallBnB(CallableDecoder, BranchAndBoundDecoder):
    """Multiple-inheritance ``(CallableDecoder, BranchAndBoundDecoder)`` decoder."""

    def __init__(self, fn) -> None:
        BranchAndBoundDecoder.__init__(self)
        self.fn = fn


class _CallableWrapper(CallableDecoder):
    """A ``CallableDecoder`` that is itself callable so ``functools.partial`` can wrap it."""

    def __call__(self, circuit, dets, records=None):
        return self.fn(circuit, dets, records=records)


class _FlipTOCTOU(LeakageUint8Flip):
    """Starts non-skip and flips ``skip_leaked_gates`` to ``True`` during compilation."""

    def compile_op_handler(self, *, circuit: stim.Circuit, batch_size: int):
        out = super().compile_op_handler(circuit=circuit, batch_size=batch_size)
        self.skip_leaked_gates = True
        return out


class _FlipTOCTOURetract(LeakageUint8Flip):
    """Starts skip-mode and retracts ``skip_leaked_gates`` to ``False`` during compilation."""

    def compile_op_handler(self, *, circuit: stim.Circuit, batch_size: int):
        out = super().compile_op_handler(circuit=circuit, batch_size=batch_size)
        self.skip_leaked_gates = False
        return out


def _make_hybrid_marg_cases() -> dict[str, LeakageDecoder]:
    self_cyc = _HybridCallMarg(_noop)
    self_cyc.fn = self_cyc
    two_cyc_h = _HybridCallMarg(_noop)
    two_cyc = CallableDecoder(two_cyc_h)
    two_cyc_h.fn = two_cyc
    return {
        "marg_call_direct": _HybridMargCall(_noop),
        "marg_call_wrapped": CallableDecoder(_HybridMargCall(_noop)),
        "call_marg_direct": _HybridCallMarg(_noop),
        "call_marg_wrapped": CallableDecoder(_HybridCallMarg(_noop)),
        "call_marg_self_cycle": self_cyc,
        "call_marg_two_cycle": two_cyc,
    }


@pytest.mark.parametrize(
    "case",
    [
        "marg_call_direct",
        "marg_call_wrapped",
        "call_marg_direct",
        "call_marg_wrapped",
        "call_marg_self_cycle",
        "call_marg_two_cycle",
    ],
)
def test_default_mode_rejects_hybrid_marginal_callable_decoder(case: str) -> None:
    decoder = _make_hybrid_marg_cases()[case]
    sampler = FlipsideSampler(LeakageUint8Flip(), decoder, batch_size=8)
    with _fail_instead_of_hanging():
        with pytest.raises(ValueError, match="skip") as exc_info:
            sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert "LeakageUint8Flip(skip_leaked_gates=True)" in str(exc_info.value)


def test_default_mode_rejects_hybrid_bnb_call_direct(monkeypatch) -> None:
    monkeypatch.setattr(bnb_decoder, "_has_fork_matching", lambda: True)
    sampler = FlipsideSampler(LeakageUint8Flip(), _HybridBnBCall(_noop), batch_size=8)
    with pytest.warns(UserWarning):
        with pytest.raises(ValueError, match="skip") as exc_info:
            sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert "LeakageUint8Flip(skip_leaked_gates=True)" in str(exc_info.value)


def _make_hybrid_bnb_two_cycle() -> CallableDecoder:
    inner = _HybridCallBnB(_noop)
    head = CallableDecoder(inner)
    inner.fn = head
    return head


@pytest.mark.parametrize(
    "build_decoder",
    [
        lambda: CallableDecoder(_HybridBnBCall(_noop)),
        lambda: _HybridCallBnB(_noop),
        lambda: CallableDecoder(_HybridCallBnB(_noop)),
        _make_hybrid_bnb_two_cycle,
    ],
    ids=["bnb_call_wrapped", "call_bnb_direct", "call_bnb_wrapped", "call_bnb_two_cycle"],
)
def test_default_mode_rejects_hybrid_bnb_callable_variants(monkeypatch, build_decoder) -> None:
    monkeypatch.setattr(bnb_decoder, "_has_fork_matching", lambda: True)
    sampler = FlipsideSampler(LeakageUint8Flip(), build_decoder(), batch_size=8)
    with _fail_instead_of_hanging():
        with pytest.raises(ValueError, match="skip") as exc_info:
            sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert "LeakageUint8Flip(skip_leaked_gates=True)" in str(exc_info.value)


@pytest.mark.parametrize("cls", [_HybridMargCall, _HybridCallMarg], ids=["marg_call", "call_marg"])
def test_skip_mode_accepts_hybrid_marginal_and_rejects_loss_oracle(cls) -> None:
    decoder = cls(_noop)
    sampler = FlipsideSampler(LeakageUint8Flip(skip_leaked_gates=True), decoder, batch_size=8)
    compiled = sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert isinstance(compiled, CompiledFlipsideSampler)

    oracle_gen = MarginalLeakageDemGenerator(loss_oracle=True)
    with pytest.raises(ValueError, match="leakage events"):
        FlipsideSampler(LeakageUint8Flip(skip_leaked_gates=True), cls(_noop, oracle_gen))

    oracle_h = cls(_noop, oracle_gen)
    cycle_head = CallableDecoder(oracle_h)
    oracle_h.fn = cycle_head
    with _fail_instead_of_hanging():
        with pytest.raises(ValueError, match="leakage events"):
            FlipsideSampler(LeakageUint8Flip(skip_leaked_gates=True), cycle_head)


def test_rejected_compile_rolls_back_compile_count_and_preserves_seed_stream() -> None:
    handler = LeakageUint8Flip(skip_leaked_gates=False)
    sampler = FlipsideSampler(handler, MarginalDecoder(), batch_size=8, seed=42)
    with pytest.raises(ValueError, match="skip"):
        sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert sampler._compile_count == 0

    handler.skip_leaked_gates = True
    compiled = sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert sampler._compile_count == 1

    ref = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True), MarginalDecoder(), batch_size=8, seed=42
    )
    ref_compiled = ref.compiled_sampler_for_task(_LEAK_TASK)
    assert compiled.simulator.seed == 42
    assert compiled.simulator.seed == ref_compiled.simulator.seed
    assert sampler._next_compiled_seed() == ref._next_compiled_seed()

    # A failing compile after an earlier success must preserve the prior counter value.
    count_before = sampler._compile_count
    handler.skip_leaked_gates = False
    with pytest.raises(ValueError, match="skip"):
        sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert sampler._compile_count == count_before


@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "wrapped"])
def test_rejected_post_init_loss_oracle_rolls_back_compile_count(wrapped: bool) -> None:
    inner = MarginalDecoder(MarginalLeakageDemGenerator(loss_oracle=False))
    decoder = CallableDecoder(inner) if wrapped else inner
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True), decoder, batch_size=8, seed=42
    )
    inner.dem_gen.loss_oracle = True
    with pytest.raises(ValueError, match="leakage events"):
        sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert sampler._compile_count == 0


@pytest.mark.parametrize(
    "handler_factory",
    [
        lambda: _FlipTOCTOU(skip_leaked_gates=False),
        lambda: _FlipTOCTOURetract(skip_leaked_gates=True),
    ],
    ids=["false_to_true", "true_to_false"],
)
def test_toctou_skip_leaked_gates_mutation_during_compile_rejected(handler_factory) -> None:
    sampler = FlipsideSampler(handler_factory(), MarginalDecoder(), batch_size=8, seed=7)
    with pytest.raises(ValueError, match="skip"):
        sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert sampler._compile_count == 0


@pytest.mark.parametrize(
    "build_decoder",
    [
        lambda g: CallableDecoder(functools.partial(_CallableMarginalDecoder(g))),
        lambda g: functools.partial(_CallableMarginalDecoder(g)),
        lambda g: CallableDecoder(
            functools.partial(functools.partial(_CallableMarginalDecoder(g)))
        ),
        lambda g: CallableDecoder(
            functools.partial(_CallableWrapper(_CallableMarginalDecoder(g)))
        ),
    ],
    ids=["wrapped_partial", "bare_partial", "nested_partial", "partial_callable_wrapper"],
)
def test_partial_wrapped_marginal_decoder_guard_and_loss_oracle(build_decoder) -> None:
    decoder = build_decoder(MarginalLeakageDemGenerator(loss_oracle=False))
    default_sampler = FlipsideSampler(LeakageUint8Flip(), decoder, batch_size=8)
    with pytest.raises(ValueError, match="skip"):
        default_sampler.compiled_sampler_for_task(_LEAK_TASK)

    skip_sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True),
        build_decoder(MarginalLeakageDemGenerator(loss_oracle=False)),
        batch_size=8,
    )
    assert isinstance(skip_sampler.compiled_sampler_for_task(_LEAK_TASK), CompiledFlipsideSampler)

    for skip in (False, True):
        with pytest.raises(ValueError, match="leakage events"):
            FlipsideSampler(
                LeakageUint8Flip(skip_leaked_gates=skip),
                build_decoder(MarginalLeakageDemGenerator(loss_oracle=True)),
                batch_size=8,
            )


def test_cyclic_partial_wrapper_chain_does_not_hang() -> None:
    wrapper = _CallableWrapper(_noop)
    part = functools.partial(wrapper)
    wrapper.fn = part
    with _fail_instead_of_hanging():
        assert _needs_leakage_events(wrapper) is False
        _reject_skip_semantics_decoder(wrapper)
        mock_partial = MagicMock(spec=functools.partial)
        assert _needs_leakage_events(CallableDecoder(mock_partial)) is False
        _reject_skip_semantics_decoder(CallableDecoder(mock_partial))


def test_callable_decoder_missing_fn_terminates_cleanly() -> None:
    mock_decoder = MagicMock(spec=CallableDecoder, needs_leakage_events=False)
    assert _needs_leakage_events(mock_decoder) is False
    _reject_skip_semantics_decoder(mock_decoder)

    deleted = CallableDecoder(_noop)
    del deleted.fn
    assert _needs_leakage_events(deleted) is False
    _reject_skip_semantics_decoder(deleted)
    FlipsideSampler(LeakageUint8Flip(), deleted, batch_size=8)

    hybrid = _HybridMargCall(_noop)
    del hybrid.fn
    assert _needs_leakage_events(hybrid) is False
    with pytest.raises(ValueError, match="skip"):
        _reject_skip_semantics_decoder(hybrid)
