"""Chemistry the app will meet eventually: salts, tautomers, stereochemistry, charged species,
metal complexes, and inputs that are empty, enormous or simply not chemistry.

Each of these has a defensible answer. What matters is that the answer is deliberate and the
same every time, rather than whatever the parser happens to do.
"""

import pytest
from rdkit import Chem

from app.domain.chemistry import ChemistryService, InvalidSmilesError

chem = ChemistryService()


# ---------- salts and counter-ions ----------

@pytest.mark.parametrize("salt, parent", [
    ("CC(=O)Oc1ccccc1C(=O)O.Cl", "CC(=O)Oc1ccccc1C(=O)O"),        # a hydrochloride
    ("NC(=O)c1ccccc1.[Na+].[Cl-]", "NC(=O)c1ccccc1"),              # with table salt alongside
    ("CC(=O)[O-].[Na+]", "CC(=O)O"),                               # sodium acetate -> acetic acid
])
def test_a_counter_ion_is_stripped_and_the_parent_is_scored(salt, parent):
    assert chem.prepare(salt).canonical_smiles == parent


def test_an_inorganic_salt_is_refused_rather_than_reduced_to_a_counter_ion():
    with pytest.raises(InvalidSmilesError, match="no carbon"):
        chem.prepare("[Na+].[Cl-]")


# ---------- tautomers ----------

def test_tautomers_of_one_compound_collapse_to_the_same_structure():
    """2-pyridone and 2-hydroxypyridine are the same substance. If they standardised
    differently the app would store two compounds and predict twice."""
    keto = chem.prepare("O=c1cccc[nH]1").canonical_smiles
    enol = chem.prepare("Oc1ccccn1").canonical_smiles
    assert keto == enol


def test_a_tautomer_pair_lands_on_one_history_entry():
    """Same InChIKey means the backend reuses the stored prediction instead of making a second."""
    assert chem.prepare("O=c1cccc[nH]1").inchikey == chem.prepare("Oc1ccccn1").inchikey


# ---------- stereochemistry ----------

def test_enantiomers_are_merged_by_standardisation_a_known_limitation():
    """KNOWN LIMITATION, pinned here so it cannot change unnoticed.

    Tautomer canonicalisation removes the stereocentre, so D- and L-alanine both end up as
    CC(N)C(=O)O with one InChIKey: the app cannot tell enantiomers apart, gives them one
    prediction and one history entry. Both models' fingerprints are built with chirality
    switched on, but no chirality ever reaches them.

    It is left this way on purpose: the training notebook standardised the same way, so
    turning stereo back on here (TautomerEnumerator.SetRemoveSp3Stereo(False)) would make
    serving inconsistent with training. It should be changed in both at once, if at all.
    """
    left = chem.prepare("C[C@H](N)C(=O)O")
    right = chem.prepare("C[C@@H](N)C(=O)O")
    flat = chem.prepare("CC(N)C(=O)O")
    assert left.canonical_smiles == right.canonical_smiles == flat.canonical_smiles
    assert left.inchikey == right.inchikey


def test_stereochemistry_survives_where_no_tautomer_is_involved():
    """Not every stereocentre is lost: one that the tautomer rules do not touch is kept."""
    assert "@" in chem.prepare("C[C@H](O)CC").canonical_smiles


# ---------- charges ----------

@pytest.mark.parametrize("charged, neutral", [
    ("CC(=O)[O-]", "CC(=O)O"),          # carboxylate
    ("C[NH3+]", "CN"),                   # protonated amine
])
def test_charged_species_are_neutralised_the_way_the_training_data_was(charged, neutral):
    assert chem.prepare(charged).canonical_smiles == neutral


def test_a_permanently_charged_group_keeps_its_charge():
    """A quaternary ammonium cannot be neutralised, and pretending otherwise would change
    the molecule. RDKit leaves it alone, so the app does too."""
    prepared = chem.prepare("C[N+](C)(C)C")
    assert "+" in prepared.canonical_smiles


# ---------- metals ----------

def test_a_metal_complex_keeps_only_its_organic_part():
    """Cisplatin has no carbon at all and is refused; an organometallic keeps its ligand."""
    with pytest.raises(InvalidSmilesError, match="no carbon"):
        chem.prepare("N.N.Cl[Pt]Cl")
    ferrocene_fragment = chem.prepare("[Fe].c1cc[cH-]c1")
    assert "Fe" not in ferrocene_fragment.canonical_smiles, "the metal is not the largest fragment"


# ---------- size and shape of the input ----------

def test_an_empty_input_is_refused():
    for value in ("", "   ", "\n"):
        with pytest.raises(InvalidSmilesError):
            chem.prepare(value)


@pytest.mark.parametrize("rubbish, reason", [
    ("this is not a molecule", "spaces"),
    ("ZZZTOP", "could not be parsed"),
    ("C1CC", "could not be parsed"),          # unclosed ring
    ("<script>alert(1)</script>", "could not be parsed"),
])
def test_nonsense_is_refused_with_a_reason(rubbish, reason):
    with pytest.raises(InvalidSmilesError) as exc:
        chem.prepare(rubbish)
    assert reason in str(exc.value).lower()


def test_a_very_large_molecule_is_still_handled():
    """A 200-carbon chain: slow to standardise but it must not hang or throw."""
    prepared = chem.prepare("C" * 200)
    assert prepared.heavy_atoms == 200
    assert prepared.molecular_weight > 2800


def test_an_oversized_input_is_refused_by_the_api_schema():
    """SMILES_MAX caps what the API accepts, so a megabyte of text never reaches RDKit."""
    from app.api.schemas import SMILES_MAX

    assert SMILES_MAX <= 1000
    with pytest.raises(InvalidSmilesError):
        chem.prepare("C" * 50_000 + "~~~")


def test_whitespace_around_an_input_is_ignored():
    assert chem.prepare("  CCO \n").canonical_smiles == "CCO"
