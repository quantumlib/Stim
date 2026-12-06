"""WP4 tests for the stabilizer-branch engine in MagicsideSimulator (T4–T7, T9–T10, T12–T13, §7)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import gc
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
import warnings

import numpy as np
import pytest
import stim  # type: ignore[import-untyped]

import stimside
from stimside import MagicsideSimulator
from stimside._magic import branch_backend as bb
from stimside._magic.channels import compile_pauli_product
from stimside._magic.gates import (
    CliffordFaultChannel,
    FaultBranch,
    decompose_clifford_exact,
    eval_decomposition_unitary_le,
)
from stimside._magic.phase_qfe import (
    ImpossiblePostselectionError,
    PhaseQFEComponent,
    apply_local_unitary_c128,
)
from stimside._magic.plan import compile_direct
from stimside._magic.query import QueryBudget, QueryBudgetExceededError
from stimside._magic.statevector import _apply_pauli_to_dense_le, reconstruct_statevector
from stimside._magic.trajectory import run_direct
from stimside._native import branch_kernels as bk
from stimside import golden_test
from stimside.op_handlers.leakage_handlers.leakage_uint8_magic import LeakageUint8Magic
from stimside import simulator_magic as sm


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _phase_aligned_diff(psi_a: np.ndarray, psi_b: np.ndarray) -> float:
    """Minimum L2 norm `||psi_a - e^{i theta} psi_b||` over global phase."""
    ov = np.vdot(psi_b, psi_a)
    if abs(ov) > 1e-15:
        phase = ov / abs(ov)
        return float(np.linalg.norm(psi_a - phase * psi_b))
    return float(np.linalg.norm(psi_a - psi_b))


def _max_z(a: np.ndarray, b: np.ndarray) -> float:
    """Pooled two-proportion z over all bit means and pairwise XORs (matches simulator_magic_test)."""
    na, nb = a.shape[0], b.shape[0]
    pa, pb = a.mean(axis=0), b.mean(axis=0)
    pp = (pa * na + pb * nb) / (na + nb)
    se = np.sqrt(np.maximum(pp * (1.0 - pp) * (1.0 / na + 1.0 / nb), 1e-18))
    z_max = float(np.max(np.abs(pa - pb) / se)) if a.shape[1] else 0.0
    m = a.shape[1]
    if m <= 48:
        for i in range(m):
            xa = a[:, i : i + 1] ^ a[:, i + 1 :]
            xb = b[:, i : i + 1] ^ b[:, i + 1 :]
            if xa.shape[1] == 0:
                continue
            p1, p2 = xa.mean(axis=0), xb.mean(axis=0)
            pm = (p1 * na + p2 * nb) / (na + nb)
            se2 = np.sqrt(np.maximum(pm * (1.0 - pm) * (1.0 / na + 1.0 / nb), 1e-18))
            z_max = max(z_max, float(np.max(np.abs(p1 - p2) / se2)))
    return z_max


def _xmem_t(k: int, distance: int = 3, rounds: int = 3, p: float = 0.002) -> stim.Circuit:
    """Rotated X-memory surface code with `k` T gates on data qubits (matches benchmarks/_circuits.py)."""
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


def _random_t_cx(
    n: int = 8, layers: int = 12, p_t: float = 0.25, seed: int = 7, p_noise: float = 0.002
) -> stim.Circuit:
    """Random T / CX / DEPOLARIZE1 / H layers (matches benchmarks/_circuits.py)."""
    rng = np.random.default_rng(seed)
    c = stim.Circuit()
    c.append("R", range(n))
    c.append("H", range(n))
    for _ in range(layers):
        ts = [q for q in range(n) if rng.random() < p_t]
        if ts:
            c.append("I", ts, tag="T")
        perm = rng.permutation(n)
        c.append("CX", [int(x) for x in perm[: 2 * (n // 2)]])
        c.append("DEPOLARIZE1", range(n), [p_noise])
        hs = [q for q in range(n) if rng.random() < 0.3]
        if hs:
            c.append("H", hs)
    c.append("M", range(n))
    return c


def _corpus_circuit(name: str) -> tuple[stim.Circuit, bool]:
    for cname, _modes, has_leak, text in golden_test.CORPUS:
        if cname == name:
            return stim.Circuit(text), has_leak
    raise KeyError(name)


def _sample_engine(
    circuit: stim.Circuit,
    *,
    engine: str,
    n_shots: int,
    batch_size: int,
    seed: int,
    op_handler: Any = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    sim = MagicsideSimulator(
        circuit,
        op_handler=op_handler,
        batch_size=batch_size,
        seed=seed,
        _engine=engine,
    )
    recs, dets, obs = [], [], []
    n_batches = n_shots // batch_size
    for b in range(n_batches):
        if b > 0:
            sim.clear()
        sim.run()
        recs.append(sim.get_final_measurement_records())
        if circuit.num_detectors:
            dets.append(sim.get_detector_flips())
        if circuit.num_observables:
            obs.append(sim.get_observable_flips())
    r_all = np.vstack(recs)
    d_all = np.vstack(dets) if dets else np.zeros((n_shots, 0), dtype=np.bool_)
    o_all = np.vstack(obs) if obs else np.zeros((n_shots, 0), dtype=np.bool_)
    return r_all, d_all, o_all


class _DenseOracle:
    """Independent dense complex128 statevector oracle (little-endian) for T4 verification."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.psi = np.zeros(1 << n, dtype=np.complex128)
        self.psi[0] = 1.0 + 0.0j
        self.log_mass = 0.0

    def apply_unitary(self, canon: str, grp: tuple[int, ...]) -> None:
        u = eval_decomposition_unitary_le(decompose_clifford_exact(canon))
        self.psi = apply_local_unitary_c128(self.psi, u, grp, self.n, "little")

    def apply_pauli_terms(self, terms: list[tuple[int, str]], negate: bool = False) -> None:
        a = np.zeros(1, dtype=np.uint64)
        b = np.zeros(1, dtype=np.uint64)
        k = 2 if negate else 0
        for q, pch in terms:
            if pch == "X":
                a[0] ^= np.uint64(1 << q)
            elif pch == "Z":
                b[0] ^= np.uint64(1 << q)
            elif pch == "Y":
                a[0] ^= np.uint64(1 << q)
                b[0] ^= np.uint64(1 << q)
                k = (k + 1) & 3
        self.psi = _apply_pauli_to_dense_le(self.psi, a, b, k)

    def _pauli_vec(self, terms: list[tuple[int, str]], negate: bool = False) -> np.ndarray:
        a = np.zeros(1, dtype=np.uint64)
        b = np.zeros(1, dtype=np.uint64)
        k = 2 if negate else 0
        for q, pch in terms:
            if pch == "X":
                a[0] ^= np.uint64(1 << q)
            elif pch == "Z":
                b[0] ^= np.uint64(1 << q)
            elif pch == "Y":
                a[0] ^= np.uint64(1 << q)
                b[0] ^= np.uint64(1 << q)
                k = (k + 1) & 3
        return _apply_pauli_to_dense_le(self.psi, a, b, k)

    def apply_spp(self, terms: list[tuple[int, str]], negate: bool, dag: bool) -> None:
        pv = self._pauli_vec(terms, negate=negate)
        c = 1.0 / math.sqrt(2.0)
        self.psi = np.ascontiguousarray(c * (self.psi + (1j if dag else -1j) * pv))

    def apply_t(self, q: int, dag: bool = False) -> None:
        idx = np.arange(1 << self.n, dtype=np.uint64)
        mask = ((idx >> np.uint64(q)) & np.uint64(1)) != 0
        phase = np.exp((-1j if dag else 1j) * math.pi / 4.0)
        self.psi = self.psi.copy()
        self.psi[mask] *= phase

    def apply_ccz(self, a: int, b: int, c: int) -> None:
        idx = np.arange(1 << self.n, dtype=np.uint64)
        m = (
            (((idx >> np.uint64(a)) & np.uint64(1)) != 0)
            & (((idx >> np.uint64(b)) & np.uint64(1)) != 0)
            & (((idx >> np.uint64(c)) & np.uint64(1)) != 0)
        )
        self.psi = self.psi.copy()
        self.psi[m] *= -1.0

    def peek_p1(self, terms: list[tuple[int, str]]) -> float:
        pv = self._pauli_vec(terms)
        proj1 = 0.5 * (self.psi - pv)
        return float(np.real(np.vdot(proj1, proj1)))

    def project(self, terms: list[tuple[int, str]], outcome: int, *, update_mass: bool = True) -> float:
        pv = self._pauli_vec(terms)
        proj = 0.5 * (self.psi + (1.0 if outcome == 0 else -1.0) * pv)
        p = float(np.real(np.vdot(proj, proj)))
        assert p > 1e-13
        self.psi = np.ascontiguousarray(proj / math.sqrt(p))
        if update_mass:
            self.log_mass += math.log(p)
        return p


# ---------------------------------------------------------------------------
# T4: Batched walk vs single-shot driver & dense oracle (with small cap clears)
# ---------------------------------------------------------------------------

def test_t4_batched_walk_matches_per_shot_and_dense() -> None:
    rng = np.random.default_rng(20261128)
    gates_1q = ("H", "S", "S_DAG", "X", "Y", "Z", "SQRT_X", "SQRT_Y")
    gates_2q = ("CX", "CY", "CZ", "SWAP", "ISWAP", "CXSWAP")
    batch_size = 16
    max_sv_diff = 0.0
    max_mass_diff = 0.0
    max_peek_diff = 0.0

    for n in (3, 4, 5):
        store = bb._SharedBranchStore(n, max_components=0)
        token = bb._StoreOwnerToken()
        store.register_owner(token)
        single_store = bb._SharedBranchStore(n, max_components=0)

        for batch_idx in range(3):
            if store.native.node_count > 50:
                store.clear_inplace()
            batch = bb.BranchBatch(n, batch_size, store)
            singles = [bb.BranchBatch(n, 1, single_store) for _ in range(batch_size)]
            denses = [_DenseOracle(n) for _ in range(batch_size)]

            # Prepare initial superposition.
            for q in range(n):
                batch.apply_unitary_group("H", (q,))
                for s in range(batch_size):
                    singles[s].apply_unitary_group("H", (q,))
                    denses[s].apply_unitary("H", (q,))

            for _step in range(14):
                op_kind = int(rng.integers(0, 10))
                if op_kind == 0:
                    g1 = gates_1q[int(rng.integers(0, len(gates_1q)))]
                    q = int(rng.integers(0, n))
                    mask = rng.random(batch_size) < 0.7 if rng.random() < 0.6 else None
                    batch.apply_unitary_group(g1, (q,), mask)
                    for s in range(batch_size):
                        ms = None if mask is None else np.array([mask[s]], dtype=np.bool_)
                        singles[s].apply_unitary_group(g1, (q,), ms)
                        if mask is None or mask[s]:
                            denses[s].apply_unitary(g1, (q,))
                elif op_kind == 1:
                    g2 = gates_2q[int(rng.integers(0, len(gates_2q)))]
                    q0, q1 = rng.choice(n, size=2, replace=False).tolist()
                    mask = rng.random(batch_size) < 0.75 if rng.random() < 0.6 else None
                    batch.apply_unitary_group(g2, (q0, q1), mask)
                    for s in range(batch_size):
                        ms = None if mask is None else np.array([mask[s]], dtype=np.bool_)
                        singles[s].apply_unitary_group(g2, (q0, q1), ms)
                        if mask is None or mask[s]:
                            denses[s].apply_unitary(g2, (q0, q1))
                elif op_kind == 2:
                    qs = rng.choice(n, size=2, replace=False).tolist()
                    terms = [(qs[0], "XYZ"[int(rng.integers(0, 3))]), (qs[1], "XYZ"[int(rng.integers(0, 3))])]
                    neg = bool(rng.integers(0, 2))
                    dag = bool(rng.integers(0, 2))
                    mask = rng.random(batch_size) < 0.7 if rng.random() < 0.6 else None
                    batch.apply_spp_group(terms, neg, dag, mask)
                    for s in range(batch_size):
                        ms = None if mask is None else np.array([mask[s]], dtype=np.bool_)
                        singles[s].apply_spp_group(terms, neg, dag, ms)
                        if mask is None or mask[s]:
                            denses[s].apply_spp(terms, neg, dag)
                elif op_kind == 3:
                    tag = "T" if rng.random() < 0.5 else "T_DAG"
                    q = int(rng.integers(0, n))
                    mask = rng.random(batch_size) < 0.8 if rng.random() < 0.5 else None
                    batch.apply_magic(tag, (q,), mask)
                    for s in range(batch_size):
                        ms = None if mask is None else np.array([mask[s]], dtype=np.bool_)
                        singles[s].apply_magic(tag, (q,), ms)
                        if mask is None or mask[s]:
                            denses[s].apply_t(q, dag=(tag == "T_DAG"))
                elif op_kind == 4:
                    a, b_q, c_q = rng.choice(n, size=3, replace=False).tolist()
                    mask = rng.random(batch_size) < 0.75 if rng.random() < 0.6 else None
                    batch.apply_magic("CCZ", (a, b_q, c_q), mask)
                    for s in range(batch_size):
                        ms = None if mask is None else np.array([mask[s]], dtype=np.bool_)
                        singles[s].apply_magic("CCZ", (a, b_q, c_q), ms)
                        if mask is None or mask[s]:
                            denses[s].apply_ccz(a, b_q, c_q)
                elif op_kind == 5:
                    xm = rng.random((n, batch_size)) < 0.15
                    zm = rng.random((n, batch_size)) < 0.15
                    batch.apply_pauli_masks_xz(xm, zm)
                    for s in range(batch_size):
                        singles[s].apply_pauli_masks_xz(xm[:, s : s + 1], zm[:, s : s + 1])
                        terms_f = []
                        for q in range(n):
                            if xm[q, s] and zm[q, s]:
                                terms_f.append((q, "Y"))
                            elif xm[q, s]:
                                terms_f.append((q, "X"))
                            elif zm[q, s]:
                                terms_f.append((q, "Z"))
                        if terms_f:
                            denses[s].apply_pauli_terms(terms_f)
                elif op_kind == 6:
                    if rng.random() < 0.5:
                        g_cf = gates_1q[int(rng.integers(0, len(gates_1q)))]
                        t_cf = (int(rng.integers(0, n)),)
                    else:
                        g_cf = gates_2q[int(rng.integers(0, len(gates_2q)))]
                        t_cf = tuple(rng.choice(n, size=2, replace=False).tolist())
                    mask = rng.random(batch_size) < 0.35
                    batch.apply_clifford_fault(g_cf, t_cf, mask)
                    for s in range(batch_size):
                        singles[s].apply_clifford_fault(g_cf, t_cf, np.array([mask[s]], dtype=np.bool_))
                        if mask[s]:
                            denses[s].apply_unitary(g_cf, t_cf)
                elif op_kind == 7:
                    # Peek + conditional postselect on a feasible outcome.
                    q = int(rng.integers(0, n))
                    pch: Any = "XYZ"[int(rng.integers(0, 3))]
                    p1_batch = batch.peek_pauli_born_batch([q], pauli=pch)[0]
                    for s in range(batch_size):
                        p1_s = singles[s].peek_pauli_born_batch([q], pauli=pch)[0, 0]
                        p1_d = denses[s].peek_p1([(q, pch)])
                        max_peek_diff = max(max_peek_diff, abs(p1_batch[s] - p1_s), abs(p1_batch[s] - p1_d))
                    flip_mask = rng.random(batch_size) < 0.5
                    desired = np.zeros(batch_size, dtype=np.uint8)
                    for s in range(batch_size):
                        if not flip_mask[s]:
                            continue
                        if p1_batch[s] <= 1e-10:
                            desired[s] = 0
                        elif p1_batch[s] >= 1.0 - 1e-10:
                            desired[s] = 1
                        else:
                            desired[s] = int(rng.integers(0, 2))
                    batch.postselect_pauli_batch(q, flip_mask, desired, pauli=pch)
                    for s in range(batch_size):
                        if flip_mask[s]:
                            singles[s].postselect_pauli_batch(
                                q, np.array([True]), np.array([desired[s]], dtype=np.uint8), pauli=pch
                            )
                            denses[s].project([(q, pch)], int(desired[s]), update_mass=True)
                elif op_kind == 8:
                    # Measurement or Reset with shared uniform draws.
                    is_rst = bool(rng.integers(0, 2))
                    q = int(rng.integers(0, n))
                    basis: Any = "XYZ"[int(rng.integers(0, 3))]
                    u_fixed = rng.random(batch_size)

                    class _FixedRng:
                        def __init__(self, vals: np.ndarray) -> None:
                            self._v = vals
                        def random(self, sz: int) -> np.ndarray:
                            return self._v[:sz]

                    if is_rst:
                        out_b = batch.measure_or_reset(
                            (), _FixedRng(u_fixed), is_reset=True, reset_qubit=q, reset_basis=basis  # type: ignore[arg-type]
                        )
                        kick_p = "Z" if basis == "X" else "X"
                        for s in range(batch_size):
                            out_s = singles[s].measure_or_reset(
                                (), _FixedRng(u_fixed[s : s + 1]), is_reset=True, reset_qubit=q, reset_basis=basis  # type: ignore[arg-type]
                            )
                            assert bool(out_b[s]) == bool(out_s[0])
                            denses[s].project([(q, basis)], int(out_b[s]), update_mass=True)
                            if out_b[s]:
                                denses[s].apply_pauli_terms([(q, kick_p)])
                    else:
                        q2 = (q + 1) % n
                        terms_m = [(q, basis), (q2, "Z")]
                        out_b = batch.measure_or_reset(terms_m, _FixedRng(u_fixed), is_reset=False)  # type: ignore[arg-type]
                        for s in range(batch_size):
                            out_s = singles[s].measure_or_reset(terms_m, _FixedRng(u_fixed[s : s + 1]), is_reset=False)  # type: ignore[arg-type]
                            assert bool(out_b[s]) == bool(out_s[0])
                            denses[s].project(terms_m, int(out_b[s]), update_mass=True)
                else:
                    # Unmatched noisy reset (leaves log_mass unchanged!).
                    q = int(rng.integers(0, n))
                    pch_u: Any = "XYZ"[int(rng.integers(0, 3))]
                    rz = np.zeros((n, batch_size), dtype=np.bool_)
                    ro = np.zeros((n, batch_size), dtype=np.bool_)
                    act_u = rng.random(batch_size) < 0.5
                    want_1 = rng.random(batch_size) < 0.5
                    rz[q] = act_u & ~want_1
                    ro[q] = act_u & want_1
                    u_fixed = rng.random(batch_size)

                    class _FixedRngU:
                        def __init__(self, vals: np.ndarray) -> None:
                            self._v = vals
                        def random(self, sz: int) -> np.ndarray:
                            return self._v[:sz]

                    batch.unmatched_noisy_reset(rz, ro, _FixedRngU(u_fixed), pauli=pch_u, order=[q, q])  # type: ignore[arg-type]
                    kick_p = "Z" if pch_u == "X" else "X"
                    for s in range(batch_size):
                        singles[s].unmatched_noisy_reset(
                            rz[:, s : s + 1], ro[:, s : s + 1], _FixedRngU(u_fixed[s : s + 1]),  # type: ignore[arg-type]
                            pauli=pch_u, order=[q],
                        )
                        if act_u[s]:
                            p1_d = denses[s].peek_p1([(q, pch_u)])
                            p0_d = 1.0 - p1_d
                            # Match the sampled single-shot outcome via state comparison:
                            if p0_d <= 1e-13:
                                m_d = 1
                            elif p1_d <= 1e-13:
                                m_d = 0
                            else:
                                # Pick the branch matching singles[s].state_vector(0):
                                psi_target = singles[s].state_vector(0)
                                cand = []
                                for m_try in (0, 1):
                                    tmp = copy.deepcopy(denses[s])
                                    tmp.project([(q, pch_u)], m_try, update_mass=False)
                                    if bool(m_try) != bool(want_1[s]):
                                        tmp.apply_pauli_terms([(q, kick_p)])
                                    cand.append((_phase_aligned_diff(tmp.psi, psi_target), m_try, tmp))
                                cand.sort(key=lambda x: x[0])
                                denses[s] = cand[0][2]
                                continue
                            denses[s].project([(q, pch_u)], m_d, update_mass=False)
                            if bool(m_d) != bool(want_1[s]):
                                denses[s].apply_pauli_terms([(q, kick_p)])

            for s in range(batch_size):
                psi_b = batch.state_vector(s, endian="little", normalize=True)
                psi_s = singles[s].state_vector(0, endian="little", normalize=True)
                max_sv_diff = max(
                    max_sv_diff,
                    _phase_aligned_diff(psi_b, psi_s),
                    _phase_aligned_diff(psi_b, denses[s].psi),
                )
                m_b = math.exp(float(batch.log_mass[s]))
                m_s = math.exp(float(singles[s].log_mass[0]))
                m_d = math.exp(denses[s].log_mass)
                max_mass_diff = max(max_mass_diff, abs(m_b - m_s), abs(m_b - m_d))
                # Verify big-endian and unnormalized scaling.
                psi_un = batch.state_vector(s, endian="little", normalize=False)
                assert abs(float(np.linalg.norm(psi_un)) - math.sqrt(m_b)) < 1e-12
                psi_big = batch.state_vector(s, endian="big", normalize=True)
                psi_big_ref = psi_b.reshape((2,) * n).transpose(tuple(range(n - 1, -1, -1))).ravel()
                assert float(np.linalg.norm(psi_big - psi_big_ref)) < 1e-13

    assert max_peek_diff < 1e-12, f"max_peek_diff={max_peek_diff}"
    assert max_mass_diff < 1e-12, f"max_mass_diff={max_mass_diff}"
    assert max_sv_diff < 1e-12, f"max_sv_diff={max_sv_diff}"


# ---------------------------------------------------------------------------
# T5: Simulator debug trace forced replay against run_direct
# ---------------------------------------------------------------------------

def _replay_and_verify(
    circuit: stim.Circuit,
    *,
    batch_size: int = 12,
    seed: int = 12345,
    fault_channels: list[CliffordFaultChannel] | None = None,
    sweep_bits: np.ndarray | None = None,
    check_statevector: bool = True,
) -> tuple[float, float, float]:
    sim = MagicsideSimulator(
        circuit,
        batch_size=batch_size,
        seed=seed,
        fault_channels=fault_channels,
        sweep_bits=sweep_bits,
        _engine="branches",
    )
    sim._enable_branch_trace(True)
    sim.run()
    trace = sim._get_branch_trace()
    assert trace is not None
    recs = sim.get_final_measurement_records()

    plan = compile_direct(circuit, fault_channels=fault_channels)
    max_step_prob_diff = 0.0
    max_mass_diff = 0.0
    max_sv_diff = 0.0

    for s in range(batch_size):
        tr = trace.for_shot(s)
        sw_row = None if sweep_bits is None else sweep_bits[s]
        res = run_direct(
            plan,
            fault_trace=tr["fault_trace"],
            pauli_noise_trace=tr["pauli_noise_trace"],
            reset_outcomes=tr["reset_outcomes"],
            requested_quantum_outcomes=tr["requested_quantum_outcomes"],
            requested_outcomes=tr["requested_outcomes"],
            sweep_bits=sw_row,
        )
        assert np.array_equal(res.measurements, recs[s]), f"shot {s} measurement mismatch"
        assert len(res.born_masses) == len(tr["step_probs"]), (
            f"shot {s} born_masses len {len(res.born_masses)} != {len(tr['step_probs'])}"
        )
        q_log_mass_ref = 0.0
        for (m_r, z0, z1, z_in), (m_b, q_b, p_b) in zip(res.born_masses, tr["step_probs"]):
            assert m_r == m_b
            p_ref = (z1 if q_b else z0) / z_in
            max_step_prob_diff = max(max_step_prob_diff, abs(p_b - p_ref))
            q_log_mass_ref += math.log(p_ref)

        # Quantum branch mass matches product of run_direct quantum Born probs.
        max_mass_diff = max(max_mass_diff, abs(sim.get_branch_mass(s) - math.exp(q_log_mass_ref)))

        if check_statevector and circuit.num_qubits <= 8:
            psi_b = sim.state_vector(s, endian="little", normalize=True)
            psi_r = reconstruct_statevector(res)
            n_r = float(np.linalg.norm(psi_r))
            psi_r_norm = psi_r / n_r if n_r > 0.0 else psi_r
            max_sv_diff = max(max_sv_diff, _phase_aligned_diff(psi_b, psi_r_norm))

    assert max_step_prob_diff < 1e-10, f"max_step_prob_diff={max_step_prob_diff}"
    assert max_mass_diff < 1e-10, f"max_mass_diff={max_mass_diff}"
    assert max_sv_diff < 1e-10, f"max_sv_diff={max_sv_diff}"
    return max_step_prob_diff, max_mass_diff, max_sv_diff


def test_t5_replay_against_run_direct() -> None:
    loss_free_corpus = (
        "c01_clifford_noise_feedback",
        "c02_mpp_mxx_heralded_corr",
        "c02b_spp_clifford",
        "c06_magic_t_ccz_clifford",
        "c07_magic_inline_faults",
        "c10_magic_multiword_68q",
    )
    max_p = max_m = max_sv = 0.0
    for cname in loss_free_corpus:
        circ, has_leak = _corpus_circuit(cname)
        assert not has_leak
        dp, dm, dsv = _replay_and_verify(
            circ, batch_size=12, seed=777, check_statevector=(circ.num_qubits <= 8)
        )
        max_p, max_m, max_sv = max(max_p, dp), max(max_m, dm), max(max_sv, dsv)

    # Dedicated stress circuit: zero-prob noise slots, noisy readout + feedback, sweep feedback,
    # MPAD (noiseless + noisy), inverted targets, MXX 0 0, MR/MRX/MRY, programmatic fault channels.
    stress_circ = stim.Circuit(
        """
        R 0 1 2 3
        RX 4
        RY 5
        H 0 1 2 3
        X_ERROR(0.0) 0 1
        DEPOLARIZE1(0.0) 2 3
        DEPOLARIZE2(0.0) 0 1
        CORRELATED_ERROR(0.0) X0 Z1
        ELSE_CORRELATED_ERROR(0.25) Y1 Z2
        I[T] 0 1
        I[CCZ] 0 1 2
        I[T_DAG] 2
        SPP X0*Y1 !Z2*X3
        SPP_DAG Z1*Z3
        HERALDED_ERASE(0.15) 0 1
        HERALDED_PAULI_CHANNEL_1(0.05, 0.05, 0.05, 0.05) 2 3
        MPAD 0 1
        MPAD(0.1) 0 1
        M(0.08) !0 1
        CX rec[-1] 2
        CZ rec[-2] 3
        CY sweep[0] 4
        CX sweep[1] 5
        MXX(0.05) 0 1 1 2
        MYY 2 3
        MZZ !3 4
        MPP(0.05) X0*Z1 !Y2*Z3 X4*X4
        MR(0.04) !0
        MRX 4
        MRY !5
        I[T] 0 3
        H 0 1 2 3
        M 0 1 2 3
        """
    )
    prog_faults = [
        CliffordFaultChannel(
            0,
            (FaultBranch(0.25, "H", (0,)), FaultBranch(0.2, "S", (1,))),
        ),
        CliffordFaultChannel(
            10,
            (FaultBranch(0.3, "CX", (0, 2)),),
        ),
        CliffordFaultChannel(
            len(stress_circ),
            (FaultBranch(0.25, "CZ", (1, 3)),),
        ),
    ]
    sw = np.random.default_rng(99).integers(0, 2, size=(12, 2)).astype(np.bool_)
    dp, dm, dsv = _replay_and_verify(
        stress_circ, batch_size=12, seed=2026, fault_channels=prog_faults, sweep_bits=sw
    )
    max_p, max_m, max_sv = max(max_p, dp), max(max_m, dm), max(max_sv, dsv)

    # Empty circuit with programmatic fault at step=0.
    empty_circ = stim.Circuit()
    empty_fault = [
        CliffordFaultChannel(
            0,
            (FaultBranch(0.5, "H", (0,)),),
        )
    ]
    dp, dm, dsv = _replay_and_verify(empty_circ, batch_size=8, seed=11, fault_channels=empty_fault)
    max_p, max_m, max_sv = max(max_p, dp), max(max_m, dm), max(max_sv, dsv)

    assert max_p < 1e-12
    assert max_m < 1e-12
    assert max_sv < 1e-12


# ---------------------------------------------------------------------------
# T6: Statistical agreement against term engine (5-sigma)
# ---------------------------------------------------------------------------

def test_t6_statistics_vs_term_engine() -> None:
    n_shots = 4096
    batch_size = 1024
    cases: list[tuple[str, stim.Circuit]] = [
        ("c06", _corpus_circuit("c06_magic_t_ccz_clifford")[0]),
        ("c07", _corpus_circuit("c07_magic_inline_faults")[0]),
        ("c10", _corpus_circuit("c10_magic_multiword_68q")[0]),
    ]
    for k in range(7):
        cases.append((f"xmem_t({k})", _xmem_t(k)))
    cases.append(("random_t_cx(8)", _random_t_cx(8)))

    worst_z = 0.0
    for idx, (label, circ) in enumerate(cases):
        r_t, d_t, o_t = _sample_engine(circ, engine="terms", n_shots=n_shots, batch_size=batch_size, seed=1000 + idx)
        r_b, d_b, o_b = _sample_engine(circ, engine="branches", n_shots=n_shots, batch_size=batch_size, seed=2000 + idx)
        z_r = _max_z(r_t, r_b)
        z_d = _max_z(d_t, d_b) if d_t.shape[1] else 0.0
        z_o = _max_z(o_t, o_b) if o_t.shape[1] else 0.0
        z_case = max(z_r, z_d, z_o)
        worst_z = max(worst_z, z_case)
        assert z_case < 5.0, f"T6 failed on {label}: z={z_case:.3f}"
    assert worst_z < 5.0


# ---------------------------------------------------------------------------
# T7: Clifford circuits against Stim's sampler
# ---------------------------------------------------------------------------

