import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from httpx import Response
import pytest
import respx
from textual.widgets import Select

from gojeera.app import JiraApp
from gojeera.components.work_item.field_layout import FLAGGED_GLYPH, UNFLAGGED_GLYPH
from gojeera.components.work_item.work_item_fields import WorkItemFields
from gojeera.internal.jira.controller import APIControllerResponse
from gojeera.internal.jira.factories import WorkItemFactory
from gojeera.internal.jira.work_item_permissions import VIEW_WATCHERS_PERMISSIONS
from gojeera.internal.models.work_items import JiraWorkItemSearchResponse
from gojeera.widgets.button_with_metadata import ButtonWithMetadata
from gojeera.widgets.selection.async_selection import AsyncSelectionWidget
from tests.support.jira_mocks import (
    get_issue_by_key,
    load_fixture,
    mock_search_results_eng_3_issue_versions,
)
from tests.support.test_helpers import (
    choose_select_option,
    load_work_item_from_search,
    wait_until,
    with_snapshot_assertion,
    with_snapshot_assertion_fixture,
)

FIXTURES_DIR = Path(__file__).parents[1] / 'fixtures'


def _create_eng3_work_item():
    return WorkItemFactory.create_work_item(
        json.loads((FIXTURES_DIR / 'jira_work_items' / 'ENG-3.json').read_text())
    )


def _patched_watching_widget(monkeypatch, *, is_watching: bool):
    work_item = _create_eng3_work_item()
    work_item.is_watching = is_watching
    work_item.watch_count = 2
    fields_widget = WorkItemFields()
    button = ButtonWithMetadata(icon='◉')

    monkeypatch.setattr(WorkItemFields, 'work_item', property(lambda _self: work_item))
    monkeypatch.setattr(WorkItemFields, 'is_mounted', property(lambda _self: True))
    monkeypatch.setattr(WorkItemFields, 'watchers_button', property(lambda _self: button))
    monkeypatch.setattr(fields_widget, 'notify', Mock())
    return work_item, fields_widget, button


def test_work_item_is_flagged_reads_custom_field_value() -> None:
    work_item = _create_eng3_work_item()
    work_item.custom_fields = work_item.custom_fields or {}
    work_item.custom_fields['customfield_10114'] = [{'value': 'Impediment'}]

    assert WorkItemFields._work_item_is_flagged(work_item, 'customfield_10114')


def test_current_work_item_flagged_state_prefers_remote_state() -> None:
    fields_widget = WorkItemFields()
    fields_widget._flagged_state = True

    assert fields_widget._current_work_item_flagged_state() is True


def test_current_work_item_flagged_state_reads_work_item_flagged(monkeypatch) -> None:
    work_item = WorkItemFactory.create_work_item(
        json.loads((FIXTURES_DIR / 'jira_work_items' / 'ENG-3.json').read_text())
    )
    work_item.flagged = True
    fields_widget = WorkItemFields()
    fields_widget._flagged_state = None
    monkeypatch.setattr(WorkItemFields, 'work_item', property(lambda _self: work_item))

    assert WorkItemFields._current_work_item_flagged_state(fields_widget) is True


def test_watch_work_item_before_mount_does_not_query_children() -> None:
    work_item = WorkItemFactory.create_work_item(
        json.loads((FIXTURES_DIR / 'jira_work_items' / 'ENG-3.json').read_text())
    )
    fields_widget = WorkItemFields()

    fields_widget.watch_work_item(work_item)


def test_resize_defers_layout_until_a_work_item_is_bound(monkeypatch) -> None:
    fields_widget = WorkItemFields()
    update_layout = Mock()
    monkeypatch.setattr(fields_widget, '_update_layout_mode', update_layout)

    fields_widget.on_resize()
    update_layout.assert_not_called()

    fields_widget.work_item = _create_eng3_work_item()
    fields_widget.on_resize()
    update_layout.assert_called_once_with()


def test_sync_flag_button_uses_remote_state_without_field_key(monkeypatch) -> None:
    work_item = WorkItemFactory.create_work_item(
        json.loads((FIXTURES_DIR / 'jira_work_items' / 'ENG-3.json').read_text())
    )
    fields_widget = WorkItemFields()
    fields_widget._flagged_state = True

    button = type(
        'FakeButton',
        (),
        {
            'label': '',
            'disabled': True,
            'tooltip': None,
            'refresh': lambda self, *, layout=False: setattr(self, 'refresh_layout', layout),
        },
    )()
    monkeypatch.setattr(WorkItemFields, 'is_mounted', property(lambda _self: True))
    monkeypatch.setattr(WorkItemFields, 'flag_button', property(lambda _self: button))

    fields_widget._sync_flag_button(work_item)

    assert button.label == '⚑'
    assert button.disabled is False


