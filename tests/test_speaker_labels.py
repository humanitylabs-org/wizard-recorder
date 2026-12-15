"""Speaker labels (humanitylabs-org/wizard-recorder#59, switch speaker-labels): diarize on the box, label segments,
rename, show the original again, and a numbers-only self-check on calls. The runtime is faked here; the real
`nemo-speech diarize` run is the e2e in the PR."""
import asyncio
import json
import os
from pathlib import Path
import sys

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))

import speaker_labels as sl  # noqa: E402
from test_package import run_test, wav_bytes  # noqa: E402

def turn(a, b, who):
    return {'start': a, 'end': b, 'speaker': who}


# ---------------------------------------------------------------- pure helpers

def test_speakers_are_numbered_in_order_of_first_word():
    turns, keys = sl.ordered_turns([turn(5, 8, 0), turn(0, 4, 3), turn(9, 12, 0)], 'S')
    assert keys == ['S1', 'S2']
    assert [t['key'] for t in turns] == ['S1', 'S2', 'S2']
    assert turns[0] == {'start_ms': 0, 'end_ms': 4000, 'key': 'S1'}


def test_segment_takes_the_speaker_who_overlaps_most_when_only_one_talks_in_it():
    turns, _ = sl.ordered_turns([turn(0, 3, 'a'), turn(3, 10, 'b')], 'S')
    seg = {'id': 'x', 'source': 'me', 'start_ms': 3000, 'end_ms': 10_000, 'text': 'Hello there. Fine thanks.'}
    assert sl.split_segment(seg, None, turns) == [{'key': 'S2', 'start_ms': 3000, 'end_ms': 10_000, 'text': seg['text']}]
    assert sl.assign([dict(seg, source='me')], {}, {'me': turns})['x'] == [
        {'key': 'S2', 'start_ms': 3000, 'end_ms': 10_000, 'text': seg['text']}]


def test_a_stretch_without_word_timings_is_split_where_the_speaker_changes():
    # wizard-recorder#70: the Voice Service sends text only, so a ~24 s stretch holds both people of a conversation.
    turns, _ = sl.ordered_turns([turn(0.3, 6, 'a'), turn(6.5, 13, 'b'), turn(13.4, 20, 'a'), turn(20.5, 24, 'b')], 'S')
    text = ('I think we should leave early tomorrow morning. Why, is the traffic that bad on a Friday? '
            'It is terrible after eight, trust me on this one. Fine, six thirty then.')
    seg = {'id': 'x', 'source': 'me', 'start_ms': 0, 'end_ms': 24_000, 'text': text}
    pieces = sl.assign([seg], {}, {'me': turns})['x']
    assert [p['key'] for p in pieces] == ['S1', 'S2', 'S1', 'S2']
    assert [p['text'] for p in pieces] == ['I think we should leave early tomorrow morning.',
                                           'Why, is the traffic that bad on a Friday?',
                                           'It is terrible after eight, trust me on this one.', 'Fine, six thirty then.']
    assert ' '.join(p['text'] for p in pieces) == text  # the owner's text is unchanged
    assert pieces[0]['start_ms'] == 0 and pieces[-1]['end_ms'] == 24_000
    assert [p['start_ms'] for p in pieces[1:]] == [6500, 13_400, 20_500]


def test_without_word_timings_a_cut_with_no_sentence_end_nearby_follows_the_speech_time():
    turns, _ = sl.ordered_turns([turn(0, 5, 'a'), turn(5, 10, 'b')], 'S')
    text = ' '.join(f'w{i:02d}' for i in range(20))
    pieces = sl.split_by_speech({'id': 'x', 'start_ms': 0, 'end_ms': 10_000, 'text': text}, turns)
    assert [p['key'] for p in pieces] == ['S1', 'S2']
    assert pieces[0]['text'].split()[-1] in ('w09', 'w10') and ' '.join(p['text'] for p in pieces) == text


