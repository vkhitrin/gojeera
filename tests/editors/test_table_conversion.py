"""Regression checks for Jira table edits and rendering."""

import pytest

from gojeera.utils.markdown.adf_helpers import convert_adf_to_markdown, text_to_adf
from tests.editors.test_adf_to_markdown import (
    build_adf_doc,
    build_paragraph,
    build_row,
    build_text_node,
)


@pytest.mark.parametrize(
    'literal',
    ['# heading', '> quote', '---', '1. start', '- pending', '* example', '***', '1) First'],
)
def test_literal_list_item_is_not_reparsed_as_block_markup(literal):
    row = build_row('d', 'Before')
    item = {'type': 'listItem', 'content': [build_paragraph(build_text_node(literal))]}
    row['content'][0]['content'] = [{'type': 'bulletList', 'content': [item]}]
    doc = build_adf_doc({'type': 'table', 'content': [row]})
    assert text_to_adf(convert_adf_to_markdown(doc), track_warnings=True) == (doc, [])


def test_formatted_merge_survives_marker_spacing_and_splits_on_edit():
    row = build_row('d', 'Title')
    row['content'][0]['attrs'] = {'colspan': 2, 'colwidth': [120, 200], 'background': '#ffebe6'}
    attrs = {'layout': 'wide', 'isNumberColumnEnabled': True}
    doc = build_adf_doc({'type': 'table', 'attrs': attrs, 'content': [row]})
    markdown = convert_adf_to_markdown(doc).replace('--><!--', '-->  <!--')
    assert text_to_adf(markdown, track_warnings=True) == (doc, [])

    edited = markdown.replace('Title |  |', 'Title | New |')
    expected = build_row('dd', 'Title', 'New')
    for cell, width in zip(expected['content'], [120, 200], strict=True):
        cell['attrs'] = {'background': '#ffebe6', 'colwidth': [width]}
    result = build_adf_doc({'type': 'table', 'attrs': attrs, 'content': [expected]})
    assert text_to_adf(edited, track_warnings=True) == (result, [])


@pytest.mark.parametrize(
    'payload',
    [
        '{"background":false}',
        '{"colwidth":"oops"}',
        '{"colwidth":[-1]}',
        '{"colwidth":[1,2]}',
        'bad',
    ],
)
def test_invalid_formatting_warns_and_preserves_text(payload):
    markdown = f'| <!--gojeera:cell={payload}-->Title |\n|-|'
    result, warnings = text_to_adf(markdown, track_warnings=True)
    assert warnings
    assert result['content'][0]['content'] == [build_row('h', 'Title')]


@pytest.mark.parametrize(
    'value', ['**bold**', '__abc__', '![](link)', '[label](url)', '`literal`', '  edges  ']
)
def test_plain_cell_markdown_stays_literal(value):
    row = build_row('dd', value, 'Next')
    doc = build_adf_doc({'type': 'table', 'content': [row]})
    assert text_to_adf(convert_adf_to_markdown(doc), track_warnings=True) == (doc, [])


@pytest.mark.parametrize('value', ['``', '[date]2026-01-01', '  code  ', 'a | b'])
def test_inline_code_token_is_literal(value):
    row = build_row('d', value)
    row['content'][0]['content'][0]['content'][0]['marks'] = [{'type': 'code'}]
    doc = build_adf_doc({'type': 'table', 'content': [row]})
    assert text_to_adf(convert_adf_to_markdown(doc), track_warnings=True) == (doc, [])


@pytest.mark.parametrize('width,height', [(2, 1), (1, 2), (3, 3)])
async def test_fully_merged_table_is_visible(width, height):
    from textual.app import App
    from textual.widgets._markdown import MarkdownTableContent

    from gojeera.widgets.markdown.gojeera_markdown import GojeeraMarkdown

    row = build_row('d', 'Merged')
    row['content'][0]['attrs'] = {'colspan': width, 'rowspan': height}
    rows = [row] + [{'type': 'tableRow', 'content': []} for _ in range(height - 1)]
    markdown = convert_adf_to_markdown(build_adf_doc({'type': 'table', 'content': rows}))
    app = App()
    async with app.run_test(size=(45, 18)) as pilot:
        await app.mount(GojeeraMarkdown(markdown))
        await pilot.pause()
        table = app.query_one(MarkdownTableContent)
        (cell,) = table.children
        assert cell.region.width >= len('Merged')
        assert cell.region.height >= 1


