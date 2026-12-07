"""Discord slash commands and mention handler for chord chart management.

This module handles all Discord interactions for chord chart management.
PDF generation, chord parsing, and transposition are handled by the Premium API.
"""
import re
import io
import math
import discord
from discord import app_commands, ui
from typing import Optional, Dict, Any, Union, Protocol

from src.logger import logger
from src.database import Database
from src.llm_client import LLMClient
from src.intent_parser import parse_mention_intent, Intent, IntentResult
from src.premium_client import (
    PremiumClient,
    InvalidTokenError,
    APIConnectionError,
    PremiumAPIError,
)


# ============================================================================
# CONTEXT ABSTRACTION
# Unified interface for handlers to work with both Interactions and Messages
# ============================================================================

class ChartContext(Protocol):
    """Protocol defining the interface for chart command contexts.

    Allows handlers to work with both discord.Interaction and discord.Message
    objects through a unified interface.
    """
    @property
    def guild_id(self) -> int:
        """Guild ID where command was invoked."""
        ...

    @property
    def user_id(self) -> int:
        """User ID who invoked the command."""
        ...

    @property
    def channel(self) -> discord.abc.Messageable:
        """Channel where command was invoked."""
        ...

    async def respond(
        self,
        content: str = None,
        *,
        embed: discord.Embed = None,
        file: discord.File = None,
        view: ui.View = None,
        ephemeral: bool = False
    ) -> None:
        """Send a response to the user."""
        ...

    async def defer(self, *, thinking: bool = False) -> None:
        """Defer the response (show loading state)."""
        ...


class InteractionContext:
    """Wrapper for discord.Interaction to implement ChartContext."""

    def __init__(self, interaction: discord.Interaction):
        self._interaction = interaction
        self._deferred = False

    @property
    def guild_id(self) -> int:
        return self._interaction.guild_id

    @property
    def user_id(self) -> int:
        return self._interaction.user.id

    @property
    def channel(self) -> discord.abc.Messageable:
        return self._interaction.channel

    async def respond(
        self,
        content: str = None,
        *,
        embed: discord.Embed = None,
        file: discord.File = None,
        view: ui.View = None,
        ephemeral: bool = False
    ) -> None:
        """Send response via interaction followup (assumes defer was called)."""
        # Build kwargs, omitting None values to avoid discord.py type errors
        kwargs = {}
        if content is not None:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if file is not None:
            kwargs["file"] = file
        if view is not None:
            kwargs["view"] = view
        if ephemeral:
            kwargs["ephemeral"] = ephemeral

        if self._deferred:
            await self._interaction.followup.send(**kwargs)
        else:
            await self._interaction.response.send_message(**kwargs)

    async def defer(self, *, thinking: bool = False) -> None:
        """Defer interaction response."""
        if not self._deferred:
            await self._interaction.response.defer(thinking=thinking)
            self._deferred = True


class MessageContext:
    """Wrapper for discord.Message to implement ChartContext."""

    def __init__(self, message: discord.Message):
        self._message = message
        self._typing_started = False

    @property
    def guild_id(self) -> int:
        return self._message.guild.id if self._message.guild else 0

    @property
    def user_id(self) -> int:
        return self._message.author.id

    @property
    def channel(self) -> discord.abc.Messageable:
        return self._message.channel

    async def respond(
        self,
        content: str = None,
        *,
        embed: discord.Embed = None,
        file: discord.File = None,
        view: ui.View = None,
        ephemeral: bool = False
    ) -> None:
        """Send response by replying to the message."""
        # Note: ephemeral is ignored for message replies (Discord limitation)
        # Build kwargs, omitting None values to avoid discord.py type errors
        kwargs = {}
        if content is not None:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if file is not None:
            kwargs["file"] = file
        if view is not None:
            kwargs["view"] = view
        await self._message.reply(**kwargs)

    async def defer(self, *, thinking: bool = False) -> None:
        """Show typing indicator for messages."""
        if not self._typing_started:
            # Start typing indicator (Discord limitation: can't show persistent typing)
            # Just trigger a single typing event
            async with self.channel.typing():
                pass
            self._typing_started = True


# ============================================================================
# LOCAL HELPER FUNCTIONS
# These functions provide minimal local functionality for data transformation
# before sending to the Premium API. The Premium API handles all heavy lifting.
# ============================================================================

def get_source_badge(source: str) -> str:
    """Return a display badge string for the chart data source.

    Args:
        source: Data source identifier (e.g., 'ai_generated', 'ultimate_guitar', 'user_created').

    Returns:
        Formatted badge string with emoji, or empty string for unknown sources.
    """
    badges = {
        'ai_generated': "\n⚠️ AI-Generated — chords may not be accurate",
        'ai_generated_fallback': "\n⚠️ AI-Generated (fallback) — chords may not be accurate",
        'ultimate_guitar': "\n🎸 Source: Ultimate Guitar",
        'web_search': "\n🔍 Source: Web Search",
        'user_created': "\n📝 User Created",
    }
    return badges.get(source, "")

def parse_chord_input_local(
    title: str,
    key: str,
    section_labels: str,
    chords_text: str,
    lyrics_text: Optional[str] = None
) -> Dict[str, Any]:
    """Parse modal input into chart data structure for Premium API.

    This function transforms user input from Discord modals into the format
    expected by the Premium API (ChartData schema).

    Args:
        title: Song title.
        key: Key string (e.g., 'G', 'Am').
        section_labels: Comma-separated section labels (e.g., 'Verse,Chorus').
        chords_text: Chord progression text. Sections separated by blank lines.
        lyrics_text: Optional lyrics text. Sections separated by blank lines.

    Returns:
        Dict with title, key, sections, and optional lyrics in Premium API format.
    """
    labels = [s.strip() for s in section_labels.split(',') if s.strip()]
    chord_sections_raw = [
        block.strip() for block in chords_text.strip().split('\n\n') if block.strip()
    ]
    # If no blank-line separation, treat each line as a section
    if len(chord_sections_raw) == 1 and '\n' in chord_sections_raw[0]:
        chord_sections_raw = [
            line.strip() for line in chord_sections_raw[0].split('\n') if line.strip()
        ]

    sections = []
    for i, raw in enumerate(chord_sections_raw):
        label = labels[i] if i < len(labels) else f"Section {i + 1}"
        # Parse chords: split by | for measures, spaces for beats
        chords = []
        measures = [m.strip() for m in raw.replace('|', '\n').split('\n') if m.strip()]
        for measure in measures:
            measure_chords = [c.strip() for c in measure.split() if c.strip()]
            chords.extend(measure_chords)

        # TNBGJ songbook format: 8 columns, 4 rows standard
        cols = 8
        rows = max(4, math.ceil(len(chords) / cols))

        sections.append({
            'label': label,
            'chords': chords,
            'rows': rows,
        })

    # Parse lyrics into Premium API format
    lyrics = None
    if lyrics_text and lyrics_text.strip():
        lyric_blocks = [
            block.strip() for block in lyrics_text.strip().split('\n\n') if block.strip()
        ]
        lyrics = []
        for i, block in enumerate(lyric_blocks):
            label = labels[i] if i < len(labels) else f"Section {i + 1}"
            lines = [line.strip() for line in block.split('\n') if line.strip()]
            lyrics.append({'label': label, 'lines': lines})

    return {
        'title': title,
        'key': key,
        'sections': sections,
        'lyrics': lyrics,
    }


