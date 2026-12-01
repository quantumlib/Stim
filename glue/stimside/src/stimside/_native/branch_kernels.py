"""Thin ctypes ABI bindings and RAII handles for the production `mbr_*` stabilizer-branch kernels.

Compiled into `libmagic_kernels.so` via `branch_kernels.hpp` (ABI version `mbr_abi_v2`).

Production C ABI exports (23 symbols):
- Version & leak counters (3): `mbr_abi_v2`, `mbr_live_states`, `mbr_live_stores`
- State handle inspection/cleanup (3): `mbr_state_destroy`, `mbr_state_header`,
  `mbr_state_export_arrays`
- Store lifecycle, limits, inspection & counters (12): `mbr_store_create`, `mbr_store_destroy`,
  `mbr_store_clear`, `mbr_store_set_max_components`, `mbr_store_set_work_limit`,
  `mbr_store_work_info`, `mbr_store_node_count`, `mbr_store_node_info`,
  `mbr_store_node_branch`, `mbr_store_node_pending`, `mbr_store_node_dense`,
  `mbr_store_counters`
- Vectorized batch-walk kernels (5): `mbr_batch_step_rotations`, `mbr_batch_step_qturns`,
  `mbr_batch_step_meas`, `mbr_batch_step_peek`, `mbr_batch_step_postselect`

The 24 test-only differential/oracle exports live in
`glue/stimside/test_data/branch_test_api/`.
"""

from __future__ import annotations

import ctypes
import functools
import math
import numbers
import operator
import sys
from pathlib import Path
from typing import Any

import numpy as np

from stimside._native._kernel_loader import AbiSpec, get_lib, resolve_so
from stimside._native.magic_kernels import addr

_LIB_INSTANCE: ctypes.CDLL | None = None

_VP = ctypes.c_void_p
_SZ = ctypes.c_size_t
_I32 = ctypes.c_int32
_I64 = ctypes.c_int64
_U8 = ctypes.c_uint8
_U32 = ctypes.c_uint32
_U64 = ctypes.c_uint64

MBR_OK = 0
MBR_ERR_INVALID_ARG = -1
MBR_ERR_OOM = -2
MBR_ERR_FLOAT_DRIFT = -3
MBR_ERR_BUDGET = -4
MBR_ERR_WORK_BUDGET = -5

MBR_KIND_T = 0
MBR_KIND_CCZ = 1
MBR_KIND_SKIP = 2
MBR_KIND_CFAULT = 3
MBR_KIND_MEAS = 4
MBR_KIND_PEEK = 5
MBR_KIND_POST = 6
MBR_KIND_URESET = 7
MBR_KIND_NAMES: tuple[str, ...] = (
    "T", "CCZ", "SKIP", "CFAULT", "MEAS", "PEEK", "POST", "URESET"
)

MBR_MEAS_DEFINITE = 0
MBR_MEAS_ABSORBED = 1
MBR_MEAS_FORKED = 2

_BRANCH_STORE_MAX_NODES = 300_000
_BRANCH_STORE_MAX_BYTES = 512 * 1024 * 1024
_MAX_QUBITS = 0x7FFFFFFF
_SIZE_MAX = (1 << (8 * ctypes.sizeof(ctypes.c_size_t))) - 1


class BranchBudgetError(RuntimeError):
    """Raised when a native branch operation exceeds `max_components` (status -4)."""


class BranchWorkBudgetError(BranchBudgetError):
    """Raised when a native branch operation exceeds the armed work limit (status -5)."""


def _check_rc(rc: int, op: str) -> None:
    if rc == MBR_OK:
        return
    if rc == MBR_ERR_INVALID_ARG:
        raise ValueError(f"{op}: invalid arguments or state invariants (rc={rc})")
    if rc == MBR_ERR_OOM:
        raise MemoryError(f"{op}: out of memory (rc={rc})")
    if rc == MBR_ERR_FLOAT_DRIFT:
        raise FloatingPointError(f"{op}: numerical drift exceeded tolerance (rc={rc})")
    if rc == MBR_ERR_BUDGET:
        raise BranchBudgetError(f"{op}: branch count exceeded max_components (rc={rc})")
    if rc == MBR_ERR_WORK_BUDGET:
        raise BranchWorkBudgetError(f"{op}: work count exceeded probe work limit (rc={rc})")
    raise RuntimeError(f"{op}: unexpected native status {rc}")