def test_t7_clifford_circuits_vs_stim() -> None:
    n_shots = 4096
    batch_size = 1024
    circuits = [
        ("c01", _corpus_circuit("c01_clifford_noise_feedback")[0]),
        ("c02", _corpus_circuit("c02_mpp_mxx_heralded_corr")[0]),
        ("c02b", _corpus_circuit("c02b_spp_clifford")[0]),
        (
            "rot_sc_z_d3_r3",
            stim.Circuit.generated(
                "surface_code:rotated_memory_z",
                distance=3,
                rounds=3,
                after_clifford_depolarization=0.005,
            ),
        ),
    ]
    for idx, (label, circ) in enumerate(circuits):
        r_b, d_b, o_b = _sample_engine(
            circ, engine="branches", n_shots=n_shots, batch_size=batch_size, seed=3000 + idx
        )
        r_s = circ.compile_sampler(seed=4000 + idx).sample(n_shots)
        d_s, o_s = circ.compile_detector_sampler(seed=5000 + idx).sample(
            n_shots, separate_observables=True
        )
        z_r = _max_z(r_b, r_s)
        z_d = _max_z(d_b, d_s) if d_s.shape[1] else 0.0
        z_o = _max_z(o_b, o_s) if o_s.shape[1] else 0.0
        assert max(z_r, z_d, z_o) < 5.0, f"T7 failed on {label}: z={(z_r, z_d, z_o)}"


# ---------------------------------------------------------------------------
# T9: Golden mode & public API invariants
# ---------------------------------------------------------------------------

def test_t9_golden_mode_inventory_invariants() -> None:
    assert len(golden_test.CORPUS) == 18
    assert len(stimside.__all__) == 38
    digests = json.loads(golden_test.DIGESTS_PATH.read_text(encoding="utf-8"))
    branch_circuits = [name for name, modes, _, _ in golden_test.CORPUS if "magic_branch" in modes]
    ds_circuits = [name for name, modes, _, _ in golden_test.CORPUS if "magic_ds" in modes]
    assert branch_circuits == ds_circuits
    assert len(branch_circuits) == 14
    for name in branch_circuits:
        assert "magic_branch" in digests[name]
        assert len(digests[name]["magic_branch"]) == 32


# ---------------------------------------------------------------------------
# T10: Determinism (warm vs cold vs 50-node cap) & switches / env var
# ---------------------------------------------------------------------------

def test_t10_determinism_warm_cold_small_cap_and_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    for label, circ, has_leak in (
        ("c06", _corpus_circuit("c06_magic_t_ccz_clifford")[0], False),
        ("xmem_t(3)", _xmem_t(3), False),
        ("c08", _corpus_circuit("c08_magic_with_leakage")[0], True),
    ):
        def _run_4_batches(cap: int) -> tuple[list[np.ndarray], list[np.ndarray], list[np.ndarray], list[list[float]], dict[str, Any]]:
            monkeypatch.setattr(sm, "_BRANCH_STORE_MAX_NODES", cap)
            op_h = LeakageUint8Magic() if has_leak else None
            sim = MagicsideSimulator(circ, op_handler=op_h, batch_size=32, seed=9001, _engine="branches")
            recs, dets, obs, masses = [], [], [], []
            for b in range(4):
                if b > 0:
                    sim.clear()
                sim.run()
                recs.append(sim.get_final_measurement_records())
                dets.append(sim.get_detector_flips())
                obs.append(sim.get_observable_flips())
                masses.append([sim.get_branch_mass(s) for s in range(32)])
            return recs, dets, obs, masses, sim._branch_counters()

        r_warm, d_warm, o_warm, m_warm, c_warm = _run_4_batches(300_000)
        r_cap50, d_cap50, o_cap50, m_cap50, c_cap50 = _run_4_batches(50)
        r_cold, d_cold, o_cold, m_cold, c_cold = _run_4_batches(0)

        assert c_warm["store_clears"] == 0, label
        assert c_cold["store_clears"] == 3, label
        if c_warm["store_nodes"] > 50:
            assert c_cap50["store_clears"] >= 1, label

        for b in range(4):
            assert np.array_equal(r_warm[b], r_cap50[b]), (label, b)
            assert np.array_equal(r_warm[b], r_cold[b]), (label, b)
            assert np.array_equal(d_warm[b], d_cap50[b]), (label, b)
            assert np.array_equal(d_warm[b], d_cold[b]), (label, b)
            assert np.array_equal(o_warm[b], o_cap50[b]), (label, b)
            assert np.array_equal(o_warm[b], o_cold[b]), (label, b)
            for s in range(32):
                assert abs(m_warm[b][s] - m_cap50[b][s]) < 1e-14
                assert abs(m_warm[b][s] - m_cold[b][s]) < 1e-14

    # Verify monkeypatching cap on branch_backend and branch_kernels also works.
    monkeypatch.setattr(sm, "_BRANCH_STORE_MAX_NODES", 300_000)
    monkeypatch.setattr(bb, "_BRANCH_STORE_MAX_NODES", 1)
    assert bb.effective_store_max_nodes(sm._BRANCH_STORE_MAX_NODES) == 1
    monkeypatch.setattr(bb, "_BRANCH_STORE_MAX_NODES", 300_000)
    monkeypatch.setattr(bk, "_BRANCH_STORE_MAX_NODES", 2)
    assert bb.effective_store_max_nodes(sm._BRANCH_STORE_MAX_NODES) == 2
    monkeypatch.setattr(bk, "_BRANCH_STORE_MAX_NODES", 300_000)

    # Verify _BRANCH_ENGINE monkeypatch & _engine override & invalid _engine ValueError.
    c06, _ = _corpus_circuit("c06_magic_t_ccz_clifford")
    monkeypatch.setattr(sm, "_BRANCH_ENGINE", True)
    sim_br = MagicsideSimulator(c06, batch_size=4, seed=7)
    assert sim_br._branch_batch is not None
    sim_tm = MagicsideSimulator(c06, batch_size=4, seed=7, _engine="terms")
    assert sim_tm._branch_batch is None
    with pytest.raises(ValueError, match="_engine"):
        MagicsideSimulator(c06, _engine="bogus")
    with pytest.raises(ValueError, match="_engine"):
        MagicsideSimulator(c06, _engine=123)  # type: ignore[arg-type]

    # Verify _compute_noiseless_magic_ref is invariant when _BRANCH_ENGINE=True.
    c08, _ = _corpus_circuit("c08_magic_with_leakage")
    sim_c08_br = MagicsideSimulator(c08, op_handler=LeakageUint8Magic(), batch_size=2, seed=5, _engine="branches")
    sim_c08_tm = MagicsideSimulator(c08, op_handler=LeakageUint8Magic(), batch_size=2, seed=5, _engine="terms")
    assert np.array_equal(sim_c08_br.get_reference_sample(), sim_c08_tm.get_reference_sample())

    # Subprocess checks for STIMSIDE_MAGICSIDE_ENGINE env var (branches, terms, invalid) + MagicsideSampler.
    src_dir = str(Path(__file__).resolve().parents[1])
    base_env = dict(os.environ)
    base_env["PYTHONDONTWRITEBYTECODE"] = "1"
    base_env["PYTHONPATH"] = src_dir

    for env_val, expect_branch in (("branches", True), ("terms", False), ("", False)):
        env = dict(base_env, STIMSIDE_MAGICSIDE_ENGINE=env_val)
        code = (
            "import sinter, stim; from stimside import simulator_magic as sm, MagicsideSampler; "
            f"assert sm._BRANCH_ENGINE is {expect_branch}; "
            "c = stim.Circuit('R 0\\nH 0\\nI[T] 0\\nH 0\\nX_ERROR(0.05) 0\\nM 0\\nDETECTOR rec[-1]\\nOBSERVABLE_INCLUDE(0) rec[-1]\\n'); "
            "s = sm.MagicsideSimulator(c, batch_size=4, seed=1); "
            f"assert (s._branch_batch is not None) is {expect_branch}; "
            "s.run(); "
            "comp = MagicsideSampler(batch_size=4, seed=1).compiled_sampler_for_task(sinter.Task(circuit=c)); "
            "stats = comp.sample(4); assert stats.shots == 4"
        )
        proc = subprocess.run([sys.executable, "-B", "-c", code], env=env, capture_output=True, text=True)
        assert proc.returncode == 0, f"env={env_val!r} stderr={proc.stderr}"

    env_bad = dict(base_env, STIMSIDE_MAGICSIDE_ENGINE="not_a_mode")
    proc_bad_import = subprocess.run(
        [sys.executable, "-B", "-c", "from stimside import FlipsideSimulator; import stimside.simulator_magic"],
        env=env_bad,
        capture_output=True,
        text=True,
    )
    assert proc_bad_import.returncode == 0, f"import failed on bad env: {proc_bad_import.stderr}"
    proc_bad_build = subprocess.run(
        [
            sys.executable, "-B", "-c",
            "import stim; from stimside import MagicsideSimulator; MagicsideSimulator(stim.Circuit('H 0\\nM 0\\n'))",
        ],
        env=env_bad,
        capture_output=True,
        text=True,
    )
    assert proc_bad_build.returncode != 0
    assert "ValueError" in proc_bad_build.stderr
    assert "STIMSIDE_MAGICSIDE_ENGINE" in proc_bad_build.stderr


# ---------------------------------------------------------------------------
# T12: Section 2.9 guards, budget, postselection, and state_vector bounds
# ---------------------------------------------------------------------------

def test_t12_section29_guards_budget_postselect_and_statevector_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    circ = stim.Circuit("R 0 1\nH 0 1\nI[T] 0 1\nCX 0 1\nH 0 1\nM 0 1\n")

    # Construction ValueError guards.
    with pytest.raises(ValueError, match="QUERY"):
        MagicsideSimulator(circ, backend="QUERY", _engine="branches")
    with pytest.raises(ValueError, match="SELECTOR"):
        MagicsideSimulator(circ, fault_mode="SELECTOR", _engine="branches")
    with pytest.raises(ValueError, match="fault_realizations"):
        MagicsideSimulator(circ, fault_realizations={"faults": {}}, _engine="branches")
    with pytest.raises(ValueError, match="fault_realizations"):
        MagicsideSimulator(circ, fault_realizations={}, _engine="branches")
    with pytest.raises(ValueError, match="sync_tableside_rng"):
        MagicsideSimulator(circ, sync_tableside_rng=True, _engine="branches")

    # clear() also enforces guards if _BRANCH_ENGINE flips after construction.
    sim_sync = MagicsideSimulator(circ, sync_tableside_rng=True)
    monkeypatch.setattr(sm, "_BRANCH_ENGINE", True)
    with pytest.raises(ValueError, match="sync_tableside_rng"):
        sim_sync.clear()
    monkeypatch.setattr(sm, "_BRANCH_ENGINE", False)

    # Method NotImplementedError guards.
    sim = MagicsideSimulator(circ, batch_size=4, seed=1, _engine="branches")
    with pytest.raises(NotImplementedError):
        sim.interactive_do(stim.Circuit("H 0"))
    with pytest.raises(NotImplementedError):
        sim.finish_interactive_run()
    sim.run()
    with pytest.raises(NotImplementedError):
        sim.get_qfe_expansion(0)
    with pytest.raises(NotImplementedError):
        sim.get_state_expansions()

    # Term-mode private branch getters raise RuntimeError.
    sim_t = MagicsideSimulator(circ, batch_size=2, seed=1, _engine="terms")
    with pytest.raises(RuntimeError):
        sim_t._get_branch_state(0)
    with pytest.raises(RuntimeError):
        sim_t._branch_counters()
    with pytest.raises(RuntimeError):
        sim_t._branch_peak_per_shot()

    # Budget exceeded -> QueryBudgetExceededError (and fallback/unlimited succeeds).
    deep_magic = _random_t_cx(n=8, layers=10, p_t=0.4, seed=13, p_noise=0.0)
    sim_bud = MagicsideSimulator(
        deep_magic, batch_size=4, seed=1, max_components=2, on_budget_exceeded="raise", _engine="branches"
    )
    with pytest.raises(QueryBudgetExceededError):
        sim_bud.run()

    sim_fb = MagicsideSimulator(
        deep_magic, batch_size=4, seed=1, max_components=2, on_budget_exceeded="fallback", _engine="branches"
    )
    sim_fb.run()
    assert sim_fb.get_final_measurement_records().shape == (4, 8)

    # ImpossiblePostselectionError on postselect_z_batch without mutating state.
    sim_ps = MagicsideSimulator(stim.Circuit("R 0 1\nX 1\n"), batch_size=3, seed=1, _engine="branches")
    sim_ps.run()
    node_before = sim_ps._branch_batch.node.copy()  # type: ignore[union-attr]
    lm_before = sim_ps._branch_batch.log_mass.copy()  # type: ignore[union-attr]
    with pytest.raises(ImpossiblePostselectionError):
        sim_ps.postselect_z_batch(
            0,
            np.array([True, True, False], dtype=np.bool_),
            np.array([0, 1, 0], dtype=np.uint8),  # shot 1 wants Z_0 = 1 on |0>, impossible!
        )
    assert np.array_equal(sim_ps._branch_batch.node, node_before)  # type: ignore[union-attr]
    assert np.array_equal(sim_ps._branch_batch.log_mass, lm_before)  # type: ignore[union-attr]

    # state_vector bounds: n == 0, n > 26, endian validation, shot index bounds.
    sim_0 = MagicsideSimulator(stim.Circuit(), batch_size=2, seed=1, _engine="branches")
    sim_0.run()
    sv0 = sim_0.state_vector(0)
    assert sv0.shape == (1,) and abs(sv0[0] - 1.0) < 1e-14
    assert np.array_equal(sim_0.state_vector(-1), sv0)
    with pytest.raises(IndexError):
        sim_0.state_vector(2)
    with pytest.raises(ValueError, match="endian"):
        sim_0.state_vector(0, endian="middle")  # type: ignore[arg-type]

    sim_27 = MagicsideSimulator(stim.Circuit("H 26\nM 26\n"), batch_size=1, seed=1, _engine="branches")
    sim_27.run()
    with pytest.raises(ValueError, match="26"):
        sim_27.state_vector(0)


# ---------------------------------------------------------------------------
# T13: copy.copy, shared store cap replacement, sole-owner clear, threads
# ---------------------------------------------------------------------------

def test_t13_copy_clear_shared_store_and_multithreaded_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    circ = _xmem_t(3)
    sim1 = MagicsideSimulator(circ, batch_size=16, seed=42, _engine="branches")
    sim1.run()
    sim2 = copy.copy(sim1)
    assert sim2._branch_store is sim1._branch_store
    assert sim2._branch_batch is not sim1._branch_batch
    assert sim1._branch_store is not None and sim1._branch_store.owner_count() == 2

    # Save sim1 post-run branch state & state_vector before sim2 triggers a cap overflow!
    c06, _ = _corpus_circuit("c06_magic_t_ccz_clifford")
    s_a = MagicsideSimulator(c06, batch_size=16, seed=77, _engine="branches")
    s_a.run()
    sv_a_before = [s_a.state_vector(i) for i in range(4)]
    st_a_before = s_a._get_branch_state(0)
    s_b = copy.copy(s_a)
    assert s_b._branch_store is s_a._branch_store
    shared_old = s_a._branch_store
    assert shared_old is not None and shared_old.native.node_count > 5

    # Lower cap to 1 so s_b.clear() sees shared store above cap -> must replace s_b's store,
    # keeping s_a's store intact so s_a's post-run node IDs NEVER dangle!
    monkeypatch.setattr(sm, "_BRANCH_STORE_MAX_NODES", 1)
    s_b.clear()
    assert s_b._branch_store is not shared_old
    assert s_a._branch_store is shared_old
    assert s_b._branch_counters()["store_clears"] >= 1
    for i in range(4):
        assert float(np.linalg.norm(s_a.state_vector(i) - sv_a_before[i])) < 1e-14
    st_a_after = s_a._get_branch_state(0)
    assert st_a_after.node_id == st_a_before.node_id

    # Now s_a is sole owner of shared_old -> s_a.clear() clears IN-PLACE!
    assert shared_old.owner_count() == 1
    s_a.clear()
    assert s_a._branch_store is shared_old
    assert shared_old.native.node_count == 1
    assert s_a._branch_counters()["store_clears"] >= 1
    monkeypatch.setattr(sm, "_BRANCH_STORE_MAX_NODES", 300_000)

    # Multi-threaded concurrent run() on copies sharing one _SharedBranchStore matches single-thread.
    base_sim = MagicsideSimulator(circ, batch_size=32, seed=555, _engine="branches")
    copies = [copy.copy(base_sim) for _ in range(4)]
    for i, sc in enumerate(copies):
        sc.seed = 600 + i
        sc.clear()

    def _run_one(sc: MagicsideSimulator) -> np.ndarray:
        sc.run()
        return sc.get_final_measurement_records()

    with ThreadPoolExecutor(max_workers=4) as ex:
        mt_recs = list(ex.map(_run_one, copies))

    for i in range(4):
        ref = MagicsideSimulator(circ, batch_size=32, seed=600 + i, _engine="branches")
        ref.run()
        assert np.array_equal(mt_recs[i], ref.get_final_measurement_records())

    # Repeated clear() across 5 batches with LeakageUint8Magic.
    c08, _ = _corpus_circuit("c08_magic_with_leakage")
    sim_l = MagicsideSimulator(c08, op_handler=LeakageUint8Magic(), batch_size=16, seed=88, _engine="branches")
    for b in range(5):
        if b > 0:
            sim_l.clear()
        sim_l.run()
    assert sim_l._batches_completed == 5
    cnt_l = sim_l._branch_counters()
    assert sum(cnt_l["branches_hist"].values()) == 5 * 16


# ---------------------------------------------------------------------------
# Section 7 counters, _get_branch_state, multi-word n = 70 / n = 130, leak check
# ---------------------------------------------------------------------------

def test_section7_counters_branch_state_multiword_and_no_leaks() -> None:
    c08, _ = _corpus_circuit("c08_magic_with_leakage")
    sim = MagicsideSimulator(c08, op_handler=LeakageUint8Magic(), batch_size=32, seed=314, _engine="branches")
    for b in range(2):
        if b > 0:
            sim.clear()
        sim.run()

    cnt = sim._branch_counters()
    expected_keys = {
        "store_nodes",
        "store_bytes_estimate",
        "store_clears",
        "transitions_new",
        "transitions_hit",
        "resolve_calls",
        "splits",
        "subcache_hits",
        "subcache_misses",
        "meas_definite",
        "meas_absorbed",
        "meas_forked",
        "branches_hist",
        "faults_realized",
        "engine_used",
        "probe",
        "switched_batches",
        "parked_shots",
    }
    assert set(cnt.keys()) == expected_keys
    assert set(cnt["transitions_new"].keys()) == set(bk.MBR_KIND_NAMES)
    assert set(cnt["transitions_hit"].keys()) == set(bk.MBR_KIND_NAMES)
    assert set(cnt["faults_realized"].keys()) == {"pauli_faults", "skipped_gates", "skipped_cczs", "shots_with_fault"}
    assert cnt["store_nodes"] >= 1
    assert cnt["store_bytes_estimate"] > 0
    assert sum(cnt["branches_hist"].values()) == 2 * 32
    assert cnt["faults_realized"]["skipped_gates"] > 0
    assert cnt["faults_realized"]["skipped_cczs"] > 0

    peaks = sim._branch_peak_per_shot()
    assert peaks.dtype == np.int16 and peaks.shape == (32,)
    assert int(peaks.min()) >= 1

    # Inspect _get_branch_state snapshot and confirm zero BranchState leaks.
    snap = sim._get_branch_state(0)
    assert isinstance(snap, bb.BranchStateSnapshot)
    assert snap.n_branches == len(snap.branches)
    assert snap.peak == int(peaks[0])
    for w, comp in snap.branches:
        assert isinstance(w, complex)
        assert isinstance(comp, PhaseQFEComponent)
    assert bk.BranchState.live_states() == 0

    # Multi-word n = 70 and n = 130 straddling 64-bit word boundaries (words 0, 1, 2).
    for nq, qs in ((70, (0, 63, 64, 69)), (130, (0, 63, 64, 129))):
        q0, q1, q2, q3 = qs
        mw_circ = stim.Circuit(
            f"""
            R {q0} {q1} {q2} {q3}
            H {q0} {q1} {q2} {q3}
            CX {q0} {q2} {q1} {q3}
            SPP X{q0}*Z{q2} !Y{q1}*X{q3}
            I[T] {q0} {q3}
            I[CLIFFORD_FAULT: (0.25, CX)] {q1} {q2}
            I[CCZ] {q0} {q1} {q3}
            DEPOLARIZE2(0.05) {q0} {q2} {q1} {q3}
            MPP X{q0}*X{q2} Z{q1}*Z{q3}
            MR {q0} {q2}
            H {q1} {q3}
            M {q0} {q1} {q2} {q3}
            """
        )
        _replay_and_verify(mw_circ, batch_size=8, seed=nq, check_statevector=False)

    # Verify POST on an ABSORBED state with inner_m == 1 (via X frame flip + desired=0)
    # and all-False skip masks on Clifford, SPP, and CCZ.
    sim_abs = MagicsideSimulator(stim.Circuit("R 0 1 2\nH 0 1 2\n"), batch_size=2, seed=1, _engine="branches")
    sim_abs.run()
    assert sim_abs._branch_batch is not None
    # Flip shot 1's X frame so Z_0 anticommutes with F_1 (s_bit=1); desired=0 -> inner_m=1 on ABSORBED!
    sim_abs.apply_pauli("X", np.array([[False, True], [False, False], [False, False]], dtype=np.bool_))
    sim_abs.postselect_z_batch(
        0,
        np.array([True, True], dtype=np.bool_),
        np.array([0, 0], dtype=np.uint8),
        pauli="Z",
    )
    for s in (0, 1):
        assert abs(sim_abs.get_branch_mass(s) - 0.5) < 1e-13
        # Qubit 0 must be in |0> (p1 == 0.0).
        assert sim_abs.peek_pauli_born_batch([0], "Z")[0, s] < 1e-13
    # All-False skip masks on 2Q unitary, SPP, and CCZ leave physical state unchanged.
    sv_pre = [sim_abs.state_vector(s) for s in (0, 1)]
    all_false = np.zeros((1, 2), dtype=np.bool_)
    sim_abs.do_conditional_clifford(stim.CircuitInstruction("CX", [0, 1]), all_false)
    sim_abs.do_conditional_clifford(
        stim.CircuitInstruction("SPP", [stim.target_x(0), stim.target_combiner(), stim.target_z(1)]),
        all_false,
    )
    sim_abs.do_conditional_magic(stim.CircuitInstruction("I", [0, 1, 2], tag="CCZ"), [0, 1, 2], all_false)
    for s in (0, 1):
        assert _phase_aligned_diff(sim_abs.state_vector(s), sv_pre[s]) < 1e-13
    c_abs = sim_abs._branch_counters()
    assert c_abs["meas_absorbed"] >= 1
    assert c_abs["transitions_new"]["POST"] >= 1
    assert c_abs["transitions_new"]["PEEK"] >= 1
    assert c_abs["transitions_new"]["SKIP"] >= 2

    # Release all local simulator references and assert zero native handle leaks.
    del sim, snap, sim_abs
    gc.collect()
    assert bk.BranchStore.live_stores() == 0
    assert bk.BranchState.live_states() == 0


def test_mpp_repeated_qubit_neg_sign_replay() -> None:
    """Regression test: MPP repeated-qubit neg=True stays separate from `!` inv in replay & cache."""
    cases = [
        "H 0\nI[T] 0\nMPP X0*Z0*X0",
        "H 0\nI[T] 0\nMPP(0.25) X0*Z0*X0",
        "H 0\nI[T] 0\nMPP X0*Z0*X0*Z0",
        "H 0\nI[T] 0\nMPP !X0*Z0*X0",
        "H 0\nI[T] 0\nMPP(0.25) !X0*Z0*X0*Z0",
        "H 0\nI[T] 0\nMPP Z0 X0*Z0*X0",
        "H 0\nI[T] 0\nMPP X0*Z0*X0 Z0",
    ]
    for idx, c_str in enumerate(cases):
        circ = stim.Circuit(c_str)
        ms, mm, msv = _replay_and_verify(circ, batch_size=12, seed=42 + idx, check_statevector=True)
        assert ms < 1e-12, f"{c_str!r}: max_step_prob_diff={ms}"
        assert mm < 1e-12, f"{c_str!r}: max_mass_diff={mm}"
        assert msv < 1e-12, f"{c_str!r}: max_sv_diff={msv}"

    # Verify event key distinguishes +Z0 vs -Z0 (X0*Z0*X0) on the same frame_id.
    sim_pair = MagicsideSimulator(
        stim.Circuit("H 0\nI[T] 0\nMPP Z0 X0*Z0*X0"), batch_size=16, seed=99, _engine="branches"
    )
    sim_pair.run()
    recs = sim_pair.get_final_measurement_records()
    assert np.all(recs[:, 0] ^ recs[:, 1])

    del sim_pair
    gc.collect()
    assert bk.BranchStore.live_stores() == 0
    assert bk.BranchState.live_states() == 0


def test_branch_engine_toggle_true_to_false_clear_and_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test: toggling _BRANCH_ENGINE True -> False before clear() resets all _branch_* state."""
    monkeypatch.setattr(sm, "_BRANCH_ENGINE", True)
    sim = MagicsideSimulator(stim.Circuit("H 0\nI[T] 0\nM 0"), batch_size=4, seed=7)
    sim.run()
    assert sim._branch_batch is not None
    assert sim._branch_store is not None
    assert sim._branch_counters()["store_nodes"] >= 1

    monkeypatch.setattr(sm, "_BRANCH_ENGINE", False)
    sim.clear()
    gc.collect()

    branch_attrs = (
        "_branch_batch",
        "_branch_store",
        "_branch_store_token",
        "_branch_retired_counters",
        "_branch_shot_hist",
        "_branch_faults_realized",
    )
    for attr in branch_attrs:
        assert getattr(sim, attr) is None, f"{attr} not reset to None"
    assert bk.BranchStore.live_stores() == 0

    for method in ("_get_branch_state", "_branch_peak_per_shot", "_branch_counters"):
        with pytest.raises(RuntimeError):
            getattr(sim, method)()

    sim.run()
    sim_copy = copy.copy(sim)
    for attr in branch_attrs:
        assert getattr(sim, attr) is None
        assert getattr(sim_copy, attr) is None

    sim.clear()
    sim_copy.clear()
    sim.run()
    sim_copy.run()
    assert sim.get_final_measurement_records().shape == (4, 1)
    assert sim_copy.get_final_measurement_records().shape == (4, 1)
    assert bk.BranchStore.live_stores() == 0
    assert bk.BranchState.live_states() == 0


def test_branch_engine_toggle_false_to_true_copy_and_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test: _BRANCH_ENGINE False -> True -> copy.copy() -> False never aliases _live_store."""
    monkeypatch.setattr(sm, "_BRANCH_ENGINE", False)
    circ = stim.Circuit("H 0 1\nI[T] 0\nCX 0 1\nI[T] 1\nM 0 1")
    s1 = MagicsideSimulator(circ, batch_size=8, seed=111)
    s1.run()

    monkeypatch.setattr(sm, "_BRANCH_ENGINE", True)
    s1.clear()
    assert "_live_store" not in s1.__dict__
    s1.run()

    s2 = copy.copy(s1)
    assert "_live_store" not in s2.__dict__

    monkeypatch.setattr(sm, "_BRANCH_ENGINE", False)
    s1.seed, s2.seed = 111, 222
    s1.clear()
    s2.clear()
    assert s1._live_exps is not s2._live_exps

    s1.run()
    sv_before = [s1.state_vector(i).copy() for i in range(8)]
    s2.run()
    sv_after = [s1.state_vector(i).copy() for i in range(8)]
    assert max(float(np.linalg.norm(a - b)) for a, b in zip(sv_before, sv_after)) == 0.0

    del s1, s2
    gc.collect()
    assert bk.BranchStore.live_stores() == 0
    assert bk.BranchState.live_states() == 0


