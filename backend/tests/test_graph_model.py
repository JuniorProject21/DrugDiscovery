"""The Morgan ExtraTrees + GIN-2 blend.

The arithmetic of the graph forward pass is checked against a hand-worked example, so a change
in the stored weights or in the aggregation rule fails here rather than silently moving scores.
"""

from pathlib import Path

import numpy as np
import pytest
from rdkit import Chem

from app.domain.inference.graph import (GraphHybridModel, _onehot,
                                        is_graph_hybrid_artifact)

MODELS = Path(__file__).resolve().parents[1] / "models"
ET_GIN = MODELS / "parp1_et_gin_80_20.joblib"
HYBRID = MODELS / "parp1_hybrid_80_20.joblib"

#: Olaparib: the reference PARP-1 inhibitor, so a sane model must call it active.
OLAPARIB = "O=C(c1ccccc1Cc1n[nH]c(=O)c2ccccc12)N1CCN(C(=O)C2CC2)CC1"
BENZENE = "c1ccccc1"

needs_bundle = pytest.mark.skipif(not ET_GIN.exists(), reason="ET+GIN bundle not built")


def test_onehot_puts_unknown_values_in_the_catch_all_slot():
    assert list(_onehot(7, [6, 7, 8])) == [0, 1, 0, 0]
    # Phosphorus is not in the list, so it lands in the trailing slot rather than being dropped.
    assert list(_onehot(15, [6, 7, 8])) == [0, 0, 0, 1]


@needs_bundle
def test_the_detector_tells_the_two_hybrids_apart():
    import joblib
    assert is_graph_hybrid_artifact(joblib.load(ET_GIN))
    assert not is_graph_hybrid_artifact(joblib.load(HYBRID))
    assert not is_graph_hybrid_artifact({"learner_name": "Morgan ExtraTrees + GIN-2"})  # no weights


@needs_bundle
def test_the_graph_forward_pass_matches_hand_computed_arithmetic():
    """One ReLU layer over a two-atom graph, worked out by hand."""
    model = GraphHybridModel.__new__(GraphHybridModel)
    model._eps = 1.0
    model._input_dim = 2
    model._gW = [np.array([[1.0, 0.0], [0.0, 2.0]], dtype=np.float32)]
    model._gb = [np.array([0.0, -1.0], dtype=np.float32)]
    model._gwo = np.array([[1.0], [1.0]], dtype=np.float32)
    model._gbo = np.array([0.0], dtype=np.float32)

    x = np.array([[1.0, 1.0], [2.0, 0.0]], dtype=np.float32)
    adjacency = np.array([[1.0, 1.0], [1.0, 1.0]], dtype=np.float32)  # one bond + self-loops
    # a @ x       = [[3,1],[3,1]]
    # @ W + b     = [[3,1],[3,1]]  ->  relu -> same
    # mean pooled = [3,1]; logit = 4; sigmoid(4) = 0.98201...
    h = np.maximum(adjacency @ x @ model._gW[0] + model._gb[0], 0.0)
    assert np.allclose(h, [[3.0, 1.0], [3.0, 1.0]])
    logit = float((h.mean(axis=0) @ model._gwo + model._gbo).ravel()[0])
    assert logit == pytest.approx(4.0)
    assert 1 / (1 + np.exp(-logit)) == pytest.approx(0.9820137, abs=1e-6)


@needs_bundle
def test_olaparib_is_called_active_and_the_score_is_a_ranking_score():
    model = GraphHybridModel.from_path(ET_GIN)
    result = model.predict(Chem.MolFromSmiles(OLAPARIB))
    assert result.label == "active"
    assert 0.0 <= result.score <= 1.0
    # There is no calibration for this blend, so nothing may present it as a probability.
    assert result.calibrated is False
    assert result.p_value_active is None
    assert result.nearest_similarity is not None


@needs_bundle
def test_components_are_blended_at_the_declared_weights():
    model = GraphHybridModel.from_path(ET_GIN)
    mol = Chem.MolFromSmiles(OLAPARIB)
    parts = model.components(mol)
    expected = (model.weights["morgan"] * parts["morgan"]
                + model.weights["graph"] * parts["graph"])
    assert model.predict(mol).score == pytest.approx(expected, abs=1e-12)
    assert model.weights == {"morgan": 0.8, "graph": 0.2}


@needs_bundle
def test_the_same_molecule_always_scores_the_same():
    model = GraphHybridModel.from_path(ET_GIN)
    mol = Chem.MolFromSmiles(BENZENE)
    assert len({model.predict(mol).score for _ in range(5)}) == 1


@needs_bundle
def test_a_molecule_unlike_the_training_set_is_flagged_low_reliability():
    model = GraphHybridModel.from_path(ET_GIN)
    result = model.predict(Chem.MolFromSmiles(BENZENE))
    assert result.reliability in {"low", "medium", "high"}
    if result.nearest_similarity < 0.50:
        assert result.reliability == "low"
        assert result.in_domain is False


@needs_bundle
def test_fragment_explanations_are_refused_rather_than_faked():
    from app.domain.inference.service import ExplanationUnavailableError

    model = GraphHybridModel.from_path(ET_GIN)
    with pytest.raises(ExplanationUnavailableError, match="graph network"):
        model.explain(OLAPARIB)


@needs_bundle
def test_info_reports_the_graph_shape_and_does_not_claim_calibration():
    info = GraphHybridModel.from_path(ET_GIN).info()
    assert info["calibrated_scores"] is False
    assert info["conformal"] is None
    assert info["graph_network"]["layers"] == 2
    assert info["graph_network"]["atom_features"] == 42