_SPECS: tuple[AbiSpec, ...] = (
    ("mbr_abi_v2", [], _I32),
    ("mbr_live_states", [], _SZ),
    ("mbr_live_stores", [], _SZ),
    ("mbr_state_destroy", [_VP], None),
    ("mbr_state_header", [_VP, _VP, _VP, _VP], _I32),
    ("mbr_state_export_arrays", [_VP, _VP, _VP, _VP, _VP, _VP], _I32),
    ("mbr_store_create", [_SZ, _SZ, _VP], _I32),
    ("mbr_store_destroy", [_VP], None),
    ("mbr_store_clear", [_VP], _I32),
    ("mbr_store_set_max_components", [_VP, _SZ], _I32),
    ("mbr_store_set_work_limit", [_VP, _U64], _I32),
    ("mbr_store_work_info", [_VP, _VP, _VP], _I32),
    ("mbr_store_node_count", [_VP, _VP], _I32),
    ("mbr_store_node_info", [_VP, _I64, _VP, _VP, _VP], _I32),
    ("mbr_store_node_branch", [_VP, _I64, _SZ, _VP, _VP], _I32),
    ("mbr_store_node_pending", [_VP, _I64, _VP, _VP, _VP, _VP], _I32),
    ("mbr_store_node_dense", [_VP, _I64, _I32, _VP, _SZ], _I32),
    ("mbr_store_counters", [_VP, _VP], _I32),
    (
        "mbr_batch_step_rotations",
        [_VP, _SZ, _VP, _U64, _U8, _SZ, _VP, _VP, _SZ, _VP, _VP, _VP, _VP, _VP, _VP, _VP, _VP, _VP],
        _I32,
    ),
    (
        "mbr_batch_step_qturns",
        [_VP, _SZ, _VP, _U64, _U8, _SZ, _VP, _VP, _VP, _VP, _VP, _VP, _VP],
        _I32,
    ),
    (
        "mbr_batch_step_meas",
        [
            _VP, _SZ, _VP, _U64, _U8, _VP, _VP, _U8, _VP, _VP, _VP, _VP, _U8,
            _VP, _VP, _VP, _VP, _VP, _VP, _VP,
        ],
        _I32,
    ),
    ("mbr_batch_step_peek", [_VP, _SZ, _U64, _VP, _VP, _U8, _VP, _VP, _VP, _VP], _I32),
    (
        "mbr_batch_step_postselect",
        [_VP, _SZ, _VP, _U64, _VP, _VP, _U8, _VP, _VP, _VP, _VP, _VP, _VP, _VP],
        _I32,
    ),
)


def _resolve_magic_kernels_so(force_recompile: bool = False) -> Path:
    return resolve_so(__file__, "magic_kernels", force_recompile)


def get_branch_kernels_lib(force_recompile: bool = False) -> ctypes.CDLL:
    """Return the cached shared library with the production `mbr_*` ABI v2 bound."""
    return get_lib(
        sys.modules[__name__],
        "magic_kernels",
        "mbr_abi_v2",
        _SPECS,
        force_recompile=force_recompile,
    )


def _as_index(val: Any, name: str) -> int:
    if isinstance(val, (bool, np.bool_)):
        raise TypeError(f"{name} must be an integer, got bool")
    return operator.index(val)


def _as_contiguous(arr: Any, dtype: Any, shape: tuple[int, ...], name: str) -> np.ndarray:
    target = np.dtype(dtype)
    a = arr if isinstance(arr, np.ndarray) else np.asarray(arr, dtype=object)
    if a.shape != shape:
        raise ValueError(f"{name} must have shape {shape}, got {a.shape}")
    if a.dtype == target and a.dtype.isnative and a.flags.c_contiguous and a.flags.aligned:
        return a
    info = np.iinfo(target)
    if a.dtype == object:
        vals: list[int] = []
        for x in a.flat:
            if isinstance(x, (bool, np.bool_)):
                raise TypeError(f"{name} elements must be integers, got bool")
            v = operator.index(x)
            if v < info.min or v > info.max:
                raise ValueError(
                    f"{name} value {v} out of range for {target} [{info.min}, {info.max}]"
                )
            vals.append(v)
        return np.array(vals, dtype=target).reshape(shape)
    if a.dtype.kind not in ("i", "u"):
        raise TypeError(f"{name} must have an integer dtype, got {a.dtype}")
    if a.size > 0 and a.dtype != target:
        lo, hi = int(a.min()), int(a.max())
        if lo < info.min or hi > info.max:
            raise ValueError(
                f"{name} values [{lo}, {hi}] out of range for {target} [{info.min}, {info.max}]"
            )
    return np.require(a, dtype=target, requirements=("C", "A"))


def _as_rw_contiguous(arr: Any, dtype: Any, shape: tuple[int, ...], name: str) -> np.ndarray:
    """Validate an in/out caller ndarray (zero-copy; native, C-contiguous, aligned, writeable)."""
    if not isinstance(arr, np.ndarray):
        raise TypeError(f"{name} must be a numpy.ndarray, got {type(arr).__name__}")
    target = np.dtype(dtype)
    if arr.shape != shape:
        raise ValueError(f"{name} must have shape {shape}, got {arr.shape}")
    if arr.dtype != target or not arr.dtype.isnative:
        raise TypeError(f"{name} must have native dtype {target}, got {arr.dtype}")
    if not (arr.flags.c_contiguous and arr.flags.aligned):
        raise ValueError(f"{name} must be C-contiguous and aligned")
    if not arr.flags.writeable:
        raise ValueError(f"{name} must be writeable")
    return arr


