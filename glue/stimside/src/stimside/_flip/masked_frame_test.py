"""Unit, oracle, and odd batch-size parity tests for ``MaskedFrame`` (F07 / F5)."""

from __future__ import annotations

from typing import Any
import warnings

import numpy as np
import pytest
import stim  # type: ignore[import-untyped]

from stimside._flip.masked_frame import MaskedFrame, frame_matrices
from stimside.op_handlers.abstract_op_handler import CompiledOpHandler
from stimside.op_handlers.leakage_handlers.frame_exactness import check_frame_exact
from stimside.op_handlers.leakage_handlers.leakage_uint8_coset import LeakageUint8Coset
from stimside.op_handlers.leakage_handlers.leakage_uint8_flip import LeakageUint8Flip
from stimside.simulator_coset import CosetsideSimulator
import stimside.simulator_flip as sim_flip_mod
from stimside.simulator_flip import FlipsideSimulator

_ODD_BATCH_SIZES = (1, 7, 8, 9, 57, 63, 64, 65, 100, 127, 128, 1000)
_F5_BATCH_SIZES = (1, 7, 8, 9, 63, 64, 65, 100, 1000)


# ------------------------------------------------------------ local GF(2) affine hull helpers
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


def _pack_bool_rows(bits: np.ndarray, frame: MaskedFrame) -> np.ndarray:
    """Pack ``(k, batch_size)`` bool/uint8 rows into ``(k, W)`` in ``frame.dtype``."""
    k, bs = bits.shape
    assert bs == frame.batch_size
    buf = np.zeros((k, frame.W), dtype=frame.dtype)
    packed = np.packbits(bits.astype(np.uint8), axis=1, bitorder="little")
    buf.view(np.uint8)[:, : packed.shape[1]] = packed
    return buf


def _unpack_rows(arr: np.ndarray, batch_size: int) -> np.ndarray:
    """Unpack ``(k, W)`` bit-packed frame array to ``(k, batch_size)`` uint8 bits."""
    return np.unpackbits(
        np.ascontiguousarray(arr).view(np.uint8), axis=1, bitorder="little"
    )[:, :batch_size]


def _assert_padding_bits_zero(arr: np.ndarray, batch_size: int) -> None:
    """Verify every unused padding bit at shot indices ``>= batch_size`` is strictly ``0``."""
    rem = batch_size % 8
    if rem == 0 or arr.shape[0] == 0:
        return
    raw = np.ascontiguousarray(arr).view(np.uint8)
    pad_mask = np.uint8(~((1 << rem) - 1) & 0xFF)
    assert not bool((raw[:, -1] & pad_mask).any()), f"dirty padding bits: {raw[:, -1]}"


def _init_flip_simulator_bits(
    sx: np.ndarray, sz: np.ndarray
) -> stim.FlipSimulator:
    """Create a fresh ``stim.FlipSimulator`` whose X/Z frames equal bool arrays ``(sx, sz)``."""
    n, bs = sx.shape
    fs = stim.FlipSimulator(
        batch_size=bs, num_qubits=n, disable_stabilizer_randomization=True
    )
    for b in range(bs):
        for q in range(n):
            bx, bz = bool(sx[q, b]), bool(sz[q, b])
            if bx and bz:
                fs.set_pauli_flip("Y", qubit_index=q, instance_index=b)
            elif bx:
                fs.set_pauli_flip("X", qubit_index=q, instance_index=b)
            elif bz:
                fs.set_pauli_flip("Z", qubit_index=q, instance_index=b)
    got_x, got_z, _, _, _ = fs.to_numpy(output_xs=True, output_zs=True)
    np.testing.assert_array_equal(got_x, sx.astype(np.bool_))
    np.testing.assert_array_equal(got_z, sz.astype(np.bool_))
    return fs


