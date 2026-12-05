"""Frame-exactness certificate for skip-gate leakage simulation.

``check_frame_exact(circuit)`` decides, in near-linear time in the number of unrolled
instruction targets, whether a tagged ``stim.Circuit`` lies in the fragment for which
sampling with Pauli frames only (all-zero reference, gates masked per shot) is exact
for every leak history under skip-gate leakage rules (untagged unitaries and noise
skip leaked qubits).

A pass guarantees exact sampling for every choice of tag probabilities. A fail means
"not certified" (sufficient condition, not necessary). Tag validation covers the union
of the tableau and flip tag grammars without modifying ``TAG_REGISTRY``.
``LEAKAGE_TRANSITION_Z`` parses but is always rejected (``UNSUPPORTED_TAG``); use
``LEAKAGE_TRANSITION_1``, which takes the same arguments.
"""

from __future__ import annotations

import dataclasses
import functools
from typing import Literal

import stim  # type: ignore[import-untyped]

from stimside.op_handlers.leakage_handlers.leakage_parameters import (
    LeakageConditioningParams,
    LeakageMeasurementParams,
    LeakageParams,
    LeakageSwapParams,
    LeakageTransitionZParams,
)
from stimside.op_handlers.leakage_handlers.tag_registry import (
    MAGIC_TAGS,
    TAG_REGISTRY,
    parse_leakage_tag,
)
from stimside.util.circuit import unroll_circuit

__all__ = [
    "MAX_REPORTED",
    "FrameExactnessError",
    "FrameExactnessReport",
    "Violation",
    "check_frame_exact",
    "classify_1q",
    "classify_2q",
    "gate_table",
    "is_pure_u_condition",
    "parse_leakage_tag_skip",
]

MAX_REPORTED: int = 20
_MAX_INSTR_TEXT: int = 90
_ANNOTATIONS: frozenset[str] = frozenset(
    {"TICK", "QUBIT_COORDS", "SHIFT_COORDS", "DETECTOR", "MPAD"}
)
_HERALDED: frozenset[str] = frozenset({"HERALDED_ERASE", "HERALDED_PAULI_CHANNEL_1"})
_PRODUCT_MEAS: frozenset[str] = frozenset({"MPP", "MXX", "MYY", "MZZ"})
_Y_BASIS: frozenset[str] = frozenset({"MY", "MRY", "RY"})
_GATE_TABLE_2Q: dict[str | None, str] = {
    "EQ": "equal labels",
    "NEQ": "unequal labels",
    "ANY": "no constraint",
    None: "reject",
}
_MSG_2Q_NON_CSS = (
    "two-qubit Clifford that mixes X-type and Z-type operators for every labelling"
)
_MSG_LTZ = (
    "LEAKAGE_TRANSITION_Z is not supported with skip_leaked_gates=True; use "
    "LEAKAGE_TRANSITION_1 with the same arguments (write R[LEAKAGE_TRANSITION_Z: ...] q "
    "as R q followed by I[LEAKAGE_TRANSITION_1: ...] q)"
)


# ---------------------------------------------------------------- gate classification
@functools.cache
def classify_1q(canonical_name: str) -> tuple[str, str] | None:
    """Classify a single-qubit Clifford by its action on X and Z, ignoring signs.

    Returns ``("I", twist)`` if X->+-X and Z->+-Z (a Pauli gate), ``("H", twist)`` if
    X->+-Z and Z->+-X (a Hadamard followed by the Pauli ``twist``), or ``None`` if the
    gate maps X or Z to Y. ``twist`` is one of ``""``, ``"X"``, ``"Z"``, or ``"XZ"``.
    """
    tableau = stim.Tableau.from_named_gate(canonical_name)
    if len(tableau) != 1:
        raise ValueError(
            f"Expected a single-qubit gate, got {len(tableau)}-qubit gate {canonical_name!r}."
        )
    xo, zo = tableau.x_output(0), tableau.z_output(0)
    sx, sz = xo.sign == -1, zo.sign == -1
    if xo[0] == 1 and zo[0] == 3:
        return "I", ("X" if sz else "") + ("Z" if sx else "")
    if xo[0] == 3 and zo[0] == 1:
        return "H", ("X" if sx else "") + ("Z" if sz else "")
    return None


