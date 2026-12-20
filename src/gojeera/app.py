from __future__ import annotations

import asyncio
from collections.abc import Callable
from inspect import isawaitable
import itertools
import logging
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING, cast

from pythonjsonlogger.json import JsonFormatter
from textual import events
from textual.app import App, InvalidThemeError
from textual.binding import Binding
from textual.theme import Theme
from textual.widgets._tabbed_content import ContentTab
from textual.worker import Worker

from gojeera.components.search.unified_search import UnifiedSearchBar
from gojeera.internal.files import get_log_file, get_themes_directory
from gojeera.internal.jira.controller import APIController
from gojeera.internal.jira.reference import (
    WorkItemNavigationTarget,
    WorkItemReferenceLoader,
    load_work_item_reference,
)
from gojeera.internal.jira.session import INITIAL_WORK_ITEM_FIELDS
from gojeera.internal.logging_utils import build_log_extra
from gojeera.internal.models.atlassian import AtlassianContext
from gojeera.internal.models.work_items import PaginatedWorkItemComments
from gojeera.internal.store.cache import get_cache, run_cache_io
from gojeera.internal.store.config import CONFIGURATION, ApplicationConfiguration
from gojeera.internal.styling.themes import load_themes_from_directory
from gojeera.utils.jira.urls import (
    build_external_url_for_work_item,
)
from gojeera.utils.ui.runtime import worker_is_running
from gojeera.widgets.layout.extended_footer import ExtendedFooter
from gojeera.widgets.navigation.binding_provider import (
    build_toggle_footer_binding,
    register_binding_in_command_palette,
)
from gojeera.widgets.navigation.extended_jumper import set_jump_mode
from gojeera.widgets.navigation.extended_palette import ExtendedPalette

if TYPE_CHECKING:
    from textual.command import Provider

    from gojeera.internal.jira.controller import APIControllerResponse
    from gojeera.internal.models.jira import JiraMyselfInfo
    from gojeera.internal.models.work_items import (
        JiraWorkItem,
        JiraWorkItemSearchResponse,
    )

from gojeera.workspace import COMMENTS_PAGE_SIZE, SearchWorkspace

CSS_PATH = 'internal/styling/gojeera.tcss'
TITLE = 'gojeera'
DEFAULT_THEME = 'textual-dark'


def get_panel_command_provider() -> type[Provider]:
    from gojeera.commands.providers.panel_provider import PanelCommandProvider

    return PanelCommandProvider


def get_decision_command_provider() -> type[Provider]:
    from gojeera.commands.providers.decision_provider import DecisionCommandProvider

    return DecisionCommandProvider


def get_registered_binding_command_provider() -> type[Provider]:
    from gojeera.widgets.navigation.binding_provider import RegisteredBindingCommandProvider

    return RegisteredBindingCommandProvider


def get_work_item_command_provider() -> type[Provider]:
    from gojeera.commands.providers.work_item_command_provider import WorkItemCommandProvider

    return WorkItemCommandProvider


def get_create_command_provider() -> type[Provider]:
    from gojeera.commands.providers.create_command_provider import CreateCommandProvider

    return CreateCommandProvider


def get_user_mention_command_provider() -> type[Provider]:
    from gojeera.commands.providers.user_mention_provider import UserMentionCommandProvider

    return UserMentionCommandProvider


def get_search_command_provider() -> type[Provider]:
    from gojeera.commands.providers.search_command_provider import SearchCommandProvider

    return SearchCommandProvider


def get_jql_filters_provider() -> type[Provider]:
    from gojeera.commands.providers.jql_filters_provider import JQLFiltersProvider

    return JQLFiltersProvider


def get_quick_navigation_provider() -> type[Provider]:
    from gojeera.commands.providers.quick_navigation_provider import QuickNavigationProvider

    return QuickNavigationProvider


def get_for_you_command_provider() -> type[Provider]:
    from gojeera.commands.providers.for_you_provider import ForYouCommandProvider

    return ForYouCommandProvider


def get_recently_viewed_work_items_provider() -> type[Provider]:
    from gojeera.commands.providers.recent.recently_viewed_work_items_provider import (
        RecentlyViewedWorkItemsProvider,
    )

    return RecentlyViewedWorkItemsProvider


def get_recent_searches_provider() -> type[Provider]:
    from gojeera.commands.providers.recent.recent_searches_provider import RecentSearchesProvider

    return RecentSearchesProvider


def get_release_command_provider() -> type[Provider]:
    from gojeera.commands.providers.projects.release_provider import ReleaseCommandProvider

    return ReleaseCommandProvider


def get_repository_command_provider() -> type[Provider]:
    from gojeera.commands.providers.projects.repository_provider import RepositoryCommandProvider

    return RepositoryCommandProvider


