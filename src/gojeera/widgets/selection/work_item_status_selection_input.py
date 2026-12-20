from textual.widgets import Select

from gojeera.widgets.selection.vim_select import VimSelect


class WorkItemStatusSelectionInput(VimSelect):
    DEFAULT_CSS = """
    WorkItemStatusSelectionInput {
        width: 100%;
    }
    """

    WIDGET_ID = 'jira-work-item-status-selector'

    def __init__(self, status_id: str, name: str, transitions: list[tuple[str, str, str]] | None):
        super().__init__(
            options=self._transition_options(transitions),
            prompt=name,
            name='work_item_status',
            id=self.WIDGET_ID,
            type_to_search=True,
            compact=True,
            classes='jira-selector',
            allow_blank=True,
            value=Select.NULL,
        )
        self.original_value = status_id

    def _transition_options(
        self, transitions: list[tuple[str, str, str]] | None
    ) -> list[tuple[str, str]]:
        self._transition_status_ids = {
            transition_id: target for _, transition_id, target in transitions or []
        }
        return [(label, transition_id) for label, transition_id, _ in transitions or []]

    @property
    def selected_status_id(self) -> str | None:
        if transition_id := self.selection:
            return self._transition_status_ids.get(transition_id, transition_id)
        return None

    def clear_transitions(self) -> None:
        self._transition_status_ids.clear()

    def sync_status(self, status_id: str, name: str) -> None:
        self.original_value = status_id
        if self.prompt != name:
            self.prompt = name

    def set_status_options(
        self, status_id: str, name: str, transitions: list[tuple[str, str, str]] | None
    ) -> None:
        self.set_options(self._transition_options(transitions))
        self.sync_status(status_id, name)
        self.value = Select.NULL
