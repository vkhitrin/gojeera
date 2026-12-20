from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
import logging
import re
from typing import TYPE_CHECKING, Any, TypeVar, cast
from urllib.parse import urlparse

import httpx

from gojeera.internal.jira.client import (
    AsyncHTTPClient,
    AsyncJiraClient,
    GraphQLClient,
    JiraClient,
)
from gojeera.internal.models.exceptions import (
    ServiceInvalidRequestException,
    ServiceInvalidResponseException,
)
from gojeera.internal.store.cache import get_cache, run_cache_io
from gojeera.utils.jira.graphql import (
    GRAPHQL_PROJECT_BY_KEY_QUERY,
    GRAPHQL_PROJECT_PULL_REQUEST_MAX_PAGES,
    GRAPHQL_PROJECT_PULL_REQUEST_PAGE_SIZE,
    GRAPHQL_PROJECT_PULL_REQUESTS_OAUTH_ERROR,
    GRAPHQL_PROJECT_REPOSITORIES_OAUTH_ERROR,
    GRAPHQL_PROJECT_REPOSITORIES_QUERY,
    GRAPHQL_PROJECT_REPOSITORY_PAGE_SIZE,
    GRAPHQL_PROJECT_SPACE_PULL_REQUESTS_QUERY,
    GRAPHQL_WORK_ITEM_PULL_REQUESTS_OAUTH_ERROR,
    GRAPHQL_WORK_ITEM_PULL_REQUESTS_QUERY,
    load_graphql_document,
)

if TYPE_CHECKING:
    from gojeera.internal.store.config import ApplicationConfiguration, JiraAuthContext

ClientT = TypeVar('ClientT', AsyncJiraClient, JiraClient, AsyncHTTPClient, GraphQLClient)
WORK_ITEM_KEY_SEARCH_PATTERN = re.compile(r'(?<![A-Z0-9])([A-Z][A-Z0-9]+-\d+)(?![A-Z0-9])')


