"""Floating text panels are never see-through (James, 28 Oct 2026; wizard-recorder#50).

Mizel's sticky document toolbar (`.doc-toolbar`) and the phone sidebar footer (`.side-foot`) sit over scrolling
transcript and note text. Hosted in Wizard, the shell's app client sends a transparent canvas and near-transparent
surface/overlay tokens, so a panel painted only with those (or with `color-mix(... transparent)` and backdrop blur)
lets the text behind it show through.

Proof, modelled on wizard-messenger tests/opaque_overlays_browser.cjs: paint each panel twice, once over loud text and
once over nothing, and require identical interior pixels. Cases: every skin in the vendored kit tokens file plus a
light skin, hosted (data-wz-hosted + the app client's inline tokens), hosted with no --wz-panel at all, and standalone.
Needs Python Playwright with a Chromium; skipped when it is missing (CI installs it).
"""
import os
import re
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / 'live' / 'web'
CSS = '\n'.join((WEB / n).read_text() for n in ('wizard-tokens.css', 'wizard-style.css', 'styles.css',
                                                 'wizard-appearance.css'))
# The app client's token list (wizard-ux web/core/app-client.js TOKENS); --wz-panel is not among them.
TOKENS = ['canvas', 'base', 'chrome', 'overlay', 'surface', 'surface-raised', 'text', 'text-secondary', 'text-muted',
          'border', 'accent', 'accent-soft', 'on-accent', 'reader-surface']
# The issue's measured Nebula tokens, and a light skin (the kit file ships dark skins only).
NEBULA = {'canvas': 'transparent', 'base': '#05030c', 'chrome': 'rgba(12,8,26,.82)', 'overlay': 'rgba(28,19,58,.72)',
          'surface': 'color-mix(in srgb, #f3efff 6%, transparent)',
          'surface-raised': 'color-mix(in srgb, #f3efff 10%, transparent)', 'text': '#f3efff',
          'text-secondary': '#b9b0d8', 'text-muted': '#7d74a3', 'border': 'rgba(205,190,255,.24)', 'accent': '#b99bff'}
LIGHT = {'canvas': 'transparent', 'base': '#f6f4fb', 'chrome': 'rgba(250,249,255,.78)',
         'overlay': 'rgba(255,255,255,.74)', 'surface': 'color-mix(in srgb, #1b1530 6%, transparent)',
         'surface-raised': 'color-mix(in srgb, #1b1530 10%, transparent)', 'text': '#1b1530',
         'text-secondary': '#4d4566', 'text-muted': '#7c7495', 'border': 'rgba(27,21,48,.16)', 'accent': '#6a4bd8'}
SKINS = re.findall(r'html\[data-skin="([a-z]+)"\]', (WEB / 'wizard-tokens.css').read_text())

LOUD = ''.join(f'<p style="margin:0;font:700 28px sans-serif;color:{"#fff" if i % 2 else "#ff0"}">'
               f'BEHIND TEXT {i} WWWWWWWWWWWWWW</p>' for i in range(40))
PANELS = ['.doc-toolbar', '.side-foot']


def page_html(root_attrs):
    return f'''<!doctype html><html {root_attrs}><head><meta name="viewport" content="width=device-width">
<style>{CSS}</style></head><body style="background:#000">
<div class="main" style="position:relative;height:640px;overflow:hidden">
<div id="behind" style="position:absolute;inset:0">{LOUD}</div>
<div class="doc" style="position:relative"><div class="doc-toolbar"><button class="w-btn">Transcript</button>
<span class="spacer"></span><span class="tpl-label">Template</span></div></div>
<div style="position:absolute;left:0;right:0;bottom:0;display:flex;flex-direction:column">
<div class="side-foot"><button class="w-btn askall">Ask all meetings</button><span>Settings</span></div></div>
</div></body></html>'''


def inline(tokens):
    return ';'.join(f'--wz-{k}:{v}' for k, v in tokens.items())


@pytest.fixture(scope='module')
def browser():
    required = os.environ.get('MIZEL_REQUIRE_BROWSER') == '1'  # CI sets it: never skip there
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        if required:
            raise
        pytest.skip('python playwright not installed')
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(headless=True, args=['--no-sandbox'])
        except Exception as e:  # no browser downloaded
            if required:
                raise
            pytest.skip(f'chromium not available: {e}')
            return
        yield b
        b.close()


def skin_tokens(page):
    out = {}
    for skin in SKINS:
        page.set_content(f'<!doctype html><html data-skin="{skin}" data-wz-hosted=""><head><style>{CSS}</style>'
                         '</head><body></body></html>')
        out[skin] = page.evaluate('''list => Object.fromEntries(list.map(k =>
            [k, getComputedStyle(document.documentElement).getPropertyValue('--wz-' + k).trim()]))''', TOKENS)
    return out


def cases(page):
    out = [('hosted-no-panel', 'nebula', inline(NEBULA) + ';--wz-panel:initial'),
           ('hosted-no-panel', 'light', inline(LIGHT) + ';--wz-panel:initial'),
           ('hosted', 'light', inline(LIGHT))]
    for skin, tokens in skin_tokens(page).items():
        out.append(('hosted', skin, inline(tokens)))
    return out


def test_floating_text_panels_are_opaque(browser):
    assert len(SKINS) >= 5, SKINS
    bad = []
    for width in (412, 1200):
        page = browser.new_page(viewport={'width': width, 'height': 640}, device_scale_factor=1)
        runs = [(m, s, f'data-skin="{s}" data-wz-hosted="" style="{t}"') for m, s, t in cases(page)]
        runs.append(('standalone', '-', ''))
        for mode, skin, attrs in runs:
            page.set_content(page_html(attrs))
            for sel in PANELS:
                if sel == '.side-foot' and width > 760:
                    continue  # desktop: the footer sits in the sidebar column, not over scrolling text
                box = page.locator(sel).bounding_box()
                assert box and box['width'] > 40 and box['height'] > 20, (sel, box)
                clip = {'x': box['x'] + 12, 'y': box['y'] + 4, 'width': box['width'] - 24, 'height': box['height'] - 8}
                page.evaluate("document.getElementById('behind').style.visibility = 'visible'")
                over = page.screenshot(clip=clip)
                page.evaluate("document.getElementById('behind').style.visibility = 'hidden'")
                empty = page.screenshot(clip=clip)
                if over != empty:
                    bg = page.evaluate(f"getComputedStyle(document.querySelector('{sel}')).backgroundColor")
                    bad.append(f'{width}px {mode} {skin} {sel}: see-through (background {bg})')
        page.close()
    assert not bad, '\n'.join(bad)
