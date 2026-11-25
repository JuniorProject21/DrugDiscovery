from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.deps import get_container, get_current_user, get_prediction_service
from app.api.schemas import (
    BatchRequest,
    BatchResponse,
    BatchRow,
    ExplanationResponse,
    FragmentOut,
    PredictResponse,
    SimilarHit,
    SimilarRequest,
    SmilesRequest,
    SubmissionOut,
    SubmissionPage,
    SubmissionPatch,
)
from app.data.models import User
from app.domain.chemistry import InvalidSmilesError
from app.domain.inference.service import ExplanationUnavailableError, ModelUnavailableError
from app.services.predictions import PredictionService, SubmissionNotFound

router = APIRouter(prefix="/predictions", tags=["predictions"])


def _target(container=Depends(get_container)) -> str:
    return container.settings.target_name


def _limit(limiter, user: User) -> None:
    """Caps how much model work one account can ask for (Table 6-5, denial of service).

    Keyed by account rather than by address: every one of these routes needs a token, so the
    account is the thing worth limiting, and it cannot be changed by reconnecting.
    """
    key = str(user.id)
    if not limiter.allow(key):
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "That is a lot of predictions in a short time. Please wait a moment and try again.",
            headers={"Retry-After": str(limiter.retry_after(key))},
        )


@router.post("", response_model=PredictResponse, status_code=status.HTTP_201_CREATED)
def create_prediction(body: SmilesRequest, user: User = Depends(get_current_user),
                      service: PredictionService = Depends(get_prediction_service), target: str = Depends(_target),
                      container=Depends(get_container)):
    _limit(container.prediction_limits.predict_per_user, user)
    try:
        submission, cached = service.predict(user, body.smiles)
    except InvalidSmilesError as exc:
        raise HTTPException(422, str(exc))
    except ModelUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))
    return PredictResponse.of(submission, target, cached=cached)


@router.get("", response_model=SubmissionPage)
def list_predictions(limit: int = Query(500, ge=1, le=1000), offset: int = Query(0, ge=0),
                     user: User = Depends(get_current_user),
                     service: PredictionService = Depends(get_prediction_service), target: str = Depends(_target)):
    items, total = service.history(user, limit=limit, offset=offset)
    return SubmissionPage(items=[SubmissionOut.of(s, target) for s in items], total=total, limit=limit, offset=offset)


@router.post("/similar", response_model=list[SimilarHit])
def similar_predictions(body: SimilarRequest, user: User = Depends(get_current_user),
                        service: PredictionService = Depends(get_prediction_service), target: str = Depends(_target)):
    """The signed-in user's earlier submissions that are structurally similar to this SMILES."""
    try:
        hits = service.find_similar(user, body.smiles, min_similarity=body.min_similarity, limit=body.limit)
    except InvalidSmilesError as exc:
        raise HTTPException(422, str(exc))
    return [SimilarHit(similarity=sim, submission=SubmissionOut.of(s, target)) for s, sim in hits]


@router.post("/batch", response_model=BatchResponse)
def predict_batch(body: BatchRequest, user: User = Depends(get_current_user),
                  service: PredictionService = Depends(get_prediction_service), target: str = Depends(_target),
                  container=Depends(get_container)):
    """Screen a whole uploaded file of SMILES at once (progress report section 6.6 did this by hand).

    Rows that cannot be read come back with the reason rather than failing the request, so the app
    can show exactly which lines of the file need fixing.
    """
    _limit(container.prediction_limits.batch_per_user, user)
    try:
        rows = body.rows()
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    try:
        outcomes = service.predict_batch(user, rows, save=body.save)
    except ModelUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))
    return BatchResponse(
        rows=[BatchRow.of(o, target) for o in outcomes],
        total=len(outcomes),
        succeeded=sum(o.ok for o in outcomes),
        failed=sum(not o.ok for o in outcomes),
        saved=body.save,
    )


@router.post("/explain", response_model=ExplanationResponse)
def explain_prediction(body: SmilesRequest, container=Depends(get_container),
                       user: User = Depends(get_current_user)):
    """Which fragments of this compound pushed its score, and by how much."""
    _limit(container.prediction_limits.explain_per_user, user)
    try:
        prepared = container.chemistry.prepare(body.smiles)
        model_version, explanation = container.inference.explain(prepared.canonical_smiles)
    except InvalidSmilesError as exc:
        raise HTTPException(422, str(exc))
    except ExplanationUnavailableError as exc:
        raise HTTPException(status.HTTP_501_NOT_IMPLEMENTED, str(exc))
    except ModelUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))
    return ExplanationResponse(
        canonical_smiles=explanation.canonical_smiles, score=explanation.score,
        threshold=explanation.threshold, label=explanation.label, model_version=model_version,
        fragments=[FragmentOut(fragment=f.fragment, weight=f.weight, radius=f.radius,
                               atoms=list(f.atoms), occurrences=f.occurrences)
                   for f in explanation.fragments],
    )


@router.get("/{submission_id}", response_model=SubmissionOut)
def get_prediction(submission_id: int, user: User = Depends(get_current_user),
                   service: PredictionService = Depends(get_prediction_service), target: str = Depends(_target)):
    try:
        return SubmissionOut.of(service.get(user, submission_id), target)
    except SubmissionNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Prediction not found.")


@router.patch("/{submission_id}", response_model=SubmissionOut)
def update_prediction(submission_id: int, body: SubmissionPatch, user: User = Depends(get_current_user),
                      service: PredictionService = Depends(get_prediction_service), target: str = Depends(_target)):
    try:
        return SubmissionOut.of(service.update(user, submission_id, is_saved=body.is_saved, name=body.name), target)
    except SubmissionNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Prediction not found.")


@router.delete("/{submission_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
def delete_prediction(submission_id: int, user: User = Depends(get_current_user),
                      service: PredictionService = Depends(get_prediction_service)):
    try:
        service.delete(user, submission_id)
    except SubmissionNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Prediction not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
