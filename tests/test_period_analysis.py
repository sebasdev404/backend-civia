"""Range, timezone, comparison, spatial coverage and reaction evidence; no external calls."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch, MagicMock
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from app.core.database import Base,get_db
from app.api.v1.auth import get_current_user
from app.api.v1.conversation import router as opinion_router
from app.api.v1.analytics import router as analytics_router
from app.api.v1.incidents import router as map_router
from app.models.meta_post import MetaPost
from app.models.case import Case
from app.models.conversation import CommentAnalysis
from app.models.publication import PublicationSnapshot,MetaSyncJob
from app.services.conversation import context_for,fingerprint,pending_by_post
from app.services.periods import Period,local_date,month_period
from app.services.territorial_analysis import report
from app.services import analytics


class PeriodAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.engine=create_engine('sqlite://',connect_args={'check_same_thread':False},poolclass=StaticPool)
        Base.metadata.create_all(self.engine);self.db=Session(self.engine)
        app=FastAPI()
        for router in (opinion_router,analytics_router,map_router):app.include_router(router,prefix='/api/v1')
        self.actor=SimpleNamespace(id='tester',role='ADMIN',full_name='ISOLATED REVIEWER')
        app.dependency_overrides[get_db]=lambda:self.db
        app.dependency_overrides[get_current_user]=lambda:self.actor
        self.client=TestClient(app)
        self.comments=[
            {'id':'sep','content':'En Neiva, barrio Chapinero hay una fuga','time':'2026-10-01T04:59:59Z'},
            {'id':'oct','content':'En Neiva, Chapinero sigue sin agua','time':'2026-10-01T05:00:00Z'},
            {'id':'unknown','content':'Gracias por responder','time':'hace poco'},
            {'id':'other-city','content':'En Bogotá, el barrio Chapinero necesita atención','time':'20 Oct 2026, 03:00 PM'},
            {'id':'nov','content':'Hola','time':'1 Nov 2026, 09:30 AM'},
        ]
        self.post=MetaPost(id='old',title='Publicación anterior',message='Situación de agua en Neiva',source='Facebook',media_type='image',published_at='2026-01-10',created_time='2026-01-10T12:00:00Z',month_key='2026-01',permalink_url='https://example.invalid/post',raw_comments_json=json.dumps(self.comments),total_comments=5)
        self.db.add(self.post)
        self.db.add(MetaPost(id='new',title='Publicación de octubre',message='Información',source='Facebook',media_type='image',published_at='2026-10-15',created_time='2026-10-15',month_key='2026-10',raw_comments_json='[]',total_comments=0))
        self.db.flush()
        for index,comment in enumerate(self.comments):
            analysis={'stance':'support' if index==0 else 'criticism' if index==1 else 'neutral','emotion':'No determinada','target':'Johan','topic':'Servicios públicos','narrative':'agreement' if index==0 else 'other','explanation':'Fixture reviewed context','confidence':0.9,'needs_review':False}
            self.db.add(CommentAnalysis(post_id='old',comment_id=comment['id'],fingerprint=fingerprint(context_for(self.post),comment,None),result_json=json.dumps(analysis)))
        self.db.add(Case(id='case-oct',title='Solicitud aislada',author='Fixture',source='Facebook',content=self.comments[1]['content'],category='Agua',priority='Media',sentiment='Sin evaluar',location='Chapinero',date_time='1 Oct 2026, 12:00 AM',status='Pendiente',internal_notes='[Post ID]: old\n[Comment ID]: oct'))
        self.db.add(PublicationSnapshot(post_id='new',likes_count=2,reactions_count=5,reactions_json=json.dumps({'status':'partial','items':[{'id':'a','type':'LOVE'},{'id':'a','type':'LOVE'},{'id':'b','type':'ANGRY'}]})))
        self.db.commit()

    def tearDown(self):self.client.close();self.db.close();self.engine.dispose()

    def test_date_parser_and_inclusive_colombian_boundaries(self):
        self.assertEqual(str(local_date('2026-10-01T04:59:59Z')),'2026-09-30')
        self.assertEqual(str(local_date('2026-10-01T05:00:00Z')),'2026-10-01')
        self.assertEqual(str(local_date('8 Abr 2025, 06:30 AM')),'2025-04-08')
        self.assertIsNone(local_date('ayer'));self.assertIsNone(local_date('31 Feb 2026'))
        self.assertTrue(Period('2026-09-30','2026-09-30').contains(self.comments[0]['time']))
        self.assertEqual(str(month_period('2024-02').date_to),'2024-02-29')

    def test_invalid_range_rejected_in_every_module(self):
        for path in ('/conversation','/analytics/overview','/map/reports','/map/incidents'):
            self.assertEqual(self.client.get('/api/v1'+path+'?date_from=2026-11-01&date_to=2026-10-01').status_code,422)
            self.assertEqual(self.client.get('/api/v1'+path+'?date_from=not-a-date').status_code,422)

    def test_recent_comments_on_old_posts_are_included(self):
        data=self.client.get('/api/v1/conversation?date_from=2026-10-01&date_to=2026-10-01&stance=criticism&month=2026-01').json()
        self.assertEqual([r['id'] for r in data['items']],['oct'])
        self.assertEqual(data['summary']['captured'],1);self.assertEqual(data['summary']['stances'],{'criticism':1})
        self.assertEqual(data['period']['unknown_dates'],1)
        options=self.client.get('/api/v1/conversation/posts?date_from=2026-10-01&date_to=2026-10-01').json()
        self.assertEqual([p['id'] for p in options],['old'])

    def test_weekly_and_daily_detail_match_filtered_comments(self):
        data=self.client.get('/api/v1/conversation?date_from=2026-09-30&date_to=2026-10-01').json()
        self.assertEqual([r['date'] for r in data['timeline']['daily']],['2026-09-30','2026-10-01'])
        self.assertEqual(data['timeline']['weekly'][0]['date'],'2026-09-28')
        self.assertEqual(data['timeline']['weekly'][0]['comments'],2)
        self.assertEqual(data['timeline']['weekly'][0]['topics'],{'Servicios públicos':2})

    def test_comparison_supports_multiple_months_and_unknown_dates(self):
        response=self.client.get('/api/v1/conversation/comparison?months=2026-09,2026-10,2026-11')
        self.assertEqual(response.status_code,200,response.text)
        data=response.json();self.assertEqual([r['comments'] for r in data['months']],[1,2,1])
        self.assertEqual(data['months'][0]['support'],1);self.assertEqual(data['months'][1]['criticism'],1)
        self.assertEqual(data['unknown_dates'],1)
        self.assertEqual(self.client.get('/api/v1/conversation/comparison?months=2026-10').status_code,422)
        self.assertEqual(self.client.get('/api/v1/conversation/comparison?months=2026-10,2026-13').status_code,422)

    def test_compare_days_uses_local_dates_and_chronological_order(self):
        response=self.client.get('/api/v1/conversation/comparison?unit=day&periods=2026-10-01,2026-09-30&post_id=old')
        self.assertEqual(response.status_code,200,response.text)
        data=response.json();rows=data['periods']
        self.assertEqual(data['unit'],'day');self.assertNotIn('months',data)
        self.assertEqual([row['key'] for row in rows],['2026-09-30','2026-10-01'])
        self.assertEqual([row['comments'] for row in rows],[1,1])
        self.assertEqual(rows[0]['support'],1);self.assertEqual(rows[1]['criticism'],1)
        self.assertTrue(all(row['date_from']==row['date_to'] for row in rows))
        self.assertEqual(data['unknown_dates'],1)

    def test_compare_complete_iso_weeks_can_cross_month_boundary(self):
        response=self.client.get('/api/v1/conversation/comparison?unit=week&periods=2026-W43,2026-W40&post_id=old')
        self.assertEqual(response.status_code,200,response.text)
        rows=response.json()['periods']
        self.assertEqual([row['key'] for row in rows],['2026-W40','2026-W43'])
        self.assertEqual((rows[0]['date_from'],rows[0]['date_to']),('2026-09-28','2026-10-04'))
        self.assertEqual([row['comments'] for row in rows],[2,1])
        self.assertEqual((rows[0]['support'],rows[0]['criticism']),(1,1))

    def test_iso_week_year_is_not_calendar_year(self):
        from app.services.periods import comparison_period
        period=comparison_period('week','2025-W01')
        self.assertEqual(str(period.date_from),'2024-12-30')
        self.assertEqual(str(period.date_to),'2025-01-05')
        self.assertEqual(str(comparison_period('week','2020-W53').date_to),'2021-01-03')
        with self.assertRaises(ValueError):comparison_period('week','2021-W53')

    def test_comparison_rejects_mixed_types_invalid_dates_and_ambiguous_parameters(self):
        for query in ('unit=week&periods=2026-W00,2026-W01','unit=week&periods=2021-W53,2026-W01',
                      'unit=day&periods=2026-02-30,2026-03-01','unit=day&periods=2026-01,2026-02',
                      'unit=year&periods=2025,2026','unit=day&months=2026-10-01,2026-10-02',
                      'months=2026-09,2026-10&periods=2026-09,2026-10'):
            with self.subTest(query=query):
                self.assertEqual(self.client.get('/api/v1/conversation/comparison?'+query).status_code,422)

    def test_comparison_accepts_one_to_sixty_unique_periods(self):
        from datetime import date, timedelta
        response=self.client.get('/api/v1/conversation/comparison?unit=day&periods=2026-10-01,2026-10-01')
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(len(response.json()['periods']),1)
        self.assertEqual(response.json()['periods'][0]['comments'],1)
        days=','.join(str(date(2026,9,1)+timedelta(days=number)) for number in range(61))
        self.assertEqual(self.client.get('/api/v1/conversation/comparison?unit=day&periods='+days).status_code,422)
        response=self.client.get('/api/v1/conversation/comparison?unit=day&periods='+days.rsplit(',',1)[0])
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(len(response.json()['periods']),60)
        self.assertEqual(sum(row['comments'] for row in response.json()['periods']),3)
        self.assertEqual(self.client.get('/api/v1/conversation/comparison?unit=day&periods=').status_code,422)
        self.assertEqual(self.client.get('/api/v1/conversation/comparison?months=2026-10').status_code,422)

    def test_independent_specific_dates_can_cross_months_and_years(self):
        response=self.client.get('/api/v1/conversation/comparison?unit=day&periods=2026-01-01,2025-01-01,2026-02-01')
        self.assertEqual(response.status_code,200,response.text)
        rows=response.json()['periods']
        self.assertEqual([row['key'] for row in rows],['2025-01-01','2026-01-01','2026-02-01'])
        self.assertEqual([row['comments'] for row in rows],[0,0,0])
        self.assertTrue(all(row['date_from']==row['date_to']==row['key'] for row in rows))

    def test_empty_days_do_not_inherit_counts_from_neighboring_days(self):
        response=self.client.get('/api/v1/conversation/comparison?unit=day&periods=2026-10-02,2026-10-03')
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual([row['comments'] for row in response.json()['periods']],[0,0])

    def test_indicator_period_uses_separate_comment_and_publication_dates(self):
        data=self.client.get('/api/v1/analytics/overview?date_from=2026-10-01&date_to=2026-10-31').json()
        self.assertEqual(data['cases']['total'],1);self.assertEqual(data['capture']['captured_comments'],2)
        self.assertEqual(data['capture']['posts'],1);self.assertEqual(data['contextual']['captured_text_comments'],2)
        self.assertEqual(data['territorial']['captured_mentions'],1)
        self.assertIn('2026-10-01',data['scope'])
        self.assertEqual(sum(r['comments'] for r in data['timeline']['daily']),2)

    def test_map_recovers_captured_mentions_without_old_incident_rows(self):
        data=report(self.db,Period('2026-10-01','2026-10-31'))
        self.assertEqual(len(data['items']),1);point=data['items'][0]
        self.assertEqual(point['source_comment_id'],'oct');self.assertEqual(point['case_id'],'case-oct')
        self.assertEqual(point['date_time'],self.comments[1]['time'])
        self.assertEqual(point['comment_date'],'2026-10-01')
        self.assertEqual(point['location_precision'],'area_reference');self.assertTrue(point['municipality_explicit'])
        self.assertEqual(data['summary']['exact_coordinates_verified'],0)
        self.assertIn('otro municipio',data['unlocated'][0]['reason'])
        self.assertTrue(point['decision_support']);self.assertEqual(self.db.query(Case).count(),1)

    def test_map_unlocated_comments_are_retained_and_paginated(self):
        data=report(self.db,unlocated_limit=1)
        self.assertGreaterEqual(data['unlocated_total'],3);self.assertEqual(len(data['unlocated']),1)
        next_page=report(self.db,unlocated_offset=1,unlocated_limit=1)
        self.assertNotEqual(data['unlocated'][0]['id'],next_page['unlocated'][0]['id'])

    def test_map_timeline_counts_each_mention_and_search_can_find_a_case_code(self):
        self.comments[1]['content'] = 'En Neiva, Chapinero y Las Granjas siguen sin agua'
        self.post.raw_comments_json = json.dumps(self.comments)
        self.db.commit()
        params = {'date_from': '2026-10-01', 'date_to': '2026-10-31', 'search': 'CASE-OCT'}
        data = self.client.get('/api/v1/map/reports', params=params).json()
        self.assertEqual({item['neighborhood'] for item in data['items']}, {'Chapinero', 'Las Granjas'})
        self.assertEqual(data['summary']['located_comments'], 1)
        self.assertEqual(data['summary']['located_mentions'], 2)
        self.assertEqual(data['timeline']['daily'][0]['comments'], 2)
        self.assertEqual(data['timeline']['daily'][0]['topics'], {'Agua': 2})
        self.assertEqual(data['timeline']['daily'][0]['review'], 0)

    def test_analysis_scope_uses_comment_dates_and_persists_range(self):
        self.db.query(CommentAnalysis).delete();self.db.commit()
        plan=list(pending_by_post(self.db,date_from='2026-10-01',date_to='2026-10-01'))
        self.assertEqual([c[0]['id'] for _,_,comments in plan for c in comments],['oct'])
        with patch('app.services.meta_sync_jobs._executor.submit'):
            response=self.client.post('/api/v1/conversation/analysis-jobs',json={'date_from':'2026-10-01','date_to':'2026-10-01'})
        self.assertEqual(response.status_code,202,response.text)
        job=self.db.query(MetaSyncJob).one();filters=json.loads(job.progress_json)['filters']
        self.assertEqual(filters['date_from'],'2026-10-01');self.assertEqual(filters['date_to'],'2026-10-01')

    def test_reactions_default_to_unclassified_and_use_publication_dates(self):
        data=self.client.get('/api/v1/conversation/reactions?date_from=2026-10-01&date_to=2026-10-31').json()
        self.assertEqual(data['total_posts'],1);row=data['items'][0]
        self.assertEqual(row['total'],5);self.assertEqual(row['by_type'],{'LOVE':1,'ANGRY':1,'LIKE':2})
        self.assertEqual(row['support_interpreted'],0);self.assertEqual(row['criticism_interpreted'],0)
        self.assertEqual(row['unclassified'],5)
        self.assertNotIn('items',json.dumps(row['by_type']))

    def test_reaction_review_is_audited_aggregate_and_cannot_overwrite_stale_review(self):
        payload={'mapping':{'LIKE':'support','ANGRY':'criticism'},'reason':'Fixture: contexto de la publicación revisado.','expected_revision':''}
        response=self.client.put('/api/v1/conversation/posts/new/reactions/review',json=payload)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.client.put('/api/v1/conversation/posts/new/reactions/review',json=payload).status_code,409)
        data=self.client.get('/api/v1/conversation/reactions?post_id=new').json()['items'][0]
        self.assertEqual((data['support_interpreted'],data['criticism_interpreted'],data['unclassified']),(2,1,2))
        self.actor.role='OPERADOR'
        self.assertEqual(self.client.put('/api/v1/conversation/posts/new/reactions/review',json={**payload,'expected_revision':response.json()['revision']}).status_code,403)

    def test_inconsistent_reaction_counts_are_not_distributed(self):
        snapshot=self.db.get(PublicationSnapshot,'new');snapshot.reactions_count=1;self.db.commit()
        row=self.client.get('/api/v1/conversation/reactions?post_id=new').json()['items'][0]
        self.assertEqual(row['type_coverage'],'inconsistent');self.assertEqual(row['support_interpreted'],0)
