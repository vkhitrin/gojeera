from itertools import zip_longest
import logging
from types import MethodType
from typing import TYPE_CHECKING, cast

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Center, Container, VerticalGroup, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import ContentSwitcher, TabbedContent, TabPane
from textual.widgets._tabbed_content import ContentTab, ContentTabs, Tab
from textual.widgets._tabs import Underline

from gojeera.utils.ui.focus import focus_first_available
from gojeera.utils.ui.runtime import request_bindings_refresh

if TYPE_CHECKING:
    from gojeera.app import JiraApp


logger = logging.getLogger('gojeera')


def _highlight_active_full_width(self: ContentTabs, animate: bool = True) -> None:
    """Move the underline bar to span the full active tab region, including padding."""
    del animate
    underline = self.query_one(Underline)
    try:
        self.query_one('#tabs-list > Tab.-active')
    except NoMatches:
        object.__setattr__(underline, 'show_highlight', False)
        object.__setattr__(underline, 'highlight_start', 0)
        object.__setattr__(underline, 'highlight_end', 0)
        return

    object.__setattr__(underline, 'show_highlight', True)

    def move_underline(animate: bool) -> None:
        del animate
        try:
            active_tab = self.query_one('#tabs-list > Tab.-active')
        except NoMatches:
            return

        start, end = active_tab.virtual_region.column_span
        object.__setattr__(underline, 'highlight_start', start)
        object.__setattr__(underline, 'highlight_end', end)

    self.call_after_refresh(move_underline, False)


