"""Slash commands for managing and overriding automatic song picks."""
import asyncio
from typing import Any, Dict, Optional

import discord
from discord import app_commands

from src.auto_pick import VALID_MODES, AutoPickService
from src.config import Config
from src.logger import logger
from src.song_titles import strip_key_suffix


async def override_song(
    db,
    spotify,
    guild_id: int,
    song_title: str,
    spotify_url: str,
    update_playlist: bool = True,
    user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Replace the preferred version of a song (typically an auto pick).

    Updates the stored preference (marked 'override'), closes the judge decision
    as a human correction, and, if the song is in a posted playlist, swaps the track
    there too.

    Returns:
        Dict with ``ok``, ``message`` and details for the confirmation reply.
    """
    title = strip_key_suffix(song_title.strip())
    if not title:
        return {'ok': False, 'message': "Please give the song title."}

    track = await asyncio.to_thread(spotify.get_track_from_url, spotify_url.strip().strip('<>'))
    if not track:
        return {'ok': False, 'message': "Couldn't read that Spotify track link. Use a link like `https://open.spotify.com/track/...`."}

    existing = db.find_song(guild_id, title)
    stored_title = existing['song_title'] if existing else title
    old_track_id = existing['spotify_track_id'] if existing else None

    if existing and old_track_id == track['id']:
        return {'ok': True, 'unchanged': True, 'track': track, 'message': f"**{stored_title}** already uses that version."}

    song_id = db.add_or_update_song(
        guild_id=guild_id,
        song_title=stored_title,
        spotify_track_id=track['id'],
        spotify_track_name=track['name'],
        artist=track['artist'],
        album=track['album'],
        spotify_url=track['url'],
        selection_source='override',
    )

    try:
        decision = db.get_latest_decision_for_song(guild_id, stored_title)
        if decision:
            db.resolve_pick_decision(decision['id'], track['id'], 'override')
    except Exception as e:
        logger.warning(f"Could not record override against judge decision: {e}")

    playlist_note = ""
    if update_playlist and old_track_id:
        try:
            playlist = db.get_latest_playlist_containing_song(guild_id, song_id)
            if playlist:
                replaced = await asyncio.to_thread(
                    spotify.replace_track_in_playlist, playlist['spotify_playlist_id'], old_track_id, track
                )
                if replaced:
                    playlist_note = f"\nUpdated the playlist **{playlist['playlist_name']}**: {playlist['spotify_playlist_url']}"
                else:
                    playlist_note = "\nThe old track wasn't in the latest playlist, so the playlist is unchanged."
        except Exception as e:
            logger.error(f"Override saved but playlist update failed: {e}", exc_info=True)
            playlist_note = f"\n⚠️ Saved, but I couldn't update the Spotify playlist ({e}). Swap it manually."

    logger.info(f"Song override by {user_id} in guild {guild_id}: {stored_title} -> {track['id']}")
    return {
        'ok': True,
        'track': track,
        'message': (
            f"✅ **{stored_title}** will now use [{track['name']}]({track['url']}) by {track['artist']}. "
            f"I'll remember this for future setlists.{playlist_note}"
        ),
    }


def register_autopick_commands(tree: app_commands.CommandTree, bot, db) -> None:
    """Register /jambot-autopick and /jambot-song-override."""

    def _is_approver_or_admin(interaction: discord.Interaction) -> bool:
        if interaction.user.id in db.get_approver_ids(interaction.guild_id):
            return True
        perms = getattr(interaction.user, 'guild_permissions', None)
        return bool(perms and perms.administrator)

    @tree.command(
        name="jambot-autopick",
        description="Show or change automatic song picking (Admin only)"
    )
    @app_commands.describe(
        mode="off = admins approve everything; shadow = log the AI's picks only; auto = post confident picks without approval",
        threshold="Confidence from 0.5 to 1.0 needed to auto-approve a pick (default 0.85)",
    )
    @app_commands.choices(mode=[
        app_commands.Choice(name="off", value="off"),
        app_commands.Choice(name="shadow", value="shadow"),
        app_commands.Choice(name="auto", value="auto"),
    ])
    @app_commands.checks.has_permissions(administrator=True)
    async def autopick_command(
        interaction: discord.Interaction,
        mode: Optional[app_commands.Choice[str]] = None,
        threshold: Optional[app_commands.Range[float, 0.5, 1.0]] = None,
    ):
        service = AutoPickService(db)
        if mode is not None or threshold is not None:
            ok = db.set_auto_pick_settings(
                interaction.guild_id,
                mode=mode.value if mode else None,
                threshold=float(threshold) if threshold is not None else None,
            )
            if not ok:
                await interaction.response.send_message(
                    "❌ Jambot isn't configured for this server yet. Run `/jambot-setup` first.",
                    ephemeral=True,
                )
                return
            logger.info(
                f"Auto-pick settings changed by {interaction.user.id} in guild {interaction.guild_id}: "
                f"mode={mode.value if mode else None} threshold={threshold}"
            )
        s = service.get_settings(interaction.guild_id)
        key_note = "" if Config.OPENROUTER_API_KEY else "\n⚠️ `OPENROUTER_API_KEY` is not set on the server, so the AI judge can't run yet."
        descriptions = {
            'off': "Admins approve every new song (classic behaviour).",
            'shadow': "The AI judges new songs and logs its picks, but admins still approve everything.",
            'auto': "Confident AI picks are saved and posted with no approval. Unsure songs still come to you.",
        }
        await interaction.response.send_message(
            f"🤖 **Automatic song picking**\n"
            f"Mode: **{s.mode}** ({s.mode_source}) - {descriptions[s.mode]}\n"
            f"Confidence threshold: **{s.threshold:.2f}** ({s.threshold_source})\n"
            f"Model: `{Config.AUTO_PICK_MODEL}`{key_note}\n\n"
            f"Wrong pick? `/jambot-song-override`.",
            ephemeral=True,
        )

    @autopick_command.error
    async def autopick_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.errors.MissingPermissions):
            await interaction.response.send_message(
                "❌ You need administrator permissions to use this command.", ephemeral=True
            )
        else:
            logger.error(f"Error in autopick command: {error}", exc_info=True)
            await interaction.response.send_message("❌ An error occurred while processing the command.", ephemeral=True)

    @tree.command(
        name="jambot-song-override",
        description="Replace the remembered Spotify version of a song (Approver only)"
    )
    @app_commands.describe(
        song="Song title as it appears in setlists",
        spotify_url="Spotify track link for the version you want",
        update_playlist="Also swap the track in the most recent playlist (default: yes)",
    )
    async def song_override_command(
        interaction: discord.Interaction,
        song: str,
        spotify_url: str,
        update_playlist: bool = True,
    ):
        try:
            if not _is_approver_or_admin(interaction):
                await interaction.response.send_message(
                    "❌ Only song approvers or administrators can use this command.", ephemeral=True
                )
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            from src.spotify_client import SpotifyClient
            spotify = SpotifyClient(guild_id=interaction.guild_id)
            result = await override_song(
                db, spotify, interaction.guild_id, song, spotify_url,
                update_playlist=update_playlist, user_id=interaction.user.id,
            )
            await interaction.followup.send(result['message'], ephemeral=True)
        except Exception as e:
            logger.error(f"Error in song override command: {e}", exc_info=True)
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ Error: {e}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ Error: {e}", ephemeral=True)
