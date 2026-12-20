from contextlib import suppress
import json
from typing import TYPE_CHECKING, Any, cast

from textual import events, on
from textual.app import ComposeResult
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widget import Widget
from textual.widgets import Button, Input, Label, Select, TextArea
from textual_tags import Tag, TagAutoComplete

from gojeera.components.widgets_factory_utils import (
    DynamicFieldsWidgets,
    DynamicFieldWrapper,
    StaticFieldsWidgets,
    build_field_tooltip,
)
from gojeera.internal.jira.controller import APIController, APIControllerResponse
from gojeera.internal.jira.work_item_permissions import (
    VIEW_WATCHERS_PERMISSIONS,
)
from gojeera.internal.models.jira import (
    JiraUser,
    WorkItemPriority,
    WorkItemWatchers,
)
from gojeera.internal.models.updates import (
    work_item_assignee_has_changed,
    work_item_priority_has_changed,
)
from gojeera.internal.models.work_items import JiraWorkItem
from gojeera.internal.store.config import CONFIGURATION
from gojeera.utils.data.fields import FieldMode, PendingChangesWidget
from gojeera.utils.data.mappings import get_nested
from gojeera.widgets.button_with_metadata import ButtonWithMetadata
from gojeera.widgets.inputs.date_input import DateInput
from gojeera.widgets.inputs.date_time_input import DateTimeInput
from gojeera.widgets.inputs.numeric_input import NumericInput
from gojeera.widgets.inputs.read_only_input_field import ReadOnlyInputField
from gojeera.widgets.inputs.text_input import TextInput
from gojeera.widgets.inputs.time_tracking import TimeTrackingValues, TimeTrackingWidget
from gojeera.widgets.inputs.url import URL
from gojeera.widgets.selection.async_selection import AsyncSelectionWidget
from gojeera.widgets.selection.multi_select import MultiSelect
from gojeera.widgets.selection.popup_menu import PopupMenu, PopupMenuItem
from gojeera.widgets.selection.selection import SelectionWidget
from gojeera.widgets.selection.user_picker import UserPicker
from gojeera.widgets.selection.user_selection_input import UNASSIGNED_VALUE, UserSelectionInput
from gojeera.widgets.selection.work_item_status_selection_input import WorkItemStatusSelectionInput
from gojeera.widgets.work_item.work_item_fields_preview import WorkItemFieldsPreview
from gojeera.widgets.work_item.work_item_labels import WorkItemLabels

if TYPE_CHECKING:
    from gojeera.app import JiraApp

from gojeera.components.work_item.field_layout import (
    FLAGGED_FIELD_VALUE,
    FLAGGED_GLYPH,
    UNFLAGGED_GLYPH,
    WATCHERS_GLYPH,
    DateMetadata,
    FieldLayout,
    FieldRowSlot,
    ReadOnlyDynamicFieldRow,
    WorkItemUpdated,
    logger,
)