def test_without_word_timings_the_cut_follows_voiced_time_not_pauses():
    # Speaker a talks 0-2 s then pauses 6 s inside the same turn; b talks 8-10 s. By turn length a would get 80% of
    # the words; by voiced time (the meter) each gets half.
    turns, _ = sl.ordered_turns([turn(0, 8, 'a'), turn(8, 10, 'b')], 'S')
    text = 'one two three four five six seven eight nine ten'
    seg = {'id': 'x', 'start_ms': 0, 'end_ms': 10_000, 'text': text}
    voiced = lambda a, b: max(0, min(b, 2000) - max(a, 0)) + max(0, min(b, 10_000) - max(a, 8000))  # noqa: E731
    assert [p['text'] for p in sl.split_by_speech(seg, turns, voiced)] == ['one two three four five',
                                                                         'six seven eight nine ten']
    assert [p['text'] for p in sl.split_by_speech(seg, turns)][0] == 'one two three four five six seven eight'


def test_voice_meter_counts_loud_frames_only(tmp_path):
    import wave
    import numpy as np
    rng = np.random.default_rng(70)
    pcm = np.concatenate([rng.normal(0, 30, 16000), rng.normal(0, 3000, 32000), rng.normal(0, 30, 16000)])
    path = tmp_path / 't.wav'
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(pcm.astype(np.int16).tobytes())
    meter = sl.voice_meter(path)
    assert meter(0, 1000) == 0 and meter(1000, 3000) == 2000 and 1900 <= meter(0, 4000) <= 2100


def test_a_transcriber_loop_does_not_push_the_cuts_along():
    # Tester receipt on #70: a small whisper wrote "he said to the universe" over and over in an 18 s stretch; those
    # extra words pushed every cut past the real speaker change.
    assert sl.repeats('he said it he said it he said it ok'.split()) == [False] * 3 + [True] * 6 + [False]
    turns, _ = sl.ordered_turns([turn(0, 5, 'a'), turn(5, 10, 'b')], 'S')
    loop = ' '.join(['he said to the universe,'] * 12)
    text = f'Whatever you think is fine by me. Then {loop} we go.'
    pieces = sl.split_by_speech({'id': 'x', 'start_ms': 0, 'end_ms': 10_000, 'text': text}, turns)
    assert [p['text'] for p in pieces] == ['Whatever you think is fine by me.', text.split('me. ')[1]]


def test_without_word_timings_a_short_interjection_does_not_split():
    turns, _ = sl.ordered_turns([turn(0, 5, 'a'), turn(5.0, 5.4, 'b'), turn(5.4, 10, 'a')], 'S')
    seg = {'id': 'x', 'start_ms': 0, 'end_ms': 10_000, 'text': 'One two three. Four five six seven.'}
    assert sl.split_by_speech(seg, turns) == [{'key': 'S1', 'start_ms': 0, 'end_ms': 10_000, 'text': seg['text']}]


def test_segment_is_split_at_a_speaker_change_its_word_timings_show_and_text_is_kept():
    turns, _ = sl.ordered_turns([turn(0, 2.9, 'a'), turn(3.2, 7, 'b')], 'S')
    text = 'Hello there, how are you? I am fine, thanks a lot.'
    words = [{'word': w, 'start_ms': i * 450, 'end_ms': i * 450 + 400} for i, w in enumerate(
        [' Hello', ' there,', ' how', ' are', ' you?', ' I', ' am', ' fine,', ' thanks', ' a', ' lot.'])]
    # words 0-5 start before 2.9 s (speaker a: Hello..you? and I at 2.25 s); from 3.15 s on: speaker b
    words[5] = {'word': ' I', 'start_ms': 3300, 'end_ms': 3500}
    for i in range(6, 11):
        words[i] = {'word': words[i]['word'], 'start_ms': 3600 + (i - 6) * 500, 'end_ms': 4000 + (i - 6) * 500}
    pieces = sl.split_segment({'id': 'x', 'start_ms': 0, 'end_ms': 7000, 'text': text}, words, turns)
    assert [p['key'] for p in pieces] == ['S1', 'S2']
    assert [p['text'] for p in pieces] == ['Hello there, how are you?', 'I am fine, thanks a lot.']
    assert ' '.join(p['text'] for p in pieces) == text


