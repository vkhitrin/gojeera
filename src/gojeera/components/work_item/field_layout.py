from contextlib import suppress
from enum import Enum
import json
import logging
from typing import TYPE_CHECKING, Any, cast

from textual.app import ComposeResult
from textual.containers import Container, Horizontal, Vertical, VerticalGroup, VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message
from textual.reactive import Reactive, reactive
from textual.widget import Widget
from textual.widgets import Button, Label

from gojeera.components.widgets_factory_utils import (
    DynamicFieldsWidgets,
    DynamicFieldWrapper,
    StaticFieldsWidgets,
    apply_field_control_classes,
    build_field_tooltip,
)
from gojeera.internal.jira.work_item_permissions import (
    WorkItemPermissionCache,
)
from gojeera.internal.models.work_items import JiraWorkItem
from gojeera.utils.data.fields import PendingChangesWidget
from gojeera.widgets.inputs.date_input import DateInput
from gojeera.widgets.inputs.numeric_input import NumericInput
from gojeera.widgets.inputs.read_only_input_field import ReadOnlyInputField
from gojeera.widgets.inputs.time_tracking import TimeTrackingWidget
from gojeera.widgets.navigation.extended_jumper import set_jump_mode
from gojeera.widgets.selection.multi_select import MultiSelect
from gojeera.widgets.selection.popup_menu import PopupMenu
from gojeera.widgets.selection.selection import SelectionWidget
from gojeera.widgets.selection.user_selection_input import UserSelectionInput
from gojeera.widgets.selection.work_item_status_selection_input import WorkItemStatusSelectionInput
from gojeera.widgets.work_item.work_item_fields_preview import WorkItemFieldsPreview
from gojeera.widgets.work_item.work_item_labels import WorkItemLabels

if TYPE_CHECKING:
    from gojeera.app import JiraApp

logger = logging.getLogger('gojeera')
DYNAMIC_FIELD_MOUNT_BATCH_SIZE = 6
SPRINT_OPTIONS_MEMORY_TTL_SECONDS = 300.0

FLAGGED_FIELD_VALUE = 'Impediment'
FLAGGED_GLYPH = '⚑'
UNFLAGGED_GLYPH = '⚐'
WATCHERS_GLYPH = '◉'


class WorkItemManualUpdateFieldKeys(Enum):
    """Fields excluded from dynamic updates because they're in the static form or updated separately."""

    LABELS = 'labels'
    COMMENT = 'comment'
    DESCRIPTION = 'description'
    DUE_DATE = 'duedate'
    WORK_ITEM_LINKS = 'issuelinks'
    ATTACHMENT = 'attachment'
    ASSIGNEE = 'assignee'
    CREATED = 'created'
    UPDATED = 'updated'
    STATUS = 'status'
    PARENT = 'parent'
    SUMMARY = 'summary'
    PRIORITY = 'priority'
    RESOLUTION = 'resolution'
    RESOLUTION_DATE = 'resolutiondate'
    TIME_TRACKING = 'timetracking'
    COMPONENTS = 'components'
    VERSIONS = 'versions'
    FIX_VERSIONS = 'fixVersions'
    STORY_POINTS = 'story points'


class WorkItemUnsupportedUpdateFieldKeys(Enum):
    """Fields the app does not currently support updating."""

    REPORTER = 'reporter'
    PROJECT = 'project'
    WORK_ITEM_TYPE = 'issuetype'
    ENVIRONMENT = 'environment'


class WorkItemUpdated(Message):
    """Message posted when a work item has been successfully updated."""

    def __init__(self, work_item: JiraWorkItem) -> None:
        super().__init__()
        self.work_item = work_item


class FieldRowSlot(VerticalGroup):
    """Row wrapper that applies spacing above visible rows."""

    def __init__(self, *, include_top_spacer: bool = False, **kwargs: Any) -> None:
        classes = kwargs.pop('classes', '')
        combined_classes = 'field-row-slot'
        if classes:
            combined_classes = f'{combined_classes} {classes}'
        super().__init__(classes=combined_classes, **kwargs)
        self.include_top_spacer: bool | None = None
        self.set_spacer_visible(include_top_spacer)

    def set_spacer_visible(self, visible: bool) -> None:
        if self.include_top_spacer == visible:
            return
        self.include_top_spacer = visible
        self.set_styles(f'margin: {1 if visible else 0} 0 0 0;')


