"""The deployed nodriver browser worker with timing probes on its research path.

python research_probe_worker.py <extension dir> <trace.jsonl> <socket>

Started by research_breakdown.py on a socket, Chrome profile and Xvfb of its own, so the production
worker is never touched. Every probe appends {"t": unix time, "ev": ...} to the trace file.
"""
import asyncio, functools, json, sys, time

sys.path.insert(0, sys.argv[1])
TRACE = open(sys.argv[2], 'a', buffering=1)
SOCKET = sys.argv[3]

import worker  # noqa: E402
from research import images, jobs  # noqa: E402


def log(ev, **data):
    TRACE.write(json.dumps({'t': time.time(), 'ev': ev, **data}, ensure_ascii=False) + '\n')


def around(cls, name, kind, describe=lambda self, a: {}, result=lambda r: {}):
    original = getattr(cls, name)

    @functools.wraps(original)
    async def measured(self, *a, **kw):
        key = f'{kind}-{time.monotonic_ns()}'
        log(kind + '_start', key=key, **describe(self, a))
        try:
            value = await original(self, *a, **kw)
        except BaseException as error:
            log(kind + '_end', key=key, ok=False, error=f'{type(error).__name__}: {error}'[:200])
            raise
        log(kind + '_end', key=key, **result(value))
        return value
    setattr(cls, name, measured)


around(jobs.Job, 'run', 'job', lambda s, a: {'queries': [q for q, _ in s.wanted], 'open': s.open},
       lambda r: {'status': r.get('status'), 'reason': r.get('reason'), 'chars': len(r.get('text') or '')})
around(jobs.Job, '_search', 'search', lambda s, a: {'attempt': a[0], 'engine': a[1], 'query': a[2]})
around(jobs.Job, '_crawl', 'crawl', lambda s, a: {'url': a[0]['url'], 'source': a[0]['id']})
around(jobs.Job, '_deliver', 'deliver')
around(jobs.Job, '_fetch_image', 'image', lambda s, a: {'url': a[0]})
around(images.ResearchImages, 'settle', 'image_settle', lambda s, a: {'timeout': a[0]})

_page = jobs.Job._page


def page(self, source, result):
    before = len(self.passages.text)
    _page(self, source, result)
    log('page', source=source['id'], ok=bool(result.get('ok')), chars=len(result.get('text') or ''),
        words=self.words, passages_before=before, passages_after=len(self.passages.text), reason=self.reason)
jobs.Job._page = page

_add_search = jobs.Job.add_search


def add_search(self, query, engine):
    log('add_search', query=query, engine=engine)
    return _add_search(self, query, engine)
jobs.Job.add_search = add_search

_close_stream = jobs.Job.close_stream


def close_stream(self):
    log('close_stream')
    return _close_stream(self)
jobs.Job.close_stream = close_stream

_init = jobs.ResearchConnection.__init__


def init(self, service, send, *a, **kw):
    async def logged_send(frame):
        if isinstance(frame, dict):
            log('frame', type=frame.get('type'), phase=frame.get('phase'),
                chars=len(frame.get('prefix') or frame.get('text') or ''))
        return await send(frame)
    _init(self, service, logged_send, *a, **kw)
jobs.ResearchConnection.__init__ = init

asyncio.run(worker.server_main(SOCKET))
