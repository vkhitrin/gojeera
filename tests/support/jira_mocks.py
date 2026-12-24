from collections.abc import Callable
import copy
import json
from pathlib import Path
import re
from typing import Any

from httpx import Response
import respx

from gojeera.internal.models.jira import (
    JiraProject,
    JiraProjectFeature,
)

FLAGGED_WORK_ITEM_KEYS = {'ENG-5'}


def load_fixture(filename: str):
    fixture_path = Path(__file__).parents[1] / 'fixtures' / filename
    with fixture_path.open(encoding='utf-8') as f:
        return json.load(f)


def load_issue_fixtures(directory: str):
    fixtures_dir = Path(__file__).parents[1] / 'fixtures' / directory
    issues = []
    project_order = {'ENG': 0, 'SUP': 1}

    def sort_key(fixture_path: Path) -> tuple[int, int]:
        project_key, issue_number = fixture_path.stem.split('-', 1)
        return (project_order.get(project_key, 99), -int(issue_number))

    for fixture_path in sorted(fixtures_dir.glob('*.json'), key=sort_key):
        with fixture_path.open() as f:
            issues.append(json.load(f))
    return {'issues': issues}


def mock_jql_validation():
    payload = load_fixture('jira_jql_validation_valid.json')
    respx.post('https://example.atlassian.acme.net/rest/api/3/jql/parse').mock(
        return_value=Response(200, json=payload)
    )


def mock_server_info(mock_jira_server_info):
    respx.get('https://example.atlassian.acme.net/rest/api/3/serverInfo').mock(
        return_value=Response(200, json=mock_jira_server_info)
    )


def mock_myself(mock_jira_myself):
    respx.get('https://example.atlassian.acme.net/rest/api/3/myself').mock(
        return_value=Response(200, json=mock_jira_myself)
    )


def mock_add_comment_permissions_allowed():
    respx.get(path='/rest/api/3/mypermissions').mock(
        return_value=Response(
            200,
            json={
                'permissions': {
                    'BROWSE_PROJECTS': {'havePermission': True},
                    'ADD_COMMENTS': {'havePermission': True},
                }
            },
        )
    )


def mock_search_empty(mock_jira_search_empty):
    respx.post('https://example.atlassian.acme.net/rest/api/3/search/jql').mock(
        return_value=Response(200, json=mock_jira_search_empty)
    )


def mock_search_empty_results():
    payload = load_fixture('jira_search_empty.json')
    respx.post('https://example.atlassian.acme.net/rest/api/3/search/jql').mock(
        return_value=Response(200, json=payload)
    )


def mock_jql_search(search_handler: Callable) -> None:
    respx.post('https://example.atlassian.acme.net/rest/api/3/search/jql').mock(
        side_effect=search_handler
    )


def get_search_results_payload(mock_payload: dict) -> dict:
    return mock_payload.get('_search_page', mock_payload)


def is_flagged_state_search_jql(jql: str) -> bool:
    return '"flagged[checkboxes]" = impediment' in jql.casefold()


def request_jql(request) -> str:
    body = json.loads(request.content)
    return str(body.get('jql', ''))


def flagged_state_search_response_or_none(jql: str, issues: list[dict]) -> Response | None:
    if not is_flagged_state_search_jql(jql):
        return None

    match = re.search(r'key\s*=\s*"?(?P<key>[A-Z][A-Z0-9]+-\d+)"?', jql, re.IGNORECASE)
    if match and match.group('key').upper() in FLAGGED_WORK_ITEM_KEYS:
        issue = next(
            (
                candidate
                for candidate in issues
                if str(candidate.get('key', '')).upper() == match.group('key').upper()
            ),
            {'key': match.group('key').upper()},
        )
        return Response(200, json=build_search_results_page([issue]))

    return empty_search_results_response()


def request_jql_with_flagged_response(request, issues: list[dict]) -> tuple[str, Response | None]:
    jql = request_jql(request)
    return jql, flagged_state_search_response_or_none(jql, issues)


def search_response_with_flagged_state(
    request, issues: list[dict], response_for_jql: Callable[[str], Response]
) -> Response:
    jql, flagged_response = request_jql_with_flagged_response(request, issues)
    if flagged_response:
        return flagged_response
    return response_for_jql(jql)


def mock_jql_search_with_flagged_state(
    issues: list[dict], response_for_jql: Callable[[str], Response]
) -> None:
    def search_handler(request):
        return search_response_with_flagged_state(request, issues, response_for_jql)

    mock_jql_search(search_handler)


def empty_search_results_response() -> Response:
    return Response(200, json=load_fixture('jira_search_empty.json'))