def test_a_piece_starting_with_the_last_word_of_the_previous_speaker_keeps_the_next_speakers(tmp_path=None):
    # Tester receipt on #59: a 30 s piece started with "hot." (Speaker 1's last word); the whole next line by
    # Speaker 2 and the closing line by Speaker 3 were labelled Speaker 1.
    turns, _ = sl.ordered_turns([turn(55, 60.3, 'a'), turn(61.9, 67.1, 'b'), turn(68, 70.5, 'c')], 'S')
    line2 = ['We', 'could', 'set', 'up', 'a', 'simple', 'rota.', 'Each', 'family', 'takes', 'one', 'week']
    line3 = ['Look', 'next', 'weekend.']
    words = [{'word': ' hot.', 'start_ms': 60000, 'end_ms': 60300}]
    words += [{'word': ' ' + w, 'start_ms': 62000 + i * 400, 'end_ms': 62300 + i * 400} for i, w in enumerate(line2)]
    words += [{'word': ' ' + w, 'start_ms': 68200 + i * 500, 'end_ms': 68600 + i * 500} for i, w in enumerate(line3)]
    text = 'hot. ' + ' '.join(line2) + ' ' + ' '.join(line3)
    pieces = sl.split_segment({'id': 'x', 'start_ms': 60000, 'end_ms': 70000, 'text': text}, words, turns)
    assert [p['key'] for p in pieces] == ['S2', 'S3']
    assert pieces[1]['text'] == 'Look next weekend.'
    assert ' '.join(p['text'] for p in pieces) == text


def test_a_one_word_blip_does_not_split_a_segment():
    turns, _ = sl.ordered_turns([turn(0, 2.0, 'a'), turn(2.0, 2.3, 'b'), turn(2.3, 6, 'a')], 'S')
    words = [{'word': f' w{i}', 'start_ms': i * 400, 'end_ms': i * 400 + 300} for i in range(12)]
    text = ' '.join(f'w{i}' for i in range(12))
    assert len(sl.split_segment({'id': 'x', 'start_ms': 0, 'end_ms': 5000, 'text': text}, words, turns)) == 1


def test_self_check_counts_agreement_with_the_call_tracks_as_numbers_only():
    me, _ = sl.ordered_turns([turn(0, 10, 'm'), turn(20, 30, 'm')], 'M')
    them, _ = sl.ordered_turns([turn(10, 20, 't'), turn(30, 40, 't')], 'T')
    mix, _ = sl.ordered_turns([turn(0, 10, 0), turn(10, 22, 1), turn(22, 30, 0), turn(30, 40, 1)], 'X')
    n = sl.self_check(mix, me, them)
    assert set(n) == {'agreement_pct', 'speakers', 'longest_mixup_s', 'scored_s'}
    assert n['speakers'] == 2
    assert 93 <= n['agreement_pct'] < 100  # 2 s of 40 given to the wrong side
    assert n['longest_mixup_s'] == 2.0


def test_long_tracks_keep_speaker_numbers_across_windows():
    known = []
    first, local = sl.link_window([turn(0, 5, 'a'), turn(5, 9, 'b')], [], 0.0, 0.0, known)
    assert [t['speaker'] for t in first] == ['g1', 'g2'] and known == ['g1', 'g2']
    # next window: enrollment clips of g1 (0-8 s) and g2 (9-17 s), then the window from 19 s; the model happens to
    # call g2 "0" and g1 "1" here, and a third voice appears
    raw = [turn(0.2, 7.8, 1), turn(9.1, 16.9, 0), turn(19.5, 25, 0), turn(25, 30, 2), turn(30, 33, 1)]
    second, _ = sl.link_window(raw, [('g1', 0, 8), ('g2', 9, 17)], 19.0, 600.0, known)
    assert [(round(t['start'], 1), t['speaker']) for t in second] == [(600.5, 'g2'), (606.0, 'g3'), (611.0, 'g1')]