def test_flag_button_refresh_is_skipped_when_flagged_state_is_known(monkeypatch) -> None:
    work_item = WorkItemFactory.create_work_item(
        json.loads((FIXTURES_DIR / 'jira_work_items' / 'ENG-3.json').read_text())
    )
    work_item.flagged = False
    fields_widget = WorkItemFields()
    run_worker = Mock()
    monkeypatch.setattr(fields_widget, 'run_worker', run_worker)

    fields_widget._start_flag_button_state_refresh_if_needed(work_item)

    run_worker.assert_not_called()


def test_flag_button_refresh_runs_when_flagged_state_is_unknown(monkeypatch) -> None:
    work_item = WorkItemFactory.create_work_item(
        json.loads((FIXTURES_DIR / 'jira_work_items' / 'ENG-3.json').read_text())
    )
    work_item.flagged = None
    fields_widget = WorkItemFields()

    def fake_run_worker(coro, **kwargs):
        coro.close()

    run_worker = Mock(side_effect=fake_run_worker)
    monkeypatch.setattr(fields_widget, 'run_worker', run_worker)

    fields_widget._start_flag_button_state_refresh_if_needed(work_item)

    run_worker.assert_called_once()
    assert run_worker.call_args.kwargs == {'group': 'work-item-flag', 'exclusive': True}


@pytest.mark.parametrize('lookup_finishes', ['during_save', 'after_save'])
async def test_initial_flag_lookup_survives_field_loading_and_respects_save(
    search_results_app, monkeypatch, lookup_finishes
):
    app = search_results_app
    lookup = asyncio.get_running_loop().create_future()
    started = asyncio.Event()

    async def read(key):
        started.set()
        return await lookup

    async def save(item, flagged):
        assert item.key == 'ENG-3' and flagged
        if lookup_finishes == 'during_save':
            lookup.set_result(APIControllerResponse(success=True, result=False))
            await app.workers.wait_for_complete()
            assert app.work_item_fields_widget.flag_button.disabled
        return APIControllerResponse(success=True)

    monkeypatch.setattr(app.api, 'get_work_item_flagged_state', read)
    monkeypatch.setattr(app.api, 'set_work_item_flagged', save)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.load_work_item('ENG-3')
        await asyncio.wait_for(started.wait(), timeout=3)
        fields = app.work_item_fields_widget
        await wait_until(lambda: not fields.is_loading, timeout=3)
        assert not lookup.done()
        await fields.toggle_work_item_flag()
        if lookup_finishes == 'after_save':
            lookup.set_result(APIControllerResponse(success=True, result=False))
        await app.workers.wait_for_complete()
        assert fields.work_item and fields.work_item.flagged
        assert fields.flag_button.label == FLAGGED_GLYPH and not fields.flag_button.disabled


@pytest.mark.parametrize(
    'method', ['transitions', 'search_users_assignable_to_work_item', 'get_work_item_flagged_state']
)
async def test_form_ignores_responses_during_shutdown(search_results_app, monkeypatch, method):
    from textual.widget import Widget
    from textual.widgets._select import SelectOverlay
    from textual.worker import get_current_worker

    app = search_results_app
    started = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def respond_during_shutdown(*args, **kwargs):
        started.set_result(get_current_worker())
        await release.wait()
        return APIControllerResponse(result=True if method == 'get_work_item_flagged_state' else [])

    class ReleaseOnClose(Widget):
        async def on_unmount(self):
            await wait_until(lambda: control.parent is None)
            release.set()
            await wait_until(lambda: worker.is_finished)

    monkeypatch.setattr(app.api, method, respond_during_shutdown)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.load_work_item('ENG-3')
        worker = await asyncio.wait_for(started, timeout=5)
        fields = app.work_item_fields_widget
        if method == 'get_work_item_flagged_state':
            control = fields.flag_button
            await wait_until(lambda: not fields.is_loading)
        else:
            selector = (
                fields.work_item_status_selector
                if method == 'transitions'
                else fields.assignee_selector
            )
            control = selector.query_one(SelectOverlay)
        await fields.mount(ReleaseOnClose())
    assert release.is_set()


