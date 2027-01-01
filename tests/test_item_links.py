"""wizard-os#2017: every item an agent tool returns carries a link that opens exactly that item in the app."""
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import package_routes  # noqa: E402


def test_every_recording_an_agent_gets_links_to_it():
    listed = package_routes.add_links({'meetings': [{'id': 'abc123', 'title': 'Standup'}]})['meetings'][0]
    u = urlsplit(listed['link'])
    assert u.path == '/wizard-os-home/' and parse_qs(u.query) == {'open': ['mizel'], 'page': ['#/m/abc123']}
    assert package_routes.add_links({'id': 'abc123', 'segments': []})['link'] == listed['link']
