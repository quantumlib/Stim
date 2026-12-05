"""Test-only ctypes bindings for the 24 differential/oracle `mbr_*` exports (IP9 / D7).

Compiles `branch_test_kernels.cpp` (which includes production `branch_kernels.hpp` plus the 24
test-only C ABI entry points) into a content-hashed shared library in the system temp directory,
keeping test-only exports completely out of `libmagic_kernels.so` and published wheels.
"""

from __future__ import annotations

import ctypes
import fcntl
import hashlib
import numbers
import operator
import os
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

from stimside._native import branch_kernels as bk
from stimside._native._kernel_loader import AbiSpec, get_cpp_compile_and_link_args
from stimside._native.magic_kernels import addr

_VP = ctypes.c_void_p
_SZ = ctypes.c_size_t
_I32 = ctypes.c_int32
_I64 = ctypes.c_int64
_U8 = ctypes.c_uint8
_U32 = ctypes.c_uint32
_U64 = ctypes.c_uint64

# Re-export production constants and errors for test convenience.
MBR_OK = bk.MBR_OK
MBR_ERR_INVALID_ARG = bk.MBR_ERR_INVALID_ARG
MBR_ERR_OOM = bk.MBR_ERR_OOM
MBR_ERR_FLOAT_DRIFT = bk.MBR_ERR_FLOAT_DRIFT
MBR_ERR_BUDGET = bk.MBR_ERR_BUDGET
MBR_ERR_WORK_BUDGET = bk.MBR_ERR_WORK_BUDGET
MBR_KIND_T = bk.MBR_KIND_T
MBR_KIND_CCZ = bk.MBR_KIND_CCZ
MBR_KIND_SKIP = bk.MBR_KIND_SKIP
MBR_KIND_CFAULT = bk.MBR_KIND_CFAULT
MBR_KIND_MEAS = bk.MBR_KIND_MEAS
MBR_KIND_PEEK = bk.MBR_KIND_PEEK
MBR_KIND_POST = bk.MBR_KIND_POST
MBR_KIND_URESET = bk.MBR_KIND_URESET
MBR_KIND_NAMES = bk.MBR_KIND_NAMES
MBR_MEAS_DEFINITE = bk.MBR_MEAS_DEFINITE
MBR_MEAS_ABSORBED = bk.MBR_MEAS_ABSORBED
MBR_MEAS_FORKED = bk.MBR_MEAS_FORKED
BranchBudgetError = bk.BranchBudgetError
BranchWorkBudgetError = bk.BranchWorkBudgetError
_check_rc = bk._check_rc
_MAX_QUBITS = bk._MAX_QUBITS

# The 24 test-only C ABI exports compiled into `branch_test_kernels.cpp`.
_TEST_SPECS: tuple[AbiSpec, ...] = (
    ("mbr_state_create_zero", [_SZ, _VP], _I32),
    ("mbr_state_from_arrays", [_SZ, _SZ, _VP, _VP, _VP, _VP, _VP, _VP], _I32),
    ("mbr_state_copy", [_VP, _VP], _I32),
    ("mbr_state_pauli", [_VP, _VP, _VP, _U8, _VP], _I32),
    ("mbr_state_qturn", [_VP, _VP, _VP, _U8, _VP], _I32),
    ("mbr_state_zproject", [_VP, _VP, _U8, _U8, _VP], _I32),
    ("mbr_state_project", [_VP, _VP, _VP, _U8, _U8, _VP], _I32),
    ("mbr_state_definite", [_VP, _VP, _VP, _U8, _VP], _I32),
    ("mbr_state_generators", [_VP, _VP, _VP, _VP], _I32),
    ("mbr_state_canon", [_VP, _VP], _I32),
    ("mbr_state_canonical_key_size", [_VP, _VP], _I32),
    ("mbr_state_canonical_key", [_VP, _VP, _SZ, _VP], _I32),
    ("mbr_state_from_canonical_key", [_VP, _SZ, _VP], _I32),
    ("mbr_state_overlap", [_VP, _VP, _VP], _I32),
    ("mbr_state_same_phase", [_VP, _VP, _VP, _VP], _I32),
    ("mbr_state_to_dense", [_VP, _I32, _VP, _SZ], _I32),
    ("mbr_is_clifford", [_VP, _SZ, _SZ, _VP], _I32),
    ("mbr_choose_split", [_VP, _SZ, _SZ, _U32, _VP, _VP], _I32),
    ("mbr_store_node_from_branches", [_VP, _SZ, _VP, _VP, _SZ, _VP, _VP, _VP, _VP, _VP], _I32),
    ("mbr_store_resolve_node", [_VP, _I64, _VP], _I32),
    ("mbr_store_step_rotations", [_VP, _I64, _U64, _U8, _U32, _SZ, _VP, _VP, _VP, _VP, _VP], _I32),
    ("mbr_store_step_qturns", [_VP, _I64, _U64, _U8, _U32, _SZ, _VP, _VP, _VP, _VP], _I32),
    ("mbr_store_step_meas", [_VP, _I64, _U64, _U8, _VP, _VP, _U8, _VP, _VP, _VP, _VP, _VP, _VP], _I32),
    ("mbr_store_step_peek", [_VP, _I64, _U64, _VP, _VP, _U8, _VP], _I32),
)