def test_speakers_the_model_hears_as_one_voice_are_merged():
    # wizard-recorder#70: the other person came out as Speakers 2, 3, 5, 6, 7 and 9. Clips side by side: g1, g2, g3
    refs = [('g1', 0, 6), ('g2', 7, 13), ('g3', 14, 20), ('g1', 21, 27), ('g2', 28, 34), ('g3', 35, 41)]
    raw = [turn(0, 6, 0), turn(7, 13, 1), turn(14, 20, 1), turn(21, 27, 0), turn(28, 34, 1), turn(35, 41, 1)]
    assert sl.same_voices(raw, refs) == {'g1': 'g1', 'g2': 'g2', 'g3': 'g2'}
    # distinct voices stay distinct; a clip the model barely hears gives no vote
    raw = [turn(0, 6, 0), turn(7, 13, 1), turn(14, 15, 0), turn(21, 27, 0), turn(28, 34, 1), turn(35, 41, 2)]
    assert sl.same_voices(raw, refs) == {'g1': 'g1', 'g2': 'g2', 'g3': 'g3'}
    # a speaker whose clips sound like two voices is never merged (the review's guard against collapsing two people)
    raw = [turn(0, 6, 0), turn(7, 13, 1), turn(14, 20, 1), turn(21, 27, 0), turn(28, 34, 1), turn(35, 41, 0)]
    assert sl.same_voices(raw, refs) == {'g1': 'g1', 'g2': 'g2', 'g3': 'g3'}


