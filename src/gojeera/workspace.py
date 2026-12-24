from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date
import logging
from typing import TYPE_CHECKING, Any, cast

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.reactive import Reactive, reactive
from textual.widget import Widget
from textual.widgets import Button, Input, Select, Static, TabPane
from textual.worker import Worker

from gojeera.components.search.unified_search import UnifiedSearchBar
from gojeera.components.work_item.work_item_summary import WorkItemSummary
from gojeera.internal.jira.controller import APIController
from gojeera.internal.jira.reference import (
    WorkItemNavigationTarget,
)
from gojeera.internal.models.atlassian import AtlassianContext
from gojeera.internal.models.work_items import WorkItemSearchResult
from gojeera.internal.store.cache import get_cache, run_cache_io
from gojeera.internal.store.config import CONFIGURATION
from gojeera.utils.jira.urls import (
    build_external_url_for_attachment,
)
from gojeera.widgets.layout.extended_footer import ExtendedFooter
from gojeera.widgets.navigation.binding_provider import (
    register_binding_in_command_palette,
)
from gojeera.widgets.navigation.extended_jumper import ExtendedJumper, set_jump_mode
from gojeera.widgets.navigation.extended_tabbed_content import ExtendedTabbedContent
from gojeera.widgets.search.work_item_search_results_scroll import (
    WorkItemSearchResultsScroll,
)
from gojeera.widgets.search.work_items_container import WorkItemsContainer

if TYPE_CHECKING:
    from gojeera.app import JiraApp
    from gojeera.components.work_item.work_item_attachments import WorkItemAttachmentsWidget
    from gojeera.components.work_item.work_item_comments import WorkItemCommentsWidget
    from gojeera.components.work_item.work_item_description import WorkItemInfoContainer
    from gojeera.components.work_item.work_item_development import WorkItemDevelopmentWidget
    from gojeera.components.work_item.work_item_fields import WorkItemFields, WorkItemUpdated
    from gojeera.components.work_item.work_item_history import WorkItemHistoryWidget
    from gojeera.components.work_item.work_item_information import WorkItemInformation
    from gojeera.components.work_item.work_item_related_work_items import RelatedWorkItemsWidget
    from gojeera.components.work_item.work_item_subtasks import WorkItemChildWorkItemsWidget
    from gojeera.components.work_item.work_item_web_links import WorkItemRemoteLinksWidget
    from gojeera.internal.jira.controller import APIControllerResponse
    from gojeera.internal.models.jira import JiraMyselfInfo
    from gojeera.internal.models.work_items import (
        JiraWorkItemSearchResponse,
    )

DEFERRED_COUNT_TAB_IDS = frozenset(
    {
        'tab-subtasks',
        'tab-links',
        'tab-comments',
        'tab-development',
        'tab-history',
    }
)
DEFERRED_COUNT_BADGE = '…'
COMMENTS_PAGE_SIZE = 50
WORK_ITEM_WORKLOG_BINDINGS = [
    Binding(
        key='ctrl+l',
        action='view_worklog',
        description='Worklog',
        tooltip='View work logs',
        show=True,
    ),
    Binding(
        key='ctrl+t',
        action='log_work',
        description='Log Work',
        tooltip='Log work time',
        show=True,
    ),
]


@dataclass(frozen=True, slots=True)
class _PreparedSearch:
    api: APIController
    criteria: dict[str, Any]
    arguments: dict[str, Any]


