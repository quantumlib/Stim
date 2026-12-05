import numpy as np
import pytest
import stim  # type: ignore[import-untyped]

from stimside.op_handlers.leakage_handlers.leakage_uint8_coset import (
    LeakageUint8Coset,
)
from stimside.op_handlers.leakage_handlers.leakage_uint8_flip import (
    LeakageUint8 as LeakageUint8Flip,
)
from stimside.op_handlers.leakage_handlers.leakage_uint8_tableau import (
    LeakageUint8 as LeakageUint8Tableau,
)
from stimside.simulator_coset import CosetsideSimulator
from stimside.simulator_flip import FlipsideSimulator
from stimside.simulator_tableau import TablesideSimulator
from stimside.util.circuit import unroll_circuit


def _build_flip_sim(
    circuit: stim.Circuit,
    batch_size: int = 4,
    seed: int = 42,
    record_unleaked_to_leaked: bool = True,
) -> FlipsideSimulator:
    coh = LeakageUint8Flip().compile_op_handler(
        circuit=circuit, batch_size=batch_size
    )
    return FlipsideSimulator(
        circuit=circuit,
        compiled_op_handler=coh,
        batch_size=batch_size,
        seed=seed,
        record_unleaked_to_leaked=record_unleaked_to_leaked,
    )


def _build_tab_sim(
    circuit: stim.Circuit,
    seed: int = 42,
    record_unleaked_to_leaked: bool = True,
    sync_tableside_rng: bool | None = None,
) -> TablesideSimulator:
    coh = LeakageUint8Tableau().compile_op_handler(
        circuit=circuit, batch_size=1
    )
    return TablesideSimulator(
        circuit=circuit,
        compiled_op_handler=coh,
        batch_size=1,
        seed=seed,
        sync_tableside_rng=sync_tableside_rng,
        record_unleaked_to_leaked=record_unleaked_to_leaked,
    )


def _build_coset_sim(
    circuit: stim.Circuit,
    batch_size: int = 4,
    seed: int = 42,
    record_unleaked_to_leaked: bool = True,
    sync_tableside_rng: bool = False,
) -> CosetsideSimulator:
    coh = LeakageUint8Coset().compile_op_handler(
        circuit=circuit, batch_size=batch_size
    )
    return CosetsideSimulator(
        circuit=circuit,
        compiled_op_handler=coh,
        batch_size=batch_size,
        seed=seed,
        sync_tableside_rng=sync_tableside_rng,
        record_unleaked_to_leaked=record_unleaked_to_leaked,
    )


def test_default_flag_disabled_and_raises() -> None:
    circuit = stim.Circuit(
        """
        R 0
        I[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0
        M 0
        """
    )
    fss = _build_flip_sim(circuit, record_unleaked_to_leaked=False)
    tss = _build_tab_sim(circuit, record_unleaked_to_leaked=False)
    css = _build_coset_sim(circuit, record_unleaked_to_leaked=False)

    for sim in (fss, tss, css):
        assert sim.record_unleaked_to_leaked is False
        assert sim.run() is None
        with pytest.raises(ValueError, match="record_unleaked_to_leaked=False"):
            sim.get_unleaked_to_leaked_records()
        with pytest.raises(ValueError, match="record_unleaked_to_leaked=False"):
            sim.get_unleaked_to_leaked_op_indices()
        with pytest.raises(ValueError, match="record_unleaked_to_leaked=False"):
            _ = sim.unleaked_to_leaked_records