@functools.cache
def classify_2q(canonical_name: str) -> str | None:
    """Classify a two-qubit Clifford by the label pairs that preserve operator types.

    For labels ``(a, b)``, the typed X operator on a qubit is X if its label is 0 and
    Z if its label is 1; typed Z is the other. A gate is admissible for ``(a, b)`` if
    it maps typed X (resp. Z) generators to products of typed X (resp. Z) operators
    with ``+1`` signs. Returns ``"EQ"`` (iff ``a == b``), ``"NEQ"`` (iff ``a != b``),
    ``"ANY"`` (all four pairs), or ``None``.
    """
    tableau = stim.Tableau.from_named_gate(canonical_name)
    if len(tableau) != 2:
        raise ValueError(
            f"Expected a two-qubit gate, got {len(tableau)}-qubit gate {canonical_name!r}."
        )
    image = {
        ("X", 0): tableau.x_output(0),
        ("X", 1): tableau.x_output(1),
        ("Z", 0): tableau.z_output(0),
        ("Z", 1): tableau.z_output(1),
    }
    if any(pauli.sign != 1 for pauli in image.values()):
        return None
    other = {"X": "Z", "Z": "X"}
    allowed: set[tuple[int, int]] = set()
    for a in (0, 1):
        for b in (0, 1):
            ok = True
            for typ in ("X", "Z"):
                letter = [typ if lab == 0 else other[typ] for lab in (a, b)]
                for k in (0, 1):
                    img = image[(letter[k], k)]
                    ok &= all("_XYZ"[img[m]] in ("_", letter[m]) for m in (0, 1))
            if ok:
                allowed.add((a, b))
    if allowed == {(0, 0), (1, 1)}:
        return "EQ"
    if allowed == {(0, 1), (1, 0)}:
        return "NEQ"
    if len(allowed) == 4:
        return "ANY"
    return None


def gate_table() -> dict[str, str]:
    """Return a fresh classification table covering every unitary Stim gate."""
    out: dict[str, str] = {}
    for name, gd in sorted(stim.gate_data().items()):
        if not gd.is_unitary:
            continue
        if gd.is_single_qubit_gate:
            cls = classify_1q(name)
            if cls is None:
                out[name] = "reject"
            else:
                label = "Pauli" if cls[0] == "I" else "Hadamard class"
                suffix = f", frame twist {cls[1]}" if cls[1] else ""
                out[name] = label + suffix
        elif gd.is_two_qubit_gate:
            out[name] = _GATE_TABLE_2Q[classify_2q(name)]
        else:
            out[name] = "reject"
    return out


# ---------------------------------------------------------------- tag parsing helpers
def parse_leakage_tag_skip(op: stim.CircuitInstruction) -> LeakageParams | None:
    """Parse a leakage tag using the union of tableau and flip tag grammars.

    Returns ``None`` for untagged instructions, non-leakage user tags, and valid
    ``LEAKAGE_DETECTOR`` annotations (whose registry parser returns ``None``).
    Raises ``ValueError`` for malformed or unknown leakage tags, wrong carrier gates,
    nonzero readout noise arguments, and whitespace-only empty ``: targets``.
    """
    tag = op.tag
    if not (tag.startswith("LEAKAGE") or tag.startswith("CONDITIONED_ON")):
        return None
    tdef = TAG_REGISTRY.get(tag.split(":", 1)[0].strip())
    sim: Literal["flip", "tableau"] = (
        "tableau" if (tdef is None or "tableau" in tdef.supported_simulators) else "flip"
    )
    params = parse_leakage_tag(op, simulator=sim)
    if params is not None and getattr(params, "targets", None) == ():
        raise ValueError(f"Tag '{tag}' must specify at least one target qubit.")
    return params