def convert_db_chart_to_api_format(chart: Dict[str, Any], key_index: int = 0) -> Dict[str, Any]:
    """Convert a chart from database format to Premium API ChartData format.

    The database stores charts with a 'keys' array (for multiple key variants).
    The Premium API expects a single 'key' string and 'sections' array.

    Args:
        chart: Chart dict from database with 'keys' array.
        key_index: Index of the key variant to use (default 0, the first key).

    Returns:
        Dict in Premium API ChartData format.
    """
    keys = chart.get('keys', [])
    if not keys:
        return {
            'title': chart.get('title', 'Unknown'),
            'key': 'C',
            'sections': [],
            'lyrics': chart.get('lyrics'),
        }

    key_entry = keys[key_index] if key_index < len(keys) else keys[0]

    return {
        'title': chart.get('title', 'Unknown'),
        'key': key_entry.get('key', 'C'),
        'sections': key_entry.get('sections', []),
        'lyrics': chart.get('lyrics'),
    }


async def render_chart_pdf_via_api(
    db: Database,
    guild_id: int,
    chart_data: Dict[str, Any]
) -> bytes:
    """Render a chart to PDF via the Premium API.

    Args:
        db: Database instance to get premium token.
        guild_id: Discord guild ID.
        chart_data: Chart data in Premium API ChartData format.

    Returns:
        PDF bytes.

    Raises:
        InvalidTokenError: If premium token is invalid.
        APIConnectionError: If API is unreachable.
        PremiumAPIError: If rendering fails.
    """
    premium_config = db.get_premium_config(guild_id)
    token = premium_config.get('premium_api_token')

    if not token:
        raise InvalidTokenError("No premium token configured for this guild")

    async with PremiumClient() as client:
        return await client.render_pdf(token, chart_data)


async def transpose_chart_via_api(
    db: Database,
    guild_id: int,
    chart_data: Dict[str, Any],
    target_key: str
) -> Dict[str, Any]:
    """Transpose a chart to a new key via the Premium API.

    Args:
        db: Database instance to get premium token.
        guild_id: Discord guild ID.
        chart_data: Chart data in Premium API ChartData format.
        target_key: Target key to transpose to.

    Returns:
        Transposed chart data dict.

    Raises:
        InvalidTokenError: If premium token is invalid.
        APIConnectionError: If API is unreachable.
        PremiumAPIError: If transposition fails.
    """
    premium_config = db.get_premium_config(guild_id)
    token = premium_config.get('premium_api_token')

    if not token:
        raise InvalidTokenError("No premium token configured for this guild")

    async with PremiumClient() as client:
        result = await client.transpose_chart(token, chart_data, target_key)

    if not result.success:
        raise PremiumAPIError(f"Transposition failed: {result.error}")

    return result.chart


class ChartListView(ui.View):
    """Paginated view for chord chart listings."""

    def __init__(self, db, guild_id: int, status: str, total_pages: int, current_page: int = 0):
        super().__init__(timeout=300)  # 5 min timeout
        self.db = db
        self.guild_id = guild_id
        self.status = status
        self.total_pages = total_pages
        self.current_page = current_page

        # Create page selector dropdown
        if total_pages > 1:
            options = [
                discord.SelectOption(
                    label=f"Page {i+1}",
                    value=str(i),
                    default=(i == current_page)
                )
                for i in range(min(total_pages, 25))  # Discord limit: 25 options
            ]
            self.page_select = ui.Select(
                placeholder=f"Page {current_page + 1}/{total_pages}",
                options=options
            )
            self.page_select.callback = self.on_page_select
            self.add_item(self.page_select)

    async def on_page_select(self, interaction: discord.Interaction):
        """Handle page selection."""
        new_page = int(self.page_select.values[0])
        embed = await self.build_embed(new_page)

        # Update view with new page
        new_view = ChartListView(
            self.db, self.guild_id, self.status,
            self.total_pages, new_page
        )
        await interaction.response.edit_message(embed=embed, view=new_view)

    async def build_embed(self, page: int = 0) -> discord.Embed:
        """Build embed for current page."""
        offset = page * 10
        charts, total = self.db.list_chord_charts_filtered(
            self.guild_id, self.status, limit=10, offset=offset
        )

        status_emoji = {
            'pending': '⏳',
            'approved': '✅',
            'rejected': '❌',
            'all': '📋'
        }

        title = f"{status_emoji.get(self.status, '📋')} Chord Charts"
        if self.status != 'all':
            title += f" - {self.status.capitalize()}"

        embed = discord.Embed(
            title=title,
            description=f"Showing {len(charts)} of {total} charts",
            color=discord.Color.blue()
        )

        if not charts:
            embed.description = "No charts found."
            return embed

        for chart in charts:
            status_icon = status_emoji.get(chart.get('status', 'pending'), '❓')
            creator = f"<@{chart['created_by']}>" if chart.get('created_by') else 'Unknown'

            embed.add_field(
                name=f"{status_icon} #{chart['id']}: {chart['title']}",
                value=f"Status: {chart.get('status', 'pending')} | By: {creator}",
                inline=False
            )

        embed.set_footer(text=f"Page {page + 1} of {self.total_pages}")
        return embed


class CreateChartView(ui.View):
    """View with a button to open the chord chart creation modal."""

    def __init__(self, db: Database, prefill_title: str = None):
        super().__init__(timeout=300)  # 5 minute timeout
        self.db = db
        self.prefill_title = prefill_title

    @ui.button(label="Create Chart", style=discord.ButtonStyle.primary, emoji="📝")
    async def create_button(self, interaction: discord.Interaction, button: ui.Button):
        guild_id = interaction.guild_id

        # Check if premium is enabled
        is_premium = self.db.is_premium_enabled(guild_id)
        logger.info(f"Premium check for chart creation in guild {guild_id}: enabled={is_premium}")

        if not is_premium:
            await interaction.response.send_message(
                "**Premium Required**\n\n"
                "Creating chord charts requires premium access.\n\n"
                "**Get started with 5 free trial generations!**\n"
                "Use `/jambot-premium-setup` to configure your premium token.\n\n"
                "_Visit https://premium.jambot.app to get a token._",
                ephemeral=True
            )
            return

        modal = ChartCreateModal(self.db, prefill_title=self.prefill_title)
        await interaction.response.send_modal(modal)


