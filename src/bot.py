"""Main Discord bot implementation for Jambot."""
import discord
from discord.ext import commands, tasks
from typing import Optional, List, Dict, Any, Tuple
from src.config import Config
from src.logger import logger
from src.database import Database
from src.spotify_client import SpotifyClient
from src.setlist_parser import SetlistParser
from src.commands import JambotCommands
from src.chart_commands import ChartCommands
from src.rate_limiter import RateLimiter
from src.auto_pick import AutoPickService, all_songs_resolved, build_selections
from src.song_titles import strip_key_suffix
from src.songbook import build_playlist_announcement_message


class JamBot(commands.Bot):
    """Discord bot for managing bluegrass jam setlists and Spotify playlists."""

    # Emoji for approval workflow
    APPROVE_EMOJI = "✅"
    REJECT_EMOJI = "❌"
    SELECT_EMOJIS = ["1️⃣", "2️⃣", "3️⃣"]

    def __init__(self):
        """Initialize the jam bot."""
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.reactions = True

        super().__init__(command_prefix='@jambot ', intents=intents)

        self.db = Database()
        self._default_parser = SetlistParser()
        self._guild_parsers: Dict[int, SetlistParser] = {}  # Cache guild-specific parsers

        # Initialize rate limiter (will connect in setup_hook)
        self.rate_limiter = None
        if Config.REDIS_URL:
            self.rate_limiter = RateLimiter(
                redis_url=Config.REDIS_URL,
                max_requests=3,
                window_seconds=600  # 10 minutes
            )

        # LLM judge for songs with no stored version (off unless enabled per guild or via env)
        self.auto_pick = AutoPickService(self.db)

        self.commands_handler = JambotCommands(self, self.db)
        self.chart_commands = ChartCommands(self, self.db, rate_limiter=self.rate_limiter)

        # Track active approval workflows
        self.active_workflows: Dict[int, Dict] = {}  # message_id -> workflow data

        logger.info("JamBot initialized")

    def is_workflow_ready(self, workflow: Dict) -> Tuple[bool, List[str]]:
        """Check if a workflow has all required selections.

        Args:
            workflow: Workflow data dictionary.

        Returns:
            Tuple of (is_ready, list_of_missing_song_titles).
        """
        song_matches = workflow.get('song_matches', [])
        selections = workflow.get('selections', {})

        missing_songs = []
        for match in song_matches:
            song_num = str(match['number'])
            # Song needs selection if it has spotify results but no selection yet
            if song_num not in selections and len(match.get('spotify_results', [])) > 0:
                missing_songs.append(match.get('title', f"Song #{match['number']}"))

        return len(missing_songs) == 0, missing_songs

    @tasks.loop(hours=6)
    async def cleanup_expired_workflows(self):
        """Background task to clean up expired workflows."""
        try:
            expired = self.db.get_expired_workflows()
            if not expired:
                logger.info("No expired workflows to clean up")
                return

            logger.info(f"Found {len(expired)} expired workflows to clean up")

            for workflow in expired:
                try:
                    # Update status to expired
                    self.db.update_workflow_status(
                        workflow['summary_message_id'],
                        'expired'
                    )

                    # Notify initiator/approvers about expiration
                    guild_id = workflow.get('guild_id')
                    if guild_id:
                        await self.notify_admin(
                            f"⏰ **Workflow Expired**\n\n"
                            f"Workflow #{workflow['id']} for setlist on "
                            f"{workflow.get('setlist_data', {}).get('date', 'unknown date')} "
                            f"has expired without completion.\n\n"
                            f"Use `/jambot-process` to create a new workflow if needed.",
                            guild_id=guild_id
                        )

                    # Cleanup from active workflows
                    self.cleanup_workflow(workflow)

                    logger.info(f"Cleaned up expired workflow {workflow['id']}")

                except Exception as e:
                    logger.error(
                        f"Error cleaning up workflow {workflow.get('id')}: {e}",
                        exc_info=True
                    )

        except Exception as e:
            logger.error(f"Error in cleanup_expired_workflows task: {e}", exc_info=True)

    @cleanup_expired_workflows.before_loop
    async def before_cleanup_expired_workflows(self):
        """Wait until bot is ready before starting cleanup task."""
        await self.wait_until_ready()

    def get_parser_for_guild(self, guild_id: int) -> SetlistParser:
        """Get a parser configured with guild-specific patterns if available.

        Args:
            guild_id: Discord guild (server) ID.

        Returns:
            SetlistParser configured with guild's custom patterns or defaults.
        """
        # Check cache first
        if guild_id in self._guild_parsers:
            return self._guild_parsers[guild_id]

        # Get custom patterns from database
        patterns = self.db.get_setlist_patterns(guild_id)
        intro_pattern = patterns.get('intro_pattern')
        song_pattern = patterns.get('song_pattern')

        # If guild has custom patterns, create a custom parser
        if intro_pattern or song_pattern:
            parser = SetlistParser(
                intro_pattern=intro_pattern,
                song_pattern=song_pattern
            )
            self._guild_parsers[guild_id] = parser
            logger.info(f"Created custom parser for guild {guild_id}")
            return parser

        # Otherwise use default parser
        return self._default_parser

    def invalidate_parser_cache(self, guild_id: int):
        """Invalidate the cached parser for a guild (after pattern update).

        Args:
            guild_id: Discord guild (server) ID.
        """
        if guild_id in self._guild_parsers:
            del self._guild_parsers[guild_id]
            logger.info(f"Invalidated parser cache for guild {guild_id}")

    @property
    def parser(self) -> SetlistParser:
        """Default parser property for backwards compatibility."""
        return self._default_parser

    async def setup_hook(self):
        """Called when the bot is setting up."""
        # Connect to Redis for rate limiting
        if self.rate_limiter:
            connected = await self.rate_limiter.connect()
            if connected:
                logger.info("Rate limiting enabled")
            else:
                logger.warning("Rate limiting disabled - Redis connection failed")
        else:
            logger.info("Rate limiting disabled - REDIS_URL not configured")

        # Start background task for expired workflow cleanup
        self.cleanup_expired_workflows.start()

        # Register slash commands
        await self.commands_handler.setup()
        await self.chart_commands.setup()

        # Sync commands with Discord
        try:
            synced = await self.tree.sync()
            logger.info(f"Synced {len(synced)} command(s)")
        except Exception as e:
            logger.error(f"Failed to sync commands: {e}", exc_info=True)

        logger.info("Bot setup complete")

    async def on_connect(self):
        """Called when the bot establishes a connection to Discord."""
        from src.health_state import health_state
        health_state.set_connected()
        logger.info("Successfully connected to Discord Gateway")

    async def on_ready(self):
        """Called when the bot successfully connects to Discord."""
        from src.health_state import health_state
        health_state.set_connected()
        logger.info(f"Bot logged in as {self.user} (ID: {self.user.id})")

        # Restore active workflows from database
        try:
            workflows = self.db.get_all_active_workflows()
            for workflow in workflows:
                summary_msg_id = workflow['summary_message_id']
                # Populate active_workflows dict for all message IDs
                for msg_id in workflow['message_ids'] + [summary_msg_id]:
                    self.active_workflows[msg_id] = workflow
            logger.info(f"Restored {len(workflows)} active workflows from database")
        except Exception as e:
            logger.error(f"Failed to restore workflows from database: {e}", exc_info=True)

        logger.info("Bot is ready. Use /jambot-setup to configure jam leaders and approvers in each server.")

    async def close(self):
        """Close bot and cleanup resources."""
        # Close Redis connection gracefully
        if self.rate_limiter:
            await self.rate_limiter.close()

        # Close parent bot connection
        await super().close()
        logger.info("Bot closed and cleaned up resources")

    async def on_disconnect(self):
        """Called when the bot disconnects from Discord."""
        from src.health_state import health_state
        health_state.set_disconnected()

        logger.warning("Disconnected from Discord")

    async def on_resumed(self):
        """Called when the bot resumes its WebSocket session after a transient
        disconnect. discord.py fires this instead of on_connect for session
        resumes, so we must mark health as connected here too — otherwise the
        bot stays falsely marked unhealthy forever after the first reconnect.
        """
        from src.health_state import health_state
        health_state.set_connected()
        logger.info("Discord session resumed")

    async def on_error(self, event, *args, **kwargs):
        """Called when an error occurs."""
        logger.error(f"Error in event {event}", exc_info=True)

    async def on_message(self, message: discord.Message):
        """Handle incoming messages.

        Args:
            message: Discord message object.
        """
        # Ignore bot's own messages
        if message.author.id == self.user.id:
            return

        # Handle DM messages (for manual song selection)
        if not message.guild:
            await self.handle_dm_message(message)
            return

        # Log all messages for debugging
        logger.info(f"Received message from {message.author} (ID: {message.author.id})")
        logger.info(f"Message content preview: {message.content[:100]}...")

        # Get guild-specific parser (with custom patterns if configured)
        parser = self.get_parser_for_guild(message.guild.id)

        # Check if message is from a jam leader
        if self.db.is_jam_leader(message.guild.id, message.author.id):
            if parser.is_setlist_message(message.content):
                logger.info(f"Detected setlist message from jam leader in channel {message.channel.id}")
                await self.handle_setlist_message(message)

        # Also fall back to env var for backwards compatibility during migration
        elif Config.DISCORD_JAM_LEADER_ID and str(message.author.id) == Config.DISCORD_JAM_LEADER_ID:
            if parser.is_setlist_message(message.content):
                logger.info(f"Detected setlist message from jam leader (env var) in channel {message.channel.id}")
                await self.handle_setlist_message(message)

        # Handle @mention chord chart requests (user mention or "jambot" role mention)
        bot_mentioned = self.user and self.user.mentioned_in(message) and not message.mention_everyone
        jambot_role_mentioned = any(
            'jambot' in role.name.lower() for role in message.role_mentions
        )
        if bot_mentioned or jambot_role_mentioned:
            await self.chart_commands.handle_mention(message)

        # Process commands
        await self.process_commands(message)

    async def handle_dm_message(self, message: discord.Message):
        """Handle DM messages for manual song selection.

        Allows users to reply to song embed messages with Spotify URLs
        to manually specify a track instead of using bot suggestions.

        Args:
            message: Discord DM message object.
        """
        try:
            logger.info(f"Received DM from {message.author} (ID: {message.author.id})")
            logger.info(f"DM content: {message.content[:200]}")

            # Check if message is a reply to one of our embeds
            if not message.reference or not message.reference.message_id:
                logger.info("DM is not a reply to another message")
                return

            replied_msg_id = message.reference.message_id
            logger.info(f"DM is a reply to message ID: {replied_msg_id}")

            # Find which workflow this message belongs to
            workflow_id = None
            song_number = None

            logger.info(f"Searching through {len(self.active_workflows)} active workflows")
            for wf_id, workflow in self.active_workflows.items():
                logger.info(f"  Workflow {wf_id} has {len(workflow['message_ids'])} messages")
                if replied_msg_id in workflow['message_ids']:
                    workflow_id = wf_id
                    # Find which song this message corresponds to
                    msg_index = workflow['message_ids'].index(replied_msg_id)
                    if msg_index < len(workflow['song_matches']):
                        song_number = workflow['song_matches'][msg_index]['number']
                    logger.info(f"Found workflow {wf_id} for song {song_number}")
                    break

            if not workflow_id or song_number is None:
                logger.info("DM reply not associated with any active workflow")
                logger.info(f"  Replied message ID: {replied_msg_id}")
                logger.info(f"  Active workflow IDs: {list(self.active_workflows.keys())}")
                return

            # Parse Spotify URL from message content
            spotify_url = None
            for word in message.content.split():
                if 'spotify.com/track/' in word or 'open.spotify.com/track/' in word:
                    spotify_url = word.strip('<>')  # Remove Discord's angle brackets
                    break

            if not spotify_url:
                await message.reply(
                    "❌ Please provide a Spotify track URL.\n"
                    "Example: `https://open.spotify.com/track/...`"
                )
                return

            # Validate and get track info
            logger.info(f"User provided manual Spotify URL for song {song_number}: {spotify_url}")

            # Get guild_id from workflow
            workflow = self.active_workflows[workflow_id]
            guild_id = workflow.get('guild_id', 0)

            # Create Spotify client for this guild
            spotify = SpotifyClient(guild_id=guild_id)
            track_info = spotify.get_track_from_url(spotify_url)

            if not track_info:
                await message.reply(
                    "❌ Invalid Spotify track URL or unable to fetch track information.\n"
                    "Please check the URL and try again."
                )
                return

            # Persist song to database immediately
            workflow = self.active_workflows[workflow_id]
            song_title = None
            for match in workflow["song_matches"]:
                if match["number"] == song_number:
                    song_title = match.get("title") or match.get("name")
                    break
            
            try:
                self.db.add_or_update_song(
                    guild_id=guild_id,
                    song_title=song_title,
                    spotify_track_id=track_info["id"],
                    spotify_track_name=track_info["name"],
                    artist=track_info["artist"],
                    album=track_info["album"],
                    spotify_url=track_info["url"]
                )
                logger.info(f"Stored manual song submission for '{track_info['name']}' via DM reply")
            except Exception as db_error:
                logger.error(f"Failed to persist manual song submission to database: {db_error}", exc_info=True)
                # Continue to send confirmation message even if database storage fails
            
            # Update workflow selection (use string key for JSONB compatibility)
            workflow["selections"][str(song_number)] = track_info

            # Persist to database
            try:
                summary_msg_id = workflow.get('summary_message_id')
                if summary_msg_id:
                    self.db.update_workflow_selection(summary_msg_id, song_number, track_info)
                    logger.info(f"Persisted manual selection for song {song_number} to database")
            except Exception as e:
                logger.error(f"Failed to persist manual selection to database: {e}", exc_info=True)

            logger.info(
                f"Updated song {song_number} with manual selection: "
                f"{track_info['name']} by {track_info['artist']}"
            )

            # Send confirmation
            await message.reply(
                f"✅ **Manual selection confirmed!**\n"
                f"Song #{song_number}: [{track_info['name']}]({track_info['url']})\n"
                f"Artist: {track_info['artist']}\n"
                f"Album: {track_info['album']}"
            )

        except Exception as e:
            logger.error(f"Error handling DM message: {e}", exc_info=True)
            await message.reply(
                "❌ An error occurred while processing your request. "
                "Please try again or contact an administrator."
            )

    async def handle_setlist_message(self, message: discord.Message, triggered_by_user_id: int = None):
        """Process a detected setlist message.

        Args:
            message: Discord message containing the setlist.
            triggered_by_user_id: Optional user ID who triggered this manually (for /jambot-process).
        """
        try:
            # Get guild-specific parser (with custom patterns if configured)
            guild_id = message.guild.id if message.guild else 0
            parser = self.get_parser_for_guild(guild_id)

            # Parse the setlist
            setlist_data = parser.parse_setlist(message.content)
            if not setlist_data:
                logger.error(
                    "Failed to parse setlist message. The message was detected as a setlist "
                    "but couldn't be parsed. Check if the format matches the expected patterns."
                )
                await self.notify_admin(
                    f"⚠️ Failed to parse setlist message from {message.jump_url}\n"
                    f"The intro was detected but songs couldn't be extracted.\n"
                    f"Use `/jambot-learn-patterns` to configure custom setlist patterns for your server.",
                    guild_id=guild_id
                )
                return

            # Search for songs on Spotify and check database
            guild_id = message.guild.id if message.guild else 0
            settings = self.auto_pick.get_settings(guild_id)
            if settings.mode != 'off' and not self.auto_pick.picker.available:
                # No OPENROUTER_API_KEY: skip the judge entirely and quietly (classic flow)
                logger.debug("Auto-pick mode is %s but no OPENROUTER_API_KEY is set; skipping judge", settings.mode)
                settings.mode = 'off'
            # In shadow/auto mode the judge does its own (wider) Spotify search.
            song_matches = await self.find_song_matches(
                setlist_data['songs'], guild_id, search_missing=(settings.mode == 'off')
            )

            report = None
            if settings.mode in ('shadow', 'auto'):
                try:
                    report = await self.auto_pick.apply(
                        guild_id, song_matches, SpotifyClient(guild_id=guild_id), settings
                    )
                except Exception as e:
                    # Never lose a setlist because the judge failed: fall back to classic flow.
                    logger.error(f"Auto-pick failed, falling back to admin approval: {e}", exc_info=True)
                    report = None
                    settings = None
                    song_matches = await self.find_song_matches(setlist_data['songs'], guild_id)

            if settings and settings.mode == 'auto' and report and all_songs_resolved(song_matches):
                # Everything has a stored or confident pick: post with no human step.
                logger.info(
                    f"Auto-posting setlist for {setlist_data['date']}: "
                    f"{len(report.auto_approved)} auto-picked, {len(report.stored)} stored"
                )
                workflow = {
                    'setlist_data': setlist_data,
                    'song_matches': song_matches,
                    'original_channel_id': message.channel.id,
                    'guild_id': guild_id,
                    'selections': build_selections(song_matches),
                    'message_ids': [],
                    'auto_posted': True,
                }
                await self.create_playlist_from_workflow(workflow)
                return

            # Otherwise send the approval workflow to admins. In auto mode only the
            # songs the judge was unsure about need a decision; the rest arrive
            # pre-selected.
            await self.send_approval_workflow(
                setlist_data=setlist_data,
                song_matches=song_matches,
                original_channel_id=message.channel.id,
                guild_id=guild_id,
                triggered_by_user_id=triggered_by_user_id
            )

        except Exception as e:
            logger.error(f"Error handling setlist message: {e}", exc_info=True)
            await self.notify_admin(
                f"❌ Error processing setlist: {e}",
                guild_id=message.guild.id if message.guild else None
            )

    async def find_song_matches(
        self, songs: List[Dict], guild_id: int, search_missing: bool = True
    ) -> List[Dict[str, Any]]:
        """Find Spotify matches for a list of songs within a specific guild.

        Args:
            songs: List of song dictionaries with 'title' and 'number'.
            guild_id: Discord guild (server) ID.
            search_missing: Search Spotify (top 3) for songs without a stored version.
                False when the auto-pick judge will run its own wider search.

        Returns:
            List of match dictionaries with song info and Spotify results.
        """
        matches = []

        # Create Spotify client for this guild
        spotify = SpotifyClient(guild_id=guild_id)

        for song in songs:
            # Keys like " – G" are not part of the song's name
            song_title = strip_key_suffix(song['title']) or song['title']
            logger.info(f"Searching for song in guild {guild_id}: {song_title}")

            # Check database first (guild-scoped, tolerant of case/punctuation/key suffixes)
            db_song = self.db.find_song(guild_id, song_title)
            if db_song:
                logger.info(f"Found stored version for: {song_title}")
                match = {
                    'number': song['number'],
                    'title': song_title,
                    # Optional key from the setlist (songbook links); unused by Spotify/DB.
                    'key': song.get('key'),
                    'stored_version': {
                        'id': db_song['spotify_track_id'],
                        'name': db_song['spotify_track_name'],
                        'artist': db_song['artist'],
                        'album': db_song['album'],
                        'url': db_song['spotify_url'],
                        'uri': f"spotify:track:{db_song['spotify_track_id']}",
                    },
                    'stored_source': db_song.get('selection_source') or 'admin',
                    'spotify_results': [],
                }
            else:
                # Search Spotify
                spotify_results = spotify.search_song(song_title, limit=3) if search_missing else []
                logger.info(f"Spotify search returned {len(spotify_results)} results")
                match = {
                    'number': song['number'],
                    'title': song_title,
                    'key': song.get('key'),
                    'stored_version': None,
                    'spotify_results': spotify_results,
                }

            matches.append(match)

        return matches

    async def send_approval_workflow(
        self,
        setlist_data: Dict,
        song_matches: List[Dict],
        original_channel_id: int,
        guild_id: int,
        triggered_by_user_id: int = None
    ):
        """Send approval workflow DM to all configured approvers.

        Args:
            setlist_data: Parsed setlist data.
            song_matches: List of song matches from database/Spotify.
            original_channel_id: ID of channel where setlist was posted.
            guild_id: Discord guild (server) ID.
            triggered_by_user_id: Optional user ID who triggered this (will also receive workflow).
        """
        try:

            # Get approver IDs from database
            approver_ids = self.db.get_approver_ids(guild_id)
            logger.info(f"Approver IDs from database for guild {guild_id}: {approver_ids}")

            # Fall back to env var if no approvers configured
            if not approver_ids and Config.DISCORD_ADMIN_ID:
                approver_ids = [int(Config.DISCORD_ADMIN_ID)]
                logger.info("Using fallback admin from environment variable")

            # If triggered manually, ensure that user also gets the workflow
            if triggered_by_user_id and triggered_by_user_id not in approver_ids:
                approver_ids = list(approver_ids) + [triggered_by_user_id]
                logger.info(f"Added triggering user {triggered_by_user_id} to approver list")

            if not approver_ids:
                logger.error(
                    "No approvers configured for this guild. "
                    "Use /jambot-setup to add approvers who can approve Spotify playlists."
                )
                return

            logger.info(f"Sending approval workflow to {len(approver_ids)} user(s): {approver_ids}")

            # Send workflow to all approvers
            for approver_id in approver_ids:
                try:
                    await self._send_approval_workflow_to_user(
                        approver_id,
                        setlist_data,
                        song_matches,
                        original_channel_id,
                        guild_id
                    )
                except Exception as e:
                    logger.error(f"Failed to send approval workflow to user {approver_id}: {e}", exc_info=True)

        except Exception as e:
            logger.error(f"Error sending approval workflow: {e}", exc_info=True)

    async def _send_approval_workflow_to_user(
        self,
        user_id: int,
        setlist_data: Dict,
        song_matches: List[Dict],
        original_channel_id: int,
        guild_id: int = 0
    ):
        """Send approval workflow DM to a specific user.

        Args:
            user_id: Discord user ID to send workflow to.
            setlist_data: Parsed setlist data.
            song_matches: List of song matches from database/Spotify.
            original_channel_id: ID of channel where setlist was posted.
            guild_id: Discord guild (server) ID.
        """
        # Get user
        user = await self.fetch_user(user_id)
        if not user:
            logger.error(
                f"Could not find user {user_id}. "
                f"User may have left the server or bot lacks permissions. "
                f"Use /jambot-setup to update approvers."
            )
            return

        # Create DM channel
        dm_channel = await user.create_dm()

        # Track selections for this workflow
        workflow_data = {
            'setlist_data': setlist_data,
            'song_matches': song_matches,
            'original_channel_id': original_channel_id,
            'guild_id': guild_id,  # Store guild_id for DM handlers
            'selections': {},  # song_number -> track_info
            'message_ids': [],  # DM message IDs for reaction tracking
        }

        # Send song-by-song for approval
        for match in song_matches:
            song_embed = await self.create_song_approval_embed(match)
            msg = await dm_channel.send(embed=song_embed)
            workflow_data['message_ids'].append(msg.id)

            # Add reaction emojis based on options
            if match['stored_version']:
                # Pre-approved version - just add checkmark
                await msg.add_reaction(self.APPROVE_EMOJI)
                # Auto-select stored version
                workflow_data['selections'][match['number']] = match['stored_version']
            elif match.get('auto_pick'):
                # Judge was confident: pre-select it, but keep 1-3 reactions so the
                # admin can swap to another option before the playlist is created.
                workflow_data['selections'][str(match['number'])] = build_selections([match])[str(match['number'])]
                await msg.add_reaction(self.APPROVE_EMOJI)
                for i in range(min(len(match['spotify_results']), 3)):
                    await msg.add_reaction(self.SELECT_EMOJIS[i])
            elif len(match['spotify_results']) == 0:
                # No matches - add X emoji
                await msg.add_reaction(self.REJECT_EMOJI)
            elif len(match['spotify_results']) == 1 and not match.get('judge_rejected'):
                # Single match - add checkmark to confirm
                await msg.add_reaction(self.APPROVE_EMOJI)
                # Auto-select the single result
                workflow_data['selections'][match['number']] = match['spotify_results'][0]
            else:
                # Multiple matches (or a single one the judge rejected) - add number emojis
                for i in range(min(len(match['spotify_results']), 3)):
                    await msg.add_reaction(self.SELECT_EMOJIS[i])

        # Send summary and final approval message
        pending = [
            m for m in song_matches
            if not m.get('stored_version') and not m.get('auto_pick')
        ]
        auto_count = sum(1 for m in song_matches if m.get('auto_pick'))
        summary_text = "✅ **Review complete! React with ✅ to create the playlist or ❌ to cancel.**"
        if auto_count:
            summary_text = (
                f"🤖 **{auto_count} song(s) were picked automatically and "
                f"{len(pending)} need your decision.** Change any pick by reacting 1️⃣-3️⃣ "
                f"or replying with a Spotify link (your choice is remembered).\n\n" + summary_text
            )
        summary_msg = await dm_channel.send(summary_text)
        await summary_msg.add_reaction(self.APPROVE_EMOJI)
        await summary_msg.add_reaction(self.REJECT_EMOJI)

        workflow_data['summary_message_id'] = summary_msg.id

        # Store workflow data
        for msg_id in workflow_data['message_ids'] + [summary_msg.id]:
            self.active_workflows[msg_id] = workflow_data

        # Persist to database
        try:
            self.db.save_workflow(workflow_data, summary_msg.id)
            logger.info(f"Persisted workflow {summary_msg.id} to database")
        except Exception as e:
            logger.error(f"Failed to persist workflow to database: {e}", exc_info=True)
            # Continue - in-memory workflow still functional

        logger.info(f"Sent approval workflow to user {user_id} for {len(song_matches)} songs")

    async def create_song_approval_embed(self, match: Dict) -> discord.Embed:
        """Create an embed for song approval.

        Args:
            match: Song match dictionary.

        Returns:
            Discord embed for the song.
        """
        song_num = match['number']
        song_title = match['title']

        if match['stored_version']:
            # Stored version
            track = match['stored_version']
            embed = discord.Embed(
                title=f"{song_num}. {song_title}",
                description="✅ **Stored Version (Pre-approved)**",
                color=discord.Color.green()
            )
            embed.add_field(
                name="Track",
                value=f"[{track['name']}]({track['url']})\n{track['url']}",
                inline=False
            )
            embed.add_field(name="Artist", value=track['artist'], inline=True)
            embed.add_field(name="Album", value=track['album'], inline=True)

        elif match.get('auto_pick'):
            # Confident judge pick: pre-selected, admin may change it
            track = match['auto_pick']
            pct = int(round(float(track.get('confidence') or 0) * 100))
            embed = discord.Embed(
                title=f"{song_num}. {song_title}",
                description=(
                    f"🤖 **Auto-picked** ({pct}% confident)\n"
                    f"_{track.get('reason', '')}_\n"
                    "React 1️⃣-3️⃣ or reply with a Spotify link to change it."
                ),
                color=discord.Color.teal()
            )
            embed.add_field(
                name="Track",
                value=f"[{track['name']}]({track['url']})\n{track['url']}",
                inline=False
            )
            embed.add_field(name="Artist", value=track['artist'], inline=True)
            embed.add_field(name="Album", value=track['album'], inline=True)
            others = match['spotify_results'][1:3]
            for i, alt in enumerate(others, start=1):
                embed.add_field(
                    name=f"{self.SELECT_EMOJIS[i]} Alternative",
                    value=f"[{alt['name']}]({alt['url']})\n{alt['artist']} - {alt['album']}",
                    inline=False
                )

        elif not match['spotify_results']:
            # No matches
            embed = discord.Embed(
                title=f"{song_num}. {song_title}",
                description="❌ **No matches found**\nReply with Spotify track link to add manually.",
                color=discord.Color.red()
            )

        elif len(match['spotify_results']) == 1 and not match.get('judge_rejected'):
            # Single match
            track = match['spotify_results'][0]
            embed = discord.Embed(
                title=f"{song_num}. {song_title}",
                description="✅ **1 match found - React to approve**",
                color=discord.Color.blue()
            )
            embed.add_field(
                name="Track",
                value=f"[{track['name']}]({track['url']})\n{track['url']}",
                inline=False
            )
            embed.add_field(name="Artist", value=track['artist'], inline=True)
            embed.add_field(name="Album", value=track['album'], inline=True)

        else:
            # Multiple matches
            embed = discord.Embed(
                title=f"{song_num}. {song_title}",
                description=f"🎵 **{len(match['spotify_results'])} matches found - React to select**",
                color=discord.Color.gold()
            )
            suggestion = match.get('suggestion') or {}
            for i, track in enumerate(match['spotify_results'][:3]):
                star = " ⭐ judge's best guess" if suggestion.get('id') and suggestion.get('id') == track.get('id') else ""
                embed.add_field(
                    name=f"{self.SELECT_EMOJIS[i]} Option {i + 1}{star}",
                    value=f"[{track['name']}]({track['url']})\n{track['artist']} - {track['album']}\n{track['url']}",
                    inline=False
                )

        # Judge commentary for songs it was not confident enough to auto-approve
        suggestion = match.get('suggestion')
        if suggestion and not match.get('auto_pick') and not match['stored_version']:
            pct = int(round(float(suggestion.get('confidence') or 0) * 100))
            if match.get('judge_rejected'):
                note = f"🤖 None of these looked like the right song. {suggestion.get('reason', '')}"
            else:
                note = f"🤖 Not sure enough to auto-pick ({pct}%). {suggestion.get('reason', '')}"
            embed.set_footer(text=note[:2000])
        elif match.get('stored_version') and match.get('stored_source') == 'auto':
            embed.set_footer(text="Chosen automatically earlier. Reply with a Spotify link to replace it.")

        return embed

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        """Handle reaction additions for approval workflow and satisfaction ratings.

        Uses raw reaction event for reliability - doesn't require message to be cached.

        Args:
            payload: Raw reaction event payload.
        """
        # Ignore bot's own reactions
        if payload.user_id == self.user.id:
            return

        # Check for satisfaction reaction on playlist messages
        emoji_str = str(payload.emoji)
        satisfaction_messages = getattr(self, '_satisfaction_messages', {})
        if payload.message_id in satisfaction_messages:
            if emoji_str in ["👍", "👎"]:
                msg_data = satisfaction_messages[payload.message_id]
                # Prevent duplicate votes from same user
                if payload.user_id not in msg_data['voters']:
                    msg_data['voters'].add(payload.user_id)
                    rating = 1 if emoji_str == "👍" else -1
                    self.db.save_satisfaction_rating(
                        msg_data['guild_id'],
                        msg_data['playlist_id'],
                        rating
                    )
                    logger.info(
                        f"Recorded satisfaction rating {rating} for playlist "
                        f"{msg_data['playlist_id']} from user {payload.user_id}"
                    )
            return

        # Check if reaction is on an active workflow message
        if payload.message_id not in self.active_workflows:
            return

        logger.info(f"Received reaction {payload.emoji} on workflow message {payload.message_id}")

        workflow = self.active_workflows[payload.message_id]
        emoji_str = str(payload.emoji)

        # Check if this is the summary message
        if payload.message_id == workflow.get('summary_message_id'):
            if emoji_str == self.APPROVE_EMOJI:
                await self.create_playlist_from_workflow(workflow)
            elif emoji_str == self.REJECT_EMOJI:
                # Get the channel to send cancellation message
                try:
                    user = await self.fetch_user(payload.user_id)
                    dm_channel = await user.create_dm()
                    await dm_channel.send("❌ Playlist creation cancelled.")
                except Exception as e:
                    logger.error(f"Failed to send cancellation message: {e}")
                logger.info(f"Cleaning up workflow {workflow.get('summary_message_id')} after cancellation")
                self.cleanup_workflow(workflow)
            return

        # Handle song selection reactions
        # Find which song this message corresponds to
        try:
            msg_index = workflow['message_ids'].index(payload.message_id)
        except ValueError:
            logger.warning(f"Message {payload.message_id} not found in workflow message_ids")
            return

        match = workflow['song_matches'][msg_index]

        if emoji_str in self.SELECT_EMOJIS:
            # Multiple choice selection
            idx = self.SELECT_EMOJIS.index(emoji_str)
            if idx < len(match['spotify_results']):
                track_info = match['spotify_results'][idx]
                
                # Persist song to database immediately
                guild_id = workflow.get('guild_id', 0)
                song_title = match.get('name') or match.get('title')
                
                try:
                    self.db.add_or_update_song(
                        guild_id=guild_id,
                        song_title=song_title,
                        spotify_track_id=track_info["id"],
                        spotify_track_name=track_info["name"],
                        artist=track_info["artist"],
                        album=track_info["album"],
                        spotify_url=track_info["url"]
                    )
                    logger.info(f"Stored emoji reaction song selection for '{track_info['name']}' via reaction")
                except Exception as db_error:
                    logger.error(f"Failed to persist emoji reaction selection to database: {db_error}", exc_info=True)
                    # Continue to send confirmation message even if database storage fails
                
                workflow['selections'][str(match['number'])] = track_info
                logger.info(f"Admin selected option {idx + 1} for song {match['number']}")

                # Persist selection to database
                try:
                    summary_msg_id = workflow.get('summary_message_id')
                    if summary_msg_id:
                        self.db.update_workflow_selection(summary_msg_id, match['number'], track_info)
                        logger.info(f"Persisted selection for song {match['number']} to database")
                except Exception as e:
                    logger.error(f"Failed to persist selection to database: {e}", exc_info=True)

                # Send confirmation via DM
                try:
                    user = await self.fetch_user(payload.user_id)
                    dm_channel = await user.create_dm()
                    await dm_channel.send(f"✅ Selected option {idx + 1} for **{match['title']}**")
                except Exception as e:
                    logger.error(f"Failed to send selection confirmation: {e}")

    async def create_playlist_from_workflow(self, workflow: Dict):
        """Create Spotify playlist from approved workflow.

        Args:
            workflow: Workflow data dictionary.
        """
        try:
            setlist_data = workflow['setlist_data']
            selections = workflow['selections']

            # Verify all songs have selections (except rejected ones)
            # Use string keys for comparison since JSONB always uses string keys
            missing_songs = []
            for match in workflow['song_matches']:
                if str(match['number']) not in selections and len(match['spotify_results']) > 0:
                    missing_songs.append(match['title'])

            if missing_songs:
                # Get approvers from database using guild_id from workflow
                guild_id = workflow.get('guild_id')
                workflow_id = workflow.get('id', 'unknown')
                approver_ids = self.db.get_approver_ids(guild_id) if guild_id else []

                # Fall back to env var if no approvers configured
                if not approver_ids and Config.DISCORD_ADMIN_ID:
                    approver_ids = [int(Config.DISCORD_ADMIN_ID)]

                error_message = (
                    f"⚠️ **Cannot create playlist** (Workflow #{workflow_id})\n\n"
                    f"**Missing selections for:**\n" +
                    "\n".join(f"- {song}" for song in missing_songs) +
                    "\n\n**How to fix:**\n"
                    "1. Select the missing songs using reactions (1️⃣, 2️⃣, 3️⃣) or reply with a Spotify URL\n"
                    f"2. Run `/jambot-retry {workflow_id}` to create the playlist\n\n"
                    f"Or use `/jambot-workflow-status` to check your workflows, "
                    f"or `/jambot-cancel-workflow {workflow_id}` to cancel."
                )

                if approver_ids:
                    # Notify the first approver about the issue
                    admin = await self.fetch_user(approver_ids[0])
                    dm_channel = await admin.create_dm()
                    await dm_channel.send(error_message)
                else:
                    logger.error(f"Cannot notify about missing songs - no approvers configured: {missing_songs}")
                logger.info(
                    f"Workflow {workflow.get('summary_message_id')} remains active (not cleaned up) "
                    f"so user can correct missing song selections and re-add ✅ reaction to retry playlist creation"
                )
                return

            # Get guild configuration for playlist name and channel
            channel = self.get_channel(workflow['original_channel_id'])
            guild_id = channel.guild.id if channel and hasattr(channel, 'guild') else None

            # Get configuration to determine playlist name and target channel
            config = self.db.get_bot_configuration(guild_id) if guild_id else None

            # Determine playlist name from template or use default
            if config and config.get('playlist_name_template'):
                playlist_name = config['playlist_name_template'].format(
                    date=setlist_data['date'],
                    time=setlist_data['time']
                )
            else:
                playlist_name = f"Bluegrass Jam {setlist_data['date']}"

            # Determine target channel - use configured channel if set, otherwise original
            target_channel_id = workflow['original_channel_id']
            if config and config.get('channel_id'):
                target_channel_id = config['channel_id']
                logger.info(f"Using configured channel {target_channel_id} for playlist posting")

            # Create setlist in database
            setlist_id = self.db.create_setlist(
                guild_id=guild_id or 0,
                date=setlist_data['date'],
                time=setlist_data['time'],
                playlist_name=playlist_name
            )

            # Prepare track URIs and update database
            # Sort by numeric value since keys are strings from JSONB
            track_uris = []
            for song_num in sorted(selections.keys(), key=int):
                track = selections[song_num]

                # Find original song match (compare with int since match['number'] is int)
                match_for_song = next(
                    m for m in workflow['song_matches']
                    if m['number'] == int(song_num)
                )
                song_title = match_for_song['title']
                selection_source = track.get('selection_source') or 'admin'

                # Add/update song in database. Auto picks are stored as the preferred
                # version, marked 'auto' so admins can tell and override them.
                song_id = self.db.add_or_update_song(
                    guild_id=guild_id or 0,
                    song_title=song_title,
                    spotify_track_id=track['id'],
                    spotify_track_name=track['name'],
                    artist=track['artist'],
                    album=track['album'],
                    spotify_url=track['url'],
                    selection_source=selection_source,
                    auto_confidence=track.get('auto_confidence'),
                    auto_reason=track.get('auto_reason'),
                )

                # Close the loop on the judge's decision (used to measure agreement)
                if match_for_song.get('decision_id'):
                    try:
                        self.db.resolve_pick_decision(
                            match_for_song['decision_id'], track['id'],
                            'auto' if selection_source == 'auto' else 'admin'
                        )
                    except Exception as e:
                        logger.warning(f"Could not resolve pick decision: {e}")

                # Link song to setlist
                self.db.add_setlist_song(setlist_id, song_id, position=int(song_num))

                # Add to playlist
                track_uris.append(track['uri'])

            # Create Spotify client for this guild
            spotify = SpotifyClient(guild_id=guild_id)

            # Create Spotify playlist
            playlist_info = spotify.create_playlist(
                name=playlist_name,
                description=f"Bluegrass jam setlist for {setlist_data['time']} on {setlist_data['date']}",
                public=True
            )

            # Add tracks
            spotify.add_tracks_to_playlist(playlist_info['id'], track_uris)

            # Update database with playlist info
            self.db.update_setlist_playlist(
                setlist_id,
                playlist_info['id'],
                playlist_info['url']
            )

            # Track usage analytics
            self.db.track_usage_event(
                guild_id or 0,
                'playlist_created',
                {'song_count': len(track_uris)}
            )

            # Post to target channel with satisfaction reactions.
            # Both the admin-approval path and auto-post path share this method,
            # so the optional songbook link is included for either when configured.
            target_channel = self.get_channel(target_channel_id)
            if target_channel:
                playlist_message = build_playlist_announcement_message(
                    playlist_name=playlist_name,
                    playlist_url=playlist_info['url'],
                    song_count=len(track_uris),
                    songs=setlist_data.get('songs') or [],
                    date=setlist_data.get('date'),
                )
                playlist_msg = await target_channel.send(playlist_message)
                # Add satisfaction reaction options
                await playlist_msg.add_reaction("👍")
                await playlist_msg.add_reaction("👎")

                # Store message ID for tracking reactions
                self._satisfaction_messages = getattr(self, '_satisfaction_messages', {})
                self._satisfaction_messages[playlist_msg.id] = {
                    'guild_id': guild_id,
                    'playlist_id': playlist_info['id'],
                    'voters': set()  # Track who has voted to prevent duplicates
                }

            # Notify approvers
            admin_message = (
                f"✅ **Playlist created successfully!**\n"
                f"{playlist_info['url']}\n"
                f"Posted to <#{target_channel_id}>"
            )
            auto_lines = []
            for m in workflow['song_matches']:
                pick = m.get('auto_pick')
                if pick and selections.get(str(m['number']), {}).get('selection_source') == 'auto':
                    pct = int(round(float(pick.get('confidence') or 0) * 100))
                    auto_lines.append(
                        f"- **{m['title']}**: {pick['name']} - {pick['artist']} ({pct}%) {pick.get('reason', '')}"
                    )
            if auto_lines:
                admin_message += (
                    ("\n\n🤖 **Posted automatically, no approval needed.**" if workflow.get('auto_posted') else
                     "\n\n🤖 **Auto-picked songs:**") +
                    "\n" + "\n".join(auto_lines) +
                    "\n\nWrong version? Run `/jambot-song-override` with the song title and a Spotify link; "
                    "it fixes the playlist and is remembered for next time."
                )
            await self.notify_admin(admin_message[:1900], guild_id=guild_id)

            logger.info(f"Successfully created playlist: {playlist_name}")
            logger.info(f"Cleaning up workflow {workflow.get('summary_message_id')} after successful creation")
            self.cleanup_workflow(workflow)

        except Exception as e:
            logger.error(f"Error creating playlist: {e}", exc_info=True)
            # Try to get guild_id for notification
            channel = self.get_channel(workflow.get('original_channel_id')) if workflow else None
            guild_id = channel.guild.id if channel and hasattr(channel, 'guild') else None
            await self.notify_admin(f"❌ Failed to create playlist: {e}", guild_id=guild_id)
            logger.info(f"Cleaning up workflow {workflow.get('summary_message_id')} after error")
            self.cleanup_workflow(workflow)

    def cleanup_workflow(self, workflow: Dict):
        """Clean up a completed or cancelled workflow.

        Args:
            workflow: Workflow data dictionary.
        """
        # Remove from active workflows
        for msg_id in workflow['message_ids'] + [workflow.get('summary_message_id')]:
            if msg_id in self.active_workflows:
                del self.active_workflows[msg_id]

        # Delete from database
        try:
            summary_msg_id = workflow.get('summary_message_id')
            if summary_msg_id:
                self.db.delete_workflow(summary_msg_id)
                logger.info(f"Deleted workflow {summary_msg_id} from database")
        except Exception as e:
            logger.error(f"Failed to delete workflow from database: {e}", exc_info=True)

        logger.info("Cleaned up workflow")

    async def notify_admin(self, message: str, guild_id: int = None):
        """Send a notification message to all configured approvers.

        Args:
            message: Message to send.
            guild_id: Optional guild ID to get approvers for. If None, uses fallback admin.
        """
        try:
            approver_ids = []

            # Try to get approvers from database if guild_id provided
            if guild_id:
                approver_ids = self.db.get_approver_ids(guild_id)

            # Fall back to env var if no approvers configured
            if not approver_ids and Config.DISCORD_ADMIN_ID:
                approver_ids = [int(Config.DISCORD_ADMIN_ID)]
                logger.info("Using fallback admin from environment variable")

            if not approver_ids:
                logger.warning(
                    "No approvers configured - cannot send notification. "
                    "Use /jambot-setup to add approvers."
                )
                return

            # Send to all approvers
            for approver_id in approver_ids:
                try:
                    user = await self.fetch_user(approver_id)
                    if user:
                        dm_channel = await user.create_dm()
                        await dm_channel.send(message)
                except Exception as e:
                    logger.error(f"Failed to notify user {approver_id}: {e}")

        except Exception as e:
            logger.error(f"Failed to notify approvers: {e}")

    async def notify_feedback(
        self,
        feedback_id: int,
        guild_id: int,
        user: discord.User,
        feedback_type: str,
        message: str,
        context: Optional[str] = None
    ):
        """Send feedback notification to the configured maintainer.

        Args:
            feedback_id: Database ID of the feedback.
            guild_id: Guild where feedback was submitted.
            user: User who submitted feedback.
            feedback_type: Type of feedback (bug, feature, general).
            message: Feedback message content.
            context: Optional additional context.
        """
        try:
            # Get maintainer user ID from config
            maintainer_id = Config.FEEDBACK_NOTIFY_USER_ID
            if not maintainer_id:
                logger.info("No FEEDBACK_NOTIFY_USER_ID configured - skipping notification")
                return

            maintainer = await self.fetch_user(int(maintainer_id))
            if not maintainer:
                logger.warning(f"Could not find maintainer user {maintainer_id}")
                return

            # Get guild name for context
            guild = self.get_guild(guild_id)
            guild_name = guild.name if guild else f"Guild {guild_id}"

            # Build notification message
            type_emoji = {"bug": "🐛", "feature": "💡", "general": "💬"}.get(feedback_type, "📝")
            notification = (
                f"{type_emoji} **New Feedback** (#{feedback_id})\n\n"
                f"**Type:** {feedback_type.capitalize()}\n"
                f"**From:** {user.name} (`{user.id}`)\n"
                f"**Server:** {guild_name}\n\n"
                f"**Message:**\n{message}"
            )

            if context:
                notification += f"\n\n**Context:**\n{context}"

            # Send DM to maintainer
            dm_channel = await maintainer.create_dm()
            await dm_channel.send(notification)

            # Mark as notified in database
            self.db.mark_feedback_notified(feedback_id)

            logger.info(f"Sent feedback notification #{feedback_id} to maintainer {maintainer_id}")

        except Exception as e:
            logger.error(f"Failed to send feedback notification: {e}", exc_info=True)
