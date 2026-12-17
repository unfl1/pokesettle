from fastapi import APIRouter, Request, Response

from backend.app.api import schemas
from backend.app.api.dependencies import CatalogDep, SettingsDep, StoreDep, VectorDep
from backend.app.api.responses import ok

router = APIRouter(tags=["system"])


@router.get(
    "/status",
    status_code=200,
    response_model=schemas.Envelope[schemas.StatusData],
    response_model_exclude_unset=True,
)
def status(request: Request, *, settings: SettingsDep, catalog: CatalogDep, vectors: VectorDep, store: StoreDep):
    missing = []
    if not settings.model_configured:
        missing.append("MODEL_KEY_MISSING")
    if not vectors.meta.count():
        missing.append("INDEX_NOT_READY")
    if not settings.job_worker_embedded:
        with store.connect() as db:
            worker = db.execute("""SELECT 1 FROM job_workers WHERE NOT draining
                AND heartbeat_at>clock_timestamp()-interval '20 seconds' LIMIT 1""").fetchone()
        if not worker:
            missing.append("WORKER_NOT_READY")
    return ok(
        request,
        {
            "ready": not missing,
            "model_configured": settings.model_configured,
            "metadata_count": vectors.meta.count(),
            "species_count": len({p.species_id for p in catalog.items.values()}),
            "alternate_variety_count": sum(not p.is_default for p in catalog.items.values()),
            "document_chunk_count": vectors.docs.count(),
            "retrieval": vectors.retrieval_settings,
            "missing": missing,
            "regulation_verification_status": "verified" if catalog.regulations else "unknown",
        },
        warnings=[] if catalog.regulations else ["Champions 참가 적격성을 확인할 규칙 자료가 없습니다."],
    )


@router.post(
    "/session",
    status_code=200,
    response_model=schemas.Envelope[schemas.SessionData],
    response_model_exclude_unset=True,
)
def create_session(request: Request, response: Response, *, store: StoreDep):
    current = request.cookies.get("pokecoach_session")
    session_id = current if store.session_valid(current) else store.new_session()
    response.set_cookie(
        "pokecoach_session",
        session_id,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        max_age=604800,
    )
    return ok(request, {"active": True})


@router.get(
    "/regulations",
    status_code=200,
    response_model=schemas.Envelope[schemas.RegulationsData],
    response_model_exclude_unset=True,
)
def regulation_list(request: Request, *, catalog: CatalogDep):
    return ok(request, {"items": list(catalog.regulations.values())})
