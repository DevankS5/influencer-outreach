import json
import os
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from .config import ROOT
from .db import profiles, messages, connect
from .sending import approve, send
from .personalization import generate
from . import live_discovery


_last_generate=0.0
_last_discover=0.0


def make_handler(campaign, token=''):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, data, status=200, content_type='application/json'):
            raw=data if isinstance(data,bytes) else json.dumps(data).encode()
            self.send_response(status); self.send_header('Content-Type',content_type)
            self.send_header('Content-Length',str(len(raw))); self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Referrer-Policy','no-referrer'); self.end_headers(); self.wfile.write(raw)
        def snapshot(self):
            with connect() as c: ds=[dict(r) for r in c.execute('SELECT * FROM deliveries WHERE campaign_id=?',(campaign,))]
            return {'profiles':profiles(),'messages':messages(campaign),'deliveries':ds,'campaign':campaign}
        def allowed(self):
            return not token or secrets.compare_digest(self.headers.get('Authorization',''),'Bearer '+token)
        def do_GET(self):
            if urlparse(self.path).path=='/':
                return self.reply((ROOT/'web/index.html').read_bytes(),content_type='text/html; charset=utf-8')
            if urlparse(self.path).path=='/health': return self.reply({'ok':True})
            if not self.allowed(): return self.reply({'error':'Enter dashboard token'},401)
            if urlparse(self.path).path=='/api/data':
                return self.reply(self.snapshot())
            return self.reply({'error':'Not found'},404)
        def do_POST(self):
            if not self.allowed(): return self.reply({'error':'Unauthorized'},401)
            # No CORS; reject cross-origin browser mutations, including on loopback.
            origin=self.headers.get('Origin')
            if origin and urlparse(origin).netloc!=self.headers.get('Host'): return self.reply({'error':'Cross-origin request rejected'},403)
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=4096: raise ValueError('Invalid request length')
                data=json.loads(self.rfile.read(length))
                # Mutations return the refreshed dataset: one round trip, and no dependence on which instance serves a later GET.
                if self.path=='/api/review': approve(data['id'],campaign,bool(data.get('approved',True))); return self.reply({'ok':True,'data':self.snapshot()})
                if self.path=='/api/simulate': return self.reply({'results':send(campaign,profile_id=data.get('id')),'data':self.snapshot()})
                if self.path=='/api/discover':
                    # ponytail: per-instance cooldown; each search makes ~10-30 public Bluesky calls.
                    global _last_discover
                    if time.monotonic()-_last_discover<8: return self.reply({'error':'One search every few seconds, please retry shortly.'},429)
                    _last_discover=time.monotonic()
                    try: result=live_discovery.run(data.get('query'),data.get('limit',15),campaign)
                    except RuntimeError as e: return self.reply({'error':'Bluesky search failed, please retry: '+str(e)[:120]},502)
                    # Return the refreshed data too: on serverless the next GET may reach another instance.
                    return self.reply({'result':result,'data':self.snapshot()})
                if self.path=='/api/generate':
                    # ponytail: per-instance cooldown keeps a public demo from draining the LLM quota;
                    # use a shared rate limiter if this is ever multi-tenant.
                    global _last_generate
                    if time.monotonic()-_last_generate<4: return self.reply({'error':'One AI draft every few seconds, please retry shortly.'},429)
                    _last_generate=time.monotonic()
                    p=next((p for p in profiles() if p['id']==data['id']),None)
                    if not p: raise ValueError('Unknown profile')
                    if not generate(p,campaign,'llm',overwrite=True): raise ValueError('Only qualified creators get drafts')
                    return self.reply({'ok':True,'data':self.snapshot()})
                return self.reply({'error':'Not found'},404)
            except (ValueError,KeyError,TypeError) as e: return self.reply({'error':str(e)},400)
        def log_message(self, fmt,*args): pass
    return Handler


def serve(campaign):
    host=os.getenv('HOST','127.0.0.1'); token=os.getenv('DASHBOARD_TOKEN','')
    if host not in ('127.0.0.1','localhost','::1') and len(token)<24:
        raise ValueError('A DASHBOARD_TOKEN of at least 24 characters is required for non-loopback binding')
    Handler=make_handler(campaign, token)
    print(f'Dashboard running on {host}:{os.getenv("PORT","8000")}',flush=True)
    ThreadingHTTPServer((host,int(os.getenv('PORT','8000'))),Handler).serve_forever()
