import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Select

from gojeera.utils.data.fields import FieldMode
from gojeera.widgets.selection.async_selection import AsyncSelectionWidget


class SelectionTestApp(App):
    """Exercise the widget without Jira services or application-specific state."""

    def __init__(self, picker: AsyncSelectionWidget):
        super().__init__()
        self.picker = picker

    def compose(self) -> ComposeResult:
        yield self.picker


@pytest.mark.asyncio
async def test_async_options_preserve_in_flight_choice_and_original_value():
    ready = asyncio.Event()

    async def load_options():
        await ready.wait()
        return [('Available', 'available')]

    picker = AsyncSelectionWidget(
        mode=FieldMode.UPDATE,
        field_id='category',
        options=[('Original', 'original'), ('Pending', 'pending'), ('Stale', 'stale')],
        original_value='original',
        option_loader=load_options,
    )
    app = SelectionTestApp(picker)
    async with app.run_test():
        picker.value = 'pending'
        ready.set()
        await app.workers.wait_for_complete()
        assert picker.value == 'pending'
        assert picker.value_has_changed
        assert picker.get_value_for_update() == {'id': 'pending'}
        assert ('Available', 'available') in picker._options
        assert ('Original', 'original') in picker._options
        assert ('Stale', 'stale') not in picker._options
        picker.value = picker.original_value
        assert not picker.value_has_changed


@pytest.mark.asyncio
async def test_async_options_report_loader_failure_and_allow_retry(monkeypatch):
    loader = AsyncMock(side_effect=[RuntimeError('Unavailable'), [('Remote', 'remote')]])
    picker = AsyncSelectionWidget(
        mode=FieldMode.UPDATE,
        field_id='category',
        title='Category',
        options=[('Original', 'original')],
        original_value='original',
        option_loader=loader,
    )
    notification = Mock()
    monkeypatch.setattr(picker, 'notify', notification)
    app = SelectionTestApp(picker)
    async with app.run_test():
        await app.workers.wait_for_complete()
        notification.assert_called_once_with(
            'Unavailable', title='Category options', severity='error'
        )
        assert picker.value == 'original'
        assert not picker.value_has_changed

        picker.refresh_options()
        await app.workers.wait_for_complete()
        assert ('Remote', 'remote') in picker._options
        assert picker.value == 'original'
        assert not picker.value_has_changed


@pytest.mark.asyncio
async def test_async_options_preserve_empty_selection_and_scalar_payload():
    picker = AsyncSelectionWidget(
        mode=FieldMode.CREATE,
        field_id='category',
        options=[],
        option_loader=AsyncMock(return_value=[('Remote', 'remote')]),
        value_key=None,
    )
    app = SelectionTestApp(picker)
    async with app.run_test():
        await app.workers.wait_for_complete()
        assert picker.value is Select.NULL
        picker.value = 'remote'
        assert picker.get_value_for_create() == 'remote'