def test_wp6_sparse_pauli_and_correlated_noise_parity_and_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WP6: Verify sparse vs dense Pauli/correlated noise parity (distinct & repeated targets, masked/unmasked, exact pauli_faults, run_direct replay, F5 determinism)."""
    # 1. Distinct-target circuit exercising every branch-mode sparse noise fast path
    distinct_circ = stim.Circuit(
        """
        R 0 1 2 3 4 5
        H 0 1 2 3 4 5
        I[T] 0 1 2
        CX 0 1 2 3 4 5
        X_ERROR(0.15) 0 1 2 3 4 5
        Y_ERROR(0.12) 0 2 4
        Z_ERROR(0.18) 1 3 5
        DEPOLARIZE1(0.20) 0 1 2 3 4 5
        DEPOLARIZE2(0.25) 0 1 2 3 4 5
        PAULI_CHANNEL_1(0.0, 0.0, 0.20) 0 1 2 3
        PAULI_CHANNEL_2(0.05,0,0,0, 0.05,0,0,0, 0,0,0,0.05, 0,0,0.05) 0 1 2 3
        E(0.00001) X0 Y1 Z2
        ELSE_CORRELATED_ERROR(0.25) Z0 X2 Y3
        ELSE_CORRELATED_ERROR(0.30) Y1 Z4 X5
        E(0.0) X0
        ELSE_CORRELATED_ERROR(0.10) X3 Z4
        I[CCZ] 0 1 2
        I[T_DAG] 3 4 5
        H 0 2 4
        M 0 1 2 3 4 5
        """
    )
    # 2. Repeated-target circuit exercising the fallback dense path cleanly
    repeated_circ = stim.Circuit(
        """
        R 0 1 2 3
        H 0 1 2 3
        I[T] 0 1
        CX 0 1 2 3
        X_ERROR(0.30) 0 1 0 2
        Y_ERROR(0.25) 1 1 3
        Z_ERROR(0.20) 2 0 2
        DEPOLARIZE1(0.35) 0 1 0 2
        DEPOLARIZE2(0.35) 0 1 1 2 0 3
        E(0.40) X0 Z1 Y0
        ELSE_CORRELATED_ERROR(0.40) X1 X1 Z2
        I[CCZ] 0 1 2
        H 0 1
        M 0 1 2 3
        """
    )

    for label, circ in (("distinct", distinct_circ), ("repeated", repeated_circ)):
        # Untraced (uses sparse fast path for distinct targets) vs traced (uses dense path) with identical seed
        sim_sparse = MagicsideSimulator(circ, batch_size=64, seed=202606, _engine="branches")
        sim_sparse.run()

        sim_traced = MagicsideSimulator(circ, batch_size=64, seed=202606, _engine="branches")
        sim_traced._enable_branch_trace(True)
        sim_traced.run()

        assert np.array_equal(
            sim_sparse.get_final_measurement_records(),
            sim_traced.get_final_measurement_records(),
        ), label
        assert sim_sparse._branch_counters()["faults_realized"] == sim_traced._branch_counters()["faults_realized"], label
        assert sim_sparse._branch_counters()["faults_realized"]["pauli_faults"] > 0, label
        assert sim_sparse._branch_batch is not None and sim_traced._branch_batch is not None
        assert np.array_equal(sim_sparse._branch_batch.fx, sim_traced._branch_batch.fx), label
        assert np.array_equal(sim_sparse._branch_batch.fz, sim_traced._branch_batch.fz), label
        assert np.array_equal(sim_sparse._branch_batch.node, sim_traced._branch_batch.node), label
        for s in range(8):
            assert _phase_aligned_diff(sim_sparse.state_vector(s), sim_traced.state_vector(s)) < 1e-12, (label, s)

        # Exact run_direct forced-trajectory replay parity
        _replay_and_verify(circ, batch_size=12, seed=4242, check_statevector=True)

        # F5 warm vs cold vs cap=50 bit-identical determinism
        runs = {}
        for cap in (300_000, 50, 0):
            monkeypatch.setattr(sm, "_BRANCH_STORE_MAX_NODES", cap)
            sim_d = MagicsideSimulator(circ, batch_size=32, seed=8888, _engine="branches")
            recs = []
            for b in range(3):
                if b > 0:
                    sim_d.clear()
                sim_d.run()
                recs.append(sim_d.get_final_measurement_records())
            runs[cap] = (recs, sim_d._branch_counters()["faults_realized"])
        for b in range(3):
            assert np.array_equal(runs[300_000][0][b], runs[50][0][b]), (label, b)
            assert np.array_equal(runs[300_000][0][b], runs[0][0][b]), (label, b)
        assert runs[300_000][1] == runs[50][1] == runs[0][1]

    # 3. Masked do_conditional_pauli_noise (condition_met_mask != None): sparse untraced == dense traced
    monkeypatch.setattr(sm, "_BRANCH_STORE_MAX_NODES", 300_000)
    base_c = stim.Circuit("R 0 1 2 3\nH 0 1 2 3\nI[T] 0 1\nCX 0 1 2 3")
    rng = np.random.default_rng(7777)
    ops_and_masks = [
        (stim.CircuitInstruction("X_ERROR", [0, 1, 2, 3], [0.4]), rng.random((4, 32)) < 0.6),
        (stim.CircuitInstruction("Y_ERROR", [0, 2], [0.35]), rng.random((2, 32)) < 0.5),
        (stim.CircuitInstruction("DEPOLARIZE1", [0, 1, 2, 3], [0.45]), rng.random((4, 32)) < 0.7),
        (stim.CircuitInstruction("DEPOLARIZE2", [0, 1, 2, 3], [0.50]), rng.random((2, 32)) < 0.6),
        (stim.CircuitInstruction("DEPOLARIZE1", [0, 1, 0], [0.45]), rng.random((3, 32)) < 0.7),  # repeated!
        (stim.CircuitInstruction("CORRELATED_ERROR", [stim.target_x(0), stim.target_z(2)], [0.5]), rng.random((2, 32)) < 0.6),
        (stim.CircuitInstruction("ELSE_CORRELATED_ERROR", [stim.target_y(1), stim.target_x(3)], [0.5]), rng.random((2, 32)) < 0.6),
    ]
    sim_m_sp = MagicsideSimulator(base_c, batch_size=32, seed=5555, _engine="branches")
    sim_m_tr = MagicsideSimulator(base_c, batch_size=32, seed=5555, _engine="branches")
    sim_m_tr._enable_branch_trace(True)
    sim_m_sp.run()
    sim_m_tr.run()
    for inst, mask in ops_and_masks:
        sim_m_sp.do_conditional_pauli_noise(inst, condition_met_mask=mask)
        sim_m_tr.do_conditional_pauli_noise(inst, condition_met_mask=mask)
    assert sim_m_sp._branch_batch is not None and sim_m_tr._branch_batch is not None
    assert np.array_equal(sim_m_sp._branch_batch.fx, sim_m_tr._branch_batch.fx)
    assert np.array_equal(sim_m_sp._branch_batch.fz, sim_m_tr._branch_batch.fz)
    assert sim_m_sp._branch_batch.faults_realized == sim_m_tr._branch_batch.faults_realized
    assert sim_m_sp._branch_batch.faults_realized["pauli_faults"] > 0

    # Also verify masked Pauli noise during full run() with LeakageUint8Magic (updates _branch_counters)
    leak_noise_c = stim.Circuit(
        """
        R 0 1 2 3
        H 0 1 2 3
        I[LEAKAGE_TRANSITION_1: (0.25, U-->2)] 0 1 2 3
        DEPOLARIZE1(0.30) 0 1 2 3
        DEPOLARIZE2(0.30) 0 1 2 3
        X_ERROR(0.25) 0 1 2 3
        E(0.30) X0 Z1 Y2
        ELSE_CORRELATED_ERROR(0.30) Z1 X3
        I[CCZ] 0 1 2
        M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0 1 2 3
        """
    )
    sim_l_sp = MagicsideSimulator(leak_noise_c, op_handler=LeakageUint8Magic(), batch_size=64, seed=6060, _engine="branches")
    sim_l_tr = MagicsideSimulator(leak_noise_c, op_handler=LeakageUint8Magic(), batch_size=64, seed=6060, _engine="branches")
    sim_l_tr._enable_branch_trace(True)
    sim_l_sp.run()
    sim_l_tr.run()
    assert np.array_equal(sim_l_sp.get_final_measurement_records(), sim_l_tr.get_final_measurement_records())
    assert sim_l_sp._branch_counters()["faults_realized"] == sim_l_tr._branch_counters()["faults_realized"]
    assert sim_l_sp._branch_counters()["faults_realized"]["pauli_faults"] > 0

    del sim_sparse, sim_traced, sim_d, sim_m_sp, sim_m_tr, sim_l_sp, sim_l_tr
    gc.collect()
    assert bk.BranchStore.live_stores() == 0
    assert bk.BranchState.live_states() == 0


# ---------------------------------------------------------------------------
# IP1 Tests: V1 (bounded split search on CCZ k=5..10), V2 (probe/limits), V3 (cap lowering)
# ---------------------------------------------------------------------------

def test_v1_disjoint_ccz_k5_to_k10_bounded_search() -> None:
    """V1: First batch of k=5..10 disjoint CCZ followed by a measurement finishes quickly with 2^k branches."""
    under_san = "sanitize" in os.environ.get("CXX", "") or bool(os.environ.get("ASAN_OPTIONS"))
    time_bound = 30.0 if under_san else 5.0
    for k in range(5, 11):
        lines = [f"H {q}" for q in range(3 * k)]
        lines += [f"I[CCZ] {3 * i} {3 * i + 1} {3 * i + 2}" for i in range(k)]
        lines.append("MX 0")
        circ = stim.Circuit("\n".join(lines))
        t0 = time.perf_counter()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            sim = MagicsideSimulator(
                circ, batch_size=1, seed=42, max_components=4096, _engine="branches"
            )
            sim.run()
        dt = time.perf_counter() - t0
        eng_warns = [w for w in caught if issubclass(w.category, sm.MagicsideEngineWarning)]
        assert not eng_warns, f"k={k} unexpectedly tripped probe: {eng_warns}"
        assert dt < time_bound, f"k={k} took {dt:.3f}s (bound={time_bound:.1f}s)"
        assert int(sim._branch_peak_per_shot().max()) == (1 << k)
        cnt = sim._branch_counters()
        assert cnt["engine_used"] == "branches"
        assert isinstance(cnt["probe"], dict) and cnt["probe"]["tripped"] is False


def test_v2_probe_limits_warning_terms_switch_and_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    """V2: Random T+CX trips probe -> one warning + term-engine exact match; showcase passes; raise mode raises."""
    # 1. Default settings on 10- and 12-qubit random T+CX: one warning, switches self & copies, equals terms.
    for n in (10, 12):
        circ = _random_t_cx(n=n, layers=12, p_t=0.25, seed=7, p_noise=0.002)
        t0 = time.perf_counter()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            sim_b = MagicsideSimulator(circ, batch_size=64, seed=77, _engine="branches")
            sim_b.run()
            rec_b1 = sim_b.get_final_measurement_records()
            sim_copy = copy.copy(sim_b)
            sim_b.clear()
            sim_b.run()
            rec_b2 = sim_b.get_final_measurement_records()
            sim_copy.clear()
            sim_copy.run()
            rec_c2 = sim_copy.get_final_measurement_records()
        dt = time.perf_counter() - t0
        assert dt < 10.0, f"rand_n{n} took {dt:.3f}s"
        eng_warns = [w for w in caught if issubclass(w.category, sm.MagicsideEngineWarning)]
        assert len(eng_warns) == 1, f"expected 1 warning for rand_n{n}, got {len(eng_warns)}"
        wmsg = str(eng_warns[0].message)
        assert "instruction" in wmsg and "max_components=256" in wmsg and '_engine="terms"' in wmsg

        cnt = sim_b._branch_counters()
        assert cnt["engine_used"] == "terms"
        assert isinstance(cnt["probe"], dict) and cnt["probe"]["tripped"] is True
        assert cnt["probe"]["limit"] == "max_components"
        assert cnt["probe"]["limit_value"] == 256
        assert cnt["probe"]["observed"] > 256
        pk = sim_b._branch_peak_per_shot()
        assert pk.dtype == np.int16 and pk.shape == (64,)
        assert sim_copy._branch_counters()["engine_used"] == "terms"

        sim_t = MagicsideSimulator(circ, batch_size=64, seed=77, _engine="terms")
        sim_t.run()
        rec_t1 = sim_t.get_final_measurement_records()
        sim_t.clear()
        sim_t.run()
        rec_t2 = sim_t.get_final_measurement_records()
        assert np.array_equal(rec_b1, rec_t1)
        assert np.array_equal(rec_b2, rec_t2)
        assert np.array_equal(rec_c2, rec_t2)

    # 2. Work-limit probe trip switches to terms with limit="work" and exact term match.
    circ_w = _random_t_cx(n=6, layers=10, p_t=0.3, seed=9, p_noise=0.002)
    monkeypatch.setattr(sm, "_DEFAULT_PROBE_WORK_LIMIT", 50)
    with warnings.catch_warnings(record=True) as caught_w:
        warnings.simplefilter("always")
        sim_w = MagicsideSimulator(circ_w, batch_size=32, seed=88, max_components=4096, _engine="branches")
        sim_w.run()
        rec_wb = sim_w.get_final_measurement_records()
    monkeypatch.setattr(sm, "_DEFAULT_PROBE_WORK_LIMIT", 1_500_000)
    w_warns = [w for w in caught_w if issubclass(w.category, sm.MagicsideEngineWarning)]
    assert len(w_warns) == 1
    assert "work_limit=50" in str(w_warns[0].message)
    cnt_w = sim_w._branch_counters()
    assert cnt_w["engine_used"] == "terms"
    assert cnt_w["probe"]["tripped"] is True and cnt_w["probe"]["limit"] == "work"
    sim_wt = MagicsideSimulator(circ_w, batch_size=32, seed=88, _engine="terms")
    sim_wt.run()
    assert np.array_equal(rec_wb, sim_wt.get_final_measurement_records())

    # 3. Showcase-style circuits pass probe; delivered batches are bit-identical to _probe=False (seeded & unseeded).
    for label, circ_s, use_leak in (
        ("xmem_k6", _xmem_t(6), False),
        ("c08_leak", _corpus_circuit("c08_magic_with_leakage")[0], True),
    ):
        op1 = LeakageUint8Magic() if use_leak else None
        op2 = LeakageUint8Magic() if use_leak else None
        with warnings.catch_warnings(record=True) as caught_s:
            warnings.simplefilter("always")
            s_p = MagicsideSimulator(circ_s, op_handler=op1, batch_size=32, seed=42, _engine="branches", _probe=True)
            s_p.run()
            r1_p = s_p.get_final_measurement_records()
            s_p.clear()
            s_p.run()
            r2_p = s_p.get_final_measurement_records()
        assert not [w for w in caught_s if issubclass(w.category, sm.MagicsideEngineWarning)], label
        assert s_p._branch_counters()["engine_used"] == "branches"
        assert s_p._branch_counters()["probe"]["tripped"] is False

        s_np = MagicsideSimulator(circ_s, op_handler=op2, batch_size=32, seed=42, _engine="branches", _probe=False)
        assert s_np._branch_counters()["probe"] is None
        s_np.run()
        r1_np = s_np.get_final_measurement_records()
        s_np.clear()
        s_np.run()
        r2_np = s_np.get_final_measurement_records()
        assert np.array_equal(r1_p, r1_np), label
        assert np.array_equal(r2_p, r2_np), label

    # Unseeded simulator preserves caller RNG state across probe.
    c_u = _xmem_t(4)
    s_u1 = MagicsideSimulator(c_u, batch_size=16, seed=None, _engine="branches", _probe=True)
    s_u2 = MagicsideSimulator(c_u, batch_size=16, seed=None, _engine="branches", _probe=False)
    shared_state = copy.deepcopy(s_u1.np_rng.bit_generator.state)
    s_u2.np_rng.bit_generator.state = shared_state
    s_u1.run()
    s_u2.run()
    assert np.array_equal(s_u1.get_final_measurement_records(), s_u2.get_final_measurement_records())

    # 4. on_budget_exceeded="raise" and explicit query_budget raise QueryBudgetExceededError instead of switching.
    circ_hard = _random_t_cx(n=10, layers=12, p_t=0.25, seed=7, p_noise=0.002)
    sim_r1 = MagicsideSimulator(circ_hard, batch_size=16, seed=5, on_budget_exceeded="raise", _engine="branches")
    with pytest.raises(QueryBudgetExceededError):
        sim_r1.run()
    assert sim_r1._branch_counters()["engine_used"] == "branches"
    assert sim_r1._branch_counters()["probe"]["tripped"] is True

    sim_r2 = MagicsideSimulator(
        circ_hard, batch_size=16, seed=5, query_budget=QueryBudget(max_terms=64), _engine="branches"
    )
    with pytest.raises(QueryBudgetExceededError):
        sim_r2.run()
    assert sim_r2._branch_counters()["engine_used"] == "branches"


def test_v3_lowering_cap_on_warm_store_matches_cold_store() -> None:
    """V3: Lowering max_components on a warm store enforces the cap identically to a cold store."""
    circ = stim.Circuit(
        """
        R 0 1 2 3 4 5
        H 0 1 2 3 4 5
        I[CCZ] 0 1 2 3 4 5
        MX 0 3
        """
    )
    # 2 disjoint CCZ -> 4 branches. Warm at cap=64, then lower cap to 2.
    sim = MagicsideSimulator(
        circ, batch_size=8, seed=19, max_components=64, on_budget_exceeded="raise", _engine="branches", _probe=False
    )
    sim.run()
    assert int(sim._branch_peak_per_shot().max()) == 4

    # Shared copy keeps its warm store unaffected when the other lowers cap.
    sim_keep = copy.copy(sim)
    sim.max_components = 2
    sim.clear()
    assert sim._branch_store is not sim_keep._branch_store
    with pytest.raises(QueryBudgetExceededError):
        sim.run()
    sim_keep.clear()
    sim_keep.run()
    assert int(sim_keep._branch_peak_per_shot().max()) == 4

    # Sole owner lowering cap also clears store and raises identically to a cold store.
    sim_keep.max_components = 2
    sim_keep.clear()
    with pytest.raises(QueryBudgetExceededError):
        sim_keep.run()

    sim_cold = MagicsideSimulator(
        circ, batch_size=8, seed=19, max_components=2, on_budget_exceeded="raise", _engine="branches", _probe=False
    )
    with pytest.raises(QueryBudgetExceededError):
        sim_cold.run()

    # Direct C++ BranchStore cache hits (batch_step_rotations, batch_step_meas, batch_step_peek) also enforce lowered cap.
    with bk.BranchStore(6, max_components=64) as store:
        gx_ccz = np.array([[1], [2], [4]], dtype=np.uint64)
        gz_ccz = np.zeros((3, 1), dtype=np.uint64)
        x_ccz = np.array([[1], [2], [4], [3], [5], [6], [7]], dtype=np.uint64)
        z_ccz = np.zeros((7, 1), dtype=np.uint64)
        k_ccz = np.zeros(7, dtype=np.uint8)
        e_ccz = np.array([1, 1, 1, 7, 7, 7, 1], dtype=np.uint8)
        fm_ccz = np.array([1, 2, 4, 3, 5, 6, 7], dtype=np.uint32)
        fx1 = np.zeros((1, 1), dtype=np.uint64)
        fz1 = np.zeros((1, 1), dtype=np.uint64)
        nd = np.zeros(1, dtype=np.int64)
        pk = np.ones(1, dtype=np.int16)
        store.batch_step_rotations(1, bk.MBR_KIND_CCZ, gx_ccz, gz_ccz, x_ccz, z_ccz, k_ccz, e_ccz, fm_ccz, fx1, fz1, nd, pk)
        store.batch_step_rotations(2, bk.MBR_KIND_CCZ, gx_ccz << 3, gz_ccz, x_ccz << 3, z_ccz, k_ccz, e_ccz, fm_ccz, fx1, fz1, nd, pk)
        n2 = int(nd[0])
        # Z_0 anticommutes with pending X-type CCZ rotations -> resolves to 4 branches!
        mx0 = np.zeros(1, dtype=np.uint64)
        mz0 = np.array([1], dtype=np.uint64)
        p1_out = np.zeros(1, dtype=np.float64)
        store.batch_step_peek(3, mx0, mz0, 0, fx1, fz1, nd, p1_out)
        assert 0.0 <= float(p1_out[0]) <= 1.0
        nd_m = np.array([n2], dtype=np.int64)
        pk_m = np.ones(1, dtype=np.int16)
        lm_m = np.zeros(1, dtype=np.float64)
        store.batch_step_meas(4, bk.MBR_KIND_MEAS, mx0, mz0, 0, np.array([0.25]), fx1.copy(), fz1.copy(), nd_m, pk_m, log_mass=lm_m)
        assert int(nd_m[0]) >= 0
        # Also populate a cached rotation whose child resolves to 4 branches.
        nd_r = np.array([n2], dtype=np.int64)
        pk_r = np.ones(1, dtype=np.int16)
        store.batch_step_rotations(
            5, bk.MBR_KIND_T, mx0.reshape(1, 1), mz0.reshape(1, 1), mx0.reshape(1, 1), mz0.reshape(1, 1),
            np.zeros(1, dtype=np.uint8), np.array([1], dtype=np.uint8), np.array([1], dtype=np.uint32),
            fx1, fz1, nd_r, pk_r,
        )
        assert store.node_info(int(nd_r[0]))[0] == 4
        # Lower cap to 2 without clearing: cached peek, meas, and rotation hits must all raise BranchBudgetError.
        store.set_max_components(2)
        with pytest.raises(bk.BranchBudgetError):
            store.batch_step_peek(3, mx0, mz0, 0, fx1, fz1, np.array([n2], dtype=np.int64), p1_out)
        with pytest.raises(bk.BranchBudgetError):
            store.batch_step_meas(4, bk.MBR_KIND_MEAS, mx0, mz0, 0, np.array([0.25]), fx1.copy(), fz1.copy(), np.array([n2], dtype=np.int64), np.ones(1, dtype=np.int16), log_mass=np.zeros(1))
        with pytest.raises(bk.BranchBudgetError):
            store.batch_step_rotations(
                5, bk.MBR_KIND_T, mx0.reshape(1, 1), mz0.reshape(1, 1), mx0.reshape(1, 1), mz0.reshape(1, 1),
                np.zeros(1, dtype=np.uint8), np.array([1], dtype=np.uint8), np.array([1], dtype=np.uint32),
                fx1, fz1, np.array([n2], dtype=np.int64), np.ones(1, dtype=np.int16),
            )

    del sim, sim_keep, sim_cold
    gc.collect()
    assert bk.BranchStore.live_stores() == 0
    assert bk.BranchState.live_states() == 0


# ---------------------------------------------------------------------------
# IP2 Tests: V6 (code-scale noiseless SC), V7 (production sparse-noise trace & xmem_t replay),
#            65,536-shot slow statistical tier, and V8 (sinter 2-worker)
# ---------------------------------------------------------------------------

def test_v6_noiseless_rotated_surface_code_d5_d7_d9() -> None:
    """V6: Noiseless rotated surface code d = 5, 7, 9 (up to 188 qubits, 3 frame words): 0 flips."""
    for d in (5, 7, 9):
        circ = stim.Circuit.generated(
            "surface_code:rotated_memory_z",
            distance=d,
            rounds=d,
            after_clifford_depolarization=0.0,
            before_round_data_depolarization=0.0,
            before_measure_flip_probability=0.0,
            after_reset_flip_probability=0.0,
        )
        if d == 9:
            assert circ.num_qubits >= 160
        sim = MagicsideSimulator(circ, batch_size=32, seed=200 + d, _engine="branches", _probe=False)
        sim.run()
        dets = np.asarray(sim.get_detector_flips())
        obs = np.asarray(sim.get_observable_flips())
        assert not dets.any(), f"d={d} had spurious detector flips"
        assert not obs.any(), f"d={d} had spurious observable flips"
        assert int(sim._branch_peak_per_shot().max()) == 1


def test_v7_replay_run_direct_production_sparse_noise_and_xmem_t(monkeypatch: pytest.MonkeyPatch) -> None:
    """V7: Trace runs the production sparse Pauli-noise path and replays exactly through `run_direct`."""
    calls = {"blocks": 0, "dense": 0}
    orig_block = sm.MagicsideSimulator._exec_noise_block
    orig_dense = bb.BranchBatch.apply_pauli_masks_xz

    def _wrap_block(self, *a, **kw):
        calls["blocks"] += 1
        return orig_block(self, *a, **kw)

    def _wrap_dense(self, *a, **kw):
        calls["dense"] += 1
        return orig_dense(self, *a, **kw)

    monkeypatch.setattr(sm.MagicsideSimulator, "_exec_noise_block", _wrap_block)
    monkeypatch.setattr(bb.BranchBatch, "apply_pauli_masks_xz", _wrap_dense)

    # 1. Mixed sparse noise circuit with X/Y/Z, DEPOLARIZE1/2, PAULI_CHANNEL_1/2, E/ELSE, T, CCZ.
    circ_mix = stim.Circuit(
        """
        R 0 1 2 3
        H 0 1 2 3
        X_ERROR(0.25) 0 1
        DEPOLARIZE1(0.25) 0 1 2 3
        PAULI_CHANNEL_1(0.1, 0.05, 0.15) 2 3
        E(0.1) X0 Y1
        ELSE_CORRELATED_ERROR(0.2) Z1 X2
        I[T] 0 1
        CX 0 1 2 3
        DEPOLARIZE2(0.25) 0 1 2 3
        PAULI_CHANNEL_2(0.02,0,0.03,0,0.04,0,0,0,0.01,0,0,0.05,0,0,0.05) 0 2 1 3
        I[CCZ] 0 1 2
        H 0 1 2 3
        M(0.2) 0 1 2 3
        """
    )
    sim_ref = MagicsideSimulator(circ_mix, batch_size=32, seed=701, _engine="branches", _probe=False)
    sim_ref.run()
    sim_mix = MagicsideSimulator(circ_mix, batch_size=32, seed=701, _engine="branches", _probe=False)
    sim_mix._enable_branch_trace(True)
    sim_mix.run()
    assert calls["blocks"] > 0 and calls["dense"] == 0
    assert np.array_equal(sim_mix.get_final_measurement_records(), sim_ref.get_final_measurement_records())

    tr_mix = sim_mix._get_branch_trace()
    assert tr_mix is not None
    recs_mix = sim_mix.get_final_measurement_records()
    plan_mix = compile_direct(circ_mix)
    n_readout_flips = 0
    for s in range(32):
        st_s = tr_mix.for_shot(s)
        if st_s["requested_outcomes"] != st_s["requested_quantum_outcomes"]:
            n_readout_flips += 1
        res = run_direct(
            plan_mix,
            pauli_noise_trace=st_s["pauli_noise_trace"],
            reset_outcomes=st_s["reset_outcomes"],
            requested_quantum_outcomes=st_s["requested_quantum_outcomes"],
            requested_outcomes=st_s["requested_outcomes"],
        )
        assert np.array_equal(res.measurements, recs_mix[s])
        assert len(res.born_masses) == len(st_s["step_probs"])
        q_log_mass_ref = 0.0
        for (m_r, z0, z1, z_in), (m_b, q_b, p_b) in zip(res.born_masses, st_s["step_probs"]):
            assert m_r == m_b
            p_ref = (z1 if q_b else z0) / z_in
            assert math.isclose(p_b, p_ref, rel_tol=1e-10, abs_tol=1e-12)
            q_log_mass_ref += math.log(max(p_ref, 1e-300))
        q_log_mass_branch = sum(math.log(max(p, 1e-300)) for _, _, p in st_s["step_probs"])
        assert abs(q_log_mass_ref - q_log_mass_branch) < 1e-10
        readout_log_mass = sum(
            math.log(0.2 if st_s["requested_outcomes"][m_idx] != st_s["requested_quantum_outcomes"][m_idx] else 0.8)
            for m_idx in st_s["requested_quantum_outcomes"]
        )
        assert abs(res.log_branch_mass - (q_log_mass_ref + readout_log_mass)) < 1e-10
    assert n_readout_flips > 0, "Expected at least one readout flip in M(0.2) 0 1 2 3 across 32 shots"

    # 2. Exact replay through run_direct on xmem_t(6) (rotated surface code X memory with 6 T gates).
    circ_xmem = _xmem_t(6)
    sim_x = MagicsideSimulator(circ_xmem, batch_size=16, seed=702, _engine="branches", _probe=False)
    sim_x._enable_branch_trace(True)
    sim_x.run()
    tr_x = sim_x._get_branch_trace()
    assert tr_x is not None
    recs_x = sim_x.get_final_measurement_records()
    plan_x = compile_direct(circ_xmem)
    for s in range(16):
        st_s = tr_x.for_shot(s)
        res = run_direct(
            plan_x,
            pauli_noise_trace=st_s["pauli_noise_trace"],
            reset_outcomes=st_s["reset_outcomes"],
            requested_quantum_outcomes=st_s["requested_quantum_outcomes"],
            requested_outcomes=st_s["requested_outcomes"],
        )
        assert np.array_equal(res.measurements, recs_x[s])
        assert len(res.born_masses) == len(st_s["step_probs"])
        q_log_mass_ref = 0.0
        for (m_r, z0, z1, z_in), (m_b, q_b, p_b) in zip(res.born_masses, st_s["step_probs"]):
            assert m_r == m_b
            p_ref = (z1 if q_b else z0) / z_in
            assert math.isclose(p_b, p_ref, rel_tol=1e-10, abs_tol=1e-12)
            q_log_mass_ref += math.log(max(p_ref, 1e-300))
        expected_log_mass = sum(math.log(max(p, 1e-300)) for _, _, p in st_s["step_probs"])
        assert abs(q_log_mass_ref - expected_log_mass) < 1e-10
        assert abs(res.log_branch_mass - expected_log_mass) < 1e-10


@pytest.mark.slow
def test_slow_engine_comparison_65536_shots() -> None:
    """Slow high-power statistical tier (>= 65,536 shots/engine, fixed seeds) for noisy & leaky circuits."""
    from scipy.stats import chi2 as chi2_dist

    for label, circ, use_leak, seed_t, seed_b in (
        ("xmem_t6", _xmem_t(6), False, 20261, 20262),
        ("c08_leak", _corpus_circuit("c08_magic_with_leakage")[0], True, 20263, 20264),
    ):
        shots = 65536
        batch = 4096
        n_det = int(circ.num_detectors)
        hists: dict[str, np.ndarray] = {}
        accs: dict[str, int] = {}
        for eng, sd in (("terms", seed_t), ("branches", seed_b)):
            h = LeakageUint8Magic().compile_op_handler(circuit=circ, batch_size=batch) if use_leak else None
            sim = MagicsideSimulator(circ, compiled_op_handler=h, batch_size=batch, seed=sd, _engine=eng)
            hist = np.zeros(n_det + 1, dtype=np.int64)
            acc = 0
            for b in range(shots // batch):
                if b > 0:
                    sim.clear()
                sim.run()
                dets = np.asarray(sim.get_detector_flips())
                any_d = dets.any(axis=1)
                acc += int((~any_d).sum())
                first = np.where(any_d, dets.argmax(axis=1), n_det)
                hist += np.bincount(first, minlength=n_det + 1)
            hists[eng] = hist
            accs[eng] = acc
        p_pool = (accs["terms"] + accs["branches"]) / (2 * shots)
        se = math.sqrt(max(p_pool * (1.0 - p_pool), 1e-300) * (2.0 / shots))
        z = (accs["branches"] - accs["terms"]) / (shots * se)
        assert abs(z) < 3.5, f"{label}: |z|={abs(z):.3f}"
        h1, h2 = hists["terms"], hists["branches"]
        keep = (h1 + h2) >= 10
        p1 = np.append(h1[keep], h1[~keep].sum()) if (~keep).any() else h1
        p2 = np.append(h2[keep], h2[~keep].sum()) if (~keep).any() else h2
        nz = (p1 + p2) > 0
        p1, p2 = p1[nz].astype(float), p2[nz].astype(float)
        exp = 0.5 * (p1 + p2)
        stat = float((((p1 - exp) ** 2 + (p2 - exp) ** 2) / exp).sum())
        df = max(1, len(p1) - 1)
        pval = float(chi2_dist.sf(stat, df))
        assert pval > 0.005, f"{label}: chi2 p={pval:.4g} (stat={stat:.2f}, df={df})"


@pytest.mark.slow
def test_v8_sinter_collect_two_workers_under_branch_env(tmp_path: Path) -> None:
    """V8: `sinter.collect(num_workers=2)` under `STIMSIDE_MAGICSIDE_ENGINE=branches` runs branches and matches terms."""
    src_dir = Path(__file__).resolve().parents[1]
    helper_mod = tmp_path / "v8_audited_sampler.py"
    helper_mod.write_text(
        """
