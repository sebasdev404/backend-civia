"""Aggregate reactions with explicit per-publication interpretation, never voter profiles."""
import json
import hashlib
from collections import Counter
from app.models.publication import PublicationSnapshot
from app.models.conversation import ReactionInterpretation
from app.services.conversation import facebook_posts
from app.services.periods import Period

TYPES = ('LIKE', 'LOVE', 'CARE', 'HAHA', 'WOW', 'SAD', 'ANGRY')


def review_data(review):
    if not review: return {'mapping': {}, 'reason': '', 'revision': '', 'reviewed_by': None, 'updated_at': None}
    raw = json.dumps([review.mapping_json, review.reason, str(review.updated_at)], ensure_ascii=False)
    return {'mapping': json.loads(review.mapping_json), 'reason': review.reason, 'reviewed_by': review.reviewed_by,
        'updated_at': review.updated_at.isoformat(), 'revision': hashlib.sha256(raw.encode()).hexdigest()}


def overview(db, period=None, post_id=None, offset=0, limit=6):
    period = period or Period()
    posts = [post for post in facebook_posts(db, post_id=post_id, include_comments=False) if period.contains(post.created_time or post.published_at)]
    ids = [post.id for post in posts]
    snapshots = {row.post_id: row for row in db.query(PublicationSnapshot).filter(PublicationSnapshot.post_id.in_(ids))} if ids else {}
    reviews = {row.post_id: row for row in db.query(ReactionInterpretation).filter(ReactionInterpretation.post_id.in_(ids))} if ids else {}
    items, total, support, criticism, unclassified = [], 0, 0, 0, 0
    unavailable = 0
    for post in posts:
        snapshot = snapshots.get(post.id)
        try: raw = json.loads(snapshot.reactions_json or '{}') if snapshot else {}
        except ValueError: raw = {}
        if not isinstance(raw, dict): raw = {}
        captured = raw.get('items') if isinstance(raw.get('items'), list) else []
        people = {str(item['id']): item for item in captured if isinstance(item, dict) and item.get('id')}
        counts = Counter(item.get('type') for item in people.values() if item.get('type') in TYPES)
        if snapshot and snapshot.likes_count is not None and snapshot.likes_count >= 0: counts['LIKE'] = snapshot.likes_count
        reported = snapshot.reactions_count if snapshot and snapshot.reactions_count is not None and snapshot.reactions_count >= 0 else None
        policy = review_data(reviews.get(post.id))
        inconsistent = reported is not None and sum(counts.values()) > reported
        mapped_support = sum(value for key, value in counts.items() if policy['mapping'].get(key) == 'support') if not inconsistent else 0
        mapped_criticism = sum(value for key, value in counts.items() if policy['mapping'].get(key) == 'criticism') if not inconsistent else 0
        unknown = max(0, reported - mapped_support - mapped_criticism) if reported is not None else None
        total += reported or 0; support += mapped_support; criticism += mapped_criticism; unclassified += unknown or 0
        unavailable += int(reported is None)
        items.append({'post_id': post.id, 'title': post.title, 'source_url': post.permalink_url,
            'published_at': post.created_time or post.published_at, 'total': reported, 'by_type': dict(counts),
            'captured_identities_count': len(people), 'type_coverage': 'inconsistent' if inconsistent else 'available' if raw.get('status') == 'available' else 'partial_or_unavailable',
            'support_interpreted': mapped_support, 'criticism_interpreted': mapped_criticism,
            'unclassified': unknown, 'review': policy})
    return {'items': items[offset:offset+limit], 'total_posts': len(items), 'offset': offset, 'limit': limit,
        'summary': {'reported_reactions': total if len(posts) > unavailable else None,
            'support_interpreted': support, 'criticism_interpreted': criticism, 'unclassified': unclassified,
            'posts_without_total': unavailable}, 'period': {**period.data(), 'basis': 'Fecha de publicación; las reacciones son acumuladas y no tienen fecha individual disponible'},
        'note': 'Interpretación agregada revisada por publicación. No mide votos, personas únicas ni afiliación política. La emoción de una reacción puede dirigirse al problema y no a Johan.'}
