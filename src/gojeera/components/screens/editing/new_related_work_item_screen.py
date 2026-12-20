from typing import TYPE_CHECKING, cast

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.timer import Timer
from textual.widgets import Button, Input, Label, Select, Static
from textual.worker import Worker

from gojeera.internal.jira.controller import APIControllerResponse
from gojeera.internal.jira.reference import (
    lookup_work_item_for_reference,
    resolve_work_item_reference,
)
from gojeera.internal.models.jira import LinkWorkItemType
from gojeera.internal.models.work_items import JiraWorkItem
from gojeera.internal.store.config import CONFIGURATION
from gojeera.utils.ui.focus import defer_focus_first_available
from gojeera.widgets.layout import modal_components
from gojeera.widgets.layout.work_item_footer_details import WorkItemFooterDetails
from gojeera.widgets.selection.delayed_lookup import cancel_delayed_lookup, schedule_delayed_lookup

if TYPE_CHECKING:
    from gojeera.app import JiraApp


class LinkedWorkItemInputWidget(modal_components.ExtendedInput):
    def __init__(self):
        super().__init__(
            classes='required',
            type='text',
            placeholder='KEY or Browse URL',
            tooltip='Enter a work item key or Jira browse URL',
        )
        self.compact = True


class WorkItemLinkTypeSelector(modal_components.VimSelect):
    def __init__(self, items: list[tuple[str, str]]):
        super().__init__(
            options=items,
            prompt='Select a link type',
            name='work_item_link_types',
            type_to_search=True,
            compact=True,
        )
        self.valid_empty = False


