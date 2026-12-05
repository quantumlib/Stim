from __future__ import annotations

import functools
import importlib.util
import math
import sys
from pathlib import Path

import pytest
import sinter  # type: ignore[import-untyped]
import stim  # type: ignore[import-untyped]

from stimside.dem_generators import (
    BranchAndBoundDecoder,
    CallableDecoder,
    MarginalDecoder,
    MarginalLeakageDemGenerator,
    bnb_decoder,
)
from stimside.dem_generators.leakage_decoder import BaseDecoder
from stimside.op_handlers.abstract_op_handler import TrivialOpHandler
from stimside.op_handlers.leakage_handlers.leakage_uint8_coset import LeakageUint8Coset
from stimside.op_handlers.leakage_handlers.leakage_uint8_flip import (
    LeakageUint8 as LeakageUint8Flip,
)
from stimside.sampler_coset import CosetsideSampler
from stimside.sampler_flip import FlipsideSampler
from stimside.sampler_tableau_test import _CallableDecoder


def test_sampler():

    op_handler = TrivialOpHandler()

    sampler = FlipsideSampler(op_handler=op_handler, dem_decoder=BaseDecoder())

    circuit = stim.Circuit(
        """
        R 0 1
        H 0 1
        M 0 1
    """
    )

    task = sinter.Task(circuit=circuit, decoder=sinter.BUILT_IN_DECODERS["pymatching"])

    compiled_sampler = sampler.compiled_sampler_for_task(task=task)
    assert compiled_sampler is not None

    sampler_with_seed = FlipsideSampler(
        op_handler=op_handler, dem_decoder=BaseDecoder(), seed=42
    )
    task_str_decoder = sinter.Task(
        circuit=stim.Circuit(
            """
            R 0
            X_ERROR(0.1) 0
            M 0
            DETECTOR rec[-1]
            OBSERVABLE_INCLUDE(0) rec[-1]
        """
        ),
        decoder="pymatching",
    )
    compiled_with_seed = sampler_with_seed.compiled_sampler_for_task(
        task=task_str_decoder
    )
    assert compiled_with_seed.simulator.seed == 42
    stats = compiled_with_seed.sample(suggested_shots=128)
    assert stats.shots >= 128
    assert isinstance(stats.errors, int)


def test_flipside_sampler_with_dem_gen():
    circuit = stim.Circuit(
        "R 0\nX_ERROR(0.5) 0\nM 0\nDETECTOR rec[-1]\nOBSERVABLE_INCLUDE(0) rec[-1]"
    )
    flips = stim.DetectorErrorModel("error(0.1) D0 L0")
    keeps = stim.DetectorErrorModel("error(0.1) D0\nlogical_observable L0")

    def gen(circ, records):
        return [flips if row[0] else keeps for row in records]

    sampler = FlipsideSampler(
        op_handler=TrivialOpHandler(), batch_size=64, dem_decoder=_CallableDecoder(gen)
    )
    compiled = sampler.compiled_sampler_for_task(
        sinter.Task(circuit=circuit, decoder="pymatching")
    )
    stats = compiled.sample(suggested_shots=256)
    assert stats.shots >= 256
    assert stats.errors == 0


# A heralded leak: its DEM is empty, but FlipsideSimulator fires D0 half the time.
_LEAK_TASK = sinter.Task(
    circuit=stim.Circuit(
        "R 0\nI[LEAKAGE_TRANSITION_1: (1.0, U-->2)] 0\nM 0\nDETECTOR rec[-1]\n"
        "MPAD[LEAKAGE_MEASUREMENT: (1.0, 2) : 0] 0\nOBSERVABLE_INCLUDE(0) rec[-2]"
    )
)


def test_flipside_sampler_rejects_marginal_decoder():
    sampler = FlipsideSampler(LeakageUint8Flip(), MarginalDecoder(MarginalLeakageDemGenerator()))
    with pytest.raises(ValueError, match="skip"):
        sampler.compiled_sampler_for_task(_LEAK_TASK)


def test_flipside_sampler_rejects_branch_and_bound_decoder(monkeypatch):
    # Compiling it checks for the PyMatching fork, which only its decoding needs.
    monkeypatch.setattr(bnb_decoder, "_has_fork_matching", lambda: True)
    sampler = FlipsideSampler(LeakageUint8Flip(), BranchAndBoundDecoder())
    with pytest.raises(ValueError, match="skip"):
        sampler.compiled_sampler_for_task(_LEAK_TASK)