def test_only_unleaked_to_leaked_transitions_recorded() -> None:
    """Verify that ONLY unleaked (<2) -> leaked (>=2) transitions are recorded,
    and NOT 2->3, 2->2, 2->0/U, or U->D/X/Y/Z/0/1.
    """
    circuit = stim.Circuit(
        """
        QUBIT_COORDS(0, 0) 0
        QUBIT_COORDS(1, 0) 1
        QUBIT_COORDS(2, 0) 2
        R 0 1 2
        TICK
        # op_idx 5: U_U -> D_D (unleaked to unleaked, must NOT record)
        II[LEAKAGE_TRANSITION_2: (1.0, U_U-->D_D)] 0 1
        # op_idx 6: U -> 2 on qubit 0 (1 unleaked->leaked transition at op_idx 6)
        I[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0
        # op_idx 7: 2 -> 3 on qubit 0 (leaked to higher leaked, must NOT record)
        I[LEAKAGE_TRANSITION_1: (1.0, 2-->3)] 0
        # op_idx 8: 3 -> 2 on qubit 0 (leaked to leaked, must NOT record)
        I[LEAKAGE_TRANSITION_1: (1.0, 3-->2)] 0
        # op_idx 9: 2 -> 0 on qubit 0 (seepage to unleaked, must NOT record)
        I[LEAKAGE_TRANSITION_1: (1.0, 2-->0)] 0
        # op_idx 10: (U, U) -> (2, 2) on (0, 1) (both qubits unleaked->leaked -> op_idx 10 appears TWICE)
        II[LEAKAGE_TRANSITION_2: (1.0, U_U-->2_2)] 0 1
        # op_idx 11: (2, U) -> (3, 2) on (0, 2) (q0 is 2->3 NOT recorded, q2 is U->2 recorded ONCE -> op_idx 11 appears ONCE)
        II[LEAKAGE_TRANSITION_2: (1.0, 2_U-->3_2)] 0 2
        M 0 1 2
        """
    )
    unrolled = unroll_circuit(circuit)
    assert unrolled[6].name == "I"
    assert unrolled[10].name == "II"
    assert unrolled[11].name == "II"
    expected = np.array([6, 10, 10, 11], dtype=np.int64)

    fss = _build_flip_sim(circuit, batch_size=3, seed=7)
    res_flip = fss.run()
    assert res_flip is not None and len(res_flip) == 3
    for arr in res_flip:
        assert arr.dtype == np.int64
        np.testing.assert_array_equal(arr, expected)

    css = _build_coset_sim(circuit, batch_size=3, seed=7)
    res_coset = css.run()
    assert res_coset is not None and len(res_coset) == 3
    for arr in res_coset:
        np.testing.assert_array_equal(arr, expected)

    for mode_kwargs in (
        {},
        {"sync_tableside_rng": True},
    ):
        tss = _build_tab_sim(circuit, seed=7, **mode_kwargs)
        res_tab = tss.run()
        assert res_tab is not None and len(res_tab) == 1
        np.testing.assert_array_equal(res_tab[0], expected)
        np.testing.assert_array_equal(
            tss.get_unleaked_to_leaked_op_indices()[0], expected
        )


def test_unrolled_instruction_indexing_with_repeat_blocks_and_metadata() -> None:
    """Verify that REPEAT blocks and QUBIT_COORDS / SHIFT_COORDS / TICK / DETECTOR
    produce the exact 0-based unrolled instruction index (`unroll_circuit(circuit)`).
    """
    circuit = stim.Circuit(
        """
        QUBIT_COORDS(0, 0) 0
        QUBIT_COORDS(1, 0) 1
        R 0 1
        SHIFT_COORDS(0, 1)
        TICK
        REPEAT 3 {
            SHIFT_COORDS(0, 1)
            X 0
            I[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0
            M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0
            DETECTOR(0, 0) rec[-1]
            I[LEAKAGE_TRANSITION_1: (1.0, 2-->0)] 0
            TICK
        }
        II[LEAKAGE_TRANSITION_2: (1.0, U_U-->2_D)] 0 1
        M 0 1
        OBSERVABLE_INCLUDE(0) rec[-1]
        """
    )
    unrolled = unroll_circuit(circuit)
    expected_indices = [
        idx
        for idx, op in enumerate(unrolled)
        if "U-->2" in op.tag or "U_U-->2_D" in op.tag
    ]
    assert len(expected_indices) == 4
    expected = np.array(expected_indices, dtype=np.int64)

    fss = _build_flip_sim(circuit, batch_size=2, seed=11)
    res_flip = fss.run()
    assert res_flip is not None
    for arr in res_flip:
        np.testing.assert_array_equal(arr, expected)

    css = _build_coset_sim(circuit, batch_size=2, seed=11)
    res_coset = css.run()
    assert res_coset is not None
    for arr in res_coset:
        np.testing.assert_array_equal(arr, expected)

    for mode_kwargs in (
        {},
        {"sync_tableside_rng": True},
    ):
        tss = _build_tab_sim(circuit, seed=11, **mode_kwargs)
        res_tab = tss.run()
        assert res_tab is not None
        np.testing.assert_array_equal(res_tab[0], expected)


