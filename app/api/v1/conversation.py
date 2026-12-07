from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session
from app.api.v1.auth import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.models.conversation import PostContext
from app.services.conversation import analyze_pending, context_for, facebook_posts, overview
from app.services.meta_sync_jobs import latest_job
from app.services.meta_sync_jobs import OPINION_SCOPE, job_data, start_opinion_analysis
from app.services.opinion_model import get_opinion_model
from app.models.publication import MetaSyncJob
from app.models.meta_post import MetaPost
from sqlalchemy import or_, desc
from datetime import date
from typing import Literal
from app.services.periods import comment_bucket, get_period, Period, month_period, timeline, local_date

router = APIRouter(prefix="/conversation", tags=["Conversación Facebook"], dependencies=[Depends(get_current_user)])


class ContextInput(BaseModel):
    summary: str = Field(default="", max_length=6000)
    transcript: str = Field(default="", max_length=24000)

    @model_validator(mode="after")
    def non_empty(self):
        self.summary, self.transcript = self.summary.strip(), self.transcript.strip()
        if not self.summary and not self.transcript:
            raise ValueError("Escribe un resumen o una transcripción de la publicación")
        return self


class AnalysisInput(BaseModel):
    month: str | None = Field(default=None, pattern=r'^(all|[0-9]{4}-(0[1-9]|1[0-2]))$')
    post_id: str | None = Field(default=None, min_length=1, max_length=150)
    include_review: bool = True
    recheck_neutral: bool = False
    date_from: date | None = None
    date_to: date | None = None

    @model_validator(mode='after')
    def valid_period(self):
        Period(self.date_from, self.date_to)
        return self


def get_post(db, post_id):
    posts = facebook_posts(db, post_id=post_id)
    if not posts:
        raise HTTPException(404, "Publicación de Facebook no encontrada")
    return posts[0]


@router.get('/posts')
def post_options(month: str | None = None, db: Session = Depends(get_db), period=Depends(get_period)):
    # The selector must not rebuild every captured comment and analysis.
    query = db.query(MetaPost.id, MetaPost.title).filter(or_(MetaPost.source.ilike('%Facebook%'),
                    MetaPost.source.is_(None) & ~MetaPost.id.like('IG_%')))
    if month and month != 'all' and not period.active:
        query = query.filter(MetaPost.month_key == month)
    if period.active:
        from app.services.conversation import captured_comments
        ids = [p.id for p in facebook_posts(db) if any(period.contains(c.get('created_time') or c.get('time')) for c in captured_comments(p))]
        query = query.filter(MetaPost.id.in_(ids))
    return [{'id': row.id, 'title': row.title} for row in query.order_by(desc(MetaPost.created_time), desc(MetaPost.id))]


@router.get('/months')
def comment_months(db: Session = Depends(get_db)):
    from collections import Counter
    from app.services.conversation import captured_comments
    names = ('enero','febrero','marzo','abril','mayo','junio','julio','agosto','septiembre','octubre','noviembre','diciembre')
    counts = Counter(str(day)[:7] for post in facebook_posts(db) for comment in captured_comments(post)
                     if (day := local_date(comment.get('created_time') or comment.get('time'))))
    return [{'key': key, 'label': f'{names[int(key[5:])-1]} de {key[:4]}', 'comments': counts[key]} for key in sorted(counts, reverse=True)]


@router.get("")
def get_overview(month: str | None = None, post_id: str | None = None,
                 stance: Literal['support', 'criticism', 'mixed', 'neutral', 'unclear', 'review', 'pending', 'uncertain',
                                 'implicit_stance', 'emoji_only', 'symbols_only', 'text_with_emoji', 'undated'] | None = None,
                 audience: Literal['public', 'page'] | None = None,
                 topic: str | None = None, narrative: str | None = None, classified_only: bool = False,
                 search: str | None = Query(None, max_length=200), offset: int = Query(0, ge=0),
                 limit: int = Query(30, ge=1, le=100), db: Session = Depends(get_db), period=Depends(get_period)):
    data = overview(db, month=month, post_id=post_id, stance=stance, topic=topic,
                    narrative=narrative, classified_only=classified_only, search=search, offset=offset, limit=limit,
                    period=period, audience=audience)
    job = latest_job(db, "analysis") if settings.AUTO_ANALYZE_ENABLED else None
    return {**data, "automatic_analysis": settings.AUTO_ANALYZE_ENABLED,
            "analysis_status": job.status if job else "idle",
            "analysis_model": get_opinion_model(db),
            "analysis_job": job_data(latest_job(db, OPINION_SCOPE))}


@router.post('/analysis-jobs', status_code=202)
def start_analysis(payload: AnalysisInput, db: Session = Depends(get_db), user=Depends(get_current_user)):
    if post_id := payload.post_id:
        get_post(db, post_id)
    return start_opinion_analysis(db, month=payload.month, post_id=payload.post_id,
                                  include_review=payload.include_review, recheck_neutral=payload.recheck_neutral, actor=user,
                                  date_from=str(payload.date_from) if payload.date_from else None,
                                  date_to=str(payload.date_to) if payload.date_to else None)


