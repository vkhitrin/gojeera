import json

import httpx
import pytest
import respx

from gojeera.internal.jira.api import JiraAPI
from gojeera.internal.models.exceptions import ServiceInvalidRequestException
from gojeera.utils.jira.graphql import (
    GRAPHQL_PROJECT_REPOSITORIES_OAUTH_ERROR,
    GRAPHQL_QUERIES,
    load_graphql_document,
)
from tests.support.jira_api_test_utils import (
    api_configuration,
    basic_auth_context,
    oauth2_auth_context,
)


def test_graphql_queries_are_exported_from_resource_files():
    assert load_graphql_document('project_by_key.graphql').startswith('query GojeeraProjectByKey')
    assert set(GRAPHQL_QUERIES) == {
        'project_by_key',
        'project_repositories',
        'project_space_pull_requests',
        'work_item_pull_requests',
    }
    assert all(
        placeholder not in query
        for query in GRAPHQL_QUERIES.values()
        for placeholder in (
            '__BRANCH_PAIR_FIELDS__',
            '__EXTERNAL_PULL_REQUEST_FIELDS__',
            '__PAGE_INFO_FIELDS__',
            '__PROVIDER_FIELDS__',
            '__PULL_REQUEST_DETAILS__',
        )
    )


@pytest.mark.asyncio
@respx.mock
async def test_get_atlassian_teams_uses_fixture_graphql_responses(mock_jira_graphql_teams):
    route = mock_jira_graphql_teams(site='https://example.atlassian.net')
    api = JiraAPI(auth=basic_auth_context(), configuration=api_configuration())
    try:
        teams = await api.get_atlassian_teams()
    finally:
        await api.close()
    assert teams == [
        {'id': '33333333-3333-4333-8333-333333333333', 'name': 'Chimera Council'},
        {'id': '22222222-2222-4222-8222-222222222222', 'name': 'Phoenix Guard'},
        {'id': '11111111-1111-4111-8111-111111111111', 'name': 'Wyvern Wing'},
    ]
    assert len(route.calls) == 2
    assert json.loads(route.calls[0].request.content)['variables'] == {
        'hosts': ['example.atlassian.net']
    }
    assert json.loads(route.calls[1].request.content)['variables'] == {
        'org': 'ari:cloud:platform::org/00000000-0000-4000-8000-000000000001',
        'site': 'cloud-123',
        'after': None,
    }


@pytest.mark.asyncio
@respx.mock
async def test_get_project_repositories_uses_graphql_project_associations(
    mock_jira_graphql_project_repositories,
    mock_jira_graphql_project_repositories_payload,
):
    route = mock_jira_graphql_project_repositories(
        site='https://plainid.atlassian.net',
        project_key='ENG',
        project_name='Engineering',
    )
    api = JiraAPI(
        auth=basic_auth_context(site='https://plainid.atlassian.net'),
        configuration=api_configuration(site='https://plainid.atlassian.net'),
    )
    published_pages = []

    def publish_page(repositories_page):
        published_pages.append(list(repositories_page))

    try:
        repositories = await api.get_project_repositories('ENG', on_page=publish_page)
    finally:
        await api.client.close_async_client()
        await api.async_http_client.close_async_client()
        await api.graphql_client.close_async_client()

    assert repositories == mock_jira_graphql_project_repositories_payload
    assert published_pages[-1] == repositories
    assert len(published_pages) == 2

    project_request = json.loads(route.calls[0].request.content)
    assert project_request['variables'] == {'cloudId': 'cloud-123', 'projectKey': 'ENG'}

    first_repo_request = route.calls[1].request
    assert first_repo_request.headers['X-Query-Context'] == ('ari:cloud:platform::site/cloud-123')
    first_repo_payload = json.loads(first_repo_request.content)
    assert first_repo_payload['variables'] == {
        'projectAri': 'ari:cloud:jira:cloud-123:project/10446',
        'first': 1000,
        'after': None,
    }

    second_repo_request = json.loads(route.calls[2].request.content)
    assert second_repo_request['variables']['after'] == 'cursor-1'


@pytest.mark.asyncio
@respx.mock
async def test_get_project_repositories_rejects_oauth2_profiles_before_graphql_request():
    route = respx.post('https://api.atlassian.com/graphql').mock(
        return_value=httpx.Response(200, json={'data': {}})
    )
    api = JiraAPI(
        auth=oauth2_auth_context(site='https://plainid.atlassian.net'),
        configuration=api_configuration(site='https://plainid.atlassian.net'),
    )

    try:
        with pytest.raises(ServiceInvalidRequestException) as exc_info:
            await api.get_project_repositories('ENG')
    finally:
        await api.client.close_async_client()
        await api.async_http_client.close_async_client()
        await api.graphql_client.close_async_client()

    assert str(exc_info.value) == GRAPHQL_PROJECT_REPOSITORIES_OAUTH_ERROR
    assert not route.called
