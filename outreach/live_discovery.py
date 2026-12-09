"""Interactive discovery for the dashboard: keywords in, filtered and drafted creators out, inside a time budget.

Same pipeline as `outreach.cli run --provider bluesky`, bounded so one request fits a serverless function limit.
"""
import os
import re
import time
from . import db
from .discovery import bluesky
from .enrichment import enrich
from .filtering import classify
from .personalization import generate

MAX_TERMS = 3
MAX_TERM_LENGTH = 64
MAX_LIMIT = 25
AI_DRAFTS = 3          # LLM drafts per search; the rest get the labelled offline draft
DEADLINE = 38          # seconds for discovery; the function limit is 60
AI_DEADLINE = 50       # stop starting LLM calls after this
HANDLE_CANDIDATES = 5  # search results checked for an exact handle match


def is_handle(term):
    """bsky handles are dotted domains with no spaces, e.g. savannah.dev or name.bsky.social."""
    return bool(re.fullmatch(r'[a-z0-9-]+(\.[a-z0-9-]+)+', term.lower()))


def parse_terms(raw):
    """Split comma/newline separated input; accept @handles and bsky.app profile links as handles."""
    if not isinstance(raw, str): raise ValueError('Enter at least one keyword or handle')
    terms = []
    for part in re.split(r'[,\n]', raw):
        term = part.strip()
        link = re.search(r'bsky\.app/profile/([^/?#\s]+)', term)
        if link: term = link.group(1)
        term = term.lstrip('@').strip()
        if not term: continue
        if len(term) > MAX_TERM_LENGTH: raise ValueError(f'Keep each keyword under {MAX_TERM_LENGTH} characters')
        if term.lower() not in (t.lower() for t in terms): terms.append(term)
    if not terms: raise ValueError('Enter at least one keyword or handle')
    if len(terms) > MAX_TERMS: raise ValueError(f'Use at most {MAX_TERMS} keywords per search')
    return terms


def run(raw_query, limit, campaign, source=bluesky, clock=time.monotonic):
    terms = parse_terms(raw_query)
    try: limit = int(limit)
    except (TypeError, ValueError): raise ValueError('Limit must be a number') from None
    if not 1 <= limit <= MAX_LIMIT: raise ValueError(f'Limit must be 1–{MAX_LIMIT}')
    start = clock()
    found, truncated, missing = [], False, []
    handles = [t for t in terms if is_handle(t)]
    keywords = [t for t in terms if t not in handles]

    def keep(p):
        nonlocal truncated
        p = classify(enrich(p))
        db.save_profile(p)
        found.append(p)
        truncated = clock() - start > DEADLINE
        return truncated

    # A pasted handle means that one account: search it, keep only the exact match.
    for handle in handles:
        match = next((p for p in source(HANDLE_CANDIDATES, queries=[handle])
                      if p.get('handle', '').lower() == handle.lower()), None)
        if match is None: missing.append(handle)   # no such account: fall back to a keyword search
        elif keep(match): break
    keywords += missing
    if keywords and not truncated:
        for p in source(limit, queries=keywords):
            if p['id'] in {x['id'] for x in found}: continue
            if keep(p): break
    db.event('live_discovery', f'terms={terms!r} requested={limit} fetched={len(found)} truncated={truncated}')

    drafted = ai_drafted = ai_attempts = 0
    use_llm = bool(os.getenv('LLM_API_KEY'))
    focus = ', '.join(terms)
    with db.connect() as c:
        current = {r['profile_id']: r for r in c.execute(
            'SELECT profile_id, approved, focus FROM messages WHERE campaign_id=?', (campaign,))}
    for p in (x for x in found if x['filter_status'] == 'passed'):
        made = False
        old = current.get(p['id'])
        # An approved draft is the reviewer's decision: keep it. Otherwise write for this search.
        if old and (old['approved'] or old['focus'] == focus): continue
        overwrite = old is not None
        # The cap counts attempts, not successes: it bounds request time when the provider is slow or down.
        if use_llm and ai_attempts < AI_DRAFTS and clock() - start < AI_DEADLINE:
            ai_attempts += 1
            try:
                made = generate(p, campaign, 'llm', overwrite, terms, attempts=1, timeout=12)
                ai_drafted += int(made)
            except ValueError as e:
                db.event('generation_error', f'{p["id"]}: {e}')
        if not made:
            made = generate(p, campaign, 'offline', overwrite, terms)
        drafted += int(made)

    passed = [p for p in found if p['filter_status'] == 'passed']
    return {'terms': terms, 'requested': limit, 'checked': len(found), 'truncated': truncated,
            'qualified': len(passed), 'with_email': sum(p['email'] != 'Not Found' for p in passed),
            'drafted': drafted, 'ai_drafted': ai_drafted, 'ids': [p['id'] for p in found],
            'handles_not_found': missing, 'seconds': round(clock() - start, 1)}
