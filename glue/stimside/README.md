# Stimside Simulator

## tl;dr

Stimside enables classical state transition, tracking, and conditioning to emulate leakage and loss events across four simulators and corresponding Sinter samplers built on Stim:
- `FlipsideSimulator` / `FlipsideSampler` (`LeakageUint8Flip`): batched Pauli-frame simulation (default `skip_leaked_gates=False`: depolarized leaked qubits, gates still applied; opt-in `skip_leaked_gates=True`: skip-gate leakage semantics on certified CSS-type circuits via `check_frame_exact`).
- `TablesideSimulator` / `TablesideSampler` (`LeakageUint8Tableau`): stabilizer tableau trajectory simulation.
- `CosetsideSimulator` / `CosetsideSampler` (`LeakageUint8Coset`): batched stabilizer coset (`MRQF`) simulation.
- `MagicsideSimulator` / `MagicsideSampler` (`LeakageUint8Magic`): non-Clifford Phase-QFE simulation, exact up to float64 rounding (components with relative weight below 1e-13 are pruned).

## Setup & Installation

From the `Stim/glue/stimside` directory, run a single command to compile the C++ kernel shared libraries (`libcoset_kernels.so`, `libtableside_kernels.so`, `libmarginal_dem_kernels.so`, and `libmagic_kernels.so`) and install the `stimside` Python package:

```bash
# Editable development install (compiles C++ kernels in-place and links Python package):
pip install -e .

# Or standard wheel install:
pip install .
```

The kernels are compiled as portable binaries by default (without `-march=native`, using `-ffp-contract=off` so portable and native builds match). Wheels are tagged `py3-none-<platform>` (compatible across Python 3.11+ on the same platform); build release wheels from the sdist (`setup.py` reuses a persistent `python_build_stimside` directory). To compile with `-march=native` on x86 and ARM64 machines for the local CPU only, set `STIMSIDE_NATIVE_BUILD=1` in the build environment (`STIMSIDE_NATIVE_BUILD=1 pip install -e .` or `STIMSIDE_NATIVE_BUILD=1 pip install .`). Setting `STIMSIDE_PORTABLE_BUILD=1` always forces a portable build and overrides `STIMSIDE_NATIVE_BUILD=1`.
Portable and native builds perform comparably on Cosetside and standard Magicside QEC workloads;
on amplitude-heavy Magicside circuits (such as random `T`+`CX` circuits), a native build
(`STIMSIDE_NATIVE_BUILD=1`) is about 10% faster.

At runtime, nothing compiles at `import stimside`; each C++ kernel library is compiled lazily on
first use:

- **Installed packages** (`site-packages`, `dist-packages`, `pip install --target` installs
  containing `stimside*.dist-info`, or paths outside `.../src/stimside/_native` with `setup.py`)
  load prebuilt `.so` libraries directly without checking source mtimes or `.build_id` sidecars.
  An installed library rebuilds in place only if missing, unloadable, or missing a required ABI
  symbol (and only when `.cpp` sources exist and `_native` is writable; otherwise an error
  prompts `pip install`).
- **Writable source checkouts** (`.../src/stimside/_native` with `setup.py` and no
  `stimside*.dist-info`) use sticky build flags: unset env vars never trigger a rebuild, and
  source-triggered rebuilds (missing `.so`, newer `.cpp` or regular non-symlink `*.hpp`, changed
  source hash in `.lib<name>.build_id`, or mismatched `machine` / instruction-set `cpu_flags`
  digest on `"native"` builds) preserve the recorded mode (defaulting to `"portable"` without a
  record). The `cpu_flags` digest hashes only instruction-set tokens common to all processors in
  `/proc/cpuinfo` (ignoring kernel, hypervisor, and mitigation flags). In a read-only source
  checkout holding a `"native"` library built for another CPU, the library is still loaded and
  emits a once-per-library `RuntimeWarning`.
- **Sidecar adoption and fallbacks:** missing or invalid/legacy `.lib<name>.build_id` sidecars are
  adopted locklessly via `os.link` as `"unknown"` without waiting for the build lock, without
  overwriting an existing valid v2 record, and without rebuilding until `STIMSIDE_NATIVE_BUILD=1`
  or `STIMSIDE_PORTABLE_BUILD=1` is set. If the compiler rejects `-march=native` and falls back to
  portable, `"native"` is still recorded so later starts do not loop.
- **Installer and wheel builds from a checkout:** `pip install .`, `pip install -e .`, and
  building wheels from a checkout (`pip wheel .`, `uv build --wheel`) rebuild in-tree `.so`
  libraries and update their `.build_id` sidecars using the build environment's flags.
- **Concurrency, timeouts, and warnings:** builds serialize via a non-blocking `flock` on `_native`
  sharing one per-process wait budget across the four libraries in that directory, waiting up to
  `600` s by default. `STIMSIDE_BUILD_LOCK_TIMEOUT_S` accepts any non-negative number of seconds
  (`0` for immediate lockless fallback, a finite limit, or `inf` / `+inf` / `infinity` for no
  limit); invalid values emit a `RuntimeWarning` pointing at the caller and fall back to the
  default. After about `10` s of waiting on the build lock, one progress notice is printed to
  `stderr` naming the directory, lock owner UID, and `STIMSIDE_BUILD_LOCK_TIMEOUT_S`. Under the
  held lock before compiling, stale regular `.tmp.so` / `.tmp.build_id` files for that library
  older than the lock wait limit are removed (fresh temp files and symlinks are untouched). Lock
  timeouts, read-only foreign-CPU native loads, and failed-rebuild fallbacks to an existing `.so`
  emit `RuntimeWarning` via `warnings.warn` (controllable via `warnings` / `PYTHONWARNINGS`).
  Under `-W error` (`PYTHONWARNINGS=error`), these loader warnings raise `RuntimeWarning`, and
  once-per-library guards are recorded only after `warnings.warn` returns so repeated calls
  continue to raise rather than silently falling back. On timeout, foreign owner, or unsupported
  filesystems, builds proceed locklessly via uniquely named temp files and leave no lock files
  behind (any legacy lock files can be removed with
  `rm -f "${TMPDIR:-/tmp}"/.stimside_build_*.lock`). Built libraries and build records get the
  usual file modes for your umask (for example `0755` and `0644`), so other users can load them.

`BranchAndBoundDecoder`, and so the paper examples `examples/paper_static_surface_code.py` and `examples/paper_moonwalking_surface_code.py`, need the PyMatching version with per-shot `edge_reweights` (and `return_no_matching`) in `Matching.decode_batch`; with the released `pymatching` package it raises `ImportError`. `MarginalDecoder(decompose_errors=True, reweight_only=True)` works with either: without per-shot `edge_reweights` it decodes each distinct reweighted DEM instead, which is slower. So does `decode_with_generated_dems` with a `sinter.Decoder` or `"pymatching"`, but not with a `pymatching.Matching` instance: that decodes `edge_reweights` with `Matching.decode_batch(..., edge_reweights=...)`, which raises `TypeError` with the released package.

## Running Tests

After installation, run the test suite with `pytest`:

```bash
pytest
```

## Behavioral Semantics

### Leakage States
In leakage tags, `0` and `1` are the computational states of an unleaked qubit, `U` is any unleaked state, and the leaked states are `2` to `9`. Every tag that takes a state (`LEAKAGE_TRANSITION_1`, `LEAKAGE_TRANSITION_2`, `LEAKAGE_TRANSITION_Z`, `LEAKAGE_CONTROLLED_ERROR`, `LEAKAGE_PROJECTION_Z`, `LEAKAGE_MEASUREMENT`, `CONDITIONED_ON_SELF`, `CONDITIONED_ON_OTHER` and `CONDITIONED_ON_PAIR`) accepts states up to `9` only, in every simulator and in `MarginalLeakageDemGenerator`: a larger state raises `ValueError` when the tag is parsed (when the op handler is compiled for the circuit).

### `CONDITIONED_ON_*` Tags, Measurements and Resets
`CONDITIONED_ON_SELF`, `CONDITIONED_ON_OTHER` and `CONDITIONED_ON_PAIR` can't be attached to an instruction that produces measurement results (`M`, `MX`, `MY`, `MR`, `MRX`, `MRY`, `MPP`, `MXX`, `MYY`, `MZZ`, `MPAD`, `HERALDED_ERASE` and `HERALDED_PAULI_CHANNEL_1`): in the shots where the condition fails, its results would be missing from the measurement record. Nor can they be attached to a reset (`R`, `RZ`, `RX` and `RY`): `CosetsideSimulator` applied a conditioned reset even in the shots where its condition failed. Such an instruction raises `ValueError` when the tag is parsed, in every simulator and in `MarginalLeakageDemGenerator`. To make a measurement result depend on the leakage state, use `LEAKAGE_PROJECTION_Z` or `MPAD[LEAKAGE_MEASUREMENT: ...]`.

