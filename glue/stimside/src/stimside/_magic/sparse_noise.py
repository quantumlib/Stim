"""Simulator-owned sparse Pauli noise sampler shared by branch mode and term lockstep mode."""

from __future__ import annotations

from dataclasses import dataclass
import functools
from typing import Any, Literal, Sequence

import numpy as np
from numpy.typing import NDArray
import stim  # type: ignore[import-untyped]

from stimside._magic.channels import PAULI_2Q_ORDER, split_pauli_product_targets
from stimside._magic.gates import canonical_clifford_gate_name_and_arity, canonical_gate_data
from stimside.util.reference_chp import ReferenceCHPTableau

_EMPTY_INTP: NDArray[np.intp] = np.empty(0, dtype=np.intp)
_EMPTY_I32: NDArray[np.int32] = np.empty(0, dtype=np.int32)
_EMPTY_U8: NDArray[np.uint8] = np.empty(0, dtype=np.uint8)

_LUT_1Q_X: NDArray[np.bool_] = np.array([1, 1, 0], dtype=np.bool_)
_LUT_1Q_Z: NDArray[np.bool_] = np.array([0, 1, 1], dtype=np.bool_)
_LUT_2Q_X0: NDArray[np.bool_] = np.array([p[0] in ("X", "Y") for p in PAULI_2Q_ORDER], dtype=np.bool_)
_LUT_2Q_Z0: NDArray[np.bool_] = np.array([p[0] in ("Z", "Y") for p in PAULI_2Q_ORDER], dtype=np.bool_)
_LUT_2Q_X1: NDArray[np.bool_] = np.array([p[1] in ("X", "Y") for p in PAULI_2Q_ORDER], dtype=np.bool_)
_LUT_2Q_Z1: NDArray[np.bool_] = np.array([p[1] in ("Z", "Y") for p in PAULI_2Q_ORDER], dtype=np.bool_)
_LUT_2Q_W: NDArray[np.uint8] = (
    (_LUT_2Q_X0 | _LUT_2Q_Z0).astype(np.uint8) + (_LUT_2Q_X1 | _LUT_2Q_Z1).astype(np.uint8)
)

_NOOP_NAMES: frozenset[str] = frozenset({
    "I", "II", "I_ERROR", "II_ERROR", "TICK", "BARRIER", "OBSERVABLE_INCLUDE",
})
_PAULI_NOISE_NAMES: frozenset[str] = frozenset({
    "X_ERROR", "Y_ERROR", "Z_ERROR",
    "DEPOLARIZE1", "DEPOLARIZE2",
    "PAULI_CHANNEL_1", "PAULI_CHANNEL_2",
})
_CORR_START_NAMES: frozenset[str] = frozenset({"E", "CORRELATED_ERROR"})


def sample_sparse_positions(
    rng: np.random.Generator, n_cells: int, p: float
) -> NDArray[np.intp]:
    """Exact i.i.d. Bernoulli(p) hit positions in `0..n_cells-1` without scanning all cells."""
    if p <= 0.0 or n_cells <= 0:
        return _EMPTY_INTP
    if p >= 1.0:
        return np.arange(n_cells, dtype=np.intp)
    if p >= 0.25:
        return np.flatnonzero(rng.random(n_cells) < p)
    k = int(rng.binomial(n_cells, p))
    if k == 0:
        return _EMPTY_INTP
    if k == n_cells:
        return np.arange(n_cells, dtype=np.intp)
    if k == 1:
        return np.array([int(rng.integers(0, n_cells))], dtype=np.intp)
    return rng.choice(n_cells, size=k, replace=False, shuffle=False)


@functools.lru_cache(maxsize=256)
def cond_cdf_for_channel(
    probs: tuple[float, ...],
) -> tuple[float, NDArray[np.float64]]:
    """Return `(p_tot, cond_edges)` for a non-uniform categorical channel, clamped at last nonzero."""
    p_tot = float(sum(probs))
    if p_tot <= 0.0:
        return 0.0, np.ones(len(probs), dtype=np.float64)
    if p_tot > 1.0:
        p_tot = 1.0
    acc = 0.0
    edges = np.empty(len(probs), dtype=np.float64)
    last_nz = 0
    for i, pr in enumerate(probs):
        if pr > 0.0:
            last_nz = i
        acc += pr
        edges[i] = acc / p_tot
    edges[last_nz:] = 1.0
    return p_tot, edges


