import json
import re
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from sqlalchemy import desc
from sqlalchemy.orm import defer, load_only

from app.core.config import settings
from app.models.meta_post import MetaPost
from app.models.publication import PublicationSource, ObservedPost, PublicationSnapshot, NewsSource
from app.services.automation_signals import comment_signals
from app.services.facebook_graph import GraphAPIError, facebook_author_fields, graph_get, iter_connection, read_post_comments
from app.services.periods import Period, local_date
from app.services.post_images import post_image_urls

IDENTITY_NOTE = "Se muestran únicamente nombres que Meta entrega. Un nombre visible no verifica identidad y la lista de reacciones puede estar restringida."
REACTION_TYPES = ("LIKE", "LOVE", "CARE", "HAHA", "WOW", "SAD", "ANGRY", "THANKFUL", "PRIDE", "FIRE", "HUNDRED")
REACTION_FIELDS = ",".join([
    "shares",
    "reactions.limit(0).summary(total_count).as(reaction_total)",
    *(f"reactions.type({kind}).limit(0).summary(total_count).as(reaction_{kind.lower()})" for kind in REACTION_TYPES),
])
INTERACTION_TYPES = ("reactions", "comments", "shares")


def ensure_sources(db):
    defaults = [
        ("johan", "Johan Steed", f"https://www.facebook.com/{settings.META_PAGE_ID}", settings.META_PAGE_ID, "connected", "Publicaciones ya capturadas de las redes conectadas a Orden para Neiva."),
        ("jorge-gechem", "Jorge Andrés Gechem", "https://www.facebook.com/JorgeAndresGA", "JorgeAndresGA", "not_checked", "Fuente registrada desde el enlace aportado. El acceso debe ser comprobado con Meta."),
    ]
    for identity, name, url, node, status, detail in defaults:
        if db.get(PublicationSource, identity) is None:
            db.add(PublicationSource(id=identity, name=name, url=url, graph_node=node, status=status, detail=detail))
    db.commit()


def sources(db):
    result = []
    for source in db.query(PublicationSource).filter(~PublicationSource.id.in_(db.query(NewsSource.source_id))).order_by(PublicationSource.id):
        count = db.query(MetaPost).count() if source.id == "johan" else db.query(ObservedPost).filter(ObservedPost.source_id == source.id).count()
        detail = source.detail
        # Translate only the former application default; preserve captured content.
        if source.id == "johan" and detail == "Publicaciones ya capturadas de las redes conectadas a CIVIA.":
            detail = "Publicaciones ya capturadas de las redes conectadas a Orden para Neiva."
        result.append({"id": source.id, "name": source.name, "url": source.url, "status": source.status,
                       "detail": detail, "checked_at": source.checked_at, "posts_count": count})
    return result


def _has_comment_author(row):
    name = row.get("author")
    if row.get("author_is_protected") or not isinstance(name, str):
        return False
    label = name.strip().casefold()
    return bool(label and "perfil protegido" not in label and label not in ("usuario de facebook", "usuario de instagram"))


def parse_rows(raw):
    try:
        value = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    by_id = {}
    for row in value if isinstance(value, list) else []:
        if isinstance(row, dict) and row.get("id"):
            by_id[str(row["id"])] = {
                **row, "id": str(row["id"]), "content": row.get("content") or row.get("message") or "",
                "author_is_protected": not _has_comment_author(row),
            }
    return list(by_id.values())


def _captured_likes(post, snapshot, own=True):
    if snapshot is not None:
        return snapshot.likes_count
    # A historical zero does not indicate whether Meta returned this metric.
    return (post.likes_count or None) if own else None


def _interaction_counts(post, snapshot, source, own=True):
    return {
        "reactions": (_captured_likes(post, snapshot, own) if source.lower() == "instagram"
                      else snapshot.reactions_count if snapshot is not None else None),
        "comments": post.total_comments,
        "shares": snapshot.shares_count if snapshot is not None else (post.shares_count or None) if own else None,
    }


def _summary(post, snapshot, own, asset_base):
    if own:
        cover, thumb = post_image_urls(post.id, post.cover_image, asset_base)
    else:
        cover = thumb = post.cover_image
    source = (post.source or "Facebook") if own else "Facebook"
    counts = _interaction_counts(post, snapshot, source, own)
    return {
        "id": post.id, "title": post.title, "message": (post.message or "")[:400],
        "source": source, "cover_image": cover, "thumbnail_url": thumb,
        "media_type": post.media_type, "published_at": post.published_at if own else post.created_time,
        "permalink_url": post.permalink_url, "total_comments": counts["comments"],
        "likes_count": _captured_likes(post, snapshot, own), "reactions_count": counts["reactions"],
        "shares_count": counts["shares"],
        "metrics_status": snapshot.status if snapshot else "not_checked", "metrics_updated_at": snapshot.updated_at if snapshot else None,
    }


