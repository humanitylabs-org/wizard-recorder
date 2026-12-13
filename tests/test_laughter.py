"""Laughter markers in transcripts (issue 34, on for everyone; its switch was removed).

Runs the real detector (YAMNet on LiteRT) on synthetic clips (tests/fixtures/laughter/SOURCES.md) and replays what the
box's real Transcriber answered for them.
"""
import asyncio
import io
import json
import shutil
import subprocess
import sys
import wave
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
from test_package import run_test  # noqa: E402

FIX = Path(__file__).resolve().parent / 'fixtures' / 'laughter'
needs_ffmpeg = pytest.mark.skipif(not shutil.which('ffmpeg'), reason='ffmpeg decodes the FLAC fixtures')


def pcm(name):
    return subprocess.run(['ffmpeg', '-v', 'error', '-i', str(FIX / f'{name}.flac'), '-ac', '1', '-ar', '16000',
                           '-f', 's16le', '-'], capture_output=True, check=True).stdout


def wav(raw):
    b = io.BytesIO()
    with wave.open(b, 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(raw)
    return b.getvalue()


def truth(name):
    return [(k, a * 1000, b * 1000) for k, a, b in json.loads((FIX / f'{name}.truth.json').read_text())]


def overlaps(found, k_a_b):
    _, a, b = k_a_b
    return found['start_ms'] < b and found['end_ms'] > a


@needs_ffmpeg
def test_detector_finds_each_laugh_and_nothing_else():
    import laughter
    found = laughter.detect(pcm('two_people_laughing'))
    laughs = [t for t in truth('two_people_laughing') if t[0] == 'laugh']
    assert len(found) == 3
    for f, t in zip(found, laughs):
        assert overlaps(f, t), (f, t)
        assert abs(f['start_ms'] - t[1]) < 600 and abs(f['end_ms'] - t[2]) < 600
    assert [f['marker'] for f in found] == ['haha', 'haha', 'hahaha']   # 1.9 s, 1.3 s, 5.2 s
    cough = next(t for t in truth('two_people_laughing') if t[0] == 'cough')
    assert not any(overlaps(f, cough) for f in found)
    assert laughter.detect(pcm('no_laughter')) == []      # speech, a cough and water noise
    only = laughter.detect(pcm('laughter_only'))
    assert [f['marker'] for f in only] == ['hahaha'] and overlaps(only[0], truth('laughter_only')[0])


def test_mark_places_markers_between_words():
    import laughter
    words = [{'word': ' Honestly,', 'start_ms': 10100, 'end_ms': 10600}, {'word': ' I', 'start_ms': 10900, 'end_ms': 11000},
             {'word': ' think', 'start_ms': 11000, 'end_ms': 11400}, {'word': ' we', 'start_ms': 13100, 'end_ms': 13300},
             {'word': ' should.', 'start_ms': 13300, 'end_ms': 13600}]
    text, marks = laughter.mark(words, [{'start_ms': 1600, 'end_ms': 2800, 'marker': 'haha'}], offset_ms=10000)
    assert text == 'Honestly, I think haha we should.'
    assert marks == [{'text': 'haha', 'start_ms': 11600, 'end_ms': 12800}]
    # Whisper writing the laugh itself ("Ha ha") inside the laugh becomes the one marker, not "Ha ha haha".
    words2 = words[:3] + [{'word': ' Ha', 'start_ms': 11700, 'end_ms': 11900}, {'word': ' ha.', 'start_ms': 12000, 'end_ms': 12300}] + words[3:]
    assert laughter.mark(words2, [{'start_ms': 1600, 'end_ms': 2800, 'marker': 'haha'}], 10000)[0] == 'Honestly, I think haha we should.'
    # A stretch with no speech outside the laugh: Whisper's guessed word goes, only the marker stays.
    text, marks = laughter.mark([{'word': ' Yeah.', 'start_ms': 2890, 'end_ms': 3530}],
                                [{'start_ms': 862, 'end_ms': 4938, 'marker': 'hahaha'}])
    assert text == 'hahaha' and marks[0]['start_ms'] == 862
    assert laughter.mark([], [{'start_ms': 0, 'end_ms': 900, 'marker': 'haha'}])[0] == 'haha'


def fake_transcriber(name, calls):
    verbose = json.loads((FIX / f'{name}.transcriber.json').read_text())

    def handler(request):
        body = request.content.decode('latin-1')
        calls.append(body)
        if 'verbose_json' in body:
            return httpx.Response(200, json=verbose)
        return httpx.Response(200, json={'text': verbose['text']})
    return handler


@needs_ffmpeg
def test_without_laughter_is_identical_to_plain_transcription(tmp_path):
    async def test(s, c):
        calls = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake_transcriber('no_laughter', calls))) as stt:
            text, marks = await s.stt_marked(stt, wav(pcm('no_laughter')), 0)
        assert marks is None and len(calls) == 1 and 'verbose_json' not in calls[0]
        assert text == ('Good morning. Can you hear me alright? Yes, loud and clear. Shall we start with the roadmap? '
                        'Sure. The first item is the release schedule for next month. I think we can ship it on the 14th.')
    run_test(tmp_path, test)


