"""Sinter sampler integration for ``FlipsideSimulator``."""

from __future__ import annotations

import functools
from collections.abc import Iterator

import sinter  # type: ignore[import-untyped]
import stim  # type: ignore[import-untyped]

from stimside._sampling import CompiledSamplerBase, SamplerBase, _DEFAULT_BATCH
from stimside.dem_generators import BranchAndBoundDecoder, CallableDecoder, MarginalDecoder
from stimside.dem_generators.leakage_decoder import (
    CompiledLeakageDecoder,
    LeakageDecoder,
    LeakageDecoderLike,
)
from stimside.op_handlers.abstract_op_handler import CompiledOpHandler, OpHandler
from stimside.simulator_flip import FlipsideSimulator


def _iter_callable_chain(dem_decoder: object) -> Iterator[object]:
    """Yield every distinct node along a ``CallableDecoder`` / ``functools.partial`` chain."""
    cur: object = dem_decoder
    seen: set[int] = set()  # stop on cyclic wrapper chains instead of looping forever
    while id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        if isinstance(cur, CallableDecoder):
            try:
                cur = cur.fn
            except AttributeError:
                return
        elif isinstance(cur, functools.partial):
            cur = cur.func
        else:
            return


def _needs_leakage_events(dem_decoder: LeakageDecoder) -> bool:
    return any(
        isinstance(node, LeakageDecoder) and bool(node.needs_leakage_events)
        for node in _iter_callable_chain(dem_decoder)
    )


def _reject_loss_oracle(needs_leakage_events: bool) -> None:
    if needs_leakage_events:
        raise ValueError(
            "FlipsideSampler cannot run a dem_decoder that needs the shots' leakage events "
            "(e.g. MarginalLeakageDemGenerator(loss_oracle=True)): FlipsideSimulator does "
            "not record them. Use TablesideSampler or CosetsideSampler."
        )


def _reject_skip_semantics_decoder(dem_decoder: LeakageDecoder) -> None:
    for node in _iter_callable_chain(dem_decoder):
        if isinstance(node, (MarginalDecoder, BranchAndBoundDecoder)):
            raise ValueError(
                f"FlipsideSampler cannot run {type(node).__name__}: its DEMs model leaked "
                "qubits as frozen, with untagged gates skipped by default, but default "
                "FlipsideSimulator depolarizes leaked qubits and applies the gates. Pass "
                "LeakageUint8Flip(skip_leaked_gates=True) (for certified CSS-type "
                "circuits), use TablesideSampler or CosetsideSampler, or use BaseDecoder "
                "with FlipsideSampler."
            )


class CompiledFlipsideSampler(CompiledSamplerBase):
    """Compiled Sinter sampler backed by ``FlipsideSimulator``."""

    def __init__(
        self,
        circuit: stim.Circuit,
        compiled_op_handler: CompiledOpHandler[FlipsideSimulator],
        batch_size: int,
        compiled_dem_decoder: CompiledLeakageDecoder,
        *,
        needs_records: bool,
        needs_leakage_events: bool = False,
        seed: int | None = None,
        postselection_mask: object = None,
        postselected_observables_mask: object = None,
    ) -> None:
        _reject_loss_oracle(needs_leakage_events)
        sim = FlipsideSimulator(
            circuit=circuit,
            batch_size=batch_size,
            compiled_op_handler=compiled_op_handler,
            seed=seed,
        )
        super().__init__(
            sim,
            compiled_dem_decoder,
            needs_records=needs_records,
            needs_leakage_events=needs_leakage_events,
            postselection_mask=postselection_mask,  # type: ignore[arg-type]
            postselected_observables_mask=postselected_observables_mask,  # type: ignore[arg-type]
        )


class FlipsideSampler(SamplerBase):
    """Sinter sampler using ``FlipsideSimulator`` with a batched Pauli frame.

    By default (``LeakageUint8Flip()`` / ``skip_leaked_gates=False``), leaked qubits are
    depolarized and untagged gates still act on them, so ``MarginalDecoder`` and
    ``BranchAndBoundDecoder`` are rejected. Pass ``LeakageUint8Flip(skip_leaked_gates=True)``
    to enable skip-gate semantics on certified CSS-type circuits and allow those decoders.
    Decoders that require per-shot leakage events (e.g. ``loss_oracle=True``) are rejected
    in both modes because ``FlipsideSimulator`` does not record them.
    """

    _compiled_cls = CompiledFlipsideSampler
    _default_batch_size = 2**10

    def __init__(
        self,
        op_handler: OpHandler[FlipsideSimulator] | None,
        dem_decoder: LeakageDecoderLike,
        batch_size: int = _DEFAULT_BATCH,
        seed: int | None = None,
    ) -> None:
        super().__init__(op_handler, dem_decoder, batch_size, seed)
        _reject_loss_oracle(_needs_leakage_events(self.dem_decoder))

    def compiled_sampler_for_task(self, task: sinter.Task) -> sinter.CompiledSampler:
        # After compiling, so that the decoder's own task errors come first (e.g. MarginalDecoder's
        # NotImplementedError for SWAP[LEAKAGE_SWAP]). Restore `_compile_count` if any step raises
        # so rejected compiles do not consume a seed index.
        prev_compile_count = self._compile_count
        skip_before = getattr(self.op_handler, "skip_leaked_gates", False) is True
        try:
            compiled = super().compiled_sampler_for_task(task)
            _reject_loss_oracle(_needs_leakage_events(self.dem_decoder))
            skip_after = getattr(self.op_handler, "skip_leaked_gates", False) is True
            if not (skip_before and skip_after):
                _reject_skip_semantics_decoder(self.dem_decoder)
        except BaseException:
            self._compile_count = prev_compile_count
            raise
        return compiled
