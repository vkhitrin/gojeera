from collections.abc import Callable
from contextlib import suppress
import logging
from typing import TYPE_CHECKING, Any, cast

from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalGroup
from textual.css.query import NoMatches
from textual.widget import Widget
from textual.widgets import Label, Select

from gojeera.internal.jira.fields import CustomFieldType
from gojeera.internal.store.config import CONFIGURATION
from gojeera.utils.data.fields import FieldMode
from gojeera.utils.data.mappings import get_nested
from gojeera.widgets.inputs.date_input import DateInput
from gojeera.widgets.inputs.date_time_input import DateTimeInput
from gojeera.widgets.inputs.numeric_input import NumericInput
from gojeera.widgets.inputs.text_input import TextInput
from gojeera.widgets.inputs.url import URL
from gojeera.widgets.selection.async_selection import AsyncSelectionWidget
from gojeera.widgets.selection.multi_select import MultiSelect, extract_sprint_ids
from gojeera.widgets.selection.selection import SelectionWidget
from gojeera.widgets.selection.user_picker import UserPicker
from gojeera.widgets.work_item.work_item_labels import WorkItemLabels

if TYPE_CHECKING:
    from gojeera.app import JiraApp

logger = logging.getLogger('gojeera')


def apply_field_control_classes(widget: Widget) -> Widget:
    missing_classes: list[str] = []
    if not widget.has_class('field_control'):
        missing_classes.append('field_control')
    if str(widget.styles.width) != '1fr':
        widget.styles.width = '1fr'

    if isinstance(widget, (TextInput, NumericInput, URL, DateInput, DateTimeInput)):
        if not widget.has_class('field-control-input'):
            missing_classes.append('field-control-input')
    elif isinstance(widget, (Select, SelectionWidget, UserPicker)):
        if not widget.has_class('field-control-select'):
            missing_classes.append('field-control-select')
    elif isinstance(widget, (MultiSelect, WorkItemLabels)):
        if not widget.has_class('field-control-tags'):
            missing_classes.append('field-control-tags')

    if missing_classes:
        widget.add_class(*missing_classes)

    return widget


class StaticFieldsWidgets(VerticalGroup):
    DEFAULT_CSS = """
    StaticFieldsWidgets {
        layout: vertical;
        margin: 0 1 0 0;
        padding: 0;
        height: auto;
    }

    StaticFieldsWidgets > * {
        height: auto;
        width: 100%;
    }

    StaticFieldsWidgets > .field-row-slot > Horizontal {
        width: 100%;
        height: auto;
        align: center middle;
    }
    
    StaticFieldsWidgets > .field-row-slot > Horizontal > Label.pending_field_label {
        color: $warning;
    }
    """


class DynamicFieldsWidgets(VerticalGroup):
    """Container for dynamically generated field widgets."""

    DEFAULT_CSS = """
    DynamicFieldsWidgets {
        layout: stream;
        margin: 0 1 0 0;
        padding: 0;
        height: auto;
    }

    DynamicFieldsWidgets > * {
        height: auto;
        width: 100%;
    }

    DynamicFieldsWidgets > DynamicFieldWrapper,
    DynamicFieldsWidgets > .dynamic-field-container {
        width: 100%;
        height: auto;
    }

    DynamicFieldsWidgets > .dynamic-row-spaced {
        margin-top: 1;
    }

    DynamicFieldsWidgets > .field-row-slot > Horizontal {
        width: 100%;
        height: auto;
    }
    """