def test_sync_watchers_action_displays_positive_watch_count(monkeypatch) -> None:
    work_item = WorkItemFactory.create_work_item(
        json.loads((FIXTURES_DIR / 'jira_work_items' / 'ENG-3.json').read_text())
    )
    work_item.watch_count = 2
    fields_widget = WorkItemFields()

    button = ButtonWithMetadata(icon='◉')
    monkeypatch.setattr(WorkItemFields, 'is_mounted', property(lambda _self: True))
    monkeypatch.setattr(WorkItemFields, 'watchers_button', property(lambda _self: button))

    fields_widget._sync_watchers_action(work_item)

    assert button.label == '◉ 2'
    assert button.metadata == '2'
    assert button.disabled is False


def test_sync_watchers_action_displays_multi_digit_count_as_metadata(monkeypatch) -> None:
    work_item = WorkItemFactory.create_work_item(
        json.loads((FIXTURES_DIR / 'jira_work_items' / 'ENG-3.json').read_text())
    )
    work_item.watch_count = 12
    fields_widget = WorkItemFields()

    button = ButtonWithMetadata(icon='◉')
    monkeypatch.setattr(WorkItemFields, 'is_mounted', property(lambda _self: True))
    monkeypatch.setattr(WorkItemFields, 'watchers_button', property(lambda _self: button))

    fields_widget._sync_watchers_action(work_item)

    assert button.label == '◉ 12'
    assert button.metadata == '12'


def test_watchers_action_refreshes_layout_when_metadata_changes(monkeypatch) -> None:
    button = ButtonWithMetadata(icon='◉')
    refresh = Mock()
    monkeypatch.setattr(button, 'refresh', refresh)

    button.metadata = '4'

    assert button.label == '◉ 4'
    refresh.assert_any_call(layout=True)


def test_sync_watchers_action_hides_zero_watch_count(monkeypatch) -> None:
    work_item = WorkItemFactory.create_work_item(
        json.loads((FIXTURES_DIR / 'jira_work_items' / 'ENG-3.json').read_text())
    )
    work_item.watch_count = 0
    fields_widget = WorkItemFields()

    button = ButtonWithMetadata(icon='◉', metadata='2')
    monkeypatch.setattr(WorkItemFields, 'is_mounted', property(lambda _self: True))
    monkeypatch.setattr(WorkItemFields, 'watchers_button', property(lambda _self: button))

    fields_widget._sync_watchers_action(work_item)

    assert button.label == '◉'
    assert button.metadata == ''
    assert button.disabled is False


async def test_can_view_watchers_returns_false_when_permission_is_missing(monkeypatch) -> None:
    fields_widget = WorkItemFields()
    api = SimpleNamespace(
        validate_work_item_permissions=AsyncMock(
            return_value=APIControllerResponse(
                success=False,
                error='Missing required permission(s) to view watchers: VIEW_VOTERS_AND_WATCHERS',
            )
        )
    )
    monkeypatch.setattr(WorkItemFields, 'app', property(lambda _self: SimpleNamespace(api=api)))

    assert not await fields_widget._can_view_watchers('ENG-3')
    api.validate_work_item_permissions.assert_awaited_once_with(
        'ENG-3',
        list(VIEW_WATCHERS_PERMISSIONS),
        action_name='view watchers',
    )


async def test_can_view_watchers_uses_cached_permission_without_request(monkeypatch) -> None:
    fields_widget = WorkItemFields()
    fields_widget._permission_cache._store(
        ('ENG-3', VIEW_WATCHERS_PERMISSIONS),
        APIControllerResponse(
            success=False,
            error='Missing required permission(s) to view watchers: VIEW_VOTERS_AND_WATCHERS',
        ),
    )
    api = SimpleNamespace(validate_work_item_permissions=AsyncMock())
    monkeypatch.setattr(WorkItemFields, 'app', property(lambda _self: SimpleNamespace(api=api)))

    assert not await fields_widget._can_view_watchers('ENG-3')
    api.validate_work_item_permissions.assert_not_awaited()


