"""Tests for skip-gate leakage simulation in ``CompiledLeakageUint8FlipSkip`` (F13)."""

from __future__ import annotations

import functools
import importlib.util
from pathlib import Path
import pickle
import sys
from typing import Any

import numpy as np
import pytest
import stim  # type: ignore[import-untyped]

from stimside.op_handlers.leakage_handlers.frame_exactness import (
    FrameExactnessError,
    check_frame_exact,
)
from stimside.op_handlers.leakage_handlers.leakage_uint8_coset import LeakageUint8Coset
from stimside.op_handlers.leakage_handlers.leakage_uint8_flip import (
    CompiledLeakageUint8,
    CompiledLeakageUint8Flip,
    LeakageUint8,
    LeakageUint8Flip,
)
from stimside.op_handlers.leakage_handlers.leakage_uint8_flip_skip import (
    CompiledLeakageUint8FlipSkip,
)
from stimside.op_handlers.leakage_handlers.leakage_uint8_tableau import (
    LeakageUint8Tableau,
)
from stimside.simulator_coset import CosetsideSimulator
from stimside.simulator_flip import FlipsideSimulator
from stimside.simulator_tableau import TablesideSimulator

_B = 1024

# ---------------------------------------------------------------- repo helper loader
@functools.cache
def _load_repo_module(rel_path: str) -> Any:
    """Load a repo-root helper module without mutating sys.path or writing .pyc."""
    parents = Path(__file__).resolve().parents
    if len(parents) <= 4:
        pytest.skip(f"{rel_path} not available in installed package layout")
    path = parents[4] / rel_path
    if not path.is_file():
        pytest.skip(
            f"{rel_path} not present at {path} (expected in wheel-only installs)"
        )
    mod_name = f"_stimside_skip_test_{path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    old_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    finally:
        sys.dont_write_bytecode = old_dont_write
    return mod


# ------------------------------------------------------------ GF(2) affine hull helpers
def _pack_u64(samples: np.ndarray) -> np.ndarray:
    m = samples.shape[1]
    assert m <= 64
    pad = np.zeros((samples.shape[0], 64), dtype=np.uint8)
    pad[:, :m] = samples
    return np.packbits(pad, axis=1, bitorder="little").view("<u8").reshape(-1)


def _rref(values: np.ndarray) -> list[np.uint64]:
    v = np.unique(values)
    basis: list[np.uint64] = []
    for bit in range(63, -1, -1):
        mask = np.uint64(1 << bit)
        hit = (v & mask) != 0
        if not hit.any():
            continue
        pivot = v[int(np.argmax(hit))]
        basis = [b ^ pivot if (b & mask) else b for b in basis]
        v = np.where(hit, v ^ pivot, v)
        basis.append(pivot)
    return basis


def _reduce_by(r: np.uint64, basis: list[np.uint64]) -> int:
    for b in basis:
        if r & np.uint64(1 << (int(b).bit_length() - 1)):
            r = r ^ b
    return int(r)


def _affine(records: np.ndarray) -> tuple[int, list[int]]:
    assert records.shape[0] >= 1
    v = _pack_u64(records.astype(np.uint8, copy=False))
    basis = _rref(v ^ v[0])
    return _reduce_by(v[0], basis), sorted(int(b) for b in basis)


# ------------------------------------------------------------------ simulator builders
def _make_skip_sim(
    circuit: stim.Circuit,
    batch_size: int = _B,
    *,
    seed: int | None = None,
    require_certificate: bool = True,
    mask_unitaries: bool = True,
    nominal_reference: bool = False,
    record_unleaked_to_leaked: bool = False,
) -> FlipsideSimulator:
    if require_certificate:
        handler = LeakageUint8Flip(skip_leaked_gates=True).compile_op_handler(
            circuit=circuit, batch_size=batch_size
        )
        assert isinstance(handler, CompiledLeakageUint8FlipSkip)
    else:
        handler = CompiledLeakageUint8FlipSkip(
            circuit, batch_size, _require_certificate=False
        )
    handler._mask_unitaries = mask_unitaries
    sim = FlipsideSimulator(
        circuit,
        compiled_op_handler=handler,
        batch_size=batch_size,
        seed=seed,
        record_unleaked_to_leaked=record_unleaked_to_leaked,
    )
    if nominal_reference:
        handler._pauli_to_frame = False
        sim._reference_sample = circuit.reference_sample()
    return sim


