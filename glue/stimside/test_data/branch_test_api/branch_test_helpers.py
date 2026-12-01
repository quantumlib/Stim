"""Shared test helpers for stabilizer-branch unit and differential tests (IP9)."""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import math
import struct
import sys
from pathlib import Path
from typing import Any

import numpy as np
import stim

from stimside._magic.channels import compile_clifford_factors
from stimside.util.reference_chp import ReferenceCHPTableau

_THIS_DIR = Path(__file__).resolve().parent
_PKG_ROOT = _THIS_DIR.parents[1]
_ORACLE_DIR = _PKG_ROOT / "test_data" / "branch_oracle"
_REF_MOD_NAMES = ("bqfe", "mfe", "bsm")

OMEGA = complex(math.sqrt(0.5), math.sqrt(0.5))
OMEGA_P = tuple(OMEGA**k for k in range(8))
IPOW = (1.0 + 0.0j, 1.0j, -1.0 + 0.0j, -1.0j)


def load_test_api() -> Any:
    """Import and return `test_data/branch_test_api/branch_test_api.py` (cached in `sys.modules`)."""
    mod_name = "_stimside_branch_test_api"
    mod = sys.modules.get(mod_name)
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location(mod_name, _THIS_DIR / "branch_test_api.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def nw(n: int) -> int:
    return (n + 63) // 64


def tail_mask(n: int) -> int:
    rem = n & 63
    return (1 << 64) - 1 if rem == 0 else (1 << rem) - 1


def int_to_words(val: int, n_words: int) -> np.ndarray:
    out = np.zeros(n_words, dtype=np.uint64)
    v = int(val)
    for w in range(n_words):
        out[w] = np.uint64(v & 0xFFFFFFFFFFFFFFFF)
        v >>= 64
    return out


def words_to_int(words: np.ndarray) -> int:
    val = 0
    for w in range(len(words) - 1, -1, -1):
        val = (val << 64) | int(words[w])
    return val


def rand_mask(rng: np.random.Generator, n: int) -> int:
    n_words = nw(n)
    raw = rng.integers(0, 1 << 64, size=n_words, dtype=np.uint64)
    rem = n & 63
    if rem:
        raw[-1] &= np.uint64((1 << rem) - 1)
    return words_to_int(raw)


def herm_kappa(x_int: int, z_int: int, neg: bool = False, *, negate: bool | None = None) -> int:
    is_neg = neg if negate is None else negate
    return ((x_int & z_int).bit_count() + (2 if is_neg else 0)) & 3


def rand_pauli_int(rng: np.random.Generator, n: int, *, hermitian: bool = True) -> tuple[int, int, int]:
    x_int, z_int = rand_mask(rng, n), rand_mask(rng, n)
    k = herm_kappa(x_int, z_int, bool(rng.integers(0, 2))) if hermitian else int(rng.integers(0, 4))
    return x_int, z_int, k


def anti_words(x1: np.ndarray, z1: np.ndarray, x2: np.ndarray, z2: np.ndarray) -> int:
    return int(np.bitwise_xor.reduce((x1 & z2) ^ (z1 & x2))).bit_count() & 1


def anti_int(x1: int, z1: int, x2: int, z2: int) -> int:
    return ((x1 & z2) ^ (z1 & x2)).bit_count() & 1


def pauli_mul_int(x1: int, z1: int, k1: int, x2: int, z2: int, k2: int) -> tuple[int, int, int]:
    """Multiply `(i^k1 X(x1) Z(z1)) (i^k2 X(x2) Z(z2))` (Z acts first)."""
    return x1 ^ x2, z1 ^ z2, (k1 + k2 + 2 * (z1 & x2).bit_count()) & 3


def norm_sign_plus_int(x: int, z: int, k: int) -> tuple[int, bool]:
    pc = (x & z).bit_count() & 3
    if ((k - pc) & 3) == 2:
        return (k + 2) & 3, True
    return k & 3, False


def dense_apply_pauli(vec: np.ndarray, n: int, x_int: int, z_int: int, kappa: int) -> np.ndarray:
    """Apply `i^kappa X(x) Z(z)` (Z acts first) to a little-endian `(2^n,)` complex128 vector."""
    idx = np.arange(1 << n, dtype=np.uint64)
    src = idx ^ np.uint64(x_int)
    par = np.bitwise_count(src & np.uint64(z_int)) & np.uint64(1)
    sign = np.where(par == 0, 1.0, -1.0)
    return (IPOW[kappa & 3] * sign) * vec[src]


def dense_apply_qturn(vec: np.ndarray, n: int, x_int: int, z_int: int, kappa: int) -> np.ndarray:
    return (vec + 1.0j * dense_apply_pauli(vec, n, x_int, z_int, kappa)) * math.sqrt(0.5)


def dense_apply_project(
    vec: np.ndarray, n: int, x_int: int, z_int: int, kappa: int, m: int
) -> np.ndarray:
    pv = dense_apply_pauli(vec, n, x_int, z_int, kappa)
    return 0.5 * (vec + (1.0 if m == 0 else -1.0) * pv)


def dense_project_norm(
    vec: np.ndarray, n: int, x_int: int, z_int: int, kappa: int, m: int
) -> tuple[float, np.ndarray]:
    proj = dense_apply_project(vec, n, x_int, z_int, kappa, m)
    p = float(np.real(np.vdot(proj, proj)))
    return p, (proj / math.sqrt(p) if p > 1e-15 else np.zeros_like(vec))


def dense_apply_turn(
    vec: np.ndarray, n: int, x_int: int, z_int: int, kappa: int, e: int
) -> np.ndarray:
    we = OMEGA_P[e & 7]
    pv = dense_apply_pauli(vec, n, x_int, z_int, kappa)
    return 0.5 * (1.0 + we) * vec + 0.5 * (1.0 - we) * pv


def dense_apply_clifford_gate(
    vec: np.ndarray, n: int, gate_name: str, targets: tuple[int, ...], *, inverse: bool = False
) -> np.ndarray:
    """Apply an exact 1Q/2Q Stim Clifford gate (or its inverse) via `compile_clifford_factors`."""
    ref = ReferenceCHPTableau(n)
    fac = compile_clifford_factors(ref, gate_name, targets)
    out = vec.copy()
    if not inverse and fac.p0 is not None:
        out = dense_apply_pauli(
            out, n, words_to_int(fac.p0.a_words), words_to_int(fac.p0.b_words), int(fac.p0.kappa)
        )
    seq = reversed(fac.r_axes) if inverse else fac.r_axes
    for ax in seq:
        k = (int(ax.kappa) + (2 if inverse else 0)) & 3
        out = dense_apply_qturn(out, n, words_to_int(ax.a_words), words_to_int(ax.b_words), k)
    if inverse and fac.p0 is not None:
        out = dense_apply_pauli(
            out, n, words_to_int(fac.p0.a_words), words_to_int(fac.p0.b_words), int(fac.p0.kappa)
        )
    if fac.v:
        out = out * OMEGA_P[(-fac.v if inverse else fac.v) & 7]
    return out


def phase_aligned_diff(a: np.ndarray, b: np.ndarray) -> float:
    """Return `min_{phi} ||a - e^{i phi} b||_inf`."""
    ov = np.vdot(b, a)
    if abs(ov) > 1e-15:
        b = b * (ov / abs(ov))
    return float(np.max(np.abs(a - b)))


def bqfe_key_bytes(q: Any) -> bytes:
    """Serialize a canonical `bqfe.Q` to the exact canonical byte key format of `BranchState`."""
    qc = q.copy()
    qc.canon()
    n, d = int(qc.n), len(qc.cols)
    n_words = nw(n)
    parts = [struct.pack("<II", n, d), int(qc.h).to_bytes(n_words * 8, "little")]
    for col in qc.cols:
        parts.append(int(col).to_bytes(n_words * 8, "little"))
    parts.append(bytes(int(x) & 0xFF for x in qc.ell))
    n_tri = (d * (d - 1)) // 2
    g_buf = bytearray((n_tri + 7) // 8)
    bit = 0
    for j in range(d):
        gj = int(qc.gam[j])
        for k in range(j + 1, d):
            if (gj >> k) & 1:
                g_buf[bit >> 3] |= 1 << (bit & 7)
            bit += 1
    parts.append(bytes(g_buf))
    return b"".join(parts)


def make_random_state(
    rng: np.random.Generator, n: int, steps: int | None = None, *, p_qturn: float = 0.75
) -> tuple[Any, complex, np.ndarray]:
    """Build a random stabilizer state on `n <= 8` qubits with parallel exact dense vector."""
    api = load_test_api()
    st = api.BranchState.zero(n)
    w = 1.0 + 0.0j
    vec = np.zeros(1 << n, dtype=np.complex128)
    vec[0] = 1.0
    n_words = nw(n)
    n_steps = int(rng.integers(1, 3 * n + 4)) if steps is None else steps
    for _ in range(n_steps):
        xi, zi, k = rand_pauli_int(rng, n, hermitian=True)
        xw, zw = int_to_words(xi, n_words), int_to_words(zi, n_words)
        if rng.random() < p_qturn:
            w *= st.qturn(xw, zw, k)
            vec = dense_apply_qturn(vec, n, xi, zi, k)
        else:
            w *= st.pauli(xw, zw, k)
            vec = dense_apply_pauli(vec, n, xi, zi, k)
    return st, w, vec


def make_basis_state(n: int, bits: int) -> Any:
    api = load_test_api()
    st = api.BranchState.zero(n)
    if bits:
        st.pauli(int_to_words(bits, nw(n)), np.zeros(nw(n), dtype=np.uint64), 0)
    st.canon()
    return st


def make_bell_phi_plus(n: int, q0: int = 0, q1: int = 1) -> Any:
    """Build `|Phi+>` on `(q0, q1)` and `|0>` elsewhere."""
    api = load_test_api()
    n_words = nw(n)
    st = api.BranchState.zero(n)
    wq0, wq1 = int_to_words(1 << q0, n_words), int_to_words(1 << q1, n_words)
    z0 = np.zeros(n_words, dtype=np.uint64)
    st.qturn(wq0, wq0, 3)
    st.qturn(wq1, wq0, 0)
    st.qturn(z0, wq0, 2)
    st.qturn(wq1, z0, 2)
    st.canon()
    return st


@contextlib.contextmanager
def oracle_modules():
    """Load vendored `test_data/branch_oracle/{bqfe,mfe,bsm}` cleanly, restoring `sys.path`/`sys.modules`."""
    if not _ORACLE_DIR.is_dir():
        raise AssertionError(f"vendored branch oracle directory missing: {_ORACLE_DIR}")
    ref_str = str(_ORACLE_DIR)
    old_path = list(sys.path)
    saved = {nm: sys.modules.pop(nm, None) for nm in _REF_MOD_NAMES}
    sys.path.insert(0, ref_str)
    try:
        mods = tuple(importlib.import_module(nm) for nm in _REF_MOD_NAMES)
        yield mods
    finally:
        for nm in _REF_MOD_NAMES:
            sys.modules.pop(nm, None)
            if saved[nm] is not None:
                sys.modules[nm] = saved[nm]
        sys.path[:] = old_path


def load_xmem_t_builder() -> Any:
    cand = _PKG_ROOT / "benchmarks" / "_circuits.py"
    if cand.is_file():
        spec = importlib.util.spec_from_file_location("_bench_circuits_branch_test", cand)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod.xmem_t

    def _inline_xmem_t(k: int, distance: int = 3, rounds: int = 3, p: float = 0.0) -> stim.Circuit:
        base = stim.Circuit.generated(
            "surface_code:rotated_memory_x",
            distance=distance,
            rounds=rounds,
            after_clifford_depolarization=p,
        ).flattened()
        data = sorted({t.value for i in base if i.name == "MX" for t in i.targets_copy()})
        c, done = stim.Circuit(), False
        for inst in base:
            c.append(inst)
            if inst.name == "TICK" and not done:
                if k:
                    c.append("I", data[:k], tag="T")
                done = True
        return c

    return _inline_xmem_t