### Conditioning on Computational States (`0` and `1`)
When a leakage tag conditions on the computational basis states `0` or `1` (for example in `CONDITIONED_ON_SELF`, `CONDITIONED_ON_OTHER`, `CONDITIONED_ON_PAIR`, `LEAKAGE_TRANSITION_1`, `LEAKAGE_TRANSITION_2`, `LEAKAGE_PROJECTION_Z`, or `LEAKAGE_MEASUREMENT`) in `TablesideSimulator`, `CosetsideSimulator`, or `MagicsideSimulator`, inspecting whether an unleaked qubit is in `|0>` or `|1>` performs a projective check in the computational ($Z$) basis. If the qubit is in a $Z$-basis superposition (e.g. `|+>` or part of a Bell pair), conditioning on `0` or `1` **collapses the quantum state** in the $Z$ basis according to the Born rule (preserving quantum entanglement with any partner qubits) before evaluating the condition or transition. To condition only on whether a qubit is in the computational subspace without collapsing superpositions, condition on `U` (unleaked) instead of `0` or `1`.

In default mode (`LeakageUint8Flip()`, `skip_leaked_gates=False`), `FlipsideSimulator` does the same for `0`/`1` inputs of `LEAKAGE_TRANSITION_1` and `LEAKAGE_TRANSITION_2`, and for `0`/`1` keys of `MPAD[LEAKAGE_MEASUREMENT: ...]` (see the `MPAD` notes below): each shot's $Z$ value is the noiseless reference value XOR its X frame bit, and a target that is superposed in the noiseless reference is collapsed there (to `0`), with a 50% $Z$ kick on the shot to model the measurement back-action. With `LeakageUint8Flip(skip_leaked_gates=True)`, `FlipsideSimulator` also supports `0`/`1` inspection for `CONDITIONED_ON_SELF`, `CONDITIONED_ON_OTHER`, and `CONDITIONED_ON_PAIR` (on Pauli gates, Pauli noise, and classically controlled Paulis) and `LEAKAGE_PROJECTION_Z`: each unleaked target's `0`/`1` value is read from its total $X$ frame bit relative to the all-zero static reference, followed by a 50% $Z$ kick for measurement back-action, without requiring a definite noiseless reference $Z$ value.

### Transitions into `0`, `1`, and `U`
In all four simulators, a `LEAKAGE_TRANSITION_1`/`LEAKAGE_TRANSITION_2` output of `0` or `1` resets the qubit into that $Z$ eigenstate (like `R`, or `R` then `X`), unleaking it without depolarizing it, whatever its input state. A transition to `U` fully depolarizes the qubit when it fires, whether the input is leaked (`state >= 2`, which also unleaks it) or unleaked (`0-->U`, `1-->U`, `U-->U`); `V` and `D` in `LEAKAGE_TRANSITION_2` depolarize too. A leaked qubit transitioning to `X`, `Y` or `Z` in `LEAKAGE_TRANSITION_2` is first reset to `|0>` and then has that Pauli applied. In default mode (`skip_leaked_gates=False`), `FlipsideSimulator` can only represent a `0`/`1`/`X`/`Y`/`Z` reset when the target's $Z$ value is definite in the noiseless circuit (or collapsed by a `0`/`1` input key of the same instruction); otherwise it raises a `ValueError`. With `skip_leaked_gates=True`, those resets work on any target in a certified circuit without requiring a definite noiseless $Z$ value.

When several keys of one `LEAKAGE_TRANSITION_1`/`LEAKAGE_TRANSITION_2` match a qubit (for example `U` and `1` in `(p, U-->2) (q, 1-->3)`), each matching key is applied in order, and a key's "no transition" outcome leaves the state unchanged, so a later key's transition overrides an earlier one. All four simulators agree on this in every mode.

### Instructions with Repeated Qubit Targets
Instructions that reference the same qubit more than once in a single instruction (for example `CX 0 1 1 0`, `H 0 0`, or tagged leakage operations with repeated targets) are **processed sequentially in target order** (left to right), matching Stim's execution semantics.

> Exception: in `CosetsideSimulator`, `MagicsideSimulator`, and `FlipsideSimulator` with `LeakageUint8Flip(skip_leaked_gates=True)`, the `0`/`1` conditions of a conditioned noise channel (e.g. `X_ERROR[CONDITIONED_ON_SELF: 0](p) 0 0`, or a repeated pair in `CONDITIONED_ON_PAIR`) are checked once, for all targets, before the noise is applied, so a repeated qubit does not see the noise applied to its earlier copy (`CONDITIONED_ON_OTHER` noise channels with fused copies are evaluated copy by copy); `TablesideSimulator` checks them target group by target group. Separate the copies with `TICK` (stim fuses identical consecutive instructions) to get sequential semantics in all four.

### `LEAKAGE_PROJECTION_Z` and `MPAD` Support
- `LEAKAGE_PROJECTION_Z` is supported across single-qubit projective and reset measurements in the $Z$, $X$, and $Y$ bases: `M`, `MZ`, `MR`, `MRZ`, `MX`, `MY`, `MRX`, and `MRY` (under `FlipsideSimulator` with `LeakageUint8Flip(skip_leaked_gates=True)`, `MY` and `MRY` are rejected by the frame-exactness certificate with reason code `Y_BASIS`; `M`, `MZ`, `MR`, `MRZ`, `MX`, and `MRX` are supported without requiring a definite noiseless state in the measurement basis).
  - For $Z$-basis measurements (`M`, `MZ`, `MR`, `MRZ`), unleaked qubits (`state < 2`) condition on their collapsed computational basis state (`0` or `1`) before applying the confusion probability `p(0)` or `p(1)`.
  - For $X$- and $Y$-basis measurements (`MX`, `MY`, `MRX`, `MRY`), unleaked qubits measure in their native $X$ or $Y$ basis and condition on the resulting binary measurement outcome (`0` for the $+1$ eigenstate, `1` for the $-1$ eigenstate) when applying `p(0)` or `p(1)`, while leaked qubits (`state >= 2`) report `1` with probability `p(state)`. For reset variants (`MR`, `MRZ`, `MRX`, `MRY`), the computational proxy state of unleaked targets is reset to the $+1$ eigenstate of the measurement basis (`|0>`, `|+>`, or `|+i>`). Leaked targets keep their leaked classical state (`state >= 2`) unless explicitly reset by a leakage transition tag, and their computational proxy state is fully depolarized rather than reset, as after any `LEAKAGE_PROJECTION_Z` measurement.
- `MPAD` is supported across all four simulators (`TablesideSimulator`, `CosetsideSimulator`, `FlipsideSimulator`, and `MagicsideSimulator`), including bare `MPAD 0 1`, noisy `MPAD(p) 0 1`, and tagged `MPAD[LEAKAGE_MEASUREMENT: ...] 0 1`.
  - If a `MPAD[LEAKAGE_MEASUREMENT: ...]` tag lists `0` and/or `1`, `TablesideSimulator` (any `batch_size`, with or without `sync_tableside_rng`), `CosetsideSimulator`, `MagicsideSimulator`, and `FlipsideSimulator` collapse each superposed unleaked target in the $Z$ basis (Born rule), report `1` with probability `p(0)` or `p(1)` of the collapsed value, and leave the qubit in that collapsed state (no reset). Without `0`/`1` keys the targets are not collapsed (`MagicsideSimulator` also accepts the non-collapsing `U` key).
  - A qubit whose state isn't listed in the `MPAD[LEAKAGE_MEASUREMENT: ...]` tag reports `0`, even an unleaked qubit in `1` (unlike `LEAKAGE_PROJECTION_Z`, where an unlisted `0` or `1` is read out noiselessly), and an `MPAD` value of `1` (e.g. `MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 0] 1`) inverts the reported bit.
  - Since stim fuses identical consecutive instructions (same gate, args and tag), an `MPAD[LEAKAGE_MEASUREMENT: ... : q1..qn]` (or `CONDITIONED_ON_OTHER: ... : c1..cn`) instruction with `k*n` targets is applied as `k` copies in sequence; other target counts still raise.

