"""The lean paths of the uint8 leakage handler give the same seeded output as its general code.

`CompiledLeakageUint8Coset` runs the plain leakage instructions on lean paths: a leak line
`(p, U-->k)`, a return line `(1.0, k-->0)`, a readout without readout error, and the masks of
untagged gates and of `I[CCZ]`. Each lean path makes the random draws of the general code in the
same order. Setting `_lean_paths = False` on a compiled handler runs the general code, so
almost every test here runs a circuit twice with one seed and asks for identical measurement
records, detector flips and leakage states.

The general code and its lean twin, to be changed together:
  leak and return lines   `leakage_transition_1`, `sample_batched_group_transitions`
                          and `_lean_transition_1`
  readout                 `leakage_measurement` and `_lean_measurement`
  gate masks              `_filter_targets_1q_mask`, `_filter_targets_2q_mask` and the lean
                          branch of `handle_op`
  `I[CCZ]`                the two branches in `CompiledLeakageUint8Magic.handle_op`
"""

from __future__ import annotations

import collections
from typing import Any

import numpy as np
import pytest
import stim  # type: ignore[import-untyped]

import stimside.op_handlers.leakage_handlers.leakage_uint8_coset as coset_handler
from stimside import CosetsideSimulator, LeakageUint8Coset, LeakageUint8Magic, MagicsideSimulator
from stimside.op_handlers.leakage_handlers.leakage_parameters import (
    LeakageMeasurementParams,
    LeakageTransition1Params,
)

# A T gate on a leaked qubit warns once per run; these circuits have such gates on purpose.
pytestmark = pytest.mark.filterwarnings("ignore:Magic gate I:UserWarning")

_eq = np.testing.assert_array_equal
_LT1 = "I[LEAKAGE_TRANSITION_1:"
_MP = "M[LEAKAGE_PROJECTION_Z: (1.0, 2)]"

# A small check on six qubits with T and CCZ gates, leakage after every multi-qubit gate, returns
# after resets and leakage-aware readout. Without noise the three detectors are deterministic.
_MAGIC_LINES = (
    "R 0 1 2 3 4 5",
    f"{_LT1} (1.0, 2-->0)] 0 1 2 3 4 5",
    "H 0 1 2",
    "I[T] 0",
    "CX 0 3 1 4 2 5",
    f"{_LT1} (0.05, U-->2)] 0 3 1 4 2 5",
    "DEPOLARIZE2(0.01) 0 3 1 4 2 5",
    "I[CCZ] 0 1 2",
    f"{_LT1} (0.05, U-->2)] 0 1 2",
    "I[CCZ] 0 1 2",
    "CX 0 3 1 4 2 5",
    f"{_LT1} (0.05, U-->2)] 0 3 1 4 2 5",
    "I[T_DAG] 0",
    "X_ERROR(0.01) 3 4 5",
    f"{_MP} 3",
    "DETECTOR rec[-1]",
    f"{_MP} 4 5",
    "DETECTOR rec[-1]",
    "DETECTOR rec[-2]",
    "R 3 4 5",
    f"{_LT1} (1.0, 2-->0)] 3",
    f"{_LT1} (1.0, 2-->0)] 4 5",
    "H 3",
    "CZ 3 0 4 1",
    f"{_LT1} (0.05, U-->2)] 3 0 4 1",
    "H 0 1 2",
    f"{_MP} 0 1 2 3 4 5",
)