_THIS_DIR = Path(__file__).resolve().parent
_TEST_CPP = _THIS_DIR / "branch_test_kernels.cpp"
_NATIVE_DIR = Path(bk.__file__).resolve().parent
_TEST_LIB_INSTANCE: ctypes.CDLL | None = None
_TEST_SO_PATH: Path | None = None


def _all_specs() -> tuple[AbiSpec, ...]:
    return bk._SPECS + _TEST_SPECS


def _build_key(cxx_cmd: list[str], compile_args: list[str], link_args: list[str]) -> str:
    h = hashlib.sha256(b"stimside-branch-test-api-v2\0")
    for tok in (*cxx_cmd, *compile_args, *link_args):
        h.update(tok.encode("utf-8") + b"\0")
    for p in (_TEST_CPP, _NATIVE_DIR / "branch_kernels.hpp", _NATIVE_DIR / "qfe_core.hpp"):
        data = p.read_bytes()
        h.update(f"{p.name}:{len(data)}\0".encode("utf-8"))
        h.update(data)
    return h.hexdigest()[:16]


def resolve_test_so(force_recompile: bool = False) -> Path:
    """Build (if missing or forced) and return the cached test-only shared library path."""
    global _TEST_SO_PATH
    if _TEST_SO_PATH is not None and not force_recompile and _TEST_SO_PATH.is_file():
        return _TEST_SO_PATH
    cxx = os.environ.get("CXX", "c++")
    cxx_cmd = shlex.split(cxx)
    c_args, l_args = get_cpp_compile_and_link_args()
    extra_cxx = shlex.split(os.environ.get("CXXFLAGS", ""))
    extra_ld = shlex.split(os.environ.get("LDFLAGS", ""))
    key = _build_key(cxx_cmd, c_args + extra_cxx, l_args + extra_ld)
    cache_dir = Path(tempfile.gettempdir()) / f"stimside_branch_test_api_{os.getuid()}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    so_path = cache_dir / f"libbranch_test_kernels_{key}.so"
    if so_path.is_file() and not force_recompile:
        _TEST_SO_PATH = so_path
        return so_path

    lock_path = cache_dir / f".build_{key}.lock"
    with open(lock_path, "wb") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        if not so_path.is_file() or force_recompile:
            tmp_so = cache_dir / f".libbranch_test_kernels_{key}.{os.getpid()}.{os.urandom(4).hex()}.so"
            cmd = [
                *cxx_cmd, *c_args, *extra_cxx, f"-I{_NATIVE_DIR}",
                str(_TEST_CPP), *l_args, *extra_ld, "-o", str(tmp_so),
            ]
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, check=False)
                if res.returncode != 0:
                    raise RuntimeError(
                        f"Failed to compile branch_test_kernels.cpp (rc={res.returncode}):\n"
                        f"{res.stdout}\n{res.stderr}"
                    )
                os.replace(tmp_so, so_path)
            finally:
                if tmp_so.exists():
                    tmp_so.unlink(missing_ok=True)
    _TEST_SO_PATH = so_path
    return so_path


