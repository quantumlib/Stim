"""Thin Python batch adapter over the native C++ stabilizer-branch store (`_native.branch_kernels`)."""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
import threading
from typing import Any, Callable, Literal, Sequence
import weakref

import numpy as np
from numpy.typing import NDArray
import stim  # type: ignore[import-untyped]

from stimside._magic.channels import compile_clifford_factors, compile_pauli_product
from stimside._magic.phase_qfe import (
    ImpossiblePostselectionError,
    PhaseQFEComponent,
    apply_reference_tableau_to_statevector,
)
from stimside._magic.query import QueryBudgetExceededError
from stimside._magic.statevector import _apply_pauli_to_dense_le
from stimside._native import branch_kernels as bk
from stimside.util.bitwords import n_words_for_qubits, pauli_multiply, words_any_nonzero
from stimside.util.reference_chp import ReferenceCHPTableau

_DEFAULT_STORE_MAX_NODES: int = bk._BRANCH_STORE_MAX_NODES  # 300_000
_BRANCH_STORE_MAX_NODES: int = _DEFAULT_STORE_MAX_NODES
_DEFAULT_STORE_MAX_BYTES: int = bk._BRANCH_STORE_MAX_BYTES  # 512 MiB
_BRANCH_STORE_MAX_BYTES: int = _DEFAULT_STORE_MAX_BYTES
_FRAME_TRIE_ENTRY_BYTES: int = 256
_EVENT_ENTRY_OVERHEAD_BYTES: int = 256

_CCZ_FLIP_MASKS: NDArray[np.uint32] = np.array([1, 2, 4, 3, 5, 6, 7], dtype=np.uint32)
_T_FLIP_MASKS: NDArray[np.uint32] = np.array([1], dtype=np.uint32)
_CCZ_EXPS: NDArray[np.uint8] = np.array([1, 1, 1, 7, 7, 7, 1], dtype=np.uint8)
_T_EXPS: NDArray[np.uint8] = np.array([1], dtype=np.uint8)
_TDAG_EXPS: NDArray[np.uint8] = np.array([7], dtype=np.uint8)
_CCZ_FLIP_MASKS_PTR, _T_FLIP_MASKS_PTR = int(_CCZ_FLIP_MASKS.ctypes.data), int(_T_FLIP_MASKS.ctypes.data)
_CCZ_EXPS_PTR, _T_EXPS_PTR, _TDAG_EXPS_PTR = (
    int(_CCZ_EXPS.ctypes.data), int(_T_EXPS.ctypes.data), int(_TDAG_EXPS.ctypes.data)
)
_RESET_KICK: dict[str, Literal["X", "Z"]] = {"Z": "X", "Y": "X", "X": "Z"}

_CUMULATIVE_SCALAR_KEYS: tuple[str, ...] = (
    "store_clears", "resolve_calls", "splits", "subcache_hits",
    "subcache_misses", "meas_definite", "meas_absorbed", "meas_forked",
)
_FAULT_KEYS: tuple[str, ...] = ("pauli_faults", "skipped_gates", "skipped_cczs", "shots_with_fault")


def _bool_contig(arr: NDArray[np.bool_] | None) -> tuple[NDArray[np.bool_] | None, int]:
    if arr is None:
        return None, 0
    c = arr if (type(arr) is np.ndarray and arr.dtype == np.bool_ and arr.flags.c_contiguous) else np.ascontiguousarray(arr, dtype=np.bool_)
    return c, int(c.ctypes.data)


def _resolve_cap(sim_cap: int | None, default: int, mod_cap: int, bk_cap: int) -> int:
    if sim_cap is not None and int(sim_cap) != default:
        return int(sim_cap)
    if int(mod_cap) != default:
        return int(mod_cap)
    if int(bk_cap) != default:
        return int(bk_cap)
    return default if sim_cap is None else int(sim_cap)


def effective_store_max_nodes(sim_cap: int | None = None) -> int:
    return _resolve_cap(sim_cap, _DEFAULT_STORE_MAX_NODES, _BRANCH_STORE_MAX_NODES, bk._BRANCH_STORE_MAX_NODES)


def effective_store_max_bytes(sim_cap: int | None = None) -> int:
    return _resolve_cap(sim_cap, _DEFAULT_STORE_MAX_BYTES, _BRANCH_STORE_MAX_BYTES, bk._BRANCH_STORE_MAX_BYTES)


def _payload_nbytes(val: Any) -> int:
    if val is None or isinstance(val, (int, float, bool, str)):
        return 0
    if isinstance(val, np.ndarray):
        return int(val.nbytes) + 112
    if isinstance(val, (tuple, list)):
        return 64 + sum(_payload_nbytes(x) for x in val)
    return 64


def empty_retired_counters() -> dict[str, Any]:
    return {
        **{k: 0 for k in _CUMULATIVE_SCALAR_KEYS},
        "transitions_new": {name: 0 for name in bk.MBR_KIND_NAMES},
        "transitions_hit": {name: 0 for name in bk.MBR_KIND_NAMES},
    }


def copy_retired_counters(src: dict[str, Any]) -> dict[str, Any]:
    return {
        **{k: int(src[k]) for k in _CUMULATIVE_SCALAR_KEYS},
        "transitions_new": dict(src["transitions_new"]),
        "transitions_hit": dict(src["transitions_hit"]),
    }


def accumulate_retired_counters(dst: dict[str, Any], snap: dict[str, Any], *, extra_clears: int = 0) -> None:
    for k in _CUMULATIVE_SCALAR_KEYS:
        dst[k] = int(dst[k]) + int(snap[k])
    dst["store_clears"] = int(dst["store_clears"]) + int(extra_clears)
    for dkey in ("transitions_new", "transitions_hit"):
        for name in bk.MBR_KIND_NAMES:
            dst[dkey][name] = int(dst[dkey][name]) + int(snap[dkey][name])


def empty_faults_realized() -> dict[str, int]:
    return {k: 0 for k in _FAULT_KEYS}


class _StoreOwnerToken:
    """Weakly-referenced ownership token held by each `MagicsideSimulator`."""


_FORK_POISON_MSG = "BranchStore was forked while busy in another thread"