class ChartCreateModal(ui.Modal, title="Create Chord Chart"):
    """Modal for inputting chord chart data."""

    def __init__(self, db, prefill_title: str = None):
        super().__init__()
        self.db = db

        # Create TextInputs dynamically to support prefill
        self.song_title = ui.TextInput(
            label="Song Title",
            placeholder="e.g. Mountain Dew",
            max_length=100,
            required=True,
            default=prefill_title or "",
        )
        self.key = ui.TextInput(
            label="Key",
            placeholder="e.g. G",
            max_length=5,
            required=True,
        )
        self.section_labels = ui.TextInput(
            label="Section Labels (comma-separated)",
            placeholder="e.g. Verse,Chorus or A Part,B Part",
            max_length=200,
            required=True,
        )
        self.chords = ui.TextInput(
            label="Chords (sections separated by blank lines)",
            style=discord.TextStyle.paragraph,
            placeholder="G G C G | D D G G\n\nC C G G | D D G G",
            required=True,
        )
        self.lyrics = ui.TextInput(
            label="Lyrics (optional, blank line = section)",
            style=discord.TextStyle.paragraph,
            placeholder="Verse lyrics here...\n\nChorus lyrics here...",
            required=False,
        )

        # Add items to modal
        self.add_item(self.song_title)
        self.add_item(self.key)
        self.add_item(self.section_labels)
        self.add_item(self.chords)
        self.add_item(self.lyrics)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)

        try:
            # Parse modal input into Premium API format
            chart_data = parse_chord_input_local(
                title=self.song_title.value,
                key=self.key.value.strip(),
                section_labels=self.section_labels.value,
                chords_text=self.chords.value,
                lyrics_text=self.lyrics.value if self.lyrics.value else None,
            )

            # Convert to database format (keys array)
            db_keys = [{
                'key': chart_data['key'],
                'sections': chart_data['sections'],
            }]

            # Store in database
            self.db.create_chord_chart(
                guild_id=interaction.guild_id,
                title=chart_data['title'],
                chart_title=chart_data['title'][:20] if len(chart_data['title']) > 20 else chart_data['title'],
                lyrics=chart_data.get('lyrics'),
                keys=db_keys,
                created_by=interaction.user.id,
            )

            # Render PDF via Premium API
            try:
                pdf_bytes = await render_chart_pdf_via_api(
                    self.db,
                    interaction.guild_id,
                    chart_data
                )
                pdf_buf = io.BytesIO(pdf_bytes)
                filename = f"{chart_data['title'].replace(' ', '_')}.pdf"
                file = discord.File(fp=pdf_buf, filename=filename)

                await interaction.followup.send(
                    f"Chord chart for **{chart_data['title']}** (Key of {self.key.value.strip()}) created as **DRAFT**.\n"
                    f"Use `/jambot-chart approve` to mark it as approved.",
                    file=file,
                )
            except (InvalidTokenError, APIConnectionError, PremiumAPIError) as e:
                # Chart saved to database but PDF rendering failed
                logger.warning(f"PDF rendering failed, chart saved without PDF: {e}")
                await interaction.followup.send(
                    f"Chord chart for **{chart_data['title']}** (Key of {self.key.value.strip()}) saved as **DRAFT**.\n"
                    f"_(PDF preview unavailable - use `/jambot-chart view {chart_data['title']}` later)_\n"
                    f"Use `/jambot-chart approve` to mark it as approved.",
                )

        except Exception as e:
            logger.error(f"Error creating chord chart: {e}", exc_info=True)
            await interaction.followup.send(
                f"Error creating chart: {e}", ephemeral=True
            )


def _create_chart_preview_embed(chart_data: Dict[str, Any]) -> discord.Embed:
    """Create a Discord embed preview for a chord chart.

    Args:
        chart_data: Chart data dict with title, keys, sections, status.

    Returns:
        Discord Embed with chart preview.
    """
    title = chart_data.get('title', 'Unknown')
    artist = chart_data.get('artist')
    status = chart_data.get('status', 'approved')
    source = chart_data.get('source', 'user_created')

    # Build title string
    embed_title = title
    if artist:
        embed_title += f" by {artist}"

    # Color based on status
    if status == 'approved':
        color = discord.Color.blue()
    elif status == 'draft':
        color = discord.Color.yellow()
    else:
        color = discord.Color.light_grey()

    embed = discord.Embed(title=embed_title, color=color)

    # Add first 2 sections as fields
    keys = chart_data.get('keys', [])
    if keys and len(keys) > 0:
        sections = keys[0].get('sections', [])
        for section in sections[:2]:  # Show first 2 sections
            label = section.get('label', 'Section')
            chords = section.get('chords', [])

            # Format chord grid as column-major layout (4 chords per line)
            chord_lines = []
            for i in range(0, len(chords), 4):
                chord_line = "  ".join(chords[i:i+4])
                chord_lines.append(chord_line)

            chord_block = "```\n" + "\n".join(chord_lines) + "\n```"
            embed.add_field(name=label, value=chord_block, inline=False)

    # Footer with status
    if status == 'approved':
        footer_text = "Status: Approved"
    elif status == 'draft':
        if source == 'ai_generated':
            footer_text = "Status: Draft | Generated by AI"
        else:
            footer_text = "Status: Draft"
    else:
        footer_text = f"Status: {status}"

    embed.set_footer(text=footer_text)

    return embed