@needs_ffmpeg
def test_uploaded_clip_gets_markers_with_their_own_timing(tmp_path):
    """The full path a box runs: upload -> 30 s chunks -> transcription worker -> segments API."""
    async def test(s, c):
        calls = []
        clips = {'two_people_laughing': None, 'laughter_only': None}
        for name in clips:
            m = (await c.post('/api/meetings', json={'title': name})).json()
            r = await c.post(f"/api/meetings/{m['id']}/chunks", params={'source': 'me', 'seq': 0, 'start_ms': 0},
                             content=wav(pcm(name)), headers={'Content-Type': 'audio/wav'})
            assert r.status_code == 200, r.text
            clips[name] = m['id']
            transport = httpx.MockTransport(fake_transcriber(name, calls))
            real = httpx.AsyncClient

            def client(*a, **k):
                k.pop('timeout', None)
                return real(transport=transport)
            s.httpx.AsyncClient = client
            try:
                stop = asyncio.Event()
                task = asyncio.create_task(s.transcription_worker(stop))
                for _ in range(200):
                    await asyncio.sleep(0.05)
                    if (await c.get(f"/api/meetings/{m['id']}/segments")).json()['segments']:
                        break
                stop.set(); await task
            finally:
                s.httpx.AsyncClient = real
        segs = (await c.get(f"/api/meetings/{clips['two_people_laughing']}/segments")).json()['segments']
        assert segs[0]['text'] == ('So I told the board we should create a new club for the dark deal. haha That is the '
                                   'funniest thing I have heard all week. Honestly, I think... haha We should do it anyway. '
                                   'hahaha Okay, let us move on to the budget. The budget is fine.')
        assert [m['text'] for m in segs[0]['marks']] == ['haha', 'haha', 'hahaha']
        assert (segs[0]['start_ms'], segs[0]['end_ms']) == (0, 29237)          # the words' segment keeps its timing
        only = (await c.get(f"/api/meetings/{clips['laughter_only']}/segments")).json()['segments']
        assert len(only) == 1 and only[0]['text'] == 'hahaha'
        assert 500 <= only[0]['start_ms'] < only[0]['end_ms'] <= 5300             # the laugh's own timing
        detail = (await c.get(f"/api/meetings/{clips['laughter_only']}")).json()
        assert detail['segments'][0]['marks'] == only[0]['marks']
    run_test(tmp_path, test)


def test_switch_is_gone_and_its_stored_value_is_cleared(tmp_path):
    (tmp_path / 'switches.json').write_text(json.dumps({'laughter-markers': False}))

    async def test(s, c):
        import wizard_switches
        assert 'laughter-markers' not in {x['id'] for x in wizard_switches.switches_doc()['switches']}
        assert not (tmp_path / 'switches.json').exists()
    run_test(tmp_path, test)


@needs_ffmpeg
def test_an_old_off_value_no_longer_drops_the_markers(tmp_path):
    (tmp_path / 'switches.json').write_text(json.dumps({'laughter-markers': False}))

    async def test(s, c):
        calls = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake_transcriber('two_people_laughing', calls))) as stt:
            text, marks = await s.stt_marked(stt, wav(pcm('two_people_laughing')), 0)
        assert [m['text'] for m in marks] == ['haha', 'haha', 'hahaha'] and 'hahaha' in text
    run_test(tmp_path, test)


def test_whispers_own_laugh_word_is_not_written_twice():
    """A laughter-only stretch where Whisper wrote its own laugh word ~0.5 s before the detected laugh (tester, PR 41)."""
    import laughter
    for word, marker in [(' Hahaha.', 'hahaha'), (' Hahahaha!', 'haha')]:
        laughs = [{'start_ms': 1000, 'end_ms': 4000 if marker == 'hahaha' else 2200, 'marker': marker}]
        words = [{'word': word, 'start_ms': 10000, 'end_ms': 10450}]
        text, marks = laughter.mark(words, laughs, 10000)
        assert text == marker and marks == [{'text': marker, 'start_ms': 11000, 'end_ms': laughs[0]['end_ms'] + 10000}]


def test_laughter_only_segment_takes_the_laughs_timing(tmp_path):
    async def test(s, c):
        assert s._segment_span(10000, 15000, 'hahaha', [{'text': 'hahaha', 'start_ms': 11000, 'end_ms': 14000}]) == (11000, 14000)
    run_test(tmp_path, test)


