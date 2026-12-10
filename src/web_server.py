"""Web server for Jambot setup and Spotify authentication."""
from flask import Flask, make_response, redirect, request, render_template_string
from src.spotify_client import SpotifyClient
from src.config import Config
from src import oauth_links
from src.logger import logger

app = Flask(__name__)

# HTML template for setup page
SETUP_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>Jambot Setup</title>
    <style>
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            max-width: 600px;
            margin: 50px auto;
            padding: 20px;
            background: #f5f5f5;
        }
        .card {
            background: white;
            padding: 30px;
            border-radius: 8px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
        }
        h1 {
            color: #1DB954;
            margin-top: 0;
        }
        .status {
            padding: 15px;
            border-radius: 4px;
            margin: 20px 0;
        }
        .status.success {
            background: #d4edda;
            color: #155724;
            border: 1px solid #c3e6cb;
        }
        .status.error {
            background: #f8d7da;
            color: #721c24;
            border: 1px solid #f5c6cb;
        }
        .status.warning {
            background: #fff3cd;
            color: #856404;
            border: 1px solid #ffeaa7;
        }
        .button {
            display: inline-block;
            padding: 12px 24px;
            background: #1DB954;
            color: white;
            text-decoration: none;
            border-radius: 24px;
            font-weight: 500;
            transition: background 0.3s;
        }
        .button:hover {
            background: #1ed760;
        }
        .info {
            background: #e7f3ff;
            padding: 15px;
            border-radius: 4px;
            margin: 20px 0;
            border-left: 4px solid #2196F3;
        }
        code {
            background: #f4f4f4;
            padding: 2px 6px;
            border-radius: 3px;
            font-family: monospace;
        }
    </style>
</head>
<body>
    <div class="card">
        <h1>🎵 Jambot Setup</h1>

        {% if authenticated %}
        <div class="status success">
            <strong>✅ Spotify Connected!</strong><br>
            Your Discord server is now connected to Spotify.
        </div>
        <p>You can close this window and return to Discord. Post a setlist in your channel and JamBot will create a playlist!</p>
        {% elif error %}
        <div class="status error">
            <strong>❌ {{ title or "Something went wrong" }}</strong><br>
            {{ error }}
        </div>
        {% else %}
        <div class="info">
            <strong>Connect Spotify</strong><br>
            Server admins connect Spotify from Discord: run <code>/jambot-spotify-setup</code>
            and JamBot will send you a private, time-limited link.
        </div>
        {% endif %}
    </div>
