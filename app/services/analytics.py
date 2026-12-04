"""Read-only counts of stored evidence. No seed values, scoring or external calls."""
import json
import re
from collections import Counter
from datetime import datetime, timezone
from sqlalchemy import func, select, union_all
from app.models.case import Case
from app.models.case_consolidation import CaseConsolidation
from app.models.case_correction import CaseCorrection
from app.models.case_provenance import CaseProvenanceReview
from app.models.incident import Incident
from app.models.meta_post import MetaPost
from app.models.conversation import CommentAnalysis, PostContext
from app.services.case_reads import filtered_cases, has_active_consolidation
from app.services.conversation import build_rows
from app.services.map_evidence import audit_incidents


def channel(source):
    name = (source or '').strip()
    if 'facebook' in name.casefold():
        return 'Facebook'
    if 'instagram' in name.casefold():
        return 'Instagram'
    return name or 'Sin fuente registrada'


def grouped(query, column):
    return {str(key or 'Sin clasificar'): count for key, count in query.with_entities(column, func.count(Case.id)).group_by(column)}


def case_counts(db, period=None):
    from app.services.periods import Period, local_date
    period = period or Period()
    query = filtered_cases(db)
    date_records = db.query(Case.id, Case.date_time).all()
    ids = [key for key, stamp in date_records if period.contains(stamp)] if period.active else None
    if ids is not None: query = query.filter(Case.id.in_(ids))
    statuses = grouped(query, Case.status)
    sources = Counter()
    for name, count in grouped(query, Case.source).items():
        sources[channel(name)] += count
    opened = query.filter(Case.status.in_(['Pendiente', 'Nuevo', 'En Gestión']))
    return {
        'stored': len(ids) if ids is not None else db.query(Case).count(), 'total': sum(statuses.values()),
        'unknown_dates': sum(local_date(stamp) is None for _, stamp in date_records),
        'duplicates_excluded': db.query(CaseConsolidation).filter(CaseConsolidation.undone_at.is_(None), CaseConsolidation.duplicate_case_id.in_(ids)).count() if ids is not None else db.query(CaseConsolidation).filter(CaseConsolidation.undone_at.is_(None)).count(),
        'open': opened.count(), 'pending': statuses.get('Pendiente', 0) + statuses.get('Nuevo', 0),
        'in_progress': statuses.get('En Gestión', 0), 'resolved': statuses.get('Resuelto', 0),
        'no_request': statuses.get('No requiere gestión', 0),
        'critical_open': opened.filter(Case.priority.in_(['Alta', 'Crítica'])).count(),
        'priority_open': opened.filter(Case.priority_action.is_(True)).count(),
        'source_needs_review': query.filter(~has_active_consolidation(), Case.id.in_(
            db.query(CaseProvenanceReview.case_id).filter_by(status='needs_review'))).count(),
        'statuses': statuses, 'priorities': grouped(query, Case.priority),
        'categories': grouped(query, Case.category), 'emotions': grouped(query, Case.sentiment),
        'channels': dict(sources), 'departments': grouped(query, Case.assigned_department),
    }


def captured_metrics(posts, period=None):
    from app.services.periods import Period
    period = period or Period()
    publication_count = 0
    sources, terms = {}, Counter()
    missing, unreadable = 0, 0
    stop = set('estos estas todos todas donde sobre entre hasta desde porque mucho muchos tienen hacer hacen puede pueden cuando estan tiene haber habia señor alcalde johan steed neiva para pero como que del las los una unos unas esto esta este con por mas muy solo eso sin hay'.split())
    for post in posts:
        name = channel(post.source)
        row = sources.setdefault(name, {'source': name, 'posts': 0, 'captured_comments': 0,
            'reported_comments': 0, 'reported_unknown_posts': 0})
        publication_in_period = not period.active or period.contains(getattr(post, 'created_time', None) or getattr(post, 'published_at', None))
        if publication_in_period:
            row['posts'] += 1
            publication_count += 1
        if not publication_in_period:
            pass
        elif post.total_comments is None or post.total_comments < 0:
            row['reported_unknown_posts'] += 1
        else:
            row['reported_comments'] += post.total_comments
        if post.raw_comments_json is None or not post.raw_comments_json.strip():
            missing += int(publication_in_period)
            continue
        try:
            raw = json.loads(post.raw_comments_json)
            if not isinstance(raw, list):
                raise ValueError('Capture is not a list')
        except (ValueError, TypeError):
            unreadable += int(publication_in_period)
            continue
        unique = {str(c['id']): c for c in raw if isinstance(c, dict) and c.get('id') and period.contains(c.get('created_time') or c.get('time'))}
        row['captured_comments'] += len(unique)
        for comment in unique.values():
            content = comment.get('content') or comment.get('message')
            if isinstance(content, str):
                terms.update(w for w in re.findall(r'\b[a-záéíóúñ]{5,}\b', content.casefold()) if w not in stop)
    channels = sorted(sources.values(), key=lambda r: (-r['captured_comments'], r['source']))
    return {
        'posts': publication_count, 'captured_comments': sum(r['captured_comments'] for r in channels),
        'reported_comments': sum(r['reported_comments'] for r in channels),
        'reported_unknown_posts': sum(r['reported_unknown_posts'] for r in channels),
        'posts_without_capture': missing, 'unreadable_captures': unreadable, 'channels': channels,
        'top_terms': [{'term': term, 'count': count} for term, count in sorted(terms.items(), key=lambda p: (-p[1], p[0]))[:12]],
    }


