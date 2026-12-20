from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from datetime import date
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, Any, cast

from gojeera.internal.jira.api import JiraAPI
from gojeera.internal.jira.factories import WorkItemFactory
from gojeera.internal.jira.session import (
    APIControllerResponse,
    ControllerSession,
    SearchWorkItemFilterArgs,
)
from gojeera.internal.models.exceptions import (
    ServiceInvalidResponseException,
    ServiceUnavailableException,
)
from gojeera.internal.models.jira import (
    JiraProject,
    JiraProjectFeature,
    JiraRepositoryPullRequest,
    UpdateWorkItemResponse,
    WorkItemStatus,
    WorkItemType,
)
from gojeera.internal.models.work_items import (
    JiraWorkItem,
    JiraWorkItemSearchResponse,
)
from gojeera.internal.store.cache import (
    CACHE_TTL_PROJECTS_WITH_RELEASES,
    run_cache_io,
)
from gojeera.utils.data.mappings import get_nested

if TYPE_CHECKING:
    from gojeera.internal.models.jira import JiraProjectRelease, JiraProjectRepository

RECORDS_PER_PAGE_SEARCH_PROJECTS = 100
MAXIMUM_PAGE_NUMBER_SEARCH_PROJECTS = 10
RECORDS_PER_PAGE_PROJECT_RELEASES = 50
MAXIMUM_PAGE_NUMBER_PROJECT_RELEASES = 20
MAXIMUM_CONCURRENT_PROJECT_RELEASE_CHECKS = 8
PROJECT_REPOSITORIES_CACHE_TTL_SECONDS = 60.0
PROJECT_RELEASES_CACHE_TTL_SECONDS = 60.0
RECORDS_PER_PAGE_SEARCH_USERS_ASSIGNABLE_TO_PROJECTS = 1000
RECORDS_PER_PAGE_SEARCH_USERS_ASSIGNABLE_TO_WORK_ITEMS = 1000
PROJECT_DEVELOPMENT_FEATURE_DISABLED_ERROR = (
    'Development features are not enabled for project {project_key}.'
)
PULL_REQUEST_KEY_LOOKUP_CONCURRENCY = 8
ATLASSIAN_TEAMS_CACHE_TTL_SECONDS = 300.0
PROJECT_PULL_REQUEST_CACHE_TTL_SECONDS = 60.0