def _filter_publications(query, model, search, network):
    term = (search or "").strip()
    if term:
        query = query.filter(model.title.ilike(f"%{term}%") | model.message.ilike(f"%{term}%"))
    if network and network != "all":
        if model is MetaPost:
            query = query.filter(MetaPost.source.ilike(f"%{network}%"))
        elif network != "Facebook":
            query = query.filter(ObservedPost.id.is_(None))
    return query


def _publication_date(post):
    return local_date(post.created_time) or local_date(getattr(post, "published_at", None))


def list_publications(db, *, source_id="johan", search=None, network=None, period=Period(), limit=12, offset=0,
                      asset_base="http://127.0.0.1:8000"):
    own = source_id == "johan"
    model = MetaPost if own else ObservedPost
    query = db.query(model)
    if not own:
        query = query.filter(ObservedPost.source_id == source_id)
    query = _filter_publications(query, model, search, network)
    ordered = query.order_by(desc(model.created_time), desc(model.id))
    if period.active:
        # Resolve legacy timestamps in Colombia before counting or paginating.
        columns = [model.id, model.created_time]
        if own:
            columns.append(MetaPost.published_at)
        matching = [row.id for row in ordered.with_entities(*columns) if period.contains(_publication_date(row))]
        total = len(matching)
        page = ordered.filter(model.id.in_(matching[offset:offset + limit]))
    else:
        total = query.count()
        page = ordered.offset(offset).limit(limit)
    posts = page.options(defer(model.raw_comments_json)).all()
    snapshots = {s.post_id: s for s in db.query(PublicationSnapshot).filter(PublicationSnapshot.post_id.in_([p.id for p in posts]))}
    return {"items": [_summary(p, snapshots.get(p.id), own, asset_base) for p in posts], "total": total,
            "limit": limit, "offset": offset, "has_more": offset + len(posts) < total}


def _add_interactions(totals, counts):
    for kind, count in counts.items():
        if count is not None:
            totals[kind] = (totals[kind] or 0) + count


def _johan_posts_with_metrics(db, search, network):
    query = db.query(MetaPost, PublicationSnapshot).outerjoin(PublicationSnapshot, PublicationSnapshot.post_id == MetaPost.id)
    return _filter_publications(query, MetaPost, search, network)


def _recorded_interactions(post, snapshot, source):
    return {kind: _nonnegative_count(value) for kind, value in _interaction_counts(post, snapshot, source).items()}


def publication_analytics(db, *, search=None, network=None, period=Period()):
    query = _johan_posts_with_metrics(db, search, network).options(
        load_only(MetaPost.id, MetaPost.title, MetaPost.source, MetaPost.created_time, MetaPost.published_at, MetaPost.month_key,
                  MetaPost.total_comments, MetaPost.likes_count, MetaPost.shares_count),
        load_only(PublicationSnapshot.post_id, PublicationSnapshot.likes_count, PublicationSnapshot.reactions_count,
                  PublicationSnapshot.shares_count, PublicationSnapshot.reactions_json),
    )
    totals = dict.fromkeys(INTERACTION_TYPES)
    known_posts = Counter(dict.fromkeys(INTERACTION_TYPES, 0))
    reaction_types = Counter()
    publication_count = reaction_posts = unclassified = 0
    months, days, networks, ranked = {}, {}, {}, []
    include_days = period.date_from and period.date_to and (period.date_to - period.date_from).days < 31

    for post, snapshot in query:
        published = _publication_date(post)
        if not period.contains(published):
            continue
        publication_count += 1
        source = (post.source or "Facebook").strip()
        counts = _recorded_interactions(post, snapshot, source)
        known_posts.update(kind for kind, count in counts.items() if count is not None)
        _add_interactions(totals, counts)

        group = networks.setdefault(source, {"source": source, "publications": 0, "totals": dict.fromkeys(INTERACTION_TYPES)})
        group["publications"] += 1
        _add_interactions(group["totals"], counts)

        month = published.isoformat()[:7] if published else post.month_key
        if month and re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month):
            _add_interactions(months.setdefault(month, dict.fromkeys(INTERACTION_TYPES)), counts)
        if include_days and published:
            _add_interactions(days.setdefault(published.isoformat(), dict.fromkeys(INTERACTION_TYPES)), counts)

        total = counts["reactions"]
        if total is not None:
            by_type = {"LIKE": total} if source.lower() == "instagram" else _saved_reaction_types(snapshot, total)
            if by_type is None:
                likes = _nonnegative_count(snapshot.likes_count) if snapshot is not None else None
                by_type = {"LIKE": likes} if likes is not None and likes <= total else {}
            reaction_types.update({kind: count for kind, count in by_type.items() if count > 0})
            remainder = total - sum(by_type.values())
            unclassified += remainder
            reaction_posts += remainder == 0

        interactions = sum(count or 0 for count in counts.values())
        if interactions:
            ranked.append((interactions, post.created_time or "", post.id,
                           {"id": post.id, "title": post.title, "source": source, "interactions": interactions}))

    ranked.sort(reverse=True)
    return {
        "publications": publication_count, "totals": totals, "known_posts": known_posts,
        "reaction_types": reaction_types, "reaction_posts": reaction_posts, "unclassified_reactions": unclassified,
        "monthly": [{"month": month, "totals": months[month]} for month in sorted(months)[-12:]],
        "daily": [{"day": day, "totals": days[day]} for day in sorted(days)] if include_days else None,
        "by_network": [networks[source] for source in sorted(networks)],
        "top_posts": [entry[-1] for entry in ranked[:5]],
    }


