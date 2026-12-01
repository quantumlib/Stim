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
_NODE_PEAK_ENTRY_BYTES: int = 64

_CCZ_FLIP_MASKS: NDArray[np.uint32] = np.array([1, 2, 4, 3, 5, 6, 7], dtype=np.uint32)
_T_FLIP_MASKS: NDArray[np.uint32] = np.array([1], dtype=np.uint32)
_CCZ_EXPS: NDArray[np.uint8] = np.array([1, 1, 1, 7, 7, 7, 1], dtype=np.uint8)
_T_EXPS: NDArray[np.uint8] = np.array([1], dtype=np.uint8)
_TDAG_EXPS: NDArray[np.uint8] = np.array([7], dtype=np.uint8)
_CCZ_FLIP_MASKS_PTR: int = int(_CCZ_FLIP_MASKS.ctypes.data)
_T_FLIP_MASKS_PTR: int = int(_T_FLIP_MASKS.ctypes.data)
_CCZ_EXPS_PTR: int = int(_CCZ_EXPS.ctypes.data)
_T_EXPS_PTR: int = int(_T_EXPS.ctypes.data)
_TDAG_EXPS_PTR: int = int(_TDAG_EXPS.ctypes.data)
_RESET_KICK: dict[str, Literal["X", "Z"]] = {"Z": "X", "Y": "X", "X": "Z"}


def _bool_contig(arr: NDArray[np.bool_] | None) -> tuple[NDArray[np.bool_] | None, int]:
    if arr is None:
        return None, 0
    c = arr if (type(arr) is np.ndarray and arr.dtype == np.bool_ and arr.flags.c_contiguous) else np.ascontiguousarray(arr, dtype=np.bool_)
    return c, int(c.ctypes.data)

_CUMULATIVE_SCALAR_KEYS: tuple[str, ...] = (
    "store_clears",
    "resolve_calls",
    "splits",
    "subcache_hits",
    "subcache_misses",
    "meas_definite",
    "meas_absorbed",
    "meas_forked",
)
_FAULT_KEYS: tuple[str, ...] = ("pauli_faults", "skipped_gates", "skipped_cczs")


def effective_store_max_nodes(sim_cap: int | None = None) -> int:
    """Resolve active store node cap, honoring monkeypatches on simulator, backend, or native."""
    if sim_cap is not None and int(sim_cap) != _DEFAULT_STORE_MAX_NODES:
        return int(sim_cap)
    if int(_BRANCH_STORE_MAX_NODES) != _DEFAULT_STORE_MAX_NODES:
        return int(_BRANCH_STORE_MAX_NODES)
    if int(bk._BRANCH_STORE_MAX_NODES) != _DEFAULT_STORE_MAX_NODES:
        return int(bk._BRANCH_STORE_MAX_NODES)
    return _DEFAULT_STORE_MAX_NODES if sim_cap is None else int(sim_cap)


def effective_store_max_bytes(sim_cap: int | None = None) -> int:
    """Resolve active store byte cap, honoring monkeypatches on simulator, backend, or native."""
    if sim_cap is not None and int(sim_cap) != _DEFAULT_STORE_MAX_BYTES:
        return int(sim_cap)
    if int(_BRANCH_STORE_MAX_BYTES) != _DEFAULT_STORE_MAX_BYTES:
        return int(_BRANCH_STORE_MAX_BYTES)
    if int(bk._BRANCH_STORE_MAX_BYTES) != _DEFAULT_STORE_MAX_BYTES:
        return int(bk._BRANCH_STORE_MAX_BYTES)
    return _DEFAULT_STORE_MAX_BYTES if sim_cap is None else int(sim_cap)


def _payload_nbytes(val: Any) -> int:
    if val is None or isinstance(val, (int, float, bool, str)):
        return 0
    if isinstance(val, np.ndarray):
        return int(val.nbytes) + 112
    if isinstance(val, (tuple, list)):
        return 64 + sum(_payload_nbytes(x) for x in val)
    return 64


def empty_retired_counters() -> dict[str, Any]:
    """Zero-initialized cumulative counter accumulator for retired shared stores."""
    out: dict[str, Any] = {k: 0 for k in _CUMULATIVE_SCALAR_KEYS}
    out["transitions_new"] = {name: 0 for name in bk.MBR_KIND_NAMES}
    out["transitions_hit"] = {name: 0 for name in bk.MBR_KIND_NAMES}
    return out