def mock_search_with_results(mock_jira_search_with_results):
    def handler(request):
        return search_response_with_flagged_state(
            request,
            mock_jira_search_with_results.get('issues', []),
            lambda _jql: Response(
                200, json=get_search_results_payload(mock_jira_search_with_results)
            ),
        )

    respx.post('https://example.atlassian.acme.net/rest/api/3/search/jql').mock(side_effect=handler)


def mock_approximate_count_empty():
    payload = load_fixture('jira_approximate_count_empty.json')
    respx.post('https://example.atlassian.acme.net/rest/api/3/search/approximate-count').mock(
        return_value=Response(200, json=payload)
    )


def mock_approximate_count(count):
    respx.post('https://example.atlassian.acme.net/rest/api/3/search/approximate-count').mock(
        return_value=Response(200, json=build_count_results(count))
    )


def mock_issue_creation(issue_id: str, issue_key: str) -> None:
    respx.post('https://example.atlassian.acme.net/rest/api/3/issue').mock(
        return_value=Response(201, json=build_created_issue(issue_id, issue_key))
    )


def mock_search_results_context(
    mock_jira_server_info,
    mock_jira_myself,
    mock_jira_search_with_results: dict,
) -> None:
    mock_server_info(mock_jira_server_info)
    mock_myself(mock_jira_myself)
    mock_search_with_results(mock_jira_search_with_results)
    mock_approximate_count(len(mock_jira_search_with_results.get('issues', [])))


def mock_search_results_agile_context(
    mock_jira_server_info,
    mock_jira_myself,
    mock_jira_search_with_results: dict,
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
) -> None:
    mock_search_results_context(
        mock_jira_server_info,
        mock_jira_myself,
        mock_jira_search_with_results,
    )
    mock_agile_endpoints_for_example_project(
        mock_jira_engineering_agile_boards,
        mock_jira_engineering_agile_sprints,
    )


def mock_dynamic_approximate_count(
    *,
    default_count: int,
    count_for_jql: Callable[[str], int | None],
) -> None:
    def handler(request):
        body = json.loads(request.content)
        jql = body.get('jql', '')
        count = count_for_jql(jql)
        if count is None:
            count = default_count
        return Response(200, json=build_count_results(count))

    respx.post('https://example.atlassian.acme.net/rest/api/3/search/approximate-count').mock(
        side_effect=handler
    )


def mock_projects_search(mock_jira_projects):
    respx.get('https://example.atlassian.acme.net/rest/api/3/project/search').mock(
        return_value=Response(200, json=mock_jira_projects)
    )


def mock_issue_types(mock_jira_issue_types):
    respx.get('https://example.atlassian.acme.net/rest/api/3/issuetype').mock(
        return_value=Response(200, json=mock_jira_issue_types)
    )


def mock_statuses(mock_jira_statuses):
    respx.get('https://example.atlassian.acme.net/rest/api/3/status').mock(
        return_value=Response(200, json=mock_jira_statuses)
    )


def mock_configuration_endpoint(mock_jira_configuration):
    respx.get('https://example.atlassian.acme.net/rest/api/3/configuration').mock(
        return_value=Response(200, json=mock_jira_configuration)
    )


def mock_assignable_users(mock_jira_users):
    respx.get(
        'https://example.atlassian.acme.net/rest/api/3/user/assignable/multiProjectSearch'
    ).mock(return_value=Response(200, json=mock_jira_users))


def mock_assignable_users_single_project(mock_jira_users):
    respx.get('https://example.atlassian.acme.net/rest/api/3/user/assignable/search').mock(
        return_value=Response(200, json=mock_jira_users)
    )


def mock_subtask_creation_metadata(
    mock_jira_users,
    mock_engineering_createmeta_fields,
    mock_jira_work_item_link_types,
    mock_jira_projects=None,
    mock_project_issue_types=None,
) -> None:
    if mock_jira_projects is not None and mock_project_issue_types is not None:
        mock_projects_search(mock_jira_projects)
        mock_project_endpoint('ENG', mock_jira_projects, mock_project_issue_types)

        mock_issue_types([])
        mock_statuses([])

    mock_assignable_users(mock_jira_users)
    mock_assignable_users_single_project(mock_jira_users)
    mock_engineering_project_createmeta(mock_engineering_createmeta_fields)
    mock_jql_validation()
    mock_work_item_link_types(mock_jira_work_item_link_types)


def get_project_by_key(mock_jira_projects, project_key):
    for project in mock_jira_projects.get('values', []):
        if project.get('key') == project_key:
            return project
    return mock_jira_projects['values'][0]