# Readouts whose outcome on a leaked qubit depends on its level, after a detector that fires in a
# good part of the shots, so that early stop parks them. Then a CCZ, tagged gates, repeated
# targets and readouts in three bases, all with shots parked. Qubits 3 to 5 stay in |0> without
# noise, so both detectors are deterministic.
_LEVELS = "LEAKAGE_PROJECTION_Z: (0.5, 2) (0.3, 3)"
_EARLY_LINES = (
    "R 0 1 2 3 4 5",
    "H 0 1 2",
    "CZ 0 1 1 2",
    "CX 3 4 4 5",
    f"{_LT1} (0.2, U-->2)] 0 1 3 4",
    f"{_LT1} (0.2, U-->3)] 1 2 4 5",
    "X_ERROR(0.2) 3",
    f"M[{_LEVELS}] 3",
    "DETECTOR rec[-1]",
    "I[CCZ] 0 1 2",
    f"{_LT1} (0.1, U-->2)] 0 1 2",
    "CZ[CONDITIONED_ON_PAIR: (U, U)] 0 1",
    "S[CONDITIONED_ON_SELF: U] 2",
    "Z_ERROR[CONDITIONED_ON_SELF: U](0.2) 0 1",
    "H 0 0",
    "X_ERROR(0.1) 4 4",
    f"M[{_LEVELS}] 1 !4",
    "MR[LEAKAGE_PROJECTION_Z: (0.9, 2) (0.4, 3)] 5",
    f"{_LT1} (1.0, 2-->0)] 5",
    f"{_LT1} (1.0, 3-->0)] 5",
    f"M[{_LEVELS}] 5",
    "DETECTOR rec[-1]",
    "MX[LEAKAGE_PROJECTION_Z: (0.6, 2) (0.2, 3)] 0",
    "MY[LEAKAGE_PROJECTION_Z: (0.7, 2) (0.1, 3)] 2",
    "MRY[LEAKAGE_PROJECTION_Z: (0.25, 2) (0.75, 3)] 1 3",
    f"{_LT1} (1.0, 2-->0)] 1 3",
    f"M[{_LEVELS}] 0 1 2 3 4 5",
)

# Instruction kinds that the circuit above lacks. Lines that are not plain run the general code
# in both runs; the test then checks that the lean paths around them leave the draws in step.
_OTHER_KINDS = {
    "levels_bases_repeats": _EARLY_LINES,
    "levels_readout_swap": (
        "R 0 1 2 3 4",
        "H 0 1 2 3 4",
        f"{_LT1} (0.05, U-->2)] 0 1 2 3 4",
        "CX 0 1 2 3",
        f"{_LT1} (0.05, U-->2)] 0 1 2 3",
        "DEPOLARIZE2(0.02) 0 1 2 3",
        "I[T] 0 2",
        "CZ 1 2 3 4",
        f"{_LT1} (0.05, U-->3)] 1 2",
        "X_ERROR(0.05) 0 1 2 3 4",
        "M[LEAKAGE_PROJECTION_Z: (1.0, 2) (0.5, 3)] 1 !3",
        "MR[LEAKAGE_PROJECTION_Z: (0.9, 2) (1.0, 3)] 4",
        f"{_LT1} (1.0, 2-->0)] 4",
        f"{_LT1} (1.0, 3-->0)] 4",
        "H 4",
        "S 0 1",
        "I[CCZ] 0 1 2",
        f"{_LT1} (0.05, U-->2)] 0 1 2",
        "MX[LEAKAGE_PROJECTION_Z: (1.0, 2) (1.0, 3)] 0",
        f"{_LT1} (0.3, 2-->U)] 1 2 3",
        f"{_LT1} (0.5, 3-->2)] 1 2",
        f"{_LT1} (0.05, U-->2)] 2 2",
        f"{_LT1} (0.5, 2-->U)] 3 3",
        "SWAP 1 2",
        "M[LEAKAGE_PROJECTION_Z: (1.0, 2) (1.0, 3)] 1 2 3 4",
    ),
    "feedback_correlated": (
        "R 0 1 2 3",
        "H 0 1 2",
        f"{_LT1} (0.1, U-->2)] 0 1 2 3",
        "CX 0 1 1 2 2 3",
        f"{_LT1} (0.1, U-->2)] 0 1 1 2 2 3",
        "E(0.1) X0 Z1",
        "ELSE_CORRELATED_ERROR(0.2) Y2 X3",
        f"{_MP} 3",
        "CX rec[-1] 0",
        "CZ rec[-1] 1",
        "R 3",
        f"{_LT1} (1.0, 2-->0)] 3",
        "H 3",
        "CZ 3 0",
        f"{_LT1} (0.2, U-->2) (0.1, 2-->U)] 0 3",
        "Z_ERROR(0.1) 0 1 2 3",
        "M[LEAKAGE_PROJECTION_Z: (0.8, 2)] 0 1 2 3",
    ),
    "noisy_readout": (
        "R 0 1 2",
        "H 0",
        "CX 0 1",
        f"{_LT1} (0.2, U-->2)] 0 1",
        "I[T] 1",
        "CX 1 2",
        f"{_LT1} (0.2, U-->2)] 1 2",
        "M[LEAKAGE_PROJECTION_Z: (0.05, 0) (0.9, 1) (0.85, 2)] 0",
        f"{_MP} 1 2",
        "DETECTOR rec[-1] rec[-2]",
    ),
}


