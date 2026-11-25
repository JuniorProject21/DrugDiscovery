"""The adapter for the group's three-way hybrid model.

The real artifact is 40 MB and lives outside the repository, so these build a miniature one of
the same shape. The last test uses the real file when it happens to be there.
"""

from pathlib import Path

import joblib
import numpy as np
import pytest
from rdkit import Chem
from rdkit.Chem import rdFingerprintGenerator
from sklearn.ensemble import ExtraTreesClassifier, HistGradientBoostingClassifier

from app.domain.chemistry import ChemistryService
from app.domain.inference.hybrid import (
    FP_PLUS_ANALOGUE,
    THREE_WAY,
    HybridModel,
    LEARNER_NAME,
    is_hybrid_artifact,
)
from app.domain.inference.service import ExplanationUnavailableError, InferenceService

ACTIVES = [
    "CC1(c2nc3c([nH]2)cccc3C(N)=O)CCCN1",          # veliparib
    "NC(=O)c1cccc2c1cc(-c1ccc(C3CCNCC3)cc1)[nH]2",  # niraparib
    "NC(=O)c1ccccc1",                                # benzamide, the classic PARP fragment
]
INACTIVES = ["CCO", "CC(=O)Oc1ccccc1C(=O)O", "OCC1OC(O)C(O)C(O)C1O"]


@pytest.fixture(scope="module")
def toy_artifact(tmp_path_factory) -> Path:
    """A hybrid artifact of the same shape as the handoff, fitted on six molecules."""
    generator = rdFingerprintGenerator.GetMorganGenerator(radius=2, fpSize=2048, includeChirality=True)
    mols = [Chem.MolFromSmiles(s) for s in ACTIVES + INACTIVES]
    labels = np.array([1, 1, 1, 0, 0, 0])

    fingerprints = np.vstack([generator.GetFingerprintAsNumPy(m).astype(np.float32) for m in mols])
    descriptors = np.vstack([HybridModel._descriptor_vector(m) for m in mols])

    artifact = {
        "learner_name": LEARNER_NAME,
        "selected_validation_model": "Hybrid three-way (equal)",
        "threshold": 0.5,
        "morgan_radius": 2,
        "morgan_n_bits": 2048,
        "include_chirality": True,
        "rdkit_version": "test",
        "label_rule": "toy",
        "estimators": {
            "morgan": ExtraTreesClassifier(n_estimators=8, random_state=0).fit(fingerprints, labels),
            "descriptors": HistGradientBoostingClassifier(max_iter=8, random_state=0).fit(descriptors, labels),
        },
        "reference_fps": [generator.GetFingerprint(m) for m in mols],
        "reference_labels": labels,
    }
    path = tmp_path_factory.mktemp("hybrid") / "toy_hybrid.joblib"
    joblib.dump(artifact, path)
    return path


@pytest.fixture(scope="module")
def model(toy_artifact) -> HybridModel:
    return HybridModel.from_path(toy_artifact)


def _predict(model: HybridModel, smiles: str):
    chemistry = ChemistryService()
    return model.predict(chemistry.standardise(chemistry.parse(smiles)))


def test_only_a_hybrid_artifact_is_recognised():
    assert is_hybrid_artifact({"learner_name": LEARNER_NAME})
    assert not is_hybrid_artifact({"learner_name": "Morgan ExtraTrees"})
    assert not is_hybrid_artifact({"model_version": "ET v1.0"})  # a ModelBundle-ish dict
    assert not is_hybrid_artifact("not a dict at all")


def test_the_score_is_the_mean_of_the_three_components(model):
    mol = ChemistryService().parse("NC(=O)c1ccccc1")
    parts = model.components(mol)
    expected = (parts["morgan"] + parts["descriptors"] + parts["analogue"]) / 3
    assert model.predict(mol).score == pytest.approx(expected)


def test_the_spread_between_components_is_reported(model):
    mol = ChemistryService().parse("NC(=O)c1ccccc1")
    parts = model.components(mol)
    three = [parts["morgan"], parts["descriptors"], parts["analogue"]]
    assert model.predict(mol).score_std == pytest.approx(float(np.std(three)))


def test_a_known_active_outscores_a_known_inactive(model):
    assert _predict(model, ACTIVES[0]).score > _predict(model, "CCO").score


def test_the_label_follows_the_threshold(model):
    for smiles in ACTIVES:
        result = _predict(model, smiles)
        assert (result.score >= model.threshold) == (result.label == "active")


def test_the_score_is_never_presented_as_a_probability(model):
    result = _predict(model, ACTIVES[0])
    assert result.calibrated is False, "a ranking score must not be shown as a percentage certainty"
    assert result.confidence == result.score


def test_there_is_no_uncertain_band_without_conformal(model):
    """The artifact carries no conformal predictor, so the model never hedges."""
    for smiles in ACTIVES + INACTIVES:
        result = _predict(model, smiles)
        assert result.label in ("active", "inactive")
        assert result.p_value_active is None and result.p_value_inactive is None


def test_a_molecule_in_the_reference_set_is_highly_similar_to_it(model):
    result = _predict(model, ACTIVES[0])
    assert result.nearest_similarity == pytest.approx(1.0)
    assert result.reliability == "high"
    assert result.in_domain is True


def test_an_unfamiliar_molecule_is_flagged(model):
    result = _predict(model, "ClC(Cl)(Cl)Cl")  # carbon tetrachloride: nothing like the reference set
    assert result.nearest_similarity < 0.5
    assert result.reliability == "low"
    assert result.in_domain is False