### Untagged Instructions on Leaked Qubits
What an untagged instruction does to a leaked qubit (`state >= 2`) depends on the simulator:
- **`FlipsideSimulator` (default, `LeakageUint8Flip()` / `skip_leaked_gates=False`): scrambled, then applied.** The qubit is fully depolarized when it leaks, untagged gates and noise act on it as usual, and it is depolarized again right after any `M`, `MX`, `MY`, `MR`, `MRX`, `MRY`, `R`, `RX` or `RY` that touches it. `MPP`, `MXX`, `MYY` and `MZZ` don't depolarize it again, which matches measuring the same product through an ancilla qubit.
- **`FlipsideSimulator` with `LeakageUint8Flip(skip_leaked_gates=True)` (skip mode): skipped (certified circuits only).** Follows the same skip-gate rules as `TablesideSimulator` and `CosetsideSimulator` below (frozen computational state; untagged unitary Clifford gates and non-heralded Pauli noise skip leaked targets/pairs; `CORRELATED_ERROR`/`ELSE_CORRELATED_ERROR` skip the whole product when any target is leaked while still firing into `ELSE` chains; resets and `M`/`MR`/`MX`/`MRX`/`MPAD`/`HERALDED_*` are not filtered). At compile time `check_frame_exact` verifies the circuit lies in the exact Pauli-frame fragment; otherwise `FrameExactnessError` (a `ValueError`) is raised. See [Skip-Gate Mode in `FlipsideSimulator`](#skip-gate-mode-in-flipsidesimulator-skip_leaked_gatestrue) below.
- **`TablesideSimulator`, `CosetsideSimulator`, and `MagicsideSimulator` (default, `unconditional_condition_on_U=True`): skipped.** The qubit's computational state is frozen when it leaks, and untagged unitary Clifford gates and noise channels skip it: single-qubit instructions per target, two-qubit instructions per pair (a pair with a leaked qubit is skipped whole), `CORRELATED_ERROR`/`ELSE_CORRELATED_ERROR` as a whole (a skipped one still fires with its probability, without effect, so the rest of its `ELSE` chain is unchanged), and `SPP`/`SPP_DAG` per Pauli product term. Instructions that produce measurement results (including `MPP`, `MXX`, `MYY`, `MZZ`, `HERALDED_ERASE` and `HERALDED_PAULI_CHANNEL_1`) and resets are not filtered: they act on, or read, the frozen state.
- **`TablesideSimulator`, `CosetsideSimulator`, and `MagicsideSimulator` with `unconditional_condition_on_U=False`: frozen, then applied.** The computational state is frozen when the qubit leaks, and untagged instructions act on it as if it were unleaked.

`CosetsideSimulator` does not support `SPP`/`SPP_DAG` and raises `NotImplementedError` for them. With `unconditional_condition_on_U=True`, so does `MarginalLeakageDemGenerator` (and the decoders built on it, `MarginalDecoder` and `BranchAndBoundDecoder`), whichever simulator the circuit is sampled with: it does not model a Pauli product term that touches a leaked qubit.

An untagged `SWAP` never moves leakage states, in any simulator: each qubit keeps its own leakage state, and only the computational states (the Pauli frames in `FlipsideSimulator`) are swapped as described above. To move leakage with the qubits, use `SWAP[LEAKAGE_SWAP]`.

### Skip-Gate Mode in `FlipsideSimulator` (`skip_leaked_gates=True`)

Passing `skip_leaked_gates=True` to `LeakageUint8Flip` enables opt-in skip-gate leakage semantics on `FlipsideSimulator` (leaving the default `skip_leaked_gates=False` path and its seeded golden digests unchanged). Calling `compile_op_handler` returns `CompiledLeakageUint8FlipSkip` (from `stimside.op_handlers.leakage_handlers.leakage_uint8_flip_skip`, not exported at the package root), which exposes a read-only `state` array (`np.uint8`, shape `(num_qubits, batch_size)`) and a read-only `static_reference` array (`bool`, shape `(circuit.num_measurements,)` — zero except for `MPAD` `1` bits and inverted measurement targets `!q`).

- **Sampler & decoder support:** `FlipsideSampler` accepts `MarginalDecoder` and `BranchAndBoundDecoder` when its op handler sets `skip_leaked_gates=True` (`bool`, exact `is True` check). `BaseDecoder` and `CallableDecoder` continue to work. Decoders requiring per-shot leakage events (`MarginalLeakageDemGenerator(loss_oracle=True)`, directly or wrapped inside `CallableDecoder`) are still rejected with `ValueError` in both modes because `FlipsideSimulator` does not record per-shot leakage events.
- **Union tag grammar & runtime features:** Accepts both the tableau/coset tags (`LEAKAGE_TRANSITION_1`, `LEAKAGE_TRANSITION_2`, `LEAKAGE_PROJECTION_Z` on `M`/`MZ`/`MR`/`MRZ`/`MX`/`MRX`, `LEAKAGE_MEASUREMENT` on `MPAD` with keys `0`/`1`/`2..9` — not `U`, `LEAKAGE_SWAP` on `SWAP`, `CONDITIONED_ON_SELF`/`_OTHER`/`_PAIR`, and the `LEAKAGE_DETECTOR` no-op with `: <args>`) and the Flipside tag `LEAKAGE_CONTROLLED_ERROR` on `II`/`II_ERROR`. The Flipside tag `LEAKAGE_TRANSITION_Z` is rejected with `FrameExactnessError` (reason code `UNSUPPORTED_TAG`); use `LEAKAGE_TRANSITION_1` with the same arguments (it needs no known-$Z$ state; write `R[LEAKAGE_TRANSITION_Z: ...] q` as `R q` followed by `I[LEAKAGE_TRANSITION_1: ...] q`). `record_unleaked_to_leaked=True` and live `interactive_do` noise-strength updates are supported.
- **Unsupported simulator option:** `FlipsideSimulator(..., disable_stabilizer_randomization=True)` raises `ValueError` with a skip-mode op handler.
- **Frame-exactness certificate (`check_frame_exact`):** A near-linear sufficient condition (unrolling `REPEAT` blocks via parity union-find over wire segments) imported from `stimside.op_handlers.leakage_handlers.frame_exactness`. Named Clifford gates are classified using `stim.Tableau.from_named_gate` (`classify_1q`, `classify_2q`, `gate_table()`): `H`/`SQRT_Y`/`SQRT_Y_DAG`/`H_NXZ` flip segment labels; `CX`/`XCZ`/`SWAP`/`CXSWAP`/`SWAPCX` require equal labels; `CZ`/`XCX` require unequal labels; `II` is unconstrained; `SWAP[LEAKAGE_SWAP]` swaps wire segments and parities; `M`/`MR`/`R`/`MX`/`MRX`/`RX` start a fresh segment; classically controlled `CX`/`CY`/`CZ`/`XCZ`/`YCZ` with `rec[k]`/`sweep[k]` controls are accepted; and tag probabilities do not affect certification. Because the check is sufficient rather than necessary, some frame-exact circuits can still be rejected.

On failure, malformed or wrong-carrier leakage tags raise plain `ValueError` during tag parsing. When the certificate rejects a circuit, `compile_op_handler` raises `FrameExactnessError` (a `ValueError` subclass) listing up to `MAX_REPORTED` (`20`) violations (`report.num_violations` holds the full count, with `... and N more` appended if truncated) and recommending either `TablesideSimulator` / `CosetsideSimulator` (`LeakageUint8Tableau` / `LeakageUint8Coset`) for the same skip-gate rules on arbitrary Clifford circuits, or default `LeakageUint8Flip()` without `skip_leaked_gates` (different semantics: depolarized leaked qubits, gates still applied).

| Reason code | Meaning |
| :--- | :--- |
| `LABEL_CONFLICT` | An admissible two-qubit gate (`CX`, `XCZ`, `SWAP`, `CXSWAP`, `SWAPCX`, `CZ`, `XCX`) closes an odd-weight cycle in the segment parity graph. |
| `NON_CSS_GATE` | A single-qubit gate mapping `X` or `Z` to `Y` (`S`, `S_DAG`, `SQRT_X`, `SQRT_X_DAG`, `H_XY`, `H_YZ`, `H_NXY`, `H_NYZ`, `C_XYZ`, `C_ZYX`, and signed variants), a two-qubit gate mixing `X`/`Z` for every labelling (`CY`, `CZSWAP`, `ISWAP`, `ISWAP_DAG`, `SQRT_XX*`, `SQRT_YY*`, `SQRT_ZZ*`, `XCY`, `YCX`, `YCY`, `YCZ`), or multi-qubit `SPP`/`SPP_DAG`. |
| `CONDITIONAL_CLIFFORD` | A Hadamard-class gate or admissible non-`II` two-qubit unitary carries a `CONDITIONED_ON_*` tag other than pure-`U` self/pair conditioning (`CONDITIONED_ON_SELF: U` or `CONDITIONED_ON_PAIR: (U, U)`); `CONDITIONED_ON_OTHER` on such a gate is always rejected. |
| `Y_BASIS` | `MY`, `MRY`, or `RY`. |
| `PRODUCT_MEASUREMENT` | `MPP`, `MXX`, `MYY`, or `MZZ`. |
| `NON_CLIFFORD` | `I[T]`, `I[T_DAG]`, `I[CCZ]`, or any `CLIFFORD_FAULT` tag. |
| `PAULI_OBSERVABLE` | `OBSERVABLE_INCLUDE` with non-record (Pauli) targets. |
| `UNSUPPORTED_TAG` | An unsupported parsed leakage tag attached to a measurement/reset, Hadamard-class gate, or two-qubit gate, or any `LEAKAGE_TRANSITION_Z` tag (use `LEAKAGE_TRANSITION_1`). |
| `UNSUPPORTED_INSTRUCTION` | An instruction outside the certificate's known classes. |

Direct simulation and certificate inspection:

```python
import stim
import stimside
from stimside.op_handlers.leakage_handlers.frame_exactness import (
    FrameExactnessError,
    check_frame_exact,
)

circuit = stim.Circuit("""
    R 0 1 2
    I_ERROR[LEAKAGE_TRANSITION_1: (0.05, U-->2)] 0 1
    X_ERROR(0.01) 0 1
    CX 0 2 1 2
    M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 2
    M 0 1
    DETECTOR rec[-3]
    OBSERVABLE_INCLUDE(0) rec[-2]
""")

report = check_frame_exact(circuit)
assert report.ok, report.violations

handler = stimside.LeakageUint8Flip(skip_leaked_gates=True)
compiled = handler.compile_op_handler(circuit=circuit, batch_size=64)
sim = stimside.FlipsideSimulator(
    circuit,
    compiled_op_handler=compiled,
    batch_size=64,
    seed=0,
)
sim.run()
det_flips = sim.get_detector_flips()  # shape: (num_detectors, batch_size)
leak_state = compiled.state           # read-only uint8 array: (num_qubits, batch_size)

# Circuits outside the certified fragment raise FrameExactnessError (a ValueError):
try:
    handler.compile_op_handler(circuit=stim.Circuit("H 0\nS 0\nM 0"), batch_size=8)
except FrameExactnessError as exc:
    print(exc)
```

Sinter sampling with `FlipsideSampler` and `MarginalDecoder`:

```python
import sinter
import stim
import stimside

rep_circuit = stim.Circuit("""
    R 0 1 2 3 4
    X_ERROR(0.01) 0 1 2
    I_ERROR[LEAKAGE_TRANSITION_1: (0.02, U-->2)] 0 1 2
    CX 0 3 1 3 1 4 2 4
    MR 3 4
    MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 0 1 2] 0 0 0
    DETECTOR rec[-5]
    DETECTOR rec[-4]
    X_ERROR(0.005) 0 1 2
    M 0 1 2
    DETECTOR rec[-3] rec[-2] rec[-8]
    DETECTOR rec[-2] rec[-1] rec[-7]
    OBSERVABLE_INCLUDE(0) rec[-3]
""")

if __name__ == "__main__":
    stats = sinter.collect(
        num_workers=1,
        max_shots=256,
        tasks=[sinter.Task(circuit=rep_circuit, decoder="flipskip")],
        custom_decoders={
            "flipskip": stimside.FlipsideSampler(
                op_handler=stimside.LeakageUint8Flip(skip_leaked_gates=True),
                dem_decoder=stimside.MarginalDecoder(
                    decompose_errors=True,
                    reweight_only=True,
                ),
                batch_size=64,
                seed=42,
            )
        },
    )
    print(stats[0].shots, stats[0].errors)
```

### Fast Leakage Mode (`fast_leakage=True`)
`LeakageUint8Tableau`, `LeakageUint8Coset`, and `LeakageUint8Magic` accept an opt-in
`fast_leakage: bool = False` option. With `fast_leakage=False` (default), behavior and seeded
outputs are unchanged bit for bit. With `fast_leakage=True`, the output distribution of every
circuit is preserved, while seeded outputs differ from the default path and may change between
versions:
- **Single-qubit operations on leaked qubits:** On circuits where no instruction can read or
  couple to a leaked qubit's stored computational state (no untagged measurement such as `M`,
  `MX`, `MY`, `MR`, `MRX`, `MRY`, `MPP`, `MXX`, `MYY`, or `MZZ`; no two-qubit `CONDITIONED_ON_*`
  tag with a leaked state key `2`–`9`; and no `I[CCZ]` or `CLIFFORD_FAULT`), untagged single-qubit
  gates and single-qubit noise act on leaked qubits instead of being skipped per shot. Two-qubit
  instructions, `CORRELATED_ERROR`/`ELSE_CORRELATED_ERROR`, and `SPP`/`SPP_DAG` keep the default
  skipping rules.
  - If a circuit contains an instruction that may read or couple to a leaked qubit's stored state,
    single-qubit acceleration is automatically disabled with a `UserWarning` naming the first
    preventing instruction, while the other `fast_leakage` optimizations remain active.
  - If an instruction appended later via `interactive_do` past the compiled circuit would read or
    couple to a leaked qubit's stored state (such as an untagged measurement, a two-qubit
    `CONDITIONED_ON_*` tag with a leaked state key, `I[CCZ]`, or `I[CLIFFORD_FAULT: ...]`) while
    single-qubit acceleration is active, a `ValueError` is raised. `CosetsideSimulator` raises it
    before any instruction of the call has run; `TablesideSimulator` and `MagicsideSimulator`
    raise it when they reach the instruction, after the call's earlier instructions have run.
  - On `MagicsideSimulator`, programmatic `fault_channels` (`CliffordFaultChannel`, not present in
    the circuit) automatically disable single-qubit fast-leakage acceleration with a
    `UserWarning`, while the other `fast_leakage` optimizations remain active (inline
    `I[CLIFFORD_FAULT: ...]` present in the construction circuit is likewise detected at compile
    time and disables single-qubit acceleration with a `UserWarning`).
  - With `unconditional_condition_on_U=False`, untagged instructions already act on leaked qubits,
    so single-qubit acceleration is not needed and emits no warning.