def test_fused_mode_b_1_to_2_transition_unrolled_indexing() -> None:
    """Verify OP_FUSED_TRANS1_MEAS (1-->2 followed by M[LEAKAGE_PROJECTION_Z: (1.0, 2)])
    records the exact unrolled instruction index of the transition op across all
    TablesideSimulator tiers (C++ FastEngine, sync_rng, fallback) and CosetsideSimulator.
    """
    circuit = stim.Circuit(
        """
        QUBIT_COORDS(0, 0) 0
        QUBIT_COORDS(1, 0) 1
        R 0 1
        REPEAT 3 {
            SHIFT_COORDS(0, 1)
            X 0
            I[LEAKAGE_TRANSITION_1: (1.0, 1-->2)] 0
            M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0
            DETECTOR(0, 0) rec[-1]
            I[LEAKAGE_TRANSITION_1: (1.0, 2-->0)] 0
            TICK
        }
        """
    )
    unrolled = unroll_circuit(circuit)
    expected = np.array(
        [idx for idx, op in enumerate(unrolled) if "1-->2" in op.tag],
        dtype=np.int64,
    )
    assert len(expected) == 3

    css = _build_coset_sim(circuit, batch_size=2, seed=19)
    res_coset = css.run()
    assert res_coset is not None
    for arr in res_coset:
        np.testing.assert_array_equal(arr, expected)

    for mode_kwargs in (
        {},
        {"sync_tableside_rng": True},
    ):
        tss = _build_tab_sim(circuit, seed=19, **mode_kwargs)
        res_tab = tss.run()
        assert res_tab is not None
        np.testing.assert_array_equal(res_tab[0], expected)

    # Also explicitly test the pure `_do(self.circuit)` fallback path
    tss_fallback = _build_tab_sim(circuit, seed=19)
    tss_fallback._precompiled_circuit = None
    res_fallback = tss_fallback.run()
    assert res_fallback is not None
    np.testing.assert_array_equal(res_fallback[0], expected)


def test_exact_shot_by_shot_sync_rng_agreement_and_clear() -> None:
    """Verify exact shot-for-shot op_idx agreement across CosetsideSimulator
    and TablesideSimulator under sync_tableside_rng=True, and verify that
    .clear() properly resets the event lists across batches.
    """
    circuit = stim.Circuit(
        """
        QUBIT_COORDS(0, 0) 0
        QUBIT_COORDS(1, 0) 1
        QUBIT_COORDS(2, 0) 2
        R 0 1 2
        REPEAT 4 {
            SHIFT_COORDS(0, 1)
            X_ERROR(0.4) 0 1 2
            I[LEAKAGE_TRANSITION_1: (0.35, U-->2), (0.3, 2-->3), (0.5, 2-->0)] 0 1
            II[LEAKAGE_TRANSITION_2: (0.25, U_U-->2_2), (0.2, U_U-->2_D)] 1 2
            M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0 1 2
            TICK
        }
        """
    )
    batch_size = 12
    seed = 12345

    css = _build_coset_sim(
        circuit,
        batch_size=batch_size,
        seed=seed,
        sync_tableside_rng=True,
    )
    tss = _build_tab_sim(
        circuit,
        seed=seed,
        sync_tableside_rng=True,
    )

    for batch_iter in range(2):
        if batch_iter > 0:
            css.clear()
            assert all(len(a) == 0 for a in css.get_unleaked_to_leaked_records())

        coset_records = css.run()
        assert coset_records is not None

        tab_records: list[np.ndarray] = []
        for b in range(batch_size):
            if batch_iter > 0 or b > 0:
                tss.clear()
                assert len(tss.get_unleaked_to_leaked_records()[0]) == 0
            res_b = tss.run()
            assert res_b is not None
            tab_records.append(res_b[0])

        total_events = sum(len(r) for r in coset_records)
        assert total_events > 0
        for b in range(batch_size):
            np.testing.assert_array_equal(coset_records[b], tab_records[b])


def test_leakage_transition_z_in_flipside_simulator() -> None:
    circuit = stim.Circuit(
        """
        R 0 1
        X 0
        TICK
        I[LEAKAGE_TRANSITION_Z: (1.0, 1-->2), (0.0, 0-->2)] 0 1
        M 0 1
        """
    )
    fss = _build_flip_sim(circuit, batch_size=3, seed=99)
    res = fss.run()
    assert res is not None
    for arr in res:
        np.testing.assert_array_equal(arr, np.array([3], dtype=np.int64))