@pytest.mark.parametrize(
    "decoder", [BaseDecoder(), CallableDecoder(lambda circuit, dets, records=None: dets[:, :1] * 0)]
)
def test_flipside_sampler_accepts_base_and_callable_decoders(decoder):
    assert FlipsideSampler(LeakageUint8Flip(), decoder).compiled_sampler_for_task(_LEAK_TASK)


def test_flipside_sampler_skip_mode_accepts_marginal_decoder():
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True),
        MarginalDecoder(MarginalLeakageDemGenerator()),
        batch_size=32,
        seed=7,
    )
    compiled = sampler.compiled_sampler_for_task(_LEAK_TASK)
    stats = compiled.sample(32)
    assert stats.shots >= 32
    assert isinstance(stats.errors, int)


def test_flipside_sampler_skip_mode_accepts_branch_and_bound_decoder(monkeypatch):
    monkeypatch.setattr(bnb_decoder, "_has_fork_matching", lambda: True)
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True), BranchAndBoundDecoder(), batch_size=16
    )
    with pytest.warns(UserWarning):
        compiled = sampler.compiled_sampler_for_task(_LEAK_TASK)
    assert compiled is not None


def test_flipside_sampler_skip_mode_bnb_without_fork_raises_import_error():
    if bnb_decoder._has_fork_matching():
        pytest.skip("PyMatching fork is installed; ImportError path cannot fire")
    sampler = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True), BranchAndBoundDecoder(), batch_size=16
    )
    with pytest.raises(ImportError):
        sampler.compiled_sampler_for_task(_LEAK_TASK)


_REP_LEAK_CIRCUIT = stim.Circuit(
    """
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
    """
)


@pytest.mark.parametrize("num_workers", [1, 2], ids=["workers1", "workers2"])
def test_flipside_sampler_skip_mode_sinter_collect(num_workers: int):
    custom_decoders = {
        "flipskip_base": FlipsideSampler(
            op_handler=LeakageUint8Flip(skip_leaked_gates=True),
            dem_decoder=BaseDecoder(decompose_errors=True),
            batch_size=32,
            seed=7,
        ),
        "flipskip_marginal": FlipsideSampler(
            op_handler=LeakageUint8Flip(skip_leaked_gates=True),
            dem_decoder=MarginalDecoder(decompose_errors=True, reweight_only=True),
            batch_size=32,
            seed=7,
        ),
    }
    tasks = [
        sinter.Task(circuit=_REP_LEAK_CIRCUIT, decoder=name)
        for name in ("flipskip_base", "flipskip_marginal")
    ]
    stats = sinter.collect(
        num_workers=num_workers,
        max_shots=64,
        tasks=tasks,
        custom_decoders=custom_decoders,
    )
    by_dec = {s.decoder: s for s in stats}
    assert set(by_dec) == {"flipskip_base", "flipskip_marginal"}
    for stat in stats:
        assert stat.shots >= 64
        assert isinstance(stat.errors, int) and 0 <= stat.errors <= stat.shots


@functools.cache
def _load_paper_circuits():
    parents = Path(__file__).resolve().parents
    if len(parents) <= 2:
        pytest.skip("examples/paper_circuits.py not available in installed layout")
    path = parents[2] / "examples" / "paper_circuits.py"
    if not path.is_file():
        pytest.skip(f"examples/paper_circuits.py not present at {path}")
    mod_name = "_stimside_sampler_test_paper_circuits"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    old_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = old_dont_write
        sys.modules.pop(mod_name, None)
    return mod


def _z_score(e1: int, n1: int, e2: int, n2: int) -> float:
    p = (e1 + e2) / (n1 + n2)
    denom = math.sqrt(max(p * (1.0 - p) * (1.0 / n1 + 1.0 / n2), 1e-300))
    return (e1 / n1 - e2 / n2) / denom


def _sample_decoder(sampler, circuit: stim.Circuit, shots: int) -> sinter.AnonTaskStats:
    compiled = sampler.compiled_sampler_for_task(sinter.Task(circuit=circuit))
    total_shots = 0
    total_errors = 0
    while total_shots < shots:
        chunk = compiled.sample(shots - total_shots)
        total_shots += chunk.shots
        total_errors += chunk.errors
    return sinter.AnonTaskStats(shots=total_shots, errors=total_errors)


_PAPER_CASES = [("static", 4), ("static", 8), ("moonwalking", 8)]


