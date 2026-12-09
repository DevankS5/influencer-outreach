"""Live dashboard discovery, with a synthetic source instead of the network."""
import pytest
from outreach import db, live_discovery
from outreach.discovery import base_record


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_PATH', str(tmp_path / 'live.sqlite3'))
    monkeypatch.delenv('LLM_API_KEY', raising=False)
    db.init()


def fake_creator(i, followers=12000):
    p = base_record(f'fixture:{i}', 'Bluesky', f'Creator {i}', f'https://bsky.app/profile/c{i}.invalid',
                    'Synthetic software developer fixture.', followers)
    p.update(engagement_rate=1.5, engagement_sample_size=3,
             recent_posts=[{'uri': f'{i}-{n}', 'text': 'A Python tutorial for software developers',
                            'url': f'https://fixture.invalid/{i}/{n}', 'likes': 100, 'comments': 3, 'reposts': 1,
                            'published_at': '2026-01-01T00:00:00Z'} for n in range(3)])
    return p


def source_of(creators, seen):
    def source(limit, queries):
        seen.append(queries)
        yield from creators[:limit]
    return source


def test_parse_terms_accepts_keywords_handles_and_profile_links():
    assert live_discovery.parse_terms('rust developer, @savannah.dev\nhttps://bsky.app/profile/foo.bsky.social') == \
        ['rust developer', 'savannah.dev', 'foo.bsky.social']
    assert live_discovery.parse_terms('AI, ai, ') == ['AI']


@pytest.mark.parametrize('raw', ['', ' , ', None, 'a,b,c,d', 'x' * 65])
def test_parse_terms_rejects_bad_input(raw):
    with pytest.raises(ValueError):
        live_discovery.parse_terms(raw)


@pytest.mark.parametrize('limit', [0, 26, 'many'])
def test_run_rejects_bad_limits(limit):
    with pytest.raises(ValueError):
        live_discovery.run('python', limit, 'test', source=source_of([], []))


def test_run_filters_saves_and_drafts_offline_without_a_key():
    seen = []
    creators = [fake_creator(1), fake_creator(2), fake_creator(3, followers=200)]
    result = live_discovery.run('python developer', 10, 'test', source=source_of(creators, seen))
    assert seen == [['python developer']]
    assert result['checked'] == 3 and result['qualified'] == 2
    assert result['drafted'] == 2 and result['ai_drafted'] == 0
    assert result['ids'] == ['fixture:1', 'fixture:2', 'fixture:3']
    assert {m['generator'] for m in db.messages('test')} == {'offline-evidence-fallback'}
    assert len(db.profiles()) == 3


def test_run_stops_at_the_deadline():
    ticks = iter(range(0, 1000, 20))
    result = live_discovery.run('python', 10, 'test', source=source_of([fake_creator(i) for i in range(10)], []),
                                clock=lambda: next(ticks))
    assert result['truncated'] and result['checked'] < 10


def test_run_caps_ai_drafts_and_falls_back_to_offline(monkeypatch):
    import outreach.personalization as personalization
    monkeypatch.setenv('LLM_API_KEY', 'test-key')
    calls = []
    def fake_llm(p, attempts=4, timeout=70, focus=None):
        calls.append((attempts, timeout))
        if len(calls) == 2: raise ValueError('provider down')
        return personalization.offline_message(p)
    monkeypatch.setattr(personalization, 'llm_message', fake_llm)
    result = live_discovery.run('python', 6, 'test', source=source_of([fake_creator(i) for i in range(6)], []))
    assert calls == [(1, 12)] * live_discovery.AI_DRAFTS
    assert result['ai_drafted'] == live_discovery.AI_DRAFTS - 1
    assert result['drafted'] == 6
    generators = [m['generator'] for m in db.messages('test')]
    assert sum(g.startswith('llm:') for g in generators) == live_discovery.AI_DRAFTS - 1


@pytest.fixture
def server(monkeypatch):
    import threading
    from http.server import ThreadingHTTPServer
    import outreach.server as srv
    monkeypatch.setattr(srv, '_last_discover', 0.0)
    httpd = ThreadingHTTPServer(('127.0.0.1', 0), srv.make_handler('test'))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{httpd.server_address[1]}'
    httpd.shutdown()


def post(url, body):
    import json, urllib.request, urllib.error
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req) as r: return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read())


def test_discover_endpoint_returns_result_and_refreshed_data(server, monkeypatch):
    real_run = live_discovery.run
    monkeypatch.setattr(live_discovery, 'run', lambda q, limit, campaign: real_run(
        q, limit, campaign, source=source_of([fake_creator(1), fake_creator(2, followers=10)], [])))
    status, body = post(server + '/api/discover', {'query': 'python', 'limit': 5})
    assert status == 200
    assert body['result']['checked'] == 2 and body['result']['qualified'] == 1
    assert {p['id'] for p in body['data']['profiles']} == {'fixture:1', 'fixture:2'}
    assert len(body['data']['messages']) == 1
    status, body = post(server + '/api/discover', {'query': 'python', 'limit': 5})
    assert status == 429


def test_discover_endpoint_rejects_bad_input_and_source_failures(server, monkeypatch):
    import outreach.server as srv
    from outreach.http import APIError
    assert post(server + '/api/discover', {'query': 'a,b,c,d'})[0] == 400
    monkeypatch.setattr(srv, '_last_discover', 0.0)
    def broken(limit, queries):
        raise APIError('GET searchActors failed (Timeout)')
        yield
    real_run = live_discovery.run
    monkeypatch.setattr(live_discovery, 'run', lambda q, limit, campaign: real_run(q, limit, campaign, source=broken))
    status, body = post(server + '/api/discover', {'query': 'python'})
    assert status == 502 and 'retry' in body['error']


