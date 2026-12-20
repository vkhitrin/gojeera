"""Non-snapshot checks for the HTTP fixtures and visual-test setup."""

import pytest
from textual.widgets import TabPane

from gojeera.widgets.layout.extended_table import ExtendedTable
from tests.support.for_you_test_helpers import (
    FOR_YOU_ROW_COUNTS,
    FOR_YOU_SECTIONS,
    prepare_for_you_tab,
)
from tests.support.test_helpers import wait_until


@pytest.mark.asyncio
@pytest.mark.parametrize('for_you_app', ['textual-dark', 'textual-light'], indirect=True)
@pytest.mark.parametrize('section', FOR_YOU_SECTIONS)
@pytest.mark.parametrize('mock_jira_api_for_you', ['populated', 'empty', 'loading'], indirect=True)
async def test_for_you_fixture_driven_tab_state(for_you_app, mock_jira_api_for_you, section):
    state = mock_jira_api_for_you
    async with for_you_app.run_test(size=(120, 40)) as pilot:
        screen = await prepare_for_you_tab(pilot, section, state)
        pane = screen.query_one(f'#for-you-{section}', TabPane)
        table = screen.query_one(f'#{section}-table', ExtendedTable)
        assert len(state.searches) == len(set(state.searches))
        assert list(pane.children) == [table]
        assert screen.tabs.get_tab(pane).tooltip is None

        if state.mode == 'loading':
            assert pane.loading
            assert pane._cover_widget is not None
            assert (
                pane._cover_widget.styles.background
                == screen.query_one('#modal_outer').styles.background
            )
            assert state.comment_keys == []
        else:
            assert not pane.loading
            assert table.region.height > 0
            assert table.row_count == (
                FOR_YOU_ROW_COUNTS[section] if state.mode == 'populated' else 0
            )
            if state.mode == 'empty' or section in ('due', 'updated'):
                assert state.comment_keys == []
            if state.mode == 'populated':
                due = screen.query_one('#due-table', ExtendedTable)
                assert due.get_row_at(1)[1].plain == 'Review [release] readiness checklist'
                assert due.get_row_at(0)[3].plain == '2026-06-29'
            if state.mode == 'populated' and section == 'mentions':
                assert sorted(state.comment_keys) == ['ENG-104', 'ENG-105', 'SUP-22']
                mentions = screen.query_one('#mentions-table', ExtendedTable)
                assert [
                    mentions.get_row_at(index)[0].plain for index in range(mentions.row_count)
                ] == ['ENG-104', 'SUP-22']
                assert mentions.get_row_at(0)[3].plain == '2026-07-01 05:00'
                assert mentions.get_row_at(1)[3].plain == '2026-06-30 19:30'
                await pilot.press('[', ']')
                assert screen.tabs.active == 'for-you-mentions'
                assert state.searches.count('mentions') == 1
        await pilot.press('escape')


@pytest.mark.asyncio
async def test_opening_backlog_directly_skips_mentions(for_you_app, mock_jira_api_for_you):
    state = mock_jira_api_for_you
    async with for_you_app.run_test(size=(120, 40)) as pilot:
        screen = await prepare_for_you_tab(pilot, 'due', state)
        screen.tabs.active = 'for-you-backlog'
        await pilot.pause()
        table = screen.query_one('#backlog-table', ExtendedTable)
        await wait_until(lambda: table.row_count == 2)
        assert table.get_row_at(0)[3].plain == '2026-06-15 09:00'
        await pilot.press('ctrl+r')
        await wait_until(lambda: state.searches.count('backlog') == 2 and table.row_count == 2)
        assert 'mentions' not in state.searches
        assert not state.comment_keys