class SearchController(ControllerSession):
    """Load project metadata and execute Jira searches."""

    async def _validate_search_criteria_jql(
        self, criteria: dict[str, Any]
    ) -> APIControllerResponse | None:
        if jql_from_criteria := criteria.get('jql'):
            validation_result = await self.validate_jql_query(jql_from_criteria)
            if not validation_result.success:
                self.logger.warning(f'JQL validation failed: {validation_result.error}')
                return APIControllerResponse(success=False, error=validation_result.error)
        return None

    def _build_search_work_item_api_kwargs(
        self,
        *,
        search_filters: SearchWorkItemFilterArgs,
        criteria: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            'project_key': search_filters.get('project_key'),
            'created_from': search_filters.get('created_from'),
            'created_until': search_filters.get('created_until'),
            'updated_from': criteria.get('updated_from'),
            'status': search_filters.get('status'),
            'assignee': search_filters.get('assignee'),
            'work_item_type': search_filters.get('work_item_type'),
            'jql_query': criteria.get('jql'),
        }

    async def _prepare_search_work_item_api_kwargs(
        self,
        *,
        project_key: str | None,
        created_from: date | None,
        created_until: date | None,
        status: int | None,
        assignee: str | None,
        work_item_type: int | None,
        jql_query: str | None,
    ) -> tuple[dict[str, Any] | None, APIControllerResponse | None]:
        search_filters: SearchWorkItemFilterArgs = {
            'project_key': project_key,
            'created_from': created_from,
            'created_until': created_until,
            'status': status,
            'assignee': assignee,
            'work_item_type': work_item_type,
            'jql_query': jql_query,
        }
        criteria = self._build_criteria_for_searching_work_items(search_filters)

        if validation_error := await self._validate_search_criteria_jql(criteria):
            return None, validation_error

        return (
            self._build_search_work_item_api_kwargs(
                search_filters=search_filters,
                criteria=criteria,
            ),
            None,
        )

    async def get_project(self, key: str) -> APIControllerResponse:
        """Retrieves the details of a project by key.

        Args:
            key: the case-sensitive key of the project.

        Returns:
            An instance of `APIControllerResponse` with the details of the project in the `result key; `success=False`
            and the detail of the error if the project can not be retrieved.
        """

        try:
            response: dict = await self.client.get_project(key)
        except Exception as e:
            exception_details = self._extract_exception_details(e)
            self.logger.error(
                'Unable to retrieve project',
                extra=self._build_log_extra({'key': key}, exception_details),
            )
            return APIControllerResponse(success=False, error=exception_details.message)
        return APIControllerResponse(
            result=JiraProject(
                id=str(response.get('id', '')),
                name=response.get('name', ''),
                key=response.get('key', ''),
                project_type_key=response.get('projectTypeKey'),
            ),
        )

    async def _ensure_project_cached(self, project_key: str) -> None:
        cached_project = await run_cache_io(
            lambda: self.cache.get_stale_project_by_key(project_key)
        )
        if cached_project is not None:
            return

        project_response = await self.get_project(project_key)
        project = project_response.result
        if project_response.success and isinstance(project, JiraProject):
            await run_cache_io(lambda: self.cache.upsert_projects([project]))
            return

        self.logger.debug(
            'Unable to cache project metadata before repository lookup',
            extra=self._build_log_extra(
                {
                    'project_key': project_key,
                    'error': project_response.error,
                }
            ),
        )

    async def get_atlassian_teams(self, *, _coalesced: bool = False) -> APIControllerResponse:
        """Load team dropdown options, sharing requests and caching successful results."""
        if not _coalesced:
            return await self._coalesce_request(
                ('atlassian-teams',), lambda: self.get_atlassian_teams(_coalesced=True)
            )
        cached = self._atlassian_teams_cache
        if cached is not None and cached[0] > monotonic():
            return APIControllerResponse(result=list(cached[1]))
        try:
            async with self._client_with_api_token_fallback() as client:
                teams = await client.get_atlassian_teams()
        except Exception as e:
            details = self._extract_exception_details(e)
            self.logger.error('Unable to retrieve Atlassian teams', extra=details.extra)
            return APIControllerResponse(success=False, error=details.message)
        self._atlassian_teams_cache = (monotonic() + ATLASSIAN_TEAMS_CACHE_TTL_SECONDS, teams)
        return APIControllerResponse(result=list(teams))

    async def get_project_repositories(
        self,
        project_key: str,
        on_page: Callable[[list[JiraProjectRepository]], Awaitable[None] | None] | None = None,
    ) -> APIControllerResponse:
        """Retrieves repositories associated with a Jira project."""

        if fallback_response := self._api_token_fallback_required_response():
            return fallback_response

        feature_response = await self.project_development_feature_enabled(project_key)
        if not feature_response.success:
            return feature_response
        if feature_response.result is not True:
            return APIControllerResponse(
                success=False,
                error=PROJECT_DEVELOPMENT_FEATURE_DISABLED_ERROR.format(
                    project_key=project_key,
                ),
            )

        cache_key = project_key.casefold()
        repositories_cache = getattr(self, '_project_repositories_cache', {})
        cached_entry = self._get_transient_cache_entry(repositories_cache, cache_key)
        if cached_entry is not None:
            cached_repositories = list(cached_entry[1])
            if on_page is not None:
                page_result = on_page(cached_repositories)
                if page_result is not None:
                    await page_result
            return APIControllerResponse(result=cached_repositories)

        try:
            await self._ensure_project_cached(project_key)
            async with self._client_with_api_token_fallback() as client:
                pages_published = False

                async def publish_page(repositories_page: list[dict[str, Any]]) -> None:
                    nonlocal pages_published
                    pages_published = True
                    if on_page is None:
                        return
                    repositories = [
                        self._build_project_repository(repository_data)
                        for repository_data in repositories_page
                    ]
                    page_result = on_page(repositories)
                    if page_result is not None:
                        await page_result

                repositories_data = await client.get_project_repositories(
                    project_key,
                    on_page=publish_page,
                )
        except Exception as e:
            exception_details = self._extract_exception_details(e)
            self.logger.error(
                'Unable to retrieve project repositories',
                extra=self._build_log_extra({'project_key': project_key}, exception_details),
            )
            return APIControllerResponse(success=False, error=exception_details.message)

        repositories = [
            self._build_project_repository(repository_data) for repository_data in repositories_data
        ]
        if not pages_published and on_page is not None:
            page_result = on_page(list(repositories))
            if page_result is not None:
                await page_result
        repositories_cache = getattr(self, '_project_repositories_cache', None)
        if repositories_cache is None:
            repositories_cache = {}
            self._project_repositories_cache = repositories_cache
        self._set_transient_cache_entry(
            repositories_cache,
            cache_key,
            (
                monotonic() + PROJECT_REPOSITORIES_CACHE_TTL_SECONDS,
                list(repositories),
            ),
        )
        return APIControllerResponse(result=repositories)

    async def get_repository_pull_requests(
        self,
        project_key: str,
        repository: JiraProjectRepository,
        on_page: Callable[[list[JiraRepositoryPullRequest]], Awaitable[None] | None] | None = None,
    ) -> APIControllerResponse:
        """Retrieves pull requests associated with a project repository."""

        if fallback_response := self._api_token_fallback_required_response():
            return fallback_response

        cache_key = project_key.casefold()
        cached_entry = self._get_transient_cache_entry(
            self._project_pull_requests_cache,
            cache_key,
        )

        try:
            async with self._client_with_api_token_fallback() as client:
                if cached_entry is not None and cached_entry[0] > monotonic():
                    pull_requests_data = [
                        pull_request_data
                        for pull_request_data in cached_entry[1]
                        if self._repository_matches_pull_request(repository, pull_request_data)
                    ]
                    await self._populate_pull_request_work_item_keys(client, pull_requests_data)
                    response = self._build_pull_request_response(
                        pull_requests_data,
                        include_work_item_key_in_sort=True,
                    )
                    if on_page is not None:
                        page_result = on_page(
                            cast(list[JiraRepositoryPullRequest], response.result)
                        )
                        if page_result is not None:
                            await page_result
                    return response

                matching_pull_requests: list[dict[str, Any]] = []
                pages_published = False

                async def publish_page(page: list[dict[str, Any]]) -> None:
                    nonlocal pages_published
                    pages_published = True
                    matching_page = [
                        pull_request_data
                        for pull_request_data in page
                        if self._repository_matches_pull_request(repository, pull_request_data)
                    ]
                    await self._populate_pull_request_work_item_keys(client, matching_page)
                    matching_pull_requests.extend(matching_page)
                    if on_page is not None:
                        page_response = self._build_pull_request_response(
                            matching_page,
                            include_work_item_key_in_sort=True,
                        )
                        page_result = on_page(
                            cast(list[JiraRepositoryPullRequest], page_response.result)
                        )
                        if page_result is not None:
                            await page_result

                project_pull_requests = await client.get_project_space_pull_requests(
                    project_key,
                    on_page=publish_page,
                )
                if not pages_published:
                    matching_pull_requests = [
                        pull_request_data
                        for pull_request_data in project_pull_requests
                        if self._repository_matches_pull_request(repository, pull_request_data)
                    ]
                    await self._populate_pull_request_work_item_keys(
                        client,
                        matching_pull_requests,
                    )
                    if on_page is not None:
                        fallback_page = self._build_pull_request_response(
                            matching_pull_requests,
                            include_work_item_key_in_sort=True,
                        )
                        page_result = on_page(
                            cast(list[JiraRepositoryPullRequest], fallback_page.result)
                        )
                        if page_result is not None:
                            await page_result
                self._set_transient_cache_entry(
                    self._project_pull_requests_cache,
                    cache_key,
                    (
                        monotonic() + PROJECT_PULL_REQUEST_CACHE_TTL_SECONDS,
                        project_pull_requests,
                    ),
                )
                pull_requests_data = matching_pull_requests
        except Exception as e:
            exception_details = self._extract_exception_details(e)
            self.logger.error(
                'Unable to retrieve repository pull requests',
                extra=self._build_log_extra({'project_key': project_key}, exception_details),
            )
            return APIControllerResponse(success=False, error=exception_details.message)

        return self._build_pull_request_response(
            pull_requests_data,
            include_work_item_key_in_sort=True,
        )

    async def _populate_pull_request_work_item_keys(
        self,
        client: JiraAPI,
        pull_requests_data: list[dict[str, Any]],
    ) -> None:
        unresolved_work_item_ids = {
            str(pull_request_data.get('work_item_id') or '')
            for pull_request_data in pull_requests_data
            if pull_request_data.get('work_item_id') and not pull_request_data.get('work_item_key')
        }
        if not unresolved_work_item_ids:
            return

        semaphore = asyncio.Semaphore(PULL_REQUEST_KEY_LOOKUP_CONCURRENCY)

        async def resolve_work_item_key(work_item_id: str) -> tuple[str, str]:
            async with semaphore:
                work_item_data = await client.get_work_item(
                    work_item_id_or_key=work_item_id,
                    fields='key',
                )
            return work_item_id, str(work_item_data.get('key') or '')

        resolved_work_item_keys = await asyncio.gather(
            *(resolve_work_item_key(work_item_id) for work_item_id in unresolved_work_item_ids)
        )
        work_item_keys_by_id = {
            work_item_id: work_item_key
            for work_item_id, work_item_key in resolved_work_item_keys
            if work_item_key
        }

        for pull_request_data in pull_requests_data:
            work_item_id = str(pull_request_data.get('work_item_id') or '')
            if work_item_id and not pull_request_data.get('work_item_key'):
                pull_request_data['work_item_key'] = work_item_keys_by_id.get(work_item_id, '')

    async def get_work_item_development_pull_requests(
        self,
        work_item_key: str,
        work_item_id: str | None = None,
        project_key: str | None = None,
    ) -> APIControllerResponse:
        """Retrieves pull requests associated with a work item."""

        if fallback_response := self._api_token_fallback_required_response():
            return fallback_response

        try:
            del project_key
            async with self._client_with_api_token_fallback() as client:
                resolved_work_item_id = str(work_item_id or '')
                resolved_work_item_key = work_item_key

                if not resolved_work_item_id:
                    work_item_data = await client.get_work_item(
                        work_item_id_or_key=work_item_key,
                        fields='key',
                    )
                    resolved_work_item_id = str(work_item_data.get('id') or resolved_work_item_id)
                    resolved_work_item_key = str(
                        work_item_data.get('key') or resolved_work_item_key
                    )

                if not resolved_work_item_id:
                    return APIControllerResponse(
                        success=False,
                        error='Unable to resolve work item id for development details.',
                    )

                pull_requests_data = await client.get_work_item_pull_requests(resolved_work_item_id)
                for pull_request_data in pull_requests_data:
                    pull_request_data['work_item_key'] = resolved_work_item_key
                    pull_request_data['work_item_id'] = resolved_work_item_id
        except Exception as e:
            exception_details = self._extract_exception_details(e)
            self.logger.error(
                'Unable to retrieve work item development pull requests',
                extra=self._build_log_extra({'work_item_key': work_item_key}, exception_details),
            )
            return APIControllerResponse(success=False, error=exception_details.message)

        return self._build_pull_request_response(
            pull_requests_data,
            include_work_item_key_in_sort=False,
        )

    async def search_projects(
        self,
        query: str | None = None,
        keys: list[str] | None = None,
        project_type_key: str | None = None,
        on_page: Callable[[list[JiraProject]], None] | None = None,
        *,
        _coalesced: bool = False,
    ) -> APIControllerResponse:
        """Searches for projects using different filters.

        Args:
            query: filter the results using a literal string. Projects with a matching key or name are returned
            (case-insensitive).
            keys: the project keys to filter the results by.
            project_type_key: filter the results by project type.
            on_page: optional callback invoked with the accumulated projects after each page.

        Returns:
            An instance of `APIControllerResponse` with the list of `JiraProject` instances. If an error occurs an
            instance of `APIControllerResponse` with the `error` message.
        """

        cache_key = (
            'projects',
            (query or '').casefold(),
            tuple(key.casefold() for key in keys or []),
            (project_type_key or '').casefold(),
        )
        if not _coalesced:
            if query is None and not keys and project_type_key is None:
                response = await self._cached_or_refresh(
                    cache_key,
                    lambda allow_stale: self.cache.get_projects(allow_stale=allow_stale),
                    lambda: self.search_projects(on_page=on_page, _coalesced=True),
                )
                return response

            if query is None and not keys and project_type_key is not None:
                response = await self._cached_or_refresh(
                    cache_key,
                    lambda allow_stale: self.cache.get_projects_by_type(
                        project_type_key,
                        allow_stale=allow_stale,
                    ),
                    lambda: self.search_projects(
                        project_type_key=project_type_key,
                        on_page=on_page,
                        _coalesced=True,
                    ),
                )
                return response

            return await self._coalesce_request(
                cache_key,
                lambda: self.search_projects(
                    query=query,
                    keys=keys,
                    project_type_key=project_type_key,
                    on_page=on_page,
                    _coalesced=True,
                ),
            )

        projects: list[JiraProject] = []
        is_last = False
        i = 0
        while not is_last and i < MAXIMUM_PAGE_NUMBER_SEARCH_PROJECTS:
            try:
                response: dict = await self.client.search_projects(
                    offset=i * RECORDS_PER_PAGE_SEARCH_PROJECTS,
                    limit=RECORDS_PER_PAGE_SEARCH_PROJECTS,
                    query=query,
                    keys=keys,
                    project_type_key=project_type_key,
                )
            except Exception as e:
                exception_details = self._extract_exception_details(e)
                self.logger.error(
                    'There was an error while searching projects',
                    extra=self._build_log_extra(
                        {
                            'error': str(e),
                            'query': query,
                            'keys': keys,
                            'project_type_key': project_type_key,
                            'limit': RECORDS_PER_PAGE_SEARCH_PROJECTS,
                        },
                        exception_details,
                    ),
                )
                return APIControllerResponse(result=projects, error=exception_details.message)
            else:
                for project in response.get('values', []):
                    projects.append(
                        JiraProject(
                            id=project.get('id'),
                            key=project.get('key'),
                            name=project.get('name'),
                            project_type_key=project.get('projectTypeKey'),
                        )
                    )
                is_last = response.get('isLast')
                i += 1
                if on_page is not None:
                    on_page(list(projects))

        if query is None and not keys and project_type_key is None:
            await run_cache_io(lambda: self.cache.set_projects(projects))
        elif query is None and not keys and project_type_key is not None:
            await run_cache_io(lambda: self.cache.sync_projects_by_type(project_type_key, projects))

        return APIControllerResponse(result=projects)

    async def get_project_releases(
        self,
        project_key: str,
        *,
        limit: int | None = None,
        status: str | None = None,
        order_by: str | None = 'sequence',
        on_page: Callable[[list[JiraProjectRelease]], Awaitable[None] | None] | None = None,
        _coalesced: bool = False,
    ) -> APIControllerResponse:
        """Retrieves project releases from Jira project versions."""

        cache_key = (project_key.casefold(), limit, status, order_by)
        releases_cache = getattr(self, '_project_releases_cache', {})
        cached_entry = self._get_transient_cache_entry(releases_cache, cache_key)
        if cached_entry is not None:
            cached_releases = list(cached_entry[1])
            if on_page is not None:
                page_result = on_page(cached_releases)
                if page_result is not None:
                    await page_result
            return APIControllerResponse(result=cached_releases)

        request_key = ('project-releases', *cache_key)
        if not _coalesced:
            callbacks = getattr(self, '_project_release_page_callbacks', None)
            if callbacks is None:
                callbacks = {}
                self._project_release_page_callbacks = callbacks
            if on_page is not None:
                callbacks.setdefault(request_key, []).append(on_page)
            try:
                return await self._coalesce_request(
                    request_key,
                    lambda: self.get_project_releases(
                        project_key,
                        limit=limit,
                        status=status,
                        order_by=order_by,
                        on_page=lambda releases: self._publish_project_release_page(
                            request_key, releases
                        ),
                        _coalesced=True,
                    ),
                )
            finally:
                if on_page is not None and request_key in callbacks:
                    callbacks[request_key].remove(on_page)
                    if not callbacks[request_key]:
                        callbacks.pop(request_key, None)

        releases: list[JiraProjectRelease] = []
        is_last = False
        i = 0
        page_size = limit or RECORDS_PER_PAGE_PROJECT_RELEASES

        while not is_last and i < MAXIMUM_PAGE_NUMBER_PROJECT_RELEASES:
            try:
                response: dict = await self.client.get_project_versions(
                    project_key,
                    offset=i * page_size,
                    limit=page_size,
                    status=status,
                    order_by=order_by,
                )
            except Exception as e:
                exception_details = self._extract_exception_details(e)
                self.logger.error(
                    'Unable to retrieve project releases',
                    extra=self._build_log_extra({'project_key': project_key}, exception_details),
                )
                return APIControllerResponse(
                    success=False,
                    result=releases,
                    error=exception_details.message,
                )

            releases.extend(
                self._build_project_release(release_data)
                for release_data in response.get('values', [])
            )
            is_last = bool(response.get('isLast', True))
            i += 1

            if on_page is not None:
                published_releases = releases[:limit] if limit is not None else list(releases)
                page_result = on_page(published_releases)
                if page_result is not None:
                    await page_result

            if limit is not None and len(releases) >= limit:
                result = releases[:limit]
                self._cache_project_releases(cache_key, result)
                return APIControllerResponse(result=result)

        self._cache_project_releases(cache_key, releases)
        return APIControllerResponse(result=releases)

    async def _publish_project_release_page(
        self,
        request_key: tuple[Any, ...],
        releases: list[JiraProjectRelease],
    ) -> None:
        callbacks = getattr(self, '_project_release_page_callbacks', {}).get(request_key, [])
        for callback in list(callbacks):
            page_result = callback(list(releases))
            if page_result is not None:
                await page_result

    def _cache_project_releases(
        self,
        cache_key: tuple[str, int | None, str | None, str | None],
        releases: list[JiraProjectRelease],
    ) -> None:
        cache = getattr(self, '_project_releases_cache', None)
        if cache is None:
            cache = {}
            self._project_releases_cache = cache
        self._set_transient_cache_entry(
            cache,
            cache_key,
            (
                monotonic() + PROJECT_RELEASES_CACHE_TTL_SECONDS,
                list(releases),
            ),
        )

    async def search_projects_with_releases(
        self,
        on_page: Callable[[list[JiraProject]], Awaitable[None] | None] | None = None,
        *,
        _refresh: bool = False,
    ) -> APIControllerResponse:
        """Return software projects with releases, publishing matches as checks finish."""
        cache = getattr(self, 'cache', None)
        if not _refresh:
            cached_entry = getattr(self, '_projects_with_releases_cache', None)
            if cached_entry is not None and cached_entry[0] > monotonic():
                cached_projects = list(cached_entry[1])
                if on_page is not None:
                    page_result = on_page(cached_projects)
                    if page_result is not None:
                        await page_result
                return APIControllerResponse(result=cached_projects)

            if cache is not None:
                cached_projects = await run_cache_io(cache.get_projects_with_releases)
                if cached_projects is not None:
                    self._projects_with_releases_cache = (
                        monotonic() + CACHE_TTL_PROJECTS_WITH_RELEASES,
                        list(cached_projects),
                    )
                    if on_page is not None:
                        page_result = on_page(list(cached_projects))
                        if page_result is not None:
                            await page_result
                    return APIControllerResponse(result=cached_projects)

                stale_projects = await run_cache_io(
                    lambda: cache.get_projects_with_releases(allow_stale=True)
                )
                if stale_projects is not None:
                    if on_page is not None:
                        page_result = on_page(list(stale_projects))
                        if page_result is not None:
                            await page_result
                    self._schedule_background_refresh(
                        ('projects-with-releases',),
                        lambda: self.search_projects_with_releases(_refresh=True),
                    )
                    return APIControllerResponse(result=stale_projects)

        projects_response = await self.search_projects(project_type_key='software')
        if not projects_response.success:
            return projects_response

        projects = cast(list[JiraProject], projects_response.result or [])
        semaphore = asyncio.Semaphore(MAXIMUM_CONCURRENT_PROJECT_RELEASE_CHECKS)

        async def check_project(project: JiraProject) -> tuple[JiraProject, bool]:
            async with semaphore:
                releases_response = await self.get_project_releases(project.key, limit=1)
                return project, bool(releases_response.success and releases_response.result)

        projects_with_releases: list[JiraProject] = []
        checks = [asyncio.create_task(check_project(project)) for project in projects]
        try:
            for completed_check in asyncio.as_completed(checks):
                project, has_releases = await completed_check
                if not has_releases:
                    continue
                projects_with_releases.append(project)
                projects_with_releases.sort(key=lambda item: item.key.casefold())
                if on_page is not None:
                    page_result = on_page(list(projects_with_releases))
                    if page_result is not None:
                        await page_result
        finally:
            for check in checks:
                if not check.done():
                    check.cancel()
            await asyncio.gather(*checks, return_exceptions=True)

        self._projects_with_releases_cache = (
            monotonic() + CACHE_TTL_PROJECTS_WITH_RELEASES,
            list(projects_with_releases),
        )
        if cache is not None:
            await run_cache_io(lambda: cache.set_projects_with_releases(projects_with_releases))

        return APIControllerResponse(result=projects_with_releases)

    async def get_project_features(
        self,
        project_key: str,
        *,
        _coalesced: bool = False,
    ) -> APIControllerResponse:
        """Retrieves Jira Software project features, using the local SQLite cache when fresh."""

        if not _coalesced:
            return await self._cached_or_refresh(
                ('project-features', project_key.casefold()),
                lambda allow_stale: self.cache.get_project_features(
                    project_key,
                    allow_stale=allow_stale,
                ),
                lambda: self.get_project_features(project_key, _coalesced=True),
            )

        try:
            response = await self.client.get_project_features(project_key)
        except Exception as e:
            exception_details = self._extract_exception_details(e)
            self.logger.error(
                'Unable to retrieve project features',
                extra=self._build_log_extra({'project_key': project_key}, exception_details),
            )
            return APIControllerResponse(success=False, error=exception_details.message)

        features = [
            self._build_project_feature(project_key, feature_data)
            for feature_data in response.get('features', [])
            if isinstance(feature_data, dict)
        ]
        await run_cache_io(lambda: self.cache.set_project_features(project_key, features))
        return APIControllerResponse(result=features)

    async def project_development_feature_enabled(self, project_key: str) -> APIControllerResponse:
        """Returns whether Jira Software development features are enabled for a project."""

        features_response = await self.get_project_features(project_key)
        if not features_response.success:
            return features_response

        features = cast(list[JiraProjectFeature], features_response.result or [])
        return APIControllerResponse(result=self._project_development_feature_enabled(features))

    async def get_project_statuses(
        self,
        project_key: str,
        *,
        _coalesced: bool = False,
    ) -> APIControllerResponse:
        """Retrieves the statues applicable to work items of a project.

        Args:
            project_key: the case-sensitive key of a project.

        Returns:
            An instance of `APIControllerResponse` with the statuses grouped by type of work items. If an error occurs an
            instance of `APIControllerResponse` with the `error` message and `success = False`.
        """

        if not _coalesced:
            return await self._cached_or_refresh(
                ('project-statuses', project_key.casefold()),
                lambda allow_stale: self.cache.get_project_statuses(
                    project_key,
                    allow_stale=allow_stale,
                ),
                lambda: self.get_project_statuses(project_key, _coalesced=True),
            )

        try:
            response: list[dict] = await self.client.get_project_statuses(project_key)
        except Exception as e:
            exception_details = self._extract_exception_details(e)
            self.logger.error(
                'Unable to find status codes associated to a project',
                extra=self._build_log_extra({'project_key': project_key}, exception_details),
            )
            return APIControllerResponse(success=False, error=exception_details.message)
        statuses_by_work_item_type: dict[str, dict] = defaultdict(dict)
        for record in response:
            statuses_for_work_item_type: list[WorkItemStatus] = []
            for status in record.get('statuses', []):
                statuses_for_work_item_type.append(
                    WorkItemStatus(
                        id=str(status.get('id')),
                        name=status.get('name'),
                        description=status.get('description'),
                    )
                )

            record_id = str(record.get('id', ''))
            statuses_by_work_item_type[record_id] = {
                'work_item_type_name': record.get('name'),
                'work_item_type_statuses': statuses_for_work_item_type,
            }

        await run_cache_io(
            lambda: self.cache.set_project_statuses(project_key, statuses_by_work_item_type)
        )

        return APIControllerResponse(result=statuses_by_work_item_type)

    async def status(self, *, _coalesced: bool = False) -> APIControllerResponse:
        if not _coalesced:
            return await self._cached_or_refresh(
                ('statuses',),
                lambda allow_stale: self.cache.get_statuses(allow_stale=allow_stale),
                lambda: self.status(_coalesced=True),
            )

        try:
            response: list[dict] = await self.client.status()
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to find available status codes',
                extra=exception_details.get('extra'),
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))
        statuses: list[WorkItemStatus] = []
        for item in response:
            statuses.append(
                WorkItemStatus(
                    id=str(item.get('id')),
                    name=str(item.get('name', '')),
                    description=item.get('description'),
                )
            )
        await run_cache_io(lambda: self.cache.set_statuses(statuses))
        return APIControllerResponse(result=statuses)

    async def get_work_item_types_for_project(self, project_key: str) -> APIControllerResponse:
        """Retrieves the types of work items associated to a project.

        Args:
            project_key: the ID or (case-sensitive) key of the project whose work item types we want to retrieve.

        Returns:
            An instance of `APIControllerResponse` with the list of `IssueType` instances. If an error occurs an
            instance of `APIControllerResponse` with the `error` message.
        """

        return await self._cached_or_refresh(
            ('project-work-item-types', project_key.casefold()),
            lambda allow_stale: self.cache.get_project_work_item_types(
                project_key,
                allow_stale=allow_stale,
            ),
            lambda: self._get_work_item_types_for_project_uncached(project_key),
        )

    async def _get_work_item_types_for_project_uncached(
        self, project_key: str
    ) -> APIControllerResponse:

        try:
            project: dict = await self.client.get_project(project_key)
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to find work item types for the given project',
                extra=self._build_log_extra({'project_key': project_key}, exception_details),
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))

        work_item_types = [
            WorkItemType(
                id=str(item.get('id')),
                name=item.get('name'),
                subtask=item.get('subtask', False),
                hierarchy_level=item.get('hierarchyLevel'),
            )
            for item in project.get('issueTypes', []) or []
        ]

        await run_cache_io(
            lambda: self.cache.set_project_work_item_types(project_key, work_item_types)
        )

        return APIControllerResponse(result=work_item_types)

    async def get_work_item_types(self, *, _coalesced: bool = False) -> APIControllerResponse:
        """Retrieves all the types of work items relevant for any project.

        It may contain multiple work item types with the same name (different IDs though).

        Returns:
            An instance of `APIControllerResponse` with the list of `IssueType` instances. If an error occurs an
            instance of `APIControllerResponse` with the `error` message.
        """
        if not _coalesced:
            return await self._cached_or_refresh(
                ('work-item-types',),
                lambda allow_stale: self.cache.get_work_item_types(allow_stale=allow_stale),
                lambda: self.get_work_item_types(_coalesced=True),
            )

        try:
            response, projects = await asyncio.gather(
                self.client.get_work_items_types_for_user(),
                self.search_projects(),
            )
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to find work item types', extra=exception_details.get('extra', {})
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))
        else:
            projects_by_id: dict[str, JiraProject] = {}
            if projects.success:
                projects_by_id = {p.id: p for p in projects.result or []}

            result: list[WorkItemType] = []
            for item in response:
                scope_project: JiraProject | None = None
                if (
                    (scope := item.get('scope', {}))
                    and (scope_type := scope.get('type'))
                    and scope_type.lower() == 'project'
                ):
                    scope_project = projects_by_id.get(
                        str(get_nested(scope, 'project', 'id', default=''))
                    )

                result.append(
                    WorkItemType(
                        id=str(item.get('id')),
                        name=str(item.get('name', '')),
                        scope_project=scope_project,
                    )
                )
            await run_cache_io(lambda: self.cache.set_work_item_types(result))
            return APIControllerResponse(result=result)

    async def search_users(self, email_or_name: str) -> APIControllerResponse:
        """Searches users by email or name

        Args:
            email_or_name: the email or name to filter users

        Returns:
            An instance of `APIControllerResponse` with the list of `JiraUser` instances. If an error occurs an
            instance of `APIControllerResponse` with the `error` message.
        """
        try:
            response: list[dict] = await self.client.user_search(query=f'{email_or_name}')
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to find users',
                extra={
                    'email_or_name': email_or_name,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))

        return APIControllerResponse(result=self._build_jira_users(response))

    async def search_users_assignable_to_work_item(
        self,
        work_item_key: str,
        query: str | None = None,
        active: bool | None = True,
        *,
        _coalesced: bool = False,
    ) -> APIControllerResponse:
        """Retrieves the users that can be assigned to a work item.

        Args:
            work_item_key: the key (case-sensitive) of a work item.
            query: a string that is matched against user attributes, such as `displayName`, and `emailAddress`, to find
            relevant users. The string can match the prefix of the attribute's value. For example, `query=john` matches
            a user with a `displayName` of John Smith and a user with an `emailAddress` of johnson@example.com.
            active: if set to `True` (default) it will retrieve active users only.

        Returns:
            An instance of `APIControllerResponse` with the list of `JiraUser` instances. If an error occurs an
            instance of `APIControllerResponse` with the `error` message.
        """

        project_key = work_item_key.split('-')[0] if work_item_key else None

        if not _coalesced:
            refresh = lambda: self.search_users_assignable_to_work_item(
                work_item_key,
                query,
                active,
                _coalesced=True,
            )
            return await self._assignable_users_cached_or_coalesced(
                cache_key=(
                    'assignable-work-item-users',
                    work_item_key.casefold(),
                    (query or '').casefold(),
                    active,
                ),
                project_key=project_key,
                query=query,
                refresh=refresh,
            )

        try:
            response: list[dict] = await self.client.user_assignable_search(
                work_item_key=work_item_key,
                query=query,
                offset=0,
                limit=RECORDS_PER_PAGE_SEARCH_USERS_ASSIGNABLE_TO_WORK_ITEMS,
            )
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to find users assignable to a work item',
                extra={
                    'work_item_key': work_item_key,
                    'query': query,
                    'limit': RECORDS_PER_PAGE_SEARCH_USERS_ASSIGNABLE_TO_WORK_ITEMS,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))

        sorted_users = self._filter_and_sort_jira_users(response, active=active)

        if not query and project_key:
            await run_cache_io(lambda: self.cache.set_project_users(project_key, sorted_users))

        return APIControllerResponse(result=sorted_users)

    async def search_users_assignable_to_projects(
        self,
        project_keys: list[str],
        query: str | None = None,
        active: bool | None = True,
        *,
        _coalesced: bool = False,
    ) -> APIControllerResponse:
        """Retrieves the users that can be assigned to work items in multiple projects.

        Args:
            project_keys: a list of project keys (case-sensitive).
            query: a string that is matched against user attributes, such as `displayName`, and `emailAddress`, to find
            relevant users. The string can match the prefix of the attribute's value. For example, `query=john` matches
            a user with a `displayName` of John Smith and a user with an `emailAddress` of johnson@example.com.
            active: if set to `True` (default) it will retrieve active users only.

        Returns:
            An instance of `APIFacadeResponse` with a list of `JiraUser` and `success = True`. If an error occurs then
            `success = False` and the error message in the `error` key.
        """

        if not _coalesced:
            refresh = partial(
                self.search_users_assignable_to_projects,
                project_keys=project_keys,
                query=query,
                active=active,
                _coalesced=True,
            )
            return await self._assignable_users_cached_or_coalesced(
                cache_key=(
                    'assignable-users',
                    tuple(project_key.casefold() for project_key in project_keys),
                    (query or '').casefold(),
                    active,
                ),
                project_key=project_keys[0] if len(project_keys) == 1 else None,
                query=query,
                refresh=refresh,
            )

        try:
            response: list[dict] = await self.client.user_assignable_multi_projects(
                project_keys=project_keys,
                query=query,
                offset=0,
                limit=RECORDS_PER_PAGE_SEARCH_USERS_ASSIGNABLE_TO_PROJECTS,
            )
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to find users assignable to a project',
                extra={
                    'project_keys': project_keys,
                    'query': query,
                    'limit': RECORDS_PER_PAGE_SEARCH_USERS_ASSIGNABLE_TO_PROJECTS,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))

        sorted_users = self._filter_and_sort_jira_users(response, active=active)

        if not query and len(project_keys) == 1:
            await run_cache_io(lambda: self.cache.set_project_users(project_keys[0], sorted_users))

        return APIControllerResponse(result=sorted_users)

    async def _assignable_users_cached_or_coalesced(
        self,
        *,
        cache_key: tuple[Any, ...],
        project_key: str | None,
        query: str | None,
        refresh: Callable[[], Coroutine[Any, Any, APIControllerResponse]],
    ) -> APIControllerResponse:
        if not query and project_key:
            return await self._cached_or_refresh(
                cache_key,
                lambda allow_stale: self.cache.get_project_users(
                    project_key,
                    allow_stale=allow_stale,
                ),
                refresh,
            )
        return await self._coalesce_request(cache_key, refresh)

    async def get_work_item(
        self,
        work_item_id_or_key: str,
        fields: list[str] | None = None,
        properties: str | None = None,
        *,
        _coalesced: bool = False,
    ) -> APIControllerResponse:
        """Retrieves a work item (aka. Jira work item) by its key or id.

        Args:
            work_item_id_or_key: the ID or case-sensitive key of the work item to retrieve.
            fields: a list of fields to return for the work item. This parameter accepts a comma-separated list. Use it
            to retrieve a subset of fields. Allowed values:
            - *all: Returns all fields.
            - *navigable: Returns navigable fields.
            - Any work item field, prefixed with a minus to exclude.
            properties: a list of work item properties to return for the work item. This parameter accepts a comma-separated
            list. Allowed values:
            - *all Returns all work item properties.
            - Any work item property key, prefixed with a minus to exclude.

        Returns:
            An instance of `APIFacadeResponse` with the work item and `success = True`. If an error occurs then
            `success = False` and the error message in the `error` key.
        """

        if fields is None:
            fields = ['*all', 'watches']
        if not _coalesced:
            requested_fields = list(fields)
            return await self._coalesce_request(
                (
                    'work-item',
                    work_item_id_or_key.casefold(),
                    tuple(requested_fields),
                    properties,
                ),
                lambda: self.get_work_item(
                    work_item_id_or_key,
                    fields=requested_fields,
                    properties=properties,
                    _coalesced=True,
                ),
                cancel_when_unobserved=True,
            )

        fields_strings: str | None = ','.join(fields) if fields else None
        try:
            work_item: dict = await self.client.get_work_item(
                work_item_id_or_key=work_item_id_or_key,
                fields=fields_strings,
                properties=properties,
            )
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to retrieve the work item',
                extra={
                    'work_item_id_or_key': work_item_id_or_key,
                    'fields': fields_strings,
                    'properties': properties,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))
        else:
            try:
                instance: JiraWorkItem = WorkItemFactory.create_work_item(work_item)
                summary = instance.summary or ''
                work_item_type = instance.work_item_type_name or ''
                status = instance.status.name if instance.status else ''
                if instance.key and summary and work_item_type and status:
                    self.cache_work_item_tooltip(
                        instance.key,
                        work_item_type,
                        summary,
                        status,
                    )
            except Exception as e:
                self.logger.error(
                    'There was an error while extracting data from a work item',
                    extra={'error': str(e), 'work_item_id_or_key': work_item_id_or_key},
                )
                return APIControllerResponse(
                    success=False,
                    error=f'Failed to extract the details of the requested work item {work_item_id_or_key}: {e!s}',
                )
            return APIControllerResponse(result=JiraWorkItemSearchResponse(work_items=[instance]))

    def _build_criteria_for_searching_work_items(
        self,
        search_filters: Mapping[str, Any],
    ) -> dict:
        project_key = search_filters.get('project_key')
        created_from = search_filters.get('created_from')
        created_until = search_filters.get('created_until')
        status = search_filters.get('status')
        assignee = search_filters.get('assignee')
        work_item_type = search_filters.get('work_item_type')
        jql_query = search_filters.get('jql_query')
        if jql_query:
            return {'jql': jql_query.strip(), 'updated_from': None}

        criteria_defined = any(
            [project_key, created_from, created_until, status, assignee, work_item_type]
        )
        if criteria_defined:
            return {}

        if (filter_label := self.config.jql_filter_label_for_work_items_search) and (
            jql_filters := self.config.jql_filters
        ):
            for filter_data in jql_filters:
                if (
                    filter_data.get('label') == filter_label
                    and (expression := filter_data.get('expression'))
                    and (cleaned_expression := expression.replace('\n', ' ').replace('\t', ' '))
                    and (jql_expression := cleaned_expression.strip())
                ):
                    return {'jql': jql_expression, 'updated_from': None}

        return {}

    async def _prepared_search_kwargs_or_response(
        self,
        search_filters: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, APIControllerResponse | None]:
        search_kwargs, validation_error = await self._prepare_search_work_item_api_kwargs(
            project_key=search_filters.get('project_key'),
            created_from=search_filters.get('created_from'),
            created_until=search_filters.get('created_until'),
            status=search_filters.get('status'),
            assignee=search_filters.get('assignee'),
            work_item_type=search_filters.get('work_item_type'),
            jql_query=search_filters.get('jql_query'),
        )
        return cast(dict[str, Any], search_kwargs), validation_error

    async def _resolve_search_kwargs(
        self,
        search_filters: dict[str, Any],
        prepared_search_kwargs: dict[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, APIControllerResponse | None]:
        if prepared_search_kwargs is not None:
            return prepared_search_kwargs, None
        return await self._prepared_search_kwargs_or_response(search_filters)

    async def prepare_work_item_search(
        self,
        *,
        project_key: str | None = None,
        created_from: date | None = None,
        created_until: date | None = None,
        status: int | None = None,
        assignee: str | None = None,
        work_item_type: int | None = None,
        jql_query: str | None = None,
    ) -> APIControllerResponse:
        """Build and validate reusable arguments for a work-item search."""
        search_kwargs, validation_error = await self._prepared_search_kwargs_or_response(locals())
        if validation_error:
            return validation_error
        return APIControllerResponse(result=search_kwargs)

    @staticmethod
    def _updated_fields_response(response: dict) -> APIControllerResponse:
        updated_fields: list[str] = []
        if fields := response.get('fields', {}):
            updated_fields = list(fields.keys())
        return APIControllerResponse(
            result=UpdateWorkItemResponse(success=True, updated_fields=updated_fields)
        )

    async def fetch_user_filters(
        self,
        *,
        account_id: str | None,
        starred_only: bool,
        include_shared: bool,
        max_results: int = 50,
    ) -> list[dict[str, Any]]:
        return await self.client.fetch_user_filters(
            account_id=account_id,
            starred_only=starred_only,
            include_shared=include_shared,
            max_results=max_results,
        )

    async def validate_jql_query(self, jql_query: str) -> APIControllerResponse:
        """Validates a JQL query by parsing it using Jira's JQL parse API.

        Args:
            jql_query: the JQL query string to validate.

        Returns:
            An instance of `APIControllerResponse` with success=True if valid, or error message if invalid.
        """
        if not jql_query or not jql_query.strip():
            return APIControllerResponse(success=False, error='JQL query cannot be empty.')

        try:
            response: dict = await self.client.parse_jql_query(jql_query=jql_query.strip())

            if 'queries' in response and len(response['queries']) > 0:
                query_result = response['queries'][0]

                if query_result.get('errors'):
                    error_messages = []
                    for error in query_result['errors']:
                        if isinstance(error, str):
                            error_messages.append(error)
                        elif isinstance(error, dict):
                            error_messages.append(error.get('message', str(error)))
                        else:
                            error_messages.append(str(error))

                    error_text = (
                        '; '.join(error_messages) if error_messages else 'Invalid JQL query.'
                    )
                    return APIControllerResponse(
                        success=False, error=f'JQL validation failed: {error_text}'
                    )

            return APIControllerResponse(success=True, result=response)
        except ServiceUnavailableException:
            return APIControllerResponse(
                success=False, error='Unable to connect to the Jira server to validate JQL.'
            )
        except ServiceInvalidResponseException:
            return APIControllerResponse(
                success=False,
                error='The Jira server returned an invalid response during JQL validation.',
            )
        except Exception as e:
            self.logger.warning(f'JQL validation failed with error: {e!s}')
            return APIControllerResponse(
                success=False, error=f'Failed to validate JQL query: {e!s}'
            )

    async def search_work_items(
        self,
        jql_query: str | None = None,
        search_in_active_sprint: bool = False,
        project_key: str | None = None,
        status: int | None = None,
        created_from: date | None = None,
        assignee: str | None = None,
        created_until: date | None = None,
        work_item_type: int | None = None,
        next_page_token: str | None = None,
        fields: list[str] | None = None,
        limit: int | None = None,
        prepared_search_kwargs: dict[str, Any] | None = None,
    ) -> APIControllerResponse:
        """Searches for work items matching specified JQL query and other criteria.

        Args:
            project_key: the case-sensitive key of the project whose work items we want to search.
            created_from: search work items created from this date forward (inclusive).
            created_until: search work items created until this date (inclusive).
            status: search work items with this status.
            assignee: search work items assigned to this user's account ID.
            work_item_type: search work items of this type.
            search_in_active_sprint: if `True` only work items that belong to the currently active sprint will be
            retrieved.
            jql_query: search work items using this (additional) JQL query.
            next_page_token: the token that identifies the next page of results. This helps implements pagination of
            results.
            limit: the maximum number of items to retrieve.
            fields: the fields to retrieve for every work item. It defaults to: `'id', 'key', 'status', 'summary',
            'issuetype'`

        Returns:
            An instance of `APIControllerResponse` with the work items found or, en error if the search can not be
            performed.
        """
        resolved_kwargs, validation_error = await self._resolve_search_kwargs(
            locals(), prepared_search_kwargs
        )
        if validation_error is not None:
            return validation_error
        search_kwargs = cast(dict[str, Any], resolved_kwargs)

        try:
            response: dict = await self.client.search_work_items(
                **search_kwargs,
                search_in_active_sprint=search_in_active_sprint,
                fields=fields
                if fields
                else [
                    'id',
                    'key',
                    'status',
                    'summary',
                    'issuetype',
                    'parent',
                    'priority',
                    'assignee',
                ],
                next_page_token=next_page_token,
                limit=limit,
            )
        except ServiceUnavailableException:
            return APIControllerResponse(
                success=False, error='Unable to connect to the Jira server.'
            )
        except ServiceInvalidResponseException:
            return APIControllerResponse(
                success=False, error='The response from the server contains errors.'
            )
        except Exception as e:
            return APIControllerResponse(
                success=False,
                error=f'There was an unknown error while searching for work items: {e!s}',
            )
        work_items: list[JiraWorkItem] = []
        work_item: JiraWorkItem
        for work_item in response.get('issues', []):
            try:
                work_item = WorkItemFactory.create_work_item(work_item)
                work_items.append(work_item)
            except Exception as e:
                self.logger.warning(f'Failed to parse work item: {e}')
                continue

        return APIControllerResponse(
            result=JiraWorkItemSearchResponse(
                work_items=work_items,
                next_page_token=response.get('nextPageToken'),
                is_last=response.get('isLast'),
            )
        )

    async def count_work_items(
        self,
        jql_query: str | None = None,
        project_key: str | None = None,
        status: int | None = None,
        created_from: date | None = None,
        work_item_type: int | None = None,
        created_until: date | None = None,
        assignee: str | None = None,
        prepared_search_kwargs: dict[str, Any] | None = None,
    ) -> APIControllerResponse:
        """Estimates the number of work items yield by a search.

        Args:
            jql_query: additional JQL expression used to constrain the count.
            project_key: project key filter.
            status: Jira status id filter.
            created_from: inclusive lower creation date bound.
            work_item_type: Jira work item type id filter.
            created_until: inclusive upper creation date bound.
            assignee: Jira account id filter.

        Returns:
            The approximate count response, or an error response when Jira rejects the query.
        """
        search_kwargs, validation_error = await self._resolve_search_kwargs(
            locals(), prepared_search_kwargs
        )
        if validation_error:
            return validation_error
        if search_kwargs is None:
            return APIControllerResponse(success=False, error='Missing search parameters')

        try:
            response: dict = await self.client.work_items_search_approximate_count(**search_kwargs)
        except NotImplementedError:
            return APIControllerResponse(result=0)
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to estimate the number of work items', extra=exception_details.get('extra')
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))

        return APIControllerResponse(result=int(response.get('count', 0)))
