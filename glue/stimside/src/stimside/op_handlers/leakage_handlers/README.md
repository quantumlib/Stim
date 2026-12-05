# Leakage Tags

The leakage noise tag family is designed to support leakage errors:

Basically, each qubit has hidden classical state, and these tags allow you to manipulate that state,
and use the tracked state to add Pauli noise to the simulator

Leakage tags start with `LEAKAGE` or `CONDITIONED_ON`, to make them easy to notice and to not waste time
parsing a tag you don't care about. The four engine-specific handlers are exported at the `stimside`
package root as `LeakageUint8Flip`, `LeakageUint8Tableau`, `LeakageUint8Coset`, and `LeakageUint8Magic`
(the older names `LeakageUint8` and `CompiledLeakageUint8` remain only as aliases of the `Flip` and `Tableau`
classes inside the `leakage_uint8_flip` and `leakage_uint8_tableau` submodules, and are not exported at the package root;
`LeakageUint8Flip(skip_leaked_gates=True)` compiles to `CompiledLeakageUint8FlipSkip`, which lives in
`stimside.op_handlers.leakage_handlers.leakage_uint8_flip_skip` and is not exported at the package root).

The leakage tags follow the general form:

    `LEAKAGE_NAME: (arg0) (arg1) ...`

Each argument contains comma separated fields depending on the leakage tag.

Leakage states are integers: `0` and `1` are the computational states of an unleaked qubit and
`2` to `9` are the leaked states (`U` is any unleaked state). A tag with a state above `9` raises
`ValueError` when it is parsed.

The leakage tags are as follows:

#### LEAKAGE_CONTROLLED_ERROR - if first qubit is leaked, apply an error to second qubit

Arguments look like:

    (p, 2-->X) = if first qubit is in 2, do X_ERROR(p) to the second qubit

The controlling leakage state must be a leaked state, an integer from 2 to 9. Supported in `FlipsideSimulator`
in both default (`skip_leaked_gates=False`) and skip (`skip_leaked_gates=True`) modes (acts on the target
qubit regardless of target leak state whenever the control matches).

#### LEAKAGE_TRANSITION_1
Apply transitions from single qubit leakage states to other single qubit leakage states

Arguments look like:

    (p, 2-->3) = if the qubit is in 2, transition to 3 with probability p

There is a quick syntactic sugar for symmetric processes:

    (p, 2<->3) = (p, 2-->3) (p, 3-->2)

You can specify an unleaked state using `U`

    (p, U-->2) (p, 2-->U)

With a `U` input, an unleaked qubit, regardless of computational state, will undergo the transition with probability `p`.
`0` and `1` are also accepted as inputs (the transition only fires in that Z state, collapsing superpositions)
and as outputs (resetting the qubit into that Z state without depolarizing it); see the notes at the end.
If you don't want the collapse, you can include `(p, U-->2)` where `p` is the average of the probability for the more
specific matching processes `(p0, 0-->2)` and `(p1, 1-->2)`.

#### LEAKAGE_TRANSITION_Z

As with `LEAKAGE_TRANSITION_1`, except supports transitions into known qubit Z states.
In default `FlipsideSimulator` (`skip_leaked_gates=False`), this tag is only valid in circuit locations where
the Z state of the qubit is known under error-free execution.

`0` and `1` are valid state arguments.
Processes with these states as inputs will occur only when the qubit is in the given known state.
Processes with these states as outputs will prepare the qubit into that state, unleaking it but not depolarizing it.

    (p, 0-->2) (p, 2-->1)

As such, in default mode (`skip_leaked_gates=False`), this gate is implementable only by simulators and in
circuit locations where the single qubit Z state is known. `LeakageUint8Flip(skip_leaked_gates=True)` rejects
`LEAKAGE_TRANSITION_Z` with `FrameExactnessError` (reason code `UNSUPPORTED_TAG`); use `LEAKAGE_TRANSITION_1`
with the same arguments instead, which needs no known Z state (write `R[LEAKAGE_TRANSITION_Z: ...] q` as
`R q` followed by `I[LEAKAGE_TRANSITION_1: ...] q`).

Like `LEAKAGE_TRANSITION_1`, it accepts non-leakage state transitions as well,
permitting you to implement arbitrary state dependant behaviour.

    (p, 0-->1), (p, 1-->0)

The general unleaked state `U` is not a valid argument.

#### LEAKAGE_TRANSITION_2
Apply transitions from leakage states over a qubit pair to other leakage states

