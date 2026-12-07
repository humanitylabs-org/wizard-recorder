"""Issue 52: transcription keeps up with recording and silence is not an error.

A silent stretch ("No speech detected", 422) is done with no text on the first answer, several stretches are in
flight at once, and a restart re-plans windows that were sent but never finished."""
import asyncio
import io
import math
import os
import sqlite3
import sys
import wave
from contextlib import closing
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_package import run_test  # noqa: E402


def chunk(speech: bool) -> bytes:
    b = io.BytesIO()
    with wave.open(b, 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        amp = 3000 if speech else 0
        w.writeframes(b''.join(int(amp * math.sin(i / 7.0)).to_bytes(2, 'little', signed=True) for i in range(80000)))
    return b.getvalue()


def fake_transcriber(log, delay=0.2):
    state = {'inflight': 0, 'max': 0}

    async def handler(req):
        body = req.content
        pcm = body[body.find(b'RIFF') + 44:]
        loud = any(pcm[i] not in (0,) for i in range(0, min(len(pcm), 64000), 97))
        log.append('speech' if loud else 'silent')
        if not loud:
            return httpx.Response(422, json={'detail': 'No speech detected'})
        state['inflight'] += 1; state['max'] = max(state['max'], state['inflight'])
        await asyncio.sleep(delay)
        state['inflight'] -= 1
        return httpx.Response(200, json={'text': f'words {len(log)}', 'words': [], 'segments': []})
    return handler, state


def patch_client(s, transport):
    real = s.httpx.AsyncClient

    def client(*a, **k):
        k.pop('timeout', None)
        return real(transport=transport)
    s.httpx.AsyncClient = client
    return real


async def upload(c, pattern):
    mid = (await c.post('/api/meetings', json={'title': 'keeps up', 'transcribe': 'window'})).json()['id']
    for seq, speech in enumerate(pattern):
        r = await c.post(f'/api/meetings/{mid}/chunks?source=me&seq={seq}&start_ms={seq * 5000}', content=chunk(speech),
                         headers={'Content-Type': 'audio/wav'})
        assert r.status_code == 200, r.text
    return mid


def test_no_speech_is_an_empty_answer_not_an_error(tmp_path):
    async def test(s, c):
        calls = []

        def silent(req):
            calls.append(req)
            return httpx.Response(422, json={'detail': 'No speech detected'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(silent)) as stt:
            assert await s.stt(stt, chunk(False) * 3) == ''
            assert await s.stt_words(stt, chunk(False)) == {}
        assert len(calls) == 2  # one request each: not split, not retried
    run_test(tmp_path, test)


def test_silent_recording_is_ready_at_once_with_nothing_failed(tmp_path):
    """Four minutes, half of it silent: every window answered once, several at a time, ready right after Stop."""
    async def test(s, c):
        pattern = [(i // 6) % 2 == 0 for i in range(48)]   # 30 s talk, 30 s silence
        mid = await upload(c, pattern)
        await c.post(f'/api/meetings/{mid}/stop', json={'final_seq': {'me': 47}})
        log = []
        handler, state = fake_transcriber(log, delay=1.5)   # slower than the laughter check, like a real one
        real = patch_client(s, httpx.MockTransport(handler))
        try:
            stop = asyncio.Event()
            task = asyncio.create_task(s.transcription_worker(stop))
            for _ in range(600):
                await asyncio.sleep(0.05)
                if (await c.get(f'/api/meetings/{mid}')).json()['status'] == 'ready':
                    break
            stop.set(); await task
        finally:
            s.httpx.AsyncClient = real
        detail = (await c.get(f'/api/meetings/{mid}')).json()
        assert detail['status'] == 'ready'
        segs = (await c.get(f'/api/meetings/{mid}/segments')).json()
        assert segs['transcribe_failed'] == 0 and segs['transcribe_pending'] == 0 and not segs['transcribe_error']
        assert len(log) <= 12 and log.count('silent') >= 3   # each window once, silence never retried
        assert segs['segments'] and all(x['text'].startswith('words') for x in segs['segments'])
        assert 2 <= state['max'] <= s.STT_CONCURRENCY      # several in flight, never more than the limit
        starts = [x['start_ms'] for x in segs['segments']]
        assert starts == sorted(set(starts))
    run_test(tmp_path, test)


def test_restart_replans_windows_that_never_finished(tmp_path):
    async def test(s, c):
        mid = await upload(c, [True] * 18)   # 90 s of talk -> three windows
        await c.post(f'/api/meetings/{mid}/stop', json={'final_seq': {'me': 17}})
        first, second = s.claim_window(), s.claim_window()
        assert first and second and second['start_ms'] == first['end_ms']
        log = []
        handler, _ = fake_transcriber(log, delay=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as stt:
            await s.run_window(stt, second)          # the later one finished, the first never did (restart)
        with closing(s.db()) as db:
            assert db.execute('SELECT COUNT(*) FROM segments WHERE meeting_id=?', (mid,)).fetchone()[0] == 1
            s.rewind_claims(db)
            db.execute("UPDATE chunks SET state='pending' WHERE state='running'")
            assert db.execute('SELECT cursor_ms FROM tx_window WHERE meeting_id=?', (mid,)).fetchone()[0] == first['start_ms']
            assert db.execute('SELECT COUNT(*) FROM segments WHERE meeting_id=?', (mid,)).fetchone()[0] == 0
            assert db.execute('SELECT COUNT(*) FROM tx_claims').fetchone()[0] == 0
        real = patch_client(s, httpx.MockTransport(handler))
        try:
            stop = asyncio.Event()
            task = asyncio.create_task(s.transcription_worker(stop))
            for _ in range(200):
                await asyncio.sleep(0.05)
                if (await c.get(f'/api/meetings/{mid}')).json()['status'] == 'ready':
                    break
            stop.set(); await task
        finally:
            s.httpx.AsyncClient = real
        segs = (await c.get(f'/api/meetings/{mid}/segments')).json()['segments']
        spans = [(x['start_ms'], x['end_ms']) for x in segs]
        assert spans[0][0] == 0 and spans[-1][1] == 90000
        assert all(a[1] == b[0] for a, b in zip(spans, spans[1:]))   # no gap, no overlap
    run_test(tmp_path, test)
