"""The Morgan ExtraTrees + GIN-2 blend, behind the same interface as the other models.

The deployed score is 80% of an Extra Trees probability over a Morgan fingerprint and 20% of a
two-layer graph isomorphism network over the molecular graph. Like the other hybrids it is a
*ranking score*, not a calibrated probability: see [InferenceResult.calibrated].

The graph network is stored as plain weight matrices rather than a pickled class, so loading the
bundle does not need the training notebook on the path. The forward pass below is the same
arithmetic the notebook trains: neighbour-sum aggregation with a 1.1 self-loop, ReLU, mean
pooling over atoms, then a linear read-out.
"""

import logging
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from rdkit import Chem, DataStructs
from rdkit.Chem import rdFingerprintGenerator
from rdkit.Chem.MolStandardize import rdMolStandardize

from app.domain.adme import profile as adme_profile
from app.domain.inference.explain import Explanation

log = logging.getLogger(__name__)

LEARNER_NAME = "Morgan ExtraTrees + GIN-2"

#: Applicability-domain bands, unchanged from the other models so the app's wording keeps meaning.
LOW_SIMILARITY = 0.60
MEDIUM_SIMILARITY = 0.50
HIGH_SIMILARITY = 0.70


def is_graph_hybrid_artifact(raw: Any) -> bool:
    return (isinstance(raw, dict)
            and raw.get("learner_name") == LEARNER_NAME
            and isinstance(raw.get("gin"), dict))


def _onehot(value: Any, values: list) -> np.ndarray:
    """One-hot with a trailing catch-all slot, exactly as the notebook encodes it."""
    out = np.zeros(len(values) + 1, dtype=np.float32)
    try:
        out[values.index(value)] = 1.0
    except ValueError:
        out[-1] = 1.0
    return out


