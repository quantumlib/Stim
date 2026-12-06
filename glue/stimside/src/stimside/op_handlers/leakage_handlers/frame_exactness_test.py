"""Tests for the skip-gate frame-exactness certificate (``frame_exactness.py``)."""

from __future__ import annotations

import dataclasses
import functools
import importlib.util
import inspect
import sys
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest
import stim  # type: ignore[import-untyped]

from stimside.op_handlers.leakage_handlers import frame_exactness
from stimside.op_handlers.leakage_handlers.frame_exactness import (
    MAX_REPORTED,
    FrameExactnessError,
    FrameExactnessReport,
    Violation,
    check_frame_exact,
    classify_1q,
    classify_2q,
    gate_table,
    is_pure_u_condition,
    parse_leakage_tag_skip,
)
from stimside.op_handlers.leakage_handlers.leakage_parameters import (
    LeakageConditioningParams,
    LeakageControlledErrorParams,
    LeakageMeasurementParams,
    LeakageSwapParams,
    LeakageTransition1Params,
    LeakageTransition2Params,
    LeakageTransitionZParams,
)
from stimside.op_handlers.leakage_handlers.tag_registry import (
    check_tag_qubits,
    parse_leakage_tag,
)
from stimside.util.circuit import unroll_circuit

_H_CLASS = ("H", "SQRT_Y", "SQRT_Y_DAG", "H_NXZ")
_PAULIS = ("X", "Y", "Z")
_EQ2 = ("CX", "XCZ", "SWAP", "CXSWAP", "SWAPCX")
_NEQ2 = ("CZ", "XCX")
_MEAS = ("M", "MX", "R", "RX", "MR", "MRX")

_INERT_LINES = (
    "X_ERROR(0.01) 0",
    "DEPOLARIZE2(0.01) 0 1",
    "I[LEAKAGE_TRANSITION_1: (0.1, U-->2) (0.3, 2-->U) (0.2, 2-->0) (0.1, 0-->1)] 0 1",
    "II_ERROR[LEAKAGE_TRANSITION_2: (0.01, U_U-->2_D)](0) 0 1",
    "Z[CONDITIONED_ON_OTHER: 2 : 1] 0",
    "TICK",
    "MPAD 1",
    "X_ERROR[CONDITIONED_ON_SELF: 0](0.1) 1",
)

_EXPECTED_GATE_TABLE: dict[str, str] = {
    "C_NXYZ": "reject",
    "C_NZYX": "reject",
    "C_XNYZ": "reject",
    "C_XYNZ": "reject",
    "C_XYZ": "reject",
    "C_ZNYX": "reject",
    "C_ZYNX": "reject",
    "C_ZYX": "reject",
    "CX": "equal labels",
    "CXSWAP": "equal labels",
    "CY": "reject",
    "CZ": "unequal labels",
    "CZSWAP": "reject",
    "H": "Hadamard class",
    "H_NXY": "reject",
    "H_NXZ": "Hadamard class, frame twist XZ",
    "H_NYZ": "reject",
    "H_XY": "reject",
    "H_YZ": "reject",
    "I": "Pauli",
    "II": "no constraint",
    "ISWAP": "reject",
    "ISWAP_DAG": "reject",
    "S": "reject",
    "S_DAG": "reject",
    "SPP": "reject",
    "SPP_DAG": "reject",
    "SQRT_X": "reject",
    "SQRT_XX": "reject",
    "SQRT_XX_DAG": "reject",
    "SQRT_X_DAG": "reject",
    "SQRT_Y": "Hadamard class, frame twist X",
    "SQRT_YY": "reject",
    "SQRT_YY_DAG": "reject",
    "SQRT_Y_DAG": "Hadamard class, frame twist Z",
    "SQRT_ZZ": "reject",
    "SQRT_ZZ_DAG": "reject",
    "SWAP": "equal labels",
    "SWAPCX": "equal labels",
    "X": "Pauli, frame twist X",
    "XCX": "unequal labels",
    "XCY": "reject",
    "XCZ": "equal labels",
    "Y": "Pauli, frame twist XZ",
    "YCX": "reject",
    "YCY": "reject",
    "YCZ": "reject",
    "Z": "Pauli, frame twist Z",
}

_KITCHEN_SINK = stim.Circuit(
    """
    R 0 1 2 3
    RX 4
    H 0
    SQRT_Y[CONDITIONED_ON_SELF: U] 1
    CX 0 2
    XCZ 2 0
    CZ[CONDITIONED_ON_PAIR: (U, U)] 2 3
    XCX 1 4
    SWAP[LEAKAGE_SWAP] 0 3
    X_ERROR(0.1) 0
    DEPOLARIZE2(0.01) 0 1
    X_ERROR[CONDITIONED_ON_OTHER: 2 : 1](0.1) 0
    Z[CONDITIONED_ON_SELF: 1] 0
    I[LEAKAGE_TRANSITION_1: (0.1, U-->2) (0.5, 2-->U)] 0 1
    II_ERROR[LEAKAGE_TRANSITION_2: (0.01, U_U-->2_D)](0) 0 1
    II[LEAKAGE_CONTROLLED_ERROR: (0.5, 2-->X) (0.25, 3-->Z)] 0 1
    I[LEAKAGE_TRANSITION_1: (0.1, 0-->2) (0.2, 2-->1)] 3
    R 3
    I[LEAKAGE_DETECTOR: 0] 2
    DEPOLARIZE2[CONDITIONED_ON_PAIR: (0, U) (2, 1)](0.1) 0 1
    MX[LEAKAGE_PROJECTION_Z: (1.0, 2)] 4
    RX 4
    M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0
    MPAD 0
    MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 1] 0
    CX rec[-1] 1
    CY rec[-1] 2
    HERALDED_ERASE(0.01) 2
    E(0.01) X0 Z1
    ELSE_CORRELATED_ERROR(0.01) X2
    MX 4
    MR 1 2 3
    REPEAT 3 {
        H[some unrelated tag] 1
        CX 1 2
        H 1
        MR 2
    }
    DETECTOR rec[-1]
    OBSERVABLE_INCLUDE(0) rec[-2]
    """
)

_XZZX_CHECK = stim.Circuit(
    """
    R 0 1 2 3 4
    H 4
    CX 4 0
    CZ 4 1
    CZ 4 2
    CX 4 3
    H 4
    MR 4
    H 4
    CX 4 0
    CZ 4 1
    CZ 4 2
    CX 4 3
    H 4
    M 4
    DETECTOR rec[-1] rec[-2]
    """
)

_INLINE_REJECTS: list[tuple[str, str, str]] = [
    ("triangle of CZ", "H 0 1 2\nCZ 0 1 1 2 0 2\nM 0 1 2", "LABEL_CONFLICT"),
    ("CX and CZ on the same pair", "CX 0 1\nCZ 0 1", "LABEL_CONFLICT"),
    ("one H between two CX", "CX 0 1\nH 1\nCX 0 1", "LABEL_CONFLICT"),
    ("untagged SWAP of unequal labels", "CZ 0 1\nSWAP 0 1", "LABEL_CONFLICT"),
    ("S gate", "H 0\nS 0\nH 0\nM 0", "NON_CSS_GATE"),
    ("SQRT_X", "SQRT_X 0", "NON_CSS_GATE"),
    ("CY", "CY 0 1", "NON_CSS_GATE"),
    ("ISWAP", "ISWAP 0 1", "NON_CSS_GATE"),
    ("CZSWAP", "CZSWAP 0 1", "NON_CSS_GATE"),
    ("SPP", "SPP X0*Z1", "NON_CSS_GATE"),
    ("MY", "MY 0", "Y_BASIS"),
    ("RY", "RY 0", "Y_BASIS"),
    ("MPP", "MPP X0*X1", "PRODUCT_MEASUREMENT"),
    ("MZZ", "MZZ 0 1", "PRODUCT_MEASUREMENT"),
    (
        "H conditioned on another qubit",
        "H[CONDITIONED_ON_OTHER: 2 : 1] 0",
        "CONDITIONAL_CLIFFORD",
    ),
    ("H applied only when |1>", "H[CONDITIONED_ON_SELF: 1] 0", "CONDITIONAL_CLIFFORD"),
    (
        "CZ applied to a leaked partner",
        "CZ[CONDITIONED_ON_PAIR: (U, U) (U, 2)] 0 1",
        "CONDITIONAL_CLIFFORD",
    ),
    ("magic gate", "I[T] 0", "NON_CLIFFORD"),
    ("Clifford fault tag", "I[CLIFFORD_FAULT: (0.1, S)] 0", "NON_CLIFFORD"),
    ("MY with a flag tag", "MY[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0", "Y_BASIS"),
    ("SQRT_Y applied only when leaked", "SQRT_Y[CONDITIONED_ON_SELF: 2] 0", "CONDITIONAL_CLIFFORD"),
    ("Pauli observable", "OBSERVABLE_INCLUDE(0) X0", "PAULI_OBSERVABLE"),
]