async def test_toggle_current_user_watching_starts_watching_without_watchers_menu(
    monkeypatch,
) -> None:
    work_item, fields_widget, button = _patched_watching_widget(monkeypatch, is_watching=False)
    monkeypatch.setattr(
        fields_widget,
        '_start_watching_work_item',
        AsyncMock(return_value=APIControllerResponse()),
    )
    stop_watching = AsyncMock()
    monkeypatch.setattr(fields_widget, '_stop_watching_work_item', stop_watching)

    await fields_widget._toggle_current_user_watching()

    assert work_item.is_watching is True
    assert work_item.watch_count == 3
    assert button.label == '◉ 3'
    fields_widget._start_watching_work_item.assert_awaited_once()
    stop_watching.assert_not_awaited()


async def test_toggle_current_user_watching_stops_watching_without_watchers_menu(
    monkeypatch,
) -> None:
    work_item, fields_widget, button = _patched_watching_widget(monkeypatch, is_watching=True)
    start_watching = AsyncMock()
    monkeypatch.setattr(fields_widget, '_start_watching_work_item', start_watching)
    monkeypatch.setattr(
        fields_widget,
        '_stop_watching_work_item',
        AsyncMock(return_value=APIControllerResponse()),
    )

    await fields_widget._toggle_current_user_watching()

    assert work_item.is_watching is False
    assert work_item.watch_count == 1
    assert button.label == '◉ 1'
    start_watching.assert_not_awaited()
    fields_widget._stop_watching_work_item.assert_awaited_once()


async def open_work_item_and_view_fields(pilot):
    await load_work_item_from_search(pilot, 'ENG-3')

    await pilot.app.workers.wait_for_complete()

    fields_widget = await loaded_fields_widget_with_priority(pilot)
    await pilot.pause()

    status_selector = fields_widget.work_item_status_selector
    status_selector.focus()
    await pilot.pause()


async def open_flagged_work_item_and_view_fields(pilot):
    await load_work_item_from_search(pilot, 'ENG-5')

    await pilot.app.workers.wait_for_complete()

    fields_widget = await loaded_fields_widget_with_priority(pilot)
    await wait_until(lambda: fields_widget.flag_button.label == FLAGGED_GLYPH, timeout=3.0)
    fields_widget.work_item_status_selector.focus()
    await pilot.pause()


async def unflag_work_item_and_view_fields(pilot):
    await load_work_item_from_search(pilot, 'ENG-5')

    await pilot.app.workers.wait_for_complete()

    fields_widget = await loaded_fields_widget_with_priority(pilot)
    await wait_until(lambda: fields_widget.flag_button.label == FLAGGED_GLYPH, timeout=3.0)
    await fields_widget.toggle_work_item_flag()
    await wait_until(lambda: fields_widget.flag_button.label == UNFLAGGED_GLYPH, timeout=3.0)
    fields_widget.work_item_status_selector.focus()
    await pilot.pause()


async def add_work_item_watcher_and_view_fields(pilot):
    await load_work_item_from_search(pilot, 'ENG-3')

    await pilot.app.workers.wait_for_complete()

    fields_widget = await loaded_fields_widget_with_priority(pilot)
    await wait_until(lambda: fields_widget.watchers_button.label == '◉ 1', timeout=3.0)
    await fields_widget._toggle_current_user_watching()
    await wait_until(lambda: fields_widget.watchers_button.label == '◉ 2', timeout=3.0)
    fields_widget.work_item_status_selector.focus()
    await pilot.pause()


async def loaded_fields_widget_with_priority(pilot):
    fields_widget = pilot.app.screen.query_one(WorkItemFields)
    await wait_until(
        lambda: (
            bool(fields_widget.priority_selector.value)
            and fields_widget.priority_selector.selection is not None
        ),
        timeout=3.0,
    )
    return fields_widget


def enable_additional_fields(configuration):
    configuration.enable_updating_additional_fields = True


async def open_work_item_and_view_team_field(pilot):
    await open_work_item_and_view_fields(pilot)
    fields = pilot.app.screen.query_one(WorkItemFields)
    await wait_until(lambda: bool(fields.query('#customfield_10501')), timeout=3.0)
    await pilot.app.workers.wait_for_complete()
    picker = fields.query_one('#customfield_10501', AsyncSelectionWidget)
    assert ('Wyvern Wing', picker.value) in picker._options
    assert any(label == 'Phoenix Guard' for label, _value in picker._options)
    assert not picker.disabled
    assert not picker.value_has_changed
    picker.scroll_visible(animate=False)
    picker.focus()
    await wait_until(lambda: picker.has_focus)
    await pilot.wait_for_scheduled_animations()
    return fields, picker


