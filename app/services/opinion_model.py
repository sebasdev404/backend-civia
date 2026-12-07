from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.core.config import settings
from app.models.operations import SystemSetting


KEY = 'opinion_analysis_model'
MODELS = {
    'gpt-6-luna': ('GPT-6 Luna', 'Menor costo para grandes volúmenes.'),
    'gpt-6.2-sol': ('GPT-6.2 Sol', 'Equilibrio entre capacidad y costo.'),
    'gpt-6.2-astra': ('GPT-6.2 Astra', 'Mayor capacidad de razonamiento y mayor costo.'),
}


def opinion_model_options(active=None):
    models = {**MODELS}
    default = settings.OPINION_ANALYSIS_MODEL
    models.setdefault(default, (default, 'Modelo configurado en el servidor.'))
    if active:
        models.setdefault(active, (active, 'Modelo guardado para Opinión Johan.'))
    return [{'id': key, 'label': label, 'description': detail} for key, (label, detail) in models.items()]


def get_opinion_model(db):
    saved = db.scalar(select(SystemSetting.value).where(SystemSetting.key == KEY))
    if isinstance(saved, dict) and isinstance(model := saved.get('model'), str):
        return model
    return settings.OPINION_ANALYSIS_MODEL


def set_opinion_model(db, model, actor_id):
    insert = sqlite_insert if db.get_bind().dialect.name == 'sqlite' else pg_insert
    values = {'value': {'model': model}, 'updated_by': actor_id, 'updated_at': datetime.now(timezone.utc)}
    db.execute(insert(SystemSetting).values(key=KEY, **values).on_conflict_do_update(
        index_elements=[SystemSetting.key], set_=values,
    ))
