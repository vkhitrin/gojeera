from typing import Any

from textual.widgets import Select

from gojeera.utils.data import fields
from gojeera.utils.data.fields import FieldMode as SelectionFieldMode
from gojeera.widgets.selection.vim_select import VimSelect


class SelectionWidget(VimSelect, fields.BaseField, fields.BaseUpdateField):
    """
    Selection widget.
    """

    DEFAULT_CSS = """
    SelectionWidget {
        width: 100%;
    }
    """

    def __init__(
        self,
        mode: SelectionFieldMode,
        field_id: str,
        options: list[tuple[str, str]],
        title: str | None = None,
        required: bool = False,
        initial_value: Any = Select.NULL,
        original_value: str | None = None,
        field_supports_update: bool = True,
        allow_blank: bool = True,
        prompt: str | None = None,
        value_key: str | None = 'id',
    ):
        self.value_key = value_key
        display_prompt = prompt or ''
        select_value = original_value if mode == SelectionFieldMode.UPDATE else initial_value
        if select_value is None:
            select_value = Select.NULL

        super().__init__(
            options=options,
            prompt=display_prompt,
            id=field_id,
            allow_blank=allow_blank,
            value=select_value,
            compact=True,
            type_to_search=True,
        )

        fields.configure_select_field_for_mode(
            self,
            mode=mode,
            field_id=field_id,
            title=title,
            required=required,
            original_value=original_value,
            field_supports_update=field_supports_update,
        )

    def set_update_options(
        self,
        options: list[tuple[str, str]],
        original_value: str | None,
        *,
        allow_blank: bool,
    ) -> None:
        """Reset a reused picker without auto-selecting a value for an empty Jira field."""
        fields.require_update_mode(self.mode, 'set_update_options()')
        # Textual uses this flag when rebuilding the legal values in set_options.
        # A field may have become required after an older item was created.
        self._allow_blank = allow_blank or original_value is None
        self._original_value = original_value
        self.set_options(options)
        self.value = original_value or Select.NULL

    def get_value_for_update(self) -> dict | str | None:
        fields.require_update_mode(self.mode, 'get_value_for_update()')
        if self.value_key is None:
            return fields.normalized_selection_value(self.value)
        return fields.selection_update_payload(self.selection, self.value_key)

    def get_value_for_create(self) -> dict | str | None:
        fields.require_create_mode(self.mode, 'get_value_for_create()')
        if self.value_key is None:
            return fields.normalized_selection_value(self.value)
        if self.value and self.value != Select.NULL:
            return {self.value_key: self.value}
        return None

    @property
    def value_has_changed(self) -> bool:
        fields.require_update_mode(self.mode, 'value_has_changed')
        return fields.optional_selection_value_has_changed(
            original_value=self.original_value,
            current_value=self.selection,
        )