def _build_flip_skip_sim(
    circuit: stim.Circuit,
    batch_size: int = 4,
    seed: int = 42,
    record_unleaked_to_leaked: bool = True,
) -> FlipsideSimulator:
    coh = LeakageUint8Flip(skip_leaked_gates=True).compile_op_handler(
        circuit=circuit, batch_size=batch_size
    )
    return FlipsideSimulator(
        circuit=circuit,
        compiled_op_handler=coh,
        batch_size=batch_size,
        seed=seed,
        record_unleaked_to_leaked=record_unleaked_to_leaked,
    )


def test_skip_mode_default_flag_disabled_and_raises() -> None:
    circuit = stim.Circuit(
        """
        R 0
        I[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0
        M 0
        """
    )
    sim = _build_flip_skip_sim(circuit, record_unleaked_to_leaked=False)
    assert sim.record_unleaked_to_leaked is False
    assert sim.run() is None
    with pytest.raises(ValueError, match="record_unleaked_to_leaked=False"):
        sim.get_unleaked_to_leaked_records()
    with pytest.raises(ValueError, match="record_unleaked_to_leaked=False"):
        sim.get_unleaked_to_leaked_op_indices()
    with pytest.raises(ValueError, match="record_unleaked_to_leaked=False"):
        _ = sim.unleaked_to_leaked_records


def test_skip_mode_only_unleaked_to_leaked_transitions_recorded() -> None:
    """Skip-mode matches [6, 10, 10, 11] at odd batch_size=3 and clears cleanly."""
    circuit = stim.Circuit(
        """
        QUBIT_COORDS(0, 0) 0
        QUBIT_COORDS(1, 0) 1
        QUBIT_COORDS(2, 0) 2
        R 0 1 2
        TICK
        II[LEAKAGE_TRANSITION_2: (1.0, U_U-->D_D)] 0 1
        I[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0
        I[LEAKAGE_TRANSITION_1: (1.0, 2-->3)] 0
        I[LEAKAGE_TRANSITION_1: (1.0, 3-->2)] 0
        I[LEAKAGE_TRANSITION_1: (1.0, 2-->0)] 0
        II[LEAKAGE_TRANSITION_2: (1.0, U_U-->2_2)] 0 1
        II[LEAKAGE_TRANSITION_2: (1.0, 2_U-->3_2)] 0 2
        M 0 1 2
        """
    )
    expected = np.array([6, 10, 10, 11], dtype=np.int64)
    sim = _build_flip_skip_sim(circuit, batch_size=3, seed=7)
    for it in range(2):
        if it > 0:
            sim.clear()
            assert all(len(a) == 0 for a in sim.get_unleaked_to_leaked_records())
        res = sim.run()
        assert res is not None and len(res) == 3
        for arr in res:
            assert arr.dtype == np.int64
            np.testing.assert_array_equal(arr, expected)


def test_skip_mode_unrolled_repeat_and_fused_mode_b() -> None:
    """Skip-mode handles REPEAT indexing and 1-->2 mode-B transitions identically."""
    rep_circuit = stim.Circuit(
        """
        QUBIT_COORDS(0, 0) 0
        QUBIT_COORDS(1, 0) 1
        R 0 1
        SHIFT_COORDS(0, 1)
        TICK
        REPEAT 3 {
            SHIFT_COORDS(0, 1)
            X 0
            I[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0
            M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0
            DETECTOR(0, 0) rec[-1]
            I[LEAKAGE_TRANSITION_1: (1.0, 2-->0)] 0
            TICK
        }
        II[LEAKAGE_TRANSITION_2: (1.0, U_U-->2_D)] 0 1
        M 0 1
        OBSERVABLE_INCLUDE(0) rec[-1]
        """
    )
    unrolled = unroll_circuit(rep_circuit)
    exp_rep = np.array(
        [i for i, op in enumerate(unrolled) if "U-->2" in op.tag or "U_U-->2_D" in op.tag],
        dtype=np.int64,
    )
    sim_rep = _build_flip_skip_sim(rep_circuit, batch_size=5, seed=11)
    res_rep = sim_rep.run()
    assert res_rep is not None
    for arr in res_rep:
        np.testing.assert_array_equal(arr, exp_rep)

    mode_b = stim.Circuit(
        """
        QUBIT_COORDS(0, 0) 0
        QUBIT_COORDS(1, 0) 1
        R 0 1
        REPEAT 3 {
            SHIFT_COORDS(0, 1)
            X 0
            I[LEAKAGE_TRANSITION_1: (1.0, 1-->2)] 0
            M[LEAKAGE_PROJECTION_Z: (1.0, 2)] 0
            DETECTOR(0, 0) rec[-1]
            I[LEAKAGE_TRANSITION_1: (1.0, 2-->0)] 0
            TICK
        }
        """
    )
    exp_b = np.array(
        [i for i, op in enumerate(unroll_circuit(mode_b)) if "1-->2" in op.tag],
        dtype=np.int64,
    )
    sim_b = _build_flip_skip_sim(mode_b, batch_size=7, seed=19)
    res_b = sim_b.run()
    assert res_b is not None
    for arr in res_b:
        np.testing.assert_array_equal(arr, exp_b)


