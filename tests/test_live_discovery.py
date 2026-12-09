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