async def open_team_dropdown(pilot):
    _fields, picker = await open_work_item_and_view_team_field(pilot)
    await pilot.press('enter')
    await wait_until(lambda: picker.expanded, timeout=3.0)


async def modify_team_field(pilot):
    fields, picker = await open_work_item_and_view_team_field(pilot)
    await choose_select_option(pilot, direction='up')
    assert ('Phoenix Guard', picker.value) in picker._options
    assert fields._build_payload_for_update()['customfield_10501'] == picker.value
    await wait_until(lambda: fields.has_pending_changes, timeout=3.0)


async def clear_team_field(pilot):
    fields, picker = await open_work_item_and_view_team_field(pilot)
    await pilot.press('enter', 'home', 'enter')
    assert picker.value is Select.NULL
    assert fields._build_payload_for_update()['customfield_10501'] is None
    await wait_until(lambda: fields.has_pending_changes, timeout=3.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'scenario',
    [open_work_item_and_view_team_field, open_team_dropdown, modify_team_field, clear_team_field],
)
async def test_team_field_fixture_scenarios(
    scenario, mock_configuration, mock_jira_api_with_search_results, mock_user_info
):
    enable_additional_fields(mock_configuration)
    app = JiraApp(settings=mock_configuration, user_info=mock_user_info)
    async with app.run_test(size=(120, 60)) as pilot:
        await scenario(pilot)


async def priority_edit_context(pilot):
    await open_work_item_and_view_fields(pilot)

    fields_widget = await loaded_fields_widget_with_priority(pilot)
    priority_selector = fields_widget.priority_selector
    await pilot.pause()

    priority_selector.focus()
    await pilot.pause()
    return fields_widget, priority_selector, fields_widget.work_item_status_selector


async def modify_priority_field(pilot):
    _fields_widget, _priority_selector, status_selector = await priority_edit_context(pilot)
    await choose_select_option(pilot)

    status_selector.focus()
    await pilot.pause()


async def modify_assignee_field(pilot):
    await open_work_item_and_view_fields(pilot)

    fields_widget = pilot.app.screen.query_one(WorkItemFields)

    assignee_selector = fields_widget.assignee_selector

    await pilot.pause()

    if assignee_selector._options and len(assignee_selector._options) > 1:
        current_value = assignee_selector.value

        for _label, value in assignee_selector._options:
            if value != current_value and value != Select.NULL:
                assignee_selector.value = value
                break
        await pilot.pause()

    assignee_selector.focus()
    await pilot.pause()


@asynccontextmanager
async def _assignee_editor(settings, user_info):
    app = JiraApp(settings=settings, user_info=user_info)
    async with app.run_test(size=(120, 50)) as pilot:
        await open_work_item_and_view_fields(pilot)
        fields = app.screen.query_one(WorkItemFields)
        await wait_until(lambda: not fields.is_loading, timeout=3)
        yield app, pilot, fields


