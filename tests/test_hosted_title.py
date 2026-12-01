"""Inside Wizard the shell's window header is the only title (wizard-recorder#37, APP-DESIGN-RULES rule 3)."""
from pathlib import Path
import re

WEB = Path(__file__).resolve().parents[1] / 'live' / 'web'


def test_hosted_layer_hides_own_brand_row():
    css = (WEB / 'wizard-appearance.css').read_text()
    rule = re.search(r'html\[data-wz-hosted\]\s+\.side-head\s*\{([^}]*)\}', css)
    assert rule and 'display: none' in rule.group(1)


def test_plain_tab_keeps_brand_row_and_search():
    html = (WEB / 'index.html').read_text()
    assert '<header class="side-head">' in html and '<b>Recorder</b>' in html
    assert 'id="search-open"' in html
    styles = (WEB / 'styles.css').read_text()
    # The brand row is only hidden by the hosted layer, never by the base styles.
    assert not re.search(r'(^|\n)\s*\.side-head\s*\{[^}]*display:\s*none', styles)
