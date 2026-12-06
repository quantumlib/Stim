"""Bit-packed masked Pauli frame layered on top of ``stim.FlipSimulator``.

Stores the total Pauli frame ``T = S ^ P`` where ``S`` is the live frame inside
``stim.FlipSimulator`` (every gate and noise channel executes there on all shots)
and ``P`` is a bit-packed NumPy correction frame. Shots that skip a gate or noise
channel undo its action inside ``P`` using at most one or two bit-packed ``to_numpy``
reads instead of slow per-shot frame writes.
"""

from __future__ import annotations

from collections.abc import Sequence
import functools
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray
import stim  # type: ignore[import-untyped]

__all__ = ["MaskedFrame", "frame_matrices"]

FrameSpec = tuple[tuple[int, tuple[int, ...], tuple[int, ...]], ...]


def _validate_nonneg_int(value: object, name: str, *, allow_zero: bool = True) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be an integer, got {value!r}.")
    ival = int(value)
    if (ival < 0) if allow_zero else (ival <= 0):
        bound = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{name} must be a {bound} integer, got {value!r}.")
    return ival


def _snapshot(arr: NDArray[Any], rows: Any) -> NDArray[Any]:
    """Index ``arr[rows]``, copying views so in-place writes cannot alias snapshots."""
    sub = arr[rows]
    return sub.copy() if sub.base is not None else sub


def _is_scalar_index(rows: Any) -> bool:
    if isinstance(rows, (int, np.integer)) and not isinstance(rows, bool):
        return True
    return (
        isinstance(rows, np.ndarray)
        and rows.ndim == 0
        and np.issubdtype(rows.dtype, np.integer)
    )


def _check_row_indexer(rows: Any, n: int) -> None:
    """Reject unsupported row indexer types, dimensions, and bool-mask lengths."""
    if rows is None or isinstance(rows, (bool, np.bool_, tuple)):
        raise TypeError(f"Unsupported row indexer type {type(rows).__name__!r}.")
    if isinstance(rows, np.ndarray):
        if rows.dtype == np.bool_:
            if rows.ndim != 1:
                raise ValueError(f"Boolean row mask must be 1D, got shape {rows.shape}.")
            if rows.shape[0] != n:
                raise IndexError(
                    f"Boolean row mask length {rows.shape[0]} does not match "
                    f"num_qubits {n}."
                )
        elif rows.ndim > 1:
            raise ValueError(f"Row indexer must be 0D or 1D, got shape {rows.shape}.")
    elif (
        isinstance(rows, list)
        and rows
        and all(isinstance(x, (bool, np.bool_)) for x in rows)
        and len(rows) != n
    ):
        raise IndexError(
            f"Boolean row mask length {len(rows)} does not match num_qubits {n}."
        )


def _check_mask(
    mask: Any,
    expected_dtype: np.dtype[Any],
    expected_w: int,
    target_shape: tuple[int, ...] | None = None,
    *,
    label: str = "Mask",
) -> None:
    """Validate packed bit-mask ndarray type, exact dtype, word width, and shape."""
    if not isinstance(mask, np.ndarray):
        raise TypeError(
            f"{label} must be an ndarray with dtype {expected_dtype}, "
            f"got {type(mask).__name__}."
        )
    if mask.dtype != expected_dtype:
        raise TypeError(
            f"{label} must have dtype {expected_dtype}, got {mask.dtype}."
        )
    if mask.ndim not in (1, 2) or mask.shape[-1] != expected_w:
        raise ValueError(
            f"Incompatible {label.lower()} shape {mask.shape}: expected 1D "
            f"({expected_w},) or 2D (rows, {expected_w})."
        )
    if target_shape is None or mask.shape == target_shape:
        return
    if len(target_shape) == 1 or (mask.ndim == 2 and mask.shape[0] != 1):
        raise ValueError(
            f"Incompatible {label.lower()} shape {mask.shape} for rows shape "
            f"{target_shape}."
        )


