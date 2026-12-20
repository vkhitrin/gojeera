from unittest.mock import Mock

import pytest
from textual.app import App, ComposeResult

from gojeera.utils.system.external_editor import ExternalEditorError, edit_text_in_external_editor
from gojeera.widgets.inputs.extended_input import ExtendedInput
from gojeera.widgets.markdown.extended_textarea import ExtendedTextArea


def test_edit_text_in_external_editor_rejects_invalid_editor_command(monkeypatch):
    monkeypatch.setenv('EDITOR', '"')

    with pytest.raises(ExternalEditorError, match='Invalid external editor command'):
        edit_text_in_external_editor('hello')


@pytest.mark.parametrize(
    ('widget_type', 'suffix'),
    [(ExtendedInput, '.txt'), (ExtendedTextArea, '.gojeera.md')],
)
async def test_ctrl_g_opens_external_editor(widget_type, suffix, monkeypatch):
    editor = Mock(return_value='edited')
    monkeypatch.setattr(widget_type, 'run_external_editor', editor)

    class EditorApp(App):
        def compose(self) -> ComposeResult:
            yield widget_type('draft')

    async with EditorApp().run_test() as pilot:
        pilot.app.query_one(widget_type).focus()
        await pilot.press('ctrl+g')
        editor.assert_called_once_with('draft', suffix=suffix)