class DynamicFieldWrapper(Horizontal):
    """
    Wrapper for dynamic field widgets that provides a horizontal layout with label.
    """

    DEFAULT_CSS = """
    DynamicFieldWrapper {
        width: 100%;
        height: auto;
        align: center middle;
    }
    
    DynamicFieldWrapper > Label.pending_field_label {
        color: $warning;
    }
    """

    def __init__(
        self,
        widget_factory: Callable[[], Widget],
        title: str,
        required: bool = False,
        widget_class: type[Widget] | None = None,
        tooltip: str | None = None,
    ):
        super().__init__()
        self._widget_factory = widget_factory
        self._widget: Widget | None = None
        self._label: Label | None = None
        self._title = title
        self._required = required
        self._widget_class = widget_class
        self.tooltip = tooltip

    def materialize(self) -> None:
        if self._label is None:
            label = Label(self._title)
            label.add_class('field_label')
            label.tooltip = self.tooltip
            self._label = label

        if self._widget is None:
            self._widget = self._widget_factory()
            apply_field_control_classes(self._widget)
            self._widget.tooltip = self.tooltip

    def compose(self) -> ComposeResult:
        self.materialize()
        if self._label is not None:
            yield self._label
        if self._widget is not None:
            yield self._widget

    @property
    def widget(self) -> Widget | None:
        return self._widget

    @property
    def widget_class(self) -> type[Widget] | None:
        return self._widget_class

    @property
    def required(self) -> bool:
        return self._required

    @property
    def jira_field_key(self) -> str:
        if self._widget is not None:
            return str(getattr(self._widget, 'jira_field_key', ''))
        return ''

    @property
    def update_enabled(self) -> bool:
        if self._widget is not None and hasattr(self._widget, 'update_enabled'):
            return bool(self._widget.update_enabled)
        return True

    @property
    def value_has_changed(self) -> bool:
        if self._widget:
            return getattr(self._widget, 'value_has_changed', False)
        return False

    def update_label_styling(self) -> None:
        with suppress(NoMatches):
            from textual.widgets import Label

            label = self.query_one(Label)

            widget_enabled = self.update_enabled
            has_changed = self.value_has_changed

            if widget_enabled and has_changed:
                label.add_class('pending_field_label')
            else:
                label.remove_class('pending_field_label')

    def update_metadata(
        self,
        *,
        title: str,
        required: bool,
        tooltip: str | None,
    ) -> None:
        self._title = title
        self._required = required
        self.tooltip = tooltip

        if self._label is not None:
            self._label.update(title)
            self._label.tooltip = tooltip

        if self._widget is not None:
            self._widget.tooltip = tooltip
            if hasattr(self._widget, 'label_text'):
                cast(Any, self._widget).label_text = title
            if hasattr(self._widget, 'title'):
                cast(Any, self._widget).title = title
            if hasattr(self._widget, 'required'):
                try:
                    cast(Any, self._widget).required = required
                except AttributeError:
                    pass

    def get_value_for_update(self):
        if self._widget:
            try:
                method = getattr(self._widget, 'get_value_for_update', None)
                if callable(method):
                    return method()
            except AttributeError:
                pass
        return None

    def get_value_for_create(self):
        if self._widget:
            try:
                method = getattr(self._widget, 'get_value_for_create', None)
                if callable(method):
                    return method()
            except AttributeError:
                pass
        return None


class FieldMetadata:
    """
    Parsed field metadata from Jira metadata.
    """

    def __init__(self, raw_metadata: dict, *, fallback_id: str = ''):
        """
        Initialize from raw Jira field metadata.

        Args:
            raw_metadata: Dictionary from Jira's create or edit metadata
        """
        self.raw = raw_metadata
        self.field_id: str = raw_metadata.get('fieldId') or fallback_id
        self.name: str = raw_metadata.get('name', '')
        self.description: str | None = raw_metadata.get('description')
        self.key: str = raw_metadata.get('key', '')
        self.required: bool = raw_metadata.get('required', False)
        self.schema: dict = raw_metadata.get('schema', {})
        self.custom_type: str | None = self.schema.get('custom')
        self.schema_type: str = self.schema.get('type', '')
        self.allowed_values: list[dict] = raw_metadata.get('allowedValues', [])
        self.has_default: bool = raw_metadata.get('hasDefaultValue', False)
        self.default_value: dict | None = raw_metadata.get('defaultValue')
        self.operations: list[str] = raw_metadata.get('operations') or []

    @property
    def is_labels_array(self) -> bool:
        return (
            self.field_id == 'labels'
            and self.schema_type.lower() == 'array'
            and self.schema.get('items') == 'string'
        )

    def selection_default(self, initial_value: Any) -> tuple[bool, Any]:
        if self.has_default and self.default_value:
            default_id = self.default_value.get('id')
            return False, str(default_id) if default_id is not None else Select.NULL
        return True, initial_value

    @property
    def supports_update(self) -> bool:
        return any(op in self.operations for op in ['set', 'add', 'edit', 'remove'])

    @property
    def is_custom_field(self) -> bool:
        return self.custom_type is not None

    def __repr__(self) -> str:
        return f'FieldMetadata(field_id={self.field_id!r}, name={self.name!r}, custom_type={self.custom_type!r})'