class DateMetadata(VerticalGroup):
    """Container for date/metadata field widgets."""

    DEFAULT_CSS = """
    DateMetadata {
        layout: vertical;
        margin: 0 1 0 0;
        padding: 0;
        height: auto;
    }

    DateMetadata > * {
        height: auto;
        width: 100%;
    }

    DateMetadata > .field-row-slot > Horizontal {
        width: 100%;
        height: auto;
        align: center middle;
    }
    """


def format_custom_field_value(field_value: Any) -> str:
    if field_value is None:
        return ''

    # Skip fields with error messages
    if isinstance(field_value, dict) and 'errorMessage' in field_value:
        return ''

    # Handle string values
    if isinstance(field_value, str):
        return field_value

    # Handle numeric values
    if isinstance(field_value, (int, float)):
        return str(field_value)

    # Handle list/array values
    if isinstance(field_value, list):
        if not field_value:
            return ''

        # Try to extract 'value' or 'name' fields from objects in the list
        if isinstance(field_value[0], dict):
            if 'value' in field_value[0]:
                return ', '.join(item.get('value', '') for item in field_value if item.get('value'))
            elif 'name' in field_value[0]:
                return ', '.join(item.get('name', '') for item in field_value if item.get('name'))
            elif 'displayName' in field_value[0]:
                return ', '.join(
                    item.get('displayName', '') for item in field_value if item.get('displayName')
                )

        # Otherwise, join string representations
        return ', '.join(str(item) for item in field_value)

    # Handle dict/object values
    if isinstance(field_value, dict):
        # Common patterns in Jira custom fields
        if 'value' in field_value:
            return str(field_value['value'])
        elif 'name' in field_value:
            return str(field_value['name'])
        elif 'displayName' in field_value:
            return str(field_value['displayName'])

        # For service desk request type
        if 'requestType' in field_value:
            req_type = field_value['requestType']
            if isinstance(req_type, dict) and 'name' in req_type:
                return f'Request Type: {req_type["name"]}'

        # Try to create a readable representation
        try:
            # Skip very large or complex objects
            json_str = json.dumps(field_value)
            if len(json_str) < 200:
                return json_str
        except (TypeError, ValueError):
            pass

        return '[Complex Object]'

    # Fallback to string conversion
    return str(field_value)


class ReadOnlyDynamicFieldRow(Horizontal, can_focus=False):
    """Compact readonly dynamic field row with inline label/value widgets."""

    DEFAULT_CSS = """
    ReadOnlyDynamicFieldRow {
        width: 100%;
        height: auto;
        align: center middle;
    }

    ReadOnlyDynamicFieldRow > Label {
        width: 16;
        min-width: 16;
        padding-right: 1;
        color: $text;
    }

    ReadOnlyDynamicFieldRow > .readonly-dynamic-field-value {
        width: 1fr;
        min-width: 0;
    }
    """

    def __init__(
        self,
        *,
        field_label: str,
        display_value: str,
        field_tooltip: str | None,
        **kwargs: Any,
    ) -> None:
        classes = kwargs.pop('classes', '')
        combined_classes = 'dynamic-field-container'
        if classes:
            combined_classes = f'{combined_classes} {classes}'
        super().__init__(classes=combined_classes, **kwargs)
        self._field_label_text = field_label
        self._display_value = display_value
        self._field_tooltip = field_tooltip
        self.can_focus = False
        self.tooltip = field_tooltip

    def compose(self) -> ComposeResult:
        label = FieldLayout._field_label(self._field_label_text)
        label.tooltip = self._field_tooltip
        value = ReadOnlyInputField(
            value=self._display_value,
            classes='field_control,readonly-dynamic-field-value',
        )
        value.tooltip = self._field_tooltip
        yield label
        yield value

    @property
    def label_widget(self) -> Label:
        return self.query_one(Label)

    @property
    def value_widget(self) -> ReadOnlyInputField:
        return self.query_one(
            '.readonly-dynamic-field-value',
            expect_type=ReadOnlyInputField,
        )

    def update_content(self, display_value: str, field_tooltip: str | None) -> None:
        if self.tooltip != field_tooltip:
            self.tooltip = field_tooltip

        label = self.label_widget
        if label.tooltip != field_tooltip:
            label.tooltip = field_tooltip

        value_widget = self.value_widget
        if value_widget.tooltip != field_tooltip:
            value_widget.tooltip = field_tooltip
        if self._display_value != display_value:
            self._display_value = display_value
            value_widget.value = display_value


