"""Summarization policy (wizard-os docs/SUMMARIZATION_POLICY.md, humanitylabs-org/wizard-os#1389), switch summary-policy."""
import asyncio
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))

import summary_policy as sp  # noqa: E402
from test_package import run_test  # noqa: E402

SUMMARY = ('Ana and Ben planned the offsite. They decided it is on 14 March. Nothing was decided about the budget. '
           'Commitments: Ana books the venue by Friday; Ben drafts the checklist.')
EXTRACT = '# Offsite planning\n## Meeting\nAna and Ben met.\n\n## Decisions\n- Offsite on 14 March\n\n## Action items\n- [ ] Ana: book the venue'


def segs(minutes, words_per_seg=34, seg_ms=12_000):
    out, t, i = [], 0, 0
    while t < minutes * 60_000:
        out.append({'id': f's{i}', 'source': 'me' if i % 2 else 'them', 'start_ms': t, 'end_ms': t + seg_ms,
                    'text': ' '.join(['venue'] * words_per_seg) + '.'})
        t += seg_ms
        i += 1
    return out


class Fake:
    def __init__(self, answers=None):
        self.bodies = []
        self.answers = list(answers or [])

    async def __call__(self, body):
        self.bodies.append(body)
        prompt = body['messages'][0]['content']
        if self.answers:
            a = self.answers.pop(0)
            if isinstance(a, Exception):
                raise a
            content = a
        elif prompt.startswith('Below are a meeting summary'):
            content = EXTRACT
        elif prompt.startswith('Meeting frame:'):
            content = 'Decision: offsite 14 March\nIdea: bigger budget\nCommitment: Ana books the venue'
        elif prompt.startswith('This is the first part'):
            content = 'Ana and Ben plan the offsite.'
        else:
            content = SUMMARY
        return {'choices': [{'message': {'content': content}, 'finish_reason': 'stop' if content else 'length'}]}


def run(fake, minutes, **kw):
    return asyncio.run(sp.summarize(fake, title='Sync', started_at='2026-12-07T10:00:00', duration_ms=minutes * 60_000,
                                    segments=segs(minutes), **kw))


def test_word_cap_follows_recording_length():
    assert [sp.word_cap(m * 60_000) for m in (0, 29, 30, 60, 61, 150)] == [200, 200, 300, 300, 400, 400]


def test_one_plain_capped_call_on_glm_then_a_second_pass(monkeypatch):
    monkeypatch.delenv('MEETINGS_SUMMARY_MODEL', raising=False)
    fake = Fake()
    out = run(fake, 60)
    first, second = fake.bodies
    assert first['model'] == 'glm-5-3' and first['temperature'] == 0 and first['max_tokens'] >= 8000
    assert 'reasoning_effort' not in first and 'chat_template_kwargs' not in first  # thinking stays on
    assert first['messages'][0]['content'].startswith(sp.PROMPT.format(n=300))
    assert len(first['messages']) == 1 and '[E1]' not in first['messages'][0]['content']  # no schema, no citations
    assert second['messages'][0]['content'].startswith(sp.EXTRACT_PROMPT) and SUMMARY in second['messages'][0]['content']
    assert out['summary'] == SUMMARY and out['policy']['cap'] == 300 and out['policy']['chunks'] == 1
    assert out['extraction']['title'] == 'Offsite planning' and out['extraction']['markdown'].startswith('## Meeting')


def test_pin_is_selectable(monkeypatch):
    monkeypatch.setenv('MEETINGS_SUMMARY_MODEL', 'kimi-k3-1-pro')
    fake = Fake()
    run(fake, 20)
    assert {b['model'] for b in fake.bodies} == {'kimi-k3-1-pro'}


def test_empty_answer_retries_once_then_falls_back_then_errors(monkeypatch):
    monkeypatch.delenv('MEETINGS_SUMMARY_MODEL', raising=False)
    fake = Fake([''])
    out = run(fake, 20)
    assert [b['model'] for b in fake.bodies][:2] == ['glm-5-3', 'glm-5-3'] and out['summary'] == SUMMARY
    fake = Fake(['', ''])
    out = run(fake, 20)
    assert [b['model'] for b in fake.bodies][:3] == ['glm-5-3', 'glm-5-3', 'deepseek-v4-1-flash']
    assert out['model'] == 'deepseek-v4-1-flash'
    fake = Fake(['', '', ''])
    try:
        run(fake, 20)
    except sp.SummaryFailed as exc:
        assert 'no answer' in str(exc)
    else:
        raise AssertionError('a blank summary must surface an error')
    assert len(fake.bodies) == 3