- **Attempt-only projection for `0`/`1`-conditioned `LEAKAGE_TRANSITION_1`:** In batch mode (when
  not using `sync_tableside_rng=True` and when the tag has no `U` key), only the entries where the
  transition is attempted are projected in the $Z$ basis, while unattempted unleaked entries
  receive a 50% $Z$ phase flip—producing the exact same quantum channel and documented collapse
  semantics with far fewer projections.
- **Redundant resets dropped before full depolarization:** Resets immediately followed by full
  depolarization (on returning from a leaked state to `U` or `D`, and before a batch-mode
  leakage-aware measurement of a leaked target) are omitted.
- **Unspecified leaked-qubit state and peeks:** Under `fast_leakage=True`, the stored
  computational state of a leaked qubit is unspecified, so inspecting a leaked qubit directly
  through Python peek methods may differ from the default path.
- **Sync lockstep and `TablesideSimulator`:** When `fast_leakage=True` is set on all three
  handlers, `TablesideSimulator`, `CosetsideSimulator`, and `MagicsideSimulator` remain in
  shot-for-shot lockstep under `sync_tableside_rng=True`. Non-sync `TablesideSimulator.run()`
  continues to use its native C++ path unchanged.

### `SWAP[LEAKAGE_SWAP]`
`SWAP[LEAKAGE_SWAP] 0 1 2 3` is a `SWAP` that also swaps the leakage states of each target pair, in all four simulators. The tag takes no arguments and is only allowed on `SWAP`; anything else (e.g. `CX[LEAKAGE_SWAP]` or `SWAP[LEAKAGE_SWAP: (0.5)]`) raises `ValueError`.
- **`TablesideSimulator`, `CosetsideSimulator`, and `MagicsideSimulator`:** every pair is swapped, leaked qubits included, whatever `unconditional_condition_on_U` is. A leaked qubit's frozen computational state moves with its leakage state, so the whole qubit moves: after `SWAP[LEAKAGE_SWAP] 0 1` with qubit 0 leaked and qubit 1 in `|1>`, qubit 1 is leaked and qubit 0 is in `|1>`.
- **`FlipsideSimulator`:** in default mode (`skip_leaked_gates=False`), the Pauli frames are swapped (as by an untagged `SWAP`), then the leakage states, with no extra depolarization. In skip mode (`skip_leaked_gates=True`), every pair is executed unconditionally even when leaked, swapping both the stored frozen frame bits and the leakage states (unlike untagged `SWAP`, which skips pairs with a leaked qubit).
- Pairs are processed in order, left to right: `SWAP[LEAKAGE_SWAP] 0 1 1 2` moves a leak on qubit 0 to qubit 2.
- Leakage events (`record_leakage_events=True` in `TablesideSimulator`, `CosetsideSimulator`, and `MagicsideSimulator`) compare each target's leakage state before and after the instruction: a leak moving from qubit 0 to qubit 1 gives an unleak event on qubit 0 and a leak event on qubit 1, and a qubit whose state leaves and comes back within the instruction gives none.
- **Unleaked-to-leaked records count moves.** The qubit that receives a leak counts as an unleaked-to-leaked transition at the `SWAP[LEAKAGE_SWAP]` (like a `LEAKAGE_TRANSITION_2` hop), so a leak is counted when it happens and again each time it is moved onto an unleaked qubit. In circuits that move leakage, `get_unleaked_to_leaked_records()` therefore over-counts leaks, and leak counts and leakage rates computed from it are inflated. Tracking moved leaks separately is a pending to-do.
- **DEM generation and decoding: an unsupported feature.** `MarginalLeakageDemGenerator` does not model leakage moving between qubits, whatever `unconditional_condition_on_U` is.
  - `MarginalLeakageDemGenerator` (the default, flag-weighted mode), `MarginalDecoder` with such a generator, and `BranchAndBoundDecoder` raise `NotImplementedError` for circuits that contain `SWAP[LEAKAGE_SWAP]`. The decoders raise when compiled for the task, so a sampler raises in `compiled_sampler_for_task`, before simulating anything.
  - The loss oracle (`MarginalLeakageDemGenerator(loss_oracle=True)`, alone or in a `MarginalDecoder`) accepts them with a `UserWarning`, once per analysed circuit. It treats the tag as a plain `SWAP` and ignores the leakage events the swap makes, so its DEMs are approximate: they can miss what a moved leak does on the qubit that receives it (e.g. a gate that qubit then skips).
  - `BaseDecoder` is unaffected: it decodes with a static DEM, and stim ignores the tag.