Arguments look like:

    (p, 2_3<->3_4) = if this pair is in (2, 3), transition to (3, 4) with probability p

Computational states are handled similarly to `LEAKAGE_TRANSITION_1`

    (p, U_2-->U_3) =    if the first qubit is unleaked and the second qubit is in 2,
                        with probability p, transition the second qubit to 3.

    (p, U_2-->3_U) =    if the first qubit is unleaked and the second qubit is in 2,
                        with probability p, leak the first qubit to 3 and unleak the second qubit.

A qubit that transitions to `U` (or `V`/`D`) is fully depolarized when the transition fires, whether its
input is leaked (`>= 2`, which also unleaks it) or unleaked (`U`, `0`, or `1`).
A `0` or `1` output instead resets the qubit into that Z state without depolarizing it (whatever its input),
and a leaked qubit transitioning to `X`, `Y` or `Z` is reset to `0` before that Pauli is applied.

When several keys of one tag match a qubit (e.g. `U` and `1` in `(p, U-->2) (q, 1-->3)`), each matching
key is applied in order; a key's "no transition" outcome leaves the state unchanged, so a later key's
transition overrides an earlier one (the same in all four simulators and every mode).

On the output side, you can also use `V` to indicate an unleaked state that is not the same
the input unleaked state. A qubit that selects to transition `U --> U` is left alone, but one
that transitions `U --> V` is fully depolarized.

    (p, U_2-->V_3) =    if the first qubit is unleaked and the second qubit is in 2,
                        with probability p, depolarize the first qubit and transition the second qubit to 3.

`D` is another unleaked output: the qubit is fully depolarized without being reset (from a leaked
input, `D` acts like `U`).

    (p, 2_U-->2_D) =    if the first qubit is in 2 and the second qubit is unleaked,
                        with probability p, depolarize the second qubit.

Any unleaked input state matches to `U`. As with `LEAKAGE_TRANSITION_1`, each leg also accepts `0`/`1`
(e.g. `(p0, 0_2-->2_2)`), which collapses that qubit's superpositions. To avoid the collapse,
you can include `(p, U_2-->2_2)` where `p` is the average of the probability for the more
specific matching processes `(p0, 0_2-->2_2)` and `(p1, 1_2-->2_2)`.

If you have a strong desire for new instructions supporting known or partially known pair states,
like `LEAKAGE_TRANSITIONS_UZ` or `LEAKAGE_TRANSITIONS_ZZ`, reach out.

#### LEAKAGE_PROJECTION_Z

This tag can be applied to `M`/`MZ`, `MR`/`MRZ`, `MX`, `MY`, `MRX` and `MRY` gates, and determines the classical outcome of the measurement.
Under `FlipsideSimulator` with `LeakageUint8Flip(skip_leaked_gates=True)`, `MY` and `MRY` are rejected by the frame-exactness
certificate (`Y_BASIS`), and `M`/`MZ`/`MR`/`MRZ`/`MX`/`MRX` are supported with asymmetric `0`/`1` readout without requiring a
definite noiseless state in the measurement basis.
In particular, it does not change the leakage state of involved qubits.

Arguments look like:

    (p, 2) = if the qubit is in 2,  the measurement is set to 1 with probability p, else set to 0

Similar to `LEAKAGE_TRANSITION_Z`, we accept argument that depend on the known Z state as well:

    (p, 1) = if the qubit is in 1,  the measurement is set to 1 with probability p, else set to 0
    (p, 0) = if the qubit is in 0,  the measurement is set to 1 with probability p, else set to 0

Notice that the `p` in `(p, 1)` is the probability that a qubit in 1 is read out correctly,
and the `p` in `(p, 0)` is the probability that a qubit in 0 is readout incorrectly.