class WorkspaceMixin(SearchWorkspace):
    """Coordinate the active work item and its workspace actions."""

    async def _on_key(self, event: events.Key) -> None:
        if event.key == 'ctrl+g' and self.focused_work_item_link_key:
            event.prevent_default()
            event.stop()
            self.run_worker(
                self.load_work_item(self.focused_work_item_link_key),
                exclusive=True,
            )
            return

    async def on_mount(self) -> None:
        if self.atlassian_context.user_info:
            self._notify_profile_is_ready(self.atlassian_context.user_info.account_id)

        if CONFIGURATION.get().jumper.enabled:
            set_jump_mode(self.unified_search_bar, 'focus')
            set_jump_mode(self.search_results_container, 'focus')

        tabs = self.tabs
        tabs.can_focus = True
        tabs.tabs_widget.can_focus = True
        tabs.hide_tab('tab-development')
        for tab in tabs.query(ContentTab):
            tab.can_focus = False
            if CONFIGURATION.get().jumper.enabled:
                setattr(tab, 'jump_mode', 'click')  # noqa: B010

        workers: list[Worker] = []

        if self.initial_work_item_key:
            self.run_worker(
                load_work_item_reference(
                    cast(WorkItemReferenceLoader, self),
                    self.initial_work_item_key,
                    title='Quick Navigation',
                ),
                exclusive=True,
                group='work-item',
            )

        if self.initial_jql_filter_label:
            await self.unified_search_bar.set_initial_jql_filter(self.initial_jql_filter_label)

        if CONFIGURATION.get().search_on_startup:
            if not self.initial_jql_filter_label:
                await self.app.workers.wait_for_complete(workers)
            await self.action_search()

            if self.focus_item_on_startup:
                self.call_after_refresh(
                    self.run_worker,
                    self._focus_item_after_startup(self.focus_item_on_startup),
                )

    async def _sync_development_tab_for_work_item(self, work_item: JiraWorkItem) -> None:
        project = work_item.project
        if project is None or project.project_type_key != 'software':
            self._hide_development_tab()
            return

        response = await self.api.project_development_feature_enabled(project.key)
        if not self._is_current_loaded_work_item(work_item.key):
            return

        if not response.success or response.result is not True:
            self._hide_development_tab()
            return

        self.tabs.show_tab('tab-development')
        self.work_item_development_widget.work_item = work_item
        if self.tabs.active == 'tab-development':
            self.work_item_development_widget.load_if_needed()

    async def action_open_contextual_browser_target(self) -> None:
        attachment_filename = self._get_hovered_attachment_filename()
        if attachment_filename:
            self.open_attachment_in_browser_by_filename(attachment_filename)
            return

        action_names = (
            'action_open_attachment',
            'action_open_link',
            'action_open_comment_in_browser',
            'action_open_worklog_in_browser',
            'action_open_work_item_browser',
            'action_open_work_item_in_browser',
            'action_open_repository_in_browser',
            'action_open_pull_request_in_browser',
            'action_open_remote_link',
            'action_open_loaded_work_item_in_browser',
        )

        focused = self.focused
        if focused is not None:
            for node in focused.ancestors_with_self:
                for action_name in action_names:
                    action = getattr(node, action_name, None)
                    if not callable(action):
                        continue
                    result = action()
                    if isawaitable(result):
                        await result
                    return

        self.action_open_loaded_work_item_in_browser()

    def action_unload_work_item(self) -> None:
        if not self.current_loaded_work_item_key:
            return

        self._clear_loaded_work_item_state()
        if self.search_results_container.search_active:
            self.search_results_list.focus()
        else:
            self.query_one('#unified-search-bar', UnifiedSearchBar).focus()

    def _clear_loaded_work_item_state(
        self,
        *,
        preserve_content: bool = False,
        next_loaded_work_item_key: str | None = None,
    ) -> None:
        """Reset the currently loaded work item using the shared load-state path."""

        self._active_work_item_load_key = None
        self._cancel_progressive_work_item_detail_loads()
        self._comments_loaded_work_item_key = None
        self._comments_next_offset = 0
        self._loaded_comments = []
        self._comments_total = 0
        self._subtasks_loaded_work_item_key = None
        self._pending_detail_count_tabs.clear()
        self.focused_work_item_link_key = None

        if next_loaded_work_item_key is None:
            self.search_results_list.clear_loaded_work_item()

        if not preserve_content and self._work_item_details_mounted:
            with self.app.batch_update():
                self.information_panel.work_item = None
                self.work_item_info_container.work_item = None
                self.work_item_fields_widget.work_item = None

                self.related_work_items_widget.work_items = None
                self.related_work_items_widget.work_item_key = None

                self.work_item_comments_widget.comments = None
                self.work_item_comments_widget.work_item_key = None
                self.work_item_comments_widget.work_item_is_service_desk = False

                self.work_item_attachments_widget.attachments = None
                self.work_item_attachments_widget.work_item_key = None

                self.work_item_history_widget.work_item_key = None
                self._hide_development_tab()

                self.work_item_child_work_items_widget.work_items = None
                self.work_item_child_work_items_widget.work_item_key = None

                if CONFIGURATION.get().show_work_item_web_links:
                    self.work_item_remote_links_widget.work_item_key = None

        if preserve_content:
            return

        self.current_loaded_work_item_key = None

        if not self.tabs.disabled:
            self.tabs.disabled = True
        if self._work_item_details_mounted and not self.fields_panel.disabled:
            self.fields_panel.disabled = True
        if not preserve_content:
            if self._work_item_details_mounted and self.fields_panel.display:
                self.fields_panel.display = False
            if self.details_breadcrumb_row.display:
                self.details_breadcrumb_row.display = False
            if self.details_tabs_row.display:
                self.details_tabs_row.display = False

        self.request_bindings_refresh()

    async def action_create_work_item(self) -> None:
        from gojeera.components.screens.editing.create_work_item_screen import AddWorkItemScreen

        await self.app.push_screen(
            AddWorkItemScreen(
                project_key=None,
                reporter_account_id=self.atlassian_context.user_info.account_id
                if self.atlassian_context.user_info
                else None,
            ),
            callback=self.create_work_item,
        )

    async def action_create_work_item_from_template(self) -> None:
        from gojeera.components.screens.editing.create_work_item_screen import AddWorkItemScreen
        from gojeera.components.screens.editing.work_item_template_screen import (
            WorkItemTemplatePickerScreen,
        )
        from gojeera.internal.work_item_templates import has_valid_work_item_templates

        if not has_valid_work_item_templates():
            self.notify(
                'No templates found in the gojeera templates directory.',
                title='Work Item Templates',
                severity='warning',
            )
            return

        async def open_create_work_item_from_template(
            selected_template: tuple[str, dict[str, object]] | None,
        ) -> None:
            if selected_template is None:
                return
            _template_name, template = selected_template
            user_info = self.atlassian_context.user_info
            await self.app.push_screen(
                AddWorkItemScreen(
                    reporter_account_id=user_info.account_id if user_info else None,
                    initial_template=template,
                ),
                callback=self.create_work_item,
            )

        await self.app.push_screen(
            WorkItemTemplatePickerScreen(),
            callback=open_create_work_item_from_template,
        )

    async def action_edit_work_item_info(self) -> None:
        if not self.is_work_item_ready:
            return
        await self.work_item_info_container.action_edit_work_item_info()

    def action_reload_loaded_work_item(self) -> None:
        work_item_key = self.ready_work_item_key
        if work_item_key is None:
            return

        self.run_worker(
            self.load_work_item(work_item_key, force_reload=True),
            exclusive=True,
            group='work-item',
        )

    def action_watch_loaded_work_item(self) -> None:
        if not self.is_work_item_ready:
            return

        self.run_worker(
            self.work_item_fields_widget.toggle_current_user_watching(),
            exclusive=True,
            group='work-item-watchers',
        )

    async def action_flag_work_item(self) -> None:
        if not self.is_work_item_ready:
            return
        await self.work_item_fields_widget.toggle_work_item_flag()

    def action_open_loaded_work_item_in_browser(self) -> None:
        work_item_key = self.ready_work_item_key
        if work_item_key is None:
            return

        app = cast('JiraApp', self.app)
        if url := build_external_url_for_work_item(work_item_key, app):
            app.open_url(url)

    def action_copy_loaded_work_item_key(self) -> None:
        work_item_key = self.ready_work_item_key
        if work_item_key is None:
            return

        self.app.copy_to_clipboard(work_item_key)
        self.notify('Key copied to clipboard', title=work_item_key)

    def action_copy_loaded_work_item_url(self) -> None:
        work_item_key = self.ready_work_item_key
        if work_item_key is None:
            return

        app = cast('JiraApp', self.app)
        if url := build_external_url_for_work_item(work_item_key, app):
            app.copy_to_clipboard(url)
            self.notify('URL copied to clipboard', title=work_item_key)

    def action_copy_loaded_work_item_as_template(self) -> None:
        work_item = self.information_panel.work_item
        if not self.is_work_item_ready or work_item is None:
            return

        from gojeera.internal.work_item_templates import dump_work_item_template

        self.app.copy_to_clipboard(dump_work_item_template(work_item))
        self.notify('Template copied to clipboard', title=work_item.key)

    def action_clone_loaded_work_item(self) -> None:
        work_item_key = self.ready_work_item_key
        if work_item_key is None:
            return

        self.run_worker(self.clone_work_item(work_item_key))

    async def action_add_attachment(self) -> None:
        if not self.is_work_item_ready:
            return
        await self.work_item_attachments_widget.action_add_attachment()

    async def action_create_work_item_subtask(self) -> None:
        if not self.is_work_item_ready:
            return

        work_item = self.work_item_info_container.work_item
        if not work_item or (work_item.work_item_type and work_item.work_item_type.subtask):
            return

        from gojeera.components.screens.editing.create_work_item_screen import AddWorkItemScreen

        reporter_account_id = (
            self.atlassian_context.user_info.account_id
            if self.atlassian_context.user_info
            else None
        )

        await self.app.push_screen(
            AddWorkItemScreen(
                project_key=work_item.project.key if work_item.project else None,
                reporter_account_id=reporter_account_id,
                parent_work_item=work_item,
            ),
            callback=self.create_work_item,
        )

    async def action_new_related_work_item(self) -> None:
        if not self.is_work_item_ready:
            return
        await self.related_work_items_widget.action_link_work_item()

    async def action_new_web_link(self) -> None:
        if not self.is_work_item_ready:
            return
        await self.work_item_remote_links_widget.action_add_remote_link()

    def action_new_comment(self) -> None:
        if not self.is_work_item_ready:
            return
        if not self.work_item_comments_widget.can_add_comment:
            return
        self.work_item_comments_widget.action_add_comment()

    def action_view_worklog(self) -> None:
        if not self.is_work_item_ready:
            return
        self.information_panel.action_view_worklog()

    def action_log_work(self) -> None:
        if not self.is_work_item_ready:
            return
        self.information_panel.action_log_work()

    def action_apply_changes(self) -> None:
        if not self.is_work_item_ready:
            return
        self.work_item_fields_widget.action_save_work_item()

    def action_discard_changes(self) -> None:
        if not self.is_work_item_ready:
            return
        self.work_item_fields_widget.action_discard_pending_changes()

    async def action_go_to_parent_work_item(self) -> None:
        if not self.is_work_item_ready:
            return

        if self.focused_work_item_link_key:
            self.run_worker(
                self.load_work_item(self.focused_work_item_link_key),
                exclusive=True,
                group='work-item',
            )
            return

        work_item = self.information_panel.work_item
        if not work_item or not work_item.parent_key.strip():
            return

        self.run_worker(
            self.load_work_item(work_item.parent_key.strip()),
            exclusive=True,
            group='work-item',
        )

    async def action_set_parent_work_item(self) -> None:
        work_item = self.information_panel.work_item
        if not work_item:
            return

        from gojeera.internal.jira.fields import supports_parent_work_item

        if not supports_parent_work_item(work_item):
            return

        await self.information_panel.breadcrumb_widget.open_parent_work_item_screen()

    def set_pending_work_item_navigation_target(
        self, target: WorkItemNavigationTarget | None
    ) -> None:
        self._pending_work_item_navigation_target = target

    def _set_active_work_item_tab(self, tab_id: str) -> None:
        self.tabs.active = tab_id

    def _apply_pending_work_item_navigation_target(self) -> None:
        target = self._pending_work_item_navigation_target
        if target is None:
            return

        try:
            if target.focused_comment_id:
                self._set_active_work_item_tab('tab-comments')
                self.work_item_comments_widget.focus_comment_by_id(target.focused_comment_id)
        finally:
            self._pending_work_item_navigation_target = None

    def _is_current_loaded_work_item(self, work_item_key: str) -> bool:
        return self.current_loaded_work_item_key == work_item_key

    def _cancel_progressive_work_item_detail_loads(self) -> None:
        if (
            self._comments_loading_worker is not None
            and not self._comments_loading_worker.is_finished
        ):
            self._comments_loading_worker.cancel()
        self._comments_loading_worker = None

        if (
            self._subtasks_loading_worker is not None
            and not self._subtasks_loading_worker.is_finished
        ):
            self._subtasks_loading_worker.cancel()
        self._subtasks_loading_worker = None

    def load_work_item_detail_tab_if_needed(self, tab_id: str) -> None:
        if not self._work_item_details_mounted:
            return
        work_item = self.information_panel.work_item
        if work_item is None or not self._is_current_loaded_work_item(work_item.key):
            return

        if tab_id == 'tab-comments':
            self.work_item_comments_widget.load_permission_if_needed()
            if self._comments_loaded_work_item_key == work_item.key:
                self.mark_detail_tab_count_loaded('tab-comments', self._comments_total)
                return
            if worker_is_running(self._comments_loading_worker):
                return
            if not work_item.comments:
                self.work_item_comments_widget.show_loading()
            self._comments_loading_worker = self.run_worker(
                self._load_work_item_comments(work_item.key),
                exclusive=False,
                group='work-item-comments',
            )
        elif tab_id == 'tab-subtasks':
            if self._subtasks_loaded_work_item_key == work_item.key:
                return
            if (
                self._subtasks_loading_worker is not None
                and not self._subtasks_loading_worker.is_finished
            ):
                return
            if not work_item.subtasks:
                self.work_item_child_work_items_widget.show_loading()
            self._subtasks_loading_worker = self.run_worker(
                self._load_work_item_subtasks(work_item.key),
                exclusive=False,
                group='work-item-subtasks',
            )

    def load_more_work_item_comments(self, work_item_key: str) -> None:
        if self._comments_loaded_work_item_key == work_item_key:
            return
        if not self._is_current_loaded_work_item(work_item_key):
            return
        if worker_is_running(self._comments_loading_worker):
            return
        self._comments_loading_worker = self.run_worker(
            self._load_work_item_comments(work_item_key),
            exclusive=False,
            group='work-item-comments',
        )

    def _bind_loaded_work_item_details(
        self,
        selected_work_item_key: str,
        work_item: JiraWorkItem,
    ) -> None:
        if not self._is_current_loaded_work_item(selected_work_item_key):
            return

        with self.app.batch_update():
            self.information_panel.work_item = work_item
            self.information_panel.set_active_tab(self.tabs.active)

            self.work_item_info_container.work_item = work_item

            self.related_work_items_widget.work_item_key = work_item.key
            self.related_work_items_widget.work_items = work_item.related_work_items

            self.work_item_comments_widget.work_item_key = work_item.key
            self.work_item_comments_widget.work_item_is_service_desk = (
                work_item.project.is_service_desk if work_item.project else False
            )
            self.work_item_comments_widget.comments = work_item.comments
            self.work_item_comments_widget.pagination_complete = False
            self._comments_next_offset = 0
            self._loaded_comments = []
            self._comments_total = 0

            self.work_item_attachments_widget.work_item_key = work_item.key
            self.work_item_attachments_widget.attachments = work_item.attachments

            self.work_item_history_widget.work_item_key = work_item.key
            self._hide_development_tab()

            self.work_item_child_work_items_widget.work_item_key = work_item.key
            self.work_item_child_work_items_widget.work_items = work_item.subtasks

            if CONFIGURATION.get().show_work_item_web_links:
                self.work_item_remote_links_widget.work_item_key = work_item.key

            self.work_item_fields_widget.available_users = self.available_users
            self.work_item_fields_widget.work_item = work_item

        self._mark_detail_tab_count_pending()
        if self.tabs.active == 'tab-history':
            self.work_item_history_widget.load_if_needed()
        if self.tabs.active == 'tab-links' and CONFIGURATION.get().show_work_item_web_links:
            self.work_item_remote_links_widget.load_if_needed()
        self.run_worker(
            self._sync_development_tab_for_work_item(work_item),
            exclusive=True,
            group='work-item-development-tab',
        )

        self._apply_pending_work_item_navigation_target()
        self.load_work_item_detail_tab_if_needed(self.tabs.active)

    async def _load_work_item_comments(self, work_item_key: str) -> None:
        response: APIControllerResponse = await self.api.get_comments(
            work_item_key,
            offset=self._comments_next_offset,
            limit=COMMENTS_PAGE_SIZE,
        )

        if not self._is_current_loaded_work_item(work_item_key):
            return

        if response.success and isinstance(response.result, PaginatedWorkItemComments):
            page = response.result
            current_comments = self.work_item_comments_widget.comments or []
            comments_by_id = {comment.id: comment for comment in current_comments}
            comments_by_id.update({comment.id: comment for comment in page.comments})
            self._loaded_comments = list(comments_by_id.values())
            self._comments_next_offset = page.start_at + len(page.comments)
            self._comments_total = page.total
            if self.tabs.active == 'tab-comments':
                self.mark_detail_tab_count_loaded('tab-comments', page.total)
            self.work_item_comments_widget.pagination_complete = page.is_last
            self.work_item_comments_widget.comments = list(self._loaded_comments)
            if page.is_last:
                self._comments_loaded_work_item_key = work_item_key
            return

        self.logger.error(
            'Unable to retrieve the comments of the work item',
            extra={'error': response.error, 'work_item_key': work_item_key},
        )
        self.work_item_comments_widget.hide_loading()

    async def _load_work_item_subtasks(self, work_item_key: str) -> None:
        response: APIControllerResponse = await self.api.search_work_items(
            jql_query=f'parent={work_item_key}',
            fields=['id', 'key', 'status', 'summary', 'issuetype', 'assignee'],
        )

        if not self._is_current_loaded_work_item(work_item_key):
            return

        if response.success and response.result:
            self._subtasks_loaded_work_item_key = work_item_key
            self.mark_detail_tab_count_loaded(
                'tab-subtasks',
                len(response.result.work_items),
            )
            self.work_item_child_work_items_widget.work_items = response.result.work_items
            return

        self.logger.error(
            'Unable to retrieve the sub tasks of the work item',
            extra={'error': response.error, 'work_item_key': work_item_key},
        )
        self.work_item_child_work_items_widget.hide_loading()

    async def create_work_item(self, data: dict | None) -> None:
        if data and data.get('parent_key'):
            await self.retrieve_work_item_subtasks(str(data['parent_key']))

    async def retrieve_work_item_subtasks(self, work_item_key: str) -> None:
        if work_item_key:
            self.work_item_child_work_items_widget.work_items = None
            self.work_item_child_work_items_widget.show_loading()
            self.work_item_child_work_items_widget.work_item_key = work_item_key
            response: APIControllerResponse = await self.api.search_work_items(
                jql_query=f'parent={work_item_key}',
                fields=['id', 'key', 'status', 'summary', 'issuetype', 'assignee'],
            )
            if not response.success:
                self.logger.error(
                    'Unable to retrieve the sub tasks of the work item',
                    extra={'error': response.error, 'work_item_key': work_item_key},
                )
                self.notify(
                    'Unable to retrieve the sub tasks of the work item',
                    severity='error',
                )
                self.work_item_child_work_items_widget.work_items = None
            else:
                if response.result:
                    self.work_item_child_work_items_widget.work_items = response.result.work_items
                else:
                    self.work_item_child_work_items_widget.work_items = None

        self.work_item_child_work_items_widget.hide_loading()

    def _bind_provisional_work_item_shell(self, work_item: JiraWorkItem) -> None:
        self.current_loaded_work_item_key = work_item.key

    def _record_recently_viewed_work_item(self, work_item: JiraWorkItem) -> None:
        self.run_worker(
            run_cache_io(
                lambda: get_cache().add_recently_viewed_work_item(
                    work_item.key,
                    work_item.summary,
                    work_item.work_item_type.name if work_item.work_item_type else None,
                )
            ),
            exclusive=False,
            group='recently-viewed-work-items',
        )

    async def load_work_item(
        self, selected_work_item_key: str, *, force_reload: bool = False
    ) -> bool:
        if not selected_work_item_key:
            self.notify(
                'You need to select a work item before fetching its details.',
                title='Find Work Item',
                severity='error',
            )
            return False

        if self._active_work_item_load_key == selected_work_item_key:
            return False

        if self._is_current_loaded_work_item(selected_work_item_key) and not force_reload:
            if self.information_panel.work_item:
                self._record_recently_viewed_work_item(self.information_panel.work_item)
            self._apply_pending_work_item_navigation_target()
            return True

        self._active_work_item_load_key = selected_work_item_key
        self.is_loading = True

        try:
            main_response, _ = await asyncio.gather(
                self.api.get_work_item(
                    work_item_id_or_key=selected_work_item_key,
                    fields=INITIAL_WORK_ITEM_FIELDS,
                ),
                self._ensure_work_item_details_mounted(),
            )

            if not main_response.success or not main_response.result:
                self.notify(
                    'Work item not found',
                    severity='warning',
                )
                return False

            result: JiraWorkItemSearchResponse = main_response.result
            work_item: JiraWorkItem = result.work_items[0]

            self._clear_loaded_work_item_state(
                preserve_content=True,
                next_loaded_work_item_key=selected_work_item_key,
            )
            self.search_results_list.mark_loaded_work_item(selected_work_item_key)

            if provisional_work_item := self.search_results_list.get_work_item_by_key(
                selected_work_item_key
            ):
                self._bind_provisional_work_item_shell(provisional_work_item)

            self.tabs.disabled = False
            self.fields_panel.disabled = False
            self.fields_panel.display = True

            if work_item.work_item_type and work_item.work_item_type.subtask:
                self.tabs.hide_tab('tab-subtasks')
            else:
                self.tabs.show_tab('tab-subtasks')

            self.current_loaded_work_item_key = selected_work_item_key
            self._record_recently_viewed_work_item(work_item)
            self.request_bindings_refresh()

            self.call_after_refresh(
                self._bind_loaded_work_item_details,
                selected_work_item_key,
                work_item,
            )

            self._active_work_item_load_key = None
            return True
        except asyncio.CancelledError:
            if self._active_work_item_load_key == selected_work_item_key:
                self.is_loading = False
                self._active_work_item_load_key = None
            raise
        finally:
            if self._active_work_item_load_key == selected_work_item_key and self.is_loading:
                self.is_loading = False
                self._active_work_item_load_key = None

    def _try_hide_loading_coordinated(self) -> None:
        info_container = self.work_item_info_container

        if info_container._content_ready and info_container._fields_widget_ready:
            info_container.hide_loading()

            info_container._content_ready = False
            info_container._fields_widget_ready = False

            self.work_item_fields_widget.start_deferred_fields_after_handoff()

            self.is_loading = False

            try:
                work_item_info = self.information_panel
                if work_item_info.work_item is not None:
                    work_item_info.breadcrumb_widget.display = True
                    self.details_breadcrumb_row.display = True
                    self.details_tabs_row.display = True
                    tabs_widget = self.tabs
                    tabs_widget.disabled = False

                    self.information_panel.refresh(layout=True)
                    self.fields_panel.refresh(layout=True)
            except Exception as e:
                self.logger.error(f'Failed to signal WorkItemInformation: {e}')
                self.is_loading = False

    def watch_is_loading(self, loading: bool) -> None:
        self.details_container.loading = loading
        if loading:
            self.details_breadcrumb_row.display = False
            self.details_tabs_row.display = False
        self.request_bindings_refresh()

    async def clone_work_item(self, work_item_key: str) -> None:
        if not work_item_key:
            self.notify(
                'No work item selected to clone', severity='warning', title='Clone Work Item'
            )
            return

        response: APIControllerResponse = await self.api.get_work_item(
            work_item_id_or_key=work_item_key,
        )

        if not response.success or not response.result:
            self.notify(
                f'Unable to fetch work item {work_item_key} for cloning',
                title='Clone Work Item',
                severity='error',
            )
            return

        result: JiraWorkItemSearchResponse = response.result
        work_item: JiraWorkItem = result.work_items[0]

        from gojeera.components.screens.editing.clone_work_item_screen import CloneWorkItemScreen

        clone_config = await self.app.push_screen_wait(
            CloneWorkItemScreen(
                work_item_key=work_item.key,
                original_summary=work_item.summary,
            )
        )

        if not clone_config or not clone_config.get('clone'):
            return

        custom_summary = clone_config.get('summary')

        self.notify(f'Cloning work item {work_item_key}...', title=work_item_key)

        clone_response: APIControllerResponse = await self.api.clone_work_item(
            work_item=work_item,
            link_to_original=True,
            custom_summary=custom_summary,
        )

        if clone_response.success and clone_response.result:
            cloned_key = clone_response.result.get('key')
            self.notify(
                f'Work item cloned successfully as {cloned_key}',
                title=work_item_key,
            )

            self.run_worker(
                self.load_work_item(cloned_key),
                exclusive=True,
                group='work-item',
            )
        else:
            error_msg = clone_response.error if clone_response.error else 'Unknown error'
            self.notify(
                f'Failed to clone work item: {error_msg}',
                severity='error',
                title=work_item_key,
            )

    def action_next_detail_tab(self) -> None:
        if not self.tabs.disabled and self.tabs.tab_count > 0:
            tab_ids = self.tabs.visible_tab_ids()
            current_active = self.tabs.active

            for active_id, next_id in itertools.pairwise(tab_ids):
                if active_id == current_active:
                    self._activate_detail_tab_from_keyboard(next_id)
                    break

    def action_previous_detail_tab(self) -> None:
        if not self.tabs.disabled and self.tabs.tab_count > 0:
            tab_ids = self.tabs.visible_tab_ids()
            current_active = self.tabs.active

            for prev_id, active_id in itertools.pairwise(tab_ids):
                if active_id == current_active:
                    self._activate_detail_tab_from_keyboard(prev_id)
                    break

    def _activate_detail_tab_from_keyboard(self, tab_id: str) -> None:
        focused = self.focused
        active_pane = self.information_panel.get_active_pane()
        restore_content_focus = focused is not None and (
            focused is active_pane or focused in active_pane.walk_children()
        )

        if restore_content_focus:
            self.tabs.activate_from_content(tab_id)
        else:
            self.tabs.active = tab_id

    async def _focus_item_after_startup(self, position: int) -> None:
        scroll_view = self.search_results_list

        max_attempts = 50
        attempt = 0

        while attempt < max_attempts:
            await self.app.animator.wait_for_idle()
            await asyncio.sleep(0.1)
            item_count = len(scroll_view.work_item_containers)
            if item_count > 0:
                break
            attempt += 1

        item_index = position - 1
        containers = scroll_view.work_item_containers
        if item_index >= len(containers):
            return

        work_item_container = containers[item_index]
        scroll_view._selected_index = item_index
        scroll_view._update_selection()
        scroll_view._scroll_to_index(item_index)

        await asyncio.sleep(0.1)
        await self.app.animator.wait_for_idle()

        scroll_view._select_work_item(work_item_container.work_item_key)

        await asyncio.sleep(0.3)
        await self.app.animator.wait_for_idle()

        self.work_item_info_container.focus()