def compare_publication_periods(db, selections, *, search=None, network=None):
    rows, by_day = [], {}
    for key, period in selections:
        row = {
            "key": key, **period.data(), "publications": 0,
            "totals": dict.fromkeys(INTERACTION_TYPES), "known_posts": dict.fromkeys(INTERACTION_TYPES, 0),
        }
        rows.append(row)
        for day in range(period.date_from.toordinal(), period.date_to.toordinal() + 1):
            by_day[day] = row

    posts = _johan_posts_with_metrics(db, search, network).options(
        load_only(MetaPost.id, MetaPost.source, MetaPost.created_time, MetaPost.published_at,
                  MetaPost.total_comments, MetaPost.likes_count, MetaPost.shares_count),
        load_only(PublicationSnapshot.post_id, PublicationSnapshot.likes_count, PublicationSnapshot.reactions_count,
                  PublicationSnapshot.shares_count),
    )
    for post, snapshot in posts:
        published = _publication_date(post)
        row = by_day.get(published.toordinal()) if published else None
        if row is None:
            continue
        counts = _recorded_interactions(post, snapshot, (post.source or "Facebook").strip())
        row["publications"] += 1
        _add_interactions(row["totals"], counts)
        for kind, count in counts.items():
            if count is not None:
                row["known_posts"][kind] += 1
    return rows


def find_post(db, source_id, post_id):
    if source_id == "johan":
        return db.get(MetaPost, post_id)
    return db.query(ObservedPost).filter(ObservedPost.id == post_id, ObservedPost.source_id == source_id).first()


def _nonnegative_count(value):
    return value if type(value) is int and value >= 0 else None


def _reaction_metadata(snapshot):
    try:
        captured = json.loads(snapshot.reactions_json or "{}") if snapshot is not None else {}
    except (ValueError, TypeError):
        return {}
    return captured if isinstance(captured, dict) else {}


def _saved_reaction_types(snapshot, total):
    stored = _reaction_metadata(snapshot).get("reaction_breakdown")
    if not isinstance(stored, dict) or total is None or _nonnegative_count(stored.get("total")) != total:
        return None
    by_type = stored.get("by_type")
    if not isinstance(by_type, dict):
        return None
    if any(kind not in REACTION_TYPES or _nonnegative_count(count) is None for kind, count in by_type.items()):
        return None
    return by_type if sum(by_type.values()) <= total else None


def _reaction_count(payload, alias):
    return _nonnegative_count(((payload.get(alias) or {}).get("summary") or {}).get("total_count"))


def _read_facebook_reactions(post_id, token):
    if not token or not re.fullmatch(r"\d+(?:_\d+)?", post_id):
        return None
    try:
        # Query type totals together and omit profile data with limit(0).
        payload = graph_get(post_id, token, fields=REACTION_FIELDS)
    except (RuntimeError, OSError, ValueError):
        return None
    return _parse_facebook_reactions(payload)


