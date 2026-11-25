"""Golden-dataset regression: fixed inputs whose answers must not drift.

Every structure here came from PubChem by name and was checked against the published molecular
formula, so a wrong SMILES cannot quietly become the expected answer. If an RDKit, scikit-learn
or model update changes any of these numbers, these tests fail and somebody has to decide
whether the change was intended.
"""

import json
from pathlib import Path

import pytest
from rdkit import Chem
from rdkit.Chem import Crippen, Descriptors, rdMolDescriptors

from app.domain.chemistry import ChemistryService
from app.domain.inference.service import InferenceService

GOLDEN = json.loads((Path(__file__).parent / "data" / "golden_hybrid_80_20.json").read_text())
MODELS = Path(__file__).resolve().parents[1] / "models"
HYBRID = MODELS / "parp1_hybrid_80_20.joblib"
BUNDLE = MODELS / "parp1_bundle.joblib"


# ---------- properties, against values published by PubChem ----------

#: name -> (SMILES, formula, molecular weight, TPSA, logP, H-bond donors, H-bond acceptors)
#: Formula and weight are PubChem's. TPSA and logP are RDKit's own: see the note in
#: test_where_rdkit_and_pubchem_disagree_is_known.
PROPERTIES = [
    ("aspirin", "CC(=O)OC1=CC=CC=C1C(=O)O", "C9H8O4", 180.16, 63.60, 1.31, 1, 3),
    ("paracetamol", "CC(=O)NC1=CC=C(C=C1)O", "C8H9NO2", 151.16, 49.33, 1.35, 2, 2),
    ("benzamide", "C1=CC=C(C=C1)C(=O)N", "C7H7NO", 121.14, 43.09, 0.79, 1, 1),
    ("ibuprofen", "CC(C)CC1=CC=C(C=C1)C(C)C(=O)O", "C13H18O2", 206.28, 37.30, 3.07, 1, 1),
]


@pytest.mark.parametrize("name, smiles, formula, weight, tpsa, logp, hbd, hba", PROPERTIES)
def test_computed_properties_match_published_values(name, smiles, formula, weight, tpsa, logp, hbd, hba):
    mol = Chem.MolFromSmiles(smiles)
    assert rdMolDescriptors.CalcMolFormula(mol) == formula
    assert Descriptors.MolWt(mol) == pytest.approx(weight, abs=0.01)
    assert rdMolDescriptors.CalcTPSA(mol) == pytest.approx(tpsa, abs=0.01)
    assert Crippen.MolLogP(mol) == pytest.approx(logp, abs=0.01)
    assert rdMolDescriptors.CalcNumHBD(mol) == hbd
    assert rdMolDescriptors.CalcNumHBA(mol) == hba


def test_where_rdkit_and_pubchem_disagree_is_known():
    """Caffeine's TPSA is 61.82 in RDKit and 58.4 on PubChem, because the two count the
    aromatic nitrogens differently. Pinned so the difference stays a known one rather than
    being discovered during a demo."""
    caffeine = Chem.MolFromSmiles("CN1C=NC2=C1C(=O)N(C(=O)N2C)C")
    assert rdMolDescriptors.CalcTPSA(caffeine) == pytest.approx(61.82, abs=0.01)


# ---------- standardisation ----------

def test_standardisation_is_stable_for_known_structures():
    chemistry = ChemistryService()
    assert chemistry.prepare("CC(=O)OC1=CC=CC=C1C(=O)O").canonical_smiles == "CC(=O)Oc1ccccc1C(=O)O"
    assert chemistry.prepare("C1=CC=C(C=C1)C(=O)N").canonical_smiles == "NC(=O)c1ccccc1"


# ---------- the model's own answers ----------

@pytest.mark.skipif(not HYBRID.exists(), reason="the hybrid model is not on this machine")
def test_the_hybrid_scores_have_not_drifted():
    """Scores are pinned to three decimals. A change here means the model, RDKit or
    scikit-learn behaves differently from when the file was written."""
    chemistry = ChemistryService()
    model = InferenceService(HYBRID, chemistry).load()
    drifted = []
    for name, expected in GOLDEN.items():
        mol = chemistry.standardise(chemistry.parse(expected["smiles"]))
        result = model.predict(mol)
        if abs(result.score - expected["score"]) > 0.001 or result.label != expected["label"]:
            drifted.append(f"{name}: {expected['label']} {expected['score']:.3f} "
                           f"-> {result.label} {result.score:.3f}")
    assert not drifted, "the model's answers changed:\n  " + "\n  ".join(drifted)


@pytest.mark.skipif(not HYBRID.exists(), reason="the hybrid model is not on this machine")
def test_every_clinical_parp_inhibitor_is_called_active():
    """Six approved or late-stage PARP-1 inhibitors, by name from PubChem. A model that
    cannot recognise these is not fit to screen anything."""
    chemistry = ChemistryService()
    model = InferenceService(HYBRID, chemistry).load()
    for name in ("olaparib", "rucaparib", "veliparib", "niraparib", "talazoparib", "pamiparib"):
        mol = chemistry.standardise(chemistry.parse(GOLDEN[name]["smiles"]))
        assert model.predict(mol).label == "active", f"{name} should be called active"


@pytest.mark.skipif(not HYBRID.exists(), reason="the hybrid model is not on this machine")
def test_everyday_drugs_are_not_called_parp_inhibitors():
    chemistry = ChemistryService()
    model = InferenceService(HYBRID, chemistry).load()
    for name in ("aspirin", "caffeine", "paracetamol", "ibuprofen", "metformin"):
        mol = chemistry.standardise(chemistry.parse(GOLDEN[name]["smiles"]))
        assert model.predict(mol).label == "inactive", f"{name} should not be called active"


# ---------- reproducibility ----------

@pytest.mark.skipif(not HYBRID.exists(), reason="the hybrid model is not on this machine")
def test_the_same_input_gives_the_same_answer_every_time():
    chemistry = ChemistryService()
    model = InferenceService(HYBRID, chemistry).load()
    mol = chemistry.standardise(chemistry.parse(GOLDEN["olaparib"]["smiles"]))
    scores = {model.predict(mol).score for _ in range(5)}
    assert len(scores) == 1, f"the same molecule scored differently across runs: {scores}"


@pytest.mark.skipif(not HYBRID.exists(), reason="the hybrid model is not on this machine")
def test_a_reloaded_model_gives_the_same_answer():
    """Loading the file twice must not change anything: no randomness at load time."""
    chemistry = ChemistryService()
    mol = chemistry.standardise(chemistry.parse(GOLDEN["veliparib"]["smiles"]))
    first = InferenceService(HYBRID, chemistry).load().predict(mol).score
    second = InferenceService(HYBRID, chemistry).load().predict(mol).score
    assert first == second


def test_the_pinned_library_versions_are_the_ones_running():
    """The model was fitted with particular versions. A mismatch does not always throw; it can
    silently change a descriptor, so it is checked rather than assumed."""
    import sklearn
    from rdkit import rdBase

    assert sklearn.__version__.startswith("1.9"), f"scikit-learn is {sklearn.__version__}"
    assert rdBase.rdkitVersion >= "2025.09", f"RDKit is {rdBase.rdkitVersion}"