def build_field_tooltip(field_metadata: dict[str, Any] | FieldMetadata) -> str | None:
    """Build tooltip text from Jira field metadata."""

    if isinstance(field_metadata, FieldMetadata):
        field_id = field_metadata.field_id
        description = field_metadata.description
        is_custom_field = field_metadata.is_custom_field
    else:
        field_id = str(field_metadata.get('fieldId') or field_metadata.get('id') or '')
        description = field_metadata.get('description')
        is_custom_field = field_id.startswith('customfield_') or bool(
            get_nested(field_metadata, 'schema', 'custom')
        )

    parts: list[str] = []
    if isinstance(description, str):
        normalized_description = description.strip()
        if normalized_description:
            parts.append(normalized_description)

    if is_custom_field and field_id:
        parts.append(f'({field_id})')

    return '\n\n'.join(parts) if parts else None


class AllowedValuesParser:
    """
    Parses Jira allowedValues into Select widget options.
    """

    @staticmethod
    def parse_options(allowed_values: list[Any] | None) -> list[tuple[str, str]]:
        """
        Parse allowedValues into Select-compatible options.

        Args:
            allowed_values: List of value dictionaries from Jira metadata

        Returns:
            List of (display_name, id) tuples for Select widget
        """
        options: list[tuple[str, str]] = []

        if not isinstance(allowed_values, list):
            return options
        for value in allowed_values:
            if not isinstance(value, dict):
                continue
            if 'languageCode' in value and 'displayName' in value:
                display_value = value.get('displayName', '')
                value_id = value.get('languageCode', '')
            else:
                display_value = value.get('name') or value.get('value', '')
                value_id = value.get('id', '')
            if display_value and value_id is not None and value_id != '':
                options.append((str(display_value), str(value_id)))
        return options

    @staticmethod
    def selection_options(
        allowed_values: list[dict] | None, current_value: Any
    ) -> tuple[list[tuple[str, str]], str | None]:
        """Keep the stored ID selectable even when Jira has retired its option."""
        options, selected = AllowedValuesParser.multi_select_options(
            allowed_values, [current_value] if current_value is not None else []
        )
        return options, selected[0] if selected else None

    @staticmethod
    def multi_select_options(
        allowed_values: list[dict] | None,
        current_values: list[Any] | None,
        *,
        mode: FieldMode = FieldMode.UPDATE,
    ) -> tuple[list[tuple[str, str]], list[str]]:
        """Preserve existing Jira tags even when allowedValues is absent or incomplete."""
        options = AllowedValuesParser.parse_options(allowed_values)
        names = {key: name for name, key in options}
        ids = dict(options)
        selected = []
        for item in current_values or []:
            if isinstance(item, dict):
                name = str(
                    item.get('name')
                    or item.get('value')
                    or item.get('displayName')
                    or item.get('title')
                    or ''
                )
                key = item.get('id', item.get('languageCode', ids.get(name)))
            elif isinstance(item, (str, int)):
                name = str(item)
                key = name if name in names else ids.get(name, name)
            else:
                key = getattr(item, 'id', None)
                name = getattr(item, 'name', '')
            if key is None or key == '':
                continue
            key = str(key)
            selected.append(key)
            if mode == FieldMode.UPDATE:
                names.setdefault(key, name or key)

        # Textual tags are keyed by their label. A renamed or retired choice
        # can share its label with a new one but must keep its original ID.
        labels: set[str] = set()
        options = []
        for key, name in names.items():
            while name in labels:
                name = f'{name} ({key})'
            labels.add(name)
            options.append((name, key))
        return options, selected