@pytest.mark.parametrize(
    "kind, ec_sched", _PAPER_CASES, ids=["static_ec4", "static_ec8", "moonwalking_ec8"]
)
def test_flipside_skip_base_decoder_parity_fast(kind: str, ec_sched: int):
    paper = _load_paper_circuits()
    circuit = paper.paper_circuit(kind, 3, 10, 2e-4, 1e-2, ec_sched)
    shots = 4096
    batch_size = 1024
    flip = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True),
        BaseDecoder(decompose_errors=True),
        batch_size=batch_size,
        seed=11,
    )
    coset = CosetsideSampler(
        LeakageUint8Coset(),
        BaseDecoder(decompose_errors=True),
        batch_size=batch_size,
        seed=12,
    )
    stats_f = _sample_decoder(flip, circuit, shots)
    stats_c = _sample_decoder(coset, circuit, shots)
    assert stats_f.shots == shots
    assert stats_c.shots == shots
    z = _z_score(stats_f.errors, stats_f.shots, stats_c.errors, stats_c.shots)
    assert abs(z) < 3.0, (
        f"{kind} EC{ec_sched} BaseDecoder: flip {stats_f.errors}/{stats_f.shots} vs "
        f"coset {stats_c.errors}/{stats_c.shots} (z={z:+.2f})"
    )


@pytest.mark.parametrize(
    "kind, ec_sched", _PAPER_CASES, ids=["static_ec4", "static_ec8", "moonwalking_ec8"]
)
def test_flipside_skip_marginal_decoder_parity_fast(kind: str, ec_sched: int):
    paper = _load_paper_circuits()
    circuit = paper.paper_circuit(kind, 3, 4, 1e-3, 5e-2, ec_sched)
    shots = 512
    batch_size = 512
    flip_marg = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True),
        MarginalDecoder(decompose_errors=True, reweight_only=True),
        batch_size=batch_size,
        seed=11,
    )
    coset_marg = CosetsideSampler(
        LeakageUint8Coset(),
        MarginalDecoder(decompose_errors=True, reweight_only=True),
        batch_size=batch_size,
        seed=12,
    )
    flip_base = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True),
        BaseDecoder(decompose_errors=True),
        batch_size=batch_size,
        seed=11,
    )
    stats_f = _sample_decoder(flip_marg, circuit, shots)
    stats_c = _sample_decoder(coset_marg, circuit, shots)
    base_f = _sample_decoder(flip_base, circuit, shots)
    assert stats_f.shots == shots and stats_c.shots == shots and base_f.shots == shots
    z = _z_score(stats_f.errors, stats_f.shots, stats_c.errors, stats_c.shots)
    assert abs(z) < 3.0, (
        f"{kind} EC{ec_sched} MarginalDecoder: flip {stats_f.errors}/{stats_f.shots} vs "
        f"coset {stats_c.errors}/{stats_c.shots} (z={z:+.2f})"
    )
    # Power check: leakage flags must reach MarginalDecoder and cut logical errors vs BaseDecoder.
    assert stats_f.errors < base_f.errors, (
        f"Expected MarginalDecoder ({stats_f.errors}/{shots}) < BaseDecoder "
        f"({base_f.errors}/{shots}) on {kind} EC{ec_sched}"
    )


@pytest.mark.slow
@pytest.mark.parametrize("decoder_kind", ["base", "marginal"])
@pytest.mark.parametrize(
    "kind, ec_sched", _PAPER_CASES, ids=["static_ec4", "static_ec8", "moonwalking_ec8"]
)
def test_flipside_skip_decode_parity_slow(kind: str, ec_sched: int, decoder_kind: str):
    paper = _load_paper_circuits()
    circuit = paper.paper_circuit(kind, 3, 10, 2e-4, 1e-2, ec_sched)
    shots = 40_960
    batch_size = 1024
    if decoder_kind == "base":
        dec_f = BaseDecoder(decompose_errors=True)
        dec_c = BaseDecoder(decompose_errors=True)
    else:
        dec_f = MarginalDecoder(decompose_errors=True, reweight_only=True)
        dec_c = MarginalDecoder(decompose_errors=True, reweight_only=True)
    flip = FlipsideSampler(
        LeakageUint8Flip(skip_leaked_gates=True),
        dec_f,
        batch_size=batch_size,
        seed=11,
    )
    coset = CosetsideSampler(
        LeakageUint8Coset(),
        dec_c,
        batch_size=batch_size,
        seed=12,
    )
    stats_f = _sample_decoder(flip, circuit, shots)
    stats_c = _sample_decoder(coset, circuit, shots)
    assert stats_f.shots == shots and stats_c.shots == shots
    assert stats_f.errors > 0 and stats_c.errors > 0
    z = _z_score(stats_f.errors, stats_f.shots, stats_c.errors, stats_c.shots)
    assert abs(z) < 3.0, (
        f"{kind} EC{ec_sched} {decoder_kind}: flip {stats_f.errors}/{stats_f.shots} vs "
        f"coset {stats_c.errors}/{stats_c.shots} (z={z:+.2f})"
    )