def is_pure_u_condition(params: LeakageConditioningParams) -> bool:
    """Return True iff ``params`` checks only that the op's own qubits are unleaked.

    Accepts ``CONDITIONED_ON_SELF: U`` (including duplicated ``U U``) and
    ``CONDITIONED_ON_PAIR: (U, U)`` (including duplicated ``(U, U) (U, U)``, which
    the unified parser keeps in column-major ``args`` without deduplication).
    Rejects all ``CONDITIONED_ON_OTHER`` tags, even when targeting the gate's own qubit.
    """
    return (
        params.targets is None
        and len(params.args) in (1, 2)
        and all(bool(group) and all(state == "U" for state in group) for group in params.args)
    )


# ------------------------------------------------------------------ report / exception
class FrameExactnessError(ValueError):
    """Raised when a circuit is outside the certified frame-exact skip-gate fragment."""


@dataclasses.dataclass(frozen=True)
class Violation:
    """Single certificate violation recorded at an unrolled instruction index."""

    index: int
    code: str
    instruction: str
    message: str

    def __str__(self) -> str:
        return f"[{self.code}] instruction #{self.index} `{self.instruction}`: {self.message}"


@dataclasses.dataclass
class FrameExactnessReport:
    """Result returned by :func:`check_frame_exact`."""

    ok: bool
    violations: list[Violation]
    num_violations: int
    num_instructions: int
    num_targets: int
    num_segments: int
    num_constraints: int

    def raise_if_failed(self) -> None:
        """Raise :class:`FrameExactnessError` if the circuit failed the certificate."""
        if self.ok:
            return
        hidden = self.num_violations - len(self.violations)
        more = "" if hidden <= 0 else f"\n... and {hidden} more"
        body = "\n".join(str(v) for v in self.violations)
        raise FrameExactnessError(
            "LeakageUint8Flip(skip_leaked_gates=True) cannot run this circuit: Pauli frames "
            "alone are not certified to sample it exactly when leaked qubits skip gates.\n"
            + body
            + more
            + "\nUse TablesideSimulator or CosetsideSimulator "
            "(LeakageUint8Tableau / LeakageUint8Coset), which implement the same skip-gate rules "
            "for any Clifford circuit, or LeakageUint8Flip() without skip_leaked_gates, which "
            "has different leakage rules (a leaked qubit is depolarized and gates still act on "
            "it)."
        )


# --------------------------------------------------------------- parity segment graph
class _ParitySegmentGraph:
    """Union-find with parity over wire label segments (path compression + rank)."""

    __slots__ = ("_parent", "_rel", "_rank", "_seg", "_eta", "num_constraints")

    def __init__(self) -> None:
        self._parent: list[int] = []
        self._rel: list[int] = []
        self._rank: list[int] = []
        self._seg: dict[int, int] = {}
        self._eta: dict[int, int] = {}
        self.num_constraints: int = 0

    @property
    def num_segments(self) -> int:
        return len(self._parent)

    def _new_segment(self) -> int:
        seg_id = len(self._parent)
        self._parent.append(seg_id)
        self._rel.append(0)
        self._rank.append(0)
        return seg_id

    def _find(self, u: int) -> tuple[int, int]:
        path: list[int] = []
        parity = 0
        while self._parent[u] != u:
            path.append(u)
            parity ^= self._rel[u]
            u = self._parent[u]
        acc = parity
        for v in path:
            nxt = acc ^ self._rel[v]
            self._parent[v] = u
            self._rel[v] = acc
            acc = nxt
        return u, parity

    def ensure_wire(self, q: int) -> None:
        if q not in self._seg:
            self._seg[q] = self._new_segment()
            self._eta[q] = 0

    def reset_wire(self, q: int) -> None:
        self._seg[q] = self._new_segment()
        self._eta[q] = 0

    def toggle_h(self, q: int) -> None:
        self.ensure_wire(q)
        self._eta[q] ^= 1

    def swap_wires(self, a: int, b: int) -> None:
        self._seg[a], self._seg[b] = self._seg[b], self._seg[a]
        self._eta[a], self._eta[b] = self._eta[b], self._eta[a]

    def constrain(self, a: int, b: int, parity: int) -> bool:
        """Enforce ``label(a) ^ label(b) == parity``; return False on odd-cycle conflict."""
        w = self._eta[a] ^ self._eta[b] ^ parity
        ra, pa = self._find(self._seg[a])
        rb, pb = self._find(self._seg[b])
        self.num_constraints += 1
        if ra == rb:
            return (pa ^ pb) == w
        diff = pa ^ pb ^ w
        if self._rank[ra] < self._rank[rb]:
            self._parent[ra] = rb
            self._rel[ra] = diff
        else:
            self._parent[rb] = ra
            self._rel[rb] = diff
            if self._rank[ra] == self._rank[rb]:
                self._rank[ra] += 1
        return True