Each `(p, s)` is the probability that a target in state `s` reads `1` (for `MX`, `MY`, `MRX` and `MRY`, `0` and `1`
are the outcomes in that basis), so the probabilities need not sum to 1, e.g. `(0.0, 0) (1.0, 1) (0.8, 2)`.
An unleaked target whose state isn't listed is read correctly, and a readout error changes only the recorded bit, not the qubit.
A leaked qubit reports `1` with the probability listed for its state (`0` if its state isn't listed), whatever its computational state.

The general unleaked state `U` is not a valid argument.

After the measurement, the leaked targets are fully depolarized.

#### LEAKAGE_SWAP

`SWAP[LEAKAGE_SWAP] 0 1` is a `SWAP` that also swaps the leakage states of each target pair, pair by pair from left
to right. Unlike the other leakage tags it takes no arguments (`LEAKAGE_SWAP`, not `LEAKAGE_SWAP: ...`), and it is
only allowed on `SWAP`. An untagged `SWAP` never moves leakage states.

`TablesideSimulator`, `CosetsideSimulator`, and `MagicsideSimulator` apply the computational `SWAP` to every pair,
leaked qubits included (whatever `unconditional_condition_on_U` is), so a leaked qubit's frozen computational state moves with it.
`FlipsideSimulator` (default `skip_leaked_gates=False`) swaps the Pauli frames; with `skip_leaked_gates=True`,
`SWAP[LEAKAGE_SWAP]` always executes (even when a qubit is leaked), moving both the stored frozen frame bits
and the leakage states. The qubit that receives a leak counts as an unleaked-to-leaked transition,
so `get_unleaked_to_leaked_records()` over-counts moved leaks. `MarginalLeakageDemGenerator` does not model moved
leakage: it and the decoders built on it raise `NotImplementedError` for circuits with this tag, except the loss oracle
(`loss_oracle=True`), which treats it as a plain `SWAP`, with a warning. See "`SWAP[LEAKAGE_SWAP]`" in the top-level
README.


#### Untagged gates on leaked qubits
In default mode (`LeakageUint8Flip()`, `skip_leaked_gates=False`), `FlipsideSimulator` fully depolarizes a qubit when it leaks and again right after any `M`, `MX`, `MY`, `MR`, `MRX`,
`MRY`, `R`, `RX` or `RY` on it (not after `MPP`, `MXX`, `MYY` or `MZZ`), and applies untagged gates to it as usual
("scrambled, then applied"). With `LeakageUint8Flip(skip_leaked_gates=True)`, `FlipsideSimulator` freezes a leaked qubit's
stored computational state and skips untagged unitary Clifford gates and non-heralded noise on certified CSS-type circuits
(matching `TablesideSimulator`, `CosetsideSimulator`, and `MagicsideSimulator` default skip rules, and raising
`FrameExactnessError` at compile time if a circuit falls outside the certified fragment). `TablesideSimulator`, `CosetsideSimulator`, and `MagicsideSimulator` freeze its
computational state when it leaks. By default (`unconditional_condition_on_U=True`) untagged unitary Clifford gates and
non-heralded noise then skip it ("skipped"); with `unconditional_condition_on_U=False` they apply to the frozen state
("frozen, then applied").
There is no `LEAKAGE_DEPOLARIZE_1` tag. In `TablesideSimulator`, `CosetsideSimulator`, and `MagicsideSimulator`,
`DEPOLARIZE1[CONDITIONED_ON_SELF: 2](0.75) q` fully depolarizes `q` in the shots where it is in state 2;
default `FlipsideSimulator` (`skip_leaked_gates=False`) doesn't support `CONDITIONED_ON_SELF`, while
`FlipsideSimulator` with `LeakageUint8Flip(skip_leaked_gates=True)` does support `DEPOLARIZE1[CONDITIONED_ON_SELF: 2](0.75) q`.
See "Untagged Instructions on Leaked Qubits" in the top-level README for the details.

#### Per-Engine Tag Support Matrix

| Tag | `Flip` (default) | `Flip` (`skip_leaked_gates=True`) | `Tableau` | `Coset` | `Magic` (`STREAM`+`DIRECT`) | `MarginalLeakageDemGenerator` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `LEAKAGE_TRANSITION_1` | Yes (`0`/`1` out needs known Z) | Yes (no known-Z check) | Yes | Yes | Yes | Yes (`U`, `2..9` inputs; `0`/`1` inputs raise `NotImplementedError`) |
| `LEAKAGE_TRANSITION_2` | Yes (`0`/`1`/`X`/`Y`/`Z` out needs known Z) | Yes (no known-Z check) | Yes | Yes | Yes | Yes (1 leaked leg; `0`/`1` inputs raise `NotImplementedError`) |
| `LEAKAGE_PROJECTION_Z` | Yes (asymmetric `0`/`1` readout needs known Z) | Yes (`M`/`MZ`/`MR`/`MRZ`/`MX`/`MRX`; `MY`/`MRY` fail `Y_BASIS`) | Yes | Yes | Yes | Yes |
| `LEAKAGE_MEASUREMENT` (`MPAD`) | Yes (`0`,`1`,`2..9`) | Yes (`0`,`1`,`2..9`) | Yes (`0`,`1`,`2..9`) | Yes (`0`,`1`,`2..9`) | Yes (`U`,`0`,`1`,`2..9`) | Yes (`0`,`1`,`2..9`) |
| `LEAKAGE_SWAP` (`SWAP`) | Yes | Yes (always executes) | Yes | Yes | Yes | `loss_oracle=True` only (approx.) |
| `CONDITIONED_ON_SELF` / `OTHER` / `PAIR` | No | Yes (Pauli/noise/`II`/classical-Pauli; pure-`U` self/pair on CSS Cliffords; other tags on `H`-class/2Q Cliffords fail `CONDITIONAL_CLIFFORD`) | Yes | Yes | Yes | Yes (`U`, `2..9`; `0`/`1` raise `NotImplementedError`) |
| `LEAKAGE_CONTROLLED_ERROR` | Yes | Yes (`II`/`II_ERROR`) | No | No | No | No (`ValueError`) |
| `LEAKAGE_TRANSITION_Z` | Yes | No (`FrameExactnessError`, `UNSUPPORTED_TAG`; use `LEAKAGE_TRANSITION_1`) | No | No | No | No (`ValueError`) |
| `LEAKAGE_DETECTOR` (`DETECTOR`) | No | Yes (no-op, requires `: ...` args) | Yes (no-op) | Yes (no-op) | No (`ValueError` at run time) | Ignored |

`LEAKAGE_PROJECTION_Z` and `LEAKAGE_MEASUREMENT` reject a nonzero gate noise argument (e.g.
`M[LEAKAGE_PROJECTION_Z: (0.9, 2)](0.01) 0`) with a `ValueError`: the simulators would ignore it while
Stim's DEM keeps it. Put readout errors in the tag's probabilities or in an explicit `X_ERROR`.

#### Important Behavioral Notes

* **State Collapse When Conditioning on `0` or `1`**: Conditioning on computational basis states `0` or `1` (in `CONDITIONED_ON_SELF` / `CONDITIONED_ON_OTHER` / `CONDITIONED_ON_PAIR`, `LEAKAGE_TRANSITION_1`, `LEAKAGE_TRANSITION_2`, `LEAKAGE_PROJECTION_Z`, or `LEAKAGE_MEASUREMENT`) in `TablesideSimulator`, `CosetsideSimulator`, `MagicsideSimulator`, and `FlipsideSimulator` (with `LeakageUint8Flip(skip_leaked_gates=True)`) projectively collapses any $Z$-basis superposition on the inspected unleaked qubit(s) into `|0>` or `|1>` before evaluating the condition or transition. Use `U` to condition on the unleaked subspace without collapsing superpositions.
* **`0`/`1` in `LEAKAGE_TRANSITION_1`/`LEAKAGE_TRANSITION_2` on `FlipsideSimulator`**: in default mode (`skip_leaked_gates=False`), an input `0`/`1` is matched against the noiseless reference Z value XOR the shot's X frame. A target that is superposed in the noiseless reference is collapsed to `0` there, and each shot gets a 50% Z kick (the measurement back-action). An output `0`/`1` resets the qubit (X frame set so the value is right, plus a 50% Z kick, like `R`). This needs the target's reference Z value to be definite, or collapsed by a `0`/`1` input key of the same instruction; otherwise a `ValueError` is raised. In skip mode (`skip_leaked_gates=True`), `0`/`1` inputs read the total X frame bit relative to the all-zero static reference with a 50% Z kick, and `0`/`1` outputs reset the qubit without requiring a definite noiseless reference Z value.
* **Repeated Qubit Targets**: Any instruction referencing the same qubit multiple times (such as `CX 0 1 1 0` or `I[LEAKAGE_TRANSITION_1: (p, U-->2)] 0 0`) is processed sequentially in left-to-right target order, matching Stim. Exception: in `CosetsideSimulator`, `MagicsideSimulator`, and `FlipsideSimulator` with `skip_leaked_gates=True`, the `0`/`1` conditions of a conditioned noise channel (e.g. `X_ERROR[CONDITIONED_ON_SELF: 0](p) 0 0`, or a repeated pair in `CONDITIONED_ON_PAIR`) are checked once, for all targets, before the noise is applied, so a repeated qubit does not see the noise applied to its earlier copy (`CONDITIONED_ON_OTHER` noise channels with fused copies are evaluated copy by copy); `TablesideSimulator` checks them target group by target group. Separate the copies with `TICK` (stim fuses identical consecutive instructions) to get sequential semantics across all four simulators.