class AddWorkItemRelationshipScreen(modal_components.ExtendedModalScreen[dict]):
    """A modal screen to allow the user to link work items."""

    def __init__(self, work_item_key: str | None = None):
        super().__init__()
        self.work_item_key = work_item_key
        self._modal_title: str = f'Link Work Items - Work Item: {self.work_item_key}'
        self._resolved_work_item: JiraWorkItem | None = None
        self._link_type_names: dict[str, str] = {}
        self._search_timer: Timer | None = None
        self._search_worker: Worker | None = None

    @property
    def relationship_type(self) -> WorkItemLinkTypeSelector:
        return self.query_one(WorkItemLinkTypeSelector)

    @property
    def linked_work_item_key(self) -> LinkedWorkItemInputWidget:
        return self.query_one(LinkedWorkItemInputWidget)

    @property
    def save_button(self) -> Button:
        return self.query_one('#add-link-button-save', expect_type=Button)

    def compose(self) -> ComposeResult:
        yield from self.compose_modal_jumper()
        with modal_components.VerticalSuppressClicks(id='modal_outer'):
            yield Static(self._modal_title, id='modal_title')
            with VerticalScroll(id='link-work-items-form', classes='modal-form modal-form--fields'):
                with Vertical():
                    link_type_label = Label('Link Type')
                    link_type_label.add_class('field_label')
                    yield link_type_label
                    yield WorkItemLinkTypeSelector([])
                    work_item_key_label = Label('Work Item')
                    work_item_key_label.add_class('field_label')
                    yield work_item_key_label
                    yield LinkedWorkItemInputWidget()
            with Horizontal(id='modal_footer', classes='modal-footer-spaced'):
                yield modal_components.build_modal_confirm_button(
                    Button,
                    button_id='add-link-button-save',
                    disabled=True,
                )
                yield modal_components.build_modal_cancel_button(
                    Button, button_id='add-link-button-quit'
                )
            yield WorkItemFooterDetails()
        yield modal_components.ExtendedFooter(show_command_palette=False)

    async def on_mount(self) -> None:
        self.run_worker(self.fetch_work_item_link_types())

        if CONFIGURATION.get().jumper.enabled:
            modal_components.set_jump_mode(self.relationship_type, 'focus')
            modal_components.set_jump_mode(self.linked_work_item_key, 'focus')

            modal_components.set_jump_mode(self.save_button, 'click')
            modal_components.set_jump_mode(self.query_one('#add-link-button-quit', Button), 'click')
        defer_focus_first_available(
            self,
            self.relationship_type,
            self.linked_work_item_key,
        )
        self._reset_validation_message()

    def _extract_work_item_key(self, value: str) -> str | None:
        return resolve_work_item_reference(value)

    def _update_save_button_state(self) -> None:
        self.save_button.disabled = not (
            self._resolved_work_item is not None and self.relationship_type.selection
        )

    def _set_searching_state(self, message: str) -> None:
        self._resolved_work_item = None
        self.work_item_footer_details.show_searching(message)
        self._update_save_button_state()

    def _set_not_found_state(self, message: str) -> None:
        self._resolved_work_item = None
        self.work_item_footer_details.show_not_found(message)
        self._update_save_button_state()

    def _set_resolved_work_item(self, work_item: JiraWorkItem) -> None:
        self._resolved_work_item = work_item
        summary = work_item.cleaned_summary(48)
        self.work_item_footer_details.show_resolved(summary)
        self._update_save_button_state()

    def _reset_validation_message(self) -> None:
        self._resolved_work_item = None
        self.work_item_footer_details.show_not_found()
        self._update_save_button_state()

    async def _lookup_work_item(self, work_item_key: str) -> None:
        app = cast('JiraApp', self.app)
        work_item = await lookup_work_item_for_reference(app.api, work_item_key)
        if work_item is None:
            self.call_after_refresh(lambda: self._set_not_found_state('Work item not found'))
            return

        self.call_after_refresh(lambda: self._set_resolved_work_item(work_item))

    def _schedule_lookup(self, value: str) -> None:
        self._search_timer, self._search_worker = cancel_delayed_lookup(
            self._search_timer,
            self._search_worker,
        )

        raw_value = value.strip() if value else ''
        if not raw_value:
            self.linked_work_item_key.remove_class('-invalid')
            self._reset_validation_message()
            return

        work_item_key = self._extract_work_item_key(raw_value)
        if work_item_key is None:
            self.linked_work_item_key.add_class('-invalid')
            self._set_not_found_state('Work item not found')
            return

        self.linked_work_item_key.remove_class('-invalid')
        self._set_searching_state('Looking up work item...')
        self._search_timer = schedule_delayed_lookup(
            self,
            lambda: self._lookup_work_item(work_item_key),
        )

    @on(Input.Changed, 'LinkedWorkItemInputWidget')
    def validate_change(self, _: Input.Changed):
        self._schedule_lookup(self.linked_work_item_key.value)

    @on(Select.Changed, 'WorkItemLinkTypeSelector')
    def validate_relationship(self):
        self._update_save_button_state()

    async def fetch_work_item_link_types(self) -> None:
        app = cast('JiraApp', self.app)
        response: APIControllerResponse = await app.api.work_item_link_types()
        if not response.success:
            self.notify(
                'Unable to fetch the types of supported links',
                title='Link Work Items',
                severity='error',
            )
            self.relationship_type.set_options([])
        else:
            link_type: LinkWorkItemType
            options: list[tuple[str, str]] = []
            for link_type in response.result or []:
                inward_value = f'{link_type.id}:inward'
                outward_value = f'{link_type.id}:outward'
                options.append((link_type.inward, inward_value))
                options.append((link_type.outward, outward_value))
                self._link_type_names[inward_value] = link_type.inward
                self._link_type_names[outward_value] = link_type.outward
            self.relationship_type.set_options(options)

    @on(Button.Pressed, '#add-link-button-save')
    def handle_save(self) -> None:
        selection = self.relationship_type.selection
        if not selection or self._resolved_work_item is None:
            return

        link_type_id, link_type = selection.split(':')
        self.dismiss(
            {
                'right_work_item_key': self._resolved_work_item.key,
                'right_work_item': self._resolved_work_item,
                'link_type': link_type,
                'link_type_id': link_type_id,
                'link_type_name': self._link_type_names.get(selection, ''),
            }
        )

    @on(Button.Pressed, '#add-link-button-quit')
    def handle_cancel(self) -> None:
        self.dismiss()