@dataclass(frozen=True)
class SparseBucket:
    """Contiguous outcome slice of cells sharing the same firing probability and outcome distribution."""

    p: float
    n_cells: int
    n_out: int
    base: int
    cond_edges: NDArray[np.float64] | None  # None => uniform over 0..n_out-1
    is_last_corr: bool = False


@dataclass(frozen=True)
class NoiseBlock:
    """Merged block of untagged noise ops (and unskipped ideal Cliffords) between frame readers."""

    block_id: int
    start_idx: int
    end_idx: int
    unit_steps: tuple[tuple[Any, ...], ...]
    compile_ops: tuple[tuple[Any, ...], ...]
    total_outcomes: int
    buckets: tuple[SparseBucket, ...]
    out_weight: NDArray[np.uint8]
    out_cq0: NDArray[np.int32]
    out_cq1: NDArray[np.int32]
    out_cq2: NDArray[np.int32]
    out_cq_extra: dict[int, tuple[int, ...]]
    max_cond_arity: int
    n_trace_slots: int
    out_trace_slot: NDArray[np.int32]
    out_trace_val: NDArray[np.int32]
    has_corr: bool

    @property
    def has_cond(self) -> bool:
        return self.max_cond_arity > 0


@dataclass(frozen=True)
class SparseExecPlan:
    """Circuit execution plan interleaving single instructions and merged `NoiseBlock`s."""

    steps: tuple[tuple[Literal["OP", "BLOCK"], Any], ...]


def _parse_corr_targets(op: stim.CircuitInstruction) -> tuple[tuple[tuple[int, bool, bool], ...], tuple[int, ...], int]:
    """Return `(reduced_terms, cond_qubits, n_nonid)` for one `E`/`ELSE_CORRELATED_ERROR` op."""
    raw = op.targets_copy()
    x_set: set[int] = set()
    z_set: set[int] = set()
    cond_seen: list[int] = []
    cond_set: set[int] = set()
    n_nonid = 0
    for gt in raw:
        if gt.qubit_value is None:
            continue
        q = int(gt.qubit_value)
        if q not in cond_set:
            cond_set.add(q)
            cond_seen.append(q)
        is_x = gt.is_x_target or gt.is_y_target
        is_z = gt.is_z_target or gt.is_y_target
        if is_x:
            x_set.symmetric_difference_update((q,))
        if is_z:
            z_set.symmetric_difference_update((q,))
        if is_x or is_z:
            n_nonid += 1
    all_q = sorted(x_set | z_set)
    terms = tuple((q, q in x_set, q in z_set) for q in all_q)
    return terms, tuple(cond_seen), len(all_q) if n_nonid else 0


