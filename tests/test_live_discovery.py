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
    def fake_llm(p, attempts=4, timeout=70):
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