def _c(*lines: str) -> stim.Circuit:
    return stim.Circuit("\n".join(lines))


def _clifford(lines: tuple[str, ...]) -> stim.Circuit:
    """The circuit with S for T and two CZ for each CCZ, so that Cosetside can run it."""
    out = []
    for ln in lines:
        if ln.startswith("I[T_DAG]"):
            out.append("S_DAG" + ln[len("I[T_DAG]"):])
        elif ln.startswith("I[T]"):
            out.append("S" + ln[len("I[T]"):])
        elif ln.startswith("I[CCZ]"):
            a, b, c = ln[len("I[CCZ]"):].split()
            out.append(f"CZ {a} {b} {b} {c}")
        else:
            out.append(ln)
    return _c(*out)


_Batch = tuple[np.ndarray, np.ndarray, np.ndarray, Any]


def _run(
    sim_cls: Any, handler_cls: Any, circuit: stim.Circuit, *, lean: bool, fast: bool = True,
    batch: int = 128, seed: int = 7, batches: int = 2, handler_kw: dict[str, Any] | None = None,
    fast_glue: bool = True, **sim_kw: Any,
) -> list[_Batch]:
    """Per batch: measurement records, detector flips, leakage states, and the event logs."""
    compiled = handler_cls(fast_leakage=fast, **(handler_kw or {})).compile_op_handler(
        circuit=circuit, batch_size=batch
    )
    assert compiled._lean_paths
    if not lean:
        compiled._lean_paths = False
    sim = sim_cls(circuit, compiled_op_handler=compiled, batch_size=batch, seed=seed, **sim_kw)
    if not fast_glue:
        sim._use_fast_glue = False
    out = []
    for i in range(batches):
        if i:
            sim.clear()
        sim.run()
        logs = None
        if sim_kw.get("record_leakage_events"):
            logs = (
                [np.asarray(r).tolist() for r in sim.get_unleaked_to_leaked_records()],
                [[tuple(event) for event in shot] for shot in sim.get_leakage_events()],
            )
        out.append((
            np.array(sim.get_final_measurement_records()),
            np.array(sim.get_detector_flips()),
            compiled._state.copy(),
            logs,
        ))
    return out


def _assert_lean_equals_general(
    sim_cls: Any, handler_cls: Any, circuit: stim.Circuit, **kw: Any
) -> list[_Batch]:
    lean = _run(sim_cls, handler_cls, circuit, lean=True, **kw)
    general = _run(sim_cls, handler_cls, circuit, lean=False, **kw)
    assert len(lean) == len(general)
    for (rec_l, det_l, st_l, logs_l), (rec_g, det_g, st_g, logs_g) in zip(lean, general):
        _eq(rec_l, rec_g)
        _eq(det_l, det_g)
        _eq(st_l, st_g)
        assert logs_l == logs_g
    return lean


def _magic_kw(early: bool, circuit: stim.Circuit) -> dict[str, Any]:
    kw: dict[str, Any] = {"_engine": "branches", "_probe": False}
    if early:
        kw["_postselected_detectors"] = list(range(circuit.num_detectors))
    return kw