</body>
</html>
"""

_COOKIE = "jambot_oauth_nonce"


def _page(status=200, **ctx):
    ctx.setdefault("authenticated", False)
    ctx.setdefault("error", None)
    ctx.setdefault("title", None)
    return render_template_string(SETUP_TEMPLATE, **ctx), status


@app.route('/')
def index():
    """Static landing page. Connecting Spotify happens from Discord, never from here."""
    return _page()


@app.route('/health')
def health():
    """Health check endpoint for App Platform.

    Returns unhealthy (503) if Discord is disconnected (after startup grace period),
    which triggers App Platform to restart the container.
    """
    from src.health_state import health_state

    status = health_state.get_status()

    if not health_state.is_healthy():
        return {
            'status': 'unhealthy',
            'service': 'jambot',
            'reason': 'Discord disconnected',
            **status
        }, 503

    return {
        'status': 'healthy',
        'service': 'jambot',
        **status
    }, 200

@app.route('/spotify/auth/<token>')
def spotify_auth(token):
    """Start Spotify OAuth from a signed, expiring link issued by /jambot-spotify-setup."""
    try:
        grant = oauth_links.read_setup_token(token)
    except oauth_links.LinkSecretNotConfigured:
        logger.error("Spotify setup attempted but JAMBOT_LINK_SECRET is not configured")
        return _page(503, title="Setup unavailable", error="Spotify setup links are not enabled on this server.")
    except oauth_links.InvalidLink as e:
        logger.warning(f"Rejected Spotify setup link: {e}")
        return _page(400, title="Link expired or invalid",
                     error="This setup link is invalid or has expired. Run /jambot-spotify-setup in Discord for a new one.")

    try:
        logger.info(f"Initiating Spotify auth for guild {grant.guild_id} by user {grant.user_id}")
        state, nonce = oauth_links.make_oauth_state(grant.guild_id, grant.user_id)
        spotify = SpotifyClient(guild_id=grant.guild_id)
        response = make_response(redirect(spotify.get_auth_url(state=state)))
        # Binds the callback to this browser; SameSite=Lax still sends it on Spotify's redirect back.
        response.set_cookie(
            _COOKIE, nonce, max_age=oauth_links.OAUTH_STATE_MAX_AGE, httponly=True,
            secure=(Config.SPOTIFY_REDIRECT_URI or '').startswith('https'), samesite='Lax', path='/',
        )
        return response
    except Exception as e:
        logger.error(f"Error generating auth URL for guild {grant.guild_id}: {e}", exc_info=True)
        return _page(500, title="Authentication Error", error="Failed to start Spotify authentication. Please try again.")


@app.route('/spotify/auth/<int:guild_id>/<int:user_id>')
def spotify_auth_legacy(guild_id, user_id):
    """Old unsigned setup URL. Anyone could mint one, so it is permanently disabled."""
    logger.warning(f"Rejected legacy unsigned Spotify setup URL for guild {guild_id}")
    return _page(410, title="This link is no longer valid",
                 error="Setup links are now personal and expire. Run /jambot-spotify-setup in Discord for a new one.")


@app.route('/auth')
def auth_legacy():
    """Legacy single-guild flow (guild 0). Disabled: the bot only uses per-guild tokens."""
    return _page(410, title="This page is no longer available",
                 error="Run /jambot-spotify-setup in Discord to connect Spotify.")


@app.route('/callback')
def callback():
    """Spotify OAuth redirect target. Requires a valid signed state bound to this browser."""
    error = request.args.get('error')
    code = request.args.get('code')
    state = request.args.get('state')

    if error:
        logger.warning(f"Spotify auth error: {error}")
        return _page(400, title="Spotify authorization was not completed",
                     error="Spotify did not authorize the connection. Run /jambot-spotify-setup to try again.")

    if not code or not state:
        return _page(400, title="Invalid request", error="Missing authorization data. Run /jambot-spotify-setup to start over.")

    try:
        grant = oauth_links.read_oauth_state(state, request.cookies.get(_COOKIE))
    except oauth_links.LinkSecretNotConfigured:
        logger.error("Spotify callback received but JAMBOT_LINK_SECRET is not configured")
        return _page(503, title="Setup unavailable", error="Spotify setup links are not enabled on this server.")
    except oauth_links.InvalidLink as e:
        logger.warning(f"Rejected Spotify callback: {e}")
        return _page(400, title="Link expired or invalid",
                     error="This authorization could not be verified. Open the link from /jambot-spotify-setup in the same browser and try again.")

    try:
        logger.info(f"Spotify callback for guild {grant.guild_id} by user {grant.user_id}")
        SpotifyClient(guild_id=grant.guild_id).authenticate_with_code(code, user_id=grant.user_id)
        logger.info(f"Spotify authentication successful for guild {grant.guild_id}")
        response = make_response(_page(authenticated=True)[0])
        response.delete_cookie(_COOKIE, path='/')
        return response
    except Exception as e:
        logger.error(f"Error in OAuth callback: {e}", exc_info=True)
        return _page(500, title="Authentication failed", error="Spotify authentication failed. Please try again.")


def run_server(host='0.0.0.0', port=8080):
    """Run the Flask web server.

    Args:
        host: Host to bind to (default: 0.0.0.0 for App Platform)
        port: Port to listen on (default: 8080 for App Platform)
    """
    logger.info(f"Starting web server on {host}:{port}")
    app.run(host=host, port=port, debug=False)

if __name__ == '__main__':
    run_server()