import collections
import json
import os
from pathlib import Path
import uuid
import sinter
from stimside.sampler_magic import CompiledMagicsideSampler, MagicsideSampler


class _AuditedCompiledMagicsideSampler(CompiledMagicsideSampler):
    def __init__(self, *, audit_dir: str, **kwargs):
        super().__init__(**kwargs)
        self._audit_dir = Path(audit_dir)
        self._audit_id = uuid.uuid4().hex
        self._total_shots = 0

    def sample(self, suggested_shots: int) -> sinter.AnonTaskStats:
        stats = super().sample(suggested_shots)
        sim = self.simulator
        branch_req = bool(getattr(sim, "_branch_requested", False))
        if branch_req:
            cnt = sim._branch_counters()
            engine_used = str(cnt["engine_used"])
            switched = int(cnt["switched_batches"])
            store_nodes = int(cnt["store_nodes"])
        else:
            engine_used = "terms"
            switched = 0
            store_nodes = 0
        self._total_shots += int(stats.shots)
        cc = collections.Counter(stats.custom_counts)
        if engine_used == "branches":
            cc["branch_shots"] += int(stats.shots)
        else:
            cc["term_shots"] += int(stats.shots)
        self._audit_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._audit_dir / f"worker_{os.getpid()}_{self._audit_id}.json"
        tmp_path_file = self._audit_dir / f".worker_{os.getpid()}_{self._audit_id}.tmp"
        tmp_path_file.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "_branch_requested": branch_req,
                    "engine_used": engine_used,
                    "switched_batches": switched,
                    "store_nodes": store_nodes,
                    "shots": self._total_shots,
                }
            ),
            encoding="utf-8",
        )
        os.replace(tmp_path_file, out_path)
        return sinter.AnonTaskStats(
            shots=stats.shots,
            errors=stats.errors,
            discards=stats.discards,
            seconds=stats.seconds,
            custom_counts=cc,
        )


class _AuditedMagicsideSampler(MagicsideSampler):
    def __init__(self, *, audit_dir: str, **kwargs):
        super().__init__(**kwargs)
        self.audit_dir = str(audit_dir)

    def _make_compiled(self, task, compiled_handler, compiled_decoder, seed):
        return _AuditedCompiledMagicsideSampler(
            audit_dir=self.audit_dir,
            circuit=task.circuit,
            compiled_op_handler=compiled_handler,
            compiled_dem_decoder=compiled_decoder,
            needs_records=self.dem_decoder.needs_records,
            needs_leakage_events=self.dem_decoder.needs_leakage_events,
            seed=seed,
            postselection_mask=task.postselection_mask,
            postselected_observables_mask=task.postselected_observables_mask,
            _early_stop=self._early_stop,
            **self._sim_kwargs,
        )
""",
        encoding="utf-8",
    )

    script = """
import json, os, sinter, stim
from v8_audited_sampler import _AuditedMagicsideSampler

circ = stim.Circuit.generated(
    "surface_code:rotated_memory_x",
    distance=3,
    rounds=3,
    after_clifford_depolarization=0.01,
    before_round_data_depolarization=0.01,
    before_measure_flip_probability=0.01,
    after_reset_flip_probability=0.01,
)
# Insert 4 T gates (2 T + 2 T_DAG cancelling pair structure with noise between)
lines = str(circ).splitlines()
out_lines = []
inserted = False
for line in lines:
    out_lines.append(line)
    if not inserted and line.startswith("RX "):
        out_lines.append("I[T] 1 3")
        out_lines.append("DEPOLARIZE1(0.01) 1 3")
        out_lines.append("I[T_DAG] 1 3")
        inserted = True
