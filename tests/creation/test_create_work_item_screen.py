import json
from pathlib import Path

import pytest

from gojeera.app import JiraApp
from gojeera.components.screens.editing.create_work_item_screen import AddWorkItemScreen
from gojeera.components.widgets_factory_utils import DynamicFieldWrapper
from gojeera.widgets.selection.async_selection import AsyncSelectionWidget
from gojeera.widgets.selection.selection import SelectionWidget
from tests.support.test_helpers import (
    expand_create_work_item_menu,
    search_for_work_item_key_and_assert_single_result,
    wait_for_mount,
    wait_for_screen_to_settle,
    wait_for_worker_idle,
    wait_until,
)

ENG_8_SUMMARY = json.loads(
    Path(__file__).parents[1].joinpath('fixtures', 'jira_work_items', 'ENG-8.json').read_text()
)['fields']['summary']


async def open_create_work_item_screen(pilot):
    """Open the create work item screen."""
    await wait_for_mount(pilot)
    await pilot.press('ctrl+n')
    await wait_until(lambda: isinstance(pilot.app.screen, AddWorkItemScreen), timeout=3.0)


async def open_create_work_item_screen_from_menu(pilot):
    await expand_create_work_item_menu(pilot)
    await pilot.press('enter')
    await wait_until(lambda: isinstance(pilot.app.screen, AddWorkItemScreen), timeout=3.0)
    await pilot.pause()


async def open_and_select_project(pilot):
    """Open create work item screen and select a project."""
    await open_create_work_item_screen(pilot)
    screen = pilot.app.screen
    assert isinstance(screen, AddWorkItemScreen)

    await wait_until(
        lambda: screen.project_selector.prompt == 'Select a project',
        timeout=3.0,
    )
    await pilot.press('enter')
    await pilot.pause()
    await pilot.press('down', 'enter')
    await wait_until(
        lambda: screen.project_selector.value != screen.project_selector.BLANK, timeout=3.0
    )
    await wait_until(lambda: screen._selected_project_key is not None, timeout=3.0)
    await wait_for_worker_idle(pilot)


async def fill_required_fields(pilot):
    """Open create work item screen and fill required fields."""
    await open_and_select_project(pilot)

    # Select work item type
    screen = pilot.app.screen
    assert isinstance(screen, AddWorkItemScreen), f'Expected AddWorkItemScreen, got {type(screen)}'

    await pilot.press('tab')
    await pilot.pause()
    await pilot.press('enter')
    await pilot.pause()
    await pilot.press('down', 'enter')
    await wait_until(
        lambda: screen.work_item_type_selector.value != screen.work_item_type_selector.BLANK,
        timeout=3.0,
    )
    await wait_until(lambda: not screen.dynamic_fields_container.loading, timeout=3.0)
    await wait_until(lambda: screen._metadata_loaded_for is not None, timeout=3.0)
    await wait_for_worker_idle(pilot)

    await pilot.press('tab')
    await pilot.pause()

    await pilot.press('tab')
    await pilot.pause()

    await pilot.press('tab')
    await pilot.pause()
    await pilot.press(*ENG_8_SUMMARY)
    await wait_until(lambda: screen.summary_field.value == ENG_8_SUMMARY, timeout=3.0)

    await pilot.press('tab')
    await pilot.pause()

    priority_widget = None
    for wrapper in screen.dynamic_fields_container.query(DynamicFieldWrapper):
        selection_widgets = wrapper.query(SelectionWidget)
        for widget in selection_widgets:
            if hasattr(widget, 'field_id') and widget.field_id == 'priority':
                priority_widget = widget
                break
        if priority_widget:
            break

    assert priority_widget is not None, 'Priority widget not found'

    priority_widget.value = '1'
    await wait_until(lambda: priority_widget.value == '1', timeout=3.0)

    screen.save_button.disabled = not screen._validate_required_fields()
    await wait_until(lambda: not screen.save_button.disabled, timeout=3.0)

    pending_fields = screen._get_pending_dynamic_fields()
    assert len(pending_fields) == 0, f'Required fields still pending: {pending_fields}'


async def fill_and_save_work_item(pilot):
    """Fill required fields and press the Save button."""
    await fill_required_fields(pilot)

    screen = pilot.app.screen
    assert isinstance(screen, AddWorkItemScreen), f'Expected AddWorkItemScreen, got {type(screen)}'

    assert not screen.save_button.disabled, 'Save button should be enabled before pressing'

    screen.save_button.press()
    await wait_until(lambda: not isinstance(pilot.app.screen, AddWorkItemScreen), timeout=3.0)
    await wait_for_screen_to_settle(pilot)

    assert not isinstance(pilot.app.screen, AddWorkItemScreen), (
        f'Expected to return to the workspace, but still on {type(pilot.app.screen)}'
    )


async def fill_save_and_search_work_item(pilot):
    """Fill required fields, save, open unified search, and search for the created work item."""
    await fill_and_save_work_item(pilot)

    await search_for_work_item_key_and_assert_single_result(
        pilot,
        work_item_key='ENG-8',
        expected_summary=ENG_8_SUMMARY,
    )