def contextual_counts(db, posts, period=None, rows=None):
    from app.services.periods import Period
    period = period or Period()
    facebook = [p for p in posts if channel(p.source) == 'Facebook']
    if rows is None: rows, _ = build_rows(db, facebook)
    rows = [r for r in rows if period.contains(r['time'])]
    usable = [r for r in rows if r['status'] == 'analyzed' and not r['needs_review']]
    return {'source': 'Facebook', 'captured_text_comments': sum(r['status'] != 'not_applicable' for r in rows),
        'emoji_only': sum(r.get('content_kind') == 'emoji_only' for r in rows),
        'symbols_only': sum(r.get('content_kind') == 'symbols_only' for r in rows),
        'analyzed': sum(r['status'] == 'analyzed' for r in rows),
        'pending': sum(r['status'] == 'pending' for r in rows),
        'review': sum(r['needs_review'] for r in rows),
        'usable': len(usable), 'stances': dict(Counter(r['stance'] for r in usable))}


def territorial_counts(db, period=None):
    from app.services.periods import Period
    period = period or Period()
    items, audit = audit_incidents(db, db.query(Incident).all())
    items = [item for item in items if period.contains(item.get('date_time'))]
    unique, locations = set(), Counter()
    for item in items:
        key = (item['source_post_id'], item['source_comment_id'], item['evidence_text'].casefold())
        if key not in unique:
            unique.add(key)
            locations[item['evidence_text']] += 1
    return {'stored': audit['stored'], 'traceable_rows': len(items), 'captured_mentions': len(unique),
        'excluded_rows': audit['excluded'], 'exact_coordinates_verified': 0,
        'locations': [{'location': location, 'mentions': count} for location, count in sorted(locations.items(), key=lambda p: (-p[1], p[0]))[:10]]}


def iso(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).isoformat() if value.tzinfo is None else value.isoformat()


def capture_territorial_counts(db, period=None, posts=None, context_rows=None):
    from app.services.territorial_analysis import report
    data = report(db, period, posts=posts, analyzed_rows=context_rows, unlocated_limit=1)
    return {'stored': db.query(Incident).count(), 'traceable_rows': len(data['items']),
        'captured_mentions': len(data['items']), 'excluded_rows': data['unlocated_total'],
        'exact_coordinates_verified': data['summary']['exact_coordinates_verified'], 'locations': data['locations'][:10]}


def overview(db, period=None):
    from app.services.periods import Period, timeline, local_date
    period = period or Period()
    # This aggregate read never refreshes Meta, creates cases or invokes AI.
    posts = db.query(MetaPost).all()
    context_rows, _ = build_rows(db, [post for post in posts if channel(post.source) == 'Facebook'])
    # A consolidation or context edit can change the summary without updating a case.
    timestamps = (Case.updated_at, MetaPost.updated_at, CommentAnalysis.updated_at, PostContext.updated_at,
        CaseProvenanceReview.checked_at, CaseConsolidation.created_at, CaseConsolidation.undone_at,
        CaseCorrection.created_at, CaseCorrection.undone_at, Incident.created_at)
    latest = union_all(*[select(func.max(column).label('changed_at')) for column in timestamps]).subquery()
    last_change = db.execute(select(func.max(latest.c.changed_at))).scalar()
    return {'generated_at': datetime.now(timezone.utc).isoformat(),
        'data_updated_at': iso(last_change),
        'scope': (f"Período {period.date_from or 'inicio'} a {period.date_to or 'último dato'}, hora de Colombia. " if period.active else '') + 'Histórico guardado en Orden para Neiva; no equivale a solicitudes confirmadas ni a una consulta en vivo de Meta.',
        'period': {**period.data(), 'comment_basis': 'Fecha del comentario', 'case_basis': 'Fecha del reporte, no fecha de resoluci?n', 'publication_basis': 'Publicaciones del per?odo; reacciones y contadores son acumulados guardados'},
        'timeline': temporal_summary(db, posts, period, context_rows),
        'cases': case_counts(db, period), 'capture': captured_metrics(posts, period), 'contextual': contextual_counts(db, posts, period, context_rows),
        'territorial': capture_territorial_counts(db, period, posts, context_rows),
        'response_time': {'average_hours': None, 'reason': 'No hay eventos de atención estructurados suficientes para calcular este tiempo.'}}


def temporal_summary(db, posts, period, rows=None):
    from app.services.periods import local_date, timeline
    if rows is None: rows, _ = build_rows(db, [p for p in posts if channel(p.source) == 'Facebook'])
    selected = [r for r in rows if period.contains(r['time'])]
    return {'daily': timeline(selected), 'weekly': timeline(selected, 'week'),
            'unknown_dates': sum(local_date(r['time']) is None for r in rows)}