async def test_editor_preview_keeps_task_like_table_content():
    from textual.app import App
    from textual.widgets._markdown import MarkdownTableContent

    from gojeera.widgets.markdown.extended_adf_markdown_textarea import ExtendedADFMarkdownTextArea
    from tests.support.test_helpers import wait_until

    doc = build_adf_doc(
        {
            'type': 'table',
            'content': [build_row('hh', 'State', 'Result'), build_row('dd', 'Pending-', 'Keep me')],
        }
    )
    markdown = convert_adf_to_markdown(doc)
    editor = ExtendedADFMarkdownTextArea(initial_text=markdown)
    app = App()
    async with app.run_test() as pilot:
        await app.mount(editor)
        await pilot.pause()
        editor.tabbed_content.active = 'description-preview-tab'
        await wait_until(lambda: bool(editor.query(MarkdownTableContent)))
        grid = editor.query_one(MarkdownTableContent)
        assert [cell.plain for cell in grid.rows[0]] == ['Pending-', 'Keep me']


async def test_row_span_fits_wrapped_text_after_resize():
    from textual.app import App
    from textual.widgets._markdown import MarkdownTableContent

    from gojeera.widgets.markdown.gojeera_markdown import GojeeraMarkdown

    first = build_row('dd', 'long word ' * 15, 'Short')
    first['content'][0]['attrs'] = {'rowspan': 2}
    doc = build_adf_doc({'type': 'table', 'content': [first, build_row('d', 'Last')]})
    app = App()
    async with app.run_test(size=(90, 30)) as pilot:
        await app.mount(GojeeraMarkdown(convert_adf_to_markdown(doc)))
        for width in (90, 35, 80):
            await pilot.resize_terminal(width, 30)
            await pilot.pause()
            grid = app.query_one(MarkdownTableContent)
            cell, top, bottom = grid.children
            assert cell.region.height >= cell.get_content_height(
                grid.size, app.size, cell.content_size.width
            )
            assert top.region.bottom < bottom.region.y


@pytest.mark.parametrize('style', ['code', 'strong', 'em', 'strike'])
def test_identically_marked_runs_do_not_collide(style):
    row = build_row('d', 'First')
    content = row['content'][0]['content'][0]['content']
    content.append(build_text_node('Second'))
    for node in content:
        node['marks'] = [{'type': style}]
    doc = build_adf_doc({'type': 'table', 'content': [row]})
    result = text_to_adf(convert_adf_to_markdown(doc))
    saved = result['content'][0]['content'][0]['content'][0]['content'][0]['content']
    assert saved == [{'type': 'text', 'text': 'FirstSecond', 'marks': [{'type': style}]}]
    assert len(content) == 2


async def test_wide_table_scrolls_without_collapsing_columns():
    from textual.app import App
    from textual.widgets._markdown import MarkdownTable, MarkdownTableContent

    from gojeera.widgets.markdown.gojeera_markdown import GojeeraMarkdown

    row = build_row('h' * 12, *(str(i) for i in range(12)))
    markdown = convert_adf_to_markdown(build_adf_doc({'type': 'table', 'content': [row]}))
    app = App()
    async with app.run_test(size=(40, 20)) as pilot:
        await app.mount(GojeeraMarkdown(markdown))
        await pilot.pause()
        table = app.query_one(MarkdownTable)
        grid = table.query_one(MarkdownTableContent)
        assert all(cell.content_size.width > 0 for cell in grid.children)
        assert table.max_scroll_x > 0
        assert table.can_focus
        table.focus()
        await pilot.press('end')
        await pilot.pause()
        assert grid.children[-1].region.right <= table.region.right
        await pilot.press('home')
        await pilot.pause()
        assert table.scroll_x == 0
        await pilot.resize_terminal(120, 25)
        await pilot.pause()
        assert not table.can_focus


def test_edited_status_keeps_identity_and_color():
    attrs = {'color': 'green', 'text': 'Verified | Done', 'localId': '1234-abcd'}
    row = build_row('d', 'Label')
    row['content'][0]['content'] = [build_paragraph({'type': 'status', 'attrs': attrs})]
    doc = build_adf_doc({'type': 'table', 'content': [row]})
    markdown = convert_adf_to_markdown(doc).replace('Verified', 'Reviewed')
    attrs['text'] = 'Reviewed | Done'
    assert text_to_adf(markdown, track_warnings=True) == (doc, [])


@pytest.mark.parametrize('path', ['file name', 'file(part', 'file)part', 'a|b'])
def test_table_link_preserves_destination(path):
    row = build_row('d', 'Open')
    text = row['content'][0]['content'][0]['content'][0]
    href = f'https://example.org/{path}?a=1&b=2'
    text['marks'] = [{'type': 'link', 'attrs': {'href': href}}]
    doc = build_adf_doc({'type': 'table', 'content': [row]})
    markdown = convert_adf_to_markdown(doc)
    text['marks'][0]['attrs']['href'] = href.replace(' ', '%20').replace('|', '%7C')
    assert text_to_adf(markdown, track_warnings=True) == (doc, [])
