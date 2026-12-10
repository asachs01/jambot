"""Tests for signed Spotify setup links and OAuth state."""
import time
from unittest.mock import patch

import pytest

from src import oauth_links
from src.oauth_links import InvalidLink, LinkSecretNotConfigured


@pytest.fixture(autouse=True)
def secret():
    with patch.object(oauth_links.Config, "LINK_SECRET", "unit-test-secret-value"), \
            patch.object(oauth_links.Config, "SPOTIFY_REDIRECT_URI", "https://jambot.example/callback"):
        yield


def test_setup_token_round_trip():
    token = oauth_links.make_setup_token(123, 456)
    grant = oauth_links.read_setup_token(token)
    assert (grant.guild_id, grant.user_id) == (123, 456)


def test_setup_token_rejects_tampering():
    token = oauth_links.make_setup_token(123, 456)
    forged = token[:-2] + ("AA" if not token.endswith("AA") else "BB")
    with pytest.raises(InvalidLink):
        oauth_links.read_setup_token(forged)


def test_setup_token_signed_with_other_secret_is_rejected():
    token = oauth_links.make_setup_token(1, 2)
    with patch.object(oauth_links.Config, "LINK_SECRET", "a-different-secret"):
        with pytest.raises(InvalidLink):
            oauth_links.read_setup_token(token)


def test_setup_token_expires():
    token = oauth_links.make_setup_token(1, 2)
    real = time.time()
    with patch("itsdangerous.timed.time.time", return_value=real + oauth_links.SETUP_LINK_MAX_AGE + 5):
        with pytest.raises(InvalidLink):
            oauth_links.read_setup_token(token)


def test_unsigned_base64_state_is_rejected():
    import base64, json
    legacy = base64.b64encode(json.dumps({"guild_id": 1, "user_id": 2}).encode()).decode()
    with pytest.raises(InvalidLink):
        oauth_links.read_oauth_state(legacy, "whatever")
    with pytest.raises(InvalidLink):
        oauth_links.read_setup_token(legacy)


def test_setup_token_cannot_be_used_as_oauth_state_and_vice_versa():
    setup = oauth_links.make_setup_token(1, 2)
    state, nonce = oauth_links.make_oauth_state(1, 2)
    with pytest.raises(InvalidLink):
        oauth_links.read_oauth_state(setup, nonce)
    with pytest.raises(InvalidLink):
        oauth_links.read_setup_token(state)


def test_oauth_state_requires_matching_cookie_nonce():
    state, nonce = oauth_links.make_oauth_state(7, 8)
    grant = oauth_links.read_oauth_state(state, nonce)
    assert (grant.guild_id, grant.user_id) == (7, 8)
    with pytest.raises(InvalidLink):
        oauth_links.read_oauth_state(state, None)
    with pytest.raises(InvalidLink):
        oauth_links.read_oauth_state(state, "another-browsers-nonce")


def test_fails_closed_without_secret():
    with patch.object(oauth_links.Config, "LINK_SECRET", None):
        with pytest.raises(LinkSecretNotConfigured):
            oauth_links.make_setup_token(1, 2)
        with pytest.raises(LinkSecretNotConfigured):
            oauth_links.read_setup_token("anything")


def test_build_setup_url_uses_redirect_uri_host():
    url = oauth_links.build_setup_url(1, 2)
    assert url.startswith("https://jambot.example/spotify/auth/")
    assert oauth_links.read_setup_token(url.rsplit("/", 1)[1]).guild_id == 1
