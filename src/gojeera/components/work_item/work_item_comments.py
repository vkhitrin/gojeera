import asyncio
from dataclasses import dataclass
from datetime import UTC
import logging
from typing import TYPE_CHECKING, Any, cast
import webbrowser

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import (
    Container,
    Horizontal,
    Vertical,
    VerticalScroll,
)
from textual.css.query import NoMatches
from textual.reactive import Reactive, reactive
from textual.widget import MountError
from textual.widgets import Static
from textual.worker import Worker

from gojeera.internal.jira.controller import APIControllerResponse
from gojeera.internal.jira.work_item_permissions import (
    ADD_COMMENT_PERMISSIONS,
    MISSING_ADD_COMMENT_PERMISSION_ERROR_PREFIX,
    WorkItemPermissionCache,
)
from gojeera.internal.models.work_items import (
    WorkItemComment,
    _build_attachment_markdown_details,
)
from gojeera.utils.jira.urls import build_external_url_for_work_item
from gojeera.utils.ui.runtime import request_bindings_refresh
from gojeera.widgets.markdown.gojeera_markdown import GojeeraMarkdown

if TYPE_CHECKING:
    from gojeera.app import JiraApp


logger = logging.getLogger(__name__)
COMMENT_RENDER_BATCH_SIZE = 20


@dataclass(frozen=True, slots=True)
class _CommentRenderContext:
    work_item_key: str | None
    is_service_desk: bool
    base_url: str | None
    media_attachments: dict[str, tuple[str, str | None]]
    ordered_attachments: list[tuple[str, str | None]]


def _comment_sort_time(comment: WorkItemComment) -> float:
    timestamp = comment.updated or comment.created
    if timestamp is None:
        return float('-inf')
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    return timestamp.timestamp()


def _apply_comment_result_to_collection(
    current_comments: list[WorkItemComment] | None,
    comment: WorkItemComment,
    mode: str,
) -> list[WorkItemComment]:
    existing_comments = current_comments or []
    if mode == 'edit':
        return [comment if item.id == comment.id else item for item in existing_comments]
    return [comment, *existing_comments]


def _apply_comment_body_override(
    comment: WorkItemComment, comment_body_markdown: str | None
) -> WorkItemComment:
    if not comment_body_markdown:
        return comment
    return WorkItemComment(
        id=comment.id,
        author=comment.author,
        created=comment.created,
        updated=comment.updated,
        update_author=comment.update_author,
        body=comment_body_markdown,
        rendered_body=None,
        jsd_public=comment.jsd_public,
    )


def _resolve_comment_screen_result(
    result: dict[str, object] | str | None,
) -> WorkItemComment | None:
    if not isinstance(result, dict):
        return None

    comment = result.get('comment')
    if not isinstance(comment, WorkItemComment):
        return None

    comment_body_markdown = result.get('comment_body_markdown')
    if comment_body_markdown is not None and not isinstance(comment_body_markdown, str):
        comment_body_markdown = str(comment_body_markdown)

    return _apply_comment_body_override(comment, comment_body_markdown)


def _handle_comment_screen_result(
    widget,
    result: dict[str, object] | str | None,
    *,
    work_item_key: str | None,
    success_message: str | None = None,
) -> WorkItemComment | None:
    resolved = _resolve_comment_screen_result(result)
    if resolved is None:
        return None

    comment = resolved
    if success_message:
        widget.notify(success_message, title=work_item_key or '')
    return comment


def _inspect_adf_body(body: object) -> dict[str, object]:
    if not isinstance(body, dict):
        return {
            'top_level_node_types': [],
            'media_node_count': 0,
            'media_node_types': [],
        }
    body_dict = cast(dict[str, Any], body)

    top_level_node_types: list[str] = []
    media_node_count = 0
    media_node_types: set[str] = set()

    def visit(node: object, *, is_top_level: bool = False) -> None:
        nonlocal media_node_count
        if not isinstance(node, dict):
            return
        node_dict = cast(dict[str, Any], node)

        node_type = node_dict.get('type')
        if isinstance(node_type, str):
            if is_top_level:
                top_level_node_types.append(node_type)
            if node_type.startswith('media'):
                media_node_count += 1
                media_node_types.add(node_type)

        content = node_dict.get('content')
        if isinstance(content, list):
            for child in content:
                visit(child)

    content = body_dict.get('content')
    if isinstance(content, list):
        for child in content:
            visit(child, is_top_level=True)

    return {
        'top_level_node_types': top_level_node_types,
        'media_node_count': media_node_count,
        'media_node_types': sorted(media_node_types),
    }