class _PoisonedNativeStore:
    """Sentinel replacing `native` in a forked child when another thread was inside C++ at fork."""

    def __getattr__(self, _name: str) -> Any:
        raise RuntimeError(_FORK_POISON_MSG)

    def close(self) -> None:
        return None


_FORK_STORES: weakref.WeakSet[_SharedBranchStore] = weakref.WeakSet()


def _reinit_branch_stores_in_child() -> None:
    for store in list(_FORK_STORES):
        store._reinit_after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reinit_branch_stores_in_child)


class _SharedBranchStore:
    """Thread-safe shared wrapper over `bk.BranchStore` with hash-consed frames and event cache."""

    def __init__(self, n_qubits: int, max_components: int = 0) -> None:
        self.lock = threading.RLock()
        self._busy = False
        self._busy_tid = 0
        self._fork_poisoned = False
        self.n_qubits = int(n_qubits)
        self.nw = n_words_for_qubits(self.n_qubits)
        self.max_components = int(max_components)
        self.native = bk.BranchStore(self.n_qubits, max_components=self.max_components)
        self._owners: weakref.WeakSet[_StoreOwnerToken] = weakref.WeakSet()
        self.frame_trie: dict[tuple[int, Any], int] = {}
        self._next_frame_id = 1
        self.event_ids: dict[Any, int] = {}
        self.event_data: dict[int, Any] = {}
        self.pauli_eids: dict[tuple[bytes, bytes, int], int] = {}
        self.pauli_event_cache: dict[Any, tuple[int, Any]] = {}
        self._next_event_id = 1
        self._py_bytes = 0
        _FORK_STORES.add(self)

    def _reinit_after_fork(self) -> None:
        self.lock = threading.RLock()
        if self._busy and self._busy_tid != threading.get_ident():
            self._fork_poisoned, self._busy, self._busy_tid = True, False, 0
            if isinstance(self.native, bk.BranchStore):
                self.native._handle = 0
            self.native = _PoisonedNativeStore()  # type: ignore[assignment]
        elif not self._busy:
            self._busy_tid = 0

    def _check_not_poisoned(self) -> None:
        if self._fork_poisoned:
            raise RuntimeError(_FORK_POISON_MSG)

    def _run_unlocked(self, fn: Callable[..., Any], *args: Any, translate_budget: bool = False, **kwargs: Any) -> Any:
        self._check_not_poisoned()
        prev_busy, prev_tid = self._busy, self._busy_tid
        self._busy, self._busy_tid = True, threading.get_ident()
        try:
            return fn(*args, **kwargs)
        except bk.BranchBudgetError as exc:
            if translate_budget:
                raise QueryBudgetExceededError(str(exc)) from exc
            raise
        finally:
            self._busy, self._busy_tid = prev_busy, prev_tid

    def call_native(self, method_name: str, *args: Any, **kwargs: Any) -> Any:
        """Invoke a `BranchStore` method under lock with fork-busy tracking and budget translation."""
        with self.lock:
            return self._run_unlocked(
                getattr(self.native, method_name), *args, translate_budget=True, **kwargs
            )

    def register_owner(self, token: _StoreOwnerToken) -> None:
        with self.lock:
            self._owners.add(token)

    def owner_count(self) -> int:
        with self.lock:
            return len(self._owners)

    def set_max_components(self, max_components: int) -> None:
        mc = int(max_components)
        with self.lock:
            if mc != self.max_components:
                self._run_unlocked(self.native.set_max_components, mc)
                self.max_components = mc

    def set_work_limit(self, limit: int) -> None:
        self.call_native("set_work_limit", int(limit))

    def work_info(self) -> tuple[int, int]:
        return self.call_native("work_info")

    def clear_inplace(self) -> None:
        """Reset trie and Python caches in-place (caller must verify sole ownership at batch start)."""
        def _clear() -> None:
            self.native.clear()
            self.frame_trie.clear()
            self._next_frame_id = 1
            self.event_ids.clear()
            self.event_data.clear()
            self.pauli_eids.clear()
            self.pauli_event_cache.clear()
            self._next_event_id = 1
            self._py_bytes = 0

        with self.lock:
            self._run_unlocked(_clear)

    def _intern_frame_edge(self, edge: tuple[int, Any]) -> int:
        nxt = self.frame_trie.get(edge)
        if nxt is None:
            nxt = self._next_frame_id
            self._next_frame_id += 1
            self.frame_trie[edge] = nxt
            self._py_bytes += _FRAME_TRIE_ENTRY_BYTES
        return nxt

    def advance_frame(self, frame_id: int, step_key: Any) -> int:
        with self.lock:
            self._check_not_poisoned()
            return self._intern_frame_edge((frame_id, step_key))

    def advance_frame_unitaries(
        self, frame_id: int, canon: str, grps: Sequence[tuple[int, ...]]
    ) -> int:
        fid = frame_id
        with self.lock:
            self._check_not_poisoned()
            for g in grps:
                fid = self._intern_frame_edge((fid, ("U", canon, g)))
            return fid

    def get_or_compile_event(self, event_key: Any, compile_fn: Callable[[], Any]) -> tuple[int, Any]:
        with self.lock:
            self._check_not_poisoned()
            eid = self.event_ids.get(event_key)
            if eid is not None:
                return eid, self.event_data[eid]
            payload = compile_fn()
            eid = self._next_event_id
            self._next_event_id += 1
            self.event_data[eid] = payload
            self.event_ids[event_key] = eid
            self._py_bytes += _EVENT_ENTRY_OVERHEAD_BYTES + _payload_nbytes(payload)
            return eid, payload

    def get_or_compile_pauli_event(
        self, event_key: Any, compile_fn: Callable[[], Any]
    ) -> tuple[int, Any]:
        """Compile a measurement/reset/peek/postselect event sharing one `eid` per pulled-back Pauli."""
        with self.lock:
            self._check_not_poisoned()
            hit = self.pauli_event_cache.get(event_key)
            if hit is not None:
                return hit
            payload = compile_fn()
            pkey = (payload[0].tobytes(), payload[1].tobytes(), int(payload[2]) & 3)
            eid = self.pauli_eids.get(pkey)
            if eid is None:
                eid = self._next_event_id
                self._next_event_id += 1
                self.pauli_eids[pkey] = eid
                self._py_bytes += _EVENT_ENTRY_OVERHEAD_BYTES
            entry = (eid, payload)
            self.pauli_event_cache[event_key] = entry
            self._py_bytes += _EVENT_ENTRY_OVERHEAD_BYTES + _payload_nbytes(payload)
            return entry

    def node_dense(self, nid: int, *, endian: Literal["little", "big"] = "little") -> NDArray[np.complex128]:
        return self.call_native("node_dense", nid, endian=endian)

    def node_count_unlocked(self) -> int:
        return int(self._run_unlocked(lambda: self.native.node_count))

    def bytes_estimate_unlocked(self) -> int:
        return int(self._run_unlocked(lambda: self.native.bytes_estimate)) + self._py_bytes

    def counters_unlocked(self) -> dict[str, Any]:
        snap = self._run_unlocked(self.native.counters)
        snap["store_bytes_estimate"] = int(snap["store_bytes_estimate"]) + self._py_bytes
        return snap

    def counters(self) -> dict[str, Any]:
        with self.lock:
            return self.counters_unlocked()