def cache_fixture_projects(application_cache, configuration, mock_jira_projects):
    auth = configuration.jira.build_auth_context()
    application_cache.set_profile(
        ':'.join(
            part
            for part in (auth.cloud_id, auth.account_id or auth.api_email or auth.profile_name)
            if part
        )
    )
    projects = [
        JiraProject(
            id=str(project['id']),
            key=str(project['key']),
            name=str(project['name']),
            project_type_key=project.get('projectTypeKey'),
        )
        for project in mock_jira_projects.get('values', [])
    ]
    application_cache.set_projects(projects)
    for project in projects:
        if project.project_type_key == 'software':
            application_cache.set_project_features(
                project.key,
                [
                    JiraProjectFeature(
                        project_key=project.key,
                        feature='jsw.classic.code',
                        state='ENABLED',
                        localised_name='Code',
                    )
                ],
            )
    return projects


def get_issue_types_for_project(
    project_key, mock_jira_issue_types, mock_jira_support_issue_types=None
):
    if project_key == 'SUP' and mock_jira_support_issue_types is not None:
        return mock_jira_support_issue_types
    return mock_jira_issue_types


def get_statuses_for_project(project_key, mock_jira_statuses, mock_jira_support_statuses=None):
    if project_key == 'SUP' and mock_jira_support_statuses is not None:
        return mock_jira_support_statuses
    return mock_jira_statuses


def mock_project_endpoint(
    project_key,
    mock_jira_projects,
    mock_jira_issue_types,
    mock_jira_support_issue_types=None,
):
    project = get_project_by_key(mock_jira_projects, project_key)
    issue_types = get_issue_types_for_project(
        project_key, mock_jira_issue_types, mock_jira_support_issue_types
    )
    respx.get(f'https://example.atlassian.acme.net/rest/api/3/project/{project_key}').mock(
        return_value=Response(200, json=build_project_detail(project, issue_types))
    )


def mock_project_statuses(
    project_key,
    mock_jira_statuses,
    mock_jira_issue_types,
    mock_jira_support_statuses=None,
    mock_jira_support_issue_types=None,
):
    statuses = get_statuses_for_project(project_key, mock_jira_statuses, mock_jira_support_statuses)
    issue_types = get_issue_types_for_project(
        project_key, mock_jira_issue_types, mock_jira_support_issue_types
    )
    respx.get(f'https://example.atlassian.acme.net/rest/api/3/project/{project_key}/statuses').mock(
        return_value=Response(
            200,
            json=[
                {
                    'id': issue_type['id'],
                    'name': issue_type['name'],
                    'self': issue_type['self'],
                    'subtask': issue_type['subtask'],
                    'statuses': statuses,
                }
                for issue_type in issue_types
            ],
        )
    )


def mock_fields_endpoints(mock_jira_fields, mock_jira_fields_search):
    respx.get('https://example.atlassian.acme.net/rest/api/3/field').mock(
        return_value=Response(200, json=mock_jira_fields)
    )
    respx.get('https://example.atlassian.acme.net/rest/api/3/field/search').mock(
        return_value=Response(200, json=mock_jira_fields_search)
    )


def mock_support_project_createmeta(mock_jira_support_issue_types, mock_support_createmeta_fields):
    for issue_type in mock_jira_support_issue_types:
        issue_type_id = issue_type['id']
        respx.get(
            url__regex=rf'https://example\.atlassian\.acme\.net/rest/api/3/issue/createmeta/SUP/issuetypes/{issue_type_id}.*'
        ).mock(return_value=Response(200, json=mock_support_createmeta_fields))


def mock_support_issue_transitions(mock_support_transitions_data):
    respx.get(
        url__regex=r'https://example\.atlassian\.acme\.net/rest/api/3/issue/SUP-[^/]+/transitions'
    ).mock(return_value=Response(200, json=mock_support_transitions_data))


def mock_engineering_project_createmeta(mock_engineering_createmeta_fields):
    def handler(request):
        payload = copy.deepcopy(mock_engineering_createmeta_fields)
        issue_type_id = request.url.path.rstrip('/').split('/')[-1]

        if issue_type_id == '10002':
            for field in payload.get('fields', []):
                if field.get('fieldId') == 'priority':
                    field['required'] = False
                    break

        return Response(200, json=payload)

    respx.get(
        url__regex=r'https://example\.atlassian\.acme\.net/rest/api/3/issue/createmeta/(ENG|10446)/issuetypes/[^/?]+.*'
    ).mock(side_effect=handler)


def build_project_metadata_args(
    **kwargs: Any,
) -> dict[str, Any]:
    keys = (
        'mock_jira_projects',
        'mock_project_issue_types',
        'mock_jira_issue_types',
        'mock_jira_statuses',
        'mock_jira_users',
        'mock_engineering_createmeta_fields',
    )
    return {key: kwargs[key] for key in keys}