def _convert_comment_bodies(
    comments: list[WorkItemComment],
    base_url: str | None,
    media_attachment_details: dict[str, tuple[str, str | None]],
    ordered_attachment_details: list[tuple[str, str | None]],
) -> list[str]:
    from gojeera.utils.markdown.adf_helpers import convert_adf_to_markdown

    contents: list[str] = []
    for comment in comments:
        if isinstance(comment.body, str):
            contents.append(comment.body)
        elif comment.body is not None:
            contents.append(
                convert_adf_to_markdown(
                    comment.body,
                    base_url,
                    rendered_body=comment.rendered_body,
                    media_attachment_details=media_attachment_details,
                    ordered_attachment_details=ordered_attachment_details,
                )
            )
        else:
            contents.append('')
    return contents


class CommentContainer(Vertical, can_focus=False):
    """A container representing a single comment."""

    DEFAULT_CSS = """
    CommentContainer {
        height: auto;
        padding: 0 1;
        margin: 0;
        background: transparent;
        color: $foreground;
    }

    CommentContainer.-selected {
        background: transparent;
        color: $foreground;
    }

    CommentContainer.-selected .comment-author {
        color: $primary;
    }

    CommentContainer.-selected .comment-metadata {
        color: $text;
        text-style: none;
        border-bottom: solid $primary-darken-2;
    }

    CommentContainer > Vertical {
        height: auto;
        padding: 0;
        margin: 0;
        background: transparent;
    }
    """

    def __init__(self, *args, **kwargs):
        self._work_item_key: str | None = kwargs.pop('work_item_key', None)
        self._comment_id: str | None = kwargs.pop('comment_id', None)
        self._comment_body: str = kwargs.pop('comment_body', '')
        self._comment_author_id: str | None = kwargs.pop('comment_author_id', None)
        self._rendered_comment: WorkItemComment | None = kwargs.pop('rendered_comment', None)
        super().__init__(*args, **kwargs)

    async def on_click(self, event) -> None:
        event.stop()

        parent = self.parent
        if isinstance(parent, CommentsScrollView):
            containers = parent.comment_containers
            for i, container in enumerate(containers):
                if container._comment_id == self._comment_id:
                    parent.select_comment_at(i)
                    break

    def _can_modify_comment(self, action: str) -> bool:
        if not self._work_item_key:
            return False

        application = cast('JiraApp', self.app)
        current_user_id = (
            application.atlassian_context.user_info.account_id
            if application.atlassian_context.user_info
            else None
        )
        if not current_user_id:
            self.notify(
                'Unable to determine current user',
                severity='error',
                title=self._work_item_key,
            )
            return False

        if not (self._comment_author_id and current_user_id == self._comment_author_id):
            self.notify(
                f'You can only {action} your own comments',
                severity='warning',
                title=self._work_item_key,
            )
            return False

        return True

    async def action_delete_comment(self) -> None:
        from gojeera.components.screens.confirmation_screen import ConfirmationScreen

        if not self._can_modify_comment('delete'):
            return

        await self.app.push_screen(
            ConfirmationScreen('Are you sure you want to delete the comment?'),
            callback=self.handle_delete_choice,
        )

    async def action_edit_comment(self) -> None:
        from gojeera.components.screens.editing.comment_screen import CommentScreen

        if not self._can_modify_comment('edit'):
            return

        if self._comment_id:
            await self.app.push_screen(
                CommentScreen(
                    mode='edit',
                    work_item_key=self._work_item_key,
                    comment_id=self._comment_id,
                    initial_text=self._comment_body,
                ),
                callback=self.handle_edit_result,
            )
        else:
            self.notify(
                'Comment information not available',
                severity='warning',
                title=self._work_item_key or '',
            )

    def action_open_comment_in_browser(self) -> None:
        if not self._work_item_key:
            return

        if self._comment_id:
            url = build_external_url_for_work_item(
                self._work_item_key,
                cast('JiraApp', self.app),
                focused_comment_id=self._comment_id,
            )
            if url:
                webbrowser.open_new_tab(url)
                self.notify('Opening comment in browser', title=self._work_item_key)
            else:
                self.notify(
                    'Unable to build comment URL', severity='warning', title=self._work_item_key
                )
        else:
            self.notify(
                'Comment information not available', severity='warning', title=self._work_item_key
            )

    def handle_edit_result(self, result: dict[str, object] | str | None) -> None:
        comment = _handle_comment_screen_result(
            self,
            result,
            work_item_key=self._work_item_key,
            success_message='Comment updated successfully',
        )
        if comment is None:
            return

        current = self.parent
        while current is not None:
            if isinstance(current, WorkItemCommentsWidget):
                current.comments = _apply_comment_result_to_collection(
                    current.comments,
                    comment,
                    'edit',
                )
                break
            current = current.parent

    def handle_delete_choice(self, result: bool | None) -> None:
        if result and self._work_item_key and self._comment_id:
            self.run_worker(self.delete_comment(self._work_item_key, self._comment_id))

    def _update_comments_after_delete(self) -> None:
        current = self.parent
        while current is not None:
            if isinstance(current, WorkItemCommentsWidget):
                if current.comments:
                    updated_comments: list[WorkItemComment] = []
                    for comment in current.comments:
                        if comment.id == self._comment_id:
                            continue
                        updated_comments.append(comment)
                    current.comments = updated_comments
                break
            current = current.parent

    async def delete_comment(self, work_item_key: str, comment_id: str) -> None:
        """Delete a comment associated with the work item.

        Args:
            work_item_key: the key of the work item whose comment we want to remove.
            comment_id: the ID of the comment we want to remove.

        Returns:
            `None`
        """
        application = cast('JiraApp', self.app)
        response: APIControllerResponse = await application.api.delete_comment(
            work_item_key, comment_id
        )
        if not response.success:
            self.notify(
                f'Failed to delete the comment: {response.error}',
                severity='error',
                title=work_item_key,
            )
        else:
            self.notify('Comment deleted successfully', title=work_item_key)
            application.adjust_loaded_comment_total(work_item_key, -1)
            self._update_comments_after_delete()