def _parse_facebook_reactions(payload):
    total = _reaction_count(payload, "reaction_total")
    by_type = {kind: count for kind in REACTION_TYPES
               if (count := _reaction_count(payload, f"reaction_{kind.lower()}")) is not None}
    if total is None and not by_type:
        return None
    if total is not None and sum(by_type.values()) > total:
        by_type = {}
    return {
        "total": total, "by_type": by_type,
        "shares_count": _nonnegative_count((payload.get("shares") or {}).get("count")),
        "status": "available" if total is not None and sum(by_type.values()) == total else "partial",
    }


def publication_reactions(db, post, token):
    snapshot = db.get(PublicationSnapshot, post.id)
    source = (post.source or "Facebook").strip().lower()
    counts = _interaction_counts(post, snapshot, source)
    total, shares = counts["reactions"], counts["shares"]
    if source == "instagram":
        return {
            "total": total, "by_type": {"LIKE": total} if total is not None else {},
            "shares_count": shares, "status": "available" if total is not None else "unavailable",
        }

    current = _read_facebook_reactions(post.id, token) if source == "facebook" else None
    if current is not None:
        return current
    saved = _saved_reaction_types(snapshot, total)
    status = "unavailable" if saved is None else "available" if sum(saved.values()) == total else "partial"
    return {
        "total": total, "by_type": saved or {}, "shares_count": shares, "status": status,
    }


def publication_detail(db, source_id, post_id, *, offset=0, limit=5, reactions_offset=0, search=None,
                       signals_only=False, named_only=False, asset_base="http://127.0.0.1:8000"):
    post = find_post(db, source_id, post_id)
    if post is None:
        return None
    snapshot = db.get(PublicationSnapshot, post.id)
    rows = parse_rows(post.raw_comments_json)
    all_count = len(rows)
    named_count = sum(not row["author_is_protected"] for row in rows)
    evidence = comment_signals(rows)
    by_id = {c["id"]: c["content"] for c in rows}
    for row in rows:
        row["automation"] = evidence[row["id"]]
        row["parent_content"] = by_id.get(str(row.get("parent_id")))
    if search:
        term = search.casefold().strip()
        rows = [r for r in rows if term in r["content"].casefold()
                or (not r["author_is_protected"] and term in r["author"].casefold())]
    if named_only:
        rows = [r for r in rows if not r["author_is_protected"]]
    if signals_only:
        rows = [r for r in rows if r["automation"]["status"] == "review"]
    captured = _reaction_metadata(snapshot)
    participants = captured.get("items", [])
    return {**_summary(post, snapshot, source_id == "johan", asset_base), "message": post.message,
            "comments": rows[offset:offset + limit], "comments_total": len(rows), "captured_comments": all_count,
            "named_comments": named_count,
            "comments_has_more": offset + limit < len(rows), "identity_note": IDENTITY_NOTE,
            "reaction_people": participants[reactions_offset:reactions_offset + limit], "reaction_people_total": len(participants),
            "reaction_people_status": captured.get("status", "not_checked"),
            "reaction_people_detail": captured.get("detail", "Las identidades de quienes reaccionaron no han sido consultadas."),
            "reaction_people_truncated": captured.get("truncated", False),
            "metrics_detail": snapshot.detail if snapshot else "Actualiza esta publicación para consultar sus métricas disponibles en Meta."}


