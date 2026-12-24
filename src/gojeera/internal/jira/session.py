import asyncio
from collections import OrderedDict
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
import dataclasses
from dataclasses import dataclass
from datetime import UTC, date, datetime
import logging
from threading import Lock
from time import monotonic
from typing import Any, TypedDict, TypeVar, cast

from gojeera.internal.auth.profiles import OAuth2AuthProfile
from gojeera.internal.auth.service import AuthService
from gojeera.internal.jira.api import JiraAPI
from gojeera.internal.jira.client import AsyncJiraClient
from gojeera.internal.jira.factories import WorkItemFactory
from gojeera.internal.jira.jql import work_item_flagged_jql
from gojeera.internal.logging_utils import (
    ExceptionLogDetails,
)
from gojeera.internal.logging_utils import (
    build_log_extra as shared_build_log_extra,
)
from gojeera.internal.logging_utils import (
    extract_exception_details as shared_extract_exception_details,
)
from gojeera.internal.models.base import BaseModel
from gojeera.internal.models.dates import parse_jira_datetime
from gojeera.internal.models.jira import (
    JiraProject,
    JiraProjectFeature,
    JiraProjectRelease,
    JiraProjectRepository,
    JiraRepositoryPullRequest,
    JiraUser,
    JiraWorkItemGenericFields,
    WorkItemRemoteLink,
    WorkItemTransition,
    WorkItemTransitionState,
    WorkItemWatchers,
)
from gojeera.internal.models.work_items import (
    JiraWorkItem,
    JiraWorklog,
    PaginatedWorkItemComments,
    PaginatedWorkItemHistory,
    WorkItemComment,
    WorkItemHistoryChange,
    WorkItemHistoryEntry,
)
from gojeera.internal.store.cache import (
    get_cache,
    run_cache_io,
)
from gojeera.internal.store.config import CONFIGURATION, ApplicationConfiguration
from gojeera.utils.data.mappings import get_nested

DEVELOPMENT_PROJECT_FEATURE_KEYS = frozenset({'jsw.classic.code', 'jsw.classic.development'})
API_TOKEN_FALLBACK_REQUIRED_ERROR = (
    'This feature requires an API-token fallback profile for OAuth2 profiles.'  # nosec B105
)
CACHE_REFRESH_FAILURE_RETRY_SECONDS = 60.0
WORK_ITEM_TOOLTIP_CACHE_TTL_SECONDS = 60.0
WORK_ITEM_TOOLTIP_CACHE_MAX_ENTRIES = 256
TRANSIENT_PROJECT_CACHE_MAX_ENTRIES = 64


@dataclass
class APIControllerResponse(BaseModel):
    success: bool = True
    result: Any | None = None
    error: str | None = None

    def as_dict(self):
        return dataclasses.asdict(self)


class SearchWorkItemFilterArgs(TypedDict):
    project_key: str | None
    created_from: date | None
    created_until: date | None
    status: int | None
    assignee: str | None
    work_item_type: int | None
    jql_query: str | None


T = TypeVar('T')
R = TypeVar('R')
DEFERRED_WORK_ITEM_FIELDS = {
    JiraWorkItemGenericFields.COMMENT.value,
    JiraWorkItemGenericFields.SUBTASKS.value,
}
INITIAL_WORK_ITEM_FIELDS = [
    '*all',
    *(f'-{field}' for field in sorted(DEFERRED_WORK_ITEM_FIELDS)),
    'watches',
]


@dataclass(slots=True)
class _InflightRequest:
    task: asyncio.Task[APIControllerResponse]
    cancel_when_unobserved: bool
    waiters: int = 0