def test_deepseek_retry_turns_thinking_off(monkeypatch):
    monkeypatch.setenv('MEETINGS_SUMMARY_MODEL', 'deepseek-v4-1-flash')
    fake = Fake([''])
    run(fake, 20)
    assert fake.bodies[1]['chat_template_kwargs'] == {'thinking': False}


def test_chunks_only_above_30k_tokens(monkeypatch):
    monkeypatch.delenv('MEETINGS_SUMMARY_MODEL', raising=False)
    fake = Fake()
    out = run(fake, 100)   # ~28K tokens: still one call
    assert out['policy']['chunks'] == 1 and len(fake.bodies) == 2
    fake = Fake()
    out = run(fake, 200)   # ~56K tokens: frame, ledgers, one write, extraction
    prompts = [b['messages'][0]['content'] for b in fake.bodies]
    n = out['policy']['chunks']
    assert n >= 2 and out['policy']['tokens'] > sp.CHUNK_ABOVE_TOKENS
    assert prompts[0].startswith(sp.FRAME_PROMPT)
    assert all(p.startswith('Meeting frame:') for p in prompts[1:1 + n])
    assert prompts[1 + n].startswith(sp.PROMPT.format(n=400)) and 'Ledger of the whole meeting' in prompts[1 + n]
    assert prompts[2 + n].startswith(sp.EXTRACT_PROMPT) and len(prompts) == 3 + n


def test_answer_over_the_cap_is_shortened(monkeypatch):
    monkeypatch.delenv('MEETINGS_SUMMARY_MODEL', raising=False)
    long = SUMMARY + ' ' + ' '.join(['More detail here.'] * 100)
    fake = Fake([long])
    out = run(fake, 20)
    assert fake.bodies[1]['messages'][0]['content'].startswith(sp.SHORTEN_PROMPT.format(n=200))
    assert out['summary'] == SUMMARY and sp.words(out['summary']) <= 200
    fake = Fake([long, long])   # shorten pass did not help: cut at a sentence end
    out = run(fake, 20)
    assert sp.words(out['summary']) <= 200 and out['summary'].endswith('.')


def test_owner_name_replaces_me_label():
    lines = sp.transcript_lines([{'source': 'me', 'start_ms': 0, 'text': 'hi'}, {'source': 'them', 'start_ms': 1, 'text': 'yo'}], 'Ada')
    assert lines == ['[00:00:00] Ada: hi', '[00:00:00] Them: yo']


def test_switch_off_keeps_the_old_summary_and_on_uses_the_policy(tmp_path):
    async def test(s, c):
        sent = []

        async def fake_llm(messages, **kw):
            sent.append(messages)
            return '# Old title\n## Summary\n- point [E1]'

        fake = Fake()
        s.llm = fake_llm
        s._summary_post = fake
        m = (await c.post('/api/meetings', json={'title': 'Fixture'})).json()
        with s.closing(s.db()) as db:
            for x in segs(10):
                db.execute('INSERT INTO segments(id,meeting_id,source,start_ms,end_ms,text,ord) VALUES (?,?,?,?,?,?,0)',
                           (x['id'], m['id'], x['source'], x['start_ms'], x['end_ms'], x['text']))
        await s.run_enhance(m['id'], 'general')
        d = (await c.get(f"/api/meetings/{m['id']}")).json()
        assert sent and not fake.bodies and 'summary_policy' not in d['jobs']
        assert 'extraction' not in d['enhanced'] and d['enhanced']['markdown'].startswith('# Old title')
        (tmp_path / 'switches.json').write_text(json.dumps({'summary-policy': True}))
        await s.run_enhance(m['id'], 'general')
        d = (await c.get(f"/api/meetings/{m['id']}")).json()
        assert len(sent) == 1 and len(fake.bodies) == 2 and d['jobs']['summary_policy'] is True
        assert d['enhanced']['markdown'] == '# Offsite planning\n\n' + SUMMARY
        assert d['enhanced']['extraction']['markdown'].startswith('## Meeting')
        assert d['enhanced']['policy']['cap'] == 200
        md = (await c.get(f"/api/meetings/{m['id']}/export.md")).text
        assert '## Decisions and action items' in md
        s._summary_post = Fake(['', '', ''])
        await s.run_enhance(m['id'], 'general')
        d = (await c.get(f"/api/meetings/{m['id']}")).json()
        assert d['jobs']['enhance'] == 'error' and 'no answer' in d['jobs']['enhance_error']
    run_test(tmp_path, test, {'WIZARD_SWITCHES_DIR': ''})
    os.environ.pop('WIZARD_SWITCHES_DIR', None)


def test_switch_is_declared_off_and_linked():
    import wizard_switches
    sw = {x['id']: x for x in wizard_switches.SWITCHES}['summary-policy']
    assert sw['default'] is False and sw['issues'] == ['humanitylabs-org/wizard-os#1389']