def _as_u8_mask(arr: Any, shape: tuple[int, ...], name: str) -> np.ndarray:
    """Convert bool or uint8 mask to contiguous uint8 (zero-copy when already contiguous)."""
    a = arr if isinstance(arr, np.ndarray) else np.asarray(arr)
    if a.shape != shape:
        raise ValueError(f"{name} must have shape {shape}, got {a.shape}")
    if a.dtype == np.uint8:
        return a if (a.flags.c_contiguous and a.flags.aligned) else np.require(a, dtype=np.uint8, requirements=("C", "A"))
    if a.dtype == np.bool_:
        c = a if (a.flags.c_contiguous and a.flags.aligned) else np.ascontiguousarray(a, dtype=np.bool_)
        return c.view(np.uint8)
    raise TypeError(f"{name} must have dtype bool or uint8, got {a.dtype}")


def _as_f64_contiguous(arr: Any, shape: tuple[int, ...], name: str) -> np.ndarray:
    a = arr if isinstance(arr, np.ndarray) else np.asarray(arr, dtype=object)
    if a.shape != shape:
        raise ValueError(f"{name} must have shape {shape}, got {a.shape}")
    if a.dtype == np.float64 and a.dtype.isnative and a.flags.c_contiguous and a.flags.aligned:
        return a
    if a.dtype == object:
        vals: list[float] = []
        for x in a.flat:
            if isinstance(x, (bool, np.bool_)) or not isinstance(x, (numbers.Real, np.floating, np.integer)):
                raise TypeError(f"{name} elements must be real numbers, got {type(x).__name__}")
            vals.append(float(x))
        return np.array(vals, dtype=np.float64).reshape(shape)
    if a.dtype.kind not in ("i", "u", "f"):
        raise TypeError(f"{name} must have a real numeric dtype, got {a.dtype}")
    return np.require(a, dtype=np.float64, requirements=("C", "A"))


def _as_u64_words(arr: Any, nw: int, name: str) -> np.ndarray:
    return _as_contiguous(arr, np.uint64, (nw,), name)


def _as_u8_flag(val: Any, name: str) -> int:
    v = _as_index(val, name)
    if v not in (0, 1):
        raise ValueError(f"{name} must be 0 or 1, got {v}")
    return v


def _as_kappa(val: Any) -> int:
    return _as_index(val, "kappa") & 3


def _as_bounded_int(val: Any, name: str, lo: int, hi: int, label: str) -> int:
    v = _as_index(val, name)
    if v < lo or v > hi:
        raise ValueError(f"{name} out of {label} range: {v}")
    return v


def _as_u64_scalar(val: Any, name: str) -> int:
    return _as_bounded_int(val, name, 0, 0xFFFFFFFFFFFFFFFF, "uint64")


def _as_u32_scalar(val: Any, name: str) -> int:
    return _as_bounded_int(val, name, 0, 0xFFFFFFFF, "uint32")


def _as_i64_scalar(val: Any, name: str) -> int:
    return _as_bounded_int(val, name, -(1 << 63), (1 << 63) - 1, "int64")


def _as_size_t_scalar(val: Any, name: str) -> int:
    return _as_bounded_int(val, name, 0, _SIZE_MAX, f"size_t [0, {_SIZE_MAX}]")