class FieldEditing(FieldLayout):
    """Compose field widgets and track edits, flags and watcher changes."""

    def _start_field_descriptions_loading(self) -> None:
        if (
            (self._field_names_by_id or self._field_descriptions_by_id)
            or self._field_descriptions_loading
            or self._field_metadata_timer is not None
        ):
            return
        work_item_key = self.work_item.key if self.work_item else None
        if not work_item_key:
            return
        self._field_metadata_timer = self.set_timer(
            self.FIELD_METADATA_IDLE_DELAY_S,
            lambda: self._begin_field_descriptions_loading(work_item_key),
        )

    def _begin_field_descriptions_loading(self, work_item_key: str) -> None:
        self._field_metadata_timer = None
        if not self.work_item or self.work_item.key != work_item_key:
            return
        if self._field_names_by_id or self._field_descriptions_by_id:
            return
        self._field_descriptions_loading = True
        self.run_worker(self._load_field_descriptions_in_background(), exclusive=False)

    def on_mouse_move(self, _: events.MouseMove) -> None:
        if self._field_metadata_timer is None or not self.work_item:
            return
        self._field_metadata_timer.stop()
        self._field_metadata_timer = None
        self._begin_field_descriptions_loading(self.work_item.key)

    async def _load_field_descriptions_in_background(self) -> None:
        await self._ensure_field_metadata_loaded()
        if not self.is_mounted or not self.work_item:
            return

        def apply_tooltip_refresh() -> None:
            if not self.is_attached or not self.work_item:
                return
            self._update_static_field_tooltips(self.work_item)
            self._update_dynamic_field_tooltips(self.work_item)

        self.call_after_refresh(apply_tooltip_refresh)

    def _update_dynamic_field_tooltips(self, work_item: JiraWorkItem) -> None:
        fields = work_item.edit_meta.get('fields', {}) if work_item.edit_meta else {}

        for wrapper in self._iter_dynamic_field_wrappers():
            widget = wrapper.widget
            field_id = wrapper.jira_field_key
            if widget is None or not field_id:
                continue

            tooltip = build_field_tooltip(
                self._get_field_tooltip_metadata(field_id, fields.get(field_id))
            )
            wrapper.tooltip = tooltip
            with suppress(NoMatches):
                wrapper.query_one(Label).tooltip = tooltip
            widget.tooltip = tooltip

    def compose(self) -> ComposeResult:
        with Container(id='work-item-fields-stack') as fields_stack:
            fields_stack.display = False
            yield WorkItemFieldsPreview()
            with VerticalScroll(id='work-item-fields-form') as fields_form:
                fields_form.can_focus = False
                with Horizontal(id='work-item-fields-actions'):
                    yield Button(
                        UNFLAGGED_GLYPH,
                        id='work-item-fields-flag-button',
                        classes='action-button-chrome icon-action-button',
                        compact=True,
                    )
                    yield Label('', id='work-item-fields-actions-spacer')
                    yield ButtonWithMetadata(
                        icon=WATCHERS_GLYPH,
                        metadata=self._watchers_metadata(self.work_item),
                        id='work-item-fields-watchers-button',
                    )
                    watchers_menu = PopupMenu(
                        id='work-item-fields-watchers-menu',
                        anchor=lambda: self.watchers_button,
                    )
                    yield watchers_menu
                with Vertical(id='time-tracking-container') as time_tracking_container:
                    time_tracking_container.display = False
                    yield TimeTrackingWidget()

                with StaticFieldsWidgets():
                    with FieldRowSlot(id='status-field-container') as status_container:
                        status_container.display = False
                        with Horizontal(id='status-field-row'):
                            yield self._field_label('Status')
                    with FieldRowSlot(
                        id='resolution-field-container', include_top_spacer=True
                    ) as resolution_container:
                        resolution_container.display = False
                        with Horizontal(id='resolution-field-row'):
                            yield self._field_label('Resolution')
                            yield self._field_control(ReadOnlyInputField(id='resolution'))
                    with FieldRowSlot(
                        id='priority-field-container', include_top_spacer=True
                    ) as priority_container:
                        priority_container.display = False
                        with Horizontal(id='priority-field-row'):
                            yield self._field_label('Priority')
                            yield self._field_control(
                                SelectionWidget(
                                    mode=FieldMode.UPDATE,
                                    field_id='priority',
                                    options=[('', '')],
                                    allow_blank=False,
                                )
                            )
                    with FieldRowSlot(
                        id='assignee-field-container', include_top_spacer=True
                    ) as assignee_container:
                        assignee_container.display = False
                        with Horizontal(id='assignee-field-row'):
                            yield self._field_label('Assignee')
                            yield self._field_control(UserSelectionInput(users=[]))
                    with FieldRowSlot(
                        id='reporter-field-container', include_top_spacer=True
                    ) as reporter_container:
                        reporter_container.display = False
                        with Horizontal(id='reporter-field-row'):
                            yield self._field_label('Reporter')
                            yield self._field_control(ReadOnlyInputField(id='reporter'))
                    with FieldRowSlot(
                        id='labels-field-container', include_top_spacer=True
                    ) as labels_container:
                        labels_container.display = False
                        with Horizontal(id='labels-field-row'):
                            yield self._field_label('Labels')
                            yield self._field_control(
                                WorkItemLabels(
                                    mode=FieldMode.UPDATE,
                                    field_id='labels',
                                    title='Labels',
                                )
                            )
                    with FieldRowSlot(
                        id='components-field-container', include_top_spacer=True
                    ) as components_container:
                        components_container.display = False
                        with Horizontal(id='components-field-row'):
                            yield self._field_label('Components')
                            yield self._field_control(
                                MultiSelect(
                                    mode=FieldMode.UPDATE,
                                    field_id='components',
                                    options=[],
                                    title='Components',
                                    required=False,
                                )
                            )
                    with FieldRowSlot(
                        id='affects-version-field-container', include_top_spacer=True
                    ) as affects_version_container:
                        affects_version_container.display = False
                        with Horizontal(id='affects-version-field-row'):
                            yield self._field_label('Affects Versions')
                            yield self._field_control(
                                MultiSelect(
                                    mode=FieldMode.UPDATE,
                                    field_id='versions',
                                    options=[],
                                    title='Affects Versions',
                                    required=False,
                                )
                            )
                    with FieldRowSlot(
                        id='fix-version-field-container', include_top_spacer=True
                    ) as fix_version_container:
                        fix_version_container.display = False
                        with Horizontal(id='fix-version-field-row'):
                            yield self._field_label('Fix Versions')
                            yield self._field_control(
                                MultiSelect(
                                    mode=FieldMode.UPDATE,
                                    field_id='fixVersions',
                                    options=[],
                                    title='Fix Versions',
                                    required=False,
                                )
                            )
                    with FieldRowSlot(
                        id='story-points-field-container', include_top_spacer=True
                    ) as story_points_container:
                        story_points_container.display = False
                        with Horizontal(id='story-points-field-row'):
                            yield self._field_label('Story Points')
                            yield self._field_control(
                                NumericInput(
                                    mode=FieldMode.UPDATE,
                                    field_id='story-points',
                                    title='Story Points',
                                )
                            )
                    with FieldRowSlot(
                        id='sprint-field-container', include_top_spacer=True
                    ) as sprint_container:
                        sprint_container.display = False
                        with Horizontal(id='sprint-field-row'):
                            yield self._field_label('Sprint')
                            yield self._field_control(
                                MultiSelect(
                                    mode=FieldMode.UPDATE,
                                    field_id='sprint',
                                    options=[],
                                    title='Sprint',
                                    required=False,
                                )
                            )

                with Container(id='dynamic-fields-section') as dynamic_fields_section:
                    dynamic_fields_section.display = False
                    self._set_top_margin(dynamic_fields_section, True)
                    yield DynamicFieldsWidgets()

                with DateMetadata():
                    with FieldRowSlot(id='due-date-container') as due_date_container:
                        due_date_container.display = False
                        with Horizontal(id='due-date-row'):
                            yield self._field_label('Due Date')
                            yield self._field_control(
                                DateInput(
                                    mode=FieldMode.UPDATE,
                                    field_id='due-date',
                                    title='Due Date',
                                )
                            )
                    with FieldRowSlot(id='updated-container', include_top_spacer=True):
                        with Horizontal(id='updated-row'):
                            yield self._field_label('Updated')
                            yield self._field_control(ReadOnlyInputField(id='updated'))
                    with FieldRowSlot(id='created-container', include_top_spacer=True):
                        with Horizontal(id='created-row'):
                            yield self._field_label('Created')
                            yield self._field_control(ReadOnlyInputField(id='created'))
                    with FieldRowSlot(
                        id='resolution-date-container', include_top_spacer=True
                    ) as resolution_date_container:
                        resolution_date_container.display = False
                        with Horizontal(id='resolution-date-row'):
                            yield self._field_label('Resolution Date')
                            yield self._field_control(ReadOnlyInputField(id='resolution-date'))
        with Horizontal(
            id='work-item-fields-pending-changes-container'
        ) as pending_changes_container:
            pending_changes_container.display = True
            yield PendingChangesWidget(id='work-item-fields-pending-changes-indicator')

    def _set_preview_overlay_visible(self, visible: bool) -> None:
        has_work_item = self.work_item is not None
        preview_opacity = 1 if visible and has_work_item else 0
        form_opacity = 0 if visible or not has_work_item else 1

        with self.app.batch_update():
            if self.preview_widget.styles.opacity != preview_opacity:
                self.preview_widget.styles.opacity = preview_opacity
            if self.content_container.styles.opacity != form_opacity:
                self.content_container.styles.opacity = form_opacity

    def _schedule_pending_changes_indicator_update(self, source: Widget | None = None) -> None:
        if self._pending_changes_tracking_suspensions > 0:
            return
        if source is None:
            self._pending_change_full_scan_requested = True
            self._pending_change_sources.clear()
        elif not self._pending_change_full_scan_requested:
            self._pending_change_sources.add(source)
        if self._pending_changes_update_scheduled:
            return
        self._pending_changes_update_scheduled = True
        self.call_after_refresh(self._update_pending_changes_indicator)

    def _update_pending_changes_indicator(self) -> None:
        self._pending_changes_update_scheduled = False
        if self._pending_changes_tracking_suspensions > 0:
            return
        if not self._loading_form and self.work_item:
            try:
                if self._pending_change_full_scan_requested:
                    self._rebuild_pending_change_state()
                else:
                    self._update_pending_change_sources()
                self._pending_change_full_scan_requested = False
                self._pending_change_sources.clear()
                has_changes = bool(self._dirty_pending_change_targets)
                if self.has_pending_changes != has_changes:
                    self.has_pending_changes = has_changes
            except Exception:
                self._pending_change_full_scan_requested = True

    def _static_pending_change_targets(self) -> dict[str, Widget | None]:
        return {
            'status-field-container': self.maybe_work_item_status_selector,
            'priority-field-container': self.priority_selector,
            'assignee-field-container': self.assignee_selector,
            'due-date-container': self.work_item_due_date_field,
            'labels-field-container': self.work_item_labels_widget,
            'components-field-container': self.work_item_components_widget,
            'affects-version-field-container': self.work_item_affects_version_widget,
            'fix-version-field-container': self.work_item_fix_version_widget,
            'story-points-field-container': self.work_item_story_points_widget,
            'sprint-field-container': self.sprint_picker_widget,
        }

    def _pending_change_targets(self) -> dict[Widget, Label | None]:
        if self._pending_change_target_labels is not None:
            return self._pending_change_target_labels

        static_labels = self._static_field_labels()
        targets = {
            widget: static_labels.get(container_id)
            for container_id, widget in self._static_pending_change_targets().items()
            if widget is not None
        }
        targets.update({wrapper: None for wrapper in self._iter_dynamic_field_wrappers()})
        self._pending_change_target_labels = targets
        return targets

    def _pending_change_target_for(self, source: Widget) -> Widget | None:
        targets = self._pending_change_targets()
        current: Widget | None = source
        while current is not None and current is not self:
            if current in targets:
                return current
            parent = current.parent
            current = parent if isinstance(parent, Widget) else None
        return None

    def _pending_change_target_has_changed(self, target: Widget) -> bool:
        if isinstance(target, WorkItemStatusSelectionInput):
            return self._status_has_pending_change()
        if isinstance(target, DynamicFieldWrapper):
            dynamic_widget = target.widget
            return bool(
                CONFIGURATION.get().enable_updating_additional_fields
                and target.update_enabled
                and target.value_has_changed
                and target.jira_field_key
                and dynamic_widget is not None
                and hasattr(dynamic_widget, 'get_value_for_update')
            )
        return bool(
            getattr(target, 'update_enabled', True) and getattr(target, 'value_has_changed', False)
        )

    def _update_pending_change_target_label(self, target: Widget, changed: bool) -> None:
        if isinstance(target, DynamicFieldWrapper):
            target.update_label_styling()
            return

        label = self._pending_change_targets().get(target)
        if label is None:
            return
        label.set_class(changed, 'pending_field_label')

    def _update_pending_change_target(self, target: Widget) -> None:
        changed = self._pending_change_target_has_changed(target)
        if changed:
            self._dirty_pending_change_targets.add(target)
        else:
            self._dirty_pending_change_targets.discard(target)
        self._update_pending_change_target_label(target, changed)

    def _rebuild_pending_change_state(self) -> None:
        self._dirty_pending_change_targets.clear()
        for target in self._pending_change_targets():
            self._update_pending_change_target(target)

    def _update_pending_change_sources(self) -> None:
        for source in self._pending_change_sources:
            target = self._pending_change_target_for(source)
            if target is None:
                self._pending_change_full_scan_requested = True
                self._rebuild_pending_change_state()
                return
            self._update_pending_change_target(target)

    def _update_all_field_labels_styling(self) -> None:
        for wrapper in self._iter_dynamic_field_wrappers():
            wrapper.update_label_styling()

        static_fields_map = {
            'status-field-container': lambda: self.maybe_work_item_status_selector,
            'priority-field-container': lambda: self.priority_selector,
            'assignee-field-container': lambda: self.assignee_selector,
            'labels-field-container': lambda: self.work_item_labels_widget,
            'components-field-container': lambda: self.work_item_components_widget,
            'affects-version-field-container': lambda: self.work_item_affects_version_widget,
            'fix-version-field-container': lambda: self.work_item_fix_version_widget,
            'story-points-field-container': lambda: self.work_item_story_points_widget,
            'sprint-field-container': lambda: self.sprint_picker_widget,
        }

        static_labels = self._static_field_labels()
        for container_id, widget_getter in static_fields_map.items():
            try:
                widget = widget_getter()

                if not widget:
                    continue

                label = static_labels.get(container_id)
                if label is None:
                    continue
                widget_enabled = getattr(widget, 'update_enabled', True)

                if container_id == 'status-field-container':
                    has_changed = (
                        isinstance(widget, WorkItemStatusSelectionInput)
                        and widget.selection is not None
                        and widget.selected_status_id != widget.original_value
                    )
                elif hasattr(widget, 'value_has_changed'):
                    has_changed = widget.value_has_changed
                elif hasattr(widget, 'original_value') and hasattr(widget, 'selection'):
                    has_changed = widget.original_value != widget.selection
                else:
                    has_changed = False

                if widget_enabled and has_changed:
                    label.add_class('pending_field_label')
                else:
                    label.remove_class('pending_field_label')
            except NoMatches:
                continue

    def _suspend_pending_change_tracking(self) -> None:
        self._pending_changes_tracking_suspensions += 1

    def _resume_pending_change_tracking(self) -> None:
        if self._pending_changes_tracking_suspensions > 0:
            self._pending_changes_tracking_suspensions -= 1
        if self._pending_changes_tracking_suspensions == 0:
            self._schedule_pending_changes_indicator_update()

    async def on_input_changed(self, event: Input.Changed) -> None:
        self._schedule_pending_changes_indicator_update(event.input)

    async def on_select_changed(self, event: Select.Changed) -> None:
        self._schedule_pending_changes_indicator_update(event.select)

    async def on_text_area_changed(self, event: TextArea.Changed) -> None:
        self._schedule_pending_changes_indicator_update(event.text_area)

    async def on_tag_auto_complete_applied(self, event: TagAutoComplete.Applied) -> None:
        self._schedule_pending_changes_indicator_update(event.autocomplete)

    async def on_tag_removed(self, event: Tag.Removed) -> None:
        self._schedule_pending_changes_indicator_update(event.tag)

    def watch_has_pending_changes(self, has_changes: bool) -> None:
        if not has_changes:
            self._dirty_pending_change_targets.clear()
        logger.debug(
            'pending_changes watch work_item=%s has_changes=%s loading_form=%s suspensions=%s save_in_progress=%s',
            self.work_item.key if self.work_item else None,
            has_changes,
            self._loading_form,
            self._pending_changes_tracking_suspensions,
            self._save_in_progress,
        )
        self._update_pending_changes_footer()
        request_refresh = getattr(self.app, 'request_bindings_refresh', None)
        if callable(request_refresh):
            request_refresh()
        else:
            self.screen.refresh_bindings()

    def _update_pending_changes_footer(self) -> None:
        show_pending_changes = (
            self.has_pending_changes
            and not self._loading_form
            and self._pending_changes_tracking_suspensions == 0
        )
        footer_state = (show_pending_changes, self._save_in_progress)
        if self._last_pending_changes_footer_state != footer_state:
            logger.debug(
                'pending_changes footer work_item=%s show=%s raw_has_changes=%s loading_form=%s suspensions=%s save_in_progress=%s',
                self.work_item.key if self.work_item else None,
                show_pending_changes,
                self.has_pending_changes,
                self._loading_form,
                self._pending_changes_tracking_suspensions,
                self._save_in_progress,
            )
            self._last_pending_changes_footer_state = footer_state

        self.pending_changes_indicator.has_pending_changes = show_pending_changes
        if self._save_in_progress:
            self.pending_changes_indicator.is_loading = True
            return

        self.pending_changes_indicator.is_loading = False

    @staticmethod
    def _extract_field_id_list(value: Any) -> list[str]:
        if value is None:
            return []

        result: list[str] = []
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    item_id = item.get('id')
                    if item_id is not None:
                        result.append(str(item_id))
                elif hasattr(item, 'id'):
                    result.append(str(item.id))  # pyright: ignore[reportAttributeAccessIssue]
                elif isinstance(item, (str, int)):
                    result.append(str(item))
        return result

    @staticmethod
    def _extract_dynamic_current_values(work_item: JiraWorkItem) -> dict[str, Any]:
        current_values: dict[str, Any] = {}
        edit_meta_fields = work_item.edit_meta.get('fields', {}) if work_item.edit_meta else {}

        for field_id, field in edit_meta_fields.items():
            field_key = field.get('key', '')

            if field_id in work_item.get_custom_fields():
                current_values[field_id] = work_item.get_custom_field_value(field_id)
            elif field_id in work_item.get_additional_fields():
                current_values[field_id] = work_item.get_additional_field_value(field_id)
            elif hasattr(work_item, field_key) and field_key:
                current_values[field_id] = getattr(work_item, field_key)

        return current_values

    @staticmethod
    def _normalize_dynamic_allowed_values(allowed_values: Any) -> list[tuple[str, str]]:
        if not isinstance(allowed_values, list):
            return []

        normalized_options: list[tuple[str, str]] = []
        for value in allowed_values:
            if not isinstance(value, dict):
                continue

            if 'languageCode' in value and 'displayName' in value:
                display_value = str(value.get('displayName') or '')
                value_id = str(value.get('languageCode') or '')
            else:
                display_value = str(value.get('name') or value.get('value') or '')
                value_id = str(value.get('id') or '')

            if display_value and value_id:
                normalized_options.append((display_value, value_id))

        return normalized_options

    @staticmethod
    def _build_dynamic_field_schema_key(field: dict[str, Any]) -> str:
        return json.dumps(
            {
                'fieldId': field.get('fieldId'),
                'key': field.get('key'),
                'name': field.get('name'),
                'required': field.get('required'),
                'schema': field.get('schema'),
                'supports_update': 'set' in (field.get('operations') or []),
            },
            sort_keys=True,
            default=str,
        )

    @staticmethod
    def _build_dynamic_fields_signature(
        fields_data: list[dict[str, Any]],
        skip_fields: set[str],
    ) -> str:
        field_schema_keys = [
            FieldEditing._build_dynamic_field_schema_key(field) for field in fields_data
        ]

        return json.dumps(
            {
                'fields': field_schema_keys,
                'skip_fields': sorted(skip_fields),
            },
            sort_keys=True,
            default=str,
        )

    @staticmethod
    def _build_readonly_dynamic_fields_signature(
        readonly_fields: list[tuple[str, str, str, str | None]],
    ) -> str:
        readonly_field_keys = [
            json.dumps(
                {
                    'fieldId': field_id,
                    'label': field_label,
                    'tooltip': field_tooltip,
                },
                sort_keys=True,
                default=str,
            )
            for field_id, field_label, _, field_tooltip in readonly_fields
        ]
        return json.dumps(
            {
                'fields': readonly_field_keys,
            },
            sort_keys=True,
            default=str,
        )

    @staticmethod
    def _prepare_editable_dynamic_fields_payload(
        work_item: JiraWorkItem,
        skip_fields: set[str],
        field_descriptions_by_id: dict[str, str],
    ) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
        edit_meta_fields = work_item.edit_meta.get('fields', {}) if work_item.edit_meta else {}
        fields_data: list[dict[str, Any]] = []

        for field_id, field in edit_meta_fields.items():
            normalized_field = field
            if not normalized_field.get('fieldId'):
                normalized_field = dict(normalized_field)
                normalized_field['fieldId'] = field_id

            if not normalized_field.get('description'):
                description = field_descriptions_by_id.get(field_id)
                if description:
                    if normalized_field is field:
                        normalized_field = dict(normalized_field)
                    normalized_field['description'] = description

            fields_data.append(normalized_field)

        current_values = FieldEditing._extract_dynamic_current_values(work_item)
        dynamic_fields_signature = FieldEditing._build_dynamic_fields_signature(
            fields_data, skip_fields
        )
        return fields_data, current_values, dynamic_fields_signature

    def _iter_dynamic_field_wrappers(self) -> list[DynamicFieldWrapper]:
        if self._dynamic_field_wrappers_cache is None:
            self._dynamic_field_wrappers_cache = list(
                self.dynamic_fields_widgets_container.query(DynamicFieldWrapper)
            )
        return self._dynamic_field_wrappers_cache

    def _invalidate_dynamic_field_wrapper_cache(self) -> None:
        self._dynamic_field_wrappers_cache = None
        self._pending_change_target_labels = None
        self._pending_change_full_scan_requested = True

    def _static_field_labels(self) -> dict[str, Label]:
        if self._static_field_labels_cache is not None:
            return self._static_field_labels_cache

        labels: dict[str, Label] = {}
        for container_id in (
            'status-field-container',
            'priority-field-container',
            'assignee-field-container',
            'labels-field-container',
            'components-field-container',
            'affects-version-field-container',
            'fix-version-field-container',
            'story-points-field-container',
            'sprint-field-container',
        ):
            try:
                container = self.query_one(f'#{container_id}')
                labels[container_id] = container.query_one(Label)
            except NoMatches:
                continue

        self._static_field_labels_cache = labels
        return labels

    def _readonly_dynamic_field_containers(self) -> list[ReadOnlyDynamicFieldRow]:
        return [
            child
            for child in self.dynamic_fields_widgets_container.children
            if isinstance(child, ReadOnlyDynamicFieldRow)
        ]

    async def _update_readonly_dynamic_fields(
        self,
        readonly_fields: list[tuple[str, str, str, str | None]],
    ) -> bool:
        containers = self._readonly_dynamic_field_containers()
        if len(containers) != len(readonly_fields):
            return False

        for field_container, (_, _, display_value, field_tooltip) in zip(
            containers, readonly_fields, strict=True
        ):
            field_container.update_content(display_value, field_tooltip)

        return True

    async def _update_dynamic_widgets_values(
        self,
        updated_work_item: JiraWorkItem,
        editable_fields: dict[str, bool],
        changed_fields: set[str] | None = None,
    ) -> None:
        if not CONFIGURATION.get().enable_updating_additional_fields:
            return

        current_values = self._extract_dynamic_current_values(updated_work_item)
        self._suspend_pending_change_tracking()
        try:
            for wrapper in self._iter_dynamic_field_wrappers():
                dynamic_widget = wrapper.widget
                field_key = wrapper.jira_field_key

                if not field_key:
                    continue

                if changed_fields is not None and field_key not in changed_fields:
                    continue

                current_value = current_values.get(field_key)
                field_is_editable = editable_fields.get(field_key)

                if dynamic_widget is None:
                    continue

                if isinstance(dynamic_widget, DateInput):
                    dynamic_widget.set_original_value(str(current_value) if current_value else None)
                elif isinstance(dynamic_widget, DateTimeInput):
                    string_value = str(current_value) if current_value else ''
                    dynamic_widget._original_value = string_value
                    dynamic_widget.value = string_value
                elif isinstance(dynamic_widget, NumericInput):
                    if current_value is None:
                        dynamic_widget._original_value = None
                        dynamic_widget.value = ''
                    else:
                        float_value = float(current_value)
                        dynamic_widget._original_value = float_value
                        dynamic_widget.value = str(float_value)
                elif isinstance(dynamic_widget, SelectionWidget):
                    selection_id = None
                    if isinstance(current_value, dict):
                        selection_id = current_value.get('id')
                    elif current_value is not None:
                        selection_id = str(current_value)

                    if isinstance(dynamic_widget, AsyncSelectionWidget) and selection_id:
                        options = self._normalize_dynamic_allowed_values([current_value])
                        label = options[0][0] if options else selection_id
                        dynamic_widget.ensure_option(label, selection_id)

                    dynamic_widget._original_value = selection_id
                    try:
                        dynamic_widget.value = selection_id if selection_id else Select.NULL
                    except Exception:
                        if getattr(dynamic_widget, '_allow_blank', True):
                            dynamic_widget.value = Select.NULL
                elif isinstance(dynamic_widget, (URL, TextInput)):
                    string_value = str(current_value) if current_value else ''
                    dynamic_widget._original_value = string_value
                    dynamic_widget.value = string_value
                elif isinstance(dynamic_widget, WorkItemLabels):
                    labels = (
                        [str(v) for v in current_value] if isinstance(current_value, list) else []
                    )
                    await dynamic_widget.set_labels(labels)
                elif isinstance(dynamic_widget, MultiSelect):
                    options = [
                        (name, value_id) for name, value_id in dynamic_widget._name_to_id.items()
                    ]
                    original_ids = self._extract_field_id_list(current_value)
                    await dynamic_widget.update_options(
                        options=options,
                        original_value=original_ids,
                        field_supports_update=dynamic_widget.update_enabled,
                    )
                elif isinstance(dynamic_widget, UserPicker):
                    account_id = None
                    display_name = None
                    if isinstance(current_value, dict):
                        account_id = current_value.get('accountId')
                        display_name = current_value.get('displayName')
                    elif current_value is not None:
                        account_id = str(current_value)

                    dynamic_widget._original_value = account_id
                    dynamic_widget.set_pending_user(account_id, display_name)
                    if display_name:
                        dynamic_widget.prompt = str(display_name)
                    elif not account_id:
                        dynamic_widget.prompt = 'Unassigned'
                    try:
                        current_options = dynamic_widget._options
                    except Exception:
                        current_options = []

                    available_values = {
                        option[1]
                        for option in current_options
                        if isinstance(option, tuple) and len(option) > 1
                    }

                    if account_id and account_id in available_values:
                        dynamic_widget.value = account_id
                        if display_name:
                            dynamic_widget.prompt = str(display_name)
                    elif account_id:
                        label = str(display_name or account_id)
                        dynamic_widget.set_options([(label, account_id)])
                        dynamic_widget.value = account_id
                        dynamic_widget.prompt = label
                    else:
                        dynamic_widget.set_options([])
                        dynamic_widget.value = UNASSIGNED_VALUE
                        dynamic_widget.prompt = 'Unassigned'

                if field_is_editable is not None and hasattr(dynamic_widget, 'update_enabled'):
                    widget_with_update_enabled = cast(Any, dynamic_widget)
                    widget_with_update_enabled.update_enabled = bool(field_is_editable)
        finally:
            self._resume_pending_change_tracking()

    async def _refresh_dynamic_widgets_metadata_and_options(
        self,
        fields_data: list[dict[str, Any]],
        current_values: dict[str, Any],
        editable_fields: dict[str, bool],
    ) -> None:
        fields_by_id = {
            str(field.get('fieldId') or ''): field for field in fields_data if field.get('fieldId')
        }

        for wrapper in self._iter_dynamic_field_wrappers():
            field_key = wrapper.jira_field_key
            if not field_key:
                continue

            field_data = fields_by_id.get(field_key)
            if field_data is None:
                continue

            tooltip = build_field_tooltip(field_data)
            wrapper.update_metadata(
                title=str(field_data.get('name') or field_key),
                required=bool(field_data.get('required', False)),
                tooltip=tooltip,
            )

            dynamic_widget = wrapper.widget
            if dynamic_widget is None:
                continue

            if isinstance(dynamic_widget, AsyncSelectionWidget):
                dynamic_widget.refresh_options()
            elif isinstance(dynamic_widget, SelectionWidget):
                options = self._normalize_dynamic_allowed_values(field_data.get('allowedValues'))
                dynamic_widget.set_options(options)
            elif isinstance(dynamic_widget, MultiSelect) and not isinstance(
                dynamic_widget, WorkItemLabels
            ):
                options = self._normalize_dynamic_allowed_values(field_data.get('allowedValues'))
                original_ids = self._extract_field_id_list(current_values.get(field_key))
                await dynamic_widget.update_options(
                    options=options,
                    original_value=original_ids,
                    field_supports_update=editable_fields.get(
                        field_key, dynamic_widget.update_enabled
                    ),
                )

    def _field_changed(self, changed_fields: set[str] | None, *field_keys: str | None) -> bool:
        if changed_fields is None:
            return True

        normalized_keys = {field_key for field_key in field_keys if field_key}
        return bool(normalized_keys & changed_fields)

    @staticmethod
    def _normalize_changed_fields(payload: dict[str, Any], status_changed: bool) -> set[str] | None:
        changed_fields = {
            ('assignee' if field_key == 'assignee_account_id' else field_key)
            for field_key in payload
        }

        if status_changed:
            changed_fields.add('status')

        return changed_fields or None

    def _notify_work_item_save_success(
        self,
        *,
        work_item_key: str,
        work_item_updated_successfully: bool,
        work_item_transitioned_successfully: bool,
        transitioned_status_name: str | None = None,
    ) -> None:
        if work_item_updated_successfully and work_item_transitioned_successfully:
            if transitioned_status_name:
                self.notify(
                    f'Work item updated successfully and transitioned to {transitioned_status_name}.',
                    title=work_item_key,
                )
            else:
                self.notify(
                    'Work item updated successfully and transitioned status successfully.',
                    title=work_item_key,
                )
        elif work_item_updated_successfully:
            self.notify('Work item updated successfully.', title=work_item_key)
        elif work_item_transitioned_successfully:
            if transitioned_status_name:
                self.notify(
                    f'Successfully transitioned the work item to {transitioned_status_name}.',
                    title=work_item_key,
                )
            else:
                self.notify('Successfully transitioned the work item status.', title=work_item_key)

    def _update_priority_selection(self, priority_id: str) -> None:
        normalized_priority_id = str(priority_id)
        self.priority_selector.value = normalized_priority_id
        self.priority_selector._original_value = normalized_priority_id

    def _clear_priority_selection(self) -> None:
        self.priority_selector._original_value = None
        if getattr(self.priority_selector, '_allow_blank', True):
            self.priority_selector.clear()

    def _update_assignee_selection(self, assignee_id: str) -> None:
        self.assignee_selector.value = assignee_id
        self.assignee_selector.original_value = assignee_id

    @staticmethod
    def _get_user_display_name(current_assignee: JiraUser | None) -> str | None:
        if not current_assignee:
            return None
        return current_assignee.display_name or current_assignee.account_id

    @staticmethod
    def _get_current_assignee_option(
        current_assignee: JiraUser | None,
    ) -> tuple[str, str] | None:
        if not current_assignee or not current_assignee.account_id:
            return None
        display_name = FieldEditing._get_user_display_name(current_assignee)
        if not display_name:
            return None
        return (display_name, current_assignee.account_id)

    def _setup_priority_selector(
        self, work_item_edit_meta: dict | None, work_item_priority: WorkItemPriority
    ) -> None:
        if work_item_edit_meta:
            if not (priority_field := get_nested(work_item_edit_meta, 'fields', 'priority')):
                self.priority_selector.update_enabled = False
            else:
                priorities: list[tuple[str, str]] = []
                for v in priority_field.get('allowedValues', []):
                    priorities.append((v.get('name'), v.get('id')))

                if not priorities:
                    self.priority_selector.update_enabled = False
                    return

                self.priority_selector.set_options(priorities)
                self.priority_selector.update_enabled = True

                if work_item_priority:
                    self._update_priority_selection(work_item_priority.id)
        else:
            self.priority_selector.update_enabled = False

    async def watch_clear_form(self, clear: bool = False) -> None:
        if not clear or self._loading_form:
            return

        self._suspend_pending_change_tracking()
        try:
            with self.app.batch_update():
                self.work_item_resolution_field.value = ''
                self.resolution_field_container.display = False
                self.work_item_resolution_date_field.value = ''
                self.resolution_date_container.display = False
                self.work_item_last_update_date_field.value = ''
                self.reporter_field.value = ''
                self.status_field_container.display = False
                self.priority_field_container.display = False
                self.assignee_field_container.display = False
                self.reporter_field_container.display = False
                self.due_date_container.display = False
                if status_selector := self.maybe_work_item_status_selector:
                    status_selector.disabled = False
                self.assignee_selector.value = UNASSIGNED_VALUE
                self.assignee_selector.original_value = None
                self._clear_priority_selection()
                self.priority_selector.update_enabled = False
                self.work_item_due_date_field.set_original_value(None)
                self.work_item_labels_widget.update_enabled = False
                self.labels_field_container.display = False

                self.work_item_components_widget.update_enabled = False
                self.components_field_container.display = False
                self.work_item_affects_version_widget.update_enabled = False
                self.affects_version_field_container.display = False
                self.work_item_fix_version_widget.update_enabled = False
                self.fix_version_field_container.display = False

                self.work_item_story_points_widget.value = ''
                self.work_item_story_points_widget._original_value = None
                self.work_item_story_points_widget.update_enabled = False
                self.story_points_field_container.display = False

                self.sprint_picker_widget.set_options_state(None)
                self.sprint_picker_widget._original_value = None
                self.sprint_picker_widget.update_enabled = False
                self.sprint_field_container.display = False
                self._set_dynamic_fields_section_visibility(False)
                self.dynamic_fields_widgets_container.display = False
                self.has_pending_changes = False
                self.clear_form = False

            await self.work_item_labels_widget.set_labels([])
            self._schedule_field_spacing_refresh()
        finally:
            self._resume_pending_change_tracking()

    def watch_is_loading(self, loading: bool) -> None:
        with self.app.batch_update():
            has_work_item = self.work_item is not None
            if self.fields_stack.display != has_work_item:
                self.fields_stack.display = has_work_item
            if self.content_container.loading != loading:
                self.content_container.loading = loading

            time_tracking_visible = not loading and self._show_time_tracking_after_load
            if self.time_tracking_container.display != time_tracking_visible:
                self.time_tracking_container.display = time_tracking_visible

    @staticmethod
    def _format_duration(seconds: int | None) -> str | None:
        if seconds is None:
            return None
        if seconds <= 0:
            return '0m'

        hours, remainder = divmod(seconds, 3600)
        minutes = remainder // 60

        parts: list[str] = []
        if hours:
            parts.append(f'{hours}h')
        if minutes:
            parts.append(f'{minutes}m')

        return ' '.join(parts) if parts else '0m'

    def _setup_time_tracking(self, work_item: JiraWorkItem | None) -> None:
        widget = self.time_tracking_widget
        time_tracking_data = work_item.time_tracking if work_item else None
        additional_fields = work_item.additional_fields or {} if work_item else {}
        aggregate_time_spent = additional_fields.get('aggregatetimespent')
        remaining_estimate_seconds = (
            time_tracking_data.remaining_estimate_seconds
            if time_tracking_data and time_tracking_data.remaining_estimate_seconds is not None
            else additional_fields.get('timeestimate')
        )
        remaining_estimate = (
            time_tracking_data.remaining_estimate
            if time_tracking_data and time_tracking_data.remaining_estimate
            else self._format_duration(remaining_estimate_seconds)
        )
        time_spent_seconds = (
            time_tracking_data.time_spent_seconds
            if time_tracking_data and time_tracking_data.time_spent_seconds is not None
            else aggregate_time_spent
        )
        time_spent = (
            time_tracking_data.time_spent
            if time_tracking_data and time_tracking_data.time_spent
            else self._format_duration(time_spent_seconds)
        )
        original_estimate_seconds = (
            time_tracking_data.original_estimate_seconds
            if time_tracking_data and time_tracking_data.original_estimate_seconds is not None
            else additional_fields.get('timeoriginalestimate')
        )
        original_estimate = (
            time_tracking_data.original_estimate
            if time_tracking_data and time_tracking_data.original_estimate
            else self._format_duration(original_estimate_seconds)
        )

        if aggregate_time_spent is None:
            self._show_time_tracking_after_load = False
            if self.time_tracking_container.display:
                self.time_tracking_container.display = False
            widget.update_time_tracking(TimeTrackingValues())
            self._schedule_field_spacing_refresh()
            return

        self._show_time_tracking_after_load = True
        if not self.time_tracking_container.display:
            self.time_tracking_container.display = True
        widget.update_time_tracking(
            TimeTrackingValues.from_raw(
                original_estimate=original_estimate,
                time_spent=time_spent,
                remaining_estimate=remaining_estimate,
                original_estimate_seconds=original_estimate_seconds,
                time_spent_seconds=time_spent_seconds,
                remaining_estimate_seconds=remaining_estimate_seconds,
            )
        )
        self._schedule_field_spacing_refresh()

    def _build_payload_for_update(self) -> dict:
        payload: dict[str, Any] = {}

        if not self.work_item:
            return payload

        if self.work_item_due_date_field.update_enabled:
            if self.work_item_due_date_field.value_has_changed:
                payload[self.work_item_due_date_field.jira_field_key] = (
                    self.work_item_due_date_field.get_value_for_update()
                )

        if self.priority_selector.update_enabled and self.work_item.priority:
            if (
                work_item_priority_has_changed(
                    self.work_item.priority, self.priority_selector.selection
                )
                and self.priority_selector.selection is not None
            ):
                payload[self.priority_selector.jira_field_key] = self.priority_selector.selection

        if self.assignee_selector.update_enabled and work_item_assignee_has_changed(
            self.work_item.assignee, self.assignee_selector.selection
        ):
            payload['assignee_account_id'] = self.assignee_selector.selection

        if self.work_item_labels_widget.update_enabled:
            if self.work_item_labels_widget.value_has_changed:
                labels = self.work_item_labels_widget.get_value_for_update()
                payload[self.work_item_labels_widget.jira_field_key] = labels

        if self.work_item_components_widget.update_enabled:
            if self.work_item_components_widget.value_has_changed:
                components = self.work_item_components_widget.get_value_for_update()
                payload[self.work_item_components_widget.jira_field_key] = components

        if self.work_item_affects_version_widget.update_enabled:
            if self.work_item_affects_version_widget.value_has_changed:
                versions = self.work_item_affects_version_widget.get_value_for_update()
                payload[self.work_item_affects_version_widget.jira_field_key] = versions

        if self.work_item_fix_version_widget.update_enabled:
            if self.work_item_fix_version_widget.value_has_changed:
                fix_versions = self.work_item_fix_version_widget.get_value_for_update()
                payload[self.work_item_fix_version_widget.jira_field_key] = fix_versions

        if self.work_item_story_points_widget.update_enabled:
            if self.work_item_story_points_widget.value_has_changed:
                story_points = self.work_item_story_points_widget.get_value_for_update()

                payload[self.work_item_story_points_widget.jira_field_key] = story_points

        if self.sprint_picker_widget.update_enabled:
            if self.sprint_picker_widget.value_has_changed:
                sprint_ids = self.sprint_picker_widget.get_selected_option_int_ids()
                payload[self.sprint_picker_widget.jira_field_key] = (
                    sprint_ids[0] if len(sprint_ids) == 1 else sprint_ids if sprint_ids else None
                )

        if CONFIGURATION.get().enable_updating_additional_fields:
            for wrapper in self._iter_dynamic_field_wrappers():
                dynamic_widget = wrapper.widget
                if not dynamic_widget:
                    continue

                if not hasattr(dynamic_widget, 'value_has_changed') or not hasattr(
                    dynamic_widget, 'get_value_for_update'
                ):
                    continue

                if not wrapper.value_has_changed:
                    continue

                field_key = wrapper.jira_field_key
                if not field_key:
                    continue

                payload[field_key] = wrapper.get_value_for_update()
        return payload

    def action_discard_pending_changes(self) -> None:
        if self._save_in_progress or not self.work_item:
            return

        self.run_worker(self._discard_pending_changes_locally(), exclusive=True)

    @on(Button.Pressed, '#work-item-fields-discard-changes-button')
    def handle_discard_changes_button_pressed(self) -> None:
        self.action_discard_pending_changes()

    @on(Button.Pressed, '#work-item-fields-watchers-button')
    async def handle_watchers_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if not self.work_item:
            return

        if not await self._can_view_watchers(self.work_item.key):
            await self._toggle_current_user_watching()
            return

        await self.watchers_menu.toggle_with_loader(self._load_watchers_menu_items)

    async def _get_view_watchers_permission(
        self,
        work_item_key: str,
    ) -> APIControllerResponse | None:
        return await self._permission_cache.get(
            work_item_key,
            VIEW_WATCHERS_PERMISSIONS,
            action_name='view watchers',
        )

    async def _can_view_watchers(self, work_item_key: str) -> bool:
        response = await self._get_view_watchers_permission(work_item_key)
        if response is None:
            return True
        if response.success:
            return True
        logger.debug('Cannot view watchers for %s: %s', work_item_key, response.error)
        return False

    async def _toggle_current_user_watching(self) -> bool | None:
        if not self.work_item:
            return None

        return await self._set_current_user_watching(not self.work_item.is_watching)

    async def toggle_current_user_watching(self) -> bool | None:
        """Toggle whether the current user watches the loaded work item."""
        return await self._toggle_current_user_watching()

    async def _set_current_user_watching(self, is_watching: bool) -> bool | None:
        if not self.work_item:
            return None

        response = (
            await self._start_watching_work_item()
            if is_watching
            else await self._stop_watching_work_item()
        )

        if response is None:
            return None
        if not response.success:
            self.notify(
                f'Failed to update watcher state: {response.error}',
                severity='error',
                title=self.work_item.key,
            )
            return None

        self._apply_watching_state_after_toggle(is_watching)
        self._sync_watchers_action(self.work_item)
        self.notify(
            'You are now watching this work item'
            if is_watching
            else 'You are no longer watching this work item',
            title=self.work_item.key,
        )
        return is_watching

    def _apply_watching_state_after_toggle(self, is_watching: bool) -> None:
        if not self.work_item:
            return
        current_count = self.work_item.watch_count or 0
        self.work_item.is_watching = is_watching
        if is_watching:
            self.work_item.watch_count = current_count + 1
        else:
            self.work_item.watch_count = max(0, current_count - 1)

    @on(Button.Pressed, '#work-item-fields-flag-button')
    async def handle_flag_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        await self.toggle_work_item_flag()

    async def toggle_work_item_flag(self) -> None:
        """Toggle the loaded work item's Jira flag state."""
        if not self.work_item:
            return

        self.flag_button.disabled = True
        should_flag = not self._current_work_item_flagged_state()
        application = cast('JiraApp', self.app)
        response = await application.api.set_work_item_flagged(self.work_item, should_flag)
        if not response.success:
            self.notify(
                f'Failed to update flag state: {response.error}',
                severity='error',
                title=self.work_item.key,
            )
            self._sync_flag_button(self.work_item)
            return

        self._flagged_state = should_flag
        self.work_item.flagged = should_flag
        self._sync_flag_button(self.work_item)
        self.post_message(WorkItemUpdated(self.work_item))
        self.notify(
            'Work item flagged' if should_flag else 'Work item unflagged',
            title=self.work_item.key,
        )

    def _sync_watchers_action(self, work_item: JiraWorkItem | None) -> None:
        if not self.is_mounted:
            return

        button = self.watchers_button
        if work_item is None:
            if isinstance(button, ButtonWithMetadata):
                button.metadata = ''
            else:
                button.label = WATCHERS_GLYPH
            button.disabled = True
            return

        if isinstance(button, ButtonWithMetadata):
            button.metadata = self._watchers_metadata(work_item)
        else:
            button.label = WATCHERS_GLYPH
        button.disabled = False

    @staticmethod
    def _watchers_metadata(work_item: JiraWorkItem | None) -> str:
        watch_count = work_item.watch_count or 0 if work_item else 0
        return str(watch_count) if watch_count > 0 else ''

    @on(PopupMenu.Selected, '#work-item-fields-watchers-menu')
    async def handle_watchers_menu_selected(self, event: PopupMenu.Selected) -> None:
        event.stop()
        if event.item.id not in {'start-watching', 'stop-watching'} or not self.work_item:
            return

        if await self._set_current_user_watching(event.item.id == 'start-watching') is None:
            return

        await self.watchers_menu.replace_options(self._current_watching_action_menu_items())
        self.watchers_menu.open()

    async def _start_watching_work_item(self) -> APIControllerResponse | None:
        if not self.work_item:
            return None
        application = cast('JiraApp', self.app)
        return await application.api.add_work_item_watcher(self.work_item.key)

    async def _stop_watching_work_item(self) -> APIControllerResponse | None:
        if not self.work_item:
            return None

        application = cast('JiraApp', self.app)
        user_info = application.atlassian_context.user_info
        if user_info is None:
            return APIControllerResponse(success=False, error='Current user is unavailable')
        return await application.api.remove_work_item_watcher(
            self.work_item.key,
            user_info.account_id,
        )

    @on(PopupMenu.Dismissed, '#work-item-fields-watchers-menu')
    def handle_watchers_menu_dismissed(self, event: PopupMenu.Dismissed) -> None:
        event.stop()

    async def _load_watchers_menu_items(self) -> list[PopupMenuItem]:
        if not self.work_item:
            return []

        application = cast('JiraApp', self.app)
        response: APIControllerResponse = await application.api.get_work_item_watchers(
            self.work_item.key
        )
        if not response.success:
            self.notify(
                f'Failed to fetch watchers: {response.error}',
                severity='error',
                title=self.work_item.key,
            )
            return [self._watching_action_menu_item()]

        watchers = cast(WorkItemWatchers, response.result)
        self.work_item.watch_count = watchers.watch_count
        self.work_item.is_watching = watchers.is_watching
        watcher_items = [
            PopupMenuItem(
                id=f'watcher-{index}',
                title=user.display_name or user.account_id,
                payload=user,
            )
            for index, user in enumerate(watchers.watchers)
        ]
        items = [self._watching_action_menu_item(watchers.is_watching)]
        if watcher_items:
            items.append(self._watchers_menu_separator())
            items.extend(watcher_items)
        return items

    def _current_watching_action_menu_items(self) -> list[PopupMenuItem]:
        return [
            self._watching_action_menu_item(bool(self.work_item and self.work_item.is_watching))
        ]

    @staticmethod
    def _watching_action_menu_item(is_watching: bool = False) -> PopupMenuItem:
        return PopupMenuItem(
            id='stop-watching' if is_watching else 'start-watching',
            title='Stop Watching' if is_watching else 'Start Watching',
        )

    @staticmethod
    def _watchers_menu_separator() -> PopupMenuItem:
        return PopupMenuItem(id='watchers-separator', title='', separator=True)

    def _sync_flag_button(self, work_item: JiraWorkItem | None) -> None:
        if not self.is_mounted:
            return

        button = self.flag_button
        if work_item is None:
            button.label = UNFLAGGED_GLYPH
            button.disabled = True
            return

        is_flagged = self._current_work_item_flagged_state()
        button.label = FLAGGED_GLYPH if is_flagged else UNFLAGGED_GLYPH
        button.disabled = False

    def _current_work_item_flagged_state(self) -> bool:
        if self._flagged_state is not None:
            return self._flagged_state
        if not self.work_item:
            return False
        if self.work_item.flagged is not None:
            return self.work_item.flagged
        return self._work_item_is_flagged(self.work_item)

    async def _refresh_flag_button_state(self, work_item_key: str) -> None:
        self._sync_flag_button(self.work_item)
        try:
            application = cast('JiraApp', self.app)
            response = await application.api.get_work_item_flagged_state(work_item_key)
            if response.success and self.work_item and self.work_item.key == work_item_key:
                is_flagged = bool(response.result)
                self._flagged_state = is_flagged
                self.work_item.flagged = is_flagged
        except Exception:
            logger.debug('Failed to refresh flag button state', exc_info=True)

        if self.work_item and self.work_item.key == work_item_key:
            self._sync_flag_button(self.work_item)

    def _start_flag_button_state_refresh_if_needed(self, work_item: JiraWorkItem) -> None:
        if work_item.flagged is not None:
            return
        self.run_worker(self._refresh_flag_button_state(work_item.key), exclusive=False)

    @staticmethod
    def _work_item_is_flagged(
        work_item: JiraWorkItem, flagged_field_key: str | None = None
    ) -> bool:
        if not flagged_field_key:
            flagged_field = APIController.get_work_item_flagged_field(work_item)
            if not flagged_field:
                return False
            flagged_field_key = flagged_field[0]

        if not flagged_field_key:
            return False

        field_value = work_item.get_additional_field_value(flagged_field_key)
        if field_value is None:
            field_value = work_item.get_custom_field_value(flagged_field_key)
        if isinstance(field_value, list):
            return any(FieldEditing._flagged_value_matches(option) for option in field_value)
        return FieldEditing._flagged_value_matches(field_value)

    @staticmethod
    def _flagged_value_matches(value: Any) -> bool:
        if isinstance(value, dict):
            return str(value.get('value', '')).casefold() == FLAGGED_FIELD_VALUE.casefold()
        return str(value or '').casefold() == FLAGGED_FIELD_VALUE.casefold()

    async def _discard_pending_changes_locally(self) -> None:
        if not self.work_item:
            return

        self._suspend_pending_change_tracking()
        try:
            if self._status_has_pending_change():
                self._reset_status_selection()

            for widget in self._iter_dirty_update_widgets():
                await self._reset_widget_to_original_value(widget)

            self.has_pending_changes = False
            self._update_all_field_labels_styling()
            self._schedule_field_spacing_refresh()
        finally:
            self._resume_pending_change_tracking()

    def _status_has_pending_change(self) -> bool:
        status_selector = self.maybe_work_item_status_selector
        return (
            status_selector is not None
            and status_selector.selection is not None
            and self.work_item is not None
            and self.work_item.status is not None
            and status_selector.selected_status_id != self.work_item.status.id
        )

    def _reset_status_selection(self) -> None:
        if not self.work_item or not self.work_item.status:
            return
        self._set_status_selector_options(
            status_name=self.work_item.status.name,
            status_id=self.work_item.status.id,
        )

    def _iter_dirty_update_widgets(self) -> list[Widget]:
        widgets: list[Widget] = []

        for widget in (
            self.priority_selector,
            self.assignee_selector,
            self.work_item_due_date_field,
            self.work_item_labels_widget,
            self.work_item_components_widget,
            self.work_item_affects_version_widget,
            self.work_item_fix_version_widget,
            self.work_item_story_points_widget,
            self.sprint_picker_widget,
        ):
            if getattr(widget, 'update_enabled', True) and getattr(
                widget, 'value_has_changed', False
            ):
                widgets.append(widget)

        for wrapper in self._iter_dynamic_field_wrappers():
            if not wrapper.update_enabled or not wrapper.value_has_changed:
                continue
            if wrapper.widget is None:
                continue
            widgets.append(wrapper.widget)

        return widgets

    async def _reset_widget_to_original_value(self, widget: Widget) -> None:
        if isinstance(widget, DateInput):
            widget.set_original_value(widget.original_value)
            return

        if isinstance(widget, DateTimeInput):
            widget.value = widget.original_value or ''
            return

        if isinstance(widget, NumericInput):
            widget.value = '' if widget.original_value is None else str(widget.original_value)
            return

        if isinstance(widget, (TextInput, URL)):
            widget.value = widget.original_value or ''
            return

        if isinstance(widget, (SelectionWidget, UserPicker, UserSelectionInput)):
            if isinstance(widget, UserPicker):
                self._reset_user_selection_widget(widget)
                widget.set_pending_user(widget.original_value, None)
            elif isinstance(widget, UserSelectionInput):
                self._reset_user_selection_widget(widget)
            else:
                widget.value = widget.original_value if widget.original_value else Select.NULL
            return

        if isinstance(widget, (MultiSelect, WorkItemLabels)):
            await widget.update_options(
                options=list(widget._name_to_id.items()),
                original_value=widget.original_value,
                field_supports_update=widget.update_enabled,
            )

    @staticmethod
    def _reset_user_selection_widget(widget: UserPicker | UserSelectionInput) -> None:
        widget.value = widget.original_value if widget.original_value else UNASSIGNED_VALUE
        widget.prompt = next(
            (
                label
                for label, value in getattr(widget, '_options', [])
                if value == widget.original_value
            ),
            'Unassigned',
        )
