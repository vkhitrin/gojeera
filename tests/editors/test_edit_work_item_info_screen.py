from textual.widgets import Button, Input
from textual.widgets._tabbed_content import ContentTabs

from tests.support.test_helpers import (
    load_work_item_from_search,
    with_snapshot_assertion,
)


async def open_work_item_and_edit(pilot):
    await load_work_item_from_search(pilot, 'ENG-3')

    tabs = pilot.app.screen.query_one(ContentTabs)
    tabs.focus()
    await pilot.pause()

    await pilot.press('ctrl+e')
    await pilot.pause()

    screen = pilot.app.screen
    save_button = screen.query_one('#edit-work-item-button-save', Button)
    assert save_button.disabled, 'Save button should be disabled in initial state'


async def open_edit_screen_and_modify_fields(pilot):
    await open_work_item_and_edit(pilot)

    screen = pilot.app.screen
    summary_input = screen.query_one('#edit-work-item-summary', Input)
    summary_input.focus()
    await pilot.pause()

    summary_input.value = summary_input.value + ' - Modified'
    await pilot.pause()

    await pilot.press('tab')
    await pilot.pause()

    await pilot.press(*'Updated description with new content')
    await pilot.pause()

    save_button = screen.query_one('#edit-work-item-button-save', Button)
    assert not save_button.disabled, 'Save button should be enabled after making changes'


async def open_edit_screen_and_clear_summary(pilot):
    await open_work_item_and_edit(pilot)

    screen = pilot.app.screen
    summary_input = screen.query_one('#edit-work-item-summary', Input)
    summary_input.focus()
    await pilot.pause()

    summary_input.value = ''
    await pilot.pause()

    save_button = screen.query_one('#edit-work-item-button-save', Button)
    assert save_button.disabled, 'Save button should be disabled when summary is empty'


class TestEditWorkItemInfoScreen:
    @with_snapshot_assertion(open_work_item_and_edit)
    def test_edit_work_item_info_screen_initial_state(self): ...

    @with_snapshot_assertion(open_edit_screen_and_modify_fields)
    def test_edit_work_item_info_screen_fields_modified(self): ...

    @with_snapshot_assertion(open_edit_screen_and_clear_summary)
    def test_edit_work_item_info_screen_empty_summary(self): ...