@functools.cache
def _load_repo_module(rel_path: str) -> ModuleType:
    """Load a helper module under the repo root without mutating sys.path or writing .pyc."""
    parents = Path(__file__).resolve().parents
    if len(parents) <= 4:
        pytest.skip(f"{rel_path} not available in installed package layout")
    path = parents[4] / rel_path
    if not path.is_file():
        pytest.skip(f"{rel_path} not present at {path} (expected in wheel-only installs)")
    mod_name = f"_stimside_test_{path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    old_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = old_dont_write
    return mod


def _cz_form(circuit: stim.Circuit) -> stim.Circuit:
    out = stim.Circuit()
    for inst in circuit.flattened():
        if inst.name == "CX":
            ts = inst.targets_copy()
            out.append("H", ts[1::2])
            out.append("CZ", ts)
            out.append("H", ts[1::2])
        else:
            out.append(inst)
    return out


def _assert_plain_value_error(circuit_text: str, match: str | None = None) -> None:
    """Assert ``check_frame_exact`` raises plain ``ValueError``, NOT ``FrameExactnessError``."""
    with pytest.raises(ValueError, match=match) as exc_info:
        check_frame_exact(stim.Circuit(circuit_text))
    assert not isinstance(exc_info.value, FrameExactnessError)


# ---------------------------------------------------------------- public API & T0 / gates
def test_public_api_exports_and_signature() -> None:
    expected_exports = {
        "MAX_REPORTED",
        "FrameExactnessError",
        "FrameExactnessReport",
        "Violation",
        "check_frame_exact",
        "classify_1q",
        "classify_2q",
        "gate_table",
        "is_pure_u_condition",
        "parse_leakage_tag_skip",
    }
    assert set(frame_exactness.__all__) == expected_exports
    assert MAX_REPORTED == 20
    assert issubclass(FrameExactnessError, ValueError)

    sig = inspect.signature(check_frame_exact)
    assert list(sig.parameters) == ["circuit"]
    with pytest.raises(TypeError):
        check_frame_exact(_XZZX_CHECK, unconditional_condition_on_U=False)  # type: ignore[call-arg]


def test_t0_1q_twists() -> None:
    """Every accepted 1Q gate equals H^k followed by its reported Pauli twist."""
    accepted: list[str] = []
    for name, gd in stim.gate_data().items():
        if not (gd.is_unitary and gd.is_single_qubit_gate):
            continue
        cls = classify_1q(name)
        if cls is None:
            continue
        ref = stim.Circuit()
        ref.append("I", [0])
        if cls[0] == "H":
            ref.append("H", [0])
        for pauli in cls[1]:
            ref.append(pauli, [0])
        assert stim.Tableau.from_named_gate(name) == ref.to_tableau(), name
        accepted.append(name)
    assert sorted(accepted) == [
        "H",
        "H_NXZ",
        "I",
        "SQRT_Y",
        "SQRT_Y_DAG",
        "X",
        "Y",
        "Z",
    ]


def test_gate_table_pinned_48_unitaries() -> None:
    table = gate_table()
    assert len(table) == 48
    assert table == _EXPECTED_GATE_TABLE
    unitaries = {name for name, gd in stim.gate_data().items() if gd.is_unitary}
    assert set(table) == unitaries

    # Verify a fresh dict is returned on every call so caller mutation cannot poison state.
    table["CX"] = "mutated"
    assert gate_table()["CX"] == "equal labels"


def test_stim_gate_data_81_gate_partition() -> None:
    unitaries = set(gate_table())
    annotations = {"DETECTOR", "MPAD", "QUBIT_COORDS", "SHIFT_COORDS", "TICK"}
    observable = {"OBSERVABLE_INCLUDE"}
    repeat = {"REPEAT"}
    heralded = {"HERALDED_ERASE", "HERALDED_PAULI_CHANNEL_1"}
    css_meas_reset = {"M", "MR", "MRX", "MX", "R", "RX"}
    y_basis = {"MRY", "MY", "RY"}
    product_meas = {"MPP", "MXX", "MYY", "MZZ"}
    noisy = {
        "DEPOLARIZE1",
        "DEPOLARIZE2",
        "E",
        "ELSE_CORRELATED_ERROR",
        "II_ERROR",
        "I_ERROR",
        "PAULI_CHANNEL_1",
        "PAULI_CHANNEL_2",
        "X_ERROR",
        "Y_ERROR",
        "Z_ERROR",
    }
    groups = [
        unitaries,
        annotations,
        observable,
        repeat,
        heralded,
        css_meas_reset,
        y_basis,
        product_meas,
        noisy,
    ]
    total = sum(len(g) for g in groups)
    union = set().union(*groups)
    assert total == len(union) == 81
    assert union == set(stim.gate_data())


def test_classify_1q_canonical_aliases_and_arity() -> None:
    expected_accepted = {
        "I": ("I", ""),
        "X": ("I", "X"),
        "Y": ("I", "XZ"),
        "Z": ("I", "Z"),
        "H": ("H", ""),
        "SQRT_Y": ("H", "X"),
        "SQRT_Y_DAG": ("H", "Z"),
        "H_NXZ": ("H", "XZ"),
    }
    for name, gd in stim.gate_data().items():
        if gd.is_unitary and gd.is_single_qubit_gate:
            assert classify_1q(name) == expected_accepted.get(name), name

    assert classify_1q("H_XZ") == ("H", "")
    assert classify_1q("SQRT_Z") is None
    assert classify_1q("SQRT_Z_DAG") is None

    for two_q in ("CX", "CNOT", "CZ", "II", "SWAP"):
        with pytest.raises(ValueError, match="single-qubit gate"):
            classify_1q(two_q)
    with pytest.raises(IndexError):
        classify_1q("M")
    with pytest.raises(IndexError):
        classify_1q("NOT_A_GATE")


def test_classify_2q_canonical_aliases_and_arity() -> None:
    expected_accepted = {
        "II": "ANY",
        "CX": "EQ",
        "CXSWAP": "EQ",
        "SWAP": "EQ",
        "SWAPCX": "EQ",
        "XCZ": "EQ",
        "CZ": "NEQ",
        "XCX": "NEQ",
    }
    for name, gd in stim.gate_data().items():
        if gd.is_unitary and gd.is_two_qubit_gate:
            assert classify_2q(name) == expected_accepted.get(name), name

    assert classify_2q("CNOT") == "EQ"
    assert classify_2q("ZCX") == "EQ"
    assert classify_2q("ZCZ") == "NEQ"
    assert classify_2q("ZCY") is None
    assert classify_2q("SWAPCZ") is None

    for one_q in ("H", "H_XZ", "I", "X", "S"):
        with pytest.raises(ValueError, match="two-qubit gate"):
            classify_2q(one_q)
    with pytest.raises(IndexError):
        classify_2q("M")


# ---------------------------------------------------------------------------- T1 accepts
def test_t1_accepts_inline_circuits() -> None:
    ks = check_frame_exact(_KITCHEN_SINK)
    assert ks.ok
    assert ks.violations == []
    assert ks.num_violations == 0
    assert (ks.num_instructions, ks.num_targets, ks.num_segments, ks.num_constraints) == (
        46,
        67,
        16,
        7,
    )
    ks.raise_if_failed()

    # Check tag-qubit ranges on KITCHEN_SINK via check_tag_qubits too.
    parsed_ks = {}
    for op in unroll_circuit(_KITCHEN_SINK):
        if op.tag:
            p = parse_leakage_tag_skip(op)
            if p is not None:
                parsed_ks[op] = p
    check_tag_qubits(parsed_ks, _KITCHEN_SINK.num_qubits)

    xzzx = check_frame_exact(_XZZX_CHECK)
    assert xzzx.ok
    assert (xzzx.num_instructions, xzzx.num_targets, xzzx.num_segments, xzzx.num_constraints) == (
        14,
        29,
        7,
        8,
    )
    xzzx.raise_if_failed()


