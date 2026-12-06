"""MagicsideSimulator: non-Clifford Phase-QFE circuit simulator for stimside."""

from __future__ import annotations

import collections
import copy
import ctypes
import dataclasses
import functools
import math
import os
import pickle
import struct
import types
import warnings
import weakref
from typing import Any, Callable, Literal, Mapping, Sequence

import numpy as np
from numpy.typing import NDArray
import stim  # type: ignore[import-untyped]

from stimside._magic.branch_backend import (
    BranchBatch, BranchDebugTrace, BranchStateSnapshot,
    _BRANCH_STORE_MAX_BYTES as _BB_MAX_BYTES, _BRANCH_STORE_MAX_NODES as _BB_MAX_NODES,
    _SharedBranchStore, _StoreOwnerToken, accumulate_retired_counters, copy_retired_counters,
    effective_store_max_bytes, effective_store_max_nodes, empty_faults_realized,
    empty_retired_counters,
)
from stimside._magic.channels import (
    FEEDBACK_2Q_GATES, PAULI_2Q_ORDER, CompiledCliffordFactorList, CompiledOpenBlockRecord,
    CorrelatedNoiseRecord, FrameEvent, HeraldedNoiseRecord, LeftSppEvent, LeftUnitaryEvent,
    MagicTermRecord, MeasurementRecord, PauliNoiseRecord, ResetRecord, apply_clifford_factors,
    compile_clifford_factors, compile_pauli_measurement_c15, compile_pauli_product, compile_reset_c15,
    emit_magic_terms, infer_total_data_qubits, normalize_choice_map, normalize_pauli_slot_map,
    sample_categorical_branch, sample_heralded_pauli_branch,
    split_pauli_product_targets,
)
from stimside._magic.live_store import (
    LiveExpansions, block_table, born_outcomes, engine_numerics_available, raise_born_failure,
    raise_factor_failure, raise_split_failure, register_own_axis, register_own_list,
)
from stimside._native import branch_kernels as _bk
from stimside._native.magic_engine import CLS_ACTIVE, CLS_DEAD, CLS_TRIVIAL, MagicBatchEngine
from stimside._magic.gates import (
    CliffordFaultChannel, CompiledPauliAxis, canonical_clifford_gate_name_and_arity,
    canonical_gate_data, coerce_strict_int, extract_inline_faults_from_ir,
    merge_and_validate_fault_channels, parse_clifford_fault_instruction,
)
from stimside._magic.plan import DirectPlan, SelectorPlan, compile_direct, compile_open_block, compile_selector
from stimside._magic.sparse_noise import (
    NoiseBlock, SparseExecPlan, compile_block_pulled_back, compile_sparse_exec_plan,
    cond_cdf_for_channel, sample_noise_block, sample_sparse_positions,
)
from stimside._magic.statevector import extract_data_expansion, reconstruct_statevector
from stimside._magic.trajectory import prepare_run_maps, run_direct, run_selector
from stimside._magic.phase_qfe import (
    DEFAULT_ATOL, ImpossiblePostselectionError, K1_CANCEL_REL_TOL, ShotExpansion,
    _ExpansionBudgetError, apply_compiled_block, apply_pauli,
    apply_quarter_turn, measure_expansion, measure_expansions_batch, project_diagonal,
    validate_atol,
)
from stimside._magic.query import (
    PreparedQueryPlan, QueryBudget, QueryBudgetExceededError, run_query_batch,
    _normalize_realization, _prepare_queries_from_ir,
)
from stimside.op_handlers.abstract_op_handler import CompiledOpHandler, OpHandler, _TrivialCompiledOpHandler
from stimside.op_handlers.seam import SyncRngs
from stimside.op_handlers.leakage_handlers.leakage_uint8_coset import CompiledLeakageUint8Coset
from stimside.op_handlers.leakage_handlers.leakage_uint8_magic import (
    CompiledLeakageUint8Magic, LeakageUint8Magic, _strip_circuit_for_noiseless_ref,
)
from stimside.op_handlers.leakage_handlers.tag_registry import MAGIC_TAGS as _MAGIC_TAGS, validate_magic_op
from stimside.util.bitwords import (
    first_set_bit_in_words, unit_bit_words, word_dot_parity, words_any_nonzero,
)
from stimside.util.circuit import (
    apply_coords_op, check_replay, format_detector_flips, pack_shot_flips,
    reduce_hermitian_pauli_product, stack_measurement_columns, unroll_circuit,
)
from stimside.util.circuit_ir import CircuitIR, build_ir
from stimside.util.leakage_events import LeakageEvent, LeakageEventsRecorderMixin
from stimside.util.reference_chp import PackedSymplecticTables, ReferenceCHPTableau
from stimside.util.seeding import derived_seed
from stimside.util.sync_rng import (
    apply_sync_meas_flips, build_sync_rngs, conditioned_targets_per_shot, draw_tab_rng_bit,
    exec_sync_correlated_error, exec_sync_heralded_noise, exec_sync_pauli_batch,
)
from stimside.util.unleaked_to_leaked import UnleakedToLeakedRecordsMixin

FAULT_MODES: dict[str, Literal["DIRECT", "SELECTOR"]] = {"DIRECT": "DIRECT", "SELECTOR": "SELECTOR"}
BACKENDS: dict[str, Literal["STREAM", "QUERY"]] = {"STREAM": "STREAM", "QUERY": "QUERY"}
M2D_MODES: dict[str, Literal["auto", "magicside", "stim", "zero"]] = {
    "auto": "auto", "magicside": "magicside", "magic": "magicside", "noiseless_magic": "magicside",
    "stim": "stim", "clifford": "stim", "zero": "zero", "skip": "zero",
}


# Private switch (no public flag): True keeps the live per-shot expansions in the C++
# MagicBatchEngine behind the `_live_exps` proxy; False keeps the reference Python list.
_LIVE_STORE_ENGINE = True


_BRANCH_ENGINE_RAW: str = os.environ.get("STIMSIDE_MAGICSIDE_ENGINE", "terms")


def _parse_branch_engine_env(raw: str) -> bool | None:
    norm = raw.strip().lower()
    if norm in ("", "terms"):
        return False
    if norm == "branches":
        return True
    return None


# Private switch (no public flag): stabilizer-branch engine ("terms" default, or "branches").
# Invalid env values are stored as None and raise ValueError only when MagicsideSimulator chooses an engine.
_BRANCH_ENGINE: bool | None = _parse_branch_engine_env(_BRANCH_ENGINE_RAW)
_BRANCH_STORE_MAX_NODES: int = _BB_MAX_NODES
_BRANCH_STORE_MAX_BYTES: int = _BB_MAX_BYTES
_DEFAULT_BRANCH_MAX_COMPONENTS: int = 256
_DEFAULT_HANDOVER_TERM_MAX_COMPONENTS: int = 4096
_DEFAULT_PROBE_WORK_LIMIT: int = 1_500_000
_PROBE_TARGET_SHOTS: int = 1000
_MAX_SWITCHED_BATCHES_BEFORE_STAY: int = 8


class MagicsideEngineWarning(UserWarning):
    """Warning emitted when the stabilizer-branch engine falls back to the term engine."""

# Private E1 reference-tableau memo controls (per-instance bounded LRU; off for compiled engines).
_REF_MEMO_ENABLED = True
_REF_MEMO_VERIFY = False
_REF_MEMO_MAX_ENTRIES = 8192
_REF_MEMO_MAX_BYTES = 32 * 1024 * 1024
_MEMO_ENTRY_OVERHEAD = 128
_I32_0, _I32_M1 = np.int32(0), np.int32(-1)
_STD_BITGENS = (
    np.random.PCG64, np.random.PCG64DXSM, np.random.MT19937, np.random.Philox, np.random.SFC64,
)
_ORIG_BORN, _ORIG_LIVE_EXP = born_outcomes, LiveExpansions
_ORIG_SPLIT, _ORIG_FINISH = MagicBatchEngine.measure_split, MagicBatchEngine.measure_finish
_LUT_1Q_X, _LUT_1Q_Z = np.array([1, 1, 0, 0], np.bool_), np.array([0, 1, 1, 0], np.bool_)
_P2_EXT = (*PAULI_2Q_ORDER, "II")
_LUT_2Q_X0 = np.array([p[0] in ("X", "Y") for p in _P2_EXT], np.bool_)
_LUT_2Q_Z0 = np.array([p[0] in ("Z", "Y") for p in _P2_EXT], np.bool_)
_LUT_2Q_X1 = np.array([p[1] in ("X", "Y") for p in _P2_EXT], np.bool_)
_LUT_2Q_Z1 = np.array([p[1] in ("Z", "Y") for p in _P2_EXT], np.bool_)


@functools.lru_cache(maxsize=256)
def _pauli_noise_table(cname: str, args: tuple[float, ...]) -> NDArray[np.float64]:
    probs = (
        (args[0] / 3.0,) * 3 if cname == "DEPOLARIZE1"
        else args[:3] if cname == "PAULI_CHANNEL_1"
        else (args[0] / 15.0,) * 15 if cname == "DEPOLARIZE2" else args[:15]
    )
    acc, edges = 0.0, []
    for pr in probs:
        acc += pr
        edges.append(acc)
    return np.array(edges, dtype=np.float64)


@functools.lru_cache(maxsize=2048)
def _validate_magic_op_cached(op: stim.CircuitInstruction) -> tuple[int, ...]:
    return tuple(validate_magic_op(op))


@functools.lru_cache(maxsize=2048)
def _parse_plain_unitary_op(
    op: stim.CircuitInstruction, name: str
) -> tuple[str, int, tuple[tuple[int, ...], ...]] | None:
    canon, arity = canonical_clifford_gate_name_and_arity(name)
    raw = op.targets_copy()
    if arity == 2 and any(t.qubit_value is None for t in raw):
        return None
    qs = [int(t.qubit_value) for t in raw]
    grps = tuple(tuple(qs[off : off + arity]) for off in range(0, len(qs), arity))
    return canon, arity, grps


@functools.lru_cache(maxsize=2048)
def _parse_meas_reset_op(
    op: stim.CircuitInstruction,
    cname: str,
    is_reset: bool,
    produces_measurements: bool,
    n_qubits: int,
) -> tuple[float, tuple[tuple[frozenset[int], Any, bool, bool], ...]]:
    args, raw = op.gate_args_copy(), op.targets_copy()
    p_err = float(args[0]) if (produces_measurements and args) else 0.0
    if not (math.isfinite(p_err) and 0.0 <= p_err <= 1.0):
        raise ValueError(f"Invalid measurement flip probability {p_err!r}")
    specs: list[tuple[frozenset[int], Any, bool, bool]] = []
    if cname == "MPP":
        for grp, inv in split_pauli_product_targets(op):
            red, neg = reduce_hermitian_pauli_product(n_qubits, grp)
            specs.append((frozenset(q for q, _ in red), tuple(red), inv, neg))
    elif cname in ("MXX", "MYY", "MZZ"):
        pch = cname[-1]
        for a, b_t in zip(raw[::2], raw[1::2]):
            q0, q1 = int(a.qubit_value), int(b_t.qubit_value)
            specs.append((
                frozenset((q0, q1)),
                () if q0 == q1 else ((q0, pch), (q1, pch)),
                bool(a.is_inverted_result_target) ^ bool(b_t.is_inverted_result_target),
                False,
            ))
    else:
        basis: Literal["X", "Y", "Z"] = "X" if "X" in cname else ("Y" if "Y" in cname else "Z")
        for gt in raw:
            q, inv = int(gt.qubit_value), bool(gt.is_inverted_result_target)
            specs.append((frozenset((q,)), (q, basis) if is_reset else ((q, basis),), inv, False))
    return p_err, tuple(specs)


def _freeze_value(val: Any) -> None:
    if isinstance(val, np.ndarray):
        val.flags.writeable = False
    elif isinstance(val, (tuple, list)):
        for item in val:
            _freeze_value(item)
    elif dataclasses.is_dataclass(val):
        for f in dataclasses.fields(val):
            _freeze_value(getattr(val, f.name))


def _packed_nbytes(packed: PackedSymplecticTables) -> int:
    return sum(int(arr.nbytes) for arr in packed)


def _value_nbytes(val: Any) -> int:
    if val is None or isinstance(val, (int, float, bool, str)):
        return 0
    if isinstance(val, np.ndarray):
        return int(val.nbytes)
    if isinstance(val, (tuple, list)):
        return sum(_value_nbytes(x) for x in val)
    if dataclasses.is_dataclass(val):
        return sum(_value_nbytes(getattr(val, f.name)) for f in dataclasses.fields(val))
    return 0


def _tab_equal(tab: ReferenceCHPTableau, packed: PackedSymplecticTables) -> bool:
    pairs: tuple[tuple[NDArray[Any], NDArray[Any]], ...] = (
        (tab.x2x, packed[0]), (tab.x2z, packed[1]), (tab.z2x, packed[2]),
        (tab.z2z, packed[3]), (tab.x_kap, packed[4]), (tab.z_kap, packed[5]),
    )
    return all(
        a.shape == b.shape and a.dtype == b.dtype and a.tobytes() == b.tobytes()
        for a, b in pairs
    )


def _memo_val_equal(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, np.ndarray):
        return a.dtype == b.dtype and a.shape == b.shape and a.tobytes() == b.tobytes()
    if isinstance(a, (tuple, list)):
        return len(a) == len(b) and all(_memo_val_equal(x, y) for x, y in zip(a, b))
    if dataclasses.is_dataclass(a):
        return all(
            _memo_val_equal(getattr(a, f.name), getattr(b, f.name))
            for f in dataclasses.fields(a)
        )
    return bool(a == b)


class _TrackedRefTableau(ReferenceCHPTableau):
    """Reference tableau carrying a memo sid; direct external mutations drop the sid."""

    _sid: int | None = None
    _memo_ref: _RefMemo | None = None
    _in_memo: bool = False

    def do_unitary(self, gate_name: str, targets: Sequence[int]) -> None:
        if not self._in_memo:
            self._sid = None
        super().do_unitary(gate_name, targets)

    def do_spp(self, terms: Sequence[tuple[int, str]], *, negate: bool = False,
               dag: bool = False) -> None:
        if not self._in_memo:
            self._sid = None
        super().do_spp(terms, negate=negate, dag=dag)

    def apply_right_rot(self, rot_a: NDArray[np.uint64], rot_b: NDArray[np.uint64],
                        fac_kap: int) -> None:
        if not self._in_memo:
            self._sid = None
        super().apply_right_rot(rot_a, rot_b, fac_kap)

    def measure_z(self, q: int, *, is_reset: bool = False, m_ref_override: int = 0) -> Any:
        if not self._in_memo:
            self._sid = None
        return super().measure_z(q, is_reset=is_reset, m_ref_override=m_ref_override)


class _RefMemo:
    """Per-simulator bounded LRU memo keyed by hash-consed reference-tableau sid history."""

    def __init__(self, max_entries: int, max_bytes: int) -> None:
        self.max_entries, self.max_bytes = max(0, int(max_entries)), max(0, int(max_bytes))
        self.max_trie = max(self.max_entries * 4, 32768)
        self.entries: collections.OrderedDict[Any, tuple[Any, int]] = collections.OrderedDict()
        self._trie: collections.OrderedDict[tuple[int, Any], int] = collections.OrderedDict()
        self._next_sid = self.total_bytes = self.hits = self.misses = 0

    def root_sid(self, n_qubits: int) -> int:
        return self.child(0, ("root", int(n_qubits)))

    def child(self, sid: int, step: Any) -> int:
        edge = (sid, step)
        nxt = self._trie.get(edge)
        if nxt is not None:
            self._trie.move_to_end(edge)
            return nxt
        self._next_sid += 1
        nxt = self._next_sid
        if self.max_trie > 0:
            if len(self._trie) >= self.max_trie:
                self._trie.popitem(last=False)
            self._trie[edge] = nxt
        return nxt

    def get(self, key: Any) -> Any | None:
        item = self.entries.get(key)
        if item is None:
            self.misses += 1
            return None
        self.hits += 1
        self.entries.move_to_end(key)
        return item[0]

    def get_quiet(self, key: Any) -> Any | None:
        """The stored value, without counting a hit/miss or touching the LRU order."""
        item = self.entries.get(key)
        return None if item is None else item[0]

    def put(self, key: Any, val: Any, nbytes: int) -> None:
        size = max(1, int(nbytes))
        if self.max_entries <= 0 or size > self.max_bytes:
            return
        _freeze_value(val)
        old = self.entries.pop(key, None)
        if old is not None:
            self.total_bytes -= old[1]
        while self.entries and (
            len(self.entries) >= self.max_entries or self.total_bytes + size > self.max_bytes
        ):
            _, (_, evicted_bytes) = self.entries.popitem(last=False)
            self.total_bytes -= evicted_bytes
        self.entries[key] = (val, size)
        self.total_bytes += size


_SIM_MEMOS: weakref.WeakKeyDictionary[MagicsideSimulator, _RefMemo] = weakref.WeakKeyDictionary()


def _categorical_batch(probs: Sequence[float], rng: np.random.Generator, n: int) -> NDArray[Any]:
    """`n` calls of `sample_categorical_branch(probs, rng)` as one draw (int32 results).

    `rng.random(n)` takes the same `n` doubles from the stream as `n` scalar `random()` calls,
    and each result is the first branch whose running sum (accumulated in the same order, as
    Python floats) exceeds the draw, else 0: bit-identical results and final rng state.
    """
    u = rng.random(n)
    out = np.zeros(n, dtype=np.int32)
    acc, sums = 0.0, []
    for p in probs:
        acc += float(p)
        sums.append(acc)
    for idx in range(len(sums) - 1, -1, -1):  # the lowest matching branch is written last
        out[u < sums[idx]] = idx + 1
    return out


def resolve_budget(
    query_budget: QueryBudget | None, max_components: int | None, on_budget_exceeded: str | None
) -> tuple[QueryBudget | None, int | None, Literal["raise", "fallback"]]:
    if query_budget is not None and not isinstance(query_budget, QueryBudget):
        raise TypeError(f"Expected QueryBudget or None, got {type(query_budget).__name__}")
    mc = None if max_components is None else coerce_strict_int(max_components, "max_components")
    if mc is not None and mc < 1:
        raise ValueError(f"max_components must be >= 1, got {mc}")
    if query_budget is None and mc is None and on_budget_exceeded is None:
        return None, None, "raise"
    base = QueryBudget() if query_budget is None else query_budget
    mt = (mc if query_budget is None else min(base.max_terms, mc)) if mc is not None else base.max_terms
    obe = base.on_budget_exceeded if on_budget_exceeded is None else on_budget_exceeded
    eff_qb = dataclasses.replace(base, max_terms=mt, on_budget_exceeded=obe)
    return eff_qb, mc, eff_qb.on_budget_exceeded  # type: ignore[return-value]


def _normalize_shot_realization(
    raw: Any, fault_max: Sequence[int], fault_id_to_slot: Mapping[int, int], num_measurements: int
) -> dict[str, Any]:
    sec = _normalize_realization(
        raw, fault_max, fault_id_to_slot, num_measurements, strict_faults=True
    )
    if "sweep_bits" in sec:
        sw = sec["sweep_bits"]
        w = (max(coerce_strict_int(k, "sweep_bits key") for k in sw) + 1) if isinstance(sw, Mapping) and sw else (len(sw) if not isinstance(sw, (str, bytes, Mapping)) and hasattr(sw, "__len__") else 0)
        sw_m = normalize_choice_map(sw, (1,) * max(0, w), "sweep_bits", allow_bool_values=True) or {}
        sec["sweep_bits"] = np.array([bool(sw_m.get(i, 0)) for i in range(max(sw_m) + 1)], dtype=np.bool_) if sw_m else np.zeros(0, dtype=np.bool_)
    # An empty section (`{"faults": {}}`, `{"paulis": []}`, `{"sweep_bits": ()}`) is the same as no
    # section. A 0-d array is not "empty": it keeps its own "array must be 1D" error downstream.
    # Arrays with a zero-length first axis (even 2-D `(0, 2)`, which used to be rejected) are
    # dropped too: accepted.
    return {k: v for k, v in sec.items() if not _is_empty_section(v)}


def _is_empty_section(v: Any) -> bool:
    if isinstance(v, np.ndarray):
        return v.ndim > 0 and len(v) == 0
    return isinstance(v, (Mapping, list, tuple)) and len(v) == 0


def _normalize_stream_paulis(plan: DirectPlan | SelectorPlan, raw_p: Any) -> Any:
    if not isinstance(raw_p, Mapping):
        return raw_p
    kinds = {
        rec.noise_index: getattr(rec, "kind", "")
        for rec in plan.records
        if isinstance(rec, (PauliNoiseRecord, HeraldedNoiseRecord, CorrelatedNoiseRecord))
    }
    return normalize_pauli_slot_map(raw_p, plan.noise_channel_max_choices, kinds)


def _log0(x: Any) -> Any:
    """Natural log with log(0) = -inf (no warning): branch masses are stored as logs."""
    with np.errstate(divide="ignore"):
        return np.log(x)


def parse_enum(val: Any, table: Mapping[str, Any], name: str, *, lower: bool = False) -> Any:
    key = (val.strip().lower() if lower else val.strip().upper()) if isinstance(val, str) else ""
    if key not in table:
        raise ValueError(f"Unsupported {name}: {val!r}")
    return table[key]


def _normalize_sweep_matrix(sweep_bits: Any, batch_size: int) -> NDArray[np.bool_] | None:
    if sweep_bits is None:
        return None
    if isinstance(sweep_bits, Mapping):
        w = (max(int(k) for k in sweep_bits) + 1) if sweep_bits else 0
        row = np.zeros(w, dtype=np.bool_)
        for k, v in sweep_bits.items():
            row[int(k)] = bool(v)
        return np.broadcast_to(row, (batch_size, w)).copy()
    arr = np.asarray(sweep_bits, dtype=np.bool_)
    if arr.ndim == 1:
        return np.broadcast_to(arr, (batch_size, arr.shape[0])).copy()
    if arr.ndim == 2 and arr.shape[0] == batch_size:
        return arr.copy()
    raise ValueError(f"Invalid sweep_bits shape {arr.shape} for batch_size={batch_size}")