def test_merge_same_voices_rejoins_a_person_split_over_windows(tmp_path):
    import wave
    wav = tmp_path / 'me.wav'
    with wave.open(str(wav), 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(b'\0\0' * 16000 * 60)
    # A talks 0-10 and 30-40 (g1), B talks 10-20 (g2) and, after a window whose link failed, 40-50 as g3
    turns = [turn(0, 10, 'g1'), turn(10, 20, 'g2'), turn(30, 40, 'g1'), turn(40, 50, 'g3')]
    seen = {}

    async def diarize(path, model, work, cancelled):
        import wave as wv
        with wv.open(str(path)) as f:
            seen['seconds'] = f.getnframes() / 16000
        assert Path(path).parent.name == 'voices'
        # the clips come round robin by talk time: g1, g2, g3, g1, (g2 and g3 have one solo stretch each)
        return [turn(0, 6, 'A'), turn(7, 13, 'B'), turn(14, 20, 'B'), turn(21, 27, 'A')]
    real, sl.diarize = sl.diarize, diarize
    try:
        out = asyncio.run(sl.merge_same_voices(wav, turns, Path('m'), tmp_path, lambda: False))
    finally:
        sl.diarize = real
    assert [t['speaker'] for t in out] == ['g1', 'g2', 'g1', 'g2']
    assert seen['seconds'] == 28.0 and not (tmp_path / 'voices').exists()


# ---------------------------------------------------------------- the app

def switch(tmp_path, on):
    (tmp_path / 'switches.json').write_text(json.dumps({'speaker-labels': on}))


async def call_with_segments(s, c, *, call=False):
    m = (await c.post('/api/meetings', json={'title': 'Fixture'})).json()
    mid = m['id']
    for src in (['me', 'them'] if call else ['me']):
        assert (await c.post(f'/api/meetings/{mid}/chunks?source={src}&seq=0&start_ms=0', content=wav_bytes())).status_code == 200
    assert (await c.post(f'/api/meetings/{mid}/stop', json={})).status_code == 200
    with s.db() as db:
        rows = [('a', 'me', 0, 4000, 'Hello there.'), ('b', 'me', 4000, 9000, 'Welcome to the show.'),
                ('c', 'me', 9000, 12000, 'Thanks for having me.')]
        if call:
            rows = [('a', 'me', 0, 4000, 'Hi, it is me.'), ('b', 'them', 4000, 8000, 'Hello from Ana.'),
                    ('c', 'them', 8000, 12000, 'And Ben here.')]
        for i, (sid, src, a, b, text) in enumerate(rows):
            db.execute('INSERT INTO segments(id,meeting_id,source,start_ms,end_ms,text,ord) VALUES (?,?,?,?,?,?,?)',
                       (f'{mid}_{sid}', mid, src, a, b, text, i))
        db.execute("UPDATE meetings SET status='ready' WHERE id=?", (mid,))
    return mid


def fake_runtime(s, tmp_path, turns_for):
    """A model file in place and a diarizer that answers from turns_for(wav path)."""
    p = sl.model_path(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('wb') as f:
        f.truncate(sl.MODEL_SIZE)
    calls = []

    async def diarize(wav, model, work, cancelled):
        if Path(wav).parent.name == 'voices':
            return []  # the same-voice check hears nothing here: no speakers are merged
        calls.append(Path(wav).parent.name)
        return turns_for(Path(wav))
    sl.diarize = diarize
    return calls


def test_switch_off_changes_nothing(tmp_path):
    async def test(s, c):
        mid = await call_with_segments(s, c)
        d = (await c.get(f'/api/meetings/{mid}')).json()
        assert 'speaker_labels' not in d and all('speaker' not in x for x in d['segments'])
        for path in ('', '/cancel', '/view', '/names'):
            assert (await c.post(f'/api/meetings/{mid}/speaker-labels{path}', json={})).status_code == 404
        assert (await c.get(f'/api/meetings/{mid}/speaker-check')).status_code == 404
        assert not (tmp_path / 'speaker-labels').exists()  # no model downloaded or loaded
        import wizard_switches
        sw = next(x for x in wizard_switches.switches_doc()['switches'] if x['id'] == 'speaker-labels')
        assert sw['on'] is False and sw['default'] is False and sw['issues'] == ['humanitylabs-org/wizard-recorder#59']
    switch(tmp_path, False)
    run_test(tmp_path, test)


def test_label_rename_original_export_and_mcp(tmp_path):
    async def test(s, c):
        mid = await call_with_segments(s, c)
        before = (await c.get(f'/api/meetings/{mid}')).json()
        assert before['speaker_labels']['available'] and before['speaker_labels']['state'] == 'idle'
        switch(tmp_path, False)
        original_off = (await c.get(f'/api/meetings/{mid}')).json()['segments']
        switch(tmp_path, True)
        calls = fake_runtime(s, tmp_path, lambda wav: [turn(0, 4.1, 7), turn(4.2, 9, 3), turn(9.1, 12, 7)])
        r = await c.post(f'/api/meetings/{mid}/speaker-labels')
        assert r.status_code == 200 and r.json()['speaker_labels']['state'] == 'queued'
        await s.speakers.job_once()
        d = (await c.get(f'/api/meetings/{mid}')).json()
        assert d['speaker_labels']['state'] == 'done' and calls == ['me']
        assert [x['speaker'] for x in d['segments']] == ['Speaker 1', 'Speaker 2', 'Speaker 1']
        assert [x['text'] for x in d['segments']] == [x['text'] for x in original_off]
        export = (await c.get(f'/api/meetings/{mid}/export.md')).text
        assert '] Speaker 2: Welcome to the show.' in export
        # rename once: every segment of that speaker, kept after a reload
        r = await c.post(f'/api/meetings/{mid}/speaker-labels/names', json={'key': 'S2', 'name': 'Novaire'})
        assert r.status_code == 200
        d = (await c.get(f'/api/meetings/{mid}')).json()
        assert [x['speaker'] for x in d['segments']] == ['Speaker 1', 'Novaire', 'Speaker 1']
        assert {'key': 'S2', 'label': 'Novaire', 'renamed': True} in d['speaker_labels']['speakers']
        mcp = (await c.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
            'name': 'get_transcript', 'arguments': {'id': mid}}})).json()['result']['structuredContent']
        assert mcp['text'].splitlines()[1] == 'Novaire: Welcome to the show.'
        assert mcp['segments'][1]['speaker'] == 'Novaire'
        assert '] Novaire: Welcome' in (await c.get(f'/api/meetings/{mid}/export.md')).text
        # Show original labels: the transcript exactly as before labelling
        r = await c.post(f'/api/meetings/{mid}/speaker-labels/view', json={'original': True})
        assert json.dumps(r.json()['segments']) == json.dumps(original_off)
        assert ('] Me: Welcome' in (await c.get(f'/api/meetings/{mid}/export.md')).text)
        r = await c.post(f'/api/meetings/{mid}/speaker-labels/view', json={'original': False})
        assert r.json()['segments'][1]['speaker'] == 'Novaire'
        assert (await c.get(f'/api/meetings/{mid}/speaker-check')).status_code == 404  # not a call
    switch(tmp_path, True)
    run_test(tmp_path, test)