def _run_skip_records(
    circuit: stim.Circuit,
    batch_size: int = _B,
    *,
    seed: int = 0,
    shots: int | None = None,
    require_certificate: bool = True,
    mask_unitaries: bool = True,
    nominal_reference: bool = False,
) -> np.ndarray:
    total = batch_size if shots is None else shots
    sim = _make_skip_sim(
        circuit,
        batch_size,
        seed=seed,
        require_certificate=require_certificate,
        mask_unitaries=mask_unitaries,
        nominal_reference=nominal_reference,
    )
    if shots is None:
        sim.run()
        return np.array(sim.get_final_measurement_records(), dtype=np.bool_)
    chunks: list[np.ndarray] = []
    for _ in range(-(-total // batch_size)):
        sim.clear()
        sim.run()
        chunks.append(np.array(sim.get_final_measurement_records(), dtype=np.bool_))
    return np.concatenate(chunks, axis=0)[:total]


def _run_coset_records(
    circuit: stim.Circuit,
    batch_size: int = _B,
    *,
    seed: int = 0,
    shots: int | None = None,
    sync_tableside_rng: bool = False,
) -> np.ndarray:
    total = batch_size if shots is None else shots
    handler = LeakageUint8Coset().compile_op_handler(
        circuit=circuit, batch_size=batch_size
    )
    sim = CosetsideSimulator(
        circuit,
        compiled_op_handler=handler,
        batch_size=batch_size,
        seed=seed,
        sync_tableside_rng=sync_tableside_rng,
    )
    if shots is None:
        sim.run()
        return np.asarray(sim.get_final_measurement_records(), dtype=np.bool_)
    chunks: list[np.ndarray] = []
    for _ in range(-(-total // batch_size)):
        sim.clear()
        sim.run()
        chunks.append(np.asarray(sim.get_final_measurement_records(), dtype=np.bool_))
    return np.concatenate(chunks, axis=0)[:total]


def _run_table_records(
    circuit: stim.Circuit, *, shots: int = 1, seed: int = 0
) -> np.ndarray:
    handler = LeakageUint8Tableau().compile_op_handler(circuit=circuit, batch_size=1)
    sim = TablesideSimulator(
        circuit, compiled_op_handler=handler, batch_size=1, seed=seed
    )
    rows: list[np.ndarray] = []
    for b in range(shots):
        if b > 0:
            sim.clear()
        sim.run()
        rows.append(np.asarray(sim.get_final_measurement_records(), dtype=np.bool_)[0])
    return np.vstack(rows)


def _assert_padding_bits_zero(arr: np.ndarray, batch_size: int) -> None:
    rem = batch_size % 8
    if rem == 0 or arr.shape[0] == 0:
        return
    raw = np.ascontiguousarray(arr).view(np.uint8)
    pad_mask = np.uint8(~((1 << rem) - 1) & 0xFF)
    assert not bool((raw[:, -1] & pad_mask).any()), f"dirty padding bits: {raw[:, -1]}"


# ------------------------------------------------------------------ random generators
_H_CLASS = ("H", "SQRT_Y", "SQRT_Y_DAG", "H_NXZ")
_PAULIS = ("X", "Y", "Z")
_EQ2 = ("CX", "XCZ", "SWAP", "CXSWAP", "SWAPCX")
_NEQ2 = ("CZ", "XCX")
_MEAS = ("M", "MX", "R", "RX", "MR", "MRX")
_FLAG = ("MF", "MRF")
_EVENTS1 = ("LEAK", "LEAK", "RET0", "RET1", "RETU", "RST0", "SET1")
_T1 = {
    "LEAK": "U-->2",
    "RET0": "2-->0",
    "RET1": "2-->1",
    "RETU": "2-->U",
    "RST0": "U-->0",
    "SET1": "U-->1",
}
_T2 = {"LEAK2": "U_U-->2_D", "VX2": "U_U-->V_X", "RET2": "2_U-->U_Z"}

_EXTRA_EXACT = (
    ("MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : {a}] 0", False),
    ("MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) (1.0, 3) : {a} {b}] 1 0", False),
    ("X[CONDITIONED_ON_SELF: 2] {a}", False),
    ("Z[CONDITIONED_ON_SELF: U] {a}", False),
    ("Y[CONDITIONED_ON_SELF: U 3] {a}", False),
    ("Y[CONDITIONED_ON_OTHER: 2 : {b}] {a}", False),
    ("X[CONDITIONED_ON_OTHER: U : {b}] {a}", False),
    ("X[CONDITIONED_ON_OTHER: 2 3 : {b} {a}] {a} {b}", False),
    ("X_ERROR[CONDITIONED_ON_SELF: 2](1.0) {a}", False),
    ("Z_ERROR[CONDITIONED_ON_OTHER: 2 : {b}](1.0) {a}", False),
    ("DEPOLARIZE1[CONDITIONED_ON_OTHER: U 2 : {b}](0.75) {a}", False),
    ("DEPOLARIZE2[CONDITIONED_ON_PAIR: (U, 2) (2, U)](0.9375) {a} {b}", False),
    ("DEPOLARIZE2[CONDITIONED_ON_PAIR: (U, U)](0.9375) {a} {b}", False),
    ("DEPOLARIZE2(0.9375) {a} {b}", False),
    ("DEPOLARIZE1(0.75) {a}", False),
    ("E(1.0) X{a} Z{b}", False),
    ("E(1.0) Y{a}\nELSE_CORRELATED_ERROR(1.0) X{b}", False),
    ("MX[LEAKAGE_PROJECTION_Z: (1.0, 2)] {a}", False),
    ("MRX[LEAKAGE_PROJECTION_Z: (1.0, 2)] {a}", False),
    ("M[LEAKAGE_PROJECTION_Z: (1.0, 3)] {a}", False),
    ("HERALDED_ERASE(1.0) {a}", False),
    ("CX rec[-1] {a}", True),
    ("CZ rec[-1] {a} rec[-1] {b}", True),
    ("I[LEAKAGE_TRANSITION_1: (1.0, 2-->3)] {a}", False),
    ("I[LEAKAGE_TRANSITION_1: (1.0, 3-->U) (1.0, U-->2)] {a}", False),
    ("II[LEAKAGE_TRANSITION_2: (1.0, 2_2-->U_U)] {a} {b}", False),
    ("II[LEAKAGE_TRANSITION_2: (1.0, U_2-->2_U) (1.0, 3_U-->0_Z)] {a} {b}", False),
    ("II[LEAKAGE_TRANSITION_2: (1.0, 2_U-->3_Y)] {a} {b}", False),
    ("I[LEAKAGE_DETECTOR: 0] {a}", False),
)


def _random_program(
    rng: np.random.Generator,
    n: int,
    length: int,
    by_construction: bool,
    p_event: float,
) -> list[tuple[str, tuple[int, ...]]]:
    lab = [int(v) for v in rng.integers(0, 2, n)] if by_construction else None
    ops: list[tuple[str, tuple[int, ...]]] = []
    for _ in range(length):
        if rng.random() < p_event:
            if rng.random() < 0.2 and n >= 2:
                a, b = (int(v) for v in rng.choice(n, 2, replace=False))
                k2 = ("LEAK2", "VX2", "RET2")[int(rng.integers(3))]
                ops.append((k2, (a, b)))
            else:
                k1 = _EVENTS1[int(rng.integers(len(_EVENTS1)))]
                ops.append((k1, (int(rng.integers(n)),)))
            continue
        u = rng.random()
        if u < 0.22:
            q = int(rng.integers(n))
            ops.append((_H_CLASS[int(rng.integers(len(_H_CLASS)))], (q,)))
            if lab is not None:
                lab[q] ^= 1
        elif u < 0.30:
            ops.append((_PAULIS[int(rng.integers(3))], (int(rng.integers(n)),)))
        elif u < 0.74:
            a, b = (int(v) for v in rng.choice(n, 2, replace=False))
            if rng.random() < 0.12:
                ops.append(("LSWAP", (a, b)))
                if lab is not None:
                    lab[a], lab[b] = lab[b], lab[a]
            else:
                pool = (
                    _EQ2 + _NEQ2
                    if lab is None
                    else (_EQ2 if lab[a] == lab[b] else _NEQ2)
                )
                ops.append((pool[int(rng.integers(len(pool)))], (a, b)))
        else:
            q = int(rng.integers(n))
            pool_m = _MEAS + _FLAG if p_event > 0 else _MEAS
            ops.append((pool_m[int(rng.integers(len(pool_m)))], (q,)))
            if lab is not None:
                lab[q] = int(rng.integers(2))
    ops.extend(("M", (q,)) for q in range(n))
    return ops


def _tagged_circuit(
    ops: list[tuple[str, tuple[int, ...]]], rng: np.random.Generator
) -> stim.Circuit:
    c = stim.Circuit()
    for kind, qs in ops:
        tagged = rng.random() < 0.5
        if kind in _H_CLASS:
            c.append(kind, qs, tag="CONDITIONED_ON_SELF: U" if tagged else "")
        elif kind == "LSWAP":
            c.append("SWAP", qs, tag="LEAKAGE_SWAP")
        elif kind in _EQ2 or kind in _NEQ2:
            c.append(kind, qs, tag="CONDITIONED_ON_PAIR: (U, U)" if tagged else "")
        elif kind in _FLAG:
            c.append(
                "M" if kind == "MF" else "MR",
                qs,
                tag="LEAKAGE_PROJECTION_Z: (1.0, 2)",
            )
        elif kind in _T1:
            c.append("I", qs, tag=f"LEAKAGE_TRANSITION_1: (1.0, {_T1[kind]})")
        elif kind in _T2:
            c.append("II", qs, tag=f"LEAKAGE_TRANSITION_2: (1.0, {_T2[kind]})")
        else:
            c.append(kind, qs)
    return c


def _explicit_circuit(
    ops: list[tuple[str, tuple[int, ...]]], n: int
) -> stim.Circuit:
    """Explicit skip-gate Stim circuit oracle for deterministic leak events."""
    c = stim.Circuit()
    leaked = [False] * n
    for kind, qs in ops:
        q = qs[0]
        if kind in _H_CLASS or kind in _PAULIS:
            if not leaked[q]:
                c.append(kind, qs)
        elif kind == "LSWAP":
            c.append("SWAP", qs)
            leaked[qs[0]], leaked[qs[1]] = leaked[qs[1]], leaked[qs[0]]
        elif kind in _EQ2 or kind in _NEQ2:
            if not (leaked[qs[0]] or leaked[qs[1]]):
                c.append(kind, qs)
        elif kind in _MEAS:
            c.append(kind, qs)
        elif kind in _FLAG:
            if leaked[q]:
                c.append("R", qs)
                c.append("MPAD", [1])
                c.append("DEPOLARIZE1", qs, 0.75)
            else:
                c.append("M" if kind == "MF" else "MR", qs)
        elif kind == "LEAK":
            leaked[q] = True
        elif kind in ("RET0", "RET1", "RETU"):
            if leaked[q]:
                c.append("R", qs)
                if kind == "RET1":
                    c.append("X", qs)
                if kind == "RETU":
                    c.append("DEPOLARIZE1", qs, 0.75)
                leaked[q] = False
        elif kind in ("RST0", "SET1"):
            if not leaked[q]:
                c.append("R", qs)
                if kind == "SET1":
                    c.append("X", qs)
        elif kind == "LEAK2":
            a, b = qs
            if not (leaked[a] or leaked[b]):
                leaked[a] = True
                c.append("DEPOLARIZE1", [b], 0.75)
        elif kind == "VX2":
            a, b = qs
            if not (leaked[a] or leaked[b]):
                c.append("R", [a])
                c.append("DEPOLARIZE1", [a], 0.75)
                c.append("X", [b])
        elif kind == "RET2":
            a, b = qs
            if leaked[a] and not leaked[b]:
                c.append("R", [a])
                c.append("DEPOLARIZE1", [a], 0.75)
                c.append("Z", [b])
                leaked[a] = False
        else:
            raise AssertionError(kind)
    return c


def _with_extras(
    base: stim.Circuit, n: int, rng: np.random.Generator, p_insert: float
) -> stim.Circuit:
    c = stim.Circuit()
    for inst in base:
        while rng.random() < p_insert:
            text, needs_rec = _EXTRA_EXACT[int(rng.integers(len(_EXTRA_EXACT)))]
            if needs_rec and c.num_measurements == 0:
                continue
            a, b = (int(v) for v in rng.choice(n, 2, replace=False))
            c += stim.Circuit(text.format(a=a, b=b))
        c.append(inst)
    return c


# =========================================================== Section A: Core exact suites
def _run_e0(seed: int, count: int) -> None:
    rng = np.random.default_rng(seed)
    for i in range(count):
        n = int(rng.integers(2, 6))
        ops = _random_program(rng, n, int(rng.integers(5, 30)), True, 0.0)
        c = _tagged_circuit(ops, rng)
        ref = _explicit_circuit(ops, n)
        assert c.num_measurements <= 64
        a = _affine(_run_skip_records(c, seed=1000 + i))
        b = _affine(ref.compile_sampler(seed=5000 + i).sample(_B))
        assert a == b, f"E0 mismatch at i={i}:\n{c}"


def _run_e1(
    seed: int, count: int, by_construction: bool
) -> tuple[dict[str, int], dict[tuple[str, str], int]]:
    rng = np.random.default_rng(seed)
    counts: dict[str, int] = {"accepted": 0, "rejected": 0}
    mism: dict[tuple[str, str], int] = {
        ("accepted", "skip!=coset"): 0,
        ("accepted", "coset!=explicit"): 0,
        ("rejected", "skip!=coset"): 0,
        ("rejected", "coset!=explicit"): 0,
    }
    for i in range(count):
        n = int(rng.integers(2, 6))
        ops = _random_program(rng, n, int(rng.integers(6, 34)), by_construction, 0.22)
        c = _tagged_circuit(ops, rng)
        if c.num_measurements > 64:
            continue
        ok = check_frame_exact(c).ok
        if by_construction:
            assert ok
        key = "accepted" if ok else "rejected"
        counts[key] += 1
        a = _affine(_run_skip_records(c, seed=100 + i, require_certificate=False))
        b = _affine(_run_coset_records(c, seed=9000 + i))
        e = _affine(_explicit_circuit(ops, n).compile_sampler(seed=7000 + i).sample(_B))
        mism[(key, "skip!=coset")] += int(a != b)
        mism[(key, "coset!=explicit")] += int(b != e)
    return counts, mism


def _run_e1n(seed: int, count: int) -> tuple[int, int]:
    rng = np.random.default_rng(seed)
    bad = 0
    total = 0
    for i in range(count):
        n = int(rng.integers(2, 6))
        ops = _random_program(rng, n, int(rng.integers(6, 34)), True, 0.22)
        c = _tagged_circuit(ops, rng)
        if c.num_measurements > 64:
            continue
        total += 1
        a = _affine(_run_skip_records(c, seed=300 + i, nominal_reference=True))
        e = _affine(_explicit_circuit(ops, n).compile_sampler(seed=400 + i).sample(_B))
        bad += int(a != e)
    return bad, total


def _run_f1(seed: int, count: int) -> set[str]:
    rng = np.random.default_rng(seed)
    used: set[str] = set()
    for i in range(count):
        n = int(rng.integers(2, 6))
        ops = _random_program(rng, n, int(rng.integers(6, 26)), True, 0.22)
        c = _with_extras(_tagged_circuit(ops, rng), n, rng, 0.3)
        if c.num_measurements > 64:
            continue
        rep = check_frame_exact(c)
        assert rep.ok, [str(v) for v in rep.violations]
        used.update(inst.tag.split(":")[0] + "@" + inst.name for inst in c if inst.tag)
        a = _affine(_run_skip_records(c, seed=100 + i))
        b = _affine(_run_coset_records(c, seed=9000 + i))
        assert a == b, f"F1 mismatch at i={i}:\n{c}"
    return used


def test_e0_leak_free_vs_stim_fast() -> None:
    _run_e0(seed=777, count=60)


@pytest.mark.slow
def test_e0_leak_free_vs_stim_slow() -> None:
    _run_e0(seed=777, count=600)


def test_e1_deterministic_leak_vs_coset_and_explicit_fast() -> None:
    counts, mism = _run_e1(seed=778, count=120, by_construction=True)
    assert counts["accepted"] > 0
    assert mism[("accepted", "skip!=coset")] == 0
    assert mism[("accepted", "coset!=explicit")] == 0


@pytest.mark.slow
def test_e1_deterministic_leak_vs_coset_and_explicit_slow() -> None:
    counts, mism = _run_e1(seed=778, count=1500, by_construction=True)
    assert counts["accepted"] > 1000
    assert mism[("accepted", "skip!=coset")] == 0
    assert mism[("accepted", "coset!=explicit")] == 0


def test_e1x_uncertified_fixed_counterexample() -> None:
    """Triangle CZ graph state fails cert (LABEL_CONFLICT) with even/odd disjoint support."""
    tri = stim.Circuit("R 0 1 2\nH 0 1 2\nCZ 0 1 1 2 0 2\nH 0 1 2\nM 0 1 2")
    rep = check_frame_exact(tri)
    assert not rep.ok
    assert any(v.code == "LABEL_CONFLICT" for v in rep.violations)
    a_skip = _affine(_run_skip_records(tri, seed=1, require_certificate=False))
    a_coset = _affine(_run_coset_records(tri, seed=2))
    assert a_skip == (0, [3, 5])
    assert a_coset == (1, [3, 5])


def test_e1x_uncertified_fuzz_fast() -> None:
    counts, mism = _run_e1(seed=779, count=200, by_construction=False)
    assert counts["accepted"] > 0 and counts["rejected"] > 0
    assert mism[("accepted", "skip!=coset")] == 0
    assert mism[("accepted", "coset!=explicit")] == 0
    assert mism[("rejected", "coset!=explicit")] == 0
    assert mism[("rejected", "skip!=coset")] >= 1


@pytest.mark.slow
def test_e1x_uncertified_fuzz_slow() -> None:
    counts, mism = _run_e1(seed=779, count=2500, by_construction=False)
    assert counts["accepted"] > 0 and counts["rejected"] > 0
    assert mism[("accepted", "skip!=coset")] == 0
    assert mism[("accepted", "coset!=explicit")] == 0
    assert mism[("rejected", "coset!=explicit")] == 0
    assert mism[("rejected", "skip!=coset")] >= 5


def test_e1n_nominal_reference_control_fast() -> None:
    """Power control: keeping nominal reference under gate skipping breaks records."""
    fixed = stim.Circuit("R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nX 0\nM 0")
    skip_good = _run_skip_records(fixed, batch_size=16, seed=1)
    skip_nom = _run_skip_records(fixed, batch_size=16, seed=1, nominal_reference=True)
    assert not bool(skip_good.any())
    assert bool(skip_nom.all())

    bad, total = _run_e1n(seed=780, count=60)
    assert total > 40
    assert bad >= 5


@pytest.mark.slow
def test_e1n_nominal_reference_control_slow() -> None:
    bad, total = _run_e1n(seed=780, count=600)
    assert total > 400
    assert bad >= 50


def test_f1_full_grammar_deterministic_fast() -> None:
    used = _run_f1(seed=2026, count=120)
    assert len(used) >= 29


@pytest.mark.slow
def test_f1_full_grammar_deterministic_slow() -> None:
    used = _run_f1(seed=2026, count=1500)
    assert len(used) >= 29


# ========================================================= Section A: Statistical suites
_F3_CASES = (
    (
        "LEAKAGE_CONTROLLED_ERROR, exclusive branches",
        """R 0 1 2
           H 1
           I[LEAKAGE_TRANSITION_1: (0.5, U-->2) (0.2, U-->3)] 0
           II[LEAKAGE_CONTROLLED_ERROR: (0.3, 2-->X) (0.4, 2-->Z) (0.6, 3-->Y)] 0 1 0 2
           H 1
           M 1 2
           M[LEAKAGE_PROJECTION_Z: (1.0, 2) (1.0, 3)] 0""",
        """R 0 1 2
           H 1
           I[LEAKAGE_TRANSITION_1: (0.5, U-->2) (0.2, U-->3)] 0
           PAULI_CHANNEL_1[CONDITIONED_ON_OTHER: 2 : 0](0.3, 0, 0.4) 1
           Y_ERROR[CONDITIONED_ON_OTHER: 3 : 0](0.6) 1
           PAULI_CHANNEL_1[CONDITIONED_ON_OTHER: 2 : 0](0.3, 0, 0.4) 2
           Y_ERROR[CONDITIONED_ON_OTHER: 3 : 0](0.6) 2
           H 1
           M 1 2
           M[LEAKAGE_PROJECTION_Z: (1.0, 2) (1.0, 3)] 0""",
    ),
    (
        "LEAKAGE_CONTROLLED_ERROR on leaked second qubit",
        """R 0 1
           X_ERROR(0.3) 1
           I[LEAKAGE_TRANSITION_1: (0.5, U-->2)] 0 1
           II[LEAKAGE_CONTROLLED_ERROR: (0.7, 2-->X)] 0 1
           M 1
           M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0""",
        """R 0 1
           X_ERROR(0.3) 1
           I[LEAKAGE_TRANSITION_1: (0.5, U-->2)] 0 1
           X_ERROR[CONDITIONED_ON_OTHER: 2 : 0](0.7) 1
           M 1
           M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0""",
    ),
    (
        "LEAKAGE_TRANSITION_1 on I (replaces LEAKAGE_TRANSITION_Z)",
        """R 0 1
           X_ERROR(0.4) 0
           H 1
           CX 1 0
           I[LEAKAGE_TRANSITION_1: (0.5, 0-->2) (0.3, 1-->2) (0.2, 1-->0)] 0
           CX 1 0
           I[LEAKAGE_TRANSITION_1: (0.6, 2-->1) (0.3, 2-->3)] 0
           H 1
           M 1
           M[LEAKAGE_PROJECTION_Z: (1.0, 2) (1.0, 3)] 0
           M 0""",
        """R 0 1
           X_ERROR(0.4) 0
           H 1
           CX 1 0
           I[LEAKAGE_TRANSITION_1: (0.5, 0-->2) (0.3, 1-->2) (0.2, 1-->0)] 0
           CX 1 0
           I[LEAKAGE_TRANSITION_1: (0.6, 2-->1) (0.3, 2-->3)] 0
           H 1
           M 1
           M[LEAKAGE_PROJECTION_Z: (1.0, 2) (1.0, 3)] 0
           M 0""",
    ),
    (
        "R then LEAKAGE_TRANSITION_1 (replaces R[LEAKAGE_TRANSITION_Z])",
        """R 0 1
           X_ERROR(0.4) 0
           I[LEAKAGE_TRANSITION_1: (0.3, U-->2)] 0
           CX 0 1
           R 0
           I[LEAKAGE_TRANSITION_1: (0.5, 0-->2) (0.5, 2-->1)] 0
           CX 0 1
           M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0
           M 0 1""",
        """R 0 1
           X_ERROR(0.4) 0
           I[LEAKAGE_TRANSITION_1: (0.3, U-->2)] 0
           CX 0 1
           R 0
           I[LEAKAGE_TRANSITION_1: (0.5, 0-->2) (0.5, 2-->1)] 0
           CX 0 1
           M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0
           M 0 1""",
    ),
)


def _histogram_p(a: np.ndarray, b: np.ndarray, stats_mod: Any) -> tuple[float, int]:
    m = a.shape[1]
    w = (1 << np.arange(m, dtype=np.int64))
    ha = np.bincount(a.astype(np.int64) @ w, minlength=1 << m)
    hb = np.bincount(b.astype(np.int64) @ w, minlength=1 << m)
    big = (ha + hb) >= 20
    table = np.vstack(
        [np.append(ha[big], ha[~big].sum()), np.append(hb[big], hb[~big].sum())]
    )
    table = table[:, table.sum(0) > 0]
    if table.shape[1] < 2:
        return 1.0, int(table.shape[1])
    return float(stats_mod.chi2_contingency(table)[1]), int(table.shape[1])


def _run_f3(shots: int, wrong_threshold: float) -> None:
    stats = pytest.importorskip("scipy.stats")
    for i, (label, flip_text, coset_text) in enumerate(_F3_CASES):
        cf, cc = stim.Circuit(flip_text), stim.Circuit(coset_text)
        assert check_frame_exact(cf).ok
        assert cf.num_measurements == cc.num_measurements
        a = _run_skip_records(cf, shots=shots, seed=50 + i)
        b = _run_coset_records(cc, shots=shots, seed=60 + i)
        p, _ = _histogram_p(a, b, stats)
        assert p > 1e-4, f"F3 case {label!r} failed: p={p}"
        # Only case 4 (R then LEAKAGE_TRANSITION_1) skips a two-qubit gate with observable
        # divergence under the _mask_unitaries=False power control.
        if i == 3:
            w = _run_skip_records(cf, shots=shots, seed=70 + i, mask_unitaries=False)
            p_wrong, _ = _histogram_p(w, b, stats)
            assert p_wrong < wrong_threshold, f"F3 control too weak: p_wrong={p_wrong}"


def test_f3_flipside_only_tags_fast() -> None:
    _run_f3(shots=20_480, wrong_threshold=1e-6)


@pytest.mark.slow
def test_f3_flipside_only_tags_slow() -> None:
    _run_f3(shots=204_800, wrong_threshold=1e-12)


_STAT_H = ("H", "SQRT_Y", "SQRT_Y_DAG")
_STAT_EQ2 = ("CX", "XCZ", "SWAP")
_STAT_NEQ2 = ("CZ", "XCX")
_T1_TAGS = (
    "LEAKAGE_TRANSITION_1: ({p}, U-->2)",
    "LEAKAGE_TRANSITION_1: ({p}, U-->2) ({q}, U-->3)",
    "LEAKAGE_TRANSITION_1: ({p}, 1-->2) ({q}, 0-->2)",
    "LEAKAGE_TRANSITION_1: ({p}, 1-->3)",
    "LEAKAGE_TRANSITION_1: ({p}, 0-->1) ({q}, 1-->0)",
    "LEAKAGE_TRANSITION_1: ({p}, 2-->U) ({q}, 2-->3) ({p}, 3-->0)",
    "LEAKAGE_TRANSITION_1: ({p}, 2-->0) ({q}, 2-->1) ({p}, 3-->2)",
    "LEAKAGE_TRANSITION_1: ({p}, U-->0)",
)
_T2_TAGS = (
    "LEAKAGE_TRANSITION_2: ({p}, U_U-->2_D)",
    "LEAKAGE_TRANSITION_2: ({p}, U_U-->2_D) ({q}, U_U-->X_Z)",
    "LEAKAGE_TRANSITION_2: ({p}, 2_U-->U_Y) ({q}, 2_U-->3_X)",
    "LEAKAGE_TRANSITION_2: ({p}, 1_U-->2_U) ({q}, 0_U-->X_U)",
    "LEAKAGE_TRANSITION_2: ({p}, U_1-->U_2) ({q}, 3_U-->0_1)",
)
_M_TAGS = (
    "LEAKAGE_PROJECTION_Z: (1.0, 2)",
    "LEAKAGE_PROJECTION_Z: (0.8, 2) (0.3, 3)",
    "LEAKAGE_PROJECTION_Z: (0.1, 0) (0.85, 1) (0.6, 2)",
)
_NOISE1 = ("X_ERROR", "Z_ERROR", "DEPOLARIZE1")
_EXTRA_STAT = (
    ("I[LEAKAGE_TRANSITION_1: ({p}, U-->2) ({q}, 1-->3)] {a}", 0),
    ("I[LEAKAGE_TRANSITION_1: ({p}, U-->0) ({q}, 0-->2)] {a}", 0),
    ("I[LEAKAGE_TRANSITION_1: ({p}, 1-->0) ({q}, U-->1)] {a}", 0),
    ("II[LEAKAGE_TRANSITION_2: ({p}, U_U-->2_D) ({q}, 1_U-->X_3)] {a} {b}", 0),
    ("II[LEAKAGE_TRANSITION_2: ({p}, U_0-->V_Y) ({q}, U_U-->Z_1)] {a} {b}", 0),
    ("MPAD[LEAKAGE_MEASUREMENT: ({p}, 0) ({q}, 1) (0.9, 2) : {a}] 0", 1),
    ("MPAD[LEAKAGE_MEASUREMENT: (0.8, 2) (0.3, 3) : {a}] 1", 1),
    ("X_ERROR[CONDITIONED_ON_SELF: 1]({p}) {a}", 0),
    ("Z[CONDITIONED_ON_SELF: 0 2] {a}", 0),
    ("I[CONDITIONED_ON_SELF: 0 1] {a}", 0),
    ("X[CONDITIONED_ON_OTHER: 1 : {b}] {a}", 0),
    ("Y_ERROR[CONDITIONED_ON_OTHER: 2 3 : {b}]({p}) {a}", 0),
    ("DEPOLARIZE1[CONDITIONED_ON_OTHER: U : {b}]({p}) {a}", 0),
    ("DEPOLARIZE2[CONDITIONED_ON_PAIR: (0, U) (2, 1)]({p}) {a} {b}", 0),
    (
        "PAULI_CHANNEL_2[CONDITIONED_ON_PAIR: (U, 2) (3, U)]"
        "(0.1, 0, 0, 0.2, 0, 0, 0.1, 0, 0, 0, 0.1, 0, 0, 0, 0.1) {a} {b}",
        0,
    ),
    (
        "E({p}) X{a} Z{b}\nELSE_CORRELATED_ERROR({q}) Y{a}\n"
        "ELSE_CORRELATED_ERROR({p}) Z{a} X{b}",
        0,
    ),
    ("E({p}) Y{a}", 0),
    ("MX[LEAKAGE_PROJECTION_Z: (0.1, 0) (0.8, 1) (0.7, 2)] {a}", 1),
    ("MRX[LEAKAGE_PROJECTION_Z: (1.0, 2) (0.5, 3)] {a}", 1),
    ("HERALDED_ERASE({p}) {a}", 1),
    ("M {a}\nCZ rec[-1] {b}", 1),
)


def _random_noisy_program(
    rng: np.random.Generator, n: int, length: int, extra: bool
) -> stim.Circuit:
    lab = [int(v) for v in rng.integers(0, 2, n)]
    c = stim.Circuit()
    budget = 9 - n

    def pq() -> dict[str, float]:
        return {
            "p": round(float(rng.uniform(0.15, 0.5)), 3),
            "q": round(float(rng.uniform(0.1, 0.4)), 3),
        }

    for _ in range(length):
        if extra and rng.random() < 0.22:
            text, bits = _EXTRA_STAT[int(rng.integers(len(_EXTRA_STAT)))]
            if bits <= budget:
                budget -= bits
                a, b = (int(v) for v in rng.choice(n, 2, replace=False))
                c += stim.Circuit(text.format(a=a, b=b, **pq()))
                if text.startswith(("MX", "MRX", "M ")):
                    lab[a] = int(rng.integers(2))
            continue
        u = rng.random()
        if u < 0.14:
            tag = _T1_TAGS[int(rng.integers(len(_T1_TAGS)))].format(**pq())
            c.append("I", [int(rng.integers(n))], tag=tag)
        elif u < 0.22:
            a, b = (int(v) for v in rng.choice(n, 2, replace=False))
            tag = _T2_TAGS[int(rng.integers(len(_T2_TAGS)))].format(**pq())
            c.append("II", [a, b], tag=tag)
        elif u < 0.30:
            c.append(
                _NOISE1[int(rng.integers(3))],
                [int(rng.integers(n))],
                float(rng.uniform(0.1, 0.4)),
            )
        elif u < 0.36:
            a, b = (int(v) for v in rng.choice(n, 2, replace=False))
            c.append("DEPOLARIZE2", [a, b], float(rng.uniform(0.2, 0.6)))
        elif u < 0.52:
            q = int(rng.integers(n))
            c.append(_STAT_H[int(rng.integers(len(_STAT_H)))], [q])
            lab[q] ^= 1
        elif u < 0.57:
            c.append("XYZ"[int(rng.integers(3))], [int(rng.integers(n))])
        elif u < 0.85:
            a, b = (int(v) for v in rng.choice(n, 2, replace=False))
            if rng.random() < 0.1:
                c.append("SWAP", [a, b], tag="LEAKAGE_SWAP")
                lab[a], lab[b] = lab[b], lab[a]
            else:
                pool = _STAT_EQ2 if lab[a] == lab[b] else _STAT_NEQ2
                tag = "CONDITIONED_ON_PAIR: (U, U)" if rng.random() < 0.5 else ""
                c.append(pool[int(rng.integers(len(pool)))], [a, b], tag=tag)
        else:
            q = int(rng.integers(n))
            v = rng.random()
            if v < 0.25 or budget <= 0:
                c.append("R" if v < 0.6 else "RX", [q])
            else:
                budget -= 1
                if v < 0.5:
                    c.append(
                        "M" if rng.random() < 0.5 else "MR",
                        [q],
                        tag=_M_TAGS[int(rng.integers(len(_M_TAGS)))],
                    )
                elif v < 0.65:
                    c.append("M", [q], float(rng.uniform(0.05, 0.3)))
                    if rng.random() < 0.5:
                        c.append("CX", [stim.target_rec(-1), int(rng.integers(n))])
                else:
                    c.append(("M", "MX", "MR", "MRX")[int(rng.integers(4))], [q])
            lab[q] = int(rng.integers(2))
    for q in range(n):
        m_tag = _M_TAGS[int(rng.integers(len(_M_TAGS)))] if rng.random() < 0.5 else ""
        c.append("M", [q], tag=m_tag)
    return c


def _run_e2(
    num_circuits: int, shots: int, extra: bool, min_wrong_hits: int
) -> None:
    stats = pytest.importorskip("scipy.stats")
    rng = np.random.default_rng(4242 + int(extra))
    ps: list[float] = []
    ps_wrong: list[float] = []
    for i in range(num_circuits):
        n = int(rng.integers(2, 5))
        c = _random_noisy_program(rng, n, int(rng.integers(12, 40)), extra)
        assert check_frame_exact(c).ok and c.num_measurements <= 9
        a = _run_skip_records(c, shots=shots, seed=10 + i)
        b = _run_coset_records(c, shots=shots, seed=5000 + i)
        w = _run_skip_records(c, shots=shots, seed=9000 + i, mask_unitaries=False)
        ps.append(_histogram_p(a, b, stats)[0])
        ps_wrong.append(_histogram_p(w, b, stats)[0])
    ps_arr = np.array(ps)
    wrong_hits = int((np.array(ps_wrong) < 1e-6).sum())
    assert float(ps_arr.min()) > 1e-4, f"low min p: {ps_arr.min()}"
    ks_p = float(stats.kstest(ps_arr, "uniform")[1])
    assert ks_p > 0.01, f"KS p-value too low: {ks_p}"
    assert wrong_hits >= min_wrong_hits, (
        f"wrong-engine hits {wrong_hits}/{num_circuits} < {min_wrong_hits}"
    )


def test_e2_random_stat_histograms_fast() -> None:
    _run_e2(num_circuits=8, shots=16_384, extra=False, min_wrong_hits=4)


@pytest.mark.slow
def test_e2_random_stat_histograms_slow() -> None:
    _run_e2(num_circuits=80, shots=102_400, extra=False, min_wrong_hits=40)


def test_e2f_full_grammar_stat_histograms_fast() -> None:
    _run_e2(num_circuits=10, shots=16_384, extra=True, min_wrong_hits=3)


@pytest.mark.slow
def test_e2f_full_grammar_stat_histograms_slow() -> None:
    _run_e2(num_circuits=150, shots=102_400, extra=True, min_wrong_hits=60)


def _two_sample_z(
    k1: np.ndarray, n1: int, k2: np.ndarray, n2: int
) -> np.ndarray:
    p = (k1 + k2) / (n1 + n2)
    var = p * (1.0 - p) * (1.0 / n1 + 1.0 / n2)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(var > 0, (k1 / n1 - k2 / n2) / np.sqrt(var), 0.0)


def _detector_metrics(
    a: tuple[np.ndarray, np.ndarray],
    b: tuple[np.ndarray, np.ndarray],
    stats_mod: Any,
) -> tuple[float, float, float, float, float]:
    (da, oa), (db, ob) = a, b
    na, nb = len(da), len(db)
    d = da.shape[1]
    z1 = _two_sample_z(da.sum(0), na, db.sum(0), nb)
    chi1 = float((z1**2).sum())
    chi2_dof = chi1 / d
    p_det = float(stats_mod.chi2.sf(chi1, d))
    fa, fb = da.astype(np.float32), db.astype(np.float32)
    ca, cb = fa.T @ fa, fb.T @ fb
    iu = np.triu_indices(d, 1)
    z2 = _two_sample_z(ca[iu], na, cb[iu], nb)
    inf = (ca[iu] + cb[iu]) >= 20
    mean_z2 = float((z2[inf] ** 2).mean()) if bool(inf.any()) else 1.0
    wa, wb = da.sum(1), db.sum(1)
    top = int(max(wa.max(), wb.max())) + 1
    ha, hb = np.bincount(wa, minlength=top), np.bincount(wb, minlength=top)
    keep = (ha + hb) >= 10
    p_w = float(stats_mod.chi2_contingency(np.vstack([ha[keep], hb[keep]]))[1])
    zo = _two_sample_z(oa.sum(0), na, ob.sum(0), nb)
    return chi2_dof, p_det, mean_z2, p_w, float(np.abs(zo).max())


def _sample_det_obs_skip(
    circuit: stim.Circuit, shots: int, seed: int, *, mask_unitaries: bool = True
) -> tuple[np.ndarray, np.ndarray]:
    nb = shots // _B
    sim = _make_skip_sim(circuit, _B, seed=seed, mask_unitaries=mask_unitaries)
    dets: list[np.ndarray] = []
    obs: list[np.ndarray] = []
    for _ in range(nb):
        sim.clear()
        sim.run()
        dets.append(np.array(sim.get_detector_flips(), dtype=np.bool_).T.copy())
        obs.append(np.array(sim.get_observable_flips(), dtype=np.bool_).T.copy())
    return np.concatenate(dets, axis=0), np.concatenate(obs, axis=0)


def _sample_det_obs_coset(
    circuit: stim.Circuit, shots: int, seed: int
) -> tuple[np.ndarray, np.ndarray]:
    nb = shots // _B
    handler = LeakageUint8Coset().compile_op_handler(circuit=circuit, batch_size=_B)
    sim = CosetsideSimulator(circuit, compiled_op_handler=handler, batch_size=_B, seed=seed)
    dets: list[np.ndarray] = []
    obs: list[np.ndarray] = []
    for _ in range(nb):
        sim.clear()
        sim.run()
        dets.append(np.asarray(sim.get_detector_flips(), dtype=np.bool_).copy())
        obs.append(np.asarray(sim.get_observable_flips(), dtype=np.bool_).copy())
    return np.concatenate(dets, axis=0), np.concatenate(obs, axis=0)


def _assert_surface_code_match(
    circuit: stim.Circuit,
    shots: int,
    *,
    z2_lo: float,
    z2_hi: float,
    wrong_chi2_min: float,
    wrong_z2_min: float,
    wrong_pw_max: float,
) -> None:
    stats = pytest.importorskip("scipy.stats")
    assert check_frame_exact(circuit).ok
    a = _sample_det_obs_skip(circuit, shots, seed=1)
    w = _sample_det_obs_skip(circuit, shots, seed=3, mask_unitaries=False)
    b = _sample_det_obs_coset(circuit, shots, seed=4)
    _, p_det, mean_z2, p_w, max_zo = _detector_metrics(a, b, stats)
    assert p_det > 1e-3, f"p_det={p_det}"
    assert z2_lo <= mean_z2 <= z2_hi, f"mean_z2={mean_z2}"
    assert p_w > 1e-3, f"p_w={p_w}"
    assert max_zo < 4.0, f"max|z_obs|={max_zo}"
    w_chi2, _, w_z2, w_pw, _ = _detector_metrics(w, b, stats)
    assert w_chi2 > wrong_chi2_min, f"wrong chi2/dof={w_chi2}"
    assert w_z2 > wrong_z2_min, f"wrong mean_z2={w_z2}"
    assert w_pw < wrong_pw_max, f"wrong p_w={w_pw}"


def test_e3_bench_surface_code_fast() -> None:
    pytest.importorskip("scipy.stats")
    mod = _load_repo_module("benchmarks/_circuits.py")
    c = mod.build_leakage_surface_code(3, 3, p_pauli=0.002, p_leak=0.02)
    _assert_surface_code_match(
        c, 16_384, z2_lo=0.65, z2_hi=1.35, wrong_chi2_min=20.0, wrong_z2_min=10.0, wrong_pw_max=1e-6
    )


@pytest.mark.slow
@pytest.mark.parametrize(
    ("d", "rounds", "p_pauli", "p_leak", "shots"),
    [(3, 3, 0.002, 0.02, 307_200), (5, 5, 0.002, 0.01, 409_600)],
)
def test_e3_bench_surface_code_slow(
    d: int, rounds: int, p_pauli: float, p_leak: float, shots: int
) -> None:
    pytest.importorskip("scipy.stats")
    mod = _load_repo_module("benchmarks/_circuits.py")
    c = mod.build_leakage_surface_code(d, rounds, p_pauli=p_pauli, p_leak=p_leak)
    _assert_surface_code_match(
        c, shots, z2_lo=0.8, z2_hi=1.2, wrong_chi2_min=500.0, wrong_z2_min=200.0, wrong_pw_max=1e-12
    )


@pytest.mark.parametrize(
    ("kind", "ec_sched"),
    [("static", 4), ("moonwalking", 8)],
)
def test_e4_paper_circuits_fast(kind: str, ec_sched: int) -> None:
    pytest.importorskip("scipy.stats")
    mod = _load_repo_module("examples/paper_circuits.py")
    c = mod.paper_circuit(kind, 3, 10, 2e-4, 0.01, ec_sched)
    _assert_surface_code_match(
        c, 16_384, z2_lo=0.65, z2_hi=1.35, wrong_chi2_min=20.0, wrong_z2_min=10.0, wrong_pw_max=1e-6
    )


@pytest.mark.slow
@pytest.mark.parametrize(
    ("kind", "ec_sched", "d", "rounds", "shots"),
    [
        ("static", 4, 3, 10, 409_600),
        ("static", 8, 3, 10, 409_600),
        ("moonwalking", 4, 3, 10, 409_600),
        ("moonwalking", 8, 3, 10, 409_600),
        ("moonwalking", 8, 5, 16, 204_800),
    ],
)
def test_e4_paper_circuits_slow(
    kind: str, ec_sched: int, d: int, rounds: int, shots: int
) -> None:
    pytest.importorskip("scipy.stats")
    mod = _load_repo_module("examples/paper_circuits.py")
    c = mod.paper_circuit(kind, d, rounds, 2e-4, 0.01, ec_sched)
    _assert_surface_code_match(
        c, shots, z2_lo=0.8, z2_hi=1.2, wrong_chi2_min=500.0, wrong_z2_min=200.0, wrong_pw_max=1e-12
    )


# =============================================== Section B: Fast regression & edge tests
@pytest.mark.parametrize(
    ("gate_line", "basis_prep", "meas_gate", "expected"),
    [
        ("CX rec[-1] 0", "R 0", "M 0", True),
        ("CX rec[-1] 0", "RX 0", "MX 0", False),
        ("CY rec[-1] 0", "R 0", "M 0", True),
        ("CY rec[-1] 0", "RX 0", "MX 0", True),
        ("CZ rec[-1] 0", "R 0", "M 0", False),
        ("CZ rec[-1] 0", "RX 0", "MX 0", True),
        ("CZ 0 rec[-1]", "R 0", "M 0", False),
        ("CZ 0 rec[-1]", "RX 0", "MX 0", True),
        ("XCZ 0 rec[-1]", "R 0", "M 0", True),
        ("XCZ 0 rec[-1]", "RX 0", "MX 0", False),
        ("YCZ 0 rec[-1]", "R 0", "M 0", True),
        ("YCZ 0 rec[-1]", "RX 0", "MX 0", True),
    ],
)
def test_bug1_classical_feedback_twist_all_six_directions(
    gate_line: str, basis_prep: str, meas_gate: str, expected: bool
) -> None:
    """BUG-1: constant Pauli twist when static_reference[ref_idx] == True."""
    circuit = stim.Circuit(
        f"{basis_prep}\nMPAD 1\n{gate_line}\n{meas_gate}\nDETECTOR rec[-1]"
    )
    recs_s = _run_skip_records(circuit, batch_size=13, seed=1)
    recs_c = _run_coset_records(circuit, batch_size=13, seed=2)
    recs_stim = circuit.compile_sampler(seed=3).sample(13)
    np.testing.assert_array_equal(recs_s[:, 0], np.ones(13, dtype=np.bool_))
    np.testing.assert_array_equal(recs_s[:, 1], np.full(13, expected, dtype=np.bool_))
    np.testing.assert_array_equal(recs_s, recs_c)
    np.testing.assert_array_equal(recs_s, recs_stim)


def test_bug1_all_nonzero_reference_sources_and_leaked_skip() -> None:
    """BUG-1 across MPAD 1, MPAD[LM] 1, M/MR/MX/MRX !0, M[LPZ] !0, mixed pairs, & leaked skip."""
    # Source ops that set static_reference bit to True:
    sources = (
        "R 0 1\nMPAD 1\nCX rec[-1] 1\nM 1",
        "R 0 1\nMPAD(1.0) 1\nCX rec[-1] 1\nM 1",
        "R 0 1\nMPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 0] 1\nCX rec[-1] 1\nM 1",
        "R 0 1\nM !0\nCX rec[-1] 1\nM 1",
        "R 0 1\nMR !0\nCX rec[-1] 1\nM 1",
        "RX 0\nR 1\nMX !0\nCX rec[-1] 1\nM 1",
        "RX 0\nR 1\nMRX !0\nCX rec[-1] 1\nM 1",
        "R 0 1\nM[LEAKAGE_PROJECTION_Z: (1.0, 2)] !0\nCX rec[-1] 1\nM 1",
        "R 0 1\nMPAD 0 1\nCX rec[-2] 0 rec[-1] 1\nM 0 1",
        "R 0\nMPAD 1 1\nCX rec[-2] 0 rec[-1] 0\nM 0",
        "RX 0 1\nMPAD 0 1\nCZ rec[-2] 0 rec[-1] 1\nMX 0 1",
        "RX 0 1\nMPAD 1\nCZ rec[-1] 0 1 rec[-1]\nMX 0 1",
    )
    for src in sources:
        c = stim.Circuit(src)
        a = _run_skip_records(c, batch_size=11, seed=7)
        b = _run_coset_records(c, batch_size=11, seed=8)
        np.testing.assert_array_equal(a, b, err_msg=f"Mismatch on:\n{src}")

    # MPAD(0.5) 1: deterministic XOR m1 == m0 (random bit propagates faithfully!)
    c_noisy_mpad = stim.Circuit("R 0\nMPAD(0.5) 1\nCX rec[-1] 0\nM 0")
    assert _affine(_run_skip_records(c_noisy_mpad, batch_size=256, seed=1)) == _affine(
        _run_coset_records(c_noisy_mpad, batch_size=256, seed=2)
    )

    # Noisy inverted measurement feedback
    c_inv = stim.Circuit("R 0 1\nM(0.5) !0\nCX rec[-1] 1\nM 1")
    recs = _run_skip_records(c_inv, batch_size=256, seed=9)
    np.testing.assert_array_equal(recs[:, 0], recs[:, 1])
    assert _affine(recs) == _affine(_run_coset_records(c_inv, batch_size=256, seed=10))

    # Leaked target skips BOTH m_flip AND constant static_reference twist!
    c_leak = stim.Circuit(
        "R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nMPAD 1\nCX rec[-1] 0\nM 0"
    )
    rec_l = _run_skip_records(c_leak, batch_size=9, seed=3)
    rec_c = _run_coset_records(c_leak, batch_size=9, seed=4)
    np.testing.assert_array_equal(rec_l[:, 0], np.ones(9, dtype=np.bool_))
    np.testing.assert_array_equal(rec_l[:, 1], np.zeros(9, dtype=np.bool_))
    np.testing.assert_array_equal(rec_l, rec_c)

    # Randomized classical feedback parity (mixes MPAD 1 and M !q across all 6 forms).
    rng = np.random.default_rng(1234)
    for i in range(25):
        c = stim.Circuit("R 0 1 2\n")
        for _ in range(10):
            u = rng.random()
            q = int(rng.integers(3))
            if u < 0.25:
                c.append("MPAD", [int(rng.integers(2))])
            elif u < 0.45:
                c.append("M", [stim.target_inv(q) if rng.random() < 0.5 else q])
            elif u < 0.60:
                c.append(
                    "I",
                    [q],
                    tag="LEAKAGE_TRANSITION_1: (1.0, U-->2)"
                    if rng.random() < 0.5
                    else "LEAKAGE_TRANSITION_1: (1.0, 2-->0)",
                )
            elif c.num_measurements > 0:
                k = -int(rng.integers(1, min(4, c.num_measurements) + 1))
                form = int(rng.integers(6))
                if form == 0:
                    c.append("CX", [stim.target_rec(k), q])
                elif form == 1:
                    c.append("CY", [stim.target_rec(k), q])
                elif form == 2:
                    c.append("CZ", [stim.target_rec(k), q])
                elif form == 3:
                    c.append("CZ", [q, stim.target_rec(k)])
                elif form == 4:
                    c.append("XCZ", [q, stim.target_rec(k)])
                else:
                    c.append("YCZ", [q, stim.target_rec(k)])
            if rng.random() < 0.3:
                c.append("H", [q])
        c += stim.Circuit("M 0 1 2")
        assert _affine(_run_skip_records(c, batch_size=256, seed=i)) == _affine(
            _run_coset_records(c, batch_size=256, seed=100 + i)
        )


@pytest.mark.parametrize(
    "text",
    [
        "R 0\nCX rec[-1] 0",
        "R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nCX rec[-1] 0",
        "R 0\nMPAD 1\nCX rec[-2] 0",
        "R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nMPAD 1\nCX rec[-2] 0",
        "R 0\nMPAD 1 0\nCZ rec[-5] 0",
        "R 0\nMPAD 1\nCX[CONDITIONED_ON_PAIR: (0, 0)] rec[-2] 0",
    ],
)
def test_out_of_range_rec_raises_index_error_no_wraparound(text: str) -> None:
    """Out-of-range rec[k] must NOT wrap around; stim.FlipSimulator.do raises IndexError."""
    c = stim.Circuit(text)
    sim = _make_skip_sim(c, batch_size=7, seed=1)
    with pytest.raises(IndexError):
        sim.run()


@pytest.mark.parametrize(
    "gate_line",
    [
        "CX 0 rec[-1]",
        "CY 0 rec[-1]",
        "XCZ rec[-1] 0",
        "YCZ rec[-1] 0",
        "CX 0 sweep[0]",
        "CY 0 sweep[0]",
        "XCZ sweep[0] 0",
        "YCZ sweep[0] 0",
    ],
)
@pytest.mark.parametrize("leaked", [False, True])
def test_invalid_classical_feedback_direction_raises_value_error(
    gate_line: str, leaked: bool
) -> None:
    """Reversed classical-control directions always raise ValueError (even when leaked)."""
    prefix = (
        "R 0\nMPAD 1\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\n"
        if leaked
        else "R 0\nMPAD 1\n"
    )
    c = stim.Circuit(prefix + gate_line)
    sim = _make_skip_sim(c, batch_size=7, seed=1)
    with pytest.raises(ValueError):
        sim.run()


def test_double_classical_pairs_cz_noop_and_non_cz_reject() -> None:
    """Double-classical CZ is a valid no-op; CX/CY/XCZ/YCZ raise ValueError."""
    for text in (
        "R 0\nMPAD 1 1\nCZ rec[-1] rec[-2]\nM 0",
        "R 0\nMPAD 1 1\nCZ sweep[0] rec[-1]\nM 0",
        "R 0\nMPAD 1 1\nCZ sweep[0] sweep[1]\nM 0",
        "RX 0\nMPAD 1 1\nCZ rec[-1] 0 rec[-2] rec[-1]\nMX 0",
        "R 0\nMPAD 1 1\nCZ[CONDITIONED_ON_PAIR: (U, U)] rec[-1] rec[-2]\nM 0",
        "R 0\nMPAD 1 1\nCZ[CONDITIONED_ON_PAIR: (0, 1)] rec[-1] rec[-2]\nM 0",
        "R 0\nMPAD 1 1\nCZ[CONDITIONED_ON_PAIR: (2, U)] rec[-1] rec[-2]\nM 0",
    ):
        c = stim.Circuit(text)
        np.testing.assert_array_equal(
            _run_skip_records(c, batch_size=7, seed=1),
            _run_coset_records(c, batch_size=7, seed=2),
        )

    for bad in (
        "R 0\nMPAD 1 1\nCX rec[-1] rec[-2]",
        "R 0\nMPAD 1 1\nCY rec[-1] rec[-2]",
        "R 0\nMPAD 1 1\nXCZ rec[-1] rec[-2]",
        "R 0\nMPAD 1 1\nYCZ rec[-1] rec[-2]",
        "R 0\nMPAD 1 1\nCX[CONDITIONED_ON_PAIR: (2, 2)] rec[-1] rec[-2]",
    ):
        c = stim.Circuit(bad)
        sim = _make_skip_sim(c, batch_size=7, seed=1)
        with pytest.raises(ValueError):
            sim.run()


@pytest.mark.parametrize(
    "gate_line",
    [
        "CX sweep[0] 0",
        "CY sweep[0] 0",
        "CZ sweep[0] 0",
        "CZ 0 sweep[0]",
        "XCZ 0 sweep[0]",
        "YCZ 0 sweep[0]",
    ],
)
def test_sweep_controls_all_six_directions(gate_line: str) -> None:
    """sweep[k] controls read as False inside FlipSimulator (leaked and unleaked)."""
    for leaked in (False, True):
        tag_line = "I[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\n" if leaked else ""
        c = stim.Circuit(f"R 0\n{tag_line}{gate_line}\nM 0")
        np.testing.assert_array_equal(
            _run_skip_records(c, batch_size=7, seed=1),
            _run_coset_records(c, batch_size=7, seed=2),
        )
        np.testing.assert_array_equal(
            _run_skip_records(c, batch_size=1, seed=1),
            _run_table_records(c, shots=1, seed=3),
        )


def test_conditioned_on_pair_classical_controls_and_fused_has01() -> None:
    """Non-U CONDITIONED_ON_PAIR on rec[k]/sweep[k] (all keys, mixed orientation, fused)."""
    # Classical target matches U, 0, 1 and NEVER matches 2..9 regardless of MPAD value.
    for mpad in (0, 1):
        for body in (
            f"R 0\nMPAD {mpad}\nCX[CONDITIONED_ON_PAIR: (U, 2)] rec[-1] 0\nM 0",
            f"R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nMPAD {mpad}\n"
            "CX[CONDITIONED_ON_PAIR: (U, 2)] rec[-1] 0\nM 0",
            f"R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nMPAD {mpad}\n"
            "CX[CONDITIONED_ON_PAIR: (2, U)] rec[-1] 0\nM 0",
            f"R 0\nMPAD {mpad}\nCX[CONDITIONED_ON_PAIR: (0, 0)] rec[-1] 0\nM 0",
            f"R 0\nMPAD {mpad}\nCX[CONDITIONED_ON_PAIR: (1, 0)] rec[-1] 0\nM 0",
            f"R 0\nX 0\nMPAD {mpad}\nCX[CONDITIONED_ON_PAIR: (0, 1)] rec[-1] 0\nM 0",
            f"R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nMPAD {mpad}\n"
            "CY[CONDITIONED_ON_PAIR: (1, 2)] rec[-1] 0\nM 0",
            f"RX 0\nMPAD {mpad}\nCZ[CONDITIONED_ON_PAIR: (0, 0)] rec[-1] 0\nMX 0",
            f"R 0\nMPAD {mpad}\nXCZ[CONDITIONED_ON_PAIR: (0, 0)] 0 rec[-1]\nM 0",
            f"R 0\nMPAD {mpad}\nYCZ[CONDITIONED_ON_PAIR: (0, 1)] 0 rec[-1]\nM 0",
            f"R 0 1\nMPAD {mpad}\nCX[CONDITIONED_ON_PAIR: (0, 0)] rec[-1] 0 rec[-1] 1\nM 0 1",
            f"RX 0 1\nMPAD {mpad}\nCZ[CONDITIONED_ON_PAIR: (U, 0)] rec[-1] 0 1 rec[-1]\nMX 0 1",
            f"RX 0\nMPAD {mpad} {mpad}\n"
            "I[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\n"
            "CZ[CONDITIONED_ON_PAIR: (U, 2)] rec[-2] rec[-1] rec[-1] 0\nMX 0",
            "R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\n"
            "CX[CONDITIONED_ON_PAIR: (0, 2)] sweep[0] 0\nM 0",
        ):
            c = stim.Circuit(body)
            got = _affine(_run_skip_records(c, batch_size=128, seed=1))
            ref = _affine(_run_coset_records(c, batch_size=128, seed=2))
            assert got == ref, f"Mismatch on:\n{body}"

    # Fused repeated classical pair with has01 (compared against Tableside & unfused Cosetside;
    # avoids pre-existing Cosetside fused-pair quirk at simulator_coset.py:2580-2625).
    fused = stim.Circuit(
        "R 0\nMPAD 1 1\nCX[CONDITIONED_ON_PAIR: (0, 0)] rec[-2] 0 rec[-1] 0\nM 0"
    )
    unfused = stim.Circuit(
        "R 0\nMPAD 1 1\n"
        "CX[CONDITIONED_ON_PAIR: (0, 0)] rec[-2] 0\nTICK\n"
        "CX[CONDITIONED_ON_PAIR: (0, 0)] rec[-1] 0\nM 0"
    )
    got_f = _run_skip_records(fused, batch_size=7, seed=1)
    ref_tab = _run_table_records(fused, shots=7, seed=2)
    ref_coset_unfused = _run_coset_records(unfused, batch_size=7, seed=3)
    np.testing.assert_array_equal(got_f, ref_tab)
    np.testing.assert_array_equal(got_f, ref_coset_unfused)
    np.testing.assert_array_equal(got_f[:, 2], np.ones(7, dtype=np.bool_))

    # Mixed quantum + classical pair with non-U condition is rejected by certificate.
    bad = stim.Circuit("R 0 1 2\nMPAD 1\nCX[CONDITIONED_ON_PAIR: (U, 2)] 0 1 rec[-1] 2")
    with pytest.raises(FrameExactnessError, match="CONDITIONAL_CLIFFORD"):
        LeakageUint8Flip(skip_leaked_gates=True).compile_op_handler(
            circuit=bad, batch_size=4
        )


def test_leakage_transition_z_rejected_and_lt1_rewrite_matches_default_mode() -> None:
    """LEAKAGE_TRANSITION_Z fails the certificate; its LEAKAGE_TRANSITION_1 rewrite runs.

    The error points to LEAKAGE_TRANSITION_1 with the same arguments (``R q`` first for
    an ``R`` carrier). On known-Z targets, where default Flipside accepts LTZ, the
    rewrite in skip mode gives the same records and leak states.
    """
    oh = LeakageUint8Flip(skip_leaked_gates=True)
    for text in (
        "R 0\nI[LEAKAGE_TRANSITION_Z: (1.0, 0-->2)] 0",
        "R 0\nI_ERROR[LEAKAGE_TRANSITION_Z: (1.0, 0-->2)](0.1) 0",
        "R[LEAKAGE_TRANSITION_Z: (1.0, 0-->1) (1.0, 1-->2)] 0 0",
        "RZ[LEAKAGE_TRANSITION_Z: (1.0, 0-->2)] 0",
        "R 0\nR[LEAKAGE_TRANSITION_Z: (1.0, 0-->2)]",
    ):
        with pytest.raises(FrameExactnessError, match="use LEAKAGE_TRANSITION_1"):
            oh.compile_op_handler(circuit=stim.Circuit(text), batch_size=4)

    head = "R 0 1 2\nX 1\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 2\n"
    tail = "M[LEAKAGE_PROJECTION_Z: (0.0, 0) (0.0, 1) (1.0, 2) (1.0, 3)] 0 1 2\nM 2"
    # On R, the reset comes first: qubit 1 is |1> before R[...: (1.0, 0-->3)] and still leaks.
    ltz = stim.Circuit(
        head
        + "I[LEAKAGE_TRANSITION_Z: (1.0, 0-->2) (1.0, 1-->0)] 0 1\n"
        + "R[LEAKAGE_TRANSITION_Z: (1.0, 2-->1)] 2\nX 1\n"
        + "R[LEAKAGE_TRANSITION_Z: (1.0, 0-->3)] 1\n"
        + tail
    )
    lt1 = stim.Circuit(
        head
        + "I[LEAKAGE_TRANSITION_1: (1.0, 0-->2) (1.0, 1-->0)] 0 1\n"
        + "R 2\nI[LEAKAGE_TRANSITION_1: (1.0, 2-->1)] 2\nX 1\n"
        + "R 1\nI[LEAKAGE_TRANSITION_1: (1.0, 0-->3)] 1\n"
        + tail
    )
    bs = 9
    sim_d = FlipsideSimulator(
        ltz,
        compiled_op_handler=LeakageUint8Flip().compile_op_handler(circuit=ltz, batch_size=bs),
        batch_size=bs,
        seed=5,
    )
    sim_d.run()
    sim_s = _make_skip_sim(lt1, batch_size=bs, seed=6)
    sim_s.run()
    expected = np.tile(np.array([1, 1, 0, 1], dtype=np.bool_), (bs, 1))
    np.testing.assert_array_equal(sim_d.get_final_measurement_records(), expected)
    np.testing.assert_array_equal(sim_s.get_final_measurement_records(), expected)
    expected_state = np.zeros((3, bs), dtype=np.uint8)
    expected_state[0] = 2
    expected_state[1] = 3
    np.testing.assert_array_equal(sim_d.compiled_op_handler.state, expected_state)
    np.testing.assert_array_equal(sim_s.compiled_op_handler.state, expected_state)


def test_bug3_ii_and_i_conditioned_inspection() -> None:
    """BUG-3: II[CONDITIONED_ON_PAIR: ...] runs without error and inspects ONLY 0/1 legs."""
    # Leg 0 inspected (collapses |+> to random), leg 1 key U (must stay |+>, H->|0>!)
    c_half = stim.Circuit(
        "R 0 1\nH 0 1\nII[CONDITIONED_ON_PAIR: (0, U)] 0 1\nH 0 1\nM 0 1"
    )
    recs = _run_skip_records(c_half, batch_size=256, seed=1)
    assert _affine(recs) == _affine(_run_coset_records(c_half, batch_size=256, seed=2))
    assert recs[:, 0].any() and not recs[:, 0].all()
    assert not recs[:, 1].any()

    # Pure leaked keys (2, 2): zero collapse!
    c_no = stim.Circuit(
        "R 0 1\nH 0 1\nII[CONDITIONED_ON_PAIR: (2, 2)] 0 1\nH 0 1\nM 0 1"
    )
    assert not _run_skip_records(c_no, batch_size=64, seed=1).any()

    # Both legs (0, 1) and 1Q I[CONDITIONED_ON_SELF/OTHER]
    for body in (
        "R 0 1\nH 0 1\nII[CONDITIONED_ON_PAIR: (0, 1)] 0 1\nH 0 1\nM 0 1",
        "R 0\nH 0\nI[CONDITIONED_ON_SELF: 0] 0\nH 0\nM 0",
        "R 0 1\nH 0 1\nI[CONDITIONED_ON_OTHER: 0 : 1] 0\nH 0 1\nM 0 1",
        "R 0 1\nH 0 1\nII[CONDITIONED_ON_PAIR: (U, U) (U, U)] 0 1\nH 0 1\nM 0 1",
    ):
        c = stim.Circuit(body)
        assert _affine(_run_skip_records(c, batch_size=256, seed=3)) == _affine(
            _run_coset_records(c, batch_size=256, seed=4)
        )


@pytest.mark.parametrize("bs", [1, 7, 8, 63, 64, 65])
def test_bug4_zero_qubit_and_empty_circuits(bs: int) -> None:
    empty = stim.Circuit()
    sim_e = _make_skip_sim(empty, batch_size=bs, seed=1)
    sim_e.clear()
    sim_e.run()
    assert isinstance(sim_e.compiled_op_handler, CompiledLeakageUint8FlipSkip)
    assert sim_e.compiled_op_handler.state.shape == (0, bs)
    assert sim_e.compiled_op_handler.static_reference.shape == (0,)
    assert sim_e.get_final_measurement_records().shape == (bs, 0)

    zero_q_ops = stim.Circuit("TICK\nSHIFT_COORDS(1, 0)\nDETECTOR\nE(1.0)")
    assert zero_q_ops.num_qubits == 0
    sim_0 = _make_skip_sim(zero_q_ops, batch_size=bs, seed=4)
    sim_0.run()
    assert sim_0.masked_frame is not None and sim_0.masked_frame.n == 0
    assert sim_0.compiled_op_handler.state.shape == (0, bs)

    mpad_only = stim.Circuit(
        "MPAD 1 0\nDETECTOR rec[-2]\nOBSERVABLE_INCLUDE(0) rec[-1]"
    )
    sim_m = _make_skip_sim(mpad_only, batch_size=bs, seed=2)
    sim_m.run()
    recs = sim_m.get_final_measurement_records()
    assert recs.shape == (bs, 2)
    np.testing.assert_array_equal(recs[:, 0], np.ones(bs, dtype=np.bool_))
    np.testing.assert_array_equal(recs[:, 1], np.zeros(bs, dtype=np.bool_))
    assert not bool(sim_m.get_detector_flips().any())
    assert not bool(sim_m.get_observable_flips().any())

    # Zero-target tagged operations compile and execute cleanly as no-ops.
    zero_t = stim.Circuit(
        "R 0 1\n"
        "I[LEAKAGE_TRANSITION_1: (1.0, U-->2)]\n"
        "II[LEAKAGE_TRANSITION_2: (1.0, U_U-->2_2)]\n"
        "M[LEAKAGE_PROJECTION_Z: (1.0, 2)]\n"
        "SWAP[LEAKAGE_SWAP]\n"
        "X[CONDITIONED_ON_SELF: 2]\n"
        "I[CONDITIONED_ON_SELF: 0]\n"
        "II[CONDITIONED_ON_PAIR: (0, 1)]\n"
        "II[LEAKAGE_CONTROLLED_ERROR: (0.5, 2-->X)]\n"
        "X_ERROR(0.5)\n"
        "DEPOLARIZE2(0.5)\n"
        "M 0 1"
    )
    sim_z = _make_skip_sim(zero_t, batch_size=bs, seed=3)
    sim_z.run()
    assert not bool(sim_z.get_final_measurement_records().any())


def test_bug5_validation_order_and_certificate_errors() -> None:
    """D12-03 & D12-06: cert fails BEFORE check_tag_qubits; plain ValueError on bad tags."""
    oh = LeakageUint8Flip(skip_leaked_gates=True)

    # Bad batch_size
    c_ok = stim.Circuit("R 0\nM 0")
    for bad_bs in (0, -3, True, False):
        with pytest.raises(ValueError, match="batch_size"):
            oh.compile_op_handler(circuit=c_ok, batch_size=bad_bs)  # type: ignore[arg-type]

    # H[CONDITIONED_ON_OTHER: 2 : 1] 0 has num_qubits=1: cert MUST fire BEFORE check_tag_qubits!
    c_order = stim.Circuit("H[CONDITIONED_ON_OTHER: 2 : 1] 0")
    with pytest.raises(FrameExactnessError, match="CONDITIONAL_CLIFFORD"):
        oh.compile_op_handler(circuit=c_order, batch_size=4)

    # Plain ValueError (NOT FrameExactnessError) for tag qubit range / malformed tags:
    plain_bad = (
        "X[CONDITIONED_ON_OTHER: U : 5] 0",
        "X[LEAKAGE_DETECTOR: 0] 0",
        "SWAP[LEAKAGE_SWAP: junk] 0 1",
        "R 0\nMPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 0]",
        "R 0\nX[CONDITIONED_ON_OTHER: 2 : 0]",
        "R 0 1\nX[CONDITIONED_ON_OTHER: 2 : 0 1] 0",
        "X[CONDITIONED_ON_OTHER: 2 : ] 0",
        "R 0\nMPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : ] 0",
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 5] 0",
    )
    for text in plain_bad:
        circ = stim.Circuit(text)
        with pytest.raises(ValueError) as exc_info:
            oh.compile_op_handler(circuit=circ, batch_size=4)
        assert not isinstance(exc_info.value, FrameExactnessError), (
            f"Expected plain ValueError for {text!r}, got {exc_info.value!r}"
        )

    # Duplicated pure-U tags accepted identically to single U / (U, U).
    c_dup = stim.Circuit(
        "R 0 1\n"
        "H[CONDITIONED_ON_SELF: U U] 0\n"
        "CX[CONDITIONED_ON_PAIR: (U, U) (U, U)] 0 1\n"
        "M 0 1"
    )
    assert _affine(_run_skip_records(c_dup, batch_size=128, seed=1)) == _affine(
        _run_coset_records(c_dup, batch_size=128, seed=2)
    )

    # Certificate rejection reason codes & recommendation message.
    for text, code in (
        ("S 0", "NON_CSS_GATE"),
        ("CY 0 1", "NON_CSS_GATE"),
        ("MY 0", "Y_BASIS"),
        ("MPP X0*X1", "PRODUCT_MEASUREMENT"),
        ("R 0 1 2\nH 0 1 2\nCZ 0 1 1 2 0 2", "LABEL_CONFLICT"),
        ("H[CONDITIONED_ON_SELF: 2] 0", "CONDITIONAL_CLIFFORD"),
        ("I[T] 0", "NON_CLIFFORD"),
        ("I[CLIFFORD_FAULT: (0.1, S)] 0", "NON_CLIFFORD"),
        ("OBSERVABLE_INCLUDE(0) X0", "PAULI_OBSERVABLE"),
    ):
        circ = stim.Circuit(text)
        with pytest.raises(FrameExactnessError) as ei:
            oh.compile_op_handler(circuit=circ, batch_size=4)
        msg = str(ei.value)
        assert code in msg and "TablesideSimulator" in msg and "CosetsideSimulator" in msg


def test_correlated_error_combiner_empty_and_else_chains() -> None:
    """Combiner `E(p) X1*X2` must NOT touch qubit 0; empty `E(1.0)` fires ELSE flag."""
    # Combiner with qubit 0 leaked: X1*X2 MUST still fire!
    c_comb = stim.Circuit(
        "R 0 1 2\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nE(1.0) X1*X2\nM 0 1 2"
    )
    recs = _run_skip_records(c_comb, batch_size=9, seed=1)
    np.testing.assert_array_equal(
        recs, np.tile([False, True, True], (9, 1))
    )

    # Combiner with qubit 1 leaked: whole product X1*X2 skips!
    c_comb_skip = stim.Circuit(
        "R 0 1 2\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 1\nE(1.0) X1*X2\nM 0 1 2"
    )
    assert not bool(_run_skip_records(c_comb_skip, batch_size=9, seed=1).any())

    # Empty E(1.0) / E(0.0) toggling ELSE_CORRELATED_ERROR flag:
    c_e1 = stim.Circuit("R 0\nE(1.0)\nELSE_CORRELATED_ERROR(1.0) X0\nM 0")
    c_e0 = stim.Circuit("R 0\nE(0.0)\nELSE_CORRELATED_ERROR(1.0) X0\nM 0")
    assert not bool(_run_skip_records(c_e1, batch_size=8, seed=1).any())
    assert bool(_run_skip_records(c_e0, batch_size=8, seed=1).all())

    # Skipped E(1.0) X0 (q0 leaked) still fires, suppressing ELSE_CORRELATED_ERROR(1.0) X1!
    c_chain = stim.Circuit(
        "R 0 1\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\n"
        "E(1.0) X0\nELSE_CORRELATED_ERROR(1.0) X1\nM 0 1"
    )
    np.testing.assert_array_equal(
        _run_skip_records(c_chain, batch_size=7, seed=1),
        _run_coset_records(c_chain, batch_size=7, seed=2),
    )
    assert not bool(_run_skip_records(c_chain, batch_size=7, seed=1).any())

    # Inverted and repeated Pauli targets inside E
    c_rep = stim.Circuit("R 0\nE(1.0) X0 Y0\nM 0")
    np.testing.assert_array_equal(
        _run_skip_records(c_rep, batch_size=7, seed=1),
        c_rep.compile_sampler(seed=2).sample(7),
    )
    c_inv = stim.Circuit("R 0\nE(1.0) !X0\nM 0")
    np.testing.assert_array_equal(
        _run_skip_records(c_inv, batch_size=7, seed=1),
        c_inv.compile_sampler(seed=2).sample(7),
    )


def test_interactive_do_all_17_noisy_gates_and_isolation() -> None:
    """Live noise-strength recompilation covers all 17 accepted is_noisy_gate ops."""
    accepted_noisy = sorted(
        name
        for name, gd in stim.gate_data().items()
        if gd.is_noisy_gate
        and name not in ("MPP", "MXX", "MYY", "MZZ", "MY", "MRY")
    )
    assert len(accepted_noisy) == 17

    def _replay_live(
        base_str: str, live_op: stim.CircuitInstruction
    ) -> tuple[np.ndarray, np.ndarray]:
        c = stim.Circuit(base_str)
        sim = _make_skip_sim(c, batch_size=16, seed=12)
        h = sim.compiled_op_handler
        assert isinstance(h, CompiledLeakageUint8FlipSkip)
        orig_steps = list(h._steps)
        orig_levels = h._output_levels
        orig_u2l = list(h._u2l_rows)
        orig_ref = h.static_reference.copy()

        ops = list(c)
        for i, op in enumerate(ops):
            sim.interactive_do(live_op if i == 1 else op)
        live_recs = np.array(sim.get_final_measurement_records(), dtype=np.bool_)
        assert h._steps == orig_steps
        assert h._output_levels == orig_levels
        assert h._u2l_rows == orig_u2l
        np.testing.assert_array_equal(h.static_reference, orig_ref)

        # Subsequent clear(); run() MUST replay original unmodified circuit!
        sim.clear()
        sim.run()
        restored_recs = np.array(sim.get_final_measurement_records(), dtype=np.bool_)
        return live_recs, restored_recs

    cases: list[tuple[str, str, bool]] = [
        ("R 0\nX_ERROR(0.0) 0\nM 0", "X_ERROR(1.0) 0", True),
        ("R 0\nY_ERROR(0.0) 0\nM 0", "Y_ERROR(1.0) 0", True),
        ("RX 0\nZ_ERROR(0.0) 0\nMX 0", "Z_ERROR(1.0) 0", True),
        ("R 0\nDEPOLARIZE1(0.0) 0\nM 0", "DEPOLARIZE1(0.75) 0", False),
        ("R 0\nPAULI_CHANNEL_1(0,0,0) 0\nM 0", "PAULI_CHANNEL_1(1,0,0) 0", True),
        ("R 0\nI_ERROR(0.0) 0\nM 0", "I_ERROR(0.5) 0", False),
        ("R 0 1\nII_ERROR(0.0) 0 1\nM 0", "II_ERROR(0.5) 0 1", False),
        ("R 0 1\nDEPOLARIZE2(0.0) 0 1\nM 0 1", "DEPOLARIZE2(0.9375) 0 1", False),
        (
            "R 0 1\nPAULI_CHANNEL_2(0,0,0,0,0,0,0,0,0,0,0,0,0,0,0) 0 1\nM 0",
            "PAULI_CHANNEL_2(0,0,0,1,0,0,0,0,0,0,0,0,0,0,0) 0 1",
            True,
        ),
        ("R 0\nE(0.0) X0\nM 0", "E(1.0) X0", True),
        (
            "E(0.0)\nELSE_CORRELATED_ERROR(0.0) X0\nM 0",
            "ELSE_CORRELATED_ERROR(1.0) X0",
            True,
        ),
        ("R 0\nHERALDED_ERASE(0.0) 0\nM 0", "HERALDED_ERASE(1.0) 0", True),
        (
            "R 0\nHERALDED_PAULI_CHANNEL_1(0,0,0,0) 0\nM 0",
            "HERALDED_PAULI_CHANNEL_1(1,0,0,0) 0",
            True,
        ),
        ("R 0\nM(0.0) 0", "M(1.0) 0", True),
        ("RX 0\nMX(0.0) 0", "MX(1.0) 0", True),
        ("R 0\nMR(0.0) 0", "MR(1.0) 0", True),
        ("RX 0\nMRX(0.0) 0", "MRX(1.0) 0", True),
    ]
    seen_gates: set[str] = set()
    for base_str, live_str, expect_all_one in cases:
        live_op = list(stim.Circuit(live_str))[0]
        seen_gates.add(live_op.name)
        live_recs, restored = _replay_live(base_str, live_op)
        assert not bool(restored[:, 0].any()), f"original p=0 mutated for {live_str}"
        if expect_all_one:
            assert bool(live_recs[:, 0].all()), f"live flip missed for {live_str}"
    assert sorted(seen_gates) == accepted_noisy

    # Inverted, repeated, and no-arg->arg M/MR, plus empty E(0)->E(1) / X_ERROR
    c_ee = stim.Circuit("R 0\nE(0.0)\nELSE_CORRELATED_ERROR(1.0) X0\nX_ERROR(0.0)\nM 0")
    sim_ee = _make_skip_sim(c_ee, batch_size=8, seed=1)
    sim_ee.interactive_do(stim.CircuitInstruction("R", [0]))
    sim_ee.interactive_do(stim.CircuitInstruction("E", [], [1.0]))
    sim_ee.interactive_do(
        stim.CircuitInstruction("ELSE_CORRELATED_ERROR", [stim.target_x(0)], [1.0])
    )
    sim_ee.interactive_do(stim.CircuitInstruction("X_ERROR", [], [0.5]))
    sim_ee.interactive_do(stim.CircuitInstruction("M", [0]))
    assert not bool(sim_ee.get_final_measurement_records().any())

    c_inv = stim.Circuit("R 0\nM(0.0) !0\nDETECTOR rec[-1]")
    sim_i = _make_skip_sim(c_inv, batch_size=8, seed=1)
    sim_i.interactive_do(stim.CircuitInstruction("R", [0]))
    sim_i.interactive_do(stim.CircuitInstruction("M", [stim.target_inv(0)], [1.0]))
    sim_i.interactive_do(stim.CircuitInstruction("DETECTOR", [stim.target_rec(-1)]))
    assert not bool(sim_i.get_final_measurement_records().any())  # ref True ^ flip True == False
    assert bool(sim_i.get_detector_flips().all())

    # Leaked qubit still skips live-recompiled X_ERROR(1.0)!
    c_lk = stim.Circuit("R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nX_ERROR(0.0) 0\nM 0")
    sim_l = _make_skip_sim(c_lk, batch_size=8, seed=1)
    ops_l = list(c_lk)
    sim_l.interactive_do(ops_l[0])
    sim_l.interactive_do(ops_l[1])
    sim_l.interactive_do(stim.CircuitInstruction("X_ERROR", [0], [1.0]))
    sim_l.interactive_do(ops_l[3])
    assert not bool(sim_l.get_final_measurement_records().any())

    # Rejections: MPAD is NOT is_noisy_gate; tagged op; wrong gate; past end; direct handle_op
    c_mpad = stim.Circuit("MPAD(0.0) 0")
    sim_m = _make_skip_sim(c_mpad, batch_size=4, seed=1)
    with pytest.raises(ValueError):
        sim_m.interactive_do(stim.CircuitInstruction("MPAD", [0], [1.0]))

    c_tagged = stim.Circuit("X_ERROR[CONDITIONED_ON_SELF: U](0.0) 0")
    sim_t = _make_skip_sim(c_tagged, batch_size=4, seed=1)
    with pytest.raises(ValueError):
        sim_t.interactive_do(
            stim.CircuitInstruction(
                "X_ERROR", [0], [1.0], tag="CONDITIONED_ON_SELF: U"
            )
        )

    c_sm = stim.Circuit("R 0\nM 0")
    sim_d = _make_skip_sim(c_sm, batch_size=4, seed=1)
    assert isinstance(sim_d.compiled_op_handler, CompiledLeakageUint8FlipSkip)
    with pytest.raises(ValueError, match="does not match compiled"):
        sim_d.compiled_op_handler.handle_op(stim.CircuitInstruction("H", [0]), sim_d)
    assert sim_d.compiled_op_handler._L is None
    assert sim_d.compiled_op_handler._Lv == {}
    sim_d.run()
    with pytest.raises(ValueError, match="out of range"):
        sim_d.compiled_op_handler.handle_op(stim.CircuitInstruction("M", [0]), sim_d)
    sim_d.masked_frame = None
    with pytest.raises(RuntimeError, match="masked_frame"):
        sim_d.compiled_op_handler.handle_op(stim.CircuitInstruction("R", [0]), sim_d)


def test_lazy_allocation_clear_lifecycle_and_readonly_state() -> None:
    """clear() before run(), double run() rejection, all levels 2..9, read-only .state/ref."""
    c = stim.Circuit(
        "R 0 1 2 3 4 5 6 7\n"
        + "\n".join(
            f"I[LEAKAGE_TRANSITION_1: (1.0, U-->{lvl})] {i}"
            for i, lvl in enumerate(range(2, 10))
        )
        + "\nM 0"
    )
    h = LeakageUint8Flip(skip_leaked_gates=True).compile_op_handler(
        circuit=c, batch_size=1
    )
    assert isinstance(h, CompiledLeakageUint8FlipSkip)
    assert h.needs_masked_frame is True
    assert h.skip_leaked_gates is True
    assert h._L is None
    assert h.static_reference.dtype == np.bool_
    assert h.static_reference.shape == (1,)
    assert not h.static_reference.flags.writeable
    with pytest.raises(ValueError, match="read-only"):
        h.static_reference[0] = True

    pre_state = h.state
    assert pre_state.shape == (8, 1) and pre_state.dtype == np.uint8
    assert not pre_state.flags.writeable
    assert not bool(pre_state.any())
    with pytest.raises(ValueError, match="read-only"):
        pre_state[0, 0] = 2

    sim = FlipsideSimulator(c, compiled_op_handler=h, batch_size=1, seed=5)
    sim.clear()
    sim.clear()
    assert h._L is None  # still lazy before first handle_op
    sim.run()

    st = h.state
    assert st.shape == (8, 1) and not st.flags.writeable
    np.testing.assert_array_equal(
        st[:, 0], np.array([2, 3, 4, 5, 6, 7, 8, 9], dtype=np.uint8)
    )
    assert h._L is not None
    _assert_padding_bits_zero(h._L, 1)
    for plane in h._Lv.values():
        _assert_padding_bits_zero(plane, 1)

    with pytest.raises(ValueError, match="not in a clean state"):
        sim.run()

    sim.clear()
    np.testing.assert_array_equal(h.state, np.zeros((8, 1), dtype=np.uint8))

    # _ensure_planes rejects mismatched batch_size (even within same nbytes: 1 -> 7)
    # and mismatched qubit count without mutating batch_size, _L, or _Lv.
    from stimside._flip.masked_frame import MaskedFrame

    # Re-run so leakage planes are non-zero before mismatch probe.
    sim.run()
    prev_l = h._L
    assert prev_l is not None
    prev_l_copy = prev_l.copy()
    prev_lv = {k: v for k, v in h._Lv.items()}
    prev_lv_copy = {k: v.copy() for k, v in h._Lv.items()}

    class _FakeSim:
        record_unleaked_to_leaked = False

        def __init__(self, frame: MaskedFrame) -> None:
            self.masked_frame = frame

        def get_current_circuit_time(self) -> int:
            return 0

    mf_7 = MaskedFrame(stim.FlipSimulator(batch_size=7, num_qubits=8, seed=1), 8, 7)
    with pytest.raises(ValueError, match="batch_size"):
        h._ensure_planes(mf_7)
    with pytest.raises(ValueError, match="batch_size"):
        h.handle_op(c[0], _FakeSim(mf_7))  # type: ignore[arg-type]
    assert h.batch_size == 1
    assert h._L is prev_l
    np.testing.assert_array_equal(h._L, prev_l_copy)
    assert set(h._Lv.keys()) == set(prev_lv.keys())
    for lvl, arr in prev_lv.items():
        assert h._Lv[lvl] is arr
        np.testing.assert_array_equal(h._Lv[lvl], prev_lv_copy[lvl])

    # Compatible frame with matching (num_qubits, batch_size) reuses allocated planes.
    mf_same = MaskedFrame(stim.FlipSimulator(batch_size=1, num_qubits=8, seed=2), 8, 1)
    h._ensure_planes(mf_same)
    assert h._L is prev_l

    mf_bad = MaskedFrame(stim.FlipSimulator(batch_size=1, num_qubits=3, seed=1), 3, 1)
    with pytest.raises(ValueError, match="qubits"):
        h._ensure_planes(mf_bad)

    # Also verify pre-allocation direct handle_op rejects mismatched batch_size cleanly.
    h_fresh = LeakageUint8Flip(skip_leaked_gates=True).compile_op_handler(
        circuit=c, batch_size=8
    )
    assert isinstance(h_fresh, CompiledLeakageUint8FlipSkip)
    mf_16 = MaskedFrame(stim.FlipSimulator(batch_size=16, num_qubits=8, seed=1), 8, 16)
    with pytest.raises(ValueError, match="batch_size"):
        h_fresh.handle_op(c[0], _FakeSim(mf_16))  # type: ignore[arg-type]
    assert h_fresh.batch_size == 8
    assert h_fresh._L is None
    assert h_fresh._Lv == {}

    # Strict _ensure_planes checks for duck-typed frames (W, dtype, bool n/batch_size/W)
    # and rejected first-time handle_op leaving _L/_Lv unallocated.
    class _DuckFrame:
        tail_mask = None

        def __init__(self, n: Any, batch_size: Any, width: Any, dtype: Any) -> None:
            self.n = n
            self.batch_size = batch_size
            self.W = width
            self.dtype = dtype

        def zeros(self, k: int) -> np.ndarray:
            return np.zeros((k, int(self.W)), dtype=np.dtype(self.dtype))

    c2 = stim.Circuit(
        "I[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\n"
        "I[LEAKAGE_TRANSITION_1: (1.0, U-->3)] 1\n"
        "M 0 1"
    )
    h64 = LeakageUint8Flip(skip_leaked_gates=True).compile_op_handler(
        circuit=c2, batch_size=64
    )
    assert isinstance(h64, CompiledLeakageUint8FlipSkip)
    FlipsideSimulator(c2, compiled_op_handler=h64, batch_size=64, seed=1).run()
    before_64 = h64.state.copy()
    prev_l64 = h64._L
    for bad_duck in (
        _DuckFrame(2, 64, 8, np.dtype(np.uint8)),  # mid-run layout switch
        _DuckFrame(2, 64, 99, np.dtype(np.uint64)),
        _DuckFrame(2, 64, 0, np.dtype(np.uint64)),
        _DuckFrame(2, 64, 1, np.dtype(np.float64)),
        _DuckFrame(2, 64, 1, np.dtype(np.int64)),
        _DuckFrame(2, 64, 1, np.dtype(">u8")),
        _DuckFrame(2, 64, 1, "not_a_dtype"),
        _DuckFrame(2, 64, True, np.dtype(np.uint64)),
    ):
        with pytest.raises(ValueError):
            h64._ensure_planes(bad_duck)  # type: ignore[arg-type]
    assert h64._L is prev_l64
    np.testing.assert_array_equal(h64.state, before_64)

    c1 = stim.Circuit("I[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nM 0")
    h1 = LeakageUint8Flip(skip_leaked_gates=True).compile_op_handler(
        circuit=c1, batch_size=1
    )
    assert isinstance(h1, CompiledLeakageUint8FlipSkip)
    for bad_bool_frame in (
        _DuckFrame(True, 1, 1, np.uint8),
        _DuckFrame(np.bool_(True), 1, 1, np.uint8),
        _DuckFrame(1, True, 1, np.uint8),
        _DuckFrame(1, np.bool_(True), 1, np.uint8),
        _DuckFrame(1, 1, True, np.uint8),
    ):
        with pytest.raises(ValueError):
            h1._ensure_planes(bad_bool_frame)  # type: ignore[arg-type]
    assert h1._L is None and h1._Lv == {}

    # Out-of-range circuit time on fresh handler must NOT allocate _L/_Lv.
    class _BadTimeSim:
        record_unleaked_to_leaked = False

        def __init__(self, frame: MaskedFrame, t: Any) -> None:
            self.masked_frame = frame
            self._t = t

        def get_current_circuit_time(self) -> Any:
            return self._t

    mf_1 = MaskedFrame(stim.FlipSimulator(batch_size=1, num_qubits=1, seed=1), 1, 1)
    for bad_t in (-1, 2, True, np.bool_(False)):
        with pytest.raises(ValueError, match="out of range"):
            h1.handle_op(c1[0], _BadTimeSim(mf_1, bad_t))  # type: ignore[arg-type]
        assert h1._L is None and h1._Lv == {}

    # Pre-run narrow width rejected (W=1 for bs=16 needs 2 bytes).
    h16 = LeakageUint8Flip(skip_leaked_gates=True).compile_op_handler(
        circuit=c1, batch_size=16
    )
    assert isinstance(h16, CompiledLeakageUint8FlipSkip)
    with pytest.raises(ValueError, match="packed byte width"):
        h16._ensure_planes(_DuckFrame(1, 16, 1, np.uint8))  # type: ignore[arg-type]
    assert h16._L is None and h16._Lv == {}


def test_pickle_round_trip_and_default_invariance() -> None:
    """LeakageUint8Flip(skip_leaked_gates=...) survives pickle & preserves defaults."""
    assert LeakageUint8 is LeakageUint8Flip
    assert CompiledLeakageUint8 is CompiledLeakageUint8Flip

    default_oh = LeakageUint8Flip()
    assert default_oh.skip_leaked_gates is False
    c = stim.Circuit("R 0\nI[LEAKAGE_TRANSITION_1: (0.3, U-->2)] 0\nM 0\nDETECTOR rec[-1]")
    coh_default = default_oh.compile_op_handler(circuit=c, batch_size=16)
    assert isinstance(coh_default, CompiledLeakageUint8Flip)
    assert not getattr(coh_default, "needs_masked_frame", False)
    assert not getattr(coh_default, "skip_leaked_gates", False)
    s1 = FlipsideSimulator(c, compiled_op_handler=coh_default, batch_size=16, seed=77)
    assert s1.masked_frame is None
    s1.run()

    s2 = FlipsideSimulator(
        c,
        compiled_op_handler=LeakageUint8Flip(skip_leaked_gates=False).compile_op_handler(
            circuit=c, batch_size=16
        ),
        batch_size=16,
        seed=77,
    )
    s2.run()
    np.testing.assert_array_equal(
        s1.get_final_measurement_records(), s2.get_final_measurement_records()
    )

    skip_oh = LeakageUint8Flip(skip_leaked_gates=True)
    for proto in range(pickle.HIGHEST_PROTOCOL + 1):
        rt_skip = pickle.loads(pickle.dumps(skip_oh, protocol=proto))
        rt_def = pickle.loads(pickle.dumps(default_oh, protocol=proto))
        assert rt_skip == skip_oh and rt_skip.skip_leaked_gates is True
        assert rt_def == default_oh and rt_def.skip_leaked_gates is False
    # Post-unpickle execution matches identically with same seed.
    rt_oh = pickle.loads(pickle.dumps(skip_oh))
    a = FlipsideSimulator(
        c,
        compiled_op_handler=rt_oh.compile_op_handler(circuit=c, batch_size=32),
        batch_size=32,
        seed=42,
    )
    b = FlipsideSimulator(
        c,
        compiled_op_handler=skip_oh.compile_op_handler(circuit=c, batch_size=32),
        batch_size=32,
        seed=42,
    )
    a.run()
    b.run()
    np.testing.assert_array_equal(
        a.get_final_measurement_records(), b.get_final_measurement_records()
    )


def test_heralded_inverted_target_and_mpad_noisy() -> None:
    """HERALDED_* !q is NOT inverted (D12-05); MPAD(p) flips relative to MPAD value."""
    # Match stim, Tableside, default Flipside, and Cosetside(sync_tableside_rng=True).
    # (Cosetside with sync_tableside_rng=False has a pre-existing herald inversion quirk.)
    for text in (
        "R 0\nHERALDED_ERASE(0.0) !0",
        "R 0\nHERALDED_ERASE(1.0) !0",
        "R 0\nHERALDED_PAULI_CHANNEL_1(0, 0, 0, 0) !0",
        "R 0\nHERALDED_PAULI_CHANNEL_1(1, 0, 0, 0) !0",
    ):
        c = stim.Circuit(text)
        got = _run_skip_records(c, batch_size=8, seed=1)
        exp = c.compile_sampler(seed=2).sample(8)
        coset_sync = _run_coset_records(c, batch_size=8, seed=3, sync_tableside_rng=True)
        tab = _run_table_records(c, shots=8, seed=4)
        np.testing.assert_array_equal(got, exp)
        np.testing.assert_array_equal(got, coset_sync)
        np.testing.assert_array_equal(got, tab)

    for text, exp_row in (
        ("MPAD(1.0) 0", [True]),
        ("MPAD(1.0) 1", [False]),
        ("MPAD(0.0) 1 0", [True, False]),
    ):
        c = stim.Circuit(text)
        got = _run_skip_records(c, batch_size=5, seed=1)
        np.testing.assert_array_equal(got, np.tile(exp_row, (5, 1)))
        np.testing.assert_array_equal(got, c.compile_sampler(seed=2).sample(5))


def test_padding_bits_clean_and_detector_bit_packing() -> None:
    """Verify padding bits remain 0 across tags and >8 detector/observable packing."""
    circuit = stim.Circuit(
        "R 0 1 2 3\n"
        "X 0\nSQRT_Y 1\nH_NXZ 2\nH 3\n"
        "I[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\n"
        "I[LEAKAGE_TRANSITION_1: (0.5, U-->3)] 3\n"
        "II[LEAKAGE_TRANSITION_2: (0.5, U_U-->2_D)] 1 2\n"
        "SWAP[LEAKAGE_SWAP] 0 1\n"
        "X[CONDITIONED_ON_SELF: 2] 1\n"
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) (0.5, 3) : 1 3] 1 0\n"
        "M[LEAKAGE_PROJECTION_Z: (1.0, 2) (1.0, 3)] 0 1 2 3\n"
        "M !0 !1 2 3\n"
        + "\n".join(f"DETECTOR rec[{-1 - i}]" for i in range(10))
        + "\nOBSERVABLE_INCLUDE(0) rec[-1] rec[-2]"
    )
    for bs in (1, 7, 8, 9, 63, 64, 65):
        sim = _make_skip_sim(circuit, batch_size=bs, seed=17)
        sim.run()
        h = sim.compiled_op_handler
        assert isinstance(h, CompiledLeakageUint8FlipSkip)
        assert h._L is not None
        _assert_padding_bits_zero(h._L, bs)
        for plane in h._Lv.values():
            _assert_padding_bits_zero(plane, bs)
        assert sim.masked_frame is not None
        _assert_padding_bits_zero(sim.masked_frame.Px, bs)
        _assert_padding_bits_zero(sim.masked_frame.Pz, bs)

        dets = sim.get_detector_flips()
        dets_packed = sim.get_detector_flips(bit_packed=True)
        assert dets.shape == (10, bs)
        assert dets_packed.shape == (bs, 2)
        unpacked = np.unpackbits(dets_packed, axis=1, bitorder="little")[:, :10]
        np.testing.assert_array_equal(unpacked, dets.T)

        obs = sim.get_observable_flips()
        obs_packed = sim.get_observable_flips(bit_packed=True)
        assert obs.shape == (1, bs)
        unpacked_obs = np.unpackbits(obs_packed, axis=1, bitorder="little")[:, :1]
        np.testing.assert_array_equal(unpacked_obs, obs.T)

        # Cross-check exact conversion via circuit m2d converter
        recs = sim.get_final_measurement_records()
        exp_det, exp_obs = circuit.compile_m2d_converter().convert(
            measurements=recs, separate_observables=True
        )
        np.testing.assert_array_equal(dets.T, exp_det)
        np.testing.assert_array_equal(obs.T, exp_obs)


def test_branches_floating_point_rounding_edge_cases() -> None:
    """_branches handles p=0, 1+eps rounding, 1e-13 tail branches, and 0.1+0.2+0.7 cleanly."""
    fs = stim.FlipSimulator(batch_size=64, num_qubits=1, seed=1)
    from stimside._flip.masked_frame import MaskedFrame

    mf = MaskedFrame(fs, 1, 64)
    # 0.1 + 0.2 + 0.7 == 1.0 -> every shot receives exactly one branch
    rem = mf.ones(2)
    hits = dict(
        CompiledLeakageUint8FlipSkip._branches(
            mf, rem, [("a", 0.0), ("b", 0.1), ("c", 0.2), ("d", 0.7)]
        )
    )
    assert "a" not in hits
    union = mf.zeros(2)
    for mask in hits.values():
        assert not bool((union & mask).any()), "branches must be disjoint"
        union |= mask
    np.testing.assert_array_equal(union, mf.ones(2))

    # Over-1 by ~2*eps (within tolerance from 1/3 + 1/3 + 1/3)
    eps = float(np.finfo(float).eps)
    rem2 = mf.ones(1)
    hits2 = list(
        CompiledLeakageUint8FlipSkip._branches(
            mf, rem2, [("x", 0.5 + eps), ("y", 0.5 + eps)]
        )
    )
    total_bits = sum(
        int(np.unpackbits(m.view(np.uint8), axis=1, bitorder="little").sum())
        for _, m in hits2
    )
    assert total_bits == 64

    # Non-trivial 1e-13 second branch MUST NOT be swallowed during branch 0!
    c_tail = stim.Circuit(
        "R 0\nI[LEAKAGE_TRANSITION_1: (0.9999999999999, U-->2) (1e-13, U-->3)] 0\nM 0"
    )
    sim = _make_skip_sim(c_tail, batch_size=64, seed=7)
    sim.run()
    assert set(np.unique(sim.compiled_op_handler.state)).issubset({2, 3})

    # Stay-put probability 1e-12 is preserved without raising ValueError
    rem3 = mf.ones(1)
    list(
        CompiledLeakageUint8FlipSkip._branches(
            mf, rem3, [("a", 0.5), ("b", 0.5 - 1e-12)]
        )
    )


def test_fused_conditions_overlapping_transitions_sparse_and_ghz() -> None:
    """Fused CONDITIONED_ON_OTHER, fused MPAD[LM], overlapping keys, sparse qubit, GHZ."""
    # Fused repeated CONDITIONED_ON_OTHER with 0/1 key & noise copy-by-copy
    for body in (
        "R 0 1\nX[CONDITIONED_ON_OTHER: 0 : 0] 0 0\nM 0 1",
        "R 0 1\nX[CONDITIONED_ON_OTHER: 0 : 0 1] 1 0\nM 0 1",
        "R 0 1\nX_ERROR[CONDITIONED_ON_OTHER: 0 : 0](1.0) 1 1\nM 0 1",
        "R 0 1\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\n"
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 0 1] 0 0 1 0\n",
        "R 0\nX 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2) (1.0, 1-->0)] 0\nM 0",
        "R 0 1\nII[LEAKAGE_TRANSITION_2: (1.0, U_U-->X_Y) (1.0, 0_0-->Y_Z)] 0 1\nM 0 1",
        "R 0 100\nX 100\nM 0 100",
        "R 0 1 2\nH 0\nCX 0 1 1 2\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 1\n"
        "M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 1\nMX[LEAKAGE_PROJECTION_Z: (1.0, 2)] 1\nM 0 2",
        "R 0\nH 0\nMPAD[LEAKAGE_MEASUREMENT: (0.0, 0) : 0] 0\nH 0\nM 0",
        "R 0 1\nX 1\nMPAD[LEAKAGE_MEASUREMENT: (1.0, 0) (0.0, 1) : 0 1] 0 0\nM 0 1",
        "R 0 1\nX 1\nMPAD[LEAKAGE_MEASUREMENT: (1.0, 1) : 0 1] 0 1\nM 0 1",
    ):
        c = stim.Circuit(body)
        a = _affine(_run_skip_records(c, batch_size=128, seed=1))
        b = _affine(_run_coset_records(c, batch_size=128, seed=2))
        assert a == b, f"Mismatch on:\n{body}"

    # LEAKAGE_CONTROLLED_ERROR with unpopulated level (plane is None) & all-zero level plane.
    c_lce = stim.Circuit(
        "R 0 1\nI[LEAKAGE_TRANSITION_1: (0.0, U-->2)] 0\n"
        "II[LEAKAGE_CONTROLLED_ERROR: (1.0, 2-->X) (1.0, 4-->X)] 0 1\nM 1"
    )
    assert not bool(_run_skip_records(c_lce, batch_size=7, seed=1).any())

    # _mask_unitaries=False forces untagged Pauli gate onto a leaked qubit (wrong control).
    c_pu = stim.Circuit("R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nX 0\nM 0")
    assert not bool(_run_skip_records(c_pu, batch_size=7, seed=1).any())
    assert bool(_run_skip_records(c_pu, batch_size=7, seed=1, mask_unitaries=False).all())

    # Uncertified NotImplementedError guards (_require_certificate=False)
    for uncert in (
        "I[T] 0",
        "I[CLIFFORD_FAULT: (0.1, S)] 0",
        "OBSERVABLE_INCLUDE(0) X0",
        "MY 0",
        "S 0",
        "CY 0 1",
        "H[CONDITIONED_ON_SELF: 2] 0",
        "CX[CONDITIONED_ON_PAIR: (2, 2)] 0 1",
        "I[LEAKAGE_TRANSITION_Z: (0.1, 0-->2)] 0",
        "R[LEAKAGE_TRANSITION_Z: (0.1, 0-->2)] 0",
    ):
        with pytest.raises(NotImplementedError):
            CompiledLeakageUint8FlipSkip(
                stim.Circuit(uncert), batch_size=4, _require_certificate=False
            )