@pytest.mark.parametrize('change', ['assign', 'reassign', 'unassign'])
@pytest.mark.parametrize('separate_assignment', [False, True])
async def test_edit_assignee(
    mock_configuration,
    mock_user_info,
    mock_search_results_project_fixture_args,
    change,
    separate_assignment,
):
    fixtures = mock_search_results_project_fixture_args
    # Organizations is already selected but absent from Jira's allowedValues.
    # Saving Assignee must leave that field untouched, including after discard.
    mock_configuration.enable_updating_additional_fields = change == 'reassign'
    original = get_issue_by_key(fixtures['mock_jira_search_with_results']['issues'], 'ENG-3')
    if separate_assignment:
        del original['editmeta']['fields']['assignee']
    elif change == 'reassign':
        original['editmeta']['fields']['assignee']['key'] = None
    else:
        del original['editmeta']['fields']['assignee']['key']
    if change == 'assign':
        original['fields']['assignee'] = None
    target = None if change == 'unassign' else fixtures['mock_jira_users'][0]
    updated = deepcopy(original)
    updated['fields']['assignee'] = target
    account_id = target['accountId'] if target else None

    async with respx.mock:
        permissions = respx.get(
            path='/rest/api/3/mypermissions',
            params={'issueKey': 'ENG-3', 'permissions': 'BROWSE_PROJECTS,ASSIGN_ISSUES'},
        ).mock(return_value=Response(200, json=load_fixture('jira_assignment_permissions.json')))
        mock_search_results_eng_3_issue_versions(fixtures, original, updated)
        url = 'https://example.atlassian.acme.net/rest/api/3/issue/ENG-3'
        if separate_assignment:
            save = respx.put(f'{url}/assignee').mock(return_value=Response(204))
            expected = {'accountId': account_id}
        else:
            save = respx.put(url, params={'returnIssue': 'true'}).mock(
                return_value=Response(200, json=updated)
            )
            expected = {
                'update': {'assignee': [{'set': {'accountId': account_id} if target else None}]}
            }
        async with _assignee_editor(mock_configuration, mock_user_info) as (app, pilot, fields):
            selector = fields.assignee_selector
            assert fields.assignee_field_container.display and not selector.disabled
            assert len(fields.query('#updated')) == len(fields.query('#created')) == 1
            assert permissions.call_count == int(separate_assignment)
            assert not fields._build_payload_for_update()
            results = app.search_results_list
            initial = WorkItemFactory.create_work_item(original)
            await results.watch_work_item_search_results(
                JiraWorkItemSearchResponse(work_items=[initial])
            )
            selector.focus()
            if change == 'reassign':
                await pilot.press('enter', 'home', 'enter')
                await wait_until(lambda: fields.has_pending_changes, timeout=3)
                await pilot.press('ctrl+z')
                await wait_until(lambda: not fields.has_pending_changes, timeout=3)
                assert not fields._build_payload_for_update()
            await pilot.press('enter', 'end' if target else 'home', 'enter')
            await wait_until(lambda: fields.has_pending_changes, timeout=3)
            assert selector.selection == account_id
            await pilot.press('ctrl+s')
            await app.workers.wait_for_complete()
            assert save.call_count == 1
            # Recheck before writing and after the reload. Permission may
            # depend on whether the caller is still the current assignee.
            assert permissions.call_count == (3 if separate_assignment else 0)
            assert json.loads(save.calls[0].request.content) == expected
            assert selector.original_value == selector.selection == account_id
            assert not fields.has_pending_changes
            await wait_until(
                lambda: results.get_work_item_by_key('ENG-3') is not initial, timeout=3
            )
            saved = results.get_work_item_by_key('ENG-3')
            assert saved and (saved.assignee.account_id if saved.assignee else None) == account_id


async def test_assignee_edit_preserves_unlisted_and_empty_required_fields(
    mock_configuration, mock_user_info, mock_search_results_project_fixture_args
):
    fixtures = mock_search_results_project_fixture_args
    mock_configuration.enable_updating_additional_fields = True
    issue = get_issue_by_key(fixtures['mock_jira_search_with_results']['issues'], 'ENG-3')
    unlisted = load_fixture('jira_assignee_edit_fields.json')
    issue['fields'].update(unlisted['fields'])
    for name, metadata in unlisted['editmeta']['fields'].items():
        issue['editmeta']['fields'].setdefault(name, {}).update(metadata)
    refreshed = deepcopy(issue)
    refreshed['fields']['customfield_17417'] = None
    refreshed['editmeta']['fields']['priority']['operations'] = []

    async with respx.mock:
        mock_search_results_eng_3_issue_versions(fixtures, issue, refreshed)
        async with _assignee_editor(mock_configuration, mock_user_info) as (_, _, fields):
            region = fields.query_one('#customfield_17417', Select)
            assert region.selection == '124'
            assert fields.priority_selector.selection == issue['fields']['priority']['id']
            assert not fields._build_payload_for_update()
            await fields._refresh_work_item_fields()
            assert region.selection is None
            assert fields.priority_selector.disabled
            fields.assignee_selector.value = ''
            await wait_until(lambda: fields.has_pending_changes, timeout=3)
            assert fields._build_payload_for_update() == {'assignee_account_id': None}