def _state_key(e: ShotExpansion) -> bytes:
    """Exact-state key: all `ShotExpansion` fields a block reads or passes through, log_mass too."""
    assert e.ell_odd is not None
    head = np.array([e.n_qubits, e.d, e.chi, e._is_canonical_merged], dtype=np.int64)
    scalars = np.array([e.atol, e.log_mass], dtype=np.float64)
    arrays = (e.weights, e.h_words, e.ell, e.A_words, e.a_union, e.Gamma, e.pivots, e.ell_odd)
    return b"".join([head.tobytes(), scalars.tobytes(), *(a.tobytes() for a in arrays)])


def _state_fingerprint(e: ShotExpansion) -> bytes:
    """Cheap prefilter: a pure function of the state, built only from bytes `_state_key` contains.

    The O(d)-sized arrays are included whole; of the chi-sized ones only ~9 strided weights and
    the last h_words / ell row. Equal key => equal fingerprint, so it can only split a bucket.
    """
    assert e.ell_odd is not None
    chi = e.chi
    head = struct.pack("<4q2d", e.n_qubits, e.d, chi, e._is_canonical_merged, e.atol, e.log_mass)
    parts = (
        e.weights[:: max(1, chi // 8)], e.weights[-1:], e.h_words[-1], e.ell[-1],
        e.A_words, e.a_union, e.Gamma, e.pivots, e.ell_odd,
    )
    return head + b"".join([a.tobytes() for a in parts])


def _group_shots_by_state(exps: Sequence[ShotExpansion]) -> list[list[int]]:
    """Indices of shots with chi > 0 grouped by bit-identical state, ordered by lowest member.

    Shots are first bucketed by the cheap `_state_fingerprint`; the full byte-exact `_state_key`
    is built only for shots sharing a bucket, and alone decides every merge.
    """
    buckets: dict[bytes, list[int]] = {}
    for s, e in enumerate(exps):
        if e.chi > 0:
            buckets.setdefault(_state_fingerprint(e), []).append(s)
    groups: list[list[int]] = []
    for members in buckets.values():
        if len(members) == 1:
            groups.append(members)
            continue
        exact: dict[bytes, list[int]] = {}
        for s in members:
            exact.setdefault(_state_key(exps[s]), []).append(s)
        groups.extend(exact.values())
    groups.sort(key=lambda g: g[0])
    return groups


_IMMUTABLE_STIM_TYPES = (
    stim.CircuitInstruction, stim.CircuitRepeatBlock, stim.GateTarget, stim.DemInstruction,
    stim.DemRepeatBlock, stim.DemTarget, stim.GateData, stim.Flow,
)
_MEMO_SKIP_TYPES = (
    type(None), bool, int, float, complex, str, bytes, type,
    types.FunctionType, types.BuiltinFunctionType, types.ModuleType,
)


def _stim_deepcopy_memo(
    root: Any,
    seed_memo: Mapping[int, Any] | None = None,
) -> dict[int, Any]:
    """Build a deepcopy memo mapping immutable unpicklable Stim objects to themselves."""
    memo: dict[int, Any] = dict(seed_memo) if seed_memo else {}
    seen: set[int] = set(memo)
    stack: list[Any] = [root]
    while stack:
        obj = stack.pop()
        if isinstance(obj, _MEMO_SKIP_TYPES):
            continue
        oid = id(obj)
        if oid in seen:
            continue
        seen.add(oid)
        if isinstance(obj, _IMMUTABLE_STIM_TYPES):
            memo[oid] = obj
            continue
        if isinstance(obj, dict):
            for k, v in obj.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(obj, (list, tuple, set, frozenset, collections.deque)):
            stack.extend(obj)
        elif isinstance(obj, np.ndarray):
            if obj.dtype == object:
                stack.extend(obj.flat)
            continue
        elif isinstance(obj, functools.partial):
            stack.append(obj.func)
            stack.extend(obj.args)
            if obj.keywords:
                stack.extend(obj.keywords.values())
        elif isinstance(obj, types.MethodType):
            stack.append(obj.__self__)
            continue
        try:
            d = object.__getattribute__(obj, "__dict__")
        except AttributeError:
            d = None
        if isinstance(d, dict):
            stack.extend(d.values())
        obj_cls = type(obj)
        for cls in obj_cls.__mro__:
            slots = cls.__dict__.get("__slots__")
            if not slots:
                continue
            for name in (slots,) if isinstance(slots, str) else slots:
                if name in ("__dict__", "__weakref__"):
                    continue
                if (
                    name.startswith("__")
                    and not name.endswith("__")
                    and (stripped := cls.__name__.lstrip("_"))
                ):
                    name = f"_{stripped}{name}"
                descr = cls.__dict__.get(name)
                if isinstance(descr, types.MemberDescriptorType):
                    try:
                        stack.append(descr.__get__(obj, obj_cls))
                    except AttributeError:
                        pass
    return memo


def _clone_op_handler(
    handler: CompiledOpHandler[Any], sim_orig: MagicsideSimulator | None = None,
    sim_new: MagicsideSimulator | None = None,
) -> CompiledOpHandler[Any]:
    from stimside.op_handlers.leakage_handlers import leakage_uint8_coset as _lc
    from stimside.op_handlers.leakage_handlers import leakage_uint8_magic as _lm

    if type(handler) in (_lc.CompiledLeakageUint8Coset, _lm.CompiledLeakageUint8Magic):
        assert isinstance(handler, _lc.CompiledLeakageUint8Coset)
        clone = copy.copy(handler)
        clone._state = handler._state.copy()
        clone._alloc_scratch(handler.batch_size)
        clone.ops_to_params = dict(handler.ops_to_params)
        clone.claimed_ops_keys = set(handler.claimed_ops_keys)
        if isinstance(handler, _lm.CompiledLeakageUint8Magic) and isinstance(
            clone, _lm.CompiledLeakageUint8Magic
        ):
            clone.u_measurement_ops = set(handler.u_measurement_ops)
            clone.magic_ops = {k: list(v) for k, v in handler.magic_ops.items()}
            clone._warned_leaked_magic_tags = set(handler._warned_leaked_magic_tags)
        return clone
    if (getattr(type(handler), "__copy__", None) is not None
            and getattr(type(handler), "__deepcopy__", None) is None):
        return copy.copy(handler)
    seed_memo = {id(sim_orig): sim_new} if sim_orig is not None and sim_new is not None else None
    memo = _stim_deepcopy_memo(handler, seed_memo)
    try:
        return copy.deepcopy(handler, memo)
    except (TypeError, pickle.PickleError, copy.Error) as exc:
        cls_name = type(handler).__name__
        raise TypeError(
            f"Cannot copy op handler {cls_name!r}: define __copy__ or __deepcopy__ on "
            f"{cls_name} to copy MagicsideSimulator ({exc})."
        ) from exc


class MagicsideSimulator(UnleakedToLeakedRecordsMixin, LeakageEventsRecorderMixin):
    """Non-Clifford Phase-QFE simulator compatible with CosetsideSimulator APIs.

    Lifecycle & copying: each ``run()`` refuses dirty retries via ``run()``,
    ``interactive_do()``, or ``finish_interactive_run()`` after a failure (including on
    instruction 0) until ``clear()`` resets the simulator; failed ``interactive_do()`` calls
    are not guarded and leave partial state. ``copy.copy(sim)`` clones mutable simulator
    state, stores, and op handlers into an independent instance. Custom user op handlers
    must be deep-copyable or define ``__copy__`` or ``__deepcopy__`` (otherwise
    ``copy.copy(sim)`` raises ``TypeError`` naming the handler class); direct attributes,
    bound methods, and nested containers holding back-references to the simulator inside a
    deep-copied handler are remapped to the new copy, whereas ``weakref`` and closure
    back-references are not remapped. Direct ``copy.deepcopy(sim)`` and ``pickle.dumps(sim)``
    raise ``TypeError``.
    """

    _use_fast_glue: bool = True

    def __init__(
        self, circuit: stim.Circuit, compiled_op_handler: CompiledOpHandler[Any] | None = None, *,
        op_handler: OpHandler[Any] | None = None, batch_size: int = 1, fault_mode: str = "DIRECT",
        backend: str = "STREAM", seed: int | None = None, sweep_bits: Any = None,
        fault_channels: Sequence[CliffordFaultChannel] | None = None, fault_realizations: Any = None,
        query_budget: QueryBudget | None = None, max_components: int | None = None,
        on_budget_exceeded: str | None = None, m2d_reference_mode: str = "auto",
        reference_sample: Sequence[int | bool] | NDArray[np.bool_] | None = None,
        record_unleaked_to_leaked: bool = False, record_leakage_events: bool = False,
        sync_tableside_rng: bool | None = False, atol: float = DEFAULT_ATOL,
        _engine: str | None = None, _probe: bool = True, _lockstep: bool = False,
        _postselected_detectors: Sequence[int] | NDArray[np.bool_] | None = None,
    ) -> None:
        if not isinstance(circuit, stim.Circuit):
            raise TypeError(f"Expected stim.Circuit, got {type(circuit)!r}")
        if isinstance(batch_size, bool) or not isinstance(batch_size, (int, np.integer)) or int(batch_size) <= 0:
            raise ValueError(f"batch_size must be a positive integer, got {batch_size!r}")
        if _engine is None:
            self._engine_override: Literal["terms", "branches"] | None = None
        elif isinstance(_engine, str) and _engine.strip().lower() in ("terms", "branches"):
            norm_eng = _engine.strip().lower()
            self._engine_override = "branches" if norm_eng == "branches" else "terms"
        else:
            raise ValueError(f"Unsupported _engine={_engine!r}; expected 'terms', 'branches', or None")
        self._branch_switched_to_terms: bool = False
        self._branch_fallback_batch_active: bool = False
        self._branch_switch_warned: bool = False
        self._branch_perm_warned: bool = False
        self._lockstep: bool = bool(_lockstep)
        self._branch_requested: bool = self._want_branch_engine()
        self._probe_enabled: bool = bool(_probe)
        self._probe_done: bool = False
        self._probe_result: dict[str, Any] | None = None
        self._branch_frozen_counters: dict[str, Any] | None = None
        self._switched_batches: int = 0
        self._parked_shots: int = 0
        self._current_op: stim.CircuitInstruction | None = None
        self.circuit, self.batch_size = circuit, int(batch_size)
        self.fault_mode: Literal["DIRECT", "SELECTOR"] = parse_enum(fault_mode, FAULT_MODES, "fault_mode")
        self.backend: Literal["STREAM", "QUERY"] = parse_enum(backend, BACKENDS, "backend")
        self.atol = validate_atol(atol)
        self.m2d_reference_mode: Literal["auto", "magicside", "stim", "zero"] = parse_enum(m2d_reference_mode, M2D_MODES, "m2d_reference_mode", lower=True)
        self.record_unleaked_to_leaked = bool(record_unleaked_to_leaked)
        self.record_leakage_events = bool(record_leakage_events)
        self.sync_tableside_rng = bool(sync_tableside_rng)
        self._has_fault_realizations_arg = fault_realizations is not None
        if self._want_branch_engine():
            self._check_branch_guards()
        if seed is not None:
            derived_seed(seed, 0)
        self.seed = seed
        self.query_budget, self.max_components, self.on_budget_exceeded = resolve_budget(
            query_budget, max_components, on_budget_exceeded
        )
        self._has_explicit_query_budget: bool = query_budget is not None
        self._branch_raise_on_limit: bool = (
            (on_budget_exceeded is not None and self.on_budget_exceeded == "raise")
            or query_budget is not None
        )
        self._explicit_ref_sample: NDArray[np.bool_] | None = None
        if reference_sample is not None:
            ref_arr = np.asarray(reference_sample, dtype=np.bool_)
            if ref_arr.ndim != 1 or ref_arr.shape[0] != circuit.num_measurements:
                raise ValueError(f"reference_sample length {ref_arr.shape} != {circuit.num_measurements}")
            self._explicit_ref_sample = ref_arr.copy()
        self.num_qubits = int(circuit.num_qubits)
        ir = build_ir(circuit)
        self._circuit_ir: CircuitIR = ir
        self._circuit_snap: stim.Circuit = circuit.copy()
        self._unrolled_ops: list[stim.CircuitInstruction] = [ins.op for ins in ir.instrs]
        self._eff_m2d_mode: Literal["magicside", "stim", "zero"] = (
            ("magicside" if any(ins.tag in _MAGIC_TAGS for ins in ir.instrs) else "stim")
            if self.m2d_reference_mode == "auto" else self.m2d_reference_mode
        )
        inline_faults = extract_inline_faults_from_ir(ir)
        self._user_fault_channels = tuple(fault_channels) if fault_channels is not None else None
        self._prog_faults, self._inline_faults, self._all_fault_channels = (
            merge_and_validate_fault_channels(len(ir.instrs), inline_faults, fault_channels)
        )
        self._logical_nq = max([self.num_qubits] + [q + 1 for ch in self._all_fault_channels for b in ch.branches for q in b.targets])
        self._eff_nq = infer_total_data_qubits(circuit, self._all_fault_channels)
        self._tab_scratch_q = self.num_qubits
        self._sweep_mat = _normalize_sweep_matrix(sweep_bits, self.batch_size)
        if compiled_op_handler is None and op_handler is not None:
            compiled_op_handler = op_handler.compile_op_handler(circuit=circuit, batch_size=self.batch_size)
        self._compiled_op_handler: CompiledOpHandler[Any] = (
            _TrivialCompiledOpHandler() if compiled_op_handler is None else compiled_op_handler
        )
        if self._prog_faults and getattr(self._compiled_op_handler, "_fast_1q", False):
            self._compiled_op_handler._fast_1q = False  # type: ignore[attr-defined]
            warnings.warn(
                "Programmatic fault channels disable single-qubit fast-leakage acceleration.",
                UserWarning, stacklevel=2,
            )
        self._has_trivial_handler = isinstance(self._compiled_op_handler, _TrivialCompiledOpHandler)
        self.compiled_op_handler = self._compiled_op_handler
        if (self.backend == "QUERY" or self.fault_mode == "SELECTOR") and (not self._has_trivial_handler or self.sync_tableside_rng):
            raise ValueError(f"backend={self.backend!r}, fault_mode={self.fault_mode!r} is incompatible with non-trivial op_handler or sync_tableside_rng=True")
        self._init_fault_realizations(fault_realizations, int(circuit.num_measurements))
        self._batches_completed = 0
        self._compiled_stream_plan: DirectPlan | SelectorPlan | None = None
        self._compiled_query_plan: PreparedQueryPlan | None = None
        self._ref_sample_cache: dict[bytes, NDArray[np.bool_]] = {}
        self._m2d_skip_conv: Any = None
        self._m2d_stim_conv: Any = None
        self._measurement_columns: list[NDArray[np.bool_]] = []
        self._cols_at_op_start: int = 0
        self._unleaked_to_leaked_events: list[list[int]] = []
        self._leakage_events: list[list[LeakageEvent]] = []
        self._branch_store_token: _StoreOwnerToken | None = None
        self._branch_store: _SharedBranchStore | None = None
        self._branch_batch: BranchBatch | None = None
        self._branch_retired_counters: dict[str, Any] | None = None
        self._branch_shot_hist: dict[int, int] | None = None
        self._branch_faults_realized: dict[str, int] | None = None
        self._branch_record_trace: bool = False
        self._sparse_exec_plans: dict[str, SparseExecPlan] = {}
        self._postselected_det_mask: NDArray[np.bool_] | None = self._parse_postselected_detectors(
            _postselected_detectors
        )
        self._obs_after_det: NDArray[np.int32] | None = None
        self._early_stop_ref: NDArray[np.bool_] | None = None
        self._alive: NDArray[np.bool_] | None = None
        self._any_parked: bool = False
        self._park_det_idx: NDArray[np.int32] | None = None
        self._det_cursor: int = 0
        if self._postselected_det_mask is not None:
            if (
                self.backend == "QUERY"
                or self.fault_mode == "SELECTOR"
                or self._has_fault_realizations_arg
                or self.sync_tableside_rng
            ):
                raise ValueError(
                    "_postselected_detectors requires backend='STREAM', fault_mode='DIRECT', "
                    "fault_realizations=None, and sync_tableside_rng=False"
                )
            self._init_early_stop_tables()
        self.clear()

    def _parse_postselected_detectors(
        self, raw: Sequence[int] | NDArray[np.bool_] | None
    ) -> NDArray[np.bool_] | None:
        if raw is None:
            return None
        n_det = int(self.circuit.num_detectors)
        if isinstance(raw, np.ndarray) and raw.dtype == np.bool_:
            if raw.ndim != 1 or raw.shape[0] != n_det:
                raise ValueError(
                    f"_postselected_detectors bool mask shape {raw.shape} != ({n_det},)"
                )
            return raw.copy() if bool(raw.any()) else None
        if isinstance(raw, (str, bytes)):
            raise TypeError(f"Invalid _postselected_detectors type: {type(raw).__name__}")
        mask = np.zeros(n_det, dtype=np.bool_)
        for item in raw:
            idx = coerce_strict_int(item, "_postselected_detectors")
            if idx < 0 or idx >= n_det:
                raise ValueError(
                    f"_postselected_detectors index {idx} out of range for num_detectors={n_det}"
                )
            mask[idx] = True
        return mask if bool(mask.any()) else None

    def _init_early_stop_tables(self) -> None:
        n_obs = int(self.circuit.num_observables)
        obs_after = np.zeros(n_obs, dtype=np.int32)
        det_i = 0
        for op in self._unrolled_ops:
            if op.tag == "" and op.name == "DETECTOR":
                det_i += 1
            elif op.tag == "" and op.name == "OBSERVABLE_INCLUDE":
                args = op.gate_args_copy()
                if args:
                    k = int(args[0])
                    if 0 <= k < n_obs:
                        obs_after[k] = det_i
        self._obs_after_det = obs_after
        nsw = self.circuit.num_sweep_bits
        sw = (
            (
                self._sweep_mat[:, :nsw]
                if self._sweep_mat.shape[1] >= nsw
                else np.pad(self._sweep_mat, ((0, 0), (0, nsw - self._sweep_mat.shape[1])))
            )
            if (self._sweep_mat is not None and self._sweep_mat.shape[1] > 0 and nsw > 0)
            else None
        )
        if self._explicit_ref_sample is not None:
            self._early_stop_ref = self._explicit_ref_sample.copy()
        elif self._eff_m2d_mode == "zero":
            self._early_stop_ref = np.zeros(self.num_measurements, dtype=np.bool_)
        elif sw is None:
            self._early_stop_ref = (
                np.asarray(self.circuit.reference_sample(), dtype=np.bool_)
                if self._eff_m2d_mode == "stim"
                else self._compute_noiseless_magic_ref(None)
            )
        else:
            self._early_stop_ref = np.stack(
                [self._compute_noiseless_magic_ref(sw[s]) for s in range(self.batch_size)], axis=0
            )

    def _want_branch_engine(self) -> bool:
        if self._branch_switched_to_terms or self._branch_fallback_batch_active:
            return False
        if self._engine_override is not None:
            return self._engine_override == "branches"
        if _BRANCH_ENGINE is None:
            raise ValueError(
                f"Invalid STIMSIDE_MAGICSIDE_ENGINE={_BRANCH_ENGINE_RAW!r}; "
                "expected 'terms' or 'branches'"
            )
        return bool(_BRANCH_ENGINE)

    def _effective_branch_max_components(self) -> int:
        if self.max_components is not None:
            return int(self.max_components)
        if self._has_explicit_query_budget and self.query_budget is not None:
            return int(self.query_budget.max_terms)
        return _DEFAULT_BRANCH_MAX_COMPONENTS

    def _check_branch_guards(self) -> None:
        if self.backend == "QUERY":
            raise ValueError("backend='QUERY' is not supported in stabilizer-branch mode")
        if self.fault_mode == "SELECTOR":
            raise ValueError("fault_mode='SELECTOR' is not supported in stabilizer-branch mode")
        if self._has_fault_realizations_arg:
            raise ValueError("fault_realizations is not supported in stabilizer-branch mode")
        if self.sync_tableside_rng:
            raise ValueError("sync_tableside_rng=True is not supported in stabilizer-branch mode")
        if self.atol != DEFAULT_ATOL:
            raise ValueError(
                f"Non-default atol={self.atol!r} (default {DEFAULT_ATOL!r}) "
                "is not supported in stabilizer-branch mode"
            )

    def _enable_branch_trace(self, enabled: bool = True) -> None:
        """Enable or disable per-batch debug trace recording for T5 replay tests."""
        self._branch_record_trace = bool(enabled)
        if self._branch_batch is not None:
            self._branch_batch.trace = (
                BranchDebugTrace(self.batch_size) if self._branch_record_trace else None
            )

    def _get_branch_trace(self) -> BranchDebugTrace | None:
        return None if self._branch_batch is None else self._branch_batch.trace

    def _init_fault_realizations(self, fault_realizations: Any, num_measurements: int) -> None:
        self._norm_reals: list[dict[str, Any]] | None = None
        self._has_non_fault_reals = False
        if fault_realizations is None:
            return
        if not isinstance(fault_realizations, Mapping) and (
            isinstance(fault_realizations, (str, bytes))
            or not isinstance(fault_realizations, Sequence)
            or len(fault_realizations) != self.batch_size
        ):
            raise ValueError(
                "fault_realizations must be a Mapping or Sequence of length batch_size"
            )
        f_max = [len(ch.branches) for ch in self._all_fault_channels]
        f_id_map = {int(c.slot_id): i for i, c in enumerate(self._all_fault_channels)
                    if c.slot_id is not None}
        raw_seq = (
            [fault_realizations] if isinstance(fault_realizations, Mapping) else fault_realizations
        )
        parsed = [
            _normalize_shot_realization(r, f_max, f_id_map, num_measurements) for r in raw_seq
        ]
        self._norm_reals = (
            parsed * self.batch_size if isinstance(fault_realizations, Mapping) else parsed
        )
        if not any(parsed):  # all-empty realizations must behave exactly like None
            self._norm_reals = None
        self._has_non_fault_reals = any(bool(set(nr) - {"faults"}) for nr in parsed)
        if self._has_non_fault_reals and (
            not self._has_trivial_handler or self.sync_tableside_rng
        ):
            raise ValueError(
                "Non-fault keys in fault_realizations require trivial op_handler and "
                "sync_tableside_rng=False"
            )
        if any("sweep_bits" in nr for nr in parsed):
            assert self._norm_reals is not None
            rows = [
                nr["sweep_bits"] if "sweep_bits" in nr
                else (self._sweep_mat[s] if self._sweep_mat is not None else ())
                for s, nr in enumerate(self._norm_reals)
            ]
            self._sweep_mat = np.zeros((self.batch_size, max(len(r) for r in rows)), dtype=np.bool_)
            for s, r in enumerate(rows):
                self._sweep_mat[s, : len(r)] = r

    def _cached_ir(self) -> CircuitIR | None:
        return self._circuit_ir if self.circuit == self._circuit_snap else None

    def _init_rngs(self) -> None:
        if not self.sync_tableside_rng:
            self._shot_np_rngs: list[np.random.Generator] | None = None
            self._tab_rngs: list[stim.TableauSimulator] | None = None
            self._tab_rngs_x: list[stim.TableauSimulator] | None = None
            self.np_rng = np.random.default_rng(seed=None if self.seed is None else derived_seed(self.seed, self._batches_completed))
            return
        _, self._shot_np_rngs, self._tab_rngs, self._tab_rngs_x = build_sync_rngs(
            self.seed, self._batches_completed, self.batch_size, self.num_qubits
        )
        self.np_rng = self._shot_np_rngs[0]

    def _draw_tab_rng_bit(self, b_idx: int) -> bool:
        assert self._tab_rngs is not None and self._tab_rngs_x is not None
        return draw_tab_rng_bit(self._tab_rngs[b_idx], self._tab_rngs_x[b_idx], self._tab_scratch_q)

    def _sample_pauli_noise_via_tab_rng(self, op_name: str, targets_per_shot: Sequence[Sequence[int]], gate_args: Sequence[float]) -> None:
        assert self._tab_rngs is not None and self._tab_rngs_x is not None
        xm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
        zm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
        exec_sync_pauli_batch(self._tab_rngs, self._tab_rngs_x, op_name, targets_per_shot, gate_args, xm, zm)
        self._apply_pauli_masks_xz(xm, zm)

    sample_pauli_noise_sync = _sample_pauli_noise_via_tab_rng

    def sync_rngs(self) -> SyncRngs | None:
        """The per-shot sync RNGs, or None unless ``sync_tableside_rng=True``."""
        if self._tab_rngs is None:
            return None
        assert self._tab_rngs_x is not None and self._shot_np_rngs is not None
        return SyncRngs(self._tab_rngs, self._tab_rngs_x, self._shot_np_rngs)

    def measurement_column(self, index: int) -> NDArray[np.bool_]:
        """Measurement record column ``index`` (one bit per shot). Do not modify it in place."""
        return self._measurement_columns[index]

    def overwrite_measurement_column(self, index: int, values: NDArray[np.bool_]) -> None:
        """Overwrite measurement record column ``index`` in place."""
        if self._alive is not None:
            self._measurement_columns[index][:] = np.asarray(values, dtype=np.bool_) & self._alive
        else:
            self._measurement_columns[index][:] = values

    def clear(self) -> None:
        """Reset simulator state, RNGs, and batch store for a fresh circuit run.

        Reinitializes the live batch store and clears any failed-run state so ``run()``
        can start a fresh batch even after an earlier error.
        """
        want_branch = self._want_branch_engine()
        if want_branch:
            self._check_branch_guards()
        self._measurement_columns.clear()
        self._cols_at_op_start = 0
        self._cached_m2d: tuple[NDArray[np.bool_], NDArray[np.bool_]] | None = None
        self.qubit_coords: dict[int, list[float]] = {}
        self.qubit_tags: dict[int, str] = {}
        self.coords_shifts: list[float] = []
        self._init_rngs()
        self._bitgen_cache: tuple[Any, int, int] | None = None
        self._compiled_op_handler.clear()
        if self.record_unleaked_to_leaked:
            self._unleaked_to_leaked_events = [[] for _ in range(self.batch_size)]
        if self.record_leakage_events:
            self._leakage_events = [[] for _ in range(self.batch_size)]
        self._circuit_time = 0
        self._current_op = None
        self._det_cursor = 0
        self._any_parked = False
        if self._postselected_det_mask is not None:
            self._alive = np.ones(self.batch_size, dtype=np.bool_)
            self._park_det_idx = np.full(self.batch_size, -1, dtype=np.int32)
        else:
            self._alive = None
            self._park_det_idx = None
        self._used_interactively = self._finished_running_circuit = self._started = False
        if want_branch:
            mc_cap = self._effective_branch_max_components()
            if self._branch_store is None:
                self._branch_store_token = _StoreOwnerToken()
                self._branch_store = _SharedBranchStore(self._eff_nq, max_components=mc_cap)
                self._branch_store.register_owner(self._branch_store_token)
                self._branch_retired_counters = empty_retired_counters()
                self._branch_shot_hist = {}
                self._branch_faults_realized = empty_faults_realized()
            else:
                node_cap = effective_store_max_nodes(_BRANCH_STORE_MAX_NODES)
                byte_cap = effective_store_max_bytes(_BRANCH_STORE_MAX_BYTES)
                old_store = self._branch_store
                with old_store.lock:
                    if old_store._fork_poisoned:
                        self._branch_store_token = _StoreOwnerToken()
                        self._branch_store = _SharedBranchStore(
                            self._eff_nq, max_components=mc_cap
                        )
                        self._branch_store.register_owner(self._branch_store_token)
                        if self._branch_retired_counters is not None:
                            self._branch_retired_counters["store_clears"] = (
                                int(self._branch_retired_counters["store_clears"]) + 1
                            )
                    else:
                        cap_tightened = (
                            mc_cap > 0
                            and (old_store.max_components == 0 or mc_cap < old_store.max_components)
                        )
                        if (
                            old_store.node_count_unlocked() > node_cap
                            or old_store.bytes_estimate_unlocked() > byte_cap
                            or cap_tightened
                        ):
                            if old_store.owner_count() <= 1:
                                old_store.clear_inplace()
                            else:
                                snap = old_store.counters_unlocked()
                                assert self._branch_retired_counters is not None
                                accumulate_retired_counters(
                                    self._branch_retired_counters, snap, extra_clears=1
                                )
                                self._branch_store_token = _StoreOwnerToken()
                                self._branch_store = _SharedBranchStore(
                                    self._eff_nq, max_components=mc_cap
                                )
                                self._branch_store.register_owner(self._branch_store_token)
                self._branch_store.set_max_components(mc_cap)
            self._branch_batch = BranchBatch(
                self._eff_nq,
                self.batch_size,
                self._branch_store,
                record_trace=self._branch_record_trace,
            )
            self._branch_batch.alive = None
            self._live_ref_tab = ReferenceCHPTableau(self._eff_nq)
            self._live_frame_events = []
            self.__dict__.pop("_live_store", None)
            self._live_exps = [ShotExpansion.zero(self._eff_nq, atol=self.atol)] * self.batch_size
            self._shot_tabs = None
            self._active_plan = None
            self._shot_sel_bits = None
            self._log_branch_masses = self._branch_batch.log_mass
            self._pending_magic = []
            self._corr_occurred = np.zeros(self.batch_size, dtype=np.bool_)
            return
        self._branch_batch = None
        if not self._branch_fallback_batch_active:
            self._branch_store = None
            self._branch_store_token = None
            self._branch_retired_counters = None
            self._branch_shot_hist = None
            self._branch_faults_realized = None
        self._live_ref_tab = (
            self._new_ref_tab() if _REF_MEMO_ENABLED else ReferenceCHPTableau(self._eff_nq)
        )
        self._live_frame_events = []
        self._live_exps = self._fresh_live_exps()
        self._shot_tabs = None
        self._active_plan = None
        self._shot_sel_bits = None
        self._log_branch_masses = np.zeros(self.batch_size, dtype=np.float64)
        self._pending_magic = []
        self._corr_occurred = np.zeros(self.batch_size, dtype=np.bool_)

    @property
    def num_measurements(self) -> int:
        return int(self.circuit.num_measurements)

    @property
    def num_detectors(self) -> int:
        return int(self.circuit.num_detectors)

    @property
    def num_observables(self) -> int:
        return int(self.circuit.num_observables)

    def num_qubits_in_new_circuit(self) -> int:
        return self.num_qubits

    def get_current_circuit_time(self) -> int:
        return self._circuit_time

    def _use_sparse_noise(self) -> bool:
        return not self.sync_tableside_rng and (self._branch_batch is not None or self._lockstep)

    def _sparse_handler_mode(
        self,
    ) -> Literal["trivial", "leak_uc_fast", "leak_uc", "leak_nouc"] | None:
        if self._has_trivial_handler:
            return "trivial"
        h = self._compiled_op_handler
        if type(h) in (CompiledLeakageUint8Coset, CompiledLeakageUint8Magic):
            assert isinstance(h, CompiledLeakageUint8Coset)
            if any(op.tag == "" for op in h.claimed_ops_keys):
                return None
            if not h.unconditional_condition_on_U:
                return "leak_nouc"
            return "leak_uc_fast" if h._fast_1q else "leak_uc"
        return None

    def _get_sparse_exec_plan(self) -> tuple[str, SparseExecPlan] | None:
        mode = self._sparse_handler_mode()
        if mode is None:
            return None
        plan = self._sparse_exec_plans.get(mode)
        if plan is None:
            plan = compile_sparse_exec_plan(
                self._unrolled_ops, frozenset(self._prog_faults.keys()), mode
            )
            self._sparse_exec_plans[mode] = plan
        return mode, plan

    def _exec_noise_block(self, mode: str, block: NoiseBlock) -> None:
        self._current_op = None
        leak_state: NDArray[np.uint8] | None = None
        if block.has_cond:
            h = self._compiled_op_handler
            assert isinstance(h, CompiledLeakageUint8Coset)
            h._ensure_batch_size(self.batch_size)
            leak_state = h._state
        hit_shots, hit_outs, last_corr_shots = sample_noise_block(
            block, self.np_rng, self.batch_size, leak_state,
            alive=(self._alive if self._any_parked else None),
        )
        if block.has_corr:
            self._corr_occurred.fill(False)
            if last_corr_shots is not None and last_corr_shots.size:
                self._corr_occurred[last_corr_shots] = True

        bb = self._branch_batch
        if bb is not None:
            trace = bb.trace
            if trace is not None and block.n_trace_slots > 0:
                if hit_shots.size == 0:
                    trace.record_noise_zeros(block.n_trace_slots)
                else:
                    ch_mat = np.zeros((block.n_trace_slots, self.batch_size), dtype=np.int32)
                    ch_mat[block.out_trace_slot[hit_outs], hit_shots] = block.out_trace_val[hit_outs]
                    for sl in range(block.n_trace_slots):
                        trace.record_noise(ch_mat[sl])
            entry_fid = bb.frame_id
            compiled_here = False

            def _compile_block() -> tuple[NDArray[np.uint64], NDArray[np.uint64], int]:
                nonlocal compiled_here
                compiled_here = True
                bb._sync_U()
                px, pz = compile_block_pulled_back(bb.U, bb.nw, block)
                fid = entry_fid
                for step in block.unit_steps:
                    if step[0] == "U":
                        canon, grps = step[1], step[2]
                        for g in grps:
                            fid = bb.store.advance_frame(fid, ("U", canon, g))
                    else:
                        grps, dag = step[1], step[2]
                        for terms_t, inv in grps:
                            fid = bb.store.advance_frame(fid, ("SPP", terms_t, inv, dag))
                return px, pz, fid

            _, (out_px, out_pz, end_fid) = bb.store.get_or_compile_event(
                (entry_fid, "NOISE_BLOCK", mode, block.block_id), _compile_block
            )
            if not compiled_here and block.unit_steps:
                bb._pending_u.append(("BLK", block.unit_steps))
            bb.frame_id = end_fid
            if hit_shots.size:
                bb.apply_pauli_sparse(
                    shots=hit_shots, px=out_px[hit_outs], pz=out_pz[hit_outs],
                    fault_count=int(block.out_weight[hit_outs].sum()),
                )
            self._circuit_time = block.end_idx
            return

        # Term engine in lockstep mode: apply exact same sampled hits in order.
        if hit_shots.size == 0:
            for step in block.unit_steps:
                if step[0] == "U":
                    canon, grps = step[1], step[2]
                    for g in grps:
                        self._do_unitary_ref(canon, g)
                else:
                    grps, dag = step[1], step[2]
                    for terms_t, inv in grps:
                        self._do_spp_ref(terms_t, inv, dag)
            self._circuit_time = block.end_idx
            return

        self._flush_magic()
        by_out: dict[int, list[int]] = {}
        for o_i, s_i in zip(hit_outs.tolist(), hit_shots.tolist()):
            by_out.setdefault(o_i, []).append(s_i)
        mask_buf = np.zeros(self.batch_size, dtype=np.bool_)

        def _apply_terms(terms_p: list[tuple[int, str]], shots_l: list[int]) -> None:
            if not terms_p:
                return
            mask_buf.fill(False)
            mask_buf[shots_l] = True
            self._apply_axis_to_shots(self._compile_axis(terms_p), mask_buf)

        for step in block.compile_ops:
            sk = step[0]
            if sk == "U":
                canon, grps = step[1], step[2]
                for g in grps:
                    self._do_unitary_ref(canon, g)
            elif sk == "SPP":
                grps, dag = step[1], step[2]
                for terms_t, inv in grps:
                    self._do_spp_ref(terms_t, inv, dag)
            elif sk == "PF":
                base, q, do_x, do_z = step[1], step[2], step[3], step[4]
                shots_l = by_out.get(base)
                if shots_l is not None:
                    pch = "Y" if (do_x and do_z) else ("X" if do_x else "Z")
                    _apply_terms([(q, pch)], shots_l)
            elif sk == "P1":
                base, q = step[1], step[2]
                for k_p, pch in enumerate(("X", "Y", "Z")):
                    shots_l = by_out.get(base + k_p)
                    if shots_l is not None:
                        _apply_terms([(q, pch)], shots_l)
            elif sk == "P2":
                base, q0, q1 = step[1], step[2], step[3]
                for k_p in range(15):
                    shots_l = by_out.get(base + k_p)
                    if shots_l is None:
                        continue
                    p2 = PAULI_2Q_ORDER[k_p]
                    terms_2 = []
                    if p2[0] != "I":
                        terms_2.append((q0, p2[0]))
                    if p2[1] != "I":
                        terms_2.append((q1, p2[1]))
                    _apply_terms(terms_2, shots_l)
            elif sk == "CORR":
                base, br_terms = step[1], step[2]
                for k_p, terms_c in enumerate(br_terms):
                    shots_l = by_out.get(base + k_p)
                    if shots_l is not None and terms_c:
                        terms_p = [
                            (q, "Y" if (ix and iz) else ("X" if ix else "Z"))
                            for q, ix, iz in terms_c
                        ]
                        _apply_terms(terms_p, shots_l)
        self._circuit_time = block.end_idx

    def _exec_circuit_body(self) -> None:
        if self.circuit == self._circuit_snap:
            plan_info = self._get_sparse_exec_plan() if self._use_sparse_noise() else None
            if plan_info is not None:
                mode, plan = plan_info
                n_ops = len(self._unrolled_ops)
                for step_kind, payload in plan.steps:
                    if step_kind == "OP":
                        self._do_instruction(payload[1])
                    else:
                        self._exec_noise_block(mode, payload)
                        if payload.end_idx == n_ops and n_ops in self._prog_faults:
                            for slot_idx, ch in self._prog_faults[n_ops]:
                                self._fire_fault_channel_live(slot_idx, ch)
            else:
                for op in self._unrolled_ops:
                    self._do_instruction(op)
        else:
            self._do(self.circuit)
        if len(self._unrolled_ops) == 0 and 0 in self._prog_faults:
            for slot_idx, ch in self._prog_faults[0]:
                self._fire_fault_channel_live(slot_idx, ch)
        self._flush_magic()

    def _make_probe_runner(self, probe_batch_size: int) -> MagicsideSimulator:
        assert self._branch_store is not None
        ps = self.__class__.__new__(self.__class__)
        ps.__dict__.update(self.__dict__)
        ps.batch_size = probe_batch_size
        ps._branch_store = self._branch_store
        ps._branch_store_token = None
        ps._branch_batch = BranchBatch(
            self._eff_nq, probe_batch_size, self._branch_store, record_trace=False
        )
        ps._log_branch_masses = ps._branch_batch.log_mass
        ps._live_ref_tab = ReferenceCHPTableau(self._eff_nq)
        ps._live_frame_events = []
        ps._live_exps = []
        ps._pending_magic = []
        ps._measurement_columns = []
        ps._cols_at_op_start = 0
        ps._cached_m2d = None
        ps.qubit_coords = {}
        ps.qubit_tags = {}
        ps.coords_shifts = []
        ps._unleaked_to_leaked_events = (
            [[] for _ in range(probe_batch_size)] if self.record_unleaked_to_leaked else []
        )
        ps._leakage_events = (
            [[] for _ in range(probe_batch_size)] if self.record_leakage_events else []
        )
        ps._corr_occurred = np.zeros(probe_batch_size, dtype=np.bool_)
        ps._circuit_time = 0
        ps._current_op = None
        ps._det_cursor = 0
        ps._any_parked = False
        if self._postselected_det_mask is not None:
            ps._alive = np.ones(probe_batch_size, dtype=np.bool_)
            ps._park_det_idx = np.full(probe_batch_size, -1, dtype=np.int32)
            ps._branch_batch.alive = None
        else:
            ps._alive = None
            ps._park_det_idx = None
        ps._used_interactively = False
        ps._finished_running_circuit = False
        ps._started = True
        ps._compiled_op_handler = _TrivialCompiledOpHandler()
        ps.compiled_op_handler = ps._compiled_op_handler
        ps._has_trivial_handler = True
        ps._shot_np_rngs = None
        ps._tab_rngs = None
        ps._tab_rngs_x = None
        ps._bitgen_cache = None
        ps._probe_done = True
        ps._probe_enabled = False
        ps._sparse_exec_plans = dict(self._sparse_exec_plans)
        return ps

    def _reset_probe_batch_state(self, *, restore_trace: bool) -> None:
        assert self._branch_store is not None
        self._measurement_columns.clear()
        self._cols_at_op_start = 0
        self._cached_m2d = None
        self.qubit_coords = {}
        self.qubit_tags = {}
        self.coords_shifts = []
        self._compiled_op_handler.clear()
        if self.record_unleaked_to_leaked:
            self._unleaked_to_leaked_events = [[] for _ in range(self.batch_size)]
        if self.record_leakage_events:
            self._leakage_events = [[] for _ in range(self.batch_size)]
        self._circuit_time = 0
        self._current_op = None
        self._det_cursor = 0
        self._any_parked = False
        if self._postselected_det_mask is not None:
            self._alive = np.ones(self.batch_size, dtype=np.bool_)
            self._park_det_idx = np.full(self.batch_size, -1, dtype=np.int32)
        else:
            self._alive = None
            self._park_det_idx = None
        self._branch_batch = BranchBatch(
            self._eff_nq,
            self.batch_size,
            self._branch_store,
            record_trace=(self._branch_record_trace if restore_trace else False),
        )
        self._branch_batch.alive = None
        self._log_branch_masses = self._branch_batch.log_mass
        self._live_ref_tab = ReferenceCHPTableau(self._eff_nq)
        self._live_frame_events = []
        self._corr_occurred.fill(False)
        self._bitgen_cache = None

    def _run_branch_probe(self) -> None:
        assert self._branch_store is not None and self._branch_batch is not None
        store = self._branch_store
        mc_cap = self._effective_branch_max_components()
        work_limit = int(_DEFAULT_PROBE_WORK_LIMIT)
        saved_bg_cls = None if self.seed is not None else type(self.np_rng.bit_generator)
        saved_rng_state = None if self.seed is not None else copy.deepcopy(self.np_rng.bit_generator.state)
        use_fast_runner = (
            self._has_trivial_handler
            and self._sweep_mat is None
            and self.batch_size < 64
        )
        if use_fast_runner:
            probe_b = 64
            n_probe_batches = max(1, (_PROBE_TARGET_SHOTS + probe_b - 1) // probe_b)
            runner = self._make_probe_runner(probe_b)
        else:
            probe_b = self.batch_size
            n_probe_batches = max(1, (_PROBE_TARGET_SHOTS + probe_b - 1) // probe_b)
            runner = self

        work_start, _ = store.work_info()
        store.set_work_limit(work_limit)
        probe_shots = 0
        probe_peak = 1
        trip_exc: QueryBudgetExceededError | None = None
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                for i in range(n_probe_batches):
                    if use_fast_runner:
                        if i > 0:
                            runner._branch_batch = BranchBatch(
                                self._eff_nq, probe_b, store, record_trace=False
                            )
                            runner._log_branch_masses = runner._branch_batch.log_mass
                            runner._live_ref_tab = ReferenceCHPTableau(self._eff_nq)
                            runner._live_frame_events = []
                            runner._measurement_columns = []
                            runner._cols_at_op_start = 0
                            runner._corr_occurred.fill(False)
                            runner._circuit_time = 0
                            runner._current_op = None
                            runner._det_cursor = 0
                            runner._any_parked = False
                            if self._postselected_det_mask is not None:
                                runner._alive = np.ones(probe_b, dtype=np.bool_)
                                runner._park_det_idx = np.full(probe_b, -1, dtype=np.int32)
                                runner._branch_batch.alive = None
                    else:
                        if i > 0:
                            self._reset_probe_batch_state(restore_trace=False)
                        else:
                            assert self._branch_batch is not None
                            self._branch_batch.trace = None
                    runner.np_rng = (
                        np.random.default_rng(derived_seed(self.seed, (1 << 62) + i))
                        if self.seed is not None
                        else np.random.default_rng()
                    )
                    runner._bitgen_cache = None
                    runner._exec_circuit_body()
                    probe_shots += probe_b
                    assert runner._branch_batch is not None
                    if runner._branch_batch.peak.size:
                        probe_peak = max(probe_peak, int(runner._branch_batch.peak.max()))
        except QueryBudgetExceededError as exc:
            trip_exc = exc
        finally:
            store.set_work_limit(0)

        work_end, last_b = store.work_info()
        probe_work = max(0, int(work_end - work_start))

        if trip_exc is None:
            self._probe_done = True
            self._probe_result = {
                "tripped": False,
                "shots": int(probe_shots),
                "peak_branches": int(probe_peak),
                "work": int(probe_work),
            }
            if not use_fast_runner:
                self._reset_probe_batch_state(restore_trace=True)
                if saved_rng_state is not None:
                    assert saved_bg_cls is not None
                    if type(self.np_rng.bit_generator) is not saved_bg_cls:
                        self.np_rng = np.random.Generator(saved_bg_cls())
                    self.np_rng.bit_generator.state = saved_rng_state
                    self._bitgen_cache = None
                else:
                    self._init_rngs()
            return

        # Probe tripped either max_components or work_limit.
        if runner._branch_batch is not None and runner._branch_batch.peak.size:
            probe_peak = max(probe_peak, int(runner._branch_batch.peak.max()))
        probe_peak = max(probe_peak, int(last_b))
        probe_shots += probe_b
        is_work = isinstance(trip_exc.__cause__, _bk.BranchWorkBudgetError)
        limit_kind = "work" if is_work else "max_components"
        limit_val = work_limit if is_work else mc_cap
        observed_val = probe_work if is_work else max(int(last_b), probe_peak)
        instr_idx = int(runner._circuit_time)
        if runner._current_op is not None:
            instr_str = str(runner._current_op)
        elif instr_idx < len(self._unrolled_ops):
            instr_str = str(self._unrolled_ops[instr_idx])
        else:
            instr_str = "<end>"
        self._probe_result = {
            "tripped": True,
            "shots": int(probe_shots),
            "peak_branches": int(probe_peak),
            "work": int(probe_work),
            "instruction_index": instr_idx,
            "instruction": instr_str,
            "limit": limit_kind,
            "limit_value": int(limit_val),
            "observed": int(observed_val),
        }
        if self._branch_raise_on_limit:
            raise trip_exc

        if is_work:
            msg = (
                f"stabilizer-branch engine stopped in its probe at instruction {instr_idx} "
                f"({instr_str}): {observed_val} work steps exceed probe work_limit={limit_val}. "
                f"This circuit is outside its regime; running the term engine instead. "
                f'Pass _engine="terms" to skip the probe.'
            )
        else:
            msg = (
                f"stabilizer-branch engine stopped in its probe at instruction {instr_idx} "
                f"({instr_str}): {observed_val} branches exceed max_components={limit_val}. "
                f"This circuit is outside its regime; running the term engine instead. "
                f'A larger max_components may keep the branch engine; pass _engine="terms" to skip the probe.'
            )
        warnings.warn(msg, MagicsideEngineWarning, stacklevel=3)
        self._branch_frozen_counters = self._live_branch_counters_dict()
        self._probe_done = True
        self._branch_switched_to_terms = True
        self.clear()
        if saved_rng_state is not None:
            assert saved_bg_cls is not None
            if type(self.np_rng.bit_generator) is not saved_bg_cls:
                self.np_rng = np.random.Generator(saved_bg_cls())
            self.np_rng.bit_generator.state = saved_rng_state
            self._bitgen_cache = None
        self._started = True

    def _finish_tripped_batch_on_terms(
        self,
        saved_bg_cls: type[Any],
        saved_rng_state: Any,
    ) -> None:
        """Section 3.3: replay a tripped branch-mode batch on the term engine in lockstep mode."""
        prefix_cols = [col.copy() for col in self._measurement_columns[: self._cols_at_op_start]]
        mc_cap = self._effective_branch_max_components()
        last_b = 0
        if self._branch_store is not None:
            try:
                _, last_b = self._branch_store.work_info()
            except (RuntimeError, ValueError):
                last_b = 0
        if self._branch_batch is not None and self._branch_batch.peak.size:
            last_b = max(last_b, int(self._branch_batch.peak.max()))
        instr_idx = int(self._circuit_time)
        if self._current_op is not None:
            instr_str = str(self._current_op)
        elif instr_idx < len(self._unrolled_ops):
            instr_str = str(self._unrolled_ops[instr_idx])
        else:
            instr_str = "<end>"

        if not self._branch_switch_warned:
            self._branch_switch_warned = True
            warnings.warn(
                f"stabilizer-branch engine hit max_components={mc_cap} during sampling at "
                f"instruction {instr_idx} ({instr_str}): observed {last_b} branches. "
                f"Finishing this batch on the term engine in lockstep mode. "
                f'Pass _engine="terms" or raise max_components to avoid switching.',
                MagicsideEngineWarning,
                stacklevel=3,
            )

        prev_lockstep = self._lockstep
        self._branch_fallback_batch_active = True
        self._lockstep = True
        try:
            self.clear()
            if type(self.np_rng.bit_generator) is not saved_bg_cls:
                self.np_rng = np.random.Generator(saved_bg_cls())
            self.np_rng.bit_generator.state = copy.deepcopy(saved_rng_state)
            self._bitgen_cache = None
            self._started = True
            self._exec_circuit_body()
        except Exception:
            self._branch_fallback_batch_active = False
            self._lockstep = prev_lockstep
            raise
        finally:
            self._branch_fallback_batch_active = False

        # Verify every pre-trip measurement column matches bit for bit; never deliver on mismatch.
        if len(self._measurement_columns) < len(prefix_cols):
            self._lockstep = prev_lockstep
            raise RuntimeError(
                f"Lockstep prefix length mismatch during branch->terms batch switch: "
                f"expected at least {len(prefix_cols)} columns, got {len(self._measurement_columns)}"
            )
        for j, col in enumerate(prefix_cols):
            if not np.array_equal(col, self._measurement_columns[j]):
                diff = np.flatnonzero(col != self._measurement_columns[j])
                s0 = int(diff[0])
                self._lockstep = prev_lockstep
                raise RuntimeError(
                    f"Lockstep prefix mismatch during branch->terms batch switch at "
                    f"measurement column {j}, shot {s0} (branch={bool(col[s0])}, "
                    f"terms={bool(self._measurement_columns[j][s0])})"
                )

        self._switched_batches += 1
        if self._switched_batches >= _MAX_SWITCHED_BATCHES_BEFORE_STAY:
            if self._branch_store is not None:
                self._branch_frozen_counters = self._live_branch_counters_dict()
            self._branch_switched_to_terms = True
            self._lockstep = True
            self._branch_store = None
            self._branch_store_token = None
            if not self._branch_perm_warned:
                self._branch_perm_warned = True
                warnings.warn(
                    f"stabilizer-branch engine switched {self._switched_batches} batches to the "
                    f"term engine; staying on the term engine in lockstep mode for the remaining "
                    f'batches. A larger max_components may keep the branch engine; pass _engine="terms" '
                    f"to avoid branch-mode overhead.",
                    MagicsideEngineWarning,
                    stacklevel=3,
                )
        else:
            self._lockstep = prev_lockstep

    def run(self) -> list[np.ndarray] | None:
        """Execute the full circuit across all ``batch_size`` shots.

        Marks the simulator as started before instruction 0; if instruction 0 or any later
        operation raises, subsequent ``run()``, ``interactive_do()``, and
        ``finish_interactive_run()`` calls raise ``ValueError`` until ``clear()`` resets the
        simulator. Returns ``get_unleaked_to_leaked_records()`` when
        ``record_unleaked_to_leaked`` is enabled, otherwise ``None``.
        """
        if (self._started or self._used_interactively or self._circuit_time != 0
                or self._finished_running_circuit):
            raise ValueError("MagicsideSimulator is not clean; call .clear() before .run().")
        self._started = True
        if self._branch_batch is not None and self._probe_enabled and not self._probe_done:
            self._run_branch_probe()
        can_use_compiled = self._has_trivial_handler and not self.sync_tableside_rng
        if self.backend == "QUERY":
            self._run_compiled_query()
        elif can_use_compiled and (self.fault_mode == "SELECTOR" or self._norm_reals is not None):
            self._run_compiled_stream()
        elif self._branch_batch is not None and not self._branch_raise_on_limit:
            saved_bg_cls = type(self.np_rng.bit_generator)
            saved_rng_state = copy.deepcopy(self.np_rng.bit_generator.state)
            try:
                self._exec_circuit_body()
            except QueryBudgetExceededError:
                self._finish_tripped_batch_on_terms(saved_bg_cls, saved_rng_state)
        else:
            self._exec_circuit_body()
        if self._branch_batch is not None:
            vals, cnts = np.unique(self._branch_batch.peak, return_counts=True)
            assert self._branch_shot_hist is not None and self._branch_faults_realized is not None
            for v, c in zip(vals.tolist(), cnts.tolist()):
                self._branch_shot_hist[int(v)] = self._branch_shot_hist.get(int(v), 0) + int(c)
            self._branch_batch.faults_realized["shots_with_fault"] = int(
                np.count_nonzero(self._branch_batch.shot_has_fault)
            )
            for fk, fv in self._branch_batch.faults_realized.items():
                self._branch_faults_realized[fk] = self._branch_faults_realized.get(fk, 0) + int(fv)
            if self._branch_batch.trace is not None:
                self._branch_batch.trace.finalize_reported(
                    stack_measurement_columns(self._measurement_columns, self.batch_size)
                )
        if self._alive is not None:
            self._parked_shots += int(np.count_nonzero(~self._alive))
        self._finished_running_circuit = True
        self._batches_completed += 1
        return self.get_unleaked_to_leaked_records() if self.record_unleaked_to_leaked else None

    def _finish_compiled_batch(
        self, cp: DirectPlan | SelectorPlan, recs: NDArray[np.bool_], tabs: list[ReferenceCHPTableau],
        exps: list[ShotExpansion], sel_bits: list[NDArray[np.bool_] | None],
    ) -> None:
        self._measurement_columns = [recs[:, j].copy() for j in range(recs.shape[1])]
        self._active_plan, self._shot_sel_bits = cp, sel_bits
        self._live_frame_events = list(cp.frame_events)
        self._shot_tabs = tabs
        self._live_ref_tab = tabs[0].copy()
        # compiled runs keep a plain list (SELECTOR shots carry extra qubits)
        self._live_exps = exps
        for op in self._unrolled_ops:
            apply_coords_op(op, self.qubit_coords, self.qubit_tags, self.coords_shifts)
        self._circuit_time = len(self._unrolled_ops)

    def _ensure_query_plan(self) -> PreparedQueryPlan:
        if self._compiled_query_plan is None:
            self._compiled_query_plan = _prepare_queries_from_ir(
                self.circuit, fault_mode=self.fault_mode, fault_channels=self._user_fault_channels,
                budget=self.query_budget, atol=self.atol, ir=self._cached_ir(),
            )
        return self._compiled_query_plan

    def _run_compiled_query(self) -> None:
        qplan = self._ensure_query_plan()
        q_reals = (
            [{k: ({int(self._all_fault_channels[i].slot_id): v for i, v in val.items()} if k == "faults" else val) for k, val in nr.items()} for nr in self._norm_reals]  # type: ignore[arg-type]
            if self._norm_reals is not None else None
        )
        recs, trajs = run_query_batch(
            qplan, self.batch_size, rng=self.np_rng, fault_realizations=q_reals,
            sweep_bits=self._sweep_mat, extract_data=False,
        )
        self._log_branch_masses = _log0(np.array([t.branch_mass for t in trajs], dtype=np.float64))
        self._finish_compiled_batch(
            qplan.compiled_plan, recs, [t.final_tableau for t in trajs],  # type: ignore[misc]
            [t.expansion for t in trajs], [t.selector_bits for t in trajs],  # type: ignore[misc]
        )

    def _presample_stream_maps(
        self, plan: DirectPlan | SelectorPlan, f_map: dict[int, int] | None, n_map: dict[int, int] | None, c_map: Mapping[int, int]
    ) -> tuple[dict[int, int] | None, dict[int, int] | None, float]:
        rng = self.np_rng
        f_arg = None if f_map is None else {
            int(ch.slot_id): (f_map[i] if i in f_map else sample_categorical_branch([b.prob for b in ch.branches], rng))  # type: ignore[arg-type]
            for i, ch in enumerate(plan.fault_channels)
        }
        if n_map is None:
            return f_arg, None, 1.0
        n_arg, corr_occ, mass_scale = dict(n_map), False, 1.0
        for rec in plan.records:
            if not isinstance(rec, (PauliNoiseRecord, HeraldedNoiseRecord, CorrelatedNoiseRecord)):
                continue
            idx = rec.noise_index
            if isinstance(rec, PauliNoiseRecord):
                if idx not in n_arg:
                    n_arg[idx] = sample_categorical_branch(rec.probs, rng)
            elif isinstance(rec, HeraldedNoiseRecord):
                if idx not in n_arg:
                    n_arg[idx], p_step = sample_heralded_pauli_branch(
                        rec.probs, c_map.get(rec.meas_index), rng, presampled=True
                    )
                    mass_scale *= p_step
            else:
                if not rec.is_else:
                    corr_occ = False
                c_c = 0 if corr_occ else (n_arg[idx] if idx in n_arg else int(float(rng.random()) < rec.prob))
                corr_occ = corr_occ or (c_c > 0)
                n_arg[idx] = c_c
        return f_arg, n_arg, mass_scale

    def _run_compiled_stream(self) -> None:
        if self._compiled_stream_plan is None:
            fc = self._user_fault_channels
            cached_ir = self._cached_ir()
            self._compiled_stream_plan = (
                compile_selector(self.circuit, fault_channels=fc, ir=cached_ir)
                if self.fault_mode == "SELECTOR"
                else compile_direct(self.circuit, fault_channels=fc, ir=cached_ir)
            )
        plan = self._compiled_stream_plan
        mc_cap, is_handover = self._term_mc_cap()
        recs = np.zeros((self.batch_size, plan.num_measurements), dtype=np.bool_)
        exps, tabs, sel_bits = [], [], []
        for s in range(self.batch_size):
            nr = self._norm_reals[s] if self._norm_reals is not None else {}
            f_raw = {int(plan.fault_channels[i].slot_id): v for i, v in nr["faults"].items()} if nr.get("faults") is not None else None  # type: ignore[arg-type]
            f_map, n_map, r_map, c_map, q_map = prepare_run_maps(
                plan, fault_trace=f_raw, pauli_noise_trace=_normalize_stream_paulis(plan, nr.get("paulis")),
                reset_outcomes=nr.get("resets"), requested_outcomes=nr.get("measurements"),
                requested_quantum_outcomes=nr.get("quantum_measurements"),
            )
            f_arg, n_arg, mass_scale = self._presample_stream_maps(plan, f_map, n_map, c_map)
            sw_row: Any = self._sweep_mat[s] if self._sweep_mat is not None else nr.get("sweep_bits")
            kw: dict[str, Any] = dict(
                rng=self.np_rng, fault_trace=f_arg, pauli_noise_trace=n_arg, reset_outcomes=r_map or None,
                requested_outcomes=c_map or None, requested_quantum_outcomes=q_map or None, sweep_bits=sw_row,
                max_components=mc_cap, atol=self.atol,
            )
            try:
                res = run_selector(plan, extract_data=False, **kw) if isinstance(plan, SelectorPlan) else run_direct(plan, **kw)
            except ImpossiblePostselectionError:
                recs[s] = [bool(c_map.get(j, 0)) for j in range(plan.num_measurements)]
                self._log_branch_masses[s] = -math.inf
                exps.append(ShotExpansion.from_components((), n_qubits=plan.final_tableau.num_qubits, merge=False, atol=self.atol))
                tabs.append(plan.final_tableau.copy())
                sel_bits.append(np.zeros(plan.num_selector_qubits, dtype=np.bool_) if isinstance(plan, SelectorPlan) else None)
            except RuntimeError as exc:
                if mc_cap is not None and "max_components" in str(exc):
                    err = QueryBudgetExceededError(str(exc))
                    if is_handover:
                        raise self._wrap_handover_budget_error(err, mc_cap) from exc
                    raise err from exc
                raise
            else:
                recs[s] = res.measurements
                self._log_branch_masses[s] = res.log_branch_mass + _log0(mass_scale)
                exps.append(res.expansion)
                tabs.append(res.final_tableau)
                sel_bits.append(res.selector_bits)
        self._finish_compiled_batch(plan, recs, tabs, exps, sel_bits)

    def _check_interactive_mode(self) -> None:
        if self.backend == "QUERY" or self.fault_mode == "SELECTOR":
            raise ValueError(f"Interactive execution requires backend='STREAM' and fault_mode='DIRECT' (got backend={self.backend!r}, fault_mode={self.fault_mode!r})")
        if self._has_non_fault_reals:
            raise ValueError("Interactive execution only supports fault-slot keys in fault_realizations")

    def _reject_after_failed_run(self) -> None:
        if self._started and not self._finished_running_circuit:
            raise ValueError("MagicsideSimulator is not clean after a failed run(); call .clear().")

    def interactive_do(self, this: stim.Circuit | stim.CircuitInstruction | stim.CircuitRepeatBlock, /) -> None:
        if self._branch_batch is not None:
            raise NotImplementedError("interactive_do is not supported in stabilizer-branch mode")
        self._check_interactive_mode()
        self._reject_after_failed_run()
        if self._finished_running_circuit:
            raise RuntimeError("Cannot call interactive_do after finish_interactive_run().")
        self._used_interactively = True
        self._do(this)

    def finish_interactive_run(self) -> None:
        if self._branch_batch is not None:
            raise NotImplementedError("finish_interactive_run is not supported in stabilizer-branch mode")
        self._check_interactive_mode()
        self._reject_after_failed_run()
        if not self._finished_running_circuit:
            if self._circuit_time == 0 and len(self._unrolled_ops) == 0 and 0 in self._prog_faults:
                for slot_idx, ch in self._prog_faults[0]:
                    self._fire_fault_channel_live(slot_idx, ch)
            self._flush_magic()
            self._finished_running_circuit = True
            self._batches_completed += 1

    def _term_mc_cap(self) -> tuple[int | None, bool]:
        is_handover = (
            (self._branch_switched_to_terms or self._branch_fallback_batch_active)
            and not self._branch_raise_on_limit
        )
        if is_handover:
            # An explicit max_components larger than the default also bounds the handed-over run.
            cap = int(_DEFAULT_HANDOVER_TERM_MAX_COMPONENTS)
            if self.max_components is not None:
                cap = max(cap, int(self.max_components))
            return cap, True
        return (self.max_components if self.on_budget_exceeded == "raise" else None), False

    def _handover_limit_description(self) -> str:
        if isinstance(self._probe_result, dict) and self._probe_result.get("tripped"):
            if self._probe_result.get("limit") == "work":
                return f"branch probe work_limit={self._probe_result['limit_value']}"
            return f"branch max_components={self._probe_result['limit_value']}"
        return f"branch max_components={self._effective_branch_max_components()}"

    def _wrap_handover_budget_error(
        self, exc: QueryBudgetExceededError, term_cap: int
    ) -> QueryBudgetExceededError:
        return QueryBudgetExceededError(
            f"Term engine after stabilizer-branch hand-over (triggered by "
            f"{self._handover_limit_description()}) exceeded handover term budget "
            f"of {term_cap} terms per shot ({exc}). "
            f'Pass a larger max_components to keep the branch engine, or _engine="terms" directly.'
        )

    def _flush_magic(self) -> None:
        if self._branch_batch is not None:
            return
        if not self._pending_magic:
            return
        recs = compile_open_block(self._pending_magic, n_qubits=self._eff_nq)
        self._pending_magic.clear()
        mc_cap, is_handover = self._term_mc_cap()
        for rec in recs:
            assert isinstance(rec, CompiledOpenBlockRecord)
            try:
                if self._apply_block_in_engine(rec.block, mc_cap):
                    continue
            except QueryBudgetExceededError as exc:
                if is_handover:
                    assert mc_cap is not None
                    raise self._wrap_handover_budget_error(exc, mc_cap) from exc
                raise
            for members in _group_shots_by_state(self._live_exps):
                try:
                    out = apply_compiled_block(
                        self._live_exps[members[0]],
                        rec.block,
                        check_unitary=True,
                        atol=self.atol,
                        max_components=mc_cap,
                    )
                except _ExpansionBudgetError as exc:
                    err = QueryBudgetExceededError(str(exc))
                    if is_handover:
                        assert mc_cap is not None
                        raise self._wrap_handover_budget_error(err, mc_cap) from exc
                    raise err from exc
                if mc_cap is not None and out.chi > mc_cap:
                    err = QueryBudgetExceededError(
                        f"Expansion exceeded max_components={mc_cap} (got chi={out.chi})"
                    )
                    if is_handover:
                        raise self._wrap_handover_budget_error(err, mc_cap)
                    raise err
                for s in members[1:]:
                    self._live_exps[s] = out.copy()  # never share one output object across shots
                self._live_exps[members[0]] = out

    def _apply_block_in_engine(self, block: Any, mc_cap: int | None) -> bool:
        """One engine command for a block (grouping, fan-out and the `max_components` bound
        included); False when the shots are a plain list or the engine must not run this block
        (the per-group reference code then runs it)."""
        store = self._live_exps
        table = block_table(block, self._eff_nq) if isinstance(store, LiveExpansions) else None
        if table is None:
            return False
        assert isinstance(store, LiveExpansions)
        store.apply_block(table, mc_cap)
        return True

    def _apply_pauli_mask(self, pauli: Literal["X", "Y", "Z"], mask: NDArray[np.bool_]) -> None:
        if self._branch_batch is not None:
            self._branch_batch.apply_pauli_masks_xz(
                mask if pauli != "Z" else None,
                mask if pauli != "X" else None,
                is_fault=True,
            )
            return
        affected = np.flatnonzero(np.any(mask[: self._eff_nq], axis=1))
        if len(affected) == 0:
            return
        self._flush_magic()
        for q_np in affected:
            ax = self._compile_axis([(int(q_np), pauli)])
            self._apply_axis_to_shots(ax, mask[int(q_np)])

    def _apply_pauli_masks_xz(self, xm: NDArray[np.bool_], zm: NDArray[np.bool_]) -> None:
        if self._branch_batch is not None:
            self._branch_batch.apply_pauli_masks_xz(xm, zm, is_fault=True)
            return
        store = self._live_exps
        if type(store) is _ORIG_LIVE_EXP and self._use_fast_glue and not _REF_MEMO_VERIFY:
            xm_s, zm_s = xm[: self._eff_nq], zm[: self._eff_nq]
            if not (xm_s.any() or zm_s.any()):
                return
            self._flush_magic()
            store.apply_pauli_noise_batch(self._live_ref_tab, xm_s, zm_s)
            return
        self._apply_pauli_mask("X", xm)
        self._apply_pauli_mask("Z", zm)

    def _fresh_live_exps(self) -> list[ShotExpansion] | LiveExpansions:
        """`ShotExpansion.zero` for every shot: a list, or the (reused) engine-backed store."""
        if not (_LIVE_STORE_ENGINE and engine_numerics_available()):
            return [
                ShotExpansion.zero(self._eff_nq, atol=self.atol) for _ in range(self.batch_size)
            ]
        # `clear()` reuses the simulator: reset, don't rebuild
        store = getattr(self, "_live_store", None)
        if store is None:
            store = self._live_store = LiveExpansions(self.batch_size, self._eff_nq, self.atol)
            store._strict_cap = True
        store.reset()
        return store

    def __copy__(self) -> MagicsideSimulator:
        """Return an independent simulator copy in both engine-backed and Python-list modes."""
        new = self.__class__.__new__(self.__class__)
        new.__dict__.update(self.__dict__)
        new._circuit_ir = copy.copy(self._circuit_ir)
        new._circuit_snap = self._circuit_snap.copy()
        store: LiveExpansions | None = self.__dict__.get("_live_store")
        in_use = store is not None and self._live_exps is store
        if self._branch_batch is not None:
            new.__dict__.pop("_live_store", None)
            new._live_exps = [ShotExpansion.zero(self._eff_nq, atol=self.atol)] * self.batch_size
        elif store is not None:
            new_store = (
                store.copy() if in_use
                else LiveExpansions(store.batch_size, store.n_qubits, store.atol)
            )
            new_store._strict_cap = store._strict_cap
            new._live_store = new_store
            new._live_exps = new_store if in_use else [exp.copy() for exp in self._live_exps]
        else:
            new._live_exps = [exp.copy() for exp in self._live_exps]
        new._pending_magic = list(self._pending_magic)
        new._measurement_columns = [col.copy() for col in self._measurement_columns]
        new._cached_m2d = (
            None if self._cached_m2d is None
            else (self._cached_m2d[0].copy(), self._cached_m2d[1].copy())
        )
        new._log_branch_masses = self._log_branch_masses.copy()
        new._branch_fallback_batch_active = False
        if self._branch_store is not None:
            new._branch_store = self._branch_store
            new._branch_store_token = _StoreOwnerToken()
            new._branch_store.register_owner(new._branch_store_token)
            if self._branch_batch is not None:
                new._branch_batch = self._branch_batch.clone_for_copy()
                new._log_branch_masses = new._branch_batch.log_mass
            new._branch_retired_counters = (
                None
                if self._branch_retired_counters is None
                else copy_retired_counters(self._branch_retired_counters)
            )
            new._branch_shot_hist = (
                None if self._branch_shot_hist is None else dict(self._branch_shot_hist)
            )
            new._branch_faults_realized = (
                None if self._branch_faults_realized is None else dict(self._branch_faults_realized)
            )
        new._probe_result = None if self._probe_result is None else dict(self._probe_result)
        new._branch_frozen_counters = (
            None
            if self._branch_frozen_counters is None
            else copy.deepcopy(self._branch_frozen_counters)
        )
        new._corr_occurred = self._corr_occurred.copy()
        new._live_ref_tab = self._live_ref_tab.copy()
        new._live_frame_events = list(self._live_frame_events)
        new._shot_tabs = None if self._shot_tabs is None else [t.copy() for t in self._shot_tabs]
        new._shot_sel_bits = (
            None if self._shot_sel_bits is None
            else [None if sb is None else sb.copy() for sb in self._shot_sel_bits]
        )
        new.qubit_coords = {k: list(v) for k, v in self.qubit_coords.items()}
        new.qubit_tags, new.coords_shifts = dict(self.qubit_tags), list(self.coords_shifts)
        new._unleaked_to_leaked_events = [list(ev) for ev in self._unleaked_to_leaked_events]
        new._leakage_events = [list(ev) for ev in self._leakage_events]
        new._ref_sample_cache = dict(self._ref_sample_cache)
        new._sparse_exec_plans = dict(self._sparse_exec_plans)
        new._postselected_det_mask = (
            None if self._postselected_det_mask is None else self._postselected_det_mask.copy()
        )
        new._obs_after_det = None if self._obs_after_det is None else self._obs_after_det.copy()
        new._early_stop_ref = None if self._early_stop_ref is None else self._early_stop_ref.copy()
        new._alive = None if self._alive is None else self._alive.copy()
        new._any_parked = self._any_parked
        new._park_det_idx = None if self._park_det_idx is None else self._park_det_idx.copy()
        if new._branch_batch is not None:
            new._branch_batch.alive = new._alive if new._any_parked else None
        if self._shot_np_rngs is not None:
            new._shot_np_rngs = [copy.deepcopy(r) for r in self._shot_np_rngs]
            new.np_rng = (
                new._shot_np_rngs[0] if self.np_rng is self._shot_np_rngs[0]
                else copy.deepcopy(self.np_rng)
            )
        else:
            new.np_rng = copy.deepcopy(self.np_rng)
        new._bitgen_cache = None
        if self._tab_rngs is not None:
            new._tab_rngs = [t.copy(copy_rng=True) for t in self._tab_rngs]
        if self._tab_rngs_x is not None:
            new._tab_rngs_x = [t.copy(copy_rng=True) for t in self._tab_rngs_x]
        cloned_handler = _clone_op_handler(self._compiled_op_handler, self, new)
        new._compiled_op_handler = cloned_handler
        new.compiled_op_handler = (
            cloned_handler
            if self.compiled_op_handler is self._compiled_op_handler
            else _clone_op_handler(self.compiled_op_handler, self, new)
        )
        return new

    @property
    def _ref_memo(self) -> _RefMemo:
        memo = _SIM_MEMOS.get(self)
        if memo is None:
            memo = _RefMemo(_REF_MEMO_MAX_ENTRIES, _REF_MEMO_MAX_BYTES)
            _SIM_MEMOS[self] = memo
        return memo

    def _new_ref_tab(self) -> _TrackedRefTableau:
        memo = self._ref_memo
        tab = _TrackedRefTableau(self._eff_nq)
        tab._sid = memo.root_sid(self._eff_nq)
        tab._memo_ref = memo
        return tab

    def _memo_tab(self) -> tuple[_RefMemo, _TrackedRefTableau, int] | None:
        if not _REF_MEMO_ENABLED:
            return None
        tab = self._live_ref_tab
        if not isinstance(tab, _TrackedRefTableau):
            return None
        memo = self._ref_memo
        sid = tab._sid
        if sid is None or tab._memo_ref is not memo:
            return None
        return memo, tab, sid

    def _restore_tracked_tab(
        self, memo: _RefMemo, next_sid: int, packed: PackedSymplecticTables
    ) -> None:
        tab = _TrackedRefTableau.from_packed(self._eff_nq, packed)
        assert isinstance(tab, _TrackedRefTableau)
        tab._sid = next_sid
        tab._memo_ref = memo
        self._live_ref_tab = tab

    def _compile_axis(
        self, terms: Sequence[tuple[int, str]], *, negate: bool = False
    ) -> CompiledPauliAxis:
        terms_t = tuple((int(q), p) for q, p in terms)
        neg = bool(negate)
        info = self._memo_tab()
        if info is None:
            return compile_pauli_product(self._live_ref_tab, terms_t, negate=neg)
        memo, tab, sid = info
        key = ("axis", sid, terms_t, neg)
        hit = memo.get(key)
        if hit is not None:
            assert isinstance(hit, CompiledPauliAxis)
            if _REF_MEMO_VERIFY:
                live = compile_pauli_product(tab, terms_t, negate=neg)
                assert _memo_val_equal(live, hit), "E1 axis memo mismatch"
            return hit
        ax = compile_pauli_product(tab, terms_t, negate=neg)
        memo.put(key, ax, _value_nbytes(ax) + _MEMO_ENTRY_OVERHEAD)
        if memo.get_quiet(key) is ax:
            register_own_axis(ax)
        return ax

    def _compile_factors(
        self, gate_name: str, targets: Sequence[int]
    ) -> CompiledCliffordFactorList:
        t_tup = tuple(int(q) for q in targets)
        info = self._memo_tab()
        if info is None:
            return compile_clifford_factors(self._live_ref_tab, gate_name, t_tup)
        memo, tab, sid = info
        key = ("fac", sid, gate_name, t_tup)
        hit = memo.get(key)
        if hit is not None:
            assert isinstance(hit, CompiledCliffordFactorList)
            if _REF_MEMO_VERIFY:
                live = compile_clifford_factors(tab, gate_name, t_tup)
                assert _memo_val_equal(live, hit), "E1 factor memo mismatch"
            return hit
        fac = compile_clifford_factors(tab, gate_name, t_tup)
        memo.put(key, fac, _value_nbytes(fac) + _MEMO_ENTRY_OVERHEAD)
        if memo.get_quiet(key) is fac:  # stored, so frozen: let the engine store trust it
            register_own_list(fac)
        return fac

    def _step_ref_memo(
        self, step: tuple[Any, ...], ev: FrameEvent, apply: Callable[[ReferenceCHPTableau], None],
        label: str, info: tuple[_RefMemo, _TrackedRefTableau, int] | None,
    ) -> None:
        if info is None:
            apply(self._live_ref_tab)
            self._live_frame_events.append(ev)
            return
        memo, tab, sid = info
        key = (step[0], sid, *step[1:])
        hit = memo.get(key)
        if hit is not None:
            next_sid, packed, h_ev = hit
            if _REF_MEMO_VERIFY:
                chk = tab.copy()
                apply(chk)
                assert _tab_equal(chk, packed), f"E1 {label} memo mismatch"
            self._restore_tracked_tab(memo, next_sid, packed)
            self._live_frame_events.append(h_ev)
            return
        tab._in_memo = True
        try:
            apply(tab)
        except Exception:
            tab._sid = None
            raise
        finally:
            tab._in_memo = False
        self._live_frame_events.append(ev)
        next_sid, packed = memo.child(sid, step), tab.snapshot_packed()
        tab._sid = next_sid
        memo.put(key, (next_sid, packed, ev), _packed_nbytes(packed) + _MEMO_ENTRY_OVERHEAD)

    def _do_unitary_ref(self, canon: str, grp: tuple[int, ...]) -> None:
        info = self._memo_tab()
        if info is not None and not _REF_MEMO_VERIFY:
            key = ("u", info[2], canon, grp)
            if info[0].get_quiet(key) is not None and (hit := info[0].get(key)) is not None:
                self._restore_tracked_tab(info[0], hit[0], hit[1])
                self._live_frame_events.append(hit[2])
                return
        self._step_ref_memo(
            ("u", canon, grp), LeftUnitaryEvent(canon, grp), lambda t: t.do_unitary(canon, grp),
            "unitary", info,
        )

    def _do_spp_ref(
        self, terms: Sequence[tuple[int, str]], negate: bool, dag: bool
    ) -> None:
        terms_t, neg, is_dag = tuple((int(q), p) for q, p in terms), bool(negate), bool(dag)
        self._step_ref_memo(
            ("spp", terms_t, neg, is_dag), LeftSppEvent(terms_t, neg, is_dag),
            lambda t: t.do_spp(terms_t, negate=neg, dag=is_dag), "spp", self._memo_tab(),
        )

    def _compile_meas_ref(
        self, terms: Sequence[tuple[int, str]], *, invert_result: bool, flip_prob: float,
        meas_index: int,
    ) -> MeasurementRecord:
        terms_t = tuple((int(q), p) for q, p in terms)
        inv, fp, mi = bool(invert_result), float(flip_prob), int(meas_index)
        info = self._memo_tab()
        if info is None:
            return compile_pauli_measurement_c15(
                self._live_ref_tab, terms_t, invert_result=inv, flip_prob=fp, meas_index=mi,
                frame_events=self._live_frame_events,
            )
        memo, tab, sid = info
        key = ("meas", sid, terms_t, inv, fp, mi)
        hit = memo.get(key)
        if hit is not None:
            rec, next_sid, packed, delta = hit
            if _REF_MEMO_VERIFY:
                chk = tab.copy()
                chk_ev: list[FrameEvent] = []
                live = compile_pauli_measurement_c15(
                    chk, terms_t, invert_result=inv, flip_prob=fp, meas_index=mi,
                    frame_events=chk_ev,
                )
                assert _memo_val_equal(live, rec), "E1 meas rec mismatch"
                assert _memo_val_equal(tuple(chk_ev), delta), "E1 meas events mismatch"
                want = tab.snapshot_packed() if packed is None else packed
                assert _tab_equal(chk, want), "E1 meas tab mismatch"
            if packed is not None:
                self._restore_tracked_tab(memo, next_sid, packed)
            self._live_frame_events.extend(delta)
            assert isinstance(rec, MeasurementRecord)
            return rec
        n0 = len(self._live_frame_events)
        tab._in_memo = True
        try:
            rec = compile_pauli_measurement_c15(
                tab, terms_t, invert_result=inv, flip_prob=fp, meas_index=mi,
                frame_events=self._live_frame_events,
            )
        except Exception:
            tab._sid = None
            raise
        finally:
            tab._in_memo = False
        delta = tuple(self._live_frame_events[n0:])
        if delta:
            next_sid = memo.child(sid, ("meas", terms_t))
            packed_out: PackedSymplecticTables | None = tab.snapshot_packed()
            tab._sid = next_sid
        else:
            next_sid, packed_out = sid, None
        nbytes = _value_nbytes(rec) + (_packed_nbytes(packed_out) if packed_out else 0)
        val = (rec, next_sid, packed_out, delta)
        memo.put(key, val, nbytes + _MEMO_ENTRY_OVERHEAD)
        if memo.get_quiet(key) is val:
            register_own_axis(rec.obs_axis)
        return rec

    def _compile_reset_ref(
        self, q: int, basis: Literal["Z", "X", "Y"], *, meas_index: int | None,
        invert_result: bool, flip_prob: float,
    ) -> ResetRecord:
        qi, inv, fp = int(q), bool(invert_result), float(flip_prob)
        info = self._memo_tab()
        if info is None:
            return compile_reset_c15(
                self._live_ref_tab, qi, basis, meas_index=meas_index, invert_result=inv,
                flip_prob=fp, frame_events=self._live_frame_events,
            )
        memo, tab, sid = info
        key = ("reset", sid, qi, basis, meas_index, inv, fp)
        hit = memo.get(key)
        if hit is not None:
            rec, next_sid, packed, delta = hit
            if _REF_MEMO_VERIFY:
                chk = tab.copy()
                chk_ev: list[FrameEvent] = []
                live = compile_reset_c15(
                    chk, qi, basis, meas_index=meas_index, invert_result=inv, flip_prob=fp,
                    frame_events=chk_ev,
                )
                assert _memo_val_equal(live, rec), "E1 reset rec mismatch"
                assert _memo_val_equal(tuple(chk_ev), delta), "E1 reset events mismatch"
                want = tab.snapshot_packed() if packed is None else packed
                assert _tab_equal(chk, want), "E1 reset tab mismatch"
            if packed is not None:
                self._restore_tracked_tab(memo, next_sid, packed)
            self._live_frame_events.extend(delta)
            assert isinstance(rec, ResetRecord)
            return rec
        n0 = len(self._live_frame_events)
        tab._in_memo = True
        try:
            rec = compile_reset_c15(
                tab, qi, basis, meas_index=meas_index, invert_result=inv, flip_prob=fp,
                frame_events=self._live_frame_events,
            )
        except Exception:
            tab._sid = None
            raise
        finally:
            tab._in_memo = False
        delta = tuple(self._live_frame_events[n0:])
        if delta:
            next_sid = memo.child(sid, ("reset", qi, basis))
            packed_out: PackedSymplecticTables | None = tab.snapshot_packed()
            tab._sid = next_sid
        else:
            next_sid, packed_out = sid, None
        nbytes = _value_nbytes(rec) + (_packed_nbytes(packed_out) if packed_out else 0)
        val = (rec, next_sid, packed_out, delta)
        memo.put(key, val, nbytes + _MEMO_ENTRY_OVERHEAD)
        if memo.get_quiet(key) is val:
            register_own_axis(rec.obs_axis)
            register_own_axis(rec.reset_kick_axis)
        return rec

    def _apply_axis_to_shots(self, ax: Any, mask: NDArray[np.bool_]) -> None:
        """`apply_pauli(shot, ax)` on every shot in `mask` that has chi > 0, in shot order."""
        if isinstance(self._live_exps, LiveExpansions):
            self._live_exps.apply_pauli_mask(ax, mask)
            return
        for b_np in np.flatnonzero(mask):
            b = int(b_np)
            if self._live_exps[b].chi > 0:
                self._live_exps[b] = apply_pauli(self._live_exps[b], ax)

    def apply_pauli(self, pauli: Literal["X", "Y", "Z"], mask: NDArray[np.bool_], p: float = 1.0) -> None:
        if p <= 0.0:
            return
        eff = mask if self._alive is None else (mask & self._alive[None, :])
        if p < 1.0:
            cnt = int(np.count_nonzero(eff))
            if cnt == 0:
                return
            sel = eff
            eff = np.zeros(sel.shape, dtype=np.bool_)
            eff[sel] = self.np_rng.random(cnt) < p
        self._apply_pauli_mask(pauli, eff)

    def _apply_depolarize_half_mask(self, mask: NDArray[np.bool_]) -> None:
        """Apply independent 50% X and 50% Z depolarization (same draws as two `apply_pauli` calls), counting Y once."""
        if self._branch_batch is None:
            self.apply_pauli("X", mask, 0.5)
            self.apply_pauli("Z", mask, 0.5)
            return
        eff = mask if self._alive is None else (mask & self._alive[None, :])
        cnt = int(np.count_nonzero(eff))
        if cnt == 0:
            return
        xm = np.zeros(eff.shape, dtype=np.bool_)
        xm[eff] = self.np_rng.random(cnt) < 0.5
        zm = np.zeros(eff.shape, dtype=np.bool_)
        zm[eff] = self.np_rng.random(cnt) < 0.5
        self._branch_batch.apply_pauli_masks_xz(xm, zm, is_fault=True)

    def _apply_factor_list(self, s: int, fac: CompiledCliffordFactorList, *, inverse: bool = False) -> None:
        self._live_exps[s] = apply_clifford_factors(
            self._live_exps[s], fac, inverse=inverse, check_unitary=True, atol=self.atol
        )

    def _apply_factor_lists(
        self, lists: Sequence[CompiledCliffordFactorList], which: NDArray[np.int32], inverse: bool
    ) -> None:
        """Factor list `lists[which[s]]` on every shot with `which[s] >= 0`, in shot order.

        One engine command when the shots live in the engine, else the per-shot loop.
        """
        if isinstance(self._live_exps, LiveExpansions):
            self._live_exps.inject_factor_lists(lists, which, inverse)
            return
        for s in np.flatnonzero(which >= 0):
            self._apply_factor_list(int(s), lists[int(which[s])], inverse=inverse)

    def _forced_fault_branch(self, s: int, slot_idx: int) -> int | None:
        if self._norm_reals is None or slot_idx < 0:
            return None
        f_map = self._norm_reals[s].get("faults")
        return f_map.get(slot_idx) if f_map is not None else None

    def _fire_fault_channel_live(self, slot_idx: int, ch: CliffordFaultChannel) -> None:
        if self._branch_batch is not None:
            probs = [b.prob for b in ch.branches]
            choices = _categorical_batch(probs, self.np_rng, self.batch_size)
            if self._alive is not None:
                choices = np.where(self._alive, choices, 0)
            if self._branch_batch.trace is not None:
                self._branch_batch.trace.record_fault(slot_idx, choices)
            which = choices - 1
            for b_idx, branch in enumerate(ch.branches):
                mask_b = which == b_idx
                if np.any(mask_b):
                    self._branch_batch.apply_clifford_fault(branch.gate_name, branch.targets, mask_b)
            return
        self._flush_magic()
        probs = [b.prob for b in ch.branches]
        facs = [self._compile_factors(b.gate_name, b.targets) for b in ch.branches]
        engine = isinstance(self._live_exps, LiveExpansions)
        forced_any = any(
            self._forced_fault_branch(s, slot_idx) is not None for s in range(self.batch_size)
        )
        if engine and self._shot_np_rngs is None and not forced_any:
            which = _categorical_batch(probs, self.np_rng, self.batch_size) - 1
            if self._alive is not None:
                which = np.where(self._alive, which, _I32_M1)
        else:
            which = np.full(self.batch_size, -1, dtype=np.int32)
            for s in range(self.batch_size):
                forced = self._forced_fault_branch(s, slot_idx)
                rng_s = self._shot_np_rngs[s] if self._shot_np_rngs is not None else self.np_rng
                c = sample_categorical_branch(probs, rng_s) if forced is None else forced
                if self._alive is not None and not self._alive[s]:
                    continue
                if c > 0 and engine:
                    which[s] = c - 1  # all draws first, then one engine command
                elif c > 0:
                    self._apply_factor_list(s, facs[c - 1])
        if engine:
            try:
                self._apply_factor_lists(facs, which, False)
            except Exception:
                store = self._live_exps
                if isinstance(store, LiveExpansions) and store.failed_shot is not None:
                    self._undo_excess_fault_draws(slot_idx, store.failed_shot)  # list store drew
                raise  # for shots 0..failed_shot only

    def _undo_excess_fault_draws(self, slot_idx: int, failed_shot: int) -> None:
        """Rewind the branch draws made for the shots after `failed_shot` (one `random()` each).

        The engine path draws for every shot before its single command, the list store draws and
        applies shot by shot, so after a caught failure the streams would differ. A `random()`
        consumes exactly one 64-bit output, and PCG64's `advance` is exact except that it clears
        the buffered 32-bit word, which `random()` never touches: that word is put back.
        """
        counts: dict[int, list[Any]] = {}
        for s in range(failed_shot + 1, self.batch_size):
            if self._forced_fault_branch(s, slot_idx) is None:
                rng = self._shot_np_rngs[s] if self._shot_np_rngs is not None else self.np_rng
                counts.setdefault(id(rng), [rng, 0])[1] += 1
        for rng, n in counts.values():
            bg = rng.bit_generator
            buffered = bg.state
            bg.advance(2**128 - n)
            state = bg.state
            state["has_uint32"], state["uinteger"] = buffered["has_uint32"], buffered["uinteger"]
            bg.state = state

    def _next_step_meta(self, op: stim.CircuitInstruction) -> None:
        pass

    def do_copies_on_fused_step(
        self, op: stim.CircuitInstruction, copies: list[stim.CircuitInstruction],
        do_copy: Callable[[stim.CircuitInstruction], None],
    ) -> None:
        for sub_op in copies:
            do_copy(sub_op)

    def record_direct_measurements(self, outcomes_per_target: NDArray[np.bool_]) -> None:
        self._cached_m2d = None
        for row in np.asarray(outcomes_per_target, dtype=np.bool_):
            col = row.copy()
            if self._alive is not None:
                col &= self._alive
            self._measurement_columns.append(col)

    def _on_shots_parked(self, newly: NDArray[np.bool_]) -> None:
        if self._branch_batch is not None:
            return
        if self._pending_magic:
            self._flush_magic()
        empty = ShotExpansion.from_components((), n_qubits=self._eff_nq, merge=False, atol=self.atol)
        store = self._live_exps
        for s in np.flatnonzero(newly).tolist():
            store[s] = empty

    def _on_detector_instruction(self, op: stim.CircuitInstruction) -> None:
        d = self._det_cursor
        self._det_cursor = d + 1
        pmask = self._postselected_det_mask
        alive = self._alive
        if (
            pmask is None
            or alive is None
            or d >= pmask.shape[0]
            or not pmask[d]
            or not bool(alive.any())
        ):
            return
        ref = self._early_stop_ref
        assert ref is not None and self._park_det_idx is not None
        cols = self._measurement_columns
        n_cols = len(cols)
        fired = np.zeros(self.batch_size, dtype=np.bool_)
        for t in op.targets_copy():
            if t.is_measurement_record_target:
                idx = n_cols + t.value
                if ref.ndim == 1:
                    fired ^= (~cols[idx]) if ref[idx] else cols[idx]
                else:
                    fired ^= cols[idx] ^ ref[:, idx]
        newly = fired & alive
        if bool(newly.any()):
            alive[newly] = False
            self._any_parked = True
            if self._branch_batch is not None:
                self._branch_batch.alive = alive
            self._park_det_idx[newly] = d
            self._on_shots_parked(newly)

    def _do(self, obj: stim.Circuit | stim.CircuitInstruction | stim.CircuitRepeatBlock) -> None:
        for op in unroll_circuit(obj):
            if self._used_interactively:
                check_replay(
                    op, self._unrolled_ops, self._circuit_time, "MagicsideSimulator",
                    num_qubits=self.num_qubits,
                    allow_tag=lambda tag: tag in _MAGIC_TAGS or tag.startswith("CLIFFORD_FAULT"),
                )
            self._do_instruction(op)

    def _do_instruction(self, op: stim.CircuitInstruction) -> None:
        self._current_op = op
        self._cols_at_op_start = len(self._measurement_columns)
        t, n = self._circuit_time, len(self._unrolled_ops)
        if (t < n or (t == 0 and n == 0)) and t in self._prog_faults:
            for slot_idx, ch in self._prog_faults[t]:
                self._fire_fault_channel_live(slot_idx, ch)
        if op.tag.startswith("CLIFFORD_FAULT"):
            if getattr(self._compiled_op_handler, "_fast_1q", False) and (
                self.get_current_circuit_time()
                >= getattr(self._compiled_op_handler, "_compiled_len", 0)
            ):
                raise ValueError(
                    "Late CLIFFORD_FAULT instructions after the compiled circuit are unsupported "
                    "while single-qubit fast-leakage acceleration is active."
                )
            for slot_idx, ch in (self._inline_faults.get(t, ()) if t < n else ((-1, c) for c in parse_clifford_fault_instruction(op, t))):
                self._fire_fault_channel_live(slot_idx, ch)
        elif apply_coords_op(op, self.qubit_coords, self.qubit_tags, self.coords_shifts):
            pass
        elif op.tag == "" and op.name == "DETECTOR" and self._postselected_det_mask is not None:
            self._on_detector_instruction(op)
        else:
            self._compiled_op_handler.handle_op(op=op, sss=self)
        self._cols_at_op_start = len(self._measurement_columns)
        self._circuit_time += 1
        if t + 1 == n and n in self._prog_faults:
            for slot_idx, ch in self._prog_faults[n]:
                self._fire_fault_channel_live(slot_idx, ch)

    def _emit_magic_op(
        self, op: stim.CircuitInstruction, qs: Sequence[int] | None = None
    ) -> None:
        resolved = _validate_magic_op_cached(op) if qs is None else tuple(int(q) for q in qs)
        if self._branch_batch is not None:
            self._branch_batch.apply_magic(op.tag, resolved, mask=None)
            return
        info = self._memo_tab()
        if info is None:
            emit_magic_terms(op.tag, resolved, self._live_ref_tab, self._pending_magic)
            return
        memo, tab, sid = info
        key = ("magic", sid, op.tag, resolved)
        hit = memo.get(key)
        if hit is not None:
            if _REF_MEMO_VERIFY:
                chk: list[MagicTermRecord] = []
                emit_magic_terms(op.tag, resolved, tab, chk)
                assert _memo_val_equal(tuple(chk), hit), "E1 magic emit mismatch"
            self._pending_magic.extend(hit)
            return
        n0 = len(self._pending_magic)
        emit_magic_terms(op.tag, resolved, tab, self._pending_magic)
        delta = tuple(self._pending_magic[n0:])
        memo.put(key, delta, _value_nbytes(delta) + _MEMO_ENTRY_OVERHEAD)

    emit_magic_op = _emit_magic_op

    def do_conditional_magic(
        self, op: stim.CircuitInstruction, qs: Sequence[int], condition_met_mask: NDArray[np.bool_]
    ) -> None:
        """Apply each gate group of magic `op` only in the shots where its mask row is True.

        `condition_met_mask` has shape (groups, batch_size), as for `do_conditional_clifford`. A
        group is a triple for `I[CCZ]` and a single qubit for `I[T]` / `I[T_DAG]`.
        """
        if self._branch_batch is not None:
            self._branch_batch.apply_magic(op.tag, qs, mask=condition_met_mask)
            return
        arity = 3 if op.tag == "CCZ" else 1
        alive = self._alive
        n_alive = self.batch_size if alive is None else int(np.count_nonzero(alive))
        if n_alive == 0:
            return
        for g_idx, off in enumerate(range(0, len(qs), arity)):
            grp, mask_g = qs[off : off + arity], condition_met_mask[g_idx]
            eff_g = mask_g if alive is None else (mask_g & alive)
            n_act = int(np.count_nonzero(eff_g))
            if n_act == 0:
                continue
            if n_act == n_alive:
                self._emit_magic_op(op, grp)
                continue
            # A block is applied to every shot with chi > 0, so the skipping shots are taken out of
            # the store while this group's block runs and put back unchanged.
            self._flush_magic()
            store = self._live_exps
            skip_mask = (~eff_g) if alive is None else ((~eff_g) & alive)
            saved = [(int(s), store[int(s)]) for s in np.flatnonzero(skip_mask)]
            try:
                for s, _ in saved:
                    store[s] = ShotExpansion.from_components(
                        (), n_qubits=self._eff_nq, merge=False, atol=self.atol
                    )
                self._emit_magic_op(op, grp)
                self._flush_magic()
            finally:
                for s, exp in saved:
                    store[s] = exp

    def _do_bare_instruction(self, op: stim.Circuit | stim.CircuitInstruction) -> None:
        if isinstance(op, stim.Circuit):
            for sub in op:
                self._do_bare_instruction(sub)  # type: ignore[arg-type]
            return
        name, tag = op.name, op.tag
        if tag in _MAGIC_TAGS:
            self._emit_magic_op(op)
            return
        if tag != "":
            raise ValueError(f"Unrecognized instruction tag {tag!r} on {op!r}")
        if name in ("DETECTOR", "OBSERVABLE_INCLUDE", "TICK", "BARRIER"):
            return
        if name == "MPAD":
            raw = op.targets_copy()
            for gt in raw:
                col = np.full(self.batch_size, bool(gt.value) ^ bool(gt.is_inverted_result_target), dtype=np.bool_)
                if self._alive is not None:
                    col &= self._alive
                self._measurement_columns.append(col)
            args = op.gate_args_copy()
            if raw and args and args[0] > 0.0:
                self._apply_meas_flip_noise(float(args[0]), len(raw))
            if self._branch_batch is not None and self._branch_batch.trace is not None:
                self._branch_batch.trace.advance_meas_cursor(len(raw))
            return
        if name in ("HERALDED_ERASE", "HERALDED_PAULI_CHANNEL_1"):
            self._do_heralded_noise(op)
            return
        cname = canonical_gate_data(name).name
        gd = stim.gate_data(cname)
        if gd.is_noisy_gate and not gd.produces_measurements and not gd.is_reset:
            self.do_conditional_pauli_noise(op, condition_met_mask=None)
        elif gd.is_unitary:
            self.do_conditional_clifford(op, condition_met_mask=None)
        elif gd.produces_measurements or gd.is_reset:
            self._do_live_meas_or_reset(op, cname, gd)
        else:
            raise ValueError(f"Unsupported instruction {op!r}")

    def _do_heralded_noise(self, op: stim.CircuitInstruction) -> None:
        raw = op.targets_copy()
        if not raw:
            return
        self._flush_magic()
        qs = [int(t.qubit_value) for t in raw]
        xm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
        zm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
        if self._tab_rngs is not None:
            assert self._tab_rngs_x is not None
            _, _, cols = exec_sync_heralded_noise(
                self._tab_rngs, self._tab_rngs_x, op, set(qs), len(qs), xm, zm
            )
            self._measurement_columns.extend(cols)
        elif op.name == "HERALDED_ERASE":
            pe = float(op.gate_args_copy()[0]) if op.gate_args_copy() else 0.0
            trace = None if self._branch_batch is None else self._branch_batch.trace
            for q in qs:
                hk = self.np_rng.random(self.batch_size) < pe
                pi = self.np_rng.integers(0, 4, size=self.batch_size)
                if self._alive is not None:
                    hk &= self._alive
                xm[q] ^= hk & ((pi == 1) | (pi == 2))
                zm[q] ^= hk & ((pi == 2) | (pi == 3))
                self._measurement_columns.append(hk)
                if trace is not None:
                    trace.record_noise(np.where(hk, pi + 1, 0).astype(np.int32))
                    trace.advance_meas_cursor(1)
        else:
            args = op.gate_args_copy()
            p0, px, py, pz = (float(args[i]) if i < len(args) else 0.0 for i in range(4))
            ci, cx, cy, cz = p0, p0 + px, p0 + px + py, p0 + px + py + pz
            trace = None if self._branch_batch is None else self._branch_batch.trace
            for q in qs:
                r = self.np_rng.random(self.batch_size)
                h_col = r < cz
                hx = (r >= ci) & (r < cy)
                hz = (r >= cx) & (r < cz)
                if self._alive is not None:
                    h_col &= self._alive
                    hx &= self._alive
                    hz &= self._alive
                xm[q] ^= hx
                zm[q] ^= hz
                self._measurement_columns.append(h_col)
                if trace is not None:
                    ch = np.zeros(self.batch_size, dtype=np.int32)
                    ch[r < ci] = 1
                    ch[(r >= ci) & (r < cx)] = 2
                    ch[(r >= cx) & (r < cy)] = 3
                    ch[(r >= cy) & (r < cz)] = 4
                    if self._alive is not None:
                        ch[~self._alive] = 0
                    trace.record_noise(ch)
                    trace.advance_meas_cursor(1)
        self._apply_pauli_masks_xz(xm, zm)

    def _apply_meas_flip_noise(self, p_err: float, num_m: int) -> None:
        if p_err <= 0.0 or num_m <= 0:
            return
        if self._tab_rngs is not None:
            assert self._tab_rngs_x is not None
            apply_sync_meas_flips(self._tab_rngs, self._tab_rngs_x, self._measurement_columns, p_err, num_m)
        else:
            flips = self.np_rng.random((num_m, self.batch_size)) < p_err
            if self._alive is not None:
                flips &= self._alive[None, :]
            for k in range(num_m):
                self._measurement_columns[-num_m + k] ^= flips[k]

    def _obs_p1(self, exp: ShotExpansion, obs: CompiledPauliAxis) -> float:
        if exp.chi == 0:
            return 0.0
        if not words_any_nonzero(obs.a_words) and exp.d == 0 and exp.chi == 1:
            return float(((obs.kappa >> 1) ^ word_dot_parity(obs.b_words, exp.h_words[0])) & 1)
        z_in = exp.norm_sq()
        if z_in <= 0.0:
            return 0.0
        if words_any_nonzero(obs.a_words):
            ep = unit_bit_words(first_set_bit_in_words(obs.a_words), exp.n_words)
            work = apply_quarter_turn(exp, obs.a_words, np.ascontiguousarray(obs.b_words ^ ep), (obs.kappa + 1) & 3, sign=1, check_unitary=True, atol=self.atol)
            bd, sg = ep, 0
        else:
            work, bd, sg = exp, obs.b_words, (obs.kappa >> 1) & 1
        _, z1_r = project_diagonal(work, bd, sg, 1)
        return min(1.0, max(0.0, float(z1_r) / z_in))

    def _sample_sync_born_bit(self, b: int, p1: float) -> int:
        return (
            int(self._draw_tab_rng_bit(b))
            if abs(p1 - 0.5) <= 1e-12
            else int(self._shot_np_rngs[b].random() < p1)  # type: ignore[index]
        )

    def _bitgen_addrs(self) -> tuple[int, int]:
        bg, c = self.np_rng.bit_generator, self._bitgen_cache
        if c is not None and c[0] is bg:
            return c[1], c[2]
        fn = ctypes.cast(bg.ctypes.next_double, ctypes.c_void_p).value
        assert fn is not None
        self._bitgen_cache = (bg, fn, int(bg.ctypes.state_address))
        return fn, self._bitgen_cache[2]

    def _project_substep_engine(
        self, store: LiveExpansions, rec: MeasurementRecord | ResetRecord,
        lock_u: NDArray[np.float64] | None = None, negate_cmp: bool = False,
    ) -> NDArray[np.bool_]:
        """Engine measurement substep: single-call batch path or general two-call path."""
        obs = store._owned_axis(rec.obs_axis)
        reset = (
            (store._owned_axis(rec.reset_kick_axis), rec.reset_flip_ref)
            if isinstance(rec, ResetRecord) else None
        )
        if (
            lock_u is None
            and self._use_fast_glue and self._tab_rngs is None
            and type(self.np_rng) is np.random.Generator
            and type(self.np_rng.bit_generator) in _STD_BITGENS
            and born_outcomes is _ORIG_BORN and MagicBatchEngine.measure_split is _ORIG_SPLIT
            and MagicBatchEngine.measure_finish is _ORIG_FINISH
            and "measure_split" not in store.__dict__ and "measure_finish" not in store.__dict__
        ):
            rc, bits, aux = store.measure_step(
                obs, rec.rot_axis is not None, reset, *self._bitgen_addrs(),
                self._log_branch_masses,
            )
            if rc == 0:
                return bits
            if rc == 1:
                raise_split_failure(aux, self._eff_nq, self.atol)
            if rc == 2:
                born_outcomes(aux, self.atol, self.np_rng, None)
                raise RuntimeError("mbe_measure_step mass check rejected")
            raise_factor_failure(aux, self._eff_nq, self.atol)
        res = store.measure_split(obs, rec.rot_axis is not None, reset)
        m_shots = np.zeros(self.batch_size, dtype=np.bool_)
        self._log_branch_masses[res.cls == CLS_DEAD] = -math.inf
        triv = res.cls == CLS_TRIVIAL
        m_shots[triv] = res.bit[triv].astype(np.bool_)
        raise_split_failure(res, self._eff_nq, self.atol)
        if res.n_active == 0:
            return m_shots
        idx = np.flatnonzero(res.cls == CLS_ACTIVE)
        shots = idx.tolist()
        sampler = (
            None
            if self._tab_rngs is None or lock_u is not None
            else lambda i, p1: (
                0 if p1 <= K1_CANCEL_REL_TOL
                else 1 if p1 >= 1.0 - K1_CANCEL_REL_TOL
                else self._sample_sync_born_bit(shots[i], p1)
            )
        )
        if lock_u is not None:
            out, z0, z1, chosen = born_outcomes(
                res, self.atol, self.np_rng, None, uniforms=lock_u, negate_cmp=negate_cmp
            )
        else:
            out, z0, z1, chosen = born_outcomes(res, self.atol, self.np_rng, sampler)
        fin = store.measure_finish(out, chosen, res)
        if fin.failure is not None and fin.phase == 1:  # nothing was committed or counted
            raise_factor_failure(fin.failure, self._eff_nq, self.atol)
        self._log_branch_masses[idx] += _log0(np.where(out, z1, z0) / (z0 + z1))
        m_shots[idx] = out
        if fin.failure is not None:  # a failing reset kick: the shots before it are committed
            raise_factor_failure(fin.failure, self._eff_nq, self.atol)
        return m_shots

    def _project_substep_batch(
        self, rec: MeasurementRecord | ResetRecord, *, negate_cmp: bool = False
    ) -> NDArray[np.bool_]:
        store = self._live_exps
        lock_u = self.np_rng.random(self.batch_size) if self._lockstep else None
        axes = [rec.obs_axis] + ([rec.reset_kick_axis] if isinstance(rec, ResetRecord) else [])
        if isinstance(store, LiveExpansions) and all(store.axis_is_encodable(a) for a in axes):
            return self._project_substep_engine(store, rec, lock_u, negate_cmp)
        m_shots = np.zeros(self.batch_size, dtype=np.bool_)
        obs = rec.obs_axis
        idx: list[int] = []
        for b in range(self.batch_size):
            exp = self._live_exps[b]
            if exp.chi == 0:
                self._log_branch_masses[b] = -math.inf
                continue
            if rec.rot_axis is None and exp.d == 0 and exp.chi == 1:
                bit = ((obs.kappa >> 1) ^ word_dot_parity(obs.b_words, exp.h_words[0])) & 1
                m_shots[b] = bool(bit)
                if isinstance(rec, ResetRecord) and (bool(bit) != rec.reset_flip_ref):
                    self._live_exps[b] = apply_pauli(exp, rec.reset_kick_axis)
                continue
            idx.append(b)
        if not idx:
            return m_shots
        if lock_u is not None:
            sampler = (
                (lambda i, p1: (
                    0 if p1 <= K1_CANCEL_REL_TOL
                    else 1 if p1 >= 1.0 - K1_CANCEL_REL_TOL
                    else int(lock_u[idx[i]] >= 1.0 - p1)
                ))
                if negate_cmp
                else (lambda i, p1: (
                    0 if p1 <= K1_CANCEL_REL_TOL
                    else 1 if p1 >= 1.0 - K1_CANCEL_REL_TOL
                    else int(lock_u[idx[i]] < p1)
                ))
            )
        else:
            sampler = (
                None
                if self._tab_rngs is None
                else lambda i, p1: (
                    0 if p1 <= K1_CANCEL_REL_TOL
                    else 1 if p1 >= 1.0 - K1_CANCEL_REL_TOL
                    else self._sample_sync_born_bit(idx[i], p1)
                )
            )
        out, z0, z1, posts = measure_expansions_batch(
            [self._live_exps[b] for b in idx], obs, rng=self.np_rng, sample_outcome=sampler,
            keep_rotated_frame=(rec.rot_axis is not None), atol=self.atol,
        )
        self._log_branch_masses[idx] += _log0(np.where(out, z1, z0) / (z0 + z1))
        m_shots[idx] = out
        for b, post, outcome in zip(idx, posts, out.tolist()):
            if isinstance(rec, ResetRecord) and (outcome != rec.reset_flip_ref):
                post = apply_pauli(post, rec.reset_kick_axis)
            self._live_exps[b] = post
        return m_shots

    def _do_live_meas_or_reset(self, op: stim.CircuitInstruction, cname: str, gd: stim.GateData) -> None:
        if self._pending_magic:
            self._flush_magic()
        is_reset = gd.is_reset
        produces_meas = gd.produces_measurements
        p_err, specs = _parse_meas_reset_op(
            op, cname, is_reset, produces_meas, self._live_ref_tab.num_qubits if cname == "MPP" else 0
        )
        seen: set[int] = set()
        seg_len = 0
        is_multi_m = produces_meas and cname in ("MPP", "MXX", "MYY", "MZZ")
        for supp, payload, inv, neg in specs:
            if is_multi_m and seg_len > 0 and (not supp or bool(seen & supp)):
                # Flush the previous segment's readout flips before projecting this product (Stim's draw order).
                if p_err > 0.0:
                    self._apply_meas_flip_noise(p_err, seg_len)
                seg_len = 0
                seen.clear()
            if self._branch_batch is not None:
                trace = self._branch_batch.trace
                m_idx = (
                    trace.meas_cursor if (trace is not None and produces_meas) else None
                )
                if is_reset:
                    m_shots = self._branch_batch.measure_or_reset(
                        (),
                        self.np_rng,
                        is_reset=True,
                        reset_qubit=payload[0],
                        reset_basis=payload[1],
                        meas_index=m_idx,
                    )
                else:
                    m_shots = self._branch_batch.measure_or_reset(
                        payload, self.np_rng, is_reset=False, negate=neg, meas_index=m_idx
                    )
                if produces_meas and trace is not None:
                    trace.advance_meas_cursor(1)
                rep_inv = inv
            else:
                rep_inv = inv ^ neg
                rec: MeasurementRecord | ResetRecord = (
                    self._compile_reset_ref(
                        payload[0], payload[1], meas_index=0 if produces_meas else None,
                        invert_result=rep_inv, flip_prob=0.0,
                    )
                    if is_reset else
                    self._compile_meas_ref(payload, invert_result=rep_inv, flip_prob=0.0, meas_index=0)
                )
                m_shots = self._project_substep_batch(rec, negate_cmp=(neg and not is_reset))
            if produces_meas:
                col_m = ~m_shots if rep_inv else m_shots.copy()
                if self._alive is not None:
                    col_m &= self._alive
                self._measurement_columns.append(col_m)
                if cname == "MPP" and not supp:
                    if p_err > 0.0:
                        self._apply_meas_flip_noise(p_err, 1)
                else:
                    seg_len += 1
                    seen |= supp
        if seg_len > 0 and p_err > 0.0:
            self._apply_meas_flip_noise(p_err, seg_len)

    def _read_classical_cond(self, tgt: stim.GateTarget) -> NDArray[np.bool_]:
        if tgt.is_measurement_record_target:
            idx = len(self._measurement_columns) + tgt.value
            if idx < 0 or idx >= len(self._measurement_columns):
                raise ValueError(f"Feedback rec[{tgt.value}] out of range")
            return self._measurement_columns[idx]
        if tgt.is_sweep_bit_target:
            idx = tgt.value
            return self._sweep_mat[:, idx] if (self._sweep_mat is not None and 0 <= idx < self._sweep_mat.shape[1]) else np.zeros(self.batch_size, dtype=np.bool_)
        raise ValueError(f"Unsupported classical target {tgt!r}")

    def do_conditional_clifford(self, op: stim.CircuitInstruction, condition_met_mask: NDArray[np.bool_] | None = None, *, condition_group_fn: Callable[[int], NDArray[np.bool_]] | None = None) -> None:
        name = canonical_gate_data(op.name).name
        if name in ("I", "II"):
            if condition_group_fn is not None:
                arity = 1 if name == "I" else 2
                for g_idx in range(sum(t.qubit_value is not None for t in op.targets_copy()) // arity):
                    condition_group_fn(g_idx)
            return
        mask_at = lambda i: condition_group_fn(i) if condition_group_fn is not None else (condition_met_mask[i] if condition_met_mask is not None else None)
        if name in ("SPP", "SPP_DAG"):
            dag = name == "SPP_DAG"
            if self._branch_batch is not None:
                for g_idx, (grp, inv) in enumerate(split_pauli_product_targets(op)):
                    self._branch_batch.apply_spp_group(grp, inv, dag, mask_at(g_idx))
                return
            for g_idx, (grp, inv) in enumerate(split_pauli_product_targets(op)):
                self._apply_conditional_ref_step(
                    mask_at(g_idx),
                    lambda g=grp, iv=inv: self._do_spp_ref(g, iv, dag),
                    lambda g=grp, iv=inv: CompiledCliffordFactorList(
                        7 if dag else 1, None, (self._compile_axis(g, negate=iv ^ (not dag)),)
                    ),
                )
            return
        parsed = _parse_plain_unitary_op(op, name)
        if parsed is not None:
            canon, _arity, grps = parsed
            if self._branch_batch is not None and condition_group_fn is None:
                self._branch_batch.apply_unitary_groups(canon, grps, condition_met_mask)
                return
            for g_idx, grp in enumerate(grps):
                self._apply_unitary_group(canon, grp, mask_at(g_idx))
            return
        canon, arity = canonical_clifford_gate_name_and_arity(name)
        raw = op.targets_copy()
        fb_axes = FEEDBACK_2Q_GATES.get(canon)
        for p_idx, (a, b_t) in enumerate(zip(raw[::2], raw[1::2])):
            mask_g = mask_at(p_idx)
            if a.qubit_value is not None and b_t.qubit_value is not None:
                self._apply_unitary_group(canon, (int(a.qubit_value), int(b_t.qubit_value)), mask_g)
                continue
            if fb_axes is None or (a.qubit_value is None and b_t.qubit_value is None):
                raise ValueError(f"Unsupported feedback pair {(a, b_t)} in {op!r}")
            cl_t, q_t, pch = (a, int(b_t.qubit_value), fb_axes[1]) if (a.qubit_value is None and fb_axes[0] == "Z") else ((b_t, int(a.qubit_value), fb_axes[0]) if (b_t.qubit_value is None and fb_axes[1] == "Z") else (None, -1, ""))
            if cl_t is None:
                raise ValueError(f"Invalid feedback control basis in {op!r}")
            self._flush_magic()
            cond = self._read_classical_cond(cl_t)
            if mask_g is not None:
                cond = cond & mask_g
            if self._alive is not None:
                cond = cond & self._alive
            if np.any(cond):
                if self._branch_batch is not None:
                    self._branch_batch.apply_pauli_sparse(
                        shots=np.flatnonzero(cond),
                        x_qubits=q_t if pch != "Z" else None,
                        z_qubits=q_t if pch != "X" else None,
                        fault_count=0,
                    )
                else:
                    self._apply_axis_to_shots(self._compile_axis([(q_t, pch)]), cond)

    def _apply_unitary_group(
        self, canon: str, grp: tuple[int, ...], mask_g: NDArray[np.bool_] | None
    ) -> None:
        if self._branch_batch is not None:
            self._branch_batch.apply_unitary_group(canon, grp, mask_g)
            return
        self._apply_conditional_ref_step(
            mask_g,
            lambda: self._do_unitary_ref(canon, grp),
            lambda: self._compile_factors(canon, grp),
        )

    def _apply_conditional_ref_step(
        self, mask_g: NDArray[np.bool_] | None, advance_ref: Callable[[], None],
        compile_fac: Callable[[], CompiledCliffordFactorList],
    ) -> None:
        if mask_g is None:
            advance_ref()
            return
        alive = self._alive
        if alive is not None:
            act_alive = mask_g & alive
            skip_alive = (~mask_g) & alive
            n_act = int(np.count_nonzero(act_alive))
            n_skip = int(np.count_nonzero(skip_alive))
            if n_skip == 0:
                advance_ref()
                return
            if n_act == 0:
                return
            self._flush_magic()
            fac = compile_fac()
            if n_act <= n_skip:
                self._apply_factor_lists([fac], np.where(act_alive, _I32_0, _I32_M1), False)
            else:
                advance_ref()
                self._apply_factor_lists([fac], np.where(skip_alive, _I32_0, _I32_M1), True)
            return
        n_act = int(np.count_nonzero(mask_g))
        if n_act == mask_g.size:
            advance_ref()
            return
        if n_act == 0:
            return
        self._flush_magic()
        fac = compile_fac()
        if 2 * n_act <= self.batch_size:
            self._apply_factor_lists([fac], np.where(mask_g, _I32_0, _I32_M1), False)
        else:
            advance_ref()
            self._apply_factor_lists([fac], np.where(mask_g, _I32_M1, _I32_0), True)

    def _do_correlated_pauli_noise(
        self, cname: str, op: stim.CircuitInstruction, args: list[float],
        condition_met_mask: NDArray[np.bool_] | None,
    ) -> None:
        p_c, raw_t = float(args[0]) if args else 0.0, op.targets_copy()
        bb = self._branch_batch
        if self._use_sparse_noise():
            trace = None if bb is None else bb.trace
            if p_c <= 0.0:
                if cname != "ELSE_CORRELATED_ERROR":
                    self._corr_occurred.fill(False)
                if trace is not None:
                    trace.record_noise_zeros(1)
                return
            hit_shots = sample_sparse_positions(self.np_rng, self.batch_size, p_c)
            if cname != "ELSE_CORRELATED_ERROR":
                self._corr_occurred.fill(False)
                if hit_shots.size:
                    self._corr_occurred[hit_shots] = True
                occ_shots = hit_shots
            elif hit_shots.size:
                occ_shots = hit_shots[~self._corr_occurred[hit_shots]]
                if occ_shots.size:
                    self._corr_occurred[occ_shots] = True
            else:
                occ_shots = hit_shots
            if self._alive is not None and occ_shots.size:
                occ_shots = occ_shots[self._alive[occ_shots]]
            if trace is not None:
                ch = np.zeros(self.batch_size, dtype=np.int32)
                if occ_shots.size:
                    ch[occ_shots] = 1
                trace.record_noise(ch)
            if occ_shots.size == 0:
                return
            if bb is not None and condition_met_mask is None:
                x_set: set[int] = set()
                z_set: set[int] = set()
                for gt in raw_t:
                    if gt.qubit_value is None:
                        continue
                    q = int(gt.qubit_value)
                    if gt.is_x_target or gt.is_y_target:
                        x_set.symmetric_difference_update((q,))
                    if gt.is_z_target or gt.is_y_target:
                        z_set.symmetric_difference_update((q,))
                all_q = x_set | z_set
                if all_q and all(q < bb.n_qubits for q in all_q):
                    px = np.zeros(bb.nw, dtype=np.uint64)
                    pz = np.zeros(bb.nw, dtype=np.uint64)
                    bb._sync_U()
                    U = bb.U
                    for q in x_set:
                        px ^= U.x2x[q]
                        pz ^= U.x2z[q]
                    for q in z_set:
                        px ^= U.z2x[q]
                        pz ^= U.z2z[q]
                    bb.apply_pauli_sparse(
                        shots=occ_shots, px=px, pz=pz,
                        fault_count=int(occ_shots.size) * len(all_q),
                    )
                    return
                if not all_q:
                    return
            xm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
            zm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
            for t_idx, gt in enumerate(raw_t):
                if gt.qubit_value is None:
                    continue
                s_sub = (
                    occ_shots if condition_met_mask is None
                    else occ_shots[condition_met_mask[t_idx, occ_shots]]
                )
                if s_sub.size == 0:
                    continue
                q = int(gt.qubit_value)
                if gt.is_x_target or gt.is_y_target:
                    xm[q, s_sub] ^= True
                if gt.is_z_target or gt.is_y_target:
                    zm[q, s_sub] ^= True
            self._apply_pauli_masks_xz(xm, zm)
            return

        xm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
        zm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
        if self._tab_rngs is not None:
            assert self._tab_rngs_x is not None
            exec_sync_correlated_error(
                self._tab_rngs, self._tab_rngs_x, cname, raw_t, p_c, condition_met_mask, xm, zm
            )
        else:
            if p_c <= 0.0:
                if cname != "ELSE_CORRELATED_ERROR":
                    self._corr_occurred.fill(False)
                return
            u = self.np_rng.random(self.batch_size)
            if cname != "ELSE_CORRELATED_ERROR":
                occ = u < p_c
                self._corr_occurred[:] = occ
            else:
                occ = (~self._corr_occurred) & (u < p_c)
                self._corr_occurred |= occ
            if np.any(occ):
                for t_idx, gt in enumerate(raw_t):
                    if gt.qubit_value is None:
                        continue
                    hit = occ if condition_met_mask is None else (occ & condition_met_mask[t_idx])
                    if gt.is_x_target or gt.is_y_target:
                        xm[int(gt.qubit_value)] ^= hit
                    if gt.is_z_target or gt.is_y_target:
                        zm[int(gt.qubit_value)] ^= hit
        self._apply_pauli_masks_xz(xm, zm)

    def do_conditional_pauli_noise(
        self, op: stim.CircuitInstruction, condition_met_mask: NDArray[np.bool_] | None = None
    ) -> None:
        cname = canonical_gate_data(op.name).name
        if cname in ("I_ERROR", "II_ERROR", "I", "II"):
            return
        args = [float(a) for a in op.gate_args_copy()]
        if cname in ("CORRELATED_ERROR", "E", "ELSE_CORRELATED_ERROR"):
            self._do_correlated_pauli_noise(cname, op, args, condition_met_mask)
            return
        raw = [int(t.qubit_value) for t in op.targets_copy()]
        if not raw:
            return
        arity = 2 if cname in ("DEPOLARIZE2", "PAULI_CHANNEL_2") else 1
        n_grp = len(raw) // arity
        bb = self._branch_batch
        trace = None if bb is None else bb.trace
        if not any(p > 0.0 for p in args):
            if trace is not None:
                trace.record_noise_zeros(n_grp)
            return
        if self._tab_rngs is not None:
            self._sample_pauli_noise_via_tab_rng(
                cname,
                conditioned_targets_per_shot(raw, arity, self.batch_size, condition_met_mask), args,
            )
            return
        if self._use_sparse_noise():
            B = self.batch_size
            cond_edges: NDArray[np.float64] | None = None
            if cname in ("X_ERROR", "Y_ERROR", "Z_ERROR"):
                p_fire, n_out = args[0], 1
            elif cname == "DEPOLARIZE1":
                p_fire, n_out = args[0], 3
            elif cname == "DEPOLARIZE2":
                p_fire, n_out = args[0], 15
            elif cname == "PAULI_CHANNEL_1":
                p_fire, cond_edges = cond_cdf_for_channel((args[0], args[1], args[2]))
                n_out = 3
            else:
                p_fire, cond_edges = cond_cdf_for_channel(tuple(args[:15]))
                n_out = 15
            pos = sample_sparse_positions(self.np_rng, n_grp * B, p_fire)
            if pos.size == 0:
                if trace is not None:
                    trace.record_noise_zeros(n_grp)
                return
            gs, ss = pos // B, pos % B
            idx_s: NDArray[np.intp] | None = None
            if n_out > 1:
                if cond_edges is None:
                    idx_s = self.np_rng.integers(0, n_out, size=pos.size)
                else:
                    idx_s = np.searchsorted(cond_edges, self.np_rng.random(pos.size), side="right")
                    np.minimum(idx_s, n_out - 1, out=idx_s)
            if self._alive is not None:
                a_keep = self._alive[ss]
                if not bool(a_keep.all()):
                    gs, ss = gs[a_keep], ss[a_keep]
                    if idx_s is not None:
                        idx_s = idx_s[a_keep]
                    if gs.size == 0:
                        if trace is not None:
                            trace.record_noise_zeros(n_grp)
                        return
            if condition_met_mask is not None:
                keep = condition_met_mask[gs, ss]
                if not bool(keep.all()):
                    gs, ss = gs[keep], ss[keep]
                    if idx_s is not None:
                        idx_s = idx_s[keep]
                    if gs.size == 0:
                        if trace is not None:
                            trace.record_noise_zeros(n_grp)
                        return
            if trace is not None:
                ch_mat = np.zeros((n_grp, B), dtype=np.int32)
                ch_mat[gs, ss] = 1 if idx_s is None else (idx_s.astype(np.int32) + 1)
                for g_i in range(n_grp):
                    trace.record_noise(ch_mat[g_i])
            raw_arr = np.asarray(raw, dtype=np.intp)
            if bb is not None:
                if n_out == 1:
                    qs_hit = raw_arr[gs]
                    bb.apply_pauli_sparse(
                        shots=ss,
                        x_qubits=qs_hit if cname != "Z_ERROR" else None,
                        z_qubits=qs_hit if cname != "X_ERROR" else None,
                        fault_count=int(ss.size),
                    )
                elif arity == 1:
                    assert idx_s is not None
                    x_b, z_b = _LUT_1Q_X[idx_s], _LUT_1Q_Z[idx_s]
                    bb.apply_pauli_sparse(
                        x_qubits=raw_arr[gs[x_b]] if bool(x_b.any()) else None,
                        x_shots=ss[x_b] if bool(x_b.any()) else None,
                        z_qubits=raw_arr[gs[z_b]] if bool(z_b.any()) else None,
                        z_shots=ss[z_b] if bool(z_b.any()) else None,
                        fault_count=int(ss.size),
                    )
                else:
                    assert idx_s is not None
                    q0s, q1s = raw_arr[2 * gs], raw_arr[2 * gs + 1]
                    x0, z0, x1, z1 = _LUT_2Q_X0[idx_s], _LUT_2Q_Z0[idx_s], _LUT_2Q_X1[idx_s], _LUT_2Q_Z1[idx_s]
                    bb.apply_pauli_sparse(
                        x_qubits=q0s[x0] if bool(x0.any()) else None,
                        x_shots=ss[x0] if bool(x0.any()) else None,
                        z_qubits=q0s[z0] if bool(z0.any()) else None,
                        z_shots=ss[z0] if bool(z0.any()) else None,
                        fault_count=int(np.count_nonzero(x0 | z0)),
                    )
                    bb.apply_pauli_sparse(
                        x_qubits=q1s[x1] if bool(x1.any()) else None,
                        x_shots=ss[x1] if bool(x1.any()) else None,
                        z_qubits=q1s[z1] if bool(z1.any()) else None,
                        z_shots=ss[z1] if bool(z1.any()) else None,
                        fault_count=int(np.count_nonzero(x1 | z1)),
                    )
                return
            xm = np.zeros((self._eff_nq, B), dtype=np.bool_)
            zm = np.zeros((self._eff_nq, B), dtype=np.bool_)
            if n_out == 1:
                if cname != "Z_ERROR":
                    np.logical_xor.at(xm, (raw_arr[gs], ss), True)
                if cname != "X_ERROR":
                    np.logical_xor.at(zm, (raw_arr[gs], ss), True)
            elif arity == 1:
                assert idx_s is not None
                x_b, z_b = _LUT_1Q_X[idx_s], _LUT_1Q_Z[idx_s]
                if bool(x_b.any()):
                    np.logical_xor.at(xm, (raw_arr[gs[x_b]], ss[x_b]), True)
                if bool(z_b.any()):
                    np.logical_xor.at(zm, (raw_arr[gs[z_b]], ss[z_b]), True)
            else:
                assert idx_s is not None
                q0s, q1s = raw_arr[2 * gs], raw_arr[2 * gs + 1]
                for qs_k, bits_k, dst in (
                    (q0s, _LUT_2Q_X0[idx_s], xm), (q0s, _LUT_2Q_Z0[idx_s], zm),
                    (q1s, _LUT_2Q_X1[idx_s], xm), (q1s, _LUT_2Q_Z1[idx_s], zm),
                ):
                    if bool(bits_k.any()):
                        np.logical_xor.at(dst, (qs_k[bits_k], ss[bits_k]), True)
            self._apply_pauli_masks_xz(xm, zm)
            return

        u = self.np_rng.random((n_grp, self.batch_size))
        if condition_met_mask is not None:
            u = np.where(condition_met_mask, u, 2.0)
        if cname in ("X_ERROR", "Y_ERROR", "Z_ERROR"):
            hit = u < args[0]
            if not np.any(hit):
                return
            xm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
            zm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
            do_x, do_z = cname != "Z_ERROR", cname != "X_ERROR"
            for g_i in np.flatnonzero(np.any(hit, axis=1)):
                q = raw[int(g_i)]
                if do_x:
                    xm[q] ^= hit[g_i]
                if do_z:
                    zm[q] ^= hit[g_i]
        else:
            edges = _pauli_noise_table(cname, tuple(args))
            idx = np.searchsorted(edges, u, side="right")
            hit = idx < edges.size
            if not np.any(hit):
                return
            xm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
            zm = np.zeros((self._eff_nq, self.batch_size), dtype=np.bool_)
            for g_i in np.flatnonzero(np.any(hit, axis=1)):
                gi, row = int(g_i), idx[int(g_i)]
                if arity == 1:
                    q0 = raw[gi]
                    xm[q0], zm[q0] = xm[q0] ^ _LUT_1Q_X[row], zm[q0] ^ _LUT_1Q_Z[row]
                else:
                    q0, q1 = raw[2 * gi], raw[2 * gi + 1]
                    xm[q0], zm[q0] = xm[q0] ^ _LUT_2Q_X0[row], zm[q0] ^ _LUT_2Q_Z0[row]
                    xm[q1], zm[q1] = xm[q1] ^ _LUT_2Q_X1[row], zm[q1] ^ _LUT_2Q_Z1[row]
        self._apply_pauli_masks_xz(xm, zm)

    def _engine_store(
        self, shots: Sequence[int] | NDArray[np.int_], *axes: Any
    ) -> LiveExpansions | None:
        """The engine store when the shots live in it, every listed shot exists and every axis is
        encodable, else None (the reference per-shot code then runs and raises or accepts)."""
        store = self._live_exps
        if not isinstance(store, LiveExpansions):
            return None
        if not all(store.axis_is_encodable(a) for a in axes):
            return None
        return store if len(shots) == 0 or int(shots[-1]) < self.batch_size else None

    @staticmethod
    def _int_array(a: Any) -> bool:
        """A plain ndarray (no subclass, so no hook) of bool / integer kind: what the engine path
        reads up front; anything else takes the reference loop, which reads shot by shot."""
        return type(a) is np.ndarray and a.dtype.kind in "biu"

    def _plain_bits(self, bits: Any) -> bool:
        """A 1-d integer or bool array of one entry per shot: what the engine postselect reads
        (anything else takes the reference loop, which raises or accepts as it always did)."""
        return self._int_array(bits) and bits.shape == (self.batch_size,)

    def _engine_error(self, fail: Any, oom_at: int | None, what: str) -> None:
        """Raise what the per-shot reference raises for an engine failure (or out of memory)."""
        if fail is not None:
            raise_born_failure(fail, self._eff_nq, self.atol)
        if oom_at is not None:
            raise MemoryError(f"{what} ran out of memory at list entry {oom_at}")

    def _postselect_engine(
        self, store: LiveExpansions, obs: CompiledPauliAxis, shots: NDArray[np.intp],
        desired_bits: NDArray[np.uint8],
    ) -> None:
        """`postselect_z_batch`'s loop as one engine command: each committed shot's branch mass
        is updated (scalar `np.log`, as the reference), then the failure, if any, is raised."""
        # `desired_bits` is a plain bool/integer array (`_plain_bits`): the low bit, vectorized
        want = (desired_bits[shots] & desired_bits.dtype.type(1)).astype(np.uint8)
        res = store.postselect(store._owned_axis(obs), shots, want)
        z01 = res.z01.tolist()
        for i in np.flatnonzero(res.done).tolist():
            z0, z1 = z01[i]
            if z0 + z1 > 0.0:
                self._log_branch_masses[int(shots[i])] += _log0((z1 if want[i] else z0) / (z0 + z1))
        fail = res.failure
        self._engine_error(fail, res.oom_at, "mbe_postselect")

    def _unmatched_engine(
        self, store: LiveExpansions, obs: CompiledPauliAxis, kick: CompiledPauliAxis,
        shots: NDArray[np.intp], one_mask: NDArray[np.int64],
        lock_u: NDArray[np.float64] | None = None,
    ) -> None:
        """One qubit of `do_unmatched_noisy_reset_z` in the engine: one peek, the draws (here),
        one apply. The reference peeks, draws and applies shot by shot, so when a shot fails the
        draws made for the shots after it are taken back (the generator is restored and redrawn up
        to the failing shot), and a failing peek applies the shots before it first."""
        o, k = store._owned_axis(obs), store._owned_axis(kick)
        if self._tab_rngs is not None:
            return self._unmatched_sync(store, o, k, shots, one_mask)
        p1, peek_fail = store.peek(o, shots)
        n = len(shots) if peek_fail is None else peek_fail.shot
        p1, lst = p1[:n], shots[:n]
        hi = p1 >= 1.0 - 1e-12
        draw = ~((p1 <= 1e-12) | hi)
        bits = hi.astype(np.uint8)
        state0 = self.np_rng.bit_generator.state
        if lock_u is not None:
            bits[draw] = lock_u[lst[draw]] < p1[draw]
        else:
            bits[draw] = self.np_rng.random(int(draw.sum())) < p1[draw]
        res = store.unmatched_apply(o, k, lst, bits, draw, bits.astype(np.int64) != one_mask[:n])
        failed_at = res.failure.shot if res.failure is not None else res.oom_at
        if failed_at is not None and lock_u is None:  # the reference had drawn only up to the failing shot
            self.np_rng.bit_generator.state = state0
            self.np_rng.random(int(draw[: failed_at + 1].sum()))
        self._engine_error(res.failure, res.oom_at, "mbe_unmatched_apply")
        self._engine_error(peek_fail, None, "mbe_peek")

    def _unmatched_sync(
        self, store: LiveExpansions, o: Any, k: Any,
        shots: NDArray[np.intp], one_mask: NDArray[np.int64],
    ) -> None:
        """Sync mode: every shot has its own streams, so shot by shot as the reference does."""
        for i, b in enumerate(shots.tolist()):
            lst = shots[i : i + 1]
            p1, peek_fail = store.peek(o, lst)
            self._engine_error(peek_fail, None, "mbe_peek")
            pb = float(p1[0])
            pinned = pb <= 1e-12 or pb >= 1.0 - 1e-12
            m_b = int(pb >= 1.0 - 1e-12) if pinned else self._sample_sync_born_bit(b, pb)
            res = store.unmatched_apply(o, k, lst, [m_b], [not pinned], [m_b != int(one_mask[i])])
            self._engine_error(res.failure, res.oom_at, "mbe_unmatched_apply")

    def peek_pauli_born_batch(self, targets: Sequence[int] | NDArray[np.int_], pauli: Literal["X", "Y", "Z"] = "Z") -> NDArray[np.float64]:
        if self._branch_batch is not None:
            return self._branch_batch.peek_pauli_born_batch(targets, pauli)
        self._flush_magic()
        t_list = [int(q) for q in targets]
        out = np.zeros((len(t_list), self.batch_size), dtype=np.float64)
        for row_i, q in enumerate(t_list):
            shared_obs = (
                None if self._shot_tabs is not None else self._compile_axis([(q, pauli)])
            )
            store = None if shared_obs is None else self._engine_store((), shared_obs)
            if store is not None and shared_obs is not None:
                p1, fail = store.peek(
                    store._owned_axis(shared_obs), np.arange(self.batch_size, dtype=np.int32)
                )
                self._engine_error(fail, None, "mbe_peek")
                out[row_i] = p1
                continue
            for b in range(self.batch_size):
                obs = shared_obs if shared_obs is not None else compile_pauli_product(self._shot_tabs[b], [(q, pauli)])  # type: ignore[index]
                out[row_i, b] = self._obs_p1(self._live_exps[b], obs)
        return out

    def peek_pauli_batch(self, targets: Sequence[int] | NDArray[np.int_], pauli: Literal["X", "Y", "Z"] = "Z") -> NDArray[np.int8]:
        p1 = self.peek_pauli_born_batch(targets, pauli)
        res = np.zeros(p1.shape, dtype=np.int8)
        res[p1 <= 1e-12] = 1
        res[p1 >= 1.0 - 1e-12] = -1
        return res

    def postselect_z_batch(self, q: int, flip_mask: NDArray[np.bool_], desired_bits: NDArray[np.uint8], pauli: Literal["X", "Y", "Z"] = "Z") -> None:
        if self._branch_batch is not None:
            self._branch_batch.postselect_pauli_batch(q, flip_mask, desired_bits, pauli)
            return
        shots = np.flatnonzero(flip_mask)
        if len(shots) == 0:
            return
        self._flush_magic()
        obs = self._compile_axis([(int(q), pauli)])
        store = self._engine_store(shots, obs)
        if store is not None and self._plain_bits(desired_bits):
            return self._postselect_engine(store, obs, shots, desired_bits)
        for b_np in shots:
            b = int(b_np)
            if self._live_exps[b].chi == 0:
                continue
            m_res = measure_expansion(self._live_exps[b], obs, requested_bit=int(desired_bits[b]) & 1, renormalize=True, keep_rotated_frame=False, atol=self.atol)
            self._live_exps[b] = m_res.post_state
            zin = m_res.z0 + m_res.z1
            if zin > 0.0:
                self._log_branch_masses[b] += _log0((m_res.z1 if m_res.outcome else m_res.z0) / zin)

    def do_unmatched_noisy_reset_z(self, reset_zero_mask: NDArray[np.bool_], reset_one_mask: NDArray[np.bool_], pauli: Literal["X", "Y", "Z"] = "Z", order: Sequence[int] | None = None) -> None:
        """Noisy reset: Born-sample Z, kick shots off their target; trace-preserving.

        Unlike `postselect_z_batch`, this leaves the branch mass untouched (a reset is a
        channel, not a postselection). A live `R` instruction, by contrast, does scale the mass
        by the probability of its sampled outcome.
        """
        if self._branch_batch is not None:
            self._branch_batch.unmatched_noisy_reset(
                reset_zero_mask, reset_one_mask, self.np_rng, pauli=pauli, order=order
            )
            return
        comb = reset_zero_mask | reset_one_mask
        if self._alive is not None:
            comb = comb & self._alive[None, :]
        if not np.any(comb):
            return
        self._flush_magic()
        qs = list(dict.fromkeys(order)) if order is not None else [int(x) for x in np.flatnonzero(np.any(comb, axis=1))]
        kick_p: Literal["X", "Z"] = "Z" if pauli == "X" else "X"
        for q in qs:
            shots = np.flatnonzero(comb[q])
            if len(shots) == 0:
                continue
            lock_u = self.np_rng.random(self.batch_size) if self._lockstep else None
            obs = self._compile_axis([(int(q), pauli)])
            kick = self._compile_axis([(int(q), kick_p)])
            store = self._engine_store(shots, obs, kick)
            # A broadcast mask, or one that is not 2-D, is read shot by shot by the reference.
            if store is not None and self._int_array(reset_one_mask) and (
                reset_one_mask.shape == comb.shape and comb.ndim == 2
            ):
                one = np.asarray(reset_one_mask[q, shots]).astype(np.int64)
                self._unmatched_engine(store, obs, kick, shots, one, lock_u)
                continue
            for b_np in shots:
                b = int(b_np)
                pb = self._obs_p1(self._live_exps[b], obs)
                if pb <= 1e-12 or pb >= 1.0 - 1e-12:
                    m_b = int(pb >= 1.0 - 1e-12)
                else:
                    m_b = (
                        self._sample_sync_born_bit(b, pb)
                        if self._tab_rngs is not None
                        else (int(lock_u[b] < pb) if lock_u is not None else int(float(self.np_rng.random()) < pb))
                    )
                    m_res = measure_expansion(self._live_exps[b], obs, requested_bit=m_b, renormalize=True, keep_rotated_frame=False, atol=self.atol)
                    self._live_exps[b] = m_res.post_state
                if m_b != int(reset_one_mask[q, b]) and self._live_exps[b].chi > 0:
                    self._live_exps[b] = apply_pauli(self._live_exps[b], kick)

    def current_tableau_measurement_record(self) -> NDArray[np.bool_]:
        if not self._measurement_columns:
            return np.zeros((0,), dtype=np.bool_)
        mat = np.column_stack(self._measurement_columns)
        return mat[0].copy() if self.batch_size == 1 else mat

    def get_final_measurement_records(self) -> NDArray[np.bool_]:
        if not self._finished_running_circuit:
            raise RuntimeError("Run not finished; call run() or finish_interactive_run() first.")
        return stack_measurement_columns(self._measurement_columns, self.batch_size)

    def _compute_noiseless_magic_ref(self, sweep_row: NDArray[np.bool_] | None) -> NDArray[np.bool_]:
        key = b"" if sweep_row is None else np.asarray(sweep_row, dtype=np.bool_).tobytes()
        if key not in self._ref_sample_cache:
            stripped, needs_leak = _strip_circuit_for_noiseless_ref(self.circuit)
            if not needs_leak:
                ref = run_direct(compile_direct(stripped), rng=np.random.default_rng(0), sweep_bits=sweep_row, atol=self.atol).measurements
            else:
                sub = MagicsideSimulator(stripped, op_handler=LeakageUint8Magic(), batch_size=1, seed=0, sweep_bits=sweep_row, m2d_reference_mode="zero", atol=self.atol, _engine="terms")
                sub.run()
                ref = sub.get_final_measurement_records()[0]
            self._ref_sample_cache[key] = ref.copy()
        return self._ref_sample_cache[key].copy()

    def get_reference_sample(self, sweep_bits: Any = None) -> NDArray[np.bool_]:
        if self._explicit_ref_sample is not None:
            return self._explicit_ref_sample.copy()
        if self._eff_m2d_mode == "zero":
            return np.zeros(self.num_measurements, dtype=np.bool_)
        if self._eff_m2d_mode == "stim":
            return np.asarray(self.circuit.reference_sample(), dtype=np.bool_)
        return self._compute_noiseless_magic_ref(None if sweep_bits is None else _normalize_sweep_matrix(sweep_bits, 1)[0])  # type: ignore[index]

    def _convert_m2d(self, sweep_bits: Any) -> tuple[NDArray[np.bool_], NDArray[np.bool_]]:
        if sweep_bits is None and self._cached_m2d is not None:
            return self._cached_m2d
        recs = self.get_final_measurement_records()
        if recs.shape[1] != self.num_measurements:
            raise ValueError(f"Measurement count {recs.shape[1]} != circuit.num_measurements={self.num_measurements}")
        sw = _normalize_sweep_matrix(sweep_bits, self.batch_size) if sweep_bits is not None else self._sweep_mat
        nsw = self.circuit.num_sweep_bits
        sw = (sw[:, :nsw] if sw.shape[1] >= nsw else np.pad(sw, ((0, 0), (0, nsw - sw.shape[1])))) if (sw is not None and sw.shape[1] > 0 and nsw > 0) else None
        if self._explicit_ref_sample is None and self._eff_m2d_mode == "stim":
            if self._m2d_stim_conv is None:
                self._m2d_stim_conv = self.circuit.compile_m2d_converter()
            kw: dict[str, Any] = {"separate_observables": True}
            if sw is not None:
                kw["sweep_bits"] = sw
            res: tuple[NDArray[np.bool_], NDArray[np.bool_]] = self._m2d_stim_conv.convert(measurements=recs, **kw)
        else:
            if self._m2d_skip_conv is None:
                self._m2d_skip_conv = self.circuit.compile_m2d_converter(skip_reference_sample=True)
            if self._explicit_ref_sample is not None:
                xor_recs = np.ascontiguousarray(recs ^ self._explicit_ref_sample[None, :])
            elif self._eff_m2d_mode == "zero":
                xor_recs = np.ascontiguousarray(recs)
            elif sw is None:
                xor_recs = np.ascontiguousarray(recs ^ self._compute_noiseless_magic_ref(None)[None, :])
            else:
                xor_recs = np.ascontiguousarray(recs ^ np.stack([self._compute_noiseless_magic_ref(sw[s]) for s in range(self.batch_size)], axis=0))
            res = self._m2d_skip_conv.convert(measurements=xor_recs, separate_observables=True)
        if self._park_det_idx is not None:
            parked = self._park_det_idx >= 0
            if bool(parked.any()):
                dets_z = res[0].copy()
                obs_z = res[1].copy()
                p_idx = self._park_det_idx[parked][:, None]
                if dets_z.shape[1]:
                    dets_z[parked] &= np.arange(dets_z.shape[1], dtype=np.int32)[None, :] <= p_idx
                if obs_z.shape[1] and self._obs_after_det is not None:
                    obs_z[parked] &= self._obs_after_det[None, :] <= p_idx
                res = (dets_z, obs_z)
        if sweep_bits is None:
            self._cached_m2d = res
        return res

    def _get_parked_mask(self) -> NDArray[np.bool_]:
        """Per-shot boolean flag of shots parked by early stop in the last batch."""
        if self._alive is None:
            return np.zeros(self.batch_size, dtype=np.bool_)
        return (~self._alive).copy()

    def get_detector_flips(
        self, append_observables: bool = False, *, sweep_bits: Any = None, bit_packed: bool = False
    ) -> NDArray[np.bool_] | NDArray[np.uint8]:
        dets, obs = self._convert_m2d(sweep_bits)
        return format_detector_flips(
            dets, obs, append_observables=append_observables, bit_packed=bit_packed
        )

    def get_observable_flips(
        self, *, sweep_bits: Any = None, bit_packed: bool = False
    ) -> NDArray[np.bool_] | NDArray[np.uint8]:
        return pack_shot_flips(self._convert_m2d(sweep_bits)[1], bit_packed=bit_packed)

    def _validate_shot_idx(self, shot: int) -> int:
        s = int(shot) + (self.batch_size if int(shot) < 0 else 0)
        if s < 0 or s >= self.batch_size:
            raise IndexError(f"shot {shot} out of range for batch_size={self.batch_size}")
        return s

    def _resolve_shot_state(self, s: int, trace_selectors: bool) -> tuple[ReferenceCHPTableau, ShotExpansion, Sequence[FrameEvent]]:
        tab = self._shot_tabs[s] if self._shot_tabs is not None else self._live_ref_tab
        exp, cp = self._live_exps[s], self._active_plan
        if isinstance(cp, SelectorPlan) and self._shot_sel_bits is not None:
            sb = self._shot_sel_bits[s]
            if trace_selectors and sb is not None:
                tab, exp = extract_data_expansion(cp, exp, sb)
                return tab, exp, cp.data_frame_events
            return tab, exp, cp.frame_events
        return tab, exp, self._live_frame_events

    def get_qfe_expansion(self, shot: int = 0, *, trace_selectors: bool = True) -> tuple[stim.Tableau, ShotExpansion]:
        if self._branch_batch is not None:
            raise NotImplementedError(
                "get_qfe_expansion is not supported in stabilizer-branch mode; use _get_branch_state(shot)"
            )
        self._flush_magic()
        tab, exp, _ = self._resolve_shot_state(self._validate_shot_idx(shot), bool(trace_selectors))
        return tab.to_stim_tableau(), exp.copy()

    def get_state_expansions(self, *, trace_selectors: bool = True) -> list[tuple[stim.Tableau, ShotExpansion]]:
        if self._branch_batch is not None:
            raise NotImplementedError(
                "get_state_expansions is not supported in stabilizer-branch mode; use _get_branch_state(shot)"
            )
        self._flush_magic()
        return [self.get_qfe_expansion(s, trace_selectors=trace_selectors) for s in range(self.batch_size)]

    def get_branch_mass(self, shot: int = 0) -> float:
        self._flush_magic()
        return math.exp(float(self._log_branch_masses[self._validate_shot_idx(shot)]))

    def _get_branch_state(self, shot: int = 0) -> BranchStateSnapshot:
        if self._branch_batch is None:
            raise RuntimeError("_get_branch_state is only available in stabilizer-branch mode")
        return self._branch_batch.branch_state(self._validate_shot_idx(shot))

    def _live_branch_counters_dict(self) -> dict[str, Any]:
        assert self._branch_store is not None
        snap = self._branch_store.counters()
        retired = self._branch_retired_counters
        return {
            "store_nodes": int(snap["store_nodes"]),
            "store_bytes_estimate": int(snap["store_bytes_estimate"]),
            "store_clears": int(snap["store_clears"]) + (0 if retired is None else int(retired["store_clears"])),
            "transitions_new": {
                k: int(v) + (0 if retired is None else int(retired["transitions_new"][k]))
                for k, v in snap["transitions_new"].items()
            },
            "transitions_hit": {
                k: int(v) + (0 if retired is None else int(retired["transitions_hit"][k]))
                for k, v in snap["transitions_hit"].items()
            },
            "resolve_calls": int(snap["resolve_calls"]) + (0 if retired is None else int(retired["resolve_calls"])),
            "splits": int(snap["splits"]) + (0 if retired is None else int(retired["splits"])),
            "subcache_hits": int(snap["subcache_hits"]) + (0 if retired is None else int(retired["subcache_hits"])),
            "subcache_misses": int(snap["subcache_misses"]) + (0 if retired is None else int(retired["subcache_misses"])),
            "meas_definite": int(snap["meas_definite"]) + (0 if retired is None else int(retired["meas_definite"])),
            "meas_absorbed": int(snap["meas_absorbed"]) + (0 if retired is None else int(retired["meas_absorbed"])),
            "meas_forked": int(snap["meas_forked"]) + (0 if retired is None else int(retired["meas_forked"])),
            "branches_hist": {} if self._branch_shot_hist is None else dict(self._branch_shot_hist),
            "faults_realized": (
                empty_faults_realized()
                if self._branch_faults_realized is None
                else dict(self._branch_faults_realized)
            ),
        }

    def _branch_counters(self) -> dict[str, Any]:
        if not self._branch_requested:
            raise RuntimeError("_branch_counters is only available in stabilizer-branch mode")
        if self._branch_store is not None:
            out = self._live_branch_counters_dict()
            engine_used = "terms" if self._branch_switched_to_terms else "branches"
        elif self._branch_frozen_counters is not None:
            out = copy.deepcopy(self._branch_frozen_counters)
            engine_used = "terms"
        else:
            raise RuntimeError("_branch_counters is only available in stabilizer-branch mode")
        out["engine_used"] = engine_used
        out["probe"] = None if self._probe_result is None else dict(self._probe_result)
        out["switched_batches"] = int(self._switched_batches)
        out["parked_shots"] = int(self._parked_shots)
        return out

    def _branch_peak_per_shot(self) -> NDArray[np.int16]:
        if not self._branch_requested:
            raise RuntimeError("_branch_peak_per_shot is only available in stabilizer-branch mode")
        if self._branch_batch is not None:
            return self._branch_batch.peak_per_shot()
        if self._branch_switched_to_terms or self._switched_batches > 0:
            return np.zeros(self.batch_size, dtype=np.int16)
        raise RuntimeError("_branch_peak_per_shot is only available in stabilizer-branch mode")

    def state_vector(
        self, shot: int = 0, *, endian: Literal["little", "big"] = "little", trace_selectors: bool = True, normalize: bool = True,
    ) -> NDArray[np.complex128]:
        self._flush_magic()
        s = self._validate_shot_idx(shot)
        if endian not in ("little", "big"):
            raise ValueError(f"endian must be 'little' or 'big', got {endian!r}")
        scale = 1.0 if normalize else math.exp(0.5 * float(self._log_branch_masses[s]))
        if self._logical_nq == 0:
            return np.array([complex(scale)], dtype=np.complex128)
        if self._branch_batch is not None:
            return self._branch_batch.state_vector(s, endian=endian, normalize=normalize)
        tab, exp, fevs = self._resolve_shot_state(s, bool(trace_selectors))
        nq = exp.n_qubits
        if nq > 26:
            raise ValueError(f"state_vector requires num_qubits <= 26, got {nq}")
        psi = reconstruct_statevector(tab, exp, frame_events=fevs)
        if not normalize:
            psi = np.ascontiguousarray(psi * scale)
        if endian == "big" and nq > 1:
            psi = np.ascontiguousarray(psi.reshape((2,) * nq).transpose(tuple(range(nq - 1, -1, -1))).ravel())
        return psi

    get_statevector = state_vector