def _build_noise_block(
    block_id: int,
    start_idx: int,
    end_idx: int,
    raw_items: list[tuple[str, Any]],
    *,
    mask_1q: bool,
    mask_2q: bool,
    mask_corr: bool,
) -> NoiseBlock:
    """Pack a sequence of unitaries, Pauli noise ops, and E/ELSE chains into one `NoiseBlock`."""
    unit_steps: list[tuple[Any, ...]] = []
    # Map (bucket_key) -> list of cell specs; each cell spec produces n_out contiguous outcomes.
    # bucket_key = ("U", p, n_out) or ("C", p_tot, edges_bytes, n_out, is_last_corr)
    grouped: dict[Any, list[dict[str, Any]]] = {}
    trace_cursor = 0
    has_corr = False
    last_corr_idx = -1
    for idx_it, (kind, _data) in enumerate(raw_items):
        if kind == "CORR":
            has_corr = True
            last_corr_idx = idx_it

    # Track compile_ops references: we fill outcome indices AFTER grouping cells into buckets!
    compile_order: list[tuple[str, Any]] = []

    for idx_it, (kind, data) in enumerate(raw_items):
        if kind == "UNIT":
            unit_steps.append(data)
            compile_order.append(("UNIT", data))
        elif kind == "NOISE":
            cname, args, raw_qs = data
            arity = 2 if cname in ("DEPOLARIZE2", "PAULI_CHANNEL_2") else 1
            n_grp = len(raw_qs) // arity
            if not any(p > 0.0 for p in args) or n_grp == 0:
                trace_cursor += n_grp
                continue
            if cname in ("X_ERROR", "Y_ERROR", "Z_ERROR"):
                p = float(args[0])
                do_x, do_z = cname != "Z_ERROR", cname != "X_ERROR"
                bkey = ("U", p, 1, None, False)
                lst = grouped.setdefault(bkey, [])
                for g in range(n_grp):
                    q = int(raw_qs[g])
                    cell = {
                        "kind": "PF", "q": q, "do_x": do_x, "do_z": do_z,
                        "cqs": ((q,),) if mask_1q else ((),),
                        "weights": (1,),
                        "tslots": (trace_cursor,), "tvals": (1,),
                    }
                    lst.append(cell)
                    compile_order.append(("CELL", cell))
                    trace_cursor += 1
            elif cname == "DEPOLARIZE1":
                p = float(args[0])
                bkey = ("U", p, 3, None, False)
                lst = grouped.setdefault(bkey, [])
                for g in range(n_grp):
                    q = int(raw_qs[g])
                    cq = (q,) if mask_1q else ()
                    cell = {
                        "kind": "P1", "q": q,
                        "cqs": (cq, cq, cq),
                        "weights": (1, 1, 1),
                        "tslots": (trace_cursor, trace_cursor, trace_cursor),
                        "tvals": (1, 2, 3),
                    }
                    lst.append(cell)
                    compile_order.append(("CELL", cell))
                    trace_cursor += 1
            elif cname == "DEPOLARIZE2":
                p = float(args[0])
                bkey = ("U", p, 15, None, False)
                lst = grouped.setdefault(bkey, [])
                for g in range(n_grp):
                    q0, q1 = int(raw_qs[2 * g]), int(raw_qs[2 * g + 1])
                    cq = (q0, q1) if mask_2q else ()
                    cell = {
                        "kind": "P2", "q0": q0, "q1": q1,
                        "cqs": (cq,) * 15,
                        "weights": tuple(int(w) for w in _LUT_2Q_W),
                        "tslots": (trace_cursor,) * 15,
                        "tvals": tuple(range(1, 16)),
                    }
                    lst.append(cell)
                    compile_order.append(("CELL", cell))
                    trace_cursor += 1
            elif cname == "PAULI_CHANNEL_1":
                probs = tuple(float(args[i]) for i in range(3))
                p_tot, cond_edges = cond_cdf_for_channel(probs)
                if p_tot <= 0.0:
                    trace_cursor += n_grp
                    continue
                bkey = ("C", p_tot, 3, cond_edges.tobytes(), False)
                lst = grouped.setdefault(bkey, [])
                for g in range(n_grp):
                    q = int(raw_qs[g])
                    cq = (q,) if mask_1q else ()
                    cell = {
                        "kind": "P1", "q": q, "cond_edges": cond_edges,
                        "cqs": (cq, cq, cq),
                        "weights": (1, 1, 1),
                        "tslots": (trace_cursor, trace_cursor, trace_cursor),
                        "tvals": (1, 2, 3),
                    }
                    lst.append(cell)
                    compile_order.append(("CELL", cell))
                    trace_cursor += 1
            elif cname == "PAULI_CHANNEL_2":
                probs = tuple(float(args[i]) for i in range(15))
                p_tot, cond_edges = cond_cdf_for_channel(probs)
                if p_tot <= 0.0:
                    trace_cursor += n_grp
                    continue
                bkey = ("C", p_tot, 15, cond_edges.tobytes(), False)
                lst = grouped.setdefault(bkey, [])
                for g in range(n_grp):
                    q0, q1 = int(raw_qs[2 * g]), int(raw_qs[2 * g + 1])
                    cq = (q0, q1) if mask_2q else ()
                    cell = {
                        "kind": "P2", "q0": q0, "q1": q1, "cond_edges": cond_edges,
                        "cqs": (cq,) * 15,
                        "weights": tuple(int(w) for w in _LUT_2Q_W),
                        "tslots": (trace_cursor,) * 15,
                        "tvals": tuple(range(1, 16)),
                    }
                    lst.append(cell)
                    compile_order.append(("CELL", cell))
                    trace_cursor += 1
        elif kind == "CORR":
            chain_ops: list[stim.CircuitInstruction] = data
            n_br = len(chain_ops)
            surv = 1.0
            qs_prob: list[float] = []
            br_terms: list[tuple[tuple[int, bool, bool], ...]] = []
            br_cqs: list[tuple[int, ...]] = []
            br_weights: list[int] = []
            br_tslots: list[int] = []
            for op_c in chain_ops:
                a_c = op_c.gate_args_copy()
                p_c = float(a_c[0]) if a_c else 0.0
                if p_c < 0.0:
                    p_c = 0.0
                elif p_c > 1.0:
                    p_c = 1.0
                qs_prob.append(surv * p_c)
                surv *= (1.0 - p_c)
                terms_c, cqs_c, w_c = _parse_corr_targets(op_c)
                br_terms.append(terms_c)
                br_cqs.append(cqs_c if mask_corr else ())
                br_weights.append(w_c)
                br_tslots.append(trace_cursor)
                trace_cursor += 1
            p_tot, cond_edges = cond_cdf_for_channel(tuple(qs_prob))
            is_last = idx_it == last_corr_idx
            if p_tot <= 0.0:
                continue
            bkey = ("C", p_tot, n_br, cond_edges.tobytes(), is_last)
            lst = grouped.setdefault(bkey, [])
            cell = {
                "kind": "CORR", "br_terms": tuple(br_terms), "cond_edges": cond_edges,
                "cqs": tuple(br_cqs),
                "weights": tuple(br_weights),
                "tslots": tuple(br_tslots),
                "tvals": (1,) * n_br,
            }
            lst.append(cell)
            compile_order.append(("CELL", cell))

    # Assign contiguous outcome indices per bucket.
    buckets: list[SparseBucket] = []
    out_w_list: list[int] = []
    out_cq0_list: list[int] = []
    out_cq1_list: list[int] = []
    out_cq2_list: list[int] = []
    out_cq_extra: dict[int, tuple[int, ...]] = {}
    out_ts_list: list[int] = []
    out_tv_list: list[int] = []
    max_cond_arity = 0
    out_cursor = 0

    for bkey, cells in grouped.items():
        btype, p_val, n_out, _eb, is_last = bkey
        base = out_cursor
        cond_edges = None if btype == "U" else cells[0]["cond_edges"]
        buckets.append(SparseBucket(p_val, len(cells), n_out, base, cond_edges, is_last))
        for cell in cells:
            cell["base"] = out_cursor
            for j in range(n_out):
                out_w_list.append(cell["weights"][j])
                out_ts_list.append(cell["tslots"][j])
                out_tv_list.append(cell["tvals"][j])
                cq = cell["cqs"][j]
                if not cq:
                    out_cq0_list.append(-1)
                    out_cq1_list.append(-1)
                    out_cq2_list.append(-1)
                else:
                    lc = len(cq)
                    if lc > max_cond_arity:
                        max_cond_arity = lc
                    out_cq0_list.append(cq[0])
                    out_cq1_list.append(cq[1] if lc > 1 else -1)
                    out_cq2_list.append(cq[2] if lc > 2 else -1)
                    if lc > 3:
                        out_cq_extra[out_cursor + j] = cq[3:]
            out_cursor += n_out

    compile_ops: list[tuple[Any, ...]] = []
    for ck, cv in compile_order:
        if ck == "UNIT":
            compile_ops.append(cv)
        else:
            k_c = cv["kind"]
            base_c = cv["base"]
            if k_c == "PF":
                compile_ops.append(("PF", base_c, cv["q"], cv["do_x"], cv["do_z"]))
            elif k_c == "P1":
                compile_ops.append(("P1", base_c, cv["q"]))
            elif k_c == "P2":
                compile_ops.append(("P2", base_c, cv["q0"], cv["q1"]))
            else:
                compile_ops.append(("CORR", base_c, cv["br_terms"]))

    return NoiseBlock(
        block_id=block_id,
        start_idx=start_idx,
        end_idx=end_idx,
        unit_steps=tuple(unit_steps),
        compile_ops=tuple(compile_ops),
        total_outcomes=out_cursor,
        buckets=tuple(buckets),
        out_weight=np.array(out_w_list, dtype=np.uint8) if out_cursor else _EMPTY_U8,
        out_cq0=np.array(out_cq0_list, dtype=np.int32) if out_cursor else _EMPTY_I32,
        out_cq1=np.array(out_cq1_list, dtype=np.int32) if out_cursor else _EMPTY_I32,
        out_cq2=np.array(out_cq2_list, dtype=np.int32) if out_cursor else _EMPTY_I32,
        out_cq_extra=out_cq_extra,
        max_cond_arity=max_cond_arity,
        n_trace_slots=trace_cursor,
        out_trace_slot=np.array(out_ts_list, dtype=np.int32) if out_cursor else _EMPTY_I32,
        out_trace_val=np.array(out_tv_list, dtype=np.int32) if out_cursor else _EMPTY_I32,
        has_corr=has_corr,
    )