async def open_create_team_dropdown(pilot):
    await fill_required_fields(pilot)
    await pilot.app.workers.wait_for_complete()
    screen = pilot.app.screen
    assert isinstance(screen, AddWorkItemScreen)
    picker = screen.query_one('#customfield_10501', AsyncSelectionWidget)
    assert picker.selection is None
    assert any(label == 'Wyvern Wing' for label, _value in picker._options)
    picker.scroll_visible(animate=False, immediate=True)
    picker.focus(scroll_visible=False)
    await wait_until(lambda: picker.has_focus)
    await pilot.press('enter')
    await wait_until(lambda: picker.expanded, timeout=3.0)


async def select_create_team(pilot):
    await open_create_team_dropdown(pilot)
    await pilot.press('end', 'enter')
    screen = pilot.app.screen
    assert isinstance(screen, AddWorkItemScreen)
    picker = screen.query_one('#customfield_10501', AsyncSelectionWidget)
    await wait_until(lambda: picker.has_focus and not picker.expanded)
    assert ('Wyvern Wing', picker.value) in picker._options
    assert screen._collect_create_payload()['customfield_10501'] == picker.value


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', [open_create_team_dropdown, select_create_team])
async def test_create_team_fixture_scenarios(
    scenario, mock_configuration, mock_jira_api_with_create_work_item, mock_user_info
):
    mock_configuration.enable_creating_additional_fields = True
    app = JiraApp(settings=mock_configuration, user_info=mock_user_info)
    async with app.run_test(size=(120, 50)) as pilot:
        await scenario(pilot)


@pytest.mark.asyncio
async def test_create_dialog_resizes_after_its_form_content_changes(
    mock_configuration, mock_jira_api_with_create_work_item, mock_user_info
):
    mock_configuration.enable_creating_additional_fields = True
    app = JiraApp(settings=mock_configuration, user_info=mock_user_info)
    async with app.run_test(size=(120, 50)) as pilot:
        await select_create_team(pilot)
        screen = app.screen
        assert isinstance(screen, AddWorkItemScreen)
        await wait_until(lambda: screen.modal_outer.size.height == 42)
        description = screen.description_field_container
        original_height = description.styles.height

        description.styles.height = description.size.height + 2
        await wait_until(lambda: screen.modal_outer.size.height == 44)

        description.styles.height = original_height
        await wait_until(lambda: screen.modal_outer.size.height == 42)


class TestCreateWorkItemTeamField:
    def test_create_team_dropdown(
        self, snap_compare, mock_configuration, mock_jira_api_with_create_work_item, mock_user_info
    ):
        mock_configuration.enable_creating_additional_fields = True
        app = JiraApp(settings=mock_configuration, user_info=mock_user_info)
        assert snap_compare(app, terminal_size=(120, 50), run_before=open_create_team_dropdown)

    def test_create_team_selected(
        self, snap_compare, mock_configuration, mock_jira_api_with_create_work_item, mock_user_info
    ):
        mock_configuration.enable_creating_additional_fields = True
        app = JiraApp(settings=mock_configuration, user_info=mock_user_info)
        assert snap_compare(app, terminal_size=(120, 50), run_before=select_create_team)


class TestCreateWorkItemScreen:
    """Snapshot tests to verify create work item screen display and interactions."""

    def test_create_work_item_initial_state(
        self, snap_compare, mock_configuration, mock_jira_api_with_create_work_item, mock_user_info
    ):
        """Snapshot: Create work item screen in initial state."""
        config = mock_configuration

        app = JiraApp(settings=config, user_info=mock_user_info)

        assert snap_compare(app, terminal_size=(120, 40), run_before=open_create_work_item_screen)

    def test_create_work_item_menu_entry_opens_create_work_item_screen(
        self, snap_compare, mock_configuration, mock_jira_api_with_create_work_item, mock_user_info
    ):
        app = JiraApp(settings=mock_configuration, user_info=mock_user_info)

        assert snap_compare(
            app,
            terminal_size=(120, 40),
            run_before=open_create_work_item_screen_from_menu,
        )

    def test_create_work_item_all_required_filled(
        self, snap_compare, mock_configuration, mock_jira_api_with_create_work_item, mock_user_info
    ):
        """Snapshot: Create work item screen with all required fields filled."""
        config = mock_configuration

        app = JiraApp(settings=config, user_info=mock_user_info)

        assert snap_compare(app, terminal_size=(120, 40), run_before=fill_required_fields)

    def test_create_work_item_save_and_search(
        self, snap_compare, mock_configuration, mock_jira_api_with_create_work_item, mock_user_info
    ):
        """Snapshot: After saving create work item and searching for it, results appear."""
        config = mock_configuration

        app = JiraApp(settings=config, user_info=mock_user_info)

        assert snap_compare(app, terminal_size=(120, 40), run_before=fill_save_and_search_work_item)
