import asyncio
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING, cast

from dateutil import parser
from textual import on, work
from textual.containers import VerticalGroup
from textual.widget import Widget
from textual.widgets import Button
from textual.widgets._select import SelectOverlay

from gojeera.components.widgets_factory_utils import (
    DynamicFieldWrapper,
    build_dynamic_widgets,
    build_field_tooltip,
)
from gojeera.components.work_item.work_item_description import WorkItemInfoContainer
from gojeera.internal.jira.controller import APIControllerResponse
from gojeera.internal.jira.fields import (
    get_parent_relation_field_ids_from_editmeta,
    get_sprint_field_id_from_editmeta,
    is_epic_work_item_type,
    is_parent_relation_field_name,
)
from gojeera.internal.models.exceptions import UpdateWorkItemException, ValidationError
from gojeera.internal.models.jira import (
    JiraUser,
)
from gojeera.internal.models.updates import (
    work_item_assignee_has_changed,
    work_item_priority_has_changed,
)
from gojeera.internal.models.work_items import JiraWorkItem, PaginatedJiraWorklog
from gojeera.internal.store.config import CONFIGURATION
from gojeera.internal.styling.status_color import map_jira_status_color_to_textual
from gojeera.utils.data.fields import FieldMode
from gojeera.utils.data.mappings import get_nested
from gojeera.widgets.selection.multi_select import MultiSelect, extract_sprint_entries
from gojeera.widgets.selection.user_picker import UserPicker
from gojeera.widgets.selection.user_selection_input import UNASSIGNED_VALUE

if TYPE_CHECKING:
    from gojeera.app import JiraApp

from gojeera.components.work_item.field_editing import FieldEditing
from gojeera.components.work_item.field_layout import (
    DYNAMIC_FIELD_MOUNT_BATCH_SIZE,
    SPRINT_OPTIONS_MEMORY_TTL_SECONDS,
    FieldRowSlot,
    ReadOnlyDynamicFieldRow,
    WorkItemManualUpdateFieldKeys,
    WorkItemUnsupportedUpdateFieldKeys,
    WorkItemUpdated,
    format_custom_field_value,
    logger,
)

__all__ = ['WorkItemFields', 'WorkItemUpdated']