def get_branch_test_lib(force_recompile: bool = False) -> ctypes.CDLL:
    """Return the cached test-only shared library with all 47 `mbr_*` prototypes bound."""
    global _TEST_LIB_INSTANCE
    if _TEST_LIB_INSTANCE is not None and not force_recompile:
        return _TEST_LIB_INSTANCE
    so_path = resolve_test_so(force_recompile=force_recompile)
    lib = ctypes.CDLL(str(so_path))
    for name, argtypes, restype in _all_specs():
        fn = getattr(lib, name)
        fn.argtypes = list(argtypes)
        fn.restype = restype
    if int(lib.mbr_abi_v2()) != 1:
        raise RuntimeError(f"unexpected mbr_abi_v2 in test library: {lib.mbr_abi_v2()}")
    _TEST_LIB_INSTANCE = lib
    return lib


def _as_complex128_1d(arr: Any, length: int, name: str) -> np.ndarray:
    raw = arr if isinstance(arr, np.ndarray) else np.asarray(arr, dtype=object)
    if raw.shape != (length,):
        raise ValueError(f"{name} must have shape ({length},), got {raw.shape}")
    if raw.dtype == np.complex128 and raw.dtype.isnative and raw.flags.c_contiguous and raw.flags.aligned:
        return raw
    if raw.dtype == object:
        vals: list[complex] = []
        for x in raw.flat:
            if isinstance(x, (bool, np.bool_)) or not isinstance(x, (numbers.Number, np.number)):
                raise TypeError(f"{name} elements must be numeric (not bool/str), got {type(x).__name__}")
            vals.append(complex(x))
        return np.array(vals, dtype=np.complex128)
    if raw.dtype.kind == "b" or raw.dtype.kind not in ("i", "u", "f", "c"):
        raise TypeError(f"{name} must have a numeric dtype, got {raw.dtype}")
    return np.require(raw, dtype=np.complex128, requirements=("C", "A"))