class ExtendedTabbedContent(TabbedContent):
    """Custom TabbedContent that handles Tab navigation in a custom manner."""

    can_focus = True

    DEFAULT_CSS = """
    ExtendedTabbedContent > ContentTabs ContentTab {
        background: transparent;
        color: $text-muted;
    }

    ExtendedTabbedContent > ContentTabs ContentTab.-badged {
        padding: 0 0 0 1;
    }

    ExtendedTabbedContent > ContentTabs ContentTab:hover,
    ExtendedTabbedContent > ContentTabs ContentTab:focus {
        background: $primary-muted;
        color: $text-primary;
        text-style: bold;
    }

    ExtendedTabbedContent > ContentTabs:focus ContentTab.-active {
        background: $primary-muted;
        color: $text-primary;
        text-style: bold;
    }

    ExtendedTabbedContent > ContentTabs .underline--bar {
        color: $primary;
    }
    """

    BINDINGS = [
        Binding(
            key='ctrl+n',
            action='add_attachment',
            description='New Attachment',
            tooltip='Attach file to work item',
            show=True,
        ),
        Binding(
            key='ctrl+n',
            action='create_work_item_subtask',
            description='Create Subtask',
            tooltip='Create Subtask',
            show=True,
        ),
        Binding(
            key='ctrl+n',
            action='link_work_item',
            description='Link Work Item',
            tooltip='Link to another work item',
            show=True,
        ),
        Binding(
            key='ctrl+n',
            action='add_remote_link',
            description='New Web Link',
            tooltip='Add a new remote link',
            show=True,
        ),
        Binding(
            key='ctrl+n',
            action='add_comment',
            description='New Comment',
            tooltip='Add a new comment',
            show=True,
        ),
    ]

    def __init__(self, *titles: str, external_content: bool = False, **kwargs) -> None:
        super().__init__(*titles, **kwargs)
        self.external_content = external_content
        self._tab_base_labels: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        pane_content = [
            self._set_id(
                (
                    content
                    if isinstance(content, TabPane)
                    else TabPane(title or self.render_str(f'Tab {index}'), content)
                ),
                self._generate_tab_id(),
            )
            for index, (title, content) in enumerate(zip_longest(self.titles, self._tab_content), 1)
        ]
        tabs = [
            ContentTab(
                content._title,
                content.id or '',
                disabled=content.disabled,
            )
            for content in pane_content
        ]

        content_tabs = ContentTabs(*tabs, active=self._initial or None, tabbed_content=self)
        object.__setattr__(
            content_tabs,
            '_highlight_active',
            MethodType(_highlight_active_full_width, content_tabs),
        )
        yield content_tabs

        with ContentSwitcher(initial=self._initial or None):
            yield from pane_content

    @property
    def tabs_widget(self) -> ContentTabs:
        return self.query_one(ContentTabs)

    @property
    def tab_count(self) -> int:
        return self.tabs_widget.tab_count

    def get_tab(self, pane_id: str | TabPane) -> Tab:
        target_id = pane_id.id if isinstance(pane_id, TabPane) else pane_id
        return self.tabs_widget.get_content_tab(target_id)

    @staticmethod
    def _label_text(label: object) -> str:
        if isinstance(label, str):
            return label
        plain = getattr(label, 'plain', None)
        if isinstance(plain, str):
            return plain
        return str(label)

    def _tab_base_label(self, tab_id: str) -> str:
        if tab_id not in self._tab_base_labels:
            self._tab_base_labels[tab_id] = self._label_text(self.get_tab(tab_id).label)
        return self._tab_base_labels[tab_id]

    def set_tab_badge(self, tab_id: str, badge: int | str | None) -> None:
        tab = self.get_tab(tab_id)
        base_label = self._tab_base_label(tab_id)
        show_badge = (isinstance(badge, int) and badge > 0) or (
            isinstance(badge, str) and bool(badge)
        )
        if show_badge:
            tab.add_class('-badged')
            tab.label = f'{base_label}[bold $text-primary] {badge} [/]'
        else:
            tab.remove_class('-badged')
            tab.label = base_label

    def hide_tab(self, tab_id: str) -> None:
        self.tabs_widget.hide(tab_id)
        if self.active == tab_id:
            visible_tabs = self.visible_tab_ids()
            if visible_tabs:
                self.active = visible_tabs[0]

    def show_tab(self, tab_id: str) -> None:
        self.tabs_widget.show(tab_id)

    def visible_tab_ids(self) -> list[str]:
        return [
            pane.id
            for pane in self.query(TabPane)
            if pane.id and self.get_tab(pane.id) is not None and self.get_tab(pane.id).display
        ]

    def _sync_external_content(self, active: str) -> None:
        if not self.external_content:
            return

        panel = cast('JiraApp', self.app).mounted_information_panel
        if panel is not None and panel.content_switcher.current != panel.pane_id_for_tab(active):
            panel.set_active_tab(active)

    def _watch_active(self, active: str) -> None:
        super()._watch_active(active)
        self._sync_external_content(active)

    def on_focus(self) -> None:
        self._request_bindings_refresh()

    def on_descendant_focus(self) -> None:
        self._request_bindings_refresh()

    def _request_bindings_refresh(self) -> None:
        request_bindings_refresh(self)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        del parameters
        if action == 'edit_work_item_info':
            return self.active == 'tab-description'
        if action == 'add_attachment':
            return self.active == 'tab-attachments'
        if action == 'create_work_item_subtask':
            return self.active == 'tab-subtasks'
        if action == 'link_work_item':
            return self.active == 'tab-related'
        if action == 'add_remote_link':
            return self.active == 'tab-links'
        if action == 'add_comment':
            if self.active != 'tab-comments':
                return False
            try:
                comments_widget = cast('JiraApp', self.app).work_item_comments_widget
            except NoMatches:
                return False
            return comments_widget.can_add_comment
        return True

    async def action_edit_work_item_info(self) -> None:
        if self.active == 'tab-description':
            info_container = cast('JiraApp', self.app).work_item_info_container
            await info_container.action_edit_work_item_info()

    async def action_add_attachment(self) -> None:
        if self.active == 'tab-attachments':
            attachments_widget = cast('JiraApp', self.app).work_item_attachments_widget
            await attachments_widget.action_add_attachment()

    async def action_create_work_item_subtask(self) -> None:
        if self.active == 'tab-subtasks':
            await cast('JiraApp', self.app).action_create_work_item_subtask()

    async def action_link_work_item(self) -> None:
        if self.active == 'tab-related':
            links_widget = cast('JiraApp', self.app).related_work_items_widget
            await links_widget.action_link_work_item()

    async def action_add_remote_link(self) -> None:
        if self.active == 'tab-links':
            remote_links_widget = cast('JiraApp', self.app).work_item_remote_links_widget
            await remote_links_widget.action_add_remote_link()

    def action_add_comment(self) -> None:
        if self.active == 'tab-comments':
            comments_widget = cast('JiraApp', self.app).work_item_comments_widget
            comments_widget.action_add_comment()

    def _active_focus_pane(self):
        active_pane = self.get_pane(self.active)
        if not self.external_content:
            return active_pane
        panel = cast('JiraApp', self.app).mounted_information_panel
        return panel.get_active_pane() if panel is not None else active_pane

    def focus_active_content_or_tabs(self) -> None:
        """Focus visible content after a keyboard-driven tab change."""
        active_pane = self._active_focus_pane()
        candidates = list(active_pane.walk_children()) if active_pane else []
        focus_first_available(*candidates, self.tabs_widget)

    def activate_from_content(self, tab_id: str) -> None:
        """Activate a tab and hand focus from the previous content to the new content."""
        self.active = tab_id
        self.call_after_refresh(self.focus_active_content_or_tabs)

    def action_focus_content(self) -> None:
        focused = self.screen.focused

        if focused is self or (focused and isinstance(focused, (ContentTab, ContentTabs))):
            active_pane = self._active_focus_pane()
            if active_pane:
                for child in active_pane.walk_children():
                    if isinstance(child, (Container, VerticalScroll, VerticalGroup, Center)):
                        continue

                    can_focus = getattr(child, 'can_focus', False)
                    focusable = getattr(child, 'focusable', False)

                    if can_focus and focusable:
                        focus = getattr(child, 'focus', None)
                        if callable(focus):
                            focus()

                        scroll_visible = getattr(child, 'scroll_visible', None)
                        if callable(scroll_visible):
                            scroll_visible()
                        return

        self.screen.focus_next()

    def action_focus_previous_or_tabs(self) -> None:
        focused = self.screen.focused

        if focused:
            active_pane = self._active_focus_pane()
            if active_pane and focused in active_pane.walk_children():
                first_focusable = None
                for child in active_pane.walk_children():
                    can_focus = getattr(child, 'can_focus', False)
                    focusable = getattr(child, 'focusable', False)

                    if can_focus and focusable:
                        first_focusable = child
                        break

                if focused == first_focusable:
                    self.tabs_widget.focus()
                    return

        self.screen.focus_previous()