def capture_metrics(db, post_id, token, *, identities=False):
    post = db.get(MetaPost, post_id)
    snapshot = db.get(PublicationSnapshot, post_id)
    if snapshot is None:
        snapshot = PublicationSnapshot(post_id=post_id)
        db.add(snapshot)
    issues = []
    successful = 0
    captured = _reaction_metadata(snapshot)
    previous_counts = (snapshot.reactions_count, snapshot.likes_count)
    breakdown = _read_facebook_reactions(post_id, token) if post is not None and (post.source or "Facebook").strip().lower() == "facebook" else None
    current = breakdown or {"total": None, "by_type": {}, "shares_count": None}
    fresh_counts = {}
    # Use individual edges when Meta omits a count or rejects the field expansion.
    for attribute, count, extra in (("reactions_count", current["total"], {}), ("likes_count", current["by_type"].get("LIKE"), {"type": "LIKE"})):
        try:
            if count is None:
                metric = graph_get(f"{post_id}/reactions", token, limit=0, summary="total_count", **extra)
                count = _nonnegative_count((metric.get("summary") or {}).get("total_count"))
            if count is not None:
                setattr(snapshot, attribute, count)
                fresh_counts[attribute] = count
                successful += 1
        except Exception as exc:
            code = getattr(exc, "code", None)
            issues.append(f"Meta no entrego {attribute} (codigo {code or type(exc).__name__}). Se conserva la captura anterior.")
    try:
        count = current["shares_count"]
        if count is None:
            metric = graph_get(post_id, token, fields="id,shares")
            count = _nonnegative_count((metric.get("shares") or {}).get("count"))
        if count is not None:
            snapshot.shares_count = count
            successful += 1
    except Exception as exc:
        issues.append(f"Meta no entrego compartidos ({type(exc).__name__}).")
    total, by_type = current["total"], current["by_type"]
    likes = fresh_counts.get("likes_count")
    if total is not None and "LIKE" not in by_type and likes is not None and likes + sum(by_type.values()) <= total:
        by_type = {**by_type, "LIKE": likes}
    if total is not None and (by_type or total == 0):
        captured["reaction_breakdown"] = {"total": total, "by_type": by_type}
    elif previous_counts != (snapshot.reactions_count, snapshot.likes_count):
        captured.pop("reaction_breakdown", None)
    if post is not None:
        try:
            result = graph_get(f"{post_id}/insights", token, metric="post_media_view")
            count = next((v.get('value') for row in result.get('data', []) if row.get('name') == 'post_media_view'
                          for v in row.get('values', []) if isinstance(v.get('value'), int)), None)
            if count is None:
                raise ValueError('Missing view metric')
            captured['views'] = {'count': count, 'metric': 'post_media_view', 'status': 'available', 'checked_at': datetime.now(timezone.utc).isoformat()}
            post.views_count = count
            successful += 1
        except Exception as exc:
            captured['views'] = {**captured.get('views', {}), 'status': 'unavailable', 'detail': 'Meta devolvió la consulta sin un conteo de vistas.' if isinstance(exc, ValueError) else f'Meta no entregó vistas (código {getattr(exc, "code", None) or type(exc).__name__}).'}
            issues.append('Meta no entregó el conteo de vistas. Se conserva el último valor disponible.')
    snapshot.status = "unavailable" if not successful else "partial" if issues else "available"
    snapshot.detail = "Metricas devueltas por Meta; un guion indica que ese dato no fue entregado."
    if issues:
        snapshot.detail += " Algunas metricas no pudieron actualizarse; se conserva cualquier captura anterior."
    if identities:
        people = {}
        try:
            truncated = False
            for index, page in enumerate(iter_connection(f"{post_id}/reactions", token, fields="id,name,type", limit=50)):
                for person in page.get("data", []):
                    if person.get("id"):
                        people[str(person["id"])] = {"id": str(person["id"]), "name": person.get("name"), "type": person.get("type"), "identity_verified": False}
                if index >= 4:
                    truncated = bool((page.get("paging") or {}).get("next"))
                    break
            captured.update(items=list(people.values()), status="partial" if truncated or (snapshot.reactions_count is not None and len(people) < snapshot.reactions_count) else "available",
                            truncated=truncated, detail="Solo identidades entregadas por Meta; no equivale a la lista completa de personas que reaccionaron.")
        except Exception:
            captured.update(status="unavailable", detail="Meta restringió la lectura de identidades. El conteo de reacciones puede estar disponible aunque los nombres no lo estén.")
    if captured or snapshot.reactions_json:
        snapshot.reactions_json = json.dumps(captured, ensure_ascii=False)
    db.commit()
    return issues


def normalized_comments(comments):
    return [{"id": c["id"], **facebook_author_fields(c), "content": (c.get("message") or "").strip(),
             "time": c.get("created_time"), "likes_count": c.get("like_count"),
             "parent_id": (c.get("parent") or {}).get("id"), "source": "Facebook"}
            for c in comments if c.get("id") and (c.get("message") or "").strip()]


def source_permission_error(source, exc):
    code = exc.code if isinstance(exc, GraphAPIError) else None
    source.status = "missing_permissions" if code in (10, 200, 283) else "unavailable"
    source.detail = (f"Meta rechazó el acceso a esta fuente (código {code}). Se necesita acceso autorizado a la página o la capacidad Page Public Content Access aprobada por Meta. Si es un perfil personal, un token de otra página no habilita su lectura."
                     if code in (10, 200, 283) else f"No se pudo consultar esta fuente en Meta ({type(exc).__name__}). Se conservan las capturas anteriores.")
    source.checked_at = datetime.now(timezone.utc)


