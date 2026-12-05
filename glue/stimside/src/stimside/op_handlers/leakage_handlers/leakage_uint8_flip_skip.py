"""Compiled skip-gate leakage op handler for ``FlipsideSimulator``.

Implements the union of the tableau/coset and flip leakage tag grammars (except
``LEAKAGE_TRANSITION_Z``, which the certificate rejects) on top of
a duck-typed ``MaskedFrame`` owned by the simulator (``sss.masked_frame``). Leaked
qubits are frozen at their stored computational frame bits, and untagged unitaries,
Pauli noise, correlated errors, and classically controlled Paulis skip leaked targets.

Exact sampling is guaranteed by checking ``check_frame_exact(circuit)`` at compile time
and storing a static all-zero reference record (with ``MPAD`` bits and target inversions
only), moving all Pauli gates and Pauli twists of Hadamard-class gates into the frame.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import math
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from numpy.typing import NDArray
import stim  # type: ignore[import-untyped]

from stimside.op_handlers.abstract_op_handler import CompiledOpHandler
from stimside.op_handlers.leakage_handlers.frame_exactness import (
    FrameExactnessReport,
    check_frame_exact,
    classify_1q,
    classify_2q,
    is_pure_u_condition,
    parse_leakage_tag_skip,
)
from stimside.op_handlers.leakage_handlers.leakage_parameters import (
    LeakageConditioningParams,
    LeakageControlledErrorParams,
    LeakageMeasurementParams,
    LeakageParams,
    LeakageSwapParams,
    LeakageTransition1Params,
    LeakageTransition2Params,
)
from stimside.op_handlers.leakage_handlers.tag_registry import (
    MAGIC_TAGS,
    check_tag_qubits,
)
from stimside.op_handlers.leakage_handlers.transition_effects import (
    _OUTPUT_EFFECT_TABLE,
)
from stimside.util.circuit import qubit_targets, replays, unroll_circuit

if TYPE_CHECKING:
    from stimside._flip.masked_frame import MaskedFrame
    from stimside.simulator_flip import FlipsideSimulator

__all__ = ["CompiledLeakageUint8FlipSkip"]

_PASS_THROUGH: frozenset[str] = frozenset(
    {"TICK", "QUBIT_COORDS", "SHIFT_COORDS", "DETECTOR", "OBSERVABLE_INCLUDE"}
)
_HERALDED: frozenset[str] = frozenset({"HERALDED_ERASE", "HERALDED_PAULI_CHANNEL_1"})
_CORRELATED: frozenset[str] = frozenset({"E", "ELSE_CORRELATED_ERROR"})
_MEAS: dict[str, tuple[Literal["X", "Z"], bool, bool]] = {
    "M": ("Z", True, False),
    "MR": ("Z", True, True),
    "R": ("Z", False, True),
    "MX": ("X", True, False),
    "MRX": ("X", True, True),
    "RX": ("X", False, True),
}
_CLASSICAL_PAULI_GATES: frozenset[str] = frozenset({"CX", "CY", "CZ", "XCZ", "YCZ"})
_LEFT_CLASSICAL_PAULI: dict[str, str] = {"CX": "X", "CY": "Y", "CZ": "Z"}
_RIGHT_CLASSICAL_PAULI: dict[str, str] = {"CZ": "Z", "XCZ": "X", "YCZ": "Y"}

_Step = tuple[Callable[..., None], tuple[Any, ...]]


def _inv(mask: NDArray[Any], tail_mask: NDArray[Any] | None) -> NDArray[Any]:
    """Bitwise complement clearing unused padding bits beyond ``batch_size``."""
    out = ~mask
    if tail_mask is None:
        return out
    return out & (tail_mask[0] if out.ndim == 1 else tail_mask)


def _layers(groups: Sequence[tuple[int, ...]]) -> list[list[int]]:
    """Split consecutive target groups into runs where each qubit appears at most once.

    Classical target sentinels (``q < 0``) are excluded from the qubit-overlap check.
    """
    runs: list[list[int]] = []
    cur: list[int] = []
    used: set[int] = set()
    for idx, group in enumerate(groups):
        qs = {q for q in group if q >= 0}
        if qs & used:
            runs.append(cur)
            cur = []
            used = set()
        cur.append(idx)
        used |= qs
    if cur:
        runs.append(cur)
    return runs


def _rows_of(
    groups: Sequence[tuple[int, ...]], idxs: Sequence[int], leg: int
) -> NDArray[np.intp]:
    return np.array([groups[i][leg] for i in idxs], dtype=np.intp)


def _sub_instruction(
    op_name: str,
    targets: Sequence[stim.GateTarget],
    args: Sequence[float],
    tag: str,
    idxs: Sequence[int],
    width: int,
) -> stim.CircuitInstruction:
    sub_targets = [targets[width * i + j] for i in idxs for j in range(width)]
    return stim.CircuitInstruction(op_name, sub_targets, args, tag=tag)


def _classical_control_pauli(
    name: str, t0: stim.GateTarget, t1: stim.GateTarget
) -> str | None:
    """Return 'X'/'Y'/'Z' for a valid single-classical control pair, else ``None``."""
    if t0.is_qubit_target == t1.is_qubit_target:
        return None
    if not t0.is_qubit_target:
        return _LEFT_CLASSICAL_PAULI.get(name)
    return _RIGHT_CLASSICAL_PAULI.get(name)


def _needs_ref_twist(
    name: str,
    t0: stim.GateTarget,
    t1: stim.GateTarget,
    ref: Sequence[bool],
) -> tuple[bool, bool]:
    """Return ``(twist_x, twist_z)`` iff a valid ``rec[k]`` references a ``True`` bit."""
    pauli = _classical_control_pauli(name, t0, t1)
    if pauli is None:
        return False, False
    ctrl = t0 if not t0.is_qubit_target else t1
    if not ctrl.is_measurement_record_target:
        return False, False
    ref_idx = len(ref) + ctrl.value
    if 0 <= ref_idx < len(ref) and ref[ref_idx]:
        return pauli in ("X", "Y"), pauli in ("Y", "Z")
    return False, False


def _build_classical_twist(
    name: str,
    ts: Sequence[stim.GateTarget],
    indices: Sequence[int],
    ref: Sequence[bool],
) -> tuple[NDArray[np.intp], bool, bool]:
    """Return relative positions inside ``indices`` needing a constant Pauli twist."""
    twist_pos: list[int] = []
    twist_x = False
    twist_z = False
    for pos, idx in enumerate(indices):
        tx, tz = _needs_ref_twist(name, ts[2 * idx], ts[2 * idx + 1], ref)
        if tx or tz:
            twist_pos.append(pos)
            twist_x = tx
            twist_z = tz
    return np.array(twist_pos, dtype=np.intp), twist_x, twist_z


class CompiledLeakageUint8FlipSkip(CompiledOpHandler["FlipsideSimulator"]):
    """Compiled skip-gate leakage op handler layered on a duck-typed masked frame."""

    needs_masked_frame: bool = True
    skip_leaked_gates: bool = True

    def __init__(
        self,
        circuit: stim.Circuit,
        batch_size: int,
        *,
        _require_certificate: bool = True,
    ) -> None:
        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, (int, np.integer))
            or int(batch_size) <= 0
        ):
            raise ValueError(
                f"batch_size must be a positive integer, got {batch_size!r}."
            )
        self.report: FrameExactnessReport = check_frame_exact(circuit)
        if _require_certificate:
            self.report.raise_if_failed()

        ops = unroll_circuit(circuit)
        parsed_ops: dict[stim.CircuitInstruction, LeakageParams] = {}
        for op in ops:
            tag = op.tag
            if not tag or op in parsed_ops:
                continue
            cname = stim.gate_data(op.name).name
            if (cname == "I" and tag in MAGIC_TAGS) or tag.startswith("CLIFFORD_FAULT"):
                continue
            params = parse_leakage_tag_skip(op)
            if params is not None:
                parsed_ops[op] = params
        check_tag_qubits(parsed_ops, circuit.num_qubits)

        self.num_qubits: int = circuit.num_qubits
        self.batch_size: int = int(batch_size)
        self.num_instructions: int = len(ops)
        self._compiled_ops: tuple[stim.CircuitInstruction, ...] = tuple(ops)
        self._u2l_rows: list[NDArray[np.intp] | None] = [None] * len(ops)

        output_levels: set[int] = set()
        ref: list[bool] = []
        self._steps: list[list[_Step]] = [
            self._compile(i, op, parsed_ops, output_levels, ref)
            for i, op in enumerate(ops)
        ]
        self._output_levels: tuple[int, ...] = tuple(sorted(output_levels))

        static_ref = np.array(ref, dtype=np.bool_)
        static_ref.setflags(write=False)
        self.static_reference: NDArray[np.bool_] = static_ref

        # Lazy bit-packed leakage planes (allocated on first handle_op from frame shape).
        self._L: NDArray[Any] | None = None
        self._Lv: dict[int, NDArray[Any]] = {}

        # Private test knobs for statistical / differential power controls.
        self._mask_unitaries: bool = True
        self._pauli_to_frame: bool = True

    @property
    def state(self) -> NDArray[np.uint8]:
        """Read-only 2D array of leak levels shaped ``(num_qubits, batch_size)``."""
        out = np.zeros((self.num_qubits, self.batch_size), dtype=np.uint8)
        if self._L is not None and self.num_qubits > 0:
            for level, plane in self._Lv.items():
                if bool(plane.any()):
                    bits = np.unpackbits(
                        np.ascontiguousarray(plane).view(np.uint8),
                        axis=1,
                        bitorder="little",
                    )[:, : self.batch_size]
                    out[bits.astype(np.bool_, copy=False)] = level
        out.setflags(write=False)
        return out

    def _ensure_planes(self, frame: MaskedFrame) -> None:
        if (
            isinstance(frame.n, (bool, np.bool_))
            or not isinstance(frame.n, (int, np.integer))
            or int(frame.n) != self.num_qubits
        ):
            raise ValueError(
                f"Masked frame has {frame.n!r} qubits, but handler was compiled for "
                f"{self.num_qubits} qubits."
            )
        if (
            isinstance(frame.batch_size, (bool, np.bool_))
            or not isinstance(frame.batch_size, (int, np.integer))
            or int(frame.batch_size) != self.batch_size
        ):
            raise ValueError(
                f"Masked frame has batch_size={frame.batch_size!r}, but handler was "
                f"compiled for batch_size={self.batch_size}."
            )
        try:
            dt = np.dtype(frame.dtype)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Masked frame dtype must be uint8 or uint64, got {frame.dtype!r}."
            ) from exc
        if dt not in (np.dtype(np.uint8), np.dtype(np.uint64)):
            raise ValueError(
                f"Masked frame dtype must be uint8 or uint64, got {dt}."
            )
        exp_nbytes = (self.batch_size + 7) // 8
        if (
            isinstance(frame.W, (bool, np.bool_))
            or not isinstance(frame.W, (int, np.integer))
            or int(frame.W) <= 0
            or int(frame.W) * dt.itemsize != exp_nbytes
        ):
            raise ValueError(
                f"Masked frame width W={frame.W!r} with dtype {dt} does not match "
                f"packed byte width {exp_nbytes} for batch_size={self.batch_size}."
            )
        expected_shape = (self.num_qubits, int(frame.W))
        if self._L is not None:
            if self._L.shape != expected_shape or self._L.dtype != dt:
                raise ValueError(
                    f"Masked frame layout (shape={expected_shape}, dtype={dt}) "
                    f"does not match allocated leakage planes "
                    f"(shape={self._L.shape}, dtype={self._L.dtype})."
                )
            return
        l_plane = frame.zeros(self.num_qubits)
        lv_planes = {lvl: frame.zeros(self.num_qubits) for lvl in self._output_levels}
        self._L = l_plane
        self._Lv = lv_planes

    def clear(self) -> None:
        """Reset leakage bit planes to zero; safe before the first ``handle_op``."""
        if self._L is None:
            return
        self._L.fill(0)
        for plane in self._Lv.values():
            plane.fill(0)

    def handle_op(self, op: stim.CircuitInstruction, sss: FlipsideSimulator) -> None:
        """Execute one unrolled circuit instruction against ``sss.masked_frame``."""
        frame = getattr(sss, "masked_frame", None)
        if frame is None:
            raise RuntimeError(
                "Skip-gate handler requires a FlipsideSimulator with masked_frame enabled."
            )
        t = sss.get_current_circuit_time()
        if (
            isinstance(t, (bool, np.bool_))
            or not isinstance(t, (int, np.integer))
            or not (0 <= int(t) < len(self._steps))
        ):
            raise ValueError(
                f"Circuit instruction index {t!r} out of range for compiled handler "
                f"(expected 0 <= t < {len(self._steps)})."
            )
        t_idx = int(t)
        compiled_op = self._compiled_ops[t_idx]
        if op == compiled_op:
            steps = self._steps[t_idx]
        elif replays(op, compiled_op):
            steps = self._compile_live_noisy_op(op)
        else:
            raise ValueError(
                f"Instruction {t_idx} `{op}` does not match compiled instruction "
                f"`{compiled_op}`."
            )
        self._ensure_planes(frame)

        rows = self._u2l_rows[t_idx] if sss.record_unleaked_to_leaked else None
        assert self._L is not None
        before = self._L[rows] if rows is not None else None
        for fn, args in steps:
            fn(frame, *args)
        if rows is not None:
            assert before is not None
            newly = ~before & self._L[rows]
            if bool(newly.any()):
                packed = np.ascontiguousarray(newly).view(np.uint8)
                counts = np.unpackbits(packed, axis=1, bitorder="little")[
                    :, : self.batch_size
                ].sum(axis=0)
                sss._record_unleaked_to_leaked_counts(counts, t_idx)

    # ------------------------------------------------------------------ compilation
    def _compile(
        self,
        index: int,
        op: stim.CircuitInstruction,
        parsed_ops: dict[stim.CircuitInstruction, LeakageParams],
        output_levels: set[int],
        ref: list[bool],
    ) -> list[_Step]:
        gd = stim.gate_data(op.name)
        name = gd.name
        tag = op.tag
        ts = op.targets_copy()
        args = op.gate_args_copy()

        if tag and (
            (name == "I" and tag in MAGIC_TAGS) or tag.startswith("CLIFFORD_FAULT")
        ):
            raise NotImplementedError(str(op))
        params = parsed_ops.get(op)

        if name in _PASS_THROUGH:
            if name == "OBSERVABLE_INCLUDE" and any(
                not t.is_measurement_record_target for t in ts
            ):
                raise NotImplementedError(str(op))
            return [(self._bare, (op,))]

        if name == "MPAD":
            if isinstance(params, LeakageMeasurementParams):
                assert params.targets is not None
                n_tag = len(params.targets)
                if len(ts) % n_tag != 0:
                    raise ValueError(
                        f"{op}: target count is not a multiple of the tag's qubit count."
                    )
                ref.extend(
                    bool(t.value) ^ bool(t.is_inverted_result_target) for t in ts
                )
                target_rows = np.array(params.targets, dtype=np.intp)
                return [(self._mpad_measure, (target_rows, params))] * (
                    len(ts) // n_tag
                )
            if params is not None:
                raise NotImplementedError(str(op))
            ref.extend(bool(t.value) ^ bool(t.is_inverted_result_target) for t in ts)
            return [(self._bare, (op,))]

        if name in _HERALDED:
            if params is not None:
                raise NotImplementedError(str(op))
            ref.extend([False] * len(ts))
            return [(self._bare, (op,))]

        if isinstance(params, (LeakageTransition1Params, LeakageTransition2Params)):
            width = 2 if isinstance(params, LeakageTransition2Params) else 1
            for transitions in params.args_by_input_state.values():
                for out, _ in transitions:
                    for state in out if width == 2 else (out,):
                        if (
                            isinstance(state, int)
                            and not isinstance(state, bool)
                            and state >= 2
                        ):
                            output_levels.add(state)
            groups = [
                tuple(t.value for t in ts[i : i + width])
                for i in range(0, len(ts), width)
            ]
            if not groups:
                return []
            self._u2l_rows[index] = np.unique(
                [q for group in groups for q in group]
            ).astype(np.intp)
            steps: list[_Step] = []
            for run in _layers(groups):
                legs = tuple(_rows_of(groups, run, leg) for leg in range(width))
                steps.append((self._transition, (legs, params)))
            return steps

        if isinstance(params, LeakageControlledErrorParams):
            groups = [(ts[i].value, ts[i + 1].value) for i in range(0, len(ts), 2)]
            return [
                (
                    self._controlled_error,
                    (_rows_of(groups, run, 0), _rows_of(groups, run, 1), params),
                )
                for run in _layers(groups)
            ]

        if isinstance(params, LeakageSwapParams):
            groups = [(ts[i].value, ts[i + 1].value) for i in range(0, len(ts), 2)]
            if not groups:
                return []
            self._u2l_rows[index] = np.unique(
                [q for group in groups for q in group]
            ).astype(np.intp)
            return [
                (
                    self._leakage_swap,
                    (
                        _sub_instruction(op.name, ts, args, tag, run, 2),
                        _rows_of(groups, run, 0),
                        _rows_of(groups, run, 1),
                    ),
                )
                for run in _layers(groups)
            ]

        if gd.produces_measurements or gd.is_reset:
            return self._compile_measure(name, ts, args, params, ref)

        if isinstance(params, LeakageConditioningParams):
            if not is_pure_u_condition(params):
                return self._compile_conditioned(op, gd, name, ts, args, params, ref)
        elif params is not None:
            raise NotImplementedError(str(op))

        # Untagged instructions, plus pure-U CONDITIONED_ON_SELF / CONDITIONED_ON_PAIR.
        if gd.is_unitary and gd.is_single_qubit_gate:
            cls = classify_1q(name)
            if cls is None:
                raise NotImplementedError(str(op))
            if name == "I" or not ts:
                return []
            groups = [(t.value,) for t in ts]
            tx, tz = "X" in cls[1], "Z" in cls[1]
            if cls[0] == "I":
                return [
                    (self._pauli_gate, (_rows_of(groups, run, 0), tx, tz))
                    for run in _layers(groups)
                ]
            return [
                (
                    self._unitary,
                    (
                        _sub_instruction(op.name, ts, args, tag, run, 1),
                        (_rows_of(groups, run, 0),),
                        tx,
                        tz,
                    ),
                )
                for run in _layers(groups)
            ]

        if gd.is_two_qubit_gate and (gd.is_unitary or gd.is_noisy_gate):
            if not ts:
                if gd.is_unitary and classify_2q(name) is None:
                    raise NotImplementedError(str(op))
                return []
            groups = [
                tuple(t.value if t.is_qubit_target else -1 for t in ts[i : i + 2])
                for i in range(0, len(ts), 2)
            ]
            steps_2q: list[_Step] = []
            for run in _layers(groups):
                double_cl = [
                    i for i in run if groups[i][0] < 0 and groups[i][1] < 0
                ]
                single_cl = [
                    i for i in run if (groups[i][0] < 0) != (groups[i][1] < 0)
                ]
                quantum = [
                    i for i in run if groups[i][0] >= 0 and groups[i][1] >= 0
                ]
                if double_cl:
                    steps_2q.append(
                        (self._bare, (_sub_instruction(op.name, ts, args, tag, double_cl, 2),))
                    )
                if single_cl:
                    sub_op = _sub_instruction(op.name, ts, args, tag, single_cl, 2)
                    q_rows = np.array(
                        [max(groups[i]) for i in single_cl], dtype=np.intp
                    )
                    twist_idx, tx, tz = _build_classical_twist(
                        name, ts, single_cl, ref
                    )
                    steps_2q.append(
                        (
                            self._classical_pauli_op,
                            (sub_op, q_rows, twist_idx, tx, tz),
                        )
                    )
                if quantum:
                    rows_pair = (
                        _rows_of(groups, quantum, 0),
                        _rows_of(groups, quantum, 1),
                    )
                    sub_op = _sub_instruction(op.name, ts, args, tag, quantum, 2)
                    if gd.is_unitary:
                        kind = classify_2q(name)
                        if kind is None:
                            raise NotImplementedError(str(op))
                        if kind != "ANY":
                            steps_2q.append(
                                (self._unitary, (sub_op, rows_pair, False, False))
                            )
                    else:
                        steps_2q.append((self._masked_pauli_op, (sub_op, rows_pair)))
            return steps_2q

        if gd.is_noisy_gate and gd.is_single_qubit_gate:
            if not ts:
                return []
            return [(self._masked_pauli_op, (op, (np.unique(qubit_targets(ts)),)))]

        if name in _CORRELATED:
            q_rows = np.unique(qubit_targets(ts))
            if len(q_rows) == 0:
                return [(self._bare, (op,))]
            return [(self._correlated_error, (op, q_rows))]

        raise NotImplementedError(str(op))

    def _compile_live_noisy_op(self, op: stim.CircuitInstruction) -> list[_Step]:
        """Compile a side-effect-free live noisy instruction for ``interactive_do``."""
        gd = stim.gate_data(op.name)
        name = gd.name
        ts = op.targets_copy()
        args = op.gate_args_copy()
        if name in _HERALDED:
            return [(self._bare, (op,))]
        if gd.produces_measurements:
            return self._compile_measure(name, ts, args, None, ref=None)
        if gd.is_single_qubit_gate:
            if not ts:
                return []
            return [(self._masked_pauli_op, (op, (np.unique(qubit_targets(ts)),)))]
        if gd.is_two_qubit_gate:
            groups = [(ts[i].value, ts[i + 1].value) for i in range(0, len(ts), 2)]
            return [
                (
                    self._masked_pauli_op,
                    (
                        _sub_instruction(op.name, ts, args, "", run, 2),
                        (_rows_of(groups, run, 0), _rows_of(groups, run, 1)),
                    ),
                )
                for run in _layers(groups)
            ]
        if name in _CORRELATED:
            q_rows = np.unique(qubit_targets(ts))
            if len(q_rows) == 0:
                return [(self._bare, (op,))]
            return [(self._correlated_error, (op, q_rows))]
        raise NotImplementedError(str(op))

    def _compile_measure(
        self,
        name: str,
        ts: Sequence[stim.GateTarget],
        args: Sequence[float],
        params: LeakageParams | None,
        ref: list[bool] | None,
    ) -> list[_Step]:
        is_flag = (
            isinstance(params, LeakageMeasurementParams) and params.targets is None
        )
        if name not in _MEAS or (params is not None and not is_flag):
            raise NotImplementedError(f"{name}")
        basis, has_m, has_r = _MEAS[name]
        if has_m and ref is not None:
            ref.extend(bool(t.is_inverted_result_target) for t in ts)
        p_flip = float(args[0]) if args else 0.0
        reset_name = "R" if basis == "Z" else "RX"
        steps: list[_Step] = []
        for run in _layers([(t.value,) for t in ts]):
            qs = [ts[i].value for i in run]
            reset_op = stim.CircuitInstruction(reset_name, qs) if has_r else None
            rows = np.array(qs, dtype=np.intp)
            if is_flag:
                assert isinstance(params, LeakageMeasurementParams)
                steps.append((self._measure_flag, (rows, basis, params, reset_op)))
            else:
                steps.append(
                    (self._measure, (rows, basis, has_m, p_flip, reset_op))
                )
        return steps

    def _compile_conditioned(
        self,
        op: stim.CircuitInstruction,
        gd: Any,
        name: str,
        ts: Sequence[stim.GateTarget],
        args: Sequence[float],
        params: LeakageConditioningParams,
        ref: Sequence[bool],
    ) -> list[_Step]:
        """Compile a non-pure-``U`` ``CONDITIONED_ON_*`` instruction."""
        cg, controls = params.args, params.targets
        width = 1 if gd.is_single_qubit_gate else 2
        groups = [
            tuple(t.value if t.is_qubit_target else -1 for t in ts[i : i + width])
            for i in range(0, len(ts), width)
        ]

        twist = ""
        mode: Literal["noop", "pauli", "noise", "classical_pauli"]
        if not gd.is_unitary:
            mode = "noise"
        elif width == 1:
            cls = classify_1q(name)
            if cls is None or cls[0] != "I":
                raise NotImplementedError(str(op))
            twist = cls[1]
            mode = "noop" if twist == "" else "pauli"
        elif name == "II":
            mode = "noop"
        elif (
            name in _CLASSICAL_PAULI_GATES
            and bool(groups)
            and all(g[0] < 0 or g[1] < 0 for g in groups)
        ):
            mode = "classical_pauli"
        else:
            raise NotImplementedError(str(op))

        if not groups:
            return []

        if controls is not None:
            n_ctrl = len(controls)
            if len(groups) % n_ctrl != 0:
                raise ValueError(
                    f"{op}: target count is not a multiple of the tag's qubit count."
                )
            read: list[tuple[int, ...]] = [
                (controls[i % n_ctrl],) for i in range(len(groups))
            ]
            copies = len(groups) // n_ctrl
        else:
            read = list(groups)
            n_ctrl = len(groups)
            copies = 1

        has01 = any(0 in g or 1 in g for g in cg)
        flat = [q for g in groups for q in g if q >= 0] + (
            [q for g in read for q in g if q >= 0] if controls is not None else []
        )
        # Per the leakage-handler Repeated Qubit Targets convention (README.md),
        # conditioned noise channels evaluate 0/1 conditions once per group batch
        # before applying noise (matching CosetsideSimulator and MagicsideSimulator),
        # whereas conditioned unitaries with overlapping 0/1 targets step sequentially.
        # Insert TICK between copies for sequential semantics across all simulators.
        if controls is not None and not gd.is_unitary and copies > 1:
            chunks = [
                list(range(c * n_ctrl, (c + 1) * n_ctrl)) for c in range(copies)
            ]
        elif (
            gd.is_unitary
            and has01
            and len(groups) > 1
            and len(set(flat)) < len(flat)
        ):
            chunks = [[i] for i in range(len(groups))]
        else:
            chunks = [list(range(len(groups)))]

        tx, tz = "X" in twist, "Z" in twist
        tag = op.tag
        steps: list[_Step] = []
        for chunk in chunks:
            cond_rows = tuple(
                np.array([read[i][leg] for i in chunk], dtype=np.intp)
                for leg in range(len(cg))
            )
            apps: list[tuple[Any, ...]] = []
            if mode == "pauli":
                for run in _layers([groups[i] for i in chunk]):
                    orig = [chunk[j] for j in run]
                    q_rows = np.array([groups[i][0] for i in orig], dtype=np.intp)
                    apps.append((q_rows, np.array(run, dtype=np.intp)))
            elif mode == "noise":
                for run in _layers([groups[i] for i in chunk]):
                    orig = [chunk[j] for j in run]
                    sub_op = _sub_instruction(op.name, ts, args, tag, orig, width)
                    rows_tuple = tuple(
                        _rows_of(groups, orig, leg) for leg in range(width)
                    )
                    apps.append((sub_op, rows_tuple, np.array(run, dtype=np.intp)))
            elif mode == "classical_pauli":
                for run in _layers([groups[i] for i in chunk]):
                    double_cl = [
                        j
                        for j in run
                        if groups[chunk[j]][0] < 0 and groups[chunk[j]][1] < 0
                    ]
                    single_cl = [
                        j
                        for j in run
                        if (groups[chunk[j]][0] < 0) != (groups[chunk[j]][1] < 0)
                    ]
                    if double_cl:
                        orig_dc = [chunk[j] for j in double_cl]
                        dc_op = _sub_instruction(op.name, ts, args, tag, orig_dc, 2)
                        apps.append(("double", dc_op))
                    if single_cl:
                        orig_sc = [chunk[j] for j in single_cl]
                        sc_op = _sub_instruction(op.name, ts, args, tag, orig_sc, 2)
                        q_rows = np.array(
                            [max(groups[i]) for i in orig_sc], dtype=np.intp
                        )
                        pos = np.array(single_cl, dtype=np.intp)
                        twist_rel, c_tx, c_tz = _build_classical_twist(
                            name, ts, orig_sc, ref
                        )
                        apps.append(("single", sc_op, q_rows, pos, twist_rel, c_tx, c_tz))
            steps.append((self._conditioned, (cond_rows, cg, mode, tuple(apps), tx, tz)))
        return steps

    # ------------------------------------------------------------------ execution: plain ops
    @staticmethod
    def _bare(frame: MaskedFrame, op: stim.CircuitInstruction) -> None:
        frame.fs.do(op)

    def _skip_mask(self, rows: tuple[NDArray[np.intp], ...]) -> NDArray[Any]:
        assert self._L is not None
        if len(rows) == 1:
            return self._L[rows[0]]
        return self._L[rows[0]] | self._L[rows[1]]

    def _pauli_gate(
        self, frame: MaskedFrame, rows: NDArray[np.intp], twist_x: bool, twist_z: bool
    ) -> None:
        if not self._pauli_to_frame:
            return
        assert self._L is not None
        mask = (
            _inv(self._L[rows], frame.tail_mask)
            if self._mask_unitaries
            else frame.ones(len(rows))
        )
        frame.add_pauli(rows, mask, twist_x, twist_z)

    def _unitary(
        self,
        frame: MaskedFrame,
        op: stim.CircuitInstruction,
        rows: tuple[NDArray[np.intp], ...],
        twist_x: bool,
        twist_z: bool,
    ) -> None:
        skip = self._skip_mask(rows)
        if not self._mask_unitaries:
            skip = np.zeros_like(skip)
        frame.do_unitary(op, rows, skip)
        if self._pauli_to_frame and (twist_x or twist_z):
            frame.add_pauli(rows[0], _inv(skip, frame.tail_mask), twist_x, twist_z)

    def _masked_pauli_op(
        self,
        frame: MaskedFrame,
        op: stim.CircuitInstruction,
        rows: tuple[NDArray[np.intp], ...],
    ) -> None:
        frame.do_pauli_op(op, rows, self._skip_mask(rows))

    def _classical_pauli_op(
        self,
        frame: MaskedFrame,
        op: stim.CircuitInstruction,
        q_rows: NDArray[np.intp],
        twist_idx: NDArray[np.intp],
        twist_x: bool,
        twist_z: bool,
    ) -> None:
        assert self._L is not None
        skip = self._L[q_rows]
        frame.do_pauli_op(op, (q_rows,), skip)
        if self._pauli_to_frame and len(twist_idx) > 0:
            frame.add_pauli(
                q_rows[twist_idx],
                _inv(skip[twist_idx], frame.tail_mask),
                twist_x,
                twist_z,
            )

    def _correlated_error(
        self, frame: MaskedFrame, op: stim.CircuitInstruction, rows: NDArray[np.intp]
    ) -> None:
        assert self._L is not None
        skip = np.bitwise_or.reduce(self._L[rows], axis=0)
        frame.do_pauli_op(op, (rows,), skip)

    def _leakage_swap(
        self,
        frame: MaskedFrame,
        op: stim.CircuitInstruction,
        a: NDArray[np.intp],
        b: NDArray[np.intp],
    ) -> None:
        assert self._L is not None
        frame.fs.do(op)
        for arr in (frame.Px, frame.Pz, self._L, *self._Lv.values()):
            arr[a], arr[b] = arr[b], arr[a]

    def _measure(
        self,
        frame: MaskedFrame,
        rows: NDArray[np.intp],
        basis: Literal["X", "Z"],
        has_m: bool,
        p_flip: float,
        reset_op: stim.CircuitInstruction | None,
    ) -> None:
        if has_m:
            frame.read()
            flips = frame.total(rows, basis)
            if p_flip > 0.0:
                flips = flips ^ frame.bernoulli(len(rows), p_flip)
            frame.append(flips)
            if reset_op is None:
                frame.kick(rows, basis)
        if reset_op is not None:
            frame.reset(reset_op, rows)

    def _measure_flag(
        self,
        frame: MaskedFrame,
        rows: NDArray[np.intp],
        basis: Literal["X", "Z"],
        params: LeakageMeasurementParams,
        reset_op: stim.CircuitInstruction | None,
    ) -> None:
        assert self._L is not None
        k = len(rows)
        leaked = self._L[rows]
        any_leaked = bool(leaked.any())
        frame.read()
        v = frame.total(rows, basis)
        p0, p1 = params.p0, params.p1
        if p0 <= 0.0 and p1 >= 1.0:
            out = v
        else:
            out = (v & frame.bernoulli(k, p1)) | (~v & frame.bernoulli(k, p0))
        if any_leaked:
            out = out & ~leaked
            probs = params.prob_for_input_state
            for level, plane in self._Lv.items():
                p = probs.get(level, 0.0)
                if p > 0.0:
                    at_level = plane[rows]
                    if bool(at_level.any()):
                        out |= at_level & frame.bernoulli(k, p)
        frame.append(out)
        if reset_op is None:
            frame.kick(rows, basis)
        else:
            frame.reset(reset_op, rows)
        if any_leaked:
            frame.randomize(rows, leaked, True, True)

    def _mpad_measure(
        self,
        frame: MaskedFrame,
        rows: NDArray[np.intp],
        params: LeakageMeasurementParams,
    ) -> None:
        assert self._L is not None
        k = len(rows)
        probs = params.prob_for_input_state
        out = frame.zeros(k)
        if 0 in probs or 1 in probs:
            x = self._inspect(frame, rows)
            unleaked = _inv(self._L[rows], frame.tail_mask)
            p0 = probs.get(0, 0.0)
            p1 = probs.get(1, 0.0)
            if p0 > 0.0:
                out |= unleaked & ~x & frame.bernoulli(k, p0)
            if p1 > 0.0:
                out |= x & frame.bernoulli(k, p1)
        for level, plane in self._Lv.items():
            p = probs.get(level, 0.0)
            if p > 0.0:
                at_level = plane[rows]
                if bool(at_level.any()):
                    out |= at_level & frame.bernoulli(k, p)
        frame.append(out)

    # ------------------------------------------------------------------ execution: state tags
    def _inspect(self, frame: MaskedFrame, rows: NDArray[np.intp]) -> NDArray[Any]:
        """Projective Z inspection of unleaked qubit rows (classical sentinels skipped)."""
        assert self._L is not None
        tm = frame.tail_mask
        if bool((rows >= 0).all()):
            frame.read()
            x = frame.total(rows, "Z") & _inv(self._L[rows], tm)
            uniq = np.unique(rows)
            frame.kick(uniq, "Z", _inv(self._L[uniq], tm))
            return x
        out = frame.zeros(len(rows))
        q_mask = rows >= 0
        if bool(q_mask.any()):
            q_rows = rows[q_mask]
            frame.read()
            out[q_mask] = frame.total(q_rows, "Z") & _inv(self._L[q_rows], tm)
            uniq = np.unique(q_rows)
            frame.kick(uniq, "Z", _inv(self._L[uniq], tm))
        return out

    def _match_qubits(
        self,
        frame: MaskedFrame,
        rows: NDArray[np.intp],
        key: int | str,
        inspected: NDArray[Any] | None,
        tail_mask: NDArray[Any] | None,
    ) -> NDArray[Any]:
        assert self._L is not None
        if key == "U":
            return _inv(self._L[rows], tail_mask)
        if key == 0:
            assert inspected is not None
            return _inv(self._L[rows] | inspected, tail_mask)
        if key == 1:
            assert inspected is not None
            return _inv(self._L[rows], tail_mask) & inspected
        assert isinstance(key, int)
        plane = self._Lv.get(key)
        return frame.zeros(len(rows)) if plane is None else plane[rows]

    def _match(
        self,
        frame: MaskedFrame,
        rows: NDArray[np.intp],
        key: int | str,
        inspected: NDArray[Any] | None,
    ) -> NDArray[Any]:
        tm = frame.tail_mask
        if bool((rows >= 0).all()):
            return self._match_qubits(frame, rows, key, inspected, tm)
        out = frame.zeros(len(rows))
        cl_mask = rows < 0
        if key in ("U", 0, 1):
            out[cl_mask] = frame.ones(int(np.count_nonzero(cl_mask)))
        q_mask = ~cl_mask
        if bool(q_mask.any()):
            q_insp = None if inspected is None else inspected[q_mask]
            out[q_mask] = self._match_qubits(frame, rows[q_mask], key, q_insp, tm)
        return out

    def _conditioned(
        self,
        frame: MaskedFrame,
        cond_rows: tuple[NDArray[np.intp], ...],
        cg: tuple[tuple[int | str, ...], ...],
        mode: Literal["noop", "pauli", "noise", "classical_pauli"],
        applications: tuple[tuple[Any, ...], ...],
        twist_x: bool,
        twist_z: bool,
    ) -> None:
        inspected = [
            self._inspect(frame, rows) if (0 in g or 1 in g) else None
            for rows, g in zip(cond_rows, cg)
        ]
        if mode == "noop":
            return
        cond = frame.zeros(len(cond_rows[0]))
        if len(cg) == 1:
            for key in cg[0]:
                cond |= self._match(frame, cond_rows[0], key, inspected[0])
        else:
            for k0, k1 in zip(cg[0], cg[1]):
                cond |= self._match(
                    frame, cond_rows[0], k0, inspected[0]
                ) & self._match(frame, cond_rows[1], k1, inspected[1])
        tm = frame.tail_mask
        if mode == "pauli":
            if self._pauli_to_frame:
                for q_rows, pos in applications:
                    frame.add_pauli(q_rows, cond[pos], twist_x, twist_z)
        elif mode == "noise":
            for sub_op, rows_tuple, pos in applications:
                frame.do_pauli_op(sub_op, rows_tuple, _inv(cond[pos], tm))
        else:
            for entry in applications:
                if entry[0] == "double":
                    frame.fs.do(entry[1])
                else:
                    _, sub_op, q_rows, pos, twist_rel, c_tx, c_tz = entry
                    c = cond[pos]
                    frame.do_pauli_op(sub_op, (q_rows,), _inv(c, tm))
                    if self._pauli_to_frame and len(twist_rel) > 0:
                        frame.add_pauli(
                            q_rows[twist_rel], c[twist_rel], c_tx, c_tz
                        )

    def _controlled_error(
        self,
        frame: MaskedFrame,
        t0: NDArray[np.intp],
        t1: NDArray[np.intp],
        params: LeakageControlledErrorParams,
    ) -> None:
        for level, branches in params.args_by_input_state.items():
            plane = self._Lv.get(level)
            if plane is None:
                continue
            remaining = plane[t0]
            if not bool(remaining.any()):
                continue
            for pauli, hit in self._branches(frame, remaining, branches):
                frame.add_pauli(t1, hit, pauli in ("X", "Y"), pauli in ("Y", "Z"))

    @staticmethod
    def _branches(
        frame: MaskedFrame,
        remaining: NDArray[Any],
        branches: Sequence[tuple[Any, float]],
    ) -> Iterator[tuple[Any, NDArray[Any]]]:
        """Sample mutually exclusive branch outcomes inside the packed ``remaining`` mask."""
        if not bool(remaining.any()):
            return
        nonzero = [(out, float(p)) for out, p in branches if p > 0.0]
        if not nonzero:
            return
        total_p = math.fsum(p for _, p in nonzero)
        tol = 4 * len(nonzero) * float(np.finfo(float).eps)
        sum_is_one = abs(total_p - 1.0) <= tol
        scale = max(1.0, total_p)
        last_idx = len(nonzero) - 1
        spent: list[float] = []
        for idx, (out, p) in enumerate(nonzero):
            if not bool(remaining.any()):
                break
            left = scale - math.fsum(spent)
            if left <= 0.0 or p >= left or (idx == last_idx and sum_is_one):
                hit = remaining
                remaining = np.zeros_like(remaining)
            else:
                prob = max(0.0, min(1.0, p / left))
                hit = remaining & frame.bernoulli(len(remaining), prob)
                remaining = remaining & ~hit
            spent.append(p)
            if bool(hit.any()):
                yield out, hit

    def _transition(
        self,
        frame: MaskedFrame,
        legs: tuple[NDArray[np.intp], ...],
        params: LeakageTransition1Params | LeakageTransition2Params,
    ) -> None:
        width = len(legs)
        by_in = params.args_by_input_state
        inspected: list[NDArray[Any] | None] = [None] * width
        for leg in range(width):
            if any((key[leg] if width == 2 else key) in (0, 1) for key in by_in):
                inspected[leg] = self._inspect(frame, legs[leg])
        todo: list[
            tuple[tuple[int | str, ...], tuple[tuple[Any, float], ...], NDArray[Any]]
        ] = []
        for in_key, transitions in by_in.items():
            keys: tuple[int | str, ...] = in_key if width == 2 else (in_key,)
            eligible = self._match(frame, legs[0], keys[0], inspected[0])
            if width == 2:
                eligible = eligible & self._match(
                    frame, legs[1], keys[1], inspected[1]
                )
            todo.append((keys, transitions, eligible))
        effects: list[dict[str, NDArray[Any]]] = [{} for _ in range(width)]
        for keys, transitions, eligible in todo:
            for out, hit in self._branches(frame, eligible, transitions):
                outs = out if width == 2 else (out,)
                for leg in range(width):
                    self._record_output(
                        legs[leg], keys[leg], outs[leg], hit, effects[leg]
                    )
        for leg in range(width):
            if effects[leg]:
                self._apply_effects(frame, legs[leg], effects[leg])

    def _record_output(
        self,
        rows: NDArray[np.intp],
        in_key: int | str,
        out: Any,
        hit: NDArray[Any],
        effects: dict[str, NDArray[Any]],
    ) -> None:
        assert self._L is not None
        out_key = str(out)
        if out_key == str(in_key):
            return
        not_hit = ~hit
        for plane in self._Lv.values():
            plane[rows] &= not_hit
        entry = _OUTPUT_EFFECT_TABLE.get(out_key)
        if entry is None:
            self._Lv[int(out_key)][rows] |= hit
            self._L[rows] |= hit
            return
        self._L[rows] &= not_hit
        reset_always, reset_if_leaked, set_one, depolarize, pauli, rand_v = entry
        names: list[str] = []
        if reset_always or (reset_if_leaked and in_key not in (0, 1, "U")):
            names.append("zero")
        if set_one:
            names.append("one")
        if depolarize:
            names.append("depolarize")
        if rand_v:
            names.extend(("rand_x", "rand_phase"))
        for nm in names:
            prev = effects.get(nm)
            effects[nm] = hit if prev is None else (prev | hit)
        if pauli is not None:
            prev = effects.get(pauli)
            effects[pauli] = hit if prev is None else (prev ^ hit)

    @staticmethod
    def _apply_effects(
        frame: MaskedFrame,
        rows: NDArray[np.intp],
        effects: dict[str, NDArray[Any]],
    ) -> None:
        """Apply accumulated transition side effects in canonical order."""
        for nm, one in (("zero", False), ("one", True)):
            mask = effects.get(nm)
            if mask is not None:
                frame.set_x(rows, mask, one)
                frame.randomize(rows, mask, False, True)
        mask = effects.get("depolarize")
        if mask is not None:
            frame.randomize(rows, mask, True, True)
        for nm, x, z in (
            ("pauli_x", True, False),
            ("pauli_y", True, True),
            ("pauli_z", False, True),
        ):
            mask = effects.get(nm)
            if mask is not None:
                frame.add_pauli(rows, mask, x, z)
        for nm, x, z in (("rand_x", True, False), ("rand_phase", False, True)):
            mask = effects.get(nm)
            if mask is not None:
                frame.randomize(rows, mask, x, z)