class ChartCommands:
    """Discord slash commands for chord chart management."""

    def __init__(self, bot, db, rate_limiter=None):
        self.bot = bot
        self.db = db
        self.tree = bot.tree
        self.llm_client = LLMClient()
        self.rate_limiter = rate_limiter

    async def setup(self):
        """Register chord chart slash commands."""

        @self.tree.command(
            name="jambot-chart",
            description="Chord chart commands (create, view, list, transpose)"
        )
        @app_commands.describe(
            action="Action to perform",
            song_title="Song title (for create/view/transpose - AI generates if provided with create)",
            key="Key for AI generation (e.g., G, A, D)",
            new_key="Target key (for transpose)",
        )
        @app_commands.choices(action=[
            app_commands.Choice(name="create", value="create"),
            app_commands.Choice(name="view", value="view"),
            app_commands.Choice(name="list", value="list"),
            app_commands.Choice(name="transpose", value="transpose"),
            app_commands.Choice(name="generate", value="generate"),
            app_commands.Choice(name="delete", value="delete"),
        ])
        async def jambot_chart(
            interaction: discord.Interaction,
            action: app_commands.Choice[str],
            song_title: Optional[str] = None,
            key: Optional[str] = None,
            new_key: Optional[str] = None,
        ):
            if action.value == "create":
                # If song title provided, use AI generation
                # Otherwise show manual entry modal
                if song_title:
                    await self._handle_generate(interaction, song_title, key)
                else:
                    await self._handle_create(interaction)
            elif action.value == "view":
                await self._handle_view(interaction, song_title, new_key)
            elif action.value == "list":
                await self._handle_list(interaction)
            elif action.value == "transpose":
                await self._handle_transpose(interaction, song_title, new_key)
            elif action.value == "generate":
                await self._handle_generate(interaction, song_title, key)
            elif action.value == "delete":
                await self._handle_delete(interaction, song_title)

        @jambot_chart.error
        async def chart_error(interaction: discord.Interaction, error):
            logger.error(f"Chart command error: {error}", exc_info=True)
            if interaction.response.is_done():
                await interaction.followup.send(
                    f"An error occurred: {error}", ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    f"An error occurred: {error}", ephemeral=True
                )

        @self.tree.command(
            name="jambot-chart-list",
            description="List chord charts with filtering and pagination (Admin only)"
        )
        @app_commands.describe(
            status="Filter by approval status"
        )
        @app_commands.choices(status=[
            app_commands.Choice(name="All", value="all"),
            app_commands.Choice(name="Pending Approval", value="pending"),
            app_commands.Choice(name="Approved", value="approved"),
            app_commands.Choice(name="Rejected", value="rejected"),
        ])
        @app_commands.checks.has_permissions(administrator=True)
        async def jambot_chart_list(
            interaction: discord.Interaction,
            status: app_commands.Choice[str] = None
        ):
            """List chord charts with pagination and filtering."""
            await interaction.response.defer(thinking=True)

            # Default to 'all' if no status specified
            status_value = status.value if status else 'all'

            # Get total count and first page
            charts, total = self.db.list_chord_charts_filtered(
                interaction.guild_id, status_value, limit=10, offset=0
            )

            total_pages = (total + 9) // 10  # Ceiling division

            # Create view with pagination
            view = ChartListView(  # noqa: F821  (class is restored in a separate PR)
                self.db, interaction.guild_id, status_value,
                total_pages, current_page=0
            )

            # Build initial embed
            embed = await view.build_embed(0)

            await interaction.followup.send(embed=embed, view=view)

        @jambot_chart_list.error
        async def chart_list_error(interaction: discord.Interaction, error):
            """Handle command errors."""
            logger.error(f"Chart list command error: {error}", exc_info=True)

            if isinstance(error, app_commands.errors.MissingPermissions):
                await interaction.response.send_message(
                    "❌ You need administrator permissions to use this command.",
                    ephemeral=True
                )
            else:
                msg = f"An error occurred: {error}"
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)

    async def _handle_create(self, interaction: discord.Interaction):
        """Open the chord chart creation modal.

        Requires premium access to create new chord charts.
        """
        guild_id = interaction.guild_id

        # Check if premium is enabled
        if not self.db.is_premium_enabled(guild_id):
            await interaction.response.send_message(
                "**Premium Required**\n\n"
                "Creating chord charts requires premium access.\n\n"
                "**Get started with 5 free trial generations!**\n"
                "Use `/jambot-premium-setup` to configure your premium token.\n\n"
                "_Visit https://premium.jambot.app to get a token._\n\n"
                "---\n"
                "_Note: Viewing and transposing existing charts is always free._",
                ephemeral=True
            )
            return

        # Premium is enabled, show the create modal
        modal = ChartCreateModal(self.db)
        await interaction.response.send_modal(modal)

    async def _handle_view(
        self,
        ctx: Union[ChartContext, discord.Interaction],
        song_title: Optional[str],
        key: Optional[str]
    ):
        """View/generate a chord chart PDF.

        Args:
            ctx: Chart context (Interaction or Message wrapper)
            song_title: Song title to view
            key: Optional key to transpose to
        """
        # Convert raw Interaction to context wrapper if needed
        if isinstance(ctx, discord.Interaction):
            ctx = InteractionContext(ctx)

        if not song_title:
            await ctx.respond("Please provide a song title.", ephemeral=True)
            return

        # Rate limit check (per-user)
        rate_limit_remaining = -1
        if self.rate_limiter:
            identifier = f"user:{ctx.user_id}:chord"
            allowed, rate_limit_remaining = await self.rate_limiter.check_rate_limit(identifier)

            if not allowed:
                ttl = await self.rate_limiter.get_ttl(identifier)
                minutes = ttl // 60
                seconds = ttl % 60
                await ctx.respond(
                    f"⏱️ Rate limit exceeded. You can make 3 chord chart requests per 10 minutes. "
                    f"Please try again in {minutes}m {seconds}s.",
                    ephemeral=True
                )
                return

        await ctx.defer(thinking=True)

        chart = self.db.get_chord_chart(ctx.guild_id, song_title)
        if not chart:
            # Try fuzzy match
            charts = self.db.search_chord_charts(ctx.guild_id, song_title)
            if charts:
                chart = charts[0]
            else:
                await ctx.respond(
                    f"No chord chart found for \"{song_title}\".", ephemeral=True
                )
                return

        # Convert database format to Premium API format
        api_chart_data = convert_db_chart_to_api_format(chart)
        display_key = api_chart_data['key']
        status = chart.get('status', 'draft')
        source = chart.get('source', 'user_created')

        # Transpose if a different key was requested
        if key and key.upper() != display_key.upper():
            try:
                api_chart_data = await transpose_chart_via_api(
                    self.db,
                    ctx.guild_id,
                    api_chart_data,
                    key
                )
                display_key = key
            except (InvalidTokenError, APIConnectionError, PremiumAPIError) as e:
                logger.warning(f"Transposition via API failed: {e}")
                await ctx.respond(
                    f"Unable to transpose chart to Key of {key}. Please try again later.",
                    ephemeral=True
                )
                return

        # Render PDF via Premium API
        try:
            pdf_bytes = await render_chart_pdf_via_api(
                self.db,
                ctx.guild_id,
                api_chart_data
            )
            pdf_buf = io.BytesIO(pdf_bytes)
            filename = f"{chart['title'].replace(' ', '_')}_{display_key}.pdf"
            file = discord.File(fp=pdf_buf, filename=filename)

            # Build message with status and source badges
            message = f"**{chart['title']}** — Key of {display_key}"
            message += get_source_badge(source)

            # Add draft warning if applicable
            if status == 'draft':
                message += " **(DRAFT)**"

            # Add rate limit info
            if self.rate_limiter and rate_limit_remaining >= 0:
                message += f"\n({rate_limit_remaining} requests remaining in this 10-minute window)"

            await ctx.respond(message, file=file)

        except InvalidTokenError:
            await ctx.respond(
                "**Premium Required**\n\n"
                "Viewing chord chart PDFs requires premium access.\n"
                "Use `/jambot-premium-setup` to configure your premium token.",
                ephemeral=True
            )
        except (APIConnectionError, PremiumAPIError) as e:
            logger.error(f"PDF rendering failed: {e}")
            await ctx.respond(
                "Unable to generate PDF. Please try again later.",
                ephemeral=True
            )

    async def _handle_list(self, ctx: Union[ChartContext, discord.Interaction]):
        """List all chord charts for this guild.

        Args:
            ctx: Chart context (Interaction or Message wrapper)
        """
        # Convert raw Interaction to context wrapper if needed
        if isinstance(ctx, discord.Interaction):
            ctx = InteractionContext(ctx)

        await ctx.defer(thinking=True)

        charts = self.db.list_chord_charts(ctx.guild_id)
        if not charts:
            await ctx.respond("No chord charts saved yet.")
            return

        lines = []
        for chart in charts:
            keys_str = ", ".join(k['key'] for k in chart.get('keys', []))
            creator = f"<@{chart['created_by']}>" if chart.get('created_by') else "Unknown"
            lines.append(f"- **{chart['title']}** (Key of {keys_str}) — by {creator}")

        msg = "**Chord Charts:**\n" + "\n".join(lines)
        # Truncate if too long for Discord
        if len(msg) > 1900:
            msg = msg[:1900] + "\n..."

        await ctx.respond(msg)

    async def _handle_transpose(
        self,
        ctx: Union[ChartContext, discord.Interaction],
        song_title: Optional[str],
        new_key: Optional[str]
    ):
        """Add a transposed key variant to an existing chart.

        Args:
            ctx: Chart context (Interaction or Message wrapper)
            song_title: Song title to transpose
            new_key: Target key
        """
        # Convert raw Interaction to context wrapper if needed
        if isinstance(ctx, discord.Interaction):
            ctx = InteractionContext(ctx)

        if not song_title or not new_key:
            await ctx.respond(
                "Please provide both a song title and a target key.",
                ephemeral=True,
            )
            return

        # Rate limit check (per-user)
        rate_limit_remaining = -1
        if self.rate_limiter:
            identifier = f"user:{ctx.user_id}:chord"
            allowed, rate_limit_remaining = await self.rate_limiter.check_rate_limit(identifier)

            if not allowed:
                ttl = await self.rate_limiter.get_ttl(identifier)
                minutes = ttl // 60
                seconds = ttl % 60
                await ctx.respond(
                    f"⏱️ Rate limit exceeded. You can make 3 chord chart requests per 10 minutes. "
                    f"Please try again in {minutes}m {seconds}s.",
                    ephemeral=True
                )
                return

        await ctx.defer(thinking=True)

        chart = self.db.get_chord_chart(ctx.guild_id, song_title)
        if not chart:
            charts = self.db.search_chord_charts(ctx.guild_id, song_title)
            if charts:
                chart = charts[0]
            else:
                await ctx.respond(
                    f"No chord chart found for \"{song_title}\".", ephemeral=True
                )
                return

        # Check if key already exists
        existing_keys = [k['key'] for k in chart.get('keys', [])]
        if new_key in existing_keys:
            await ctx.respond(
                f"**{chart['title']}** already has a Key of {new_key} variant.",
                ephemeral=True,
            )
            return

        # Transpose from first key
        if not chart.get('keys'):
            await ctx.respond(
                "Chart has no key data to transpose from.", ephemeral=True
            )
            return

        # Convert to API format and transpose via Premium API
        api_chart_data = convert_db_chart_to_api_format(chart)
        source = chart.get('source', 'user_created')

        try:
            transposed_chart = await transpose_chart_via_api(
                self.db,
                ctx.guild_id,
                api_chart_data,
                new_key
            )
        except InvalidTokenError:
            await ctx.respond(
                "**Premium Required**\n\n"
                "Transposing charts requires premium access.\n"
                "Use `/jambot-premium-setup` to configure your premium token.",
                ephemeral=True
            )
            return
        except (APIConnectionError, PremiumAPIError) as e:
            logger.error(f"Transposition failed: {e}")
            await ctx.respond(
                f"Unable to transpose chart to Key of {new_key}. Please try again later.",
                ephemeral=True
            )
            return

        # Build transposed key entry in database format
        transposed_key_entry = {
            'key': transposed_chart['key'],
            'sections': transposed_chart['sections'],
        }
        new_keys = chart['keys'] + [transposed_key_entry]

        self.db.update_chord_chart_keys(ctx.guild_id, chart['title'], new_keys)

        # Render PDF with new key via Premium API
        try:
            pdf_bytes = await render_chart_pdf_via_api(
                self.db,
                ctx.guild_id,
                transposed_chart
            )
            pdf_buf = io.BytesIO(pdf_bytes)
            filename = f"{chart['title'].replace(' ', '_')}_{new_key}.pdf"
            file = discord.File(fp=pdf_buf, filename=filename)

            # Build message with source badge and rate limit info
            message = f"Added Key of {new_key} to **{chart['title']}**."

            message += get_source_badge(source)

            # Add rate limit info
            if self.rate_limiter and rate_limit_remaining >= 0:
                message += f"\n({rate_limit_remaining} requests remaining in this 10-minute window)"

            await ctx.respond(message, file=file)

        except (InvalidTokenError, APIConnectionError, PremiumAPIError) as e:
            # Transposition saved but PDF rendering failed
            logger.warning(f"PDF rendering failed after transposition: {e}")
            message = f"Added Key of {new_key} to **{chart['title']}**.\n_(PDF preview unavailable)_"
            if self.rate_limiter and rate_limit_remaining >= 0:
                message += f"\n({rate_limit_remaining} requests remaining)"
            await ctx.respond(message)

    async def _handle_generate(
        self,
        ctx: Union[ChartContext, discord.Interaction],
        song_title: Optional[str],
        key: Optional[str] = None
    ):
        """Generate a chord chart using AI via the Premium API.

        Args:
            ctx: Chart context (Interaction or Message wrapper)
            song_title: Song title (format: "Song Title" or "Song Title by Artist Name")
            key: Optional key for generation
        """
        # Convert raw Interaction to context wrapper if needed
        if isinstance(ctx, discord.Interaction):
            ctx = InteractionContext(ctx)

        if not song_title:
            await ctx.respond(
                "Please provide a song title.\n"
                "Example: `/jambot-chart create Mountain Dew key:G`",
                ephemeral=True
            )
            return

        # Check if premium is enabled
        if not self.db.is_premium_enabled(ctx.guild_id):
            await ctx.respond(
                "**Premium Required**\n\n"
                "AI chord chart generation requires premium access.\n\n"
                "**Get started with 5 free trial generations!**\n"
                "Use `/jambot-premium-setup` to configure your premium token.\n\n"
                "_Visit https://premium.jambot.app to get a token._",
                ephemeral=True
            )
            return

        await ctx.defer(thinking=True)

        # Parse artist from "by Artist" pattern
        artist = None
        match = re.match(r'^(.+?)\s+by\s+(.+)$', song_title, re.IGNORECASE)
        if match:
            song_title = match.group(1).strip()
            artist = match.group(2).strip()

        # Check if chart already exists with fuzzy search
        existing_chart = self.db.fuzzy_search_chord_chart(ctx.guild_id, song_title)

        if existing_chart:
            status = existing_chart.get('status', 'approved')
            source = existing_chart.get('source', 'user_created')

            if status == 'approved':
                # Return existing chart as PDF via Premium API
                api_chart_data = convert_db_chart_to_api_format(existing_chart)
                try:
                    pdf_bytes = await render_chart_pdf_via_api(
                        self.db,
                        ctx.guild_id,
                        api_chart_data
                    )
                    pdf_buf = io.BytesIO(pdf_bytes)
                    filename = f"{existing_chart['title'].replace(' ', '_')}.pdf"
                    file = discord.File(fp=pdf_buf, filename=filename)

                    # Build message with source badge
                    message = f"Found existing chart for **{existing_chart['title']}**:"
                    message += get_source_badge(source)

                    await ctx.respond(message, file=file)
                except (InvalidTokenError, APIConnectionError, PremiumAPIError) as e:
                    logger.warning(f"PDF rendering failed for existing chart: {e}")
                    await ctx.respond(
                        f"Found existing chart for **{existing_chart['title']}** "
                        f"(Key of {api_chart_data['key']}).\n"
                        f"_(PDF preview unavailable - please try again later)_"
                    )
                return
            else:
                await ctx.respond(
                    f"Chart for **{existing_chart['title']}** exists but is pending approval (status: {status})."
                )
                return

        # Get premium token
        premium_config = self.db.get_premium_config(ctx.guild_id)
        token = premium_config.get('premium_api_token')

        # Generate via Premium API
        try:
            logger.info(f"Generating chord chart via Premium API: title='{song_title}', artist='{artist}', guild={ctx.guild_id}")

            async with PremiumClient() as client:
                result = await client.generate_chart(
                    token=token,
                    guild_id=ctx.guild_id,
                    title=song_title,
                    artist=artist,
                    key=key
                )

            if not result.success:
                if result.error == "insufficient_credits":
                    await ctx.respond(
                        "**No Credits Remaining**\n\n"
                        f"You have {result.credits_remaining} credits left.\n\n"
                        "Use `/jambot-buy-credits` to purchase more credits.",
                        ephemeral=True
                    )
                    return
                else:
                    await ctx.respond(
                        f"Chart generation failed: {result.error}",
                        ephemeral=True
                    )
                    return

            # Extract chart data from API response
            chart = result.chart
            chart_title = chart.get('title', song_title)
            chart_key = chart.get('key', 'G')
            raw_sections = chart.get('sections', [])
            lyrics_data = chart.get('lyrics')

            # Parse sections - API returns chords as pipe-separated strings
            # like "A | A | E7 | E7" but PDF generator expects flat list ["A", "A", "E7", "E7"]
            sections = []
            for section in raw_sections:
                parsed_chords = []
                for chord_line in section.get('chords', []):
                    # Split on pipe and clean up whitespace
                    chords = [c.strip() for c in chord_line.split('|') if c.strip()]
                    parsed_chords.extend(chords)
                sections.append({
                    'label': section.get('label', ''),
                    'chords': parsed_chords,
                })

            # Build keys structure
            keys = [{
                'key': chart_key,
                'sections': sections,
            }]

            # Build lyrics structure if present (must be list of dicts, not string)
            lyrics = None
            if lyrics_data and isinstance(lyrics_data, list):
                lyrics = lyrics_data
            # If AI returned a string for lyrics, ignore it (PDF expects list format)

            # Save to database as draft
            chart_id = self.db.create_chord_chart(
                guild_id=ctx.guild_id,
                title=chart_title,
                chart_title=None,
                lyrics=lyrics,
                keys=keys,
                created_by=ctx.user_id,
                source='ai_generated',
                status='draft',
                alternate_titles=None,
            )

            # Save generation history
            self.db.create_generation_history(
                chart_id=chart_id,
                prompt=f"Generate chord chart for '{song_title}'" + (f" by {artist}" if artist else ""),
                response=chart,
                model='premium_api',
            )

            # Build API chart data for PDF rendering
            api_chart_data = {
                'title': chart_title,
                'key': chart_key,
                'sections': sections,
                'lyrics': lyrics,
            }

            credits_msg = f"({result.credits_remaining} credits remaining)"

            # Render PDF via Premium API
            try:
                pdf_bytes = await render_chart_pdf_via_api(
                    self.db,
                    ctx.guild_id,
                    api_chart_data
                )
                pdf_buf = io.BytesIO(pdf_bytes)
                filename = f"{chart_title.replace(' ', '_')}.pdf"
                file = discord.File(fp=pdf_buf, filename=filename)

                await ctx.respond(
                    f"Generated chord chart for **{chart_title}** (Key of {chart_key}) - saved as **DRAFT**"
                    f"{get_source_badge('ai_generated')}\n"
                    f"{credits_msg}\n\n"
                    f"_Use `/jambot-chart approve {chart_title}` to finalize._",
                    file=file
                )
            except (APIConnectionError, PremiumAPIError) as e:
                # Chart was generated and saved but PDF rendering failed
                logger.warning(f"PDF rendering failed after generation: {e}")
                await ctx.respond(
                    f"Generated chord chart for **{chart_title}** (Key of {chart_key}) - saved as **DRAFT**"
                    f"{get_source_badge('ai_generated')}\n"
                    f"{credits_msg}\n"
                    f"_(PDF preview unavailable - use `/jambot-chart view {chart_title}` later)_\n\n"
                    f"_Use `/jambot-chart approve {chart_title}` to finalize._"
                )

        except InvalidTokenError:
            logger.error(f"Invalid premium token for guild {ctx.guild_id}")
            await ctx.respond(
                "**Invalid Premium Token**\n\n"
                "Your premium token appears to be invalid or expired.\n"
                "Please run `/jambot-premium-setup` again with a valid token.",
                ephemeral=True
            )
        except APIConnectionError as e:
            logger.error(f"Premium API connection error: {e}")
            await ctx.respond(
                "**Service Unavailable**\n\n"
                "Unable to connect to the premium API. Please try again later.",
                ephemeral=True
            )
        except Exception as e:
            logger.error(f"Chart generation failed: {e}", exc_info=True)
            await ctx.respond(
                "Chart generation failed. Please try again later.",
                ephemeral=True
            )

    async def _handle_delete(
        self,
        ctx: Union[ChartContext, discord.Interaction],
        song_title: Optional[str]
    ):
        """Delete a chord chart (admin only).

        Args:
            ctx: Chart context (Interaction or Message wrapper)
            song_title: Song title to delete
        """
        # Convert raw Interaction to context wrapper if needed
        if isinstance(ctx, discord.Interaction):
            ctx = InteractionContext(ctx)

        if not song_title:
            await ctx.respond(
                "Please provide a song title to delete.",
                ephemeral=True
            )
            return

        # Check for admin permissions (Note: this assumes ctx wraps either Interaction or Message)
        # We need to get the raw object to check permissions
        if isinstance(ctx, InteractionContext):
            user_perms = ctx._interaction.user.guild_permissions
        elif isinstance(ctx, MessageContext):
            user_perms = ctx._message.author.guild_permissions
        else:
            # Fallback: assume no admin perms
            user_perms = None

        if not user_perms or not user_perms.administrator:
            await ctx.respond(
                "Only administrators can delete chord charts.",
                ephemeral=True
            )
            return

        await ctx.defer(thinking=True)

        # Try to find the chart (exact or fuzzy match)
        chart = self.db.get_chord_chart(ctx.guild_id, song_title)
        if not chart:
            charts = self.db.search_chord_charts(ctx.guild_id, song_title)
            if charts:
                chart = charts[0]

        if not chart:
            await ctx.respond(
                f"No chord chart found matching \"{song_title}\".",
                ephemeral=True
            )
            return

        # Delete the chart
        try:
            deleted = self.db.delete_chord_chart(ctx.guild_id, chart['title'])

            if deleted:
                await ctx.respond(f"Deleted chord chart **{chart['title']}**.")
            else:
                await ctx.respond(
                    f"Could not find chart \"{chart['title']}\" to delete.",
                    ephemeral=True
                )
        except Exception as e:
            logger.error(f"Error deleting chart '{chart['title']}': {e}", exc_info=True)
            await ctx.respond(
                f"Unable to delete **{chart['title']}**. Please try again or contact support.",
                ephemeral=True
            )

    async def handle_mention(self, message: discord.Message):
        """Handle @mentions requesting chord charts.

        Uses LLM-powered intent parsing for natural language understanding,
        with regex fallback for reliability.

        Patterns recognized (via LLM or regex):
        - VIEW: "chords for <title>", "show me <title> in <key>"
        - CREATE: "create a chart for <title>"
        - GENERATE: "generate chords for <title> by <artist>"
        - TRANSPOSE: "transpose <title> to <key>"
        - LIST: "list all charts", "what songs do you have?"
        - SEARCH: "do you have any <artist> songs?"
        - DELETE: "delete <title>" (admin only)
        """
        content = message.content
        # Strip user and role mentions
        content = re.sub(r'<@[!&]?\d+>', '', content).strip()

        guild_id = message.guild.id if message.guild else 0

        # Try LLM-powered intent parsing first
        intent_result = await parse_mention_intent(content)

        # If LLM parsing succeeded with high confidence, use it
        if intent_result and intent_result.confidence > 0.7:
            logger.info(f"Intent parsed via LLM: {intent_result.intent.value} "
                       f"(confidence={intent_result.confidence:.2f})")

            # Route to appropriate handler based on intent
            if intent_result.intent == Intent.VIEW:
                await self._handle_view_intent(message, intent_result, guild_id)
            elif intent_result.intent == Intent.CREATE:
                await self._handle_create_intent(message, intent_result, guild_id)
            elif intent_result.intent == Intent.GENERATE:
                await self._handle_generate_intent(message, intent_result, guild_id)
            elif intent_result.intent == Intent.TRANSPOSE:
                await self._handle_transpose_intent(message, intent_result, guild_id)
            elif intent_result.intent == Intent.LIST:
                await self._handle_list_intent(message, guild_id)
            elif intent_result.intent == Intent.SEARCH:
                await self._handle_search_intent(message, intent_result, guild_id)
            elif intent_result.intent == Intent.DELETE:
                await self._handle_delete_intent(message, intent_result, guild_id)
            elif intent_result.intent == Intent.UNKNOWN:
                await self._handle_unknown_intent(message)
            return

        # Fallback to regex patterns if LLM parsing failed or low confidence
        logger.info("Falling back to regex pattern matching")
        await self._handle_mention_regex_fallback(message, content, guild_id)

    async def _handle_view_intent(
        self, message: discord.Message,
        intent: 'IntentResult',
        guild_id: int
    ):
        """Handle VIEW intent - user wants to see an existing chart."""
        if not intent.song_title:
            await message.reply(
                "I didn't quite catch which song you wanted. Try: `chord chart for [song name]`"
            )
            return

        # Wrap message in context and delegate to unified handler
        ctx = MessageContext(message)
        await self._handle_view(ctx, intent.song_title, intent.key)

    async def _handle_create_intent(
        self, message: discord.Message,
        intent: 'IntentResult',
        guild_id: int
    ):
        """Handle CREATE intent - user wants to manually create a chart."""
        if not self.db.is_premium_enabled(guild_id):
            await message.reply(
                "**Premium Required**\n\n"
                "Creating chord charts requires premium access.\n\n"
                "**Get started with 5 free trial generations!**\n"
                "Use `/jambot-premium-setup` to configure your premium token.\n\n"
                "_Visit https://premium.jambot.app to get a token._"
            )
            return

        view = CreateChartView(self.db, prefill_title=intent.song_title)
        await message.reply("Click below to create a new chord chart:", view=view)

    async def _handle_generate_intent(
        self, message: discord.Message,
        intent: 'IntentResult',
        guild_id: int
    ):
        """Handle GENERATE intent - user wants AI to generate a chart."""
        if not intent.song_title:
            await message.reply(
                "Please specify which song you'd like me to generate. "
                "Try: `generate chords for [song name]`"
            )
            return

        # Wrap message in context and delegate to unified handler
        ctx = MessageContext(message)
        await self._handle_generate(ctx, intent.song_title, intent.key)

    async def _handle_transpose_intent(
        self, message: discord.Message,
        intent: 'IntentResult',
        guild_id: int
    ):
        """Handle TRANSPOSE intent - user wants to change chart key."""
        if not intent.song_title or not intent.target_key:
            await message.reply(
                "To transpose a chart, specify the song and target key. "
                "Try: `transpose [song name] to [key]`"
            )
            return

        # Wrap message in context and delegate to unified handler
        ctx = MessageContext(message)
        await self._handle_transpose(ctx, intent.song_title, intent.target_key)

    async def _handle_list_intent(self, message: discord.Message, guild_id: int):
        """Handle LIST intent - user wants to see all charts."""
        # Wrap message in context and delegate to unified handler
        ctx = MessageContext(message)
        await self._handle_list(ctx)

    async def _handle_search_intent(
        self, message: discord.Message,
        intent: 'IntentResult',
        guild_id: int
    ):
        """Handle SEARCH intent - user wants to find charts by artist or partial title."""
        search_term = intent.artist or intent.song_title or ""
        if not search_term:
            await message.reply(
                "What would you like to search for? Try: `do you have any [artist] songs?`"
            )
            return

        # Search by title or artist field
        charts = self.db.search_chord_charts(guild_id, search_term)

        # Also check artist field if available
        all_charts = self.db.list_chord_charts(guild_id)
        artist_matches = [
            c for c in all_charts
            if c.get('artist') and search_term.lower() in c['artist'].lower()
        ]

        # Combine and deduplicate
        chart_ids = set()
        combined = []
        for chart in charts + artist_matches:
            if chart['id'] not in chart_ids:
                chart_ids.add(chart['id'])
                combined.append(chart)

        if not combined:
            await message.reply(
                f"I couldn't find any charts matching \"{search_term}\". "
                f"Try `/jambot-chart list` to see all available charts."
            )
            return

        lines = []
        for chart in combined[:10]:  # Limit to 10
            keys_str = ", ".join(k['key'] for k in chart.get('keys', []))
            artist_str = f" by {chart['artist']}" if chart.get('artist') else ""
            lines.append(f"- **{chart['title']}**{artist_str} (Key of {keys_str})")

        msg = f"**Found {len(combined)} chart(s) matching '{search_term}':**\n" + "\n".join(lines)
        if len(combined) > 10:
            msg += f"\n\n_... and {len(combined) - 10} more._"

        await message.reply(msg)

    async def _handle_delete_intent(
        self, message: discord.Message,
        intent: 'IntentResult',
        guild_id: int
    ):
        """Handle DELETE intent - user wants to delete a chart."""
        if not intent.song_title:
            await message.reply(
                "Please specify which chart to delete. Try: `delete [song name]`"
            )
            return

        # Wrap message in context and delegate to unified handler
        ctx = MessageContext(message)
        await self._handle_delete(ctx, intent.song_title)

    async def _handle_unknown_intent(self, message: discord.Message):
        """Handle UNKNOWN intent - couldn't determine what user wants."""
        await message.reply(
            "I didn't quite catch that. Try:\n"
            "- `chord chart for [song name]` to view a chart\n"
            "- `list charts` to see all available charts\n"
            "- `create a chart` to add a new one"
        )

    async def _handle_mention_regex_fallback(
        self, message: discord.Message,
        content: str,
        guild_id: int
    ):
        """Fallback regex-based mention handler (original implementation)."""
        # Check for explicit create requests first
        create_patterns = [
            r'(?:create|add|make|new)\s+(?:a\s+)?(?:chord\s*chart|chords?|chart)\s+(?:for\s+)?(.+?)\s+in\s+([A-Ga-g][#b]?)\s*$',
            r'(?:create|add|make|new)\s+(?:a\s+)?(?:chord\s*chart|chords?|chart)\s+(?:for\s+)?(.+?)\s*$',
            r'(?:create|add|make|new)\s+(?:a\s+)?(?:chord\s*chart|chords?|chart)\s*$',
        ]

        is_create_request = False
        song_title = None
        requested_key = None

        for pattern in create_patterns:
            m = re.search(pattern, content, re.IGNORECASE)
            if m:
                is_create_request = True
                if m.lastindex >= 1:
                    song_title = m.group(1).strip().strip('"\'')
                if m.lastindex >= 2:
                    requested_key = m.group(2).strip()
                break

        if is_create_request:
            logger.info(f"Chart create request via mention (regex): title='{song_title}'")

            # Check premium status for create requests
            if not self.db.is_premium_enabled(guild_id):
                await message.reply(
                    "**Premium Required**\n\n"
                    "Creating chord charts requires premium access.\n\n"
                    "**Get started with 5 free trial generations!**\n"
                    "Use `/jambot-premium-setup` to configure your premium token.\n\n"
                    "_Visit https://premium.jambot.app to get a token._"
                )
                return

            view = CreateChartView(self.db, prefill_title=song_title)
            await message.reply(
                "Click below to create a new chord chart:",
                view=view,
            )
            return

        # Try to extract song title for lookup
        lookup_patterns = [
            r'(?:chord\s*chart|chords?|chart)\s+for\s+(.+?)\s+in\s+([A-Ga-g][#b]?)\s*$',
            r'(?:chord\s*chart|chords?|chart)\s+for\s+(.+?)\s*$',
            r'(?:need|want|get)\s+(?:a\s+)?(?:chord\s*chart|chords?|chart)\s+for\s+(.+?)\s+in\s+([A-Ga-g][#b]?)\s*$',
            r'(?:need|want|get)\s+(?:a\s+)?(?:chord\s*chart|chords?|chart)\s+for\s+(.+?)\s*$',
        ]

        for pattern in lookup_patterns:
            m = re.search(pattern, content, re.IGNORECASE)
            if m:
                song_title = m.group(1).strip().strip('"\'')
                if m.lastindex >= 2:
                    requested_key = m.group(2).strip()
                break

        if not song_title:
            return  # Not a chart request

        logger.info(f"Chart mention request (regex): title='{song_title}', key={requested_key}")

        # Rate limit check (per-user)
        rate_limit_remaining = -1
        if self.rate_limiter:
            identifier = f"user:{message.author.id}:chord"
            allowed, rate_limit_remaining = await self.rate_limiter.check_rate_limit(identifier)

            if not allowed:
                ttl = await self.rate_limiter.get_ttl(identifier)
                minutes = ttl // 60
                seconds = ttl % 60
                await message.reply(
                    f"⏱️ Rate limit exceeded. You can make 3 chord chart requests per 10 minutes. "
                    f"Please try again in {minutes}m {seconds}s."
                )
                return

        # Look up chart
        chart = self.db.get_chord_chart(guild_id, song_title)
        if not chart:
            charts = self.db.search_chord_charts(guild_id, song_title)
            if charts:
                chart = charts[0]

        if chart:
            # Delegate to unified handler
            ctx = MessageContext(message)
            await self._handle_view(ctx, song_title, requested_key)
        else:
            # Check premium status before offering to create
            if self.db.is_premium_enabled(guild_id):
                view = CreateChartView(self.db, prefill_title=song_title)
                await message.reply(
                    f"I don't have a chord chart for \"{song_title}\" yet. "
                    f"Click below to create one:",
                    view=view,
                )
            else:
                await message.reply(
                    f"I don't have a chord chart for \"{song_title}\" yet.\n\n"
                    f"Creating charts requires premium access. "
                    f"Use `/jambot-premium-setup` to get started with 5 free trial generations!"
                )