def test_a_laugh_word_far_from_any_laugh_and_real_words_stay():
    import laughter
    words = [{'word': ' He', 'start_ms': 0, 'end_ms': 300}, {'word': ' said', 'start_ms': 300, 'end_ms': 600},
             {'word': ' haha', 'start_ms': 600, 'end_ms': 900}, {'word': ' once.', 'start_ms': 900, 'end_ms': 1200},
             {'word': ' Then', 'start_ms': 5000, 'end_ms': 5300}, {'word': ' stop.', 'start_ms': 7000, 'end_ms': 7300}]
    text, _ = laughter.mark(words, [{'start_ms': 5500, 'end_ms': 6500, 'marker': 'haha'}], 0)
    assert text == 'He said haha once. Then haha stop.'


def text_only_transcriber(name, calls):
    """The Voice service's answer (issue 62): it ignores response_format/timestamp_granularities and sends text only."""
    verbose = json.loads((FIX / f'{name}.transcriber.json').read_text())

    def handler(request):
        calls.append(request.content.decode('latin-1'))
        return httpx.Response(200, json={'text': verbose['text'], 'provider': 'cloud', 'model': 'x', 'partial': False})
    return handler


SENTENCES = ['So I told the board we should create a new club for the dark deal.',
             'That is the funniest thing I have heard all week.', 'Honestly, I think...', 'We should do it anyway.',
             'Okay, let us move on to the budget.', 'The budget is fine.']


@needs_ffmpeg
@pytest.mark.parametrize('speaker_labels_on', [True, False])
def test_markers_without_word_timings_keep_every_word(tmp_path, caplog, speaker_labels_on):
    """Issue 62: a transcriber with no word timings still gets laughter markers, with the switch on or off, and the
    spoken words are all kept (before, the off path wrote only 'haha haha hahaha' and the on path skipped the laughs)."""
    (tmp_path / 'switches.json').write_text(json.dumps({'speaker-labels': speaker_labels_on}))

    async def test(s, c):
        calls = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(text_only_transcriber('two_people_laughing', calls))) as stt:
            text, marks, words = await s.stt_segment(stt, wav(pcm('two_people_laughing')), 60000)
            await s.stt_segment(stt, wav(pcm('two_people_laughing')), 90000)
        assert [m['text'] for m in marks] == ['haha', 'haha', 'hahaha']
        assert marks[0]['start_ms'] > 60000                                  # absolute, like every other mark
        assert words is None                                                  # no made-up word timings are stored
        # Every sentence is kept, in order, and markers only ever sit between sentences.
        assert text.replace('hahaha', '').replace('haha', '').split() == ' '.join(SENTENCES).split()
        assert text == ('So I told the board we should create a new club for the dark deal. haha That is the funniest '
                        'thing I have heard all week. haha Honestly, I think... hahaha We should do it anyway. Okay, '
                        'let us move on to the budget. The budget is fine.')
        # Said once per run, not once per stretch.
        assert sum('sends no word timings' in r.getMessage() for r in caplog.records) == 1
    run_test(tmp_path, test)


@needs_ffmpeg
def test_speaker_labels_on_with_word_timings_places_markers_between_words(tmp_path):
    (tmp_path / 'switches.json').write_text(json.dumps({'speaker-labels': True}))

    async def test(s, c):
        calls = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake_transcriber('two_people_laughing', calls))) as stt:
            text, marks, words = await s.stt_segment(stt, wav(pcm('two_people_laughing')), 0)
            off_text, off_marks = await s.stt_marked(stt, wav(pcm('two_people_laughing')), 0)
        assert (text, marks) == (off_text, off_marks)                        # the same transcript as with the switch off
        assert [m['text'] for m in marks] == ['haha', 'haha', 'hahaha'] and words
    run_test(tmp_path, test)


def test_timed_pieces_use_segments_then_sentences():
    import laughter
    assert laughter.timed_pieces({'text': 'a b', 'words': [{'word': ' a', 'start': 0.5, 'end': 1.0}]}, 1000, 9000) == \
        [{'word': ' a', 'start_ms': 1500, 'end_ms': 2000}]
    segs = {'text': 'One. Two.', 'segments': [{'start': 0.0, 'end': 2.0, 'text': ' One.'},
                                                 {'start': 4.0, 'end': 6.0, 'text': ' Two.'}]}
    assert laughter.timed_pieces(segs, 1000, 9000) == [{'word': ' One.', 'start_ms': 1000, 'end_ms': 3000},
                                                       {'word': ' Two.', 'start_ms': 5000, 'end_ms': 7000}]
    assert laughter.mark(laughter.timed_pieces(segs, 1000, 9000), [{'start_ms': 2500, 'end_ms': 3500, 'marker': 'haha'}],
                         1000)[0] == 'One. haha Two.'
    assert laughter.timed_pieces({'text': 'Hi there. Bye!'}, 0, 1400) == [
        {'word': ' Hi there.', 'start_ms': 0, 'end_ms': 969}, {'word': ' Bye!', 'start_ms': 969, 'end_ms': 1400}]
    assert laughter.timed_pieces({'text': '  '}, 0, 1000) == [] and laughter.timed_pieces({}, 0, 1000) == []