class JiraApp(WorkspaceMixin, App):
    CSS_PATH = CSS_PATH

    TITLE = TITLE
    BINDINGS = WorkspaceMixin.BINDINGS + [
        Binding(
            key='ctrl+c',
            action='quit',
            description='Quit',
            tooltip='Quit',
            show=True,
        ),
        Binding(key='ctrl+q', action='', description=''),
        register_binding_in_command_palette(
            Binding(
                key='f1',
                action='help',
                description='Help',
                tooltip='Open help',
            )
        ),
        Binding(
            key='f10',
            action='show_for_you',
            description='For You',
            tooltip='Open your personal work feed',
            priority=True,
            show=False,
        ),
        build_toggle_footer_binding(),
        register_binding_in_command_palette(
            Binding(
                key='f12',
                action='debug_info',
                description='Debug',
                tooltip='Show debug information (config, server, user)',
                show=False,
            )
        ),
    ]
    DEFAULT_THEME = DEFAULT_THEME

    COMMANDS = App.COMMANDS | {
        get_work_item_command_provider,
        get_create_command_provider,
        get_search_command_provider,
        get_jql_filters_provider,
        get_quick_navigation_provider,
        get_for_you_command_provider,
        get_recently_viewed_work_items_provider,
        get_recent_searches_provider,
        get_release_command_provider,
        get_repository_command_provider,
        get_panel_command_provider,
        get_decision_command_provider,
        get_registered_binding_command_provider,
        get_user_mention_command_provider,
    }

    def __init__(
        self,
        settings: ApplicationConfiguration,
        user_info: JiraMyselfInfo | None = None,
        directory_themes: list[Theme] | None = None,
        project_key: str | None = None,
        assignee: str | None = None,
        jql_filter: str | None = None,
        work_item_key: str | None = None,
        user_theme: str | None = None,
        focus_item_on_startup: int | None = None,
    ):
        super().__init__()
        self.config = settings
        CONFIGURATION.set(settings)
        self.api = APIController()
        self.atlassian_context = AtlassianContext(user_info=user_info)

        self.initial_work_item_key: str | None = None
        if work_item_key and (cleaned_work_item_key := work_item_key.strip()):
            self.initial_work_item_key = cleaned_work_item_key

        self.initial_assignee: str | None = None

        if assignee and (cleaned_assignee := assignee.strip()):
            self.initial_assignee = cleaned_assignee

        self.initial_jql_filter_label: str | None = jql_filter

        self.focus_item_on_startup: int | None = focus_item_on_startup
        self._directory_themes = directory_themes
        self._directory_themes_registered = False
        self._init_workspace(
            api=self.api,
            project_key=project_key,
            assignee=self.initial_assignee,
            jql_filter_label=self.initial_jql_filter_label,
            work_item_key=self.initial_work_item_key,
            focus_item_on_startup=self.focus_item_on_startup,
            user_info=self.atlassian_context.user_info,
        )
        self._setup_logging()
        requested_theme = user_theme or CONFIGURATION.get().theme
        if directory_themes is not None or (
            requested_theme is not None and self.get_theme(requested_theme) is None
        ):
            self._register_custom_themes()
        self._setup_theme(user_theme)

    def search_themes(self) -> None:
        """Show the theme picker with the extended command palette."""
        from textual.theme import ThemeProvider

        self._register_custom_themes()
        self._push_screen_exclusive_sync(
            ExtendedPalette(
                providers=[ThemeProvider],
                placeholder='Search for themes…',
            ),
        )

    def _register_custom_themes(self) -> None:
        if self._directory_themes_registered:
            return

        directory_themes = self._directory_themes
        if directory_themes is None:
            themes_dir = get_themes_directory()
            directory_themes = load_themes_from_directory(themes_dir)
        for theme in directory_themes:
            self.register_theme(theme)
            self.logger.info(
                'Registered custom theme from directory',
                extra=build_log_extra({'theme_name': theme.name}),
            )
        self._directory_themes_registered = True

    def _setup_theme(self, user_theme: str | None = None) -> None:
        if input_theme := (user_theme or CONFIGURATION.get().theme):
            try:
                self.theme = input_theme
            except InvalidThemeError:
                self.logger.warning(
                    'Unknown theme, using default theme',
                    extra=build_log_extra(
                        {'requested_theme': input_theme, 'default_theme': self.DEFAULT_THEME}
                    ),
                )
                self.theme = self.DEFAULT_THEME
        else:
            self.theme = self.DEFAULT_THEME

    async def on_mount(self) -> None:
        await WorkspaceMixin.on_mount(self)
        self.run_worker(self._initialize_startup_context(), name='startup_context')
        self.run_worker(
            run_cache_io(lambda: get_cache().prune_expired()),
            name='cache_prune',
        )

    async def _initialize_startup_context(self) -> None:
        server_info_coroutine = self.api.server_info()
        global_settings_coroutine = self.api.global_settings()
        user_info_coroutine = (
            self.api.myself() if self.atlassian_context.user_info is None else None
        )

        if user_info_coroutine is not None:
            server_info_result, global_settings_result, user_info_result = await asyncio.gather(
                server_info_coroutine,
                global_settings_coroutine,
                user_info_coroutine,
                return_exceptions=True,
            )
        else:
            server_info_result, global_settings_result = await asyncio.gather(
                server_info_coroutine, global_settings_coroutine, return_exceptions=True
            )
            user_info_result = None

        if isinstance(server_info_result, BaseException):
            self.logger.warning(
                'Failed to fetch server info',
                extra=build_log_extra({'error': str(server_info_result)}),
            )
        elif server_info_result.success and server_info_result.result:
            server_info = server_info_result.result
            self.atlassian_context.server_info = server_info
        else:
            self.logger.warning(
                'Failed to fetch server info',
                extra=build_log_extra({'error': server_info_result.error}),
            )

        if isinstance(global_settings_result, BaseException):
            self.logger.warning(
                'Failed to fetch global settings',
                extra=build_log_extra({'error': str(global_settings_result)}),
            )
        elif global_settings_result.success and global_settings_result.result:
            self.atlassian_context.global_settings = global_settings_result.result
        else:
            self.logger.warning(
                'Failed to fetch global settings',
                extra=build_log_extra({'error': global_settings_result.error}),
            )

        if user_info_result is None:
            return

        if isinstance(user_info_result, BaseException):
            self._handle_startup_auth_failure(str(user_info_result))
            return

        if user_info_result.success and user_info_result.result:
            user_info = user_info_result.result
            self.atlassian_context.user_info = user_info
            self.set_authenticated_user(user_info)
            return

        self._handle_startup_auth_failure(user_info_result.error)

    def _handle_startup_auth_failure(self, error_message: str | None) -> None:
        message = error_message or 'Please check your credentials.'
        self.logger.error(
            'Authentication failed during startup',
            extra=build_log_extra({'error': message}),
        )
        self.exit(message=f'Authentication failed: {message}')

    async def action_help(self) -> None:
        from gojeera.components.screens.help_screen import HelpScreen

        if isinstance(self.screen, HelpScreen):
            self._pending_screen_types.discard(HelpScreen)
            self.pop_screen()
            return

        focused = self.focused

        def restore_focus(_response) -> None:
            if focused:
                self.set_focus(focused)

        self.set_focus(None)
        anchor: str | None = None
        if focused and hasattr(focused, 'help_anchor'):
            anchor = str(getattr(focused, 'help_anchor', None))
        await self._push_screen_exclusive(HelpScreen(anchor), restore_focus)

    async def action_debug_info(self) -> None:
        from gojeera.components.screens.debug_screen import DebugInfoScreen

        if isinstance(self.screen, DebugInfoScreen):
            self._pending_screen_types.discard(DebugInfoScreen)
            self.pop_screen()
            return

        await self._push_screen_exclusive(DebugInfoScreen())

    async def action_quit(self) -> None:
        if CONFIGURATION.get().confirm_before_quit:
            from gojeera.components.screens.quit_screen import QuitScreen

            await self._push_screen_exclusive(QuitScreen())
        else:
            await self.api.close()
            self.app.exit()

    def _prepare_exclusive_screen_push(self, screen, callback=None):
        screen_type = type(screen)
        if screen_type in self._pending_screen_types:
            return None

        self._pending_screen_types.add(screen_type)

        def wrapped_callback(result) -> None:
            self._pending_screen_types.discard(screen_type)
            if callback is not None:
                callback(result)

        return wrapped_callback

    async def _push_screen_exclusive(self, screen, callback=None) -> None:
        wrapped_callback = self._prepare_exclusive_screen_push(screen, callback)
        if wrapped_callback is not None:
            await self.push_screen(screen, wrapped_callback)

    def _pop_screen_exclusive(self) -> None:
        self._pending_screen_types.discard(type(self.screen))
        self.pop_screen()

    def _push_screen_exclusive_sync(self, screen, callback=None) -> None:
        wrapped_callback = self._prepare_exclusive_screen_push(screen, callback)
        if wrapped_callback is not None:
            self.push_screen(screen, wrapped_callback)

    def _open_main_command_palette(self) -> None:
        self.active_sub_command_palette_id = None
        if self.use_command_palette and not ExtendedPalette.is_open(self):
            self._push_screen_exclusive_sync(
                ExtendedPalette(
                    id='--command-palette',
                    placeholder='Search actions or navigate to page…',
                )
            )

    def action_command_palette(self) -> None:
        if isinstance(self.screen, ExtendedPalette):
            self.active_sub_command_palette_id = None
            self._pop_screen_exclusive()
        else:
            self._open_main_command_palette()

    def action_show_main_command_palette(self) -> None:
        if isinstance(self.screen, ExtendedPalette):
            self.screen.switch_palette_context(
                sub_palette_id=None,
                placeholder='Search actions or navigate to page…',
            )
            return
        self.active_sub_command_palette_id = None
        self._open_main_command_palette()

    def _open_sub_command_palette(self, palette_id: str, placeholder: str) -> None:
        if isinstance(self.screen, ExtendedPalette):
            self.screen.switch_palette_context(sub_palette_id=palette_id, placeholder=placeholder)
            return
        self.active_sub_command_palette_id = palette_id
        self._push_screen_exclusive_sync(
            ExtendedPalette(
                id='--command-palette',
                placeholder=placeholder,
            )
        )

    async def action_show_for_you(self) -> None:
        from gojeera.components.screens.for_you_screen import ForYouScreen

        def open_work_item(key: str | None) -> None:
            if key:
                self.run_worker(
                    self._open_for_you_work_item(key), exclusive=True, group='work-item'
                )

        await self._push_screen_exclusive(ForYouScreen(), open_work_item)

    async def _open_for_you_work_item(self, key: str) -> None:
        from gojeera.widgets.layout.extended_modal_screen import ExtendedModalScreen

        # Check the entire stack before closing anything: a picker or palette may
        # be covering an editor with unsaved changes.
        if any(
            isinstance(screen, ExtendedModalScreen) and screen.is_dirty()
            for screen in self.screen_stack[1:]
        ):
            self.notify(
                'Finish or close the editor with unsaved changes before opening a work item.',
                title='For You',
                severity='warning',
            )
            return

        while len(self.screen_stack) > 1:
            # Dismiss rather than pop so cancellation callbacks and exclusive
            # screen guards are released, including push_screen_wait callers.
            await self.screen.dismiss()
        self.active_sub_command_palette_id = None
        await self.load_work_item(key)

    def action_show_recently_viewed_work_items_palette(self) -> None:
        from gojeera.commands.providers.recent.recently_viewed_work_items_provider import (
            RECENTLY_VIEWED_WORK_ITEMS_PALETTE_ID,
        )

        self._open_sub_command_palette(
            RECENTLY_VIEWED_WORK_ITEMS_PALETTE_ID,
            'Search recently viewed work items…',
        )

    def action_show_recent_searches_palette(self) -> None:
        from gojeera.commands.providers.recent.recent_searches_provider import (
            RECENT_SEARCHES_PALETTE_ID,
        )

        self._open_sub_command_palette(
            RECENT_SEARCHES_PALETTE_ID,
            'Search recent JQL searches…',
        )

    def action_show_jql_filters_palette(self) -> None:
        from gojeera.commands.providers.jql_filters_provider import (
            JQL_FILTERS_PALETTE_ID,
            JQL_FILTERS_PALETTE_PLACEHOLDER,
        )

        self._open_sub_command_palette(
            JQL_FILTERS_PALETTE_ID,
            JQL_FILTERS_PALETTE_PLACEHOLDER,
        )

    def action_show_releases_palette(self) -> None:
        from gojeera.commands.providers.projects.release_provider import (
            RELEASES_PALETTE_ID,
            RELEASES_PALETTE_PLACEHOLDER,
        )

        self._open_sub_command_palette(
            RELEASES_PALETTE_ID,
            RELEASES_PALETTE_PLACEHOLDER,
        )

    def action_show_repositories_palette(self) -> None:
        from gojeera.commands.providers.projects.repository_provider import (
            REPOSITORIES_PALETTE_ID,
            REPOSITORIES_PALETTE_PLACEHOLDER,
        )

        self._open_sub_command_palette(
            REPOSITORIES_PALETTE_ID,
            REPOSITORIES_PALETTE_PLACEHOLDER,
        )

    async def action_view_project_releases(self, project_key: str) -> None:
        from gojeera.components.screens.projects.project_releases_screen import (
            ProjectReleasesScreen,
        )

        await self._push_screen_exclusive(ProjectReleasesScreen(project_key))

    async def action_view_project_repositories(self, project_key: str) -> None:
        from gojeera.components.screens.projects.project_repositories_screen import (
            ProjectRepositoriesScreen,
        )

        await self._push_screen_exclusive(ProjectRepositoriesScreen(project_key))

    def action_show_browse_work_item_palette(self) -> None:
        from gojeera.commands.providers.quick_navigation_provider import (
            QUICK_NAVIGATION_BROWSE_WORK_ITEM_PALETTE_ID,
        )

        self._open_sub_command_palette(
            QUICK_NAVIGATION_BROWSE_WORK_ITEM_PALETTE_ID,
            'Enter a work item key or Jira browse URL…',
        )

    def confirm_discard(self, callback: Callable[[bool | None], None]) -> None:
        from gojeera.components.screens.confirmation_screen import ConfirmationScreen

        self.push_screen(
            ConfirmationScreen('Discard unsaved changes and close this screen?'), callback
        )

    def action_toggle_footer_visibility(self) -> None:
        self.toggle_footer_visibility()

    def _setup_logging(self) -> None:
        self.logger = logging.getLogger('gojeera')
        self.logger.setLevel(CONFIGURATION.get().log_level or logging.WARNING)

        if jira_tui_log_file := os.getenv('GOJEERA_LOG_FILE'):
            log_file = Path(jira_tui_log_file).resolve()
        elif config_log_file := CONFIGURATION.get().log_file:
            log_file = Path(config_log_file).resolve()
        else:
            log_file = get_log_file()

        try:
            fh = logging.FileHandler(log_file, encoding='utf-8', delay=True)
        except Exception as error:
            self.logger.warning(
                'Failed to create log file handler',
                extra=build_log_extra({'error': str(error)}),
                exc_info=True,
            )
        else:
            fh.setLevel(CONFIGURATION.get().log_level or logging.WARNING)
            fh.setFormatter(
                JsonFormatter(
                    '%(asctime)s %(levelname)s %(message)s %(lineno)s %(module)s %(pathname)s '
                )
            )
            self.logger.addHandler(fh)

    def toggle_footer_visibility(self) -> None:
        config = CONFIGURATION.get()
        new_value = not config.show_footer
        config.show_footer = new_value
        self._apply_footer_visibility(new_value)

    def _apply_footer_visibility(self, visible: bool) -> None:
        for screen in self.screen_stack:
            for footer in screen.query(ExtendedFooter):
                footer.display = visible
        if visible:
            self.request_bindings_refresh()