class SearchWorkspace(App):
    """Workspace behavior hosted directly on the application."""

    atlassian_context: AtlassianContext
    is_loading: Reactive[bool] = reactive(False, always_update=True)
    BINDINGS = [
        Binding(
            key='ctrl+j',
            action='search',
            description='Search',
            tooltip='Search items by search criteria',
        ),
        Binding(
            key='ctrl+o',
            action='open_contextual_browser_target',
            description='Browse',
            show=False,
            priority=True,
        ),
        Binding(
            key='ctrl+e',
            action='edit_work_item_info',
            description='Edit Info',
            tooltip='Edit summary and description',
            show=True,
        ),
        Binding(
            key='ctrl+r',
            action='reload_loaded_work_item',
            description='Reload',
            tooltip='Reload the active work item',
            show=True,
        ),
        Binding(
            key='ctrl+s',
            action='apply_changes',
            description='Apply Changes',
            tooltip='Apply pending field changes',
            show=True,
        ),
        Binding(
            key='ctrl+z',
            action='discard_changes',
            description='Discard Changes',
            tooltip='Discard pending field changes',
            show=True,
        ),
        *WORK_ITEM_WORKLOG_BINDINGS,
        register_binding_in_command_palette(
            Binding(
                key='ctrl+backslash',
                action='show_overlay',
                description='Jump',
                tooltip='Jump between widgets',
                show=False,
            )
        ),
        Binding(
            key='ctrl+n',
            action='create_work_item',
            description='Create Work Item',
            show=True,
            id='create_work_item',
            tooltip='Create Work Item',
        ),
        Binding(
            key='[',
            action='previous_detail_tab',
            description='Previous Tab',
            show=False,
        ),
        Binding(
            key=']',
            action='next_detail_tab',
            description='Next Tab',
            show=False,
        ),
    ]

    def _init_workspace(
        self,
        api: APIController,
        project_key: str | None = None,
        assignee: str | None = None,
        jql_filter_label: str | None = None,
        work_item_key: str | None = None,
        focus_item_on_startup: int | None = None,
        user_info: JiraMyselfInfo | None = None,
    ) -> None:
        del project_key
        self.api = api
        self.atlassian_context.user_info = user_info
        self.available_users: list[tuple[str, str]] = []
        self.initial_work_item_key = work_item_key
        self.initial_assignee = assignee
        self.initial_jql_filter_label: str | None = jql_filter_label
        self.focus_item_on_startup = focus_item_on_startup
        self.logger = logging.getLogger('gojeera')
        self.current_loaded_work_item_key: str | None = None
        self.active_sub_command_palette_id: str | None = None
        self.focused_work_item_link_key: str | None = None
        self._pending_work_item_navigation_target: WorkItemNavigationTarget | None = None
        self._active_search_data: dict | None = None
        self._active_search_term: str | None = None
        self._prepared_search: _PreparedSearch | None = None
        self._pending_search_count_task: asyncio.Task[APIControllerResponse] | None = None
        self._active_work_item_load_key: str | None = None
        self._comments_loading_worker: Worker | None = None
        self._subtasks_loading_worker: Worker | None = None
        self._comments_loaded_work_item_key: str | None = None
        self._comments_next_offset = 0
        self._loaded_comments = []
        self._comments_total = 0
        self._subtasks_loaded_work_item_key: str | None = None
        self._pending_detail_count_tabs: set[str] = set()
        self._pending_screen_types: set[type[object]] = set()
        self._information_panel: WorkItemInformation | None = None
        self._fields_panel: WorkItemFields | None = None
        self._work_item_details_mounted = False
        self._work_item_details_mount_lock = asyncio.Lock()
        self._detail_count_watchers_registered = False
        self._bindings_refresh_scheduled = False

    def request_bindings_refresh(self) -> None:
        """Coalesce footer binding recomposition requests into one UI refresh."""
        if not CONFIGURATION.get().show_footer or self._bindings_refresh_scheduled:
            return
        self._bindings_refresh_scheduled = True
        self.call_after_refresh(self._flush_bindings_refresh)

    def _flush_bindings_refresh(self) -> None:
        self._bindings_refresh_scheduled = False
        if CONFIGURATION.get().show_footer:
            self.refresh_bindings()

    def set_focus(
        self,
        widget,
        scroll_visible: bool = True,
        from_app_focus: bool = False,
    ) -> None:
        self.screen.set_focus(widget, scroll_visible, from_app_focus=from_app_focus)
        self._sync_jump_targets()

    def _sync_jump_targets(self) -> None:
        if not CONFIGURATION.get().jumper.enabled:
            return
        search_results_container = self.query_one('#search-results-container', WorkItemsContainer)
        search_results_list = self.search_results_list
        set_jump_mode(
            search_results_container,
            None if self.focused is search_results_list else 'focus',
        )

    @property
    def tabs(self) -> ExtendedTabbedContent:
        return self.query_one('#tabs-information', ExtendedTabbedContent)

    @property
    def mounted_information_panel(self) -> WorkItemInformation | None:
        panel = self._information_panel
        return panel if panel is not None and panel.is_mounted else None

    @property
    def information_panel(self) -> WorkItemInformation:
        if self._information_panel is None:
            from gojeera.components.work_item.work_item_information import (
                WorkItemInformation,
            )

            self._information_panel = WorkItemInformation()
            self._information_panel.can_focus = False
        return self._information_panel

    @property
    def fields_panel(self) -> WorkItemFields:
        if self._fields_panel is None:
            from gojeera.components.work_item.work_item_fields import WorkItemFields

            self._fields_panel = WorkItemFields()
            self._fields_panel.disabled = True
            self._fields_panel.display = False
        return self._fields_panel

    @property
    def search_results_list(self) -> WorkItemSearchResultsScroll:
        return self.query_one(WorkItemSearchResultsScroll)

    @property
    def search_results_container(self) -> WorkItemsContainer:
        return self.query_one(WorkItemsContainer)

    @property
    def work_item_fields_widget(self) -> WorkItemFields:
        return self.fields_panel

    @property
    def work_item_comments_widget(self) -> WorkItemCommentsWidget:
        return cast('WorkItemCommentsWidget', self.query_one('#work_item_comments'))

    @property
    def related_work_items_widget(self) -> RelatedWorkItemsWidget:
        return cast('RelatedWorkItemsWidget', self.query_one('#related_work_items'))

    @property
    def work_item_info_container(self) -> WorkItemInfoContainer:
        return cast('WorkItemInfoContainer', self.query_one('#work_item_description_container'))

    @property
    def work_item_remote_links_widget(self) -> WorkItemRemoteLinksWidget:
        return cast('WorkItemRemoteLinksWidget', self.query_one('#work_item_remote_links'))

    @property
    def work_item_child_work_items_widget(self) -> WorkItemChildWorkItemsWidget:
        return cast('WorkItemChildWorkItemsWidget', self.query_one('#workitem_subtasks'))

    @property
    def work_item_attachments_widget(self) -> WorkItemAttachmentsWidget:
        return cast('WorkItemAttachmentsWidget', self.query_one('#attachments'))

    @property
    def work_item_history_widget(self) -> WorkItemHistoryWidget:
        return cast('WorkItemHistoryWidget', self.query_one('#work_item_history'))

    @property
    def work_item_development_widget(self) -> WorkItemDevelopmentWidget:
        return cast(
            'WorkItemDevelopmentWidget',
            self.query_one('#work-item-development'),
        )

    @property
    def unified_search_bar(self) -> UnifiedSearchBar:
        return self.query_one(UnifiedSearchBar)

    @property
    def unified_search_mode_selector(self) -> Select:
        return self.query_one('#search-mode-selector', expect_type=Select)

    @property
    def unified_search_input(self) -> Input:
        return self.query_one('#unified-search-input', expect_type=Input)

    @property
    def unified_search_button(self) -> Button:
        return self.query_one('#unified-search-button', expect_type=Button)

    @property
    def details_container(self) -> Vertical:
        return self.query_one('#details-container', expect_type=Vertical)

    @property
    def details_breadcrumb_row(self) -> Vertical:
        return self.query_one('#details-breadcrumb-row', Vertical)

    @property
    def details_tabs_row(self) -> Horizontal:
        return self.query_one('#details-tabs-row', Horizontal)

    @property
    def details_content_row(self) -> Horizontal:
        return self.query_one('#details-content-row', Horizontal)

    def compose(self) -> ComposeResult:
        if CONFIGURATION.get().jumper.enabled:
            yield ExtendedJumper(keys=CONFIGURATION.get().jumper.keys)
        with Vertical(id='main-container'):
            yield UnifiedSearchBar(api=self.api, id='unified-search-bar')
            with Horizontal(id='three-split-layout', classes='-search-inactive'):
                yield WorkItemsContainer(id='search-results-container')
                with Vertical(id='details-container'):
                    with Vertical(id='details-breadcrumb-row') as breadcrumb_row:
                        breadcrumb_row.display = False
                        header_summary = WorkItemSummary(widget_id='details-work-item-summary')
                        header_summary.display = False
                        yield header_summary
                    with Horizontal(id='details-tabs-row') as tabs_row:
                        tabs_row.display = False
                        with ExtendedTabbedContent(
                            id='tabs-information',
                            external_content=True,
                            disabled=True,
                        ):
                            with TabPane('Description', id='tab-description'):
                                pass
                            with TabPane('Attachments', id='tab-attachments'):
                                pass
                            with TabPane('Subtasks', id='tab-subtasks'):
                                pass
                            with TabPane('Related Items', id='tab-related'):
                                pass
                            with TabPane('Web Links', id='tab-links'):
                                pass
                            with TabPane('Comments', id='tab-comments'):
                                pass
                            with TabPane('Development', id='tab-development'):
                                pass
                            with TabPane('History', id='tab-history'):
                                pass

                    yield Horizontal(id='details-content-row')
                    with Horizontal(id='details-footer-row') as footer_row:
                        footer_row.display = False
                        footer_label = Static(
                            '⚠ Pending changes', id='details-pending-changes-label'
                        )
                        footer_label.display = False
                        yield footer_label
        yield ExtendedFooter(show_command_palette=False)

    @property
    def ready_work_item_key(self) -> str | None:
        if self.is_loading:
            return None
        return self.current_loaded_work_item_key

    @property
    def is_work_item_ready(self) -> bool:
        return self.ready_work_item_key is not None

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == 'clear_search':
            return self.search_results_container.search_active
        if action == 'unload_work_item':
            return self.is_work_item_ready
        if action == 'edit_work_item_info':
            return self.is_work_item_ready
        if action == 'reload_loaded_work_item':
            return self.is_work_item_ready
        if action == 'new_comment':
            return self.is_work_item_ready and self.work_item_comments_widget.can_add_comment
        if action in ('view_worklog', 'log_work'):
            return self.is_work_item_ready
        if action in ('apply_changes', 'discard_changes'):
            return self.is_work_item_ready and self.work_item_fields_widget.has_pending_changes
        if action == 'go_to_parent_work_item':
            if not self.is_work_item_ready:
                return False
            work_item = self.information_panel.work_item
            return bool(work_item and work_item.parent_key.strip())
        return super().check_action(action, parameters)

    async def _ensure_work_item_details_mounted(self) -> None:
        if self._work_item_details_mounted:
            return

        async with self._work_item_details_mount_lock:
            if self._work_item_details_mounted:
                return

            information_panel = self.information_panel
            fields_panel = self.fields_panel
            from gojeera.components.work_item.work_item_breadcrumb import WorkItemBreadcrumb

            await self.details_breadcrumb_row.mount(
                WorkItemBreadcrumb(),
                before='#details-work-item-summary',
            )
            await self.details_content_row.mount(information_panel, fields_panel)
            self._work_item_details_mounted = True
            self._register_detail_count_watchers()

    def _register_detail_count_watchers(self) -> None:
        if self._detail_count_watchers_registered:
            return

        self.watch(
            self.work_item_attachments_widget, 'displayed_count', self._update_attachments_tab_title
        )
        self.watch(
            self.work_item_child_work_items_widget,
            'displayed_count',
            self._update_subtasks_tab_title,
        )
        self.watch(
            self.related_work_items_widget, 'displayed_count', self._update_related_tab_title
        )
        self.watch(
            self.work_item_remote_links_widget, 'displayed_count', self._update_links_tab_title
        )
        self.watch(
            self.work_item_comments_widget, 'displayed_count', self._update_comments_tab_title
        )
        self.watch(
            self.work_item_development_widget,
            'displayed_count',
            self._update_development_tab_title,
        )
        self.watch(self.work_item_history_widget, 'displayed_count', self._update_history_tab_title)
        self._detail_count_watchers_registered = True

    def set_authenticated_user(self, user_info: JiraMyselfInfo) -> None:
        self.atlassian_context.user_info = user_info
        self._notify_profile_is_ready(user_info.account_id)

    def _notify_profile_is_ready(self, account_id: str) -> None:
        self.unified_search_bar.post_message(self.unified_search_bar.ProfileIsReady(account_id))

    def _update_attachments_tab_title(self, count: int) -> None:
        self._update_information_tab_badge('tab-attachments', count)

    def _update_subtasks_tab_title(self, count: int) -> None:
        self._update_information_tab_badge('tab-subtasks', count)

    def _update_related_tab_title(self, count: int) -> None:
        self._update_information_tab_badge('tab-related', count)

    def _update_links_tab_title(self, count: int) -> None:
        self._update_information_tab_badge('tab-links', count)

    def _update_comments_tab_title(self, count: int) -> None:
        if (
            self.current_loaded_work_item_key
            and 'tab-comments' not in self._pending_detail_count_tabs
        ):
            count = max(count, self._comments_total)
        self._update_information_tab_badge('tab-comments', count)

    def comments_for_work_item(self, work_item_key: str | None) -> WorkItemCommentsWidget | None:
        """Find the matching list even if a saved comment's original row has been removed."""
        from gojeera.components.work_item.work_item_comments import WorkItemCommentsWidget

        widget = self.query_one_optional(WorkItemCommentsWidget)
        if widget is None or widget.work_item_key != work_item_key:
            return None
        return widget

    def adjust_loaded_comment_total(self, work_item_key: str, delta: int) -> None:
        if (
            self.current_loaded_work_item_key != work_item_key
            or 'tab-comments' in self._pending_detail_count_tabs
        ):
            return
        self._comments_total = max(0, self._comments_total + delta)
        self.mark_detail_tab_count_loaded('tab-comments', self._comments_total)

    def _update_development_tab_title(self, count: int) -> None:
        self._update_information_tab_badge('tab-development', count)

    def _update_history_tab_title(self, count: int) -> None:
        self._update_information_tab_badge('tab-history', count)

    def _update_information_tab_badge(self, tab_id: str, count: int) -> None:
        if tab_id in self._pending_detail_count_tabs:
            badge: int | str = DEFERRED_COUNT_BADGE
        elif count == 0:
            badge = '0'
        else:
            badge = count
        self.tabs.set_tab_badge(tab_id, badge)

    def _mark_detail_tab_count_pending(self) -> None:
        self._pending_detail_count_tabs = set(DEFERRED_COUNT_TAB_IDS)
        for tab_id in DEFERRED_COUNT_TAB_IDS:
            self.tabs.set_tab_badge(tab_id, DEFERRED_COUNT_BADGE)

    def mark_detail_tab_count_loaded(self, tab_id: str, count: int) -> None:
        self._pending_detail_count_tabs.discard(tab_id)
        self._update_information_tab_badge(tab_id, count)

    def _hide_development_tab(self) -> None:
        self.tabs.hide_tab('tab-development')
        self.work_item_development_widget.work_item = None

    def navigate_to_attachment(self, filename: str) -> None:
        self.tabs.active = 'tab-attachments'
        if not filename:
            return
        found = self.work_item_attachments_widget.focus_attachment_by_filename(filename)
        if not found and self.current_loaded_work_item_key:
            self.notify(
                f'Attachment "{filename}" was not found in the attachments tab.',
                severity='warning',
                title=self.current_loaded_work_item_key,
            )

    def open_attachment_in_browser_by_filename(self, filename: str) -> None:
        attachments = self.work_item_attachments_widget.attachments or []
        attachment = next((item for item in attachments if item.filename == filename), None)
        current_loaded_work_item_key = self.current_loaded_work_item_key or ''
        if attachment is None:
            self.notify(
                f'Attachment "{filename}" was not found.',
                severity='warning',
                title=current_loaded_work_item_key,
            )
            return

        if current_loaded_work_item_key:
            self.notify(
                'Opening attachment in the browser...',
                title=current_loaded_work_item_key,
            )

        app = cast('JiraApp', self.app)
        if url := build_external_url_for_attachment(attachment.id, attachment.filename, app):
            app.open_url(url)

    def _get_hovered_attachment_filename(self) -> str | None:
        for paragraph in self.query('ExtendedMarkdownParagraph'):
            filename = getattr(paragraph, '_focused_attachment_filename', None)
            if filename:
                return filename
        return None

    async def on_work_item_updated(self, message: WorkItemUpdated) -> None:
        # A save can finish while the results pane is being unmounted.
        results = self.query_one_optional(WorkItemSearchResultsScroll)
        if results is not None:
            await results.update_work_item_in_list(message.work_item)

    async def _search_work_items(
        self,
        next_page_token: str | None = None,
        calculate_total: bool = True,
        search_term: str | None = None,
        page: int | None = None,
        search_data: dict | None = None,
        reuse_prepared_search: bool = False,
    ) -> WorkItemSearchResult:
        del page
        effective_search_data = search_data or self.unified_search_bar.get_search_data()
        mode = effective_search_data.get('mode', 'basic')

        search_field_status: int | None = None
        search_field_created_from: date | None = None
        search_field_created_until: date | None = None
        search_field_assignee: str | None = None
        search_field_work_item_type: int | None = None
        project_key: str | None = None
        jql_expression: str | None = None
        order_by: str | None = None

        if mode == 'basic':
            project_key = effective_search_data.get('project')
            search_field_assignee = effective_search_data.get('assignee')

            work_item_type_str = effective_search_data.get('type')
            search_field_work_item_type = (
                int(work_item_type_str)
                if work_item_type_str and work_item_type_str != Select.NULL
                else None
            )
            status_str = effective_search_data.get('status')
            search_field_status = (
                int(status_str) if status_str and status_str != Select.NULL else None
            )

            if project_key == Select.NULL:
                project_key = None
            if search_field_assignee == Select.NULL:
                search_field_assignee = None
        elif mode in ('text', 'jql'):
            jql_expression = effective_search_data.get('jql')

        if mode in ('basic', 'text'):
            order_by = self.search_results_container.controls.current_order_by

        jql_query: str | None = self._build_jql_query(
            search_term=search_term,
            jql_expression=jql_expression,
            use_advance_search=CONFIGURATION.get().enable_advanced_full_text_search,
        )

        if (
            mode == 'basic'
            and not jql_query
            and not any(
                [
                    project_key,
                    search_field_assignee,
                    search_field_work_item_type,
                    search_field_status,
                ]
            )
        ):
            jql_query = f'created >= -30d order by {order_by or "created DESC"}'
        elif order_by:
            jql_query = self._append_order_by(jql_query, order_by)

        search_api_kwargs: dict[str, Any] = {
            'project_key': project_key,
            'created_from': search_field_created_from,
            'created_until': search_field_created_until,
            'status': search_field_status,
            'assignee': search_field_assignee,
            'work_item_type': search_field_work_item_type,
            'jql_query': jql_query,
        }
        api = self.api
        prepared = self._prepared_search if reuse_prepared_search else None
        if prepared is None or prepared.api is not api or prepared.criteria != search_api_kwargs:
            self._prepared_search = None
            preparation = await api.prepare_work_item_search(**search_api_kwargs)
            if not preparation.success or preparation.result is None:
                self.notify(
                    preparation.error or 'JQL validation failed',
                    severity='warning',
                )
                return WorkItemSearchResult(total=0, start=0, end=0, response=None)
            prepared = _PreparedSearch(api, search_api_kwargs, preparation.result)

        search_request = api.search_work_items(
            **search_api_kwargs,
            search_in_active_sprint=False,
            next_page_token=next_page_token,
            limit=CONFIGURATION.get().search_results_per_page,
            prepared_search_kwargs=prepared.arguments,
        )
        self._pending_search_count_task = None
        if calculate_total:
            self._pending_search_count_task = asyncio.create_task(
                api.count_work_items(
                    **search_api_kwargs,
                    prepared_search_kwargs=prepared.arguments,
                )
            )
        response = await search_request

        if not response.success or response.result is None:
            self._cancel_pending_search_count()
            error_message = (
                response.error
                if response.error
                else 'There was an error while performing the search'
            )
            self.notify(
                error_message,
                severity='error',
            )
            return WorkItemSearchResult(total=0, start=0, end=0, response=None)

        if jql_query:
            if calculate_total:
                self._record_recent_search(jql_query, mode)

        self._prepared_search = prepared
        result: JiraWorkItemSearchResponse = response.result
        estimated_total_work_items: int = 0
        total_is_fresh = False
        counting = self._completed_pending_search_count()
        if counting is not None:
            if counting.success and counting.result is not None:
                estimated_total_work_items = counting.result
                total_is_fresh = True
            else:
                estimated_total_work_items = 0

                count_error = (
                    counting.error
                    if counting.error
                    else 'Failed to calculate the number of work items'
                )
                self.notify(
                    count_error,
                    title='Work Items Search',
                    severity='warning',
                )

        work_item_count = len(result.work_items)
        return WorkItemSearchResult(
            response=result,
            total=estimated_total_work_items if estimated_total_work_items else 0,
            total_is_fresh=total_is_fresh,
            start=1 if work_item_count else 0,
            end=work_item_count,
        )

    def _cancel_pending_search_count(self) -> None:
        count_task = self._pending_search_count_task
        self._pending_search_count_task = None
        if count_task is not None and not count_task.done():
            count_task.cancel()

    def _completed_pending_search_count(self) -> APIControllerResponse | None:
        count_task = self._pending_search_count_task
        if count_task is None or not count_task.done() or count_task.cancelled():
            return None
        self._pending_search_count_task = None
        return count_task.result()

    async def _publish_pending_search_count(
        self,
        count_task: asyncio.Task[APIControllerResponse],
    ) -> None:
        try:
            counting = await count_task
        except asyncio.CancelledError:
            return

        if self._pending_search_count_task is not count_task:
            return
        self._pending_search_count_task = None

        if not counting.success or counting.result is None:
            self.notify(
                counting.error or 'Failed to calculate the number of work items',
                title='Work Items Search',
                severity='warning',
            )
            return

        total = int(counting.result)
        page_size = CONFIGURATION.get().search_results_per_page
        self.search_results_list.total_pages = max(1, (total + page_size - 1) // page_size)
        pagination = self.search_results_container.pagination or {}
        self.search_results_container.pagination = {
            'total': total,
            'current_page_number': pagination.get(
                'current_page_number', self.search_results_list.page
            ),
        }

    @staticmethod
    def _build_jql_query(
        search_term: str | None = None,
        jql_expression: str | None = None,
        use_advance_search: bool = False,
    ) -> str | None:
        if search_term:
            if use_advance_search:
                return f'text ~ "{search_term}"'
            return f'summary ~ "{search_term}" OR description ~ "{search_term}"'
        elif jql_expression:
            return jql_expression
        return None

    @staticmethod
    def _append_order_by(jql_query: str | None, order_by: str) -> str:
        stripped_order_by = order_by.strip()
        if not stripped_order_by:
            return jql_query or ''
        if not jql_query:
            return f'ORDER BY {stripped_order_by}'
        if ' order by ' in f' {jql_query.lower()} ':
            return jql_query
        return f'{jql_query} ORDER BY {stripped_order_by}'

    def _record_recent_search(self, jql: str, source_mode: str | None) -> None:
        self.run_worker(
            run_cache_io(lambda: get_cache().add_recent_search(jql, source_mode)),
            exclusive=False,
            group='store-recent-search',
        )

    async def _search_single_work_item(self, work_item_key: str) -> WorkItemSearchResult:
        response: APIControllerResponse = await self.api.get_work_item(
            work_item_id_or_key=work_item_key, fields=['summary', 'status', 'issuetype', 'parent']
        )
        if not response.success:
            self.notify(
                response.error or 'Unable to fetch the given work item',
                title='Work Items Search',
                severity='error',
            )
            return WorkItemSearchResult(total=0, start=0, end=0, response=None)
        if not response.result:
            self.notify(
                f'The selected work item {work_item_key} was not found',
                title='Work Items Search',
                severity='error',
            )
            return WorkItemSearchResult(total=0, start=0, end=0, response=None)
        total = len(response.result.work_items or [])
        return WorkItemSearchResult(
            response=response.result,
            total=total,
            total_is_fresh=True,
            start=total,
            end=total,
        )

    async def search_work_items(
        self,
        next_page_token: str | None = None,
        search_term: str | None = None,
        page: int | None = None,
        search_data: dict | None = None,
        use_active_search: bool = False,
        recalculate_total: bool = False,
    ) -> None:
        results: WorkItemSearchResult
        list_view = self.search_results_list

        try:
            effective_search_data = search_data
            if use_active_search:
                effective_search_data = self._active_search_data
                if search_term is None:
                    search_term = self._active_search_term

            if effective_search_data is None:
                effective_search_data = self.unified_search_bar.get_search_data()

            mode = effective_search_data.get('mode')
            work_item_key = (
                effective_search_data.get('work_item_key', '').strip() if mode == 'basic' else ''
            )

            jql = self._freeform_search_query(effective_search_data)
            if jql is not None and not jql:
                self._notify_missing_search_query()
                if use_active_search:
                    self._restore_active_search_pagination(list_view)
                return

            if work_item_key and self.current_loaded_work_item_key == work_item_key:
                if self.focused is not list_view and list_view.work_item_search_results is not None:
                    list_view.focus()
                return

            self.begin_search_request(page_number=page, show_pagination=use_active_search)

            if work_item_key:
                self._prepared_search = None
                results = await self._search_single_work_item(work_item_key)
            else:
                results = await self._search_work_items(
                    next_page_token=next_page_token,
                    calculate_total=not use_active_search or recalculate_total,
                    search_term=search_term,
                    page=page,
                    search_data=effective_search_data,
                    reuse_prepared_search=use_active_search and not recalculate_total,
                )

            if results.response is None and use_active_search:
                self._restore_active_search_pagination(list_view)

            if not use_active_search and results.response is not None:
                self.unified_search_bar.record_current_search_history()

            if use_active_search and page is not None and results.response is not None:
                list_view.page = page
                list_view.cancel_page_request()

            if not use_active_search and results.response is not None:
                list_view.clear_loaded_work_item()

            if results.response is not None or not use_active_search:
                list_view.work_item_search_results = results.response
            if (
                not use_active_search
                and results.response is not None
                and results.response.work_items
            ):
                list_view.request_focus_after_render()

            self._active_search_data = effective_search_data
            self._active_search_term = search_term

            previous_total = (self.search_results_container.pagination or {}).get('total', 0)
            total_is_fresh = getattr(results, 'total_is_fresh', False)
            effective_total = (
                results.total if total_is_fresh else previous_total if use_active_search else 0
            )
            total_pages = list_view.total_pages if use_active_search else 1
            if total_is_fresh and (not use_active_search or recalculate_total):
                page_size = CONFIGURATION.get().search_results_per_page
                total_pages = max(1, (effective_total + page_size - 1) // page_size)

            list_view.total_pages = total_pages

            self.search_results_container.pagination = {
                'total': effective_total,
                'current_page_number': self.search_results_list.page,
            }

            count_task = self._pending_search_count_task
            if count_task is not None:
                if count_task.done():
                    await self._publish_pending_search_count(count_task)
                else:
                    self.run_worker(
                        self._publish_pending_search_count(count_task),
                        exclusive=True,
                        group='search_count',
                    )
        finally:
            self.end_search_request()

    @on(Button.Pressed, '#unified-search-button')
    async def handle_unified_search_button(self) -> None:
        if self.is_search_request_in_progress:
            return

        await self.action_search()

    def action_clear_search(self) -> None:
        if self.is_search_request_in_progress:
            return

        self._cancel_pending_search_count()
        self._active_search_data = None
        self._active_search_term = None
        self._prepared_search = None
        self.search_results_container.clear_search()

        if self.focused is self.search_results_list:
            self.query_one('#unified-search-bar', UnifiedSearchBar).focus()

    def action_focus_search_results_page_input(self) -> None:
        container = self.search_results_container
        if (
            not container.search_active
            or not container.results_loaded
            or container.is_loading
            or not container.page_input.display
            or container.page_input.disabled
        ):
            return
        container.page_input.focus()

    def action_switch_search_mode(self, mode: str) -> None:
        self.unified_search_bar.action_switch_search_mode(mode)

    async def action_run_recent_search(self, jql: str) -> None:
        normalized_jql = jql.strip()
        if not normalized_jql:
            return

        self.unified_search_bar.mode_selector.value = 'jql'
        self.unified_search_bar.search_mode = 'jql'
        self.unified_search_bar._update_mode_display('jql')
        self.unified_search_bar.unified_input.value = normalized_jql
        await self.action_search()

    async def action_run_jql_filter(self, expression: str) -> None:
        await self.action_run_recent_search(expression)

    def _is_any_select_expanded(self) -> bool:
        for widget in self.query(Widget):
            if isinstance(widget, Select) and widget.expanded:
                return True
            if getattr(widget, 'blocks_global_actions_when_expanded', False) and getattr(
                widget, 'expanded', False
            ):
                return True
        return False

    @staticmethod
    def _normalize_search_value(value: Any) -> Any:
        if value == Select.NULL:
            return None
        if isinstance(value, str):
            return value.strip()
        return value

    @staticmethod
    def _freeform_search_query(search_data: dict[str, Any]) -> str | None:
        mode = search_data.get('mode')
        if mode not in ('text', 'jql'):
            return None
        return str(search_data.get('jql') or '').strip()

    def _notify_missing_search_query(self) -> None:
        self.notify(
            'Please enter a search term or JQL query',
            severity='warning',
        )

    def _normalize_search_data(self, search_data: dict[str, Any] | None) -> dict[str, Any]:
        if not search_data:
            return {}
        return {key: self._normalize_search_value(value) for key, value in search_data.items()}

    def _is_same_active_search(self, search_term: str | None = None) -> bool:
        if (
            self._active_search_data is None
            or self.search_results_list.work_item_search_results is None
        ):
            return False
        current_search_data = self._normalize_search_data(self.unified_search_bar.get_search_data())
        active_search_data = self._normalize_search_data(self._active_search_data)
        current_search_term = self._normalize_search_value(search_term)
        active_search_term = self._normalize_search_value(self._active_search_term)
        return (
            current_search_data == active_search_data and current_search_term == active_search_term
        )

    def _rerun_active_search(self) -> None:
        requested_page = 1
        self.search_results_list.page = requested_page
        self.search_results_list.cancel_page_request()
        self.search_results_list.reset_viewport()
        next_page_token = self.search_results_list.token_by_page.get(requested_page)
        self._start_search_page(
            page_number=requested_page,
            next_page_token=next_page_token,
            use_active_search=True,
            recalculate_total=True,
        )

    async def action_show_overlay(self) -> None:
        if not CONFIGURATION.get().jumper.enabled:
            return

        if self._is_any_select_expanded():
            return

        jumper = self.query_one(ExtendedJumper)
        jumper.show()

    async def action_search(self, search_term: str | None = None) -> None:
        if self._is_any_select_expanded() or self.is_search_request_in_progress:
            return

        current_search_data = self.unified_search_bar.get_search_data()
        if (
            current_jql := self._freeform_search_query(current_search_data)
        ) is not None and not current_jql:
            self._notify_missing_search_query()
            return

        if self._is_same_active_search(search_term):
            self.search_results_list.request_focus_after_render()
            self._rerun_active_search()
            return

        self.search_results_list.page = 1

        self.search_results_list.token_by_page = {}

        if self.search_results_list.work_item_search_results is not None:
            self.search_results_container.clear_search_metadata()
        self.begin_search_request(
            page_number=self.search_results_list.page,
            show_pagination=False,
        )

        next_page_token: str | None = self.search_results_list.token_by_page.get(
            self.search_results_list.page
        )
        self.run_worker(
            self.search_work_items(
                next_page_token=next_page_token,
                search_term=search_term,
                page=self.search_results_list.page,
            ),
            exclusive=True,
            group='search',
        )

    def _start_search_page(
        self,
        *,
        page_number: int,
        next_page_token: str | None,
        search_term: str | None = None,
        use_active_search: bool = False,
        show_pagination: bool = True,
        recalculate_total: bool = False,
    ) -> Worker:
        self.begin_search_request(
            page_number=page_number,
            show_pagination=show_pagination,
        )
        return self.run_worker(
            self.search_work_items(
                next_page_token=next_page_token,
                search_term=search_term,
                page=page_number,
                use_active_search=use_active_search,
                recalculate_total=recalculate_total,
            ),
            exclusive=True,
            group='search',
        )

    @property
    def is_search_request_in_progress(self) -> bool:
        return self.search_results_container.is_loading

    def begin_search_request(
        self,
        page_number: int | None = None,
        show_pagination: bool = True,
    ) -> None:
        self._cancel_pending_search_count()
        if show_pagination:
            current_search_data = (
                self._active_search_data or self.unified_search_bar.get_search_data()
            )
        else:
            current_search_data = self.unified_search_bar.get_search_data()
        self.search_results_container.set_search_mode(
            current_search_data.get('mode', 'basic'),
            current_search_data,
        )
        if not show_pagination and self.search_results_container.results_loaded:
            self.search_results_container.results_loaded = False
        if not show_pagination:
            self.search_results_list.prepare_for_search()
        self.search_results_container.show_loading()
        if not self.unified_search_bar.search_in_progress:
            self.unified_search_bar.search_in_progress = True

        if not show_pagination:
            self.search_results_container.clear_search_metadata()
            return

        if page_number is None:
            return

        pagination = self.search_results_container.pagination or {}
        self.search_results_container.pagination = {
            'total': pagination.get('total', 0),
            'current_page_number': page_number,
        }

    def _restore_active_search_pagination(self, list_view: WorkItemSearchResultsScroll) -> None:
        list_view.cancel_page_request()
        self.search_results_container.pagination = {
            'total': (self.search_results_container.pagination or {}).get('total', 0),
            'current_page_number': list_view.page,
        }

    def end_search_request(self) -> None:
        list_view = self.search_results_list
        if list_view.is_pending_initial_render:
            list_view.call_after_refresh(list_view._complete_initial_render)
            self.set_timer(
                0.25,
                lambda: self._complete_pending_search_render(list_view),
            )
            if self.unified_search_bar.search_in_progress:
                self.unified_search_bar.search_in_progress = False
            return
        self.search_results_container.hide_loading()
        if self.unified_search_bar.search_in_progress:
            self.unified_search_bar.search_in_progress = False
        list_view.restore_focus_after_request()

    @staticmethod
    def _complete_pending_search_render(list_view: WorkItemSearchResultsScroll) -> None:
        if not list_view.is_mounted or not list_view.is_pending_initial_render:
            return

        list_view._complete_initial_render()
