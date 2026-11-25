"""The structure drawings, which are the one thing in the app a user judges by eye.

Pictures are generated server-side by RDKit and sent to the app as PNGs, so a change in how a
molecule is drawn would otherwise only be noticed by someone looking at a screen. These pin the
properties worth pinning: a drawing is produced, it is stable for the same input, it differs
when it should, and highlighting actually changes the picture.
"""

import hashlib

import pytest

from app.domain.chemistry import ChemistryService, InvalidSmilesError

chem = ChemistryService()
ASPIRIN = "CC(=O)Oc1ccccc1C(=O)O"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def test_a_drawing_comes_back_as_a_png():
    png = chem.depict(ASPIRIN, width=300, height=300)
    assert png.startswith(b"\x89PNG\r\n\x1a\n"), "not a PNG"
    assert len(png) > 1000, "suspiciously small for a structure drawing"


def test_the_same_molecule_is_drawn_the_same_way_every_time():
    """The app caches drawings by SMILES, size and theme. If RDKit drew them differently each
    time, the cache would be serving a picture that no longer matches a fresh one."""
    first = chem.depict(ASPIRIN, width=300, height=300)
    second = chem.depict(ASPIRIN, width=300, height=300)
    assert digest(first) == digest(second)


def test_the_cache_key_pieces_really_change_the_picture():
    """Size and theme are part of the app's cache key, so each has to produce different bytes
    or the wrong picture would be served from the cache."""
    small = digest(chem.depict(ASPIRIN, width=150, height=150))
    large = digest(chem.depict(ASPIRIN, width=600, height=600))
    light = digest(chem.depict(ASPIRIN, width=300, height=300, theme="light"))
    dark = digest(chem.depict(ASPIRIN, width=300, height=300, theme="dark"))
    assert len({small, large}) == 2, "two sizes drew identical bytes"
    assert len({light, dark}) == 2, "the dark theme drew the same picture as the light one"


def test_two_different_molecules_are_drawn_differently():
    assert digest(chem.depict(ASPIRIN)) != digest(chem.depict("NC(=O)c1ccccc1"))


def test_highlighting_changes_the_drawing():
    """The "why this result" panel shades the atoms of a fragment. If the highlight were
    ignored, the panel would look like it worked while showing nothing."""
    plain = digest(chem.depict(ASPIRIN, width=300, height=300))
    shaded = digest(chem.depict(ASPIRIN, width=300, height=300, highlight_atoms=[0, 1, 2]))
    assert plain != shaded


def test_highlighting_an_atom_that_is_not_there_is_refused():
    with pytest.raises(InvalidSmilesError, match="not part of this molecule"):
        chem.depict(ASPIRIN, highlight_atoms=[999])


@pytest.mark.parametrize("name, smiles", [
    ("a charged species", "CC(=O)[O-]"),
    ("a stereocentre", "C[C@H](N)C(=O)O"),
    ("a large molecule", "C" * 120),
    ("a metal", "[Fe]"),
    ("a single atom", "C"),
])
def test_awkward_structures_still_draw(name, smiles):
    """A drawing failure shows as an empty frame in the app, so these are worth covering."""
    assert chem.depict(smiles, width=200, height=200).startswith(b"\x89PNG"), name


def test_a_drawing_is_produced_without_standardising_first():
    """The app shows the structure as typed, not the standardised one, so a salt still draws
    both fragments even though the prediction would use only the parent."""
    salt = chem.depict("CC(=O)Oc1ccccc1C(=O)O.Cl", width=300, height=300)
    parent = chem.depict(ASPIRIN, width=300, height=300)
    assert digest(salt) != digest(parent)