@pytest.mark.parametrize("fast", [True, False])
@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("batch", [256, 1])
def test_branch_engine_same_shots(fast: bool, early: bool, batch: int) -> None:
    circuit = _c(*_MAGIC_LINES)
    out = _assert_lean_equals_general(
        MagicsideSimulator, LeakageUint8Magic, circuit, fast=fast, batch=batch, batches=3,
        **_magic_kw(early, circuit),
    )
    if batch > 1:
        # The comparison is not vacuous: some qubits are still leaked at the end of a batch.
        assert any(bool((st >= 2).any()) for _, _, st, _ in out)


@pytest.mark.parametrize("fast", [True, False])
@pytest.mark.parametrize("lockstep", [False, True])
def test_term_engine_same_shots(fast: bool, lockstep: bool) -> None:
    kw: dict[str, Any] = {"_engine": "terms"}
    if lockstep:
        kw["_lockstep"] = True
    _assert_lean_equals_general(
        MagicsideSimulator, LeakageUint8Magic, _c(*_MAGIC_LINES), fast=fast, batch=32, **kw
    )


@pytest.mark.parametrize("fast", [True, False])
@pytest.mark.parametrize("fast_glue", [True, False])
def test_cosetside_same_shots(fast: bool, fast_glue: bool) -> None:
    # With its fast glue Cosetside runs most untagged gates and noise before the handler sees
    # them; without it they all take the handler's masks.
    _assert_lean_equals_general(
        CosetsideSimulator, LeakageUint8Coset, _clifford(_MAGIC_LINES), fast=fast, batch=256,
        batches=3, fast_glue=fast_glue,
    )


@pytest.mark.parametrize("fast", [True, False])
@pytest.mark.parametrize("engine", ["branches", "terms"])
def test_early_stop_same_shots_when_readout_depends_on_the_level(engine: str, fast: bool) -> None:
    circuit = _c(*_EARLY_LINES)
    kw: dict[str, Any] = {"_engine": engine, "_postselected_detectors": [0, 1]}
    if engine == "branches":
        kw["_probe"] = False
    out = _assert_lean_equals_general(
        MagicsideSimulator, LeakageUint8Magic, circuit, fast=fast, batch=256, **kw
    )
    # Not vacuous: shots are parked at the first detector, others run on, and qubits at both
    # leaked levels reach the last readout.
    for _, detectors, state, _ in out:
        assert detectors[:, 0].any() and not detectors[:, 0].all()
        assert (state == 2).any() and (state == 3).any()


_ENGINES: dict[str, tuple[Any, Any, dict[str, Any]]] = {
    "branches": (MagicsideSimulator, LeakageUint8Magic, {"_engine": "branches", "_probe": False}),
    "terms": (MagicsideSimulator, LeakageUint8Magic, {"_engine": "terms"}),
    "coset": (CosetsideSimulator, LeakageUint8Coset, {}),
}
# Simulator and handler options under which the lean paths also run, or step aside.
_MODES: dict[str, tuple[tuple[str, ...], dict[str, Any]]] = {
    # Per-shot generators: leak lines and readouts take the general code, gate masks stay lean.
    "sync": (("terms", "coset"), {"sync_tableside_rng": True}),
    # The event logs compare the leakage states before and after a line, so they need the lean
    # code to change the handler's state array in place.
    "event_logs": (
        ("branches", "terms", "coset"),
        {"record_unleaked_to_leaked": True, "record_leakage_events": True},
    ),
    "gates_not_conditioned": (
        ("branches", "terms", "coset"),
        {"handler_kw": {"unconditional_condition_on_U": False}},
    ),
    "no_fast_glue": (("branches", "terms", "coset"), {"fast_glue": False}),
}


@pytest.mark.parametrize("fast", [True, False])
@pytest.mark.parametrize("mode", sorted(_MODES))
def test_other_modes_same_shots(mode: str, fast: bool) -> None:
    engines, mode_kw = _MODES[mode]
    for engine in engines:
        sim_cls, handler_cls, engine_kw = _ENGINES[engine]
        for lines in (_MAGIC_LINES, _EARLY_LINES):
            circuit = _clifford(lines) if engine == "coset" else _c(*lines)
            _assert_lean_equals_general(
                sim_cls, handler_cls, circuit, fast=fast, batch=64, **engine_kw, **mode_kw
            )