def test_call_labels_them_and_serves_numbers_only(tmp_path):
    async def test(s, c):
        mid = await call_with_segments(s, c, call=True)

        def turns_for(wav):
            return {'them': [turn(4, 8, 'x'), turn(8.1, 12, 'y')], 'me': [turn(0, 4, 'z')],
                    'mix': [turn(0, 4, 0), turn(4, 8, 1), turn(8.1, 12, 2)]}[wav.parent.name]
        fake_runtime(s, tmp_path, turns_for)
        await c.post(f'/api/meetings/{mid}/speaker-labels')
        await s.speakers.job_once()
        d = (await c.get(f'/api/meetings/{mid}')).json()
        assert [x['speaker'] for x in d['segments']] == ['Me', 'Them 1', 'Them 2']
        n = (await c.get(f'/api/meetings/{mid}/speaker-check')).json()
        assert set(n) == {'agreement_pct', 'speakers', 'longest_mixup_s', 'scored_s', 'checked_at'}
        assert n['agreement_pct'] == 100.0 and n['speakers'] == 3
        assert all(isinstance(v, (int, float)) for v in n.values())
        assert d['speaker_labels']['check']['agreement_pct'] == 100.0
    switch(tmp_path, True)
    run_test(tmp_path, test)


def test_one_remote_person_stays_them(tmp_path):
    async def test(s, c):
        mid = await call_with_segments(s, c, call=True)
        fake_runtime(s, tmp_path, lambda wav: [turn(4, 12, 'x')] if wav.parent.name != 'me' else [turn(0, 4, 'z')])
        await c.post(f'/api/meetings/{mid}/speaker-labels')
        await s.speakers.job_once()
        d = (await c.get(f'/api/meetings/{mid}')).json()
        assert [x['speaker'] for x in d['segments']] == ['Me', 'Them', 'Them']
    switch(tmp_path, True)
    run_test(tmp_path, test)


def test_no_kept_audio_is_greyed_out_with_its_reason_and_jobs_queue_and_cancel(tmp_path):
    async def test(s, c):
        with s.db() as db:
            db.execute("INSERT INTO meetings(id,title,source,status,started_at,created_at,updated_at)"
                       " VALUES ('imp1','Imported','mizel','ready','2026-01-01T00:00:00','x','x')")
        d = (await c.get('/api/meetings/imp1')).json()['speaker_labels']
        assert d['available'] is False and d['reason'] == "This recording's audio wasn't kept"
        assert (await c.post('/api/meetings/imp1/speaker-labels')).status_code == 409
        a = await call_with_segments(s, c)
        b = await call_with_segments(s, c)
        await c.post(f'/api/meetings/{a}/speaker-labels')
        r = (await c.post(f'/api/meetings/{b}/speaker-labels')).json()['speaker_labels']
        assert r['state'] == 'queued' and r['queue_position'] == 2
        r = (await c.post(f'/api/meetings/{b}/speaker-labels/cancel')).json()['speaker_labels']
        assert r['state'] == 'cancelled'
    switch(tmp_path, True)
    run_test(tmp_path, test)


def test_word_timings_are_kept_only_while_the_switch_is_on(tmp_path):
    async def test(s, c):
        seen = []

        def handler(request):
            body = request.content.decode(errors='ignore')
            seen.append('verbose_json' in body)
            if 'verbose_json' in body:
                return httpx.Response(200, json={'text': ' Hello there.', 'words': [
                    {'word': ' Hello', 'start': 0.1, 'end': 0.4}, {'word': ' there.', 'start': 0.5, 'end': 0.9}]})
            return httpx.Response(200, json={'text': 'Hello there.'})
        m = (await c.post('/api/meetings', json={})).json()
        path = tmp_path / 'c.wav'
        path.write_bytes(wav_bytes(3000))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as stt:
            for on, seq in ((False, 0), (True, 1)):
                switch(tmp_path, on)
                await s.run_chunk(stt, {'meeting_id': m['id'], 'source': 'me', 'seq': seq, 'start_ms': seq * 1000,
                                        'duration_ms': 1000, 'path': str(path), 'attempts': 0})
        with s.db() as db:
            rows = list(db.execute('SELECT ord, text, words FROM segments WHERE meeting_id=? ORDER BY ord', (m['id'],)))
        assert seen == [False, True]
        assert rows[0][1] == rows[1][1] == 'Hello there.'
        assert rows[0][2] is None
        assert json.loads(rows[1][2])[0] == {'word': ' Hello', 'start_ms': 1100, 'end_ms': 1400}
    run_test(tmp_path, test)