class _ViolationLog:
    """Bounded buffer keeping the first ``MAX_REPORTED`` violations and total count."""

    __slots__ = ("items", "count")

    def __init__(self) -> None:
        self.items: list[Violation] = []
        self.count: int = 0

    def add(self, index: int, op: stim.CircuitInstruction, code: str, message: str) -> None:
        self.count += 1
        if len(self.items) < MAX_REPORTED:
            text = str(op)
            shown = text if len(text) < _MAX_INSTR_TEXT else text[: _MAX_INSTR_TEXT - 3] + "..."
            self.items.append(Violation(index, code, shown, message))


# ---------------------------------------------------------- per-category check helpers
def _tag_keyword(tag: str) -> str:
    return tag.split(":", 1)[0].strip()


def _check_meas_or_reset(
    index: int,
    op: stim.CircuitInstruction,
    name: str,
    targets: list[stim.GateTarget],
    params: LeakageParams | None,
    graph: _ParitySegmentGraph,
    log: _ViolationLog,
) -> None:
    if name in _PRODUCT_MEAS:
        log.add(
            index,
            op,
            "PRODUCT_MEASUREMENT",
            "multi-qubit Pauli measurement can join a leaked qubit's stale label to a live one",
        )
        return
    if name in _Y_BASIS:
        log.add(index, op, "Y_BASIS", "Y-basis measurement or reset is not of CSS type")
        return
    supported = (
        params is None
        or (isinstance(params, LeakageMeasurementParams) and params.targets is None)
    )
    if not supported:
        log.add(
            index,
            op,
            "UNSUPPORTED_TAG",
            f"{_tag_keyword(op.tag)} on a measurement or reset",
        )
        return
    for target in targets:
        graph.reset_wire(target.value)


def _check_1q_unitary(
    index: int,
    op: stim.CircuitInstruction,
    name: str,
    targets: list[stim.GateTarget],
    params: LeakageParams | None,
    graph: _ParitySegmentGraph,
    log: _ViolationLog,
) -> None:
    cls = classify_1q(name)
    if cls is None:
        log.add(index, op, "NON_CSS_GATE", "single-qubit Clifford that maps X or Z to Y")
        return
    if cls[0] != "H":
        return
    if params is not None:
        if isinstance(params, LeakageConditioningParams):
            if not is_pure_u_condition(params):
                log.add(
                    index,
                    op,
                    "CONDITIONAL_CLIFFORD",
                    "a Hadamard-class gate may only be skipped when its own qubit is leaked",
                )
                return
        else:
            log.add(
                index,
                op,
                "UNSUPPORTED_TAG",
                f"{_tag_keyword(op.tag)} on a Hadamard-class gate",
            )
            return
    for target in targets:
        graph.toggle_h(target.value)


def _check_2q_tag(
    index: int,
    op: stim.CircuitInstruction,
    params: LeakageParams | None,
    log: _ViolationLog,
) -> bool:
    if params is None:
        return True
    if isinstance(params, LeakageConditioningParams):
        if is_pure_u_condition(params):
            return True
        log.add(
            index,
            op,
            "CONDITIONAL_CLIFFORD",
            "a two-qubit gate may only be skipped when one of its own qubits is leaked",
        )
        return False
    log.add(
        index,
        op,
        "UNSUPPORTED_TAG",
        f"{_tag_keyword(op.tag)} on a two-qubit gate",
    )
    return False


