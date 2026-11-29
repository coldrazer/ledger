"""Live updates for the browser (spec item 65). Worker threads publish small events; each open page holds one
Server-Sent Events stream and gets the events for its organization. The last few hundred events are kept so a
page that reconnects (Last-Event-ID) catches up on what it missed."""
import asyncio
import itertools
import threading
from collections import deque

_lock = threading.Lock()
_seq = itertools.count(1)
_buffer: deque = deque(maxlen=500)
_subs: list = []


def publish(org_id: int, kind: str, data: dict):
    with _lock:
        seq = next(_seq)
        ev = (seq, org_id, kind, data)
        _buffer.append(ev)
        subs = list(_subs)
    for org, q, loop in subs:
        if org == org_id:
            try:
                loop.call_soon_threadsafe(q.put_nowait, ev)
            except RuntimeError:
                pass  # that page's loop has closed


def subscribe(org_id: int, last_id: int = 0):
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=1000)
    with _lock:
        for ev in _buffer:
            if ev[0] > last_id and ev[1] == org_id:
                q.put_nowait(ev)
        _subs.append((org_id, q, loop))
    return q


def unsubscribe(q):
    with _lock:
        for s in list(_subs):
            if s[1] is q:
                _subs.remove(s)


def recent(org_id: int, since: int = 0) -> list:
    with _lock:
        return [{"id": s, "type": k, "data": d} for s, o, k, d in _buffer if o == org_id and s > since]