class CommentsScrollView(VerticalScroll):
    """Custom VerticalScroll with vim-style navigation."""

    DEFAULT_CSS = """
    CommentsScrollView {
        height: 1fr;
        padding: 0;
    }
    """

    BINDINGS = [
        Binding(
            'ctrl+n',
            'new_comment',
            'New comment',
            tooltip='Add a comment to the loaded work item',
            priority=True,
        ),
        Binding('j', 'cursor_down', 'Next comment', show=False),
        Binding('k', 'cursor_up', 'Previous comment', show=False),
        Binding('down', 'cursor_down', 'Next comment', show=False),
        Binding('up', 'cursor_up', 'Previous comment', show=False),
        Binding(
            'ctrl+o',
            'open_comment_in_browser',
            'Open in browser',
        ),
        Binding('ctrl+e', 'edit_comment', 'Edit comment'),
        Binding('ctrl+d', 'delete_comment', 'Delete comment'),
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._selected_index: int = 0
        self._selected_comment_id: str | None = None

    def _get_comments_widget(self) -> 'WorkItemCommentsWidget | None':
        current = self.parent
        while current is not None:
            if isinstance(current, WorkItemCommentsWidget):
                return current
            current = current.parent
        return None

    @property
    def comment_containers(self) -> list[CommentContainer]:
        widget = self._get_comments_widget()
        if widget is not None:
            return widget.comment_containers
        return []

    @property
    def selected_comment(self) -> CommentContainer | None:
        containers = self.comment_containers
        if containers and 0 <= self._selected_index < len(containers):
            return containers[self._selected_index]
        return None

    def _update_selection(self) -> None:
        containers = self.comment_containers
        for i, container in enumerate(containers):
            if i == self._selected_index:
                container.add_class('-selected')
            else:
                container.remove_class('-selected')

    def select_comment_at(self, index: int, *, scroll_into_view: bool = True) -> bool:
        containers = self.comment_containers
        if not containers or not 0 <= index < len(containers):
            return False

        previous_index = self._selected_index
        self._selected_index = index
        self._selected_comment_id = containers[index]._comment_id

        if previous_index != index:
            if 0 <= previous_index < len(containers):
                containers[previous_index].remove_class('-selected')
            containers[index].add_class('-selected')
        else:
            containers[index].add_class('-selected')

        if scroll_into_view and (selected := self.selected_comment):
            self.scroll_to_widget(selected, animate=False)
        return True

    def action_cursor_down(self) -> None:
        containers = self.comment_containers
        if containers:
            self.select_comment_at(min(self._selected_index + 1, len(containers) - 1))
            self._request_more_if_near_end()

    def action_cursor_up(self) -> None:
        containers = self.comment_containers
        if containers:
            self.select_comment_at(max(self._selected_index - 1, 0))

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if round(old_value) != round(new_value):
            self._request_more_if_near_end()

    def _request_more_if_near_end(self) -> None:
        widget = self._get_comments_widget()
        if widget is None:
            return
        viewport_height = max(1, self.scrollable_content_region.height)
        if self.max_scroll_y - self.scroll_y <= viewport_height:
            widget.load_more_if_needed()

    def action_open_comment_in_browser(self) -> None:
        if selected := self.selected_comment:
            selected.action_open_comment_in_browser()

    async def action_edit_comment(self) -> None:
        if selected := self.selected_comment:
            await selected.action_edit_comment()

    async def action_delete_comment(self) -> None:
        if selected := self.selected_comment:
            await selected.action_delete_comment()

    def action_new_comment(self) -> None:
        widget = self._get_comments_widget()
        if widget is not None and widget.can_add_comment:
            widget.action_add_comment()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        del parameters
        if action == 'new_comment':
            widget = self._get_comments_widget()
            return widget.can_add_comment if widget is not None else False
        return True


class WorkItemCommentsWidget(Vertical, can_focus=False):
    """A container for displaying the comments of a work item using VerticalScroll."""

    DEFAULT_CSS = """
    WorkItemCommentsWidget {
        width: 100%;
        height: 1fr;
        background: transparent;
        scrollbar-size-vertical: 1;
    }

    WorkItemCommentsWidget > .tab-content-container {
        width: 100%;
        height: 1fr;
    }
    """

    comments: Reactive[list[WorkItemComment] | None] = reactive(None, always_update=True)
    displayed_count: Reactive[int] = reactive(0)
    is_loading: Reactive[bool] = reactive(False, always_update=True)

    def __init__(self):
        super().__init__(id='work_item_comments')
        self._work_item_key = None
        self._work_item_is_service_desk = False
        self._permission_cache = WorkItemPermissionCache(
            app_getter=lambda: cast('JiraApp', self.app),
            on_loaded=self._handle_permission_loaded,
        )
        self._permission_worker: Worker | None = None
        self._comment_render_context: _CommentRenderContext | None = None
        self._comment_render_lock = asyncio.Lock()
        self._comment_indices: dict[str, int] = {}
        self._comment_containers: list[CommentContainer] = []
        self._pending_focus_comment_id: str | None = None
        self._comment_render_generation = 0
        self.pagination_complete = True

    @property
    def help_anchor(self) -> str:
        return '#comments'

    @property
    def work_item_key(self):
        return self._work_item_key

    @work_item_key.setter
    def work_item_key(self, value: str | None):
        if value != self._work_item_key:
            if self._permission_worker is not None and not self._permission_worker.is_finished:
                self._permission_worker.cancel()
            self._permission_worker = None
        self._work_item_key = value
        if self.is_mounted:
            self._request_bindings_refresh()

    @property
    def work_item_is_service_desk(self) -> bool:
        return self._work_item_is_service_desk

    @work_item_is_service_desk.setter
    def work_item_is_service_desk(self, value: bool):
        self._work_item_is_service_desk = value

    @property
    def content_container(self) -> Container:
        return self.query_one(
            '.tab-content-container',
            expect_type=Container,
        )

    @property
    def comments_scroll_view(self) -> CommentsScrollView:
        return self.query_one(CommentsScrollView)

    @property
    def comment_containers(self) -> list[CommentContainer]:
        return self._comment_containers

    @property
    def can_add_comment(self) -> bool:
        if not self.work_item_key:
            return False
        permission_response = self._permission_cache.cached_response(
            self.work_item_key,
            ADD_COMMENT_PERMISSIONS,
        )
        return (
            permission_response is None
            or permission_response.success
            or not (permission_response.error or '').startswith(
                MISSING_ADD_COMMENT_PERMISSION_ERROR_PREFIX
            )
        )

    def compose(self) -> ComposeResult:
        with Container(classes='tab-content-container') as content:
            content.display = True

            yield CommentsScrollView(
                id='comments-scroll-view',
                classes='tab-scroll-surface tab-scroll-surface--persistent',
            )

    def on_mount(self) -> None:
        self.content_container.can_focus = False

    def show_loading(self) -> None:
        self.is_loading = True

    def hide_loading(self) -> None:
        self.is_loading = False

    def watch_is_loading(self, loading: bool) -> None:
        self.loading = loading
        self.content_container.loading = loading

    def save_comment(self, result: dict[str, object] | str | None) -> None:
        comment = _handle_comment_screen_result(
            self,
            result,
            work_item_key=self.work_item_key,
            success_message='Comment added successfully' if self.work_item_key else None,
        )
        if comment is None:
            return
        if self.work_item_key:
            application = cast('JiraApp', self.app)
            application.adjust_loaded_comment_total(self.work_item_key, 1)
        self.comments = _apply_comment_result_to_collection(self.comments, comment, 'new')

    def action_add_comment(self) -> None:
        if self.work_item_key:
            self.run_worker(
                self._open_add_comment_screen_if_permitted(self.work_item_key),
                exclusive=True,
                group='add-comment-permission',
            )

    def _handle_permission_loaded(
        self,
        work_item_key: str,
        _permissions: tuple[str, ...],
        _permission_response: APIControllerResponse | None,
    ) -> None:
        if self.is_mounted and work_item_key == self.work_item_key:
            self._request_bindings_refresh()

    def _request_bindings_refresh(self) -> None:
        request_bindings_refresh(self)

    async def _get_add_comment_permission(
        self,
        work_item_key: str,
    ) -> APIControllerResponse | None:
        return await self._permission_cache.get(
            work_item_key,
            ADD_COMMENT_PERMISSIONS,
            action_name='add comments',
        )

    def load_permission_if_needed(self) -> None:
        work_item_key = self.work_item_key
        if not work_item_key:
            return
        if (
            self._permission_cache.cached_response(work_item_key, ADD_COMMENT_PERMISSIONS)
            is not None
        ):
            return
        if self._permission_worker is not None and not self._permission_worker.is_finished:
            return
        self._permission_worker = self.run_worker(
            self._get_add_comment_permission(work_item_key),
            exclusive=True,
            group='add-comment-permission-load',
        )

    def load_more_if_needed(self) -> None:
        if self.pagination_complete or not self.work_item_key:
            return
        application = cast('JiraApp', self.app)
        application.load_more_work_item_comments(self.work_item_key)

    async def _open_add_comment_screen_if_permitted(self, work_item_key: str) -> None:
        from gojeera.components.screens.editing.comment_screen import CommentScreen

        permission_response = await self._get_add_comment_permission(work_item_key)
        if permission_response is not None and not permission_response.success:
            return

        await self.app.push_screen(
            CommentScreen(
                mode='new',
                work_item_key=work_item_key,
                work_item_is_service_desk=self.work_item_is_service_desk,
            ),
            self.save_comment,
        )

    def focus_comment_by_id(self, comment_id: str) -> None:
        self._pending_focus_comment_id = comment_id
        self.call_after_refresh(self._apply_pending_comment_focus)

    def _focus_comment_by_id(self, comment_id: str) -> bool:
        scroll_view = self.comments_scroll_view
        index = self._comment_indices.get(comment_id)
        if index is None:
            return False

        containers = self.comment_containers
        if not 0 <= index < len(containers):
            return False

        target = containers[index]
        scroll_view.select_comment_at(index, scroll_into_view=False)
        self.call_after_refresh(lambda: scroll_view.scroll_to_widget(target, animate=False))
        self.call_after_refresh(lambda: scroll_view.focus())
        return True

    def _restore_comment_selection(self, scroll_view: CommentsScrollView) -> None:
        selected_comment_id = scroll_view._selected_comment_id
        if selected_comment_id:
            index = self._comment_indices.get(selected_comment_id)
            if index is not None:
                scroll_view.select_comment_at(index, scroll_into_view=False)
                return
        if self._comment_containers:
            scroll_view.select_comment_at(0, scroll_into_view=False)

    def _apply_pending_comment_focus(self) -> None:
        comment_id = self._pending_focus_comment_id
        if not comment_id or not self.is_attached:
            return

        if self._focus_comment_by_id(comment_id):
            self._pending_focus_comment_id = None
            return

        if not self._comment_indices and self.comments:
            return

        self._pending_focus_comment_id = None
        self.notify(
            'Comment not found on the loaded work item',
            severity='warning',
            title=self.work_item_key,
        )

    async def _clear_rendered_comments(self) -> None:
        await self.comments_scroll_view.remove_children()
        self._comment_containers = []
        self._comment_indices = {}
        self._comment_render_context = None

    def _build_comment_container(
        self,
        comment: WorkItemComment,
        content: str,
        *,
        context: _CommentRenderContext,
        attachments_widget: Any,
    ) -> CommentContainer:
        inner_container = Vertical(classes='comment-item-inner')
        header_row = Horizontal(classes='comment-header-row')

        author_name = comment.author.display_name if comment.author else 'Unknown'
        title_text = Text(author_name, style='bold')
        header_row.compose_add_child(Static(title_text, classes='comment-author'))
        inner_container.compose_add_child(header_row)

        posted_date = comment.created_on() if comment.created else 'Unknown date'
        subtitle_parts = [posted_date]
        if comment.updated and comment.created and comment.updated != comment.created:
            subtitle_parts.append(f'(edited {comment.updated_on()})')

        subtitle_text = Text(' '.join(subtitle_parts), style='dim')
        if context.is_service_desk and comment.jsd_public is False:
            subtitle_text.append(' Private', style='red')
        inner_container.compose_add_child(Static(subtitle_text, classes='comment-metadata'))

        if content:
            markdown_widget = GojeeraMarkdown(
                content,
                classes='comment-body',
                jira_base_url=context.base_url,
            )
            markdown_widget.can_focus = False
            inner_container.compose_add_child(markdown_widget)
        else:
            if comment.body is None:
                render_reason = 'comment.body is None'
            elif isinstance(comment.body, str):
                render_reason = 'comment.body is empty string'
            else:
                render_reason = 'convert_adf_to_markdown returned empty content'
            body_details = _inspect_adf_body(comment.body)

            logger.error(
                'Unable to display comment body; rendering fallback message',
                extra={
                    'work_item_key': context.work_item_key,
                    'comment_id': comment.id,
                    'reason': render_reason,
                    'body_type': type(comment.body).__name__,
                    'has_rendered_body': bool(comment.rendered_body),
                    'attachment_count': len(getattr(attachments_widget, 'attachments', None) or []),
                    'media_attachment_details_count': len(context.media_attachments),
                    **body_details,
                },
            )
            inner_container.compose_add_child(
                Static(
                    Text(
                        'Unable to display the comment. Open the link above to view it.',
                        style='bold orange',
                    ),
                    classes='comment-error',
                )
            )

        comment_container = CommentContainer(
            work_item_key=context.work_item_key,
            comment_id=comment.id,
            comment_body=content,
            comment_author_id=comment.author.account_id if comment.author else None,
            rendered_comment=comment,
            id=f'comment-{comment.id}',
        )
        comment_container.compose_add_child(inner_container)
        return comment_container

    async def watch_comments(self, items: list[WorkItemComment] | None) -> None:
        """Watch for changes to comments."""
        self._comment_render_generation += 1
        render_generation = self._comment_render_generation
        async with self._comment_render_lock:
            if render_generation == self._comment_render_generation:
                await self._render_comments(items, render_generation)

    async def _render_comments(
        self, items: list[WorkItemComment] | None, render_generation: int
    ) -> None:
        if not self.is_attached:
            return

        try:
            scroll_view = self.comments_scroll_view
        except NoMatches:
            return

        if not scroll_view.is_attached:
            return

        if not items:
            with self.app.batch_update():
                await self._clear_rendered_comments()
                self.hide_loading()
                self.displayed_count = 0
            return

        sorted_items = sorted(items, key=_comment_sort_time, reverse=True)
        attachments_widget = getattr(self.app, 'work_item_attachments_widget', None)
        if attachments_widget is None:
            screen = getattr(self.app, 'screen', None)
            attachments_widget = getattr(screen, 'work_item_attachments_widget', None)
        attachments = getattr(attachments_widget, 'attachments', None)
        media_attachment_details, ordered_attachment_details = _build_attachment_markdown_details(
            attachments
        )
        base_url = getattr(
            getattr(getattr(self.app, 'atlassian_context', None), 'server_info', None),
            'base_url',
            None,
        )
        context = _CommentRenderContext(
            self.work_item_key,
            self.work_item_is_service_desk,
            base_url,
            media_attachment_details,
            ordered_attachment_details,
        )
        current_comments = {comment.id: comment for comment in sorted_items}
        containers_by_id: dict[str, CommentContainer] = {}
        if context == self._comment_render_context:
            for container in self._comment_containers:
                comment = container._rendered_comment
                if comment is not None and comment == current_comments.get(comment.id):
                    containers_by_id[comment.id] = container
        if (
            self.displayed_count == len(sorted_items)
            and [containers_by_id.get(comment.id) for comment in sorted_items]
            == self._comment_containers
        ):
            self.hide_loading()
            return

        render_items = [comment for comment in sorted_items if comment.id not in containers_by_id]
        contents = []
        if render_items:
            contents = await asyncio.to_thread(
                _convert_comment_bodies,
                render_items,
                context.base_url,
                context.media_attachments,
                context.ordered_attachments,
            )
        if render_generation != self._comment_render_generation or not scroll_view.is_attached:
            return

        kept_widgets = set(containers_by_id.values())
        removed_widgets = [
            container for container in self._comment_containers if container not in kept_widgets
        ]
        if removed_widgets:
            with self.app.batch_update():
                await scroll_view.remove_children(removed_widgets)
            self._comment_containers = [
                container for container in self._comment_containers if container in kept_widgets
            ]
            self._reindex_comments()
        self._comment_render_context = context

        for chunk_start in range(0, len(render_items), COMMENT_RENDER_BATCH_SIZE):
            if render_generation != self._comment_render_generation or not scroll_view.is_attached:
                return
            chunk_end = min(chunk_start + COMMENT_RENDER_BATCH_SIZE, len(render_items))
            chunk = [
                self._build_comment_container(
                    render_items[index],
                    contents[index],
                    context=context,
                    attachments_widget=attachments_widget,
                )
                for index in range(chunk_start, chunk_end)
            ]
            try:
                with self.app.batch_update():
                    await scroll_view.mount(*chunk)
            except MountError:
                return
            self._comment_containers.extend(chunk)
            for comment, container in zip(render_items[chunk_start:chunk_end], chunk, strict=True):
                containers_by_id[comment.id] = container
                self._comment_indices[comment.id] = len(self._comment_indices)
            if chunk_start == 0:
                self.hide_loading()
            if chunk_end < len(render_items):
                await asyncio.sleep(0)

        if render_generation != self._comment_render_generation or not scroll_view.is_attached:
            return

        ordered_containers = [containers_by_id[comment.id] for comment in sorted_items]
        if ordered_containers != self._comment_containers:
            with self.app.batch_update():
                for index, container in enumerate(ordered_containers):
                    if scroll_view.children[index] is not container:
                        scroll_view.move_child(container, before=index)
                self._comment_containers = ordered_containers
                self._reindex_comments()
        self.hide_loading()

        self._restore_comment_selection(scroll_view)

        self.displayed_count = len(sorted_items)
        self._apply_pending_comment_focus()
        if not self.pagination_complete:
            self.call_after_refresh(scroll_view._request_more_if_near_end)

    def _reindex_comments(self) -> None:
        self._comment_indices = {
            container._comment_id: index
            for index, container in enumerate(self._comment_containers)
            if container._comment_id is not None
        }