### What `MarginalLeakageDemGenerator` Does Not Model Exactly
`MarginalLeakageDemGenerator` (and so `MarginalDecoder`, `BranchAndBoundDecoder` and the loss oracle) builds each shot's DEM from per-leak flows that approximate the simulators. The flows follow the frozen leaked qubits of `TablesideSimulator` and `CosetsideSimulator` (untagged gates skipped by default), not default `FlipsideSimulator`'s scrambled ones, so `FlipsideSampler` with default `LeakageUint8Flip()` (`skip_leaked_gates=False`) raises `ValueError` when compiling a task with `MarginalDecoder` or `BranchAndBoundDecoder`. With `LeakageUint8Flip(skip_leaked_gates=True)` (on certified CSS-type circuits), `FlipsideSampler` accepts both decoders (still rejecting `loss_oracle=True` with `ValueError` because `FlipsideSimulator` does not record per-shot leakage events); otherwise use `TablesideSampler` or `CosetsideSampler`, or use `BaseDecoder` with `FlipsideSampler`. Besides `SWAP[LEAKAGE_SWAP]` (above):
- **A qubit reused by a later pair of a two-qubit instruction can raise.** The depolarization that stands for a pair that a leaked qubit skips (an untagged two-qubit unitary with `unconditional_condition_on_U=True`, or a `CONDITIONED_ON_PAIR` gate that does not fire) is placed per instruction, not per pair: after the whole instruction for a gate that is not a controlled Pauli (e.g. `SWAP`, `ISWAP`, `SQRT_XX`), so a later pair that acts on the skipped pair's other qubit does not spread it; before the whole instruction for a controlled Pauli (e.g. `CX`, `CZ`, `XCZ`), so a later pair of the leaked qubit with another control basis does not get its own. The DEM can then give probability 0 to a detector that fires, or other error mechanisms with the same detector distribution (e.g. `ISWAP 0 1 0 1` with qubit 0 leaked). When another pair of the instruction uses a qubit of such a depolarization, the generator builds its analysis again with the pairs applied one by one and raises `NotImplementedError` if any shot's DEM would differ, e.g. for `SWAP 1 2 2 0` with qubit 1 leaked or `CX 2 0 0 3 3 0` with qubit 0 leaked. Separate the pairs with `TICK`; stim fuses identical consecutive instructions, so `SWAP 1 2` followed by `SWAP 2 0` is one instruction.
- **`LEAKAGE_TRANSITION_2` keys with both inputs leaked are ignored.** Each leak is followed with an unleaked partner, so a transition keyed on two leaked states, e.g. `(p, 2_3<->3_4)` or `(p, 2_3-->U_U)`, never applies in the model, and the DEM misses what it does: after `(1.0, 2_3-->U_U)` both qubits unleak and are depolarized in the simulators, but the DEM gives their measurements probability 0.
- **Spreads** (a `LEAKAGE_TRANSITION_2` outcome where the leaked qubit stays leaked and its partner leaks too, e.g. `2_U-->2_2`): the partner's leak is followed as a new leak from the transition on. The flag-weighted mode sees it only if a flag on the partner follows (like any leak), and only from a leak's first flow, not from its hop or leaked-state branches. The loss oracle matches each spread from the shot's leakage events.
- **A skipped controlled Pauli is depolarized when its leaked qubit's state comes only from the noiseless reference.** A leaked qubit frozen in the gate's control basis makes skipping, e.g., `CX` the same as applying it, but the flows trust that only for a state they tracked themselves (e.g. after a reset in the flow), not for one taken from the noiseless reference, which Pauli noise can change. This is conservative: in a repetition code whose data qubits leak and are heralded every round, the flag-weighted DEM gives 0.5 to first-round detectors that, without Pauli noise, never fire.
- **Unheralded leaks are not modelled by the flag-weighted mode.** It builds a shot's DEM from the leaks its raised flags herald, so a leak that no flag follows adds nothing and the DEM under-states its detectors (e.g. 0.013 vs about 0.022–0.023 measured with `CosetsideSimulator` in shots with no raised flag of a d=3 surface code that heralds only the ancillas).

> [!WARNING]
> **Random leaked-to-leaked transitions are approximated.**
> - A leak's branches (hops and leaked-state changes) never branch again, so a leak that changes its state or hops at random more than once is approximated: after `REPEAT 3 { I_ERROR[LEAKAGE_TRANSITION_1: (0.2, 2<->3)] 0 }`, the loss oracle gives 0.256 for a detector that the simulators fire with probability 0.303.
> - A leak's first flow lumps together the outcomes that clear the leak, so a flag that heralds one leaked state can be explained with the partner noise of the clearing outcomes: with `(0.25, 2_U-->3_U) (0.25, 2_U-->U_X)` and a flag for state 2, the weighted DEM gives 1/3 where the simulators give 0.
> - The loss oracle mixes a leak's leaked-state branches by their probabilities; it does not select them from the shot's recorded leaked-to-leaked events.