def _pauli_symplectic_matrix(tableau: stim.Tableau) -> NDArray[np.uint8]:
    """Build the ``(2k, 2k)`` GF(2) symplectic matrix for a ``k``-qubit tableau.

    Bit order is ``(x0, z0)`` for 1-qubit gates and ``(x0, z0, x1, z1)`` for 2-qubit gates.
    """
    k = len(tableau)
    mat = np.zeros((2 * k, 2 * k), dtype=np.uint8)
    for q in range(k):
        for col, ps in ((2 * q, tableau.x_output(q)), (2 * q + 1, tableau.z_output(q))):
            for r in range(k):
                pauli = ps[r]
                mat[2 * r, col] = pauli in (1, 2)
                mat[2 * r + 1, col] = pauli in (2, 3)
    return mat


@functools.cache
def _gate_spec_canonical(canonical_name: str) -> tuple[int, FrameSpec]:
    tableau = stim.Tableau.from_named_gate(canonical_name)
    k = len(tableau)
    fwd = _pauli_symplectic_matrix(tableau)
    inv = _pauli_symplectic_matrix(tableau.inverse())
    eye = np.eye(2 * k, dtype=np.uint8)
    changed: list[tuple[int, tuple[int, ...], tuple[int, ...]]] = []
    for i in range(2 * k):
        if (fwd[i] != eye[i]).any():
            terms = tuple(int(j) for j in np.flatnonzero(fwd[i]))
            undo_terms = tuple(int(j) for j in np.flatnonzero(inv[i] ^ eye[i]))
            changed.append((i, terms, undo_terms))
    return k, tuple(changed)


@functools.cache
def _gate_spec(name: str) -> tuple[int, FrameSpec]:
    try:
        gd = stim.gate_data(name)
    except IndexError as exc:
        raise ValueError(f"Unknown Stim gate {name!r}.") from exc
    if not gd.is_unitary or not (gd.is_single_qubit_gate or gd.is_two_qubit_gate):
        raise ValueError(
            f"Expected a 1- or 2-qubit Clifford unitary gate, got {name!r}."
        )
    return _gate_spec_canonical(gd.name)


def frame_matrices(name: str) -> FrameSpec:
    """Return cached symplectic frame rules for a 1- or 2-qubit Clifford unitary gate.

    Aliases (e.g. ``"CNOT"`` -> ``"CX"``) normalize via ``stim.gate_data`` so they share
    the same cached tuple. Bit order is ``(x0, z0)`` for 1Q gates and ``(x0, z0, x1, z1)``
    for 2Q gates. Each returned entry ``(i, terms, undo_terms)`` covers one output bit
    whose row differs from the identity:

    - forward on executing shots: ``new_i = XOR_{j in terms} old_j``
    - undo delta on skipped shots: ``old_i ^ new_i = XOR_{j in undo_terms} stim_new_j``
    """
    return _gate_spec(name)[1]