def mock_project_metadata_bundle(metadata_args: dict[str, Any]) -> None:
    mock_projects_search(metadata_args['mock_jira_projects'])
    project_key = metadata_args['mock_jira_projects']['values'][0]['key']
    mock_project_endpoint(
        project_key,
        metadata_args['mock_jira_projects'],
        metadata_args['mock_project_issue_types'],
    )
    mock_issue_types(metadata_args['mock_jira_issue_types'])
    mock_statuses(metadata_args['mock_jira_statuses'])
    mock_assignable_users_single_project(metadata_args['mock_jira_users'])
    mock_assignable_users(metadata_args['mock_jira_users'])
    mock_engineering_project_createmeta(metadata_args['mock_engineering_createmeta_fields'])
    mock_jql_validation()


def mock_issue_detail_bundle(
    issue: dict,
    transitions_data: dict,
    *,
    issue_response: dict | None = None,
    issue_side_effect: list[Response] | None = None,
    comments_response: list[dict] | None = None,
    comments_side_effect: list[Response] | None = None,
    remote_links_response: list[dict] | None = None,
    remote_links_side_effect: list[Response] | None = None,
    worklogs_response: dict | None = None,
    worklogs_side_effect: list[Response] | None = None,
    remote_links_regex: bool = True,
) -> None:
    issue_key = issue.get('key')
    if not issue_key:
        return

    issue_url_regex = (
        rf'https://example\.atlassian\.acme\.net/rest/api/3/issue/{issue_key}(?:\?|$).*'
    )
    issue_route = respx.get(url__regex=issue_url_regex)
    if issue_side_effect is not None:
        issue_route.mock(side_effect=issue_side_effect)
    else:
        issue_route.mock(return_value=Response(200, json=issue_response or issue))

    comments = comments_response
    if comments is None:
        comments = issue.get('fields', {}).get('comment', {}).get('comments', [])

    comments_route = respx.get(
        url__regex=rf'https://example\.atlassian\.acme\.net/rest/api/3/issue/{issue_key}/comment.*'
    )
    if comments_side_effect is not None:
        comments_route.mock(side_effect=comments_side_effect)
    else:
        comments_route.mock(
            return_value=Response(200, json=build_comments_page(issue_key, comments))
        )

    remote_links = remote_links_response
    if remote_links is None:
        remote_links = issue.get('fields', {}).get('remotelink', [])

    remote_link_route = respx.get(
        f'https://example.atlassian.acme.net/rest/api/3/issue/{issue_key}/remotelink'
    )
    if remote_links_side_effect is not None:
        remote_link_route.mock(side_effect=remote_links_side_effect)
    else:
        remote_link_route.mock(return_value=Response(200, json=remote_links))

    if remote_links_regex and remote_links_side_effect is None:
        respx.get(
            url__regex=rf'https://example\.atlassian\.acme\.net/rest/api/3/issue/{issue_key}/remotelink.*'
        ).mock(return_value=Response(200, json=remote_links))

    worklogs = worklogs_response
    if worklogs is None:
        worklogs = build_worklogs_page(
            issue.get('fields', {}).get('worklog', {}).get('worklogs', [])
        )

    worklog_route = respx.get(
        f'https://example.atlassian.acme.net/rest/api/3/issue/{issue_key}/worklog'
    )
    if worklogs_side_effect is not None:
        worklog_route.mock(side_effect=worklogs_side_effect)
    else:
        worklog_route.mock(return_value=Response(200, json=worklogs))

    respx.get(f'https://example.atlassian.acme.net/rest/api/3/issue/{issue_key}/transitions').mock(
        return_value=Response(200, json=transitions_data)
    )


def mock_search_results_issue_details(
    mock_jira_search_with_results: dict,
    transitions_data: dict,
    *,
    overrides: dict[str, dict[str, Any]] | None = None,
) -> None:
    issue_overrides = overrides or {}
    for issue in mock_jira_search_with_results.get('issues', []):
        override = issue_overrides.get(issue.get('key', ''), {})
        mock_issue_detail_bundle(issue, transitions_data, **override)


def mock_search_results_base(
    mock_jira_server_info,
    mock_jira_search_with_results: dict,
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
    *,
    mock_jira_myself=None,
    mock_jira_fields=None,
    mock_jira_fields_search=None,
) -> None:
    mock_server_info(mock_jira_server_info)
    if mock_jira_myself is not None:
        mock_myself(mock_jira_myself)
    mock_search_with_results(mock_jira_search_with_results)
    mock_approximate_count(len(mock_jira_search_with_results.get('issues', [])))
    if mock_jira_fields is not None and mock_jira_fields_search is not None:
        mock_fields_endpoints(mock_jira_fields, mock_jira_fields_search)
    mock_agile_endpoints_for_example_project(
        mock_jira_engineering_agile_boards, mock_jira_engineering_agile_sprints
    )


def mock_work_item_link_types(mock_jira_work_item_link_types) -> None:
    respx.get('https://example.atlassian.acme.net/rest/api/3/issueLinkType').mock(
        return_value=Response(200, json=mock_jira_work_item_link_types)
    )