@dataclass(frozen=True)
class BranchStateSnapshot:
    """Leak-proof snapshot returned by `MagicsideSimulator._get_branch_state(shot)`."""

    node_id: int
    n_branches: int
    n_pending: int
    transient_peak: int
    peak: int
    log_mass: float
    frame_x: NDArray[np.uint64]
    frame_z: NDArray[np.uint64]
    tableau: stim.Tableau
    branches: tuple[tuple[complex, PhaseQFEComponent], ...]
    pending: tuple[NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint8], NDArray[np.uint8]]


class BranchDebugTrace:
    """Opt-in per-batch trajectory trace aligned 1-to-1 with `_magic/trajectory.py:run_direct`."""

    def __init__(self, batch_size: int) -> None:
        self.batch_size = int(batch_size)
        self.fault_choices: list[tuple[int, NDArray[np.int32]]] = []
        self.noise_choices: list[NDArray[np.int32]] = []
        self.reset_outcomes: list[NDArray[np.uint8]] = []
        self.meas_events: list[tuple[int | None, bool, NDArray[np.uint8], NDArray[np.float64]]] = []
        self.meas_cursor = 0
        self.reported_records: NDArray[np.bool_] | None = None

    def record_fault(self, slot_idx: int, choices: NDArray[np.int32]) -> None:
        self.fault_choices.append((int(slot_idx), np.asarray(choices, dtype=np.int32).copy()))

    def record_noise(self, choices: NDArray[np.int32]) -> None:
        self.noise_choices.append(np.asarray(choices, dtype=np.int32).copy())

    def record_noise_zeros(self, count: int) -> None:
        if count > 0:
            self.noise_choices.extend([np.zeros(self.batch_size, dtype=np.int32)] * count)

    def record_meas_or_reset(
        self, meas_index: int | None, is_reset: bool,
        true_outcome: NDArray[np.bool_], p_chosen: NDArray[np.float64],
    ) -> None:
        q_u8 = np.asarray(true_outcome, dtype=np.uint8).copy()
        self.meas_events.append((meas_index, bool(is_reset), q_u8, np.asarray(p_chosen, dtype=np.float64).copy()))
        if is_reset:
            self.reset_outcomes.append(q_u8)

    def advance_meas_cursor(self, count: int) -> None:
        self.meas_cursor += int(count)

    def finalize_reported(self, records: NDArray[np.bool_]) -> None:
        self.reported_records = records.copy()

    def for_shot(self, shot: int) -> dict[str, Any]:
        s = int(shot)
        quantum_outcomes: dict[int, int] = {}
        step_probs: list[tuple[int | None, int, float]] = []
        for m_idx, _is_reset, q_arr, p_arr in self.meas_events:
            q_val = int(q_arr[s])
            step_probs.append((m_idx, q_val, float(p_arr[s])))
            if m_idx is not None:
                quantum_outcomes[m_idx] = q_val
        reported = (
            {j: int(self.reported_records[s, j]) for j in range(self.reported_records.shape[1])}
            if self.reported_records is not None
            else {}
        )
        return {
            "fault_trace": [int(arr[s]) for _, arr in self.fault_choices],
            "pauli_noise_trace": [int(arr[s]) for arr in self.noise_choices],
            "reset_outcomes": [int(arr[s]) for arr in self.reset_outcomes],
            "requested_quantum_outcomes": quantum_outcomes,
            "requested_outcomes": reported,
            "step_probs": step_probs,
        }