class WorkItemFields(FieldEditing):
    """Load work item fields and coordinate saving changes."""

    _assignable_users: list[JiraUser] | None = None

    async def on_mount(self) -> None:
        self.fields_stack.display = False
        self.preview_widget.styles.opacity = 0
        self.content_container.styles.opacity = 0
        if self.work_item is not None:
            self.watch_work_item(self.work_item)
        else:
            self._sync_flag_button(None)
            self._sync_watchers_action(None)

    def action_view_worklog(self) -> None:
        if self.work_item:
            self.run_worker(self._open_worklog_screen_if_logs_exist())

    async def _open_worklog_screen_if_logs_exist(self) -> None:
        from gojeera.components.screens.editing.work_item_work_log_screen import (
            WorkItemWorkLogScreen,
        )

        if not self.work_item:
            return

        response: APIControllerResponse = await cast('JiraApp', self.app).api.get_work_item_worklog(
            self.work_item.key, limit=1
        )

        if not response.success:
            self.notify(
                f'Unable to load work logs: {response.error}',
                severity='error',
                title=self.work_item.key,
            )
            return

        initial_page = (
            response.result if isinstance(response.result, PaginatedJiraWorklog) else None
        )
        if initial_page is None or not initial_page.logs:
            self.notify(
                'Work item has no work logs',
                severity='warning',
                title=self.work_item.key,
            )
            return

        current_remaining_estimate = None
        if self.work_item.time_tracking:
            current_remaining_estimate = self.work_item.time_tracking.remaining_estimate

        self.app.push_screen(
            WorkItemWorkLogScreen(
                self.work_item.key,
                current_remaining_estimate,
                initial_page=initial_page,
            ),
            self._handle_worklog_screen_dismissal,
        )

    def action_log_work(self) -> None:
        from gojeera.components.screens.editing.work_log_screen import LogWorkScreen

        if self.work_item:
            current_remaining_estimate = None
            if self.work_item.time_tracking:
                current_remaining_estimate = self.work_item.time_tracking.remaining_estimate
            self.app.push_screen(
                LogWorkScreen(
                    work_item_key=self.work_item.key,
                    mode='new',
                    current_remaining_estimate=current_remaining_estimate,
                    started=datetime.now(tz=UTC).astimezone().strftime('%Y-%m-%d %H:%M'),
                ),
                self._request_adding_worklog,
            )

    def _handle_worklog_screen_dismissal(self, response: dict | None = None) -> None:
        if response and (response.get('work_logs_deleted') or response.get('work_logs_updated')):
            self.run_worker(self._refresh_work_item_fields())

    async def _update_work_item_field_values(
        self,
        updated_work_item: JiraWorkItem,
        changed_fields: set[str] | None = None,
        *,
        submitted_assignee: str | None = None,
    ) -> None:
        current = self.work_item
        if not self._form_available or current is None:
            return

        self._loading_form = True
        try:
            current.__dict__.update(updated_work_item.__dict__)
            editable_fields = self._determine_editable_fields(updated_work_item)
            refresh_all = changed_fields is None or 'status' in changed_fields

            with self.app.batch_update():
                if refresh_all or self._field_changed(changed_fields, 'status'):
                    if updated_work_item.resolution_date:
                        self.work_item_resolution_date_field.value = datetime.strftime(
                            updated_work_item.resolution_date, '%Y-%m-%d %H:%M'
                        )
                        self.resolution_date_container.display = True
                    else:
                        self.work_item_resolution_date_field.value = ''
                        self.resolution_date_container.display = False

                    if updated_work_item.resolution:
                        self.work_item_resolution_field.value = updated_work_item.resolution
                        self.resolution_field_container.display = True
                    else:
                        self.work_item_resolution_field.value = ''
                        self.resolution_field_container.display = False

                if updated_work_item.updated:
                    self.work_item_last_update_date_field.value = datetime.strftime(
                        updated_work_item.updated, '%Y-%m-%d %H:%M'
                    )

                if refresh_all or self._field_changed(
                    changed_fields, self.priority_selector.jira_field_key
                ):
                    self._setup_priority_selector(updated_work_item)

                if refresh_all or self._field_changed(changed_fields, 'status'):
                    if updated_work_item.status:
                        self._set_status_selector_options(
                            status_name=updated_work_item.status.name,
                            status_id=updated_work_item.status.id,
                        )

                if refresh_all or self._field_changed(
                    changed_fields, self.work_item_due_date_field.jira_field_key
                ):
                    self.work_item_due_date_field.set_original_value(
                        updated_work_item.display_due_date
                    )
                    self.work_item_due_date_field.update_enabled = editable_fields.get(
                        self.work_item_due_date_field.jira_field_key, True
                    )

                if refresh_all or self._field_changed(changed_fields, 'timetracking', 'status'):
                    self._setup_time_tracking(updated_work_item)

            setup_tasks = []

            if refresh_all or self._field_changed(changed_fields, 'status'):
                setup_tasks.append(
                    self._retrieve_applicable_status_codes(
                        updated_work_item.key,
                        updated_work_item.status.name if updated_work_item.status else None,
                        updated_work_item.status.id if updated_work_item.status else None,
                    )
                )

            if refresh_all or self._field_changed(
                changed_fields, self.assignee_selector.jira_field_key, 'status'
            ):
                setup_tasks.append(
                    self._retrieve_users_assignable_to_work_item(
                        updated_work_item.key,
                        updated_work_item.assignee,
                        editable_fields.get(self.assignee_selector.jira_field_key),
                        submitted_assignee=submitted_assignee,
                    )
                )

            if refresh_all or self._field_changed(
                changed_fields, self.work_item_labels_widget.jira_field_key
            ):
                setup_tasks.append(self._setup_labels_field(updated_work_item, editable_fields))

            if refresh_all or self._field_changed(
                changed_fields, self.work_item_components_widget.jira_field_key
            ):
                setup_tasks.append(self._setup_components_field(updated_work_item, editable_fields))

            if refresh_all or self._field_changed(
                changed_fields, self.work_item_affects_version_widget.jira_field_key
            ):
                setup_tasks.append(
                    self._setup_affects_version_field(updated_work_item, editable_fields)
                )

            if refresh_all or self._field_changed(
                changed_fields, self.work_item_fix_version_widget.jira_field_key
            ):
                setup_tasks.append(
                    self._setup_fix_version_field(updated_work_item, editable_fields)
                )

            if refresh_all or self._field_changed(
                changed_fields, self.work_item_story_points_widget.jira_field_key
            ):
                setup_tasks.append(
                    self._setup_story_points_field(updated_work_item, editable_fields)
                )

            if refresh_all or self._field_changed(
                changed_fields, self.sprint_picker_widget.jira_field_key
            ):
                setup_tasks.append(self._setup_sprint_field(updated_work_item, editable_fields))

            if CONFIGURATION.get().enable_updating_additional_fields:
                setup_tasks.append(
                    self._update_dynamic_widgets_values(
                        updated_work_item,
                        editable_fields,
                        None if refresh_all else changed_fields,
                    )
                )

            await asyncio.gather(*setup_tasks)
            if not self._form_available or self.work_item is not current:
                return

            if CONFIGURATION.get().enable_updating_additional_fields and refresh_all:
                self.run_worker(
                    self._populate_user_picker_widgets(updated_work_item, editable_fields),
                    exclusive=False,
                )

            self._update_static_field_tooltips(updated_work_item)
            self._update_dynamic_field_tooltips(updated_work_item)
            self._start_field_descriptions_loading()
            self.has_pending_changes = False
            self._update_all_field_labels_styling()
            self._schedule_field_spacing_refresh()
        finally:
            self._loading_form = False

    async def _reload_work_item(self, work_item_key: str) -> JiraWorkItem | None:
        application = cast('JiraApp', self.app)
        response = await application.api.get_work_item(work_item_id_or_key=work_item_key)
        if not response.success or not response.result or not response.result.work_items:
            return None
        item = response.result.work_items[0]
        return item if item.key == work_item_key else None

    async def _refresh_work_item_fields(self) -> None:
        current = self.work_item
        if not current or not current.key:
            return
        updated = await self._reload_work_item(current.key)
        if updated and self.work_item is current:
            await self._update_work_item_field_values(updated)
            self.post_message(WorkItemUpdated(updated))

    def _request_adding_worklog(self, data: dict | None) -> None:
        if not data:
            return

        time_spent = data.get('time_spent')
        started = data.get('started')

        if not time_spent or not started:
            self.notify(
                'Missing required fields for logging work', severity='error', title='Worklog'
            )
            return

        self.run_worker(
            self._add_worklog(
                time_spent=time_spent,
                time_remaining=data.get('time_remaining'),
                description=data.get('description'),
                started=started,
                current_remaining_estimate=data.get('current_remaining_estimate'),
            )
        )

    async def _add_worklog(
        self,
        time_spent: str,
        started: str,
        time_remaining: str | None = None,
        description: str | None = None,
        current_remaining_estimate: str | None = None,
    ) -> None:
        item = self.work_item
        if not item or not item.key:
            return
        work_item_key = item.key

        if not time_spent:
            self.notify(
                'You need to provide the time spent on the task to log work', title=work_item_key
            )
        else:
            if not started:
                self.notify(
                    'Start date/time is required for logging work',
                    severity='error',
                    title=work_item_key,
                )
                return

            try:
                parsed_started = parser.parse(f'{started}Z')
            except (ValueError, parser.ParserError) as e:
                self.notify(
                    f'Invalid start date/time format: {e}', severity='error', title=work_item_key
                )
                return

            application = cast('JiraApp', self.app)
            response: APIControllerResponse = await application.api.add_work_item_worklog(
                work_item_key_or_id=work_item_key,
                started=parsed_started,
                time_spent=time_spent,
                time_remaining=time_remaining,
                comment=description,
                current_remaining_estimate=current_remaining_estimate,
            )
            if response.success:
                self.notify('Work logged successfully', title=work_item_key)

                if self.work_item is item:
                    await self._refresh_work_item_fields()
            else:
                self.notify(
                    f'Failed to log work for the item: {response.error}',
                    severity='error',
                    title=work_item_key,
                )
            return

    def action_save_work_item(self) -> None:
        if self._save_in_progress:
            return

        self._save_in_progress = True
        self._update_pending_changes_footer()
        self._save_work_item()

    @on(Button.Pressed, '#work-item-fields-pending-changes-button')
    def handle_pending_changes_button_pressed(self) -> None:
        self.action_save_work_item()

    @work(exclusive=False, group='save-work-item')
    async def _save_work_item(self) -> None:
        if not self.work_item or not self.work_item.key:
            self._save_in_progress = False
            return
        current = self.work_item
        work_item_key = current.key

        try:
            if (
                self.priority_selector.update_enabled
                and self.work_item.priority
                and work_item_priority_has_changed(
                    self.work_item.priority, self.priority_selector.selection
                )
                and self.priority_selector.selection is None
            ):
                self.notify(
                    'Unsetting the priority of this work item is not possible',
                    severity='warning',
                    title=work_item_key,
                )
                return

            payload: dict = self._build_payload_for_update()

            status_selector = self.maybe_work_item_status_selector
            transition_id = (
                status_selector.selection
                if status_selector
                and current.status
                and status_selector.selected_status_id != current.status.id
                else None
            )
            if not payload and not transition_id:
                return

            submitted_assignee = self.assignee_selector.selection or UNASSIGNED_VALUE
            # Some users can assign issues even when Jira omits Assignee from
            # the edit screen. Keep ordinary edits in a single update whenever possible.
            separate_assignment = 'assignee_account_id' in payload and 'assignee' not in (
                self.work_item.get_edit_metadata() or {}
            )
            account_id = payload.pop('assignee_account_id') if separate_assignment else None
            assignment_failed = False
            application = cast('JiraApp', self.app)
            work_item_updated_successfully = False
            work_item_transitioned_successfully = False
            if payload:
                try:
                    response: APIControllerResponse = await application.api.update_work_item(
                        self.work_item, payload
                    )
                except UpdateWorkItemException as e:
                    self.notify(
                        f'An error occurred while trying to update the item: {e}',
                        severity='error',
                        title=work_item_key,
                    )
                except ValidationError as e:
                    self.notify(
                        f'Data validation error: {e}',
                        severity='error',
                        title=work_item_key,
                    )
                except Exception as e:
                    self.notify(
                        f'An unknown error occurred while trying to update the item: {e}',
                        severity='error',
                        title=work_item_key,
                    )
                else:
                    if response.success:
                        work_item_updated_successfully = True
                    else:
                        error_msg = response.error if response.error else 'Unknown error'
                        self.notify(
                            'The work item was not updated.',
                            severity='error',
                            title=work_item_key,
                        )
                        self.notify(
                            error_msg,
                            severity='error',
                            title=work_item_key,
                        )

                if not work_item_updated_successfully and (
                    separate_assignment or 'assignee_account_id' in payload
                ):
                    return

            if separate_assignment:
                if self.work_item is not current:
                    return
                response = await application.api.assign_work_item(work_item_key, account_id)
                if response.success:
                    payload = {**payload, 'assignee_account_id': account_id}
                    work_item_updated_successfully = True
                else:
                    assignment_failed = True
                    prefix = 'Other fields were saved. ' if work_item_updated_successfully else ''
                    self.notify(
                        f'{prefix}Assignee was not changed. {response.error or "Check Jira permissions."}',
                        severity='error',
                        title=work_item_key,
                    )

            if self.work_item is not current:
                return
            if transition_id and not assignment_failed:
                response = await application.api.transition_work_item_status(
                    work_item_key, transition_id
                )
                if not response.success:
                    self.notify(
                        f'Failed to transition the work item to a different status: {response.error}',
                        severity='error',
                        title=work_item_key,
                    )
                else:
                    work_item_transitioned_successfully = True

            if not (work_item_updated_successfully or work_item_transitioned_successfully):
                return
            if self.work_item is not current:
                return

            updated = await self._reload_work_item(work_item_key)
            if self.work_item is not current:
                return
            if updated is None:
                self.notify(
                    'Jira accepted changes but the work item could not be reloaded. Check it before retrying.',
                    severity='warning',
                    title=work_item_key,
                )
                return

            changed_fields = self._normalize_changed_fields(
                payload, work_item_transitioned_successfully
            )
            await self._update_work_item_field_values(
                updated, changed_fields, submitted_assignee=submitted_assignee
            )
            self.post_message(WorkItemUpdated(updated))
            # Failed operations and edits made during the save may still be pending.
            self._schedule_pending_changes_indicator_update()
            if assignment_failed:
                return
            if 'assignee_account_id' in payload and work_item_assignee_has_changed(
                updated.assignee, payload['assignee_account_id']
            ):
                self.notify(
                    'The reloaded Assignee differs from your selection. Check the work item before retrying.',
                    severity='warning',
                    title=work_item_key,
                )
                return
            self._notify_work_item_save_success(
                work_item_key=work_item_key,
                work_item_updated_successfully=work_item_updated_successfully,
                work_item_transitioned_successfully=work_item_transitioned_successfully,
                transitioned_status_name=updated.status.name if updated.status else None,
            )
        finally:
            self._save_in_progress = False
            if self._form_available:
                self._update_pending_changes_footer()
                if self.has_pending_changes:
                    self.pending_changes_button.disabled = False

    @staticmethod
    def _determine_editable_fields(work_item: JiraWorkItem) -> dict:
        work_item_edit_metadata: dict | None = work_item.edit_meta
        if not work_item_edit_metadata:
            return {}

        if not (fields := work_item_edit_metadata.get('fields', {})):
            return {}

        editable_fields: dict[str, bool] = {}

        for field_id in (
            'summary',
            'duedate',
            'priority',
            'parent',
            'assignee',
            'labels',
            'components',
            'versions',
            'fixVersions',
        ):
            if metadata := fields.get(field_id):
                locked_parent = (
                    field_id == 'parent'
                    and work_item.work_item_type is not None
                    and work_item.work_item_type.hierarchy_level == 1
                )
                # The editmeta map already identifies each built-in field.
                # Jira need not repeat that ID in a nested "key" property.
                editable_fields[field_id] = not locked_parent and 'set' in (
                    metadata.get('operations') or ()
                )

        for field_id, field_meta in fields.items():
            if field_id.startswith('customfield_') and field_id not in editable_fields:
                editable_fields[field_id] = 'set' in (field_meta.get('operations') or ())

        return editable_fields

    @staticmethod
    def _generate_assignable_users_for_dropdown(
        users: list[JiraUser] | None = None,
        current_assignee: JiraUser | None = None,
        default_assignable_users: list[tuple[str, str]] | None = None,
    ) -> list[tuple[str, str]]:
        assignable_users: set[str] = set()
        selectable_users: list[tuple[str, str]] = []
        for user in users or []:
            if user.account_id:
                selectable_users.append((user.display_name or user.account_id, user.account_id))
                assignable_users.add(user.account_id)

        if not selectable_users and default_assignable_users:
            selectable_users = list(default_assignable_users)
            for selectable_user in selectable_users:
                assignable_users.add(selectable_user[1])

        current = FieldEditing._get_current_assignee_option(current_assignee)
        if current and current[1] not in assignable_users:
            selectable_users.append(current)

        return selectable_users

    def _disable_status_selector(
        self,
        *,
        current_status_name: str | None,
        current_status_id: str | None,
    ) -> None:
        self._update_status_selector_state(
            current_status_name=current_status_name,
            current_status_id=current_status_id,
            disabled=True,
        )

    def _update_status_selector_state(
        self,
        *,
        current_status_name: str | None,
        current_status_id: str | None,
        disabled: bool | None = None,
        clear_transition_status_ids: bool = False,
    ) -> None:
        with self.app.batch_update():
            self._set_status_selector_state(
                current_status_name=current_status_name,
                current_status_id=current_status_id,
            )
            if status_selector := self.maybe_work_item_status_selector:
                if clear_transition_status_ids:
                    status_selector.clear_transitions()
                status_selector.disabled = (
                    disabled
                    if disabled is not None
                    else not (current_status_name and current_status_id)
                )

    def _disable_sprint_picker(
        self,
        *,
        current_sprints: list[tuple[str, str]],
    ) -> None:
        self.sprint_picker_widget.update_enabled = False
        self.sprint_picker_widget.disabled = True
        self.sprint_field_container.display = True
        self.sprint_picker_widget.set_options_state(
            {
                'options': self._ensure_current_sprint_options(
                    [],
                    current_sprints=current_sprints,
                ),
                'selection': [sprint_id for _name, sprint_id in current_sprints],
                'field_supports_update': False,
            }
        )
        self.sprint_picker_widget.loading = False

    async def _retrieve_users_assignable_to_work_item(
        self,
        work_item_key: str,
        current_assignee: JiraUser | None = None,
        field_is_editable: bool | None = None,
        *,
        submitted_assignee: str | None = None,
    ) -> None:
        application = cast('JiraApp', self.app)

        item = self._current_work_item_for_key(work_item_key)
        if item is None:
            return
        separate_assignment = 'assignee' not in (item.get_edit_metadata() or {})
        lookup = application.api.search_users_assignable_to_work_item(work_item_key=work_item_key)
        if separate_assignment:
            response, denied = await asyncio.gather(
                lookup, application.api.validate_assignment_permissions(work_item_key)
            )
            field_is_editable = denied is None
        else:
            response = await lookup

        if self._current_work_item_for_key(work_item_key) is not item:
            return

        self.assignee_field_container.display = (
            not separate_assignment or bool(field_is_editable) or current_assignee is not None
        )
        # Reuse this response for custom user pickers on the same form.
        self._assignable_users = response.result if response.success else None
        selectable_users: list[tuple[str, str]] = self._generate_assignable_users_for_dropdown(
            self._assignable_users,
            current_assignee,
            self.available_users,
        )

        selection = self.assignee_selector.selection or UNASSIGNED_VALUE
        self._apply_assignable_users_options(
            selectable_users,
            current_assignee=current_assignee,
            field_is_editable=field_is_editable,
        )
        if (
            submitted_assignee is not None
            and selection != submitted_assignee
            and self.assignee_selector.update_enabled
            and (not selection or any(value == selection for _, value in selectable_users))
        ):
            self.assignee_selector.value = selection

    async def _retrieve_applicable_status_codes(
        self,
        work_item_key: str,
        current_status_name: str | None = None,
        current_status_id: str | None = None,
    ) -> None:
        item = self._current_work_item_for_key(work_item_key)
        if item is None:
            return
        application = cast('JiraApp', self.app)
        response: APIControllerResponse = await application.api.transitions(work_item_key)
        if self._current_work_item_for_key(work_item_key) is not item:
            return

        if not response.success or not response.result:
            # No transitions available - disable the selector to make it read-only
            self._disable_status_selector(
                current_status_name=current_status_name,
                current_status_id=current_status_id,
            )
        else:
            transitions: list = response.result
            if not transitions:
                # Empty transitions list - disable the selector
                self._disable_status_selector(
                    current_status_name=current_status_name,
                    current_status_id=current_status_id,
                )
            else:
                # Has transitions - enable and populate the dropdown selector
                allowed_status_options = []
                for transition in transitions:
                    if transition.to_state:
                        bg_color = map_jira_status_color_to_textual(
                            transition.to_state.status_category_color, for_background=True
                        )
                        text_color_type = bg_color.replace('-muted', '')

                        colored_status = f'[$text-{text_color_type} bold on ${bg_color}] {transition.to_state.name} [/]'
                        display_name = f'{transition.name} → {colored_status}'
                        allowed_status_options.append(
                            (display_name, str(transition.id), str(transition.to_state.id))
                        )

                allowed_status_options = sorted(allowed_status_options, key=lambda x: str(x[0]))
                with self.app.batch_update():
                    if current_status_name and current_status_id:
                        status_selector = self._set_status_selector_options(
                            status_name=current_status_name,
                            status_id=current_status_id,
                            transitions=allowed_status_options,
                        )
                        status_selector.disabled = False

    def _apply_assignable_users_options(
        self,
        selectable_users: list[tuple[str, str]],
        current_assignee: JiraUser | None = None,
        field_is_editable: bool | None = None,
    ) -> None:
        current_option = self._get_current_assignee_option(current_assignee)

        if selectable_users:
            with self.app.batch_update():
                self.assignee_selector.set_options(selectable_users)
                if current_assignee and current_assignee.account_id:
                    self._update_assignee_selection(current_assignee.account_id)
                    if display_name := self._get_user_display_name(current_assignee):
                        self.assignee_selector.prompt = display_name
                else:
                    self.assignee_selector.value = UNASSIGNED_VALUE
                    self.assignee_selector.original_value = None
                    self.assignee_selector.prompt = 'Unassigned'
                self.assignee_selector.update_enabled = bool(field_is_editable)
            return

        with self.app.batch_update():
            if current_option and current_assignee and current_assignee.account_id:
                self.assignee_selector.set_options([current_option])
                self._update_assignee_selection(current_assignee.account_id)
                self.assignee_selector.prompt = current_option[0]
                self.assignee_selector.update_enabled = bool(field_is_editable)
            else:
                self.assignee_selector.set_options([])
                self.assignee_selector.value = UNASSIGNED_VALUE
                self.assignee_selector.original_value = None
                self.assignee_selector.prompt = 'Unassigned'
                self.assignee_selector.update_enabled = False

    def _prefill_status_selector(
        self,
        current_status_name: str | None = None,
        current_status_id: str | None = None,
    ) -> None:
        self._update_status_selector_state(
            current_status_name=current_status_name,
            current_status_id=current_status_id,
            clear_transition_status_ids=True,
        )

    def _set_status_selector_state(
        self,
        *,
        current_status_name: str | None,
        current_status_id: str | None,
    ) -> None:
        if current_status_name and current_status_id:
            self._set_status_selector_options(
                status_name=current_status_name,
                status_id=current_status_id,
            )
            return

        if status_selector := self.maybe_work_item_status_selector:
            status_selector.disabled = True

    def watch_work_item(self, work_item: JiraWorkItem | None) -> None:
        if not self.is_mounted:
            return

        self._assignable_users = None
        if self._current_loading_worker is not None:
            self._current_loading_worker.cancel()
            self._current_loading_worker = None
        if self._dynamic_loading_worker is not None:
            self._dynamic_loading_worker.cancel()
            self._dynamic_loading_worker = None
        if self._assignee_refresh_worker is not None:
            self._assignee_refresh_worker.cancel()
            self._assignee_refresh_worker = None
        if self._status_refresh_worker is not None:
            self._status_refresh_worker.cancel()
            self._status_refresh_worker = None
        if self._user_picker_population_worker is not None:
            self._user_picker_population_worker.cancel()
            self._user_picker_population_worker = None
        if self._deferred_adf_mount_worker is not None:
            self._deferred_adf_mount_worker.cancel()
            self._deferred_adf_mount_worker = None
        if self._deferred_fields_start_timer is not None:
            self._deferred_fields_start_timer.stop()
            self._deferred_fields_start_timer = None
        if self._field_metadata_timer is not None:
            self._field_metadata_timer.stop()
            self._field_metadata_timer = None
        self._pending_work_item_key_for_deferred_load = None

        if not work_item:
            self._sync_flag_button(None)
            self._sync_watchers_action(None)
            self._flagged_state = None
            self.preview_widget.set_work_item(None)
            self.fields_stack.display = False
            self.preview_widget.styles.opacity = 0
            self.content_container.styles.opacity = 0
            self._set_dynamic_fields_section_visibility(False)
            self.dynamic_fields_widgets_container.display = False
            self._set_preview_overlay_visible(False)

            self.clear_form = True

            self.has_pending_changes = False
            return

        self._update_layout_mode()
        self.is_loading = True
        self._flagged_state = work_item.flagged
        self._sync_flag_button(work_item)
        self._sync_watchers_action(work_item)
        self._start_flag_button_state_refresh_if_needed(work_item)
        self._set_preview_overlay_visible(True)
        self.preview_widget.set_work_item(work_item, self._field_names_by_id)

        self._pending_work_item_key_for_deferred_load = work_item.key
        self.call_after_refresh(
            self._signal_fields_widget_ready_for_handoff,
            work_item.key,
            reveal_fields=True,
        )

    def _complete_preview_handoff(self, work_item_key: str) -> None:
        if self._current_work_item_for_key(work_item_key) is None:
            return
        self._set_preview_overlay_visible(False)

    def _current_work_item_for_key(self, work_item_key: str) -> JiraWorkItem | None:
        current_work_item = self.work_item
        if (
            not self._form_available
            or current_work_item is None
            or current_work_item.key != work_item_key
        ):
            return None
        return current_work_item

    def _signal_fields_widget_ready_for_handoff(
        self, work_item_key: str, *, reveal_fields: bool = False
    ) -> None:
        if self._current_work_item_for_key(work_item_key) is None:
            return

        if reveal_fields:
            self._complete_preview_handoff(work_item_key)

        try:
            info_container = self.screen.query_one(WorkItemInfoContainer)
            info_container.signal_fields_widget_ready()
        except Exception as e:
            self.app.log.error(f'Failed to signal info container ready: {e}')

    def _signal_full_fields_ready(self, work_item_key: str) -> None:
        if self._current_work_item_for_key(work_item_key) is None:
            return

        self._complete_preview_handoff(work_item_key)
        self._signal_fields_widget_ready_for_handoff(work_item_key)

    def _finish_fields_load(self, work_item_key: str) -> bool:
        if self._current_work_item_for_key(work_item_key) is None:
            return False

        self._setup_jump_mode()
        self._refresh_field_spacing()
        self._loading_form = False
        if self.is_loading:
            self.is_loading = False
        self._signal_full_fields_ready(work_item_key)
        return True

    def _start_populate_work_item_fields_worker(self, work_item_key: str) -> None:
        if (current_work_item := self._current_work_item_for_key(work_item_key)) is None:
            return
        if self._current_loading_worker is not None:
            return
        self._current_loading_worker = self.run_worker(
            self._populate_work_item_fields(current_work_item), exclusive=True
        )

    def start_deferred_fields_after_handoff(self) -> None:
        work_item_key = self._pending_work_item_key_for_deferred_load
        current_work_item = self.work_item
        if (
            work_item_key is None
            or current_work_item is None
            or current_work_item.key != work_item_key
        ):
            return

        self._pending_work_item_key_for_deferred_load = None
        self._set_dynamic_fields_section_visibility(False)
        self.dynamic_fields_widgets_container.display = False
        if self._deferred_fields_start_timer is not None:
            self._deferred_fields_start_timer.stop()
        self._deferred_fields_start_timer = self.set_timer(
            self.DEFERRED_FIELDS_START_DELAY_S,
            lambda: self._start_deferred_fields_after_delay(work_item_key),
        )

    def _start_deferred_fields_after_delay(self, work_item_key: str) -> None:
        self._deferred_fields_start_timer = None
        if self._current_work_item_for_key(work_item_key) is None:
            return
        self.call_after_refresh(self._start_populate_work_item_fields_worker, work_item_key)

    def _start_populate_dynamic_work_item_fields_worker(
        self,
        work_item_key: str,
        editable_fields: dict,
    ) -> None:
        if self._current_work_item_for_key(work_item_key) is None:
            return
        if self._dynamic_loading_worker is not None:
            return
        self.call_after_refresh(
            self._run_populate_dynamic_work_item_fields_worker,
            work_item_key,
            editable_fields,
        )

    def _run_populate_dynamic_work_item_fields_worker(
        self,
        work_item_key: str,
        editable_fields: dict,
    ) -> None:
        if (current_work_item := self._current_work_item_for_key(work_item_key)) is None:
            return
        if self._dynamic_loading_worker is not None:
            return
        self._dynamic_loading_worker = self.run_worker(
            self._populate_dynamic_work_item_fields(current_work_item, editable_fields),
            exclusive=False,
        )

    async def _populate_work_item_fields(self, work_item: JiraWorkItem) -> None:
        work_item_key = work_item.key

        self._loading_form = True
        await asyncio.sleep(0)
        if self._current_work_item_for_key(work_item_key) is not work_item:
            return

        editable_fields: dict = self._determine_editable_fields(work_item)
        edit_meta_fields = work_item.edit_meta.get('fields', {}) if work_item.edit_meta else {}
        self._apply_static_schema_visibility(edit_meta_fields, work_item)
        self._sync_flag_button(work_item)

        async_setup_tasks = []

        if work_item.key:
            self._prefill_status_selector(
                work_item.status.name if work_item.status else None,
                work_item.status.id if work_item.status else None,
            )
            prefilled_users = self._generate_assignable_users_for_dropdown(
                None,
                work_item.assignee,
                self.available_users,
            )
            self._apply_assignable_users_options(
                prefilled_users,
                current_assignee=work_item.assignee,
                field_is_editable=editable_fields.get(self.assignee_selector.jira_field_key),
            )

            async_setup_tasks.append(
                self._retrieve_applicable_status_codes(
                    work_item.key,
                    work_item.status.name if work_item.status else None,
                    work_item.status.id if work_item.status else None,
                )
            )
            async_setup_tasks.append(
                self._retrieve_users_assignable_to_work_item(
                    work_item.key,
                    work_item.assignee,
                    editable_fields.get(self.assignee_selector.jira_field_key),
                )
            )

            if not self.work_item or self.work_item.key != work_item_key:
                return

        with self.app.batch_update():
            if work_item.resolution_date:
                self.work_item_resolution_date_field.value = datetime.strftime(
                    work_item.resolution_date, '%Y-%m-%d %H:%M'
                )
                self.resolution_date_container.display = True
            else:
                self.work_item_resolution_date_field.value = ''
                self.resolution_date_container.display = False

            if work_item.resolution:
                self.work_item_resolution_field.value = work_item.resolution
                self.resolution_field_container.display = True
            else:
                self.work_item_resolution_field.value = ''
                self.resolution_field_container.display = False
            if work_item.updated:
                self.work_item_last_update_date_field.value = datetime.strftime(
                    work_item.updated, '%Y-%m-%d %H:%M'
                )
            if reporter := work_item.reporter:
                self.reporter_field.value = reporter.display_name
            else:
                self.reporter_field.value = ''
            if work_item.created:
                self.work_item_created_date_field.value = datetime.strftime(
                    work_item.created, '%Y-%m-%d %H:%M'
                )

            self.work_item_due_date_field.set_original_value(work_item.display_due_date)
            self.work_item_due_date_field.update_enabled = editable_fields.get(
                self.work_item_due_date_field.jira_field_key, False
            )

            self._setup_priority_selector(work_item)

            self._setup_time_tracking(work_item)

        setup_tasks = [
            self._setup_labels_field(work_item, editable_fields),
            self._setup_components_field(work_item, editable_fields),
            self._setup_affects_version_field(work_item, editable_fields),
            self._setup_fix_version_field(work_item, editable_fields),
            self._setup_story_points_field(work_item, editable_fields),
        ]
        setup_tasks.extend(async_setup_tasks)
        await asyncio.gather(*setup_tasks)
        if self._current_work_item_for_key(work_item_key) is not work_item:
            return
        self._update_static_field_tooltips(work_item)
        self._current_loading_worker = None

        with self.app.batch_update():
            self.has_pending_changes = False

            self._update_all_field_labels_styling()

        status_name = work_item.status.name if work_item and work_item.status else None
        status_id = work_item.status.id if work_item and work_item.status else None

        if status_name and status_id:
            self.work_item_status_selector.sync_status(status_id, status_name)

        if self.has_pending_changes:
            self.has_pending_changes = False

        if CONFIGURATION.get().enable_updating_additional_fields:
            self._set_dynamic_fields_section_visibility(False)
            self.dynamic_fields_widgets_container.display = False
            self._start_populate_dynamic_work_item_fields_worker(
                work_item_key,
                editable_fields,
            )
        else:
            self._set_dynamic_fields_section_visibility(False)
            self.dynamic_fields_widgets_container.display = False
            self._finish_fields_load(work_item_key)
            self._start_field_descriptions_loading()

    async def _populate_dynamic_work_item_fields(
        self,
        work_item: JiraWorkItem,
        editable_fields: dict,
    ) -> None:
        work_item_key = work_item.key
        await self._add_dynamic_fields_widgets(work_item, editable_fields)

        if not self.work_item or self.work_item.key != work_item_key:
            return

        await self._setup_sprint_field(work_item, editable_fields)

        if not self.work_item or self.work_item.key != work_item_key:
            return

        self._update_dynamic_field_tooltips(work_item)
        self._start_field_descriptions_loading()
        if self.work_item is None or self.work_item.key != work_item_key:
            return

        self._sync_dynamic_fields_section_visibility()
        if self.has_pending_changes:
            self.has_pending_changes = False
        self._dynamic_loading_worker = None
        if not self._finish_fields_load(work_item_key):
            return
        self._user_picker_population_worker = self.run_worker(
            self._populate_user_picker_widgets_deferred(work_item_key, editable_fields),
            exclusive=False,
        )

    async def _add_dynamic_fields_widgets(
        self, work_item: JiraWorkItem, editable_fields: dict
    ) -> bool:
        config = CONFIGURATION.get()

        ignore_filter_ids = config.update_additional_fields_ignore_ids

        skip_fields = set()
        skip_fields.update(field.value for field in WorkItemManualUpdateFieldKeys)
        skip_fields.update(field.value for field in WorkItemUnsupportedUpdateFieldKeys)

        if ignore_filter_ids:
            skip_fields.update(ignore_filter_ids)

        edit_meta_fields = work_item.edit_meta.get('fields', {}) if work_item.edit_meta else {}
        skip_fields.update(get_parent_relation_field_ids_from_editmeta(edit_meta_fields))

        sprint_field_id = get_sprint_field_id_from_editmeta(edit_meta_fields)
        if sprint_field_id:
            skip_fields.add(sprint_field_id)

        # When editmeta is null, create read-only widgets for custom fields with values
        if not edit_meta_fields and work_item.custom_fields:
            await self._ensure_field_metadata_loaded()

            readonly_fields: list[tuple[str, str, str, str | None]] = []
            rows: list[Widget] = []
            for field_id, field_value in work_item.custom_fields.items():
                if field_value is None or field_id in skip_fields:
                    continue

                # Use field name if available, otherwise fall back to field ID
                field_label = ' '.join(str(self._field_names_by_id.get(field_id, field_id)).split())
                if is_parent_relation_field_name(field_label):
                    continue

                display_value = format_custom_field_value(field_value)
                if not display_value:
                    continue

                field_tooltip = build_field_tooltip(
                    {
                        'fieldId': field_id,
                        'description': self._field_descriptions_by_id.get(field_id),
                        'schema': {'custom': ''},
                    }
                )
                readonly_fields.append((field_id, field_label, display_value, field_tooltip))
                rows.append(
                    ReadOnlyDynamicFieldRow(
                        field_label=field_label,
                        display_value=display_value,
                        field_tooltip=field_tooltip,
                    )
                )

            readonly_signature = self._build_readonly_dynamic_fields_signature(readonly_fields)
            if (
                readonly_signature == self._dynamic_fields_signature
                and await self._update_readonly_dynamic_fields(readonly_fields)
            ):
                self.dynamic_fields_widgets_container.display = bool(readonly_fields)
                self._sync_dynamic_fields_section_visibility()
                self._schedule_field_spacing_refresh()
                return False

            self._dynamic_fields_signature = readonly_signature if readonly_fields else None
            self._invalidate_dynamic_field_wrapper_cache()
            self.dynamic_fields_widgets_container.display = False
            await self.dynamic_fields_widgets_container.remove_children()

            if rows:
                with self.app.batch_update():
                    await self._mount_dynamic_rows(
                        self.dynamic_fields_widgets_container,
                        rows,
                    )
                    self.dynamic_fields_widgets_container.display = True
            else:
                self.dynamic_fields_widgets_container.display = False
            self._sync_dynamic_fields_section_visibility()
            self._schedule_field_spacing_refresh()
            return True

        # Normal path: editmeta is available, build editable widgets
        fields_data, current_values, dynamic_fields_signature = await asyncio.to_thread(
            self._prepare_editable_dynamic_fields_payload,
            work_item,
            skip_fields,
            dict(self._field_descriptions_by_id),
        )
        signature_matches = dynamic_fields_signature == self._dynamic_fields_signature
        wrapper_count = len(self._iter_dynamic_field_wrappers())

        if signature_matches and wrapper_count:
            with self.app.batch_update():
                self.dynamic_fields_widgets_container.display = True

            self._refresh_dynamic_widget_metadata(fields_data)
            await self._update_dynamic_widgets_values(work_item, editable_fields)
            self._sync_dynamic_fields_section_visibility()
            self._schedule_field_spacing_refresh()
            return False

        dynamic_widgets = await asyncio.to_thread(
            build_dynamic_widgets,
            FieldMode.UPDATE,
            fields_data,
            current_values,
            skip_fields,
        )

        self._invalidate_dynamic_field_wrapper_cache()
        self.dynamic_fields_widgets_container.display = False
        await self.dynamic_fields_widgets_container.remove_children()
        self._dynamic_fields_signature = dynamic_fields_signature if dynamic_widgets else None

        if dynamic_widgets:
            adf_textarea_widgets = [
                w
                for w in dynamic_widgets
                if isinstance(w, DynamicFieldWrapper)
                and getattr(w, 'widget_class', None)
                and getattr(getattr(w, 'widget_class', None), '__name__', None)
                == 'ADFTextAreaWidget'
            ]
            other_widgets = [
                w
                for w in dynamic_widgets
                if not (
                    isinstance(w, DynamicFieldWrapper)
                    and getattr(w, 'widget_class', None)
                    and getattr(getattr(w, 'widget_class', None), '__name__', None)
                    == 'ADFTextAreaWidget'
                )
            ]
            await self._mount_dynamic_rows_chunked(
                self.dynamic_fields_widgets_container,
                other_widgets,
            )
            with self.app.batch_update():
                self.dynamic_fields_widgets_container.display = bool(
                    other_widgets or adf_textarea_widgets
                )
                self._sync_dynamic_fields_section_visibility()
            if adf_textarea_widgets:
                self._deferred_adf_mount_worker = self.run_worker(
                    self._mount_deferred_adf_widgets(work_item.key, adf_textarea_widgets),
                    exclusive=False,
                )
        else:
            self.dynamic_fields_widgets_container.display = False
            self._sync_dynamic_fields_section_visibility()
        self._schedule_field_spacing_refresh()
        return True

    async def _mount_dynamic_rows(
        self, container: VerticalGroup, rows: list[Widget | ReadOnlyDynamicFieldRow]
    ) -> list[Widget | ReadOnlyDynamicFieldRow]:
        self._apply_dynamic_row_spacing_classes(rows)
        await container.mount(*rows)
        return rows

    async def _mount_dynamic_rows_chunked(
        self,
        container: VerticalGroup,
        rows: list[Widget | ReadOnlyDynamicFieldRow],
        chunk_size: int = DYNAMIC_FIELD_MOUNT_BATCH_SIZE,
    ) -> list[Widget | ReadOnlyDynamicFieldRow]:
        if not rows:
            return []

        self._apply_dynamic_row_spacing_classes(rows)

        if len(rows) <= chunk_size:
            with self.app.batch_update():
                await container.mount(*rows)
            return rows

        for chunk_start in range(0, len(rows), chunk_size):
            chunk_end = chunk_start + chunk_size
            chunk_rows = rows[chunk_start:chunk_end]
            with self.app.batch_update():
                await container.mount(*chunk_rows)
            if chunk_end < len(rows):
                await asyncio.sleep(0)
        return rows

    @staticmethod
    def _apply_dynamic_row_spacing_classes(rows: list[Widget | ReadOnlyDynamicFieldRow]) -> None:
        for index, row in enumerate(rows):
            if index > 0:
                row.add_class('dynamic-row-spaced')
            else:
                row.remove_class('dynamic-row-spaced')

    async def _populate_user_picker_widgets_deferred(
        self,
        work_item_key: str,
        editable_fields: dict,
    ) -> None:
        try:
            self._suspend_pending_change_tracking()
            current_work_item = self.work_item
            if current_work_item is None or current_work_item.key != work_item_key:
                return

            await self._populate_user_picker_widgets(current_work_item, editable_fields)

            if self.work_item is None or self.work_item.key != work_item_key:
                return

            self._setup_jump_mode()
            self._schedule_field_spacing_refresh()
        finally:
            self._resume_pending_change_tracking()
            self._user_picker_population_worker = None

    async def _mount_deferred_adf_widgets(
        self,
        work_item_key: str,
        adf_widgets: list[DynamicFieldWrapper],
    ) -> None:
        try:
            if not adf_widgets:
                return

            current_work_item = self.work_item
            if current_work_item is None or current_work_item.key != work_item_key:
                return

            for row in adf_widgets:
                row.materialize()
            self._apply_dynamic_row_spacing_classes(
                list(self.dynamic_fields_widgets_container.children) + adf_widgets
            )

            with self.app.batch_update():
                await self.dynamic_fields_widgets_container.mount(*adf_widgets)
            self.dynamic_fields_widgets_container.display = True
            self._sync_dynamic_fields_section_visibility()
            self._invalidate_dynamic_field_wrapper_cache()
            self._update_all_field_labels_styling()
            self._setup_jump_mode()
            self._schedule_field_spacing_refresh()
        finally:
            self._deferred_adf_mount_worker = None

    async def _populate_user_picker_widgets(
        self, work_item: JiraWorkItem, editable_fields: dict
    ) -> None:
        # Yield once so newly mounted dynamic widgets can complete their compose cycle.
        await asyncio.sleep(0)

        if self._current_work_item_for_key(work_item.key) is None:
            return

        for user_picker in self.dynamic_fields_widgets_container.query(UserPicker):
            max_retries = 10
            for _ in range(max_retries):
                try:
                    user_picker.query_one(SelectOverlay)
                    break
                except Exception:
                    await asyncio.sleep(0.05)
            else:
                continue

            current_user_value = user_picker.pending_value
            current_user_display_name = user_picker.pending_display_name
            field_editable = editable_fields.get(user_picker.jira_field_key)

            selectable_users: list[tuple[str, str]] = self._generate_assignable_users_for_dropdown(
                self._assignable_users,
                None,
                self.available_users,
            )

            if selectable_users:
                if current_user_value:
                    if all(value != current_user_value for _, value in selectable_users):
                        selectable_users.append(
                            (current_user_display_name or current_user_value, current_user_value)
                        )

                user_picker.set_user_options_state(
                    selectable_users,
                    selection=current_user_value,
                    update_enabled=bool(field_editable) if field_editable is not None else False,
                )
            else:
                if current_user_value:
                    user_picker.set_user_options_state(
                        [(current_user_display_name or current_user_value, current_user_value)],
                        selection=current_user_value,
                        update_enabled=bool(field_editable)
                        if field_editable is not None
                        else False,
                    )
                else:
                    user_picker.set_user_options_state(
                        [],
                        selection=None,
                        update_enabled=False,
                    )

    async def _setup_labels_field(self, work_item: JiraWorkItem, editable_fields: dict) -> None:
        if not work_item.edit_meta:
            self.work_item_labels_widget.update_enabled = False
            self.labels_field_container.display = False
            return

        labels_field_meta = get_nested(work_item.edit_meta, 'fields', 'labels')
        if not labels_field_meta:
            self.work_item_labels_widget.update_enabled = False
            self.labels_field_container.display = False
            return

        current_labels = work_item.labels or []
        field_is_required = labels_field_meta.get('required', False)

        field_can_be_updated = editable_fields.get('labels', False)

        if not current_labels and not field_can_be_updated:
            self.work_item_labels_widget.update_enabled = False
            self.labels_field_container.display = False
            return

        self.work_item_labels_widget.required = field_is_required
        self.labels_field_container.display = True
        self.work_item_labels_widget.update_enabled = field_can_be_updated

        await self.work_item_labels_widget.set_labels(current_labels)

    async def _setup_components_field(self, work_item: JiraWorkItem, editable_fields: dict) -> None:
        if not work_item.edit_meta:
            self.work_item_components_widget.update_enabled = False
            self.components_field_container.display = False
            return

        components_field_meta = get_nested(work_item.edit_meta, 'fields', 'components')
        if not components_field_meta:
            self.work_item_components_widget.update_enabled = False
            self.components_field_container.display = False
            return

        allowed_values = components_field_meta.get('allowedValues', [])

        if allowed_values:
            options = [(v.get('name', ''), v.get('id', '')) for v in allowed_values]

            current_ids = []
            if work_item.components:
                current_ids = [comp.id for comp in work_item.components]

            field_can_be_updated = editable_fields.get('components', False)

            if not current_ids and not field_can_be_updated:
                self.work_item_components_widget.update_enabled = False
                self.components_field_container.display = False
                return

            self.components_field_container.display = True
            await self.work_item_components_widget.update_options(
                options=options,
                original_value=current_ids,
                field_supports_update=field_can_be_updated,
            )
        else:
            field_can_be_updated = editable_fields.get('components', False)

            current_ids = []
            if work_item.components:
                current_ids = [comp.id for comp in work_item.components]

            if not current_ids and not field_can_be_updated:
                self.work_item_components_widget.update_enabled = False
                self.components_field_container.display = False
                return

            self.components_field_container.display = True
            self.work_item_components_widget.update_enabled = False

            if current_ids:
                await self.work_item_components_widget.update_options(
                    options=[],
                    original_value=current_ids,
                    field_supports_update=False,
                )

    @staticmethod
    def _work_item_version_ids(work_item: JiraWorkItem, field_name: str) -> list[str]:
        current_ids: list[str] = []
        if not work_item.additional_fields or field_name not in work_item.additional_fields:
            return current_ids

        versions = work_item.additional_fields.get(field_name, [])
        if not versions:
            return current_ids

        for version in versions:
            if isinstance(version, dict) and 'id' in version:
                current_ids.append(version['id'])
            elif hasattr(version, 'id'):
                current_ids.append(version.id)  # pyright: ignore[reportAttributeAccessIssue]
        return current_ids

    @staticmethod
    def _hide_version_field(widget: MultiSelect, container: FieldRowSlot) -> None:
        widget.update_enabled = False
        container.display = False

    async def _setup_affects_version_field(
        self, work_item: JiraWorkItem, editable_fields: dict
    ) -> None:
        if not work_item.edit_meta:
            self._hide_version_field(
                self.work_item_affects_version_widget, self.affects_version_field_container
            )
            return

        versions_field_meta = get_nested(work_item.edit_meta, 'fields', 'versions')
        if not versions_field_meta:
            self._hide_version_field(
                self.work_item_affects_version_widget, self.affects_version_field_container
            )
            return

        allowed_values = versions_field_meta.get('allowedValues', [])
        current_ids = self._work_item_version_ids(work_item, 'versions')
        field_can_be_updated = editable_fields.get('versions', False)

        if not current_ids and not field_can_be_updated:
            self._hide_version_field(
                self.work_item_affects_version_widget, self.affects_version_field_container
            )
            return

        if not self.work_item_affects_version_widget.is_mounted:
            await self.static_fields_widgets_container.mount(self.work_item_affects_version_widget)

        self.affects_version_field_container.display = True

        if allowed_values:
            options = [(v.get('name', ''), v.get('id', '')) for v in allowed_values]
            await self.work_item_affects_version_widget.update_options(
                options=options,
                original_value=current_ids,
                field_supports_update=field_can_be_updated,
            )
        else:
            self.work_item_affects_version_widget.update_enabled = False

            if current_ids:
                await self.work_item_affects_version_widget.update_options(
                    options=[],
                    original_value=current_ids,
                    field_supports_update=False,
                )

    async def _setup_fix_version_field(
        self, work_item: JiraWorkItem, editable_fields: dict
    ) -> None:
        if not work_item.edit_meta:
            self._hide_version_field(
                self.work_item_fix_version_widget, self.fix_version_field_container
            )
            return

        fix_versions_field_meta = get_nested(work_item.edit_meta, 'fields', 'fixVersions')
        if not fix_versions_field_meta:
            self._hide_version_field(
                self.work_item_fix_version_widget, self.fix_version_field_container
            )
            return

        allowed_values = fix_versions_field_meta.get('allowedValues', [])
        current_ids = self._work_item_version_ids(work_item, 'fixVersions')
        field_can_be_updated = editable_fields.get('fixVersions', False)

        if not current_ids and not field_can_be_updated:
            self._hide_version_field(
                self.work_item_fix_version_widget, self.fix_version_field_container
            )
            return

        if allowed_values:
            options = [(v.get('name', ''), v.get('id', '')) for v in allowed_values]

            self.fix_version_field_container.display = True
            await self.work_item_fix_version_widget.update_options(
                options=options,
                original_value=current_ids,
                field_supports_update=field_can_be_updated,
            )
        else:
            self.fix_version_field_container.display = True
            self.work_item_fix_version_widget.update_enabled = False

            if current_ids:
                await self.work_item_fix_version_widget.update_options(
                    options=[],
                    original_value=current_ids,
                    field_supports_update=False,
                )

    async def _setup_story_points_field(
        self, work_item: JiraWorkItem, editable_fields: dict | None
    ) -> None:
        def clear_story_points_widget() -> None:
            if self.work_item_story_points_widget.value:
                self.work_item_story_points_widget.value = ''
            self.work_item_story_points_widget._original_value = None

        if not editable_fields:
            clear_story_points_widget()
            self.work_item_story_points_widget.update_enabled = False
            self.story_points_field_container.display = False
            return

        story_points_field_id = None
        story_points_value = None

        story_points_field_meta = None

        if not work_item.edit_meta or 'fields' not in work_item.edit_meta:
            clear_story_points_widget()
            self.work_item_story_points_widget.update_enabled = False
            self.story_points_field_container.display = False
            return

        for field_id, field_meta in work_item.edit_meta.get('fields', {}).items():
            field_name = field_meta.get('name', '').lower()
            if 'story points' in field_name or 'storypoints' in field_name:
                story_points_field_id = field_id
                story_points_field_meta = field_meta

                if work_item.custom_fields and field_id in work_item.custom_fields:
                    story_points_value = work_item.custom_fields.get(field_id)
                break

        if story_points_field_id and story_points_field_meta:
            field_can_be_updated = editable_fields.get(story_points_field_id, False)

            if story_points_value is None and not field_can_be_updated:
                clear_story_points_widget()
                self.work_item_story_points_widget.update_enabled = False
                self.story_points_field_container.display = False
                return

            self.story_points_field_container.display = True

            if story_points_value is not None:
                float_value = float(story_points_value)
                str_value = str(float_value)

                self.work_item_story_points_widget._original_value = float_value

                if self.work_item_story_points_widget.value != str_value:
                    self.work_item_story_points_widget.value = str_value

            else:
                if self.work_item_story_points_widget.value:
                    self.work_item_story_points_widget.value = ''
                self.work_item_story_points_widget._original_value = None

            self.work_item_story_points_widget.update_enabled = field_can_be_updated

            self.work_item_story_points_widget.jira_field_key = story_points_field_id

        else:
            clear_story_points_widget()
            self.work_item_story_points_widget.update_enabled = False
            self.story_points_field_container.display = False

    async def _setup_sprint_field(
        self, work_item: JiraWorkItem, _editable_fields: dict | None
    ) -> None:
        config = CONFIGURATION.get()
        edit_meta_fields = work_item.edit_meta.get('fields', {}) if work_item.edit_meta else {}
        sprint_field_id_from_meta = get_sprint_field_id_from_editmeta(edit_meta_fields)
        current_readonly_sprints = self._extract_current_sprint_entries(
            work_item, sprint_field_id_from_meta
        )

        if (
            not self.sprint_field_container.display
            and not current_readonly_sprints
            and not sprint_field_id_from_meta
        ):
            return

        def hide_sprint_field() -> None:
            self.sprint_picker_widget.loading = False
            self.sprint_picker_widget._original_value = None
            self.sprint_picker_widget.update_enabled = False
            self.sprint_picker_widget.disabled = True
            self.sprint_field_container.display = False

        def show_current_sprint_readonly(
            current_sprints: list[tuple[str, str]] | None = None,
        ) -> None:
            readonly_sprints = current_sprints or self._extract_current_sprint_entries(
                work_item, sprint_field_id_from_meta
            )
            if not readonly_sprints:
                hide_sprint_field()
                return
            self.sprint_picker_widget.loading = False
            self.sprint_picker_widget.disabled = True
            self.sprint_picker_widget.update_enabled = False
            self.sprint_field_container.display = True
            self.sprint_picker_widget.set_options_state(
                {
                    'options': readonly_sprints,
                    'selection': [sprint_id for _name, sprint_id in readonly_sprints],
                    'field_supports_update': False,
                }
            )
            self.sprint_picker_widget._original_value = [
                sprint_id for _name, sprint_id in readonly_sprints
            ] or None

        if not config.enable_sprint_selection:
            show_current_sprint_readonly()
            return

        parent_has_locked_sprint = bool(
            work_item.parent_work_item_key
        ) and not is_epic_work_item_type(work_item.parent_work_item_type)
        is_subtask_with_non_epic_parent = bool(
            work_item.work_item_type and work_item.work_item_type.subtask
        ) and not is_epic_work_item_type(work_item.parent_work_item_type)

        if parent_has_locked_sprint or is_subtask_with_non_epic_parent:
            show_current_sprint_readonly(current_readonly_sprints[-1:])
            return

        if not edit_meta_fields:
            hide_sprint_field()
            return

        sprint_field_id = sprint_field_id_from_meta

        if not sprint_field_id:
            hide_sprint_field()
            return

        current_sprints = self._extract_current_sprint_entries(work_item, sprint_field_id)
        current_sprint_ids = [sprint_id for _name, sprint_id in current_sprints]

        # Sprint is handled by the dedicated sprint selection flow rather than the
        # generic editable-fields gate. If the sprint field exists for this issue
        # and sprint selection is enabled, the widget should become editable.
        field_can_be_updated = True

        self.sprint_field_container.display = True
        self.sprint_picker_widget.loading = False
        self.sprint_picker_widget.jira_field_key = sprint_field_id
        self.sprint_picker_widget.update_enabled = field_can_be_updated
        self.sprint_picker_widget.disabled = not field_can_be_updated

        self.sprint_picker_widget._original_value = current_sprint_ids or None

        project_key = work_item.project.key if work_item.project else None

        if not project_key:
            show_current_sprint_readonly(current_sprints)
            return

        cached_sprint_entry = self._sprint_options_by_project.get(project_key)
        if cached_sprint_entry is not None and cached_sprint_entry[0] > monotonic():
            cached_sprints = cached_sprint_entry[1]
            self.sprint_picker_widget.loading = False
            self.sprint_picker_widget.set_options_state(
                {
                    'options': self._ensure_current_sprint_options(
                        cached_sprints,
                        current_sprints=current_sprints,
                    ),
                    'selection': current_sprint_ids,
                    'field_supports_update': field_can_be_updated,
                }
            )
            return
        self._sprint_options_by_project.pop(project_key, None)

        self.sprint_picker_widget.set_options_state(
            {
                'options': current_sprints,
                'selection': current_sprint_ids,
                'field_supports_update': field_can_be_updated,
            }
        )
        show_loading_state = not current_sprints
        if project_key in self._sprint_fetch_in_flight_projects:
            self.sprint_picker_widget.loading = show_loading_state
            return
        self.sprint_picker_widget.loading = show_loading_state
        self._sprint_fetch_in_flight_projects.add(project_key)
        self.run_worker(
            self._populate_static_sprint_picker(
                work_item_key=work_item.key,
                project_key=project_key,
                current_sprints=current_sprints,
            ),
            exclusive=False,
        )

    @staticmethod
    def _extract_current_sprint_entries(
        work_item: JiraWorkItem,
        sprint_field_id: str | None,
    ) -> list[tuple[str, str]]:
        if sprint_field_id:
            sprint_entries = extract_sprint_entries(
                work_item.get_custom_field_value(sprint_field_id)
            )
            if sprint_entries:
                return sprint_entries

        if work_item.sprint:
            return [(work_item.sprint.name, str(work_item.sprint.id))]

        return []

    @staticmethod
    def _ensure_current_sprint_options(
        sprint_options: list[tuple[str, str]],
        *,
        current_sprints: list[tuple[str, str]],
    ) -> list[tuple[str, str]]:
        if not current_sprints:
            return sprint_options

        existing_ids = {sprint_id for _name, sprint_id in sprint_options}
        missing_sprints = [
            (name, sprint_id)
            for name, sprint_id in current_sprints
            if sprint_id not in existing_ids
        ]
        if not missing_sprints:
            return sprint_options

        return [*missing_sprints, *sprint_options]

    async def _populate_static_sprint_picker(
        self,
        work_item_key: str,
        project_key: str,
        current_sprints: list[tuple[str, str]],
    ) -> None:

        try:
            application = cast('JiraApp', self.app)
            sprints_response = await application.api.get_sprints_for_project(project_key)

            if not self.work_item or self.work_item.key != work_item_key:
                return

            if not sprints_response.success:
                logger.warning(f'Failed to fetch sprints for project {project_key}')
                self._disable_sprint_picker(current_sprints=current_sprints)
                return

            sprint_results = sprints_response.result or []
            sprints_list = [(sprint.name, str(sprint.id)) for sprint in sprint_results]
            self._sprint_options_by_project[project_key] = (
                monotonic() + SPRINT_OPTIONS_MEMORY_TTL_SECONDS,
                sprints_list,
            )
            self.sprint_picker_widget.set_options_state(
                {
                    'options': self._ensure_current_sprint_options(
                        sprints_list,
                        current_sprints=current_sprints,
                    ),
                    'selection': [sprint_id for _name, sprint_id in current_sprints],
                    'field_supports_update': self.sprint_picker_widget.update_enabled,
                }
            )
            self.sprint_picker_widget.loading = False

        except Exception as e:
            logger.warning(f'Failed to fetch sprints for project {project_key}: {e}')
            if self.work_item and self.work_item.key == work_item_key:
                self._disable_sprint_picker(current_sprints=current_sprints)
        finally:
            self._sprint_fetch_in_flight_projects.discard(project_key)