def _tableau_apply_frame(
    gate_name: str, t_x: np.ndarray, t_z: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Reference per-shot frame update using an independent ``stim.FlipSimulator``."""
    n, bs = t_x.shape
    fs = _init_flip_simulator_bits(t_x, t_z)
    fs.do(stim.CircuitInstruction(gate_name, list(range(n))))
    out_x, out_z, _, _, _ = fs.to_numpy(output_xs=True, output_zs=True)
    return out_x.astype(np.uint8), out_z.astype(np.uint8)


# ------------------------------------------------------------------ EA / frame_matrices
def test_frame_matrices_known_gates_aliases_and_errors() -> None:
    assert frame_matrices("CZ") == ((1, (1, 2), (2,)), (3, (0, 3), (0,)))
    assert frame_matrices("CX") == ((1, (1, 3), (3,)), (2, (0, 2), (0,)))
    assert frame_matrices("H") == ((0, (1,), (0, 1)), (1, (0,), (0, 1)))
    assert frame_matrices("I") == ()
    assert frame_matrices("X") == ()
    assert frame_matrices("Y") == ()
    assert frame_matrices("Z") == ()
    assert frame_matrices("II") == ()
    assert frame_matrices("SQRT_Y") == frame_matrices("H")
    assert frame_matrices("SQRT_Y_DAG") == frame_matrices("H")
    assert frame_matrices("H_NXZ") == frame_matrices("H")
    assert frame_matrices("XCZ") == ((0, (0, 2), (2,)), (3, (1, 3), (1,)))
    assert frame_matrices("XCX") == ((0, (0, 3), (3,)), (2, (1, 2), (1,)))
    assert frame_matrices("SWAP") == (
        (0, (2,), (0, 2)),
        (1, (3,), (1, 3)),
        (2, (0,), (0, 2)),
        (3, (1,), (1, 3)),
    )
    assert frame_matrices("CXSWAP") == (
        (0, (0, 2), (0, 2)),
        (1, (3,), (3,)),
        (2, (0,), (0,)),
        (3, (1, 3), (1, 3)),
    )
    assert frame_matrices("SWAPCX") == (
        (0, (2,), (2,)),
        (1, (1, 3), (1, 3)),
        (2, (0, 2), (0, 2)),
        (3, (1,), (1,)),
    )

    # Aliases normalize via stim.gate_data and share the exact cached tuple object.
    for alias, canonical in (
        ("CNOT", "CX"),
        ("ZCX", "CX"),
        ("ZCY", "CY"),
        ("ZCZ", "CZ"),
        ("H_XZ", "H"),
        ("SQRT_Z", "S"),
        ("SQRT_Z_DAG", "S_DAG"),
    ):
        assert frame_matrices(alias) is frame_matrices(canonical)

    for bad in ("I_ERROR", "II_ERROR", "M", "R", "MPAD", "E", "DEPOLARIZE1", "SPP", "SPP_DAG"):
        with pytest.raises(ValueError, match="Clifford unitary"):
            frame_matrices(bad)
    with pytest.raises(ValueError, match="Unknown Stim gate"):
        frame_matrices("NO_SUCH_GATE")


# -------------------------------------------------------------- 1Q & 2Q unitary oracles
def test_do_unitary_1q_exhaustive_oracle() -> None:
    """Check every 1Q unitary in Stim across all 32 (sx, sz, px, pz, skip) states."""
    gates_1q = sorted(
        name
        for name, gd in stim.gate_data().items()
        if gd.is_unitary and gd.is_single_qubit_gate
    )
    states = np.arange(32, dtype=np.uint8)
    sx = ((states >> 0) & 1).reshape(1, 32)
    sz = ((states >> 1) & 1).reshape(1, 32)
    px = ((states >> 2) & 1).reshape(1, 32)
    pz = ((states >> 3) & 1).reshape(1, 32)
    skip_bits = ((states >> 4) & 1).reshape(1, 32)
    t_x0 = sx ^ px
    t_z0 = sz ^ pz

    rows = np.array([0], dtype=np.intp)
    for bs in (32, 63, 64):
        pad = bs - 32
        sx_b = np.pad(sx, ((0, 0), (0, pad)))
        sz_b = np.pad(sz, ((0, 0), (0, pad)))
        px_b = np.pad(px, ((0, 0), (0, pad)))
        pz_b = np.pad(pz, ((0, 0), (0, pad)))
        sk_b = np.pad(skip_bits, ((0, 0), (0, pad)))
        for gname in gates_1q:
            fs = _init_flip_simulator_bits(sx_b, sz_b)
            mf = MaskedFrame(fs, 1, bs)
            mf.Px[:] = _pack_bool_rows(px_b, mf)
            mf.Pz[:] = _pack_bool_rows(pz_b, mf)
            skip_packed = _pack_bool_rows(sk_b, mf)

            mf.do_unitary(stim.CircuitInstruction(gname, [0]), (rows,), skip_packed)
            mf.read()
            got_x = _unpack_rows(mf.total(rows, "Z"), bs)[0, :32]
            got_z = _unpack_rows(mf.total(rows, "X"), bs)[0, :32]

            ref_x, ref_z = _tableau_apply_frame(gname, t_x0, t_z0)
            exp_x = np.where(skip_bits[0], t_x0[0], ref_x[0])
            exp_z = np.where(skip_bits[0], t_z0[0], ref_z[0])
            np.testing.assert_array_equal(got_x, exp_x, err_msg=f"{gname} X (bs={bs})")
            np.testing.assert_array_equal(got_z, exp_z, err_msg=f"{gname} Z (bs={bs})")
            _assert_padding_bits_zero(mf.Px, bs)
            _assert_padding_bits_zero(mf.Pz, bs)


def test_do_unitary_2q_oracle_all_gates() -> None:
    """Check every 2Q Clifford unitary in Stim against independent FlipSimulator."""
    gates_2q = sorted(
        name
        for name, gd in stim.gate_data().items()
        if gd.is_unitary and gd.is_two_qubit_gate
    )
    rng = np.random.default_rng(12021)
    bs = 65  # exercises uint8 + tail_mask path
    r0 = np.array([0], dtype=np.intp)
    r1 = np.array([1], dtype=np.intp)
    for gname in gates_2q:
        sx = rng.integers(0, 2, size=(2, bs), dtype=np.uint8)
        sz = rng.integers(0, 2, size=(2, bs), dtype=np.uint8)
        px = rng.integers(0, 2, size=(2, bs), dtype=np.uint8)
        pz = rng.integers(0, 2, size=(2, bs), dtype=np.uint8)
        sk = rng.integers(0, 2, size=(1, bs), dtype=np.uint8)
        t_x0 = sx ^ px
        t_z0 = sz ^ pz

        fs = _init_flip_simulator_bits(sx, sz)
        mf = MaskedFrame(fs, 2, bs)
        mf.Px[:] = _pack_bool_rows(px, mf)
        mf.Pz[:] = _pack_bool_rows(pz, mf)
        mf.do_unitary(
            stim.CircuitInstruction(gname, [0, 1]), (r0, r1), _pack_bool_rows(sk, mf)
        )
        mf.read()
        got_x = _unpack_rows(mf.total(np.array([0, 1]), "Z"), bs)
        got_z = _unpack_rows(mf.total(np.array([0, 1]), "X"), bs)

        ref_x, ref_z = _tableau_apply_frame(gname, t_x0, t_z0)
        exp_x = np.where(sk, t_x0, ref_x)
        exp_z = np.where(sk, t_z0, ref_z)
        np.testing.assert_array_equal(got_x, exp_x, err_msg=f"{gname} X")
        np.testing.assert_array_equal(got_z, exp_z, err_msg=f"{gname} Z")
        _assert_padding_bits_zero(mf.Px, bs)
        _assert_padding_bits_zero(mf.Pz, bs)


@pytest.mark.parametrize("bs", [1, 7, 8, 9, 57, 63, 64, 65, 100])
def test_random_multigate_sequence_vs_per_shot_oracle(bs: int) -> None:
    """Random 1Q/2Q unitary sequence with both masked and unmasked skip paths."""
    rng = np.random.default_rng(7000 + bs)
    n = 4
    sx0 = rng.integers(0, 2, size=(n, bs), dtype=np.uint8)
    sz0 = rng.integers(0, 2, size=(n, bs), dtype=np.uint8)
    fs = _init_flip_simulator_bits(sx0, sz0)
    mf = MaskedFrame(fs, n, bs)
    px0 = rng.integers(0, 2, size=(n, bs), dtype=np.uint8)
    pz0 = rng.integers(0, 2, size=(n, bs), dtype=np.uint8)
    mf.Px[:] = _pack_bool_rows(px0, mf)
    mf.Pz[:] = _pack_bool_rows(pz0, mf)

    # Track per-shot oracle flip frame using independent 1-shot FlipSimulators.
    tx = sx0 ^ px0
    tz = sz0 ^ pz0
    oracles = [
        _init_flip_simulator_bits(tx[:, b : b + 1], tz[:, b : b + 1])
        for b in range(bs)
    ]

    g1 = ("I", "X", "Y", "Z", "H", "SQRT_Y", "SQRT_Y_DAG", "H_NXZ", "S")
    g2 = ("II", "CX", "XCZ", "CZ", "XCX", "SWAP", "CXSWAP", "SWAPCX", "ISWAP")
    for step in range(30):
        mode = step % 3  # 0: skip=None, 1: all-zero skip, 2: random skip
        if rng.random() < 0.45:
            gate = g1[int(rng.integers(len(g1)))]
            q = int(rng.integers(n))
            op = stim.CircuitInstruction(gate, [q])
            r = np.array([q], dtype=np.intp)
            if mode == 0:
                sk_bits = np.zeros((1, bs), dtype=np.uint8)
                sk_arg = None
            elif mode == 1:
                sk_bits = np.zeros((1, bs), dtype=np.uint8)
                sk_arg = mf.zeros(1)
            else:
                sk_bits = rng.integers(0, 2, size=(1, bs), dtype=np.uint8)
                sk_arg = _pack_bool_rows(sk_bits, mf)
            mf.do_unitary(op, (r,), sk_arg)
            for b in range(bs):
                if not sk_bits[0, b]:
                    oracles[b].do(op)
        else:
            gate = g2[int(rng.integers(len(g2)))]
            a, bq = (int(v) for v in rng.choice(n, 2, replace=False))
            op = stim.CircuitInstruction(gate, [a, bq])
            ra = np.array([a], dtype=np.intp)
            rb = np.array([bq], dtype=np.intp)
            if mode == 0:
                sk_bits = np.zeros((1, bs), dtype=np.uint8)
                sk_arg = None
            elif mode == 1:
                sk_bits = np.zeros((1, bs), dtype=np.uint8)
                sk_arg = mf.zeros(1)
            else:
                sk_bits = rng.integers(0, 2, size=(1, bs), dtype=np.uint8)
                sk_arg = _pack_bool_rows(sk_bits, mf)
            mf.do_unitary(op, (ra, rb), sk_arg)
            for b in range(bs):
                if not sk_bits[0, b]:
                    oracles[b].do(op)

    mf.read()
    all_rows = np.arange(n, dtype=np.intp)
    got_x = _unpack_rows(mf.total(all_rows, "Z"), bs)
    got_z = _unpack_rows(mf.total(all_rows, "X"), bs)
    for b in range(bs):
        ox, oz, _, _, _ = oracles[b].to_numpy(output_xs=True, output_zs=True)
        np.testing.assert_array_equal(got_x[:, b], ox[:, 0].astype(np.uint8))
        np.testing.assert_array_equal(got_z[:, b], oz[:, 0].astype(np.uint8))
    _assert_padding_bits_zero(mf.Px, bs)
    _assert_padding_bits_zero(mf.Pz, bs)


# ----------------------------------------- buffer alignment, dtypes & tail_mask hygiene
@pytest.mark.parametrize("bs", _ODD_BATCH_SIZES)
def test_buffer_shapes_dtypes_alignment_and_tail_mask(bs: int) -> None:
    fs = stim.FlipSimulator(batch_size=bs, num_qubits=2, seed=11)
    mf = MaskedFrame(fs, 2, bs)
    expected_nbytes = (bs + 7) // 8
    assert mf.n == 2
    assert mf.batch_size == bs
    assert mf.nbytes == expected_nbytes
    if expected_nbytes % 8 == 0:
        assert mf.dtype == np.dtype(np.uint64)
        assert mf.Sx.ctypes.data % 8 == 0
        assert mf.Sz.ctypes.data % 8 == 0
    else:
        assert mf.dtype == np.dtype(np.uint8)
    assert mf.W == expected_nbytes // mf.dtype.itemsize
    assert mf._bx.shape == (2, expected_nbytes)
    assert mf._bz.shape == (2, expected_nbytes)

    rem = bs % 8
    if rem == 0:
        assert mf.tail_mask is None
    else:
        assert mf.tail_mask is not None
        assert not mf.tail_mask.flags.writeable
        assert mf.tail_mask.shape == (1, mf.W)
        mask_bytes = mf.tail_mask.view(np.uint8)
        assert int(mask_bytes[0, -1]) == (1 << rem) - 1
        if expected_nbytes > 1:
            assert np.all(mask_bytes[0, :-1] == 0xFF)

    # ones() must return a writeable copy with padding bits strictly 0.
    o = mf.ones(2)
    assert o.flags.writeable
    assert o.shape == (2, mf.W)
    _assert_padding_bits_zero(o, bs)
    assert int(_unpack_rows(o, bs).sum()) == 2 * bs

    # Poison _bx / _bz with 0xFF before read(); padding bits stay clean afterward.
    mf._bx.fill(0xFF)
    mf._bz.fill(0xFF)
    mf.read()
    _assert_padding_bits_zero(mf.Sx, bs)
    _assert_padding_bits_zero(mf.Sz, bs)

    # bernoulli / random keep padding bits 0 across p in {0, 0.3, 0.5, 1}.
    for p in (0.0, 0.3, 0.5, 1.0):
        _assert_padding_bits_zero(mf.bernoulli(3, p), bs)

    # Passing ~zero (dirty padding bits!) to add_pauli / set_x / do_pauli_op / do_unitary.
    all_ones_dirty = ~mf.zeros(1)
    r0 = np.array([0], dtype=np.intp)
    mf.add_pauli(r0, all_ones_dirty, True, True)
    _assert_padding_bits_zero(mf.Px, bs)
    _assert_padding_bits_zero(mf.Pz, bs)

    mf.set_x(r0, all_ones_dirty, one=True)
    _assert_padding_bits_zero(mf.Px, bs)

    # ~ones(1) has 0 on all real shots and 1s ONLY on padding bits when rem != 0.
    zero_valid_dirty_pad = ~mf.ones(1)
    read_calls = 0
    orig_read = mf.read

    def _counting_read() -> None:
        nonlocal read_calls
        read_calls += 1
        orig_read()

    mf.read = _counting_read  # type: ignore[method-assign]
    mf.do_pauli_op(stim.CircuitInstruction("X_ERROR", [0], [0.25]), (r0,), zero_valid_dirty_pad)
    assert read_calls == 0, "dirty padding bits triggered spurious read() in do_pauli_op"
    mf.do_unitary(stim.CircuitInstruction("H", [0]), (r0,), zero_valid_dirty_pad)
    assert read_calls == 0, "dirty padding bits triggered spurious read() in do_unitary"
    mf.set_x(r0, zero_valid_dirty_pad, one=True)
    assert read_calls == 0, "dirty padding bits triggered spurious read() in set_x"
    mf.read = orig_read  # type: ignore[method-assign]
    _assert_padding_bits_zero(mf.Px, bs)
    _assert_padding_bits_zero(mf.Pz, bs)


@pytest.mark.parametrize("bs", [1, 7, 8, 9, 63, 64, 65, 100])
def test_zero_qubits_bug4(bs: int) -> None:
    """BUG-4: MaskedFrame allows exact num_qubits == 0 without crashing to_numpy."""
    fs = stim.FlipSimulator(batch_size=bs, num_qubits=0, seed=5)
    mf = MaskedFrame(fs, 0, bs)
    assert mf.n == 0
    assert mf.Sx.shape == (0, mf.W)
    assert mf._bx.shape == (0, mf.nbytes)
    mf.read()
    mf.clear()
    mf.append(mf.ones(1))
    assert fs.num_measurements == 1
    got = fs.get_measurement_flips()
    assert got.shape == (1, bs)
    assert bool(got.all())


def test_validation_errors() -> None:
    fs = stim.FlipSimulator(batch_size=8, num_qubits=2, seed=1)
    with pytest.raises(ValueError, match="num_qubits"):
        MaskedFrame(fs, -1, 8)
    with pytest.raises(ValueError, match="num_qubits"):
        MaskedFrame(fs, True, 8)
    with pytest.raises(ValueError, match="batch_size"):
        MaskedFrame(fs, 2, 0)
    with pytest.raises(ValueError, match="batch_size"):
        MaskedFrame(fs, 2, True)
    with pytest.raises(ValueError, match="num_qubits"):
        MaskedFrame(fs, 3, 8)
    with pytest.raises(ValueError, match="batch_size"):
        MaskedFrame(fs, 2, 16)

    mf = MaskedFrame(fs, 2, 8)
    for bad_p in (
        float("nan"),
        float("inf"),
        float("-inf"),
        True,
        False,
        np.bool_(True),
        np.bool_(False),
        0.5 + 1j,
        np.complex128(0.5 + 99j),
        np.complex64(0.5 + 0j),
        -0.1,
        -1e-9,
        1.0 + 1e-9,
        1.1,
        2.0,
        np.float32(-0.5),
        -1,
        2,
        10**400,
        -(10**400),
        np.longdouble("-1e-400"),
        np.nextafter(np.longdouble(0), np.longdouble(-1)),
        np.nextafter(np.longdouble(1), np.longdouble(2)),
    ):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with pytest.raises(ValueError):
                mf.bernoulli(1, bad_p)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                mf.bernoulli(0, bad_p)  # type: ignore[arg-type]
        assert not caught, f"Unexpected warning for p={bad_p!r}: {caught}"

    for zero_p in (0, 0.0, -0.0, np.float32(0.0), np.float64(0.0), np.int64(0)):
        out0 = mf.bernoulli(2, zero_p)  # type: ignore[arg-type]
        assert out0.shape == (2, mf.W) and not bool(out0.any())
    for one_p in (1, 1.0, np.float32(1.0), np.float64(1.0), np.int64(1)):
        out1 = mf.bernoulli(2, one_p)  # type: ignore[arg-type]
        np.testing.assert_array_equal(out1, mf.ones(2))

    with pytest.raises(ValueError):
        mf.zeros(-1)
    with pytest.raises(ValueError):
        mf.ones(-1)
    with pytest.raises(ValueError, match="basis"):
        mf.total(np.array([0]), "Y")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="basis"):
        mf.kick(np.array([0]), "Y")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="row indexer"):
        mf.do_unitary(stim.CircuitInstruction("H", [0]), (np.array([0]), np.array([1])))
    with pytest.raises(ValueError, match="Mismatched row counts"):
        mf.do_unitary(
            stim.CircuitInstruction("CX", [0, 1]), (np.array([0]), np.array([0, 1]))
        )
    with pytest.raises(TypeError, match="Unsupported row indexer"):
        mf.kick((0, 1), "Z")
    with pytest.raises(TypeError, match="Unsupported row indexer"):
        mf.kick(True, "Z")
    with pytest.raises(TypeError, match="Unsupported row indexer"):
        mf.kick(np.bool_(True), "Z")
    with pytest.raises(TypeError, match="Unsupported row indexer"):
        mf.kick(np.bool_(False), "Z")
    with pytest.raises(IndexError, match="Boolean row mask length"):
        mf.kick(np.array([True, False, True]), "Z")
    with pytest.raises(IndexError, match="Boolean row mask length"):
        mf.kick(np.array([], dtype=np.bool_), "Z")
    with pytest.raises(IndexError, match="Boolean row mask length"):
        mf.kick([True, False, True], "Z")
    with pytest.raises(ValueError, match="0D or 1D"):
        mf.kick(np.array([[0, 1]], dtype=np.intp), "Z")
    mf.kick([True, False], "Z")
    with pytest.raises(ValueError, match="Expected 2D array"):
        mf.append(np.zeros((2, 3), dtype=np.uint8))
    with pytest.raises(ValueError, match="Expected 2D array"):
        mf.append(np.zeros((1,), dtype=mf.dtype))


@pytest.mark.parametrize("bs", [7, 8, 64])
def test_atomic_ops_on_invalid_rows_or_skip(bs: int) -> None:
    """Failed do_unitary / do_pauli_op / reset calls leave fs, Px, and Pz untouched."""
    rng = np.random.default_rng(1234 + bs)
    sx0 = rng.integers(0, 2, size=(2, bs), dtype=np.uint8)
    sz0 = rng.integers(0, 2, size=(2, bs), dtype=np.uint8)
    fs = _init_flip_simulator_bits(sx0, sz0)
    mf = MaskedFrame(fs, 2, bs)
    px0 = _pack_bool_rows(rng.integers(0, 2, size=(2, bs), dtype=np.uint8), mf)
    pz0 = _pack_bool_rows(rng.integers(0, 2, size=(2, bs), dtype=np.uint8), mf)
    mf.Px[:] = px0
    mf.Pz[:] = pz0

    def _assert_unchanged() -> None:
        got_x, got_z, _, _, _ = fs.to_numpy(output_xs=True, output_zs=True)
        np.testing.assert_array_equal(got_x.astype(np.uint8), sx0)
        np.testing.assert_array_equal(got_z.astype(np.uint8), sz0)
        np.testing.assert_array_equal(mf.Px, px0)
        np.testing.assert_array_equal(mf.Pz, pz0)

    h0 = stim.CircuitInstruction("H", [0])
    x0 = stim.CircuitInstruction("X", [0])
    cx01 = stim.CircuitInstruction("CX", [0, 1])
    xerr0 = stim.CircuitInstruction("X_ERROR", [0], [1.0])
    r0 = stim.CircuitInstruction("R", [0])

    for bad_row, exc_type in (
        (np.array([True, False, True]), IndexError),
        (np.array([True]), IndexError),
        (np.array([], dtype=np.bool_), IndexError),
        ([True, False, True], IndexError),
        (np.array([2], dtype=np.intp), IndexError),
        (np.array([-3], dtype=np.intp), IndexError),
        (2, IndexError),
        (np.array(2, dtype=np.intp), IndexError),
        (np.bool_(True), TypeError),
        (True, TypeError),
        ((0,), TypeError),
        (np.array([[0]], dtype=np.intp), ValueError),
        ([[0], [1]], ValueError),
        ([[0]], ValueError),
        (None, TypeError),
    ):
        with pytest.raises(exc_type):
            mf.do_unitary(h0, (bad_row,), None)
        _assert_unchanged()
        with pytest.raises(exc_type):
            mf.do_unitary(x0, (bad_row,), None)
        _assert_unchanged()
        with pytest.raises(exc_type):
            mf.do_pauli_op(xerr0, (bad_row,), None)
        _assert_unchanged()
        with pytest.raises(exc_type):
            mf.do_pauli_op(xerr0, (bad_row,), mf.ones(1))
        _assert_unchanged()
        with pytest.raises(exc_type):
            mf.reset(r0, bad_row)
        _assert_unchanged()

    # 2Q out-of-bounds second indexer and mixed scalar vs 1D indexer (CX and no-op II)
    ii01 = stim.CircuitInstruction("II", [0, 1])
    with pytest.raises(IndexError):
        mf.do_unitary(cx01, (np.array([0], dtype=np.intp), np.array([9], dtype=np.intp)))
    _assert_unchanged()
    for gate in (cx01, ii01):
        for pair in (
            (0, np.array([1], dtype=np.intp)),
            (np.array([0], dtype=np.intp), 1),
            (0, slice(1, 2)),
            (0, np.array([False, True])),
        ):
            with pytest.raises(ValueError, match="Mismatched row indexer shapes"):
                mf.do_unitary(gate, pair)
            _assert_unchanged()

    # Exact mask validation: non-ndarray, mismatched/signed dtypes, 0D/3D/narrow/scalar shapes
    r0 = np.array([0], dtype=np.intp)
    bad_skip_shape = mf.ones(2)
    with pytest.raises(ValueError, match="Incompatible skip mask shape"):
        mf.do_unitary(h0, (r0,), bad_skip_shape)
    _assert_unchanged()
    with pytest.raises(ValueError, match="Incompatible skip mask shape"):
        mf.do_unitary(x0, (r0,), bad_skip_shape)
    _assert_unchanged()
    with pytest.raises(ValueError, match="Incompatible skip mask shape"):
        mf.do_pauli_op(xerr0, (r0,), bad_skip_shape)
    _assert_unchanged()
    for bad_shape_mask in (
        np.ones((), dtype=mf.dtype),
        np.ones((1, 1, mf.W), dtype=mf.dtype),
        np.ones((1, mf.W + 1), dtype=mf.dtype),
    ):
        with pytest.raises(ValueError, match="Incompatible skip mask shape"):
            mf.do_unitary(h0, (0,), bad_shape_mask)
        _assert_unchanged()
        with pytest.raises(ValueError, match="Incompatible skip mask shape"):
            mf.do_pauli_op(xerr0, (0,), bad_shape_mask)
        _assert_unchanged()
        with pytest.raises(ValueError, match="Incompatible skip mask shape"):
            mf.do_pauli_op(xerr0, (), bad_shape_mask)
        _assert_unchanged()
    # Scalar row (W,) rejects 2D (1, W) mask atomically.
    with pytest.raises(ValueError, match="Incompatible skip mask shape"):
        mf.do_unitary(h0, (0,), mf.ones(1))
    _assert_unchanged()
    with pytest.raises(ValueError, match="Incompatible skip mask shape"):
        mf.do_pauli_op(xerr0, (0,), mf.ones(1))
    _assert_unchanged()

    other_uint = np.uint8 if mf.dtype == np.dtype(np.uint64) else np.uint64
    bad_masks: list[Any] = [
        1,
        [[1]],
        np.ones((1, mf.W), dtype=np.float64),
        np.ones((1, mf.W), dtype=np.bool_),
        np.ones((1, mf.W), dtype=other_uint),
        np.ones((1, mf.W), dtype=np.uint16),
        np.ones((1, mf.W), dtype=np.uint32),
        np.ones((1, mf.W), dtype=np.int8),
        np.ones((1, mf.W), dtype=np.int16),
        np.ones((1, mf.W), dtype=np.int32),
        np.ones((1, mf.W), dtype=np.int64),
    ]
    for bad_skip in bad_masks:
        with pytest.raises(TypeError):
            mf.do_unitary(h0, (r0,), bad_skip)
        _assert_unchanged()
        with pytest.raises(TypeError):
            mf.do_pauli_op(xerr0, (r0,), bad_skip)
        _assert_unchanged()
        with pytest.raises(TypeError):
            mf.do_pauli_op(xerr0, (), bad_skip)
        _assert_unchanged()
        with pytest.raises(TypeError):
            mf.set_x(r0, bad_skip, one=False)
        _assert_unchanged()
        with pytest.raises(TypeError):
            mf.add_pauli(r0, bad_skip, True, True)
        _assert_unchanged()
        with pytest.raises(TypeError):
            mf.kick(r0, "Z", bad_skip)
        _assert_unchanged()
        with pytest.raises(TypeError):
            mf.randomize(r0, bad_skip, True, True)
        _assert_unchanged()

    # Scalar bool / np.bool_ rejected across add_pauli / set_x / total / randomize.
    for bad_bool in (True, False, np.bool_(True), np.bool_(False)):
        with pytest.raises(TypeError):
            mf.total(bad_bool, "Z")
        with pytest.raises(TypeError):
            mf.add_pauli(bad_bool, mf.ones(1)[0], True, False)
        with pytest.raises(TypeError):
            mf.set_x(bad_bool, mf.ones(1)[0], one=True)
        with pytest.raises(TypeError):
            mf.randomize(bad_bool, mf.ones(1)[0], True, False)
        _assert_unchanged()

    # Narrow (1, 1) width-mismatch broadcast blocked when W > 1 (e.g. bs=16, W=2).
    if bs == 8:
        mf16 = MaskedFrame(stim.FlipSimulator(batch_size=16, num_qubits=2, seed=1), 2, 16)
        narrow = np.ones((1, 1), dtype=mf16.dtype)
        with pytest.raises(ValueError, match="Incompatible skip mask shape"):
            mf16.do_unitary(h0, (r0,), narrow)
        with pytest.raises(ValueError, match="Incompatible skip mask shape"):
            mf16.do_pauli_op(xerr0, (r0,), narrow)
        with pytest.raises(ValueError, match="Incompatible skip mask shape"):
            mf16.do_pauli_op(xerr0, (), narrow)
        with pytest.raises(ValueError, match="Incompatible mask shape"):
            mf16.set_x(r0, narrow, one=True)

    # Valid empty-rows do_pauli_op with non-zero mask executes op cleanly.
    fs_e = stim.FlipSimulator(batch_size=bs, num_qubits=1, seed=1)
    mf_e = MaskedFrame(fs_e, 1, bs)
    mf_e.do_pauli_op(stim.CircuitInstruction("TICK", []), (), mf_e.ones(1))

    # n == 0 accepts empty 1D boolean mask on both do_unitary and reset.
    fs0 = stim.FlipSimulator(batch_size=bs, num_qubits=0, seed=1)
    mf0 = MaskedFrame(fs0, 0, bs)
    empty_b = np.array([], dtype=np.bool_)
    mf0.do_unitary(stim.CircuitInstruction("H", []), (empty_b,), mf0.zeros(0))
    mf0.reset(stim.CircuitInstruction("R", []), empty_b)


def test_primitives_and_slice_alias_safety() -> None:
    """Slice / int / non-contiguous indexers never alias/overwrite across reads or swaps."""
    bs = 13
    sx = np.zeros((3, bs), dtype=np.uint8)
    sx[0, ::2] = 1
    sz = np.zeros((3, bs), dtype=np.uint8)
    sz[1, 1::2] = 1
    fs = _init_flip_simulator_bits(sx, sz)
    mf = MaskedFrame(fs, 3, bs)
    px0 = np.array(
        [[1 if i % 3 == 0 else 0 for i in range(bs)],
         [1 if i % 2 == 0 else 0 for i in range(bs)],
         [0] * bs],
        dtype=np.uint8,
    )
    pz0 = np.array(
        [[1 if i % 5 == 0 else 0 for i in range(bs)],
         [1 if i % 4 == 0 else 0 for i in range(bs)],
         [1] * bs],
        dtype=np.uint8,
    )
    mf.Px[:] = _pack_bool_rows(px0, mf)
    mf.Pz[:] = _pack_bool_rows(pz0, mf)

    # 1. do_unitary with slice(0, 2) on H (views Px/Pz — must NOT clobber old[0]!).
    mf.do_unitary(stim.CircuitInstruction("H", [0, 1]), (slice(0, 2),), None)
    mf.read()
    got_px = _unpack_rows(mf.Px, bs)
    got_pz = _unpack_rows(mf.Pz, bs)
    np.testing.assert_array_equal(got_px[:2], pz0[:2])
    np.testing.assert_array_equal(got_pz[:2], px0[:2])

    # 2. do_unitary with scalar int and 0-d ndarray on H.
    old_px2 = _unpack_rows(mf.Px[2:3], bs)[0].copy()
    old_pz2 = _unpack_rows(mf.Pz[2:3], bs)[0].copy()
    mf.do_unitary(stim.CircuitInstruction("H", [2]), (2,), None)
    np.testing.assert_array_equal(_unpack_rows(mf.Px[2:3], bs)[0], old_pz2)
    np.testing.assert_array_equal(_unpack_rows(mf.Pz[2:3], bs)[0], old_px2)
    mf.do_unitary(stim.CircuitInstruction("H", [2]), (np.array(2, dtype=np.intp),), None)
    np.testing.assert_array_equal(_unpack_rows(mf.Px[2:3], bs)[0], old_px2)
    np.testing.assert_array_equal(_unpack_rows(mf.Pz[2:3], bs)[0], old_pz2)

    # 3. do_pauli_op with slice(0, 2) must snapshot before fs.do() + read() overwrites Sx/Sz!
    tx_before = _unpack_rows(mf.total(slice(0, 2), "Z"), bs).copy()
    skip_all = mf.ones(2)
    mf.do_pauli_op(stim.CircuitInstruction("X_ERROR", [0, 1], [1.0]), (slice(0, 2),), skip_all)
    mf.read()
    tx_after = _unpack_rows(mf.total(slice(0, 2), "Z"), bs)
    np.testing.assert_array_equal(tx_after, tx_before)

    # 4. 1D broadcast mask (W,) on do_pauli_op, plus skip=None unmasked pass-through.
    sk_1d = mf.ones(1)[0]
    mf.do_pauli_op(stim.CircuitInstruction("X_ERROR", [0, 1], [1.0]), (slice(0, 2),), sk_1d)
    mf.read()
    np.testing.assert_array_equal(_unpack_rows(mf.total(slice(0, 2), "Z"), bs), tx_before)
    mf.do_pauli_op(stim.CircuitInstruction("X_ERROR", [0, 1], [1.0]), (slice(0, 2),), None)
    mf.read()
    np.testing.assert_array_equal(_unpack_rows(mf.total(slice(0, 2), "Z"), bs), tx_before ^ 1)
    mf.do_pauli_op(stim.CircuitInstruction("X_ERROR", [0, 1], [1.0]), (slice(0, 2),), None)
    mf.read()
    np.testing.assert_array_equal(_unpack_rows(mf.total(slice(0, 2), "Z"), bs), tx_before)

    # 5. set_x (one=False and one=True), empty set_x, reset, kick, randomize, empty slice.
    r0 = np.array([0], dtype=np.intp)
    mf.set_x(np.array([], dtype=np.intp), mf.ones(1), one=True)
    mf.set_x(r0, mf.ones(1), one=True)
    mf.read()
    np.testing.assert_array_equal(_unpack_rows(mf.total(r0, "Z"), bs)[0], np.ones(bs))
    mf.set_x(r0, mf.ones(1), one=False)
    mf.read()
    np.testing.assert_array_equal(_unpack_rows(mf.total(r0, "Z"), bs)[0], np.zeros(bs))

    mf.reset(stim.CircuitInstruction("R", [0]), r0)
    assert not bool(mf.Px[0].any()) and not bool(mf.Pz[0].any())
    mf.kick(0, "Z", mf.zeros(1)[0])
    mf.kick(np.array(0, dtype=np.intp), "X")
    mf.kick(..., "Z")
    mf.kick([0, 2], "X")
    mf.kick(np.array([True, False, True]), "Z")
    mf.kick(np.array([], dtype=np.intp), "Z")
    mf.add_pauli(r0, mf.ones(1), False, False)
    mf.randomize(np.array(1, dtype=np.intp), mf.ones(1)[0], x=True, z=False)
    mf.randomize(np.array([0]), mf.zeros(1), x=True, z=True)
    mf.randomize(np.array([], dtype=np.intp), mf.zeros(0), x=True, z=True)
    mf.randomize(np.array([0]), mf.ones(1), x=False, z=False)
    with pytest.raises(ValueError, match="1D"):
        mf.kick(np.ones((2, 1), dtype=np.bool_), "Z")
    mf.do_unitary(stim.CircuitInstruction("H", []), (slice(0, 0),), None)

    # 6. Non-contiguous append(flips[::2]) & empty append.
    flips = np.vstack([mf.ones(1), mf.zeros(1), mf.ones(1)])
    mf.append(flips[::2])
    assert fs.num_measurements == 2
    assert bool(fs.get_measurement_flips().all())
    mf.append(mf.zeros(0))
    assert fs.num_measurements == 2

    # 7. Empty bernoulli / zero clear leaves fs.num_measurements intact.
    assert mf.bernoulli(0, 0.5).shape == (0, mf.W)
    assert mf.zeros(0).shape == (0, mf.W)
    assert mf.ones(0).shape == (0, mf.W)
    mf.clear()
    assert not bool(mf.Px.any()) and not bool(mf.Pz.any())
    assert not bool(mf.Sx.any()) and not bool(mf.Sz.any())
    assert fs.num_measurements == 2


def test_mask_self_aliasing_and_rng_atomicity() -> None:
    """Masks aliasing frame buffers stay detached; bad kick/randomize leave RNG intact."""
    for bs in (8, 64):
        fs_a = stim.FlipSimulator(batch_size=bs, num_qubits=2, seed=42)
        fs_b = stim.FlipSimulator(batch_size=bs, num_qubits=2, seed=42)
        ma, mb = MaskedFrame(fs_a, 2, bs), MaskedFrame(fs_b, 2, bs)
        rng = np.random.default_rng(100 + bs)
        px = rng.integers(1, 255, size=(2, ma.nbytes), dtype=np.uint8)
        pz = rng.integers(1, 255, size=(2, ma.nbytes), dtype=np.uint8)
        ma.Px.view(np.uint8)[:] = px
        ma.Pz.view(np.uint8)[:] = pz
        mb.Px.view(np.uint8)[:] = px
        mb.Pz.view(np.uint8)[:] = pz
        ma.do_unitary(stim.CircuitInstruction("H", [0]), (slice(0, 1),), ma.Px[0:1])
        mb.do_unitary(stim.CircuitInstruction("H", [0]), (slice(0, 1),), mb.Px[0:1].copy())
        np.testing.assert_array_equal(ma.Px, mb.Px)
        np.testing.assert_array_equal(ma.Pz, mb.Pz)
        ma.do_unitary(
            stim.CircuitInstruction("SWAP", [0, 1]), (slice(0, 1), slice(1, 2)), ma.Pz[0:1]
        )
        mb.do_unitary(
            stim.CircuitInstruction("SWAP", [0, 1]),
            (slice(0, 1), slice(1, 2)),
            mb.Pz[0:1].copy(),
        )
        np.testing.assert_array_equal(ma.Px, mb.Px)
        np.testing.assert_array_equal(ma.Pz, mb.Pz)
        ma.add_pauli(slice(0, 1), ma.Px[0:1], True, True)
        mb.add_pauli(slice(0, 1), mb.Px[0:1].copy(), True, True)
        np.testing.assert_array_equal(ma.Px, mb.Px)
        np.testing.assert_array_equal(ma.Pz, mb.Pz)

    # Invalid kick / randomize calls must not advance Stim's RNG.
    fa = stim.FlipSimulator(batch_size=64, num_qubits=2, seed=7)
    fb = stim.FlipSimulator(batch_size=64, num_qubits=2, seed=7)
    ma, mb = MaskedFrame(fa, 2, 64), MaskedFrame(fb, 2, 64)
    with pytest.raises(IndexError):
        ma.kick(99, "Z")
    with pytest.raises(TypeError):
        ma.kick(0, "Z", np.ones((1,), dtype=np.uint8))
    with pytest.raises(IndexError):
        ma.randomize(99, ma.ones(1)[0], True, True)
    with pytest.raises(ValueError):
        ma.randomize([[0]], ma.ones(1), True, True)
    np.testing.assert_array_equal(ma.bernoulli(4, 0.5), mb.bernoulli(4, 0.5))


def test_bernoulli_matches_generate_bernoulli_samples_stream() -> None:
    """Preallocated ``out=`` buffer in ``bernoulli`` produces bit-identical Stim RNG output."""
    bs = 128
    k = 8
    p = 0.17
    fs_a = stim.FlipSimulator(batch_size=bs, num_qubits=1, seed=9876)
    fs_b = stim.FlipSimulator(batch_size=bs, num_qubits=1, seed=9876)
    mf = MaskedFrame(fs_a, 1, bs)
    got = mf.bernoulli(k, p).view(np.uint8).ravel()
    exp = fs_b.generate_bernoulli_samples(k * mf.nbytes * 8, p=p, bit_packed=True)
    np.testing.assert_array_equal(got, exp)


# ------------------------------------------------ FlipsideSimulator hook tests
class _MockMaskedHandler(CompiledOpHandler["FlipsideSimulator"]):
    needs_masked_frame = True

    def __init__(
        self,
        num_qubits: int,
        batch_size: int,
        static_reference: np.ndarray,
        num_instructions: int | None = None,
    ) -> None:
        self.num_qubits = num_qubits
        self.batch_size = batch_size
        self.static_reference = static_reference
        self.num_instructions = num_instructions
        self.clear_calls = 0

    def handle_op(self, op: stim.CircuitInstruction, sss: FlipsideSimulator) -> None:
        assert sss.masked_frame is not None
        sss.masked_frame.fs.do(op)

    def clear(self) -> None:
        self.clear_calls += 1


def test_flipside_simulator_hooks_skip_ir_and_sync_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"build_ir": 0, "known": 0, "sync": 0}

    def _boom_ir(*_args: Any, **_kwargs: Any) -> Any:
        calls["build_ir"] += 1
        raise AssertionError("build_ir should not be called in masked_frame mode")

    def _boom_known(*_args: Any, **_kwargs: Any) -> Any:
        calls["known"] += 1
        raise AssertionError("compute_known_states_uint8 should not be called")

    def _boom_sync(*_args: Any, **_kwargs: Any) -> Any:
        calls["sync"] += 1
        raise AssertionError("compute_sync_reference should not be called")

    monkeypatch.setattr(sim_flip_mod, "build_ir", _boom_ir)
    monkeypatch.setattr(sim_flip_mod, "compute_known_states_uint8", _boom_known)
    monkeypatch.setattr(sim_flip_mod, "compute_sync_reference", _boom_sync)

    circuit = stim.Circuit("R 0\nM 0\nDETECTOR rec[-1]")
    ref = np.array([False], dtype=np.bool_)
    ref.setflags(write=False)
    handler = _MockMaskedHandler(num_qubits=1, batch_size=7, static_reference=ref)

    sim = FlipsideSimulator(circuit, compiled_op_handler=handler, batch_size=7, seed=4)
    assert sim.masked_frame is not None
    assert sim._ir_cache is None
    assert sim._known_states_uint8 is None
    assert sim.ref_measurements is ref
    assert not sim.ref_measurements.flags.writeable
    sim.masked_frame.Px.fill(1)
    sim.clear()
    assert not bool(sim.masked_frame.Px.any())
    assert handler.clear_calls == 1
    sim.run()
    _ = sim.get_final_measurement_records()
    _ = sim.get_detector_flips()
    _ = sim.get_detector_flips(bit_packed=True)
    assert calls == {"build_ir": 0, "known": 0, "sync": 0}

    # Refuse disable_stabilizer_randomization=True
    with pytest.raises(ValueError, match="disable_stabilizer_randomization"):
        FlipsideSimulator(
            circuit,
            compiled_op_handler=handler,
            batch_size=7,
            disable_stabilizer_randomization=True,
        )

    # Validation mismatch checks
    with pytest.raises(ValueError, match="num_qubits"):
        FlipsideSimulator(
            circuit,
            compiled_op_handler=_MockMaskedHandler(2, 7, ref),
            batch_size=7,
        )
    with pytest.raises(ValueError, match="batch_size"):
        FlipsideSimulator(
            circuit,
            compiled_op_handler=_MockMaskedHandler(1, 8, ref),
            batch_size=7,
        )
    with pytest.raises(ValueError, match="static_reference length"):
        FlipsideSimulator(
            circuit,
            compiled_op_handler=_MockMaskedHandler(1, 7, np.zeros(2, dtype=np.bool_)),
            batch_size=7,
        )
    with pytest.raises(ValueError, match="1D"):
        FlipsideSimulator(
            circuit,
            compiled_op_handler=_MockMaskedHandler(
                1, 7, np.zeros((1, 1), dtype=np.bool_)
            ),
            batch_size=7,
        )
    with pytest.raises(ValueError, match="unrolled instructions"):
        FlipsideSimulator(
            circuit,
            compiled_op_handler=_MockMaskedHandler(1, 7, ref, num_instructions=99),
            batch_size=7,
        )


# ------------------------------------------------------------------ F5 odd batch sizes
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
_EXTRA_F5 = (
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


def _sample_f5_circuit(rng: np.random.Generator) -> stim.Circuit:
    n = int(rng.integers(2, 5))
    length = int(rng.integers(6, 22))
    lab = [int(v) for v in rng.integers(0, 2, n)]
    base = stim.Circuit()
    for _ in range(length):
        if rng.random() < 0.22:
            if rng.random() < 0.2:
                a, b = (int(v) for v in rng.choice(n, 2, replace=False))
                k2 = ("LEAK2", "VX2", "RET2")[int(rng.integers(3))]
                base.append("II", [a, b], tag=f"LEAKAGE_TRANSITION_2: (1.0, {_T2[k2]})")
            else:
                k1 = _EVENTS1[int(rng.integers(len(_EVENTS1)))]
                base.append(
                    "I",
                    [int(rng.integers(n))],
                    tag=f"LEAKAGE_TRANSITION_1: (1.0, {_T1[k1]})",
                )
            continue
        u = rng.random()
        tagged = rng.random() < 0.5
        if u < 0.22:
            q = int(rng.integers(n))
            base.append(
                _H_CLASS[int(rng.integers(len(_H_CLASS)))],
                [q],
                tag="CONDITIONED_ON_SELF: U" if tagged else "",
            )
            lab[q] ^= 1
        elif u < 0.30:
            base.append(_PAULIS[int(rng.integers(3))], [int(rng.integers(n))])
        elif u < 0.74:
            a, b = (int(v) for v in rng.choice(n, 2, replace=False))
            if rng.random() < 0.12:
                base.append("SWAP", [a, b], tag="LEAKAGE_SWAP")
                lab[a], lab[b] = lab[b], lab[a]
            else:
                pool = _EQ2 if lab[a] == lab[b] else _NEQ2
                base.append(
                    pool[int(rng.integers(len(pool)))],
                    [a, b],
                    tag="CONDITIONED_ON_PAIR: (U, U)" if tagged else "",
                )
        else:
            q = int(rng.integers(n))
            pool_m = _MEAS + _FLAG
            kind = pool_m[int(rng.integers(len(pool_m)))]
            if kind in _FLAG:
                base.append(
                    "M" if kind == "MF" else "MR",
                    [q],
                    tag="LEAKAGE_PROJECTION_Z: (1.0, 2)",
                )
            else:
                base.append(kind, [q])
            lab[q] = int(rng.integers(2))
    for q in range(n):
        base.append("M", [q])

    c = stim.Circuit()
    for inst in base:
        while rng.random() < 0.2:
            text, needs_rec = _EXTRA_F5[int(rng.integers(len(_EXTRA_F5)))]
            if needs_rec and c.num_measurements == 0:
                continue
            a, b = (int(v) for v in rng.choice(n, 2, replace=False))
            c += stim.Circuit(text.format(a=a, b=b))
        c.append(inst)
    return c


def _run_f5(seed: int, per_size: int, bs1_shots: int, other_shots: int) -> None:
    rng = np.random.default_rng(seed)
    skip_oh = LeakageUint8Flip(skip_leaked_gates=True)
    coset_oh = LeakageUint8Coset()
    for batch in _F5_BATCH_SIZES:
        shots = bs1_shots if batch == 1 else other_shots
        for i in range(per_size):
            c = _sample_f5_circuit(rng)
            if c.num_measurements > 64:
                continue
            assert check_frame_exact(c).ok
            coh_f = skip_oh.compile_op_handler(circuit=c, batch_size=batch)
            sim_f = FlipsideSimulator(
                c, compiled_op_handler=coh_f, batch_size=batch, seed=500 + i
            )
            chunks: list[np.ndarray] = []
            for _ in range(-(-shots // batch)):
                sim_f.clear()
                sim_f.run()
                chunks.append(np.array(sim_f.get_final_measurement_records()))
            assert sim_f.masked_frame is not None
            _assert_padding_bits_zero(sim_f.masked_frame.Px, batch)
            _assert_padding_bits_zero(sim_f.masked_frame.Pz, batch)
            assert coh_f._L is not None  # type: ignore[union-attr]
            _assert_padding_bits_zero(coh_f._L, batch)  # type: ignore[union-attr]
            for plane in coh_f._Lv.values():  # type: ignore[union-attr]
                _assert_padding_bits_zero(plane, batch)
            recs_f = np.concatenate(chunks, axis=0)

            coh_c = coset_oh.compile_op_handler(circuit=c, batch_size=other_shots)
            sim_c = CosetsideSimulator(
                c, compiled_op_handler=coh_c, batch_size=other_shots, seed=600 + i
            )
            sim_c.run()
            recs_c = np.asarray(sim_c.get_final_measurement_records())
            assert _affine(recs_f) == _affine(recs_c), (
                f"F5 mismatch at batch={batch}, i={i}:\n{c}"
            )


def test_f5_odd_batch_sizes_fast() -> None:
    """Fast F5 check across all 9 odd/even batch sizes + padding-bit invariant (BUG-5)."""
    _run_f5(seed=2028, per_size=2, bs1_shots=256, other_shots=1024)


@pytest.mark.slow
def test_f5_odd_batch_sizes_slow() -> None:
    """Full prototype F5 sweep: 9 batch sizes x 12 circuits = 108 circuits @ 1024 shots."""
    _run_f5(seed=2026, per_size=12, bs1_shots=1024, other_shots=1024)