c_magic = stim.Circuit("\\n".join(out_lines))
dem = circ.detector_error_model(decompose_errors=True)
task = sinter.Task(circuit=c_magic, detector_error_model=dem, json_metadata={"d": 3})
stats = sinter.collect(
    num_workers=2,
    tasks=[task],
    decoders=["magicside"],
    custom_decoders={
        "magicside": _AuditedMagicsideSampler(
            audit_dir=os.environ["V8_AUDIT_DIR"], batch_size=256, seed=12345
        )
    },
    max_shots=4096,
    max_errors=4096,
)
s = stats[0]
print(json.dumps({
    "shots": s.shots,
    "errors": s.errors,
    "discards": s.discards,
    "custom_counts": dict(s.custom_counts),
}))
"""
    results: dict[str, dict[str, Any]] = {}
    audit_dirs: dict[str, Path] = {}
    for eng in ("terms", "branches"):
        audit_dir = tmp_path / f"audit_{eng}"
        audit_dir.mkdir(parents=True, exist_ok=True)
        audit_dirs[eng] = audit_dir
        env = {
            **os.environ,
            "PYTHONPATH": f"{tmp_path}{os.pathsep}{src_dir}",
            "PYTHONDONTWRITEBYTECODE": "1",
            "OMP_NUM_THREADS": "1",
            "STIMSIDE_MAGICSIDE_ENGINE": eng,
            "V8_AUDIT_DIR": str(audit_dir),
        }
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            check=False,
        )
        assert proc.returncode == 0, f"eng={eng} rc={proc.returncode}\n{proc.stdout}\n{proc.stderr}"
        results[eng] = json.loads(proc.stdout.strip().splitlines()[-1])

    rt, rb = results["terms"], results["branches"]
    assert rt["shots"] >= 4096 and rb["shots"] >= 4096
    assert rt["errors"] > 0 and rb["errors"] > 0, f"Expected non-zero logical errors: terms={rt} branches={rb}"
    assert rb["custom_counts"].get("branch_shots", 0) == rb["shots"], f"branches custom_counts={rb['custom_counts']}"
    assert rb["custom_counts"].get("term_shots", 0) == 0, f"branches leaked term shots: {rb['custom_counts']}"
    assert rt["custom_counts"].get("term_shots", 0) == rt["shots"], f"terms custom_counts={rt['custom_counts']}"
    assert rt["custom_counts"].get("branch_shots", 0) == 0, f"terms leaked branch shots: {rt['custom_counts']}"

    branch_worker_files = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(audit_dirs["branches"].glob("worker_*.json"))
    ]
    assert len(branch_worker_files) >= 1
    assert sum(int(w["shots"]) for w in branch_worker_files) == rb["shots"]
    for w in branch_worker_files:
        assert w["_branch_requested"] is True, f"branch worker audit: {w}"
        assert w["engine_used"] == "branches", f"branch worker audit: {w}"
        assert w["switched_batches"] == 0, f"branch worker audit: {w}"
        assert w["store_nodes"] > 1, f"branch worker audit: {w}"

    term_worker_files = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(audit_dirs["terms"].glob("worker_*.json"))
    ]
    assert len(term_worker_files) >= 1
    assert sum(int(w["shots"]) for w in term_worker_files) == rt["shots"]
    for w in term_worker_files:
        assert w["_branch_requested"] is False, f"term worker audit: {w}"
        assert w["engine_used"] == "terms", f"term worker audit: {w}"

    p = (rt["errors"] + rb["errors"]) / (rt["shots"] + rb["shots"])
    assert 0.0 < p < 1.0, f"Expected non-degenerate error rate, got p={p} (terms={rt}, branches={rb})"
    se = math.sqrt(p * (1.0 - p) * (1.0 / rt["shots"] + 1.0 / rb["shots"]))
    z = (rb["errors"] / rb["shots"] - rt["errors"] / rt["shots"]) / se
    assert abs(z) < 3.5, f"sinter 2-worker mismatch: terms={rt} branches={rb} z={z:.3f}"


def test_v10_ip3_guard_rails(monkeypatch: pytest.MonkeyPatch) -> None:
    """V10: mistyped env var, failing self-check, Python-table byte cap, clear() guard order, fork recovery, atol."""
    src_dir = str(Path(__file__).resolve().parents[1])
    base_env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": src_dir,
        "OMP_NUM_THREADS": "1",
    }

    # 1. Mistyped STIMSIDE_MAGICSIDE_ENGINE=branch does not break non-Magicside imports,
    #    explicit _engine="terms" still works, and default MagicsideSimulator raises ValueError.
    env_typo = dict(base_env, STIMSIDE_MAGICSIDE_ENGINE="branch")
    proc_flip = subprocess.run(
        [
            sys.executable, "-B", "-c",
            "import stim; from stimside import FlipsideSimulator, MagicsideSimulator; "
            "assert FlipsideSimulator is not None; "
            "m = MagicsideSimulator(stim.Circuit('H 0\\nM 0\\n'), batch_size=2, seed=0, _engine='terms'); m.run()",
        ],
        env=env_typo,
        capture_output=True,
        text=True,
    )
    assert proc_flip.returncode == 0, f"stderr={proc_flip.stderr}"
    proc_magic = subprocess.run(
        [
            sys.executable, "-B", "-c",
            "import stim; from stimside import MagicsideSimulator; "
            "MagicsideSimulator(stim.Circuit('H 0\\nM 0\\n'))",
        ],
        env=env_typo,
        capture_output=True,
        text=True,
    )
    assert proc_magic.returncode != 0
    assert "ValueError" in proc_magic.stderr and "STIMSIDE_MAGICSIDE_ENGINE" in proc_magic.stderr

    # 2. Stubbed failing branch_abi_ok stops MagicsideSimulator branch construction.
    circ_small = stim.Circuit("R 0\nH 0\nI[T] 0\nH 0\nM 0\n")
    monkeypatch.setattr(bk, "branch_abi_ok", lambda: False)
    with pytest.raises(RuntimeError, match="STIMSIDE_MAGICSIDE_ENGINE"):
        MagicsideSimulator(circ_small, batch_size=2, seed=1, _engine="branches")
    monkeypatch.setattr(bk, "branch_abi_ok", lambda: (_ for _ in ()).throw(RuntimeError("corrupt")))
    with pytest.raises(RuntimeError, match="STIMSIDE_MAGICSIDE_ENGINE"):
        MagicsideSimulator(circ_small, batch_size=2, seed=1, _engine="branches")
    monkeypatch.undo()

    # 3. Byte cap counts Python tables (frame_trie + event data): REPEAT 100000 { H 0; S 0 }.
    circ_rep = stim.Circuit("REPEAT 100000 {\n H 0\n S 0\n}\n")
    sim_rep = MagicsideSimulator(circ_rep, batch_size=1, seed=1, _engine="branches", _probe=False)
    sim_rep.run()
    cnt_rep = sim_rep._branch_counters()
    assert cnt_rep["store_nodes"] == 1
    assert sim_rep._branch_store is not None
    assert len(sim_rep._branch_store.frame_trie) == 200_000
    assert cnt_rep["store_bytes_estimate"] >= 200_000 * 128
    # Lowering byte cap triggers a clear on next clear().
    monkeypatch.setattr(sm, "_BRANCH_STORE_MAX_BYTES", 1_000_000)
    assert bb.effective_store_max_bytes(sm._BRANCH_STORE_MAX_BYTES) == 1_000_000
    sim_rep.clear()
    cnt_after = sim_rep._branch_counters()
    assert cnt_after["store_clears"] == 1
    assert len(sim_rep._branch_store.frame_trie) == 0
    assert cnt_after["store_bytes_estimate"] < 1_000_000
    monkeypatch.undo()

    # 4. clear() checks guards BEFORE mutating prior state.
    sim_sync = MagicsideSimulator(circ_small, batch_size=4, seed=7, sync_tableside_rng=True, _engine="terms")
    sim_sync.run()
    recs_before = sim_sync.get_final_measurement_records().copy()
    assert sim_sync._finished_running_circuit is True
    # Flip _engine_override to None and _BRANCH_ENGINE to True -> clear() must raise BEFORE wiping records!
    sim_sync._engine_override = None
    monkeypatch.setattr(sm, "_BRANCH_ENGINE", True)
    with pytest.raises(ValueError, match="sync_tableside_rng"):
        sim_sync.clear()
    assert sim_sync._finished_running_circuit is True
    assert len(sim_sync._measurement_columns) == recs_before.shape[1]
    assert np.array_equal(sim_sync.get_final_measurement_records(), recs_before)
    monkeypatch.undo()

    # 5. Non-default atol rejected in branch mode at construction and in clear().
    with pytest.raises(ValueError, match="atol"):
        MagicsideSimulator(circ_small, batch_size=2, seed=1, atol=1e-6, _engine="branches")
    sim_atol = MagicsideSimulator(circ_small, batch_size=2, seed=1, atol=1e-6)
    sim_atol.run()
    recs_atol = sim_atol.get_final_measurement_records().copy()
    monkeypatch.setattr(sm, "_BRANCH_ENGINE", True)
    with pytest.raises(ValueError, match="atol"):
        sim_atol.clear()
    assert np.array_equal(sim_atol.get_final_measurement_records(), recs_atol)
    monkeypatch.undo()

    # 6. Fork-poisoned store is replaced cleanly by clear() and subsequent run() matches a fresh simulator.
    sim_fp = MagicsideSimulator(circ_small, batch_size=8, seed=19, _engine="branches", _probe=False)
    sim_fp.run()
    st_fp = sim_fp._branch_store
    assert st_fp is not None
    orig_native = st_fp.native
    saved_h = orig_native._handle
    try:
        # Simulate fork while another thread held _busy.
        st_fp._busy, st_fp._busy_tid = True, -1
        st_fp._reinit_after_fork()
        assert st_fp._fork_poisoned is True
        sim_fp.clear()
        assert sim_fp._branch_store is not st_fp
        assert sim_fp._branch_store is not None and not sim_fp._branch_store._fork_poisoned
        sim_fp.run()
        sim_ref = MagicsideSimulator(circ_small, batch_size=8, seed=19, _engine="branches", _probe=False)
        sim_ref.run()
        sim_ref.clear()
        sim_ref.run()
        assert np.array_equal(sim_fp.get_final_measurement_records(), sim_ref.get_final_measurement_records())
    finally:
        # In-process simulation of _reinit_after_fork zeroes _handle without destroy; free it cleanly.
        orig_native._handle = saved_h
        orig_native.close()
    del sim_rep, sim_fp, sim_ref, st_fp, orig_native
    gc.collect()
    assert bk.BranchStore.live_stores() == 0
    assert bk.BranchState.live_states() == 0


def _lockstep_records(
    circ: stim.Circuit,
    engine: Literal["branches", "terms"],
    *,
    batch_size: int,
    n_batches: int,
    seed: int,
    loss: bool = False,
    fast_leakage: bool = False,
    sweep_bits: Any = None,
    fault_channels: Any = None,
    lockstep: bool = False,
) -> np.ndarray:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        h = (
            LeakageUint8Magic(fast_leakage=fast_leakage).compile_op_handler(
                circuit=circ, batch_size=batch_size
            )
            if loss
            else None
        )
        sim = MagicsideSimulator(
            circ,
            compiled_op_handler=h,
            batch_size=batch_size,
            seed=seed,
            sweep_bits=sweep_bits,
            fault_channels=fault_channels,
            max_components=4096,
            _engine=engine,
            _probe=False,
            _lockstep=lockstep,
        )
        outs = []
        for k in range(n_batches):
            if k:
                sim.clear()
            sim.run()
            outs.append(sim.get_final_measurement_records().copy())
    eng_warns = [w for w in caught if issubclass(w.category, sm.MagicsideEngineWarning)]
    assert not eng_warns, f"Unexpected MagicsideEngineWarning(s): {[str(w.message) for w in eng_warns]}"
    if not loss:
        assert not caught, (
            f"Unexpected warning(s) with loss=False: {[(w.category.__name__, str(w.message)) for w in caught]}"
        )
    else:
        for w in caught:
            msg = str(w.message)
            is_leaked_t = w.category is UserWarning and (
                msg.startswith("Magic gate I[T] applied to leaked group ")
                or msg.startswith("Magic gate I[T_DAG] applied to leaked group ")
            )
            is_fast_leak_disable = w.category is UserWarning and msg.startswith(
                "fast_leakage: single-qubit acceleration disabled because "
            )
            assert is_leaked_t or is_fast_leak_disable, (
                f"Unexpected warning with loss=True: {w.category.__name__}: {msg}"
            )
    if engine == "branches":
        cnt = sim._branch_counters()
        assert cnt["switched_batches"] == 0, f"Branch engine switched batches in lockstep test: {cnt}"
        assert cnt["engine_used"] == "branches", f"Expected engine_used='branches', got {cnt}"
    return np.concatenate(outs, axis=0)


def test_v11_lockstep_identical_shots_all_golden_and_instruction_kinds() -> None:
    """V11 (fast tier): identical shots across all magic_branch golden circuits, all instruction kinds, and codes up to 118q."""
    from stimside._magic.gates import CliffordFaultChannel, FaultBranch

    # 1. Every magic_branch golden circuit (both fast_leakage=False and True when leaky).
    for cname, modes, has_leak, text in golden_test.CORPUS:
        if "magic_branch" not in modes:
            continue
        circ = stim.Circuit(text)
        for fl in ((False, True) if has_leak else (False,)):
            a = _lockstep_records(circ, "branches", batch_size=16, n_batches=2, seed=20261031, loss=has_leak, fast_leakage=fl)
            b = _lockstep_records(circ, "terms", batch_size=16, n_batches=2, seed=20261031, loss=has_leak, fast_leakage=fl, lockstep=True)
            assert np.array_equal(a, b), f"lockstep mismatch on golden {cname} fast_leakage={fl}"

    # 2. Instruction-kind coverage: MXX/MYY/MZZ, MPP with neg=True and inv=True, MPAD, SPP/SPP_DAG,
    #    HERALDED_ERASE/HERALDED_PAULI_CHANNEL_1, PAULI_CHANNEL_1/2, E/ELSE, sweep bits, REPEAT,
    #    programmatic CLIFFORD_FAULT, and fast_leakage shortcut without CCZ.
    rng = np.random.default_rng(314)
    sw = rng.integers(0, 2, size=(32, 3)).astype(np.bool_)
    extra_cases: list[tuple[str, stim.Circuit, dict[str, Any]]] = [
        (
            "mxx_myy_mzz_mpp_neg_mpad",
            stim.Circuit("""
                R 0 1 2 3
                H 0 1 2 3
                I[T] 0 1 2 3
                CX 0 1 2 3
                I[CCZ] 0 1 2
                MXX(0.03) 0 1 !2 3 1 3
                MYY(0.02) 1 2 0 !3
                MZZ(0.04) 0 2 !1 !3
                MPP(0.03) X0*Y1 !Z1*X2 Y0*Z0*Y0 Z0*X0*Z0*X0 !Z0*X0*Z0*X0 X0*X0
                MPAD(0.1) 0 1 0 1
                RX 0
                RY 1
                RZ 2
                MRX(0.04) 0
                MRY(0.04) 1
                MRZ(0.04) 2 3
            """),
            {},
        ),
        (
            "spp_sweep_repeat_channels_heralded",
            stim.Circuit("""
                R 0 1 2
                REPEAT 3 {
                    H 0 1 2
                    SPP X0*Z1 !Y1*Z2
                    SPP_DAG Z0*X2
                    I[T] 0 1
                    HERALDED_ERASE(0.1) 0 !1
                    HERALDED_PAULI_CHANNEL_1(0.03, 0.04, 0.05, 0.06) 1 !2
                    PAULI_CHANNEL_1(0.04, 0.03, 0.02) 0 1 2
                    PAULI_CHANNEL_2(0.01,0.01,0.01,0.01,0.01,0.01,0.01,0.01,0.01,0.01,0.01,0.01,0.01,0.01,0.01) 0 1 1 2
                    E(0.15) X0 Y1
                    ELSE_CORRELATED_ERROR(0.25) Z1 X2
                    CX sweep[0] 0
                    CZ sweep[1] 1
                    CY sweep[2] 2
                    M 0
                    CX rec[-1] 1
                    MR 1 2
                }
                M 0 1 2
            """),
            {"sweep_bits": sw},
        ),
        (
            "prog_clifford_fault",
            stim.Circuit("R 0 1 2\nH 0 1 2\nI[T] 0 1\nCX 0 1\nI[T_DAG] 1 2\nH 0 1 2\nM 0 1 2\n"),
            {
                "fault_channels": [
                    CliffordFaultChannel(
                        step_index=3,
                        branches=(FaultBranch(0.2, "S", (0,)), FaultBranch(0.15, "CX", (1, 2))),
                    )
                ]
            },
        ),
        (
            "fast_leakage_shortcut_no_ccz",
            stim.Circuit("""
                R 0 1 2
                H 0 1 2
                I[T] 0 1
                I[LEAKAGE_TRANSITION_1: (0.2, U-->2)] 0 1 2
                H 0 1
                S 1 2
                CX 0 1 1 2
                I[T_DAG] 0 2
                H 0 1 2
                M[LEAKAGE_PROJECTION_Z: (0.9, 2)] 0 1 2
                MR 0 1 2
            """),
            {"loss": True, "fast_leakage": True},
        ),
    ]
    for name, circ, kw in extra_cases:
        a = _lockstep_records(circ, "branches", batch_size=32, n_batches=2, seed=55, **kw)
        b = _lockstep_records(circ, "terms", batch_size=32, n_batches=2, seed=55, lockstep=True, **kw)
        assert np.array_equal(a, b), f"lockstep mismatch on {name}"

    # 3. Codes up to 118 qubits (rotated surface code d=7 with T gates and noise).
    sc = stim.Circuit.generated(
        "surface_code:rotated_memory_x",
        distance=7,
        rounds=2,
        after_clifford_depolarization=0.003,
        before_round_data_depolarization=0.003,
        before_measure_flip_probability=0.003,
        after_reset_flip_probability=0.003,
    )
    assert sc.num_qubits == 118
    lines = str(sc).splitlines()
    out_l: list[str] = []
    inserted = False
    for ln in lines:
        out_l.append(ln)
        if not inserted and ln.startswith("RX "):
            out_l.extend(["I[T] 1 3", "DEPOLARIZE1(0.003) 1 3", "I[T_DAG] 1 3"])
            inserted = True
    sc_magic = stim.Circuit("\n".join(out_l))
    a_sc = _lockstep_records(sc_magic, "branches", batch_size=16, n_batches=2, seed=71)
    b_sc = _lockstep_records(sc_magic, "terms", batch_size=16, n_batches=2, seed=71, lockstep=True)
    assert np.array_equal(a_sc, b_sc)


@pytest.mark.slow
def test_v11_slow_lockstep_random_noisy_and_leaky_circuits() -> None:
    """V11 (slow tier): 100 random noisy + 100 random leaky circuits identical shot-for-shot across engines."""
    for idx in range(100):
        c_n = _random_t_cx(n=5, layers=4, p_t=0.35, seed=9000 + idx, p_noise=0.04)
        a = _lockstep_records(c_n, "branches", batch_size=32, n_batches=1, seed=100 + idx)
        b = _lockstep_records(c_n, "terms", batch_size=32, n_batches=1, seed=100 + idx, lockstep=True)
        assert np.array_equal(a, b), f"random noisy mismatch at idx={idx}"

        # Add leakage transition + projection on qubits 0..2
        lines = str(c_n).splitlines()
        mid = len(lines) // 2
        lines.insert(mid, "I[LEAKAGE_TRANSITION_1: (0.15, U-->2)] 0 1 2")
        lines.append("M[LEAKAGE_PROJECTION_Z: (0.9, 2)] 0 1 2")
        c_l = stim.Circuit("\n".join(lines))
        al = _lockstep_records(c_l, "branches", batch_size=32, n_batches=1, seed=200 + idx, loss=True)
        bl = _lockstep_records(c_l, "terms", batch_size=32, n_batches=1, seed=200 + idx, loss=True, lockstep=True)
        assert np.array_equal(al, bl), f"random leaky mismatch at idx={idx}"


def test_v12_forced_trips_small_cap_identical_to_capfree_and_8_trip_stay() -> None:
    """V12: forced trips switch to terms in lockstep, match cap-free bit-for-bit, warn once, and stay on terms after 8 trips."""
    # Circuit with a prefix measurement (before the cap trips!) followed by enough T/CX to exceed cap=2.
    circ = stim.Circuit("""
        R 0 1 2 3 4 5
        H 0 1 2 3 4 5
        I[T] 0
        H 0
        M 0
        I[T] 1 2 3 4 5
        CX 1 2 3 4 2 3 4 5
        DEPOLARIZE1(0.05) 1 2 3 4 5
        H 1 2 3 4 5
        I[T] 1 2 3 4 5
        CX 1 3 2 4 3 5
        H 1 2 3 4 5
        M 1 2 3 4 5
    """)
    B = 16
    ref = MagicsideSimulator(circ, batch_size=B, seed=42, max_components=4096, _engine="branches", _probe=False)
    cap = MagicsideSimulator(circ, batch_size=B, seed=42, max_components=2, _engine="branches", _probe=False)

    with warnings.catch_warnings(record=True) as wlog:
        warnings.simplefilter("always", sm.MagicsideEngineWarning)
        for k in range(12):
            if k:
                ref.clear()
                cap.clear()
            ref.run()
            cap.run()
            assert np.array_equal(
                cap.get_final_measurement_records(), ref.get_final_measurement_records()
            ), f"batch {k} differed from cap-free run"
            cnt = cap._branch_counters()
            if k < 7:
                assert cnt["switched_batches"] == k + 1
                assert cnt["engine_used"] == "branches"
                assert cap._branch_store is not None
            else:
                assert cnt["switched_batches"] == 8
                assert cnt["engine_used"] == "terms"
                assert cap._lockstep is True
        eng_warns = [w for w in wlog if issubclass(w.category, sm.MagicsideEngineWarning)]
        # Exactly 2 warnings total: 1 on first trip, 1 on 8th trip permanent switch.
        assert len(eng_warns) == 2, [str(w.message) for w in eng_warns]

    # Explicit on_budget_exceeded="raise" still raises instead of switching.
    sim_r = MagicsideSimulator(
        circ, batch_size=B, seed=42, max_components=2, on_budget_exceeded="raise",
        _engine="branches", _probe=False,
    )
    with pytest.raises(QueryBudgetExceededError):
        sim_r.run()


def test_v13_prefix_check_raises_when_lockstep_broken(monkeypatch: pytest.MonkeyPatch) -> None:
    """V13: if lockstep is deliberately broken during a switched rerun, the prefix check raises and refuses delivery."""
    circ = stim.Circuit("""
        R 0 1 2 3 4
        H 0 1 2 3 4
        I[T] 0
        H 0
        M 0
        I[T] 1 2 3 4
        CX 1 2 3 4 2 3
        H 1 2 3 4
        I[T] 1 2 3 4
        H 1 2 3 4
        M 1 2 3 4
    """)
    sim = MagicsideSimulator(circ, batch_size=16, seed=7, max_components=2, _engine="branches", _probe=False)
    orig_proj = sm.MagicsideSimulator._project_substep_batch

    def _broken_proj(self_s: MagicsideSimulator, rec: Any, *, negate_cmp: bool = False) -> np.ndarray:
        out = orig_proj(self_s, rec, negate_cmp=negate_cmp)
        # Deliberately invert the first measurement column during lockstep rerun.
        if self_s._branch_fallback_batch_active and len(self_s._measurement_columns) == 0:
            return ~out
        return out

    monkeypatch.setattr(sm.MagicsideSimulator, "_project_substep_batch", _broken_proj)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", sm.MagicsideEngineWarning)
        with pytest.raises(RuntimeError, match="Lockstep prefix mismatch"):
            sim.run()
    # Batch must NEVER be delivered after prefix mismatch.
    assert sim._finished_running_circuit is False
    with pytest.raises(RuntimeError):
        sim.get_final_measurement_records()


def test_v14_switch_works_without_seed() -> None:
    """V14: sampling switch preserves initial RNG state and passes prefix verification when seed=None."""
    circ = stim.Circuit("""
        R 0 1 2 3 4
        H 0 1 2 3 4
        I[T] 0
        H 0
        M 0
        I[T] 1 2 3 4
        CX 1 2 3 4 2 3
        DEPOLARIZE1(0.05) 1 2 3 4
        H 1 2 3 4
        I[T] 1 2 3 4
        H 1 2 3 4
        M 1 2 3 4
    """)
    sim = MagicsideSimulator(circ, batch_size=16, seed=None, max_components=2, _engine="branches", _probe=False)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", sm.MagicsideEngineWarning)
        for k in range(3):
            if k:
                sim.clear()
            sim.run()
            recs = sim.get_final_measurement_records()
            assert recs.shape == (16, 5)
    cnt = sim._branch_counters()
    assert cnt["switched_batches"] == 3
    assert cnt["engine_used"] == "branches"


def test_v16_ip5_sparse_noise_lockstep_edge_cases_and_store_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    """V16 (fast): sparse noise lockstep parity, PAULI_CHANNEL_1/2, E/ELSE, Layer A/B, and cap invariance."""
    from stimside.op_handlers.abstract_op_handler import CompiledOpHandler

    class _PassthroughHandler(CompiledOpHandler[Any]):
        def clear(self) -> None:
            pass

        def handle_op(self, op: stim.CircuitInstruction, sss: Any) -> None:
            sss._do_bare_instruction(op)

    # 1. All Pauli channel kinds + merged Cliffords + E/ELSE with 0-prob entries + standalone ELSE + high/unit p.
    circ_all = stim.Circuit("""
        R 0 1 2 3
        H 0 1 2 3
        X_ERROR(0.05) 0 1 0
        Y_ERROR(0.30) 2
        Z_ERROR(1.0) 3
        DEPOLARIZE1(0.08) 0 1 2 3
        PAULI_CHANNEL_1(0.0, 0.12, 0.0) 0 1
        PAULI_CHANNEL_1(0.05, 0.0, 0.15) 2 3
        CX 0 1 2 3
        SPP X0*Z1 !Y2*X3
        DEPOLARIZE2(0.12) 0 1 2 3
        PAULI_CHANNEL_2(0.02,0,0.03,0,0.04,0,0,0,0.01,0,0,0.05,0,0,0.05) 0 2 1 3
        E(0.0) X0
        ELSE_CORRELATED_ERROR(0.15) Y0 Z1
        ELSE_CORRELATED_ERROR(0.0) X2
        ELSE_CORRELATED_ERROR(0.25) Z2 X3
        TICK
        ELSE_CORRELATED_ERROR(0.5) X1 Y2
        I[T] 0 1
        I[CCZ] 0 1 2
        H 0 1 2 3
        M 0 1 2 3
    """)
    for label, handler_fn in (
        ("trivial_block", lambda: None),
        ("custom_layer_a", lambda: _PassthroughHandler()),
    ):
        sb = MagicsideSimulator(circ_all, compiled_op_handler=handler_fn(), batch_size=256, seed=1601, _engine="branches", _probe=False)
        st = MagicsideSimulator(circ_all, compiled_op_handler=handler_fn(), batch_size=256, seed=1601, _engine="terms", _lockstep=True)
        for k in range(3):
            if k:
                sb.clear()
                st.clear()
            sb.run()
            st.run()
            assert np.array_equal(
                sb.get_final_measurement_records(), st.get_final_measurement_records()
            ), f"V16 lockstep mismatch for {label} batch {k}"

    # 2. Leakage handler modes (leak_uc_fast, leak_uc, leak_nouc) + tagged CONDITIONED_ON noise (Layer A).
    circ_leak = stim.Circuit("""
        R 0 1 2 3
        H 0 1 2 3
        I[LEAKAGE_TRANSITION_1: (0.15, U-->2)] 0 1 2 3
        X_ERROR(0.2) 0 1
        DEPOLARIZE1(0.2) 0 1 2 3
        PAULI_CHANNEL_1(0.05, 0.1, 0.05) 0 2
        DEPOLARIZE2(0.2) 0 1 2 3
        PAULI_CHANNEL_2(0.03,0,0.02,0,0.05,0,0,0,0.04,0,0,0.01,0,0,0.05) 0 2 1 3
        E(0.15) X0 Y1 Z2
        ELSE_CORRELATED_ERROR(0.25) Z0 X2
        X_ERROR[CONDITIONED_ON_SELF: U](0.25) 0 1
        X_ERROR[CONDITIONED_ON_OTHER: U : 2 3](0.2) 0 1
        I[CCZ] 0 1 2
        CX 0 1 2 3
        H 0 1 2 3
        M[LEAKAGE_PROJECTION_Z: (0.0,0) (1.0,1) (0.5,2)] 0 1 2 3
    """)
    for fast_l, uc_u in ((True, True), (False, True), (False, False)):
        hb = LeakageUint8Magic(fast_leakage=fast_l, unconditional_condition_on_U=uc_u)
        ht = LeakageUint8Magic(fast_leakage=fast_l, unconditional_condition_on_U=uc_u)
        sb = MagicsideSimulator(circ_leak, op_handler=hb, batch_size=256, seed=1602, _engine="branches", _probe=False)
        st = MagicsideSimulator(circ_leak, op_handler=ht, batch_size=256, seed=1602, _engine="terms", _lockstep=True)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            for k in range(3):
                if k:
                    sb.clear()
                    st.clear()
                sb.run()
                st.run()
                assert np.array_equal(
                    sb.get_final_measurement_records(), st.get_final_measurement_records()
                ), f"V16 leak lockstep mismatch fast={fast_l} uc={uc_u} batch {k}"

    # 3. Same-seed output bit-identical across store node caps default, 50, and 0.
    digests = []
    for cap in (bb._DEFAULT_STORE_MAX_NODES, 50, 0):
        monkeypatch.setattr(sm, "_BRANCH_STORE_MAX_NODES", cap)
        sim = MagicsideSimulator(circ_all, batch_size=128, seed=1603, _engine="branches", _probe=False)
        rows = []
        for k in range(4):
            if k:
                sim.clear()
            sim.run()
            rows.append(sim.get_final_measurement_records())
        digests.append(np.vstack(rows))
    assert np.array_equal(digests[0], digests[1])
    assert np.array_equal(digests[0], digests[2])

    # 4. Exact distribution check on asymmetric PAULI_CHANNEL_1 and PAULI_CHANNEL_2 (chi2 / z < 4).
    circ_ch = stim.Circuit("""
        R 0 1 2
        H 0 1 2
        PAULI_CHANNEL_1(0.03, 0.11, 0.06) 0
        PAULI_CHANNEL_2(0.01,0.02,0.00,0.03,0.04,0.00,0.02,0.01,0.00,0.03,0.02,0.01,0.00,0.02,0.04) 1 2
        I[CCZ] 0 1 2
        H 0 1 2
        M 0 1 2
    """)
    B, n_b = 4096, 8
    sb = MagicsideSimulator(circ_ch, batch_size=B, seed=1604, _engine="branches", _probe=False)
    st = MagicsideSimulator(circ_ch, batch_size=B, seed=1605, _engine="terms")
    c_b = np.zeros(8, dtype=np.int64)
    c_t = np.zeros(8, dtype=np.int64)
    w = np.array([1, 2, 4], dtype=np.int64)
    for k in range(n_b):
        if k:
            sb.clear()
            st.clear()
        sb.run()
        st.run()
        c_b += np.bincount(sb.get_final_measurement_records().astype(np.int64) @ w, minlength=8)
        c_t += np.bincount(st.get_final_measurement_records().astype(np.int64) @ w, minlength=8)
    n_tot = B * n_b
    p_b = c_b / n_tot
    p_t = c_t / n_tot
    p_pool = (c_b + c_t) / (2.0 * n_tot)
    se = np.sqrt(np.maximum(2.0 * p_pool * (1.0 - p_pool) / n_tot, 1e-12))
    assert float(np.max(np.abs(p_b - p_t) / se)) < 4.0


@pytest.mark.slow
def test_v16_ip5_sparse_noise_pauli_channels_exact_dm() -> None:
    """V16 (slow): dense density-matrix verification of sparse PAULI_CHANNEL_1, PAULI_CHANNEL_2, and E/ELSE."""
    from stimside._magic.channels import PAULI_2Q_ORDER
    # Exact density-matrix simulator for 3-qubit circuits with asymmetric PAULI_CHANNEL_1/2, E/ELSE, T, CCZ.
    I2 = np.eye(2, dtype=np.complex128)
    X2 = np.array([[0, 1], [1, 0]], dtype=np.complex128)
    Y2 = np.array([[0, -1j], [1j, 0]], dtype=np.complex128)
    Z2 = np.array([[1, 0], [0, -1]], dtype=np.complex128)
    H2 = np.array([[1, 1], [1, -1]], dtype=np.complex128) / math.sqrt(2.0)
    T2 = np.diag([1.0, np.exp(1j * math.pi / 4.0)])
    P1_MATS = {"I": I2, "X": X2, "Y": Y2, "Z": Z2}

    def kron3(a: np.ndarray, b: np.ndarray, c: np.ndarray) -> np.ndarray:
        return np.kron(np.kron(a, b), c)

    def op3(p_map: dict[int, str]) -> np.ndarray:
        return kron3(P1_MATS[p_map.get(0, "I")], P1_MATS[p_map.get(1, "I")], P1_MATS[p_map.get(2, "I")])

    U_H = kron3(H2, H2, H2)
    U_T0 = kron3(T2, I2, I2)
    U_CCZ = np.diag([1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, -1.0]).astype(np.complex128)
    p1 = (0.04, 0.13, 0.08)
    p2 = (0.01, 0.02, 0.0, 0.03, 0.05, 0.0, 0.01, 0.02, 0.0, 0.04, 0.01, 0.02, 0.0, 0.03, 0.06)
    pe1, pe2 = 0.09, 0.15

    # Evolve exact 8x8 density matrix: H 0 1 2; PAULI_CHANNEL_1 0; PAULI_CHANNEL_2 1 2; E/ELSE; T 0; CCZ 0 1 2; H 0 1 2; M 0 1 2
    psi0 = np.zeros(8, dtype=np.complex128)
    psi0[0] = 1.0
    rho = np.outer(U_H @ psi0, (U_H @ psi0).conj())
    # PAULI_CHANNEL_1 on q0
    rho_n = (1.0 - sum(p1)) * rho
    for pr, pch in zip(p1, ("X", "Y", "Z")):
        u = op3({0: pch})
        rho_n = rho_n + pr * (u @ rho @ u.conj().T)
    rho = rho_n
    # PAULI_CHANNEL_2 on (q1, q2)
    rho_n = (1.0 - sum(p2)) * rho
    for pr, pair in zip(p2, PAULI_2Q_ORDER):
        if pr > 0.0:
            u = op3({1: pair[0], 2: pair[1]})
            rho_n = rho_n + pr * (u @ rho @ u.conj().T)
    rho = rho_n
    # E(pe1) X0 Z1; ELSE_CORRELATED_ERROR(pe2) Y1 X2
    q1_p = pe1
    q2_p = (1.0 - pe1) * pe2
    u1, u2 = op3({0: "X", 1: "Z"}), op3({1: "Y", 2: "X"})
    rho = (1.0 - q1_p - q2_p) * rho + q1_p * (u1 @ rho @ u1.conj().T) + q2_p * (u2 @ rho @ u2.conj().T)
    U_tail = U_H @ U_CCZ @ U_T0
    rho = U_tail @ rho @ U_tail.conj().T
    exact_probs = np.real(np.diag(rho)).copy()
    exact_probs /= exact_probs.sum()

    p2_str = ",".join(str(x) for x in p2)
    circ = stim.Circuit(f"""
        R 0 1 2
        H 0 1 2
        PAULI_CHANNEL_1({p1[0]},{p1[1]},{p1[2]}) 0
        PAULI_CHANNEL_2({p2_str}) 1 2
        E({pe1}) X0 Z1
        ELSE_CORRELATED_ERROR({pe2}) Y1 X2
        I[T] 0
        I[CCZ] 0 1 2
        H 0 1 2
        M 0 1 2
    """)
    B, n_b = 4096, 32  # 131,072 shots
    sim = MagicsideSimulator(circ, batch_size=B, seed=1610, _engine="branches", _probe=False)
    cnts = np.zeros(8, dtype=np.int64)
    w = np.array([4, 2, 1], dtype=np.int64)  # big-endian matches kron3(q0, q1, q2)
    for k in range(n_b):
        if k:
            sim.clear()
        sim.run()
        cnts += np.bincount(sim.get_final_measurement_records().astype(np.int64) @ w, minlength=8)
    n_tot = B * n_b
    z = (cnts / n_tot - exact_probs) / np.sqrt(exact_probs * (1.0 - exact_probs) / n_tot)
    assert float(np.max(np.abs(z))) < 3.5, f"max |z|={np.max(np.abs(z)):.2f}, z={z}"


def test_v17_ip6_early_stop_exact_zeroing_lockstep_and_sampler() -> None:
    """V17 (fast): early stop bit-identical kept shots, explicit zeroing, lockstep, switch, and MagicsideSampler."""
    import sinter  # type: ignore[import-untyped]
    from stimside.sampler_magic import MagicsideSampler

    # 1. Without handler: inverted measurements, readout flip noise, MPAD 1, HERALDED_ERASE, noise around DETECTOR.
    circ = stim.Circuit("""
        R 0 1 2 3
        H 0 1 2 3
        X_ERROR(0.15) 0 1
        I[T] 0 1
        M(0.1) !0
        DETECTOR rec[-1]
        X_ERROR(0.15) 1 2
        I[CCZ] 0 1 2
        CX 1 2
        M(0.2) !1
        DETECTOR rec[-1]
        MPAD(0.3) 1
        HERALDED_ERASE(0.25) 2
        I[T] 2 3
        H 0 1 2 3
        M(0.25) !2 !3
        DETECTOR rec[-2] rec[-1]
        OBSERVABLE_INCLUDE(0) rec[-1] rec[-2]
    """)
    B = 256
    # Test both index-list and bool-mask forms, plus partial postselection (detectors 0 and 1 only).
    for ps_arg, ps_indices in (
        ([0, 1, 2], [0, 1, 2]),
        (np.array([True, True, False], dtype=np.bool_), [0, 1]),
    ):
        s_full = MagicsideSimulator(circ, batch_size=B, seed=1701, _engine="branches", _probe=False)
        s_eb = MagicsideSimulator(circ, batch_size=B, seed=1701, _engine="branches", _probe=False, _postselected_detectors=ps_arg)
        s_et = MagicsideSimulator(circ, batch_size=B, seed=1701, _engine="terms", _lockstep=True, _postselected_detectors=ps_arg)
        s_en = MagicsideSimulator(circ, batch_size=B, seed=1701, _engine="terms", _lockstep=False, _postselected_detectors=ps_arg)
        tot_parked = 0
        for k in range(3):
            if k:
                s_full.clear(); s_eb.clear(); s_et.clear(); s_en.clear()
            s_full.run(); s_eb.run(); s_et.run(); s_en.run()
            rf, df, of = s_full.get_final_measurement_records(), s_full.get_detector_flips(), s_full.get_observable_flips()
            rb, db, ob = s_eb.get_final_measurement_records(), s_eb.get_detector_flips(), s_eb.get_observable_flips()
            rt, dt, ot = s_et.get_final_measurement_records(), s_et.get_detector_flips(), s_et.get_observable_flips()
            assert np.array_equal(rb, rt) and np.array_equal(db, dt) and np.array_equal(ob, ot)
            pk = s_eb._get_parked_mask()
            assert np.array_equal(pk, s_et._get_parked_mask())
            assert not s_full._get_parked_mask().any()
            tot_parked += int(pk.sum())
            # Exact kept-shot set & bit-identical records/detectors/observables
            fired_ps = df[:, ps_indices].any(axis=1)
            assert np.array_equal(pk, fired_ps)
            kept = ~pk
            assert np.array_equal(rf[kept], rb[kept])
            assert np.array_equal(df[kept], db[kept])
            assert np.array_equal(of[kept], ob[kept])
            # Parked shots: fired detector reported, ALL later records, detectors, and observables strictly zero
            # Measurement column counts right after det 0, det 1, det 2 are 1, 2, 6.
            meas_after_det = [1, 2, 6]
            for s in np.flatnonzero(pk).tolist():
                first_d = next(d for d in ps_indices if df[s, d])
                assert db[s, first_d] == True
                assert not db[s, first_d + 1:].any()
                assert not rb[s, meas_after_det[first_d]:].any()
                assert not ob[s].any()
            # Non-lockstep term engine with early stop also flags parked shots and zeros post-stop bits.
            pk_n = s_en._get_parked_mask()
            dn, rn, on = s_en.get_detector_flips(), s_en.get_final_measurement_records(), s_en.get_observable_flips()
            for s in np.flatnonzero(pk_n).tolist():
                first_d = next(d for d in ps_indices if dn[s, d])
                assert not dn[s, first_d + 1:].any()
                assert not rn[s, meas_after_det[first_d]:].any()
                assert not on[s].any()
        assert tot_parked > 0
        assert s_eb._branch_counters()["parked_shots"] == tot_parked

    # 2. Leakage handler: lockstep branch == terms with early stop ON across transitions, swap, projection, MPAD.
    circ_leak = stim.Circuit("""
        R 0 1 2 3
        H 0 1 2 3
        I[LEAKAGE_TRANSITION_1: (0.15, U-->2)] 0 1 2 3
        X_ERROR(0.15) 0 1
        I[T] 0
        M[LEAKAGE_PROJECTION_Z: (0.05, 0) (0.95, 1) (0.8, 2)] 0
        DETECTOR rec[-1]
        II[LEAKAGE_TRANSITION_2: (0.2, U_2-->2_D)] 1 2
        SWAP[LEAKAGE_SWAP] 1 3
        DEPOLARIZE2(0.15) 1 2
        I[CCZ] 1 2 3
        MPAD[LEAKAGE_MEASUREMENT: (0.1, U) (0.9, 2): 1 2] 0 0
        DETECTOR rec[-1]
        H 1 2 3
        M[LEAKAGE_PROJECTION_Z: (0.0, 0) (1.0, 1) (0.5, 2)] 1 2 3
        DETECTOR rec[-1]
        OBSERVABLE_INCLUDE(0) rec[-2] rec[-3]
    """)
    for fl in (True, False):
        sb = MagicsideSimulator(
            circ_leak, op_handler=LeakageUint8Magic(fast_leakage=fl), batch_size=128, seed=1702,
            record_unleaked_to_leaked=True, _engine="branches", _probe=False, _postselected_detectors=[0, 1],
        )
        st = MagicsideSimulator(
            circ_leak, op_handler=LeakageUint8Magic(fast_leakage=fl), batch_size=128, seed=1702,
            record_unleaked_to_leaked=True, _engine="terms", _lockstep=True, _postselected_detectors=[0, 1],
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            for k in range(2):
                if k:
                    sb.clear(); st.clear()
                u2l_b = sb.run()
                u2l_t = st.run()
                assert np.array_equal(sb.get_final_measurement_records(), st.get_final_measurement_records())
                assert np.array_equal(sb.get_detector_flips(), st.get_detector_flips())
                assert np.array_equal(sb.get_observable_flips(), st.get_observable_flips())
                assert np.array_equal(sb._get_parked_mask(), st._get_parked_mask())
                assert u2l_b is not None and u2l_t is not None
                assert all(np.array_equal(a, b) for a, b in zip(u2l_b, u2l_t))

    # 3. IP11 sampling switch + IP6 early stop: tripped batch equals cap-free early-stop run bit-for-bit.
    circ_sw = stim.Circuit("""
        R 0 1 2 3 4
        H 0 1 2 3 4
        X_ERROR(0.2) 0
        I[T] 0
        H 0
        M 0
        DETECTOR rec[-1]
        I[T] 1 2 3 4
        CX 1 2 3 4 2 3
        DEPOLARIZE1(0.05) 1 2 3 4
        H 1 2 3 4
        I[T] 1 2 3 4
        H 1 2 3 4
        M 1 2 3 4
        DETECTOR rec[-1]
        OBSERVABLE_INCLUDE(0) rec[-2]
    """)
    s_ref = MagicsideSimulator(circ_sw, batch_size=32, seed=1703, max_components=4096, _engine="branches", _probe=False, _postselected_detectors=[0, 1])
    s_cap = MagicsideSimulator(circ_sw, batch_size=32, seed=1703, max_components=2, _engine="branches", _probe=False, _postselected_detectors=[0, 1])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", sm.MagicsideEngineWarning)
        s_ref.run()
        s_cap.run()
    assert np.array_equal(s_cap.get_final_measurement_records(), s_ref.get_final_measurement_records())
    assert np.array_equal(s_cap.get_detector_flips(), s_ref.get_detector_flips())
    assert np.array_equal(s_cap._get_parked_mask(), s_ref._get_parked_mask())
    assert s_cap._branch_counters()["switched_batches"] == 1

    # 4. MagicsideSampler(_early_stop=True) with sinter postselection_mask matches _early_stop=False without loss.
    c_sinter = _xmem_t(2)
    ps_mask = np.packbits(np.ones(c_sinter.num_detectors, dtype=np.uint8), bitorder="little")
    dem = stim.DetectorErrorModel()
    for d in range(c_sinter.num_detectors):
        tgs = [stim.target_relative_detector_id(d)]
        if d == 0:
            tgs.append(stim.target_logical_observable_id(0))
        dem.append("error", 0.01, tgs)
    task = sinter.Task(circuit=c_sinter, detector_error_model=dem, postselection_mask=ps_mask)
    prev_eng = sm._BRANCH_ENGINE
    try:
        sm._BRANCH_ENGINE = True
        st_full = MagicsideSampler(dem_decoder="pymatching", batch_size=128, seed=1704, _early_stop=False).compiled_sampler_for_task(task).sample(512)
        st_early = MagicsideSampler(dem_decoder="pymatching", batch_size=128, seed=1704, _early_stop=True).compiled_sampler_for_task(task).sample(512)
    finally:
        sm._BRANCH_ENGINE = prev_eng
    assert st_full.shots == st_early.shots == 512
    assert st_full.discards == st_early.discards
    assert st_full.errors == st_early.errors


@pytest.mark.slow
def test_v17_ip6_early_stop_leakage_distribution_agreement() -> None:
    """V17 (slow): with LeakageUint8Magic(fast_leakage=True), kept-shot distribution agrees with full run."""
    circ_l = stim.Circuit("""
        R 0 1 2 3
        H 0 1 2 3
        I[LEAKAGE_TRANSITION_1: (0.08, U-->2)] 0 1 2 3
        DEPOLARIZE1(0.06) 0 1 2 3
        I[CCZ] 0 1 2
        CX 0 3
        M[LEAKAGE_PROJECTION_Z: (0.02, 0) (0.98, 1) (0.85, 2)] 3
        DETECTOR rec[-1]
        I[LEAKAGE_TRANSITION_1: (0.08, U-->2)] 0 1 2
        DEPOLARIZE2(0.06) 0 1
        I[T] 0 1
        H 0 1 2
        M[LEAKAGE_PROJECTION_Z: (0.0, 0) (1.0, 1) (0.5, 2)] 0 1 2
        DETECTOR rec[-1]
        OBSERVABLE_INCLUDE(0) rec[-2] rec[-3]
    """)
    B, NB = 4096, 16  # 65,536 shots
    res = {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        for early, sd in ((False, 1710), (True, 1711)):
            sim = MagicsideSimulator(
                circ_l, op_handler=LeakageUint8Magic(fast_leakage=True), batch_size=B, seed=sd,
                record_unleaked_to_leaked=True, _engine="branches", _probe=False,
                _postselected_detectors=([0, 1] if early else None),
            )
            kept_n = 0
            obs_err = 0
            leak_tot = 0
            for k in range(NB):
                if k:
                    sim.clear()
                u2l = sim.run()
                assert u2l is not None
                leak_tot += sum(len(a) for a in u2l)
                df = sim.get_detector_flips()
                of = sim.get_observable_flips()
                kept = ~df.any(axis=1)
                kept_n += int(kept.sum())
                obs_err += int(of[kept, 0].sum())
            res[early] = (kept_n, obs_err, leak_tot)
    n_tot = B * NB
    # Kept rate and conditional observable error rate must agree statistically (|z| < 3.5)
    k0, e0, l0 = res[False]
    k1, e1, l1 = res[True]
    p_pool = (k0 + k1) / (2.0 * n_tot)
    z_keep = abs(k0 / n_tot - k1 / n_tot) / math.sqrt(2.0 * p_pool * (1.0 - p_pool) / n_tot)
    assert z_keep < 3.5, f"kept rate mismatch: {k0} vs {k1} (z={z_keep:.2f})"
    pe_pool = (e0 + e1) / (k0 + k1)
    z_err = abs(e0 / k0 - e1 / k1) / math.sqrt(pe_pool * (1.0 - pe_pool) * (1.0 / k0 + 1.0 / k1))
    assert z_err < 3.5, f"kept obs err mismatch: {e0}/{k0} vs {e1}/{k1} (z={z_err:.2f})"
    # Early stop records strictly fewer leaks (parked shots stop leaking after det 0)
    assert l1 < l0


def test_ip7_lazy_u_warm_zero_do_unitary_and_state_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """IP7: Warm branch batches defer U without calling ReferenceCHPTableau.do_unitary, yet sync on read."""
    from stimside.util.reference_chp import ReferenceCHPTableau

    circ = stim.Circuit("""
        R 0 1 2 3
        H 0 1 2 3
        CX 0 1 2 3
        DEPOLARIZE2(0.05) 0 1 2 3
        I[T] 0 2
        S 1 3
        CX 1 2
        I[CCZ] 0 1 2
        H 0 1 2 3
        M 0 1
    """)
    sim_b = MagicsideSimulator(circ, batch_size=32, seed=1801, _engine="branches", _probe=False)
    sim_t = MagicsideSimulator(circ, batch_size=32, seed=1801, _engine="terms", _lockstep=True)
    # Cold batch populates frame trie and event cache.
    sim_b.run()
    sim_t.run()
    assert np.array_equal(sim_b.get_final_measurement_records(), sim_t.get_final_measurement_records())
    cold_tab = sim_b._get_branch_state(0).tableau

    # Warm batch 1: ZERO ReferenceCHPTableau.do_unitary calls during run(), then _get_branch_state() syncs.
    calls = [0]
    orig_do_u = ReferenceCHPTableau.do_unitary

    def _count_u(self, *a, **kw):
        calls[0] += 1
        return orig_do_u(self, *a, **kw)

    monkeypatch.setattr(ReferenceCHPTableau, "do_unitary", _count_u)
    sim_b.clear()
    sim_t.clear()
    sim_b.run()
    sim_t.run()
    assert calls[0] == 0, f"expected 0 warm do_unitary calls, got {calls[0]}"
    assert np.array_equal(sim_b.get_final_measurement_records(), sim_t.get_final_measurement_records())

    assert sim_b._get_branch_state(0).tableau == cold_tab
    assert calls[0] > 0

    # Warm batch 2: ZERO do_unitary calls during run(), then state_vector() syncs and matches term engine.
    calls[0] = 0
    sim_b.clear()
    sim_t.clear()
    sim_b.run()
    sim_t.run()
    assert calls[0] == 0, f"expected 0 warm do_unitary calls on batch 2, got {calls[0]}"
    for s in (0, 7, 31):
        psi_b = sim_b.state_vector(s)
        psi_t = sim_t.state_vector(s)
        assert abs(abs(np.vdot(psi_t, psi_b)) - 1.0) < 1e-10
    assert calls[0] > 0


def test_v19_ip8_shared_pauli_keys_and_content_state_merging() -> None:
    """V19 & D6: shared event key across MEAS/RESET/POST/URESET/PEEK and content-based state merging."""
    # 1. Direct BranchStore: MEAS then URESET/POST/PEEK on same (nid, eid) creates no second state.
    with bk.BranchStore(2) as store:
        x_t = np.array([[1]], dtype=np.uint64)
        z_t = np.zeros((1, 1), dtype=np.uint64)
        k_t = np.zeros(1, dtype=np.uint8)
        e_t = np.array([1], dtype=np.uint8)
        fm_t = np.array([1], dtype=np.uint32)
        fx1 = np.zeros((1, 1), dtype=np.uint64)
        fz1 = np.zeros((1, 1), dtype=np.uint64)
        nd = np.zeros(1, dtype=np.int64)
        pk = np.ones(1, dtype=np.int16)
        store.batch_step_rotations(1, bk.MBR_KIND_T, x_t, z_t, x_t, z_t, k_t, e_t, fm_t, fx1, fz1, nd, pk)
        n1 = int(nd[0])
        mx = np.zeros(1, dtype=np.uint64)
        mz = np.array([1], dtype=np.uint64)
        u0 = np.array([0.9], dtype=np.float64)
        nd_m, pk_m, lm_m, pc_m = np.array([n1], dtype=np.int64), np.ones(1, dtype=np.int16), np.zeros(1), np.zeros(1)
        store.batch_step_meas(10, bk.MBR_KIND_MEAS, mx, mz, 0, u0, fx1.copy(), fz1.copy(), nd_m, pk_m, log_mass=lm_m, out_p_chosen=pc_m)
        nodes_after_meas = store.node_count
        nd_u, pk_u = np.array([n1], dtype=np.int64), np.ones(1, dtype=np.int16)
        store.batch_step_meas(10, bk.MBR_KIND_URESET, mx, mz, 0, u0, fx1.copy(), fz1.copy(), nd_u, pk_u, update_log_mass=False)
        nd_p, pk_p, lm_p = np.array([n1], dtype=np.int64), np.ones(1, dtype=np.int16), np.zeros(1)
        assert store.batch_step_postselect(10, mx, mz, 0, np.array([0], dtype=np.uint8), fx1.copy(), fz1.copy(), nd_p, pk_p, lm_p) == -1
        p1_pk = np.zeros(1, dtype=np.float64)
        store.batch_step_peek(10, mx, mz, 0, fx1, fz1, np.array([n1], dtype=np.int64), p1_pk)
        assert store.node_count == nodes_after_meas
        assert int(nd_u[0]) == int(nd_m[0]) and int(nd_p[0]) == int(nd_m[0])
        assert 1.0 - float(p1_pk[0]) == pytest.approx(float(pc_m[0]), abs=1e-15)
        cnt = store.counters()
        assert cnt["transitions_new"]["MEAS"] == 1
        assert cnt["transitions_new"]["URESET"] == 0 and cnt["transitions_hit"]["URESET"] == 1
        assert cnt["transitions_new"]["POST"] == 0 and cnt["transitions_hit"]["POST"] == 1
        assert cnt["transitions_new"]["PEEK"] == 0 and cnt["transitions_hit"]["PEEK"] == 1

    # 2. BranchBatch + MagicsideSimulator: M 0 followed by R 0, postselect, ureset, and peek on same
    # pulled-back Pauli (even after H 1 changes frame_id without changing U^\dagger Z_0 U!) shares
    # one pauli_eid and creates zero extra states or transitions_new on the same node.
    store_sh = bb._SharedBranchStore(2)
    batch = bb.BranchBatch(2, 8, store_sh)
    rng = np.random.default_rng(1901)
    batch.apply_unitary_group("H", (0,))
    batch.apply_magic("T", (0,))
    batch.apply_unitary_group("H", (0,))
    pre_nid = batch.node.copy()
    batch.measure_or_reset(((0, "Z"),), rng, is_reset=False)
    c_after_m = store_sh.counters()
    nodes_m = c_after_m["store_nodes"]
    new_m = c_after_m["transitions_new"]["MEAS"]

    batch.apply_unitary_group("H", (1,))  # changes frame_id, leaves pulled-back Z_0 invariant
    batch.node[:] = pre_nid
    batch.fx.fill(0)
    batch.fz.fill(0)
    batch.measure_or_reset((), rng, is_reset=True, reset_qubit=0, reset_basis="Z")
    c_after_r = store_sh.counters()
    assert c_after_r["store_nodes"] == nodes_m
    assert c_after_r["transitions_new"]["MEAS"] == new_m
    assert c_after_r["transitions_hit"]["MEAS"] > c_after_m["transitions_hit"]["MEAS"]

    batch.node[:] = pre_nid
    batch.fx.fill(0)
    batch.fz.fill(0)
    batch.postselect_pauli_batch(0, np.ones(8, dtype=np.bool_), np.zeros(8, dtype=np.uint8), "Z")
    c_after_ps = store_sh.counters()
    assert c_after_ps["store_nodes"] == nodes_m
    assert c_after_ps["transitions_new"]["POST"] == 0
    assert c_after_ps["transitions_hit"]["POST"] == 1

    batch.node[:] = pre_nid
    batch.fx.fill(0)
    batch.fz.fill(0)
    z_m = np.zeros((2, 8), dtype=np.bool_)
    z_m[0, :] = True
    batch.unmatched_noisy_reset(z_m, np.zeros((2, 8), dtype=np.bool_), rng, pauli="Z")
    c_after_ur = store_sh.counters()
    assert c_after_ur["store_nodes"] == nodes_m
    assert c_after_ur["transitions_new"]["URESET"] == 0
    assert c_after_ur["transitions_hit"]["URESET"] == 1

    batch.node[:] = pre_nid
    batch.fx.fill(0)
    batch.fz.fill(0)
    p1 = batch.peek_pauli_born_batch([0], "Z")
    assert p1.shape == (1, 8)
    c_after_pk = store_sh.counters()
    assert c_after_pk["store_nodes"] == nodes_m
    assert c_after_pk["transitions_new"]["PEEK"] == 0
    assert c_after_pk["transitions_hit"]["PEEK"] == 1
    assert len(store_sh.pauli_eids) == 1

    # End-to-end circuit: M 0 followed immediately by R 0 uses 1 pauli_eid and creates no extra state for R 0.
    circ_mr = stim.Circuit("R 0\nH 0\nI[T] 0\nH 0\nM 0\nR 0\n")
    sim_mr = MagicsideSimulator(circ_mr, batch_size=32, seed=1903, _engine="branches", _probe=False)
    sim_mr.run()
    assert sim_mr._branch_store is not None
    # Initial R 0 (Z_0 on |0>) and final M 0 + R 0 (U^\dagger Z_0 U = Z_0 after H;H) all share 1 pauli_eid!
    assert len(sim_mr._branch_store.pauli_eids) == 1

    # 3. D6 content-based state merging + independent transition peaks:
    # Two paths returning to |000> (one with peak=1 via T then T_DAG, one with peak=2 via H;T;H;M)
    # both merge into root node 0 without creating duplicate nodes or corrupting each other's peak/cap.
    circ_d6 = stim.Circuit("""
        R 0 1 2
        H 0 1 2
        I[T] 0
        I[T_DAG] 0
        H 0
        M 0
    """)
    sim_d6 = MagicsideSimulator(circ_d6, batch_size=16, seed=1902, _engine="branches", _probe=False)
    sim_d6.run()
    assert sim_d6._branch_batch is not None
    # After T then T_DAG, pending cancels -> merges right back to root node 0!
    assert np.all(sim_d6._branch_batch.node == 0)
    assert sim_d6._branch_counters()["store_nodes"] == 2  # only node 0 and node 1 (after T)

    # High-peak transition merging onto root node 0 keeps its own peak and enforces lowered cap (V3).
    with bk.BranchStore(6, max_components=64) as store:
        x_ccz = np.array([[1], [2], [4], [3], [5], [6], [7]], dtype=np.uint64)
        z_ccz = np.zeros((7, 1), dtype=np.uint64)
        k_ccz = np.zeros(7, dtype=np.uint8)
        e_ccz = np.array([1, 1, 1, 7, 7, 7, 1], dtype=np.uint8)
        fm_ccz = np.array([1, 2, 4, 3, 5, 6, 7], dtype=np.uint32)
        fx = np.zeros((1, 1), dtype=np.uint64)
        fz = np.zeros((1, 1), dtype=np.uint64)
        nodes = np.zeros(1, dtype=np.int64)
        peaks = np.ones(1, dtype=np.int16)
        store.batch_step_rotations(
            1, bk.MBR_KIND_CCZ, x_ccz[:3], z_ccz[:3], x_ccz, z_ccz, k_ccz, e_ccz, fm_ccz,
            fx, fz, nodes, peaks,
        )
        store.batch_step_rotations(
            2, bk.MBR_KIND_CCZ, x_ccz[:3] << 3, z_ccz[:3], x_ccz << 3, z_ccz, k_ccz, e_ccz, fm_ccz,
            fx, fz, nodes, peaks,
        )
        n2 = int(nodes[0])
        mz0 = np.array([1], dtype=np.uint64)
        mx0 = np.zeros(1, dtype=np.uint64)
        u = np.array([0.1], dtype=np.float64)
        peaks[:] = 1
        store.batch_step_meas(3, bk.MBR_KIND_MEAS, mx0, mz0, 0, u, fx, fz, nodes, peaks, update_log_mass=False)
        assert int(peaks[0]) == 4
        # Warm hit on same transition must STILL record peak == 4 and trip when cap lowered to 2!
        nodes[:] = n2
        peaks[:] = 1
        store.batch_step_meas(3, bk.MBR_KIND_MEAS, mx0, mz0, 0, u, fx, fz, nodes, peaks, update_log_mass=False)
        assert int(peaks[0]) == 4
        store.set_max_components(2)
        nodes[:] = n2
        with pytest.raises(bk.BranchBudgetError):
            store.batch_step_meas(3, bk.MBR_KIND_MEAS, mx0, mz0, 0, u, fx, fz, nodes, peaks, update_log_mass=False)


# ---------------------------------------------------------------------------
# Post-Audit Fix Round Tests (R1)
# ---------------------------------------------------------------------------


def _disjoint_ccz_circuit(k: int) -> stim.Circuit:
    lines = [f"H {q}" for q in range(3 * k)]
    lines += [f"I[CCZ] {3 * i} {3 * i + 1} {3 * i + 2}" for i in range(k)]
    lines.append("MX 0")
    return stim.Circuit("\n".join(lines))


def test_r1_sampler_branch_probe_switches_and_default_cap_256(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 (H1): MagicsideSampler in branch mode defaults to cap 256, warns once, and switches to terms."""
    import sinter  # type: ignore[import-untyped]
    from stimside import MagicsideSampler

    rand_n10 = _random_t_cx(n=10, layers=12, p_t=0.25, seed=7, p_noise=0.002)
    rand_n10_det = rand_n10.copy()
    rand_n10_det.append("DETECTOR", [stim.target_rec(-1)])
    rand_n10_det.append("OBSERVABLE_INCLUDE", [stim.target_rec(-2)], 0)
    dem_n10 = stim.DetectorErrorModel("error(0.1) D0\nerror(0.1) L0")

    # Reference term-engine results (both plain task and detector/observable task with non-zero errors).
    monkeypatch.setattr(sm, "_BRANCH_ENGINE", False)
    task_plain = sinter.Task(circuit=rand_n10, decoder="pymatching")
    task_det = sinter.Task(
        circuit=rand_n10_det, detector_error_model=dem_n10, decoder="pymatching"
    )
    st_t_plain = (
        MagicsideSampler(batch_size=64, seed=5)
        .compiled_sampler_for_task(task_plain)
        .sample(128)
    )
    st_t_det = (
        MagicsideSampler(batch_size=64, seed=5)
        .compiled_sampler_for_task(task_det)
        .sample(128)
    )
    assert st_t_det.shots == 128 and st_t_det.errors > 0 and st_t_det.discards == 0

    sim_t_ref = MagicsideSimulator(rand_n10, batch_size=64, seed=5, _engine="terms")
    sim_t_ref.run()
    rec_t_batch0 = sim_t_ref.get_final_measurement_records().copy()
    sim_t_ref.clear()
    sim_t_ref.run()
    rec_t_batch1 = sim_t_ref.get_final_measurement_records().copy()

    # 1. Default MagicsideSampler in branch mode: cap 256, raise=False, 1 warning, switches to terms.
    monkeypatch.setattr(sm, "_BRANCH_ENGINE", True)
    comp = MagicsideSampler(batch_size=64, seed=5).compiled_sampler_for_task(task_plain)
    assert comp.simulator._effective_branch_max_components() == 256
    assert comp.simulator._branch_raise_on_limit is False
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        st_b = comp.sample(128)
    eng_warns = [w for w in caught if issubclass(w.category, sm.MagicsideEngineWarning)]
    assert len(eng_warns) == 1, f"expected 1 MagicsideEngineWarning, got {len(eng_warns)}"
    assert "max_components=256" in str(eng_warns[0].message)
    cnt = comp.simulator._branch_counters()
    assert cnt["engine_used"] == "terms"
    assert isinstance(cnt["probe"], dict) and cnt["probe"]["tripped"] is True
    assert cnt["probe"]["limit"] == "max_components"
    assert cnt["probe"]["limit_value"] == 256
    assert (st_b.shots, st_b.errors, st_b.discards) == (
        st_t_plain.shots,
        st_t_plain.errors,
        st_t_plain.discards,
    )
    assert np.array_equal(comp.simulator.get_final_measurement_records(), rec_t_batch1)

    # Fresh 1-batch seeded run matches batch 0 of _engine="terms" bit-for-bit.
    comp_one = MagicsideSampler(batch_size=64, seed=5).compiled_sampler_for_task(task_plain)
    with warnings.catch_warnings(record=True) as caught_one:
        warnings.simplefilter("always")
        st_one = comp_one.sample(64)
    assert len([w for w in caught_one if issubclass(w.category, sm.MagicsideEngineWarning)]) == 1
    assert st_one.shots == 64
    assert np.array_equal(comp_one.simulator.get_final_measurement_records(), rec_t_batch0)

    # Non-zero error-count equality on detector/observable task.
    comp_det = MagicsideSampler(batch_size=64, seed=5).compiled_sampler_for_task(task_det)
    assert comp_det.simulator._effective_branch_max_components() == 256
    assert comp_det.simulator._branch_raise_on_limit is False
    with warnings.catch_warnings(record=True) as caught_det:
        warnings.simplefilter("always")
        st_b_det = comp_det.sample(128)
    assert len([w for w in caught_det if issubclass(w.category, sm.MagicsideEngineWarning)]) == 1
    assert comp_det.simulator._branch_counters()["engine_used"] == "terms"
    assert (st_b_det.shots, st_b_det.errors, st_b_det.discards) == (
        st_t_det.shots,
        st_t_det.errors,
        st_t_det.discards,
    )

    # 2. Explicit MagicsideSampler(max_components=64): cap 64, raise=False, warns/switches to terms.
    comp_mc = MagicsideSampler(
        batch_size=64, seed=5, max_components=64
    ).compiled_sampler_for_task(task_plain)
    assert comp_mc.simulator._effective_branch_max_components() == 64
    assert comp_mc.simulator._branch_raise_on_limit is False
    with warnings.catch_warnings(record=True) as caught_mc:
        warnings.simplefilter("always")
        st_mc = comp_mc.sample(64)
    mc_warns = [w for w in caught_mc if issubclass(w.category, sm.MagicsideEngineWarning)]
    assert len(mc_warns) == 1
    assert "max_components=64" in str(mc_warns[0].message)
    cnt_mc = comp_mc.simulator._branch_counters()
    assert cnt_mc["engine_used"] == "terms"
    assert cnt_mc["probe"]["limit"] == "max_components"
    assert cnt_mc["probe"]["limit_value"] == 64
    assert st_mc.shots == 64
    assert np.array_equal(comp_mc.simulator.get_final_measurement_records(), rec_t_batch0)


