from collections.abc import Iterable
from typing import Literal

import numpy as np
import stim  # type: ignore[import-untyped]

from stimside._flip.masked_frame import MaskedFrame
from stimside._flip.sync_reference import compute_sync_reference
from stimside.op_handlers.abstract_op_handler import CompiledOpHandler
from stimside.util.circuit import apply_coords_op, check_replay, unroll_circuit
from stimside.util.circuit_ir import CircuitIR, build_ir
from stimside.util.known_states import compute_known_states_uint8
from stimside.util.numpy_types import Bool1DArray, Bool2DArray
from stimside.util.stim_workarounds import broadcast_pauli_errors
from stimside.util.unleaked_to_leaked import UnleakedToLeakedRecordsMixin


def _bit_transpose_swar(df_pack: np.ndarray, batch_size: int) -> np.ndarray:
    """Fast 64-bit SWAR 8x8 bit-transpose from (num_items, ceil(batch_size/8))
    to (batch_size, ceil(num_items/8)) little-endian bit-packed uint8.
    """
    num_items, b_bytes = df_pack.shape
    d_bytes = (num_items + 7) // 8
    if num_items == 0 or batch_size == 0:
        return np.zeros((batch_size, d_bytes), dtype=np.uint8)
    if num_items % 8 != 0:
        padded = np.zeros((d_bytes * 8, b_bytes), dtype=np.uint8)
        padded[:num_items, :] = df_pack
    else:
        padded = df_pack
    blocks = np.ascontiguousarray(
        padded.reshape(d_bytes, 8, b_bytes).transpose(2, 0, 1)
    )
    x = blocks.view(np.uint64)
    t = (x ^ (x >> np.uint64(7))) & np.uint64(0x00AA00AA00AA00AA)
    x = x ^ t ^ (t << np.uint64(7))
    t = (x ^ (x >> np.uint64(14))) & np.uint64(0x0000CCCC0000CCCC)
    x = x ^ t ^ (t << np.uint64(14))
    t = (x ^ (x >> np.uint64(28))) & np.uint64(0x00000000F0F0F0F0)
    x = x ^ t ^ (t << np.uint64(28))
    out = (
        x.view(np.uint8)
        .reshape(b_bytes, d_bytes, 8)
        .transpose(0, 2, 1)
        .reshape(b_bytes * 8, d_bytes)
    )
    return out[:batch_size, :]


def _as_static_reference(static_ref: object, num_measurements: int) -> np.ndarray:
    """Validate and return a 1D boolean reference sample without copying when ready."""
    if (
        isinstance(static_ref, np.ndarray)
        and static_ref.dtype == np.bool_
        and static_ref.ndim == 1
    ):
        ref = static_ref
    else:
        ref = np.asarray(static_ref, dtype=np.bool_)
        if ref.ndim != 1:
            raise ValueError(
                f"compiled_op_handler.static_reference must be 1D, got shape {ref.shape}."
            )
    if len(ref) != num_measurements:
        raise ValueError(
            f"compiled_op_handler.static_reference length ({len(ref)}) does not match "
            f"circuit.num_measurements ({num_measurements})."
        )
    return ref


