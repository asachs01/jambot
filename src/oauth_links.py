"""Signed, expiring links for the Spotify OAuth flow.

Two kinds of token are issued, both HMAC-SHA256 signed with ``Config.LINK_SECRET``
and bound to a purpose so one can never be replayed as the other:

* **setup link** - handed to a server admin by ``/jambot-spotify-setup``. It
  carries the guild and the Discord user it was issued to and is valid for
  ``SETUP_LINK_MAX_AGE`` seconds.
* **OAuth state** - sent to Spotify as the ``state`` parameter and checked in
  ``/callback``. It additionally carries a random nonce that is also stored in
  the admin's browser as a cookie, so a callback URL pasted into somebody else's
  browser (login CSRF) is rejected.

If ``LINK_SECRET`` is not configured nothing can be issued or verified, so the
web flow fails closed instead of falling back to trusting client-supplied ids.
"""
import hashlib
import secrets
from dataclasses import dataclass
from typing import Optional

from itsdangerous import BadData, URLSafeTimedSerializer

from src.config import Config

SETUP_LINK_MAX_AGE = 15 * 60  # seconds
OAUTH_STATE_MAX_AGE = 15 * 60  # seconds

_SETUP_SALT = "jambot.spotify.setup.v1"
_STATE_SALT = "jambot.spotify.state.v1"


class LinkSecretNotConfigured(RuntimeError):
    """Raised when JAMBOT_LINK_SECRET is missing, so no link can be signed."""


class InvalidLink(Exception):
    """Raised when a token is malformed, forged, expired or for another purpose."""


@dataclass(frozen=True)
class SetupGrant:
    guild_id: int
    user_id: int


@dataclass(frozen=True)
class OAuthState(SetupGrant):
    nonce: str


def _serializer(salt: str) -> URLSafeTimedSerializer:
    secret = Config.LINK_SECRET
    if not secret:
        raise LinkSecretNotConfigured(
            "JAMBOT_LINK_SECRET is not set; Spotify setup links are disabled."
        )
    return URLSafeTimedSerializer(
        secret, salt=salt, signer_kwargs={"digest_method": hashlib.sha256}
    )


def _load(salt: str, token: str, max_age: int) -> dict:
    ser = _serializer(salt)  # may raise LinkSecretNotConfigured
    try:
        data = ser.loads(token, max_age=max_age)
    except BadData as e:  # BadSignature, SignatureExpired, BadPayload...
        raise InvalidLink(type(e).__name__) from e
    if not isinstance(data, dict):
        raise InvalidLink("BadPayload")
    return data


def _ids(data: dict) -> SetupGrant:
    try:
        return SetupGrant(guild_id=int(data["g"]), user_id=int(data["u"]))
    except (KeyError, TypeError, ValueError) as e:
        raise InvalidLink("BadPayload") from e


def make_setup_token(guild_id: int, user_id: int) -> str:
    """Token embedded in the link the bot DMs to an admin."""
    return _serializer(_SETUP_SALT).dumps({"g": int(guild_id), "u": int(user_id)})


def read_setup_token(token: str) -> SetupGrant:
    return _ids(_load(_SETUP_SALT, token, SETUP_LINK_MAX_AGE))


def make_oauth_state(guild_id: int, user_id: int) -> tuple[str, str]:
    """Return ``(state, nonce)``; the nonce must also be set as a browser cookie."""
    nonce = secrets.token_urlsafe(16)
    state = _serializer(_STATE_SALT).dumps(
        {"g": int(guild_id), "u": int(user_id), "n": nonce}
    )
    return state, nonce


def read_oauth_state(state: str, cookie_nonce: Optional[str]) -> OAuthState:
    """Verify a callback ``state`` and that it belongs to this browser."""
    data = _load(_STATE_SALT, state, OAUTH_STATE_MAX_AGE)
    nonce = data.get("n")
    if not isinstance(nonce, str) or not cookie_nonce or not secrets.compare_digest(nonce, cookie_nonce):
        raise InvalidLink("NonceMismatch")
    ids = _ids(data)
    return OAuthState(guild_id=ids.guild_id, user_id=ids.user_id, nonce=nonce)


def build_setup_url(guild_id: int, user_id: int) -> str:
    """Absolute URL an admin opens to start linking Spotify."""
    base = Config.SPOTIFY_REDIRECT_URI.rsplit("/", 1)[0]
    return f"{base}/spotify/auth/{make_setup_token(guild_id, user_id)}"