def test_adme_is_still_worked_out_from_the_structure(model):
    adme = _predict(model, ACTIVES[0]).adme
    assert adme and adme["method"] == "rule-based"


def test_it_says_why_it_cannot_explain_a_score(model):
    with pytest.raises(ExplanationUnavailableError) as exc:
        model.explain(ACTIVES[0])
    assert "only explain part of the answer" in str(exc.value)


def test_info_declares_that_the_scores_are_uncalibrated(model):
    info = model.info()
    assert info["calibrated_scores"] is False
    assert info["conformal"] is None
    assert info["reference_molecules"] == len(ACTIVES) + len(INACTIVES)


def test_the_service_loads_a_hybrid_file_as_the_hybrid_model(toy_artifact):
    """Which model runs follows from the file the path points at."""
    service = InferenceService(toy_artifact, ChemistryService())
    assert isinstance(service.load(), HybridModel)


def test_the_service_still_loads_an_extra_trees_bundle(toy_bundle):
    from app.domain.inference.service import BundleModel

    service = InferenceService(toy_bundle, ChemistryService())
    assert isinstance(service.load(), BundleModel)


# ---------- the 80:20 blend, the second shape the group handed over ----------

@pytest.fixture(scope="module")
def toy_80_20(tmp_path_factory) -> Path:
    """Same reference set, but one classifier and stated weights instead of three equal voices."""
    generator = rdFingerprintGenerator.GetMorganGenerator(radius=2, fpSize=2048, includeChirality=True)
    mols = [Chem.MolFromSmiles(s) for s in ACTIVES + INACTIVES]
    labels = np.array([1, 1, 1, 0, 0, 0])
    fingerprints = np.vstack([generator.GetFingerprintAsNumPy(m).astype(np.float32) for m in mols])

    artifact = {
        "learner_name": FP_PLUS_ANALOGUE,
        "deployment_choice": "Hybrid FP + analogue (80/20)",
        "threshold": 0.5,
        "morgan_radius": 2,
        "morgan_n_bits": 2048,
        "include_chirality": True,
        "estimator": ExtraTreesClassifier(n_estimators=8, random_state=0).fit(fingerprints, labels),
        "blend_weights": {"morgan_extratrees": 0.8, "tanimoto_analogue": 0.2},
        "reference_fps": [generator.GetFingerprint(m) for m in mols],
        "reference_labels": labels,
    }
    path = tmp_path_factory.mktemp("hybrid8020") / "toy_80_20.joblib"
    joblib.dump(artifact, path)
    return path


def test_both_handoff_shapes_are_recognised():
    assert is_hybrid_artifact({"learner_name": THREE_WAY})
    assert is_hybrid_artifact({"learner_name": FP_PLUS_ANALOGUE})
    assert not is_hybrid_artifact({"learner_name": "Morgan ExtraTrees"})


def test_the_blend_weights_come_from_the_artifact(toy_80_20):
    model = HybridModel.from_path(toy_80_20)
    assert model.weights == {"morgan": 0.8, "descriptors": 0.0, "analogue": 0.2}


def test_the_80_20_score_is_the_stated_mix(toy_80_20):
    model = HybridModel.from_path(toy_80_20)
    mol = ChemistryService().parse("NC(=O)c1ccccc1")
    parts = model.components(mol)
    expected = 0.8 * parts["morgan"] + 0.2 * parts["analogue"]
    assert model.predict(mol).score == pytest.approx(expected)
    assert parts["descriptors"] == 0.0, "there is no descriptor model in this shape"


def test_each_blend_gets_its_own_model_version(toy_80_20, toy_artifact):
    """Predictions are cached per model version, so the two hybrids must not share a name."""
    assert HybridModel.from_path(toy_80_20).model_version == "hybrid-80-20 v1.0"
    assert HybridModel.from_path(toy_artifact).model_version == "hybrid-3way v1.0"


def test_an_artifact_with_neither_weights_nor_descriptors_is_refused(toy_80_20):
    import joblib as jl

    broken = jl.load(toy_80_20)
    broken.pop("blend_weights")
    with pytest.raises(ValueError, match="no descriptor model and no blend weights"):
        HybridModel(broken)


HANDOFF = Path.home() / "Downloads" / "PARP1_Group_Handoff" / "parp1_selected_model.joblib"


@pytest.mark.skipif(not HANDOFF.exists(), reason="the group's artifact is not on this machine")
def test_the_real_artifact_scores_the_clinical_inhibitors_it_should():
    """Against the real 40 MB model. Olaparib, veliparib and niraparib are called active;
    rucaparib and talazoparib fall just under its threshold, which is why this pins only the
    three it gets right, plus two compounds no one would call active."""
    model = HybridModel.from_path(HANDOFF)
    chemistry = ChemistryService()

    def score(smiles):
        return model.predict(chemistry.standardise(chemistry.parse(smiles))).score

    assert score("O=C(c1ccc(CN2CCN(C(=O)C3CC3)CC2)cc1F)NNC(=O)c1ccccc1") > model.threshold  # olaparib
    assert score("CC1(c2nc3c([nH]2)cccc3C(N)=O)CCCN1") > model.threshold                     # veliparib
    assert score("NC(=O)c1cccc2c1cc(-c1ccc(C3CCNCC3)cc1)[nH]2") > model.threshold            # niraparib
    assert score("CC(=O)Oc1ccccc1C(=O)O") < model.threshold                                  # aspirin
    assert score("CC(=O)Nc1ccc(O)cc1") < model.threshold                                     # paracetamol
