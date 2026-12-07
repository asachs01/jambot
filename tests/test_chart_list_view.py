"""Tests for the paginated chord chart list view."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.chart_commands import ChartListView


@pytest.fixture
def db():
    mock = MagicMock()
    mock.list_chord_charts_filtered.return_value = (
        [
            {'id': 1, 'title': 'Mountain Dew', 'status': 'approved', 'created_by': 42},
            {'id': 2, 'title': 'Wagon Wheel', 'status': 'pending', 'created_by': None},
        ],
        2,
    )
    return mock


async def test_build_embed_lists_charts(db):
    view = ChartListView(db, 1, 'all', total_pages=1)
    embed = await view.build_embed(0)

    db.list_chord_charts_filtered.assert_called_once_with(1, 'all', limit=10, offset=0)
    assert len(embed.fields) == 2
    assert 'Mountain Dew' in embed.fields[0].name
    assert '<@42>' in embed.fields[0].value
    assert 'Unknown' in embed.fields[1].value


async def test_build_embed_empty(db):
    db.list_chord_charts_filtered.return_value = ([], 0)
    embed = await ChartListView(db, 1, 'pending', total_pages=0).build_embed(0)
    assert embed.description == "No charts found."


async def test_page_select_only_for_multiple_pages(db):
    assert not hasattr(ChartListView(db, 1, 'all', total_pages=1), 'page_select')
    assert hasattr(ChartListView(db, 1, 'all', total_pages=3), 'page_select')


async def test_page_select_capped_at_discord_limit(db):
    view = ChartListView(db, 1, 'all', total_pages=40)
    assert len(view.page_select.options) == 25


async def test_page_select_callback_requests_offset(db):
    view = ChartListView(db, 1, 'all', total_pages=3)
    view.page_select = MagicMock(values=['2'])
    interaction = MagicMock()
    interaction.response.edit_message = AsyncMock()

    await view.on_page_select(interaction)

    db.list_chord_charts_filtered.assert_called_with(1, 'all', limit=10, offset=20)
    kwargs = interaction.response.edit_message.call_args.kwargs
    assert isinstance(kwargs['view'], ChartListView)
    assert kwargs['view'].current_page == 2