@pytest.mark.parametrize('reload_result', ['empty', 'wrong_item', 'unchanged', 'new_edit'])
async def test_assignment_reload_checks_the_saved_item_and_keeps_new_edits(
    mock_configuration,
    mock_user_info,
    mock_jira_api_with_search_results,
    monkeypatch,
    reload_result,
):
    async with _assignee_editor(mock_configuration, mock_user_info) as (app, _, fields):
        selector = fields.assignee_selector
        original = selector.selection
        updated = _create_eng3_work_item()
        if reload_result == 'wrong_item':
            updated.key = 'ENG-4'

        async def reload_item(*, work_item_id_or_key):
            assert work_item_id_or_key == 'ENG-3'
            if reload_result == 'new_edit':
                updated.assignee = None
                selector.value = original
            return APIControllerResponse(
                result=JiraWorkItemSearchResponse(
                    work_items=[] if reload_result == 'empty' else [updated]
                )
            )

        save = AsyncMock(return_value=APIControllerResponse())
        notify = Mock()
        monkeypatch.setattr(app.api, 'update_work_item', save)
        monkeypatch.setattr(app.api, 'get_work_item', reload_item)
        monkeypatch.setattr(fields, 'notify', notify)
        selector.value = ''
        await wait_until(lambda: fields.has_pending_changes, timeout=3)
        fields.action_save_work_item()
        await app.workers.wait_for_complete()
        save.assert_awaited_once()
        assert fields.work_item and fields.work_item.key == 'ENG-3'
        if reload_result == 'new_edit':
            await wait_until(lambda: fields.has_pending_changes, timeout=3)
            assert selector.original_value is None
            assert fields._build_payload_for_update() == {'assignee_account_id': original}
        else:
            notify.assert_called_once()
            assert notify.call_args.kwargs['severity'] == 'warning'


async def test_failed_separate_assignment_keeps_only_unsaved_change(
    mock_configuration, mock_user_info, mock_jira_api_with_saved_work_item_field_update, monkeypatch
):
    rejected = AsyncMock(return_value=APIControllerResponse(success=False, error='Denied'))
    async with _assignee_editor(mock_configuration, mock_user_info) as (app, _, fields):
        assert fields.work_item and fields.work_item.edit_meta
        del fields.work_item.edit_meta['fields']['assignee']
        monkeypatch.setattr(app.api, 'assign_work_item', rejected)
        fields.priority_selector.value = '2'
        fields.assignee_selector.value = ''
        await wait_until(lambda: fields.has_pending_changes, timeout=3)
        fields.action_save_work_item()
        await app.workers.wait_for_complete()
        rejected.assert_awaited_once_with('ENG-3', None)
        await wait_until(lambda: fields.has_pending_changes, timeout=3)
        assert fields.priority_selector.original_value == '2'
        assert fields._build_payload_for_update() == {'assignee_account_id': None}


async def modify_due_date_field(pilot):
    await open_work_item_and_view_fields(pilot)

    fields_widget = pilot.app.screen.query_one(WorkItemFields)

    content = fields_widget.content_container
    content.focus()
    await pilot.pause()

    await pilot.press('pagedown')
    await pilot.pause()

    due_date_field = fields_widget.work_item_due_date_field
    due_date_field.focus()
    await pilot.pause()

    await pilot.press('ctrl+a')
    await pilot.pause()
    due_date_field.value = '2026-12-31'
    await pilot.pause()


async def save_priority_field_and_verify_applied(pilot):
    fields_widget, priority_selector, status_selector = await priority_edit_context(pilot)
    priority_selector.value = '2'
    await pilot.pause()

    await wait_until(lambda: fields_widget.has_pending_changes, timeout=3.0)
    fields_widget.action_save_work_item()

    await wait_until(lambda: not fields_widget._save_in_progress, timeout=3.0)
    await pilot.app.workers.wait_for_complete()
    await wait_until(
        lambda: priority_selector.original_value == '2' and priority_selector.value == '2',
        timeout=3.0,
    )
    await pilot.pause()

    status_selector.focus()
    await pilot.pause()


async def discard_priority_field_change_and_verify_restored(
    pilot, *, assert_local_only: bool = False
):
    await open_work_item_and_view_fields(pilot)

    fields_widget = pilot.app.screen.query_one(WorkItemFields)
    priority_selector = fields_widget.priority_selector

    await wait_until(
        lambda: bool(priority_selector.value) and priority_selector.selection is not None,
        timeout=3.0,
    )
    await pilot.pause()

    original_value = priority_selector.original_value
    replacement_value = next(
        value
        for _label, value in priority_selector._options
        if value not in {original_value, Select.NULL}
    )

    priority_selector.value = replacement_value
    await wait_until(lambda: fields_widget.has_pending_changes, timeout=3.0)
    await wait_until(
        lambda: (
            fields_widget.discard_changes_button.display
            and fields_widget.pending_changes_button.display
        ),
        timeout=3.0,
    )

    if assert_local_only:

        async def fail_status_refresh(*_args, **_kwargs):
            raise AssertionError('Discard should not refresh applicable statuses')

        async def fail_assignable_users_refresh(*_args, **_kwargs):
            raise AssertionError('Discard should not refresh assignable users')

        fields_widget._retrieve_applicable_status_codes = fail_status_refresh
        fields_widget._retrieve_users_assignable_to_work_item = fail_assignable_users_refresh

    await pilot.press('ctrl+z')

    await pilot.app.workers.wait_for_complete()
    await wait_until(
        lambda: (
            not fields_widget.has_pending_changes
            and priority_selector.original_value == original_value
            and priority_selector.value == original_value
        ),
        timeout=3.0,
    )