class ProjectAPI:
    """Manage Jira connections, pagination, and project and repository requests."""

    REST_API_PATH_PREFIX = '/rest/api/3/'
    AGILE_API_PATH_PREFIX = '/rest/agile/1.0/'
    SERVICE_DESK_API_PATH_PREFIX = '/rest/servicedeskapi/'

    def __init__(
        self,
        auth: JiraAuthContext,
        configuration: ApplicationConfiguration,
        oauth2_token_refresher: Callable[[bool], str | None] | None = None,
    ):
        rest_api_path_prefix = auth.rest_api_path_prefix or self.REST_API_PATH_PREFIX
        agile_api_path_prefix = auth.agile_api_path_prefix or self.AGILE_API_PATH_PREFIX
        rest_api_base_url = f'{auth.api_base_url.rstrip("/")}{rest_api_path_prefix}'
        self._auth = auth
        self._configuration = configuration
        self._oauth2_token_refresher = oauth2_token_refresher
        self._sync_client_base_url = rest_api_base_url
        self._sync_client: JiraClient | None = None
        self._client = self._build_http_client(
            AsyncJiraClient,
            auth=auth,
            configuration=configuration,
            base_url=rest_api_base_url,
            oauth2_token_refresher=oauth2_token_refresher,
        )
        shared_async_client = self._client.client
        self._async_http_client = self._build_http_client(
            AsyncHTTPClient,
            auth=auth,
            configuration=configuration,
            base_url=rest_api_base_url,
            oauth2_token_refresher=oauth2_token_refresher,
            shared_client=shared_async_client,
        )
        self._agile_client = self._build_http_client(
            AsyncJiraClient,
            auth=auth,
            configuration=configuration,
            base_url=f'{auth.api_base_url.rstrip("/")}{agile_api_path_prefix}',
            oauth2_token_refresher=oauth2_token_refresher,
            shared_client=shared_async_client,
        )
        service_desk_api_path_prefix = rest_api_path_prefix.replace(
            self.REST_API_PATH_PREFIX,
            self.SERVICE_DESK_API_PATH_PREFIX,
        )
        self._service_desk_client = self._build_http_client(
            AsyncJiraClient,
            auth=auth,
            configuration=configuration,
            base_url=f'{auth.api_base_url.rstrip("/")}{service_desk_api_path_prefix}',
            oauth2_token_refresher=oauth2_token_refresher,
            shared_client=shared_async_client,
        )
        self._graphql_client = self._build_http_client(
            GraphQLClient,
            auth=auth,
            configuration=configuration,
            base_url=self._graphql_base_url(auth),
            oauth2_token_refresher=oauth2_token_refresher,
            shared_client=shared_async_client,
        )
        self._base_url = auth.api_base_url
        self.logger = logging.getLogger('gojeera')
        self.cache = get_cache()
        self.cache.set_profile(self._cache_profile_key())
        self._empty_fallback_board_discovery_until: dict[str, float] = {}

    def _cache_profile_key(self) -> str:
        return f'{self._auth.cloud_id}:{self._auth.account_id}'

    @staticmethod
    def _graphql_base_url(auth: JiraAuthContext) -> str:
        if auth.auth_type == 'oauth2':
            return 'https://api.atlassian.com/graphql'
        instance_base_url = auth.instance_base_url or auth.api_base_url
        return f'{instance_base_url.rstrip("/")}/gateway/api/graphql'

    @staticmethod
    def _build_http_client(
        client_type: type[ClientT],
        *,
        auth: JiraAuthContext,
        configuration: ApplicationConfiguration,
        base_url: str,
        oauth2_token_refresher: Callable[[bool], str | None] | None,
        shared_client: httpx.AsyncClient | httpx.Client | None = None,
    ) -> ClientT:
        return client_type(
            base_url=base_url,
            instance_base_url=auth.instance_base_url,
            api_email=auth.api_email,
            api_token=auth.api_token.strip() if auth.api_token is not None else None,
            configuration=configuration,
            bearer_token=auth.bearer_token,
            token_refresh_callback=oauth2_token_refresher,
            shared_client=shared_client,
        )

    async def close(self) -> None:
        await asyncio.gather(
            self.client.close_async_client(),
            self.async_http_client.close_async_client(),
            self.agile_client.close_async_client(),
            self.service_desk_client.close_async_client(),
            self.graphql_client.close_async_client(),
        )
        if self._sync_client is not None:
            self._sync_client.close_client()

    def set_bearer_token(self, bearer_token: str | None) -> None:
        self._auth = replace(self._auth, bearer_token=bearer_token)
        self._client.set_bearer_token(bearer_token)
        if self._sync_client is not None:
            self._sync_client.set_bearer_token(bearer_token)
        self._async_http_client.set_bearer_token(bearer_token)
        self._agile_client.set_bearer_token(bearer_token)
        self._service_desk_client.set_bearer_token(bearer_token)
        self._graphql_client.set_bearer_token(bearer_token)

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def auth(self) -> JiraAuthContext:
        return self._auth

    @property
    def client(self) -> AsyncJiraClient:
        return self._client

    @property
    def async_http_client(self) -> AsyncHTTPClient:
        return self._async_http_client

    @property
    def sync_client(self) -> JiraClient:
        if self._sync_client is None:
            self._sync_client = self._build_http_client(
                JiraClient,
                auth=self._auth,
                configuration=self._configuration,
                base_url=self._sync_client_base_url,
                oauth2_token_refresher=self._oauth2_token_refresher,
            )
        return self._sync_client

    @property
    def agile_client(self) -> AsyncJiraClient:
        return self._agile_client

    @property
    def service_desk_client(self) -> AsyncJiraClient:
        return self._service_desk_client

    @property
    def graphql_client(self) -> GraphQLClient:
        return self._graphql_client

    def _graphql_site_context_ari(self) -> str:
        return f'ari:cloud:platform::site/{self._auth.cloud_id}'

    @staticmethod
    def _add_pagination_params(
        params: dict[str, Any],
        offset: int | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        if offset is not None:
            params['startAt'] = offset
        if limit is not None:
            params['maxResults'] = limit
        return params

    @staticmethod
    def _build_worklog_adjust_estimate_params(time_remaining: str | None) -> dict[str, str]:
        if time_remaining:
            return {'newEstimate': time_remaining, 'adjustEstimate': 'new'}
        return {'adjustEstimate': 'auto'}

    @staticmethod
    def _build_user_search_params(
        offset: int | None = None,
        limit: int | None = None,
        *,
        username: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = ProjectAPI._add_pagination_params({}, offset, limit)
        if username is not None:
            params['username'] = username
        if query is not None:
            params['query'] = query
        return params

    async def _fetch_paginated_agile_values(
        self,
        url: str,
        params: dict[str, Any],
        context_name: str,
    ) -> list[dict]:
        return await self._fetch_paginated_values(
            request_page=lambda page_params: cast(
                Awaitable[dict[str, Any] | None],
                self._agile_client.make_request(
                    method=httpx.AsyncClient.get,
                    url=url,
                    params=page_params,
                ),
            ),
            params=params,
            context_name=context_name,
        )

    async def search_projects(
        self,
        offset: int | None = None,
        limit: int | None = None,
        query: str | None = None,
        keys: list[str] | None = None,
        project_type_key: str | None = None,
    ) -> dict:
        """Retrieves a paginated list of projects visible to the user (making the request).

        Args:
            offset: the index of the first item to return in a page of results (page offset).
            limit: the maximum number of items to return per page. Must be less than or equal to 100.
            query: filter the results using a literal string. Projects with a matching key or name are returned
            (case-insensitive).
            keys: the project keys to filter the results by.
            project_type_key: filter the results by project type.

        Returns:
            A dictionary with the details of the projects.
        """
        params: dict[str, Any] = self._add_pagination_params({}, offset, limit)
        if query is not None:
            params['query'] = query
        if keys:
            params['keys'] = ','.join(keys[:50])
        if project_type_key is not None:
            params['typeKey'] = project_type_key

        return cast(
            dict,
            await self._client.make_request(
                method=httpx.AsyncClient.get, url='project/search', params=params
            ),
        )

    async def get_project_statuses(self, project_key: str) -> list[dict]:
        """Retrieves the valid statuses for a project.

        The statuses are grouped by work item type, as each project has a set of valid work item types and each work item type has
        a set of valid statuses.

        Args:
            project_key: the (case-sensitive) project ID or project key.

        Returns:
            A list of dictionaries.
        """
        return cast(
            list[dict],
            await self._client.make_request(
                method=httpx.AsyncClient.get, url=f'project/{project_key}/statuses'
            ),
        )

    async def get_work_items_types_for_user(self) -> list[dict]:
        """Retrieves all the work item types.

        Returns:
            A list of dictionaries with the details of the types of work items.
        """
        return cast(
            list[dict],
            await self._client.make_request(method=httpx.AsyncClient.get, url='issuetype'),
        )

    async def status(self) -> list[dict]:
        return cast(
            list[dict], await self._client.make_request(method=httpx.AsyncClient.get, url='status')
        )

    async def get_project(self, key: str) -> dict:
        """Retrieves the details of a project.

        Args:
            key: the project ID or project key (case-sensitive).

        Returns:
            A dictionary with the details of the project.
        """
        return cast(
            dict,
            await self._client.make_request(method=httpx.AsyncClient.get, url=f'project/{key}'),
        )

    async def get_project_features(self, project_id_or_key: str) -> dict[str, Any]:
        """Retrieves Jira Software feature flags for a project."""
        return cast(
            dict[str, Any],
            await self._client.make_request(
                method=httpx.AsyncClient.get,
                url=f'project/{project_id_or_key}/features',
            ),
        )

    async def _get_graphql_project_ari(self, project_key: str) -> str:
        cached_project_ari = await run_cache_io(
            lambda: self.cache.get_project_graphql_ari(project_key)
        )
        if cached_project_ari:
            return cached_project_ari

        project_response = await self._graphql_client.execute(
            GRAPHQL_PROJECT_BY_KEY_QUERY,
            variables={'cloudId': self._auth.cloud_id, 'projectKey': project_key},
        )
        project = project_response.get('data', {}).get('jira_projectByIdOrKey')
        if isinstance(project, dict) and project.get('id'):
            project_ari = str(project['id'])
            await run_cache_io(
                lambda: self.cache.set_project_graphql_ari(
                    project_key=str(project.get('key') or project_key),
                    graphql_ari=project_ari,
                )
            )
            return project_ari
        raise ServiceInvalidResponseException(
            f'Project {project_key} was not found in GraphQL response',
            context={'project_key': project_key},
            remote_payload=project_response,
        )

    @staticmethod
    def _next_graphql_page_cursor(
        connection: dict[str, Any],
        *,
        context: dict[str, Any],
        remote_payload: dict[str, Any],
        missing_cursor_message: str,
    ) -> str | None:
        page_info = connection.get('pageInfo') or {}
        if not page_info.get('hasNextPage'):
            return None
        after = page_info.get('endCursor')
        if after:
            return str(after)
        raise ServiceInvalidResponseException(
            missing_cursor_message,
            context=context,
            remote_payload=remote_payload,
        )

    @staticmethod
    def _extend_graphql_edge_results(
        results: list[dict[str, Any]],
        connection: dict[str, Any],
        build_edge_data: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        for edge in connection.get('edges') or []:
            if isinstance(edge, dict):
                results.append(build_edge_data(edge))

    def _require_graphql_api_token(self, message: str, **context: Any) -> None:
        if self._auth.auth_type == 'oauth2':
            raise ServiceInvalidRequestException(
                message,
                context={**context, 'auth_type': self._auth.auth_type},
            )

    async def get_atlassian_teams(self) -> list[dict[str, str]]:
        """Fetch all teams visible on this site, returning Jira-compatible team IDs."""
        host = urlparse(self._auth.instance_base_url or self._auth.api_base_url).hostname
        context_response = await self._graphql_client.execute(
            load_graphql_document('team_site_context.graphql'), variables={'hosts': [host]}
        )
        contexts = context_response.get('data', {}).get('tenantContexts') or []
        if not contexts or not contexts[0].get('orgId') or not contexts[0].get('cloudId'):
            raise ServiceInvalidResponseException(
                'Team site context was not found', remote_payload=context_response
            )
        site = contexts[0]
        org_id = str(site['orgId'])
        if not org_id.startswith('ari:'):
            org_id = f'ari:cloud:platform::org/{org_id}'

        teams: dict[str, dict[str, str]] = {}
        seen_cursors: set[str] = set()
        after = None
        while True:
            response = await self._graphql_client.execute(
                load_graphql_document('teams.graphql'),
                variables={'org': org_id, 'site': site['cloudId'], 'after': after},
            )
            connection = (response.get('data', {}).get('team') or {}).get('teamSearchV2')
            if not isinstance(connection, dict) or not isinstance(connection.get('nodes'), list):
                raise ServiceInvalidResponseException(
                    'Team search results were not found', remote_payload=response
                )
            for node in connection['nodes']:
                team = node.get('team') or {}
                team_id = str(team.get('id') or '').removeprefix('ari:cloud:identity::team/')
                name = team.get('displayName')
                if team_id and name:
                    teams[team_id] = {'id': team_id, 'name': str(name)}

            after = self._next_graphql_page_cursor(
                connection,
                context={'site': site['cloudId']},
                remote_payload=response,
                missing_cursor_message='Team search page is missing an end cursor',
            )
            if after is None:
                return sorted(
                    teams.values(), key=lambda team: (team['name'].casefold(), team['id'])
                )
            if after in seen_cursors:
                raise ServiceInvalidResponseException(
                    'Team search returned a repeated cursor', remote_payload=response
                )
            seen_cursors.add(after)

    async def get_project_repositories(
        self,
        project_key: str,
        on_page: Callable[[list[dict[str, Any]]], Awaitable[None] | None] | None = None,
    ) -> list[dict[str, Any]]:
        self._require_graphql_api_token(
            GRAPHQL_PROJECT_REPOSITORIES_OAUTH_ERROR,
            project_key=project_key,
        )

        project_ari = await self._get_graphql_project_ari(project_key)
        repositories: list[dict[str, Any]] = []
        after: str | None = None
        while True:
            repositories_response = await self._graphql_client.execute(
                GRAPHQL_PROJECT_REPOSITORIES_QUERY,
                variables={
                    'projectAri': project_ari,
                    'first': GRAPHQL_PROJECT_REPOSITORY_PAGE_SIZE,
                    'after': after,
                },
                headers={'X-Query-Context': self._graphql_site_context_ari()},
            )
            connection = (
                repositories_response.get('data', {})
                .get('graphStore', {})
                .get('projectAssociatedRepo')
            )
            if not isinstance(connection, dict):
                raise ServiceInvalidResponseException(
                    'Project repositories were not found in GraphQL response',
                    context={'project_key': project_key},
                    remote_payload=repositories_response,
                )

            page_repositories: list[dict[str, Any]] = []
            self._extend_graphql_edge_results(
                page_repositories,
                connection,
                self._build_project_repository_data,
            )
            repositories.extend(page_repositories)

            if on_page is not None:
                page_result = on_page(list(repositories))
                if page_result is not None:
                    await page_result

            after = self._next_graphql_page_cursor(
                connection,
                context={'project_key': project_key},
                remote_payload=repositories_response,
                missing_cursor_message='GraphQL repositories page is missing an end cursor',
            )
            if after is None:
                return repositories

    @staticmethod
    def _build_project_repository_data(edge: dict[str, Any]) -> dict[str, Any]:
        node = edge.get('node') or {}
        provider = node.get('provider') or {}
        return {
            'id': str(node.get('id', '')),
            'name': str(node.get('name') or node.get('displayName') or ''),
            'url': node.get('devOpsUrl') or node.get('externalUrl'),
            'provider_id': node.get('providerId') or provider.get('providerId'),
            'provider_name': provider.get('name'),
            'external_id': node.get('externalId')
            or node.get('repositoryId')
            or node.get('thirdPartyId'),
            'relationship_id': edge.get('id'),
            'repository_type': node.get('__typename'),
        }

    async def get_project_space_pull_requests(
        self,
        project_key: str,
        on_page: Callable[[list[dict[str, Any]]], Awaitable[None] | None] | None = None,
    ) -> list[dict[str, Any]]:
        self._require_graphql_api_token(
            GRAPHQL_PROJECT_PULL_REQUESTS_OAUTH_ERROR,
            project_key=project_key,
        )

        project_ari = await self._get_graphql_project_ari(project_key)
        pull_requests: list[dict[str, Any]] = []
        after: str | None = None
        page_count = 0
        while page_count < GRAPHQL_PROJECT_PULL_REQUEST_MAX_PAGES:
            pull_requests_response = await self._graphql_client.execute(
                GRAPHQL_PROJECT_SPACE_PULL_REQUESTS_QUERY,
                variables={
                    'projectAri': project_ari,
                    'first': GRAPHQL_PROJECT_PULL_REQUEST_PAGE_SIZE,
                    'after': after,
                },
                headers={'X-Query-Context': self._graphql_site_context_ari()},
            )
            connection = (
                pull_requests_response.get('data', {})
                .get('graphStoreV2', {})
                .get('jiraSpaceLinksExternalPullRequest')
            )
            if not isinstance(connection, dict):
                raise ServiceInvalidResponseException(
                    'Project pull requests were not found in GraphQL response',
                    context={'project_key': project_key},
                    remote_payload=pull_requests_response,
                )

            page_pull_requests: list[dict[str, Any]] = []
            self._extend_graphql_edge_results(
                page_pull_requests,
                connection,
                self._build_project_space_pull_request_data,
            )
            pull_requests.extend(page_pull_requests)
            if on_page is not None:
                page_result = on_page(page_pull_requests)
                if page_result is not None:
                    await page_result

            after = self._next_graphql_page_cursor(
                connection,
                context={'project_key': project_key},
                remote_payload=pull_requests_response,
                missing_cursor_message='GraphQL pull requests page is missing an end cursor',
            )
            if after is None:
                return pull_requests
            page_count += 1
        return pull_requests

    async def get_work_item_pull_requests(self, work_item_id: str) -> list[dict[str, Any]]:
        self._require_graphql_api_token(
            GRAPHQL_WORK_ITEM_PULL_REQUESTS_OAUTH_ERROR,
            work_item_id=work_item_id,
        )

        issue_ari = f'ari:cloud:jira:{self._auth.cloud_id}:issue/{work_item_id}'
        pull_requests: list[dict[str, Any]] = []
        after: str | None = None
        while True:
            pull_requests_response = await self._graphql_client.execute(
                GRAPHQL_WORK_ITEM_PULL_REQUESTS_QUERY,
                variables={
                    'issueAri': issue_ari,
                    'first': GRAPHQL_PROJECT_PULL_REQUEST_PAGE_SIZE,
                    'after': after,
                },
                headers={'X-Query-Context': self._graphql_site_context_ari()},
            )
            connection = pull_requests_response.get('data', {}).get(
                'graphStoreV2_jiraWorkItemLinksExternalPullRequest'
            )
            if not isinstance(connection, dict):
                raise ServiceInvalidResponseException(
                    'Work item pull requests were not found in GraphQL response',
                    context={'work_item_id': work_item_id},
                    remote_payload=pull_requests_response,
                )

            self._extend_graphql_edge_results(
                pull_requests,
                connection,
                lambda edge: self._build_graphql_pull_request_data(
                    (edge.get('node') or {}) if isinstance(edge, dict) else {},
                    edge,
                    work_item_id=work_item_id,
                    work_item_ari=issue_ari,
                ),
            )

            after = self._next_graphql_page_cursor(
                connection,
                context={'work_item_id': work_item_id},
                remote_payload=pull_requests_response,
                missing_cursor_message='GraphQL work item pull requests page is missing an end cursor',
            )
            if after is None:
                return pull_requests

    @staticmethod
    def _extract_associated_jira_issue(
        pull_request: dict[str, Any],
    ) -> tuple[str, str]:
        associated_with = pull_request.get('associatedWith') or {}
        for edge in associated_with.get('edges') or []:
            if not isinstance(edge, dict):
                continue

            node = edge.get('node') or {}
            entity = node.get('entity') or {}
            if entity.get('__typename') == 'JiraIssue':
                return str(entity.get('key') or ''), str(entity.get('issueId') or '')
        return '', ''

    @staticmethod
    def _build_project_space_pull_request_data(edge: dict[str, Any]) -> dict[str, Any]:
        pull_request = edge.get('node') or {}
        work_item_key, work_item_id = ProjectAPI._extract_associated_jira_issue(pull_request)
        pull_request_data = ProjectAPI._build_graphql_pull_request_data(
            pull_request,
            edge,
            work_item_id=work_item_id,
            work_item_ari=None,
        )
        if work_item_key:
            pull_request_data['work_item_key'] = work_item_key
        return pull_request_data

    @staticmethod
    def _extract_work_item_key_from_pull_request_text(
        pull_request: dict[str, Any],
    ) -> str:
        source_branch = pull_request.get('sourceBranch') or {}
        destination_branch = pull_request.get('destinationBranch') or {}
        candidates = (
            pull_request.get('title'),
            source_branch.get('name'),
            destination_branch.get('name'),
        )
        for candidate in candidates:
            if not candidate:
                continue
            if match := WORK_ITEM_KEY_SEARCH_PATTERN.search(str(candidate)):
                return match.group(1).upper()
        return ''

    @staticmethod
    def _build_graphql_pull_request_data(
        pull_request: dict[str, Any],
        edge: dict[str, Any],
        *,
        work_item_id: str,
        work_item_ari: Any,
    ) -> dict[str, Any]:
        provider = pull_request.get('provider') or {}
        source_branch = pull_request.get('sourceBranch') or {}
        destination_branch = pull_request.get('destinationBranch') or {}
        author = pull_request.get('author') or {}
        return {
            'id': str(
                pull_request.get('id')
                or pull_request.get('pullRequestInternalId')
                or pull_request.get('pullRequestId')
                or pull_request.get('thirdPartyId')
                or pull_request.get('url')
                or ''
            ),
            'title': str(pull_request.get('title') or ''),
            'work_item_key': ProjectAPI._extract_work_item_key_from_pull_request_text(pull_request),
            'work_item_id': work_item_id,
            'work_item_ari': work_item_ari,
            'status': pull_request.get('devOpsStatus')
            or pull_request.get('externalStatus')
            or pull_request.get('status'),
            'url': pull_request.get('url'),
            'author': author.get('name'),
            'repository_id': pull_request.get('devOpsRepositoryId')
            or pull_request.get('externalRepositoryId')
            or pull_request.get('repositoryId')
            or pull_request.get('repositoryInternalId'),
            'repository_name': pull_request.get('repositoryName'),
            'repository_url': pull_request.get('repositoryUrl'),
            'provider_id': pull_request.get('providerId') or provider.get('providerId'),
            'provider_name': pull_request.get('providerName') or provider.get('name'),
            'source_branch': source_branch.get('name'),
            'destination_branch': destination_branch.get('name'),
            'last_updated': pull_request.get('lastUpdated')
            or pull_request.get('lastUpdate')
            or edge.get('lastUpdated'),
        }

    async def get_project_versions(
        self,
        project_id_or_key: str,
        offset: int | None = None,
        limit: int | None = None,
        *,
        order_by: str | None = 'sequence',
        query: str | None = None,
        status: str | None = None,
        expand: str | None = 'issuesstatus',
    ) -> dict:
        """Retrieves a paginated list of project versions.

        Jira's UI calls these releases.
        """
        params: dict[str, Any] = self._add_pagination_params({}, offset, limit)
        if order_by is not None:
            params['orderBy'] = order_by
        if query is not None:
            params['query'] = query
        if status is not None:
            params['status'] = status
        if expand is not None:
            params['expand'] = expand

        return cast(
            dict,
            await self._client.make_request(
                method=httpx.AsyncClient.get,
                url=f'project/{project_id_or_key}/version',
                params=params,
            ),
        )

    async def _fetch_paginated_values(
        self,
        request_page: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]],
        params: dict[str, Any],
        context_name: str,
        *,
        max_results: int = 50,
        values_key: str = 'values',
        on_page: Callable[[dict[str, Any], list[dict]], None] | None = None,
        on_error: Callable[[Exception], list[dict] | None] | None = None,
        raise_on_error: bool = False,
    ) -> list[dict]:
        """Fetch all pages, optionally raising instead of returning incomplete results."""
        values: list[dict] = []
        start_at = int(params.get('startAt', 0) or 0)
        effective_max_results = int(params.get('maxResults', max_results) or max_results)
        previous_page: list[dict] | None = None

        while True:
            page_params = dict(params)
            self._add_pagination_params(page_params, start_at, effective_max_results)

            try:
                response = await request_page(page_params)
            except Exception as error:
                if raise_on_error:
                    raise
                if on_error is not None:
                    handled_values = on_error(error)
                    if handled_values is not None:
                        return handled_values
                self.logger.warning('Failed to fetch %s', context_name, exc_info=True)
                break

            if raise_on_error and (
                not isinstance(response, dict) or not isinstance(response.get(values_key), list)
            ):
                raise ValueError(f'Invalid {context_name} response')
            if not response:
                break

            page_values = cast(list[dict], response.get(values_key, []))
            if raise_on_error:
                next_start = self._strict_next_page_start(
                    response, start_at, effective_max_results, len(page_values)
                )
                if page_values and page_values == previous_page:
                    raise ValueError(f'Repeated {context_name} page')
                previous_page = page_values
                values.extend(page_values)
                if on_page is not None:
                    on_page(response, page_values)
                if next_start is None:
                    break
                start_at = next_start
                effective_max_results = response.get('maxResults', effective_max_results)
                continue
            values.extend(page_values)

            if on_page is not None:
                on_page(response, page_values)

            if response.get('isLast', True) or not page_values:
                break

            response_max_results = int(response.get('maxResults', effective_max_results) or 0)
            start_at = int(response.get('startAt', start_at) or start_at) + len(page_values)
            if response_max_results > 0:
                effective_max_results = response_max_results

        return values

    @staticmethod
    def _strict_next_page_start(
        response: dict, start_at: int, page_size: int, count: int
    ) -> int | None:
        """Reject inconsistent pages rather than treating a partial result as complete."""
        for key in ('startAt', 'maxResults', 'total'):
            if key in response and (type(response[key]) is not int or response[key] < 0):
                raise ValueError(f'Invalid pagination {key}')
        page_size = response.get('maxResults', page_size)
        if page_size <= 0 or response.get('startAt', start_at) != start_at:
            raise ValueError('Non-progressing pagination response')
        last = response.get('isLast')
        if 'isLast' in response and not isinstance(last, bool):
            raise ValueError('Invalid pagination isLast')
        total = response.get('total')
        end = start_at + count
        if total is not None and (
            end > total or (last is True and end < total) or (last is False and end >= total)
        ):
            raise ValueError('Inconsistent pagination total')
        if count == 0:
            if last is False or (total is not None and end < total):
                raise ValueError('Empty non-final pagination response')
            return None
        if last is True or (total is not None and end == total):
            return None
        if last is None and total is None and count < page_size:
            return None
        return end