@router.get('/comparison')
def compare_periods(months: str | None = Query(None, max_length=200),
    periods: str | None = Query(None, max_length=1000), unit: Literal['month','week','day'] = 'month',
    post_id: str | None = None, db: Session = Depends(get_db)):
    from app.services.conversation import build_rows
    from app.services.periods import comparison_period
    if months is not None and (periods is not None or unit != 'month'):
        raise HTTPException(422, 'Usa periods para comparar días o semanas; no combines months y periods')
    keys = {key.strip() for key in (periods or months or '').split(',') if key.strip()}
    minimum, maximum = (2, 12) if months is not None else (1, 60)
    if not minimum <= len(keys) <= maximum:
        raise HTTPException(422, f'Selecciona entre {minimum} y {maximum} períodos diferentes del mismo tipo')
    try: selections = sorted([(key, comparison_period(unit, key)) for key in keys], key=lambda row: row[1].date_from)
    except (ValueError, OverflowError) as exc: raise HTTPException(422, 'Período inválido: ' + str(exc)) from exc
    rows, _ = build_rows(db, facebook_posts(db, post_id=post_id))
    dated = [(r, local_date(r['time'])) for r in rows]
    result = []
    for key, period in selections:
        selected = [r for r, day in dated if day is not None and period.contains(day)]
        counts = dict.fromkeys(('support', 'criticism', 'mixed', 'neutral', 'review', 'emoji_only', 'symbols_only'), 0)
        for row in selected:
            bucket = comment_bucket(row)
            if bucket in counts:
                counts[bucket] += 1
        result.append({'key': key, 'label': key, **period.data(), **({'month': key} if unit == 'month' else {}),
                       'comments': len(selected), **counts})
    return {'unit': unit, 'periods': result, **({'months': result} if unit == 'month' else {}),
        'unknown_dates': sum(day is None for _, day in dated), 'basis': 'Fecha del comentario, America/Bogota; semanas ISO de lunes a domingo'}


@router.get('/reactions')
def reaction_overview(db: Session = Depends(get_db), period=Depends(get_period), post_id: str | None = None,
    offset: int = Query(0, ge=0), limit: int = Query(6, ge=1, le=20)):
    from app.services.reaction_opinion import overview
    return overview(db, period, post_id, offset, limit)


class ReactionReviewInput(BaseModel):
    mapping: dict[str, str]
    reason: str = Field(min_length=15, max_length=2000)
    expected_revision: str = Field(default='', max_length=64)

    @model_validator(mode='after')
    def valid_mapping(self):
        from app.services.reaction_opinion import TYPES
        if not self.mapping or set(self.mapping) - set(TYPES) or set(self.mapping.values()) - {'support','criticism','undetermined'}:
            raise ValueError('Selecciona tipos de reacción e interpretaciones válidas')
        self.reason = self.reason.strip()
        if len(self.reason) < 15: raise ValueError('Explica la interpretación usando el contexto de la publicación')
        return self


@router.put('/posts/{post_id}/reactions/review')
def review_reactions(post_id: str, payload: ReactionReviewInput, db: Session = Depends(get_db), user=Depends(get_current_user)):
    import json
    from datetime import datetime, timezone
    from sqlalchemy.exc import IntegrityError
    from app.models.conversation import ReactionInterpretation
    from app.services.reaction_opinion import review_data
    from app.services.audit import record
    if user.role not in ('ADMIN','SECRETARIO'): raise HTTPException(403, 'La revisión requiere Administrador o Secretaría')
    get_post(db, post_id)
    row = db.query(ReactionInterpretation).filter_by(post_id=post_id).with_for_update().first()
    before = review_data(row)
    if payload.expected_revision != before['revision']: raise HTTPException(409, 'La interpretación cambió; actualiza la vista antes de guardar')
    if row is None:
        row = ReactionInterpretation(post_id=post_id); db.add(row)
    row.mapping_json = json.dumps(payload.mapping); row.reason = payload.reason; row.reviewed_by = str(user.id); row.updated_at = datetime.now(timezone.utc)
    record(db, user, 'reaction_interpretation_reviewed', post_id, previous=before['mapping'], mapping=payload.mapping, reason=payload.reason)
    try: db.commit()
    except IntegrityError as exc:
        db.rollback(); raise HTTPException(409, 'Otro usuario guardó la interpretación; actualiza la vista') from exc
    return review_data(row)


@router.get('/analysis-jobs/latest')
def read_analysis_job(db: Session = Depends(get_db)):
    return job_data(latest_job(db, OPINION_SCOPE))


@router.post('/analysis-jobs/{job_id}/resume', status_code=202)
def resume_analysis(job_id: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return start_opinion_analysis(db, actor=user, resume_id=job_id)


@router.post('/analysis-jobs/{job_id}/cancel', status_code=202)
def cancel_analysis(job_id: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    from app.services.audit import record
    job = db.query(MetaSyncJob).filter_by(id=job_id, scope=OPINION_SCOPE).populate_existing().with_for_update().first()
    if job is None:
        raise HTTPException(404, 'Trabajo de análisis no encontrado.')
    if job.active_key:
        job.status = 'cancelling'
        record(db, user, 'opinion_analysis_stop_requested', job.id)
        db.commit()
    return job_data(job)


@router.get("/posts/{post_id}/context")
def read_context(post_id: str, db: Session = Depends(get_db)):
    return context_for(get_post(db, post_id), db.get(PostContext, post_id))


@router.put("/posts/{post_id}/context")
def save_context(post_id: str, payload: ContextInput, db: Session = Depends(get_db), user=Depends(get_current_user)):
    post = get_post(db, post_id)
    saved = db.get(PostContext, post_id)
    if saved is None:
        saved = PostContext(post_id=post_id)
        db.add(saved)
    saved.summary, saved.transcript, saved.updated_by = payload.summary, payload.transcript, str(user.id)
    db.commit()
    return context_for(post, saved)


@router.post("/analyze")
def analyze(post_id: str | None = None, month: str | None = None,
            limit: int = Query(20, ge=1, le=50), db: Session = Depends(get_db), period=Depends(get_period)):
    if post_id:
        get_post(db, post_id)
    return analyze_pending(db, post_id=post_id, month=month, limit=limit, date_from=period.date_from, date_to=period.date_to)
