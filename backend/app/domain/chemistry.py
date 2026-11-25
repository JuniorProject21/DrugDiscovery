"""Chemistry Service (domain layer): parse, validate, standardise and draw SMILES.

Deliberately has no knowledge of the model, so validating or drawing a compound never
loads the classifier into memory.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from rdkit import Chem, DataStructs, RDLogger
from rdkit.Chem import Descriptors, rdDepictor, rdFingerprintGenerator, rdMolDescriptors
from rdkit.Chem.Draw import rdMolDraw2D
from rdkit.Chem.MolStandardize import rdMolStandardize

RDLogger.DisableLog("rdApp.*")  # we turn RDKit problems into our own error messages
rdDepictor.SetPreferCoordGen(True)

# Fingerprint used for "have I tested something like this before?" searches. It is
# independent from the model's features, which are configured by the model bundle.
SIMILARITY_RADIUS = 2
SIMILARITY_BITS = 2048

Theme = Literal["light", "dark"]
ImageFormat = Literal["png", "svg"]


class InvalidSmilesError(ValueError):
    pass


@dataclass(frozen=True)
class PreparedMolecule:
    input_smiles: str
    canonical_smiles: str  # canonical SMILES of the standardised parent: what the model sees
    inchikey: str | None
    formula: str
    molecular_weight: float
    heavy_atoms: int
    mol: Chem.Mol


class ChemistryService:
    def __init__(self, *, tautomer_canonicalization: bool = True, max_tautomers: int = 200,
                 max_smiles_length: int = 1000, max_heavy_atoms: int = 200):
        self.tautomer_canonicalization = tautomer_canonicalization
        self.max_tautomers = max_tautomers
        self.max_smiles_length = max_smiles_length
        self.max_heavy_atoms = max_heavy_atoms
        # lru_cache on a bound method would keep `self` alive; wrap per instance instead.
        self._depict_cached = lru_cache(maxsize=2048)(self._depict)

    # ---------- validation ----------

    def parse(self, smiles: str) -> Chem.Mol:
        """Parse and sanitise a SMILES string, raising InvalidSmilesError with a readable reason."""
        smiles = (smiles or "").strip()
        if not smiles:
            raise InvalidSmilesError("Please enter a SMILES string.")
        if len(smiles) > self.max_smiles_length:
            raise InvalidSmilesError(f"SMILES is too long (maximum {self.max_smiles_length} characters).")
        if any(ch.isspace() for ch in smiles):
            raise InvalidSmilesError("SMILES must not contain spaces.")

        mol = Chem.MolFromSmiles(smiles, sanitize=False)
        if mol is None:
            raise InvalidSmilesError(
                "Invalid SMILES: the string could not be parsed. Check brackets, ring-closure digits and atom symbols."
            )
        problems = Chem.DetectChemistryProblems(mol)
        if problems:
            raise InvalidSmilesError(f"Invalid structure: {problems[0].Message()}")
        try:
            Chem.SanitizeMol(mol)
        except Exception as exc:  # RDKit raises several sanitisation exception types
            raise InvalidSmilesError(f"Invalid structure: {exc}") from exc
        if mol.GetNumAtoms() == 0:
            raise InvalidSmilesError("The SMILES string contains no atoms.")
        if mol.GetNumHeavyAtoms() > self.max_heavy_atoms:
            raise InvalidSmilesError(f"Molecule is too large (more than {self.max_heavy_atoms} heavy atoms).")
        # Re-parse normally so the molecule is exactly what Chem.MolFromSmiles gives the notebook
        # (a sanitised parse also assigns stereochemistry, which the step-by-step checks above skip).
        parsed = Chem.MolFromSmiles(smiles)
        if parsed is None:
            raise InvalidSmilesError("Invalid SMILES: RDKit could not read this structure.")
        return parsed

    def standardise(self, mol: Chem.Mol) -> Chem.Mol:
        """The cleaning the training data went through, identical to `prepare()` in the team's
        PARP1_model_colab notebook and model/predict.py: keep the largest fragment (strips salts and
        solvents), normalise functional groups, neutralise charges, canonicalise the tautomer
        (at most 200 enumerated). If any step fails, the molecule is used as parsed, as there."""
        try:
            m = rdMolStandardize.LargestFragmentChooser().choose(mol)
            m = rdMolStandardize.Normalizer().normalize(m)
            m = rdMolStandardize.Uncharger().uncharge(m)
            if self.tautomer_canonicalization:
                enumerator = rdMolStandardize.TautomerEnumerator()
                enumerator.SetMaxTautomers(self.max_tautomers)
                m = enumerator.Canonicalize(m)
            return m
        except Exception:
            return mol

    def prepare(self, smiles: str) -> PreparedMolecule:
        mol = self.standardise(self.parse(smiles))
        self.check_organic(mol, smiles)
        try:
            inchikey = Chem.MolToInchiKey(mol) or None
        except Exception:
            inchikey = None
        return PreparedMolecule(
            input_smiles=smiles.strip(),
            canonical_smiles=Chem.MolToSmiles(mol),
            inchikey=inchikey,
            formula=rdMolDescriptors.CalcMolFormula(mol),
            molecular_weight=round(Descriptors.MolWt(mol), 3),
            heavy_atoms=mol.GetNumHeavyAtoms(),
            mol=mol,
        )

    @staticmethod
    def check_organic(mol: Chem.Mol, smiles: str) -> None:
        """Refuses anything with no carbon left after standardisation.

        Keeping the largest fragment is right for a drug salt -- aspirin hydrochloride becomes
        aspirin -- but for a wholly inorganic input there is no parent to keep, so the counter-ion
        becomes the compound: "[Na+].[Cl-]" would be standardised to Cl, uncharged to HCl, and
        predicted and named as hydrochloric acid. Better to say no than to answer about a
        molecule the user never asked about.
        """
        if any(atom.GetSymbol() == "C" for atom in mol.GetAtoms()):
            return
        raise InvalidSmilesError(
            "This has no carbon in it, so it isn't an organic compound this model can judge. "
            "Salts are reduced to their largest fragment, so an inorganic salt like [Na+].[Cl-] "
            "would end up being scored as its counter-ion."
        )

    # ---------- similarity ----------

    @staticmethod
    def similarity_fingerprint(mol: Chem.Mol) -> bytes:
        """Raw bit string: the same bytes the RDKit cartridge's bfp type uses."""
        generator = rdFingerprintGenerator.GetMorganGenerator(radius=SIMILARITY_RADIUS, fpSize=SIMILARITY_BITS)
        return DataStructs.BitVectToBinaryText(generator.GetFingerprint(mol))

    @staticmethod
    def tanimoto_many(query: bytes, candidates: list[bytes]) -> list[float]:
        if not candidates:
            return []
        q = DataStructs.CreateFromBinaryText(query)
        return list(DataStructs.BulkTanimotoSimilarity(q, [DataStructs.CreateFromBinaryText(c) for c in candidates]))

    # ---------- 2D depiction ----------

    def depict(self, smiles: str, *, width: int = 300, height: int = 300, theme: Theme = "light",
               fmt: ImageFormat = "png", highlight_atoms: Sequence[int] = ()) -> bytes:
        """Draw the structure exactly as entered (no standardisation) on a transparent background.

        `highlight_atoms` are indices into this SMILES as parsed, used by the "why this result"
        panel to point at the fragments that moved the score.
        """
        mol = self.parse(smiles)  # validate before touching the cache so errors aren't cached
        highlights = tuple(sorted({int(a) for a in highlight_atoms}))
        if any(a < 0 or a >= mol.GetNumAtoms() for a in highlights):
            raise InvalidSmilesError("An atom to highlight is not part of this molecule.")
        # Highlighting is keyed on the SMILES as given, because canonicalising would renumber the atoms.
        if highlights:
            return self._depict(smiles, width, height, theme, fmt, highlights)
        return self._depict_cached(Chem.MolToSmiles(mol), width, height, theme, fmt, ())

    def _depict(self, smiles: str, width: int, height: int, theme: Theme, fmt: ImageFormat,
                highlights: tuple[int, ...] = ()) -> bytes:
        mol = Chem.MolFromSmiles(smiles)
        drawer = rdMolDraw2D.MolDraw2DCairo(width, height) if fmt == "png" else rdMolDraw2D.MolDraw2DSVG(width, height)
        options = drawer.drawOptions()
        if theme == "dark":
            rdMolDraw2D.SetDarkMode(options)
        options.setBackgroundColour((0, 0, 0, 0))
        options.bondLineWidth = max(1, round(min(width, height) / 150))
        options.padding = 0.08
        if highlights:
            # The app's purple, softened, so the structure stays readable underneath.
            colour = (0.76, 0.52, 1.0, 0.45)
            atoms = list(highlights)
            bonds = [b.GetIdx() for b in mol.GetBonds()
                     if b.GetBeginAtomIdx() in highlights and b.GetEndAtomIdx() in highlights]
            rdMolDraw2D.PrepareAndDrawMolecule(
                drawer, mol, highlightAtoms=atoms, highlightBonds=bonds,
                highlightAtomColors={a: colour for a in atoms},
                highlightBondColors={b: colour for b in bonds},
            )
        else:
            rdMolDraw2D.PrepareAndDrawMolecule(drawer, mol)
        drawer.FinishDrawing()
        data = drawer.GetDrawingText()
        return data if isinstance(data, bytes) else data.encode()