def test_r1_default_branch_cap_256_with_on_budget_exceeded_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1: Default branch cap stays 256 when only on_budget_exceeded='raise' is passed; explicit QueryBudget still honored."""
    import sinter  # type: ignore[import-untyped]
    from stimside import MagicsideSampler

    ccz9 = _disjoint_ccz_circuit(9)  # 2^9 = 512 branches: strictly between 256 and 4096
    rand_n10 = _random_t_cx(n=10, layers=12, p_t=0.25, seed=7, p_noise=0.002)
    task_ccz9 = sinter.Task(circuit=ccz9, decoder="pymatching")
    task_rand = sinter.Task(circuit=rand_n10, decoder="pymatching")

    monkeypatch.setattr(sm, "_BRANCH_ENGINE", True)

    # 1. Direct MagicsideSimulator with ONLY on_budget_exceeded="raise": cap is 256, raises on 512-branch ccz9 and rand_n10.
    for label, circ in (("ccz9", ccz9), ("rand_n10", rand_n10)):
        sim_r = MagicsideSimulator(
            circ, batch_size=1, seed=5, on_budget_exceeded="raise", _engine="branches"
        )
        assert sim_r._effective_branch_max_components() == 256, label
        assert sim_r._branch_raise_on_limit is True, label
        with pytest.raises(QueryBudgetExceededError, match="max_components"):
            sim_r.run()
        cnt = sim_r._branch_counters()
        assert cnt["engine_used"] == "branches", label
        assert isinstance(cnt["probe"], dict) and cnt["probe"]["tripped"] is True, label
        assert cnt["probe"]["limit"] == "max_components", label
        assert cnt["probe"]["limit_value"] == 256, label
        assert cnt["probe"]["observed"] > 256, label

    # 2. MagicsideSampler(on_budget_exceeded="raise") (and alias "error"): cap is 256, raise=True, raises on ccz9 & rand_n10.
    for obe_arg in ("raise", "error"):
        comp_bare = MagicsideSampler(
            on_budget_exceeded=obe_arg
        ).compiled_sampler_for_task(task_ccz9)
        assert comp_bare.simulator._effective_branch_max_components() == 256, obe_arg
        assert comp_bare.simulator._branch_raise_on_limit is True, obe_arg
        with pytest.raises(QueryBudgetExceededError, match="max_components"):
            comp_bare.sample(1)
        cnt_bare = comp_bare.simulator._branch_counters()
        assert cnt_bare["engine_used"] == "branches", obe_arg
        assert cnt_bare["probe"]["tripped"] is True, obe_arg
        assert cnt_bare["probe"]["limit"] == "max_components", obe_arg
        assert cnt_bare["probe"]["limit_value"] == 256, obe_arg
        assert cnt_bare["probe"]["observed"] > 256, obe_arg

    comp_rand_r = MagicsideSampler(
        batch_size=16, seed=5, on_budget_exceeded="raise"
    ).compiled_sampler_for_task(task_rand)
    assert comp_rand_r.simulator._effective_branch_max_components() == 256
    assert comp_rand_r.simulator._branch_raise_on_limit is True
    with pytest.raises(QueryBudgetExceededError, match="max_components"):
        comp_rand_r.sample(16)
    cnt_rand_r = comp_rand_r.simulator._branch_counters()
    assert cnt_rand_r["engine_used"] == "branches"
    assert cnt_rand_r["probe"]["limit"] == "max_components"
    assert cnt_rand_r["probe"]["limit_value"] == 256
    assert cnt_rand_r["probe"]["observed"] > 256

    # 3. Explicit MagicsideSampler(query_budget=QueryBudget(max_terms=64)): cap 64, raise=True, raises at cap 64.
    comp_qb = MagicsideSampler(
        batch_size=16, seed=5, query_budget=QueryBudget(max_terms=64)
    ).compiled_sampler_for_task(task_rand)
    assert comp_qb.simulator._effective_branch_max_components() == 64
    assert comp_qb.simulator._branch_raise_on_limit is True
    with pytest.raises(QueryBudgetExceededError, match="max_components"):
        comp_qb.sample(16)
    cnt_qb = comp_qb.simulator._branch_counters()
    assert cnt_qb["engine_used"] == "branches"
    assert cnt_qb["probe"]["tripped"] is True
    assert cnt_qb["probe"]["limit"] == "max_components"
    assert cnt_qb["probe"]["limit_value"] == 64
    assert cnt_qb["probe"]["observed"] > 64


def test_r1_sampler_eager_validation_and_default_term_engine_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1: Eager validation in MagicsideSampler.__init__ and default term-engine behavior remain unchanged."""
    import sinter  # type: ignore[import-untyped]
    from stimside import MagicsideSampler

    # 1. Eager validation in MagicsideSampler.__init__ raises ValueError under both engine switches.
    for branch_flag in (False, True):
        monkeypatch.setattr(sm, "_BRANCH_ENGINE", branch_flag)
        for bad_kw in (
            {"max_components": 0},
            {"max_components": True},
            {"on_budget_exceeded": "ignore"},
        ):
            with pytest.raises(ValueError):
                MagicsideSampler(**bad_kw)  # type: ignore[arg-type]

    # 2. Default term-engine MagicsideSampler (_BRANCH_ENGINE=False) keeps existing behavior unchanged.
    monkeypatch.setattr(sm, "_BRANCH_ENGINE", False)
    rand_n10 = _random_t_cx(n=10, layers=12, p_t=0.25, seed=7, p_noise=0.002)
    task_rand = sinter.Task(circuit=rand_n10, decoder="pymatching")
    comp_t = MagicsideSampler(batch_size=64, seed=5).compiled_sampler_for_task(task_rand)
    assert comp_t.simulator.query_budget is None
    assert comp_t.simulator.max_components is None
    assert comp_t.simulator.on_budget_exceeded == "raise"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        st_t = comp_t.sample(128)
    assert not [w for w in caught if issubclass(w.category, sm.MagicsideEngineWarning)]
    assert st_t.shots == 128 and st_t.discards == 0
    assert comp_t.simulator._branch_requested is False
    assert comp_t.simulator._branch_store is None
    with pytest.raises(RuntimeError, match="stabilizer-branch mode"):
        comp_t.simulator._branch_counters()

    sim_ref = MagicsideSimulator(rand_n10, batch_size=64, seed=5, _engine="terms")
    sim_ref.run()
    sim_ref.clear()
    sim_ref.run()
    assert np.array_equal(
        comp_t.simulator.get_final_measurement_records(),
        sim_ref.get_final_measurement_records(),
    )

    circ_ccz = stim.Circuit(
        "H 0 1 2\nI[CCZ] 0 1 2\nH 0 1 2\nM 0\nDETECTOR rec[-1]\nOBSERVABLE_INCLUDE(0) rec[-1]"
    )
    task_ccz = sinter.Task(
        circuit=circ_ccz,
        detector_error_model=stim.DetectorErrorModel("error(0.1) D0 L0"),
        decoder="pymatching",
    )
    with pytest.raises(QueryBudgetExceededError):
        MagicsideSampler(
            batch_size=4, seed=5, max_components=1, on_budget_exceeded="error"
        ).compiled_sampler_for_task(task_ccz).sample(4)
    st_fb = (
        MagicsideSampler(
            backend="QUERY",
            batch_size=4,
            seed=5,
            max_components=1,
            on_budget_exceeded="fallback_stream",
        )
        .compiled_sampler_for_task(task_ccz)
        .sample(4)
    )
    assert st_fb.shots == 4 and st_fb.discards == 0


# ---------------------------------------------------------------------------
# Post-Audit Fix Round Tests (R2 — Switch / H2)
# ---------------------------------------------------------------------------

_R2_BASE_NO_PREFIX = (
    "R 0 1 2 3\n"
    "H 1 2 3\n"
    "I[T] 1 2 3\n"
    "CX 1 2 2 3\n"
    "H 1 2 3\n"
)
_R2_BASE_WITH_PREFIX = (
    "R 0 1 2 3\n"
    "M(0.2) 0\n"
    "H 1 2 3\n"
    "I[T] 1 2 3\n"
    "CX 1 2 2 3\n"
    "H 1 2 3\n"
)
_R2_BASE_LEAKY = (
    "R 0 1 2 3 4\n"
    "I[LEAKAGE_TRANSITION_1: (0.5, U-->2)] 4\n"
    "M[LEAKAGE_PROJECTION_Z: (0.9, 2)] 4\n"
    "I[LEAKAGE_TRANSITION_1: (0.8, U-->2)] 0\n"
    "H 1 2 3\n"
    "I[T] 1 2 3\n"
    "CX 1 2 2 3\n"
    "H 1 2 3\n"
)


@pytest.mark.parametrize(
    ("case_id", "circuit_text", "fast_leakage"),
    [
        pytest.param("noisy_M_no_prefix", _R2_BASE_NO_PREFIX + "M(0.3) 0 1 2 3\n", None, id="noisy_M_no_prefix"),
        pytest.param("noisy_M_with_prefix", _R2_BASE_WITH_PREFIX + "M(0.3) 0 1 2 3\n", None, id="noisy_M_with_prefix"),
        pytest.param("noisy_MR_with_prefix", _R2_BASE_WITH_PREFIX + "MR(0.3) 0 1 2 3\n", None, id="noisy_MR_with_prefix"),
        pytest.param("noisy_MPP_with_prefix", _R2_BASE_WITH_PREFIX + "MPP(0.3) Z0 Z1 Z2*Z3\n", None, id="noisy_MPP_with_prefix"),
        pytest.param(
            "leaky_M_fast_false",
            _R2_BASE_LEAKY + "M[LEAKAGE_PROJECTION_Z: (0.9, 2)] 0 1 2 3\n",
            False,
            id="leaky_M_fast_false",
        ),
        pytest.param(
            "leaky_M_fast_true",
            _R2_BASE_LEAKY + "M[LEAKAGE_PROJECTION_Z: (0.9, 2)] 0 1 2 3\n",
            True,
            id="leaky_M_fast_true",
        ),
        pytest.param(
            "leaky_M_general_path_fast_true",
            _R2_BASE_LEAKY + "M[LEAKAGE_PROJECTION_Z: (0.9, 2)] 0 1 2 3 0\n",
            True,
            id="leaky_M_general_path_fast_true",
        ),
    ],
)
def test_v12_r2_switch_inside_noisy_and_leaky_multi_target_measurements(
    case_id: str,
    circuit_text: str,
    fast_leakage: bool | None,
) -> None:
    """R2 (H2): tripping inside noisy M/MR/MPP or leaky M compares only completed pre-op columns and matches cap-free."""
    circ = stim.Circuit(circuit_text)
    oh_ref = None if fast_leakage is None else LeakageUint8Magic(fast_leakage=fast_leakage)
    oh_cap = None if fast_leakage is None else LeakageUint8Magic(fast_leakage=fast_leakage)

    ref = MagicsideSimulator(
        circ,
        op_handler=oh_ref,
        batch_size=64,
        seed=9,
        max_components=4096,
        _engine="branches",
        _probe=False,
    )
    cap = MagicsideSimulator(
        circ,
        op_handler=oh_cap,
        batch_size=64,
        seed=9,
        max_components=1,
        _engine="branches",
        _probe=False,
    )
    if fast_leakage is True:
        assert getattr(cap._compiled_op_handler, "_fast_1q", False) is True, case_id

    with warnings.catch_warnings(record=True) as wlog:
        warnings.simplefilter("always", sm.MagicsideEngineWarning)
        for k in range(3):
            if k:
                ref.clear()
                cap.clear()
            ref.run()
            cap.run()
            assert np.array_equal(
                cap.get_final_measurement_records(),
                ref.get_final_measurement_records(),
            ), f"{case_id}: batch {k} differed from cap-free run"
            cnt = cap._branch_counters()
            assert cnt["switched_batches"] == k + 1, case_id
            assert cnt["engine_used"] == "branches", case_id
        eng_warns = [w for w in wlog if issubclass(w.category, sm.MagicsideEngineWarning)]
        assert len(eng_warns) == 1, f"{case_id}: expected 1 warning, got {len(eng_warns)}"