def _check_2q_unitary(
    index: int,
    op: stim.CircuitInstruction,
    name: str,
    targets: list[stim.GateTarget],
    params: LeakageParams | None,
    graph: _ParitySegmentGraph,
    log: _ViolationLog,
) -> None:
    kind = classify_2q(name)
    is_leakage_swap = name == "SWAP" and isinstance(params, LeakageSwapParams)
    if not targets:
        if is_leakage_swap or kind == "ANY":
            return
        if kind is None:
            log.add(index, op, "NON_CSS_GATE", _MSG_2Q_NON_CSS)
            return
        _check_2q_tag(index, op, params, log)
        return

    for t0, t1 in zip(targets[0::2], targets[1::2]):
        if not (t0.is_qubit_target and t1.is_qubit_target):
            continue
        a, b = t0.value, t1.value
        graph.ensure_wire(a)
        graph.ensure_wire(b)
        if is_leakage_swap:
            graph.swap_wires(a, b)
            continue
        if kind is None:
            log.add(index, op, "NON_CSS_GATE", _MSG_2Q_NON_CSS)
            break
        if kind == "ANY":
            continue
        if not _check_2q_tag(index, op, params, log):
            break
        parity = 1 if kind == "NEQ" else 0
        if not graph.constrain(a, b, parity):
            log.add(
                index,
                op,
                "LABEL_CONFLICT",
                f"gate on qubits {a},{b} closes a cycle of odd weight in the segment graph",
            )


# ------------------------------------------------------------------ main entry point
def check_frame_exact(circuit: stim.Circuit) -> FrameExactnessReport:
    """Check whether ``circuit`` lies in the certified frame-exact skip-gate fragment.

    Walks ``unroll_circuit(circuit)`` without modifying it and returns a
    :class:`FrameExactnessReport`. Malformed or wrong-carrier leakage tags raise plain
    ``ValueError`` (via :func:`parse_leakage_tag_skip`). Callers compiling a runnable
    handler should invoke ``check_tag_qubits`` after ``report.raise_if_failed()``.
    """
    graph = _ParitySegmentGraph()
    log = _ViolationLog()
    num_instructions = 0
    num_targets = 0

    for index, op in enumerate(unroll_circuit(circuit)):
        num_instructions += 1
        gd = stim.gate_data(op.name)
        name = gd.name
        tag = op.tag
        targets = op.targets_copy()
        num_targets += len(targets)

        if tag:
            if (name == "I" and tag in MAGIC_TAGS) or tag.startswith("CLIFFORD_FAULT"):
                log.add(index, op, "NON_CLIFFORD", "magic gate or CLIFFORD_FAULT")
                continue
            params = parse_leakage_tag_skip(op)
            if isinstance(params, LeakageTransitionZParams):
                log.add(index, op, "UNSUPPORTED_TAG", _MSG_LTZ)
                params = None  # Keep the carrier's own effect (R cuts the segment).
        else:
            params = None

        if name in _ANNOTATIONS:
            continue
        if name == "OBSERVABLE_INCLUDE":
            if any(not target.is_measurement_record_target for target in targets):
                log.add(
                    index,
                    op,
                    "PAULI_OBSERVABLE",
                    "observable with Pauli targets needs a reference sign",
                )
            continue
        if name in _HERALDED:
            continue
        if gd.produces_measurements or gd.is_reset:
            _check_meas_or_reset(index, op, name, targets, params, graph, log)
            continue
        if gd.is_unitary and gd.is_single_qubit_gate:
            _check_1q_unitary(index, op, name, targets, params, graph, log)
            continue
        if gd.is_unitary and gd.is_two_qubit_gate:
            _check_2q_unitary(index, op, name, targets, params, graph, log)
            continue
        if gd.is_unitary:
            log.add(index, op, "NON_CSS_GATE", "Pauli-product rotation")
            continue
        if gd.is_noisy_gate:
            continue
        log.add(
            index,
            op,
            "UNSUPPORTED_INSTRUCTION",
            "instruction not known to the certificate",
        )

    return FrameExactnessReport(
        ok=log.count == 0,
        violations=log.items,
        num_violations=log.count,
        num_instructions=num_instructions,
        num_targets=num_targets,
        num_segments=graph.num_segments,
        num_constraints=graph.num_constraints,
    )