def test_skip_mode_ltz_lswap_repeated_and_empty_targets() -> None:
    """Explicit u2l checks: LTZ rewrites (LTZ is rejected in skip mode), LSWAP, fused/empty."""
    # I[LEAKAGE_TRANSITION_Z] rewritten as I[LEAKAGE_TRANSITION_1] with the same arguments
    c_itz = stim.Circuit(
        "R 0 1\nX 0\nTICK\n"
        "I[LEAKAGE_TRANSITION_1: (1.0, 1-->2), (0.0, 0-->2)] 0 1\nM 0 1"
    )
    res = _build_flip_skip_sim(c_itz, batch_size=3, seed=99).run()
    assert res is not None
    for arr in res:
        np.testing.assert_array_equal(arr, np.array([3], dtype=np.int64))

    # Fused R[LEAKAGE_TRANSITION_Z] 0 0 (default mode resets before each copy) matches its
    # skip-mode rewrite R 0 + I[LEAKAGE_TRANSITION_1] 0, twice (must stay unleaked!)
    c_rtz_bug2 = stim.Circuit(
        "R[LEAKAGE_TRANSITION_Z: (1.0, 0-->1) (1.0, 1-->2)] 0 0\n"
        "M[LEAKAGE_PROJECTION_Z: (0.0, 0) (0.0, 1) (1.0, 2)] 0"
    )
    c_rt1_bug2 = stim.Circuit(
        "R 0\nI[LEAKAGE_TRANSITION_1: (1.0, 0-->1) (1.0, 1-->2)] 0\n"
        "R 0\nI[LEAKAGE_TRANSITION_1: (1.0, 0-->1) (1.0, 1-->2)] 0\n"
        "M[LEAKAGE_PROJECTION_Z: (0.0, 0) (0.0, 1) (1.0, 2)] 0"
    )
    res_def = _build_flip_sim(c_rtz_bug2, batch_size=5, seed=3).run()
    res_skip = _build_flip_skip_sim(c_rt1_bug2, batch_size=5, seed=3).run()
    assert res_def is not None and res_skip is not None
    for a, b in zip(res_skip, res_def):
        np.testing.assert_array_equal(a, np.array([], dtype=np.int64))
        np.testing.assert_array_equal(a, b)

    # SWAP[LEAKAGE_SWAP] u2l semantics matching Cosetside
    for body, expected_list in (
        ("R 0 1\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nSWAP[LEAKAGE_SWAP] 0 1", [1, 2]),
        ("R 0 1\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nSWAP[LEAKAGE_SWAP] 0 1 0 1", [1]),
        ("R 0 1\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0 1\nSWAP[LEAKAGE_SWAP] 0 1", [1, 1]),
        (
            "R 0 1 2\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nSWAP[LEAKAGE_SWAP] 0 1 1 2",
            [1, 2],
        ),
        ("R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2) (1.0, 2-->0)] 0 0", []),
        ("R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0 0", [1]),
    ):
        circ = stim.Circuit(body)
        expected = np.array(expected_list, dtype=np.int64)
        rs = _build_flip_skip_sim(circ, batch_size=7, seed=13).run()
        rc = _build_coset_sim(circ, batch_size=7, seed=13).run()
        assert rs is not None and rc is not None
        for a, b in zip(rs, rc):
            np.testing.assert_array_equal(a, expected)
            np.testing.assert_array_equal(a, b)

    # Zero-target tagged transitions/swaps are no-ops in skip mode (skip Cosetside comparison
    # due to pre-existing empty np.unique([]) float64 indexing in transition_effects.py:251).
    for body in (
        "R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)]",
        "R 0 1\nSWAP[LEAKAGE_SWAP]",
    ):
        rs = _build_flip_skip_sim(stim.Circuit(body), batch_size=7, seed=13).run()
        assert rs is not None
        for arr in rs:
            np.testing.assert_array_equal(arr, np.array([], dtype=np.int64))


