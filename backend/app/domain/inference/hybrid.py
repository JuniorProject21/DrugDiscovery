"""The group's three-way hybrid ranker, behind the same interface as the Extra Trees bundle.

The handoff artifact (`parp1_selected_model.joblib`) is a plain dict, not a [ModelBundle], and
its output is a *ranking score* rather than a calibrated probability. This adapter re-implements
the scoring from their `parp1_predict.py` so the server needs neither that script nor pandas,
and reports honestly what the number is: see [InferenceResult.calibrated].

Three components are averaged, equally weighted:
  1. Extra Trees over a Morgan fingerprint,
  2. HistGradientBoosting over 13 RDKit descriptors,
  3. an analogue score: the labels of the reference set, weighted by Tanimoto similarity to the
     eighth power, which makes it a near-neighbour vote.
The spread between the three is kept as `score_std`, which is a real disagreement measure.
"""

import logging
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from rdkit import Chem, DataStructs
from rdkit.Chem import Descriptors, Lipinski, rdFingerprintGenerator, rdMolDescriptors
from rdkit.Chem.MolStandardize import rdMolStandardize

from app.domain.adme import profile as adme_profile
from app.domain.inference.explain import Explanation

log = logging.getLogger(__name__)

#: The two shapes the group has handed over. Both average a Morgan ExtraTrees score with a
#: Tanimoto analogue score; the three-way one adds a descriptor model as a third voice.
THREE_WAY = "Hybrid three-way"
FP_PLUS_ANALOGUE = "Hybrid FP + analogue"
LEARNER_NAMES = (THREE_WAY, FP_PLUS_ANALOGUE)

#: Kept for callers that referred to the first shape by name.
LEARNER_NAME = THREE_WAY

#: Their own applicability-domain rule: at or below this, the compound is unlike the reference set.
LOW_SIMILARITY = 0.60

#: The same bands the Extra Trees bundle uses, so the app's wording means the same thing.
HIGH_SIMILARITY = 0.70
MEDIUM_SIMILARITY = 0.50


def is_hybrid_artifact(raw: Any) -> bool:
    return isinstance(raw, dict) and raw.get("learner_name") in LEARNER_NAMES