def _pack_parities(parities: Any, n_words: int | None) -> tuple[np.ndarray, int, int]:
    """Pack integer or word-matrix parities into contiguous `(n_parities, nw) uint64`."""
    if n_words is not None:
        nw = bk._as_index(n_words, "n_words")
        if nw < 1:
            raise ValueError(f"n_words must be >= 1, got {nw}")
    else:
        nw = 0
    if isinstance(parities, np.ndarray) and parities.ndim == 2:
        n_par, in_nw = int(parities.shape[0]), int(parities.shape[1])
        if in_nw < 1:
            raise ValueError(f"parities 2D array must have shape[1] >= 1, got {parities.shape}")
        if nw == 0:
            nw = in_nw
        elif in_nw != nw:
            raise ValueError(f"parities must have shape ({n_par}, {nw}), got {parities.shape}")
        if n_par == 0:
            return np.empty((0, nw), dtype=np.uint64), 0, nw
        return bk._as_contiguous(parities, np.uint64, (n_par, nw), "parities"), n_par, nw
    items = list(parities)
    n_par = len(items)
    if n_par == 0:
        eff_nw = nw if nw > 0 else 1
        return np.empty((0, eff_nw), dtype=np.uint64), 0, eff_nw
    ints: list[int] = []
    max_bits = 0
    for x in items:
        if isinstance(x, (bool, np.bool_)):
            raise TypeError("parities elements must be integers, got bool")
        v = operator.index(x)
        if v <= 0:
            raise ValueError(f"parity bitmask must be > 0, got {v}")
        ints.append(v)
        max_bits = max(max_bits, v.bit_length())
    needed_nw = max(1, (max_bits + 63) // 64)
    if nw == 0:
        nw = needed_nw
    elif needed_nw > nw:
        raise ValueError(f"parity requires {needed_nw} uint64 words, exceeds n_words={nw}")
    out = np.zeros((n_par, nw), dtype=np.uint64)
    mask64 = (1 << 64) - 1
    for i, v in enumerate(ints):
        cur = v
        for w in range(nw):
            out[i, w] = cur & mask64
            cur >>= 64
    return out, n_par, nw


def is_clifford(parities: Any, n_words: int | None = None) -> bool:
    arr, n_par, nw = _pack_parities(parities, n_words)
    lib = get_branch_test_lib()
    out = ctypes.c_int32()
    _check_rc(lib.mbr_is_clifford(addr(arr), n_par, nw, ctypes.addressof(out)), "mbr_is_clifford")
    return bool(out.value)


def choose_split(parities: Any, max_depth: int = 5, n_words: int | None = None) -> tuple[int, int]:
    md = bk._as_u32_scalar(max_depth, "max_depth")
    arr, n_par, nw = _pack_parities(parities, n_words)
    if n_par == 0:
        raise ValueError("parities must be non-empty for choose_split")
    lib = get_branch_test_lib()
    out_lam = np.zeros(nw, dtype=np.uint64)
    out_depth = ctypes.c_int32()
    _check_rc(
        lib.mbr_choose_split(addr(arr), n_par, nw, md, addr(out_lam), ctypes.addressof(out_depth)),
        "mbr_choose_split",
    )
    lam_int = 0
    for w in range(nw - 1, -1, -1):
        lam_int = (lam_int << 64) | int(out_lam[w])
    return lam_int, int(out_depth.value)


class BranchState(bk.BranchState):
    """Test-only `BranchState` adding all 16 direct state-manipulation bindings."""

    __slots__ = ()

    @staticmethod
    def live_states() -> int:
        return int(get_branch_test_lib().mbr_live_states())

    @classmethod
    def zero(cls, n_qubits: int) -> BranchState:
        n = bk._as_index(n_qubits, "n_qubits")
        if n < 1 or n > bk._MAX_QUBITS:
            raise ValueError(f"n_qubits must be in [1, {bk._MAX_QUBITS}], got {n}")
        lib = get_branch_test_lib()
        out = ctypes.c_void_p()
        _check_rc(lib.mbr_state_create_zero(n, ctypes.addressof(out)), "mbr_state_create_zero")
        return cls(lib, int(out.value), n, (n + 63) // 64)

    @classmethod
    def from_arrays(
        cls, n_qubits: int, h_words: Any, A_words: Any, ell: Any, Gamma: Any, pivots: Any
    ) -> BranchState:
        n = bk._as_index(n_qubits, "n_qubits")
        if n < 1 or n > bk._MAX_QUBITS:
            raise ValueError(f"n_qubits must be in [1, {bk._MAX_QUBITS}], got {n}")
        nw = (n + 63) // 64
        ell_a = ell if isinstance(ell, np.ndarray) else np.asarray(ell, dtype=object)
        if ell_a.ndim != 1:
            raise ValueError(f"ell must be 1D, got shape {ell_a.shape}")
        d = int(ell_a.shape[0])
        h_c = bk._as_u64_words(h_words, nw, "h_words")
        A_c = bk._as_contiguous(A_words, np.uint64, (d, nw), "A_words")
        ell_c = bk._as_contiguous(ell_a, np.uint8, (d,), "ell")
        G_c = bk._as_contiguous(Gamma, np.uint8, (d, d), "Gamma")
        piv_c = bk._as_contiguous(pivots, np.int32, (d,), "pivots")
        lib = get_branch_test_lib()
        out = ctypes.c_void_p()
        _check_rc(
            lib.mbr_state_from_arrays(
                n, d, addr(h_c), addr(A_c), addr(ell_c), addr(G_c), addr(piv_c),
                ctypes.addressof(out),
            ),
            "mbr_state_from_arrays",
        )
        return cls(lib, int(out.value), n, nw)

    @classmethod
    def from_phase_qfe(cls, comp: Any) -> BranchState:
        n = bk._as_index(comp.n_qubits, "n_qubits")
        d = bk._as_index(comp.d, "d")
        ell_a = comp.ell if isinstance(comp.ell, np.ndarray) else np.asarray(comp.ell, dtype=object)
        if ell_a.shape != (d,):
            raise ValueError(f"component ell shape {ell_a.shape} != ({d},)")
        return cls.from_arrays(n, comp.h_words, comp.A_words, ell_a, comp.Gamma, comp.pivots)

    @classmethod
    def from_canonical_key(cls, key: bytes | bytearray | memoryview) -> BranchState:
        mv = memoryview(key)
        buf = (
            np.frombuffer(mv, dtype=np.uint8)
            if (mv.ndim == 1 and mv.c_contiguous and mv.itemsize == 1)
            else np.frombuffer(mv.tobytes(), dtype=np.uint8)
        )
        if not (buf.flags.c_contiguous and buf.flags.aligned):
            buf = np.require(buf, dtype=np.uint8, requirements=("C", "A"))
        lib = get_branch_test_lib()
        out = ctypes.c_void_p()
        _check_rc(
            lib.mbr_state_from_canonical_key(addr(buf), buf.size, ctypes.addressof(out)),
            "mbr_state_from_canonical_key",
        )
        h = int(out.value)
        n_c, d_c, nw_c = ctypes.c_size_t(), ctypes.c_size_t(), ctypes.c_size_t()
        rc = lib.mbr_state_header(
            h, ctypes.addressof(n_c), ctypes.addressof(d_c), ctypes.addressof(nw_c)
        )
        if rc != MBR_OK:
            lib.mbr_state_destroy(h)
            _check_rc(rc, "mbr_state_header")
        return cls(lib, h, int(n_c.value), int(nw_c.value))

    def copy(self) -> BranchState:
        h = self._require_open()
        out = ctypes.c_void_p()
        _check_rc(self._lib.mbr_state_copy(h, ctypes.addressof(out)), "mbr_state_copy")
        return BranchState(self._lib, int(out.value), self._n_qubits, self._nw)

    def pauli(self, x: Any, z: Any, kappa: int = 0) -> complex:
        h = self._require_open()
        xa, za, k = bk._as_u64_words(x, self._nw, "x"), bk._as_u64_words(z, self._nw, "z"), bk._as_kappa(kappa)
        out = (ctypes.c_double * 2)()
        _check_rc(self._lib.mbr_state_pauli(h, addr(xa), addr(za), k, ctypes.addressof(out)), "mbr_state_pauli")
        return complex(out[0], out[1])

    def qturn(self, x: Any, z: Any, kappa: int) -> complex:
        h = self._require_open()
        xa, za, k = bk._as_u64_words(x, self._nw, "x"), bk._as_u64_words(z, self._nw, "z"), bk._as_kappa(kappa)
        out = (ctypes.c_double * 2)()
        _check_rc(self._lib.mbr_state_qturn(h, addr(xa), addr(za), k, ctypes.addressof(out)), "mbr_state_qturn")
        return complex(out[0], out[1])

    def zproject(self, z: Any, sigma: int, m: int) -> complex:
        h = self._require_open()
        za, sg, mv = bk._as_u64_words(z, self._nw, "z"), bk._as_u8_flag(sigma, "sigma"), bk._as_u8_flag(m, "m")
        out = (ctypes.c_double * 2)()
        _check_rc(self._lib.mbr_state_zproject(h, addr(za), sg, mv, ctypes.addressof(out)), "mbr_state_zproject")
        return complex(out[0], out[1])

    def project(self, x: Any, z: Any, kappa: int, m: int) -> complex:
        h = self._require_open()
        xa, za = bk._as_u64_words(x, self._nw, "x"), bk._as_u64_words(z, self._nw, "z")
        k, mv = bk._as_kappa(kappa), bk._as_u8_flag(m, "m")
        out = (ctypes.c_double * 2)()
        _check_rc(self._lib.mbr_state_project(h, addr(xa), addr(za), k, mv, ctypes.addressof(out)), "mbr_state_project")
        return complex(out[0], out[1])

    def definite(self, x: Any, z: Any, kappa: int) -> int:
        h = self._require_open()
        xa, za, k = bk._as_u64_words(x, self._nw, "x"), bk._as_u64_words(z, self._nw, "z"), bk._as_kappa(kappa)
        ev = ctypes.c_int32()
        _check_rc(self._lib.mbr_state_definite(h, addr(xa), addr(za), k, ctypes.addressof(ev)), "mbr_state_definite")
        return int(ev.value)

    def generators(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        h = self._require_open()
        gx = np.empty((self._n_qubits, self._nw), dtype=np.uint64)
        gz = np.empty((self._n_qubits, self._nw), dtype=np.uint64)
        gk = np.empty(self._n_qubits, dtype=np.uint8)
        _check_rc(self._lib.mbr_state_generators(h, addr(gx), addr(gz), addr(gk)), "mbr_state_generators")
        return gx, gz, gk

    def canon(self) -> complex:
        h = self._require_open()
        out = (ctypes.c_double * 2)()
        _check_rc(self._lib.mbr_state_canon(h, ctypes.addressof(out)), "mbr_state_canon")
        return complex(out[0], out[1])

    def canonical_key(self) -> bytes:
        h = self._require_open()
        needed = ctypes.c_size_t()
        _check_rc(self._lib.mbr_state_canonical_key_size(h, ctypes.addressof(needed)), "mbr_state_canonical_key_size")
        buf = np.empty(int(needed.value), dtype=np.uint8)
        written = ctypes.c_size_t()
        _check_rc(
            self._lib.mbr_state_canonical_key(h, addr(buf), buf.size, ctypes.addressof(written)),
            "mbr_state_canonical_key",
        )
        return buf[: int(written.value)].tobytes()

    def overlap(self, other: BranchState) -> complex:
        ha = self._require_open()
        if not isinstance(other, BranchState):
            raise TypeError(f"other must be BranchState, got {type(other).__name__}")
        hb = other._require_open()
        out = (ctypes.c_double * 2)()
        _check_rc(self._lib.mbr_state_overlap(ha, hb, ctypes.addressof(out)), "mbr_state_overlap")
        return complex(out[0], out[1])

    def same_phase(self, other: BranchState) -> tuple[bool, complex]:
        ha = self._require_open()
        if not isinstance(other, BranchState):
            raise TypeError(f"other must be BranchState, got {type(other).__name__}")
        hb = other._require_open()
        eq, ratio = ctypes.c_int32(), (ctypes.c_double * 2)()
        _check_rc(
            self._lib.mbr_state_same_phase(ha, hb, ctypes.addressof(eq), ctypes.addressof(ratio)),
            "mbr_state_same_phase",
        )
        return bool(eq.value), complex(ratio[0], ratio[1])

    def dense(self, endian: str = "little") -> np.ndarray:
        h = self._require_open()
        if endian not in ("little", "big"):
            raise ValueError(f"endian must be 'little' or 'big', got {endian!r}")
        if self._n_qubits > 26:
            raise ValueError(f"dense requires n_qubits <= 26, got {self._n_qubits}")
        dim = 1 << self._n_qubits
        out = np.empty(dim, dtype=np.complex128)
        _check_rc(
            self._lib.mbr_state_to_dense(h, 1 if endian == "big" else 0, addr(out), dim),
            "mbr_state_to_dense",
        )
        return out


class BranchStore(bk.BranchStore):
    """Test-only `BranchStore` backed by `libbranch_test_kernels_*.so` with single-node steps."""

    __slots__ = ()
    _state_cls = BranchState

    def __init__(self, n_qubits: int, max_components: int = 0) -> None:
        n = bk._as_index(n_qubits, "n_qubits")
        if n < 1 or n > bk._MAX_QUBITS:
            raise ValueError(f"n_qubits must be in [1, {bk._MAX_QUBITS}], got {n}")
        mc = bk._as_size_t_scalar(max_components, "max_components")
        lib = get_branch_test_lib()
        out = ctypes.c_void_p()
        _check_rc(lib.mbr_store_create(n, mc, ctypes.addressof(out)), "mbr_store_create")
        self._lib = lib
        self._handle = int(out.value)
        self._n_qubits = n
        self._nw = (n + 63) // 64

    @staticmethod
    def live_stores() -> int:
        return int(get_branch_test_lib().mbr_live_stores())

    def node_from_branches(
        self, weights: Any, states: Any,
        pend_x: Any = None, pend_z: Any = None, pend_kappa: Any = None, pend_e: Any = None,
    ) -> int:
        h = self._require_open()
        st_list = list(states)
        n_b = len(st_list)
        if n_b == 0:
            raise ValueError("states must be non-empty")
        w_c = _as_complex128_1d(weights, n_b, "weights")
        ptrs = np.empty(n_b, dtype=np.uintp)
        for i, st in enumerate(st_list):
            if not isinstance(st, BranchState):
                raise TypeError(f"states[{i}] must be BranchState, got {type(st).__name__}")
            ptrs[i] = st._require_open()
        if pend_x is None and pend_z is None and pend_kappa is None and pend_e is None:
            n_p = 0
            px_c = np.empty((0, self._nw), dtype=np.uint64)
            pz_c = np.empty((0, self._nw), dtype=np.uint64)
            pk_c = np.empty(0, dtype=np.uint8)
            pe_c = np.empty(0, dtype=np.uint8)
        else:
            if pend_x is None or pend_z is None or pend_kappa is None or pend_e is None:
                raise ValueError("pend_x, pend_z, pend_kappa, pend_e must all be provided together")
            pk_raw = pend_kappa if isinstance(pend_kappa, np.ndarray) else np.asarray(pend_kappa, dtype=object)
            if pk_raw.ndim != 1:
                raise ValueError(f"pend_kappa must be 1D, got shape {pk_raw.shape}")
            n_p = int(pk_raw.shape[0])
            px_c = bk._as_contiguous(pend_x, np.uint64, (n_p, self._nw), "pend_x")
            pz_c = bk._as_contiguous(pend_z, np.uint64, (n_p, self._nw), "pend_z")
            pk_c = bk._as_contiguous(pk_raw, np.uint8, (n_p,), "pend_kappa")
            pe_c = bk._as_contiguous(pend_e, np.uint8, (n_p,), "pend_e")
        out_nid = ctypes.c_int64()
        _check_rc(
            self._lib.mbr_store_node_from_branches(
                h, n_b, addr(w_c), addr(ptrs), n_p, addr(px_c), addr(pz_c), addr(pk_c), addr(pe_c),
                ctypes.addressof(out_nid),
            ),
            "mbr_store_node_from_branches",
        )
        return int(out_nid.value)

    def resolve_node(self, node_id: int) -> int:
        h = self._require_open()
        nid = bk._as_i64_scalar(node_id, "node_id")
        out_nid = ctypes.c_int64()
        _check_rc(self._lib.mbr_store_resolve_node(h, nid, ctypes.addressof(out_nid)), "mbr_store_resolve_node")
        return int(out_nid.value)

    def step_rotations(
        self, node_id: int, event_id: int, kind: int, sign_bits: int,
        ax_x: Any, ax_z: Any, ax_kappa: Any, ax_e: Any,
    ) -> int:
        h = self._require_open()
        nid, eid = bk._as_i64_scalar(node_id, "node_id"), bk._as_u64_scalar(event_id, "event_id")
        kd = bk._as_index(kind, "kind")
        if kd not in (MBR_KIND_T, MBR_KIND_CCZ):
            raise ValueError(f"kind must be MBR_KIND_T or MBR_KIND_CCZ, got {kd}")
        sb = bk._as_u32_scalar(sign_bits, "sign_bits")
        ak_raw = ax_kappa if isinstance(ax_kappa, np.ndarray) else np.asarray(ax_kappa, dtype=object)
        if ak_raw.ndim != 1:
            raise ValueError(f"ax_kappa must be 1D, got shape {ak_raw.shape}")
        n_ax = int(ak_raw.shape[0])
        x_c = bk._as_contiguous(ax_x, np.uint64, (n_ax, self._nw), "ax_x")
        z_c = bk._as_contiguous(ax_z, np.uint64, (n_ax, self._nw), "ax_z")
        k_c = bk._as_contiguous(ak_raw, np.uint8, (n_ax,), "ax_kappa")
        e_c = bk._as_contiguous(ax_e, np.uint8, (n_ax,), "ax_e")
        out_child = ctypes.c_int64()
        _check_rc(
            self._lib.mbr_store_step_rotations(
                h, nid, eid, kd, sb, n_ax, addr(x_c), addr(z_c), addr(k_c), addr(e_c),
                ctypes.addressof(out_child),
            ),
            "mbr_store_step_rotations",
        )
        return int(out_child.value)

    def step_qturns(
        self, node_id: int, event_id: int, kind: int, sign_bits: int,
        qt_x: Any, qt_z: Any, qt_kappa: Any,
    ) -> int:
        h = self._require_open()
        nid, eid = bk._as_i64_scalar(node_id, "node_id"), bk._as_u64_scalar(event_id, "event_id")
        kd = bk._as_index(kind, "kind")
        if kd not in (MBR_KIND_SKIP, MBR_KIND_CFAULT):
            raise ValueError(f"kind must be MBR_KIND_SKIP or MBR_KIND_CFAULT, got {kd}")
        sb = bk._as_u32_scalar(sign_bits, "sign_bits")
        qk_raw = qt_kappa if isinstance(qt_kappa, np.ndarray) else np.asarray(qt_kappa, dtype=object)
        if qk_raw.ndim != 1:
            raise ValueError(f"qt_kappa must be 1D, got shape {qk_raw.shape}")
        n_qt = int(qk_raw.shape[0])
        x_c = bk._as_contiguous(qt_x, np.uint64, (n_qt, self._nw), "qt_x")
        z_c = bk._as_contiguous(qt_z, np.uint64, (n_qt, self._nw), "qt_z")
        k_c = bk._as_contiguous(qk_raw, np.uint8, (n_qt,), "qt_kappa")
        out_child = ctypes.c_int64()
        _check_rc(
            self._lib.mbr_store_step_qturns(
                h, nid, eid, kd, sb, n_qt, addr(x_c), addr(z_c), addr(k_c),
                ctypes.addressof(out_child),
            ),
            "mbr_store_step_qturns",
        )
        return int(out_child.value)

    def step_meas(
        self, node_id: int, event_id: int, kind: int, mx: Any, mz: Any, mkappa: int
    ) -> tuple[float, int, int, int, np.ndarray, np.ndarray]:
        h = self._require_open()
        nid, eid = bk._as_i64_scalar(node_id, "node_id"), bk._as_u64_scalar(event_id, "event_id")
        kd = bk._as_index(kind, "kind")
        if kd not in (MBR_KIND_MEAS, MBR_KIND_POST, MBR_KIND_URESET):
            raise ValueError(
                f"kind must be MBR_KIND_MEAS, MBR_KIND_POST, or MBR_KIND_URESET, got {kd}"
            )
        mx_c = bk._as_u64_words(mx, self._nw, "mx")
        mz_c = bk._as_u64_words(mz, self._nw, "mz")
        mk = bk._as_kappa(mkappa)
        out_p0, out_c0, out_c1, out_mt = ctypes.c_double(), ctypes.c_int64(), ctypes.c_int64(), ctypes.c_uint8()
        abs_x = np.zeros(self._nw, dtype=np.uint64)
        abs_z = np.zeros(self._nw, dtype=np.uint64)
        _check_rc(
            self._lib.mbr_store_step_meas(
                h, nid, eid, kd, addr(mx_c), addr(mz_c), mk,
                ctypes.addressof(out_p0), ctypes.addressof(out_c0), ctypes.addressof(out_c1),
                ctypes.addressof(out_mt), addr(abs_x), addr(abs_z),
            ),
            "mbr_store_step_meas",
        )
        return (
            float(out_p0.value), int(out_c0.value), int(out_c1.value),
            int(out_mt.value), abs_x, abs_z,
        )

    def step_peek(self, node_id: int, event_id: int, mx: Any, mz: Any, mkappa: int) -> float:
        h = self._require_open()
        nid, eid = bk._as_i64_scalar(node_id, "node_id"), bk._as_u64_scalar(event_id, "event_id")
        mx_c = bk._as_u64_words(mx, self._nw, "mx")
        mz_c = bk._as_u64_words(mz, self._nw, "mz")
        mk = bk._as_kappa(mkappa)
        out_p0 = ctypes.c_double()
        _check_rc(
            self._lib.mbr_store_step_peek(
                h, nid, eid, addr(mx_c), addr(mz_c), mk, ctypes.addressof(out_p0)
            ),
            "mbr_store_step_peek",
        )
        return float(out_p0.value)