def topical_creator():
    p = fake_creator(9)
    p['bio'] = 'Synthetic software developer fixture who teaches kids to code.'
    p['recent_posts'][0]['text'] = 'Release notes for my Python library'
    p['recent_posts'][2]['text'] = 'Running a coding club for teachers at our school this week'
    return p


def test_llm_prompt_carries_search_focus_and_matching_posts_first(monkeypatch):
    import json
    import outreach.personalization as personalization
    sent = {}
    class Reply:
        status_code = 200
        def raise_for_status(self): pass
        def json(self):
            return {'choices': [{'message': {'content': json.dumps(personalization.offline_message(topical_creator()))}}]}
    def fake_post(url, headers=None, json=None, timeout=None):
        sent.update(json); return Reply()
    monkeypatch.setenv('LLM_API_KEY', 'test-key')
    monkeypatch.setattr(personalization.requests, 'post', fake_post)
    personalization.llm_message(topical_creator(), attempts=1, focus=['teacher coding'])
    payload = json.loads(sent['messages'][1]['content'])
    assert payload['search_focus'] == ['teacher coding']
    assert 'teachers' in payload['creator']['posts'][0]['text']
    assert 'search_focus' in sent['messages'][0]['content']


def test_offline_draft_quotes_the_post_matching_the_search():
    from outreach.personalization import offline_message
    m = offline_message(topical_creator(), ['teacher coding'])
    assert 'coding club for teachers' in m['email_body']
    plain = offline_message(topical_creator(), ['kubernetes'])
    assert 'kubernetes' not in plain['email_body'].lower()


def test_regenerate_keeps_the_search_the_draft_was_written_for():
    from outreach.personalization import generate
    p = classify_fixture(topical_creator())
    assert generate(p, 'test', 'offline', focus=['teacher coding'])
    assert generate(p, 'test', 'offline', overwrite=True)
    assert db.messages('test')[0]['focus'] == 'teacher coding'


def classify_fixture(p):
    from outreach.enrichment import enrich
    from outreach.filtering import classify
    p = classify(enrich(p)); db.save_profile(p); return p


def test_new_search_redrafts_unapproved_but_keeps_approved_drafts():
    from outreach.sending import approve
    creators = [fake_creator(1), fake_creator(2)]
    live_discovery.run('python', 5, 'test', source=source_of(creators, []))
    approve('fixture:1', 'test')
    result = live_discovery.run('teacher coding', 5, 'test', source=source_of(creators, []))
    focus = {m['profile_id']: (m['focus'], m['approved']) for m in db.messages('test')}
    assert focus == {'fixture:1': ('python', 1), 'fixture:2': ('teacher coding', 0)}
    assert result['drafted'] == 1
    again = live_discovery.run('teacher coding', 5, 'test', source=source_of(creators, []))
    assert again['drafted'] == 0


def test_init_adds_focus_column_to_an_older_database(tmp_path, monkeypatch):
    import sqlite3
    path = tmp_path / 'old.sqlite3'
    con = sqlite3.connect(path)
    con.execute('CREATE TABLE messages (profile_id TEXT, campaign_id TEXT, subject TEXT, email_body TEXT, dm TEXT, '
                'generator TEXT, approved INTEGER, created_at TEXT, PRIMARY KEY(profile_id,campaign_id))')
    con.commit(); con.close()
    monkeypatch.setenv('DATABASE_PATH', str(path))
    db.init()
    with db.connect() as c:
        assert 'focus' in {r['name'] for r in c.execute('PRAGMA table_info(messages)')}


def handled(i, handle, followers=12000):
    p = fake_creator(i, followers); p['handle'] = handle; return p


def test_pasted_handle_returns_only_the_exact_account():
    seen = []
    same_name = [handled(1, 'savannah-fan.bsky.social', 40), handled(2, 'savannah.dev')]
    result = live_discovery.run('https://bsky.app/profile/savannah.dev', 10, 'test', source=source_of(same_name, seen))
    assert result['ids'] == ['fixture:2'] and result['handles_not_found'] == []
    assert seen == [['savannah.dev']]


def test_unknown_handle_falls_back_to_keyword_search_and_is_reported():
    seen = []
    result = live_discovery.run('node.js, python', 10, 'test',
                                source=source_of([handled(1, 'someone.bsky.social')], seen))
    assert result['handles_not_found'] == ['node.js']
    assert seen == [['node.js'], ['python', 'node.js']]
    assert result['ids'] == ['fixture:1']


def test_handle_and_keyword_results_are_not_double_counted():
    creators = [handled(1, 'savannah.dev'), handled(2, 'other.bsky.social')]
    result = live_discovery.run('savannah.dev, python', 10, 'test', source=source_of(creators, []))
    assert result['ids'] == ['fixture:1', 'fixture:2'] and result['checked'] == 2


def test_review_and_simulate_return_the_refreshed_dataset(server):
    from outreach.personalization import generate
    p = classify_fixture(fake_creator(1)); p['email'] = 'redacted@example.com'; db.save_profile(p)
    generate(p, 'test')
    status, body = post(server + '/api/review', {'id': 'fixture:1', 'approved': True})
    assert status == 200 and body['data']['messages'][0]['approved'] == 1
    status, body = post(server + '/api/simulate', {'id': 'fixture:1'})
    assert body['results'][0]['status'] == 'simulated' and len(body['data']['deliveries']) == 1