class FlipsideSimulator(UnleakedToLeakedRecordsMixin):
    """A fast and convenient correlated error simulator based on stim.FlipSimulator.

    Inherits the advantages and disadvantages of a flip simulator:
     - much faster than a tableau simulator (O(1) cost for gates, rather than O(?))
     - restricted by default to Pauli errors (no Clifford errors, no skipped gates);
       with `LeakageUint8Flip(skip_leaked_gates=True)`, leaked qubits skip untagged
       gates via a masked Pauli frame on certified CSS-type circuits.

    The FlipsideSimulator has three major additions over the stim.FlipSimulator:
    1. Extra methods and state to help use a FlipSimulator:
        Methods include those for making and using random bitmasks, broadcasting Pauli errors, etc.
            (These methods are typically candidates for eventually being put into the FlipSimulator)
        State includes tracking the qubit coordinate for use in implementing errors

    2. Additional information regarding the circuit being simulated, particularly:
        - The qubit coordinates (including the effects of SHIFT_COORDS)
            This lets the simulator infer where qubits are, allowing behaviour (like errors)
            to depend on location. (See CompiledOpHandler for a way of adding such behaviour)
        - The 'known states' of the qubits in the circuit:
            This is a record of all locations in the circuit where we can infer the single qubit state,
            which is not usually possible for a flip simulator. Basically, this amounts to all places
            where qubits are known to be unentangled, such as immediately next to M and R operations.
            We compute that actual known state using the reference sample for the circuit.

    3. CompiledOpHandler, which let the simulator implement more complex behaviours:
        Lets the simulator hold configurable state, and provides an easy way of registering
        repeatable behaviours that depend on the capabilities provides above.

        We take a CompiledOpHandler rather than a OpHandler that we then compile to try
        to simplify the class and to encourage users not to do any slow work inside the simulator.
        You are of course free to implement a CompiledOpHandler by hand rather than by making a
        OpHandler, especially when you're using the simulator outside `sinter.collect`

        We take a CompiledOpHandler at all in order to help guide the dividing line between the
        simulator itself and the custom behaviour the user wants. Two rules of thumb are:
         - everything that could one day be included in the stim.FlipSimulator is in the FlipsideSimulator,
         - everything that is hardware or noise model dependent is in the CompiledOpHandler
    """

    def __init__(
        self,
        circuit: stim.Circuit,
        *,
        compiled_op_handler: CompiledOpHandler["FlipsideSimulator"],
        batch_size: int,
        compute_known_states: bool = True,
        disable_stabilizer_randomization: bool = False,
        seed: int | None = None,
        record_unleaked_to_leaked: bool = False,
    ) -> None:
        """Initialize FlipsideSimulator.

        Args:
            circuit: The Stim circuit to simulate.
            compiled_op_handler: Compiled handler for custom/noisy operations.
            batch_size: Number of shots to simulate in parallel.
            compute_known_states: Whether to precompute noiseless known Pauli states.
            disable_stabilizer_randomization: Disable random stabilizer initialization in FlipSimulator.
            seed: Optional RNG seed.
            record_unleaked_to_leaked: If True, record only transitions from an unleaked
                state (state < 2, i.e., U, 0, 1) to a leaked state (state >= 2) for each shot.
                Each transition is labeled by its 0-based unrolled circuit instruction index
                (`op_idx` into `unroll_circuit(circuit)`, with REPEAT blocks unrolled).
        """

        if isinstance(batch_size, bool) or not isinstance(batch_size, (int, np.integer)) or int(batch_size) <= 0:
            raise ValueError(f"batch_size must be a positive integer, got {batch_size!r}")
        batch_size = int(batch_size)
        needs_masked_frame = bool(getattr(compiled_op_handler, "needs_masked_frame", False))
        if needs_masked_frame and disable_stabilizer_randomization:
            raise ValueError(
                "disable_stabilizer_randomization=True is not supported with a "
                "masked-frame (skip-gate) op handler."
            )
        if needs_masked_frame:
            handler_nq = getattr(compiled_op_handler, "num_qubits", None)
            if handler_nq is not None and int(handler_nq) != circuit.num_qubits:
                raise ValueError(
                    f"compiled_op_handler was compiled for num_qubits={int(handler_nq)}, "
                    f"but circuit has num_qubits={circuit.num_qubits}."
                )
            handler_bs = getattr(compiled_op_handler, "batch_size", None)
            if handler_bs is not None and int(handler_bs) != batch_size:
                raise ValueError(
                    f"compiled_op_handler was compiled for batch_size={int(handler_bs)}, "
                    f"but simulator batch_size={batch_size}."
                )
        static_ref = getattr(compiled_op_handler, "static_reference", None)
        if static_ref is not None:
            _as_static_reference(static_ref, circuit.num_measurements)

        build_known = bool(compute_known_states) and not needs_masked_frame
        self.circuit = circuit
        # One IR per simulator, built now for the known states, else on first use (`_ir`).
        self._ir_cache: CircuitIR | None = build_ir(circuit) if build_known else None
        self._unrolled_ops: list[stim.CircuitInstruction] = (
            unroll_circuit(circuit)
            if self._ir_cache is None
            else [instr.op for instr in self._ir_cache.instrs]
        )
        if needs_masked_frame:
            handler_ops = getattr(compiled_op_handler, "num_instructions", None)
            if handler_ops is not None and int(handler_ops) != len(self._unrolled_ops):
                raise ValueError(
                    f"compiled_op_handler was compiled for {int(handler_ops)} unrolled "
                    f"instructions, but circuit has {len(self._unrolled_ops)}."
                )
        self.num_qubits = circuit.num_qubits

        self.seed = seed
        self.record_unleaked_to_leaked = bool(record_unleaked_to_leaked)
        self._unleaked_to_leaked_events: list[list[int]] = (
            [[] for _ in range(batch_size)]
            if self.record_unleaked_to_leaked
            else []
        )

        self._flip_simulator = stim.FlipSimulator(
            batch_size=batch_size,
            disable_stabilizer_randomization=disable_stabilizer_randomization,
            num_qubits=self.num_qubits,
            seed=self.seed,
        )
        self.masked_frame: MaskedFrame | None = (
            MaskedFrame(self._flip_simulator, self.num_qubits, batch_size)
            if needs_masked_frame
            else None
        )

        self.np_rng = np.random.default_rng(seed=seed)
        self._reference_sample: np.ndarray | None = None
        # measurement index of a Z-collapsing MPAD -> (reference Z value, collapsed here) per target
        self._mpad_ref_z: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        # unrolled op index of an op that reads/resets Z values -> ({qubit: reference Z value, None if
        # superposed}, qubits collapsed here)
        self._op_ref_z: dict[int, tuple[dict[int, bool | None], list[int]]] = {}
        # (detector, observable) offsets vs stim's reference sample; None entry = all zero
        self._ref_offsets: tuple[np.ndarray | None, np.ndarray | None] | None = None

        self.qubit_coords: dict[int, list[float]] = {}
        self.qubit_tags: dict[int, str] = {}
        self.coords_shifts: list[float] = []

        self.compiled_op_handler = compiled_op_handler

        if build_known:
            self._known_states_uint8: np.ndarray | None = compute_known_states_uint8(
                self.circuit, ir=self._ir
            )
        else:
            self._known_states_uint8 = None

        self._circuit_time = 0
        self._used_interactively = False

    @property
    def _ir(self) -> CircuitIR:
        if self._ir_cache is None:
            self._ir_cache = build_ir(self.circuit)
        return self._ir_cache

    def _precompute_sync_reference(self) -> None:
        if self._reference_sample is not None:
            return
        static_ref = getattr(self.compiled_op_handler, "static_reference", None)
        if static_ref is not None:
            self._reference_sample = _as_static_reference(
                static_ref, self.circuit.num_measurements
            )
            self._mpad_ref_z = {}
            self._op_ref_z = {}
            return
        self._reference_sample, self._mpad_ref_z, self._op_ref_z = compute_sync_reference(
            self.num_qubits, compiled_op_handler=self.compiled_op_handler, ir=self._ir
        )

    @property
    def ref_measurements(self) -> np.ndarray:
        self._precompute_sync_reference()
        assert self._reference_sample is not None
        return self._reference_sample

    ############################################################################
    # Public methods without running interactively
    ############################################################################

    def run(self) -> list[np.ndarray] | None:
        """Run the simulator and populate with data.

        When `record_unleaked_to_leaked=True`, returns a list of length `batch_size`
        where element `b` is a 1D `np.ndarray` (`dtype=np.int64`) of the unrolled
        circuit operation indices (`op_idx` into `unroll_circuit(circuit)`) where an
        unleaked-to-leaked transition occurred in shot `b`.
        """
        if self._used_interactively or self._circuit_time != 0:
            raise ValueError(
                "FlipsideSimulator is not in a clean state as it has been used interactively."
                "Use .clear() to prepare the simulator for a new run. "
            )
        for op in self._unrolled_ops:
            self._do_instruction(op)
        if self.record_unleaked_to_leaked:
            return self.get_unleaked_to_leaked_records()
        return None

    def clear(self):
        """clear the simulator so it can be reused.

        This is performance critical, as it's going to be used by the sampler before every batch.
        Avoid just recreating the simulator, we shouldn't have to redo any configuration steps here
        """
        self._flip_simulator.clear()
        if self.masked_frame is not None:
            self.masked_frame.clear()

        # clear qubit coords, as these can change during the circuit
        self.qubit_coords: dict[int, list[float]] = {}
        self.qubit_tags: dict[int, str] = {}
        self.coords_shifts: list[float] = []

        self.compiled_op_handler.clear()

        if self.record_unleaked_to_leaked:
            self._unleaked_to_leaked_events = [
                [] for _ in range(self.batch_size)
            ]

        self._circuit_time = 0
        self._used_interactively = False

    def get_current_circuit_time(self) -> int:
        return self._circuit_time

    ############################################################################
    # flip simulator lookthrough methods
    ############################################################################
    @property
    def batch_size(self):
        return self._flip_simulator.batch_size

    @property
    def num_measurements(self) -> int:
        return int(self.circuit.num_measurements)

    @property
    def num_detectors(self) -> int:
        return int(self.circuit.num_detectors)

    @property
    def num_observables(self) -> int:
        return int(self.circuit.num_observables)

    def get_detector_flips(self, *args, bit_packed: bool = False, **kwargs):
        """Detector-major ``(num_detectors, batch_size)``; with ``bit_packed=True``,
        shot-major ``(batch_size, ceil(num_detectors / 8))``."""
        return self._get_flips(
            self._flip_simulator.get_detector_flips,
            self._stim_reference_offsets()[0],
            self._flip_simulator.num_detectors,
            "detector_index",
            *args,
            bit_packed=bit_packed,
            **kwargs,
        )

    def _stim_reference_offsets(self) -> tuple[np.ndarray | None, np.ndarray | None]:
        """Per-circuit (detector, observable) values of this simulator's reference sample
        relative to stim's reference sample (None if all zero).

        Flip-frame detectors are relative to `ref_measurements`; XORing these offsets makes them
        relative to stim's reference sample, as in TablesideSimulator and CosetsideSimulator. They
        are nonzero only where the two reference samples disagree on a detector's parity (e.g.
        non-deterministic detectors, or 0/1-keyed MPAD[LEAKAGE_MEASUREMENT] collapses).
        """
        if self._ref_offsets is None:
            ref = self.circuit.compile_m2d_converter().convert(
                measurements=self.ref_measurements[None, :], append_observables=True
            )[0]
            det, obs = ref[: self.circuit.num_detectors], ref[self.circuit.num_detectors :]
            self._ref_offsets = (det if det.any() else None, obs if obs.any() else None)
        return self._ref_offsets

    def _get_flips(self, getter, offset, num_items: int, item_key: str, *args, bit_packed: bool = False, **kwargs):
        item_idx = kwargs.get(item_key)
        inst_idx = kwargs.get("instance_index")
        if bit_packed and not args and not kwargs:
            raw_packed = getter(bit_packed=True)
            out = _bit_transpose_swar(raw_packed, self.batch_size)
            if offset is not None:
                out ^= np.packbits(offset[: len(raw_packed)], bitorder="little")
            return out
        out = getter(*args, bit_packed=False, **kwargs)
        if offset is not None:
            active_offset = offset[:num_items]
            if item_idx is not None:
                out ^= active_offset[item_idx]
            elif inst_idx is not None:
                out ^= active_offset[: len(out)]
            else:
                out ^= active_offset[: len(out), None]
        if bit_packed:
            return np.array(int(bool(out)), dtype=np.uint8) if out.ndim == 0 else np.packbits(out, axis=-1, bitorder="little")
        return out

    def get_measurement_flips(self, *args, **kwargs):
        return self._flip_simulator.get_measurement_flips(*args, **kwargs)

    def get_final_measurement_records(self) -> np.ndarray:
        """Return measurement records of shape (batch_size, num_measurements done so far)."""
        self._precompute_sync_reference()
        assert self._reference_sample is not None
        flips = self.get_measurement_flips()
        return np.logical_xor(self._reference_sample[: len(flips), None], flips).T

    def get_observable_flips(self, *args, bit_packed: bool = False, **kwargs):
        """Observable-major ``(num_observables, batch_size)``; with ``bit_packed=True``,
        shot-major ``(batch_size, ceil(num_observables / 8))``."""
        return self._get_flips(
            self._flip_simulator.get_observable_flips,
            self._stim_reference_offsets()[1],
            self._flip_simulator.num_observables,
            "observable_index",
            *args,
            bit_packed=bit_packed,
            **kwargs,
        )

    def broadcast_pauli_errors(
        self, error_mask: Bool2DArray, p: float, pauli: Literal["X", "Y", "Z"] = "X"
    ):
        """Apply errors in parallel over qubits and simulation instances.

        Args:
            error_mask: a 2D bool array with the same shape as the simulator flip states
                i.e. (self.max_qubit_idx, self.old_leakage_flip_simulator.batch_size)
                An error will be applied to qubit q in instance k if
                    error_mask[q, k] == True
            p: An optional probability to keep each True value in error_mask
                i.e. each bool in error mask is AND'd with a bool that is True with probability p
            pauli: which Pauli error to broadcast over the flip states
                'Z' applied Pauli Z flips, 'X' applies Pauli X flips
                'Y' applies both Pauli Z and X flips
        """
        if p <= 0.0 or not np.any(error_mask):
            return error_mask
        broadcast_pauli_errors(
            self._flip_simulator, pauli=pauli, mask=error_mask, p=p, np_rng=self.np_rng
        )
        return error_mask

    def do_on_flip_simulator(
        self, obj: stim.Circuit | stim.CircuitInstruction | stim.CircuitRepeatBlock
    ):
        self._flip_simulator.do(obj=obj)

    def append_measurement_flips(self, measurement_flip_data: np.ndarray):
        self._flip_simulator.append_measurement_flips(
            measurement_flip_data=measurement_flip_data
        )

    ############################################################################
    # known states methods:
    ############################################################################

    _PAULI_TO_UINT8_CODE = {"X": 1, "Y": 3, "Z": 5}

    def _get_clean_known_states(
        self, pauli: Literal["X", "Y", "Z"], *, circuit_time: int | None = None
    ) -> tuple[Bool1DArray, Bool1DArray]:
        """given circuit locations, return the state of the target under noiseless execution."""
        if self._known_states_uint8 is None:
            raise ValueError(
                "Can't access known_states when initialized with compute_known_states=False."
            )
        if circuit_time is None:
            circuit_time = self.get_current_circuit_time()
        row = self._known_states_uint8[circuit_time]
        code = self._PAULI_TO_UINT8_CODE[pauli]
        return (row == code, row == (code + 1))

    def _all_targets_in_known_state(
        self,
        targets: Iterable[int],
        pauli: Literal["X", "Y", "Z"],
        circuit_time: int | None = None,
    ) -> bool:
        """returns true if all targets are in a known state of the given pauli."""
        if self._known_states_uint8 is None:
            raise ValueError(
                "Can't access known_states when initialized with compute_known_states=False."
            )
        if circuit_time is None:
            circuit_time = self.get_current_circuit_time()
        row = self._known_states_uint8[circuit_time]
        code = self._PAULI_TO_UINT8_CODE[pauli]
        return all(row[int(t)] == code or row[int(t)] == (code + 1) for t in targets)

    def _get_current_known_state_masks(
        self, pauli: Literal["X", "Y", "Z"], *, circuit_time: int | None = None
    ) -> tuple[Bool2DArray, Bool2DArray]:
        """given circuit locations, return masks indicating the qubits known states.

        Returns two masks, for qubits found to be in the +1 and -1 eigenstate respectively

        Args:
            pauli: which pauli to filter the known state for

        Returns:
            Two bool fields of shape (num_qubits, batch_size):
                in_pP: in_pP[q, k] is True if the qubit q in instance k is in +P
                in_mP: in_pP[q, k] is True if the qubit q in instance k is in -P
        """
        if circuit_time is None:
            circuit_time = self.get_current_circuit_time()
        clean_plus, clean_minus = self._get_clean_known_states(
            pauli=pauli, circuit_time=circuit_time
        )
        clean_plus = clean_plus.reshape(-1, 1)
        clean_minus = clean_minus.reshape(-1, 1)

        xs, zs, _, _, _ = self._flip_simulator.to_numpy(
            output_xs=(pauli in ("Y", "Z")),
            output_zs=(pauli in ("X", "Y")),
        )
        match pauli:
            case "X":
                is_flipped = zs
            case "Y":
                is_flipped = np.logical_xor(xs, zs)
            case "Z":
                is_flipped = xs
            case _:
                raise ValueError("Unrecognised Pauli")

        is_not_flipped = np.logical_not(is_flipped)

        in_plus_clean = np.logical_and(clean_plus, is_not_flipped)
        in_plus_flipped = np.logical_and(clean_minus, is_flipped)
        in_minus_clean = np.logical_and(clean_minus, is_not_flipped)
        in_minus_flipped = np.logical_and(clean_plus, is_flipped)

        is_plus = np.logical_or(in_plus_clean, in_plus_flipped)
        is_minus = np.logical_or(in_minus_clean, in_minus_flipped)

        return is_plus, is_minus

    ############################################################################
    # do methods: run the simulation
    ############################################################################
    def interactive_do(
        self, this: stim.Circuit | stim.CircuitInstruction | stim.CircuitRepeatBlock, /
    ):
        """Do the next operation(s) of the circuit this simulator was constructed with.

        The reference sample, known states and 0/1 reference values are precomputed from that
        circuit, so `this` must continue it in order (REPEAT blocks unrolled), except that an untagged
        noisy gate (e.g. X_ERROR, M(p)) may have a different noise strength; else ValueError.

        Pass the circuit itself or consecutive parts of it, not `circuit.flattened()` (which drops
        SHIFT_COORDS, rewrites DETECTOR coordinates and can merge operations) or `circuit + more`
        (where stim can merge operations at the seam).
        """
        self._used_interactively = True
        self._do(this)

    def _do(
        self, this: stim.Circuit | stim.CircuitInstruction | stim.CircuitRepeatBlock, /
    ):
        if isinstance(this, stim.Circuit):
            for op in this:
                self._do(op)
        elif isinstance(this, stim.CircuitRepeatBlock):
            loop_body = this.body_copy()
            for _ in range(this.repeat_count):
                self._do(loop_body)
        elif isinstance(this, stim.CircuitInstruction):
            check_replay(
                this,
                self._unrolled_ops,
                self._circuit_time,
                "FlipsideSimulator",
                allow_extension=False,
            )
            self._do_instruction(this)
        else:
            raise NotImplementedError

    def _do_instruction(self, op: stim.CircuitInstruction):
        """for each instruction, update the state of the simulator."""
        apply_coords_op(op, self.qubit_coords, self.qubit_tags, self.coords_shifts)
        self.compiled_op_handler.handle_op(op=op, sss=self)
        self._circuit_time += 1