@pytest.mark.parametrize(
    "task",
    [
        "surface_code:rotated_memory_z",
        "surface_code:rotated_memory_x",
        "surface_code:unrotated_memory_z",
        "surface_code:unrotated_memory_x",
        "repetition_code:memory",
    ],
)
@pytest.mark.parametrize("distance", [3, 5])
@pytest.mark.parametrize("form", ["cx", "cz"])
def test_t1_accepts_stim_generated_memories(task: str, distance: int, form: str) -> None:
    circuit = stim.Circuit.generated(
        task,
        distance=distance,
        rounds=distance,
        after_clifford_depolarization=1e-3,
        before_measure_flip_probability=1e-3,
        after_reset_flip_probability=1e-3,
        before_round_data_depolarization=1e-3,
    )
    if form == "cz":
        circuit = _cz_form(circuit)
    rep = check_frame_exact(circuit)
    assert rep.ok, [str(v) for v in rep.violations]


@pytest.mark.parametrize(
    ("distance", "expected_counts"),
    [
        (3, (159, 922, 74, 72)),
        (5, (361, 4698, 314, 400)),
        (7, (699, 13354, 818, 1176)),
    ],
)
def test_t1_accepts_benchmark_surface_codes(
    distance: int, expected_counts: tuple[int, int, int, int]
) -> None:
    bench_mod = _load_repo_module("benchmarks/_circuits.py")
    circuit = bench_mod.build_leakage_surface_code(distance, distance, 0.002, 0.004)
    rep = check_frame_exact(circuit)
    assert rep.ok, [str(v) for v in rep.violations]
    assert (
        rep.num_instructions,
        rep.num_targets,
        rep.num_segments,
        rep.num_constraints,
    ) == expected_counts


@pytest.mark.parametrize("kind", ["static", "moonwalking"])
@pytest.mark.parametrize("ec_sched", [4, 8])
@pytest.mark.parametrize("distance", [3, 5, 7])
def test_t1_accepts_paper_circuits(kind: str, ec_sched: int, distance: int) -> None:
    paper_mod = _load_repo_module("examples/paper_circuits.py")
    circuit = paper_mod.paper_circuit(kind, distance, 3 * distance + 1, 2e-4, 1e-2, ec_sched)
    rep = check_frame_exact(circuit)
    assert rep.ok, [str(v) for v in rep.violations]


# ---------------------------------------------------------------------------- T1 rejects
@pytest.mark.parametrize(
    ("name", "circuit_text", "expected_code"),
    _INLINE_REJECTS,
    ids=[row[0] for row in _INLINE_REJECTS],
)
def test_t1_rejects_ported(name: str, circuit_text: str, expected_code: str) -> None:
    rep = check_frame_exact(stim.Circuit(circuit_text))
    assert not rep.ok, name
    assert rep.num_violations >= 1
    assert rep.violations[0].code == expected_code, (name, [str(v) for v in rep.violations])


def test_t1_rejects_color_code_memory_xyz() -> None:
    circuit = stim.Circuit.generated("color_code:memory_xyz", distance=3, rounds=2)
    rep = check_frame_exact(circuit)
    assert not rep.ok
    assert rep.num_violations == 3
    assert rep.violations[0].code == "NON_CSS_GATE"
    assert rep.violations[0].index == 12
    assert {v.code for v in rep.violations} == {"NON_CSS_GATE", "Y_BASIS"}


def test_known_false_alarm_cz_triangle_on_zero_state() -> None:
    circuit = stim.Circuit("R 0 1 2\nCZ 0 1 1 2 0 2\nM 0 1 2")
    assert not circuit.reference_sample().any()
    rep = check_frame_exact(circuit)
    assert not rep.ok
    assert rep.violations[0].code == "LABEL_CONFLICT"