### Heralded Channels and Pauli Product / Pair Measurements (`HERALDED_ERASE`, `HERALDED_PAULI_CHANNEL_1`, `MPP`, `MXX`, `MYY`, `MZZ`)
- `HERALDED_ERASE` and `HERALDED_PAULI_CHANNEL_1` are supported across all four simulators (`TablesideSimulator`, `CosetsideSimulator`, `FlipsideSimulator`, and `MagicsideSimulator`), appending one herald bit per target to the measurement record (`True` when an erasure/Pauli event is heralded, `False` otherwise).
- `MPP`, `MXX`, `MYY`, and `MZZ` are supported in `TablesideSimulator`, `CosetsideSimulator`, `MagicsideSimulator`, and default `FlipsideSimulator` (`skip_leaked_gates=False`). With `LeakageUint8Flip(skip_leaked_gates=True)`, they are rejected by the frame-exactness certificate with reason code `PRODUCT_MEASUREMENT` (`HERALDED_ERASE` and `HERALDED_PAULI_CHANNEL_1` remain supported in both `FlipsideSimulator` modes and are never filtered).
- **Behavior when a qubit in `MPP`, `MXX`, `MYY`, or `MZZ` is leaked (`state >= 2`):** like untagged `M`, product and pair measurements are never filtered and **never drop measurement records** when one or more participating qubits are leaked. The supporting simulators evaluate the joint Pauli product measurement on the leaked qubit's computational state: its frozen state in `TablesideSimulator`, `CosetsideSimulator`, and `MagicsideSimulator`, and a scrambled one in default `FlipsideSimulator`, which (unlike after `M`) doesn't re-scramble it after the measurement. See [Untagged Instructions on Leaked Qubits](#untagged-instructions-on-leaked-qubits).

### `TablesideSimulator` and `TablesideSampler` (`batch_size > 1`)
`TablesideSimulator` and `TablesideSampler` support `batch_size > 1`. In standard mode (`sync_tableside_rng=False`), each batch runs a **single** tableau trajectory with a **single** classical leakage sample to build a conditioned `stim.Circuit` (`_new_circuit`), and then generates `batch_size` shots from `_new_circuit` via Stim's fast Pauli-frame randomization (`compile_sampler`).

> [!CAUTION]
> **Shared Leakage Trajectory Within a Batch (`TablesideSimulator(..., batch_size > 1)`):** Because standard `TablesideSimulator` (`sync_tableside_rng=False`) samples classical leakage transitions once per `run()` call and uses Pauli-frame randomization on `_new_circuit` to produce the `batch_size` shots, **all shots within the same batch share the exact same leakage events and leakage state history**. Only Pauli errors and measurement outcomes conditioned on that fixed leakage realization vary across the `batch_size` shots. To sample independent leakage trajectories for every shot in `TablesideSimulator`, either use `batch_size=1` (where `TablesideSampler` runs independent batches) or set `sync_tableside_rng=True` (which executes an independent tableau and leakage trajectory per shot, seeded with a hash of `seed` and the shot's index in the run).
>
> **Exception (per-shot routing):** circuits whose tags condition on the computational state `0`/`1` (or that use `rec` feedback after an asymmetric `0`/`1` readout) cannot share one trajectory, so `run()` executes `batch_size` independent single-shot trajectories instead. Those shots get independent leakage, and the batch costs about `batch_size` times a single shot (29–236× slower than a shared batch in benchmarks). For fast batched `0`/`1` conditioning, use `CosetsideSimulator`.
>
> **`TablesideSampler` statistics:** sinter counts every shot of a shared-trajectory batch as independent, so its error bars are too narrow; `TablesideSampler` therefore emits a `UserWarning` when constructed with `batch_size > 1` (it has no `sync_tableside_rng` option), and `batch_size=1` (the default) or `CosetsideSampler` gives independent shots.

Constructing a `CompiledLeakageUint8Tableau` by hand with a parameter table that does not fit
the circuit is not supported; compile it with `LeakageUint8Tableau.compile_op_handler` instead.

### Synchronized Shot-for-Shot Equivalence (`sync_tableside_rng=True`)
Passing `sync_tableside_rng=True` to `TablesideSimulator` and `CosetsideSimulator` (with the same integer `seed` and `batch_size`, and likewise to `MagicsideSimulator` on Clifford-plus-leakage circuits) synchronizes all stabilizer measurement collapses, noise channels, herald draws, and leakage transition alias-table draws per shot (shot `n` of the run, counting across batches, is seeded with a splitmix64 hash of `seed` and `n`; without `sync_tableside_rng`, batch `n` is seeded the same way, so runs with different seeds don't share random streams), producing identical shot-for-shot measurement records, detector flips, observable flips, and `unleaked_to_leaked` event indices across the simulators. Caveats:
- Condition qubits must be disjoint from target qubits on `CONDITIONED_ON_OTHER` instructions that specify `0`/`1` Z-collapse (whose `0`/`1` conditions the simulators check differently in every mode; see the exception under [Instructions with Repeated Qubit Targets](#instructions-with-repeated-qubit-targets)).
- Under sync, duplicate targets in `LEAKAGE_PROJECTION_Z` measurements raise `NotImplementedError` in `CosetsideSimulator` and `MagicsideSimulator` when the tag gives an unleaked state a readout error (a `(p, 0)` entry with `p > 0` or a `(p, 1)` entry with `p < 1`) or any target is leaked, and non-ascending or repeated targets in noisy X/Y-basis measurements (e.g. `MX(p) 3 4 2`, `MRX(p) 3 4 2`) are not guaranteed to match shot-for-shot because Stim's `collapse_x`/`collapse_y` sort and deduplicate superposed targets internally.
- Repeated targets in a noise channel conditioned on `0`/`1` (e.g. `X_ERROR[CONDITIONED_ON_SELF: 0](p) 0 0`, or a repeated pair in `CONDITIONED_ON_PAIR`) do not match, because `CosetsideSimulator` and `MagicsideSimulator` check the conditions once for all targets (see [Instructions with Repeated Qubit Targets](#instructions-with-repeated-qubit-targets)).

## Magicside Non-Clifford Simulator (`MagicsideSimulator` & `MagicsideSampler`)

`MagicsideSimulator` and `MagicsideSampler` extend `stimside` to non-Clifford Phase-QFE (Quadratic-Form Expansion) simulation over moving CHP stabilizer references, supporting arbitrary interleavings of Clifford gates, Pauli measurements/resets/feedback, non-Clifford magic gates (`T`, `T_DAG`, `CCZ`), non-Pauli Clifford fault channels, and batched leakage tracking (`LeakageUint8Magic`).

### Supported Magic Gates & `CLIFFORD_FAULT` Tags

Stim does not define native opcodes for non-Clifford unitaries or stochastic Clifford faults, so `magicside` encodes them on zero-argument identity instructions `I[...]`:
- **`I[T] q0 q1 ...`** and **`I[T_DAG] q0 q1 ...`**: Applies $T = \mathrm{diag}(1, e^{i\pi/4})$ or $T^\dagger = \mathrm{diag}(1, e^{-i\pi/4})$ to each target qubit independently.
- **`I[CCZ] a0 b0 c0 ...`**: Applies $\mathrm{CCZ} = \mathrm{diag}(1,1,1,1,1,1,1,-1)$ to each consecutive triple of distinct qubits `(a, b, c)` (`len(targets)` must be a multiple of 3).
- **`I[CLIFFORD_FAULT: (p1, GATE1) (p2, GATE2) ...]`**: Stochastic Clifford fault slot executing disjoint 1Q targets (for 1Q gates) or disjoint 2Q pairs (for 2Q gates); with remaining probability $1 - \sum_k p_k$, identity is applied. Fault channels can also be supplied programmatically via `CliffordFaultChannel(step_index=..., branches=(FaultBranch(prob=..., gate_name=..., targets=(0,)), ...))` (or `targets=(0, 1)` for 2Q branches).

### Execution Modes (`fault_mode` $\times$ `backend`) and Query Reuse (`PrepareQueries` / `EvaluateQueries`)

`MagicsideSimulator` supports four execution combinations via `fault_mode` (`"DIRECT"` or `"SELECTOR"`) and `backend` (accepted values: `"STREAM"` and `"QUERY"`):
- **`fault_mode="DIRECT"`** compiles conjugated Clifford faults directly as sequential trajectory phase-rotation records without ancilla qubits.
- **`fault_mode="SELECTOR"`** activates stochastic Clifford faults via joint one-hot selector ancillas at $t=0$ (compiling controlled-Pauli faults via exact 1-gate `CCZ` shortcuts and analytically tracing out selector ancillas at readout via `get_qfe_expansion(..., trace_selectors=True)`).
- **`backend="STREAM"`** advances shot trajectories chronologically (supporting `fault_mode="DIRECT"` live streaming with `interactive_do(...)`, `sync_tableside_rng=True`, and `LeakageUint8Magic`, as well as compiled `"DIRECT"`/`"SELECTOR"` trajectories).
- **`backend="QUERY"`** shares a single compiled scalar-network segment-tree plan (`Q1`/`Q2`) across a batch or across explicit fault/outcome realizations (compatible with Clifford/magic gates, Pauli measurements/resets/feedback, and Clifford/Pauli faults; combining `backend="QUERY"` or `fault_mode="SELECTOR"` with `LeakageUint8Magic`, `sync_tableside_rng=True`, or `interactive_do(...)` raises `ValueError`).

For direct query reuse and structural budget enforcement (`QueryBudget` / `QueryBudgetExceededError`), use `PrepareQueries` (`prepare_queries`) and `EvaluateQueries` (`evaluate_queries`):

> **Realization & Marginalization Semantics in `EvaluateQueries`:** Unspecified `CLIFFORD_FAULT` slots in `realization["faults"]` default to `0` (identity / no fault) unless `rng` is passed with `realization=None` (which samples a single Monte Carlo fault realization). By contrast, unpinned Pauli noise (`X_ERROR`, `DEPOLARIZE1`, etc.) is marginalized exactly when not sampling, and pure marginal queries (`mass`, `acceptance`, `fidelity`, `prefix_probs` without `sample_measurements`) over many unpinned random measurements branch exponentially. A `QueryBudget` with `on_budget_exceeded="raise"` (the default) stops them with `QueryBudgetExceededError` once `max_terms` or `max_contraction_ops` is exceeded (the defaults, 4096 and 1,000,000, still allow minutes of work), while `on_budget_exceeded="fallback"` re-runs the enumeration without a budget.

```python
import stim
import stimside

query_circuit = stim.Circuit("""
    H 0
    I[T] 0
    I[CLIFFORD_FAULT: (0.1, S)] 0
    I[T] 0
    I[T] 0
    I[T] 0
    H 0
    M 0
""")

plan = stimside.PrepareQueries(
    query_circuit,
    fault_mode="SELECTOR",
    budget=stimside.QueryBudget(max_terms=1024, on_budget_exceeded="raise"),
)
res_clean = stimside.EvaluateQueries(
    plan,
    realization={"faults": {0: 0}, "measurements": {0: 1}},
    queries=("mass", "prefix_probs"),
)
res_fault = stimside.EvaluateQueries(
    plan,
    realization={"faults": {0: 1}, "measurements": {0: 1}},
    queries=("mass", "prefix_probs"),
)
print(res_clean.mass, res_fault.mass, res_fault.prefix_probs)
print(res_fault.diagnostics.peak_terms, res_fault.diagnostics.cache_hits)
```

### Native Batch Engine & Operational Limits

- **Default ON & compiled stream exception:** In live streaming mode
  (`fault_mode="DIRECT"`, `backend="STREAM"`), `MagicsideSimulator` keeps per-shot expansions in
  the C++ batch engine (`libmagic_kernels.so`, wrapped by `MagicBatchEngine` and
  `LiveExpansions`) by default, **except** when non-empty `fault_realizations` is passed with
  a trivial op handler and `sync_tableside_rng=False`, which runs the compiled stream path and
  ends with a plain Python `list` in `_live_exps` (as `fault_mode="SELECTOR"` and
  `backend="QUERY"` also do).
- **Per-call Python reference fallbacks & per-`clear()` switch check:** While `_live_exps` stays
  in the engine, individual calls still fall back to the Python reference code (via copy-out /
  copy-in or fallback dispatch) for blocks refused by `block_table`, non-encodable measurement
  or reset axes, malformed factor lists, `peek_pauli_born_batch` after a compiled run, non-plain
  bool/integer arrays in `postselect_z_batch` or `do_unmatched_noisy_reset_z`, and fault-branch
  draws under sync RNGs or forced realizations (drawn in Python before the batched engine inject;
  sync-RNG unmatched resets also step shot-by-shot via engine peek/apply calls). The internal
  engine switch is read on every `clear()`.
- **Fallback only on failed numerics self-check (`libmagic_kernels.so` still required):**
  `MagicsideSimulator` requires `libmagic_kernels.so` to run and does **not** run without a
  loadable library. Automatic fallback to the Python reference list path applies only when
  `libmagic_kernels.so` loads, `engine_numerics_available()` (`numerics_match_numpy()`) returns
  `False`, and the non-engine QFE kernels in the same library remain usable.
- **Operational limits:**
  - **Not async-signal-safe (`FNF-31`):** Re-entrant calls into an engine from a signal handler
    or GC finalizer on the owning thread raise `RuntimeError` (and `close()` is deferred until
    the active native section exits), but the wrapper is not async-signal-safe at arbitrary
    opcode boundaries; do not touch an engine from signal handlers or finalizers on the owning
    thread.
  - **Cross-engine lock order (`FNF-32`):** Each engine has its own per-engine lock (independent
    engines run concurrently; one shared engine is serialized), so nesting calls across two
    different engines in opposite orders across threads or signal handlers can deadlock.
  - **`os.fork()` behaviour (`FNF-34`):** `os.fork()` takes no engine locks in the parent; in
    the child, locks and flags are renewed via `os.register_at_fork(after_in_child=...)`.
    Engines idle at `fork()` (or created afterward) work normally in the child, whereas any
    engine whose native section was active on another thread at the moment of `fork()` is
    poisoned in the child (its handle is never freed there and any subsequent use raises
    `RuntimeError`).
  - **Copy, pickling, and failed-run lifecycle:** `copy.copy(sim)` returns an independent simulator
    copy (cloning both the native engine store and mutable state including pending non-Clifford
    gates, measurement columns, branch masses, correlated-error flags, reference tableau, handler
    state, and RNGs) in both engine-backed and Python-list modes. Custom user op handlers must be
    deep-copyable or define `__copy__` or `__deepcopy__`; otherwise `copy.copy(sim)` raises a
    `TypeError` naming the handler class. Any back-reference from a deep-copied handler to its
    simulator (including bound methods and nested containers) is remapped to the new copy in both
    engine modes. Direct `copy.deepcopy(sim)` and `pickle.dumps(sim)` raise `TypeError` (and
    `LiveExpansions.__getstate__` raises `TypeError`). If `run()` raises (including on instruction
    0), subsequent `run()`, `interactive_do()`, and `finish_interactive_run()` calls—including on
    copies of that simulator—raise `ValueError` until `clear()` resets it; failed
    `interactive_do()` calls are not guarded and leave partial state.

### Stabilizer-Branch Engine (Method C)

- **Private switch & API stability:** `MagicsideSimulator` includes an opt-in stabilizer-branch
  engine (Method C) for `fault_mode="DIRECT"`, `backend="STREAM"`. The default remains the term
  engine (`"terms"`), keeping `stimside.__all__` (38 top-level exports), `MagicsideSampler` public
  keyword arguments, and default-engine golden digests outside `magic_branch` unchanged (aside from
  `c08_magic_with_leakage/magic_sync`, updated for the `I[CCZ]` skip rule). Enable it process-wide
  via `STIMSIDE_MAGICSIDE_ENGINE="branches"` (validated when a `MagicsideSimulator` is built, not at
  import; `""` or `"terms"` selects `"terms"`, `"branches"` selects `"branches"`, and typos raise
  `ValueError` on construction) or per instance via private keyword-only
  `MagicsideSimulator(..., _engine="branches")` (`"terms"`, `"branches"`, or `None`; re-checked on
  every `clear()`).
- **Architecture & C++17 kernel:** Core state evolution runs in C++17
  (`_native/branch_kernels.hpp` compiled into `libmagic_kernels.so`, 23 production `mbr_*` exports,
  ABI sentinel `mbr_abi_v2` verified via `branch_abi_ok()` on store creation, `-ffp-contract=off`),
  combining a lazy moving unitary-only Clifford frame, per-shot multi-word Pauli frames, sparse
  noise sampling (`NoiseBlock`), a bounded trie transition store with shared measurement Pauli keys
  and merging of bit-identical states, bounded split search, rank-based Clifford detection, and
  multi-branch GF(2) measurement absorption (24 test-only exports live outside wheels in
  `test_data/branch_test_api/`).
- **Limits, probe, switch & handover budget:**
  - **Default limits & when to raise `max_components`:** In branch mode, `max_components=None`
    defaults to **256** branches per node—both on `MagicsideSimulator` directly and through
    `MagicsideSampler` (including when only `on_budget_exceeded="raise"` is passed; a cap is taken
    from `query_budget.max_terms` only when the caller explicitly passes `query_budget`, and
    lowering `max_components` on a warm store enforces the new cap symmetrically on cache hits,
    peeks, and misses and clears when needed). A store work limit of **`1_500_000`** operations
    (resolve leaves, split-search steps, and measurement pairwise overlaps) is armed only during the
    probe, and each resolve split search is bounded by **`kSplitSearchCap = 1500`** calls. Default
    `max_components=256` suffices for W2m with `fast_leakage=True` (peak `8`), whereas W2m with the
    default loss handler reaches up to `128–256` branches and circuits such as 9 disjoint `I[CCZ]`
    reach `512` branches; pass an explicit larger `max_components` (for example
    `max_components=4096`) for circuits or ablations that legitimately cross `256` branches so they
    stay on the branch engine.
  - **Pre-sampling probe (`_probe=True` default, `_probe=False` skips):** On the first `run()`, the
    simulator runs throw-away batches (~1,000 shots) from an independent derived seed stream on a
    fresh store and discards the probe's shots in every case. If a limit trips, it emits one
    `MagicsideEngineWarning` (naming the instruction, count, limit, `_engine="terms"`, and that a
    larger `max_components` may keep the branch engine) and switches the simulator and later copies
    permanently to the term engine (matching `_engine="terms"` bit for bit). Passing
    `on_budget_exceeded="raise"` or an explicit `query_budget` raises `QueryBudgetExceededError`
    instead of switching.
  - **Mid-sampling switch, lockstep (`_lockstep=True`), & handover term budget:** If a batch trips
    `max_components` during sampling (and `on_budget_exceeded` was not explicitly `"raise"`), the
    simulator never re-draws the batch: it emits one `MagicsideEngineWarning`, replays the exact
    same batch on the term engine in lockstep mode (`_lockstep=True`, following the branch engine's
    draw schedule), checks that all measurement columns completed before the tripping instruction
    agree bit for bit, and delivers the batch (staying on lockstep terms after 8 tripped batches
    with a second warning). After a probe or switch hand-over, the term engine runs with a handover
    term budget of **`4,096`** terms per shot (`_DEFAULT_HANDOVER_TERM_MAX_COMPONENTS`), or of the
    caller's explicit `max_components` if that is larger (checked before expanding remaining block
    steps or fanning out copies), raising
    `QueryBudgetExceededError` naming both limits rather than OOMing on circuits like 9 disjoint
    `I[CCZ]`; direct unbudgeted `_engine="terms"` runs remain uncapped. With `_lockstep=True` on
    `_engine="terms"`, both engines produce identical measurement records for the same seed
    (`256,128` shots / `3,671,296` bits checked with `0` mismatches via
    `benchmarks/check_identical_shots.py`).
- **Early stop for postselected shots (opt-in):** Pass `_postselected_detectors` (detector indices
  or boolean mask) to `MagicsideSimulator`, or `_early_stop=True` to `MagicsideSampler` (which
  forwards the task's `postselection_mask`). Shots whose listed detector fires are parked right
  after that `DETECTOR` instruction in both engines: the firing detector is reported, later
  records/detectors/observables are zeroed, kept shots are bit-identical **in branch mode and in
  term lockstep mode (`_lockstep=True`)** without a loss handler (on the default non-lockstep term
  engine, parked shots skip Born draws so the output distribution stays exact without kept-shot
  bit-identity; with a loss handler, kept shots preserve the exact distribution), and
  `sim._get_parked_mask()` returns the per-shot parked flag of the last batch. Note: with
  `_early_stop=True`, `MagicsideSampler`'s `leakage_count` counts a parked shot's leaks only up to
  its stop point.
- **Loss semantics (`LeakageUint8Magic`):** Under `unconditional_condition_on_U=True` (default),
  `I[CCZ]` triples with any leaked qubit (`state >= 2`) are skipped whole per shot without warning,
  and `LeakageUint8Magic(fast_leakage=True)` enables single-qubit acceleration on circuits with
  `I[CCZ]` (reducing W2m loss peak branches from `128` to `8`). `I[T]` and `I[T_DAG]` apply
  unconditionally across all shots to the frozen computational state with a warn-once `UserWarning`
  per run (under `unconditional_condition_on_U=False`, `I[T]`, `I[T_DAG]`, and `I[CCZ]` all act
  unconditionally with the warning).
- **Where each engine is faster (commit `0fb88e9`, pinned `taskset -c 0`, 3 interleaved rounds, `AMD EPYC 7B13`):**
  - **Branch engine faster:** Structured QEC and cultivation with magic gates—W2m Pauli `1e-3` at
    `B=4096` (`1,024,000` shots from fresh start, P1): **`194.0k`** vs `10.1k` sps (**19.12×** full;
    **`225.8k`** = **22.24×** with early stop vs `terms` without early stop); W2m loss `1e-3`
    (`204,800` shots from fresh start, P3) with `fast_leakage=True`: **`43.8k`** vs `6.1k` sps
    (**7.21×** full; **`72.5k`** = **11.95×** with early stop vs `terms` without early stop);
    fresh-start batch sweep (`benchmarks/README.md` Table 3): X-memory `d=3` (`16,384` shots/cell,
    `k=0..6` T gates) **`3.12×–3.91×`** at `B=64`, **`4.55×–6.05×`** at `B=256`, **`6.90×–11.53×`**
    at `B=4096`, and leaky surface code `d=3` (`16,384` shots/cell) **`1.48×`** at `B=64` (`5,509`
    vs `3,723` sps) and **`1.92×`** at `B=4096`.
  - **Term engine or Cosetside faster:** High-distance leaky Clifford circuits in Table 3 (`sc_d5`,
    `4,096` shots/cell: `843–4,245` vs `900–4,760` sps, `0.71×–0.94×` across `B=64..16384`;
    `sc_d7`, `2,048` shots/cell: `173–384` vs `238–1,103` sps, `0.35×–0.66×` at `B=64, 1024, 4096`
    with `B=256` near parity at `1.09×`—where `CosetsideSimulator` reaches `3,870.1` sps on `sc_d5`
    at `B=64` in Table 2; use `CosetsideSimulator` or `_engine="terms"`), and unstructured random T
    circuits (`rand_n10`/`rand_n12`, where the probe trips in `<0.5 s` and hands off to the term
    engine at `827–1,099` / `178–278` sps in Table 3 vs `913–1,159` / `201–282` sps direct, a
    `~1–12%` probe/handoff overhead on short fresh-start batches).
- **Store caps, memory per worker, determinism & copying:** Both the node cap
  (`_BRANCH_STORE_MAX_NODES = 300_000`) and byte cap (`_BRANCH_STORE_MAX_BYTES = 512 MiB`, covering
  native store plus Python frame trie and event tables) are checked at batch start (`clear()`),
  never mid-batch. Each `sinter.collect` worker owns its own independent store (~`98–449 MiB` peak
  RSS per worker on W2m 1M-shot runs; budget up to ~`512 MiB` plus Python overhead per worker).
  Branch mode (and term `_lockstep=True` mode) draws sparse Pauli noise and measurement outcomes
  interleaved from **one `np_rng` generator** per D4 (`magic_branch` golden digests reflect the
  IP11 outcome rule and IP5 sparse noise stream): draws are independent of store state, so seeded
  output is bit-identical across warm, cold (`_BRANCH_STORE_MAX_NODES = 0`), and small-cap stores,
  but changing a noise strength shifts later measurement draws (no common random numbers across
  noise levels). `BranchStore` and `BranchState` refuse `copy` and `pickle`; `copy.copy(sim)`
  shares the `RLock`-guarded store safely, detaching shared owners on clear, and stores busy across
  `os.fork()` are poisoned in the child. Non-default `atol` is rejected in branch mode
  (`ValueError`), as are `backend="QUERY"`, `fault_mode="SELECTOR"`, non-`None`
  `fault_realizations`, `sync_tableside_rng=True`, and `state_vector` for `num_qubits > 26`.
- **Diagnostic counters & benchmarks:** `sim._branch_counters()` returns 18 keys (working even
  after a probe or mid-sampling switch to terms): `store_nodes`, `store_bytes_estimate` (native +
  Python tables), `store_clears`, `transitions_new` and `transitions_hit` (each keyed by `T`,
  `CCZ`, `SKIP`, `CFAULT`, `MEAS`, `PEEK`, `POST`, `URESET`; these count **distinct keys per batch
  call**, not shots, so they depend on batch size), `resolve_calls`, `splits`, `subcache_hits`,
  `subcache_misses`, `meas_definite`, `meas_absorbed`, `meas_forked`, `branches_hist` (the
  **per-shot peak** branch count histogram; switched batches are omitted), `faults_realized`
  (`pauli_faults` with handler Y counted once, `skipped_gates`, `skipped_cczs`, and
  `shots_with_fault`—all cumulative running totals across batches), `engine_used`, `probe`,
  `switched_batches`, and `parked_shots` (cumulative). `sim._branch_peak_per_shot()` returns the
  last batch's per-shot peak as `int16[(batch_size,)]`. See `benchmarks/README.md` for P1–P3,
  `B=64..16384` sweeps, `benchmarks/bench_branch_p1_p3.py`, `benchmarks/check_identical_shots.py`,
  `tools/branch_mutants/run_branch_mutants.py`, and `stimside-paper-results/2` JSONL output in
  `benchmarks/bench_magic_suite.py`.

### Detector & Observable Conversion (`m2d_reference_mode`)

Because Stim ignores `I[T]`/`I[T_DAG]`/`I[CCZ]` tags when computing a Clifford reference sample, `MagicsideSimulator(..., m2d_reference_mode=...)` supports four reference modes for `get_reference_sample()`, `get_detector_flips()`, and `get_observable_flips()`:
- **`"auto"` (default)**: Selects `"magicside"` when the circuit contains `I[T]`, `I[T_DAG]`, or `I[CCZ]`, and `"stim"` otherwise.
- **`"magicside"`**: Evaluates the noiseless non-Clifford circuit (respecting per-shot `sweep_bits` and deterministic leakage projections) and converts measurement flips via `compile_m2d_converter(skip_reference_sample=True)`.
- **`"stim"`**: Uses Stim's standard Clifford reference sample (`circuit.compile_m2d_converter()`).
- **`"zero"`**: Uses the all-zero measurement reference directly.

### Leakage Handling with `LeakageUint8Magic`

`LeakageUint8Magic` (producing `CompiledLeakageUint8Magic`) subclasses `LeakageUint8Coset` for `MagicsideSimulator` (`fault_mode="DIRECT"`, `backend="STREAM"`):
- Conditioning on computational states `0` or `1` collapses arbitrary non-Clifford superpositions in the requested Pauli basis according to the exact Born probability $P(-1) = \|\Pi_1 |\psi\rangle\|^2 / \||\psi\rangle\|^2$ (for example $\cos^2(\pi/8)$ or $\sin^2(\pi/8)$).
- `MPAD[LEAKAGE_MEASUREMENT: (p, U) (q, 2) : targets]` supports the non-collapsing computational subspace key `U`, emitting outcomes conditioned on whether each target is unleaked (`state < 2`) vs leaked (`state >= 2`) **without** projecting coherent magic superpositions such as $T|+\rangle$.

> [!WARNING]
> **Non-Clifford Gates on Leaked Qubits:** With `unconditional_condition_on_U=True` (default), `I[CCZ]` follows the rule of untagged two-qubit Clifford gates: a triple with a leaked qubit (`state >= 2`) is skipped whole, per shot, without a warning. `I[T]` and `I[T_DAG]` are **not skipped**: whenever a target has `state >= 2` in any shot of the batch, `CompiledLeakageUint8Magic` emits a `UserWarning` and still applies the gate in all shots to the qubit's frozen computational state. This changes no outcome unless a later instruction reads or couples to that frozen state (an untagged measurement, a two-qubit `CONDITIONED_ON_*` tag with a leaked state key, or `I[CLIFFORD_FAULT: ...]`). With `unconditional_condition_on_U=False`, `I[T]`, `I[T_DAG]` and `I[CCZ]` all act in every shot, with the same `UserWarning`.

### Sinter Sampling with `MagicsideSampler`

`MagicsideSampler` subclasses `sinter.Sampler` (compiling to `CompiledMagicsideSampler`) and integrates directly with `sinter.collect(...)` and `stimside` decoders (`BaseDecoder`, `MarginalDecoder`, `BranchAndBoundDecoder`, `CallableDecoder`):

```python
import sinter
import stim
import stimside

qec_circuit = stim.Circuit("""
    H 0 1 2
    REPEAT 4 {
        I[T] 0 1 2
    }
    H 0 1 2
    X_ERROR(0.01) 0 1 2
    M 0 1 2
    DETECTOR rec[-3] rec[-2]
    DETECTOR rec[-2] rec[-1]
    OBSERVABLE_INCLUDE(0) rec[-1]
""")

if __name__ == "__main__":
    stats = sinter.collect(
        num_workers=2,
        max_shots=1024,
        tasks=[sinter.Task(circuit=qec_circuit, decoder="magicside")],
        custom_decoders={
            "magicside": stimside.MagicsideSampler(
                op_handler=stimside.LeakageUint8Magic(),
                dem_decoder="pymatching",
            )
        },
    )
    print(stats[0].shots, stats[0].errors)
```

> [!NOTE]
> `sinter.collect` starts its workers with `spawn` and waits on them without a timeout: if a worker process dies without reporting (killed for memory, a native abort, or `os._exit`), `collect` blocks forever. Run long multi-worker collections under an outer timeout (for example `timeout -k 10 <seconds> python ...`), and set `OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1` so the workers don't oversubscribe the machine.

### Top-Level `stimside` Exports

All four simulators, samplers, op handlers (the classes are named `LeakageUint8Flip`, `LeakageUint8Tableau`, `LeakageUint8Coset` and `LeakageUint8Magic`; the older names `LeakageUint8` and `CompiledLeakageUint8` survive only as aliases inside the `leakage_uint8_flip` and `leakage_uint8_tableau` submodules and are not exported at the package root), `TrivialOpHandler`, decoders, and Magicside query primitives are exported directly at the package root (`import stimside`):
- **Simulators & samplers:** `FlipsideSimulator`, `FlipsideSampler`, `TablesideSimulator`, `TablesideSampler`, `CosetsideSimulator`, `CosetsideSampler`, `MagicsideSimulator`, `MagicsideSampler`, `CompiledMagicsideSampler`.
- **Op handlers:** `OpHandler`, `CompiledOpHandler`, `TrivialOpHandler`, `LeakageUint8Flip`, `CompiledLeakageUint8Flip`, `LeakageUint8Tableau`, `CompiledLeakageUint8Tableau`, `LeakageUint8Coset`, `CompiledLeakageUint8Coset`, `LeakageUint8Magic`, `CompiledLeakageUint8Magic`.
- **Decoders & DEM generation:** `LeakageDecoder`, `BaseDecoder`, `CallableDecoder`, `MarginalDecoder`, `BranchAndBoundDecoder`, `MarginalLeakageDemGenerator`.
- **Magicside query & fault channels:** `PrepareQueries`, `EvaluateQueries`, `prepare_queries`, `evaluate_queries`, `QueryBudget`, `QueryBudgetExceededError`, `PreparedQueryPlan`, `QueryResult`, `QueryDiagnostics`, `CliffordFaultChannel`, `FaultBranch`.

Skip-mode certificate and compiled-handler helpers live in submodules rather than the package root (keeping the 38 top-level exports fixed): `CompiledLeakageUint8FlipSkip` in `stimside.op_handlers.leakage_handlers.leakage_uint8_flip_skip`, and `check_frame_exact`, `FrameExactnessError`, `FrameExactnessReport`, `Violation`, `classify_1q`, `classify_2q`, `gate_table`, `is_pure_u_condition`, `parse_leakage_tag_skip`, and `MAX_REPORTED` in `stimside.op_handlers.leakage_handlers.frame_exactness`.