if __name__ == '__main__':
    from rich.console import Console

    console = Console()

    try:
        settings = ApplicationConfiguration()

        async def check_auth() -> tuple[bool, str | None, JiraMyselfInfo | None]:
            from gojeera.internal.jira.controller import APIController

            try:
                api = APIController(configuration=settings)
                response = await api.myself()

                try:
                    await api.close()
                except Exception:  # nosec: B110
                    # Ignore client close errors during module cleanup.
                    pass

                if not response.success:
                    if response.error:
                        error = str(response.error)
                        error_msg = error.lower()

                        if (
                            'contextvar' in error_msg
                            or ('<' in error_msg and '0x' in error_msg)
                            or 'unauthorized' in error_msg
                            or '401' in error_msg
                        ):
                            return False, 'Please check your credentials.', None
                        elif 'forbidden' in error_msg or '403' in error_msg:
                            return False, 'Access forbidden. Please check your permissions.', None
                        else:
                            return False, error, None
                    return False, 'Please check your credentials.', None

                if response.result is None:
                    return False, 'Authentication succeeded but no user info received.', None

                user_info: JiraMyselfInfo = response.result
                return True, None, user_info

            except Exception as e:
                error = str(e)
                error_msg = error.lower()

                if 'contextvar' in error_msg or ('<' in error_msg and '0x' in error_msg):
                    return False, 'Please check your credentials.', None
                elif 'certificate' in error_msg or 'ssl' in error_msg:
                    return False, 'SSL certificate error.', None
                elif 'connection' in error_msg:
                    return (
                        False,
                        'Connection error. Please check your network and Jira instance URL.',
                        None,
                    )
                elif 'timeout' in error_msg:
                    return False, 'Connection timed out.', None
                else:
                    return False, error, None

        event_loop = asyncio.new_event_loop()
        try:
            success, error_message, user_info = event_loop.run_until_complete(check_auth())
        finally:
            event_loop.close()

        if not success:
            console.print(f'[bold red]Authentication failed:[/bold red] {error_message}')
            sys.exit(1)

        JiraApp(settings, user_info=user_info).run()
    except Exception as e:
        console.print(f'[bold red]Error:[/bold red] {e!s}')
        sys.exit(1)