# ---------------------------------------------------- error formatting & MAX_REPORTED
def test_violation_frozen_and_format() -> None:
    v = Violation(3, "NON_CSS_GATE", "S 0", "single-qubit Clifford that maps X or Z to Y")
    assert str(v) == (
        "[NON_CSS_GATE] instruction #3 `S 0`: single-qubit Clifford that maps X or Z to Y"
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        v.code = "OTHER"  # type: ignore[misc]


def test_error_message_verbatim_single_violation() -> None:
    rep = check_frame_exact(stim.Circuit("H 0\nS 0\nM 0"))
    with pytest.raises(FrameExactnessError) as exc_info:
        rep.raise_if_failed()
    expected = (
        "LeakageUint8Flip(skip_leaked_gates=True) cannot run this circuit: Pauli frames "
        "alone are not certified to sample it exactly when leaked qubits skip gates.\n"
        "[NON_CSS_GATE] instruction #1 `S 0`: single-qubit Clifford that maps X or Z to Y\n"
        "Use TablesideSimulator or CosetsideSimulator "
        "(LeakageUint8Tableau / LeakageUint8Coset), which implement the same skip-gate rules "
        "for any Clifford circuit, or LeakageUint8Flip() without skip_leaked_gates, which "
        "has different leakage rules (a leaked qubit is depolarized and gates still act on "
        "it)."
    )
    msg = str(exc_info.value)
    assert msg == expected
    assert isinstance(exc_info.value, ValueError)
    assert "... and" not in msg


def test_max_reported_boundary_and_truncation() -> None:
    rep20 = check_frame_exact(stim.Circuit("REPEAT 20 {\nS 0\n}"))
    assert not rep20.ok
    assert rep20.num_violations == 20
    assert len(rep20.violations) == 20
    with pytest.raises(FrameExactnessError) as exc20:
        rep20.raise_if_failed()
    assert "... and" not in str(exc20.value)

    rep21 = check_frame_exact(stim.Circuit("REPEAT 21 {\nS 0\n}"))
    assert rep21.num_violations == 21
    assert len(rep21.violations) == MAX_REPORTED
    with pytest.raises(FrameExactnessError) as exc21:
        rep21.raise_if_failed()
    assert "\n... and 1 more\n" in str(exc21.value)

    rep25_rep = check_frame_exact(stim.Circuit("REPEAT 25 {\nS 0\n}"))
    assert rep25_rep.num_violations == 25
    assert len(rep25_rep.violations) == MAX_REPORTED
    assert [v.index for v in rep25_rep.violations] == list(range(20))
    with pytest.raises(FrameExactnessError) as exc25:
        rep25_rep.raise_if_failed()
    assert "\n... and 5 more\n" in str(exc25.value)

    rep25_tick = check_frame_exact(stim.Circuit("S 0\nTICK\n" * 25))
    assert rep25_tick.num_violations == 25
    assert len(rep25_tick.violations) == MAX_REPORTED
    assert [v.index for v in rep25_tick.violations] == list(range(0, 40, 2))
    with pytest.raises(FrameExactnessError) as exc25_tick:
        rep25_tick.raise_if_failed()
    assert "\n... and 5 more\n" in str(exc25_tick.value)


def test_long_instruction_text_truncation_boundaries() -> None:
    """Verify 90-char truncation boundary (<90 kept verbatim; >=90 truncated to 87 + '...')."""
    c_89 = stim.Circuit()
    c_89.append("S", [0], tag="a" * 84)
    assert len(str(c_89[0])) == 89

    c_90 = stim.Circuit()
    c_90.append("S", [0], tag="a" * 85)
    assert len(str(c_90[0])) == 90

    c_91 = stim.Circuit()
    c_91.append("S", [0], tag="a" * 86)
    assert len(str(c_91[0])) == 91

    c_long = stim.Circuit("S " + " ".join(str(i) for i in range(40)))
    assert len(str(c_long[0])) == 111

    v89 = check_frame_exact(c_89).violations[0]
    assert v89.instruction == str(c_89[0])
    assert len(v89.instruction) == 89
    assert not v89.instruction.endswith("...")

    for circuit in (c_90, c_91, c_long):
        raw = str(circuit[0])
        v = check_frame_exact(circuit).violations[0]
        assert len(v.instruction) == 90
        assert v.instruction == raw[:87] + "..."


def test_multiple_label_conflicts_in_single_instruction_not_short_circuited() -> None:
    rep = check_frame_exact(stim.Circuit("CZ 0 1 1 2 0 2 3 4 4 5 3 5"))
    assert not rep.ok
    assert rep.num_constraints == 6
    assert rep.num_violations == 2
    assert [v.code for v in rep.violations] == ["LABEL_CONFLICT", "LABEL_CONFLICT"]
    assert "0,2" in rep.violations[0].message
    assert "3,5" in rep.violations[1].message


# --------------------------------------------------------------- edge-case accepts/rejects
def test_empty_circuit_and_ii_segment_count() -> None:
    empty = check_frame_exact(stim.Circuit())
    assert empty == FrameExactnessReport(
        ok=True,
        violations=[],
        num_violations=0,
        num_instructions=0,
        num_targets=0,
        num_segments=0,
        num_constraints=0,
    )

    ii = check_frame_exact(stim.Circuit("II 0 1"))
    assert ii.ok
    assert (ii.num_instructions, ii.num_targets, ii.num_segments, ii.num_constraints) == (
        1,
        2,
        2,
        0,
    )


def test_nested_repeat_unrolling_indices() -> None:
    circuit = stim.Circuit("REPEAT 2 {\nREPEAT 3 {\nCX 0 1\nH 1\n}\n}")
    rep = check_frame_exact(circuit)
    assert not rep.ok
    assert rep.num_instructions == 12
    assert rep.violations[0].code == "LABEL_CONFLICT"
    assert rep.violations[0].index == 2


@pytest.mark.parametrize(
    "circuit_text",
    [
        "MPAD[CLIFFORD_FAULT: (0.1, S)] 0",
        "TICK[CLIFFORD_FAULT: (0.1, S)]",
        "QUBIT_COORDS[CLIFFORD_FAULT: (0.1, S)](0, 0) 0",
        "SHIFT_COORDS[CLIFFORD_FAULT: (0.1, S)](0, 0)",
        "DETECTOR[CLIFFORD_FAULT: (0.1, S)]",
        "OBSERVABLE_INCLUDE[CLIFFORD_FAULT: (0.1, S)](0)",
        "OBSERVABLE_INCLUDE[CLIFFORD_FAULT: (0.1, S)](0) X0",
        "HERALDED_ERASE[CLIFFORD_FAULT: (0.1, S)](0.1) 0",
        "E[CLIFFORD_FAULT: (0.1, S)](0.1) X0",
        "H[CLIFFORD_FAULT: (0.1, S)] 0",
        "M[CLIFFORD_FAULT: (0.1, S)] 0",
        "I[CLIFFORD_FAULT] 0",
        "I[T]",
        "I[T_DAG] 0",
        "I[CCZ] 0 1 2",
    ],
)
def test_magic_and_clifford_fault_rejected_before_annotations(circuit_text: str) -> None:
    rep = check_frame_exact(stim.Circuit(circuit_text))
    assert not rep.ok
    assert rep.violations[0].code == "NON_CLIFFORD"


@pytest.mark.parametrize(
    "circuit_text",
    [
        "H[T] 0",
        "H[T_DAG] 0",
        "H[CCZ] 0",
        "M[T] 0",
        "I[some_tag] 0",
        "H[unrelated] 0",
        "I[ LEAKAGE_DETECTOR: 0] 0",
        "I[ CLIFFORD_FAULT: (0.1, S)] 0",
        "X[leakage_foo] 0",
    ],
)
def test_non_magic_user_tags_accepted(circuit_text: str) -> None:
    assert check_frame_exact(stim.Circuit(circuit_text)).ok


@pytest.mark.parametrize(
    ("circuit_text", "expected_code"),
    [
        ("CY", "NON_CSS_GATE"),
        ("ISWAP", "NON_CSS_GATE"),
        ("CZSWAP", "NON_CSS_GATE"),
        ("YCZ", "NON_CSS_GATE"),
        ("S", "NON_CSS_GATE"),
        ("SPP", "NON_CSS_GATE"),
        ("SPP_DAG", "NON_CSS_GATE"),
        ("CY[CONDITIONED_ON_PAIR: (U, 2)]", "NON_CSS_GATE"),
        ("CX[CONDITIONED_ON_PAIR: (U, 2)]", "CONDITIONAL_CLIFFORD"),
        ("SWAP[CONDITIONED_ON_PAIR: (U, 2)]", "CONDITIONAL_CLIFFORD"),
        ("H[CONDITIONED_ON_SELF: 2]", "CONDITIONAL_CLIFFORD"),
        ("H[CONDITIONED_ON_OTHER: U : 0]", "CONDITIONAL_CLIFFORD"),
        ("MY", "Y_BASIS"),
        ("MRY", "Y_BASIS"),
        ("RY", "Y_BASIS"),
        ("MPP", "PRODUCT_MEASUREMENT"),
        ("MXX", "PRODUCT_MEASUREMENT"),
        ("MYY", "PRODUCT_MEASUREMENT"),
        ("MZZ", "PRODUCT_MEASUREMENT"),
    ],
)
def test_zero_target_rejections(circuit_text: str, expected_code: str) -> None:
    rep = check_frame_exact(stim.Circuit(circuit_text))
    assert not rep.ok
    assert rep.violations[0].code == expected_code


@pytest.mark.parametrize(
    "circuit_text",
    [
        "II",
        "II[CONDITIONED_ON_PAIR: (U, 2)]",
        "SWAP[LEAKAGE_SWAP]",
        "SWAP",
        "CX",
        "CZ",
        "H",
        "H[CONDITIONED_ON_SELF: U]",
        "CX[CONDITIONED_ON_PAIR: (U, U)]",
        "M",
        "MR",
        "R",
        "MX",
        "MRX",
        "RX",
        "OBSERVABLE_INCLUDE(0)",
    ],
)
def test_zero_target_accepts(circuit_text: str) -> None:
    assert check_frame_exact(stim.Circuit(circuit_text)).ok


@pytest.mark.parametrize(
    "circuit_text",
    [
        "OBSERVABLE_INCLUDE(0) !X0",
        "OBSERVABLE_INCLUDE(0) Y0",
        "OBSERVABLE_INCLUDE(0) Z0",
        "OBSERVABLE_INCLUDE(0) !Y0",
        "OBSERVABLE_INCLUDE(0) !Z0",
        "M 0\nOBSERVABLE_INCLUDE(0) rec[-1] X0",
        "OBSERVABLE_INCLUDE[LEAKAGE_DETECTOR: 0](0) X0",
    ],
)
def test_observable_include_pauli_targets_rejected(circuit_text: str) -> None:
    rep = check_frame_exact(stim.Circuit(circuit_text))
    assert not rep.ok
    assert rep.violations[0].code == "PAULI_OBSERVABLE"


@pytest.mark.parametrize(
    ("circuit_text", "expected_code"),
    [
        ("MXX 0 1", "PRODUCT_MEASUREMENT"),
        ("MYY 0 1", "PRODUCT_MEASUREMENT"),
        ("MRY 0", "Y_BASIS"),
        ("MRY[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0", "Y_BASIS"),
        ("SPP_DAG X0*Z1", "NON_CSS_GATE"),
        ("ZCY 0 1", "NON_CSS_GATE"),
        ("SWAPCZ 0 1", "NON_CSS_GATE"),
        ("SQRT_Z 0", "NON_CSS_GATE"),
        ("SQRT_Z_DAG 0", "NON_CSS_GATE"),
        ("YCZ 0 1", "NON_CSS_GATE"),
        ("S[CONDITIONED_ON_SELF: 2] 0", "NON_CSS_GATE"),
        ("CY[CONDITIONED_ON_PAIR: (U, 2)] 0 1", "NON_CSS_GATE"),
        ("H[CONDITIONED_ON_OTHER: U : 0] 0", "CONDITIONAL_CLIFFORD"),
    ],
)
def test_additional_gate_and_condition_rejections(
    circuit_text: str, expected_code: str
) -> None:
    rep = check_frame_exact(stim.Circuit(circuit_text))
    assert not rep.ok
    assert rep.violations[0].code == expected_code


@pytest.mark.parametrize(
    "circuit_text",
    [
        "M 0\nCY rec[-1] 0",
        "M 0\nXCZ 0 rec[-1]",
        "M 0\nYCZ 0 rec[-1]",
        "M 0 1\nCZ rec[-1] rec[-2]",
        "M 0 1\nCZ[CONDITIONED_ON_PAIR: (U, 2)] rec[-1] rec[-2]",
        "M 0\nCX[CONDITIONED_ON_PAIR: (U, 2)] rec[-1] 0",
        "M 0\nCY[CONDITIONED_ON_PAIR: (U, 2)] rec[-1] 0",
        "M 0\nXCZ[CONDITIONED_ON_PAIR: (2, U)] 0 rec[-1]",
        "CX sweep[0] 0",
        "CY sweep[0] 0",
        "CZ 0 sweep[0]",
        "XCZ 0 sweep[0]",
        "YCZ 0 sweep[0]",
    ],
)
def test_classical_feedback_and_double_classical_pairs_accepted(circuit_text: str) -> None:
    assert check_frame_exact(stim.Circuit(circuit_text)).ok


@pytest.mark.parametrize(
    ("circuit_text", "expected_code"),
    [
        ("M 0\nCY rec[-1] 0 1 2", "NON_CSS_GATE"),
        ("M 0\nYCZ 0 rec[-1] 1 2", "NON_CSS_GATE"),
        ("M 0\nCX[CONDITIONED_ON_PAIR: (U, 2)] 0 1 rec[-1] 2", "CONDITIONAL_CLIFFORD"),
        ("M 0\nCX[CONDITIONED_ON_PAIR: (U, 2)] rec[-1] 0 1 2", "CONDITIONAL_CLIFFORD"),
    ],
)
def test_mixed_classical_and_quantum_pairs_rejected(
    circuit_text: str, expected_code: str
) -> None:
    rep = check_frame_exact(stim.Circuit(circuit_text))
    assert not rep.ok
    assert rep.num_violations == 1
    assert rep.violations[0].code == expected_code


def test_extended_gate_parity_and_leakage_swap_semantics() -> None:
    # Compatible EQ gates
    assert check_frame_exact(
        stim.Circuit("CXSWAP 0 1\nSWAPCX 0 1\nXCZ 0 1\nCX 0 1")
    ).ok
    for gate in ("CXSWAP", "SWAPCX", "XCZ"):
        rep = check_frame_exact(stim.Circuit(f"{gate} 0 1\nCZ 0 1"))
        assert not rep.ok and rep.violations[0].code == "LABEL_CONFLICT"
    assert check_frame_exact(stim.Circuit("XCX 0 1\nCX 0 1")).violations[0].code == (
        "LABEL_CONFLICT"
    )

    # SQRT_Y_DAG and H_NXZ toggle label parity just like H
    assert check_frame_exact(stim.Circuit("CX 0 1\nSQRT_Y_DAG 0\nCZ 0 1")).ok
    assert check_frame_exact(stim.Circuit("CX 0 1\nH_NXZ 1\nCX 0 1")).violations[0].code == (
        "LABEL_CONFLICT"
    )
    # Repeated H on same qubit cancels parity
    assert check_frame_exact(stim.Circuit("CX 0 1\nH 0 0\nCX 0 1")).ok

    # Left-to-right SWAP[LEAKAGE_SWAP] chaining: (0,1,2) -> (1,0,2) -> (1,2,0)
    chain = "CX 0 1\nCZ 0 2\nSWAP[LEAKAGE_SWAP] 0 1 1 2\n"
    assert check_frame_exact(stim.Circuit(chain + "CX 0 2")).ok
    assert check_frame_exact(stim.Circuit(chain + "CZ 0 2")).violations[0].code == (
        "LABEL_CONFLICT"
    )
    assert check_frame_exact(stim.Circuit(chain + "CZ 1 2")).ok
    assert check_frame_exact(stim.Circuit(chain + "CX 1 2")).violations[0].code == (
        "LABEL_CONFLICT"
    )

    # SWAP[LEAKAGE_SWAP] moves eta as well as segment id
    assert check_frame_exact(
        stim.Circuit("CX 0 2\nH 0\nSWAP[LEAKAGE_SWAP] 0 1\nCZ 1 2")
    ).ok
    rep_eta = check_frame_exact(
        stim.Circuit("CX 0 2\nH 0\nSWAP[LEAKAGE_SWAP] 0 1\nCX 1 2")
    )
    assert rep_eta.violations[0].code == "LABEL_CONFLICT"

    # Unrelated tag on SWAP acts as untagged SWAP (EQ constraint)
    assert check_frame_exact(
        stim.Circuit("CZ 0 1\nSWAP[unrelated] 0 1")
    ).violations[0].code == "LABEL_CONFLICT"
    assert check_frame_exact(
        stim.Circuit("CZ 0 2\nSWAP 0 1 1 2")
    ).violations[0].code == "LABEL_CONFLICT"
    # Pure-U conditioned SWAP acts as EQ constraint (NOT a leakage swap)
    assert check_frame_exact(
        stim.Circuit("CZ 0 1\nSWAP[CONDITIONED_ON_PAIR: (U, U)] 0 1")
    ).violations[0].code == "LABEL_CONFLICT"
    assert check_frame_exact(
        stim.Circuit("CZ 0 1\nSWAP[CONDITIONED_ON_PAIR: (U, U) (U, U)] 0 1")
    ).violations[0].code == "LABEL_CONFLICT"

    # Multi-target S / multi-pair CY each record exactly 1 violation
    rep_s = check_frame_exact(stim.Circuit("S 0 1 2"))
    assert rep_s.num_violations == 1 and rep_s.violations[0].code == "NON_CSS_GATE"
    rep_cy = check_frame_exact(stim.Circuit("CY 0 1 2 3"))
    assert rep_cy.num_violations == 1 and rep_cy.violations[0].code == "NON_CSS_GATE"

    # Conditioned Pauli gates (I, X, Y, Z) accept arbitrary keys and add zero segments
    pauli_rep = check_frame_exact(
        stim.Circuit(
            "X[CONDITIONED_ON_SELF: 2] 0\n"
            "Y[CONDITIONED_ON_OTHER: 1 : 0] 1\n"
            "Z[CONDITIONED_ON_SELF: 0 1] 0\n"
        )
    )
    assert pauli_rep.ok and pauli_rep.num_segments == 0 and pauli_rep.num_constraints == 0


@pytest.mark.parametrize(
    "cut_op",
    [
        "M 0",
        "M !0",
        "MZ 0",
        "R 0",
        "RZ 0",
        "MR 0",
        "MRZ 0",
        "MX 0",
        "RX 0",
        "MRX 0",
        "M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0",
        "M[LEAKAGE_PROJECTION_Z: (1.0, 2)](0) 0",
        "MR[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0",
        "MRX[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0",
    ],
)
def test_segment_cutting_operations(cut_op: str) -> None:
    assert check_frame_exact(stim.Circuit(f"CX 0 1\n{cut_op}\nCZ 0 1")).ok


@pytest.mark.parametrize(
    "non_cut_op",
    [
        "I[LEAKAGE_TRANSITION_1: (0.1, 2-->0)] 0",
        "II[LEAKAGE_TRANSITION_2: (0.1, 2_U-->0_U)] 0 1",
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 0] 0",
        "HERALDED_ERASE(0.1) 0",
        "HERALDED_PAULI_CHANNEL_1(0.1, 0, 0, 0) 0",
    ],
)
def test_non_segment_cutting_operations(non_cut_op: str) -> None:
    rep = check_frame_exact(stim.Circuit(f"CX 0 1\n{non_cut_op}\nCZ 0 1"))
    assert not rep.ok
    assert rep.violations[0].code == "LABEL_CONFLICT"