class BranchState:
    """Thin RAII handle owning a native `MbrState` returned by `BranchStore.node_branches`."""

    __slots__ = ("_lib", "_handle", "_n_qubits", "_nw")

    def __init__(self, lib: ctypes.CDLL, handle: int, n_qubits: int, nw: int) -> None:
        self._lib = lib
        self._handle = handle
        self._n_qubits = n_qubits
        self._nw = nw

    @staticmethod
    def live_states() -> int:
        return int(get_branch_kernels_lib().mbr_live_states())

    def _require_open(self) -> int:
        if self._handle == 0:
            raise ValueError("BranchState handle is closed")
        return self._handle

    @property
    def closed(self) -> bool:
        return self._handle == 0

    @property
    def n_qubits(self) -> int:
        return self._n_qubits

    @property
    def n_words(self) -> int:
        return self._nw

    @property
    def d(self) -> int:
        h = self._require_open()
        n_c, d_c, nw_c = ctypes.c_size_t(), ctypes.c_size_t(), ctypes.c_size_t()
        _check_rc(
            self._lib.mbr_state_header(
                h, ctypes.addressof(n_c), ctypes.addressof(d_c), ctypes.addressof(nw_c)
            ),
            "mbr_state_header",
        )
        return int(d_c.value)

    def close(self) -> None:
        h = self._handle
        if h != 0:
            self._handle = 0
            self._lib.mbr_state_destroy(h)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def __enter__(self) -> BranchState:
        self._require_open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _no_copy_or_pickle(self, *_args: Any) -> Any:
        raise TypeError("BranchState owns native state and cannot be pickled or copied")

    __getstate__ = __copy__ = __deepcopy__ = __reduce__ = _no_copy_or_pickle

    def to_arrays(
        self,
    ) -> tuple[int, int, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        h = self._require_open()
        n_c, d_c, nw_c = ctypes.c_size_t(), ctypes.c_size_t(), ctypes.c_size_t()
        _check_rc(
            self._lib.mbr_state_header(
                h, ctypes.addressof(n_c), ctypes.addressof(d_c), ctypes.addressof(nw_c)
            ),
            "mbr_state_header",
        )
        n, d, nw = int(n_c.value), int(d_c.value), int(nw_c.value)
        h_out = np.empty(nw, dtype=np.uint64)
        A_out = np.empty((d, nw), dtype=np.uint64)
        ell_out = np.empty(d, dtype=np.uint8)
        G_out = np.empty((d, d), dtype=np.uint8)
        piv_out = np.empty(d, dtype=np.int32)
        _check_rc(
            self._lib.mbr_state_export_arrays(
                h, addr(h_out), addr(A_out), addr(ell_out), addr(G_out), addr(piv_out)
            ),
            "mbr_state_export_arrays",
        )
        return (n, d, h_out, A_out, ell_out, G_out, piv_out)

    def to_phase_qfe(self, component_cls: Any) -> Any:
        """Materialize a fresh duck-typed Phase-QFE component via `component_cls`."""
        n, d, h_out, A_out, ell_out, G_out, piv_out = self.to_arrays()
        return component_cls(
            n_qubits=n, d=d, h_words=h_out, A_words=A_out, ell=ell_out, Gamma=G_out, pivots=piv_out
        )


class BranchStore:
    """Thin RAII handle owning a native `MbrStore` trie, sub-caches, and Section 7 counters."""

    __slots__ = ("_lib", "_handle", "_n_qubits", "_nw")
    _state_cls: type[BranchState] = BranchState

    def __init__(self, n_qubits: int, max_components: int = 0) -> None:
        n = _as_index(n_qubits, "n_qubits")
        if n < 1 or n > _MAX_QUBITS:
            raise ValueError(f"n_qubits must be in [1, {_MAX_QUBITS}], got {n}")
        mc = _as_size_t_scalar(max_components, "max_components")
        try:
            abi_ok = branch_abi_ok()
        except Exception as exc:
            raise RuntimeError(
                "Stabilizer-branch native ABI self-check failed; set "
                "STIMSIDE_MAGICSIDE_ENGINE=terms (or _engine='terms') to use the term engine "
                f"({exc})"
            ) from exc
        if not abi_ok:
            raise RuntimeError(
                "Stabilizer-branch native ABI self-check failed; set "
                "STIMSIDE_MAGICSIDE_ENGINE=terms (or _engine='terms') to use the term engine"
            )
        lib = get_branch_kernels_lib()
        out = ctypes.c_void_p()
        _check_rc(lib.mbr_store_create(n, mc, ctypes.addressof(out)), "mbr_store_create")
        self._lib = lib
        self._handle = int(out.value)
        self._n_qubits = n
        self._nw = (n + 63) // 64

    @staticmethod
    def live_stores() -> int:
        return int(get_branch_kernels_lib().mbr_live_stores())

    def _require_open(self) -> int:
        if self._handle == 0:
            raise ValueError("BranchStore handle is closed")
        return self._handle

    @property
    def closed(self) -> bool:
        return self._handle == 0

    @property
    def n_qubits(self) -> int:
        return self._n_qubits

    @property
    def n_words(self) -> int:
        return self._nw

    def close(self) -> None:
        h = self._handle
        if h != 0:
            self._handle = 0
            self._lib.mbr_store_destroy(h)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def __enter__(self) -> BranchStore:
        self._require_open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _no_copy_or_pickle(self, *_args: Any) -> Any:
        raise TypeError("BranchStore owns native state and cannot be pickled or copied")

    __getstate__ = __copy__ = __deepcopy__ = __reduce__ = _no_copy_or_pickle

    def clear(self) -> None:
        _check_rc(self._lib.mbr_store_clear(self._require_open()), "mbr_store_clear")

    def set_max_components(self, max_components: int) -> None:
        h = self._require_open()
        mc = _as_size_t_scalar(max_components, "max_components")
        _check_rc(self._lib.mbr_store_set_max_components(h, mc), "mbr_store_set_max_components")

    def set_work_limit(self, work_limit: int) -> None:
        h = self._require_open()
        wl = _as_u64_scalar(work_limit, "work_limit")
        _check_rc(self._lib.mbr_store_set_work_limit(h, wl), "mbr_store_set_work_limit")

    def work_info(self) -> tuple[int, int]:
        """Return `(work_count, last_budget_branches)` for this store."""
        h = self._require_open()
        wc, lb = ctypes.c_uint64(), ctypes.c_size_t()
        _check_rc(
            self._lib.mbr_store_work_info(h, ctypes.addressof(wc), ctypes.addressof(lb)),
            "mbr_store_work_info",
        )
        return int(wc.value), int(lb.value)

    @property
    def node_count(self) -> int:
        cnt = ctypes.c_size_t()
        _check_rc(
            self._lib.mbr_store_node_count(self._require_open(), ctypes.addressof(cnt)),
            "mbr_store_node_count",
        )
        return int(cnt.value)

    @property
    def bytes_estimate(self) -> int:
        raw = (ctypes.c_uint64 * 26)()
        _check_rc(
            self._lib.mbr_store_counters(self._require_open(), ctypes.addressof(raw)),
            "mbr_store_counters",
        )
        return int(raw[1])

    def node_info(self, node_id: int) -> tuple[int, int, int]:
        """Return `(n_branches, n_pend, transient_peak)` for `node_id`."""
        h = self._require_open()
        nid = _as_i64_scalar(node_id, "node_id")
        nb, npd, pk = ctypes.c_size_t(), ctypes.c_size_t(), ctypes.c_uint32()
        _check_rc(
            self._lib.mbr_store_node_info(
                h, nid, ctypes.addressof(nb), ctypes.addressof(npd), ctypes.addressof(pk)
            ),
            "mbr_store_node_info",
        )
        return int(nb.value), int(npd.value), int(pk.value)

    def node_branches(self, node_id: int) -> list[tuple[complex, BranchState]]:
        """Return a fresh list of `(weight, BranchState)` copies for `node_id`."""
        h = self._require_open()
        nid = _as_i64_scalar(node_id, "node_id")
        n_branches, _, _ = self.node_info(nid)
        out: list[tuple[complex, BranchState]] = []
        w_buf, st_ptr = (ctypes.c_double * 2)(), ctypes.c_void_p()
        try:
            for i in range(n_branches):
                _check_rc(
                    self._lib.mbr_store_node_branch(
                        h, nid, i, ctypes.addressof(w_buf), ctypes.addressof(st_ptr)
                    ),
                    "mbr_store_node_branch",
                )
                st = self._state_cls(self._lib, int(st_ptr.value), self._n_qubits, self._nw)
                out.append((complex(w_buf[0], w_buf[1]), st))
        except Exception:
            for _, st in out:
                st.close()
            raise
        return out

    def node_pending(self, node_id: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Return `(x, z, kappa, e)` arrays of pending turns on `node_id`."""
        h = self._require_open()
        nid = _as_i64_scalar(node_id, "node_id")
        _, n_pend, _ = self.node_info(nid)
        px = np.empty((n_pend, self._nw), dtype=np.uint64)
        pz = np.empty((n_pend, self._nw), dtype=np.uint64)
        pk = np.empty(n_pend, dtype=np.uint8)
        pe = np.empty(n_pend, dtype=np.uint8)
        if n_pend > 0:
            _check_rc(
                self._lib.mbr_store_node_pending(h, nid, addr(px), addr(pz), addr(pk), addr(pe)),
                "mbr_store_node_pending",
            )
        return px, pz, pk, pe

    def node_dense(self, node_id: int, endian: str = "little") -> np.ndarray:
        """Compute exact `D sum_b w_b |S_b>` dense vector for `n_qubits <= 26`."""
        h = self._require_open()
        nid = _as_i64_scalar(node_id, "node_id")
        if endian not in ("little", "big"):
            raise ValueError(f"endian must be 'little' or 'big', got {endian!r}")
        if self._n_qubits > 26:
            raise ValueError(f"node_dense requires n_qubits <= 26, got {self._n_qubits}")
        dim = 1 << self._n_qubits
        out = np.empty(dim, dtype=np.complex128)
        _check_rc(
            self._lib.mbr_store_node_dense(h, nid, 1 if endian == "big" else 0, addr(out), dim),
            "mbr_store_node_dense",
        )
        return out

    def batch_step_rotations(
        self,
        event_id: int, kind: int, gen_x: Any, gen_z: Any,
        base_x: Any, base_z: Any, base_kappa: Any, ax_e: Any, flip_masks: Any,
        fx: np.ndarray, fz: np.ndarray, nodes: np.ndarray, peaks: np.ndarray,
        *, sel_mask: Any = None,
    ) -> None:
        h = self._require_open()
        eid = _as_u64_scalar(event_id, "event_id")
        kd = _as_index(kind, "kind")
        if kd not in (MBR_KIND_T, MBR_KIND_CCZ):
            raise ValueError(f"kind must be MBR_KIND_T or MBR_KIND_CCZ, got {kd}")
        if not isinstance(nodes, np.ndarray) or nodes.ndim != 1:
            raise TypeError("nodes must be a 1D numpy.ndarray")
        bsz = int(nodes.shape[0])
        nodes_c = _as_rw_contiguous(nodes, np.int64, (bsz,), "nodes")
        peaks_c = _as_rw_contiguous(peaks, np.int16, (bsz,), "peaks")
        fx_c = _as_contiguous(fx, np.uint64, (bsz, self._nw), "fx")
        fz_c = _as_contiguous(fz, np.uint64, (bsz, self._nw), "fz")
        sel_c = None if sel_mask is None else _as_u8_mask(sel_mask, (bsz,), "sel_mask")
        gx_raw = gen_x if isinstance(gen_x, np.ndarray) else np.asarray(gen_x, dtype=object)
        if gx_raw.ndim != 2:
            raise ValueError(f"gen_x must be 2D, got shape {gx_raw.shape}")
        n_gens = int(gx_raw.shape[0])
        gx_c = _as_contiguous(gx_raw, np.uint64, (n_gens, self._nw), "gen_x")
        gz_c = _as_contiguous(gen_z, np.uint64, (n_gens, self._nw), "gen_z")
        bk_raw = base_kappa if isinstance(base_kappa, np.ndarray) else np.asarray(base_kappa, dtype=object)
        if bk_raw.ndim != 1:
            raise ValueError(f"base_kappa must be 1D, got shape {bk_raw.shape}")
        n_ax = int(bk_raw.shape[0])
        bx_c = _as_contiguous(base_x, np.uint64, (n_ax, self._nw), "base_x")
        bz_c = _as_contiguous(base_z, np.uint64, (n_ax, self._nw), "base_z")
        bk_c = _as_contiguous(bk_raw, np.uint8, (n_ax,), "base_kappa")
        ae_c = _as_contiguous(ax_e, np.uint8, (n_ax,), "ax_e")
        fm_c = _as_contiguous(flip_masks, np.uint32, (n_ax,), "flip_masks")
        _check_rc(
            self._lib.mbr_batch_step_rotations(
                h, bsz, 0 if sel_c is None else addr(sel_c), eid, kd,
                n_gens, addr(gx_c), addr(gz_c),
                n_ax, addr(bx_c), addr(bz_c), addr(bk_c), addr(ae_c), addr(fm_c),
                addr(fx_c), addr(fz_c), addr(nodes_c), addr(peaks_c),
            ),
            "mbr_batch_step_rotations",
        )

    def batch_step_qturns(
        self,
        event_id: int, kind: int, base_x: Any, base_z: Any, base_kappa: Any,
        fx: np.ndarray, fz: np.ndarray, nodes: np.ndarray, peaks: np.ndarray,
        *, sel_mask: Any = None,
    ) -> None:
        h = self._require_open()
        eid = _as_u64_scalar(event_id, "event_id")
        kd = _as_index(kind, "kind")
        if kd not in (MBR_KIND_SKIP, MBR_KIND_CFAULT):
            raise ValueError(f"kind must be MBR_KIND_SKIP or MBR_KIND_CFAULT, got {kd}")
        if not isinstance(nodes, np.ndarray) or nodes.ndim != 1:
            raise TypeError("nodes must be a 1D numpy.ndarray")
        bsz = int(nodes.shape[0])
        nodes_c = _as_rw_contiguous(nodes, np.int64, (bsz,), "nodes")
        peaks_c = _as_rw_contiguous(peaks, np.int16, (bsz,), "peaks")
        fx_c = _as_contiguous(fx, np.uint64, (bsz, self._nw), "fx")
        fz_c = _as_contiguous(fz, np.uint64, (bsz, self._nw), "fz")
        sel_c = None if sel_mask is None else _as_u8_mask(sel_mask, (bsz,), "sel_mask")
        bk_raw = base_kappa if isinstance(base_kappa, np.ndarray) else np.asarray(base_kappa, dtype=object)
        if bk_raw.ndim != 1:
            raise ValueError(f"base_kappa must be 1D, got shape {bk_raw.shape}")
        n_qt = int(bk_raw.shape[0])
        bx_c = _as_contiguous(base_x, np.uint64, (n_qt, self._nw), "base_x")
        bz_c = _as_contiguous(base_z, np.uint64, (n_qt, self._nw), "base_z")
        bk_c = _as_contiguous(bk_raw, np.uint8, (n_qt,), "base_kappa")
        _check_rc(
            self._lib.mbr_batch_step_qturns(
                h, bsz, 0 if sel_c is None else addr(sel_c), eid, kd,
                n_qt, addr(bx_c), addr(bz_c), addr(bk_c),
                addr(fx_c), addr(fz_c), addr(nodes_c), addr(peaks_c),
            ),
            "mbr_batch_step_qturns",
        )

    def batch_step_meas(
        self,
        event_id: int, kind: int, mx: Any, mz: Any, mkappa: int, uniforms: Any,
        fx: np.ndarray, fz: np.ndarray, nodes: np.ndarray, peaks: np.ndarray,
        *, log_mass: np.ndarray | None = None, update_log_mass: bool = True,
        sel_mask: Any = None, kick_x: Any = None, kick_z: Any = None,
        want_one_mask: Any = None, out_true_m: np.ndarray | None = None,
        out_p_chosen: np.ndarray | None = None,
    ) -> None:
        h = self._require_open()
        eid = _as_u64_scalar(event_id, "event_id")
        kd = _as_index(kind, "kind")
        if kd not in (MBR_KIND_MEAS, MBR_KIND_URESET):
            raise ValueError(f"kind must be MBR_KIND_MEAS or MBR_KIND_URESET, got {kd}")
        if not isinstance(nodes, np.ndarray) or nodes.ndim != 1:
            raise TypeError("nodes must be a 1D numpy.ndarray")
        bsz = int(nodes.shape[0])
        mx_c, mz_c, mk = _as_u64_words(mx, self._nw, "mx"), _as_u64_words(mz, self._nw, "mz"), _as_kappa(mkappa)
        u_c = _as_f64_contiguous(uniforms, (bsz,), "uniforms")
        fx_c = _as_rw_contiguous(fx, np.uint64, (bsz, self._nw), "fx")
        fz_c = _as_rw_contiguous(fz, np.uint64, (bsz, self._nw), "fz")
        nodes_c = _as_rw_contiguous(nodes, np.int64, (bsz,), "nodes")
        peaks_c = _as_rw_contiguous(peaks, np.int16, (bsz,), "peaks")
        sel_c = None if sel_mask is None else _as_u8_mask(sel_mask, (bsz,), "sel_mask")
        if (kick_x is None) != (kick_z is None):
            raise ValueError("kick_x and kick_z must either both be None or both provided")
        kx_c = None if kick_x is None else _as_u64_words(kick_x, self._nw, "kick_x")
        kz_c = None if kick_z is None else _as_u64_words(kick_z, self._nw, "kick_z")
        w1_c = None if want_one_mask is None else _as_u8_mask(want_one_mask, (bsz,), "want_one_mask")
        upd_lm = 1 if update_log_mass else 0
        if upd_lm:
            if log_mass is None:
                raise ValueError("log_mass must be provided when update_log_mass is True")
            lm_c = _as_rw_contiguous(log_mass, np.float64, (bsz,), "log_mass")
        else:
            lm_c = None
        if out_true_m is None:
            tm_c = None
        elif isinstance(out_true_m, np.ndarray) and out_true_m.dtype == np.bool_:
            tm_c = _as_rw_contiguous(out_true_m, np.bool_, (bsz,), "out_true_m").view(np.uint8)
        else:
            tm_c = _as_rw_contiguous(out_true_m, np.uint8, (bsz,), "out_true_m")
        pc_c = None if out_p_chosen is None else _as_rw_contiguous(out_p_chosen, np.float64, (bsz,), "out_p_chosen")
        _check_rc(
            self._lib.mbr_batch_step_meas(
                h, bsz, 0 if sel_c is None else addr(sel_c), eid, kd,
                addr(mx_c), addr(mz_c), mk, addr(u_c),
                0 if kx_c is None else addr(kx_c),
                0 if kz_c is None else addr(kz_c),
                0 if w1_c is None else addr(w1_c),
                upd_lm,
                addr(fx_c), addr(fz_c), addr(nodes_c), addr(peaks_c),
                0 if lm_c is None else addr(lm_c),
                0 if tm_c is None else addr(tm_c),
                0 if pc_c is None else addr(pc_c),
            ),
            "mbr_batch_step_meas",
        )

    def batch_step_peek(
        self,
        event_id: int, mx: Any, mz: Any, mkappa: int,
        fx: np.ndarray, fz: np.ndarray, nodes: np.ndarray, out_p1: np.ndarray,
    ) -> None:
        h = self._require_open()
        eid = _as_u64_scalar(event_id, "event_id")
        if not isinstance(nodes, np.ndarray) or nodes.ndim != 1:
            raise TypeError("nodes must be a 1D numpy.ndarray")
        bsz = int(nodes.shape[0])
        mx_c, mz_c, mk = _as_u64_words(mx, self._nw, "mx"), _as_u64_words(mz, self._nw, "mz"), _as_kappa(mkappa)
        fx_c = _as_contiguous(fx, np.uint64, (bsz, self._nw), "fx")
        fz_c = _as_contiguous(fz, np.uint64, (bsz, self._nw), "fz")
        nodes_c = _as_contiguous(nodes, np.int64, (bsz,), "nodes")
        p1_c = _as_rw_contiguous(out_p1, np.float64, (bsz,), "out_p1")
        _check_rc(
            self._lib.mbr_batch_step_peek(
                h, bsz, eid, addr(mx_c), addr(mz_c), mk,
                addr(fx_c), addr(fz_c), addr(nodes_c), addr(p1_c),
            ),
            "mbr_batch_step_peek",
        )

    def batch_step_postselect(
        self,
        event_id: int, mx: Any, mz: Any, mkappa: int, desired_bits: Any,
        fx: np.ndarray, fz: np.ndarray, nodes: np.ndarray, peaks: np.ndarray,
        log_mass: np.ndarray, *, sel_mask: Any = None,
    ) -> int:
        """Apply postselection atomically; returns `-1` on success or first failing shot index."""
        h = self._require_open()
        eid = _as_u64_scalar(event_id, "event_id")
        if not isinstance(nodes, np.ndarray) or nodes.ndim != 1:
            raise TypeError("nodes must be a 1D numpy.ndarray")
        bsz = int(nodes.shape[0])
        mx_c, mz_c, mk = _as_u64_words(mx, self._nw, "mx"), _as_u64_words(mz, self._nw, "mz"), _as_kappa(mkappa)
        des_c = _as_u8_mask(desired_bits, (bsz,), "desired_bits")
        fx_c = _as_rw_contiguous(fx, np.uint64, (bsz, self._nw), "fx")
        fz_c = _as_rw_contiguous(fz, np.uint64, (bsz, self._nw), "fz")
        nodes_c = _as_rw_contiguous(nodes, np.int64, (bsz,), "nodes")
        peaks_c = _as_rw_contiguous(peaks, np.int16, (bsz,), "peaks")
        lm_c = _as_rw_contiguous(log_mass, np.float64, (bsz,), "log_mass")
        sel_c = None if sel_mask is None else _as_u8_mask(sel_mask, (bsz,), "sel_mask")
        out_fail = ctypes.c_int64(-1)
        _check_rc(
            self._lib.mbr_batch_step_postselect(
                h, bsz, 0 if sel_c is None else addr(sel_c), eid,
                addr(mx_c), addr(mz_c), mk, addr(des_c),
                addr(fx_c), addr(fz_c), addr(nodes_c), addr(peaks_c), addr(lm_c),
                ctypes.addressof(out_fail),
            ),
            "mbr_batch_step_postselect",
        )
        return int(out_fail.value)

    def _call_batch_ptrs(self, fn_name: str, *args: Any) -> None:
        h = self._handle
        if h == 0:
            raise ValueError("BranchStore is closed")
        rc = getattr(self._lib, fn_name)(h, *args)
        if rc != 0:
            _check_rc(rc, fn_name)

    def counters(self) -> dict[str, Any]:
        """Return Section 7 diagnostic counters owned by the native store."""
        raw = np.empty(26, dtype=np.uint64)
        _check_rc(
            self._lib.mbr_store_counters(self._require_open(), addr(raw)),
            "mbr_store_counters",
        )
        return {
            "store_nodes": int(raw[0]),
            "store_bytes_estimate": int(raw[1]),
            "store_clears": int(raw[2]),
            "transitions_new": {name: int(raw[3 + i]) for i, name in enumerate(MBR_KIND_NAMES)},
            "transitions_hit": {name: int(raw[11 + i]) for i, name in enumerate(MBR_KIND_NAMES)},
            "resolve_calls": int(raw[19]),
            "splits": int(raw[20]),
            "subcache_hits": int(raw[21]),
            "subcache_misses": int(raw[22]),
            "meas_definite": int(raw[23]),
            "meas_absorbed": int(raw[24]),
            "meas_forked": int(raw[25]),
        }


@functools.cache
def branch_abi_ok() -> bool:
    """Verify `mbr_abi_v2() == 1` and run a fast deterministic production store self-check."""
    lib = get_branch_kernels_lib()
    if int(lib.mbr_abi_v2()) != 1:
        raise RuntimeError(f"unexpected mbr_abi_v2 value: {lib.mbr_abi_v2()}")
    out_h = ctypes.c_void_p()
    _check_rc(lib.mbr_store_create(1, 0, ctypes.addressof(out_h)), "mbr_store_create")
    st = BranchStore.__new__(BranchStore)
    st._lib = lib
    st._handle = int(out_h.value)
    st._n_qubits = 1
    st._nw = 1
    with st:
        fx = np.zeros((1, 1), dtype=np.uint64)
        fz = np.zeros((1, 1), dtype=np.uint64)
        nodes = np.zeros(1, dtype=np.int64)
        peaks = np.ones(1, dtype=np.int16)
        lm = np.zeros(1, dtype=np.float64)
        w1 = np.array([[1]], dtype=np.uint64)
        w0 = np.array([[0]], dtype=np.uint64)
        # R(-Y)|0> = |+>, then T|+> = (|0> + omega|1>)/sqrt(2)
        st.batch_step_qturns(1, MBR_KIND_SKIP, w1, w1, np.array([3], dtype=np.uint8), fx, fz, nodes, peaks)
        st.batch_step_rotations(
            2, MBR_KIND_T, w0, w1, w0, w1, np.array([0], dtype=np.uint8),
            np.array([1], dtype=np.uint8), np.array([1], dtype=np.uint32), fx, fz, nodes, peaks,
        )
        p1 = np.zeros(1, dtype=np.float64)
        st.batch_step_peek(3, w1[0], w0[0], 0, fx, fz, nodes, p1)
        exp_p1 = 0.5 - 0.5 * math.sqrt(0.5)
        if abs(float(p1[0]) - exp_p1) > 1e-14:
            raise RuntimeError(f"branch self-check peek mismatch: {p1[0]} vs {exp_p1}")
        psi = st.node_dense(int(nodes[0]))
        exp_psi = np.array([math.sqrt(0.5), 0.5 + 0.5j], dtype=np.complex128)
        if float(np.max(np.abs(psi - exp_psi))) > 1e-14:
            raise RuntimeError(f"branch self-check dense mismatch: {psi}")
        tm = np.zeros(1, dtype=np.bool_)
        st.batch_step_meas(
            3, MBR_KIND_MEAS, w1[0], w0[0], 0, np.array([0.0], dtype=np.float64),
            fx, fz, nodes, peaks, log_mass=lm, out_true_m=tm,
        )
        if not bool(tm[0]):
            raise RuntimeError("branch self-check meas outcome mismatch")
    return True