@pytest.mark.parametrize("name", sorted(_OTHER_KINDS))
@pytest.mark.parametrize("fast", [True, False])
def test_other_instruction_kinds_same_shots(name: str, fast: bool) -> None:
    lines = _OTHER_KINDS[name]
    circuit = _c(*lines)
    _assert_lean_equals_general(
        MagicsideSimulator, LeakageUint8Magic, circuit, fast=fast, batch=256,
        **_magic_kw(False, circuit),
    )
    _assert_lean_equals_general(
        MagicsideSimulator, LeakageUint8Magic, circuit, fast=fast, batch=32, _engine="terms"
    )
    _assert_lean_equals_general(
        CosetsideSimulator, LeakageUint8Coset, _clifford(lines), fast=fast, batch=256
    )


def _random_circuit(rng: np.random.Generator) -> stim.Circuit:
    """Four qubits; Clifford, T and CCZ gates; plain and other leak lines; readout and returns."""
    n = 4
    lines = [f"R {' '.join(map(str, range(n)))}"]
    for _ in range(int(rng.integers(14, 26))):
        q = int(rng.integers(n))
        a, b, c = (int(x) for x in rng.choice(n, size=3, replace=False))
        r = rng.random()
        if r < 0.12:
            lines.append(f"H {q}")
        elif r < 0.20:
            lines.append(f"S {q}")
        elif r < 0.40:
            lines.append(f"{'CX' if rng.random() < 0.5 else 'CZ'} {a} {b}")
            if rng.random() < 0.8:
                lines.append(f"{_LT1} ({rng.choice([0.05, 0.2])}, U-->2)] {a} {b}")
        elif r < 0.50:
            lines.append(f"I[{'T' if rng.random() < 0.5 else 'T_DAG'}] {q}")
        elif r < 0.58:
            lines.append(f"I[CCZ] {a} {b} {c}")
            if rng.random() < 0.5:
                lines.append(f"{_LT1} (0.1, U-->2)] {a} {b} {c}")
        elif r < 0.66:
            lines.append(f"DEPOLARIZE1(0.1) {q}")
        elif r < 0.74:
            # Twice in a row: Stim fuses the two lines into one instruction with a repeated target.
            lines.extend([f"{_LT1} (0.2, U-->2)] {q}"] * int(rng.integers(1, 3)))
        elif r < 0.80:
            lines.extend([f"{_LT1} (0.5, 2-->U)] {q}"] * int(rng.integers(1, 3)))
        else:
            lines.append(f"{_MP} {q}")
            if rng.random() < 0.7:
                lines.extend([f"R {q}", f"{_LT1} (1.0, 2-->0)] {q}"])
    lines.append(f"{_MP} {' '.join(map(str, range(n)))}")
    return _c(*lines)


@pytest.mark.parametrize("seed", range(12))
def test_random_circuits_same_shots(seed: int) -> None:
    circuit = _random_circuit(np.random.default_rng(1000 + seed))
    for fast in (True, False):
        _assert_lean_equals_general(
            MagicsideSimulator, LeakageUint8Magic, circuit, fast=fast, batch=128, seed=seed,
            **_magic_kw(False, circuit),
        )
    _assert_lean_equals_general(
        MagicsideSimulator, LeakageUint8Magic, circuit, batch=32, seed=seed, _engine="terms"
    )


@pytest.mark.slow
@pytest.mark.parametrize("seed", range(12, 72))
def test_random_circuits_same_shots_long(seed: int) -> None:
    test_random_circuits_same_shots(seed)


