"""Locate captured mentions without asserting a confirmed incident or exact GPS."""
import hashlib
import re
from collections import Counter
from functools import lru_cache
from app.models.meta_post import MetaPost
from app.models.case import Case
from app.services.conversation import captured_comments
from app.services.case_reads import filtered_cases
from app.services.map_evidence import normalized
from app.services.periods import Period, local_date, timeline


@lru_cache(maxsize=1)
def catalog():
    from sync_strict_map import BARRIOS_CATALOG, COMUNA_DATA
    places = {normalized(name): {'name': name.title(), 'zone': value[1].replace(' ', '-'), 'lat': value[2], 'lng': value[3]} for name, value in BARRIOS_CATALOG.items()}
    places.update({normalized(name): {'name': value['name'], 'zone': value['zone'], 'lat': value['lat'], 'lng': value['lng']} for name, value in COMUNA_DATA.items()})
    pattern = re.compile(r'(?<!\w)(' + '|'.join(re.escape(k) for k in sorted(places, key=len, reverse=True)) + r')(?!\w)')
    return places, pattern


def report(db, period=None, *, category=None, priority=None, zone=None, source=None, status=None, search=None, unlocated_offset=0, unlocated_limit=30, posts=None, analyzed_rows=None):
    period = period or Period()
    places, pattern = catalog()
    term = normalized(search) if search else ''
    cases = {}
    for case in filtered_cases(db):
        post = re.search(r'\[Post ID\]:\s*([^\s]+)', case.internal_notes or '')
        comment = re.search(r'\[Comment ID\]:\s*([^\s]+)', case.internal_notes or '')
        if post and comment: cases.setdefault((post[1], comment[1]), case)
    points, unlocated = [], []
    unknown_dates, captured, dated_in_period, located_comments = 0, 0, 0, 0
    from app.services.conversation import build_rows
    if posts is None: posts = db.query(MetaPost).order_by(MetaPost.created_time.desc(), MetaPost.id).all()
    if analyzed_rows is None: rows, _ = build_rows(db, [post for post in posts if 'facebook' in (post.source or 'Facebook').lower()])
    else: rows = analyzed_rows
    analyses = {(row['post_id'],row['id']):row for row in rows if row['status']=='analyzed' and not row['needs_review']}
    for post in posts:
        for comment in captured_comments(post):
            captured += 1
            stamp = comment.get('created_time') or comment.get('time')
            day = local_date(stamp)
            if day is None: unknown_dates += 1
            if not period.contains(day): continue
            dated_in_period += 1
            case = cases.get((post.id, comment['id']))
            analysis = analyses.get((post.id,comment['id'])) or {}
            base = {'case_id': case.id if case else None, 'source_post_id': post.id, 'source_comment_id': comment['id'],
                'title': case.title if case else post.title, 'description': comment['content'], 'date_time': stamp,
                'comment_date': day.isoformat() if day else None,
                'source': post.source or 'Sin fuente registrada', 'category': case.category if case else analysis.get('topic') or 'Sin clasificar',
                'priority': case.priority if case else 'Sin determinar', 'sentiment': case.sentiment if case else 'Sin evaluar',
                'status': case.status if case else 'Mención sin expediente', 'reports_count': 1,
                'source_url': comment.get('permalink_url') or post.permalink_url,
                'date_basis': 'Fecha del comentario', 'location_precision': 'area_reference',
                'verification_status': 'territorial_mention', 'post_title': post.title,
                'decision_support': ['Comprobar el comentario original y la vigencia de la situación.',
                    'Confirmar municipio, dirección y coordenadas antes de atribuir una ubicación exacta.',
                    'Revisar si corresponde a una solicitud y asignar al equipo competente.',
                    'Registrar la verificación, las gestiones realizadas y su resultado.']}
            if any(value and value != 'all' and base[field] != value for value, field in ((category,'category'),(priority,'priority'),(source,'source'),(status,'status'))): continue
            matches = list(dict.fromkeys(match[1] for match in pattern.finditer(normalized(comment['content']))))
            if term and term not in normalized(' '.join([
                    base['title'], base['description'], base['case_id'] or '', comment['id'],
                    *(places[name]['name'] for name in matches)])): continue
            contrary = re.search(r'\b(?:en|municipio de|ciudad de)\s+(bogota|medellin|cali|pitalito|garzon|florencia|ibague|palermo|rivera|campoalegre|gigante|la plata)\b', normalized(comment['content']))
            if contrary and not re.search(r'\bneiva\b', normalized(comment['content'])):
                unlocated.append({**base, 'id': 'mention-' + hashlib.sha256((post.id+':'+comment['id']).encode()).hexdigest()[:20],
                    'reason': 'El comentario menciona otro municipio; no se le asigna una referencia del catálogo de Neiva.'})
                continue
            if not matches:
                unlocated.append({**base, 'id': 'mention-' + hashlib.sha256((post.id+':'+comment['id']).encode()).hexdigest()[:20],
                    'reason': 'El texto no contiene un lugar reconocible en el catálogo. Falta confirmar ubicación.'})
                continue
            added = False
            for name in matches:
                place = places[name]
                if zone and zone != 'all' and place['zone'] != zone: continue
                identity = hashlib.sha256((post.id+':'+comment['id']+':'+name).encode()).hexdigest()[:24]
                points.append({**base, 'id': 'mention-'+identity, 'neighborhood': place['name'], **{k:place[k] for k in ('lat','lng','zone')},
                    'evidence_text': name, 'municipality': 'Neiva, referencia del catálogo local por confirmar',
                    'municipality_explicit': bool(re.search(r'(?<!\w)neiva(?!\w)', normalized(comment['content']))),
                    'location_note': 'Referencia aproximada de barrio/comuna. El comentario no confirma dirección ni coordenadas exactas.'})
                added = True
            if added: located_comments += 1
    counts = Counter(point['neighborhood'] for point in points)
    dated_mentions = [{'time': point['comment_date'], 'topic': point['category']} for point in points]
    return {'period': {**period.data(), 'basis': 'Fecha del comentario'}, 'items': points,
        'unlocated': unlocated[unlocated_offset:unlocated_offset+unlocated_limit], 'unlocated_total': len(unlocated),
        'unlocated_offset': unlocated_offset, 'unlocated_limit': unlocated_limit,
        'summary': {'captured_comments': captured, 'comments_in_period': dated_in_period, 'unknown_dates': unknown_dates,
            'located_mentions': len(points), 'located_comments': located_comments, 'exact_coordinates_verified': 0,
            'unlocated_comments': len(unlocated), 'without_case': sum(not p['case_id'] for p in points)},
        'locations': [{'location': key, 'mentions': count} for key, count in counts.most_common()],
        'timeline': {'daily': timeline(dated_mentions, include_stances=False),
                     'weekly': timeline(dated_mentions, 'week', include_stances=False)},
        'notes': ['Un punto representa una mención territorial capturada, no confirma una problemática.',
                  'Sin ubicación se muestra aparte para no inventar coordenadas ni excluir silenciosamente temas.',
                  'Las fechas desconocidas se conservan en el histórico; no se asignan por suposición a un rango.']}