def compile_sparse_exec_plan(
    unrolled_ops: Sequence[stim.CircuitInstruction],
    prog_fault_indices: frozenset[int],
    handler_mode: Literal["trivial", "leak_uc_fast", "leak_uc", "leak_nouc"],
) -> SparseExecPlan:
    """Group consecutive untagged noise ops (and unskipped Cliffords) into merged `NoiseBlock`s."""
    allow_all_units = handler_mode in ("trivial", "leak_nouc")
    allow_1q_units = allow_all_units or handler_mode == "leak_uc_fast"
    mask_1q = handler_mode == "leak_uc"
    mask_2q = handler_mode in ("leak_uc", "leak_uc_fast")
    mask_corr = mask_2q

    steps: list[tuple[Literal["OP", "BLOCK"], Any]] = []
    n_ops = len(unrolled_ops)
    i = 0
    block_id = 0

    def _can_unit(op: stim.CircuitInstruction) -> tuple[bool, tuple[Any, ...] | None]:
        if op.tag != "":
            return False, None
        cname = canonical_gate_data(op.name).name
        if cname in ("SPP", "SPP_DAG"):
            if not allow_all_units:
                return False, None
            grps = tuple((tuple((int(q), p) for q, p in g), bool(iv)) for g, iv in split_pauli_product_targets(op))
            return True, ("SPP", grps, cname == "SPP_DAG")
        gd = stim.gate_data(cname)
        if not gd.is_unitary or gd.produces_measurements or gd.is_reset:
            return False, None
        canon, arity = canonical_clifford_gate_name_and_arity(cname)
        if arity == 1 and not allow_1q_units:
            return False, None
        if arity != 1 and not allow_all_units:
            return False, None
        raw = op.targets_copy()
        if any(t.qubit_value is None for t in raw):
            return False, None
        qs = [int(t.qubit_value) for t in raw]
        grps_u = tuple(tuple(qs[off : off + arity]) for off in range(0, len(qs), arity))
        return True, ("U", canon, grps_u)

    while i < n_ops:
        # Try to accumulate a block starting at i.
        blk_start = i
        blk_items: list[tuple[str, Any]] = []
        has_noise = False
        j = i
        while j < n_ops:
            if j in prog_fault_indices:
                break
            op = unrolled_ops[j]
            if op.tag != "":
                break
            name = op.name
            if name in _NOOP_NAMES:
                j += 1
                continue
            cname = canonical_gate_data(name).name
            if cname in _PAULI_NOISE_NAMES:
                args = tuple(float(a) for a in op.gate_args_copy())
                raw_qs = tuple(int(t.qubit_value) for t in op.targets_copy())
                blk_items.append(("NOISE", (cname, args, raw_qs)))
                has_noise = True
                j += 1
                continue
            if cname in _CORR_START_NAMES:
                chain = [op]
                k = j + 1
                while k < n_ops and k not in prog_fault_indices:
                    op_k = unrolled_ops[k]
                    if op_k.tag == "" and op_k.name == "ELSE_CORRELATED_ERROR":
                        chain.append(op_k)
                        k += 1
                    else:
                        break
                blk_items.append(("CORR", chain))
                has_noise = True
                j = k
                continue
            ok_u, u_step = _can_unit(op)
            if ok_u and u_step is not None:
                blk_items.append(("UNIT", u_step))
                j += 1
                continue
            break

        # Trim trailing unitaries/noops after the last noise item? Keeping trailing unitaries in the
        # block doesn't hurt unless there was NO noise at all!
        if has_noise:
            blk = _build_noise_block(
                block_id, blk_start, j, blk_items,
                mask_1q=mask_1q, mask_2q=mask_2q, mask_corr=mask_corr,
            )
            steps.append(("BLOCK", blk))
            block_id += 1
            i = j
        else:
            # Emit plain ops from blk_start..max(blk_start+1, j) directly (no noise inside).
            stop = max(blk_start + 1, j)
            for t_i in range(blk_start, stop):
                steps.append(("OP", (t_i, unrolled_ops[t_i])))
            i = stop

    return SparseExecPlan(steps=tuple(steps))