def sync_external(db, source_id, progress, *, capture_discussion=True):
    source = db.get(PublicationSource, source_id)
    token = settings.META_PAGE_ACCESS_TOKEN
    progress(stage="access", detail=f"Comprobando acceso a {source.name}")
    try:
        identity = graph_get(source.graph_node, token, fields="id,name,link")
        name = unicodedata.normalize("NFKD", identity.get("name", "")).encode("ascii", "ignore").decode().lower()
        if source_id == "jorge-gechem" and not all(part in name for part in ("jorge", "andres", "gechem")):
            source.status, source.detail = "identity_mismatch", "La identidad devuelta por Meta no coincide con Jorge Andrés Gechem. No se importó contenido."
            source.checked_at = datetime.now(timezone.utc)
            db.commit()
            return {"status": "partial", "posts_updated": 0, "detail": source.detail}
        node = identity["id"]
        posts = graph_get(f"{node}/posts", token, fields="id,message,created_time,permalink_url,full_picture,attachments{media_type,type,target,subattachments}", limit=12).get("data", [])
    except Exception as exc:
        source_permission_error(source, exc)
        db.commit()
        return {"status": "partial", "posts_updated": 0, "detail": source.detail}
    source.status, source.detail, source.checked_at = "available", "Meta autorizó la lectura de esta fuente; se consultan hasta 12 publicaciones recientes por actualización.", datetime.now(timezone.utc)
    source.graph_node = node
    db.commit()
    errors, updated = [], 0
    for index, item in enumerate(posts):
        progress(stage="comments", completed=index, total=len(posts), detail=f"Consultando publicación {index + 1} de {len(posts)}")
        try:
            comments, total = read_post_comments(item, token) if capture_discussion else (None, None)
            if not isinstance(item.get('id'), str) or not item['id']:
                raise ValueError('Publicación sin ID verificable')
            post = db.get(ObservedPost, item["id"])
            if post is not None and post.source_id != source_id:
                raise ValueError('La publicación pertenece a otra fuente registrada')
            if post is None:
                post = ObservedPost(id=item["id"], source_id=source_id)
                db.add(post)
            post.message = item.get("message") or ""
            post.title = (post.message.split("\n")[0] or "Publicación de " + source.name)[:255]
            post.created_time, post.permalink_url = item.get("created_time"), item.get("permalink_url")
            post.cover_image = item.get("full_picture")
            attachments = (item.get("attachments") or {}).get("data", [])
            post.media_type = "video" if attachments and "video" in str(attachments[0]).lower() else "image"
            if capture_discussion:
                post.total_comments, post.raw_comments_json = total, json.dumps(normalized_comments(comments), ensure_ascii=False)
            db.commit()
            if capture_discussion:
                errors.extend(capture_metrics(db, post.id, token))
            updated += 1
        except Exception:
            db.rollback()
            errors.append("No se pudo actualizar una publicación; se conservan los datos anteriores.")
    return {"status": "partial" if errors else "success", "posts_updated": updated, "errors": errors,
            "detail": f"Se actualizaron {updated} publicaciones de {source.name}."}


def refresh_publication(db, source_id, post_id, progress):
    post = find_post(db, source_id, post_id)
    token = settings.META_PAGE_ACCESS_TOKEN
    if source_id == "johan" and (post.source or "").lower() == "instagram":
        return {"status": "partial", "detail": "Actualiza Instagram desde Sincronizar redes; las reacciones de Facebook no aplican a esta publicación."}
    progress(stage="comments", detail="Consultando comentarios de esta publicación")
    errors = []
    try:
        remote = graph_get(post_id, token, fields="id,attachments{media_type,type,target,subattachments}")
        comments, count = read_post_comments(remote, token)
        post.raw_comments_json = json.dumps(normalized_comments(comments), ensure_ascii=False)
        post.total_comments = count
        db.commit()
    except Exception:
        db.rollback()
        errors.append("Meta no permitió actualizar los comentarios. Se conserva la captura anterior.")
    progress(stage="reactions", detail="Consultando métricas e identidades disponibles en Meta")
    errors.extend(capture_metrics(db, post_id, token, identities=True))
    return {"status": "partial" if errors else "success", "posts_updated": 1,
            "detail": "Se completaron las consultas disponibles. Revisa las observaciones de Meta." if errors else "Publicación actualizada. Los nombres restringidos por Meta no se pueden recuperar.", "errors": errors}
