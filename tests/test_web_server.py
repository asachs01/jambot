"""Tests for the Spotify OAuth web flow (signed links, state, legacy lockdown)."""
from unittest.mock import MagicMock, patch

import pytest

from src import oauth_links, web_server


@pytest.fixture(autouse=True)
def secret():
    with patch.object(oauth_links.Config, "LINK_SECRET", "unit-test-secret-value"), \
            patch.object(web_server.Config, "SPOTIFY_REDIRECT_URI", "https://jambot.example/callback"):
        yield


@pytest.fixture
def client():
    web_server.app.config["TESTING"] = True
    return web_server.app.test_client()


@pytest.fixture
def spotify():
    with patch.object(web_server, "SpotifyClient") as cls:
        inst = MagicMock()
        inst.get_auth_url.side_effect = lambda state=None: f"https://accounts.spotify.com/authorize?state={state}"
        cls.return_value = inst
        yield cls, inst


def _start(client, guild=111, user=222):
    token = oauth_links.make_setup_token(guild, user)
    return client.get(f"/spotify/auth/{token}")


def test_valid_setup_link_redirects_to_spotify_and_sets_nonce_cookie(client, spotify):
    cls, inst = spotify
    resp = _start(client)
    assert resp.status_code == 302
    assert resp.headers["Location"].startswith("https://accounts.spotify.com/authorize?state=")
    cls.assert_called_once_with(guild_id=111)
    cookie = resp.headers["Set-Cookie"]
    assert "jambot_oauth_nonce=" in cookie and "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Lax" in cookie


def test_forged_setup_link_is_rejected(client, spotify):
    cls, _ = spotify
    resp = client.get("/spotify/auth/not-a-real-token")
    assert resp.status_code == 400
    cls.assert_not_called()


def test_legacy_unsigned_setup_url_is_gone(client, spotify):
    cls, _ = spotify
    resp = client.get("/spotify/auth/111/222")
    assert resp.status_code == 410
    cls.assert_not_called()


def test_setup_unavailable_without_secret(client, spotify):
    with patch.object(oauth_links.Config, "LINK_SECRET", None):
        resp = client.get("/spotify/auth/sometoken")
    assert resp.status_code == 503


def test_full_flow_saves_tokens_for_the_signed_guild(client, spotify):
    cls, inst = spotify
    start = _start(client, guild=111, user=222)
    state = start.headers["Location"].split("state=", 1)[1]  # cookie jar keeps the nonce

    resp = client.get(f"/callback?code=abc&state={state}")

    assert resp.status_code == 200
    assert b"Spotify Connected" in resp.data
    inst.authenticate_with_code.assert_called_once_with("abc", user_id=222)
    assert cls.call_args_list[-1].kwargs == {"guild_id": 111}


def test_callback_without_nonce_cookie_is_rejected(client, spotify):
    """A callback URL opened in a different browser (login CSRF) must not bind tokens."""
    _, inst = spotify
    state, _nonce = oauth_links.make_oauth_state(111, 222)
    resp = client.get(f"/callback?code=attacker-code&state={state}")
    assert resp.status_code == 400
    inst.authenticate_with_code.assert_not_called()


def test_callback_with_forged_unsigned_state_is_rejected(client, spotify):
    import base64, json
    _, inst = spotify
    state = base64.b64encode(json.dumps({"guild_id": 111, "user_id": 222}).encode()).decode()
    resp = client.get(f"/callback?code=x&state={state}")
    assert resp.status_code == 400
    inst.authenticate_with_code.assert_not_called()


def test_callback_without_state_no_longer_falls_back_to_legacy_guild(client, spotify):
    cls, inst = spotify
    resp = client.get("/callback?code=x")
    assert resp.status_code == 400
    cls.assert_not_called()
    inst.authenticate_with_code.assert_not_called()


def test_callback_spotify_error_param(client, spotify):
    resp = client.get("/callback?error=access_denied")
    assert resp.status_code == 400
    assert b"access_denied" not in resp.data  # no reflected input


def test_legacy_auth_endpoint_disabled(client, spotify):
    cls, _ = spotify
    assert client.get("/auth").status_code == 410
    cls.assert_not_called()


def test_index_is_static_and_does_not_touch_spotify(client, spotify):
    cls, _ = spotify
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"/jambot-spotify-setup" in resp.data
    cls.assert_not_called()


def test_existing_stored_tokens_are_untouched_by_the_flow(client, spotify):
    """Only the callback with a valid state writes tokens; plain visits never do."""
    _, inst = spotify
    client.get("/")
    client.get("/auth")
    client.get("/spotify/auth/1/2")
    inst.authenticate_with_code.assert_not_called()