class WidgetBuilder:
    """
    Factory methods for creating mode-aware widgets.
    """

    @staticmethod
    def _build_mode_widget(
        mode: FieldMode,
        *,
        create_factory: Callable[[], Widget],
        update_factory: Callable[[], Widget],
    ) -> Widget:
        if mode == FieldMode.CREATE:
            return create_factory()
        return update_factory()

    @staticmethod
    def _field_kwargs(
        metadata: FieldMetadata,
        *,
        mode: FieldMode,
        required: bool | None = None,
        original_value: Any = None,
    ) -> dict[str, Any]:
        return {
            'mode': mode,
            'field_id': metadata.field_id,
            'title': metadata.name,
            'required': metadata.required if required is None else required,
            'original_value': original_value,
            'field_supports_update': metadata.supports_update if mode == FieldMode.UPDATE else True,
        }

    @staticmethod
    def _normalize_update_string_value(current_value: Any) -> str:
        if isinstance(current_value, str):
            return current_value
        if current_value is None:
            return ''
        return str(current_value) if current_value else ''

    @staticmethod
    def _extract_user_account_id(current_value: Any) -> str | None:
        if not current_value:
            return None
        if isinstance(current_value, dict):
            account_id = (
                current_value.get('accountId')
                or current_value.get('account_id')
                or current_value.get('id')
            )
            return str(account_id) if account_id else None
        if isinstance(current_value, str):
            return current_value
        return None

    @staticmethod
    def _extract_user_display_name(current_value: Any) -> str | None:
        if isinstance(current_value, dict):
            display_name = (
                current_value.get('displayName')
                or current_value.get('display_name')
                or current_value.get('name')
            )
            return str(display_name) if display_name else None
        return None

    @staticmethod
    def _selection_allows_blank(metadata: FieldMetadata, initial_value: Any) -> bool:
        if metadata.field_id == 'priority' or metadata.schema_type.lower() == 'priority':
            return False
        return initial_value == Select.NULL or not metadata.required

    @staticmethod
    def _resolve_option_value_id(value: Any, options: list[tuple[str, str]]) -> str | None:
        if value is None or value == Select.NULL:
            return None

        valid_ids = {value_id for _name, value_id in options}
        name_to_id = dict(options)

        if isinstance(value, dict):
            value_id = value.get('id')
            if value_id is not None and str(value_id) in valid_ids:
                return str(value_id)

            for display_key in ('name', 'value'):
                display_value = value.get(display_key)
                if display_value is not None and str(display_value) in name_to_id:
                    return str(name_to_id[str(display_value)])
            return None

        value_str = str(value)
        if value_str in valid_ids:
            return value_str
        if value_str in name_to_id:
            return str(name_to_id[value_str])
        return None

    @staticmethod
    def _multi_select_for_mode(
        mode: FieldMode,
        metadata: FieldMetadata,
        *,
        options: list[tuple[str, str]],
        initial_value: list[str] | None = None,
        original_value: list[str] | None = None,
    ) -> MultiSelect:
        return MultiSelect(
            mode=mode,
            field_id=metadata.field_id,
            options=options,
            title=metadata.name,
            required=metadata.required,
            initial_value=initial_value if mode == FieldMode.CREATE else [],
            original_value=original_value if mode == FieldMode.UPDATE else [],
            field_supports_update=metadata.supports_update if mode == FieldMode.UPDATE else True,
        )

    @staticmethod
    def _wrap_dynamic_field(
        widget_factory: Callable[[], Widget],
        metadata: FieldMetadata,
        *,
        widget_class: type[Widget] | None = None,
    ) -> Widget:
        return DynamicFieldWrapper(
            widget_factory,
            metadata.name,
            metadata.required,
            widget_class=widget_class,
            tooltip=build_field_tooltip(metadata),
        )

    @staticmethod
    def _build_simple_input(
        widget_cls: type[NumericInput] | type[URL],
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: Any = None,
    ) -> Widget:
        def create_widget():
            return widget_cls(
                **WidgetBuilder._field_kwargs(metadata, mode=mode, original_value=current_value)
            )

        return WidgetBuilder._wrap_dynamic_field(create_widget, metadata)

    @staticmethod
    def _build_temporal_input(
        widget_cls: type[DateInput] | type[DateTimeInput],
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: str | None = None,
    ) -> Widget:
        def create_widget():
            widget = widget_cls(
                **WidgetBuilder._field_kwargs(
                    metadata,
                    mode=mode,
                    original_value=current_value if mode == FieldMode.UPDATE else None,
                )
            )

            if mode == FieldMode.UPDATE and metadata.required:
                widget.valid_empty = False

            return widget

        return WidgetBuilder._wrap_dynamic_field(create_widget, metadata)

    @staticmethod
    def build_user_picker(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: Any = None,
    ) -> Widget:
        def create_widget():
            user_kwargs = WidgetBuilder._field_kwargs(
                metadata,
                mode=mode,
                original_value=WidgetBuilder._extract_user_account_id(current_value),
            )
            display_name = WidgetBuilder._extract_user_display_name(current_value)
            return WidgetBuilder._build_mode_widget(
                mode,
                create_factory=lambda: UserPicker(
                    **user_kwargs,
                    original_display_name=display_name,
                ),
                update_factory=lambda: UserPicker(
                    **user_kwargs,
                    original_display_name=display_name,
                ),
            )

        return WidgetBuilder._wrap_dynamic_field(create_widget, metadata)

    @staticmethod
    def build_numeric(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: float | None = None,
    ) -> Widget:
        return WidgetBuilder._build_simple_input(NumericInput, mode, metadata, current_value)

    @staticmethod
    def build_selection(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: Any = None,
    ) -> Widget:
        def create_widget():
            if mode == FieldMode.UPDATE:
                options, selected = AllowedValuesParser.selection_options(
                    metadata.allowed_values, current_value
                )
                return SelectionWidget(
                    **WidgetBuilder._field_kwargs(metadata, mode=mode, original_value=selected),
                    options=options,
                    allow_blank=not metadata.required or selected is None,
                )

            options = AllowedValuesParser.parse_options(metadata.allowed_values)
            allow_blank, init_val = metadata.selection_default(Select.NULL)
            if current_value is not None:
                init_val = (
                    WidgetBuilder._resolve_option_value_id(current_value, options) or Select.NULL
                )
            return SelectionWidget(
                **WidgetBuilder._field_kwargs(metadata, mode=mode),
                options=options,
                initial_value=init_val,
                allow_blank=allow_blank
                and WidgetBuilder._selection_allows_blank(metadata, init_val),
            )

        return WidgetBuilder._wrap_dynamic_field(create_widget, metadata)

    @staticmethod
    def build_team_selection(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: Any = None,
    ) -> Widget:
        if mode == FieldMode.CREATE and current_value is None:
            current_value = metadata.default_value
        options, selected = AllowedValuesParser.selection_options(
            metadata.allowed_values, current_value
        )

        def create_widget() -> AsyncSelectionWidget:
            async def load_team_options() -> list[tuple[str, str]]:
                response = await cast('JiraApp', widget.app).api.get_atlassian_teams()
                if not response.success:
                    raise RuntimeError(response.error or 'Unable to load teams.')
                return [(team['name'], team['id']) for team in response.result or []]

            widget = AsyncSelectionWidget(
                **WidgetBuilder._field_kwargs(metadata, mode=mode, original_value=selected),
                option_loader=load_team_options,
                options=options,
                initial_value=selected or Select.NULL,
                # A required, initially empty picker must wait for team options.
                allow_blank=True,
                prompt='',
                value_key=None,
            )
            return widget

        return WidgetBuilder._wrap_dynamic_field(create_widget, metadata)

    @staticmethod
    def build_date(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: str | None = None,
    ) -> Widget:
        return WidgetBuilder._build_temporal_input(
            DateInput,
            mode,
            metadata,
            current_value,
        )

    @staticmethod
    def build_datetime(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: str | None = None,
    ) -> Widget:
        return WidgetBuilder._build_temporal_input(
            DateTimeInput,
            mode,
            metadata,
            current_value,
        )

    @staticmethod
    def build_text(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: Any = None,
    ) -> Widget:
        update_value = WidgetBuilder._normalize_update_string_value(current_value)
        text_kwargs = WidgetBuilder._field_kwargs(
            metadata,
            mode=mode,
            original_value=update_value,
        )
        return WidgetBuilder._wrap_dynamic_field(
            lambda: WidgetBuilder._build_mode_widget(
                mode,
                create_factory=lambda: TextInput(**text_kwargs),
                update_factory=lambda: TextInput(**text_kwargs),
            ),
            metadata,
        )

    @staticmethod
    def build_url(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: str | None = None,
    ) -> Widget:
        return WidgetBuilder._build_simple_input(URL, mode, metadata, current_value)

    @staticmethod
    def build_labels(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: list[str] | None = None,
    ) -> Widget:
        def create_widget():
            initial_labels = current_value or []
            return WorkItemLabels(
                mode=mode,
                field_id=metadata.field_id,
                title=metadata.name,
                required=metadata.required,
                original_value=initial_labels,
                supports_update=metadata.supports_update,
            )

        return WidgetBuilder._wrap_dynamic_field(create_widget, metadata)

    @staticmethod
    def build_multicheckboxes(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: list[Any] | None = None,
    ) -> Widget:
        def create_widget():
            options, current_ids = AllowedValuesParser.multi_select_options(
                metadata.allowed_values, current_value, mode=mode
            )

            return WidgetBuilder._multi_select_for_mode(
                mode,
                metadata,
                options=options,
                initial_value=current_ids,
                original_value=current_ids,
            )

        return WidgetBuilder._wrap_dynamic_field(create_widget, metadata)

    @staticmethod
    def build_adf_textarea(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: dict | str | None = None,
    ) -> Widget:
        from gojeera.widgets.markdown.adf_textarea import ADFTextAreaWidget

        preconverted_markdown = ADFTextAreaWidget.convert_value_to_markdown(current_value)

        def create_widget():
            return ADFTextAreaWidget(
                mode=mode,
                field_id=metadata.field_id,
                title=metadata.name,
                required=metadata.required,
                original_value=current_value,
                field_supports_update=False,
                preconverted_markdown=preconverted_markdown,
            )

        return WidgetBuilder._wrap_dynamic_field(
            create_widget,
            metadata,
            widget_class=ADFTextAreaWidget,
        )

    @staticmethod
    def build_sprint_selection(
        mode: FieldMode,
        metadata: FieldMetadata,
        current_value: list[str] | None = None,
    ) -> Widget:
        """Build sprint selection widget with lazy loading.

        Args:
            mode: CREATE or UPDATE
            metadata: Field metadata from Jira
            current_value: Current sprint ID (int) for UPDATE mode

        Returns:
            DynamicFieldWrapper containing MultiSelect
        """

        def create_widget():
            return WidgetBuilder._multi_select_for_mode(
                mode,
                metadata,
                options=[],
                initial_value=current_value,
                original_value=current_value,
            )

        return WidgetBuilder._wrap_dynamic_field(create_widget, metadata)