@pytest.mark.parametrize(
    "ltz_op, follow_on",
    [
        ("I[LEAKAGE_TRANSITION_Z: (0.1, 0-->2)] 0", ["LABEL_CONFLICT"]),
        ("I_ERROR[LEAKAGE_TRANSITION_Z: (0.1, 0-->2)](0.5) 0", ["LABEL_CONFLICT"]),
        ("R[LEAKAGE_TRANSITION_Z: (0.1, 0-->2)] 0", []),
        ("RZ[LEAKAGE_TRANSITION_Z: (0.1, 0-->2)] 0", []),
    ],
)
def test_leakage_transition_z_is_rejected(ltz_op: str, follow_on: list[str]) -> None:
    rep = check_frame_exact(stim.Circuit(ltz_op))
    assert not rep.ok and rep.num_violations == 1
    assert rep.violations[0].code == "UNSUPPORTED_TAG"
    assert "use LEAKAGE_TRANSITION_1" in rep.violations[0].message
    # The carrier keeps its own effect: R/RZ still cut the segment, I/I_ERROR do not.
    sandwich = check_frame_exact(stim.Circuit(f"CX 0 1\n{ltz_op}\nCZ 0 1"))
    assert [v.code for v in sandwich.violations] == ["UNSUPPORTED_TAG", *follow_on]


def test_duplicate_measurement_target_allocates_two_segments() -> None:
    rep = check_frame_exact(stim.Circuit("M 0 0"))
    assert rep.ok and rep.num_segments == 2


