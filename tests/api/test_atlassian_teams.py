import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Select

from gojeera.components.screens.editing.create_work_item_screen import AddWorkItemScreen
from gojeera.components.widgets_factory_utils import DynamicFieldWrapper, build_dynamic_widgets
from gojeera.components.work_item.field_layout import WorkItemUnsupportedUpdateFieldKeys
from gojeera.components.work_item.work_item_fields import WorkItemFields
from gojeera.internal.jira.api import JiraAPI
from gojeera.internal.jira.controller import APIController, APIControllerResponse
from gojeera.internal.jira.fields import CustomFieldType
from gojeera.internal.models.exceptions import ServiceInvalidResponseException
from gojeera.internal.models.jira import WorkItemStatus
from gojeera.internal.models.work_items import JiraWorkItem
from gojeera.utils.data.fields import FieldMode
from gojeera.widgets.selection.async_selection import AsyncSelectionWidget
from tests.support.jira_api_test_utils import (
    basic_auth_context,
    controller_configuration,
    oauth2_auth_context,
)


def team_metadata(custom_type=CustomFieldType.ATLASSIAN_TEAM.value):
    return {
        'fieldId': 'customfield_10501',
        'key': 'customfield_10501',
        'name': 'Team',
        'required': False,
        'operations': ['set'],
        'schema': {'type': 'team', 'custom': custom_type},
    }


def team_page(teams, *, has_next=False, cursor=None):
    return {
        'data': {
            'team': {
                'teamSearchV2': {
                    'nodes': [
                        {'team': {'id': f'ari:cloud:identity::team/{team_id}', 'displayName': name}}
                        for name, team_id in teams
                    ],
                    'pageInfo': {'hasNextPage': has_next, 'endCursor': cursor},
                }
            }
        }
    }


SITE_CONTEXT = {'data': {'tenantContexts': [{'orgId': 'org-1', 'cloudId': 'cloud-1'}]}}


def mocked_teams_api(responses):
    api = JiraAPI.__new__(JiraAPI)
    api._auth = basic_auth_context()
    api._graphql_client = AsyncMock()
    api._graphql_client.execute = AsyncMock(side_effect=responses)
    return api


@pytest.mark.asyncio
async def test_team_search_paginates_deduplicates_and_returns_jira_ids():
    api = mocked_teams_api(
        [
            SITE_CONTEXT,
            team_page([('Wyvern Wing', 'team-1')], has_next=True, cursor='next'),
            team_page([('Wyvern Wing', 'team-1'), ('Phoenix Guard', 'team-2')]),
        ]
    )
    assert await api.get_atlassian_teams() == [
        {'id': 'team-2', 'name': 'Phoenix Guard'},
        {'id': 'team-1', 'name': 'Wyvern Wing'},
    ]
    calls = api.graphql_client.execute.await_args_list
    assert calls[0].kwargs['variables'] == {'hosts': ['example.atlassian.net']}
    assert calls[1].kwargs['variables'] == {
        'org': 'ari:cloud:platform::org/org-1',
        'site': 'cloud-1',
        'after': None,
    }
    assert calls[2].kwargs['variables']['after'] == 'next'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('responses', 'message'),
    [
        ([{'data': {'tenantContexts': []}}], 'site context'),
        ([SITE_CONTEXT, {'data': {'team': None}}], 'search results'),
        ([SITE_CONTEXT, team_page([], has_next=True)], 'missing an end cursor'),
        (
            [
                SITE_CONTEXT,
                team_page([], has_next=True, cursor='same'),
                team_page([], has_next=True, cursor='same'),
            ],
            'repeated cursor',
        ),
    ],
)
async def test_team_search_rejects_invalid_results(responses, message):
    with pytest.raises(ServiceInvalidResponseException, match=message):
        await mocked_teams_api(responses).get_atlassian_teams()


@pytest.mark.asyncio
async def test_team_search_accepts_empty_results():
    assert await mocked_teams_api([SITE_CONTEXT, team_page([])]).get_atlassian_teams() == []


