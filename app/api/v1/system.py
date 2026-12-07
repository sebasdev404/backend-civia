import time
from datetime import datetime,timezone
from fastapi import APIRouter,Depends,Query,HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text,func
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.config import settings
from app.core.authentication import get_current_user
from app.models.case import Case
from app.models.user import User
from app.models.operations import AuditEvent,WebhookEvent
from app.services.email_service import smtp_is_configured
from app.services.audit import record
from app.services.opinion_model import get_opinion_model, opinion_model_options, set_opinion_model

router=APIRouter(prefix='/system',tags=['Diagnóstico y auditoría'])
_started=time.monotonic()


class OpinionModelInput(BaseModel):
    model: str = Field(min_length=1, max_length=160)


@router.get('/opinion-model')
def opinion_model(db: Session = Depends(get_db)):
    model = get_opinion_model(db)
    return {'model': model, 'options': opinion_model_options(model),
            'provider_configured': bool(settings.OPENAI_API_KEY)}


@router.put('/opinion-model')
def update_opinion_model(payload: OpinionModelInput, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    options = opinion_model_options()
    if payload.model not in {option['id'] for option in options}:
        raise HTTPException(422, 'Selecciona un modelo de la lista disponible.')
    set_opinion_model(db, payload.model, actor.id)
    record(db, actor, 'opinion_model_updated', model=payload.model)
    db.commit()
    return {'model': payload.model, 'options': options, 'provider_configured': bool(settings.OPENAI_API_KEY)}


@router.get('/diagnostics')
def diagnostics(db:Session=Depends(get_db)):
    started=time.perf_counter()
    try:
        db.execute(text('SELECT 1'))
        latency = round((time.perf_counter() - started) * 1000, 2)
        model = get_opinion_model(db)
        cases=db.query(Case).count();users=db.query(User).count()
        postgres={'state':'operational','status':'Operativo','latency_ms':latency,'cases_count':cases,'users_count':users,'detail':'La base respondió y se consultaron sus registros.'}
    except Exception:
        db.rollback()
        model = None
        postgres={'state':'unavailable','status':'No disponible','latency_ms':None,'cases_count':None,'users_count':None,'detail':'La consulta a la base no pudo completarse.'}
    return {'timestamp':datetime.now(timezone.utc).isoformat(),
        'postgres':postgres,
        'backend':{'state':'operational','status':'Operativo','version':settings.VERSION,'uptime_seconds':round(time.monotonic()-_started),'detail':'La API respondió a la consulta.'},
        'meta':{**integration_status(bool(settings.META_PAGE_ACCESS_TOKEN)), 'page_id':settings.META_PAGE_ID,'detail':'Captura de publicaciones y comentarios.'},
        'ai':{**integration_status(bool(settings.OPENAI_API_KEY)), 'model':model,'detail':'Clasificación de comentarios de Opinión Johan.'},
        'smtp':{**integration_status(smtp_is_configured()), 'detail':'Envío de correos de bienvenida y recuperación de acceso.'}}


def integration_status(configured):
    return {'state': 'configured', 'status': 'Configurada · por verificar'} if configured else {
        'state': 'not_configured', 'status': 'Sin configurar',
    }


@router.get('/audit')
def audit(limit:int=Query(25,ge=1,le=100),offset:int=Query(0,ge=0),db:Session=Depends(get_db)):
    query=db.query(AuditEvent)
    return {'total':query.count(),'items':[{key:getattr(row,key) for key in ('id','actor_id','actor_name','action','target_id','details','created_at')} for row in query.order_by(AuditEvent.created_at.desc(),AuditEvent.id.desc()).offset(offset).limit(limit)]}


@router.get('/webhooks')
def webhooks(limit:int=Query(25,ge=1,le=100),offset:int=Query(0,ge=0),db:Session=Depends(get_db)):
    return {'counts':dict(db.query(WebhookEvent.status,func.count(WebhookEvent.id)).group_by(WebhookEvent.status).all()),'items':[{key:getattr(row,key) for key in ('id','status','attempts','error','received_at','processed_at')} for row in db.query(WebhookEvent).order_by(WebhookEvent.received_at.desc()).offset(offset).limit(limit)]}


@router.post('/webhooks/{event_id}/retry')
def retry_webhook(event_id:str,db:Session=Depends(get_db),actor=Depends(get_current_user)):
    event=db.query(WebhookEvent).filter_by(id=event_id).with_for_update().first()
    if not event:raise HTTPException(404,'Evento no encontrado.')
    if event.status in ('processed','queued'):raise HTTPException(409,'El evento ya está procesado o pendiente.')
    event.status='queued';event.attempts=0;event.error=None
    record(db,actor,'webhook_retried',event.id)
    db.commit()
    return {'status':'queued'}