def test_duplicate_pure_u_condition_tags_and_valid_leakage_detector_carriers() -> None:
    # Deduplicated self condition toggles eta
    assert check_frame_exact(stim.Circuit("H[CONDITIONED_ON_SELF: U U] 0")).ok
    assert check_frame_exact(
        stim.Circuit("CX 0 1\nH[CONDITIONED_ON_SELF: U U] 1\nCZ 0 1")
    ).ok
    # Non-deduplicated pair condition applies label constraint
    assert check_frame_exact(
        stim.Circuit("CZ[CONDITIONED_ON_PAIR: (U, U) (U, U)] 0 1")
    ).ok
    rep_pair = check_frame_exact(
        stim.Circuit("CX 0 1\nCZ[CONDITIONED_ON_PAIR: (U, U) (U, U)] 0 1")
    )
    assert rep_pair.violations[0].code == "LABEL_CONFLICT"
    # Spacing before colon allowed by CONDITION_TAG_MATCH / MEASURE_TAG_MATCH
    assert check_frame_exact(stim.Circuit("H[CONDITIONED_ON_SELF : U] 0")).ok
    assert check_frame_exact(
        stim.Circuit("CX[CONDITIONED_ON_PAIR : ( U , U )] 0 1")
    ).ok
    # II accepts arbitrary pair conditions
    assert check_frame_exact(stim.Circuit("II[CONDITIONED_ON_PAIR: (U, 2)] 0 1")).ok
    # Valid LEAKAGE_DETECTOR carriers
    for text in (
        "I[LEAKAGE_DETECTOR: 0] 0",
        "I_ERROR[LEAKAGE_DETECTOR: 0](0.1) 0",
        "II[LEAKAGE_DETECTOR: 0] 0 1",
        "II_ERROR[LEAKAGE_DETECTOR: 0](0.1) 0 1",
        "DETECTOR[LEAKAGE_DETECTOR: 0]",
        "M 0\nOBSERVABLE_INCLUDE[LEAKAGE_DETECTOR: 0](0) rec[-1]",
    ):
        assert check_frame_exact(stim.Circuit(text)).ok
    # Explicit zero gate noise arg allowed on projection/measurement tags
    assert check_frame_exact(
        stim.Circuit("M[LEAKAGE_PROJECTION_Z: (1.0, 2)](0.0) 0")
    ).ok
    assert check_frame_exact(
        stim.Circuit("M[LEAKAGE_PROJECTION_Z: (1.0, 2)](-0.0) 0")
    ).ok
    assert check_frame_exact(
        stim.Circuit("MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 0](0.0) 0")
    ).ok
    assert check_frame_exact(
        stim.Circuit("MPAD[LEAKAGE_MEASUREMENT : (1.0, 2) : 0] 0")
    ).ok
    # Arrow variants (<->, V_V) and nonzero gate args on I_ERROR / II_ERROR
    for text in (
        "I[LEAKAGE_TRANSITION_1: (0.1, U<->2)] 0",
        "II[LEAKAGE_TRANSITION_2: (0.1, U_U-->V_V)] 0 1",
        "I_ERROR[LEAKAGE_TRANSITION_1: (0.1, U-->2)](0.5) 0",
        "II_ERROR[LEAKAGE_TRANSITION_2: (0.01, U_U-->2_D)](0.5) 0 1",
        "II_ERROR[LEAKAGE_CONTROLLED_ERROR: (0.5, 2-->X)](0.5) 0 1",
    ):
        assert check_frame_exact(stim.Circuit(text)).ok


# ----------------------------------------------- malformed tag plain ValueError tests
@pytest.mark.parametrize(
    "bad_circuit",
    [
        "SWAP[LEAKAGE_SWAP: junk] 0 1",
        "SWAP[LEAKAGE_SWAP: ] 0 1",
        "SWAP[LEAKAGE_SWAP ] 0 1",
        "CX[LEAKAGE_SWAP] 0 1",
        "I[LEAKAGE_SWAP] 0",
        "H[LEAKAGE_DETECTOR: 0] 0",
        "MPAD[LEAKAGE_DETECTOR: 0] 0",
        "M[LEAKAGE_DETECTOR: 0] 0",
        "R[LEAKAGE_DETECTOR: 0] 0",
        "TICK[LEAKAGE_DETECTOR: 0]",
        "HERALDED_ERASE[LEAKAGE_DETECTOR: 0](0.1) 0",
        "HERALDED_PAULI_CHANNEL_1[LEAKAGE_DETECTOR: 0](0.1, 0, 0, 0) 0",
        "I[LEAKAGE_DETECTOR] 0",
        "R[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0",
        "RY[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0",
        "MPAD[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0",
        "M[LEAKAGE_MEASUREMENT: (1.0, 2) : 0] 0",
        "M[LEAKAGE_TRANSITION_Z: (0.1, 0-->2)] 0",
        "RX[LEAKAGE_TRANSITION_Z: (0.1, 0-->2)] 0",
        "M[LEAKAGE_PROJECTION_Z: (1.0, 2)](0.01) 0",
        "MY[LEAKAGE_PROJECTION_Z: (1.0, 2)](0.01) 0",
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 0](0.1) 0",
        "H[CONDITIONED_ON_OTHER: U :   ] 0",
        "H[CONDITIONED_ON_OTHER: U : \t] 0",
        "H[CONDITIONED_ON_OTHER: U : \u00a0] 0",
        "H[CONDITIONED_ON_OTHER: U :] 0",
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) :   ] 0",
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : \t] 0",
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : \u00a0] 0",
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) :] 0",
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, U) : 0] 0",
        "I[LEAKAGE_TRANSITION_Z: (0.1, U-->2)] 0",
        "H[CONDITIONED_ON_SELF:   ] 0",
        "H[CONDITIONED_ON_SELF: U : 0] 0",
        "CX[CONDITIONED_ON_PAIR: (U, U) : 0] 0 1",
        "H[CONDITIONED_ON_SELF: 99] 0",
        "H[CONDITIONED_ON_PAIR: (U, U)] 0",
        "CX[CONDITIONED_ON_SELF: U] 0 1",
        "M[CONDITIONED_ON_SELF: U] 0",
        "R[CONDITIONED_ON_SELF: U] 0",
        "MR[CONDITIONED_ON_SELF: U] 0",
        "HERALDED_ERASE[CONDITIONED_ON_SELF: U](0.01) 0",
        "I[LEAKAGE_FOO: bar] 0",
        "I[LEAKAGE bad] 0",
        "I[CONDITIONED_ON_FOO: U] 0",
        "I[CONDITIONED_ON_SELF] 0",
        "X[LEAKAGE_TRANSITION_1: (0.1, U-->2)] 0",
        "I[LEAKAGE_TRANSITION_1: (0.1, 2-->2)] 0",
        "I[LEAKAGE_TRANSITION_1: (1.5, U-->2)] 0",
        "TICK[LEAKAGE_FOO: bar]",
        "QUBIT_COORDS[LEAKAGE_FOO: bar](0, 0) 0",
        "SHIFT_COORDS[LEAKAGE_FOO: bar](0, 0)",
        "DETECTOR[LEAKAGE_FOO: bar]",
        "OBSERVABLE_INCLUDE[LEAKAGE_FOO: bar](0)",
        "HERALDED_ERASE[LEAKAGE_FOO: bar](0.01) 0",
        "I[LEAKAGE_TRANSITION_1 : (0.1, U-->2)] 0",
        "E[CONDITIONED_ON_SELF: U](0.1) X0",
        "ELSE_CORRELATED_ERROR[CONDITIONED_ON_SELF: U](0.1) X0",
    ],
)
def test_malformed_and_wrong_carrier_tags_raise_plain_value_error(bad_circuit: str) -> None:
    _assert_plain_value_error(bad_circuit)


def test_whitespace_empty_targets_guard_survives_lru_cache_hits() -> None:
    """Repeated calls with identical whitespace-only target tags must keep raising ValueError."""
    for text in (
        "H[CONDITIONED_ON_OTHER: U :   ] 0",
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) :   ] 0",
    ):
        for _ in range(2):
            _assert_plain_value_error(text, match="at least one target qubit")


def test_parse_leakage_tag_skip_shares_lru_cache_slot() -> None:
    """Keyword ``simulator=sim`` shares ``parse_leakage_tag``'s lru_cache slot."""
    op_tab = stim.CircuitInstruction("H", [0], tag="CONDITIONED_ON_SELF: U")
    op_flip = stim.CircuitInstruction("I", [0], tag="LEAKAGE_TRANSITION_Z: (0.1, 0-->2)")
    parse_leakage_tag(op_tab, simulator="tableau")
    parse_leakage_tag(op_flip, simulator="flip")
    before = parse_leakage_tag.cache_info()
    parse_leakage_tag_skip(op_tab)
    parse_leakage_tag_skip(op_flip)
    after = parse_leakage_tag.cache_info()
    assert after.hits == before.hits + 2
    assert after.misses == before.misses