def test_v13_r2_prefix_check_still_catches_tampered_completed_column_before_noisy_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 + V13: completed pre-op columns remain verified when a later noisy multi-target M trips."""
    circ = stim.Circuit(_R2_BASE_WITH_PREFIX + "M(0.3) 0 1 2 3\n")
    sim = MagicsideSimulator(
        circ, batch_size=64, seed=9, max_components=1, _engine="branches", _probe=False
    )
    orig_proj = sm.MagicsideSimulator._project_substep_batch

    def _broken_proj(
        self_s: MagicsideSimulator, rec: Any, *, negate_cmp: bool = False
    ) -> np.ndarray:
        out = orig_proj(self_s, rec, negate_cmp=negate_cmp)
        if self_s._branch_fallback_batch_active and len(self_s._measurement_columns) == 0:
            return ~out
        return out

    monkeypatch.setattr(sm.MagicsideSimulator, "_project_substep_batch", _broken_proj)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", sm.MagicsideEngineWarning)
        with pytest.raises(RuntimeError, match="Lockstep prefix mismatch.*measurement column 0"):
            sim.run()
    assert sim._finished_running_circuit is False
    with pytest.raises(RuntimeError):
        sim.get_final_measurement_records()


# ---------------------------------------------------------------------------
# Post-Audit Fix Round Tests (R3 — C++ Cap Check Symmetry M1 & L8)
# ---------------------------------------------------------------------------

_R3_M1_WITNESSES: tuple[tuple[str, int, str], ...] = (
    (
        "m1_witness_2q",
        2,
        """
        H 1
        CX 0 1
        I[T] 1
        E(0.25) Z1
        ELSE_CORRELATED_ERROR(0.1) X0 Y1
        H 0
        SPP_DAG X1
        H 0
        Z_ERROR(0.3) 1
        I[T_DAG] 0
        DEPOLARIZE1(0.05) 1
        SPP Z0
        CZ 1 0
        SPP X0
        MPAD 0
        X_ERROR(0.05) 0
        S_DAG 1
        I[T] 0
        Y 1
        MPP Z0*Z1
        CY rec[-1] 0
        MX 0
        MR 0
        MPAD 1
        S 0
        SPP_DAG Z0*Y1
        SPP X0
        I[T] 0
        M 0
        M 1
        """,
    ),
    (
        "m1_witness_3q",
        2,
        """
        H 0
        H 2
        MY 0
        MR 1
        SQRT_X 0
        I[T_DAG] 2
        I[CCZ] 1 0 2
        CZ 1 2
        MPP X0*Y1
        H 2
        CX 2 0
        CX 1 0
        DEPOLARIZE1(0.3) 1
        X_ERROR(0.05) 1
        CX 1 0
        MX 0
        HERALDED_ERASE(0.2) 2
        CX 2 1
        MPP Y1*Z2
        Y_ERROR(0.05) 2
        HERALDED_ERASE(0.5) 2
        CY rec[-1] 0
        I[T] 2
        I[T] 2
        CZ 2 0
        E(0.1) Z1 Y2
        ELSE_CORRELATED_ERROR(0.1) X0 Z1
        ELSE_CORRELATED_ERROR(0.1) X0 Z2
        DEPOLARIZE1(0.15) 2
        I[T] 1
        I[T] 2
        CX 2 0
        I[CCZ] 1 0 2
        I[T_DAG] 1
        Y 0
        MY 2
        Y 0
        M 0
        M 1
        """,
    ),
    (
        "m1_witness_4q",
        2,
        """
        H 0
        H 1
        H 2
        H 3
        MPP Y0*X1
        Z_ERROR(0.3) 2
        MX(0.1) 3
        MX 1
        CX 2 3
        CX 2 1
        I[T] 3
        CZ rec[-1] 0
        X_ERROR(0.15) 1
        MY 2
        MR 0
        CX 3 2
        Z 1
        MY 3
        MPP Y0*X2
        MPP Y2*X3
        R 2
        CZ 3 0
        I[T_DAG] 0
        E(0.1) Y0
        ELSE_CORRELATED_ERROR(0.5) Z0 X3
        ELSE_CORRELATED_ERROR(0.5) Y0
        Z 0
        DEPOLARIZE2(0.1) 0 2
        R 2
        I[T_DAG] 3
        S_DAG 3
        R 0
        R 2
        Y_ERROR(0.3) 2
        CX 2 1
        I[T] 2
        CZ rec[-1] 2
        I[CCZ] 2 3 1
        I[T] 1
        DEPOLARIZE1(0.15) 1
        R 1
        SPP X0*Y1*Z3
        R 2
        M 0
        M 1
        """,
    ),
)


def _gen_r3_random_circuit(rng: np.random.Generator, nmax: int = 5) -> stim.Circuit:
    """Standalone random Clifford+T+CCZ+noise+measurement generator (2..nmax qubits)."""
    n = int(rng.integers(2, nmax + 1))
    lines: list[str] = []
    nrec, nops = 0, int(rng.integers(12, 40))
    maxrec = 8
    for q in range(n):
        if rng.random() < 0.7:
            lines.append(f"H {q}")

    def rand_pauli(k: int | None = None) -> dict[int, str]:
        kk = k or int(rng.integers(1, min(n, 3) + 1))
        qs = rng.choice(n, size=kk, replace=False)
        return {int(q): "XYZ"[int(rng.integers(3))] for q in qs}

    def pstr(d: dict[int, str]) -> str:
        return "*".join(f"{l}{q}" for q, l in sorted(d.items()))

    for _ in range(nops):
        r = rng.random()
        q = int(rng.integers(n))
        if r < 0.16:
            g = ["H", "S", "S_DAG", "X", "Y", "Z", "SQRT_X"][int(rng.integers(7))]
            lines.append(f"{g} {q}")
        elif r < 0.30:
            a, b = (int(x) for x in rng.choice(n, size=2, replace=False))
            lines.append(f"{'CX' if rng.random() < 0.5 else 'CZ'} {a} {b}")
        elif r < 0.46:
            g = "T" if rng.random() < 0.5 else "T_DAG"
            lines.append(f"I[{g}] {q}")
        elif r < 0.52 and n >= 3:
            a, b, c = (int(x) for x in rng.choice(n, size=3, replace=False))
            lines.append(f"I[CCZ] {a} {b} {c}")
        elif r < 0.55:
            d = rand_pauli()
            dag = rng.random() < 0.5
            lines.append(f"{'SPP_DAG' if dag else 'SPP'} {pstr(d)}")
        elif r < 0.63:
            p = float(rng.choice([0.05, 0.15, 0.3]))
            k = ["X_ERROR", "Y_ERROR", "Z_ERROR", "DEPOLARIZE1"][int(rng.integers(4))]
            lines.append(f"{k}({p}) {q}")
        elif r < 0.67:
            p = float(rng.choice([0.1, 0.3]))
            a, b = (int(x) for x in rng.choice(n, size=2, replace=False))
            lines.append(f"DEPOLARIZE2({p}) {a} {b}")
        elif r < 0.71:
            first = True
            for _ in range(int(rng.integers(1, 4))):
                p = float(rng.choice([0.1, 0.25, 0.5]))
                d = rand_pauli()
                op_name = "E" if first else "ELSE_CORRELATED_ERROR"
                terms = " ".join(f"{l}{qq}" for qq, l in sorted(d.items()))
                lines.append(f"{op_name}({p}) {terms}")
                first = False
        elif r < 0.73 and nrec < maxrec:
            p = float(rng.choice([0.2, 0.5]))
            lines.append(f"HERALDED_ERASE({p}) {q}")
            nrec += 1
        elif r < 0.75 and nrec < maxrec:
            b = int(rng.integers(2))
            lines.append(f"MPAD {b}")
            nrec += 1
        elif r < 0.85 and nrec < maxrec:
            basis = "ZXY"[int(rng.integers(3))]
            pf = float(rng.choice([0.0, 0.0, 0.1]))
            name = {"Z": "M", "X": "MX", "Y": "MY"}[basis]
            lines.append(f"{name}({pf}) {q}" if pf else f"{name} {q}")
            nrec += 1
        elif r < 0.89 and nrec < maxrec:
            d = rand_pauli(2 if n >= 2 else 1)
            lines.append(f"MPP {pstr(d)}")
            nrec += 1
        elif r < 0.93 and nrec < maxrec:
            pf = float(rng.choice([0.0, 0.1]))
            lines.append(f"MR({pf}) {q}" if pf else f"MR {q}")
            nrec += 1
        elif r < 0.96:
            lines.append(f"R {q}")
        elif nrec > 0:
            l = "XYZ"[int(rng.integers(3))]
            lines.append(f"C{l} rec[-1] {q}")
    for q in range(n):
        if nrec < maxrec + 2:
            lines.append(f"M {q}")
            nrec += 1
    return stim.Circuit("\n".join(lines))


def _run_warm_or_cold(
    circ: stim.Circuit,
    cap: int,
    *,
    cold: bool,
    raise_mode: bool = False,
    seed: int = 7,
    batch_size: int = 64,
    n_batches: int = 4,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[np.ndarray | None, int | None, bool]:
    monkeypatch.setattr(sm, "_BRANCH_STORE_MAX_NODES", 0 if cold else 3_000_000)
    kw: dict[str, Any] = {"on_budget_exceeded": "raise"} if raise_mode else {}
    sim = MagicsideSimulator(
        circ,
        batch_size=batch_size,
        seed=seed,
        _engine="branches",
        _probe=False,
        max_components=cap,
        **kw,
    )
    recs = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", sm.MagicsideEngineWarning)
        try:
            for b in range(n_batches):
                if b:
                    sim.clear()
                sim.run()
                recs.append(sim.get_final_measurement_records().copy())
            return np.concatenate(recs, axis=0), int(sim._branch_counters()["switched_batches"]), False
        except QueryBudgetExceededError:
            return None, None, True


def test_r3_warm_cold_cap_symmetry_witness(monkeypatch: pytest.MonkeyPatch) -> None:
    """R3 (C++ M1): deterministic witnesses where transient peak > cap >= merged agree warm vs cold."""
    for name, cap, text in _R3_M1_WITNESSES:
        circ = stim.Circuit(text)
        rec_w, sw_w, err_w = _run_warm_or_cold(circ, cap, cold=False, monkeypatch=monkeypatch)
        rec_c, sw_c, err_c = _run_warm_or_cold(circ, cap, cold=True, monkeypatch=monkeypatch)
        assert not err_w and not err_c, name
        assert rec_w is not None and rec_c is not None
        assert np.array_equal(rec_w, rec_c), f"{name}: warm vs cold records differed"
        assert sw_w == sw_c, f"{name}: switched_warm={sw_w} != switched_cold={sw_c}"

        _, _, raise_w = _run_warm_or_cold(
            circ, cap, cold=False, raise_mode=True, monkeypatch=monkeypatch
        )
        _, _, raise_c = _run_warm_or_cold(
            circ, cap, cold=True, raise_mode=True, monkeypatch=monkeypatch
        )
        assert raise_w == raise_c, f"{name}: raise_warm={raise_w} != raise_cold={raise_c}"


def test_r3_warm_peek_hitting_meas_entry_matches_cold_l8() -> None:
    """R3 (C++ L8 & M1): direct 1-qubit BranchStore warm hits on meas/peek/rotations match cold misses."""
    def _t_args(x_val: int, z_val: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        x = np.array([[x_val]], dtype=np.uint64)
        z = np.array([[z_val]], dtype=np.uint64)
        k = np.array([1 if (x_val & z_val) else 0], dtype=np.uint8)
        e = np.array([1], dtype=np.uint8)
        fm = np.array([1], dtype=np.uint32)
        return x, z, k, e, fm

    fx = np.zeros((1, 1), dtype=np.uint64)
    fz = np.zeros((1, 1), dtype=np.uint64)
    mx = np.zeros(1, dtype=np.uint64)
    mz = np.array([1], dtype=np.uint64)

    with bk.BranchStore(1, max_components=2) as st:
        nd = np.zeros(1, dtype=np.int64)
        pk = np.ones(1, dtype=np.int16)
        # T(X_0) -> pending X_0; T(Y_0) -> resolves to 2 branches + pending Y_0.
        x, z, k, e, fm = _t_args(1, 0)
        st.batch_step_rotations(1, bk.MBR_KIND_T, x, z, x, z, k, e, fm, fx, fz, nd, pk)
        x, z, k, e, fm = _t_args(1, 1)
        st.batch_step_rotations(2, bk.MBR_KIND_T, x, z, x, z, k, e, fm, fx, fz, nd, pk)
        n2 = int(nd[0])
        assert st.node_info(n2)[:2] == (2, 1)

        # Resolving Z_0 on n2 produces raw_out=4 leaves that merge down to 2 branches (res_peak=4, res_cap=2).
        nd_m = np.array([n2], dtype=np.int64)
        pk_m = np.ones(1, dtype=np.int16)
        st.batch_step_meas(
            3, bk.MBR_KIND_MEAS, mx, mz, 0, np.array([0.2]), fx.copy(), fz.copy(),
            nd_m, pk_m, update_log_mass=False,
        )
        child_m = int(nd_m[0])
        assert int(pk_m[0]) == 4

        # 1. L8: warm peek hitting store.meas (eid=3) must succeed at cap=2 (matching cold peek).
        p1_from_meas = np.zeros(1, dtype=np.float64)
        st.batch_step_peek(3, mx, mz, 0, fx, fz, np.array([n2], dtype=np.int64), p1_from_meas)
        assert float(p1_from_meas[0]) == pytest.approx(0.25, abs=1e-12)

        # 2. M1: warm meas hitting store.meas (eid=3) must succeed at cap=2 and preserve peak=4.
        nd_m2 = np.array([n2], dtype=np.int64)
        pk_m2 = np.ones(1, dtype=np.int16)
        st.batch_step_meas(
            3, bk.MBR_KIND_MEAS, mx, mz, 0, np.array([0.2]), fx.copy(), fz.copy(),
            nd_m2, pk_m2, update_log_mass=False,
        )
        assert int(nd_m2[0]) == child_m and int(pk_m2[0]) == 4

        # 3. M1: cold peek populating store.peek (eid=4), then warm peek hitting store.peek must succeed.
        p1_cold = np.zeros(1, dtype=np.float64)
        p1_warm = np.zeros(1, dtype=np.float64)
        st.batch_step_peek(4, mx, mz, 0, fx, fz, np.array([n2], dtype=np.int64), p1_cold)
        st.batch_step_peek(4, mx, mz, 0, fx, fz, np.array([n2], dtype=np.int64), p1_warm)
        assert float(p1_cold[0]) == pytest.approx(0.25, abs=1e-12)
        assert float(p1_warm[0]) == pytest.approx(0.25, abs=1e-12)

        # 4. M1: cold rotation T(Z_0) (eid=5) then warm hit on store.trans must succeed and preserve peak=4.
        xz, zz, kz, ez, fmz = _t_args(0, 1)
        nd_r1 = np.array([n2], dtype=np.int64)
        pk_r1 = np.ones(1, dtype=np.int16)
        st.batch_step_rotations(5, bk.MBR_KIND_T, xz, zz, xz, zz, kz, ez, fmz, fx, fz, nd_r1, pk_r1)
        assert int(pk_r1[0]) == 4
        nd_r2 = np.array([n2], dtype=np.int64)
        pk_r2 = np.ones(1, dtype=np.int16)
        st.batch_step_rotations(5, bk.MBR_KIND_T, xz, zz, xz, zz, kz, ez, fmz, fx, fz, nd_r2, pk_r2)
        assert int(nd_r2[0]) == int(nd_r1[0]) and int(pk_r2[0]) == 4

        # 5. Lowering cap to 1 (< res_cap=2): all 4 warm hits must now raise BranchBudgetError.
        st.set_max_components(1)
        with pytest.raises(bk.BranchBudgetError):
            st.batch_step_peek(3, mx, mz, 0, fx, fz, np.array([n2], dtype=np.int64), p1_warm)
        with pytest.raises(bk.BranchBudgetError):
            st.batch_step_meas(
                3, bk.MBR_KIND_MEAS, mx, mz, 0, np.array([0.2]), fx.copy(), fz.copy(),
                np.array([n2], dtype=np.int64), np.ones(1, dtype=np.int16), update_log_mass=False,
            )
        with pytest.raises(bk.BranchBudgetError):
            st.batch_step_peek(4, mx, mz, 0, fx, fz, np.array([n2], dtype=np.int64), p1_warm)
        with pytest.raises(bk.BranchBudgetError):
            st.batch_step_rotations(
                5, bk.MBR_KIND_T, xz, zz, xz, zz, kz, ez, fmz, fx, fz,
                np.array([n2], dtype=np.int64), np.ones(1, dtype=np.int16),
            )


def test_r3_lowered_cap_leaf_limit_matches_cold() -> None:
    """R3: lowered-cap warm hits match cold misses on BOTH sub_cap (leaf_limit) and merged count."""
    # Prepares |111> as a 3-branch superposition on q0..q2 (via C-CCZ on q4,0,1,2 with ancilla q5, M4=1)
    # followed by 4 disjoint CCZs: on |111>, 3 CCZs become Cliffords so out_merged=2, while Branch 0
    # splits into max_sub_size=16 leaves (total raw_out peak=32, sub_cap=ceil(16/4)=4 > max(src=3, merged=2)).
    c_pre = stim.Circuit("""
        R 0 1 2 3 4 5 6 7 8 9 10 11 12 13
        H 0 1 2 3 4 6 7 8 9 10 11 12 13
        H 5
        I[CCZ] 4 0 5
        H 5
        I[CCZ] 5 1 2
        H 5
        I[CCZ] 4 0 5
        H 5
        H 4
        M 4
        I[CCZ] 0 3 6
        I[CCZ] 1 7 8
        I[CCZ] 2 9 10
        I[CCZ] 11 12 13
    """)
    sim_w = MagicsideSimulator(c_pre, batch_size=64, seed=1, max_components=256, _engine="branches", _probe=False)
    sim_w.run()
    recs = sim_w.get_final_measurement_records()
    idx1 = int(np.flatnonzero(recs[:, 0])[0])
    assert sim_w._branch_batch is not None and sim_w._branch_store is not None
    nid = int(sim_w._branch_batch.node[idx1])
    fx1 = sim_w._branch_batch.fx[idx1].copy()
    fz1 = sim_w._branch_batch.fz[idx1].copy()
    assert sim_w._branch_store.native.node_info(nid) == (3, 28, 3)

    # Warm-cache MX 0 (both meas and peek share pauli_eid) at high cap 256.
    sim_w._branch_batch.node[:] = nid
    sim_w._branch_batch.fx[:] = fx1
    sim_w._branch_batch.fz[:] = fz1
    sim_w._branch_batch.peak[:] = 1
    sim_w._branch_batch.measure_or_reset([(0, "X")], np.random.default_rng(0))
    ch_ref = int(sim_w._branch_batch.node[0])
    assert sim_w._branch_store.native.node_info(ch_ref) == (2, 0, 32)
    assert int(sim_w._branch_batch.peak[0]) == 32

    def _fresh_cold_at(cap: int) -> MagicsideSimulator:
        sc = MagicsideSimulator(c_pre, batch_size=64, seed=1, max_components=256, _engine="branches", _probe=False)
        sc.run()
        assert sc._branch_store is not None and sc._branch_batch is not None
        sc._branch_store.set_max_components(cap)
        sc._branch_batch.node[:] = nid
        sc._branch_batch.fx[:] = fx1
        sc._branch_batch.fz[:] = fz1
        return sc

    # At C'=3: src_branch_len=3 <= 3 and out_merged=2 <= 3, YET leaf_limit=4*3=12 < max_sub_size=16.
    # Both cold miss AND warm hit (meas & peek) MUST raise QueryBudgetExceededError!
    sc3_p = _fresh_cold_at(3)
    assert sc3_p._branch_batch is not None
    with pytest.raises(QueryBudgetExceededError):
        sc3_p._branch_batch.peek_pauli_born_batch([0], "X")
    sc3_m = _fresh_cold_at(3)
    assert sc3_m._branch_batch is not None
    with pytest.raises(QueryBudgetExceededError):
        sc3_m._branch_batch.measure_or_reset([(0, "X")], np.random.default_rng(0))

    sim_w._branch_store.set_max_components(3)
    sim_w._branch_batch.node[:] = nid
    sim_w._branch_batch.fx[:] = fx1
    sim_w._branch_batch.fz[:] = fz1
    with pytest.raises(QueryBudgetExceededError):
        sim_w._branch_batch.peek_pauli_born_batch([0], "X")
    with pytest.raises(QueryBudgetExceededError):
        sim_w._branch_batch.measure_or_reset([(0, "X")], np.random.default_rng(0))

    # At C'=4: sub_cap=4 <= 4 and out_merged=2 <= 4 (while transient peak=32 > 4).
    # Both cold miss AND warm hit (meas & peek) MUST succeed, preserving peak=32!
    sc4 = _fresh_cold_at(4)
    assert sc4._branch_batch is not None
    p1_cold = sc4._branch_batch.peek_pauli_born_batch([0], "X")
    assert float(p1_cold[0, 0]) == pytest.approx(0.5, abs=1e-12)
    sc4._branch_batch.peak[:] = 1
    sc4._branch_batch.measure_or_reset([(0, "X")], np.random.default_rng(0))
    assert int(sc4._branch_batch.peak[0]) == 32

    sim_w._branch_store.set_max_components(4)
    sim_w._branch_batch.node[:] = nid
    sim_w._branch_batch.fx[:] = fx1
    sim_w._branch_batch.fz[:] = fz1
    p1_warm = sim_w._branch_batch.peek_pauli_born_batch([0], "X")
    assert float(p1_warm[0, 0]) == pytest.approx(0.5, abs=1e-12)
    sim_w._branch_batch.peak[:] = 1
    sim_w._branch_batch.measure_or_reset([(0, "X")], np.random.default_rng(0))
    assert int(sim_w._branch_batch.peak[0]) == 32


@pytest.mark.slow
def test_r3_300_random_circuits_warm_cold_cap_symmetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 (slow): 300 random circuits x caps (2, 4, 8) agree on switches, records, and raise mode warm vs cold."""
    rng = np.random.default_rng(2026)
    mismatches: list[str] = []
    for i in range(300):
        circ = _gen_r3_random_circuit(rng, nmax=5)
        for cap in (2, 4, 8):
            rec_w, sw_w, err_w = _run_warm_or_cold(circ, cap, cold=False, monkeypatch=monkeypatch)
            rec_c, sw_c, err_c = _run_warm_or_cold(circ, cap, cold=True, monkeypatch=monkeypatch)
            assert not err_w and not err_c, f"unexpected error at i={i}, cap={cap}"
            assert rec_w is not None and rec_c is not None
            if not np.array_equal(rec_w, rec_c):
                mismatches.append(f"i={i} cap={cap}: records differed")
            if sw_w != sw_c:
                mismatches.append(f"i={i} cap={cap}: switched_warm={sw_w} != switched_cold={sw_c}")
            _, _, raise_w = _run_warm_or_cold(
                circ, cap, cold=False, raise_mode=True, monkeypatch=monkeypatch
            )
            _, _, raise_c = _run_warm_or_cold(
                circ, cap, cold=True, raise_mode=True, monkeypatch=monkeypatch
            )
            if raise_w != raise_c:
                mismatches.append(f"i={i} cap={cap}: raise_warm={raise_w} != raise_cold={raise_c}")
    assert not mismatches, f"{len(mismatches)} warm/cold cap mismatches: {mismatches[:10]}"


# ---------------------------------------------------------------------------
# Post-Audit Fix Round Tests (R4 — Hand-Over Term Budget & Pre-Expansion Cap)
# ---------------------------------------------------------------------------


def _four_ccz_six_t_circuit() -> stim.Circuit:
    """4 disjoint CCZ (chi=4096) + noise barrier + 6 commuting T (pauli_sum r=64 -> chi=262,144)."""
    lines = ["H " + " ".join(str(q) for q in range(19) if q != 12)]
    lines += [f"I[CCZ] {3 * i} {3 * i + 1} {3 * i + 2}" for i in range(4)]
    lines.append("Z_ERROR(0.01) 12")
    lines.append("I[T] 13 14 15 16 17 18")
    lines.append("MX 0")
    return stim.Circuit("\n".join(lines))


def _r4_is_under_sanitizer() -> bool:
    return (
        "sanitize" in os.environ.get("CXX", "")
        or bool(os.environ.get("ASAN_OPTIONS"))
        or "libasan" in os.environ.get("LD_PRELOAD", "")
    )