class FieldLayout(Container, can_focus=False):
    """Details panel container for work item fields."""

    DEFERRED_FIELDS_START_DELAY_S = 0.08
    FIELD_METADATA_IDLE_DELAY_S = 1.0

    DEFAULT_CSS = """
    WorkItemFields {
        padding: 0;
        margin: 0;
        height: 100%;
        layout: vertical;
    }

    #work-item-fields-stack {
        width: 100%;
        height: 1fr;
    }

    #work-item-fields-form {
        overflow-y: scroll;
        scrollbar-gutter: stable;
        scrollbar-size-vertical: 1;
        height: 1fr;
        padding: 0 0 0 1;
        margin-bottom: 0;
        layout: vertical;
        padding-bottom: 0;
    }

    #work-item-fields-stack > #work-item-fields-form {
        width: 100%;
        height: 1fr;
    }

    #dynamic-fields-section {
        width: 100%;
        height: auto;
        margin: 0;
        padding: 0;
    }

    #dynamic-fields-section > DynamicFieldsWidgets {
        width: 100%;
        height: auto;
    }

    #work-item-fields-actions {
        width: 100%;
        height: auto;
        margin: 0 1 1 0;
        padding: 0;
        align: left middle;
    }

    #work-item-fields-actions-spacer {
        width: 1;
        height: 1;
    }

    #work-item-fields-stack > #work-item-fields-preview {
        position: absolute;
        layer: overlay;
        width: 100%;
        height: 100%;
    }

    /* Vertical layout for narrow screens */
    #work-item-fields-form.narrow > StaticFieldsWidgets > .field-row-slot > Horizontal,
    #work-item-fields-form.narrow DynamicFieldsWidgets > .field-row-slot > Horizontal,
    #work-item-fields-form.narrow DynamicFieldsWidgets > DynamicFieldWrapper,
    #work-item-fields-form.narrow DynamicFieldsWidgets > .dynamic-field-container,
    #work-item-fields-form.narrow > DateMetadata > .field-row-slot > Horizontal {
        layout: vertical;
    }

    #work-item-fields-form.narrow > StaticFieldsWidgets > .field-row-slot > Horizontal > Label,
    #work-item-fields-form.narrow DynamicFieldsWidgets > .field-row-slot > Horizontal > Label,
    #work-item-fields-form.narrow DynamicFieldsWidgets > DynamicFieldWrapper > Label,
    #work-item-fields-form.narrow DynamicFieldsWidgets > .dynamic-field-container > Label,
    #work-item-fields-form.narrow > DateMetadata > .field-row-slot > Horizontal > Label {
        width: 100%;
        padding-bottom: 0;
        padding-right: 0;
    }

    #work-item-fields-form.narrow > StaticFieldsWidgets > .field-row-slot > Horizontal > *,
    #work-item-fields-form.narrow DynamicFieldsWidgets > .field-row-slot > Horizontal > *,
    #work-item-fields-form.narrow DynamicFieldsWidgets > DynamicFieldWrapper > *,
    #work-item-fields-form.narrow DynamicFieldsWidgets > .dynamic-field-container > *,
    #work-item-fields-form.narrow > DateMetadata > .field-row-slot > Horizontal > * {
        width: 100%;
    }

    #work-item-fields-form.narrow > StaticFieldsWidgets > .field-row-slot > Horizontal > .field_control,
    #work-item-fields-form.narrow DynamicFieldsWidgets > .field-row-slot > Horizontal > .field_control,
    #work-item-fields-form.narrow DynamicFieldsWidgets > DynamicFieldWrapper > .field_control,
    #work-item-fields-form.narrow DynamicFieldsWidgets > .dynamic-field-container > .field_control,
    #work-item-fields-form.narrow > DateMetadata > .field-row-slot > Horizontal > .field_control {
        width: 100%;
        min-width: 0;
        margin-right: 0;
    }

    .dynamic-field-container {
        width: 100%;
        height: auto;
        align: center middle;
    }
    """

    work_item: Reactive[JiraWorkItem | None] = reactive(None, always_update=True)
    clear_form: Reactive[bool] = reactive(False, always_update=True)
    is_loading: Reactive[bool] = reactive(False)
    has_pending_changes: Reactive[bool] = reactive(False)
    _loading_form: bool = False

    def __init__(self):
        super().__init__(id='work-item-fields-container')
        self.available_users: list[tuple[str, str]] | None = None
        self.can_focus = False
        self._current_loading_worker = None
        self._save_in_progress = False
        self._show_time_tracking_after_load = False
        self._field_names_by_id: dict[str, str] = {}
        self._field_descriptions_by_id: dict[str, str] = {}
        self._field_descriptions_loading = False
        self._field_metadata_timer = None
        self._dynamic_fields_signature: str | None = None
        self._dynamic_field_wrappers_cache: list[DynamicFieldWrapper] | None = None
        self._static_field_labels_cache: dict[str, Label] | None = None
        self._pending_changes_update_scheduled = False
        self._pending_changes_tracking_suspensions = 0
        self._pending_change_sources: set[Widget] = set()
        self._pending_change_full_scan_requested = True
        self._dirty_pending_change_targets: set[Widget] = set()
        self._pending_change_target_labels: dict[Widget, Label | None] | None = None
        self._sprint_options_by_project: dict[
            str,
            tuple[float, list[tuple[str, str]]],
        ] = {}
        self._sprint_fetch_in_flight_projects: set[str] = set()
        self._assignee_refresh_worker = None
        self._status_refresh_worker = None
        self._dynamic_loading_worker = None
        self._user_picker_population_worker = None
        self._deferred_adf_mount_worker = None
        self._permission_cache = WorkItemPermissionCache(
            app_getter=lambda: cast('JiraApp', self.app),
        )
        self._flagged_state: bool | None = None
        self._pending_flag_saves: set[str] = set()
        self._pending_work_item_key_for_deferred_load: str | None = None
        self._deferred_fields_start_timer = None
        self._last_pending_changes_footer_state: tuple[bool, bool] | None = None
        self._field_spacing_refresh_scheduled = False
        self._work_item_status_selector: WorkItemStatusSelectionInput | None = None

    @property
    def help_anchor(self) -> str:
        return '#updating-work-items'

    @property
    def _form_available(self) -> bool:
        # Textual can remove child controls before cancelling their parent's workers.
        return self.is_running and self.is_attached and self.app.is_running

    @property
    def content_container(self) -> VerticalScroll:
        return self.query_one('#work-item-fields-form', expect_type=VerticalScroll)

    @property
    def fields_stack(self) -> Container:
        return self.query_one('#work-item-fields-stack', expect_type=Container)

    @property
    def work_item_status_selector(self) -> WorkItemStatusSelectionInput:
        if self._work_item_status_selector is not None:
            return self._work_item_status_selector
        # Jira work items always include a current status, so the selector is mounted during load.
        return self.query_one(WorkItemStatusSelectionInput)

    @property
    def maybe_work_item_status_selector(self) -> WorkItemStatusSelectionInput | None:
        return self._work_item_status_selector

    @property
    def assignee_selector(self) -> UserSelectionInput:
        return self.query_one(UserSelectionInput)

    @property
    def priority_selector(self) -> SelectionWidget:
        return self.query_one('#priority', SelectionWidget)

    @property
    def reporter_field(self) -> ReadOnlyInputField:
        return self.query_one('#reporter', ReadOnlyInputField)

    @property
    def work_item_resolution_field(self) -> ReadOnlyInputField:
        return self.query_one('#resolution', ReadOnlyInputField)

    @property
    def work_item_created_date_field(self) -> ReadOnlyInputField:
        return self.query_one('#created', ReadOnlyInputField)

    @property
    def work_item_last_update_date_field(self) -> ReadOnlyInputField:
        return self.query_one('#updated', ReadOnlyInputField)

    @property
    def work_item_due_date_field(self) -> DateInput:
        return self.query_one('#due-date', DateInput)

    @property
    def work_item_labels_widget(self) -> WorkItemLabels:
        return self.query_one(WorkItemLabels)

    @property
    def labels_field_container(self) -> FieldRowSlot:
        return self.query_one('#labels-field-container', expect_type=FieldRowSlot)

    @property
    def status_field_container(self) -> FieldRowSlot:
        return self.query_one('#status-field-container', expect_type=FieldRowSlot)

    @property
    def priority_field_container(self) -> FieldRowSlot:
        return self.query_one('#priority-field-container', expect_type=FieldRowSlot)

    @property
    def assignee_field_container(self) -> FieldRowSlot:
        return self.query_one('#assignee-field-container', expect_type=FieldRowSlot)

    @property
    def reporter_field_container(self) -> FieldRowSlot:
        return self.query_one('#reporter-field-container', expect_type=FieldRowSlot)

    @property
    def work_item_components_widget(self) -> MultiSelect:
        return self.query_one('#components', MultiSelect)

    @property
    def components_field_container(self) -> FieldRowSlot:
        return self.query_one('#components-field-container', expect_type=FieldRowSlot)

    @property
    def work_item_affects_version_widget(self) -> MultiSelect:
        return self.query_one('#versions', MultiSelect)

    @property
    def affects_version_field_container(self) -> FieldRowSlot:
        return self.query_one('#affects-version-field-container', expect_type=FieldRowSlot)

    @property
    def work_item_fix_version_widget(self) -> MultiSelect:
        return self.query_one('#fixVersions', MultiSelect)

    @property
    def fix_version_field_container(self) -> FieldRowSlot:
        return self.query_one('#fix-version-field-container', expect_type=FieldRowSlot)

    @property
    def work_item_story_points_widget(self) -> NumericInput:
        return self.query_one('#story-points', NumericInput)

    @property
    def story_points_field_container(self) -> FieldRowSlot:
        return self.query_one('#story-points-field-container', expect_type=FieldRowSlot)

    @property
    def sprint_picker_widget(self) -> MultiSelect:
        return self.query_one('#sprint', MultiSelect)

    @property
    def sprint_field_container(self) -> FieldRowSlot:
        return self.query_one('#sprint-field-container', expect_type=FieldRowSlot)

    @property
    def work_item_resolution_date_field(self) -> ReadOnlyInputField:
        return self.query_one('#resolution-date', ReadOnlyInputField)

    @property
    def pending_changes_indicator(self) -> PendingChangesWidget:
        return self.query_one(
            '#work-item-fields-pending-changes-indicator',
            expect_type=PendingChangesWidget,
        )

    @property
    def pending_changes_button(self) -> Button:
        return self.query_one(
            '#work-item-fields-pending-changes-button',
            expect_type=Button,
        )

    @property
    def discard_changes_button(self) -> Button:
        return self.query_one(
            '#work-item-fields-discard-changes-button',
            expect_type=Button,
        )

    @property
    def pending_changes_container(self) -> Horizontal:
        return self.query_one('#work-item-fields-pending-changes-container', expect_type=Horizontal)

    @property
    def watchers_button(self) -> Button:
        return self.query_one('#work-item-fields-watchers-button', expect_type=Button)

    @property
    def flag_button(self) -> Button:
        return self.query_one('#work-item-fields-flag-button', expect_type=Button)

    @property
    def watchers_menu(self) -> PopupMenu:
        return self.query_one('#work-item-fields-watchers-menu', expect_type=PopupMenu)

    @property
    def resolution_field_container(self) -> FieldRowSlot:
        return self.query_one('#resolution-field-container', expect_type=FieldRowSlot)

    @property
    def resolution_date_container(self) -> FieldRowSlot:
        return self.query_one('#resolution-date-container', expect_type=FieldRowSlot)

    @property
    def due_date_container(self) -> FieldRowSlot:
        return self.query_one('#due-date-container', expect_type=FieldRowSlot)

    @property
    def updated_container(self) -> FieldRowSlot:
        return self.query_one('#updated-container', expect_type=FieldRowSlot)

    @property
    def created_container(self) -> FieldRowSlot:
        return self.query_one('#created-container', expect_type=FieldRowSlot)

    @property
    def time_tracking_container(self) -> Vertical:
        return self.query_one('#time-tracking-container', expect_type=Vertical)

    @property
    def date_metadata_widgets_container(self) -> DateMetadata:
        return self.query_one(DateMetadata)

    @property
    def dynamic_fields_widgets_container(self) -> DynamicFieldsWidgets:
        return self.query_one(DynamicFieldsWidgets)

    @property
    def dynamic_fields_section_container(self) -> Container:
        return self.query_one('#dynamic-fields-section', expect_type=Container)

    @property
    def static_fields_widgets_container(self) -> StaticFieldsWidgets:
        return self.query_one(StaticFieldsWidgets)

    @property
    def time_tracking_widget(self) -> TimeTrackingWidget:
        return self.time_tracking_container.query_one(TimeTrackingWidget)

    @property
    def preview_widget(self) -> WorkItemFieldsPreview:
        return self.query_one(WorkItemFieldsPreview)

    @staticmethod
    def _field_label(text: str) -> Label:
        normalized_text = ' '.join(text.split())
        return Label(normalized_text, classes='field_label')

    @staticmethod
    def _apply_field_control_classes(widget: Widget) -> None:
        apply_field_control_classes(widget)
        if isinstance(widget, UserSelectionInput):
            if not widget.has_class('field-control-select'):
                widget.add_class('field-control-select')

    @staticmethod
    def _field_control(widget: Widget) -> Widget:
        FieldLayout._apply_field_control_classes(widget)
        return widget

    def _set_status_selector_options(
        self,
        *,
        status_name: str,
        status_id: str,
        transitions: list[tuple[str, str, str]] | None = None,
    ) -> WorkItemStatusSelectionInput:
        selector = self._work_item_status_selector
        if selector is not None:
            selector.set_status_options(status_id, status_name, transitions)
            return selector

        selector = WorkItemStatusSelectionInput(status_id, status_name, transitions)
        self._work_item_status_selector = selector
        self._pending_change_target_labels = None
        self._pending_change_full_scan_requested = True
        self.query_one('#status-field-row', expect_type=Horizontal).mount(
            self._field_control(selector)
        )
        return selector

    @staticmethod
    def _set_top_margin(widget: Widget, visible: bool) -> None:
        current_value = getattr(widget, '_gojeera_top_margin_visible', None)
        if current_value == visible:
            return
        cast(Any, widget)._gojeera_top_margin_visible = visible
        widget.set_styles(f'margin: {1 if visible else 0} 0 0 0;')

    @staticmethod
    def _apply_field_tooltip(
        container: FieldRowSlot,
        widget: Widget,
        field_metadata: dict[str, Any] | None,
    ) -> None:
        tooltip = build_field_tooltip(field_metadata or {})
        container.tooltip = tooltip
        label = container.query_one(Label)
        label.tooltip = tooltip
        widget.tooltip = tooltip

    @staticmethod
    def _field_metadata_with_id(
        field_id: str,
        field_metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        metadata = dict(field_metadata or {})
        metadata.setdefault('fieldId', field_id)
        return metadata

    def _get_field_tooltip_metadata(
        self,
        field_id: str,
        field_metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        metadata = self._field_metadata_with_id(field_id, field_metadata)
        if not metadata.get('description') and field_id:
            description = self._field_descriptions_by_id.get(field_id)
            if description:
                metadata['description'] = description
        return metadata

    async def _ensure_field_metadata_loaded(self) -> None:
        if self._field_names_by_id or self._field_descriptions_by_id:
            return

        self._field_descriptions_loading = True
        application = cast('JiraApp', self.app)
        try:
            response = await application.api.get_fields()
            if not response.success or not response.result:
                return

            self._field_names_by_id = {
                field.id: field.name for field in response.result if field.id and field.name
            }
            self._field_descriptions_by_id = {
                field.id: field.description
                for field in response.result
                if field.id and field.description
            }
            # The worker may complete after children have been removed during shutdown.
            preview = self.query_one_optional(WorkItemFieldsPreview)
            if preview is not None and preview.is_mounted:
                preview.call_after_refresh(
                    preview.set_field_names,
                    dict(self._field_names_by_id),
                )
        finally:
            self._field_descriptions_loading = False

    def _update_static_field_tooltips(self, work_item: JiraWorkItem) -> None:
        fields = work_item.edit_meta.get('fields', {}) if work_item.edit_meta else {}

        status_field_bindings = (
            [
                (
                    self.status_field_container,
                    status_selector,
                    self._get_field_tooltip_metadata('status', fields.get('status')),
                )
            ]
            if (status_selector := self.maybe_work_item_status_selector) is not None
            else []
        )
        field_bindings: list[tuple[FieldRowSlot, Widget, dict[str, Any] | None]] = [
            *status_field_bindings,
            (
                self.priority_field_container,
                self.priority_selector,
                self._get_field_tooltip_metadata(
                    self.priority_selector.jira_field_key,
                    fields.get(self.priority_selector.jira_field_key),
                ),
            ),
            (
                self.assignee_field_container,
                self.assignee_selector,
                self._get_field_tooltip_metadata(
                    self.assignee_selector.jira_field_key,
                    fields.get(self.assignee_selector.jira_field_key),
                ),
            ),
            (
                self.labels_field_container,
                self.work_item_labels_widget,
                self._get_field_tooltip_metadata(
                    self.work_item_labels_widget.jira_field_key,
                    fields.get(self.work_item_labels_widget.jira_field_key),
                ),
            ),
            (
                self.components_field_container,
                self.work_item_components_widget,
                self._get_field_tooltip_metadata(
                    self.work_item_components_widget.jira_field_key,
                    fields.get(self.work_item_components_widget.jira_field_key),
                ),
            ),
            (
                self.affects_version_field_container,
                self.work_item_affects_version_widget,
                self._get_field_tooltip_metadata(
                    self.work_item_affects_version_widget.jira_field_key,
                    fields.get(self.work_item_affects_version_widget.jira_field_key),
                ),
            ),
            (
                self.fix_version_field_container,
                self.work_item_fix_version_widget,
                self._get_field_tooltip_metadata(
                    self.work_item_fix_version_widget.jira_field_key,
                    fields.get(self.work_item_fix_version_widget.jira_field_key),
                ),
            ),
            (
                self.story_points_field_container,
                self.work_item_story_points_widget,
                self._get_field_tooltip_metadata(
                    self.work_item_story_points_widget.jira_field_key,
                    fields.get(self.work_item_story_points_widget.jira_field_key),
                ),
            ),
            (
                self.sprint_field_container,
                self.sprint_picker_widget,
                self._get_field_tooltip_metadata(
                    self.sprint_picker_widget.jira_field_key,
                    fields.get(self.sprint_picker_widget.jira_field_key),
                ),
            ),
            (
                self.due_date_container,
                self.work_item_due_date_field,
                self._get_field_tooltip_metadata(
                    self.work_item_due_date_field.jira_field_key,
                    fields.get(self.work_item_due_date_field.jira_field_key),
                ),
            ),
        ]

        for container, widget, field_metadata in field_bindings:
            self._apply_field_tooltip(container, widget, field_metadata)

    def _setup_jump_mode(self) -> None:
        content = self.content_container

        for widget in content.walk_children(Widget):
            if hasattr(widget, 'jump_mode'):
                set_jump_mode(widget, None)

        for button in (self.pending_changes_button, self.discard_changes_button):
            if hasattr(button, 'jump_mode'):
                set_jump_mode(button, None)

        for widget in content.query('.field_control'):
            if not widget.can_focus:
                continue
            if widget.disabled:
                continue
            if getattr(widget, 'read_only', False):
                continue
            set_jump_mode(widget, 'focus')

        for button in (self.pending_changes_button, self.discard_changes_button):
            if button.can_focus and not button.disabled:
                set_jump_mode(button, 'click')

        for button in (self.watchers_button, self.flag_button):
            if button.can_focus and not button.disabled:
                set_jump_mode(button, 'click')

    def _update_layout_mode(self) -> None:
        try:
            screen_width = (
                self.app.console.width if hasattr(self.app, 'console') else self.app.size.width
            )
        except Exception:
            screen_width = self.size.width

        NARROW_SCREEN_THRESHOLD = 150

        with suppress(NoMatches):
            form = self.content_container
            if screen_width < NARROW_SCREEN_THRESHOLD:
                form.add_class('narrow')
            else:
                form.remove_class('narrow')

    def on_resize(self) -> None:
        if self.work_item is not None:
            self._update_layout_mode()

    def _schedule_field_spacing_refresh(self) -> None:
        if not self.is_mounted or self._loading_form:
            return
        if self._field_spacing_refresh_scheduled:
            return
        self._field_spacing_refresh_scheduled = True
        self.call_after_refresh(self._run_scheduled_field_spacing_refresh)

    def _run_scheduled_field_spacing_refresh(self) -> None:
        self._field_spacing_refresh_scheduled = False
        self._refresh_field_spacing()

    def _set_dynamic_fields_section_visibility(self, visible: bool) -> None:
        if self.dynamic_fields_section_container.display != visible:
            self.dynamic_fields_section_container.display = visible

    def _dynamic_fields_have_visible_rows(self) -> bool:
        return bool(
            self.dynamic_fields_widgets_container.display
            and any(
                getattr(child, 'display', True)
                for child in self.dynamic_fields_widgets_container.children
            )
        )

    def _sync_dynamic_fields_section_visibility(self) -> None:
        self._set_dynamic_fields_section_visibility(self._dynamic_fields_have_visible_rows())

    def _apply_static_schema_visibility(
        self,
        edit_meta_fields: dict[str, Any],
        work_item: JiraWorkItem | None = None,
    ) -> None:
        has_status_data = bool(work_item and work_item.status and work_item.status.id)
        has_reporter_data = bool(work_item and work_item.reporter)

        with self.app.batch_update():
            self.status_field_container.display = 'status' in edit_meta_fields or has_status_data
            self.priority_field_container.display = 'priority' in edit_meta_fields
            self.assignee_field_container.display = 'assignee' in edit_meta_fields
            self.reporter_field_container.display = (
                'reporter' in edit_meta_fields or has_reporter_data
            )
            self.due_date_container.display = 'duedate' in edit_meta_fields
            self.labels_field_container.display = False
            self.components_field_container.display = False
            self.affects_version_field_container.display = False
            self.fix_version_field_container.display = False
            self.story_points_field_container.display = False
            self.sprint_field_container.display = False

    def _refresh_field_spacing(self) -> None:
        previous_visible_row_exists = False
        ordered_items: list[Widget] = []
        if self.time_tracking_container.display:
            ordered_items.append(self.time_tracking_container)

        ordered_items.extend(
            slot
            for slot in [
                self.status_field_container,
                self.resolution_field_container,
                self.priority_field_container,
                self.assignee_field_container,
                self.reporter_field_container,
                self.labels_field_container,
                self.components_field_container,
                self.affects_version_field_container,
                self.fix_version_field_container,
                self.story_points_field_container,
                self.sprint_field_container,
            ]
            if slot.display
        )

        ordered_items.extend(
            slot
            for slot in [
                self.due_date_container,
                self.updated_container,
                self.created_container,
                self.resolution_date_container,
            ]
            if slot.display
        )

        self._set_top_margin(self.time_tracking_container, False)

        for child in self.dynamic_fields_widgets_container.children:
            if isinstance(child, FieldRowSlot):
                child.set_spacer_visible(False)

        for item in ordered_items:
            if isinstance(item, FieldRowSlot):
                item.set_spacer_visible(previous_visible_row_exists)
            else:
                self._set_top_margin(item, previous_visible_row_exists)
            previous_visible_row_exists = True