def _field_data_summary(field_data: dict[str, Any]) -> tuple[str, str, str, bool]:
    return (
        field_data.get('fieldId', ''),
        field_data.get('key', ''),
        field_data.get('name', ''),
        field_data.get('required', False),
    )


def map_field_to_widget(
    mode: FieldMode,
    metadata: FieldMetadata,
    current_value: Any = None,
) -> Widget | None:
    builder = WidgetBuilder()

    if metadata.is_custom_field:
        custom_type = metadata.custom_type

        if custom_type in (CustomFieldType.ATLASSIAN_TEAM.value, CustomFieldType.RM_TEAM.value):
            return builder.build_team_selection(mode, metadata, current_value)

        elif custom_type == CustomFieldType.USER_PICKER.value:
            return builder.build_user_picker(mode, metadata, current_value)

        elif custom_type == CustomFieldType.FLOAT.value:
            return builder.build_numeric(mode, metadata, current_value)

        elif custom_type in (
            CustomFieldType.SELECT.value,
            CustomFieldType.SD_REQUEST_LANGUAGE.value,
        ):
            if metadata.allowed_values or mode == FieldMode.UPDATE:
                return builder.build_selection(mode, metadata, current_value)

        elif custom_type == CustomFieldType.DATE_PICKER.value:
            return builder.build_date(mode, metadata, current_value)

        elif custom_type == CustomFieldType.DATETIME.value:
            return builder.build_datetime(mode, metadata, current_value)

        elif custom_type == CustomFieldType.TEXT_FIELD.value:
            return builder.build_text(mode, metadata, current_value)

        elif custom_type == CustomFieldType.URL.value:
            return builder.build_url(mode, metadata, current_value)

        elif custom_type == CustomFieldType.LABELS.value:
            return builder.build_labels(mode, metadata, current_value)

        elif custom_type == CustomFieldType.MULTI_CHECKBOXES.value or custom_type in (
            CustomFieldType.MULTI_SELECT.value,
            CustomFieldType.SD_CUSTOMER_ORGANIZATIONS.value,
        ):
            return builder.build_multicheckboxes(mode, metadata, current_value)

        elif custom_type == CustomFieldType.GH_EPIC_LINK.value:
            return builder.build_text(mode, metadata, current_value)

        elif custom_type == CustomFieldType.GH_SPRINT.value:
            # Check if sprint selection feature is enabled
            config = CONFIGURATION.get()
            if config.enable_sprint_selection:
                sprint_ids = extract_sprint_ids(current_value)

                return builder.build_sprint_selection(mode, metadata, sprint_ids or None)
            else:
                # Fallback to text input if feature disabled
                return builder.build_text(mode, metadata, current_value)

        elif custom_type == CustomFieldType.TEXTAREA.value:
            if mode == FieldMode.UPDATE:
                return builder.build_adf_textarea(mode, metadata, current_value)
            else:
                return None

        logger.warning(f'Unsupported custom field type: {custom_type} for {metadata.name}')

    else:
        schema_type = metadata.schema_type.lower()

        if schema_type == 'number':
            return builder.build_numeric(mode, metadata, current_value)

        elif schema_type == 'date':
            return builder.build_date(mode, metadata, current_value)

        elif mode == FieldMode.CREATE and metadata.is_labels_array:
            return builder.build_labels(mode, metadata, current_value)

        elif (
            schema_type == 'array'
            and metadata.allowed_values
            and (
                metadata.field_id in ('components', 'versions', 'fixVersions')
                or metadata.key in ('components', 'versions', 'fixVersions')
            )
        ):
            return builder.build_multicheckboxes(mode, metadata, current_value)

        elif metadata.allowed_values:
            return builder.build_selection(mode, metadata, current_value)

        # Check if the current_value is an ADF document (dict with 'type': 'doc')
        # This handles fields like 'description' that contain ADF content
        elif (
            mode == FieldMode.UPDATE
            and isinstance(current_value, dict)
            and current_value.get('type') == 'doc'
        ):
            return builder.build_adf_textarea(mode, metadata, current_value)

    return builder.build_text(mode, metadata, current_value)


