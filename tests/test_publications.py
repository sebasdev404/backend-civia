"""Pruebas aisladas sin datos reales, sin peticiones a Meta ni llamadas a IA."""
import json
import unittest
from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from types import SimpleNamespace
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from app.api.v1.auth import get_current_user
from app.api.v1.publications import router
from app.api.v1.meta import router as meta_router
from app.core.database import Base, get_db
from app.models.meta_post import MetaPost
from app.models.publication import PublicationSource, ObservedPost, PublicationSnapshot, MetaSyncJob
from app.services import facebook_graph, publications, meta_sync_jobs, post_images, publication_reaction_history
from app.services.automation_signals import comment_signals
from app.services.facebook_graph import GraphAPIError


class PublicationsTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        publications.ensure_sources(self.db)
        self.db.add(MetaPost(id="own", title="Publicación de Johan", message="Contenido original", source="Facebook", published_at="hoy",
                             created_time="2026-11-13", total_comments=12, likes_count=0,
                             raw_comments_json=json.dumps([
                                 {"id": "a", "author": "Nombre entregado", "author_id": "user1", "author_is_protected": False, "content": "Comentario original", "likes_count": 0},
                                 {"id": "b", "author": "Perfil protegido", "content": "Johan solo critica"},
                                 {"id": "c", "content": "Estoy de acuerdo", "parent_id": "a"} ])))
        self.db.add(ObservedPost(id="external", source_id="jorge-gechem", title="Otra fuente", created_time="2026-11-12", raw_comments_json="[]"))
        self.db.commit()
        app = FastAPI(); app.include_router(router); app.include_router(meta_router)
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="test")
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close(); self.db.close(); self.engine.dispose()

    def test_sources_are_idempotent_and_external_posts_do_not_enter_johan(self):
        publications.ensure_sources(self.db)
        self.assertEqual(self.db.query(PublicationSource).count(), 2)
        own = self.client.get("/publications", params={"source_id": "johan"}).json()
        external = self.client.get("/publications", params={"source_id": "jorge-gechem"}).json()
        self.assertEqual([p["id"] for p in own["items"]], ["own"])
        self.assertEqual([p["id"] for p in external["items"]], ["external"])
        self.assertEqual(self.client.get("/publications/johan/external").status_code, 404)

    def test_missing_metrics_are_null_and_confirmed_zero_stays_zero(self):
        item = self.client.get("/publications").json()["items"][0]
        self.assertIsNone(item["likes_count"])
        self.db.add(PublicationSnapshot(post_id="own", likes_count=0, reactions_count=8, status="available")); self.db.commit()
        item = self.client.get("/publications").json()["items"][0]
        self.assertEqual(item["likes_count"], 0)
        self.assertEqual(item["reactions_count"], 8)
        self.assertIsNone(item["shares_count"])

    def test_reactions_use_provider_type_counts_without_requesting_profiles(self):
        post_id = "123_456"
        self.db.add(MetaPost(id=post_id, title="Publicación", source="Facebook", published_at="hoy"))
        self.db.commit()
        payload = {
            alias: {"summary": {"total_count": count}}
            for alias, count in {"reaction_total": 122, "reaction_like": 118,
                                 "reaction_love": 3, "reaction_wow": 1, "reaction_care": 0}.items()
        }
        payload["shares"] = {"count": 9}
        with patch("app.api.v1.publications.settings.META_PAGE_ACCESS_TOKEN", "fixture-token"), \
             patch.object(publications, "graph_get", return_value=payload) as graph:
            result = self.client.get(f"/publications/johan/{post_id}/reactions")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {
            "total": 122, "by_type": {"LIKE": 118, "LOVE": 3, "WOW": 1, "CARE": 0},
            "shares_count": 9, "status": "available",
        })
        graph.assert_called_once()
        self.assertEqual(graph.call_args.args, (post_id, "fixture-token"))
        self.assertIn("reactions.type(CARE).limit(0).summary(total_count).as(reaction_care)", graph.call_args.kwargs["fields"])

    def test_unknown_reaction_counts_remain_undisclosed(self):
        post = MetaPost(id="123_457", title="Publicación", source="Facebook", published_at="hoy")
        self.db.add(post)
        self.db.add(PublicationSnapshot(post_id=post.id, reactions_count=5))
        self.db.commit()
        with patch.object(publications, "graph_get", return_value={
            "reaction_total": {"summary": {"total_count": 6}},
            "reaction_like": {"summary": {"total_count": 4}},
        }):
            current = publications.publication_reactions(self.db, post, "fixture-token")
        self.assertEqual(current, {"total": 6, "by_type": {"LIKE": 4}, "shares_count": None, "status": "partial"})
        with patch.object(publications, "graph_get", side_effect=GraphAPIError({"code": 200})):
            saved = publications.publication_reactions(self.db, post, "fixture-token")
        self.assertEqual(saved, {"total": 5, "by_type": {}, "shares_count": None, "status": "unavailable"})

    def test_instagram_reactions_are_the_confirmed_likes_including_zero(self):
        post_id = "IG_123"
        self.db.add(MetaPost(id=post_id, title="Publicación", source="Instagram", published_at="hoy", likes_count=0))
        self.db.add(PublicationSnapshot(post_id=post_id, likes_count=0))
        self.db.commit()
        with patch.object(publications, "graph_get") as graph:
            response = self.client.get(f"/publications/johan/{post_id}/reactions")
        self.assertEqual(response.json(), {"total": 0, "by_type": {"LIKE": 0}, "shares_count": None, "status": "available"})
        graph.assert_not_called()
        item = self.client.get("/publications", params={"network": "Instagram"}).json()["items"][0]
        self.assertEqual(item["reactions_count"], 0)
        self.assertIsNone(item["shares_count"])

    def test_reaction_history_saves_only_confirmed_counts_and_keeps_existing_metadata(self):
        self.db.add_all([
            PublicationSnapshot(post_id="own", reactions_count=0),
            MetaPost(id="123_401", title="Facebook", published_at="hoy", source="Facebook"),
            MetaPost(id="123_402", title="Sin permiso", published_at="hoy", source="Facebook"),
            MetaPost(id="123_403", title="Totales de Facebook", published_at="hoy", source="Facebook"),
            MetaPost(id="IG_401", title="Instagram", published_at="hoy", source="Instagram", likes_count=0),
            MetaPost(id="IG_402", title="Conteo guardado", published_at="hoy", source="Instagram", likes_count=5),
            PublicationSnapshot(post_id="123_401", shares_count=7, reactions_json=json.dumps({"views": {"count": 21}})),
        ])
        self.db.commit()
        read = {
            "401": (200, {"like_count": 0}),
            "123_401": (200, {"reaction_total": {"summary": {"total_count": 5}},
                              "reaction_like": {"summary": {"total_count": 5}}, "shares": {"count": 9}}),
            "123_402": (400, {"error": {"code": 100}}),
            "123_403": (200, {}),
            "123_402/reactions": (400, {"error": {"code": 100}}),
            "123_403/reactions": (200, {"summary": {"total_count": 0}}),
        }
        progress = MagicMock()
        with patch.object(publication_reaction_history, "graph_get_batch", side_effect=lambda queries, _: [read[node] for node, _ in queries]) as batch:
            result = publication_reaction_history.recover_reaction_history(self.db, "fixture-token", progress)
        self.assertEqual((result["status"], result["posts_updated"], result["posts_pending"]), ("partial", 3, 1))
        asked = {node for call in batch.call_args_list for node, _ in call.args[0]}
        self.assertEqual(asked, set(read))
        self.assertEqual(progress.call_args.kwargs["completed"], 4)
        self.assertEqual(self.db.get(PublicationSnapshot, "IG_401").likes_count, 0)
        self.assertEqual(self.db.get(PublicationSnapshot, "123_403").reactions_count, 0)
        self.assertIsNone(self.db.get(PublicationSnapshot, "123_402"))
        snapshot = self.db.get(PublicationSnapshot, "123_401")
        self.assertEqual(snapshot.shares_count, 7)
        self.assertEqual(json.loads(snapshot.reactions_json), {"views": {"count": 21},
                                                             "reaction_breakdown": {"total": 5, "by_type": {"LIKE": 5}}})

    def test_reaction_history_commits_successes_and_stops_at_a_provider_limit(self):
        self.db.add(PublicationSnapshot(post_id="own", reactions_count=1))
        self.db.add_all(MetaPost(id=f"123_{index}", title="Facebook", published_at="hoy", source="Facebook") for index in range(3))
        self.db.commit()
        replies = [(200, {"reaction_total": {"summary": {"total_count": 8}}}), (429, {"error": {"code": 32}})]
        with patch.object(publication_reaction_history, "BATCH_SIZE", 2), \
             patch.object(publication_reaction_history, "graph_get_batch", return_value=replies) as batch:
            result = publication_reaction_history.recover_reaction_history(self.db, "fixture-token", MagicMock())
        batch.assert_called_once()
        self.assertEqual(self.db.get(PublicationSnapshot, "123_0").reactions_count, 8)
        self.assertIsNone(self.db.get(PublicationSnapshot, "123_1"))
        self.assertIsNone(self.db.get(PublicationSnapshot, "123_2"))
        self.assertEqual((result["status"], result["posts_updated"], result["posts_pending"]), ("partial", 1, 2))
        self.assertIn("límite de consultas", result["detail"])

    def test_analytics_covers_all_filtered_posts_and_uses_only_recorded_counts(self):
        post_id = "123_499"
        self.db.add_all([
            MetaPost(id=post_id, title="Barrio", message="Otro contenido original", source="Facebook",
                     published_at="hoy", created_time="2026-12-01T10:00:00Z", total_comments=2),
            MetaPost(id="IG_analytics", title="Instagram", message="Contenido original", source="Instagram",
                     published_at="hoy", created_time="2026-12-01T01:00:00Z", total_comments=0),
            PublicationSnapshot(post_id="own", reactions_count=20, likes_count=15, shares_count=0),
            PublicationSnapshot(post_id=post_id, reactions_count=12, likes_count=3, shares_count=4,
                                reactions_json=json.dumps({"reaction_breakdown": {"total": 12, "by_type": {"LIKE": 3, "LOVE": 6, "CARE": 3}}})),
            PublicationSnapshot(post_id="IG_analytics", likes_count=0),
            PublicationSnapshot(post_id="external", reactions_count=999),
        ])
        self.db.commit()

        with patch.object(publications, "graph_get") as graph:
            response = self.client.get("/publications/analytics")
        graph.assert_not_called()
        self.assertEqual(response.status_code, 200)
        analysis = response.json()
        page = self.client.get("/publications", params={"limit": 1}).json()
        self.assertEqual(analysis["publications"], 3)
        self.assertEqual(analysis["publications"], page["total"])
        self.assertEqual(analysis["totals"], {"reactions": 32, "comments": 14, "shares": 4})
        self.assertEqual(analysis["known_posts"], {"reactions": 3, "comments": 3, "shares": 2})
        self.assertEqual(analysis["reaction_types"], {"LIKE": 18, "LOVE": 6, "CARE": 3})
        self.assertEqual(analysis["unclassified_reactions"], 5)
        self.assertEqual(analysis["reaction_posts"], 2)
        self.assertEqual(analysis["monthly"], [
            {"month": "2026-11", "totals": {"reactions": 20, "comments": 12, "shares": 0}},
            {"month": "2026-12", "totals": {"reactions": 12, "comments": 2, "shares": 4}},
        ])
        self.assertEqual([post["id"] for post in analysis["top_posts"]], ["own", post_id])
        self.assertEqual([row["publications"] for row in analysis["by_network"]], [2, 1])

        filtered = self.client.get("/publications/analytics", params={"search": " original ", "network": "Instagram"}).json()
        self.assertEqual(filtered["publications"], 1)
        self.assertEqual(filtered["totals"], {"reactions": 0, "comments": 0, "shares": None})
        self.assertEqual(filtered["known_posts"]["shares"], 0)
        self.assertEqual(filtered["top_posts"], [])
        empty = self.client.get("/publications/analytics", params={"search": "sin coincidencias"}).json()
        self.assertEqual(empty["publications"], 0)
        self.assertEqual(empty["totals"], dict.fromkeys(("reactions", "comments", "shares")))

    def test_date_filters_match_the_list_and_charts_in_colombia(self):
        fixtures = [
            ("before_week", "2026-11-23T04:59:59Z", "hoy", "Facebook", None),
            ("monday", "2026-11-23T05:00:00Z", "hoy", "Facebook", None),
            ("legacy", None, "24 nov 2026", "Instagram", "2026-11"),
            ("sunday", "2026-11-30T04:59:59Z", "hoy", "Facebook", None),
            ("month_end", "2026-12-01T04:59:59Z", "hoy", "Facebook", "2026-12"),
            ("next_month", "2026-12-01T05:00:00Z", "hoy", "Facebook", None),
            ("month_only", None, "hoy", "Facebook", "2026-11"),
            ("unknown", None, "hoy", "Facebook", None),
        ]
        self.db.add_all(MetaPost(id=post_id, title="Parque", source=source, created_time=stamp,
                                 published_at=label, month_key=month, total_comments=1)
                        for post_id, stamp, label, source, month in fixtures)
        self.db.commit()

        def filtered(start, end, expected, *, network="all", limit=20, offset=0):
            params = {"search": "parque", "network": network, "date_from": start, "date_to": end}
            page = self.client.get("/publications", params={**params, "limit": limit, "offset": offset}).json()
            analytics = self.client.get("/publications/analytics", params=params).json()
            self.assertEqual(page["total"], expected)
            self.assertEqual(analytics["publications"], expected)
            self.assertEqual(analytics["totals"]["comments"], expected)
            return [row["id"] for row in page["items"]], analytics

        month_ids, month = filtered("2026-11-01", "2026-11-30", 5)
        self.assertEqual(set(month_ids), {"before_week", "monday", "legacy", "sunday", "month_end"})
        self.assertEqual(len(month["daily"]), 5)

        week_ids, week = filtered("2026-11-23", "2026-11-29", 3, limit=1, offset=1)
        self.assertEqual(week_ids, ["monday"])
        self.assertEqual([row["day"] for row in week["daily"]], ["2026-11-23", "2026-11-24", "2026-11-29"])
        self.assertEqual(filtered("2026-11-23", "2026-11-29", 1, network="Instagram")[0], ["legacy"])
        self.assertEqual(filtered("2026-11-30", "2026-11-30", 1)[0], ["month_end"])

    def test_comparison_uses_calendar_periods_and_matches_analytics_totals(self):
        fixtures = [
            ("dec_sunday", "2025-12-29T04:59:59Z", "Facebook", 4),
            ("dec_monday", "2025-12-29T05:00:00Z", "Facebook", 6),
            ("jan_sunday", "2026-01-05T04:59:59Z", "Instagram", 8),
            ("jan_monday", "2026-01-05T05:00:00Z", "Facebook", 7),
            ("undated", None, "Facebook", 9),
        ]
        self.db.add_all(MetaPost(id=post_id, title="Parque central", source=source, created_time=stamp,
                                 published_at="hoy", total_comments=comments)
                        for post_id, stamp, source, comments in fixtures)
        self.db.add_all([
            PublicationSnapshot(post_id="dec_sunday", reactions_count=5, likes_count=2, shares_count=0),
            PublicationSnapshot(post_id="dec_monday", reactions_count=10, likes_count=7, shares_count=3),
            PublicationSnapshot(post_id="jan_sunday", likes_count=0),
            ObservedPost(id="other-park", source_id="jorge-gechem", title="Parque", created_time="2025-12-29T05:00:00Z", total_comments=1000),
        ])
        self.db.commit()

        def compare(unit, periods, network="all"):
            response = self.client.get("/publications/analytics/compare", params={
                "unit": unit, "periods": periods, "network": network, "search": "parque",
            })
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["unit"], unit)
            return response.json()["periods"]

        weeks = compare("week", "2026-W02,2026-W01,2025-W52")
        self.assertEqual([row["key"] for row in weeks], ["2025-W52", "2026-W01", "2026-W02"])
        self.assertEqual([row["publications"] for row in weeks], [1, 2, 1])
        self.assertEqual((weeks[1]["date_from"], weeks[1]["date_to"]), ("2025-12-29", "2026-01-04"))
        self.assertEqual(weeks[1]["totals"], {"reactions": 10, "comments": 14, "shares": 3})
        self.assertEqual(weeks[1]["known_posts"], {"reactions": 2, "comments": 2, "shares": 1})
        self.assertEqual(weeks[0]["totals"]["shares"], 0)
        self.assertIsNone(weeks[2]["totals"]["reactions"])
        for row in weeks:
            single = self.client.get("/publications/analytics", params={
                "search": "parque", "date_from": row["date_from"], "date_to": row["date_to"],
            }).json()
            self.assertEqual(row["totals"], single["totals"])

        months = compare("month", "2026-01,2025-12")
        self.assertEqual([row["totals"]["comments"] for row in months], [10, 15])
        days = compare("day", "2026-01-03,2026-01-04", network="Instagram")
        self.assertEqual([row["publications"] for row in days], [0, 1])
        self.assertIsNone(days[0]["totals"]["reactions"])
        self.assertEqual(days[1]["totals"]["reactions"], 0)

    def test_capture_saves_aggregate_reactions_for_analytics_and_invalidates_changed_counts(self):
        post_id = "123_498"
        post = MetaPost(id=post_id, title="Publicación", source="Facebook", published_at="hoy")
        self.db.add(post)
        self.db.add(PublicationSnapshot(post_id=post_id, reactions_json=json.dumps({"items": [{"id": "existing"}]})))
        self.db.commit()
        payload = {
            alias: {"summary": {"total_count": count}}
            for alias, count in {"reaction_total": 36, "reaction_like": 32, "reaction_haha": 3, "reaction_love": 1}.items()
        }
        payload["shares"] = {"count": 0}
        views = {"data": [{"name": "post_media_view", "values": [{"value": 99}]}]}
        with patch.object(publications, "graph_get", side_effect=[payload, views]) as graph:
            self.assertEqual(publications.capture_metrics(self.db, post_id, "fixture-token"), [])
        self.assertEqual(graph.call_count, 2)
        snapshot = self.db.get(PublicationSnapshot, post_id)
        metadata = json.loads(snapshot.reactions_json)
        self.assertEqual(metadata["reaction_breakdown"], {"total": 36, "by_type": {"LIKE": 32, "HAHA": 3, "LOVE": 1}})
        self.assertEqual(metadata["items"], [{"id": "existing"}])
        self.assertEqual(metadata["views"]["count"], 99)
        self.assertEqual(snapshot.shares_count, 0)
        self.assertEqual(publications.publication_reactions(self.db, post, None)["status"], "available")

        fallback = [GraphAPIError({"code": 200}), {"summary": {"total_count": 40}},
                    {"summary": {"total_count": 33}}, {"shares": {"count": 0}}, views]
        with patch.object(publications, "graph_get", side_effect=fallback):
            self.assertEqual(publications.capture_metrics(self.db, post_id, "fixture-token"), [])
        self.assertNotIn("reaction_breakdown", json.loads(snapshot.reactions_json))
        updated = publications.publication_analytics(self.db, search="Publicación")
        self.assertEqual(updated["reaction_types"], {"LIKE": 33})
        self.assertEqual(updated["unclassified_reactions"], 7)

    def test_comments_are_paginated_with_exact_returned_names_and_parent(self):
        first = self.client.get("/publications/johan/own", params={"limit": 1}).json()
        last = self.client.get("/publications/johan/own", params={"limit": 1, "offset": 2}).json()
        self.assertEqual(first["comments"][0]["author"], "Nombre entregado")
        self.assertEqual(first["comments"][0]["likes_count"], 0)
        self.assertEqual(last["comments"][0]["parent_content"], "Comentario original")
        self.assertEqual(first["captured_comments"], 3)
        self.assertEqual(first["comments_total"], 3)
        self.assertFalse(last["comments_has_more"])
        self.assertEqual(self.client.get("/publications/johan/own", params={"search": "solo critica"}).json()["comments_total"], 1)

    def test_stored_author_without_id_is_visible_and_name_filter_preserves_coverage(self):
        post = self.db.get(MetaPost, "own")
        rows = json.loads(post.raw_comments_json)
        rows.extend([
            {"id": "d", "author": "Nombre de captura antigua", "content": "Un comentario guardado"},
            {"id": "e", "author": "Nombre restringido", "author_is_protected": True, "content": "Otro comentario"},
        ])
        post.raw_comments_json = json.dumps(rows)
        self.db.commit()

        result = self.client.get("/publications/johan/own", params={"named_only": True, "limit": 1, "offset": 1}).json()
        self.assertEqual((result["captured_comments"], result["named_comments"], result["comments_total"]), (5, 2, 2))
        self.assertEqual(result["comments"][0]["author"], "Nombre de captura antigua")
        self.assertFalse(result["comments"][0]["author_is_protected"])
        search = self.client.get("/publications/johan/own", params={"search": "nombre restringido"}).json()
        self.assertEqual(search["comments_total"], 0)

    def test_post_comment_keeps_author_if_video_edge_omits_it(self):
        post = {"id": "123_456", "attachments": {"data": [{"media_type": "video", "target": {"id": "456"}}]}}
        original = {"id": "456_78", "from": {"id": "900", "name": "Nombre entregado"},
                    "permalink_url": "https://www.facebook.com/123/posts/456?comment_id=78"}
        video = {"id": "456_78", "like_count": 2}
        with patch.object(facebook_graph, "read_comments", side_effect=[([original], 1), ([video], 1)]):
            comments, total = facebook_graph.read_post_comments(post, "fixture-token")
        self.assertEqual(total, 1)
        self.assertEqual(comments, [{**original, "like_count": 2}])

    def test_cover_recovers_from_meta_and_reuses_the_cached_original(self):
        post_id = "123_456"
        self.db.add(MetaPost(id=post_id, title="Publicación de prueba", source="Facebook", published_at="hoy",
                             cover_image="https://scontent.fbcdn.net/expired.jpg"))
        self.db.commit()
        response = BytesIO()
        Image.new("RGB", (640, 400), "green").save(response, format="PNG")
        response.seek(0)
        response.headers = Message()
        response.headers["Content-Type"] = "image/png"
        fresh_url = "https://scontent.fbcdn.net/fresh.jpg"

        with TemporaryDirectory() as directory, \
             patch.object(post_images, "COVERS", Path(directory) / "covers"), \
             patch.object(post_images, "THUMBNAILS", Path(directory) / "thumbnails"), \
             patch("app.api.v1.publications.settings.META_PAGE_ACCESS_TOKEN", "fixture-token"), \
             patch.object(post_images, "graph_get", return_value={"id": post_id, "full_picture": fresh_url}) as graph, \
             patch.object(post_images._cover_opener, "open", return_value=response) as download:
            thumbnail = self.client.get(f"/publications/johan/{post_id}/cover", params={"thumbnail": True})
            original = self.client.get(f"/publications/johan/{post_id}/cover")
            self.assertEqual(thumbnail.status_code, 200)
            self.assertEqual(thumbnail.headers["content-type"], "image/jpeg")
            self.assertEqual(original.status_code, 200)
            with Image.open(BytesIO(thumbnail.content)) as image:
                self.assertEqual(image.size, (480, 300))
            with Image.open(BytesIO(original.content)) as image:
                self.assertEqual(image.size, (640, 400))
            graph.assert_called_once_with(post_id, "fixture-token", fields="id,full_picture")
            download.assert_called_once()
            self.assertEqual(download.call_args.args[0].full_url, fresh_url)

    def test_cover_from_an_unexpected_host_is_not_downloaded(self):
        self.db.add(MetaPost(id="IG_123", title="Video de prueba", source="Instagram", published_at="hoy"))
        self.db.commit()
        with patch("app.api.v1.publications.settings.META_PAGE_ACCESS_TOKEN", "fixture-token"), \
             patch.object(post_images, "graph_get", return_value={
                 "id": "123", "media_type": "VIDEO", "thumbnail_url": "https://unrelated.invalid/photo.jpg"
             }) as graph, patch.object(post_images._cover_opener, "open") as download:
            response = self.client.get("/publications/johan/IG_123/cover")
        self.assertEqual(response.status_code, 404)
        graph.assert_called_once_with("123", "fixture-token", fields="id,media_type,media_url,thumbnail_url")
        download.assert_not_called()

    def test_names_and_negative_opinions_are_not_bot_evidence(self):
        data = self.client.get("/publications/johan/own").json()
        self.assertTrue(all(r["automation"]["status"] == "insufficient_data" for r in data["comments"]))
        self.assertEqual(self.client.get("/publications/johan/own", params={"signals_only": "true"}).json()["comments_total"], 0)
        rows = [{"id": str(i), "author": "Mismo nombre", "content": "Mensaje diferente " + str(i)} for i in range(20)]
        self.assertTrue(all(not r["signals"] for r in comment_signals(rows).values()))

    def test_repeated_text_is_only_a_review_signal(self):
        rows = [{"id": str(i), "content": "Este texto es idéntico en varios comentarios"} for i in range(3)]
        signals = comment_signals(rows)
        self.assertTrue(all(value["status"] == "review" for value in signals.values()))
        self.assertTrue(all("no confirman" in value["explanation"] for value in signals.values()))

    def test_profile_permission_rejection_is_visible_and_keeps_previous_capture(self):
        with patch.object(publications, "graph_get", side_effect=GraphAPIError({"code": 10})):
            result = publications.sync_external(self.db, "jorge-gechem", lambda **kw: None)
        source = self.db.get(PublicationSource, "jorge-gechem")
        self.assertEqual(source.status, "missing_permissions")
        self.assertIn("10", source.detail)
        self.assertEqual(result["posts_updated"], 0)
        self.assertIsNotNone(self.db.get(ObservedPost, "external"))

    def test_wrong_identity_is_not_imported(self):
        with patch.object(publications, "graph_get", return_value={"id": "wrong", "name": "Otra persona"}) as remote:
            publications.sync_external(self.db, "jorge-gechem", lambda **kw: None)
        self.assertEqual(remote.call_count, 1)
        self.assertEqual(self.db.get(PublicationSource, "jorge-gechem").status, "identity_mismatch")

    def test_empty_reaction_identities_do_not_erase_reaction_counts(self):
        def counts(node, token, **params):
            return {"summary": {"total_count": 12 if params.get("type") == "LIKE" else 20}} if node.endswith('/reactions') else {"shares": {"count": 3}}
        with patch.object(publications, "graph_get", side_effect=counts), patch.object(publications, "iter_connection", return_value=iter([{"data": []}])):
            publications.capture_metrics(self.db, "own", "test-token", identities=True)
        data = self.client.get("/publications/johan/own").json()
        self.assertEqual(data["reactions_count"], 20)
        self.assertEqual(data["likes_count"], 12)
        self.assertEqual(data["reaction_people"], [])

    def test_confirmed_zero_views_are_preserved_in_capture(self):
        from app.services.meta_posts import post_metric_values
        def metrics(node, token, **params):
            if node.endswith('/insights'):
                return {'data': [{'name': 'post_media_view', 'values': [{'value': 0}]}]}
            if node.endswith('/reactions'):
                return {'summary': {'total_count': 40}}
            return {'shares': {'count': 1}}
        with patch.object(publications, 'graph_get', side_effect=metrics):
            publications.capture_metrics(self.db, 'own', 'test')
        result = post_metric_values(self.db.get(MetaPost, 'own'), self.db.get(PublicationSnapshot, 'own'))
        self.assertEqual(result['views_count'], 0)
        self.assertEqual(result['views_status'], 'available')

    def test_empty_insights_are_unavailable_and_keep_last_view_capture(self):
        from app.services.meta_posts import post_metric_values
        self.db.add(PublicationSnapshot(post_id='own', reactions_json=json.dumps({'views': {'count': 27}})))
        self.db.commit()
        def metrics(node, token, **params):
            return {'data': []} if node.endswith('/insights') else {'summary': {'total_count': 40}}
        with patch.object(publications, 'graph_get', side_effect=metrics):
            publications.capture_metrics(self.db, 'own', 'test')
        result = post_metric_values(self.db.get(MetaPost, 'own'), self.db.get(PublicationSnapshot, 'own'))
        self.assertEqual(result['views_count'], 27)
        self.assertEqual(result['views_status'], 'unavailable')

    def test_metrics_permission_failure_preserves_previous_counts(self):
        self.db.add(PublicationSnapshot(post_id="own", likes_count=9, status="available")); self.db.commit()
        with patch.object(publications, "graph_get", side_effect=GraphAPIError({"code": 200})), patch.object(publications, "iter_connection", side_effect=GraphAPIError({"code": 200})):
            publications.capture_metrics(self.db, "own", "test-token", identities=True)
        data = self.client.get("/publications/johan/own").json()
        self.assertEqual(data["likes_count"], 9)
        self.assertEqual(data["reaction_people_status"], "unavailable")

    def test_sync_acknowledges_immediately_and_deduplicates(self):
        with patch.object(meta_sync_jobs._executor, "submit") as worker:
            first = self.client.post("/meta/sync-live")
            second = self.client.post("/meta/sync-live")
        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.status_code, 202)
        self.assertEqual(first.json()["id"], second.json()["id"])
        self.assertTrue(second.json()["already_running"])
        worker.assert_called_once()
        self.assertEqual(self.client.get("/meta/sync-jobs/" + first.json()["id"]).json()["status"], "queued")

    def test_source_and_post_sync_are_separate_scopes(self):
        with patch.object(meta_sync_jobs._executor, "submit"):
            source = self.client.post("/publications/sources/jorge-gechem/sync").json()
            post = self.client.post("/publications/johan/own/refresh").json()
        self.assertEqual(source["scope"], "source:jorge-gechem")
        self.assertEqual(post["scope"], "post:johan:own")
        self.assertNotEqual(source["id"], post["id"])

    def test_reaction_history_uses_a_durable_deduplicated_job(self):
        with patch.object(meta_sync_jobs._executor, "submit") as worker:
            first = self.client.post("/publications/johan/reaction-history")
            second = self.client.post("/publications/johan/reaction-history")
        self.assertEqual(first.status_code, 202)
        self.assertEqual(first.json()["scope"], meta_sync_jobs.REACTION_HISTORY_SCOPE)
        self.assertEqual(first.json()["id"], second.json()["id"])
        worker.assert_called_once()

    def test_restart_recovers_interrupted_jobs(self):
        with patch.object(meta_sync_jobs._executor, "submit") as submit:
            job = meta_sync_jobs.start_job(self.db)
            meta_sync_jobs.recover_jobs(self.db)
            self.assertEqual(submit.call_count,2)
        row = self.db.get(MetaSyncJob, job["id"])
        self.assertEqual(row.status, "queued")
        self.assertEqual(row.active_key,'connected')

    def test_fast_capture_does_not_call_ai_or_wait_for_cover_downloads(self):
        with patch('sync_live_service.sync_facebook_live_posts') as facebook, patch('sync_live_service.sync_instagram_publications') as instagram:
            result = meta_sync_jobs._connected_sync(self.db, lambda **value: None)
        self.assertFalse(facebook.call_args.kwargs["classify_cases"])
        self.assertFalse(facebook.call_args.kwargs["analyze_comments"])
        self.assertFalse(facebook.call_args.kwargs["cache_covers"])
        self.assertFalse(instagram.call_args.kwargs["cache_covers"])
        self.assertEqual(facebook.call_args.kwargs["max_posts"], 12)
        self.assertTrue(result["analysis_deferred"])

    def test_invalid_requests_and_authentication(self):
        self.assertEqual(self.client.get('/publications',params={"limit": 0}).status_code,422)
        self.assertEqual(self.client.get('/publications/analytics', params={"network": "Other"}).status_code, 422)
        for path in ('/publications', '/publications/analytics'):
            self.assertEqual(self.client.get(path, params={"date_from": "2026-02-30"}).status_code, 422)
            self.assertEqual(self.client.get(path, params={"date_from": "2026-12-01", "date_to": "2026-11-30"}).status_code, 422)
        for periods in ('2026-W01,2026-W01', '2026-W01,2026-W54'):
            self.assertEqual(self.client.get('/publications/analytics/compare', params={"unit": "week", "periods": periods}).status_code, 422)
        self.assertEqual(self.client.get('/publications',params={"source_id":"unknown"}).status_code,404)
        self.assertEqual(self.client.post('/publications/johan/unknown/refresh').status_code,404)
        app = FastAPI(); app.include_router(router); app.include_router(meta_router)
        app.dependency_overrides[get_db] = lambda: self.db
        with TestClient(app) as client:
            self.assertEqual(client.get('/publications').status_code,401)
            self.assertEqual(client.get('/publications/analytics').status_code,401)
            self.assertEqual(client.get('/publications/analytics/compare', params={"unit": "month", "periods": "2026-10,2026-11"}).status_code, 401)
            self.assertEqual(client.get('/publications/johan/own/cover').status_code,401)
            self.assertEqual(client.get('/publications/johan/own/reactions').status_code,401)
            self.assertEqual(client.post('/publications/johan/reaction-history').status_code,401)
            self.assertEqual(client.post('/meta/sync-live').status_code,401)

    def test_csv_exports_only_captured_comments_and_escapes_spreadsheet_formulas(self):
        rows = publications.parse_rows(self.db.get(MetaPost, "own").raw_comments_json)
        rows[0]["author"] = "=FAKEFORMULA()"
        self.db.get(MetaPost, "own").raw_comments_json = json.dumps(rows)
        self.db.commit()
        response = self.client.get('/publications/johan/own/comments.csv')
        self.assertEqual(response.status_code, 200)
        self.assertIn("'=FAKEFORMULA()", response.text)
        self.assertIn("Comentario original", response.text)
        self.assertNotIn("Otra fuente", response.text)

    def test_bot_endpoint_does_not_assign_probability_from_criticism_or_missing_metadata(self):
        from app.services.ai_classifier import AIClassifierService
        classifier = AIClassifierService.__new__(AIClassifierService)
        response = classifier.detect_bot("Corruptos, no hacen nada, se roban la plata", {})
        self.assertIsNone(response["is_bot"])
        self.assertIsNone(response["bot_probability"])
        self.assertFalse(response["probability_available"])
        self.assertEqual(response["status"], "insufficient_data")

    def test_console_encoding_does_not_rollback_created_case(self):
        from app.models.case import Case
        from sync_live_service import sync_facebook_live_posts
        def legacy_console(*values, **kwargs):
            ' '.join(str(value) for value in values).encode('cp1252')
        remote = {"id": "safe-post", "message": "Reporte", "created_time": "2026-11-13T10:00:00+0000"}
        comments = [{"id": "safe-comment", "message": "Necesitamos reparar esta calle", "from": {"id": "u", "name": "Nombre \U0001f512"}}]
        with patch('sync_live_service.iter_connection', return_value=iter([{"data": [remote]}])), \
             patch('sync_live_service.read_post_comments', return_value=(comments, 1)), \
             patch('sync_live_service.download_and_cache_cover', return_value=None), \
             patch('sync_live_service.ai_classifier.classify_comment', return_value={"category": "General"}), \
             patch('sync_live_service.settings.META_PAGE_ACCESS_TOKEN', 'test_token_for_local_unit_tests'), \
             patch('builtins.print', side_effect=legacy_console):
            sync_facebook_live_posts(self.db, max_posts=1, analyze_comments=False)
        self.assertEqual(self.db.query(Case).count(), 1)
        self.assertIsNotNone(self.db.get(MetaPost, 'safe-post'))


if __name__ == '__main__':
    unittest.main()