def _sample_f4_circuit(rng: np.random.Generator) -> stim.Circuit:
    n = int(rng.integers(2, 6))
    length = int(rng.integers(6, 30))
    lab = [int(v) for v in rng.integers(0, 2, n)]
    h_class = ("H", "SQRT_Y", "SQRT_Y_DAG", "H_NXZ")
    eq2 = ("CX", "XCZ", "SWAP", "CXSWAP", "SWAPCX")
    neq2 = ("CZ", "XCX")
    meas = ("M", "MX", "R", "RX", "MR", "MRX", "MF", "MRF")
    t1_pool = ("U-->2", "U-->2", "2-->0", "2-->1", "2-->U", "U-->0", "U-->1")
    t2_pool = ("U_U-->2_D", "U_U-->V_X", "2_U-->U_Z")
    c = stim.Circuit()
    for _ in range(length):
        if rng.random() < 0.3:
            if rng.random() < 0.2:
                a, b = (int(v) for v in rng.choice(n, 2, replace=False))
                spec = t2_pool[int(rng.integers(len(t2_pool)))]
                c.append("II", [a, b], tag=f"LEAKAGE_TRANSITION_2: (1.0, {spec})")
            else:
                spec = t1_pool[int(rng.integers(len(t1_pool)))]
                c.append("I", [int(rng.integers(n))], tag=f"LEAKAGE_TRANSITION_1: (1.0, {spec})")
            continue
        u = rng.random()
        tagged = rng.random() < 0.5
        if u < 0.22:
            q = int(rng.integers(n))
            c.append(
                h_class[int(rng.integers(len(h_class)))],
                [q],
                tag="CONDITIONED_ON_SELF: U" if tagged else "",
            )
            lab[q] ^= 1
        elif u < 0.30:
            c.append(("X", "Y", "Z")[int(rng.integers(3))], [int(rng.integers(n))])
        elif u < 0.74:
            a, b = (int(v) for v in rng.choice(n, 2, replace=False))
            if rng.random() < 0.12:
                c.append("SWAP", [a, b], tag="LEAKAGE_SWAP")
                lab[a], lab[b] = lab[b], lab[a]
            else:
                pool = eq2 if lab[a] == lab[b] else neq2
                c.append(
                    pool[int(rng.integers(len(pool)))],
                    [a, b],
                    tag="CONDITIONED_ON_PAIR: (U, U)" if tagged else "",
                )
        else:
            q = int(rng.integers(n))
            kind = meas[int(rng.integers(len(meas)))]
            if kind in ("MF", "MRF"):
                c.append(
                    "M" if kind == "MF" else "MR",
                    [q],
                    tag="LEAKAGE_PROJECTION_Z: (1.0, 2)",
                )
            else:
                c.append(kind, [q])
            lab[q] = int(rng.integers(2))
    for q in range(n):
        c.append("M", [q])
    return c


def _run_f4_parity(seed: int, count: int, batch_size: int) -> None:
    rng = np.random.default_rng(seed)
    for i in range(count):
        c = _sample_f4_circuit(rng)
        mine = _build_flip_skip_sim(c, batch_size=batch_size, seed=i).run()
        theirs = _build_coset_sim(c, batch_size=batch_size, seed=i).run()
        assert mine is not None and theirs is not None
        assert len(mine) == len(theirs) == batch_size
        for a, b in zip(mine, theirs):
            np.testing.assert_array_equal(a, b, err_msg=f"F4 mismatch at i={i}:\n{c}")


def test_skip_mode_f4_parity_vs_cosetside_fast() -> None:
    """Fast F4 check: 30 deterministic random circuits at batch_size=64 plus odd batch_size=7."""
    _run_f4_parity(seed=2027, count=30, batch_size=64)
    _run_f4_parity(seed=2029, count=6, batch_size=7)


@pytest.mark.slow
def test_skip_mode_f4_parity_vs_cosetside_slow() -> None:
    """Full prototype F4 sweep: 300 deterministic circuits at batch_size=64 vs Cosetside."""
    _run_f4_parity(seed=2026, count=300, batch_size=64)