def test_fused_conditioned_noise_matches_cosetside_contract() -> None:
    """Repeated-target 0/1-conditioned noise follows Cosetside simultaneous check.

    Per ``leakage_handlers/README.md`` (Repeated Qubit Targets), fused conditioned
    noise channels evaluate 0/1 conditions once across targets before applying noise
    (matching Cosetside/Magicside). Separating identical ops with ``TICK`` yields
    sequential semantics matching both ``CosetsideSimulator`` and ``TablesideSimulator``.
    """
    bs = 16
    fused_self = stim.Circuit("X_ERROR[CONDITIONED_ON_SELF: 0](1.0) 0 0\nM 0")
    exp_self_fused = np.zeros((bs, 1), dtype=np.bool_)
    np.testing.assert_array_equal(
        _run_skip_records(fused_self, batch_size=bs, seed=1), exp_self_fused
    )
    np.testing.assert_array_equal(
        _run_coset_records(fused_self, batch_size=bs, seed=1), exp_self_fused
    )
    # Tableside checks sequentially per target group, yielding [1] even when fused.
    np.testing.assert_array_equal(
        _run_table_records(fused_self, shots=bs, seed=1),
        np.ones((bs, 1), dtype=np.bool_),
    )

    sep_self = stim.Circuit(
        "X_ERROR[CONDITIONED_ON_SELF: 0](1.0) 0\n"
        "TICK\n"
        "X_ERROR[CONDITIONED_ON_SELF: 0](1.0) 0\n"
        "M 0"
    )
    exp_self_sep = np.ones((bs, 1), dtype=np.bool_)
    np.testing.assert_array_equal(
        _run_skip_records(sep_self, batch_size=bs, seed=1), exp_self_sep
    )
    np.testing.assert_array_equal(
        _run_coset_records(sep_self, batch_size=bs, seed=1), exp_self_sep
    )
    np.testing.assert_array_equal(
        _run_table_records(sep_self, shots=bs, seed=1), exp_self_sep
    )

    fused_other = stim.Circuit("X_ERROR[CONDITIONED_ON_OTHER: 0 : 0 1](1.0) 1 0\nM 0 1")
    exp_other_fused = np.ones((bs, 2), dtype=np.bool_)
    np.testing.assert_array_equal(
        _run_skip_records(fused_other, batch_size=bs, seed=1), exp_other_fused
    )
    np.testing.assert_array_equal(
        _run_coset_records(fused_other, batch_size=bs, seed=1), exp_other_fused
    )
    exp_other_sep = np.tile(np.array([False, True], dtype=np.bool_), (bs, 1))
    np.testing.assert_array_equal(
        _run_table_records(fused_other, shots=bs, seed=1), exp_other_sep
    )

    sep_other = stim.Circuit(
        "X_ERROR[CONDITIONED_ON_OTHER: 0 : 0](1.0) 1\n"
        "TICK\n"
        "X_ERROR[CONDITIONED_ON_OTHER: 0 : 1](1.0) 0\n"
        "M 0 1"
    )
    np.testing.assert_array_equal(
        _run_skip_records(sep_other, batch_size=bs, seed=1), exp_other_sep
    )
    np.testing.assert_array_equal(
        _run_coset_records(sep_other, batch_size=bs, seed=1), exp_other_sep
    )
    np.testing.assert_array_equal(
        _run_table_records(sep_other, shots=bs, seed=1), exp_other_sep
    )

    # Fused conditioned unitaries always match sequentially across all three simulators.
    for body, row in (
        ("X[CONDITIONED_ON_SELF: 0] 0 0\nM 0", [True]),
        ("X[CONDITIONED_ON_OTHER: 0 : 0 1] 1 0\nM 0 1", [False, True]),
    ):
        cu = stim.Circuit(body)
        exp_u = np.tile(np.array(row, dtype=np.bool_), (bs, 1))
        np.testing.assert_array_equal(
            _run_skip_records(cu, batch_size=bs, seed=1), exp_u
        )
        np.testing.assert_array_equal(
            _run_coset_records(cu, batch_size=bs, seed=1), exp_u
        )
        np.testing.assert_array_equal(_run_table_records(cu, shots=bs, seed=1), exp_u)


def test_fused_conditioned_on_other_noise_copies_are_evaluated_sequentially() -> None:
    """Each fused copy of a CONDITIONED_ON_OTHER noise channel sees the earlier copies' noise."""
    c = stim.Circuit("R 0\nX 0\nX_ERROR[CONDITIONED_ON_OTHER: 1 : 0](1.0) 0 0\nM 0")
    expected = np.zeros((16, 1), dtype=np.bool_)  # the second copy sees 0 after the first flips it
    np.testing.assert_array_equal(_run_skip_records(c, batch_size=16, seed=1), expected)
    np.testing.assert_array_equal(_run_coset_records(c, batch_size=16, seed=1), expected)
    np.testing.assert_array_equal(_run_table_records(c, shots=16, seed=1), expected)
