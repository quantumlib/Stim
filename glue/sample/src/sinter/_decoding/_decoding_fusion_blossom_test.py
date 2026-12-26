import numpy as np
import pytest
import stim

from sinter._decoding._decoding_fusion_blossom import (
    FusionBlossomDecoder,
    detector_error_model_to_fusion_blossom_solver_and_fault_masks,
)

fusion_blossom = pytest.importorskip('fusion_blossom')


def graph_of(monkeypatch, dem_text):
    """Returns the (node, node, weight, observable mask) edges given to the solver."""
    captured = []
    real_initializer = fusion_blossom.SolverInitializer

    def spy(num_nodes, edges, boundary):
        captured.extend(edges)
        return real_initializer(num_nodes, edges, boundary)

    monkeypatch.setattr(fusion_blossom, 'SolverInitializer', spy)
    dem = stim.DetectorErrorModel(dem_text)
    _, masks = detector_error_model_to_fusion_blossom_solver_and_fault_masks(dem)
    monkeypatch.undo()
    assert len(captured) == len(masks)
    return sorted((min(a, b), max(a, b), w, int(m)) for (a, b, w), m in zip(captured, masks))


@pytest.mark.parametrize('split, combined', [
    # Two errors on the same pair: 0.1 + 0.2 - 2*0.1*0.2 = 0.26
    ('error(0.1) D0 D1 L0\nerror(0.2) D0 D1 L0', 'error(0.26) D0 D1 L0'),
    # The order the detectors are listed in doesn't matter.
    ('error(0.1) D0 D1\nerror(0.2) D1 D0', 'error(0.26) D0 D1'),
    # Boundary edges, which touch only one detector.
    ('error(0.1) D0 L0\nerror(0.2) D0 L0', 'error(0.26) D0 L0'),
    # Pieces of a decomposed error.
    ('error(0.1) D0 D1 ^ D2\nerror(0.2) D0 D1', 'error(0.26) D0 D1\nerror(0.1) D2'),
    # Probabilities over 50% are combined before being clamped to 50%.
    ('error(0.9) D0 D1\nerror(0.9) D0 D1', 'error(0.18) D0 D1'),
    # Errors that never happen change nothing.
    ('error(0.1) D0 D1\nerror(0) D0 D1', 'error(0.1) D0 D1'),
])
def test_merges_parallel_edges(monkeypatch, split, combined):
    # The extra error fixes the weight scale, so that weights can be compared.
    scale = '\nerror(0.001) D3'
    assert graph_of(monkeypatch, split + scale) == graph_of(monkeypatch, combined + scale)


def test_keeps_edges_with_different_observables_separate(monkeypatch):
    edges = graph_of(monkeypatch, 'error(0.1) D0 D1 L0\nerror(0.1) D0 D1 L1')
    assert [mask for _, _, _, mask in edges] == [1, 2]


def test_parallel_edges_change_the_prediction():
    dem = stim.DetectorErrorModel("""
        error(0.1) D0 D1 L0
        error(0.1) D0 D1 L0
        error(0.1) D0 D1 L0
        error(0.1) D0 D1 L0
        error(0.35) D0
        error(0.35) D1
    """)
    decoder = FusionBlossomDecoder().compile_decoder_for_dem(dem=dem)
    both_fired = np.array([[0b11]], dtype=np.uint8)
    prediction = decoder.decode_shots_bit_packed(bit_packed_detection_event_data=both_fired)
    np.testing.assert_array_equal(prediction, [[1]])
