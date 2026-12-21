"""Fill missing aggregate reaction counts for Johan's saved publications."""

import json
import re

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only

from app.models.meta_post import MetaPost
from app.models.publication import PublicationSnapshot
from app.services.facebook_graph import GraphAPIError, graph_get_batch
from app.services.publications import (
    REACTION_FIELDS,
    _interaction_counts,
    _johan_posts_with_metrics,
    _nonnegative_count,
    _parse_facebook_reactions,
    _reaction_count,
    _reaction_metadata,
)

BATCH_SIZE = 20


def _missing_reactions(db):
    pending = {"Instagram": [], "Facebook": []}
    posts = _johan_posts_with_metrics(db, None, None).options(
        load_only(MetaPost.id, MetaPost.source, MetaPost.created_time, MetaPost.total_comments, MetaPost.likes_count, MetaPost.shares_count),
        load_only(PublicationSnapshot.post_id, PublicationSnapshot.reactions_count, PublicationSnapshot.likes_count, PublicationSnapshot.shares_count),
    ).order_by(MetaPost.created_time.desc().nullslast(), MetaPost.id)
    for post, snapshot in posts:
        network = (post.source or "Facebook").strip().capitalize()
        if network in pending and _nonnegative_count(_interaction_counts(post, snapshot, network)["reactions"]) is None:
            pending[network].append(post.id)
    return pending


def _stop_reason(code, http_status):
    if code == 190:
        return "Meta rechazó el token. Renueva la conexión para recuperar los conteos pendientes."
    if http_status == 429 or code in (4, 17, 32, 613) or (type(code) is int and 80000 <= code < 81000):
        return "Meta alcanzó el límite de consultas. Puedes reanudar la recuperación cuando se restablezca."
    return None


def _batch_payloads(queries, token):
    if not queries:
        return {}, None
    for _ in range(2):
        try:
            replies = graph_get_batch(list(queries.values()), token)
            break
        except GraphAPIError as exc:
            reason = _stop_reason(exc.code, exc.status_code)
            if reason:
                return {}, reason
        except (RuntimeError, OSError, ValueError):
            continue
    else:
        return {}, "No se completó la consulta a Meta. Los conteos guardados siguen disponibles."

    payloads, reason = {}, None
    for post_id, (status, body) in zip(queries, replies):
        error = body.get("error")
        reason = reason or _stop_reason(error.get("code") if isinstance(error, dict) else None, status)
        if status == 200 and not error:
            payloads[post_id] = body
    return payloads, reason


def _read_reactions(post_ids, network, token):
    if network == "Instagram":
        queries = {post_id: (post_id[3:], {"fields": "like_count"}) for post_id in post_ids if re.fullmatch(r"IG_[0-9]+", post_id)}
        payloads, reason = _batch_payloads(queries, token)
        if not reason:
            retried, reason = _batch_payloads({post_id: query for post_id, query in queries.items() if post_id not in payloads}, token)
            payloads.update(retried)
        return {post_id: {"total": count} for post_id, body in payloads.items()
                if (count := _nonnegative_count(body.get("like_count"))) is not None}, reason

    queries = {post_id: (post_id, {"fields": REACTION_FIELDS}) for post_id in post_ids if re.fullmatch(r"[0-9]+(?:_[0-9]+)?", post_id)}
    payloads, reason = _batch_payloads(queries, token)
    parsed = {post_id: _parse_facebook_reactions(body) for post_id, body in payloads.items()}
    counts = {post_id: metrics for post_id, metrics in parsed.items() if metrics and metrics["total"] is not None}
    if not reason:
        fallback, reason = _batch_payloads({post_id: (f"{post_id}/reactions", {"limit": 0, "summary": "total_count"})
                                            for post_id in queries if post_id not in counts}, token)
        for post_id, body in fallback.items():
            total = _reaction_count({"reactions": body}, "reactions")
            if total is None:
                continue
            previous = parsed.get(post_id) or {}
            by_type = previous.get("by_type", {})
            counts[post_id] = {"total": total, "by_type": by_type if sum(by_type.values()) <= total else {},
                               "shares_count": previous.get("shares_count")}
    return counts, reason


def _save_missing_reactions(db, post_id, network, metrics):
    snapshot = db.get(PublicationSnapshot, post_id, with_for_update=True, populate_existing=True)
    if snapshot is None:
        try:
            with db.begin_nested():
                snapshot = PublicationSnapshot(post_id=post_id)
                db.add(snapshot)
                db.flush()
        except IntegrityError:
            snapshot = db.get(PublicationSnapshot, post_id, with_for_update=True, populate_existing=True)
            if snapshot is None:
                raise

    attribute = "likes_count" if network == "Instagram" else "reactions_count"
    if _nonnegative_count(getattr(snapshot, attribute)) is not None:
        return False
    total = metrics["total"]
    setattr(snapshot, attribute, total)
    if network == "Facebook":
        by_type = metrics["by_type"]
        if "LIKE" in by_type:
            snapshot.likes_count = by_type["LIKE"]
        if metrics["shares_count"] is not None and _nonnegative_count(snapshot.shares_count) is None:
            snapshot.shares_count = metrics["shares_count"]
        if by_type or total == 0:
            captured = _reaction_metadata(snapshot)
            captured["reaction_breakdown"] = {"total": total, "by_type": by_type}
            snapshot.reactions_json = json.dumps(captured, ensure_ascii=False)
    if snapshot.status in ("not_checked", "unavailable"):
        snapshot.status = "available"
        snapshot.detail = "Conteo de reacciones devuelto por Meta para una publicación del historial."
    return True


def recover_reaction_history(db, token, progress):
    pending = _missing_reactions(db)
    db.rollback()
    total = sum(map(len, pending.values()))
    completed = updated = 0
    reason = "Falta configurar el token de Meta." if total and not token else None
    if token:
        progress(stage="reactions", completed=completed, total=total, detail="Buscando conteos de reacciones en el historial")
        for network, post_ids in pending.items():
            for start in range(0, len(post_ids), BATCH_SIZE):
                batch = post_ids[start:start + BATCH_SIZE]
                counts, reason = _read_reactions(batch, network, token)
                for post_id, metrics in counts.items():
                    updated += _save_missing_reactions(db, post_id, network, metrics)
                db.commit()
                completed += len(batch)
                progress(network=network, stage="reactions", completed=completed, total=total,
                         detail=f"{updated} publicaciones con conteo recuperado")
                if reason:
                    break
            if reason:
                break

    remaining = sum(map(len, _missing_reactions(db).values()))
    detail = reason or ("Meta dejó publicaciones con el conteo pendiente." if remaining else "El historial ya tiene los conteos de reacciones.")
    return {"status": "partial" if remaining else "success", "posts_updated": updated,
            "posts_pending": remaining, "detail": detail}
