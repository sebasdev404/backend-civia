"""Inclusive calendar periods in Colombia; unknown dates are never invented."""
import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from fastapi import HTTPException, Query

LOCAL = ZoneInfo('America/Bogota')
MONTHS = {'ene':1,'jan':1,'feb':2,'mar':3,'abr':4,'apr':4,'may':5,'jun':6,'jul':7,'ago':8,'aug':8,'sep':9,'set':9,'oct':10,'nov':11,'dic':12,'dec':12}


def local_date(value):
    if isinstance(value, datetime):
        return value.astimezone(LOCAL).date() if value.tzinfo else value.date()
    if isinstance(value, date): return value
    raw = str(value or '').strip()
    try:
        stamp = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        return local_date(stamp)
    except ValueError: pass
    match = re.search(r'(?<!\d)(\d{1,2})\s+([a-zA-Záéíóú]+)\s+(\d{4})(?!\d)', raw)
    if match and (month := MONTHS.get(match[2][:3].casefold())):
        try: return date(int(match[3]), month, int(match[1]))
        except ValueError: pass
    return None


@dataclass(frozen=True)
class Period:
    date_from: date | str | None = None
    date_to: date | str | None = None

    def __post_init__(self):
        for name in ('date_from', 'date_to'):
            value = getattr(self, name)
            if isinstance(value, str): object.__setattr__(self, name, date.fromisoformat(value))
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError('La fecha inicial debe ser anterior o igual a la final')

    @property
    def active(self): return bool(self.date_from or self.date_to)

    def contains(self, value):
        if not self.active: return True
        day = local_date(value)
        return bool(day and (not self.date_from or day >= self.date_from) and (not self.date_to or day <= self.date_to))

    def data(self):
        return {'date_from': str(self.date_from) if self.date_from else None,
                'date_to': str(self.date_to) if self.date_to else None, 'timezone': 'America/Bogota'}


def get_period(date_from: date | None = Query(None), date_to: date | None = Query(None)):
    try: return Period(date_from, date_to)
    except ValueError as exc: raise HTTPException(422, str(exc)) from exc


def month_period(value):
    if not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', value): raise ValueError('Mes inválido; usa AAAA-MM')
    year, month = map(int, value.split('-'))
    return Period(date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1]))


def comparison_period(unit, value):
    if unit == 'month': return month_period(value)
    if unit == 'day':
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value): raise ValueError('Día inválido; usa AAAA-MM-DD')
        day = date.fromisoformat(value)
        return Period(day, day)
    if unit == 'week':
        if not re.fullmatch(r'\d{4}-W\d{2}', value): raise ValueError('Semana inválida; usa AAAA-WSS')
        year, week = value.split('-W')
        start = date.fromisocalendar(int(year), int(week), 1)
        return Period(start, start + timedelta(days=6))
    raise ValueError('Selecciona comparación por mes, semana o día')


def comment_bucket(row):
    if row.get('status') == 'not_applicable':
        return row['content_kind']
    if row.get('needs_review', True):
        return 'review'
    return row.get('stance') or 'neutral'


def timeline(rows, granularity='day', *, include_emotions=False, include_stances=True):
    groups = {}
    for row in rows:
        day = local_date(row.get('time'))
        if not day: continue
        key = day - timedelta(days=day.weekday()) if granularity == 'week' else day
        bucket = groups.setdefault(str(key), {'date': str(key), 'comments': 0, 'support': 0, 'criticism': 0, 'mixed': 0, 'neutral': 0, 'review': 0, 'topics': {}})
        bucket['comments'] += 1
        if include_emotions:
            emotion = row['emotion'] if row['status'] == 'analyzed' else 'Sin análisis emocional'
            emotions = bucket.setdefault('emotions', {})
            emotions[emotion] = emotions.get(emotion, 0) + 1
        stance = comment_bucket(row) if include_stances else None
        if stance:
            bucket[stance] = bucket.get(stance, 0) + 1
        if stance not in ('review', 'emoji_only', 'symbols_only'):
            topic = row.get('topic') or 'Sin clasificar'
            bucket['topics'][topic] = bucket['topics'].get(topic, 0) + 1
    return [groups[key] for key in sorted(groups)]
