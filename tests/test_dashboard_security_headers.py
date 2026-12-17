"""Security headers + CSP nonce on every dashboard response."""
import asyncio
import re

from aiohttp.test_utils import TestClient, TestServer

from .conftest import make_settings
from .test_dashboard import auth_headers, make_dashboard


def _get(d, path, auth=True, allow_redirects=False):
    async def go():
        async with TestClient(TestServer(d.app)) as c:
            headers = {"Accept": "text/html", **(auth_headers(d) if auth else {})}
            r = await c.get(path, headers=headers, allow_redirects=allow_redirects)
            return r.status, dict(r.headers), await r.text()
    return asyncio.run(go())


def test_page_scripts_carry_the_csp_nonce(tmp_path):
    d = make_dashboard(make_settings(tmp_path))
    status, headers, body = _get(d, "/studies")
    assert status == 200
    csp = headers["Content-Security-Policy"]
    nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    tags = re.findall(r"<script\b[^>]*>", body)
    assert tags and all(f'nonce="{nonce}"' in t for t in tags)
    assert "frame-ancestors 'none'" in csp and "'unsafe-inline'" not in csp.split("style-src")[0]
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["X-Content-Type-Options"] == "nosniff"


def test_nonce_differs_per_response(tmp_path):
    d = make_dashboard(make_settings(tmp_path))

    async def go():
        async with TestClient(TestServer(d.app)) as c:
            return [(await c.get("/login")).headers["Content-Security-Policy"]
                    for _ in range(2)]
    a, b = asyncio.run(go())
    assert a != b


def test_no_inline_event_handlers_in_templates_or_static():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "pixieveil" / "dashboard"
    offenders = [p.name for p in [*root.glob("templates/*.html"), *root.glob("static/*.js")]
                 if re.search(r"""\son[a-z]+\s*=\s*["']""", p.read_text())]
    assert offenders == []


def test_redirects_get_headers(tmp_path):
    d = make_dashboard(make_settings(tmp_path))
    status, headers, _ = _get(d, "/studies", auth=False)
    assert status in (302, 303) and headers["X-Frame-Options"] == "DENY"


def test_api_responses_are_no_store(tmp_path):
    d = make_dashboard(make_settings(tmp_path))
    status, headers, _ = _get(d, "/api/studies")
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert "Strict-Transport-Security" not in headers


def test_hsts_only_with_secure_cookies(tmp_path):
    d = make_dashboard(make_settings(tmp_path, http_server={"secure_cookies": True}))
    assert "Strict-Transport-Security" in _get(d, "/login", auth=False)[1]