def graphql_project_by_key_response(
    project_key: str = 'ENG',
    *,
    project_id: str = '10446',
    cloud_id: str = 'cloud-123',
    project_name: str = 'Engineering',
) -> dict:
    return {
        'data': {
            'jira_projectByIdOrKey': {
                'id': f'ari:cloud:jira:{cloud_id}:project/{project_id}',
                'key': project_key,
                'projectId': project_id,
                'name': project_name,
            }
        }
    }


def graphql_project_repositories_page(
    *,
    edges: list[dict],
    has_next_page: bool = False,
    end_cursor: str | None = None,
) -> dict:
    return {
        'data': {
            'graphStore': {
                'projectAssociatedRepo': {
                    'edges': edges,
                    'pageInfo': {
                        'hasNextPage': has_next_page,
                        'endCursor': end_cursor,
                    },
                }
            }
        }
    }


def graphql_external_repository_edge(
    *,
    edge_id: str = 'association-1',
    repository_id: str = 'repo-1',
    name: str = 'platform-api',
    display_name: str = 'Platform API',
    url: str = 'https://gitlab.example/platform-api',
    external_id: str = '1001',
    third_party_id: str = 'third-party-1',
    provider_id: str = 'gitlab',
    provider_name: str = 'GitLab',
) -> dict:
    return {
        'id': edge_id,
        'node': {
            '__typename': 'ExternalRepository',
            'id': repository_id,
            'name': name,
            'displayName': display_name,
            'externalUrl': url,
            'repositoryId': external_id,
            'thirdPartyId': third_party_id,
            'provider': {
                'providerId': provider_id,
                'name': provider_name,
            },
        },
    }


def graphql_devops_repository_edge(
    *,
    edge_id: str = 'association-2',
    repository_id: str = 'repo-2',
    provider_id: str = 'bitbucket',
    name: str = 'platform-ui',
    url: str = 'https://bitbucket.example/platform-ui',
    external_id: str = '2002',
) -> dict:
    return {
        'id': edge_id,
        'node': {
            '__typename': 'DevOpsRepository',
            'id': repository_id,
            'providerId': provider_id,
            'name': name,
            'devOpsUrl': url,
            'externalId': external_id,
        },
    }


def default_graphql_project_repository_pages() -> list[dict]:
    return [
        graphql_project_repositories_page(
            edges=[graphql_external_repository_edge()],
            has_next_page=True,
            end_cursor='cursor-1',
        ),
        graphql_project_repositories_page(edges=[graphql_devops_repository_edge()]),
    ]


def mock_graphql_project_repositories(
    *,
    site: str = 'https://example.atlassian.acme.net',
    project_key: str = 'ENG',
    project_id: str = '10446',
    project_name: str = 'Engineering',
    cloud_id: str = 'cloud-123',
    pages: list[dict] | None = None,
):
    repository_pages = pages or default_graphql_project_repository_pages()

    def handler(request):
        payload = json.loads(request.content)
        if (team_response := graphql_team_response(payload)) is not None:
            return team_response
        variables = payload.get('variables', {})
        if 'projectKey' in variables:
            return Response(
                200,
                json=graphql_project_by_key_response(
                    project_key,
                    project_id=project_id,
                    cloud_id=cloud_id,
                    project_name=project_name,
                ),
            )

        after = variables.get('after')
        page_index = 0 if after is None else 1
        return Response(200, json=repository_pages[page_index])

    return respx.post(f'{site}/gateway/api/graphql').mock(side_effect=handler)


def graphql_team_response(payload: dict) -> Response | None:
    query = payload.get('query', '')
    if 'GojeeraTeamSiteContext' in query:
        return Response(200, json=load_fixture('jira_graphql_team_site_context.json'))
    if 'GojeeraTeams' in query:
        return Response(200, json=load_fixture('jira_graphql_teams.json'))
    return None


def mock_graphql_teams(*, site: str = 'https://example.atlassian.acme.net'):
    def handler(request):
        payload = json.loads(request.content)
        response = graphql_team_response(payload)
        if response is None:
            raise AssertionError(f'Unexpected GraphQL query: {payload.get("query")}')
        return response

    return respx.post(f'{site}/gateway/api/graphql').mock(side_effect=handler)


def mock_project_issue_types_metadata(metadata_args: dict[str, Any]) -> None:
    mock_project_metadata_bundle(metadata_args)


def mock_project_endpoint_and_statuses(
    project_key: str,
    mock_jira_projects,
    mock_jira_issue_types,
    mock_jira_statuses,
    mock_jira_support_issue_types=None,
    mock_jira_support_statuses=None,
) -> None:
    mock_project_endpoint(
        project_key,
        mock_jira_projects,
        mock_jira_issue_types,
        mock_jira_support_issue_types,
    )
    mock_project_statuses(
        project_key,
        mock_jira_statuses,
        mock_jira_issue_types,
        mock_jira_support_statuses,
        mock_jira_support_issue_types,
    )


