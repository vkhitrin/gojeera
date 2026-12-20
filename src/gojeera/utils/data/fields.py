from collections.abc import Callable
from enum import Enum
from typing import Any

from textual.app import ComposeResult
from textual.containers import Grid
from textual.reactive import reactive
from textual.widgets import Button, Static


class FieldMode(Enum):
    """Enum to distinguish between field creation and update contexts."""

    CREATE = 'create'
    UPDATE = 'update'


class BaseField:
    def setup_base_field(
        self,
        mode: FieldMode,
        field_id: str,
        title: str | None = None,
        required: bool = False,
    ) -> None:
        self.mode = mode
        self.field_id = field_id
        self.label_text = title or field_id
        self._required = required

        if required:
            add_class = getattr(self, 'add_class', None)
            if callable(add_class):
                add_class('required')

    @property
    def required(self) -> bool:
        return getattr(self, '_required', False)

    @required.setter
    def required(self, value: bool) -> None:
        self._required = value
        add_class = getattr(self, 'add_class', None)
        remove_class = getattr(self, 'remove_class', None)
        if value:
            if callable(add_class):
                add_class('required')
        elif callable(remove_class):
            remove_class('required')

    def mark_required(self) -> None:
        self.required = True


class BaseUpdateField:
    def setup_update_field(
        self,
        jira_field_key: str,
        original_value: Any = None,
        field_supports_update: bool = True,
    ) -> None:
        self.jira_field_key = jira_field_key
        self._original_value = original_value
        self._field_supports_update = field_supports_update

        if hasattr(self, 'disabled'):
            self.disabled = not field_supports_update

    @property
    def original_value(self) -> Any:
        return self._original_value

    @property
    def update_enabled(self) -> bool:
        return getattr(self, '_field_supports_update', True)

    @update_enabled.setter
    def update_enabled(self, value: bool) -> None:
        self._field_supports_update = value
        if hasattr(self, 'disabled'):
            self.disabled = not value

    @property
    def value_has_changed(self) -> bool:
        raise NotImplementedError('Subclasses must implement value_has_changed')


_UNSET = object()


def update_value_or_unset(value: Any) -> Any:
    return value if value else _UNSET


def require_update_mode(mode: FieldMode, operation: str) -> None:
    if mode != FieldMode.UPDATE:
        raise ValueError(f'{operation} only valid in UPDATE mode')


def require_create_mode(mode: FieldMode, operation: str) -> None:
    if mode != FieldMode.CREATE:
        raise ValueError(f'{operation} only valid in CREATE mode')


def normalized_selection_value(value: Any) -> str | None:
    from textual.widgets import Select

    if value is Select.NULL or not value:
        return None

    value_str = str(value).strip()
    if value_str and value_str != 'Select.NULL':
        return value_str
    return None


def selection_update_payload(value: Any, value_key: str) -> dict[str, str] | None:
    value_str = normalized_selection_value(value)
    if not value_str:
        return None

    return {value_key: value_str}


def optional_selection_value_has_changed(
    *,
    original_value: str | None,
    current_value: str | None,
) -> bool:
    if not original_value:
        return bool(current_value)

    if not current_value:
        return True

    return original_value != current_value


def configure_field_for_mode(
    widget: Any,
    *,
    mode: FieldMode,
    field_id: str,
    title: str | None = None,
    required: bool = False,
    original_value: Any = None,
    field_supports_update: bool = True,
    create_classes: list[str] | None = None,
    update_value: Any = _UNSET,
    on_update: Callable[[], None] | None = None,
) -> None:
    widget.setup_base_field(
        mode=mode,
        field_id=field_id,
        title=title,
        required=required,
    )

    if mode == FieldMode.UPDATE:
        widget.setup_update_field(
            jira_field_key=field_id,
            original_value=original_value,
            field_supports_update=field_supports_update,
        )
        if update_value is not _UNSET:
            widget.value = update_value
        if on_update is not None:
            on_update()
        return

    for class_name in create_classes or []:
        widget.add_class(class_name)


def configure_compact_field_for_mode(
    widget: Any,
    **kwargs: Any,
) -> None:
    kwargs.pop('compact', None)
    configure_field_for_mode(widget, **kwargs)


def configure_select_field_for_mode(
    widget: Any,
    **kwargs: Any,
) -> None:
    configure_compact_field_for_mode(
        widget,
        create_classes=['surface-input-select'],
        **kwargs,
    )


class ValidationUtils:
    """Shared validation utilities for field widgets."""

    @staticmethod
    def is_empty_or_whitespace(value: str | None) -> bool:
        if value is None:
            return True
        if value == '':
            return True
        return value.strip() == ''

    @staticmethod
    def values_differ(original: Any, current: Any, ignore_whitespace: bool = True) -> bool:
        if ignore_whitespace and isinstance(original, str) and isinstance(current, str):
            return original.strip() != current.strip()
        return original != current


class PendingChangesWidget(Grid, can_focus=False):
    """Transparent footer widget exposing save and discard actions for pending changes."""

    PENDING_LABEL = 'Save'
    DISCARD_LABEL = '𐄂'

    DEFAULT_CSS = """
    PendingChangesWidget {
        width: 100%;
        height: 1;
        background: transparent;
        margin: 0;
        padding: 0;
        align: center middle;
        grid-size: 3 1;
        grid-columns: 1fr 1 3;
    }

    PendingChangesWidget > Button {
        height: 1;
        background: transparent;
    }
    """

    has_pending_changes = reactive(False)
    is_loading = reactive(False)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.can_focus = False
        self.display = True

    def compose(self) -> ComposeResult:
        save_button = Button(
            self.PENDING_LABEL,
            id='work-item-fields-pending-changes-button',
        )
        discard_button = Button(
            self.DISCARD_LABEL,
            id='work-item-fields-discard-changes-button',
            classes='modal-action-button modal-action-button--danger',
        )
        save_button.display = False
        discard_button.display = False
        yield save_button
        yield Static('', id='work-item-fields-pending-changes-spacer')
        yield discard_button

    @property
    def button(self) -> Button:
        return self.save_button

    @property
    def save_button(self) -> Button:
        return self.query_one('#work-item-fields-pending-changes-button', expect_type=Button)

    @property
    def discard_button(self) -> Button:
        return self.query_one('#work-item-fields-discard-changes-button', expect_type=Button)

    def _update_button_visibility(self, *, is_visible: bool) -> None:
        self.save_button.display = is_visible
        self.discard_button.display = is_visible

    def watch_has_pending_changes(self, has_pending_changes: bool) -> None:
        self._update_button_visibility(is_visible=has_pending_changes or self.is_loading)

    def watch_is_loading(self, is_loading: bool) -> None:
        self._update_button_visibility(is_visible=self.has_pending_changes or is_loading)
        self.save_button.disabled = is_loading
        self.discard_button.disabled = is_loading
        self.save_button.label = self.PENDING_LABEL
        self.loading = is_loading