@pytest.mark.asyncio
async def test_team_controller_coalesces_caches_and_retries_errors(monkeypatch):
    teams = [{'id': 'team-1', 'name': 'Wyvern Wing'}]
    client = SimpleNamespace(get_atlassian_teams=AsyncMock(return_value=teams), cache=object())
    monkeypatch.setattr('gojeera.internal.jira.session.JiraAPI', lambda **kwargs: client)
    controller = APIController(configuration=controller_configuration())
    responses = await asyncio.gather(
        controller.get_atlassian_teams(), controller.get_atlassian_teams()
    )
    assert all(response.success and response.result == teams for response in responses)
    assert (await controller.get_atlassian_teams()).result == teams
    client.get_atlassian_teams.assert_awaited_once()

    controller._atlassian_teams_cache = (0, teams)
    client.get_atlassian_teams = AsyncMock(side_effect=[RuntimeError('unavailable'), teams])
    assert not (await controller.get_atlassian_teams()).success
    assert (await controller.get_atlassian_teams()).result == teams
    assert client.get_atlassian_teams.await_count == 2


@pytest.mark.asyncio
async def test_team_controller_uses_configured_api_token_fallback(monkeypatch):
    oauth_client = SimpleNamespace(get_atlassian_teams=AsyncMock(), cache=object())
    teams = [{'id': 'team-1', 'name': 'Wyvern Wing'}]
    fallback = SimpleNamespace(get_atlassian_teams=AsyncMock(return_value=teams), close=AsyncMock())
    monkeypatch.setattr('gojeera.internal.jira.session.JiraAPI', lambda **kwargs: oauth_client)
    controller = APIController(
        configuration=controller_configuration(auth_context=oauth2_auth_context())
    )
    monkeypatch.setattr(controller, '_build_api_token_fallback_client', lambda: fallback)
    response = await controller.get_atlassian_teams()
    assert response.success and response.result == teams
    oauth_client.get_atlassian_teams.assert_not_awaited()
    fallback.get_atlassian_teams.assert_awaited_once()
    fallback.close.assert_awaited_once()


class TeamTestApp(App):
    def __init__(self, wrapper, response):
        super().__init__()
        self.wrapper = wrapper
        self.api = SimpleNamespace(get_atlassian_teams=AsyncMock(return_value=response))

    def compose(self) -> ComposeResult:
        yield self.wrapper


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'custom_type', [CustomFieldType.ATLASSIAN_TEAM.value, CustomFieldType.RM_TEAM.value]
)
async def test_team_dropdown_selects_one_team_and_serializes_scalar_ids(custom_type):
    widgets = build_dynamic_widgets(
        FieldMode.UPDATE,
        [team_metadata(custom_type)],
        {'customfield_10501': {'id': 'team-1', 'name': 'Wyvern Wing'}},
        {field.value for field in WorkItemUnsupportedUpdateFieldKeys},
    )
    assert len(widgets) == 1
    wrapper = widgets[0]
    assert isinstance(wrapper, DynamicFieldWrapper)
    app = TeamTestApp(
        wrapper,
        APIControllerResponse(result=[{'id': 'team-2', 'name': 'Phoenix Guard'}]),
    )
    async with app.run_test() as pilot:
        await app.workers.wait_for_complete()
        picker = app.query_one(AsyncSelectionWidget)
        assert picker.value == 'team-1'
        assert not picker.disabled
        assert not wrapper.value_has_changed
        assert ('Wyvern Wing', 'team-1') in picker._options
        await pilot.click(AsyncSelectionWidget)
        await pilot.press('home', 'down', 'enter')
        assert picker.value == 'team-2'
        assert wrapper.get_value_for_update() == 'team-2'
        assert wrapper.value_has_changed
        picker.value = Select.NULL
        assert wrapper.get_value_for_update() is None
        assert wrapper.value_has_changed