def build_standard_transitions(
    *, todo_description: str = 'Work waiting to be started'
) -> dict[str, Any]:
    return build_transitions_payload(
        [
            {
                'id': '11',
                'name': 'To Do',
                'to': {
                    'id': '10000',
                    'name': 'To Do',
                    'description': todo_description,
                    'statusCategory': {'key': 'new', 'colorName': 'blue-gray'},
                },
            },
            {
                'id': '21',
                'name': 'In Progress',
                'to': {
                    'id': '10001',
                    'name': 'In Progress',
                    'description': 'Work is being actively worked on',
                    'statusCategory': {
                        'key': 'indeterminate',
                        'colorName': 'yellow',
                    },
                },
            },
            {
                'id': '31',
                'name': 'Done',
                'to': {
                    'id': '10002',
                    'name': 'Done',
                    'description': 'Work has been completed',
                    'statusCategory': {'key': 'done', 'colorName': 'green'},
                },
            },
        ]
    )


def mock_eng_creation_project_setup(
    mock_jira_projects,
    mock_project_issue_types,
    mock_jira_users,
    mock_engineering_createmeta_fields,
    mock_jira_work_item_link_types,
) -> None:
    mock_eng_project_search_setup(
        mock_jira_projects,
        mock_project_issue_types,
        mock_jira_users,
        mock_jira_work_item_link_types,
    )
    mock_engineering_project_createmeta(mock_engineering_createmeta_fields)


def mock_eng_create_work_item_setup(
    mock_jira_server_info,
    mock_jira_myself,
    mock_jira_projects,
    mock_jira_issue_types,
    mock_jira_statuses,
    mock_jira_users,
    mock_engineering_createmeta_fields,
    *,
    mock_jira_engineering_agile_boards: dict | None = None,
    mock_jira_engineering_agile_sprints: dict | None = None,
) -> None:
    mock_server_info(mock_jira_server_info)
    mock_myself(mock_jira_myself)
    mock_projects_search(mock_jira_projects)
    mock_project_endpoint('ENG', mock_jira_projects, mock_jira_issue_types)

    # Mock users assignable to project (correct endpoint)
    respx.get(
        'https://example.atlassian.acme.net/rest/api/3/user/assignable/multiProjectSearch'
    ).mock(return_value=Response(200, json=mock_jira_users))

    if (
        mock_jira_engineering_agile_boards is not None
        and mock_jira_engineering_agile_sprints is not None
    ):
        mock_agile_boards(mock_jira_engineering_agile_boards, project_key='ENG')
        mock_agile_sprints(mock_jira_engineering_agile_sprints, board_id=1)
        mock_agile_sprints(mock_jira_engineering_agile_sprints, board_id=2)

    mock_engineering_project_createmeta(mock_engineering_createmeta_fields)

    respx.get('https://example.atlassian.acme.net/rest/api/3/status').mock(
        return_value=Response(200, json=mock_jira_statuses)
    )
    respx.get('https://example.atlassian.acme.net/rest/api/3/issuetype').mock(
        return_value=Response(200, json=mock_jira_issue_types)
    )

    mock_jql_validation()
    mock_search_empty_results()


def mock_eng_filtered_project_setup(
    mock_jira_projects,
    mock_jira_issue_types,
    mock_jira_users,
    mock_engineering_createmeta_fields,
    mock_jira_work_item_link_types,
    *,
    issue_type_ids: set[str],
) -> None:
    mock_projects_search(mock_jira_projects)
    project_key = mock_jira_projects['values'][0]['key']
    respx.get(f'https://example.atlassian.acme.net/rest/api/3/project/{project_key}').mock(
        return_value=Response(
            200,
            json=build_project_detail(
                mock_jira_projects['values'][0],
                [
                    issue_type
                    for issue_type in mock_jira_issue_types
                    if issue_type['id'] in issue_type_ids
                ],
            ),
        )
    )
    mock_issue_types([])
    mock_statuses([])
    mock_assignable_users_single_project(mock_jira_users)
    mock_assignable_users(mock_jira_users)
    mock_engineering_project_createmeta(mock_engineering_createmeta_fields)
    mock_jql_validation()
    mock_work_item_link_types(mock_jira_work_item_link_types)