def compile_block_pulled_back(
    U: ReferenceCHPTableau, nw: int, block: NoiseBlock
) -> tuple[NDArray[np.uint64], NDArray[np.uint64]]:
    """Advance `U` across `block.compile_ops` and fill `(out_px, out_pz)` of shape `(total_outcomes, nw)`."""
    n_out = block.total_outcomes
    out_px = np.zeros((n_out, nw), dtype=np.uint64)
    out_pz = np.zeros((n_out, nw), dtype=np.uint64)
    x2x, x2z, z2x, z2z = U.x2x, U.x2z, U.z2x, U.z2z
    for step in block.compile_ops:
        sk = step[0]
        if sk == "U":
            canon, grps = step[1], step[2]
            for g in grps:
                U.do_unitary(canon, g)
        elif sk == "SPP":
            grps, dag = step[1], step[2]
            for terms_t, inv in grps:
                U.do_spp(terms_t, negate=inv, dag=dag)
        elif sk == "PF":
            base, q, do_x, do_z = step[1], step[2], step[3], step[4]
            if do_x and do_z:
                out_px[base] = x2x[q] ^ z2x[q]
                out_pz[base] = x2z[q] ^ z2z[q]
            elif do_x:
                out_px[base] = x2x[q]
                out_pz[base] = x2z[q]
            else:
                out_px[base] = z2x[q]
                out_pz[base] = z2z[q]
        elif sk == "P1":
            base, q = step[1], step[2]
            qx_x, qx_z = x2x[q], x2z[q]
            qz_x, qz_z = z2x[q], z2z[q]
            out_px[base], out_pz[base] = qx_x, qx_z
            out_px[base + 1], out_pz[base + 1] = qx_x ^ qz_x, qx_z ^ qz_z
            out_px[base + 2], out_pz[base + 2] = qz_x, qz_z
        elif sk == "P2":
            base, q0, q1 = step[1], step[2], step[3]
            a_x = (None, x2x[q0], x2x[q0] ^ z2x[q0], z2x[q0])
            a_z = (None, x2z[q0], x2z[q0] ^ z2z[q0], z2z[q0])
            b_x = (None, x2x[q1], x2x[q1] ^ z2x[q1], z2x[q1])
            b_z = (None, x2z[q1], x2z[q1] ^ z2z[q1], z2z[q1])
            idx = base
            # PAULI_2Q_ORDER is IX, IY, IZ, XI, XX, XY, XZ, YI, YX, YY, YZ, ZI, ZX, ZY, ZZ
            for p0 in range(4):
                ax, az = a_x[p0], a_z[p0]
                for p1 in range(4):
                    if p0 == 0 and p1 == 0:
                        continue
                    bx, bz = b_x[p1], b_z[p1]
                    if ax is None:
                        out_px[idx], out_pz[idx] = bx, bz  # type: ignore[assignment]
                    elif bx is None:
                        out_px[idx], out_pz[idx] = ax, az  # type: ignore[assignment]
                    else:
                        out_px[idx], out_pz[idx] = ax ^ bx, az ^ bz  # type: ignore[operator]
                    idx += 1
        elif sk == "CORR":
            base, br_terms = step[1], step[2]
            for j, terms in enumerate(br_terms):
                if not terms:
                    continue
                px = np.zeros(nw, dtype=np.uint64)
                pz = np.zeros(nw, dtype=np.uint64)
                for q, is_x, is_z in terms:
                    if is_x:
                        px ^= x2x[q]
                        pz ^= x2z[q]
                    if is_z:
                        px ^= z2x[q]
                        pz ^= z2z[q]
                out_px[base + j] = px
                out_pz[base + j] = pz
    return out_px, out_pz