class GraphHybridModel:
    """Scores a molecule with the Extra Trees + GIN blend. Cannot explain a score: half of it
    comes from a neural network over the whole graph, not from fingerprint bits."""

    is_stub = False

    def __init__(self, artifact: dict, *, version: str | None = None):
        if not is_graph_hybrid_artifact(artifact):
            raise ValueError(f"Not a graph-hybrid artifact: learner_name "
                             f"{artifact.get('learner_name')!r}")
        self.artifact = artifact
        self.target = "PARP-1"
        self.threshold = float(artifact["threshold"])
        self._morgan = artifact["estimator"]

        weights = artifact["blend_weights"]
        self.weights = {"morgan": float(weights["morgan_extratrees"]),
                        "graph": float(weights["graph_gin2"])}
        self.model_version = version or self._version_from(artifact)

        self._reference_fps = artifact["reference_fps"]
        self._fpgen = rdFingerprintGenerator.GetMorganGenerator(
            radius=int(artifact.get("morgan_radius", 2)),
            fpSize=int(artifact.get("morgan_n_bits", 2048)),
            includeChirality=bool(artifact.get("include_chirality", True)),
        )
        self._largest_fragment = rdMolStandardize.LargestFragmentChooser()
        self._uncharger = rdMolStandardize.Uncharger()
        self._tautomer = rdMolStandardize.TautomerEnumerator()

        gin = artifact["gin"]
        self._gW = [np.asarray(w, dtype=np.float32) for w in gin["W"]]
        self._gb = [np.asarray(b, dtype=np.float32) for b in gin["b"]]
        self._gwo = np.asarray(gin["wo"], dtype=np.float32)
        self._gbo = np.asarray(gin["bo"], dtype=np.float32)
        self._eps = float(gin.get("self_loop_eps", 1.1))
        self._input_dim = int(gin["input_dim"])
        self._atom_numbers = list(gin["atom_numbers"])
        self._charges = list(gin["charges"])
        self._hybridisations = list(gin["hybridisations"])
        self._chiral_tags = list(gin["chiral_tags"])

    @staticmethod
    def _version_from(artifact: dict) -> str:
        weights = artifact["blend_weights"]
        morgan = round(float(weights["morgan_extratrees"]) * 100)
        graph = round(float(weights["graph_gin2"]) * 100)
        return f"et-gin-{morgan}-{graph} v1.0"

    @classmethod
    def from_path(cls, path: Path) -> "GraphHybridModel":
        raw = joblib.load(Path(path))
        model = cls(raw)
        log.info("Model ready: %s (%s, %d reference molecules)",
                 model.model_version, raw.get("learner_name"), len(model._reference_fps))
        return model

    # ---------- features ----------

    def _standardise(self, mol: Chem.Mol) -> Chem.Mol:
        mol = rdMolStandardize.Cleanup(mol)
        mol = self._largest_fragment.choose(mol)
        mol = self._uncharger.uncharge(mol)
        mol = self._tautomer.Canonicalize(mol)
        Chem.SanitizeMol(mol)
        return mol

    def _atom_features(self, atom: Chem.Atom) -> np.ndarray:
        parts = [
            _onehot(atom.GetAtomicNum(), self._atom_numbers),
            _onehot(min(atom.GetDegree(), 5), list(range(6))),
            _onehot(atom.GetFormalCharge(), self._charges),
            _onehot(str(atom.GetHybridization()), self._hybridisations),
            np.asarray([atom.GetIsAromatic()], dtype=np.float32),
            _onehot(min(int(atom.GetTotalNumHs(includeNeighbors=True)), 5), list(range(6))),
            np.asarray([atom.IsInRing()], dtype=np.float32),
            _onehot(str(atom.GetChiralTag()), self._chiral_tags),
        ]
        return np.concatenate(parts)

    def _graph(self, mol: Chem.Mol) -> tuple[np.ndarray, np.ndarray]:
        """Atom feature matrix and the GIN adjacency (bond orders plus a 1.1 self-loop)."""
        x = np.asarray([self._atom_features(a) for a in mol.GetAtoms()], dtype=np.float32)
        n = len(x)
        adjacency = np.zeros((n, n), dtype=np.float32)
        for bond in mol.GetBonds():
            i, j = bond.GetBeginAtomIdx(), bond.GetEndAtomIdx()
            adjacency[i, j] = adjacency[j, i] = float(bond.GetBondTypeAsDouble())
        return x, adjacency + self._eps * np.eye(n, dtype=np.float32)

    def _graph_score(self, mol: Chem.Mol) -> float:
        """One forward pass. A molecule with no atoms cannot be scored by the graph side."""
        x, adjacency = self._graph(mol)
        if len(x) == 0:
            raise ValueError("This structure has no atoms to build a graph from.")
        if x.shape[1] != self._input_dim:
            raise ValueError(f"Atom features are {x.shape[1]}-dimensional but the network "
                             f"expects {self._input_dim}.")
        h = x
        for w, b in zip(self._gW, self._gb):
            h = np.maximum(adjacency @ h @ w + b, 0.0)
        pooled = h.mean(axis=0)
        logit = float((pooled @ self._gwo + self._gbo).ravel()[0])
        return float(1.0 / (1.0 + np.exp(-np.clip(logit, -30.0, 30.0))))

    # ---------- scoring ----------

    def components(self, mol: Chem.Mol) -> dict:
        prepared = self._standardise(mol)
        fingerprint = self._fpgen.GetFingerprintAsNumPy(prepared).astype(np.float32)
        morgan = float(self._morgan.predict_proba(fingerprint.reshape(1, -1))[0, 1])
        graph = self._graph_score(prepared)
        similarities = np.asarray(
            DataStructs.BulkTanimotoSimilarity(self._fpgen.GetFingerprint(prepared),
                                               self._reference_fps),
            dtype=float,
        )
        return {
            "morgan": morgan,
            "graph": graph,
            "nearest_similarity": float(similarities.max()) if similarities.size else None,
        }

    def predict(self, mol: Chem.Mol):
        from app.domain.inference.service import InferenceResult  # circular at module level

        parts = self.components(mol)
        score = float(self.weights["morgan"] * parts["morgan"] + self.weights["graph"] * parts["graph"])
        nearest = parts["nearest_similarity"]
        return InferenceResult(
            label="active" if score >= self.threshold else "inactive",
            score=score,
            # How far the fingerprint model and the graph model disagree.
            score_std=float(np.std([parts["morgan"], parts["graph"]])),
            confidence=score,
            calibrated=False,
            threshold=self.threshold,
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
            "A fifth of this score comes from a graph network that reads the whole molecule at "
            "once, so switching one fingerprint bit off would not account for it. Fragment "
            "explanations are available on the Extra Trees model."
        )

    def info(self) -> dict:
        metrics = self.artifact.get("test_metrics") or {}
        return {
            "model_version": self.model_version,
            "target": self.target,
            "is_stub": False,
            # The fields ModelInfo requires of every model. The blend is two learners,
            # it carries no conformal predictor and no pIC50 regressor, and the
            # applicability bands are the ones _reliability() uses above.
            "ensemble_size": 2,
            "conformal_significance": None,
            "applicability_min_similarity": MEDIUM_SIMILARITY,
            "applicability_high_similarity": HIGH_SIMILARITY,
            "featurizer": {
                "radius": self.artifact.get("morgan_radius"),
                "n_bits": self.artifact.get("morgan_n_bits"),
                "include_chirality": self.artifact.get("include_chirality"),
            },
            "predicts_pic50": False,
            "learner": self.artifact.get("learner_name"),
            "blend": self.artifact.get("deployment_choice") or self.artifact.get("score_interpretation"),
            "weights": dict(self.weights),
            "threshold": self.threshold,
            "calibrated_scores": False,
            "conformal": None,
            "min_similarity": MEDIUM_SIMILARITY,
            "high_similarity": HIGH_SIMILARITY,
            "reference_molecules": len(self._reference_fps),
            "selected_on": self.artifact.get("selected_validation_model"),
            "label_rule": self.artifact.get("label_rule"),
            "rdkit_version": self.artifact.get("rdkit_version"),
            "graph_network": {
                "layers": len(self._gW),
                "hidden": int(self._gW[-1].shape[1]),
                "atom_features": self._input_dim,
                "self_loop_eps": self._eps,
            },
            "metrics": {
                "note": "Ranking scores, not calibrated probabilities. Figures below are the "
                        "held-out scaffold test set for this exact configuration.",
                **{k: metrics[k] for k in ("MCC", "accuracy", "ROC_AUC", "balanced_accuracy")
                   if k in metrics},
            },
        }