class HybridModel:
    """Scores a molecule with the handoff hybrid. Cannot explain a score, and does not pretend
    to a probability: there is no calibration and no conformal predictor in the artifact."""

    is_stub = False

    def __init__(self, artifact: dict, *, version: str | None = None):
        if not is_hybrid_artifact(artifact):
            raise ValueError(
                f"Not a hybrid artifact: learner_name {artifact.get('learner_name')!r} "
                f"is none of {LEARNER_NAMES}")
        self.artifact = artifact
        self.target = "PARP-1"
        self.threshold = float(artifact["threshold"])

        # Two shapes: the three-way keeps its two classifiers under "estimators", the
        # fingerprint-plus-analogue one keeps its single classifier under "estimator".
        estimators = artifact.get("estimators") or {}
        self._morgan = estimators.get("morgan") or artifact["estimator"]
        self._descriptors = estimators.get("descriptors")

        # How the components are mixed. Equal thirds for the three-way; the handoff states the
        # weights itself for the others, and those are the numbers its own script checks.
        weights = artifact.get("blend_weights")
        if weights:
            self.weights = {
                "morgan": float(weights["morgan_extratrees"]),
                "descriptors": 0.0,
                "analogue": float(weights["tanimoto_analogue"]),
            }
        elif self._descriptors is not None:
            self.weights = {"morgan": 1 / 3, "descriptors": 1 / 3, "analogue": 1 / 3}
        else:
            raise ValueError("This artifact has no descriptor model and no blend weights.")
        self.model_version = version or self._version_from(artifact)
        self._reference_fps = artifact["reference_fps"]
        self._reference_labels = np.asarray(artifact["reference_labels"], dtype=float)
        self._fpgen = rdFingerprintGenerator.GetMorganGenerator(
            radius=int(artifact.get("morgan_radius", 2)),
            fpSize=int(artifact.get("morgan_n_bits", 2048)),
            includeChirality=bool(artifact.get("include_chirality", True)),
        )
        # Their training standardisation, which the features have to match.
        self._largest_fragment = rdMolStandardize.LargestFragmentChooser()
        self._uncharger = rdMolStandardize.Uncharger()
        self._tautomer = rdMolStandardize.TautomerEnumerator()

    @staticmethod
    def _version_from(artifact: dict) -> str:
        """A name that says which blend produced a score, because predictions are cached per
        model version and the two hybrids must not be mistaken for each other."""
        weights = artifact.get("blend_weights")
        if weights:
            morgan = round(float(weights["morgan_extratrees"]) * 100)
            analogue = round(float(weights["tanimoto_analogue"]) * 100)
            return f"hybrid-{morgan}-{analogue} v1.0"
        return "hybrid-3way v1.0"

    @classmethod
    def from_path(cls, path: Path) -> "HybridModel":
        raw = joblib.load(Path(path))
        model = cls(raw)
        log.info("Model ready: %s (%s, %d reference molecules)",
                 model.model_version, raw.get("learner_name"), len(model._reference_fps))
        return model

    # ---------- scoring ----------

    def _standardise(self, mol: Chem.Mol) -> Chem.Mol:
        """Repeats the notebook's cleanup. The server standardises differently for storage and
        display, so this runs again here: the features must be the ones the model was trained on."""
        mol = rdMolStandardize.Cleanup(mol)
        mol = self._largest_fragment.choose(mol)
        mol = self._uncharger.uncharge(mol)
        mol = self._tautomer.Canonicalize(mol)
        Chem.SanitizeMol(mol)
        return mol

    @staticmethod
    def _descriptor_vector(mol: Chem.Mol) -> np.ndarray:
        values = [
            Descriptors.MolWt(mol),
            Descriptors.MolLogP(mol),
            rdMolDescriptors.CalcTPSA(mol),
            Lipinski.NumHDonors(mol),
            Lipinski.NumHAcceptors(mol),
            Lipinski.NumRotatableBonds(mol),
            rdMolDescriptors.CalcNumRings(mol),
            rdMolDescriptors.CalcNumAromaticRings(mol),
            rdMolDescriptors.CalcFractionCSP3(mol),
            rdMolDescriptors.CalcExactMolWt(mol),
            rdMolDescriptors.CalcNumHeteroatoms(mol),
            rdMolDescriptors.CalcLabuteASA(mol),
            rdMolDescriptors.CalcNumAliphaticRings(mol),
        ]
        return np.nan_to_num(np.asarray(values, dtype=np.float32), nan=0, posinf=0, neginf=0)

    def components(self, mol: Chem.Mol) -> dict:
        """The three component scores and the nearest reference similarity, for one molecule."""
        prepared = self._standardise(mol)
        fingerprint = self._fpgen.GetFingerprintAsNumPy(prepared).astype(np.float32)
        morgan = float(self._morgan.predict_proba(fingerprint.reshape(1, -1))[0, 1])
        descriptors = 0.0 if self._descriptors is None else float(
            self._descriptors.predict_proba(self._descriptor_vector(prepared).reshape(1, -1))[0, 1])

        similarities = np.asarray(
            DataStructs.BulkTanimotoSimilarity(self._fpgen.GetFingerprint(prepared), self._reference_fps),
            dtype=float,
        )
        # Similarity to the eighth power: only close neighbours get a meaningful vote.
        weights = np.maximum(similarities, 0) ** 8
        analogue = float(weights @ self._reference_labels / max(weights.sum(), 1e-8))
        return {
            "morgan": morgan,
            "descriptors": descriptors,
            "analogue": analogue,
            "nearest_similarity": float(similarities.max()) if similarities.size else None,
        }

    def predict(self, mol: Chem.Mol):
        from app.domain.inference.service import InferenceResult  # circular at module level

        parts = self.components(mol)
        used = [parts[name] for name, weight in self.weights.items() if weight > 0]
        score = float(sum(self.weights[name] * parts[name] for name in self.weights))
        nearest = parts["nearest_similarity"]
        return InferenceResult(
            label="active" if score >= self.threshold else "inactive",
            score=score,
            # How far the components disagree: a real spread, not an error bar.
            score_std=float(np.std(used)),
            # No calibration exists for this model, so this is the ranking score itself.
            # `calibrated=False` is what stops it being read as a probability.
            confidence=score,
            calibrated=False,
            threshold=self.threshold,
            # Conformal prediction was not fitted for this artifact, so there is no
            # "uncertain" band and no p-values to report.
            p_value_active=None,
            p_value_inactive=None,
            nearest_similarity=nearest,
            in_domain=None if nearest is None else nearest > LOW_SIMILARITY,
            reliability=self._reliability(nearest),
            pic50=None,
            adme=adme_profile(mol),
        )

    @staticmethod
    def _reliability(nearest: float | None) -> str | None:
        if nearest is None:
            return None
        if nearest >= HIGH_SIMILARITY:
            return "high"
        if nearest >= MEDIUM_SIMILARITY:
            return "medium"
        return "low"

    def explain(self, canonical_smiles: str) -> Explanation:
        from app.domain.inference.service import ExplanationUnavailableError

        raise ExplanationUnavailableError(
            "This model blends a fingerprint score with a similarity score, so switching one "
            "fingerprint bit off would only explain part of the answer. Fragment explanations "
            "are available on the Extra Trees model."
        )

    def info(self) -> dict:
        return {
            "model_version": self.model_version,
            "target": self.target,
            "is_stub": False,
            "learner": self.artifact.get("learner_name"),
            "blend": self.artifact.get("deployment_choice") or self.artifact.get("score_interpretation"),
            "weights": {k: v for k, v in self.weights.items() if v > 0},
            "threshold": self.threshold,
            "calibrated_scores": False,
            "conformal": None,
            "min_similarity": MEDIUM_SIMILARITY,
            "high_similarity": HIGH_SIMILARITY,
            "reference_molecules": len(self._reference_fps),
            "selected_on": self.artifact.get("selected_validation_model"),
            "label_rule": self.artifact.get("label_rule"),
            "rdkit_version": self.artifact.get("rdkit_version"),
            "metrics": {
                "note": "Ranking scores, not calibrated probabilities. The published metrics "
                        "(accuracy 0.868, MCC 0.668, ROC-AUC 0.944) come from the scaffold "
                        "held-out evaluation; this artifact was refit on all labelled data."
            },
        }