def copy_retired_counters(src: dict[str, Any]) -> dict[str, Any]:
    out = {k: int(src[k]) for k in _CUMULATIVE_SCALAR_KEYS}
    out["transitions_new"] = dict(src["transitions_new"])
    out["transitions_hit"] = dict(src["transitions_hit"])
    return out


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
        self._busy: bool = False
        self._busy_tid: int = 0
        self._fork_poisoned: bool = False
        self.n_qubits = int(n_qubits)
        self.nw = n_words_for_qubits(self.n_qubits)
        self.max_components = int(max_components)
        self.native = bk.BranchStore(self.n_qubits, max_components=self.max_components)
        self._owners: weakref.WeakSet[_StoreOwnerToken] = weakref.WeakSet()
        self.frame_trie: dict[tuple[int, Any], int] = {}
        self._next_frame_id: int = 1
        self.event_ids: dict[Any, int] = {}
        self.event_data: dict[int, Any] = {}
        self.pauli_eids: dict[tuple[bytes, bytes, int], int] = {}
        self.pauli_event_cache: dict[Any, tuple[int, Any]] = {}
        self._next_event_id: int = 1
        self.node_peak_cache: dict[int, int] = {0: 1}
        self._py_bytes: int = 0
        _FORK_STORES.add(self)

    def _reinit_after_fork(self) -> None:
        """Run in a forked child: renew `lock` and poison stores mid-native-call in another thread."""
        self.lock = threading.RLock()
        if self._busy and self._busy_tid != threading.get_ident():
            self._fork_poisoned = True
            self._busy = False
            self._busy_tid = 0
            if isinstance(self.native, bk.BranchStore):
                # Drop C handle without calling mbr_store_destroy on potentially torn memory.
                self.native._handle = 0
            self.native = _PoisonedNativeStore()  # type: ignore[assignment]
        elif not self._busy:
            self._busy_tid = 0

    def _check_not_poisoned(self) -> None:
        if self._fork_poisoned:
            raise RuntimeError(_FORK_POISON_MSG)

    def register_owner(self, token: _StoreOwnerToken) -> None:
        with self.lock:
            self._owners.add(token)

    def owner_count(self) -> int:
        with self.lock:
            return len(self._owners)

    def set_max_components(self, max_components: int) -> None:
        mc = int(max_components)
        with self.lock:
            self._check_not_poisoned()
            if mc != self.max_components:
                prev_busy, prev_tid = self._busy, self._busy_tid
                self._busy, self._busy_tid = True, threading.get_ident()
                try:
                    self.native.set_max_components(mc)
                    self.max_components = mc
                finally:
                    self._busy, self._busy_tid = prev_busy, prev_tid

    def set_work_limit(self, limit: int) -> None:
        lim = int(limit)
        with self.lock:
            self._check_not_poisoned()
            prev_busy, prev_tid = self._busy, self._busy_tid
            self._busy, self._busy_tid = True, threading.get_ident()
            try:
                self.native.set_work_limit(lim)
            finally:
                self._busy, self._busy_tid = prev_busy, prev_tid

    def work_info(self) -> tuple[int, int]:
        with self.lock:
            self._check_not_poisoned()
            prev_busy, prev_tid = self._busy, self._busy_tid
            self._busy, self._busy_tid = True, threading.get_ident()
            try:
                return self.native.work_info()
            finally:
                self._busy, self._busy_tid = prev_busy, prev_tid

    def clear_inplace(self) -> None:
        """Reset trie and Python caches in-place (caller must verify sole ownership at batch start)."""
        with self.lock:
            self._check_not_poisoned()
            prev_busy, prev_tid = self._busy, self._busy_tid
            self._busy, self._busy_tid = True, threading.get_ident()
            try:
                self.native.clear()
                self.frame_trie.clear()
                self._next_frame_id = 1
                self.event_ids.clear()
                self.event_data.clear()
                self.pauli_eids.clear()
                self.pauli_event_cache.clear()
                self._next_event_id = 1
                self.node_peak_cache.clear()
                self.node_peak_cache[0] = 1
                self._py_bytes = 0
            finally:
                self._busy, self._busy_tid = prev_busy, prev_tid

    def advance_frame(self, frame_id: int, step_key: Any) -> int:
        edge = (frame_id, step_key)
        with self.lock:
            self._check_not_poisoned()
            nxt = self.frame_trie.get(edge)
            if nxt is None:
                nxt = self._next_frame_id
                self._next_frame_id += 1
                self.frame_trie[edge] = nxt
                self._py_bytes += _FRAME_TRIE_ENTRY_BYTES
            return nxt

    def advance_frame_unitaries(
        self, frame_id: int, canon: str, grps: Sequence[tuple[int, ...]]
    ) -> int:
        fid = frame_id
        with self.lock:
            self._check_not_poisoned()
            trie = self.frame_trie
            for g in grps:
                edge = (fid, ("U", canon, g))
                nxt = trie.get(edge)
                if nxt is None:
                    nxt = self._next_frame_id
                    self._next_frame_id += 1
                    trie[edge] = nxt
                    self._py_bytes += _FRAME_TRIE_ENTRY_BYTES
                fid = nxt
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
            mx, mz, mk = payload[0], payload[1], int(payload[2]) & 3
            pkey = (mx.tobytes(), mz.tobytes(), mk)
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

    def node_peak_unlocked(self, nid: int) -> int:
        self._check_not_poisoned()
        if nid < 0:
            return 1
        pk = self.node_peak_cache.get(nid)
        if pk is None:
            prev_busy, prev_tid = self._busy, self._busy_tid
            self._busy, self._busy_tid = True, threading.get_ident()
            try:
                nb, _, tpk = self.native.node_info(nid)
            finally:
                self._busy, self._busy_tid = prev_busy, prev_tid
            pk = min(32767, max(nb, tpk))
            self.node_peak_cache[nid] = pk
            self._py_bytes += _NODE_PEAK_ENTRY_BYTES
        return pk

    def step_rotations_unlocked(
        self,
        nid: int,
        eid: int,
        kind: int,
        sign_bits: int,
        ax_x: NDArray[np.uint64],
        ax_z: NDArray[np.uint64],
        ax_k: NDArray[np.uint8],
        ax_e: NDArray[np.uint8],
    ) -> tuple[int, int]:
        self._check_not_poisoned()
        prev_busy, prev_tid = self._busy, self._busy_tid
        self._busy, self._busy_tid = True, threading.get_ident()
        try:
            cid = self.native.step_rotations(nid, eid, kind, sign_bits, ax_x, ax_z, ax_k, ax_e)
        except bk.BranchBudgetError as exc:
            raise QueryBudgetExceededError(str(exc)) from exc
        finally:
            self._busy, self._busy_tid = prev_busy, prev_tid
        return cid, self.node_peak_unlocked(cid)

    def step_qturns_unlocked(
        self,
        nid: int,
        eid: int,
        kind: int,
        sign_bits: int,
        qt_x: NDArray[np.uint64],
        qt_z: NDArray[np.uint64],
        qt_k: NDArray[np.uint8],
    ) -> tuple[int, int]:
        self._check_not_poisoned()
        prev_busy, prev_tid = self._busy, self._busy_tid
        self._busy, self._busy_tid = True, threading.get_ident()
        try:
            cid = self.native.step_qturns(nid, eid, kind, sign_bits, qt_x, qt_z, qt_k)
        except bk.BranchBudgetError as exc:
            raise QueryBudgetExceededError(str(exc)) from exc
        finally:
            self._busy, self._busy_tid = prev_busy, prev_tid
        return cid, self.node_peak_unlocked(cid)

    def step_meas_unlocked(
        self,
        nid: int,
        eid: int,
        kind: int,
        mx: NDArray[np.uint64],
        mz: NDArray[np.uint64],
        mk: int,
    ) -> tuple[float, int, int, int, NDArray[np.uint64], NDArray[np.uint64], int, int]:
        self._check_not_poisoned()
        prev_busy, prev_tid = self._busy, self._busy_tid
        self._busy, self._busy_tid = True, threading.get_ident()
        try:
            p0, c0, c1, mt, abs_x, abs_z = self.native.step_meas(nid, eid, kind, mx, mz, mk)
        except bk.BranchBudgetError as exc:
            raise QueryBudgetExceededError(str(exc)) from exc
        finally:
            self._busy, self._busy_tid = prev_busy, prev_tid
        pk0 = self.node_peak_unlocked(c0)
        pk1 = pk0 if c1 == c0 else self.node_peak_unlocked(c1)
        return p0, c0, c1, mt, abs_x, abs_z, pk0, pk1

    def step_peek_unlocked(
        self,
        nid: int,
        eid: int,
        mx: NDArray[np.uint64],
        mz: NDArray[np.uint64],
        mk: int,
    ) -> float:
        self._check_not_poisoned()
        prev_busy, prev_tid = self._busy, self._busy_tid
        self._busy, self._busy_tid = True, threading.get_ident()
        try:
            return self.native.step_peek(nid, eid, mx, mz, mk)
        except bk.BranchBudgetError as exc:
            raise QueryBudgetExceededError(str(exc)) from exc
        finally:
            self._busy, self._busy_tid = prev_busy, prev_tid

    def node_dense(self, nid: int, *, endian: Literal["little", "big"] = "little") -> NDArray[np.complex128]:
        with self.lock:
            self._check_not_poisoned()
            prev_busy, prev_tid = self._busy, self._busy_tid
            self._busy, self._busy_tid = True, threading.get_ident()
            try:
                return self.native.node_dense(nid, endian=endian)
            finally:
                self._busy, self._busy_tid = prev_busy, prev_tid

    def node_count_unlocked(self) -> int:
        self._check_not_poisoned()
        prev_busy, prev_tid = self._busy, self._busy_tid
        self._busy, self._busy_tid = True, threading.get_ident()
        try:
            return self.native.node_count
        finally:
            self._busy, self._busy_tid = prev_busy, prev_tid

    def bytes_estimate_unlocked(self) -> int:
        self._check_not_poisoned()
        prev_busy, prev_tid = self._busy, self._busy_tid
        self._busy, self._busy_tid = True, threading.get_ident()
        try:
            return int(self.native.bytes_estimate) + self._py_bytes
        finally:
            self._busy, self._busy_tid = prev_busy, prev_tid

    def counters_unlocked(self) -> dict[str, Any]:
        self._check_not_poisoned()
        prev_busy, prev_tid = self._busy, self._busy_tid
        self._busy, self._busy_tid = True, threading.get_ident()
        try:
            snap = self.native.counters()
        finally:
            self._busy, self._busy_tid = prev_busy, prev_tid
        snap["store_bytes_estimate"] = int(snap["store_bytes_estimate"]) + self._py_bytes
        return snap

    def batch_step_rotations(
        self,
        eid: int,
        kind: int,
        gen_x: NDArray[np.uint64],
        gen_z: NDArray[np.uint64],
        base_x: NDArray[np.uint64],
        base_z: NDArray[np.uint64],
        base_k: NDArray[np.uint8],
        ax_e: NDArray[np.uint8],
        flip_masks: NDArray[np.uint32],
        fx: NDArray[np.uint64],
        fz: NDArray[np.uint64],
        nodes: NDArray[np.int64],
        peaks: NDArray[np.int16],
        *,
        sel_mask: NDArray[np.bool_] | None = None,
    ) -> None:
        with self.lock:
            self._check_not_poisoned()
            prev_busy, prev_tid = self._busy, self._busy_tid
            self._busy, self._busy_tid = True, threading.get_ident()
            try:
                self.native.batch_step_rotations(
                    eid, kind, gen_x, gen_z, base_x, base_z, base_k, ax_e, flip_masks,
                    fx, fz, nodes, peaks, sel_mask=sel_mask,
                )
            except bk.BranchBudgetError as exc:
                raise QueryBudgetExceededError(str(exc)) from exc
            finally:
                self._busy, self._busy_tid = prev_busy, prev_tid

    def batch_step_qturns(
        self,
        eid: int,
        kind: int,
        base_x: NDArray[np.uint64],
        base_z: NDArray[np.uint64],
        base_k: NDArray[np.uint8],
        fx: NDArray[np.uint64],
        fz: NDArray[np.uint64],
        nodes: NDArray[np.int64],
        peaks: NDArray[np.int16],
        *,
        sel_mask: NDArray[np.bool_] | None = None,
    ) -> None:
        with self.lock:
            self._check_not_poisoned()
            prev_busy, prev_tid = self._busy, self._busy_tid
            self._busy, self._busy_tid = True, threading.get_ident()
            try:
                self.native.batch_step_qturns(
                    eid, kind, base_x, base_z, base_k, fx, fz, nodes, peaks, sel_mask=sel_mask,
                )
            except bk.BranchBudgetError as exc:
                raise QueryBudgetExceededError(str(exc)) from exc
            finally:
                self._busy, self._busy_tid = prev_busy, prev_tid

    def batch_step_meas(
        self,
        eid: int,
        kind: int,
        mx: NDArray[np.uint64],
        mz: NDArray[np.uint64],
        mk: int,
        uniforms: NDArray[np.float64],
        fx: NDArray[np.uint64],
        fz: NDArray[np.uint64],
        nodes: NDArray[np.int64],
        peaks: NDArray[np.int16],
        *,
        log_mass: NDArray[np.float64] | None = None,
        update_log_mass: bool = True,
        sel_mask: NDArray[np.bool_] | None = None,
        kick_x: NDArray[np.uint64] | None = None,
        kick_z: NDArray[np.uint64] | None = None,
        want_one_mask: NDArray[np.bool_] | None = None,
        out_true_m: NDArray[np.bool_] | None = None,
        out_p_chosen: NDArray[np.float64] | None = None,
    ) -> None:
        with self.lock:
            self._check_not_poisoned()
            prev_busy, prev_tid = self._busy, self._busy_tid
            self._busy, self._busy_tid = True, threading.get_ident()
            try:
                self.native.batch_step_meas(
                    eid, kind, mx, mz, mk, uniforms, fx, fz, nodes, peaks,
                    log_mass=log_mass, update_log_mass=update_log_mass,
                    sel_mask=sel_mask, kick_x=kick_x, kick_z=kick_z,
                    want_one_mask=want_one_mask, out_true_m=out_true_m,
                    out_p_chosen=out_p_chosen,
                )
            except bk.BranchBudgetError as exc:
                raise QueryBudgetExceededError(str(exc)) from exc
            finally:
                self._busy, self._busy_tid = prev_busy, prev_tid

    def batch_step_peek(
        self,
        eid: int,
        mx: NDArray[np.uint64],
        mz: NDArray[np.uint64],
        mk: int,
        fx: NDArray[np.uint64],
        fz: NDArray[np.uint64],
        nodes: NDArray[np.int64],
        out_p1: NDArray[np.float64],
    ) -> None:
        with self.lock:
            self._check_not_poisoned()
            prev_busy, prev_tid = self._busy, self._busy_tid
            self._busy, self._busy_tid = True, threading.get_ident()
            try:
                self.native.batch_step_peek(eid, mx, mz, mk, fx, fz, nodes, out_p1)
            except bk.BranchBudgetError as exc:
                raise QueryBudgetExceededError(str(exc)) from exc
            finally:
                self._busy, self._busy_tid = prev_busy, prev_tid

    def batch_step_postselect(
        self,
        eid: int,
        mx: NDArray[np.uint64],
        mz: NDArray[np.uint64],
        mk: int,
        desired_bits: NDArray[np.uint8] | NDArray[np.bool_],
        fx: NDArray[np.uint64],
        fz: NDArray[np.uint64],
        nodes: NDArray[np.int64],
        peaks: NDArray[np.int16],
        log_mass: NDArray[np.float64],
        *,
        sel_mask: NDArray[np.bool_] | None = None,
    ) -> int:
        with self.lock:
            self._check_not_poisoned()
            prev_busy, prev_tid = self._busy, self._busy_tid
            self._busy, self._busy_tid = True, threading.get_ident()
            try:
                return self.native.batch_step_postselect(
                    eid, mx, mz, mk, desired_bits, fx, fz, nodes, peaks, log_mass,
                    sel_mask=sel_mask,
                )
            except bk.BranchBudgetError as exc:
                raise QueryBudgetExceededError(str(exc)) from exc
            finally:
                self._busy, self._busy_tid = prev_busy, prev_tid

    def _call_native_ptrs(self, method_name: str, *args: Any) -> Any:
        with self.lock:
            self._check_not_poisoned()
            prev_busy, prev_tid = self._busy, self._busy_tid
            self._busy, self._busy_tid = True, threading.get_ident()
            try:
                return getattr(self.native, method_name)(*args)
            except bk.BranchBudgetError as exc:
                raise QueryBudgetExceededError(str(exc)) from exc
            finally:
                self._busy, self._busy_tid = prev_busy, prev_tid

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
        self.meas_cursor: int = 0
        self.reported_records: NDArray[np.bool_] | None = None

    def record_fault(self, slot_idx: int, choices: NDArray[np.int32]) -> None:
        self.fault_choices.append((int(slot_idx), np.asarray(choices, dtype=np.int32).copy()))

    def record_noise(self, choices: NDArray[np.int32]) -> None:
        self.noise_choices.append(np.asarray(choices, dtype=np.int32).copy())

    def record_noise_zeros(self, count: int) -> None:
        if count <= 0:
            return
        z = np.zeros(self.batch_size, dtype=np.int32)
        for _ in range(count):
            self.noise_choices.append(z)

    def record_meas_or_reset(
        self,
        meas_index: int | None,
        is_reset: bool,
        true_outcome: NDArray[np.bool_],
        p_chosen: NDArray[np.float64],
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
        fault_trace = [int(arr[s]) for _, arr in self.fault_choices]
        pauli_noise_trace = [int(arr[s]) for arr in self.noise_choices]
        reset_outcomes = [int(arr[s]) for arr in self.reset_outcomes]
        quantum_outcomes: dict[int, int] = {}
        step_probs: list[tuple[int | None, int, float]] = []
        for m_idx, _is_reset, q_arr, p_arr in self.meas_events:
            q_val = int(q_arr[s])
            step_probs.append((m_idx, q_val, float(p_arr[s])))
            if m_idx is not None:
                quantum_outcomes[m_idx] = q_val
        reported_outcomes: dict[int, int] = {}
        if self.reported_records is not None:
            row = self.reported_records[s]
            for j in range(row.shape[0]):
                reported_outcomes[j] = int(row[j])
        return {
            "fault_trace": fault_trace,
            "pauli_noise_trace": pauli_noise_trace,
            "reset_outcomes": reset_outcomes,
            "requested_quantum_outcomes": quantum_outcomes,
            "requested_outcomes": reported_outcomes,
            "step_probs": step_probs,
        }


class BranchBatch:
    """Per-batch stabilizer-branch walk backed by `_SharedBranchStore`."""

    def __init__(
        self,
        n_qubits: int,
        batch_size: int,
        store: _SharedBranchStore,
        *,
        record_trace: bool = False,
    ) -> None:
        self.n_qubits = int(n_qubits)
        self.nw = store.nw
        self.batch_size = int(batch_size)
        self.store = store
        self.U = ReferenceCHPTableau(self.n_qubits)
        self._pending_u: list[tuple[Any, ...]] = []
        self.frame_id: int = 0
        self.fx = np.zeros((self.batch_size, self.nw), dtype=np.uint64)
        self.fz = np.zeros((self.batch_size, self.nw), dtype=np.uint64)
        self.node = np.zeros(self.batch_size, dtype=np.int64)
        self.log_mass = np.zeros(self.batch_size, dtype=np.float64)
        self.peak = np.ones(self.batch_size, dtype=np.int16)
        self._fx_ptr: int = int(self.fx.ctypes.data)
        self._fz_ptr: int = int(self.fz.ctypes.data)
        self._node_ptr: int = int(self.node.ctypes.data)
        self._lm_ptr: int = int(self.log_mass.ctypes.data)
        self._peak_ptr: int = int(self.peak.ctypes.data)
        self.faults_realized: dict[str, int] = empty_faults_realized()
        self.trace: BranchDebugTrace | None = BranchDebugTrace(self.batch_size) if record_trace else None
        self.alive: NDArray[np.bool_] | None = None

    def clone_for_copy(self) -> BranchBatch:
        """Deep-copy all per-batch state while sharing `self.store`."""
        new = self.__class__.__new__(self.__class__)
        new.n_qubits = self.n_qubits
        new.nw = self.nw
        new.batch_size = self.batch_size
        new.store = self.store
        new.U = self.U.copy()
        new._pending_u = list(self._pending_u)
        new.frame_id = self.frame_id
        new.fx = self.fx.copy()
        new.fz = self.fz.copy()
        new.node = self.node.copy()
        new.log_mass = self.log_mass.copy()
        new.peak = self.peak.copy()
        new._fx_ptr = int(new.fx.ctypes.data)
        new._fz_ptr = int(new.fz.ctypes.data)
        new._node_ptr = int(new.node.ctypes.data)
        new._lm_ptr = int(new.log_mass.ctypes.data)
        new._peak_ptr = int(new.peak.ctypes.data)
        new.faults_realized = dict(self.faults_realized)
        new.trace = None
        new.alive = None if self.alive is None else self.alive.copy()
        return new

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
                canon = item[1]
                for g in item[2]:
                    U.do_unitary(canon, g)
            elif k == "SPP":
                U.do_spp(item[1], negate=item[2], dag=item[3])
            else:  # "BLK"
                for step in item[1]:
                    if step[0] == "U":
                        canon, grps = step[1], step[2]
                        for g in grps:
                            U.do_unitary(canon, g)
                    else:
                        grps, dag = step[1], step[2]
                        for terms_t, inv in grps:
                            U.do_spp(terms_t, negate=inv, dag=dag)
        self._pending_u.clear()

    def _u_row(
        self, q: int
    ) -> tuple[NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint64]]:
        if not self._pending_u:
            U = self.U
            return U.x2x[q], U.x2z[q], U.z2x[q], U.z2z[q]

        def _compile_row() -> tuple[
            NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint64]
        ]:
            self._sync_U()
            U = self.U
            return U.x2x[q].copy(), U.x2z[q].copy(), U.z2x[q].copy(), U.z2z[q].copy()

        _, row = self.store.get_or_compile_event((self.frame_id, "U_ROW", q), _compile_row)
        return row

    # ------------------------------------------------------------------
    # Internal event compilation
    # ------------------------------------------------------------------

    def _compile_qturn_event(
        self,
        canon: str,
        grp: tuple[int, ...],
        *,
        inverse: bool,
    ) -> tuple[
        NDArray[np.uint64] | None,
        NDArray[np.uint64] | None,
        NDArray[np.uint64],
        NDArray[np.uint64],
        NDArray[np.uint8],
        int,
        int,
        int,
        int,
    ]:
        self._sync_U()
        fac = compile_clifford_factors(self.U, canon, grp)
        if fac.p0 is not None and (words_any_nonzero(fac.p0.a_words) or words_any_nonzero(fac.p0.b_words)):
            p0_x: NDArray[np.uint64] | None = fac.p0.a_words
            p0_z: NDArray[np.uint64] | None = fac.p0.b_words
        else:
            p0_x = None
            p0_z = None
        seq = tuple(reversed(fac.r_axes)) if inverse else fac.r_axes
        k = len(seq)
        base_x = np.empty((k, self.nw), dtype=np.uint64)
        base_z = np.empty((k, self.nw), dtype=np.uint64)
        base_k = np.empty(k, dtype=np.uint8)
        flip = 2 if inverse else 0
        for j, ax in enumerate(seq):
            base_x[j] = ax.a_words
            base_z[j] = ax.b_words
            base_k[j] = (int(ax.kappa) + flip) & 3
        return (
            p0_x, p0_z, base_x, base_z, base_k,
            k, int(base_x.ctypes.data), int(base_z.ctypes.data), int(base_k.ctypes.data),
        )

    # ------------------------------------------------------------------
    # Unitary Cliffords, SPP, Skips, Clifford Faults
    # ------------------------------------------------------------------

    def apply_unitary_group(
        self,
        canon: str,
        grp: tuple[int, ...],
        mask: NDArray[np.bool_] | None = None,
    ) -> None:
        pre_fid = self.frame_id
        skip_mask: NDArray[np.bool_] | None = None
        if mask is not None:
            m_bool = mask if (type(mask) is np.ndarray and mask.dtype == np.bool_) else np.asarray(mask, dtype=np.bool_)
            if self.alive is not None:
                sm_c = (~m_bool) & self.alive
                if sm_c.any():
                    skip_mask = sm_c
            elif not m_bool.all():
                skip_mask = ~m_bool

        if skip_mask is not None:
            n_skip = int(np.count_nonzero(skip_mask))
            self.faults_realized["skipped_gates"] += n_skip
            eid, payload = self.store.get_or_compile_event(
                (pre_fid, "SKIP", canon, grp),
                lambda: self._compile_qturn_event(canon, grp, inverse=True),
            )
            p0_x, p0_z, _bx, _bz, _bk, n_qt, bx_p, bz_p, bk_p = payload
            if n_qt > 0:
                sm_k, sm_p = _bool_contig(skip_mask)
                self.store._call_native_ptrs(
                    "_call_batch_qturns_ptrs",
                    self.batch_size, sm_p, eid, bk.MBR_KIND_SKIP,
                    n_qt, bx_p, bz_p, bk_p,
                    self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr,
                )
                del sm_k
            if p0_x is not None and p0_z is not None:
                self.fx[skip_mask] ^= p0_x
                self.fz[skip_mask] ^= p0_z

        self._pending_u.append(("U", canon, grp))
        self.frame_id = self.store.advance_frame(pre_fid, ("U", canon, grp))

    def apply_unitary_groups(
        self,
        canon: str,
        grps: Sequence[tuple[int, ...]],
        mask_mat: NDArray[np.bool_] | None = None,
    ) -> None:
        """Apply all groups of a plain unitary instruction, amortizing frame-trie lock on fast path."""
        if not grps:
            return
        if mask_mat is None or (
            type(mask_mat) is np.ndarray and mask_mat.dtype == np.bool_ and bool(mask_mat.all())
        ):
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
        self,
        terms: Sequence[tuple[int, str]],
        negate: bool,
        dag: bool,
        mask: NDArray[np.bool_] | None = None,
    ) -> None:
        terms_t = tuple((int(q), p) for q, p in terms)
        neg_b = bool(negate)
        dag_b = bool(dag)
        pre_fid = self.frame_id
        skip_mask: NDArray[np.bool_] | None = None
        if mask is not None:
            m_bool = mask if (type(mask) is np.ndarray and mask.dtype == np.bool_) else np.asarray(mask, dtype=np.bool_)
            if self.alive is not None:
                sm_c = (~m_bool) & self.alive
                if sm_c.any():
                    skip_mask = sm_c
            elif not m_bool.all():
                skip_mask = ~m_bool

        if skip_mask is not None:
            n_skip = int(np.count_nonzero(skip_mask))
            self.faults_realized["skipped_gates"] += n_skip
            def _compile_skip_spp() -> tuple[NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint8], int, int, int] | None:
                self._sync_U()
                ax = compile_pauli_product(self.U, terms_t, negate=neg_b ^ dag_b)
                if not (words_any_nonzero(ax.a_words) or words_any_nonzero(ax.b_words)):
                    return None
                bx = np.ascontiguousarray(ax.a_words.reshape(1, self.nw))
                bz = np.ascontiguousarray(ax.b_words.reshape(1, self.nw))
                bk_a = np.array([int(ax.kappa) & 3], dtype=np.uint8)
                return bx, bz, bk_a, int(bx.ctypes.data), int(bz.ctypes.data), int(bk_a.ctypes.data)
            eid, payload = self.store.get_or_compile_event(
                (pre_fid, "SKIP_SPP", terms_t, neg_b, dag_b),
                _compile_skip_spp,
            )
            if payload is not None:
                _bx, _bz, _bk, bx_p, bz_p, bk_p = payload
                sm_k, sm_p = _bool_contig(skip_mask)
                self.store._call_native_ptrs(
                    "_call_batch_qturns_ptrs",
                    self.batch_size, sm_p, eid, bk.MBR_KIND_SKIP,
                    1, bx_p, bz_p, bk_p,
                    self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr,
                )
                del sm_k

        self._pending_u.append(("SPP", terms_t, neg_b, dag_b))
        self.frame_id = self.store.advance_frame(pre_fid, ("SPP", terms_t, neg_b, dag_b))

    def apply_clifford_fault(
        self,
        gate_name: str,
        targets: Sequence[int],
        mask: NDArray[np.bool_],
    ) -> None:
        m_bool = np.asarray(mask, dtype=np.bool_)
        if self.alive is not None:
            m_bool = m_bool & self.alive
        if not bool(m_bool.any()):
            return
        grp = tuple(int(q) for q in targets)
        eid, payload = self.store.get_or_compile_event(
            (self.frame_id, "CFAULT", gate_name, grp),
            lambda: self._compile_qturn_event(gate_name, grp, inverse=False),
        )
        p0_x, p0_z, _bx, _bz, _bk, n_qt, bx_p, bz_p, bk_p = payload
        # CFAULT contract: apply F ^= p0 BEFORE computing quarter-turn sign_bits.
        if p0_x is not None and p0_z is not None:
            self.fx[m_bool] ^= p0_x
            self.fz[m_bool] ^= p0_z
        if n_qt == 0:
            return
        mb_k, mb_p = _bool_contig(m_bool)
        self.store._call_native_ptrs(
            "_call_batch_qturns_ptrs",
            self.batch_size, mb_p, eid, bk.MBR_KIND_CFAULT,
            n_qt, bx_p, bz_p, bk_p,
            self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr,
        )
        del mb_k

    # ------------------------------------------------------------------
    # Pauli Frame Updates (Faults & Feedback)
    # ------------------------------------------------------------------

    def apply_pauli_1q(self, q: int, pauli: Literal["X", "Y", "Z"], mask: NDArray[np.bool_], *, is_fault: bool = False) -> None:
        m_bool = np.asarray(mask, dtype=np.bool_)
        if self.alive is not None:
            m_bool = m_bool & self.alive
        n_act = int(np.count_nonzero(m_bool))
        if n_act == 0:
            return
        if is_fault:
            self.faults_realized["pauli_faults"] += n_act
        x2x_q, x2z_q, z2x_q, z2z_q = self._u_row(q)
        if pauli == "X":
            self.fx[m_bool] ^= x2x_q
            self.fz[m_bool] ^= x2z_q
        elif pauli == "Z":
            self.fx[m_bool] ^= z2x_q
            self.fz[m_bool] ^= z2z_q
        else:
            self.fx[m_bool] ^= x2x_q ^ z2x_q
            self.fz[m_bool] ^= x2z_q ^ z2z_q

    def apply_pauli_mask(self, pauli: Literal["X", "Y", "Z"], mask: NDArray[np.bool_], *, is_fault: bool = True) -> None:
        m_s = np.asarray(mask[: self.n_qubits], dtype=np.bool_)
        affected = np.flatnonzero(np.any(m_s, axis=1))
        if affected.size == 0:
            return
        for q_np in affected:
            self.apply_pauli_1q(int(q_np), pauli, m_s[int(q_np)], is_fault=is_fault)

    def apply_pauli_masks_xz(self, xm: NDArray[np.bool_], zm: NDArray[np.bool_], *, is_fault: bool = True) -> None:
        xm_s = np.asarray(xm[: self.n_qubits], dtype=np.bool_)
        zm_s = np.asarray(zm[: self.n_qubits], dtype=np.bool_)
        if self.alive is not None:
            xm_s = xm_s & self.alive[None, :]
            zm_s = zm_s & self.alive[None, :]
        if is_fault:
            n_f = int(np.count_nonzero(xm_s | zm_s))
            if n_f == 0:
                return
            self.faults_realized["pauli_faults"] += n_f
        for q_np in np.flatnonzero(np.any(xm_s, axis=1)):
            q = int(q_np)
            sel = xm_s[q]
            x2x_q, x2z_q, _, _ = self._u_row(q)
            self.fx[sel] ^= x2x_q
            self.fz[sel] ^= x2z_q
        for q_np in np.flatnonzero(np.any(zm_s, axis=1)):
            q = int(q_np)
            sel = zm_s[q]
            _, _, z2x_q, z2z_q = self._u_row(q)
            self.fx[sel] ^= z2x_q
            self.fz[sel] ^= z2z_q

    def apply_pauli_words_masked(
        self,
        px: NDArray[np.uint64],
        pz: NDArray[np.uint64],
        shots: NDArray[np.intp],
        *,
        fault_count: int = 0,
    ) -> None:
        """XOR pulled-back `(px, pz)` words onto `shots` without allocating dense `(n_qubits, B)` masks."""
        if fault_count:
            self.faults_realized["pauli_faults"] += int(fault_count)
        if shots.size == 0:
            return
        self.fx[shots] ^= px
        self.fz[shots] ^= pz

    def apply_pauli_sparse_fixed(
        self,
        qubits: NDArray[np.intp],
        shots: NDArray[np.intp],
        do_x: bool,
        do_z: bool,
        *,
        is_fault: bool = True,
    ) -> None:
        """Sparse XOR for fixed single-qubit Pauli (`X_ERROR`/`Y_ERROR`/`Z_ERROR`) on distinct targets."""
        if shots.size == 0:
            return
        if is_fault:
            self.faults_realized["pauli_faults"] += int(shots.size)
        self._sync_U()
        U = self.U
        if do_x and do_z:
            np.bitwise_xor.at(self.fx, shots, U.x2x[qubits] ^ U.z2x[qubits])
            np.bitwise_xor.at(self.fz, shots, U.x2z[qubits] ^ U.z2z[qubits])
        elif do_x:
            np.bitwise_xor.at(self.fx, shots, U.x2x[qubits])
            np.bitwise_xor.at(self.fz, shots, U.x2z[qubits])
        else:
            np.bitwise_xor.at(self.fx, shots, U.z2x[qubits])
            np.bitwise_xor.at(self.fz, shots, U.z2z[qubits])

    def apply_pauli_sparse_1q(
        self,
        qubits: NDArray[np.intp],
        shots: NDArray[np.intp],
        x_bits: NDArray[np.bool_],
        z_bits: NDArray[np.bool_],
        *,
        is_fault: bool = True,
    ) -> None:
        """Sparse XOR for 1Q Pauli noise (`DEPOLARIZE1`/`PAULI_CHANNEL_1`) on distinct targets."""
        if shots.size == 0:
            return
        if is_fault:
            self.faults_realized["pauli_faults"] += int(shots.size)
        self._sync_U()
        U = self.U
        if bool(x_bits.any()):
            qs_x = qubits[x_bits]
            ss_x = shots[x_bits]
            np.bitwise_xor.at(self.fx, ss_x, U.x2x[qs_x])
            np.bitwise_xor.at(self.fz, ss_x, U.x2z[qs_x])
        if bool(z_bits.any()):
            qs_z = qubits[z_bits]
            ss_z = shots[z_bits]
            np.bitwise_xor.at(self.fx, ss_z, U.z2x[qs_z])
            np.bitwise_xor.at(self.fz, ss_z, U.z2z[qs_z])

    def apply_pauli_sparse_2q(
        self,
        q0s: NDArray[np.intp],
        q1s: NDArray[np.intp],
        shots: NDArray[np.intp],
        x0: NDArray[np.bool_],
        z0: NDArray[np.bool_],
        x1: NDArray[np.bool_],
        z1: NDArray[np.bool_],
        *,
        is_fault: bool = True,
    ) -> None:
        """Sparse XOR for 2Q Pauli noise (`DEPOLARIZE2`/`PAULI_CHANNEL_2`) on distinct targets."""
        if shots.size == 0:
            return
        if is_fault:
            self.faults_realized["pauli_faults"] += (
                int(np.count_nonzero(x0 | z0)) + int(np.count_nonzero(x1 | z1))
            )
        self._sync_U()
        U = self.U
        if bool(x0.any()):
            np.bitwise_xor.at(self.fx, shots[x0], U.x2x[q0s[x0]])
            np.bitwise_xor.at(self.fz, shots[x0], U.x2z[q0s[x0]])
        if bool(z0.any()):
            np.bitwise_xor.at(self.fx, shots[z0], U.z2x[q0s[z0]])
            np.bitwise_xor.at(self.fz, shots[z0], U.z2z[q0s[z0]])
        if bool(x1.any()):
            np.bitwise_xor.at(self.fx, shots[x1], U.x2x[q1s[x1]])
            np.bitwise_xor.at(self.fz, shots[x1], U.x2z[q1s[x1]])
        if bool(z1.any()):
            np.bitwise_xor.at(self.fx, shots[z1], U.z2x[q1s[z1]])
            np.bitwise_xor.at(self.fz, shots[z1], U.z2z[q1s[z1]])

    # ------------------------------------------------------------------
    # Magic Gates: T, T_DAG, CCZ
    # ------------------------------------------------------------------

    def apply_magic(
        self,
        tag: str,
        targets: Sequence[int],
        mask: NDArray[np.bool_] | None = None,
    ) -> None:
        alive = self.alive
        if alive is not None and not bool(alive.any()):
            return
        if tag in ("T", "T_DAG"):
            exps_ptr = _T_EXPS_PTR if tag == "T" else _TDAG_EXPS_PTR
            m_arr = None if mask is None else np.asarray(mask, dtype=np.bool_)
            for g_idx, q_raw in enumerate(targets):
                q = int(q_raw)
                sel: NDArray[np.bool_] | None = None
                if m_arr is not None:
                    row = m_arr if m_arr.ndim == 1 else m_arr[g_idx]
                    if alive is not None:
                        row = row & alive
                    n_act = int(np.count_nonzero(row))
                    if n_act == 0:
                        continue
                    if n_act < row.size:
                        sel = row
                elif alive is not None:
                    sel = alive
                def _compile_t(qq: int = q) -> tuple[NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint8], int, int, int]:
                    self._sync_U()
                    ax = compile_pauli_product(self.U, [(qq, "Z")])
                    ax_x = np.ascontiguousarray(ax.a_words.reshape(1, self.nw))
                    ax_z = np.ascontiguousarray(ax.b_words.reshape(1, self.nw))
                    bk_a = np.array([int(ax.kappa) & 3], dtype=np.uint8)
                    return ax_x, ax_z, bk_a, int(ax_x.ctypes.data), int(ax_z.ctypes.data), int(bk_a.ctypes.data)
                eid, (_ax_x, _ax_z, _bk, ax_xp, ax_zp, bk_p) = self.store.get_or_compile_event(
                    (self.frame_id, tag, q), _compile_t
                )
                sel_k, sel_p = _bool_contig(sel)
                self.store._call_native_ptrs(
                    "_call_batch_rotations_ptrs",
                    self.batch_size, sel_p, eid, bk.MBR_KIND_T,
                    1, ax_xp, ax_zp,
                    1, ax_xp, ax_zp, bk_p, exps_ptr, _T_FLIP_MASKS_PTR,
                    self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr,
                )
                del sel_k
            return

        if tag != "CCZ":
            raise ValueError(f"Unsupported magic tag {tag!r}")

        m_arr = None if mask is None else np.asarray(mask, dtype=np.bool_)
        for g_idx, off in enumerate(range(0, len(targets), 3)):
            a, b, c = int(targets[off]), int(targets[off + 1]), int(targets[off + 2])
            sel = None
            if m_arr is not None:
                row = m_arr if m_arr.ndim == 1 else m_arr[g_idx]
                if alive is not None:
                    act = row & alive
                    n_skip = int(np.count_nonzero((~row) & alive))
                    self.faults_realized["skipped_cczs"] += n_skip
                    if not bool(act.any()):
                        continue
                    sel = act
                else:
                    n_act = int(np.count_nonzero(row))
                    n_skip = int(row.size - n_act)
                    self.faults_realized["skipped_cczs"] += n_skip
                    if n_act == 0:
                        continue
                    if n_skip > 0:
                        sel = row
            elif alive is not None:
                sel = alive
            def _compile_ccz(qa: int = a, qb: int = b, qc: int = c) -> tuple[
                NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint64], NDArray[np.uint8],
                int, int, int, int, int,
            ]:
                self._sync_U()
                za = compile_pauli_product(self.U, [(qa, "Z")])
                zb = compile_pauli_product(self.U, [(qb, "Z")])
                zc = compile_pauli_product(self.U, [(qc, "Z")])
                gen_x = np.ascontiguousarray(np.stack((za.a_words, zb.a_words, zc.a_words), axis=0))
                gen_z = np.ascontiguousarray(np.stack((za.b_words, zb.b_words, zc.b_words), axis=0))
                base_x = np.empty((7, self.nw), dtype=np.uint64)
                base_z = np.empty((7, self.nw), dtype=np.uint64)
                base_k = np.empty(7, dtype=np.uint8)
                base_x[0], base_z[0], base_k[0] = za.a_words, za.b_words, int(za.kappa) & 3
                base_x[1], base_z[1], base_k[1] = zb.a_words, zb.b_words, int(zb.kappa) & 3
                base_x[2], base_z[2], base_k[2] = zc.a_words, zc.b_words, int(zc.kappa) & 3
                ab_x, ab_z, ab_k = pauli_multiply(za.a_words, za.b_words, za.kappa, zb.a_words, zb.b_words, zb.kappa)
                ac_x, ac_z, ac_k = pauli_multiply(za.a_words, za.b_words, za.kappa, zc.a_words, zc.b_words, zc.kappa)
                bc_x, bc_z, bc_k = pauli_multiply(zb.a_words, zb.b_words, zb.kappa, zc.a_words, zc.b_words, zc.kappa)
                abc_x, abc_z, abc_k = pauli_multiply(ab_x, ab_z, ab_k, zc.a_words, zc.b_words, zc.kappa)
                base_x[3], base_z[3], base_k[3] = ab_x, ab_z, ab_k & 3
                base_x[4], base_z[4], base_k[4] = ac_x, ac_z, ac_k & 3
                base_x[5], base_z[5], base_k[5] = bc_x, bc_z, bc_k & 3
                base_x[6], base_z[6], base_k[6] = abc_x, abc_z, abc_k & 3
                return (
                    gen_x, gen_z, base_x, base_z, base_k,
                    int(gen_x.ctypes.data), int(gen_z.ctypes.data),
                    int(base_x.ctypes.data), int(base_z.ctypes.data), int(base_k.ctypes.data),
                )

            eid, (_gx, _gz, _bx, _bz, _bk, gx_p, gz_p, bx_p, bz_p, bk_p) = self.store.get_or_compile_event(
                (self.frame_id, "CCZ", a, b, c), _compile_ccz
            )
            sel_k, sel_p = _bool_contig(sel)
            self.store._call_native_ptrs(
                "_call_batch_rotations_ptrs",
                self.batch_size, sel_p, eid, bk.MBR_KIND_CCZ,
                3, gx_p, gz_p,
                7, bx_p, bz_p, bk_p, _CCZ_EXPS_PTR, _CCZ_FLIP_MASKS_PTR,
                self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr,
            )
            del sel_k

    # ------------------------------------------------------------------
    # Measurements, Resets, Peek, Postselect, Unmatched Noisy Reset
    # ------------------------------------------------------------------

    def measure_or_reset(
        self,
        terms: Sequence[tuple[int, str]],
        rng: np.random.Generator,
        *,
        is_reset: bool = False,
        reset_qubit: int | None = None,
        reset_basis: Literal["X", "Y", "Z"] | None = None,
        negate: bool = False,
        meas_index: int | None = None,
    ) -> NDArray[np.bool_]:
        # F5 determinism: ALWAYS draw exact 1 uniform per shot, even when deterministic.
        u = rng.random(self.batch_size)
        if is_reset:
            assert reset_qubit is not None and reset_basis is not None
            q = int(reset_qubit)
            kick_p = _RESET_KICK[reset_basis]
            def _compile_reset() -> tuple[
                NDArray[np.uint64], NDArray[np.uint64], int, NDArray[np.uint64], NDArray[np.uint64],
                int, int, int, int,
            ]:
                self._sync_U()
                obs = compile_pauli_product(self.U, [(q, reset_basis)])
                kick = compile_pauli_product(self.U, [(q, kick_p)])
                return (
                    obs.a_words, obs.b_words, int(obs.kappa) & 3, kick.a_words, kick.b_words,
                    int(obs.a_words.ctypes.data), int(obs.b_words.ctypes.data),
                    int(kick.a_words.ctypes.data), int(kick.b_words.ctypes.data),
                )
            eid, (_mx, _mz, mk, _kx, _kz, mx_p, mz_p, kx_p, kz_p) = self.store.get_or_compile_pauli_event(
                (self.frame_id, "M_RST", q, reset_basis), _compile_reset
            )
        else:
            terms_t = terms if type(terms) is tuple else tuple((int(q), p) for q, p in terms)
            neg_b = bool(negate)
            def _compile_meas() -> tuple[NDArray[np.uint64], NDArray[np.uint64], int, int, int]:
                self._sync_U()
                obs = compile_pauli_product(self.U, terms_t, negate=neg_b)
                return (
                    obs.a_words, obs.b_words, int(obs.kappa) & 3,
                    int(obs.a_words.ctypes.data), int(obs.b_words.ctypes.data),
                )
            eid, (_mx, _mz, mk, mx_p, mz_p) = self.store.get_or_compile_pauli_event(
                (self.frame_id, "M_OBS", terms_t, neg_b), _compile_meas
            )
            kx_p = kz_p = 0

        true_m = np.zeros(self.batch_size, dtype=np.bool_)
        alive = self.alive
        if alive is not None and not bool(alive.any()):
            if self.trace is not None:
                self.trace.record_meas_or_reset(
                    meas_index, is_reset, true_m, np.ones(self.batch_size, dtype=np.float64)
                )
            return true_m
        p_chosen = np.ones(self.batch_size, dtype=np.float64) if self.trace is not None else None
        sel_k, sel_p = _bool_contig(alive)
        self.store._call_native_ptrs(
            "_call_batch_meas_ptrs",
            self.batch_size, sel_p, eid, bk.MBR_KIND_MEAS,
            mx_p, mz_p, mk, int(u.ctypes.data),
            kx_p, kz_p, 0, 1,
            self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr, self._lm_ptr,
            int(true_m.ctypes.data), 0 if p_chosen is None else int(p_chosen.ctypes.data),
        )
        del sel_k
        if self.trace is not None:
            assert p_chosen is not None
            self.trace.record_meas_or_reset(meas_index, is_reset, true_m, p_chosen)
        return true_m

    def peek_pauli_born_batch(
        self,
        targets: Sequence[int] | NDArray[np.int_],
        pauli: Literal["X", "Y", "Z"] = "Z",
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
            fx_a = np.ascontiguousarray(self.fx[alive_idx])
            fz_a = np.ascontiguousarray(self.fz[alive_idx])
            node_a = np.ascontiguousarray(self.node[alive_idx])
            tmp = np.empty(alive_idx.size, dtype=np.float64)
            fx_ap, fz_ap, node_ap, tmp_p = (
                int(fx_a.ctypes.data), int(fz_a.ctypes.data), int(node_a.ctypes.data), int(tmp.ctypes.data)
            )
            n_al = int(alive_idx.size)
        for row_i, q in enumerate(t_list):
            def _compile_peek(qq: int = q) -> tuple[NDArray[np.uint64], NDArray[np.uint64], int, int, int]:
                self._sync_U()
                obs = compile_pauli_product(self.U, [(qq, pauli)])
                return (
                    obs.a_words, obs.b_words, int(obs.kappa) & 3,
                    int(obs.a_words.ctypes.data), int(obs.b_words.ctypes.data),
                )
            eid, (_mx, _mz, mk, mx_p, mz_p) = self.store.get_or_compile_pauli_event(
                (self.frame_id, "M_OBS", ((q, pauli),), False), _compile_peek
            )
            if alive_idx is not None:
                self.store._call_native_ptrs(
                    "_call_batch_peek_ptrs", n_al, eid, mx_p, mz_p, mk, fx_ap, fz_ap, node_ap, tmp_p
                )
                out[row_i, alive_idx] = tmp
            else:
                row_out = out[row_i]
                self.store._call_native_ptrs(
                    "_call_batch_peek_ptrs",
                    self.batch_size, eid, mx_p, mz_p, mk,
                    self._fx_ptr, self._fz_ptr, self._node_ptr, int(row_out.ctypes.data),
                )
        return out

    def postselect_pauli_batch(
        self,
        q: int,
        flip_mask: NDArray[np.bool_],
        desired_bits: Any,
        pauli: Literal["X", "Y", "Z"] = "Z",
    ) -> None:
        m_bool = np.asarray(flip_mask, dtype=np.bool_)
        if self.alive is not None:
            m_bool = m_bool & self.alive
        if not bool(np.any(m_bool)):
            return
        q_int = int(q)
        if (
            type(desired_bits) is np.ndarray
            and desired_bits.ndim == 1
            and desired_bits.shape[0] == self.batch_size
            and desired_bits.dtype in (np.bool_, np.uint8)
            and desired_bits.flags.c_contiguous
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

        def _compile_post() -> tuple[NDArray[np.uint64], NDArray[np.uint64], int, int, int]:
            self._sync_U()
            obs = compile_pauli_product(self.U, [(q_int, pauli)])
            return (
                obs.a_words, obs.b_words, int(obs.kappa) & 3,
                int(obs.a_words.ctypes.data), int(obs.b_words.ctypes.data),
            )
        eid, (mx, mz, mk, _mx_p, _mz_p) = self.store.get_or_compile_pauli_event(
            (self.frame_id, "M_OBS", ((q_int, pauli),), False), _compile_post
        )

        fail_shot = self.store.batch_step_postselect(
            eid, mx, mz, mk, des_u8, self.fx, self.fz, self.node, self.peak, self.log_mass,
            sel_mask=m_bool,
        )
        if fail_shot >= 0:
            raise ImpossiblePostselectionError(
                f"Impossible postselection on qubit {q_int} ({pauli}) for shot {fail_shot}"
            )

    def unmatched_noisy_reset(
        self,
        reset_zero_mask: NDArray[np.bool_],
        reset_one_mask: NDArray[np.bool_],
        rng: np.random.Generator,
        pauli: Literal["X", "Y", "Z"] = "Z",
        order: Sequence[int] | None = None,
    ) -> None:
        z_arr = np.asarray(reset_zero_mask, dtype=np.bool_)
        o_arr = np.asarray(reset_one_mask, dtype=np.bool_)
        comb = z_arr | o_arr
        if self.alive is not None:
            comb = comb & self.alive[None, :]
        if not np.any(comb):
            return
        one_b = np.broadcast_to(o_arr, comb.shape)
        qs = (
            list(dict.fromkeys(int(x) for x in order))
            if order is not None
            else [int(x) for x in np.flatnonzero(np.any(comb, axis=1))]
        )
        kick_p = _RESET_KICK[pauli]
        for q in qs:
            comb_q = np.ascontiguousarray(comb[q], dtype=np.bool_)
            if not bool(comb_q.any()):
                continue
            # F5 determinism: draw exact 1 uniform per shot of batch.
            u_all = rng.random(self.batch_size)
            def _compile_ureset(qq: int = q) -> tuple[
                NDArray[np.uint64], NDArray[np.uint64], int, NDArray[np.uint64], NDArray[np.uint64],
                int, int, int, int,
            ]:
                self._sync_U()
                obs = compile_pauli_product(self.U, [(qq, pauli)])
                kick = compile_pauli_product(self.U, [(qq, kick_p)])
                return (
                    obs.a_words, obs.b_words, int(obs.kappa) & 3, kick.a_words, kick.b_words,
                    int(obs.a_words.ctypes.data), int(obs.b_words.ctypes.data),
                    int(kick.a_words.ctypes.data), int(kick.b_words.ctypes.data),
                )
            eid, (_mx, _mz, mk, _kx, _kz, mx_p, mz_p, kx_p, kz_p) = self.store.get_or_compile_pauli_event(
                (self.frame_id, "M_RST", q, pauli), _compile_ureset
            )
            want_one_q = np.ascontiguousarray(one_b[q], dtype=np.bool_)
            # Trace-preserving channel: log_mass stays UNCHANGED.
            self.store._call_native_ptrs(
                "_call_batch_meas_ptrs",
                self.batch_size, int(comb_q.ctypes.data), eid, bk.MBR_KIND_URESET,
                mx_p, mz_p, mk, int(u_all.ctypes.data),
                kx_p, kz_p, int(want_one_q.ctypes.data), 0,
                self._fx_ptr, self._fz_ptr, self._node_ptr, self._peak_ptr, 0,
                0, 0,
            )

    # ------------------------------------------------------------------
    # State Inspection & Getters
    # ------------------------------------------------------------------

    def state_vector(
        self,
        shot: int,
        *,
        endian: Literal["little", "big"] = "little",
        normalize: bool = True,
    ) -> NDArray[np.complex128]:
        if self.n_qubits > 26:
            raise ValueError(f"state_vector requires num_qubits <= 26, got {self.n_qubits}")
        self._sync_U()
        s = int(shot)
        nid = int(self.node[s])
        psi = self.store.node_dense(nid, endian="little")
        fx_s = self.fx[s]
        fz_s = self.fz[s]
        if int(fx_s[0]) != 0 or int(fz_s[0]) != 0:
            k_f = int(fx_s[0] & fz_s[0]).bit_count() & 3
            psi = _apply_pauli_to_dense_le(psi, fx_s, fz_s, k_f)
        psi = apply_reference_tableau_to_statevector(psi, self.U, endian="little")
        if not normalize:
            psi = np.ascontiguousarray(psi * math.exp(0.5 * float(self.log_mass[s])))
        if endian == "big" and self.n_qubits > 1:
            psi = np.ascontiguousarray(
                psi.reshape((2,) * self.n_qubits).transpose(tuple(range(self.n_qubits - 1, -1, -1))).ravel()
            )
        return psi

    def branch_mass(self, shot: int) -> float:
        return math.exp(float(self.log_mass[int(shot)]))

    def branch_state(self, shot: int) -> BranchStateSnapshot:
        self._sync_U()
        s = int(shot)
        nid = int(self.node[s])
        with self.store.lock:
            self.store._check_not_poisoned()
            prev_busy, prev_tid = self.store._busy, self.store._busy_tid
            self.store._busy, self.store._busy_tid = True, threading.get_ident()
            try:
                nb, npd, tpk = self.store.native.node_info(nid)
                raw_branches = self.store.native.node_branches(nid)
                try:
                    converted = tuple(
                        (w, st.to_phase_qfe(PhaseQFEComponent)) for w, st in raw_branches
                    )
                finally:
                    for _, st in raw_branches:
                        st.close()
                pending = self.store.native.node_pending(nid)
            finally:
                self.store._busy, self.store._busy_tid = prev_busy, prev_tid
        return BranchStateSnapshot(
            node_id=nid,
            n_branches=nb,
            n_pending=npd,
            transient_peak=tpk,
            peak=int(self.peak[s]),
            log_mass=float(self.log_mass[s]),
            frame_x=self.fx[s].copy(),
            frame_z=self.fz[s].copy(),
            tableau=self.U.to_stim_tableau(),
            branches=converted,
            pending=pending,
        )

    def peak_per_shot(self) -> NDArray[np.int16]:
        return self.peak.copy()