def test_lean_paths_are_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    # Without this, a lean path that never ran would pass every comparison above.
    calls: collections.Counter[str] = collections.Counter()

    def count(owner: Any, name: str, key: str) -> None:
        original = getattr(owner, name)

        def counting(*args: Any, **kw: Any) -> Any:
            calls[key] += 1
            return original(*args, **kw)

        monkeypatch.setattr(owner, name, counting)

    handler = coset_handler.CompiledLeakageUint8Coset
    count(coset_handler, "sample_batched_group_transitions", "general leak line")
    count(coset_handler, "unpack_leakage_measurement_targets", "general readout")
    count(handler, "_filter_targets_1q_mask", "general mask 1")
    count(handler, "_filter_targets_2q_mask", "general mask 2")
    count(handler, "_lean_transition_1", "lean leak or return line")
    count(handler, "_lean_measurement", "lean readout")
    general = ("general leak line", "general readout", "general mask 1", "general mask 2")
    lean = ("lean leak or return line", "lean readout")
    circuit = _c(*_MAGIC_LINES)
    # Without fast leakage, because with it a one-qubit gate needs no mask. The lean masks and
    # the lean `I[CCZ]` are branches inside `handle_op`: they run whenever `_lean_paths` is set,
    # which `_run` asserts, and the general mask functions are then never called.
    kw: dict[str, Any] = {"fast": False, "batch": 256, **_magic_kw(False, circuit)}
    _run(MagicsideSimulator, LeakageUint8Magic, circuit, lean=True, **kw)
    assert all(calls[key] > 0 for key in lean), calls
    assert not any(calls[key] for key in general), calls
    calls.clear()
    _run(MagicsideSimulator, LeakageUint8Magic, circuit, lean=False, **kw)
    assert all(calls[key] > 0 for key in general), calls
    assert not any(calls[key] for key in lean), calls


class _StubSimulator:
    """What `leakage_transition_1` asks of a simulator; it logs the calls that act on qubits."""

    def __init__(self, batch: int, alive: np.ndarray | None) -> None:
        self.batch_size, self.seed = batch, None
        self.np_rng = np.random.default_rng(5)
        self._alive = alive
        self.log: list[Any] = []

    def sync_rngs(self) -> None:
        return None

    def _next_step_meta(self, op: stim.CircuitInstruction) -> None:
        self.log.append("step")

    def do_unmatched_noisy_reset_z(self, zero: np.ndarray, one: np.ndarray, **kw: Any) -> None:
        self.log.append(("reset", zero.tolist(), one.tolist(), sorted(kw.items())))


@pytest.mark.parametrize("fast", [True, False])
@pytest.mark.parametrize("batch,parked", [(1, "none"), (6, "none"), (6, "some"), (6, "all")])
def test_leak_and_return_lines_on_a_stub_simulator(batch: int, parked: str, fast: bool) -> None:
    # Drives the handler directly, for what a simulator run does not reach: one unseeded shot per
    # batch (a seeded one takes the general code in both runs), a batch whose shots are all
    # parked, and leak probabilities of 0 and within rounding of 1.
    circuit = _c(
        "R 0 1 2 3",
        f"{_LT1} (0.5, U-->2)] 3 0 1",
        f"{_LT1} (0.0, U-->3)] 0 1",
        f"{_LT1} (0.9999999999999, U-->3)] 2",
        f"{_LT1} (0.5, U-->3)] 1 0",
        f"{_LT1} (1.0, 3-->0)] 0 1 2 3",
        f"{_LT1} (1.0, U-->2)] 1",
        f"{_LT1} (0.5, U-->2)] 0 2 3",
        f"{_LT1} (1.0, 2-->0)] 3 1",
    )
    alive = {
        "none": None, "some": np.arange(batch) % 2 == 0, "all": np.zeros(batch, dtype=np.bool_),
    }[parked]
    runs = []
    for lean in (True, False):
        compiled = LeakageUint8Coset(fast_leakage=fast).compile_op_handler(
            circuit=circuit, batch_size=batch
        )
        compiled._lean_paths = lean
        sim: Any = _StubSimulator(batch, alive)
        states = []
        for _ in range(4):
            for op in circuit:
                params = compiled.ops_to_params.get(op)
                if params is not None:
                    assert isinstance(params, LeakageTransition1Params)
                    assert (compiled._lean_t1_plan(op, params) is not None) or not lean
                    compiled.leakage_transition_1(op, sim, params)
                    states.append(compiled._state.copy())
        runs.append((states, sim.log, sim.np_rng.bit_generator.state))
    (states_l, log_l, rng_l), (states_g, log_g, rng_g) = runs
    _eq(np.array(states_l), np.array(states_g))
    assert log_l == log_g
    assert rng_l == rng_g
    assert bool(np.array(states_l).any()) == (parked != "all")