def mock_search_results_project_fixture(
    fixture_args: dict[str, Any],
    *,
    eng_3_override: dict[str, Any],
) -> None:
    mock_search_results_base(**fixture_args['mock_search_results_base_with_fields_args'])
    mock_search_results_issue_details(
        fixture_args['mock_jira_search_with_results'],
        fixture_args['mock_transitions_data'],
        overrides={'ENG-3': eng_3_override},
    )
    mock_project_issue_types_metadata(
        build_project_metadata_args(
            mock_jira_projects=fixture_args['mock_jira_projects'],
            mock_project_issue_types=fixture_args['mock_project_issue_types'],
            mock_jira_issue_types=fixture_args['mock_jira_issue_types'],
            mock_jira_statuses=fixture_args['mock_jira_statuses'],
            mock_jira_users=fixture_args['mock_jira_users'],
            mock_engineering_createmeta_fields=fixture_args['mock_engineering_createmeta_fields'],
        )
    )
    mock_work_item_link_types(fixture_args['mock_jira_work_item_link_types'])


def mock_search_results_eng_3_issue_versions(
    mock_search_results_project_fixture_args: dict[str, Any],
    initial_issue: dict[str, Any],
    updated_issue: dict[str, Any],
) -> None:
    mock_search_results_project_fixture(
        mock_search_results_project_fixture_args,
        eng_3_override={
            'issue_side_effect': [
                Response(200, json=initial_issue),
                Response(200, json=updated_issue),
            ]
        },
    )


def build_eng_project_setup_args(
    *,
    mock_jira_projects,
    issue_types_key: str,
    issue_types_value,
    mock_jira_users,
    mock_engineering_createmeta_fields,
    mock_jira_work_item_link_types,
) -> dict[str, Any]:
    return {
        'mock_jira_projects': mock_jira_projects,
        issue_types_key: issue_types_value,
        'mock_jira_users': mock_jira_users,
        'mock_engineering_createmeta_fields': mock_engineering_createmeta_fields,
        'mock_jira_work_item_link_types': mock_jira_work_item_link_types,
    }


def build_search_results_page(issues: list[dict], next_page_token: str | None = None) -> dict:
    return {
        'issues': issues,
        'nextPageToken': next_page_token,
        'isLast': next_page_token is None,
    }


def build_count_results(count: int) -> dict:
    return {'count': count}


def build_comments_page(work_item_key: str, comments: list[dict]) -> dict:
    return {
        'comments': comments,
        'self': f'https://example.atlassian.acme.net/rest/api/3/issue/{work_item_key}/comment',
        'maxResults': len(comments),
        'total': len(comments),
        'startAt': 0,
    }


def build_worklogs_page(worklogs: list[dict]) -> dict:
    return {
        'maxResults': len(worklogs),
        'startAt': 0,
        'total': len(worklogs),
        'worklogs': worklogs,
    }


def build_transitions_payload(transitions: list[dict]) -> dict:
    return {
        'expand': 'transitions',
        'transitions': transitions,
    }


def build_created_issue(issue_id: str, issue_key: str) -> dict:
    return {
        'id': issue_id,
        'key': issue_key,
        'self': f'https://example.atlassian.acme.net/rest/api/3/issue/{issue_id}',
    }


def build_remote_issue_link_identifies(work_item_key: str, link_id: str) -> dict:
    return {
        'id': link_id,
        'self': f'https://example.atlassian.acme.net/rest/api/3/issue/{work_item_key}/remotelink/{link_id}',
    }


def build_project_detail(project: dict, issue_types: list[dict]) -> dict:
    return {
        **copy.deepcopy(project),
        'issueTypes': copy.deepcopy(issue_types),
    }


def get_issue_by_key(issues: list[dict], issue_key: str) -> dict:
    return copy.deepcopy(next(issue for issue in issues if issue['key'] == issue_key))


def mock_eng_project_search_setup(
    mock_jira_projects,
    mock_project_issue_types,
    mock_jira_users,
    mock_jira_work_item_link_types,
) -> None:
    mock_projects_search(mock_jira_projects)
    mock_project_endpoint('ENG', mock_jira_projects, mock_project_issue_types)
    mock_issue_types([])
    mock_statuses([])
    mock_assignable_users_single_project(mock_jira_users)
    mock_assignable_users(mock_jira_users)
    mock_jql_validation()
    mock_work_item_link_types(mock_jira_work_item_link_types)


def build_issue_response(issue: dict, field_ids: list[str] | None = None) -> dict:
    payload = {
        'id': issue['id'],
        'key': issue['key'],
        'self': issue['self'],
        'fields': copy.deepcopy(issue.get('fields', {})),
    }
    if field_ids is not None:
        payload['fields'] = {
            field_id: value
            for field_id, value in payload['fields'].items()
            if field_id in set(field_ids)
        }
    return payload


def mock_empty_transitions(work_item_key: str):
    respx.get(
        f'https://example.atlassian.acme.net/rest/api/3/issue/{work_item_key}/transitions'
    ).mock(return_value=Response(200, json=build_transitions_payload([])))


def mock_agile_boards(mock_jira_engineering_agile_boards, project_key='ENG'):
    respx.get(
        'https://example.atlassian.acme.net/rest/agile/1.0/board',
        params={'projectKeyOrId': project_key, 'startAt': 0, 'maxResults': 50},
    ).mock(return_value=Response(200, json=mock_jira_engineering_agile_boards))