@pytest.mark.asyncio
@pytest.mark.parametrize('required', [False, True])
async def test_team_create_picker_starts_empty_and_emits_one_id(required):
    metadata = dict(team_metadata(), required=required)
    wrapper = build_dynamic_widgets(FieldMode.CREATE, [metadata])[0]
    assert isinstance(wrapper, DynamicFieldWrapper)
    app = TeamTestApp(
        wrapper,
        APIControllerResponse(result=[{'id': 'team-2', 'name': 'Phoenix Guard'}]),
    )
    async with app.run_test():
        await app.workers.wait_for_complete()
        picker = app.query_one(AsyncSelectionWidget)
        assert picker.value is Select.NULL
        assert picker.required is required
        assert wrapper.get_value_for_create() is None
        picker.value = 'team-2'
        assert wrapper.get_value_for_create() == 'team-2'


@pytest.mark.asyncio
async def test_team_options_failure_preserves_current_team():
    wrapper = build_dynamic_widgets(
        FieldMode.UPDATE,
        [team_metadata()],
        {'customfield_10501': {'id': 'team-1', 'name': 'Wyvern Wing'}},
    )[0]
    assert isinstance(wrapper, DynamicFieldWrapper)
    app = TeamTestApp(wrapper, APIControllerResponse(success=False, error='Unavailable'))
    async with app.run_test():
        await app.workers.wait_for_complete()
        assert app.query_one(AsyncSelectionWidget).value == 'team-1'
        assert not wrapper.value_has_changed


@pytest.mark.asyncio
async def test_team_field_refresh_save_and_discard(jira_app, monkeypatch):
    jira_app.config.enable_updating_additional_fields = True
    monkeypatch.setattr(
        jira_app.api,
        'get_atlassian_teams',
        AsyncMock(
            return_value=APIControllerResponse(result=[{'id': 'team-2', 'name': 'Phoenix Guard'}])
        ),
    )
    work_item = JiraWorkItem(
        id='1',
        key='ENG-1',
        summary='Team assignment',
        status=WorkItemStatus(id='1', name='Open'),
        edit_meta={'fields': {'customfield_10501': team_metadata()}},
        custom_fields={'customfield_10501': {'id': 'team-1', 'name': 'Wyvern Wing'}},
    )
    async with jira_app.run_test(size=(120, 40)) as pilot:
        await jira_app._ensure_work_item_details_mounted()
        fields = jira_app.fields_panel
        monkeypatch.setattr(WorkItemFields, 'work_item', property(lambda self: work_item))
        await fields._add_dynamic_fields_widgets(work_item, {'customfield_10501': True})
        await pilot.pause()
        picker = fields.query_one(AsyncSelectionWidget)
        await picker.workers.wait_for_complete()
        picker.value = 'team-2'
        assert fields._build_payload_for_update()['customfield_10501'] == 'team-2'
        await fields._discard_pending_changes_locally()
        assert picker.value == 'team-1'

        # Reusing the form must retain the fetched options and selected team.
        await fields._add_dynamic_fields_widgets(work_item, {'customfield_10501': True})
        assert fields.query_one(AsyncSelectionWidget) is picker
        assert ('Phoenix Guard', 'team-2') in picker._options
        assert picker.value == 'team-1'
        assert not picker.value_has_changed

        # The refreshed current team can be missing from the team search results.
        work_item.custom_fields = {'customfield_10501': {'id': 'team-3', 'name': 'Chimera Council'}}
        await fields._add_dynamic_fields_widgets(work_item, {'customfield_10501': True})
        assert picker.value == 'team-3'
        assert not picker.value_has_changed
        picker.value = Select.NULL
        assert fields._build_payload_for_update()['customfield_10501'] is None


def test_team_create_payload_stays_scalar_even_with_allowed_values():
    metadata = dict(team_metadata(), allowedValues=[{'id': 'team-1', 'name': 'Wyvern Wing'}])
    # Exercise the final payload formatting as well as the widget serialization.
    screen = AddWorkItemScreen()
    assert screen._format_field_value('customfield_10501', 'team-1', metadata) == 'team-1'
