from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from textual import work
from textual.widgets import Select

from gojeera.utils.data.fields import normalized_selection_value
from gojeera.widgets.selection.selection import SelectionWidget


class AsyncSelectionWidget(SelectionWidget):
    """Single-select field with an injected asynchronous source of label/value options."""

    def __init__(
        self,
        *,
        option_loader: Callable[[], Awaitable[Sequence[tuple[str, str]]]],
        **kwargs: Any,
    ):
        self._option_loader = option_loader
        super().__init__(**kwargs)

    def ensure_option(self, label: str, value: str) -> None:
        """Keep a current value available even when it is missing from the option source."""
        if any(option_value == value for _, option_value in self._options):
            return
        options = [
            (str(option_label), option_value)
            for option_label, option_value in self._options
            if option_value is not Select.NULL
        ]
        options.append((label, value))
        self.replace_options(options)

    def on_mount(self) -> None:
        self.refresh_options()

    @work(exclusive=True)
    async def refresh_options(self) -> None:
        try:
            options = list(await self._option_loader())
        except Exception as error:
            self.notify(
                str(error) or 'Unable to load options.',
                title=f'{self.label_text} options',
                severity='error',
            )
            return

        # Read selection after loading so choices made during the request survive.
        selection = normalized_selection_value(self.value)
        preserved_values = {selection, getattr(self, '_original_value', None)}
        available_values = {value for _, value in options}
        for label, value in self._options:
            if (
                isinstance(value, str)
                and value in preserved_values
                and value not in available_values
            ):
                options.append((str(label), value))
                available_values.add(value)
        self.replace_options(options, selection=selection)