def _run_r4_subprocess_probe(script: str, *, timeout: float = 30.0) -> dict[str, Any]:
    src_dir = str(Path(__file__).resolve().parents[1])
    env = {
        **os.environ,
        "PYTHONPATH": src_dir,
        "PYTHONDONTWRITEBYTECODE": "1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )
    assert proc.returncode == 0, f"subprocess rc={proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_r4_9_disjoint_ccz_default_handover_budget_fast_and_low_mem() -> None:
    """R4 (Finding 15): 9 disjoint CCZ under default settings warns and raises dual-limit error in <1s and <1GB."""
    import re

    under_san = _r4_is_under_sanitizer()
    time_bound = 10.0 if under_san else 1.0
    rss_bound = (2 * 1024**3) if under_san else (1024**3)
    ccz9 = _disjoint_ccz_circuit(9)

    # 1. In-process at batch_size=16: 1 warning mentioning larger max_components, dual-limit error < 1s.
    t0 = time.perf_counter()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sim = MagicsideSimulator(ccz9, batch_size=16, seed=5, _engine="branches")
        with pytest.raises(QueryBudgetExceededError) as exc_info:
            sim.run()
    dt = time.perf_counter() - t0
    assert dt < time_bound, f"ccz(9) B=16 took {dt:.3f}s (bound={time_bound:.1f}s)"
    eng_warns = [w for w in caught if issubclass(w.category, sm.MagicsideEngineWarning)]
    assert len(eng_warns) == 1, f"expected 1 MagicsideEngineWarning, got {len(eng_warns)}"
    wmsg = str(eng_warns[0].message)
    assert "max_components=256" in wmsg, wmsg
    assert re.search(r"(larger|raise|higher)\s+max_components", wmsg, re.IGNORECASE), wmsg
    emsg = str(exc_info.value)
    assert "256" in emsg and "4096" in emsg, f"error must name both limits (256 and 4096): {emsg!r}"
    cnt = sim._branch_counters()
    assert cnt["engine_used"] == "terms"
    assert isinstance(cnt["probe"], dict) and cnt["probe"]["tripped"] is True
    assert cnt["probe"]["limit_value"] == 256

    # 2. Clean fresh subprocess at batch_size=4096: < 1.0 s and VmHWM peak RSS < 1 GB.
    sub_script = """
import json, resource, time, warnings
import stim
from stimside import MagicsideSimulator, simulator_magic as sm
from stimside._magic.query import QueryBudgetExceededError

def _peak_rss_bytes():
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.startswith("VmHWM:"):
                    return int(ln.split()[1]) * 1024
    except OSError:
        pass
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024

lines = [f"H {q}" for q in range(27)] + [f"I[CCZ] {3*i} {3*i+1} {3*i+2}" for i in range(9)] + ["MX 0"]
ccz9 = stim.Circuit("\\n".join(lines))
t0 = time.perf_counter()
exc_type = None
exc_msg = ""
with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    try:
        MagicsideSimulator(ccz9, batch_size=4096, seed=5, _engine="branches").run()
    except Exception as exc:
        exc_type = type(exc).__name__
        exc_msg = str(exc)
dt = time.perf_counter() - t0
eng_warns = [str(w.message) for w in caught if issubclass(w.category, sm.MagicsideEngineWarning)]
print(json.dumps({
    "dt": dt,
    "vm_hwm_bytes": _peak_rss_bytes(),
    "exc_type": exc_type,
    "exc_msg": exc_msg,
    "warn_count": len(eng_warns),
    "warn_msg": eng_warns[0] if eng_warns else "",
}))
"""
    res = _run_r4_subprocess_probe(sub_script, timeout=30.0)
    assert res["exc_type"] == "QueryBudgetExceededError", res
    assert "256" in res["exc_msg"] and "4096" in res["exc_msg"], res
    assert res["warn_count"] == 1, res
    assert "max_components=256" in res["warn_msg"], res
    assert re.search(r"(larger|raise|higher)\s+max_components", res["warn_msg"], re.IGNORECASE), res
    assert res["dt"] < time_bound, f"ccz(9) B=4096 took {res['dt']:.3f}s (bound={time_bound:.1f}s)"
    assert res["vm_hwm_bytes"] < rss_bound, (
        f"ccz(9) B=4096 VmHWM={res['vm_hwm_bytes'] / (1024**2):.1f} MiB >= {rss_bound / (1024**2):.1f} MiB"
    )


def test_r4_pre_fanout_pauli_sum_and_direct_term_budget_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4: pre-fanout pauli_sum cap (4 CCZ + 6 T) and pre-expansion cap on all direct term paths (<1s, <1GB)."""
    under_san = _r4_is_under_sanitizer()
    time_bound = 10.0 if under_san else 1.0
    rss_bound = (2 * 1024**3) if under_san else (1024**3)
    c_4ccz_6t = _four_ccz_six_t_circuit()
    ccz9 = _disjoint_ccz_circuit(9)

    # 1. Pre-fanout pauli_sum guard in-process at batch_size=256 (< 1.0 s).
    t0 = time.perf_counter()
    with pytest.raises(QueryBudgetExceededError) as exc_ps:
        MagicsideSimulator(
            c_4ccz_6t,
            batch_size=256,
            seed=5,
            max_components=4096,
            on_budget_exceeded="raise",
            _engine="terms",
        ).run()
    dt_ps = time.perf_counter() - t0
    assert dt_ps < time_bound, f"4ccz+6t B=256 took {dt_ps:.3f}s (bound={time_bound:.1f}s)"
    assert "4096" in str(exc_ps.value)

    # 2. Pre-fanout pauli_sum guard in fresh subprocess at batch_size=4096 (< 1.0 s, VmHWM < 1 GB; was 24 GiB OOM!).
    sub_ps = """
import json, resource, time
import stim
from stimside import MagicsideSimulator

def _peak_rss_bytes():
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.startswith("VmHWM:"):
                    return int(ln.split()[1]) * 1024
    except OSError:
        pass
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024

lines = ["H " + " ".join(str(q) for q in range(19) if q != 12)]
lines += [f"I[CCZ] {3*i} {3*i+1} {3*i+2}" for i in range(4)]
lines += ["Z_ERROR(0.01) 12", "I[T] 13 14 15 16 17 18", "MX 0"]
c = stim.Circuit("\\n".join(lines))
t0 = time.perf_counter()
exc_type = None
exc_msg = ""
try:
    MagicsideSimulator(
        c, batch_size=4096, seed=5, max_components=4096, on_budget_exceeded="raise", _engine="terms"
    ).run()
except Exception as exc:
    exc_type = type(exc).__name__
    exc_msg = str(exc)
dt = time.perf_counter() - t0
print(json.dumps({"dt": dt, "vm_hwm_bytes": _peak_rss_bytes(), "exc_type": exc_type, "exc_msg": exc_msg}))
"""
    res_ps = _run_r4_subprocess_probe(sub_ps, timeout=30.0)
    assert res_ps["exc_type"] == "QueryBudgetExceededError", res_ps
    assert "4096" in res_ps["exc_msg"], res_ps
    assert res_ps["dt"] < time_bound, f"4ccz+6t B=4096 took {res_ps['dt']:.3f}s (bound={time_bound:.1f}s)"
    assert res_ps["vm_hwm_bytes"] < rss_bound, (
        f"4ccz+6t B=4096 VmHWM={res_ps['vm_hwm_bytes'] / (1024**2):.1f} MiB >= {rss_bound / (1024**2):.1f} MiB"
    )

    # 3. Direct term engine on 9 disjoint CCZ with max_components=4096 across engine, list fallback, and SELECTOR.
    for label, live_eng, fault_mode, bsz in (
        ("live_store_engine", True, "DIRECT", 16),
        ("python_list_fallback", False, "DIRECT", 16),
        ("compiled_selector", True, "SELECTOR", 4),
    ):
        monkeypatch.setattr(sm, "_LIVE_STORE_ENGINE", live_eng)
        t0 = time.perf_counter()
        with pytest.raises(QueryBudgetExceededError) as exc_d:
            MagicsideSimulator(
                ccz9,
                batch_size=bsz,
                seed=5,
                fault_mode=fault_mode,
                max_components=4096,
                on_budget_exceeded="raise",
                _engine="terms",
            ).run()
        dt_d = time.perf_counter() - t0
        assert dt_d < time_bound, f"{label} took {dt_d:.3f}s (bound={time_bound:.1f}s)"
        assert "4096" in str(exc_d.value), label
        # Pre-expansion abort stops at step 4 (chi=32768), never expanding to 8^8=16,777,216 terms.
        assert "16777216" not in str(exc_d.value), f"{label} expanded past pre-expansion cap: {exc_d.value}"


def test_r4_mid_sampling_switch_handover_budget_and_unbudgeted_term_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4: mid-sampling switch honors handover budget (naming both limits); unbudgeted & manual-override term runs stay uncapped."""
    # 1. Mid-sampling switch hand-over exceeding handover budget (2 disjoint CCZ: 4 branches > 2, 64 terms > 16).
    ccz2 = _disjoint_ccz_circuit(2)
    monkeypatch.setattr(sm, "_DEFAULT_HANDOVER_TERM_MAX_COMPONENTS", 16)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sim_sw = MagicsideSimulator(
            ccz2, batch_size=4, seed=5, max_components=2, _engine="branches", _probe=False
        )
        with pytest.raises(QueryBudgetExceededError) as exc_sw:
            sim_sw.run()
    sw_warns = [w for w in caught if issubclass(w.category, sm.MagicsideEngineWarning)]
    assert len(sw_warns) == 1
    emsg = str(exc_sw.value)
    assert "2" in emsg and "16" in emsg, f"switch handover error must name both limits (2 and 16): {emsg!r}"
    monkeypatch.undo()

    # 2. Unbudgeted direct term engine on 5 disjoint CCZ (chi=32,768 > 4096) completes without error.
    ccz5 = _disjoint_ccz_circuit(5)
    sim_t = MagicsideSimulator(ccz5, batch_size=1, seed=5, _engine="terms")
    sim_t.run()
    rec_t = sim_t.get_final_measurement_records()
    assert rec_t.shape == (1, 1)

    # 3. Manual _engine_override="terms"; clear() on branch-requested simulator (no probe trip or switch)
    #    must NOT enforce the 4096 handover budget!
    sim_man = MagicsideSimulator(ccz5, batch_size=1, seed=5, _engine="branches", _probe=False)
    assert sim_man._branch_requested is True
    sim_man._engine_override = "terms"
    sim_man.clear()
    sim_man.run()
    rec_man = sim_man.get_final_measurement_records()
    assert rec_man.shape == (1, 1)
    assert np.array_equal(rec_man, rec_t)


# ---------------------------------------------------------------------------
# Round R10 (third audit): explicit max_components after a hand-over
# ---------------------------------------------------------------------------


def test_r10_2_explicit_max_components_raises_handover_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R10-2: after a probe hand-over the term budget is max(default, explicit max_components).

    2 disjoint CCZ need 64 terms per shot (4 branches). The probe's work limit is lowered so that it
    hands over, as random T circuits do at 14 and 16 qubits; the default budget is lowered to 16.
    """
    ccz2 = _disjoint_ccz_circuit(2)
    ref = MagicsideSimulator(ccz2, batch_size=8, seed=5, _engine="terms")
    ref.run()
    rec_ref = ref.get_final_measurement_records()
    monkeypatch.setattr(sm, "_DEFAULT_PROBE_WORK_LIMIT", 1)
    monkeypatch.setattr(sm, "_DEFAULT_HANDOVER_TERM_MAX_COMPONENTS", 16)

    def run(**kw: Any) -> MagicsideSimulator:
        sim = MagicsideSimulator(ccz2, batch_size=8, seed=5, _engine="branches", **kw)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", sm.MagicsideEngineWarning)
            sim.run()
        return sim

    # max_components covers the 64 terms: the handed-over run finishes, equal to the term engine.
    for mc in (64, 128):
        sim = run(max_components=mc)
        cnt = sim._branch_counters()
        assert cnt["engine_used"] == "terms" and cnt["probe"]["limit"] == "work", (mc, cnt)
        assert np.array_equal(sim.get_final_measurement_records(), rec_ref), mc
    # Otherwise the larger of the two budgets is enforced, and named in the error.
    for kw, budget in (({"max_components": 32}, 32), ({"max_components": 8}, 16), ({}, 16)):
        with pytest.raises(
            QueryBudgetExceededError, match=rf"handover term budget of {budget} terms per shot"
        ):
            run(**kw)


# ---------------------------------------------------------------------------
# Post-Audit Fix Round Tests (R5 — D6 Bit-for-Bit State Merging)
# ---------------------------------------------------------------------------


def test_r5_d6_global_phase_does_not_merge() -> None:
    """R5 (D6): states differing only by a global phase must NOT merge (single-branch and multi-branch)."""
    fx = np.zeros((1, 1), dtype=np.uint64)
    fz = np.zeros((1, 1), dtype=np.uint64)
    pk = np.ones(1, dtype=np.int16)
    xz0 = np.array([[0]], dtype=np.uint64)
    zz0 = np.array([[1]], dtype=np.uint64)
    xx0 = np.array([[1]], dtype=np.uint64)
    z00 = np.zeros((1, 1), dtype=np.uint64)
    xy0 = np.array([[1]], dtype=np.uint64)
    zy0 = np.array([[1]], dtype=np.uint64)
    xz1 = np.array([[0]], dtype=np.uint64)
    zz1 = np.array([[2]], dtype=np.uint64)
    fm1 = np.array([1], dtype=np.uint32)

    with bk.BranchStore(2) as st:
        # 1. Single-branch global phase omega^1 on |00> with empty pending:
        #    -Z0 (e=1, kappa=2) sets w=omega^1 and queues (+Z0, e=7); +Z0 (e=1, kappa=0) cancels pending to empty.
        nd = np.array([0], dtype=np.int64)
        st.batch_step_rotations(
            1, bk.MBR_KIND_T, xz0, zz0, xz0, zz0, np.array([2], np.uint8), np.array([1], np.uint8), fm1, fx, fz, nd, pk
        )
        n_before = st.node_count
        st.batch_step_rotations(
            2, bk.MBR_KIND_T, xz0, zz0, xz0, zz0, np.array([0], np.uint8), np.array([1], np.uint8), fm1, fx, fz, nd, pk
        )
        n_ph = int(nd[0])
        assert n_ph != 0, "global-phase omega^1 state must not merge onto root node 0"
        assert st.node_count == n_before + 1
        assert st.node_info(n_ph)[:2] == (1, 0)
        w_ph = st.node_branches(n_ph)[0][0]
        assert w_ph == pytest.approx(complex(math.sqrt(0.5), math.sqrt(0.5)), abs=1e-15)

        # 2. Multi-branch global phase -1 on a 2-branch node (T(X0) -> T(Y0)):
        #    Applying -Z1 (e=4, kappa=2) then +Z1 (e=4, kappa=0) negates both weights and cancels Z1.
        nd_a = np.array([0], dtype=np.int64)
        st.batch_step_rotations(
            10, bk.MBR_KIND_T, xx0, z00, xx0, z00, np.array([0], np.uint8), np.array([1], np.uint8), fm1, fx, fz, nd_a, pk
        )
        st.batch_step_rotations(
            11, bk.MBR_KIND_T, xy0, zy0, xy0, zy0, np.array([1], np.uint8), np.array([1], np.uint8), fm1, fx, fz, nd_a, pk
        )
        nid_a = int(nd_a[0])
        assert st.node_info(nid_a)[:2] == (2, 1)

        nd_c = np.array([nid_a], dtype=np.int64)
        st.batch_step_rotations(
            12, bk.MBR_KIND_T, xz1, zz1, xz1, zz1, np.array([2], np.uint8), np.array([4], np.uint8), fm1, fx, fz, nd_c, pk
        )
        st.batch_step_rotations(
            13, bk.MBR_KIND_T, xz1, zz1, xz1, zz1, np.array([0], np.uint8), np.array([4], np.uint8), fm1, fx, fz, nd_c, pk
        )
        nid_c = int(nd_c[0])
        assert nid_c != nid_a, "multi-branch state with negated weights must not merge"
        assert st.node_info(nid_c)[:2] == (2, 1)


def test_r5_d6_pending_turn_order_does_not_merge() -> None:
    """R5 (D6): nodes with the same commuting pending turns in different order must NOT merge."""
    fx = np.zeros((1, 1), dtype=np.uint64)
    fz = np.zeros((1, 1), dtype=np.uint64)
    pk = np.ones(1, dtype=np.int16)
    xx0 = np.array([[1]], dtype=np.uint64)
    xx1 = np.array([[2]], dtype=np.uint64)
    z00 = np.zeros((1, 1), dtype=np.uint64)
    k0 = np.array([0], dtype=np.uint8)
    e1 = np.array([1], dtype=np.uint8)
    fm1 = np.array([1], dtype=np.uint32)

    with bk.BranchStore(2) as st:
        # Path A: T(X0) then T(X1) -> pending [X0, X1]
        nd_a = np.array([0], dtype=np.int64)
        st.batch_step_rotations(1, bk.MBR_KIND_T, xx0, z00, xx0, z00, k0, e1, fm1, fx, fz, nd_a, pk)
        st.batch_step_rotations(2, bk.MBR_KIND_T, xx1, z00, xx1, z00, k0, e1, fm1, fx, fz, nd_a, pk)

        # Path B: T(X1) then T(X0) -> pending [X1, X0]
        nd_b = np.array([0], dtype=np.int64)
        st.batch_step_rotations(3, bk.MBR_KIND_T, xx1, z00, xx1, z00, k0, e1, fm1, fx, fz, nd_b, pk)
        st.batch_step_rotations(4, bk.MBR_KIND_T, xx0, z00, xx0, z00, k0, e1, fm1, fx, fz, nd_b, pk)

        assert int(nd_a[0]) != int(nd_b[0]), "differently ordered pending turns must not merge"
        assert st.node_info(int(nd_a[0]))[:2] == (1, 2)
        assert st.node_info(int(nd_b[0]))[:2] == (1, 2)


def test_r5_d6_signed_zero_does_not_merge_and_bit_identical_merges() -> None:
    """R5 (D6): (+1.0, -0.0) must NOT merge onto (+1.0, +0.0); exact bit-identical states DO merge."""
    fx = np.zeros((1, 1), dtype=np.uint64)
    fz = np.zeros((1, 1), dtype=np.uint64)
    pk = np.ones(1, dtype=np.int16)
    xz0 = np.array([[0]], dtype=np.uint64)
    zz0 = np.array([[1]], dtype=np.uint64)
    xx0 = np.array([[1]], dtype=np.uint64)
    z00 = np.zeros((1, 1), dtype=np.uint64)
    xy0 = np.array([[1]], dtype=np.uint64)
    zy0 = np.array([[1]], dtype=np.uint64)
    fm1 = np.array([1], dtype=np.uint32)

    with bk.BranchStore(2) as st:
        w_root = st.node_branches(0)[0][0]
        assert w_root == 1.0 and math.copysign(1.0, w_root.imag) == 1.0

        # 1. Signed zero: applying (-Z0, e=4) twice yields cmul((-1,+0), (-1,+0)) = (+1.0, -0.0)
        #    with empty pending (4+4)&7 == 0. Byte-exact memcmp must keep it distinct from root node 0!
        nd_sz = np.array([0], dtype=np.int64)
        st.batch_step_rotations(
            1, bk.MBR_KIND_T, xz0, zz0, xz0, zz0, np.array([2], np.uint8), np.array([4], np.uint8), fm1, fx, fz, nd_sz, pk
        )
        n_before = st.node_count
        st.batch_step_rotations(
            2, bk.MBR_KIND_T, xz0, zz0, xz0, zz0, np.array([2], np.uint8), np.array([4], np.uint8), fm1, fx, fz, nd_sz, pk
        )
        nid_sz = int(nd_sz[0])
        assert nid_sz != 0, "weight (+1.0, -0.0) must not merge onto root node 0 with (+1.0, +0.0)"
        assert st.node_count == n_before + 1
        assert st.node_info(nid_sz)[:2] == (1, 0)
        w_sz = st.node_branches(nid_sz)[0][0]
        assert w_sz == 1.0
        assert math.copysign(1.0, w_sz.real) == 1.0
        assert math.copysign(1.0, w_sz.imag) == -1.0

    # 2. Bit-identical single-branch merge: T(X0) then T_DAG(X0) returns to root node 0 (node_count == 2).
    with bk.BranchStore(2) as st:
        nd = np.array([0], dtype=np.int64)
        st.batch_step_rotations(
            1, bk.MBR_KIND_T, xx0, z00, xx0, z00, np.array([0], np.uint8), np.array([1], np.uint8), fm1, fx, fz, nd, pk
        )
        st.batch_step_rotations(
            2, bk.MBR_KIND_T, xx0, z00, xx0, z00, np.array([0], np.uint8), np.array([7], np.uint8), fm1, fx, fz, nd, pk
        )
        assert int(nd[0]) == 0 and st.node_count == 2

        # 3. Bit-identical multi-branch merge: two distinct event-ID paths producing identical 2-branch node merge.
        nd_a = np.array([0], dtype=np.int64)
        st.batch_step_rotations(
            10, bk.MBR_KIND_T, xx0, z00, xx0, z00, np.array([0], np.uint8), np.array([1], np.uint8), fm1, fx, fz, nd_a, pk
        )
        st.batch_step_rotations(
            11, bk.MBR_KIND_T, xy0, zy0, xy0, zy0, np.array([1], np.uint8), np.array([1], np.uint8), fm1, fx, fz, nd_a, pk
        )
        nodes_after_a = st.node_count

        nd_b = np.array([0], dtype=np.int64)
        st.batch_step_rotations(
            20, bk.MBR_KIND_T, xx0, z00, xx0, z00, np.array([0], np.uint8), np.array([1], np.uint8), fm1, fx, fz, nd_b, pk
        )
        st.batch_step_rotations(
            21, bk.MBR_KIND_T, xy0, zy0, xy0, zy0, np.array([1], np.uint8), np.array([1], np.uint8), fm1, fx, fz, nd_b, pk
        )
        assert int(nd_b[0]) == int(nd_a[0]) and st.node_count == nodes_after_a


def test_r5_d6_store_history_determinism(monkeypatch: pytest.MonkeyPatch) -> None:
    """R5 (D6): warm, cold (cap 0), and tiny (cap 50) stores yield bit-identical records on noisy & leaky circuits."""
    circ_noisy = stim.Circuit("""
        R 0 1 2 3 4 5
        H 0 1 2 3 4 5
        DEPOLARIZE1(0.05) 0 1 2 3 4 5
        I[T] 0 2 4
        CX 0 1 2 3 4 5
        DEPOLARIZE2(0.05) 0 1 2 3 4 5
        I[CCZ] 0 2 4
        H 0 1 2 3 4 5
        I[T_DAG] 1 3 5
        CX 1 2 3 4
        M(0.02) 0 1 2 3 4 5
    """)
    circ_leaky = stim.Circuit("""
        R 0 1 2 3 4
        H 0 1 2 3 4
        I[LEAKAGE_TRANSITION_1: (0.12, U-->2)] 0 1 2 3 4
        DEPOLARIZE1(0.05) 0 1 2 3 4
        I[CCZ] 0 1 2
        CX 2 3 3 4
        I[T] 3 4
        H 0 1 2 3 4
        M[LEAKAGE_PROJECTION_Z: (0.9, 2)] 0 1 2 3 4
    """)

    for label, circ, make_oh in (
        ("noisy_6q", circ_noisy, lambda: None),
        ("leaky_fast_false", circ_leaky, lambda: LeakageUint8Magic(fast_leakage=False)),
        ("leaky_fast_true", circ_leaky, lambda: LeakageUint8Magic(fast_leakage=True)),
    ):
        outs: dict[int, np.ndarray] = {}
        for cap in (3_000_000, 0, 50):
            monkeypatch.setattr(sm, "_BRANCH_STORE_MAX_NODES", cap)
            sim = MagicsideSimulator(
                circ, op_handler=make_oh(), batch_size=64, seed=505, _engine="branches", _probe=False
            )
            batches = []
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                for b in range(6):
                    if b:
                        sim.clear()
                    sim.run()
                    batches.append(sim.get_final_measurement_records().copy())
            outs[cap] = np.concatenate(batches, axis=0)
        assert np.array_equal(outs[3_000_000], outs[0]), f"{label}: warm vs cold mismatch"
        assert np.array_equal(outs[3_000_000], outs[50]), f"{label}: warm vs tiny-cap mismatch"


def test_r6_skipped_gate_inverse_sign_direct() -> None:
    """R6(d): skipping non-self-inverse Cliffords (S, SPP, ISWAP) uses exact inverse quarter-turn signs."""
    from stimside.op_handlers.abstract_op_handler import CompiledOpHandler

    class _SkipNamedGateOnShot0(CompiledOpHandler[Any]):
        def __init__(self, target_op_name: str, batch_size: int) -> None:
            self._target_op_name = target_op_name
            self._mask = np.ones((1, batch_size), dtype=np.bool_)
            self._mask[0, 0] = False

        def handle_op(self, op: stim.CircuitInstruction, sss: Any) -> None:
            if op.name == self._target_op_name:
                sss.do_conditional_clifford(op, condition_met_mask=self._mask)
            else:
                sss._do_bare_instruction(op)

        def clear(self) -> None:
            return

    def _run_pair(circ: stim.Circuit, skip_op: str, *, seed: int = 601) -> tuple[MagicsideSimulator, MagicsideSimulator]:
        sim_b = MagicsideSimulator(
            circ,
            compiled_op_handler=_SkipNamedGateOnShot0(skip_op, 2),
            batch_size=2,
            seed=seed,
            _engine="branches",
            _probe=False,
        )
        sim_t = MagicsideSimulator(
            circ,
            compiled_op_handler=_SkipNamedGateOnShot0(skip_op, 2),
            batch_size=2,
            seed=seed,
            _engine="terms",
            _lockstep=True,
        )
        sim_b.run()
        sim_t.run()
        cnt = sim_b._branch_counters()
        assert cnt["engine_used"] == "branches" and cnt["switched_batches"] == 0
        return sim_b, sim_t

    ket0 = np.array([1.0, 0.0], dtype=np.complex128)
    ket00 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.complex128)
    ket01_le = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.complex128)  # q0=0, q1=1 in little-endian

    # 1. Direct S 0 skip on R 0; H 0; S 0; H 0; M 0 (and pre-measurement statevector).
    # Skipping S leaves |+> -> H -> |0> (M 0 == 0 deterministically); flip=0 mutant yields S^2 |+> = |-> -> M 0 == 1.
    c_s_meas = stim.Circuit("R 0\nH 0\nS 0\nH 0\nM 0\n")
    sim_b, sim_t = _run_pair(c_s_meas, "S")
    recs_b, recs_t = sim_b.get_final_measurement_records(), sim_t.get_final_measurement_records()
    assert bool(recs_b[0, 0]) is False, f"Expected deterministic M 0 == 0 on skipped S shot, got {recs_b[0, 0]}"
    assert np.array_equal(recs_b, recs_t)
    assert _phase_aligned_diff(sim_b.state_vector(0, endian="little", normalize=True), ket0) < 1e-12
    for s in (0, 1):
        assert _phase_aligned_diff(
            sim_b.state_vector(s, endian="little", normalize=True),
            sim_t.state_vector(s, endian="little", normalize=True),
        ) < 1e-12

    c_s_sv = stim.Circuit("R 0\nH 0\nS 0\nH 0\n")
    sim_b_sv, sim_t_sv = _run_pair(c_s_sv, "S")
    assert _phase_aligned_diff(sim_b_sv.state_vector(0, endian="little", normalize=True), ket0) < 1e-12
    for s in (0, 1):
        assert _phase_aligned_diff(
            sim_b_sv.state_vector(s, endian="little", normalize=True),
            sim_t_sv.state_vector(s, endian="little", normalize=True),
        ) < 1e-12

    # 2. Non-self-inverse SPP (1-qubit SPP Z0 and 2-qubit SPP Z0*Z1) skipped on shot 0.
    c_spp1 = stim.Circuit("R 0\nH 0\nSPP Z0\nH 0\nM 0\n")
    sim_b_p1, sim_t_p1 = _run_pair(c_spp1, "SPP", seed=602)
    recs_b_p1, recs_t_p1 = sim_b_p1.get_final_measurement_records(), sim_t_p1.get_final_measurement_records()
    assert bool(recs_b_p1[0, 0]) is False
    assert np.array_equal(recs_b_p1, recs_t_p1)
    assert _phase_aligned_diff(sim_b_p1.state_vector(0, endian="little", normalize=True), ket0) < 1e-12
    for s in (0, 1):
        assert _phase_aligned_diff(
            sim_b_p1.state_vector(s, endian="little", normalize=True),
            sim_t_p1.state_vector(s, endian="little", normalize=True),
        ) < 1e-12

    c_spp2 = stim.Circuit("R 0 1\nH 0\nSPP Z0*Z1\nH 0\nM 0 1\n")
    sim_b_p2, sim_t_p2 = _run_pair(c_spp2, "SPP", seed=603)
    recs_b_p2, recs_t_p2 = sim_b_p2.get_final_measurement_records(), sim_t_p2.get_final_measurement_records()
    assert list(recs_b_p2[0]) == [False, False]
    assert np.array_equal(recs_b_p2, recs_t_p2)
    assert _phase_aligned_diff(sim_b_p2.state_vector(0, endian="little", normalize=True), ket00) < 1e-12
    for s in (0, 1):
        assert _phase_aligned_diff(
            sim_b_p2.state_vector(s, endian="little", normalize=True),
            sim_t_p2.state_vector(s, endian="little", normalize=True),
        ) < 1e-12

    # 3. Non-self-inverse 2-qubit Clifford ISWAP 0 1 skipped on shot 0 (ISWAP^2 != I on |0+>).
    # Skipping ISWAP leaves |0+> -> H 1 -> |00> (M 0 1 == [0, 0]); ISWAP^2 |0+> = |0-> -> H 1 -> |01>.
    c_iswap_meas = stim.Circuit("R 0 1\nH 1\nISWAP 0 1\nH 1\nM 0 1\n")
    sim_b_iw, sim_t_iw = _run_pair(c_iswap_meas, "ISWAP", seed=604)
    recs_b_iw, recs_t_iw = sim_b_iw.get_final_measurement_records(), sim_t_iw.get_final_measurement_records()
    assert list(recs_b_iw[0]) == [False, False]
    assert np.array_equal(recs_b_iw, recs_t_iw)
    assert _phase_aligned_diff(sim_b_iw.state_vector(0, endian="little", normalize=True), ket00) < 1e-12
    for s in (0, 1):
        assert _phase_aligned_diff(
            sim_b_iw.state_vector(s, endian="little", normalize=True),
            sim_t_iw.state_vector(s, endian="little", normalize=True),
        ) < 1e-12

    c_iswap_sv = stim.Circuit("R 0 1\nX 1\nISWAP 0 1\n")
    sim_b_iw_sv, sim_t_iw_sv = _run_pair(c_iswap_sv, "ISWAP", seed=605)
    assert _phase_aligned_diff(sim_b_iw_sv.state_vector(0, endian="little", normalize=True), ket01_le) < 1e-12
    for s in (0, 1):
        assert _phase_aligned_diff(
            sim_b_iw_sv.state_vector(s, endian="little", normalize=True),
            sim_t_iw_sv.state_vector(s, endian="little", normalize=True),
        ) < 1e-12


# ---------------------------------------------------------------------------
# Item R8 — Low-Severity Cleanups (Findings 9b, 10, 11a, 11c, 12d)
# ---------------------------------------------------------------------------


def test_r8_untagged_detector_reaches_custom_handler_when_early_stop_off() -> None:
    """R8 (Finding 10): untagged DETECTOR reaches custom handle_op when early stop is off, and still parks when on."""
    from stimside.op_handlers.abstract_op_handler import CompiledOpHandler

    class _DetectorRecorder(CompiledOpHandler[Any]):
        def __init__(self) -> None:
            self.detectors_seen: list[str] = []

        def handle_op(self, op: stim.CircuitInstruction, sss: Any) -> None:
            if op.name == "DETECTOR":
                self.detectors_seen.append(str(op))
            sss._do_bare_instruction(op)

        def clear(self) -> None:
            return

    circ = stim.Circuit("""
        R 0
        X_ERROR(0.5) 0
        M 0
        DETECTOR rec[-1]
        H 0
        I[T] 0
        H 0
        M 0
    """)
    for eng in ("terms", "branches"):
        h = _DetectorRecorder()
        sim = MagicsideSimulator(
            circ,
            compiled_op_handler=h,
            batch_size=32,
            seed=801,
            _engine=eng,
            _probe=False,
        )
        sim.run()
        assert len(h.detectors_seen) == 1, (
            f"engine={eng}: expected untagged DETECTOR to reach custom handler when _postselected_detectors=None"
        )

    # When _postselected_detectors IS set, early stop still intercepts DETECTOR and parks fired shots.
    for eng in ("terms", "branches"):
        sim_es = MagicsideSimulator(
            circ,
            batch_size=64,
            seed=802,
            _engine=eng,
            _probe=False,
            _postselected_detectors=[0],
        )
        sim_es.run()
        dets = sim_es.get_detector_flips()
        fired = int(dets[:, 0].sum())
        assert fired > 0
        assert sim_es._parked_shots == fired
        if eng == "branches":
            assert sim_es._branch_counters()["parked_shots"] == fired


def test_r8_failed_prefix_check_does_not_increment_switched_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    """R8 (Finding 11a): a rejected batch switch whose lockstep prefix check raises must not increment switched_batches."""
    circ = stim.Circuit("""
        R 0 1 2 3 4
        H 0 1 2 3 4
        I[T] 0
        H 0
        M 0
        I[T] 1 2 3 4
        CX 1 2 3 4 2 3
        H 1 2 3 4
        I[T] 1 2 3 4
        H 1 2 3 4
        M 1 2 3 4
    """)
    sim = MagicsideSimulator(circ, batch_size=16, seed=7, max_components=2, _engine="branches", _probe=False)
    orig_proj = sm.MagicsideSimulator._project_substep_batch

    def _broken_proj(self_s: MagicsideSimulator, rec: Any, *, negate_cmp: bool = False) -> np.ndarray:
        out = orig_proj(self_s, rec, negate_cmp=negate_cmp)
        if self_s._branch_fallback_batch_active and len(self_s._measurement_columns) == 0:
            return ~out
        return out

    monkeypatch.setattr(sm.MagicsideSimulator, "_project_substep_batch", _broken_proj)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", sm.MagicsideEngineWarning)
        with pytest.raises(RuntimeError, match="Lockstep prefix mismatch"):
            sim.run()
    assert sim._finished_running_circuit is False
    assert sim._branch_counters()["switched_batches"] == 0


def test_r8_unseeded_probe_preserves_non_pcg64_bit_generator() -> None:
    """R8 (Finding 11c): unseeded probe (both passing and tripping) preserves non-PCG64 bit generators (e.g. MT19937)."""
    # 1. Probe-passing circuit with batch_size=64 (exercises in-place probe path where use_fast_runner is False).
    c_pass = stim.Circuit("""
        R 0 1 2
        H 0 1 2
        DEPOLARIZE1(0.05) 0 1 2
        I[T] 0 1
        CX 0 1 1 2
        H 0 1 2
        M 0 1 2
    """)
    sim_p = MagicsideSimulator(c_pass, batch_size=64, seed=None, _engine="branches", _probe=True)
    sim_p.np_rng = np.random.Generator(np.random.MT19937(12345))
    sim_p.run()
    assert type(sim_p.np_rng.bit_generator) is np.random.MT19937
    assert sim_p._branch_counters()["engine_used"] == "branches"

    sim_ref_b = MagicsideSimulator(c_pass, batch_size=64, seed=None, _engine="branches", _probe=False)
    sim_ref_b.np_rng = np.random.Generator(np.random.MT19937(12345))
    sim_ref_b.run()
    assert np.array_equal(sim_p.get_final_measurement_records(), sim_ref_b.get_final_measurement_records())

    # 2. Probe-tripping circuit (rand_n10 at default cap 256) with non-PCG64 bit generators (MT19937 and Philox).
    c_trip = _random_t_cx(n=10, layers=12, p_t=0.25, seed=7, p_noise=0.002)
    for bg_cls in (np.random.MT19937, np.random.Philox):
        sim_t_probe = MagicsideSimulator(c_trip, batch_size=16, seed=None, _engine="branches", _probe=True)
        sim_t_probe.np_rng = np.random.Generator(bg_cls(12345))
        with warnings.catch_warnings(record=True) as wlog:
            warnings.simplefilter("always")
            sim_t_probe.run()
        assert any(issubclass(w.category, sm.MagicsideEngineWarning) for w in wlog)
        assert type(sim_t_probe.np_rng.bit_generator) is bg_cls
        assert sim_t_probe._branch_counters()["engine_used"] == "terms"

        sim_ref_t = MagicsideSimulator(c_trip, batch_size=16, seed=None, _engine="terms")
        sim_ref_t.np_rng = np.random.Generator(bg_cls(12345))
        sim_ref_t.run()
        assert np.array_equal(
            sim_t_probe.get_final_measurement_records(),
            sim_ref_t.get_final_measurement_records(),
        )


def test_r8_last_budget_branches_reset_on_arm_and_clear_preserved_on_disarm() -> None:
    """R8 (Finding 12d): last_budget_branches resets on arming (work_limit > 0) and clear(), preserved on disarm (0)."""
    with bk.BranchStore(n_qubits=4, max_components=2) as st:
        fx = np.zeros((1, 1), dtype=np.uint64)
        fz = np.zeros((1, 1), dtype=np.uint64)
        nodes = np.zeros(1, dtype=np.int64)
        peaks = np.ones(1, dtype=np.int16)
        # Queue 3 non-trivial pending T turns (X0, X1, X2); stabilizer rank of |T>^{\otimes 3} is 3 > cap 2.
        rot_x = np.array([[1], [2], [4]], dtype=np.uint64)
        rot_z = np.zeros((3, 1), dtype=np.uint64)
        rot_k = np.zeros(3, dtype=np.uint8)
        rot_e = np.array([1, 1, 1], dtype=np.uint8)
        rot_fm = np.array([1, 2, 4], dtype=np.uint32)
        mx = np.zeros(1, dtype=np.uint64)
        mz = np.array([7], dtype=np.uint64)  # Z0 * Z1 * Z2 anticommutes with X0, X1, X2
        out_p1 = np.zeros(1, dtype=np.float64)

        def _trigger_budget() -> int:
            nodes[0] = 0
            peaks[0] = 1
            st.batch_step_rotations(
                1, bk.MBR_KIND_T, rot_x, rot_z, rot_x, rot_z, rot_k, rot_e, rot_fm, fx, fz, nodes, peaks
            )
            with pytest.raises(bk.BranchBudgetError):
                st.batch_step_peek(2, mx, mz, 0, fx, fz, nodes, out_p1)
            _, lb = st.work_info()
            assert lb > 2, f"Expected last_budget_branches > 2 after BranchBudgetError, got {lb}"
            return lb

        _trigger_budget()

        # Arming (work_limit > 0) MUST reset last_budget_branches to 0.
        st.set_work_limit(1000)
        _, lb_armed = st.work_info()
        assert lb_armed == 0, f"Expected set_work_limit(1000) to reset last_budget_branches, got {lb_armed}"

        # Trigger again, then disarm (work_limit == 0): MUST preserve last_budget_branches for post-probe reads.
        lb2 = _trigger_budget()
        st.set_work_limit(0)
        _, lb_disarmed = st.work_info()
        assert lb_disarmed == lb2 and lb_disarmed > 2, (
            f"Expected set_work_limit(0) to preserve last_budget_branches={lb2}, got {lb_disarmed}"
        )

        # clear() MUST reset last_budget_branches to 0.
        st.clear()
        _, lb_cleared = st.work_info()
        assert lb_cleared == 0, f"Expected store.clear() to reset last_budget_branches, got {lb_cleared}"


def test_r8_bench_harness_term_row_reports_cumulative_parked_shots(tmp_path: Path) -> None:
    """R8 (Finding 9b): bench_branch_p1_p3.py term rows report cumulative parked_shots across all batches."""
    src_dir = Path(__file__).resolve().parents[1]
    bench_script = Path(__file__).resolve().parents[2] / "benchmarks" / "bench_branch_p1_p3.py"
    if not bench_script.is_file():
        pytest.skip("benchmarks/ directory not present (wheel-only install)")

    stim_file = tmp_path / "r8_early_stop.stim"
    stim_file.write_text(
        "R 0\nX_ERROR(0.75) 0\nM 0\nDETECTOR rec[-1]\nH 0\nI[T] 0\nH 0\nM 0\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(src_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "OMP_NUM_THREADS": "1",
    }
    B = 32
    n_batches = 3
    total_shots = B * n_batches
    for eng in ("terms", "branches"):
        cfg = {
            "figure": "r8_test",
            "workload_id": "r8_early_stop",
            "workload": {"kind": "file", "path": str(stim_file)},
            "engine": eng,
            "batch_size": B,
            "batches": n_batches,
            "seed": 77,
            "early_stop": True,
            "probe": False,
        }
        proc = subprocess.run(
            [sys.executable, "-B", str(bench_script), "--worker-json", json.dumps(cfg)],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, f"eng={eng} rc={proc.returncode}\n{proc.stdout}\n{proc.stderr}"
        row = json.loads(proc.stdout.strip().splitlines()[-1])
        expected_parked = total_shots - int(row["metrics"]["accepted"])
        assert expected_parked > B, f"Test circuit should park > {B} shots over {n_batches} batches, got {expected_parked}"
        assert int(row["metrics"]["parked_shots"]) == expected_parked, (
            f"eng={eng}: expected cumulative parked_shots={expected_parked}, got {row['metrics']['parked_shots']}"
        )