# ----------------------------------------------------------- direct helper unit tests
def test_parse_leakage_tag_skip_direct() -> None:
    def inst(text: str) -> stim.CircuitInstruction:
        op = stim.Circuit(text)[0]
        assert isinstance(op, stim.CircuitInstruction)
        return op

    # Non-leakage / ignored / LEAKAGE_DETECTOR -> None
    assert parse_leakage_tag_skip(inst("H 0")) is None
    assert parse_leakage_tag_skip(inst("H[my_tag] 0")) is None
    assert parse_leakage_tag_skip(inst("I[T] 0")) is None
    assert parse_leakage_tag_skip(inst("I[CLIFFORD_FAULT: (0.1, S)] 0")) is None
    assert parse_leakage_tag_skip(inst("I[LEAKAGE_DETECTOR: 0] 0")) is None

    # All active union tags (including flip-only and tableau-only)
    assert isinstance(
        parse_leakage_tag_skip(inst("II[LEAKAGE_CONTROLLED_ERROR: (0.5, 2-->X)] 0 1")),
        LeakageControlledErrorParams,
    )
    assert isinstance(
        parse_leakage_tag_skip(inst("I[LEAKAGE_TRANSITION_1: (0.1, U-->2)] 0")),
        LeakageTransition1Params,
    )
    assert isinstance(
        parse_leakage_tag_skip(inst("I[LEAKAGE_TRANSITION_Z: (0.1, 0-->2)] 0")),
        LeakageTransitionZParams,
    )
    assert isinstance(
        parse_leakage_tag_skip(inst("R[LEAKAGE_TRANSITION_Z: (0.1, 0-->2)] 0")),
        LeakageTransitionZParams,
    )
    assert isinstance(
        parse_leakage_tag_skip(inst("II[LEAKAGE_TRANSITION_2: (0.01, U_U-->2_D)] 0 1")),
        LeakageTransition2Params,
    )
    assert isinstance(
        parse_leakage_tag_skip(inst("M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0")),
        LeakageMeasurementParams,
    )
    assert isinstance(
        parse_leakage_tag_skip(inst("MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 0] 0")),
        LeakageMeasurementParams,
    )
    assert isinstance(
        parse_leakage_tag_skip(inst("SWAP[LEAKAGE_SWAP] 0 1")),
        LeakageSwapParams,
    )
    for text in (
        "H[CONDITIONED_ON_SELF: U] 0",
        "H[CONDITIONED_ON_OTHER: U : 0] 0",
        "CX[CONDITIONED_ON_PAIR: (U, U)] 0 1",
    ):
        assert isinstance(parse_leakage_tag_skip(inst(text)), LeakageConditioningParams)

    # Whitespace-only empty targets with direct control characters (\r, \t, \u00a0)
    for ws in ("   ", "\t", "\r", "\u00a0"):
        other_op = stim.CircuitInstruction("H", [0], tag=f"CONDITIONED_ON_OTHER: U :{ws}")
        with pytest.raises(ValueError, match="at least one target qubit"):
            parse_leakage_tag_skip(other_op)
        mpad_op = stim.CircuitInstruction("MPAD", [0], tag=f"LEAKAGE_MEASUREMENT: (1.0, 2) :{ws}")
        with pytest.raises(ValueError, match="at least one target qubit"):
            parse_leakage_tag_skip(mpad_op)


def test_is_pure_u_condition_direct() -> None:
    def mk(args: tuple[tuple[int | str, ...], ...], targets: tuple[int, ...] | None) -> bool:
        params = LeakageConditioningParams(
            args=args,  # type: ignore[arg-type]
            targets=targets,
            from_tag="COND",
        )
        return is_pure_u_condition(params)

    assert mk((("U",),), None)
    assert mk((("U", "U"),), None)
    assert mk((("U",), ("U",)), None)
    assert mk((("U", "U"), ("U", "U")), None)

    assert not mk((("U",),), (0,))
    assert not mk((("U",),), ())
    assert not mk((("U", 0),), None)
    assert not mk(((0,),), None)
    assert not mk(((1,),), None)
    assert not mk(((2,),), None)
    assert not mk((("U", "U"), ("U", 2)), None)
    assert not mk((("U", 2), ("U", "U")), None)
    assert not mk(((2,), ("U",)), None)
    assert not mk((("U",), (0,)), None)


