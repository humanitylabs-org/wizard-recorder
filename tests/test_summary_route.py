"""A store install's summaries reach a model with the key the install form already asks for (wizard-recorder#46).

The store compose passes MEETINGS_LLM_URL/KEY/MODEL as blank strings and the form has no field for them; only the
Tinfoil key (Live words key) is asked. Summaries and Ask then go to Tinfoil through the live screen's Node service and
its attested SDK client, on a loopback route only this process's per-boot token opens. With no key at all the summary
says plainly that no summary model is set up.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
sys.path.insert(0, str(ROOT / 'app'))
from test_live_served import clean_env, free_port, node_ready  # noqa: E402,F401
from test_package import run_test  # noqa: E402

STORE_BLANKS = {'MEETINGS_LLM_URL': '', 'MEETINGS_LLM_KEY': '', 'MEETINGS_LLM_MODEL': ''}


@pytest.fixture(autouse=True)
def no_llm_env():
    saved = {k: os.environ.pop(k, None) for k in ('MEETINGS_LLM_KEY', 'MEETINGS_LLM_URL', 'MEETINGS_LLM_MODEL')}
    yield
    for k, v in saved.items():
        os.environ.pop(k, None)
        if v is not None:
            os.environ[k] = v


async def finished_summary(s, c):
    mid = (await c.post('/api/meetings', json={'title': 'Budget sync'})).json()['id']
    await c.put(f'/api/meetings/{mid}/notes', json={'notes': 'We agreed to move the launch to Friday.', 'base_rev': 0})
    await c.post(f'/api/meetings/{mid}/enhance', json={})
    for _ in range(100):
        d = (await c.get(f'/api/meetings/{mid}')).json()
        if d['jobs']['enhance'] != 'running':
            return d
        import asyncio
        await asyncio.sleep(0.05)
    return d


def test_no_key_and_no_address_says_plainly_that_no_summary_model_is_set_up(tmp_path):
    async def test(s, c):
        assert s.summary_route() == ''
        d = await finished_summary(s, c)
        assert d['jobs']['enhance'] == 'error' and not d['enhanced']
        assert d['jobs']['enhance_error'] == s.NO_SUMMARY_MODEL
        assert 'No summary model is set up' in s.NO_SUMMARY_MODEL and 'Tinfoil key' in s.NO_SUMMARY_MODEL
        r = await c.post('/api/ask', json={'question': 'what was decided?'})
        assert r.status_code == 503 and 'No summary model is set up' in r.text
    run_test(tmp_path, test, STORE_BLANKS)


def test_blank_model_and_key_count_as_unset(tmp_path):
    async def test(s, c):
        assert s.LLM_MODEL == 'glm-5-3'
        assert s._llm_key() == 'tk_fixture'
        assert s.summary_route() == 'tinfoil'
    run_test(tmp_path, test, {**STORE_BLANKS, 'TINFOIL_API_KEY': 'tk_fixture'})


def test_owner_set_address_still_wins_and_sends_no_empty_bearer(tmp_path):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={'choices': [{'message': {'content': '# Launch moved\n\n## Summary\n- Friday'}}]})

    async def test(s, c):
        assert s.summary_route() == 'direct'
        real = s.httpx.AsyncClient
        s.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
        try:
            d = await finished_summary(s, c)
        finally:
            s.httpx.AsyncClient = real
        assert d['enhanced'] and 'Launch moved' in d['enhanced']['markdown']
        assert seen and str(seen[0].url) == 'http://owner-model/v1/chat/completions'
        assert 'authorization' not in seen[0].headers
        assert json.loads(seen[0].content)['model'] == 'glm-5-3'
    run_test(tmp_path, test, {**STORE_BLANKS, 'MEETINGS_LLM_URL': 'http://owner-model/v1/chat/completions'})


def test_internal_route_is_not_reachable_through_the_live_proxy():
    import live_screen
    assert not live_screen.INTERNAL_CHAT.startswith(live_screen.BASE + '/')
    assert live_screen.INTERNAL_HEADER in live_screen.HOP   # a browser cannot pass a token header through /live/
    assert len(live_screen.INTERNAL_TOKEN) >= 32


@pytest.fixture
def store_install(tmp_path):
    """Real uvicorn + real Node in dry mode, with only the install form's settings (Tinfoil key set, the rest blank)."""
    if not node_ready():
        pytest.skip('node >= 22 with live/ dependencies not available')
    app_port, live_port = free_port(), free_port()
    env = {**os.environ, **STORE_BLANKS, 'MEETINGS_DATA': str(tmp_path), 'TINFOIL_API_KEY': 'fixture-key',
           'MIZEL_LIVE_DRY': '1', 'MIZEL_LIVE_PORT': str(live_port), 'MIZEL_LIVE_UPSTREAM_PORT': str(app_port),
           'TRANSCRIPTION_URL': 'http://fixture/v1/audio/transcriptions', 'PYTHONPATH': str(ROOT / 'app')}
    srv = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'server:app', '--host', '127.0.0.1', '--port', str(app_port)],
                           cwd=ROOT / 'app', env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f'http://127.0.0.1:{app_port}'
    try:
        for _ in range(80):
            try:
                if httpx.get(base + '/healthz', timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.25)
        yield base, live_port
    finally:
        srv.terminate()
        srv.wait(10)


def test_store_install_with_only_the_tinfoil_key_gets_a_summary(store_install):
    base, live_port = store_install
    h = {'Origin': base}
    mid = httpx.post(base + '/api/meetings', json={'title': 'Budget sync'}, headers=h).json()['id']
    httpx.put(base + f'/api/meetings/{mid}/notes', json={'notes': 'Launch moves to Friday.', 'base_rev': 0}, headers=h)
    assert httpx.post(base + f'/api/meetings/{mid}/enhance', json={}, headers=h).json() == {'job': 'running'}
    for _ in range(120):
        d = httpx.get(base + f'/api/meetings/{mid}').json()
        if d['jobs']['enhance'] != 'running':
            break
        time.sleep(0.25)
    assert d['jobs']['enhance'] == 'idle' and d['jobs']['enhance_error'] is None, d['jobs']
    assert '[dry run] glm-5-3 would summarize' in d['enhanced']['markdown']
    # The route spends the owner's key, so nothing but the Recorder itself can call it.
    direct = f'http://127.0.0.1:{live_port}/internal/chat/completions'
    body = {'model': 'glm-5-3', 'messages': [{'role': 'user', 'content': 'hi'}]}
    assert httpx.post(direct, json=body).status_code == 403
    assert httpx.post(direct, json=body, headers={'x-recorder-internal': 'x' * 43}).status_code == 403
    for path in ('/live/internal/chat/completions', '/live/%2e%2e/internal/chat/completions'):
        r = httpx.post(base + path, json=body, headers=h)
        assert r.status_code != 200 or 'dry run' not in r.text