class MaskedFrame:
    """Total Pauli frame ``T = S ^ P`` layered on top of a ``stim.FlipSimulator``.

    All masks and bit planes are shaped ``(rows, W)`` in ``self.dtype`` (``uint64`` when
    ``nbytes % 8 == 0``, else ``uint8``) matching Stim's little-endian bit-packed layout.
    When ``batch_size % 8 != 0``, ``tail_mask`` masks out unused padding bits in ``>= batch_size``
    so every buffer maintained by ``MaskedFrame`` keeps padding bits identically ``0``.
    """

    def __init__(
        self,
        flip_simulator: stim.FlipSimulator,
        num_qubits: int,
        batch_size: int,
    ) -> None:
        n = _validate_nonneg_int(num_qubits, "num_qubits", allow_zero=True)
        bs = _validate_nonneg_int(batch_size, "batch_size", allow_zero=False)
        if flip_simulator.num_qubits != n:
            raise ValueError(
                f"flip_simulator.num_qubits ({flip_simulator.num_qubits}) "
                f"does not match num_qubits ({n})."
            )
        if flip_simulator.batch_size != bs:
            raise ValueError(
                f"flip_simulator.batch_size ({flip_simulator.batch_size}) "
                f"does not match batch_size ({bs})."
            )

        self.fs: stim.FlipSimulator = flip_simulator
        self.n: int = n
        self.batch_size: int = bs
        self.nbytes: int = (bs + 7) // 8
        self.dtype: np.dtype[Any] = np.dtype(
            np.uint64 if self.nbytes % 8 == 0 else np.uint8
        )
        self.W: int = self.nbytes // self.dtype.itemsize

        # Allocate Sx/Sz in self.dtype FIRST so uint64 views satisfy native alignment.
        self.Sx: NDArray[Any] = np.zeros((self.n, self.W), dtype=self.dtype)
        self.Sz: NDArray[Any] = np.zeros((self.n, self.W), dtype=self.dtype)
        self._bx: NDArray[np.uint8] = self.Sx.view(np.uint8)
        self._bz: NDArray[np.uint8] = self.Sz.view(np.uint8)
        self.Px: NDArray[Any] = np.zeros((self.n, self.W), dtype=self.dtype)
        self.Pz: NDArray[Any] = np.zeros((self.n, self.W), dtype=self.dtype)

        # Build _ones byte-by-byte so tail padding masks remain endian-independent.
        self._ones: NDArray[Any] = np.empty((1, self.W), dtype=self.dtype)
        ones_bytes = self._ones.view(np.uint8)
        ones_bytes.fill(0xFF)
        rem = bs % 8
        if rem == 0:
            self.tail_mask: NDArray[Any] | None = None
        else:
            ones_bytes[0, -1] = (1 << rem) - 1
            self.tail_mask = self._ones
        self._ones.setflags(write=False)

    def _mask_bits(self, mask: NDArray[Any]) -> NDArray[Any]:
        """Clear unused tail padding bits while preserving 1D ``(W,)`` vs 2D ``(k, W)`` shape."""
        if self.tail_mask is None:
            return mask
        if mask.ndim == 1:
            return mask & self.tail_mask[0]
        return mask & self.tail_mask

    def _detach_mask(self, mask: NDArray[Any]) -> NDArray[Any]:
        """Copy ``mask`` if its buffer overlaps any frame plane in place."""
        if any(
            np.shares_memory(mask, plane)
            for plane in (self.Px, self.Pz, self.Sx, self.Sz)
        ):
            return mask.copy()
        return mask

    def clear(self) -> None:
        """Zero correction and scratch frame planes without calling ``fs.clear()``."""
        self.Px.fill(0)
        self.Pz.fill(0)
        self.Sx.fill(0)
        self.Sz.fill(0)

    def zeros(self, k: int) -> NDArray[Any]:
        """Allocate a fresh all-zero ``(k, W)`` packed bit-plane array."""
        rows = _validate_nonneg_int(k, "k", allow_zero=True)
        return np.zeros((rows, self.W), dtype=self.dtype)

    def ones(self, k: int) -> NDArray[Any]:
        """Allocate a fresh writeable ``(k, W)`` packed array with valid shots set to ``1``."""
        rows = _validate_nonneg_int(k, "k", allow_zero=True)
        return np.repeat(self._ones, rows, axis=0)

    def read(self) -> None:
        """Snapshot Stim's live X/Z flip frame into ``self.Sx`` and ``self.Sz``."""
        self.fs.to_numpy(bit_packed=True, output_xs=self._bx, output_zs=self._bz)
        if self.tail_mask is not None:
            self.Sx &= self.tail_mask
            self.Sz &= self.tail_mask

    def bernoulli(self, k: int, p: float) -> NDArray[Any]:
        """Sample ``k`` rows of packed independent Bernoulli(``p``) bits using Stim's RNG."""
        rows = _validate_nonneg_int(k, "k", allow_zero=True)
        if isinstance(p, (bool, np.bool_)) or not isinstance(
            p, (int, float, np.integer, np.floating)
        ):
            raise ValueError(f"Probability p must be a finite real number, got {p!r}.")
        if not (0 <= p <= 1):
            raise ValueError(f"Probability p must be in [0, 1], got {p!r}.")
        pf = float(p)
        if rows == 0 or pf == 0.0:
            return self.zeros(rows)
        if pf == 1.0:
            return self.ones(rows)
        out: NDArray[Any] = np.empty((rows, self.W), dtype=self.dtype)
        self.fs.generate_bernoulli_samples(
            rows * self.nbytes * 8,
            p=pf,
            bit_packed=True,
            out=out.view(np.uint8).ravel(),
        )
        if self.tail_mask is not None:
            out &= self.tail_mask
        return out

    def random(self, k: int) -> NDArray[Any]:
        """Sample ``k`` rows of uniformly random bits using Stim's RNG."""
        return self.bernoulli(k, 0.5)

    def total(self, rows: Any, basis: Literal["X", "Z"]) -> NDArray[Any]:
        """Return total X bits (``basis='Z'``) or Z bits (``basis='X'``). Call ``read()`` first."""
        if basis not in ("X", "Z"):
            raise ValueError(f"Expected basis 'X' or 'Z', got {basis!r}.")
        self._validate_rows(rows)
        if basis == "Z":
            return self.Sx[rows] ^ self.Px[rows]
        return self.Sz[rows] ^ self.Pz[rows]

    def _validate_rows(self, rows: Any) -> tuple[int, ...]:
        """Validate a 0D/1D row indexer against ``self.Px`` without copying batch data."""
        _check_row_indexer(rows, self.n)
        sub = self.Px[:, :0][rows]
        scalar = _is_scalar_index(rows)
        if sub.ndim != (1 if scalar else 2):
            raise ValueError(
                f"Row indexer must be 0D or 1D, got indexed shape {sub.shape[:-1]}."
            )
        return (self.W,) if scalar else (int(sub.shape[0]), self.W)

    def do_unitary(
        self,
        op: stim.CircuitInstruction,
        rows: Sequence[Any],
        skip: NDArray[Any] | None = None,
    ) -> None:
        """Apply a 1Q or 2Q Clifford gate in shots where ``skip`` is ``0``.

        Callers must ensure that every target qubit appears at most once across ``rows``.
        Does not apply constant Pauli gate twists (``X``, ``Y``, ``Z``, ``SQRT_Y``, etc.).
        """
        arity, changed = _gate_spec(op.name)
        if len(rows) != arity:
            raise ValueError(
                f"Expected {arity} row indexer(s) for {op.name!r}, got {len(rows)}."
            )
        shapes = [self._validate_rows(r) for r in rows]
        if arity == 2 and shapes[0] != shapes[1]:
            if len(shapes[0]) == 2 and len(shapes[1]) == 2:
                raise ValueError(
                    f"Mismatched row counts for {op.name!r}: "
                    f"{shapes[0][0]} vs {shapes[1][0]}."
                )
            raise ValueError(
                f"Mismatched row indexer shapes for {op.name!r}: "
                f"{shapes[0]} vs {shapes[1]}."
            )
        if skip is not None:
            _check_mask(skip, self.dtype, self.W, shapes[0], label="Skip mask")
        if not changed or (len(shapes[0]) == 2 and shapes[0][0] == 0):
            self.fs.do(op)
            return
        planes = (
            [(self.Px, rows[0]), (self.Pz, rows[0])]
            if arity == 1
            else [
                (self.Px, rows[0]),
                (self.Pz, rows[0]),
                (self.Px, rows[1]),
                (self.Pz, rows[1]),
            ]
        )
        old = [_snapshot(arr, r) for arr, r in planes]
        skip_m: NDArray[Any] | None = self._mask_bits(skip) if skip is not None else None
        masked = skip_m is not None and bool(skip_m.any())
        self.fs.do(op)
        if masked:
            assert skip_m is not None
            skip_m = self._detach_mask(skip_m)
            self.read()
            keep = ~skip_m
            stim_new = [
                (self.Sx if arr is self.Px else self.Sz)[r] for arr, r in planes
            ]
        for i, terms, undo_terms in changed:
            new = old[terms[0]]
            for j in terms[1:]:
                new = new ^ old[j]
            if masked:
                assert skip_m is not None
                undo = stim_new[undo_terms[0]]
                for j in undo_terms[1:]:
                    undo = undo ^ stim_new[j]
                new = (keep & new) | (skip_m & (old[i] ^ undo))
            arr, r = planes[i]
            arr[r] = new

    def add_pauli(self, rows: Any, mask: NDArray[Any], x: bool, z: bool) -> None:
        """XOR a Pauli ``(x, z)`` frame update into ``Px`` / ``Pz`` on valid ``mask`` shots."""
        target_shape = self._validate_rows(rows)
        _check_mask(mask, self.dtype, self.W, target_shape)
        if not (x or z):
            return
        m = self._mask_bits(mask)
        if x and z:
            m = self._detach_mask(m)
        if x:
            self.Px[rows] ^= m
        if z:
            self.Pz[rows] ^= m

    def do_pauli_op(
        self,
        op: stim.CircuitInstruction,
        rows: Sequence[Any],
        skip: NDArray[Any] | None,
    ) -> None:
        """Execute a Pauli-noise / classical-feedback op, undoing deltas where ``skip`` is ``1``."""
        shapes = [self._validate_rows(r) for r in rows]
        if skip is not None:
            if shapes:
                for shape in shapes:
                    _check_mask(skip, self.dtype, self.W, shape, label="Skip mask")
            else:
                _check_mask(skip, self.dtype, self.W, label="Skip mask")
            skip_m: NDArray[Any] | None = self._mask_bits(skip)
        else:
            skip_m = None
        if skip_m is None or not shapes or not bool(skip_m.any()):
            self.fs.do(op)
            return
        skip_m = self._detach_mask(skip_m)
        self.read()
        before = [(_snapshot(self.Sx, r), _snapshot(self.Sz, r)) for r in rows]
        self.fs.do(op)
        self.read()
        for r, (x0, z0) in zip(rows, before):
            self.Px[r] ^= skip_m & (x0 ^ self.Sx[r])
            self.Pz[r] ^= skip_m & (z0 ^ self.Sz[r])

    def append(self, flips: NDArray[Any]) -> None:
        """Append packed measurement flips ``(m, W)`` to the underlying ``FlipSimulator``."""
        arr = np.asarray(flips)
        if arr.dtype != self.dtype or arr.ndim != 2 or arr.shape[1] != self.W:
            raise ValueError(
                f"Expected 2D array with dtype {self.dtype} and width {self.W}, "
                f"got shape {arr.shape} and dtype {arr.dtype}."
            )
        if arr.shape[0] == 0:
            return
        if self.tail_mask is not None:
            arr = arr & self.tail_mask
        self.fs.append_measurement_flips(np.ascontiguousarray(arr).view(np.uint8))

    def kick(
        self,
        rows: Any,
        basis: Literal["X", "Z"],
        mask: NDArray[Any] | None = None,
    ) -> None:
        """Apply measurement back-action by randomising the conjugate frame bit."""
        if basis not in ("X", "Z"):
            raise ValueError(f"Expected basis 'X' or 'Z', got {basis!r}.")
        target_shape = self._validate_rows(rows)
        if mask is not None:
            _check_mask(mask, self.dtype, self.W, target_shape)
        scalar = len(target_shape) == 1
        k = 1 if scalar else target_shape[0]
        if k == 0:
            return
        target = self.Pz if basis == "Z" else self.Px
        if mask is None:
            r = self.random(k)
            target[rows] ^= r[0] if scalar else r
            return
        m = self._mask_bits(mask)
        if not bool(m.any()):
            return
        r = self.random(k)
        target[rows] ^= m & (r[0] if scalar else r)

    def reset(self, reset_op: stim.CircuitInstruction, rows: Any) -> None:
        """Execute a Stim reset instruction and zero the corresponding ``P`` rows."""
        self._validate_rows(rows)
        self.fs.do(reset_op)
        self.Px[rows] = 0
        self.Pz[rows] = 0

    def set_x(self, rows: Any, mask: NDArray[Any], one: bool) -> None:
        """Force total X bit to ``one`` in masked shots (Z-basis reset without conjugate kick)."""
        target_shape = self._validate_rows(rows)
        _check_mask(mask, self.dtype, self.W, target_shape)
        if len(target_shape) == 2 and target_shape[0] == 0:
            return
        m = self._mask_bits(mask)
        if not bool(m.any()):
            return
        m = self._detach_mask(m)
        self.read()
        s = self.Sx[rows]
        p = self.Px[rows]
        self.Px[rows] = (p & ~m) | (m & (~s if one else s))

    def randomize(self, rows: Any, mask: NDArray[Any], x: bool, z: bool) -> None:
        """XOR random bits into ``Px`` and/or ``Pz`` on the valid ``mask`` shots."""
        target_shape = self._validate_rows(rows)
        _check_mask(mask, self.dtype, self.W, target_shape)
        if not (x or z):
            return
        scalar = len(target_shape) == 1
        k = 1 if scalar else target_shape[0]
        if k == 0:
            return
        m = self._mask_bits(mask)
        if not bool(m.any()):
            return
        if x and z:
            m = self._detach_mask(m)
        if x:
            r = self.random(k)
            self.Px[rows] ^= m & (r[0] if scalar else r)
        if z:
            r = self.random(k)
            self.Pz[rows] ^= m & (r[0] if scalar else r)