class ControllerSession:
    """Share authenticated clients, request caching and response parsing across operations."""

    def __init__(self, configuration: ApplicationConfiguration | None = None):
        self.config = CONFIGURATION.get() if not configuration else configuration
        self.auth = self.config.jira.build_auth_context()
        self.auth_service = AuthService()
        self._oauth2_refresh_lock = Lock()
        self.client: JiraAPI
        self.identity_api: AsyncJiraClient | None = None
        self.client = JiraAPI(
            auth=self.auth,
            configuration=self.config,
            oauth2_token_refresher=self._refresh_oauth2_access_token,
        )
        if self.auth.auth_type == 'oauth2' and self.auth.identity_base_url is not None:
            self.identity_api = AsyncJiraClient(
                base_url=self.auth.identity_base_url,
                api_email=self.auth.api_email,
                api_token=self.auth.api_token,
                configuration=self.config,
                bearer_token=self.auth.bearer_token,
                token_refresh_callback=self._refresh_oauth2_access_token,
            )
        self.skip_users_without_email = self.config.ignore_users_without_email
        self.logger = logging.getLogger('gojeera')
        client_cache = getattr(self.client, 'cache', None)
        if client_cache is None:
            client_cache = get_cache()
            client_cache.set_profile(self._cache_profile_key())
        self.cache = client_cache
        self._inflight_requests: dict[tuple[Any, ...], _InflightRequest] = {}
        self._background_refresh_tasks: set[asyncio.Task[APIControllerResponse]] = set()
        self._cache_refresh_retry_after: dict[tuple[Any, ...], float] = {}
        self._project_pull_requests_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._project_repositories_cache: dict[str, tuple[float, list[JiraProjectRepository]]] = {}
        self._atlassian_teams_cache: tuple[float, list[dict[str, str]]] | None = None
        self._project_releases_cache: dict[
            tuple[str, int | None, str | None, str | None],
            tuple[float, list[JiraProjectRelease]],
        ] = {}
        self._project_release_page_callbacks: dict[
            tuple[Any, ...],
            list[Callable[[list[JiraProjectRelease]], Awaitable[None] | None]],
        ] = {}
        self._projects_with_releases_cache: tuple[float, list[JiraProject]] | None = None
        self._work_item_tooltip_cache: OrderedDict[str, tuple[float, tuple[str, str, str]]] = (
            OrderedDict()
        )

    async def _coalesce_request(
        self,
        key: tuple[Any, ...],
        operation: Callable[[], Coroutine[Any, Any, APIControllerResponse]],
        *,
        cancel_when_unobserved: bool = False,
    ) -> APIControllerResponse:
        inflight_requests = getattr(self, '_inflight_requests', None)
        if inflight_requests is None:
            inflight_requests = {}
            self._inflight_requests = inflight_requests

        request = inflight_requests.get(key)
        if request is None:
            request = _InflightRequest(asyncio.create_task(operation()), cancel_when_unobserved)
            inflight_requests[key] = request

            def remove_completed(_: asyncio.Task[APIControllerResponse]) -> None:
                if inflight_requests.get(key) is request:
                    inflight_requests.pop(key, None)

            request.task.add_done_callback(remove_completed)

        request.waiters += 1
        try:
            return await asyncio.shield(request.task)
        finally:
            request.waiters -= 1
            if request.cancel_when_unobserved and request.waiters == 0 and not request.task.done():
                inflight_requests.pop(key, None)
                request.task.cancel()

    def _schedule_background_refresh(
        self,
        key: tuple[Any, ...],
        operation: Callable[[], Coroutine[Any, Any, APIControllerResponse]],
    ) -> None:
        inflight_requests = getattr(self, '_inflight_requests', {})
        if key in inflight_requests:
            return
        retry_after = getattr(self, '_cache_refresh_retry_after', None)
        if retry_after is None:
            retry_after = {}
            self._cache_refresh_retry_after = retry_after
        if retry_after.get(key, 0.0) > monotonic():
            return
        task = asyncio.create_task(self._coalesce_request(key, operation))
        background_tasks = getattr(self, '_background_refresh_tasks', None)
        if background_tasks is None:
            background_tasks = set()
            self._background_refresh_tasks = background_tasks
        background_tasks.add(task)

        def remove_completed(completed_task: asyncio.Task[APIControllerResponse]) -> None:
            self._background_refresh_tasks.discard(completed_task)
            if completed_task.cancelled():
                return
            try:
                response = completed_task.result()
            except Exception:
                retry_after[key] = monotonic() + CACHE_REFRESH_FAILURE_RETRY_SECONDS
                self.logger.exception('Background cache refresh failed', extra={'cache_key': key})
                return
            if not response.success:
                retry_after[key] = monotonic() + CACHE_REFRESH_FAILURE_RETRY_SECONDS
                self.logger.debug(
                    'Background cache refresh returned an error',
                    extra={'cache_key': key, 'error': response.error},
                )
                return
            retry_after.pop(key, None)

        task.add_done_callback(remove_completed)

    @staticmethod
    def _get_transient_cache_entry(
        cache: dict[Any, tuple[float, Any]],
        key: Any,
    ) -> tuple[float, Any] | None:
        entry = cache.get(key)
        if entry is None:
            return None
        if entry[0] <= monotonic():
            cache.pop(key, None)
            return None
        cache.pop(key, None)
        cache[key] = entry
        return entry

    @staticmethod
    def _set_transient_cache_entry(
        cache: dict[Any, tuple[float, Any]],
        key: Any,
        entry: tuple[float, Any],
    ) -> None:
        cache.pop(key, None)
        cache[key] = entry
        while len(cache) > TRANSIENT_PROJECT_CACHE_MAX_ENTRIES:
            cache.pop(next(iter(cache)))

    async def _cached_or_refresh(
        self,
        key: tuple[Any, ...],
        cache_getter: Callable[[bool], Any | None],
        refresh: Callable[[], Coroutine[Any, Any, APIControllerResponse]],
    ) -> APIControllerResponse:
        cached = await run_cache_io(lambda: cache_getter(False))
        if cached is not None:
            return APIControllerResponse(result=cached)

        stale = await run_cache_io(lambda: cache_getter(True))
        if stale is not None:
            self._schedule_background_refresh(key, refresh)
            return APIControllerResponse(result=stale)

        return await self._coalesce_request(key, refresh)

    async def _fresh_cached_or_refresh(
        self,
        key: tuple[Any, ...],
        cache_getter: Callable[[], Any | None],
        refresh: Callable[[], Coroutine[Any, Any, APIControllerResponse]],
    ) -> APIControllerResponse:
        cached = await run_cache_io(cache_getter)
        if cached is not None:
            return APIControllerResponse(result=cached)
        return await self._coalesce_request(key, refresh)

    def _cache_profile_key(self) -> str:
        return f'{self.auth.cloud_id}:{self.auth.account_id}'

    def get_cached_work_item_tooltip(self, work_item_key: str) -> tuple[str, str, str] | None:
        """Return fresh tooltip data shared by every Markdown widget."""
        cache = getattr(self, '_work_item_tooltip_cache', None)
        if cache is None:
            return None

        normalized_key = work_item_key.casefold()
        cached_entry = cache.get(normalized_key)
        if cached_entry is None:
            return None
        if cached_entry[0] <= monotonic():
            cache.pop(normalized_key, None)
            return None

        cache.move_to_end(normalized_key)
        return cached_entry[1]

    def cache_work_item_tooltip(
        self,
        work_item_key: str,
        work_item_type: str,
        summary: str,
        status: str,
    ) -> None:
        """Store bounded, short-lived tooltip data for the active profile."""
        cache = getattr(self, '_work_item_tooltip_cache', None)
        if cache is None:
            cache = OrderedDict()
            self._work_item_tooltip_cache = cache

        normalized_key = work_item_key.casefold()
        cache[normalized_key] = (
            monotonic() + WORK_ITEM_TOOLTIP_CACHE_TTL_SECONDS,
            (work_item_type, summary, status),
        )
        cache.move_to_end(normalized_key)
        while len(cache) > WORK_ITEM_TOOLTIP_CACHE_MAX_ENTRIES:
            cache.popitem(last=False)

    def invalidate_work_item_tooltip(self, work_item_key: str) -> None:
        cache = getattr(self, '_work_item_tooltip_cache', None)
        if cache is not None:
            cache.pop(work_item_key.casefold(), None)

    def _refresh_oauth2_access_token(self, force: bool) -> str | None:
        with self._oauth2_refresh_lock:
            active_profile = self.config.jira.active_profile
            if not isinstance(active_profile, OAuth2AuthProfile):
                return None

            if (
                force
                or getattr(self.config.jira, 'oauth2_access_token', None) is None
                or self.auth_service.should_refresh_oauth2_access_token(active_profile)
            ):
                token_response = self.auth_service.refresh_oauth2_access_token(active_profile)
                self.config.jira.update_active_oauth2_session(
                    access_token=token_response.access_token,
                    refresh_token=token_response.refresh_token,
                    oauth2_access_token_expiration_timestamp=(
                        token_response.access_token_expiration_timestamp
                    ),
                )
                refreshed_token = token_response.access_token
            else:
                refreshed_token = (
                    self.config.jira.oauth2_access_token.get_secret_value()
                    if self.config.jira.oauth2_access_token is not None
                    else self.auth_service.get_oauth2_access_token(active_profile)
                )

        if not refreshed_token:
            return None

        if refreshed_token == self.auth.bearer_token:
            return refreshed_token

        self.auth = self.config.jira.build_auth_context()
        self.client.set_bearer_token(refreshed_token)
        if self.identity_api is not None:
            self.identity_api.set_bearer_token(refreshed_token)
        return refreshed_token

    async def close(self) -> None:
        await self.client.close()
        if self.identity_api is not None:
            await self.identity_api.close_async_client()

    async def _close_jira_api_clients(self, client: JiraAPI) -> None:
        await client.close()

    def _build_api_token_fallback_client(self) -> JiraAPI | None:
        fallback_profile = self.config.jira.api_token_fallback_profile
        if self.auth.auth_type != 'oauth2' or fallback_profile is None:
            return None

        fallback_auth = self.config.jira.build_api_token_auth_context(fallback_profile)
        return JiraAPI(auth=fallback_auth, configuration=self.config)

    @asynccontextmanager
    async def _client_with_api_token_fallback(self) -> AsyncGenerator[JiraAPI, None]:
        fallback_client = self._build_api_token_fallback_client()
        try:
            yield fallback_client or self.client
        finally:
            if fallback_client is not None:
                await self._close_jira_api_clients(fallback_client)

    def _api_token_fallback_required_response(self) -> APIControllerResponse | None:
        if self.auth.auth_type != 'oauth2':
            return None
        if self.config.jira.api_token_fallback_profile is not None:
            return None
        return APIControllerResponse(
            success=False,
            error=API_TOKEN_FALLBACK_REQUIRED_ERROR,
        )

    @staticmethod
    def _extract_exception_details(exception: Exception) -> ExceptionLogDetails:
        return shared_extract_exception_details(exception)

    @staticmethod
    def _build_log_extra(
        base: dict[str, Any] | None = None,
        exception_details: ExceptionLogDetails | None = None,
    ) -> dict[str, Any]:
        return shared_build_log_extra(base, exception_details)

    def _failed_api_response(
        self,
        exception: Exception,
        *,
        error_message: str,
        extra: dict[str, Any] | None = None,
    ) -> APIControllerResponse:
        exception_details = self._extract_exception_details(exception)
        self.logger.error(
            error_message,
            extra=self._build_log_extra(extra, exception_details),
        )
        return APIControllerResponse(success=False, error=exception_details.message)

    def _build_jira_users(self, users_data: list[dict[str, Any]]) -> list[JiraUser]:
        users: list[JiraUser] = []
        for user_data in users_data:
            email = user_data.get('emailAddress')
            if self.skip_users_without_email and not email:
                continue
            built_user = WorkItemFactory.build_jira_user(user_data)
            if built_user is not None:
                users.append(built_user)
        return users

    def _filter_and_sort_jira_users(
        self, users_data: list[dict[str, Any]], *, active: bool | None
    ) -> list[JiraUser]:
        # Match the user model's default for compact Jira user records.
        users_data = [
            item
            for item in users_data
            if item.get('accountId') and (active is None or item.get('active', True) == active)
        ]

        return sorted(
            self._build_jira_users(users_data),
            key=lambda item: item.display_name or item.account_id,
        )

    def _build_work_item_comment(self, comment_data: dict[str, Any]) -> WorkItemComment:
        return WorkItemComment(
            id=str(comment_data.get('id', '')),
            created=parse_jira_datetime(comment_data.get('created')),
            updated=parse_jira_datetime(comment_data.get('updated')),
            author=cast(JiraUser, WorkItemFactory.build_jira_user(comment_data.get('author'))),
            update_author=WorkItemFactory.build_jira_user(comment_data.get('updateAuthor')),
            body=comment_data.get('body'),
            rendered_body=comment_data.get('renderedBody'),
            jsd_public=comment_data.get('jsdPublic'),
        )

    def _build_worklog(self, worklog_data: dict[str, Any]) -> JiraWorklog:
        return JiraWorklog(
            id=str(worklog_data.get('id', '')),
            work_item_id=str(worklog_data.get('issueId', '')),
            started=parse_jira_datetime(worklog_data.get('started')),
            updated=parse_jira_datetime(worklog_data.get('updated')),
            time_spent=worklog_data.get('timeSpent'),
            time_spent_seconds=worklog_data.get('timeSpentSeconds'),
            author=WorkItemFactory.build_jira_user(worklog_data.get('author')),
            update_author=WorkItemFactory.build_jira_user(worklog_data.get('updateAuthor')),
            comment=worklog_data.get('comment'),
        )

    @staticmethod
    def _build_work_item_remote_link(remote_link_data: dict[str, Any]) -> WorkItemRemoteLink:
        return WorkItemRemoteLink(
            id=str(remote_link_data.get('id')),
            global_id=str(remote_link_data.get('globalId', '')),
            relationship=str(remote_link_data.get('relationship', '')),
            title=get_nested(remote_link_data, 'object', 'title'),
            summary=get_nested(remote_link_data, 'object', 'summary'),
            url=get_nested(remote_link_data, 'object', 'url'),
            status_resolved=get_nested(remote_link_data, 'object', 'status', 'resolved'),
        )

    @staticmethod
    def _build_project_release(release_data: dict[str, Any]) -> JiraProjectRelease:
        issues_status = release_data.get('issuesStatusForFixVersion') or {}
        return JiraProjectRelease(
            id=str(release_data.get('id', '')),
            name=str(release_data.get('name', '')),
            archived=bool(release_data.get('archived', False)),
            released=bool(release_data.get('released', False)),
            overdue=bool(release_data.get('overdue', False)),
            description=release_data.get('description'),
            start_date=release_data.get('startDate'),
            release_date=release_data.get('releaseDate'),
            todo_count=issues_status.get('toDo'),
            in_progress_count=issues_status.get('inProgress'),
            done_count=issues_status.get('done'),
            unmapped_count=issues_status.get('unmapped'),
        )

    @staticmethod
    def _build_project_repository(
        repository_data: dict[str, Any],
    ) -> JiraProjectRepository:
        return JiraProjectRepository(
            id=str(repository_data.get('id', '')),
            name=str(repository_data.get('name', '')),
            url=repository_data.get('url'),
            provider_id=repository_data.get('provider_id'),
            provider_name=repository_data.get('provider_name'),
            external_id=repository_data.get('external_id'),
            relationship_id=repository_data.get('relationship_id'),
            repository_type=repository_data.get('repository_type'),
        )

    @staticmethod
    def _normalise_repository_match_value(value: str | None) -> str | None:
        if not value:
            return None
        return value.rstrip('/').casefold()

    @classmethod
    def _repository_matches_pull_request(
        cls,
        repository: JiraProjectRepository,
        pull_request: dict[str, Any],
    ) -> bool:
        repository_values = {
            cls._normalise_repository_match_value(repository.id),
            cls._normalise_repository_match_value(repository.external_id),
            cls._normalise_repository_match_value(repository.url),
            cls._normalise_repository_match_value(repository.name),
        }
        repository_values.discard(None)

        pull_request_values = {
            cls._normalise_repository_match_value(pull_request.get('repositoryId')),
            cls._normalise_repository_match_value(pull_request.get('repositoryInternalId')),
            cls._normalise_repository_match_value(pull_request.get('repositoryUrl')),
            cls._normalise_repository_match_value(pull_request.get('repositoryName')),
            cls._normalise_repository_match_value(pull_request.get('repository_id')),
            cls._normalise_repository_match_value(pull_request.get('repository_url')),
            cls._normalise_repository_match_value(pull_request.get('repository_name')),
        }
        pull_request_values.discard(None)
        return bool(repository_values & pull_request_values)

    @staticmethod
    def _pull_request_branch_name(branch: Any) -> str | None:
        if isinstance(branch, dict):
            return branch.get('name')
        if isinstance(branch, str):
            return branch
        return None

    @staticmethod
    def _pull_request_author_name(author: Any) -> str | None:
        if isinstance(author, dict):
            return author.get('name') or author.get('displayName') or author.get('emailAddress')
        if isinstance(author, str):
            return author
        return None

    @classmethod
    def _build_repository_pull_request(
        cls,
        pull_request_data: dict[str, Any],
    ) -> JiraRepositoryPullRequest:
        return JiraRepositoryPullRequest(
            id=str(
                pull_request_data.get('id')
                or pull_request_data.get('pullRequestInternalId')
                or pull_request_data.get('url')
                or ''
            ),
            title=str(pull_request_data.get('title') or pull_request_data.get('name') or ''),
            work_item_key=str(pull_request_data.get('work_item_key') or ''),
            work_item_id=str(pull_request_data.get('work_item_id') or ''),
            status=pull_request_data.get('status'),
            url=pull_request_data.get('url'),
            author=cls._pull_request_author_name(pull_request_data.get('author')),
            repository_id=pull_request_data.get('repository_id')
            or pull_request_data.get('repositoryId')
            or pull_request_data.get('repositoryInternalId'),
            repository_name=pull_request_data.get('repository_name')
            or pull_request_data.get('repositoryName'),
            repository_url=pull_request_data.get('repository_url')
            or pull_request_data.get('repositoryUrl'),
            provider_id=pull_request_data.get('provider_id') or pull_request_data.get('providerId'),
            provider_name=pull_request_data.get('provider_name')
            or pull_request_data.get('providerName'),
            source_branch=cls._pull_request_branch_name(
                pull_request_data.get('sourceBranch') or pull_request_data.get('source_branch')
            ),
            destination_branch=cls._pull_request_branch_name(
                pull_request_data.get('destinationBranch')
                or pull_request_data.get('destination_branch')
            ),
            last_updated=pull_request_data.get('lastUpdated')
            or pull_request_data.get('updatedDate')
            or pull_request_data.get('last_updated'),
        )

    @classmethod
    def _build_pull_request_response(
        cls,
        pull_requests_data: list[dict[str, Any]],
        *,
        include_work_item_key_in_sort: bool,
    ) -> APIControllerResponse:
        pull_requests = [
            cls._build_repository_pull_request(pull_request_data)
            for pull_request_data in pull_requests_data
        ]

        def sort_key(pull_request: JiraRepositoryPullRequest) -> tuple[str, ...]:
            if include_work_item_key_in_sort:
                return (
                    pull_request.last_updated or '',
                    pull_request.work_item_key,
                    pull_request.title,
                )
            return (pull_request.last_updated or '', pull_request.title)

        pull_requests.sort(key=sort_key, reverse=True)
        return APIControllerResponse(result=pull_requests)

    @staticmethod
    def _build_project_feature(
        project_key: str, feature_data: dict[str, Any]
    ) -> JiraProjectFeature:
        return JiraProjectFeature(
            project_key=project_key,
            feature=str(feature_data.get('feature', '')),
            state=str(feature_data.get('state', '')),
            toggle_locked=bool(feature_data.get('toggleLocked', False)),
            localised_name=feature_data.get('localisedName'),
            localised_description=feature_data.get('localisedDescription'),
            image_uri=feature_data.get('imageUri'),
            prerequisites=feature_data.get('prerequisites') or [],
        )

    @staticmethod
    def _project_development_feature_enabled(features: list[JiraProjectFeature]) -> bool:
        return any(
            feature.feature in DEVELOPMENT_PROJECT_FEATURE_KEYS and feature.is_enabled
            for feature in features
        )

    @staticmethod
    def _build_work_item_transition(transition_data: dict[str, Any]) -> WorkItemTransition | None:
        if not (to_state := transition_data.get('to', {})):
            return None

        status_category = to_state.get('statusCategory', {})
        color_name = status_category.get('colorName') if status_category else None
        return WorkItemTransition(
            id=str(transition_data.get('id')),
            name=str(transition_data.get('name', '')),
            to_state=WorkItemTransitionState(
                id=str(to_state.get('id')),
                name=to_state.get('name'),
                description=to_state.get('description'),
                status_category_color=color_name,
            ),
        )

    @staticmethod
    def _resolve_remaining_time_estimate(
        time_remaining: str | None,
        current_remaining_estimate: str | None,
    ) -> str | None:
        if time_remaining and (
            not current_remaining_estimate or time_remaining != current_remaining_estimate
        ):
            return time_remaining
        return None

    @staticmethod
    def _worklog_log_context(
        *,
        time_spent: str | None,
        time_remaining: str | None,
        current_remaining_estimate: str | None,
        started: datetime | None,
        worklog_id: str | None = None,
    ) -> dict[str, Any]:
        extra: dict[str, Any] = {
            'time_spent': time_spent,
            'time_remaining': time_remaining,
            'current_remaining_estimate': current_remaining_estimate,
            'started': str(started) if started else None,
        }
        if worklog_id is not None:
            extra['worklog_id'] = worklog_id
        return extra

    def _worklog_request_kwargs(
        self,
        worklog_fields: dict[str, Any],
    ) -> dict[str, Any]:
        time_remaining = worklog_fields.get('time_remaining')
        current_remaining_estimate = worklog_fields.get('current_remaining_estimate')
        return {
            'work_item_id_or_key': worklog_fields.get('work_item_key_or_id'),
            'started': worklog_fields.get('started'),
            'time_spent': worklog_fields.get('time_spent'),
            'time_remaining': self._resolve_remaining_time_estimate(
                time_remaining, current_remaining_estimate
            ),
            'comment': worklog_fields.get('comment'),
        }

    async def _execute_void_api_operation(
        self,
        operation: Awaitable[Any],
        *,
        error_message: str,
        extra: dict[str, Any] | None = None,
    ) -> APIControllerResponse:
        try:
            await operation
        except Exception as e:
            return self._failed_api_response(e, error_message=error_message, extra=extra)
        return APIControllerResponse()

    async def _execute_result_api_operation(
        self,
        operation: Awaitable[T],
        *,
        result_builder: Callable[[T], R],
        error_message: str,
        extra: dict[str, Any] | None = None,
    ) -> APIControllerResponse:
        try:
            response = await operation
        except Exception as e:
            return self._failed_api_response(e, error_message=error_message, extra=extra)
        return APIControllerResponse(result=result_builder(response))

    @staticmethod
    def _validate_message_presence(message: str) -> APIControllerResponse | None:
        if not message:
            return APIControllerResponse(success=False, error='Missing required message.')
        return None

    async def validate_add_comment_permissions(
        self,
        work_item_key_or_id: str,
    ) -> APIControllerResponse | None:
        return await self.validate_work_item_permissions(
            work_item_key_or_id=work_item_key_or_id,
            required_permissions=['BROWSE_PROJECTS', 'ADD_COMMENTS'],
            action_name='add comments',
            error_message='Unable to validate comment permissions',
        )

    async def validate_view_watchers_permissions(
        self,
        work_item_key_or_id: str,
    ) -> APIControllerResponse | None:
        return await self.validate_work_item_permissions(
            work_item_key_or_id=work_item_key_or_id,
            required_permissions=['BROWSE_PROJECTS', 'VIEW_VOTERS_AND_WATCHERS'],
            action_name='view watchers',
            error_message='Unable to validate watcher permissions',
        )

    async def validate_work_item_permissions(
        self,
        work_item_key_or_id: str,
        required_permissions: list[str],
        *,
        action_name: str,
        error_message: str = 'Unable to validate work item permissions',
    ) -> APIControllerResponse | None:
        return await self._validate_work_item_permissions(
            work_item_key_or_id=work_item_key_or_id,
            required_permissions=required_permissions,
            action_name=action_name,
            error_message=error_message,
        )

    async def _validate_work_item_permissions(
        self,
        *,
        work_item_key_or_id: str,
        required_permissions: list[str],
        action_name: str,
        error_message: str,
    ) -> APIControllerResponse | None:
        try:
            response = await self.client.get_my_permissions(
                work_item_id_or_key=work_item_key_or_id,
                permissions=required_permissions,
            )
        except Exception as e:
            return self._failed_api_response(
                e,
                error_message=error_message,
                extra={'work_item_key_or_id': work_item_key_or_id},
            )

        permissions = response.get('permissions') if isinstance(response, dict) else None
        missing_permissions = [
            permission
            for permission in required_permissions
            if not isinstance(permissions, dict)
            or not isinstance(permissions.get(permission), dict)
            or permissions[permission].get('havePermission') is not True
        ]
        if missing_permissions:
            return APIControllerResponse(
                success=False,
                error=f'Missing required permission(s) to {action_name}: '
                + ', '.join(missing_permissions),
            )
        return None

    def _build_work_item_remote_links(
        self, response: list[dict[str, Any]]
    ) -> list[WorkItemRemoteLink]:
        return [self._build_work_item_remote_link(item) for item in response]

    def _build_work_item_watchers(self, response: dict[str, Any]) -> WorkItemWatchers:
        return WorkItemWatchers(
            is_watching=bool(response.get('isWatching', False)),
            watch_count=int(response.get('watchCount', 0) or 0),
            watchers=self._build_jira_users(response.get('watchers', [])),
        )

    @staticmethod
    def get_work_item_flagged_field(
        work_item: JiraWorkItem,
    ) -> tuple[str, dict[str, Any]] | None:
        edit_metadata = work_item.get_edit_metadata() or {}
        for field_id, field_metadata in edit_metadata.items():
            if str(field_metadata.get('name', '')).casefold() == 'flagged':
                return field_id, field_metadata
        return None

    async def get_work_item_flagged_state(self, work_item_key: str) -> APIControllerResponse:
        """Returns whether Jira considers a work item flagged."""
        # NOTE: Using a workaround to fetch flag field "reliably", in the future we
        # should try to migrate to GraphQL.
        jql_query = work_item_flagged_jql(work_item_key)
        try:
            response = await self.client.search_work_items(
                jql_query=jql_query,
                fields=['key'],
                limit=1,
            )
        except Exception as e:
            exception_details: dict = self._extract_exception_details(e)
            self.logger.error(
                'Unable to retrieve the Flagged state of the work item',
                extra={
                    'work_item_key': work_item_key,
                    'jql_query': jql_query,
                    **exception_details.get('extra', {}),
                },
            )
            return APIControllerResponse(success=False, error=exception_details.get('message'))

        return APIControllerResponse(result=bool(response.get('issues', [])))

    def _build_work_item_transitions(self, response: dict[str, Any]) -> list[WorkItemTransition]:
        transitions: list[WorkItemTransition] = []
        for transition_data in response.get('transitions', []):
            built_transition = self._build_work_item_transition(transition_data)
            if built_transition is not None:
                transitions.append(built_transition)
        return transitions

    def _build_work_item_comments(self, response: dict[str, Any]) -> PaginatedWorkItemComments:
        comments = [
            self._build_work_item_comment(comment_data)
            for comment_data in response.get('comments', [])
        ]
        return PaginatedWorkItemComments(
            comments=comments,
            max_results=int(response.get('maxResults', len(comments)) or 0),
            start_at=int(response.get('startAt', 0) or 0),
            total=int(response.get('total', len(comments)) or 0),
        )

    def _build_work_item_history_entries(
        self, response: dict[str, Any]
    ) -> list[WorkItemHistoryEntry]:
        history: list[WorkItemHistoryEntry] = []
        for history_data in response.get('values', []):
            history.append(
                WorkItemHistoryEntry(
                    id=str(history_data.get('id', '')),
                    author=WorkItemFactory.build_jira_user(history_data.get('author')),
                    created=parse_jira_datetime(history_data.get('created')),
                    changes=[
                        WorkItemHistoryChange(
                            field=str(change_data.get('field') or change_data.get('fieldId') or ''),
                            from_value=change_data.get('fromString') or change_data.get('from'),
                            to_value=change_data.get('toString') or change_data.get('to'),
                        )
                        for change_data in history_data.get('items', [])
                    ],
                )
            )
        return sorted(
            history,
            key=lambda item: item.created or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )

    def _build_work_item_history(self, response: dict[str, Any]) -> PaginatedWorkItemHistory:
        return PaginatedWorkItemHistory(
            entries=self._build_work_item_history_entries(response),
            max_results=int(response.get('maxResults', 0) or 0),
            start_at=int(response.get('startAt', 0) or 0),
            is_last=bool(response.get('isLast', True)),
        )

    def _server_information_error_response(self, error: Exception) -> APIControllerResponse:
        exception_details: dict = self._extract_exception_details(error)
        self.logger.error(
            'Unable to retrieve information of the Jira server',
            extra=exception_details.get('extra'),
        )
        return APIControllerResponse(success=False, error=exception_details.get('message'))