def mock_agile_sprints(mock_jira_engineering_agile_sprints, board_id=1):
    respx.get(
        f'https://example.atlassian.acme.net/rest/agile/1.0/board/{board_id}/sprint',
        params={'state': 'active,future', 'startAt': 0, 'maxResults': 50},
    ).mock(return_value=Response(200, json=mock_jira_engineering_agile_sprints))


def mock_agile_endpoints_for_example_project(
    mock_jira_engineering_agile_boards,
    mock_jira_engineering_agile_sprints,
):
    mock_agile_boards(mock_jira_engineering_agile_boards, project_key='ENG')
    mock_agile_sprints(mock_jira_engineering_agile_sprints, board_id=1)
    mock_agile_sprints(mock_jira_engineering_agile_sprints, board_id=2)
    # Fallback matchers for requests with reordered or extra query params.
    respx.get(url__regex=r'https://example\.atlassian\.acme\.net/rest/agile/1\.0/board\?.*').mock(
        return_value=Response(200, json=mock_jira_engineering_agile_boards)
    )
    respx.get(
        url__regex=r'https://example\.atlassian\.acme\.net/rest/agile/1\.0/board/1/sprint\?.*'
    ).mock(return_value=Response(200, json=mock_jira_engineering_agile_sprints))
    respx.get(
        url__regex=r'https://example\.atlassian\.acme\.net/rest/agile/1\.0/board/2/sprint\?.*'
    ).mock(return_value=Response(200, json=mock_jira_engineering_agile_sprints))


def setup_common_mocks(
    mock_jira_server_info,
    mock_jira_myself,
    mock_jira_projects,
    mock_jira_issue_types,
    mock_jira_statuses,
    mock_jira_support_issue_types=None,
    mock_jira_support_statuses=None,
    mock_support_transitions_data=None,
    mock_support_createmeta_fields=None,
):
    mock_server_info(mock_jira_server_info)
    mock_myself(mock_jira_myself)
    mock_projects_search(mock_jira_projects)
    mock_issue_types(mock_jira_issue_types)
    mock_statuses(mock_jira_statuses)
    for project in mock_jira_projects.get('values', []):
        project_key = project.get('key')
        if not project_key:
            continue
        if project_key == 'SUP' and (
            mock_jira_support_issue_types is None or mock_jira_support_statuses is None
        ):
            continue
        mock_project_endpoint_and_statuses(
            project_key,
            mock_jira_projects,
            mock_jira_issue_types,
            mock_jira_statuses,
            mock_jira_support_issue_types,
            mock_jira_support_statuses,
        )
    if mock_jira_support_issue_types is not None and mock_support_createmeta_fields is not None:
        mock_support_project_createmeta(
            mock_jira_support_issue_types,
            mock_support_createmeta_fields,
        )
    if mock_support_transitions_data is not None:
        mock_support_issue_transitions(mock_support_transitions_data)
    mock_jql_validation()


def build_worklogs_fixture():
    payload = load_fixture('jira_worklog_response.json')
    worklogs = payload['worklogs']
    if len(worklogs) >= 5:
        payload['total'] = len(worklogs)
        payload['maxResults'] = max(payload.get('maxResults', 0), len(worklogs))
        return payload

    extra_entries = [
        (
            '10003',
            '2026-02-07T14:00:00.000+0000',
            '2026-02-07T17:00:00.000+0000',
            '3h',
            10800,
            'New worklog entry for testing.',
        ),
        (
            '10004',
            '2026-02-08T09:30:00.000+0000',
            '2026-02-08T10:15:00.000+0000',
            '45m',
            2700,
            'Reviewed follow-up changes and verified edge cases.',
        ),
        (
            '10005',
            '2026-02-09T11:00:00.000+0000',
            '2026-02-09T12:30:00.000+0000',
            '1h 30m',
            5400,
            'Documented the rollout steps and updated notes.',
        ),
    ]

    template = copy.deepcopy(worklogs[-1])
    for worklog_id, started, updated, time_spent, seconds, text in extra_entries:
        cloned = copy.deepcopy(template)
        cloned['id'] = worklog_id
        cloned['self'] = (
            f'https://example.atlassian.acme.net/rest/api/3/issue/94264/worklog/{worklog_id}'
        )
        cloned['started'] = started
        cloned['created'] = updated
        cloned['updated'] = updated
        cloned['timeSpent'] = time_spent
        cloned['timeSpentSeconds'] = seconds
        cloned['comment']['content'][0]['content'][0]['text'] = text
        worklogs.append(cloned)

    payload['total'] = len(worklogs)
    payload['maxResults'] = max(payload.get('maxResults', 0), len(worklogs))
    return payload