def test_defensive_unsupported_tag_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise defensive UNSUPPORTED_TAG guards in case TAG_REGISTRY gains a new tag."""
    fake_meas = LeakageMeasurementParams(args=((1.0, 2),), targets=(0,), from_tag="FUTURE: x")
    monkeypatch.setattr(frame_exactness, "parse_leakage_tag_skip", lambda op: fake_meas)

    rep_m = check_frame_exact(stim.Circuit("M[FUTURE_TAG: x] 0"))
    assert not rep_m.ok and rep_m.violations[0].code == "UNSUPPORTED_TAG"
    assert "FUTURE_TAG on a measurement or reset" == rep_m.violations[0].message

    rep_h = check_frame_exact(stim.Circuit("H[FUTURE_TAG: x] 0"))
    assert not rep_h.ok and rep_h.violations[0].code == "UNSUPPORTED_TAG"
    assert "FUTURE_TAG on a Hadamard-class gate" == rep_h.violations[0].message

    rep_cx = check_frame_exact(stim.Circuit("CX[FUTURE_TAG: x] 0 1"))
    assert not rep_cx.ok and rep_cx.violations[0].code == "UNSUPPORTED_TAG"
    assert "FUTURE_TAG on a two-qubit gate" == rep_cx.violations[0].message

    rep_cx_empty = check_frame_exact(stim.Circuit("CX[FUTURE_TAG: x]"))
    assert not rep_cx_empty.ok and rep_cx_empty.violations[0].code == "UNSUPPORTED_TAG"
    assert "FUTURE_TAG on a two-qubit gate" == rep_cx_empty.violations[0].message

    fake_ltz = LeakageTransitionZParams(args=((0.1, 0, 2),), from_tag="LEAKAGE_TRANSITION_Z: x")
    monkeypatch.setattr(frame_exactness, "parse_leakage_tag_skip", lambda op: fake_ltz)
    rep_rx = check_frame_exact(stim.Circuit("RX[LEAKAGE_TRANSITION_Z: x] 0"))
    assert not rep_rx.ok and rep_rx.violations[0].code == "UNSUPPORTED_TAG"
    assert "use LEAKAGE_TRANSITION_1" in rep_rx.violations[0].message

    fake_swap = LeakageSwapParams(from_tag="LEAKAGE_SWAP")
    monkeypatch.setattr(frame_exactness, "parse_leakage_tag_skip", lambda op: fake_swap)
    rep_cx_swap = check_frame_exact(stim.Circuit("CX[LEAKAGE_SWAP] 0 1"))
    assert not rep_cx_swap.ok and rep_cx_swap.violations[0].code == "UNSUPPORTED_TAG"


# ----------------------------------------------------------- soundness fuzz & crosscheck
def _random_nominal(
    rng: np.random.Generator, n: int, length: int, by_construction: bool
) -> list[tuple[str, tuple[int, ...]]]:
    lab = [int(v) for v in rng.integers(0, 2, n)] if by_construction else None
    ops: list[tuple[str, tuple[int, ...]]] = []
    for _ in range(length):
        u = rng.random()
        if u < 0.25:
            q = int(rng.integers(n))
            ops.append((_H_CLASS[int(rng.integers(len(_H_CLASS)))], (q,)))
            if lab is not None:
                lab[q] ^= 1
        elif u < 0.33:
            ops.append((_PAULIS[int(rng.integers(3))], (int(rng.integers(n)),)))
        elif u < 0.78:
            a, b = (int(v) for v in rng.choice(n, 2, replace=False))
            if rng.random() < 0.12:
                ops.append(("LSWAP", (a, b)))
                if lab is not None:
                    lab[a], lab[b] = lab[b], lab[a]
            else:
                pool = _EQ2 + _NEQ2 if lab is None else (_EQ2 if lab[a] == lab[b] else _NEQ2)
                ops.append((pool[int(rng.integers(len(pool)))], (a, b)))
        else:
            q = int(rng.integers(n))
            ops.append((_MEAS[int(rng.integers(len(_MEAS)))], (q,)))
            if lab is not None:
                lab[q] = int(rng.integers(2))
    ops.extend(("M", (q,)) for q in range(n))
    return ops


def _to_tagged_stim(
    ops: list[tuple[str, tuple[int, ...]]], rng: np.random.Generator
) -> stim.Circuit:
    circuit = stim.Circuit()
    for kind, qs in ops:
        if rng.random() < 0.15:
            circuit += stim.Circuit(_INERT_LINES[int(rng.integers(len(_INERT_LINES)))])
        tagged = rng.random() < 0.5
        if kind in _H_CLASS:
            circuit.append(kind, qs, tag="CONDITIONED_ON_SELF: U" if tagged else "")
        elif kind == "LSWAP":
            circuit.append("SWAP", qs, tag="LEAKAGE_SWAP")
        elif kind in _EQ2 or kind in _NEQ2:
            circuit.append(kind, qs, tag="CONDITIONED_ON_PAIR: (U, U)" if tagged else "")
        elif kind in ("M", "MX", "MR", "MRX"):
            circuit.append(kind, qs, tag="LEAKAGE_PROJECTION_Z: (1.0, 2)" if tagged else "")
        else:
            circuit.append(kind, qs)
    return circuit


def _execute_skip_gate(
    ops: list[tuple[str, tuple[int, ...]]], n: int, rng: np.random.Generator, p_event: float
) -> stim.Circuit:
    """Explicit skip-gate execution; Paulis omitted and resets swap with fresh qubits."""
    circuit = stim.Circuit()
    out = [False] * n
    nxt = [n]

    def reset(q: int) -> None:
        circuit.append("SWAP", [q, nxt[0]])
        nxt[0] += 1

    def measure(q: int, basis: str) -> None:
        if basis == "X":
            circuit.append("H", [q])
        circuit.append("M", [q])
        if basis == "X":
            circuit.append("H", [q])

    for kind, qs in ops:
        while rng.random() < p_event:
            q = int(rng.integers(n))
            v = rng.random()
            if out[q]:
                if v < 0.5:
                    reset(q)
                    out[q] = False
                elif v < 0.75:
                    reset(q)
                else:
                    measure(q, "Z")
            elif v < 0.6:
                out[q] = True
            elif v < 0.9:
                measure(q, "Z")
            else:
                reset(q)
        if kind in _H_CLASS:
            if not out[qs[0]]:
                circuit.append("H", qs)
        elif kind in _PAULIS:
            pass
        elif kind == "LSWAP":
            circuit.append("SWAP", qs)
            out[qs[0]], out[qs[1]] = out[qs[1]], out[qs[0]]
        elif kind in _EQ2 or kind in _NEQ2:
            if not (out[qs[0]] or out[qs[1]]):
                circuit.append(kind, qs)
        else:
            q = qs[0]
            if out[q] and rng.random() < 0.5:
                continue
            basis = "X" if kind in ("MX", "RX", "MRX") else "Z"
            if kind in ("M", "MX", "MR", "MRX"):
                measure(q, basis)
            if kind in ("R", "RX", "MR", "MRX"):
                reset(q)
                if basis == "X":
                    circuit.append("H", [q])
    return circuit


def _zero_valid(circuit: stim.Circuit) -> bool:
    return circuit.num_measurements == 0 or not circuit.reference_sample().any()


def _run_t2_fuzz(
    rng: np.random.Generator,
    num_circuits: int,
    by_construction: bool,
    n_range: tuple[int, int],
    len_range: tuple[int, int],
    executions: int,
) -> tuple[dict[bool, list[int]], dict[bool, int], dict[str, int]]:
    stats: dict[bool, list[int]] = {True: [0, 0, 0, 0], False: [0, 0, 0, 0]}
    nominal_invalid: dict[bool, int] = {True: 0, False: 0}
    codes: dict[str, int] = {}
    for _ in range(num_circuits):
        n = int(rng.integers(*n_range))
        ops = _random_nominal(rng, n, int(rng.integers(*len_range)), by_construction)
        rep = check_frame_exact(_to_tagged_stim(ops, rng))
        if by_construction:
            assert rep.ok, [str(v) for v in rep.violations]
        for v in rep.violations[:1]:
            codes[v.code] = codes.get(v.code, 0) + 1
        bucket = stats[rep.ok]
        bucket[0] += 1
        bad_nominal = not _zero_valid(_execute_skip_gate(ops, n, rng, 0.0))
        nominal_invalid[rep.ok] += int(bad_nominal)
        bad = int(bad_nominal)
        for _ in range(executions):
            bad += int(
                not _zero_valid(_execute_skip_gate(ops, n, rng, float(rng.uniform(0.05, 0.5))))
            )
        bucket[1] += executions + 1
        bucket[2] += bad
        bucket[3] += int(bad > 0)
    return stats, nominal_invalid, codes


def _label_consistent_naive(ops: list[tuple[str, list[int]]]) -> bool:
    """Independent parity union-find without path compression or union-by-rank."""
    parent: list[int] = []
    rel: list[int] = []

    def new_node() -> int:
        parent.append(len(parent))
        rel.append(0)
        return len(parent) - 1

    def find(u: int) -> tuple[int, int]:
        parity = 0
        while parent[u] != u:
            parity ^= rel[u]
            u = parent[u]
        return u, parity

    seg: dict[int, int] = {}
    eta: dict[int, int] = {}
    for name, targets in ops:
        for q in targets:
            if q not in seg:
                seg[q], eta[q] = new_node(), 0
        if name == "H":
            for q in targets:
                eta[q] ^= 1
        elif name in ("CZ", "CX"):
            for a, b in zip(targets[0::2], targets[1::2]):
                w = eta[a] ^ eta[b] ^ (1 if name == "CZ" else 0)
                (ra, pa), (rb, pb) = find(seg[a]), find(seg[b])
                if ra == rb:
                    if (pa ^ pb) != w:
                        return False
                else:
                    parent[ra], rel[ra] = rb, pa ^ pb ^ w
        else:
            for q in targets:
                seg[q], eta[q] = new_node(), 0
    return True


def _run_crosscheck(num_lists: int, seed: int) -> tuple[int, int, int]:
    rng = np.random.default_rng(seed)
    agree = accepted = 0
    for _ in range(num_lists):
        n = int(rng.integers(3, 9))
        ops: list[tuple[str, list[int]]] = []
        for _ in range(int(rng.integers(5, 60))):
            u = rng.random()
            if u < 0.3:
                ops.append(("H", [int(rng.integers(n))]))
            elif u < 0.8:
                a, b = (int(v) for v in rng.choice(n, 2, replace=False))
                ops.append((("CZ", "CX")[int(rng.integers(2))], [a, b]))
            else:
                gate = ("M", "R", "MR", "MX", "RX", "MRX")[int(rng.integers(6))]
                ops.append((gate, [int(rng.integers(n))]))
        circuit = stim.Circuit()
        for name, ts in ops:
            circuit.append(name, ts)
        ok = check_frame_exact(circuit).ok
        accepted += int(ok)
        agree += int(ok == _label_consistent_naive(ops))
    return num_lists, accepted, agree


def test_t2a_soundness_fuzz_fast() -> None:
    rng = np.random.default_rng(20261122)
    stats, nominal, codes = _run_t2_fuzz(rng, 300, False, (3, 7), (6, 27), 12)
    assert stats[True][0] > 0
    assert stats[True][2] == 0
    assert stats[False][0] > 0
    assert stats[False][2] > 0
    # Assert both nominal-invalid and leak-only-invalid rejected circuits are seen.
    assert stats[False][3] > nominal[False] > 0
    assert set(codes) == {"LABEL_CONFLICT"}


def test_t2b_soundness_fuzz_fast() -> None:
    rng = np.random.default_rng(20261123)
    stats, _, _ = _run_t2_fuzz(rng, 50, True, (4, 11), (30, 121), 12)
    assert stats[False][0] == 0
    assert stats[True][0] == 50
    assert stats[True][2] == 0


def test_crosscheck_label_impl_fast() -> None:
    total, accepted, agree = _run_crosscheck(800, seed=99)
    assert agree == total
    assert 0 < accepted < total


@pytest.mark.slow
def test_t2a_soundness_fuzz_slow() -> None:
    rng = np.random.default_rng(20261122)
    stats, nominal, codes = _run_t2_fuzz(rng, 30_000, False, (3, 7), (6, 27), 12)
    assert stats[True][0] > 0
    assert stats[True][2] == 0
    assert stats[False][0] > 0
    assert stats[False][2] > 0
    assert stats[False][3] > nominal[False] > 0
    assert set(codes) == {"LABEL_CONFLICT"}


@pytest.mark.slow
def test_t2b_soundness_fuzz_slow() -> None:
    rng = np.random.default_rng(20261123)
    stats, _, _ = _run_t2_fuzz(rng, 6_000, True, (4, 11), (30, 121), 12)
    assert stats[False][0] == 0
    assert stats[True][0] == 6_000
    assert stats[True][2] == 0


@pytest.mark.slow
def test_crosscheck_label_impl_slow() -> None:
    total, accepted, agree = _run_crosscheck(40_000, seed=99)
    assert agree == total == 40_000
    assert accepted == 6126
