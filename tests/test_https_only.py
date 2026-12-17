"""Tokens, RHYTHM passwords and study ZIPs only travel over HTTPS."""
import asyncio

import pytest

from pixieveil.config import Settings
from pixieveil.config.settings_editor import FIELDS_BY_PATH, validate_value
from pixieveil.net import insecure_url_reason
from pixieveil.storage import rhythm_storage
from pixieveil.storage.remote_storage import RemoteStorage
from pixieveil.storage.rhythm_storage import RhythmApiError, RhythmStorage


@pytest.mark.parametrize("url", ["https://rhythm.example.org", "http://localhost:8000",
                                 "http://127.0.0.1:9000/x", "http://[::1]:8000", None, ""])
def test_allowed(url):
    assert insecure_url_reason(url) is None


@pytest.mark.parametrize("url", ["http://rhythm.example.org", "http://10.0.0.5",
                                 "ftp://rhythm.example.org", "rhythm.example.org"])
def test_refused(url):
    assert insecure_url_reason(url)


def test_settings_page_refuses_plain_http():
    f = FIELDS_BY_PATH["storage.remote_storage.rhythm.base_url"]
    with pytest.raises(ValueError, match="https"):
        validate_value(f, "http://rhythm.example.org")
    assert validate_value(f, "https://rhythm.example.org/") == "https://rhythm.example.org"


def _rhythm(url):
    return RhythmStorage(Settings(storage={"remote_storage": {"rhythm": {
        "base_url": url, "auth_token": "t", "site_code": "S"}}}))


def test_rhythm_export_disabled_on_plain_http():
    assert _rhythm("https://rhythm.example.org").enabled is True
    assert _rhythm("http://rhythm.example.org").enabled is False


def test_http_export_disabled_on_plain_http():
    mk = lambda u: RemoteStorage(Settings(storage={"remote_storage": {"http": {"base_url": u}}}))
    assert mk("https://upload.example.org").enabled is True
    assert mk("http://upload.example.org").enabled is False


@pytest.mark.parametrize("call", [
    lambda: rhythm_storage.fetch_all("http://rhythm.example.org", "tok", "/api/v1/x/"),
    lambda: rhythm_storage.rhythm_login("http://rhythm.example.org", "u", "p"),
    lambda: rhythm_storage.create_protocol("http://rhythm.example.org", "tok", {}),
])
def test_module_level_calls_never_send_over_plain_http(call, monkeypatch):
    import aiohttp

    def boom(*a, **k):
        raise AssertionError("a session was opened")
    monkeypatch.setattr(aiohttp, "ClientSession", boom)
    with pytest.raises(RhythmApiError, match="https"):
        asyncio.run(call())