def build_dynamic_widgets(
    mode: FieldMode,
    fields_data: list[dict],
    current_values: dict[str, Any] | None = None,
    skip_fields: set[str] | None = None,
    enable_additional: bool = True,
    process_optional_fields: set[str] | None = None,
) -> list[Widget]:
    widgets: list[Widget] = []
    skip_fields = skip_fields or set()
    process_optional_fields = process_optional_fields or set()
    current_values = current_values or {}

    skip_fields_lower = {f.lower() for f in skip_fields}

    for field_data in fields_data:
        field_id, field_key, field_name, required = _field_data_summary(field_data)

        field_identifiers = {
            str(field_id).lower(),
            str(field_key).lower(),
            str(field_name).lower(),
        }
        if any(fid in skip_fields_lower for fid in field_identifiers if fid):
            continue

        has_current_value = any(
            identifier in current_values
            for identifier in (field_id, field_key, field_name)
            if identifier
        )

        if mode == FieldMode.CREATE and not required:
            if str(field_id).lower() in skip_fields_lower:
                continue

            if (
                not enable_additional
                and field_id not in process_optional_fields
                and not has_current_value
            ):
                continue

        metadata = FieldMetadata(field_data, fallback_id=field_id)

        current_value = None
        if mode == FieldMode.UPDATE:
            current_value = current_values.get(field_id)
        elif mode == FieldMode.CREATE:
            current_value = current_values.get(field_id)
            if current_value is None and field_key:
                current_value = current_values.get(field_key)
            if current_value is None and field_name:
                current_value = current_values.get(field_name)

        widget = map_field_to_widget(mode, metadata, current_value)

        if widget:
            widget.tooltip = build_field_tooltip(metadata)
            widgets.append(widget)
        else:
            logger.warning(f'Failed to build widget for field: {field_name} ({field_id})')

    return widgets
