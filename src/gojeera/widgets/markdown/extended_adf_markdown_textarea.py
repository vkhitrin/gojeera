import asyncio
from contextlib import suppress
import logging

from textual import on
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.timer import Timer
from textual.widgets import Label, TabPane, TextArea
from textual.widgets._tabbed_content import ContentTab
from textual.worker import Worker

from gojeera.utils.data.fields import BaseField, FieldMode
from gojeera.utils.markdown.adf_helpers import render_markdown_checkboxes, text_to_adf
from gojeera.widgets.markdown.extended_textarea import ExtendedTextArea
from gojeera.widgets.markdown.gojeera_markdown import GojeeraMarkdown
from gojeera.widgets.navigation.extended_jumper import set_jump_mode
from gojeera.widgets.navigation.extended_tabbed_content import ExtendedTabbedContent
from gojeera.widgets.selection.delayed_lookup import cancel_delayed_lookup, schedule_delayed_lookup

logger = logging.getLogger('gojeera')
ADF_WARNING_LOOKUP_DELAY_SECONDS = 0.15


def _adf_warnings_for_text(text: str) -> list[str] | None:
    try:
        _, warnings = text_to_adf(text, track_warnings=True)
        return warnings
    except Exception:
        return None


class ExtendedADFMarkdownTextArea(Vertical, BaseField):
    """
    ExtendedADFMarkdownTextArea widget with tabbed interface for edit and preview modes.
    """

    DEFAULT_CSS = """
    ExtendedADFMarkdownTextArea {
        height: 12;
        min-height: 12;
        max-height: 12;
        padding: 0;
        margin-bottom: 0;
        background: $surface-lighten-1;
    }

    ExtendedADFMarkdownTextArea TabbedContent {
        height: 12;
        min-height: 12;
        max-height: 12;
        background: $surface-lighten-1;
    }

    ExtendedADFMarkdownTextArea TabPane {
        padding: 0;
        height: 12;
    }

    ExtendedADFMarkdownTextArea TextArea {
        height: 10;
        min-height: 10;
        max-height: 10;
        padding: 0;
        background: $surface-lighten-1;
        overflow-y: scroll;
        scrollbar-gutter: stable;
        scrollbar-size-vertical: 1;
        scrollbar-size-horizontal: 1;
    }

    ExtendedADFMarkdownTextArea VerticalScroll {
        height: 10;
        min-height: 10;
        max-height: 10;
        background: $surface-lighten-1;
        overflow-y: scroll;
        scrollbar-gutter: stable;
        scrollbar-size-vertical: 1;
    }

    ExtendedADFMarkdownTextArea GojeeraMarkdown {
        height: auto;
        padding: 0;
        margin: 0;
    }

    ExtendedADFMarkdownTextArea .adf-warning {
        background: $warning-darken-1;
        color: $text;
        padding: 1;
        margin-top: 1;
    }

    """

    def __init__(
        self,
        field_id: str = 'description',
        required: bool = False,
        mode: FieldMode = FieldMode.CREATE,
        initial_text: str = '',
        initial_wrap_width_hint: int | None = None,
    ):
        super().__init__(id=field_id)

        self.setup_base_field(
            mode=mode,
            field_id=field_id,
            title='ExtendedADFMarkdownTextArea',
            required=required,
        )

        self._required = required
        self._text = initial_text
        self._initial_text = initial_text
        self._initial_wrap_width_hint = initial_wrap_width_hint
        self._suppress_initial_textarea_change = bool(initial_text)
        self._adf_warnings: list[str] = []
        self._preview_source: str | None = None
        self._warning_result: tuple[str, list[str]] | None = None
        self._pending_warning_text: str | None = None
        self._warning_timer: Timer | None = None
        self._warning_worker: Worker | None = None

    def compose(self) -> ComposeResult:
        with ExtendedTabbedContent(id=f'{self.id}-tabs'):
            with TabPane('Edit', id=f'{self.id}-edit-tab'):
                textarea = ExtendedTextArea(
                    self._text,
                    id=f'{self.id}-textarea',
                    language='markdown',
                    compact=True,
                    initial_wrap_width_hint=self._initial_wrap_width_hint,
                )
                yield textarea

            with TabPane('Preview', id=f'{self.id}-preview-tab'):
                with VerticalScroll(id=f'{self.id}-preview-scroll'):
                    yield GojeeraMarkdown('_No content to preview_', id=f'{self.id}-markdown')

        warning_label = Label('', id=f'{self.id}-warnings', classes='adf-warning')
        warning_label.display = False
        yield warning_label

    @property
    def textarea(self) -> TextArea:
        return self.query_one(f'#{self.id}-textarea', TextArea)

    @property
    def tabbed_content(self) -> ExtendedTabbedContent:
        return self.query_one(f'#{self.id}-tabs', ExtendedTabbedContent)

    @property
    def markdown_preview(self) -> GojeeraMarkdown:
        return self.query_one(f'#{self.id}-markdown', GojeeraMarkdown)

    @property
    def warning_label(self) -> Label:
        return self.query_one(f'#{self.id}-warnings', Label)

    @property
    def text(self) -> str:
        try:
            text_value = self.textarea.text if hasattr(self.textarea, 'text') else self._text
            return text_value
        except Exception:
            return self._text

    @text.setter
    def text(self, value: str) -> None:
        self._text = value
        with suppress(NoMatches):
            self.textarea.text = value

    @property
    def required(self) -> bool:
        return self._required

    def mark_required(self) -> None:
        self._required = True

    @on(TextArea.Changed)
    def handle_textarea_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id == f'{self.id}-textarea':
            self._text = event.text_area.text
            if (
                self._suppress_initial_textarea_change
                and event.text_area.text == self._initial_text
            ):
                self._suppress_initial_textarea_change = False
                self._adf_warnings = []
                self._update_warning_display()
                self._update_tab_label()
                return
            self._suppress_initial_textarea_change = False

            self._schedule_adf_warning_check(self._text)

    @on(ExtendedTabbedContent.TabActivated)
    def handle_tab_activated(self, event: ExtendedTabbedContent.TabActivated) -> None:
        if event.pane.id == f'{self.id}-preview-tab':
            with suppress(NoMatches):
                current_text = self.textarea.text if hasattr(self.textarea, 'text') else ''
                if current_text != self._preview_source:
                    preview_text = (
                        render_markdown_checkboxes(current_text)
                        if current_text.strip()
                        else '_No content to preview_'
                    )
                    self.markdown_preview.update(preview_text)
                    self._preview_source = current_text
                self._schedule_adf_warning_check(current_text, delay=0)

    def get_value_for_create(self) -> str | None:
        text = self.text.strip() if self.text else ''
        return text if text else None

    def set_original_value(self, value: str) -> None:
        pass

    def make_jumpable(self) -> None:
        with suppress(NoMatches):
            content_tabs = list(self.tabbed_content.query(ContentTab))
            for content_tab in content_tabs:
                content_tab.can_focus = False
                set_jump_mode(content_tab, 'click')

            set_jump_mode(self.textarea, 'focus')

    def get_jumper_focus_target(self) -> TextArea | None:
        """Return the underlying textarea used for keyboard input."""

        try:
            return self.textarea
        except Exception:
            return None

    def insert_mention(self, account_id: str, display_name: str, base_url: str) -> None:
        """Insert a user mention at the current cursor position."""
        try:
            mention_text = f'[@{display_name}]({base_url}/jira/people/{account_id})'

            self.textarea.focus()
            self.textarea.insert(mention_text)
            self._text = self.textarea.text

        except NoMatches:
            self.notify('Editor unavailable. Mention was not inserted.', severity='warning')

    def _schedule_adf_warning_check(
        self,
        text: str,
        *,
        delay: float = ADF_WARNING_LOOKUP_DELAY_SECONDS,
    ) -> None:
        if text == self._pending_warning_text and (delay > 0 or self._warning_worker is not None):
            return

        self._warning_timer, self._warning_worker = cancel_delayed_lookup(
            self._warning_timer,
            self._warning_worker,
        )
        self._pending_warning_text = None
        cached = self._warning_result
        use_cached_warnings = cached is not None and cached[0] == text
        warnings = cached[1] if use_cached_warnings else []
        if warnings != self._adf_warnings:
            self._adf_warnings = warnings
            self._update_warning_display()
            self._update_tab_label()
        if use_cached_warnings or not text.strip():
            return

        self._pending_warning_text = text
        if delay == 0:
            self._warning_worker = self.run_worker(self._check_adf_warnings_async(text))
            return

        self._warning_timer = schedule_delayed_lookup(
            self,
            lambda: self._check_adf_warnings_async(text),
            worker_attr='_warning_worker',
            delay=delay,
        )

    async def _check_adf_warnings_async(self, text: str) -> None:
        warnings = await asyncio.to_thread(_adf_warnings_for_text, text)
        if text == self._pending_warning_text:
            self._pending_warning_text = None
            self._warning_timer = None
            self._warning_worker = None
        if text != self._text:
            return
        self._warning_result = (text, warnings) if warnings is not None else None
        self._adf_warnings = warnings or []
        self._update_warning_display()
        self._update_tab_label()

    def on_unmount(self) -> None:
        self._warning_timer, self._warning_worker = cancel_delayed_lookup(
            self._warning_timer,
            self._warning_worker,
        )
        self._pending_warning_text = None
        self._preview_source = None
        self._warning_result = None

    def _update_warning_display(self) -> None:
        with suppress(NoMatches):
            if self._adf_warnings:
                warning_text = '⚠ ADF Conversion Warnings:\n' + '\n'.join(
                    f'  • {w}' for w in self._adf_warnings
                )
                self.warning_label.update(warning_text)
                self.warning_label.display = True
            else:
                self.warning_label.display = False

    def _update_tab_label(self) -> None:
        with suppress(NoMatches):
            content_tabs = list(self.tabbed_content.query(ContentTab))

            for tab in content_tabs:
                label_str = (
                    str(tab._label)
                    if hasattr(tab, '_label')
                    else str(tab.label)
                    if hasattr(tab, 'label')
                    else ''
                )

                if 'Preview' in label_str:
                    if self._adf_warnings:
                        tab.update('Preview ⚠')
                    else:
                        tab.update('Preview')
                    break