class TestWorkItemTeamFields:
    @with_snapshot_assertion(
        open_work_item_and_view_team_field,
        terminal_size=(120, 60),
        configure_configuration=enable_additional_fields,
    )
    def test_team_field_initial_state(self):
        pass

    @with_snapshot_assertion(
        open_team_dropdown,
        terminal_size=(120, 60),
        configure_configuration=enable_additional_fields,
    )
    def test_team_field_dropdown(self):
        pass

    @with_snapshot_assertion(
        modify_team_field,
        terminal_size=(120, 60),
        configure_configuration=enable_additional_fields,
    )
    def test_team_field_pending_change(self):
        pass

    @with_snapshot_assertion(
        clear_team_field,
        terminal_size=(120, 60),
        configure_configuration=enable_additional_fields,
    )
    def test_team_field_cleared(self):
        pass


class TestWorkItemFields:
    @with_snapshot_assertion(open_work_item_and_view_fields, terminal_size=(120, 60))
    def test_work_item_fields_initial_state(self):
        pass

    @with_snapshot_assertion(open_flagged_work_item_and_view_fields, terminal_size=(120, 60))
    def test_work_item_is_flagged(self):
        pass

    @with_snapshot_assertion_fixture(
        unflag_work_item_and_view_fields,
        fixture_name='mock_jira_api_with_unflagged_work_item_update',
        terminal_size=(120, 60),
    )
    def test_work_item_is_unflagged(self):
        pass

    @with_snapshot_assertion_fixture(
        add_work_item_watcher_and_view_fields,
        fixture_name='mock_jira_api_with_added_work_item_watcher',
        terminal_size=(120, 60),
    )
    def test_work_item_adds_watcher(self):
        pass

    @with_snapshot_assertion(modify_priority_field, terminal_size=(120, 50))
    def test_work_item_fields_with_pending_priority_change(self):
        pass

    @with_snapshot_assertion(modify_assignee_field, terminal_size=(120, 50))
    def test_work_item_fields_with_pending_assignee_change(self):
        pass

    @with_snapshot_assertion(modify_due_date_field, terminal_size=(120, 50))
    def test_work_item_fields_with_pending_due_date_change(self):
        pass

    @with_snapshot_assertion_fixture(
        save_priority_field_and_verify_applied,
        fixture_name='mock_jira_api_with_saved_work_item_field_update',
        terminal_size=(120, 50),
    )
    def test_work_item_fields_with_saved_priority_change_applied(self):
        pass

    @pytest.mark.asyncio
    async def test_work_item_fields_discard_pending_priority_change(
        self,
        mock_configuration,
        mock_jira_api_with_search_results,
        mock_user_info,
    ):
        app = JiraApp(settings=mock_configuration, user_info=mock_user_info)

        async with app.run_test() as pilot:
            await discard_priority_field_change_and_verify_restored(
                pilot,
                assert_local_only=True,
            )


async def test_status_options_reset_transition_and_track_new_status():
    from textual.app import App

    from gojeera.widgets.selection.work_item_status_selection_input import (
        WorkItemStatusSelectionInput,
    )

    async with App().run_test() as pilot:
        selector = WorkItemStatusSelectionInput('1', 'Open', [('Start', '11', '2')])
        await pilot.app.screen.mount(selector)
        selector.value = '11'
        assert selector.selected_status_id == '2'

        selector.set_status_options('2', 'In progress', [('Close', '11', '3')])
        assert selector.original_value == '2'
        assert selector.prompt == 'In progress'
        assert selector.selected_status_id is None
        selector.value = '11'
        assert selector.selected_status_id == '3'