class BranchBatch:
    """Per-batch stabilizer-branch walk backed by `_SharedBranchStore`."""

    def __init__(
        self, n_qubits: int, batch_size: int, store: _SharedBranchStore, *, record_trace: bool = False
    ) -> None:
        self.n_qubits, self.nw, self.batch_size, self.store = int(n_qubits), store.nw, int(batch_size), store
        self.U = ReferenceCHPTableau(self.n_qubits)
        self._pending_u: list[tuple[Any, ...]] = []
        self.frame_id = 0
        self.fx = np.zeros((self.batch_size, self.nw), dtype=np.uint64)
        self.fz = np.zeros((self.batch_size, self.nw), dtype=np.uint64)
        self.node = np.zeros(self.batch_size, dtype=np.int64)
        self.log_mass = np.zeros(self.batch_size, dtype=np.float64)
        self.peak = np.ones(self.batch_size, dtype=np.int16)
        self._fx_ptr, self._fz_ptr = int(self.fx.ctypes.data), int(self.fz.ctypes.data)
        self._node_ptr, self._lm_ptr, self._peak_ptr = (
            int(self.node.ctypes.data), int(self.log_mass.ctypes.data), int(self.peak.ctypes.data)
        )
        self.faults_realized = empty_faults_realized()
        self.shot_has_fault = np.zeros(self.batch_size, dtype=np.bool_)
        self.trace = BranchDebugTrace(self.batch_size) if record_trace else None
        self.alive: NDArray[np.bool_] | None = None

    def clone_for_copy(self) -> BranchBatch:
        """Deep-copy all per-batch state while sharing `self.store`."""
        new = self.__class__.__new__(self.__class__)
        new.n_qubits, new.nw, new.batch_size, new.store = self.n_qubits, self.nw, self.batch_size, self.store
        new.U, new._pending_u, new.frame_id = self.U.copy(), list(self._pending_u), self.frame_id
        new.fx, new.fz = self.fx.copy(), self.fz.copy()
        new.node, new.log_mass, new.peak = self.node.copy(), self.log_mass.copy(), self.peak.copy()
        new._fx_ptr, new._fz_ptr = int(new.fx.ctypes.data), int(new.fz.ctypes.data)
        new._node_ptr, new._lm_ptr, new._peak_ptr = (
            int(new.node.ctypes.data), int(new.log_mass.ctypes.data), int(new.peak.ctypes.data)
        )
        new.faults_realized, new.shot_has_fault, new.trace = dict(self.faults_realized), self.shot_has_fault.copy(), None
        new.alive = None if self.alive is None else self.alive.copy()
        return new

    def _batch_ptrs(self, fn_name: str, *args: Any) -> None:
        self.store.call_native("_call_batch_ptrs", fn_name, *args)

    def _step_qturns(
        self, mask: NDArray[np.bool_], eid: int, kind: int, n_qt: int, bx_p: int, bz_p: int, bk_p: int
    ) -> None:
        m_k, m_p = _bool_contig(mask)
        self._batch_ptrs(
            "mbr_batch_step_qturns", self.batch_size, m_p, eid, kind, n_qt, bx_p, bz_p, bk_p,
            self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr,
        )
        del m_k

    def _compile_1ax(self, terms_t: Sequence[tuple[int, str]], negate: bool = False) -> tuple[Any, ...] | None:
        self._sync_U()
        ax = compile_pauli_product(self.U, terms_t, negate=negate)
        if not (words_any_nonzero(ax.a_words) or words_any_nonzero(ax.b_words)):
            return None
        bx = np.ascontiguousarray(ax.a_words.reshape(1, self.nw))
        bz = np.ascontiguousarray(ax.b_words.reshape(1, self.nw))
        bk_a = np.array([int(ax.kappa) & 3], dtype=np.uint8)
        return bx, bz, bk_a, int(bx.ctypes.data), int(bz.ctypes.data), int(bk_a.ctypes.data)

    def _sync_U(self) -> None:
        """Materialize deferred left Clifford/SPP updates into `self.U` (called only on cache miss)."""
        if not self._pending_u:
            return
        U = self.U
        for item in self._pending_u:
            k = item[0]
            if k == "U":
                U.do_unitary(item[1], item[2])
            elif k == "US":
                for g in item[2]:
                    U.do_unitary(item[1], g)
            elif k == "SPP":
                U.do_spp(item[1], negate=item[2], dag=item[3])
            else:  # "BLK"
                for step in item[1]:
                    if step[0] == "U":
                        for g in step[2]:
                            U.do_unitary(step[1], g)
                    else:
                        for terms_t, inv in step[1]:
                            U.do_spp(terms_t, negate=inv, dag=step[2])
        self._pending_u.clear()

    def _u_row(self, q: int) -> tuple[NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint64]]:
        if not self._pending_u:
            U = self.U
            return U.x2x[q], U.x2z[q], U.z2x[q], U.z2z[q]

        def _compile_row() -> tuple[NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint64]]:
            self._sync_U()
            U = self.U
            return U.x2x[q].copy(), U.x2z[q].copy(), U.z2x[q].copy(), U.z2z[q].copy()

        return self.store.get_or_compile_event((self.frame_id, "U_ROW", q), _compile_row)[1]

    def _skip_mask_for(self, mask: NDArray[np.bool_] | None) -> NDArray[np.bool_] | None:
        if mask is None:
            return None
        m_bool = mask if (type(mask) is np.ndarray and mask.dtype == np.bool_) else np.asarray(mask, dtype=np.bool_)
        if self.alive is not None:
            sm = (~m_bool) & self.alive
            return sm if bool(sm.any()) else None
        return None if bool(m_bool.all()) else ~m_bool

    def _active_magic_sel(
        self, m_arr: NDArray[np.bool_] | None, g_idx: int, *, skip_key: str | None = None
    ) -> tuple[bool, NDArray[np.bool_] | None]:
        """Return `(has_active, sel_mask_or_None)` for magic gate group `g_idx`, counting skipped shots."""
        alive = self.alive
        if m_arr is None:
            return True, alive
        row = m_arr if m_arr.ndim == 1 else m_arr[g_idx]
        if alive is not None:
            act = row & alive
            if skip_key is not None:
                skip_m = (~row) & alive
                n_skip = int(np.count_nonzero(skip_m))
                if n_skip:
                    self.faults_realized[skip_key] += n_skip
                    self.shot_has_fault |= skip_m
            return (True, act) if bool(act.any()) else (False, None)
        n_act = int(np.count_nonzero(row))
        n_skip = int(row.size - n_act)
        if skip_key is not None and n_skip:
            self.faults_realized[skip_key] += n_skip
            self.shot_has_fault |= ~row
        if n_act == 0:
            return False, None
        return True, (row if n_skip > 0 else None)

    # ------------------------------------------------------------------
    # Internal event compilation
    # ------------------------------------------------------------------

    def _compile_qturn_event(self, canon: str, grp: tuple[int, ...], *, inverse: bool) -> tuple[Any, ...]:
        self._sync_U()
        fac = compile_clifford_factors(self.U, canon, grp)
        has_p0 = fac.p0 is not None and (words_any_nonzero(fac.p0.a_words) or words_any_nonzero(fac.p0.b_words))
        p0_x, p0_z = (fac.p0.a_words, fac.p0.b_words) if has_p0 else (None, None)
        seq = tuple(reversed(fac.r_axes)) if inverse else fac.r_axes
        k, flip = len(seq), (2 if inverse else 0)
        bx, bz, bk_a = np.empty((k, self.nw), dtype=np.uint64), np.empty((k, self.nw), dtype=np.uint64), np.empty(k, dtype=np.uint8)
        for j, ax in enumerate(seq):
            bx[j], bz[j], bk_a[j] = ax.a_words, ax.b_words, (int(ax.kappa) + flip) & 3
        return p0_x, p0_z, bx, bz, bk_a, k, int(bx.ctypes.data), int(bz.ctypes.data), int(bk_a.ctypes.data)

    def _compile_obs(self, terms_t: tuple[tuple[int, str], ...], negate: bool = False) -> tuple[Any, ...]:
        self._sync_U()
        obs = compile_pauli_product(self.U, terms_t, negate=negate)
        return obs.a_words, obs.b_words, int(obs.kappa) & 3, int(obs.a_words.ctypes.data), int(obs.b_words.ctypes.data)

    def _compile_reset_obs(self, q: int, basis: Literal["X", "Y", "Z"]) -> tuple[Any, ...]:
        self._sync_U()
        obs = compile_pauli_product(self.U, [(q, basis)])
        kick = compile_pauli_product(self.U, [(q, _RESET_KICK[basis])])
        return (
            obs.a_words, obs.b_words, int(obs.kappa) & 3, kick.a_words, kick.b_words,
            int(obs.a_words.ctypes.data), int(obs.b_words.ctypes.data),
            int(kick.a_words.ctypes.data), int(kick.b_words.ctypes.data),
        )

    # ------------------------------------------------------------------
    # Unitary Cliffords, SPP, Skips, Clifford Faults
    # ------------------------------------------------------------------

    def apply_unitary_group(self, canon: str, grp: tuple[int, ...], mask: NDArray[np.bool_] | None = None) -> None:
        pre_fid = self.frame_id
        skip_mask = self._skip_mask_for(mask)
        if skip_mask is not None:
            self.faults_realized["skipped_gates"] += int(np.count_nonzero(skip_mask))
            self.shot_has_fault |= skip_mask
            eid, (p0_x, p0_z, _bx, _bz, _bk, n_qt, bx_p, bz_p, bk_p) = self.store.get_or_compile_event(
                (pre_fid, "SKIP", canon, grp), lambda: self._compile_qturn_event(canon, grp, inverse=True)
            )
            if n_qt > 0:
                self._step_qturns(skip_mask, eid, bk.MBR_KIND_SKIP, n_qt, bx_p, bz_p, bk_p)
            if p0_x is not None and p0_z is not None:
                self.fx[skip_mask] ^= p0_x
                self.fz[skip_mask] ^= p0_z
        self._pending_u.append(("U", canon, grp))
        self.frame_id = self.store.advance_frame(pre_fid, ("U", canon, grp))

    def apply_unitary_groups(
        self, canon: str, grps: Sequence[tuple[int, ...]], mask_mat: NDArray[np.bool_] | None = None
    ) -> None:
        """Apply all groups of a plain unitary instruction, amortizing frame-trie lock on fast path."""
        if not grps:
            return
        if mask_mat is None or (type(mask_mat) is np.ndarray and mask_mat.dtype == np.bool_ and bool(mask_mat.all())):
            self._pending_u.append(("US", canon, grps))
            self.frame_id = self.store.advance_frame_unitaries(self.frame_id, canon, grps)
            return
        alive = self.alive
        for g_idx, grp in enumerate(grps):
            row = mask_mat[g_idx]
            if alive is None and row.all():
                self._pending_u.append(("U", canon, grp))
                self.frame_id = self.store.advance_frame(self.frame_id, ("U", canon, grp))
            else:
                self.apply_unitary_group(canon, grp, row)

    def apply_spp_group(
        self, terms: Sequence[tuple[int, str]], negate: bool, dag: bool, mask: NDArray[np.bool_] | None = None
    ) -> None:
        terms_t, neg_b, dag_b, pre_fid = tuple((int(q), p) for q, p in terms), bool(negate), bool(dag), self.frame_id
        skip_mask = self._skip_mask_for(mask)
        if skip_mask is not None:
            self.faults_realized["skipped_gates"] += int(np.count_nonzero(skip_mask))
            self.shot_has_fault |= skip_mask
            eid, payload = self.store.get_or_compile_event(
                (pre_fid, "SKIP_SPP", terms_t, neg_b, dag_b), lambda: self._compile_1ax(terms_t, neg_b ^ dag_b)
            )
            if payload is not None:
                self._step_qturns(skip_mask, eid, bk.MBR_KIND_SKIP, 1, payload[3], payload[4], payload[5])
        self._pending_u.append(("SPP", terms_t, neg_b, dag_b))
        self.frame_id = self.store.advance_frame(pre_fid, ("SPP", terms_t, neg_b, dag_b))

    def apply_clifford_fault(self, gate_name: str, targets: Sequence[int], mask: NDArray[np.bool_]) -> None:
        m_bool = np.asarray(mask, dtype=np.bool_)
        if self.alive is not None:
            m_bool = m_bool & self.alive
        if not bool(m_bool.any()):
            return
        self.shot_has_fault |= m_bool
        grp = tuple(int(q) for q in targets)
        eid, (p0_x, p0_z, _bx, _bz, _bk, n_qt, bx_p, bz_p, bk_p) = self.store.get_or_compile_event(
            (self.frame_id, "CFAULT", gate_name, grp), lambda: self._compile_qturn_event(gate_name, grp, inverse=False)
        )
        # CFAULT contract: apply F ^= p0 BEFORE computing quarter-turn sign_bits.
        if p0_x is not None and p0_z is not None:
            self.fx[m_bool] ^= p0_x
            self.fz[m_bool] ^= p0_z
        if n_qt > 0:
            self._step_qturns(m_bool, eid, bk.MBR_KIND_CFAULT, n_qt, bx_p, bz_p, bk_p)

    # ------------------------------------------------------------------
    # Pauli Frame Updates (2 unified entry points: dense XZ & sparse)
    # ------------------------------------------------------------------

    def apply_pauli_masks_xz(
        self, xm: NDArray[np.bool_] | None, zm: NDArray[np.bool_] | None, *, is_fault: bool = True
    ) -> None:
        """Apply dense `(n_qubits, B)` boolean X and/or Z masks into the per-shot Pauli frame."""
        xm_s = None if xm is None else np.asarray(xm[: self.n_qubits], dtype=np.bool_)
        zm_s = None if zm is None else np.asarray(zm[: self.n_qubits], dtype=np.bool_)
        if self.alive is not None:
            if xm_s is not None:
                xm_s = xm_s & self.alive[None, :]
            if zm_s is not None:
                zm_s = zm_s & self.alive[None, :]
        if is_fault:
            comb = (xm_s | zm_s) if (xm_s is not None and zm_s is not None) else (xm_s if xm_s is not None else zm_s)
            n_f = 0 if comb is None else int(np.count_nonzero(comb))
            if n_f == 0:
                return
            self.faults_realized["pauli_faults"] += n_f
            assert comb is not None
            self.shot_has_fault |= np.any(comb, axis=0)
        for mask_mat, use_x in ((xm_s, True), (zm_s, False)):
            if mask_mat is None:
                continue
            for q_np in np.flatnonzero(np.any(mask_mat, axis=1)):
                q = int(q_np)
                sel = mask_mat[q]
                x2x_q, x2z_q, z2x_q, z2z_q = self._u_row(q)
                self.fx[sel] ^= x2x_q if use_x else z2x_q
                self.fz[sel] ^= x2z_q if use_x else z2z_q

    def apply_pauli_sparse(
        self,
        *,
        shots: NDArray[np.intp] | None = None,
        x_qubits: int | NDArray[np.intp] | None = None,
        x_shots: NDArray[np.intp] | None = None,
        z_qubits: int | NDArray[np.intp] | None = None,
        z_shots: NDArray[np.intp] | None = None,
        px: NDArray[np.uint64] | None = None,
        pz: NDArray[np.uint64] | None = None,
        fault_count: int = 0,
    ) -> None:
        """Apply sparse Pauli frame updates (pulled-back words, 1Q feedback, or sparse noise)."""
        if fault_count:
            self.faults_realized["pauli_faults"] += int(fault_count)
        if px is not None and pz is not None:
            assert shots is not None
            if shots.size == 0:
                return
            if fault_count:
                self.shot_has_fault[shots] = True
            if px.ndim == 1:
                self.fx[shots] ^= px
                self.fz[shots] ^= pz
            else:
                np.bitwise_xor.at(self.fx, shots, px)
                np.bitwise_xor.at(self.fz, shots, pz)
            return
        xs = shots if x_shots is None else x_shots
        zs = shots if z_shots is None else z_shots
        if isinstance(x_qubits, int) or isinstance(z_qubits, int):
            if isinstance(x_qubits, int) and xs is not None and xs.size:
                if fault_count:
                    self.shot_has_fault[xs] = True
                x2x_q, x2z_q, _, _ = self._u_row(x_qubits)
                self.fx[xs] ^= x2x_q
                self.fz[xs] ^= x2z_q
            if isinstance(z_qubits, int) and zs is not None and zs.size:
                if fault_count:
                    self.shot_has_fault[zs] = True
                _, _, z2x_q, z2z_q = self._u_row(z_qubits)
                self.fx[zs] ^= z2x_q
                self.fz[zs] ^= z2z_q
            return
        has_x = x_qubits is not None and xs is not None and xs.size > 0
        has_z = z_qubits is not None and zs is not None and zs.size > 0
        if not (has_x or has_z):
            return
        self._sync_U()
        U = self.U
        if has_x:
            if fault_count:
                self.shot_has_fault[xs] = True
            np.bitwise_xor.at(self.fx, xs, U.x2x[x_qubits])
            np.bitwise_xor.at(self.fz, xs, U.x2z[x_qubits])
        if has_z:
            if fault_count:
                self.shot_has_fault[zs] = True
            np.bitwise_xor.at(self.fx, zs, U.z2x[z_qubits])
            np.bitwise_xor.at(self.fz, zs, U.z2z[z_qubits])

    # ------------------------------------------------------------------
    # Magic Gates: T, T_DAG, CCZ
    # ------------------------------------------------------------------

    def apply_magic(self, tag: str, targets: Sequence[int], mask: NDArray[np.bool_] | None = None) -> None:
        if self.alive is not None and not bool(self.alive.any()):
            return
        m_arr = None if mask is None else np.asarray(mask, dtype=np.bool_)
        if tag in ("T", "T_DAG"):
            exps_ptr = _T_EXPS_PTR if tag == "T" else _TDAG_EXPS_PTR
            for g_idx, q_raw in enumerate(targets):
                ok, sel = self._active_magic_sel(m_arr, g_idx)
                if not ok:
                    continue
                q = int(q_raw)
                eid, p = self.store.get_or_compile_event(
                    (self.frame_id, tag, q), lambda qq=q: self._compile_1ax(((qq, "Z"),))
                )
                assert p is not None
                sel_k, sel_p = _bool_contig(sel)
                self._batch_ptrs(
                    "mbr_batch_step_rotations", self.batch_size, sel_p, eid, bk.MBR_KIND_T,
                    1, p[3], p[4], 1, p[3], p[4], p[5], exps_ptr, _T_FLIP_MASKS_PTR,
                    self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr,
                )
                del sel_k
            return

        if tag != "CCZ":
            raise ValueError(f"Unsupported magic tag {tag!r}")

        for g_idx, off in enumerate(range(0, len(targets), 3)):
            ok, sel = self._active_magic_sel(m_arr, g_idx, skip_key="skipped_cczs")
            if not ok:
                continue
            a, b, c = int(targets[off]), int(targets[off + 1]), int(targets[off + 2])

            def _compile_ccz(qa: int = a, qb: int = b, qc: int = c) -> tuple[Any, ...]:
                self._sync_U()
                za, zb, zc = (compile_pauli_product(self.U, [(q, "Z")]) for q in (qa, qb, qc))
                gen_x = np.ascontiguousarray(np.stack((za.a_words, zb.a_words, zc.a_words), axis=0))
                gen_z = np.ascontiguousarray(np.stack((za.b_words, zb.b_words, zc.b_words), axis=0))
                ab = pauli_multiply(za.a_words, za.b_words, za.kappa, zb.a_words, zb.b_words, zb.kappa)
                ac = pauli_multiply(za.a_words, za.b_words, za.kappa, zc.a_words, zc.b_words, zc.kappa)
                bc = pauli_multiply(zb.a_words, zb.b_words, zb.kappa, zc.a_words, zc.b_words, zc.kappa)
                abc = pauli_multiply(ab[0], ab[1], ab[2], zc.a_words, zc.b_words, zc.kappa)
                axes = ((za.a_words, za.b_words, za.kappa), (zb.a_words, zb.b_words, zb.kappa),
                        (zc.a_words, zc.b_words, zc.kappa), ab, ac, bc, abc)
                bx = np.ascontiguousarray(np.stack([x[0] for x in axes], axis=0))
                bz = np.ascontiguousarray(np.stack([x[1] for x in axes], axis=0))
                bk_a = np.array([int(x[2]) & 3 for x in axes], dtype=np.uint8)
                return (
                    gen_x, gen_z, bx, bz, bk_a,
                    int(gen_x.ctypes.data), int(gen_z.ctypes.data),
                    int(bx.ctypes.data), int(bz.ctypes.data), int(bk_a.ctypes.data),
                )

            eid, p = self.store.get_or_compile_event((self.frame_id, "CCZ", a, b, c), _compile_ccz)
            sel_k, sel_p = _bool_contig(sel)
            self._batch_ptrs(
                "mbr_batch_step_rotations", self.batch_size, sel_p, eid, bk.MBR_KIND_CCZ,
                3, p[5], p[6], 7, p[7], p[8], p[9], _CCZ_EXPS_PTR, _CCZ_FLIP_MASKS_PTR,
                self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr,
            )
            del sel_k

    # ------------------------------------------------------------------
    # Measurements, Resets, Peek, Postselect, Unmatched Noisy Reset
    # ------------------------------------------------------------------

    def measure_or_reset(
        self, terms: Sequence[tuple[int, str]], rng: np.random.Generator, *,
        is_reset: bool = False, reset_qubit: int | None = None,
        reset_basis: Literal["X", "Y", "Z"] | None = None,
        negate: bool = False, meas_index: int | None = None,
    ) -> NDArray[np.bool_]:
        # F5 determinism: ALWAYS draw exact 1 uniform per shot, even when deterministic.
        u = rng.random(self.batch_size)
        if is_reset:
            assert reset_qubit is not None and reset_basis is not None
            q = int(reset_qubit)
            eid, p = self.store.get_or_compile_pauli_event(
                (self.frame_id, "M_RST", q, reset_basis), lambda: self._compile_reset_obs(q, reset_basis)
            )
            mk, mx_p, mz_p, kx_p, kz_p = p[2], p[5], p[6], p[7], p[8]
        else:
            terms_t = terms if type(terms) is tuple else tuple((int(q), p) for q, p in terms)
            neg_b = bool(negate)
            eid, p = self.store.get_or_compile_pauli_event(
                (self.frame_id, "M_OBS", terms_t, neg_b), lambda: self._compile_obs(terms_t, neg_b)
            )
            mk, mx_p, mz_p, kx_p, kz_p = p[2], p[3], p[4], 0, 0

        true_m = np.zeros(self.batch_size, dtype=np.bool_)
        alive = self.alive
        if alive is not None and not bool(alive.any()):
            if self.trace is not None:
                self.trace.record_meas_or_reset(meas_index, is_reset, true_m, np.ones(self.batch_size, dtype=np.float64))
            return true_m
        p_chosen = np.ones(self.batch_size, dtype=np.float64) if self.trace is not None else None
        sel_k, sel_p = _bool_contig(alive)
        self._batch_ptrs(
            "mbr_batch_step_meas", self.batch_size, sel_p, eid, bk.MBR_KIND_MEAS,
            mx_p, mz_p, mk, int(u.ctypes.data), kx_p, kz_p, 0, 1,
            self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr, self._lm_ptr,
            int(true_m.ctypes.data), 0 if p_chosen is None else int(p_chosen.ctypes.data),
        )
        del sel_k
        if self.trace is not None:
            assert p_chosen is not None
            self.trace.record_meas_or_reset(meas_index, is_reset, true_m, p_chosen)
        return true_m

    def peek_pauli_born_batch(
        self, targets: Sequence[int] | NDArray[np.int_], pauli: Literal["X", "Y", "Z"] = "Z"
    ) -> NDArray[np.float64]:
        t_list = [int(q) for q in targets]
        out = np.zeros((len(t_list), self.batch_size), dtype=np.float64)
        if not t_list:
            return out
        alive_idx: NDArray[np.intp] | None = None
        if self.alive is not None and not bool(self.alive.all()):
            alive_idx = np.flatnonzero(self.alive)
            if alive_idx.size == 0:
                return out
            fx_a, fz_a = np.ascontiguousarray(self.fx[alive_idx]), np.ascontiguousarray(self.fz[alive_idx])
            node_a, tmp = np.ascontiguousarray(self.node[alive_idx]), np.empty(alive_idx.size, dtype=np.float64)
            fx_ap, fz_ap, node_ap, tmp_p, n_al = (
                int(fx_a.ctypes.data), int(fz_a.ctypes.data), int(node_a.ctypes.data), int(tmp.ctypes.data), int(alive_idx.size)
            )
        for row_i, q in enumerate(t_list):
            terms_q = ((q, pauli),)
            eid, p = self.store.get_or_compile_pauli_event(
                (self.frame_id, "M_OBS", terms_q, False), lambda tq=terms_q: self._compile_obs(tq, False)
            )
            if alive_idx is not None:
                self._batch_ptrs("mbr_batch_step_peek", n_al, eid, p[3], p[4], p[2], fx_ap, fz_ap, node_ap, tmp_p)
                out[row_i, alive_idx] = tmp
            else:
                self._batch_ptrs(
                    "mbr_batch_step_peek", self.batch_size, eid, p[3], p[4], p[2],
                    self._fx_ptr, self._fz_ptr, self._node_ptr, int(out[row_i].ctypes.data),
                )
        return out

    def postselect_pauli_batch(
        self, q: int, flip_mask: NDArray[np.bool_], desired_bits: Any, pauli: Literal["X", "Y", "Z"] = "Z"
    ) -> None:
        m_bool = np.asarray(flip_mask, dtype=np.bool_)
        if self.alive is not None:
            m_bool = m_bool & self.alive
        if not bool(np.any(m_bool)):
            return
        q_int = int(q)
        if (
            type(desired_bits) is np.ndarray and desired_bits.shape == (self.batch_size,)
            and desired_bits.dtype in (np.bool_, np.uint8) and desired_bits.flags.c_contiguous
        ):
            des_u8: NDArray[np.uint8] | NDArray[np.bool_] = desired_bits
        else:
            shots = np.flatnonzero(m_bool)
            des_arr = np.zeros(self.batch_size, dtype=np.uint8)
            if type(desired_bits) is np.ndarray and desired_bits.dtype.kind in "biu" and desired_bits.ndim == 1:
                des_arr[shots] = (desired_bits[shots] & desired_bits.dtype.type(1)).astype(np.uint8)
            else:
                des_arr[shots] = np.array([int(desired_bits[int(b)]) & 1 for b in shots], dtype=np.uint8)
            des_u8 = des_arr

        terms_q = ((q_int, pauli),)
        eid, (mx, mz, mk, _mx_p, _mz_p) = self.store.get_or_compile_pauli_event(
            (self.frame_id, "M_OBS", terms_q, False), lambda: self._compile_obs(terms_q, False)
        )
        fail_shot = self.store.call_native(
            "batch_step_postselect", eid, mx, mz, mk, des_u8,
            self.fx, self.fz, self.node, self.peak, self.log_mass, sel_mask=m_bool,
        )
        if fail_shot >= 0:
            raise ImpossiblePostselectionError(
                f"Impossible postselection on qubit {q_int} ({pauli}) for shot {fail_shot}"
            )

    def unmatched_noisy_reset(
        self, reset_zero_mask: NDArray[np.bool_], reset_one_mask: NDArray[np.bool_],
        rng: np.random.Generator, pauli: Literal["X", "Y", "Z"] = "Z", order: Sequence[int] | None = None,
    ) -> None:
        z_arr, o_arr = np.asarray(reset_zero_mask, dtype=np.bool_), np.asarray(reset_one_mask, dtype=np.bool_)
        comb = z_arr | o_arr
        if self.alive is not None:
            comb = comb & self.alive[None, :]
        if not np.any(comb):
            return
        one_b = np.broadcast_to(o_arr, comb.shape)
        qs = list(dict.fromkeys(int(x) for x in order)) if order is not None else [int(x) for x in np.flatnonzero(np.any(comb, axis=1))]
        for q in qs:
            comb_q = np.ascontiguousarray(comb[q], dtype=np.bool_)
            if not bool(comb_q.any()):
                continue
            u_all = rng.random(self.batch_size)
            eid, p = self.store.get_or_compile_pauli_event(
                (self.frame_id, "M_RST", q, pauli), lambda qq=q: self._compile_reset_obs(qq, pauli)
            )
            want_one_q = np.ascontiguousarray(one_b[q], dtype=np.bool_)
            # Trace-preserving channel: log_mass stays UNCHANGED.
            self._batch_ptrs(
                "mbr_batch_step_meas", self.batch_size, int(comb_q.ctypes.data), eid, bk.MBR_KIND_URESET,
                p[5], p[6], p[2], int(u_all.ctypes.data), p[7], p[8], int(want_one_q.ctypes.data), 0,
                self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr, 0, 0, 0,
            )

    # ------------------------------------------------------------------
    # State Inspection & Getters
    # ------------------------------------------------------------------

    def state_vector(
        self, shot: int, *, endian: Literal["little", "big"] = "little", normalize: bool = True
    ) -> NDArray[np.complex128]:
        if self.n_qubits > 26:
            raise ValueError(f"state_vector requires num_qubits <= 26, got {self.n_qubits}")
        self._sync_U()
        s = int(shot)
        psi = self.store.node_dense(int(self.node[s]), endian="little")
        fx_s, fz_s = self.fx[s], self.fz[s]
        if int(fx_s[0]) != 0 or int(fz_s[0]) != 0:
            psi = _apply_pauli_to_dense_le(psi, fx_s, fz_s, int(fx_s[0] & fz_s[0]).bit_count() & 3)
        psi = apply_reference_tableau_to_statevector(psi, self.U, endian="little")
        if not normalize:
            psi = np.ascontiguousarray(psi * math.exp(0.5 * float(self.log_mass[s])))
        if endian == "big" and self.n_qubits > 1:
            psi = np.ascontiguousarray(
                psi.reshape((2,) * self.n_qubits).transpose(tuple(range(self.n_qubits - 1, -1, -1))).ravel()
            )
        return psi

    def branch_state(self, shot: int) -> BranchStateSnapshot:
        self._sync_U()
        s = int(shot)
        nid = int(self.node[s])

        def _fetch() -> tuple[int, int, int, tuple[tuple[complex, PhaseQFEComponent], ...], Any]:
            nb, npd, tpk = self.store.native.node_info(nid)
            raw_branches = self.store.native.node_branches(nid)
            try:
                converted = tuple((w, st.to_phase_qfe(PhaseQFEComponent)) for w, st in raw_branches)
            finally:
                for _, st in raw_branches:
                    st.close()
            return nb, npd, tpk, converted, self.store.native.node_pending(nid)

        with self.store.lock:
            nb, npd, tpk, converted, pending = self.store._run_unlocked(_fetch)
        return BranchStateSnapshot(
            node_id=nid, n_branches=nb, n_pending=npd, transient_peak=tpk,
            peak=int(self.peak[s]), log_mass=float(self.log_mass[s]),
            frame_x=self.fx[s].copy(), frame_z=self.fz[s].copy(),
            tableau=self.U.to_stim_tableau(), branches=converted, pending=pending,
        )

    def peak_per_shot(self) -> NDArray[np.int16]:
        return self.peak.copy()