def sample_noise_block(
    block: NoiseBlock,
    rng: np.random.Generator,
    batch_size: int,
    leak_state: NDArray[np.uint8] | None,
    alive: NDArray[np.bool_] | None = None,
) -> tuple[NDArray[np.intp], NDArray[np.intp], NDArray[np.intp] | None]:
    """Sample all sparse hits for `block`, dropping masked hits on parked or leaked qubits.

    Returns `(hit_shots, hit_outs, last_corr_shots)`.
    """
    buckets = block.buckets
    last_corr_shots: NDArray[np.intp] | None = None
    if len(buckets) == 1:
        bkt = buckets[0]
        pos = sample_sparse_positions(rng, bkt.n_cells * batch_size, bkt.p)
        if pos.size == 0:
            if bkt.is_last_corr:
                last_corr_shots = _EMPTY_INTP
            return _EMPTY_INTP, _EMPTY_INTP, last_corr_shots
        if bkt.n_cells == 1:
            hit_shots = pos
            cells = None
        else:
            cells = pos // batch_size
            hit_shots = pos % batch_size
        if bkt.is_last_corr:
            last_corr_shots = hit_shots
        if bkt.n_out == 1:
            hit_outs = (
                np.full(pos.size, bkt.base, dtype=np.intp) if cells is None else (bkt.base + cells)
            )
        elif bkt.cond_edges is None:
            r_o = rng.integers(0, bkt.n_out, size=pos.size)
            hit_outs = (bkt.base + r_o) if cells is None else (bkt.base + cells * bkt.n_out + r_o)
        else:
            br = np.searchsorted(bkt.cond_edges, rng.random(pos.size), side="right")
            np.minimum(br, bkt.n_out - 1, out=br)
            hit_outs = (bkt.base + br) if cells is None else (bkt.base + cells * bkt.n_out + br)
    else:
        shots_parts: list[NDArray[np.intp]] = []
        outs_parts: list[NDArray[np.intp]] = []
        for bkt in buckets:
            pos = sample_sparse_positions(rng, bkt.n_cells * batch_size, bkt.p)
            if pos.size == 0:
                if bkt.is_last_corr:
                    last_corr_shots = _EMPTY_INTP
                continue
            if bkt.n_cells == 1:
                shots = pos
                cells = None
            else:
                cells = pos // batch_size
                shots = pos % batch_size
            if bkt.is_last_corr:
                last_corr_shots = shots
            if bkt.n_out == 1:
                outs = (
                    np.full(pos.size, bkt.base, dtype=np.intp) if cells is None else (bkt.base + cells)
                )
            elif bkt.cond_edges is None:
                r_o = rng.integers(0, bkt.n_out, size=pos.size)
                outs = (bkt.base + r_o) if cells is None else (bkt.base + cells * bkt.n_out + r_o)
            else:
                br = np.searchsorted(bkt.cond_edges, rng.random(pos.size), side="right")
                np.minimum(br, bkt.n_out - 1, out=br)
                outs = (bkt.base + br) if cells is None else (bkt.base + cells * bkt.n_out + br)
            shots_parts.append(shots)
            outs_parts.append(outs)

        if not shots_parts:
            return _EMPTY_INTP, _EMPTY_INTP, last_corr_shots
        if len(shots_parts) == 1:
            hit_shots, hit_outs = shots_parts[0], outs_parts[0]
        else:
            hit_shots = np.concatenate(shots_parts)
            hit_outs = np.concatenate(outs_parts)

    if alive is not None:
        a_keep = alive[hit_shots]
        if not bool(a_keep.all()):
            hit_shots = hit_shots[a_keep]
            hit_outs = hit_outs[a_keep]
            if hit_shots.size == 0:
                return _EMPTY_INTP, _EMPTY_INTP, last_corr_shots

    mca = block.max_cond_arity
    if leak_state is not None and mca > 0:
        q0 = block.out_cq0[hit_outs]
        m0 = q0 >= 0
        if bool(m0.any()):
            keep = np.ones(hit_shots.size, dtype=np.bool_)
            keep[m0] = leak_state[q0[m0], hit_shots[m0]] < 2
            if mca >= 2:
                q1 = block.out_cq1[hit_outs]
                m1 = keep & (q1 >= 0)
                if bool(m1.any()):
                    keep[m1] &= leak_state[q1[m1], hit_shots[m1]] < 2
            if mca >= 3:
                q2 = block.out_cq2[hit_outs]
                m2 = keep & (q2 >= 0)
                if bool(m2.any()):
                    keep[m2] &= leak_state[q2[m2], hit_shots[m2]] < 2
            if block.out_cq_extra:
                for idx_h in np.flatnonzero(keep).tolist():
                    extra = block.out_cq_extra.get(int(hit_outs[idx_h]))
                    if extra is not None:
                        s_h = int(hit_shots[idx_h])
                        if any(int(leak_state[qe, s_h]) >= 2 for qe in extra):
                            keep[idx_h] = False
            if not bool(keep.all()):
                hit_shots = hit_shots[keep]
                hit_outs = hit_outs[keep]

    return hit_shots, hit_outs, last_corr_shots