def test_plan_follows_the_parameters_of_each_fused_line() -> None:
    # For a fused line that repeats a target, the handler calls itself with an untagged copy of
    # the instruction and the line's parameters. Here two such lines give the same untagged copy
    # `I 0` with different parameters: a certain leak, then a certain return. A plan cached on
    # the instruction alone would apply the leak twice and leave the qubit leaked.
    circuit = _c(
        "R 0 1",
        f"{_LT1} (1.0, U-->2)] 0 0",
        "R 0",
        f"{_LT1} (1.0, 2-->0)] 0 0",
        f"{_MP} 0 1",
    )
    for sim_cls, handler_cls, kw in (
        (MagicsideSimulator, LeakageUint8Magic, {"_engine": "branches", "_probe": False}),
        (CosetsideSimulator, LeakageUint8Coset, {}),
    ):
        out = _assert_lean_equals_general(sim_cls, handler_cls, circuit, batch=16, **kw)
        for records, _, state, _ in out:
            assert not records.any()
            assert not state.any()


@pytest.mark.parametrize("tag,targets,expected", [
    ("(0.1, U-->2)", "0 1", (False, [0, 1], 0.1, 2)),
    ("(0.1, U-->3)", "2 0", (False, [0, 2], 0.1, 3)),
    ("(1.0, 2-->0)", "1", (True, [1], 1.0, 2)),
    ("(0.5, 2-->0)", "1", None),            # a return that is not certain
    ("(0.5, 2-->U)", "1", None),            # comes back depolarized
    ("(0.1, U-->1)", "1", None),            # not a leaked level
    ("(0.1, U-->2) (0.1, U-->3)", "1", None),   # two outcomes
    ("(0.1, U-->2) (1.0, 2-->0)", "1", None),   # two input states
    ("(0.1, U-->2)", "1 1", None),          # a repeated target
])
def test_which_lines_are_plain(tag: str, targets: str, expected: Any) -> None:
    circuit = _c("R 0 1 2", f"{_LT1} {tag}] {targets}", "M 0 1 2")
    compiled = LeakageUint8Coset().compile_op_handler(circuit=circuit, batch_size=4)
    op = circuit[1]
    params = compiled.ops_to_params[op]
    assert isinstance(params, LeakageTransition1Params)
    plan = compiled._lean_t1_plan(op, params)
    if expected is None:
        assert plan is None
    else:
        assert plan is not None
        assert (plan.is_return, plan.targets.tolist(), plan.p, plan.level) == expected


@pytest.mark.parametrize("line,expected", [
    ("M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0 1", ([0, 1], (False, False), "Z", {2: 1.0, 3: 0.0})),
    ("MX[LEAKAGE_PROJECTION_Z: (0.5, 2) (0.3, 3)] 2 !0",
     ([2, 0], (False, True), "X", {2: 0.5, 3: 0.3, 4: 0.0})),
    ("MRY[LEAKAGE_PROJECTION_Z: (0.25, 3)] 1", ([1], (False,), "Y", {2: 0.0, 3: 0.25})),
    ("M[LEAKAGE_PROJECTION_Z: (0.05, 0) (0.9, 1) (0.85, 2)] 0", None),  # readout error
    ("M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0 0", None),                   # a repeated target
])
def test_which_readouts_are_plain(line: str, expected: Any) -> None:
    circuit = _c("R 0 1 2", line)
    compiled = LeakageUint8Coset().compile_op_handler(circuit=circuit, batch_size=4)
    op = circuit[1]
    params = compiled.ops_to_params[op]
    assert isinstance(params, LeakageMeasurementParams)
    plan = compiled._lean_meas_plan(op, params)
    if expected is None:
        assert plan is None
    else:
        assert plan is not None
        targets, inverted, basis, read1 = expected
        assert (plan.targets.tolist(), plan.inverted, plan.basis) == (targets, inverted, basis)
        assert {level: float(plan.prob_read1[level]) for level in read1} == read1
