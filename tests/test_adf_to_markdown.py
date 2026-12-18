import pytest

from gojeera.utils.markdown.adf_helpers import convert_adf_to_markdown, text_to_adf


def build_adf_doc(*content):
    return {'type': 'doc', 'version': 1, 'content': list(content)}


def build_media_node(media_id: str, *, alt: str | None = None):
    attrs = {'type': 'file', 'id': media_id}
    if alt is not None:
        attrs['alt'] = alt
    return {'type': 'media', 'attrs': attrs}


def build_media_inline_node(media_id: str):
    return {'type': 'mediaInline', 'attrs': {'id': media_id, 'collection': '', 'type': 'file'}}


def build_paragraph(*content):
    return {'type': 'paragraph', 'content': list(content)}


def build_text_node(text: str):
    return {'type': 'text', 'text': text}


def build_row(kinds: str, *values: str) -> dict:
    return {
        'type': 'tableRow',
        'content': [
            {
                'type': 'tableHeader' if kind == 'h' else 'tableCell',
                'content': [build_paragraph(build_text_node(value))],
            }
            for kind, value in zip(kinds, values, strict=True)
        ],
    }


def build_single_cell_table_doc(cell_text: str, *trailing_content: dict):
    return build_adf_doc(
        {
            'type': 'table',
            'content': [
                {
                    'type': 'tableRow',
                    'content': [
                        {
                            'type': 'tableCell',
                            'content': [build_paragraph(build_text_node(cell_text))],
                        }
                    ],
                }
            ],
        },
        *trailing_content,
    )


def build_media_single_doc(media_id: str, *, alt: str | None = None):
    return build_adf_doc({'type': 'mediaSingle', 'content': [build_media_node(media_id, alt=alt)]})


def build_media_group_doc(*media_ids: str):
    return build_adf_doc(
        {'type': 'mediaGroup', 'content': [build_media_node(media_id) for media_id in media_ids]}
    )


def build_media_inline_paragraph_doc(prefix_text: str, *media_ids: str):
    content: list[dict] = [build_text_node(prefix_text), {'type': 'hardBreak'}]
    for index, media_id in enumerate(media_ids):
        content.append(build_media_inline_node(media_id))
        if index < len(media_ids) - 1:
            content.append(build_text_node(' '))
    return build_adf_doc(build_paragraph(*content))


class TestAdfToMarkdownConversion:
    def test_convert_description(self, work_item_adf_description):
        markdown = convert_adf_to_markdown(work_item_adf_description)

        assert '# GitHub Flavored Markdown (GFM) All-in-One Test' in markdown
        assert '## 1. Alerts (Admonitions)' in markdown
        assert '## 2. Text Formatting' in markdown
        assert '## 3. Lists' in markdown
        assert '## 4. Code Blocks' in markdown
        assert '## 5. Table' in markdown
        assert '# Atlassian Document Format Test' in markdown

        assert '> [!NOTE]' in markdown
        assert '> [!TIP]' in markdown
        assert '> [!IMPORTANT]' in markdown
        assert '> [!WARNING]' in markdown
        assert '> [!CAUTION]' in markdown

        assert '**Bold Text**' in markdown
        assert '*Italic Text*' in markdown
        assert '~~Strikethrough~~' in markdown
        assert 'Inline Code' in markdown

        assert '☑  Completed task' in markdown
        assert '☐  Incomplete task' in markdown
        assert 'First item' in markdown
        assert 'Unordered sub-item' in markdown

        assert '```javascript' in markdown
        assert 'const greet = (name) =>' in markdown
        assert '```diff' in markdown

        assert 'Left Align' in markdown
        assert 'Center Align' in markdown
        assert 'Right Align' in markdown
        assert '|' in markdown

        assert '@Rook Hydra' in markdown
        assert '/jira/people/123456:abcd1234-1234-1234-1234-abcdef123456' in markdown

        assert '[date]2026-01-28' in markdown
        assert '[status:n]TEST' in markdown
        assert '[decision:d]Test' in markdown

        assert '😀' in markdown
        assert '🚀' in markdown

        assert '---' in markdown or '***' in markdown or '___' in markdown

    def test_single_row_single_cell_table_renders_parseable_markdown(self):
        adf = build_single_cell_table_doc('A')

        markdown = convert_adf_to_markdown(adf)

        assert markdown.strip() == '| <!--gojeera:td-->A |\n|-|'
        assert text_to_adf(markdown) == adf

    def test_single_cell_table_with_escaped_pipe_renders_parseable_markdown(self):
        adf = build_single_cell_table_doc('Sample field | Sample value')

        markdown = convert_adf_to_markdown(adf)

        assert markdown.strip() == '| <!--gojeera:td-->Sample field \\| Sample value |\n|-|'

    def test_single_cell_table_is_terminated_before_next_paragraph(self):
        adf = build_single_cell_table_doc(
            'A',
            build_paragraph(build_text_node('Follow-up details go here')),
        )

        markdown = convert_adf_to_markdown(adf)

        assert '| <!--gojeera:td-->A |\n|-|\n\nFollow-up details go here' in markdown

    def test_paragraph_after_multi_column_table_stays_outside_table(self):
        table = {
            'type': 'table',
            'content': [build_row('hh', 'Test', 'Result'), build_row('dd', 'Example', 'Pass')],
        }
        note = build_paragraph(build_text_node('Conclusion: all tests passed.'))
        adf = build_adf_doc(table, note)

        blocks = text_to_adf(convert_adf_to_markdown(adf))['content']

        assert [block['type'] for block in blocks] == ['table', 'paragraph']
        assert len(blocks[0]['content']) == 2
        assert blocks[1] == note

    @pytest.mark.parametrize('first,body', [('hh', 'dd'), ('dd', 'dd'), ('hd', 'hd'), ('hh', 'hd')])
    def test_table_preserves_header_placement(self, first, body):
        rows = [build_row(first, 'A', 'B'), build_row(body, 'C', 'D'), build_row(body, 'E', 'F|G')]
        adf = build_adf_doc({'type': 'table', 'content': rows})

        markdown = convert_adf_to_markdown(adf)

        assert markdown.count('| --- | --- |') == 1
        assert '<br>' not in markdown
        assert text_to_adf(markdown, track_warnings=True) == (adf, [])

    def test_single_column_table_preserves_body_rows(self):
        rows = [build_row('h', 'Name'), build_row('d', 'First'), build_row('d', 'Last')]
        adf = build_adf_doc(
            {'type': 'table', 'content': rows}, build_paragraph(build_text_node('Note'))
        )

        markdown = convert_adf_to_markdown(adf)

        assert markdown.strip() == '| Name |\n|-|\n| First |\n| Last |\n\nNote'
        assert text_to_adf(markdown) == adf

    @pytest.mark.parametrize('query', ['a=1&b=2', 'a=1&amp;b=2'])
    def test_bare_table_url_preserves_query_in_link_target(self, query):
        url = f'https://example.org/search?{query}'
        row = build_row('dd', url, 'Literal &lt;br&gt;')
        adf = build_adf_doc({'type': 'table', 'content': [row]})

        result = text_to_adf(convert_adf_to_markdown(adf))

        cells = result['content'][0]['content'][0]['content']
        link = cells[0]['content'][0]['content'][0]
        assert link['text'] == url
        assert link['marks'][0]['attrs']['href'] == url
        assert cells[1] == row['content'][1]

    @pytest.mark.parametrize('kind', ['expand', 'panel', 'blockquote'])
    def test_nested_table_keeps_following_paragraphs_separate(self, kind):
        rows = [
            build_row('hh', 'Test', 'Result'),
            *[build_row('dd', str(i), 'OK') for i in range(15)],
        ]
        table = {'type': 'table', 'content': rows}
        note = build_paragraph(build_text_node('Note'))
        after = build_paragraph(build_text_node('Outside'))
        container = {'type': kind, 'content': [table, note]}
        if kind == 'expand':
            container['attrs'] = {'title': 'Details'}
        elif kind == 'panel':
            container['attrs'] = {'panelType': 'info'}
        adf = build_adf_doc(container, after)

        markdown = convert_adf_to_markdown(adf)

        expected = build_adf_doc(table, note, after) if kind == 'expand' else adf
        assert text_to_adf(markdown, track_warnings=True) == (expected, [])
        assert text_to_adf(markdown) == expected

    def test_table_rows_are_isolated_from_task_cleanup(self):
        rows = [
            build_row('dd', '- pending', 'Name'),
            build_row('dd', 'Pending-', 'Keep me'),
            build_row('hd', '-', '- [x] literal'),
        ]
        table = {'type': 'table', 'content': rows}
        quote = {'type': 'blockquote', 'content': [table]}
        task = build_paragraph(build_text_node('- [x] Outside'))
        adf = build_adf_doc(table, task, quote)

        markdown = convert_adf_to_markdown(adf)

        assert '☑ Outside' in markdown
        assert markdown.count('- [x] literal') == 2
        blocks = text_to_adf(markdown)['content']
        assert blocks[0] == table
        assert blocks[-1] == quote

    @pytest.mark.parametrize('newline', ['\r\n', '\r', '\n'])
    def test_table_code_normalizes_endings_and_preserves_markdown(self, newline):
        lines = ['- [x] literal', '`` hi ``', '', 'Pending-', '']
        code = build_text_node(newline.join(lines))
        row = build_row('dd', 'Example', 'Keep me')
        row['content'][0]['content'] = [{'type': 'codeBlock', 'content': [code]}]
        adf = build_adf_doc({'type': 'table', 'content': [row]})

        markdown = convert_adf_to_markdown(adf)

        assert '\r' not in markdown
        assert code['text'] == newline.join(lines)
        expected = build_row('dd', 'Example', 'Keep me')
        expected['content'][0]['content'] = [
            {'type': 'codeBlock', 'content': [build_text_node('\n'.join(lines))]}
        ]
        assert text_to_adf(markdown, track_warnings=True) == (
            build_adf_doc({'type': 'table', 'content': [expected]}),
            [],
        )

    def test_table_code_block_preserves_language_and_literal_content(self):
        from gojeera.widgets.markdown.gojeera_markdown import GojeeraMarkdown

        code = 'if (a < b && ready) {\n  print(`x | y`);\n\n  // <br>\n}'
        row = build_row('d', 'Before')
        row['content'][0]['content'].extend(
            [
                {
                    'type': 'codeBlock',
                    'attrs': {'language': 'c++'},
                    'content': [build_text_node(code)],
                },
                build_paragraph(build_text_node('After')),
            ]
        )
        adf = build_adf_doc({'type': 'table', 'content': [row]})

        markdown = convert_adf_to_markdown(adf)

        assert text_to_adf(markdown, track_warnings=True) == (adf, [])
        tokens = GojeeraMarkdown._create_parser().parse(markdown)
        assert [
            child.content
            for token in tokens
            for child in token.children or []
            if child.type == 'code_inline'
        ] == [code]

    @pytest.mark.parametrize('invalid', ['2', 2.5, -1, True, 10**12])
    def test_invalid_spans_fall_back_to_regular_cells(self, invalid):
        first = build_row('hh', 'A', 'B')
        first['content'][0]['attrs'] = {'colspan': invalid, 'rowspan': invalid}
        second = build_row('dd', 'Left', 'Right')
        adf = build_adf_doc({'type': 'table', 'content': [first, second]})

        markdown = convert_adf_to_markdown(adf)

        assert markdown.strip() == '| A | B |\n| --- | --- |\n| Left | Right |'
        assert text_to_adf(markdown)['content'][0]['content'][1] == second

    def test_table_preserves_colspan_and_rowspan(self):
        first = build_row('dd', 'Merged', 'Top')
        first['content'][0]['attrs'] = {'colspan': 2, 'rowspan': 2}
        rows = [first, build_row('d', 'Bottom'), build_row('ddd', 'Left', 'Middle', 'Right')]
        adf = build_adf_doc({'type': 'table', 'content': rows})

        markdown = convert_adf_to_markdown(adf)

        assert '| --- | --- | --- |' in markdown
        assert text_to_adf(markdown, track_warnings=True) == (adf, [])

    def test_fully_covered_row_can_omit_content(self):
        first = build_row('d', 'Merged')
        first['content'][0]['attrs'] = {'rowspan': 2}
        table = {'type': 'table', 'content': [first, {'type': 'tableRow'}]}

        markdown = convert_adf_to_markdown(build_adf_doc(table))

        assert text_to_adf(markdown)['content'][0]['content'] == [
            first,
            {'type': 'tableRow', 'content': []},
        ]

    def test_edited_covered_cell_unmerges_without_losing_text(self):
        markdown = '| <!--gojeera:span=2x1-->Title | New value |\n| --- | --- |'

        table = text_to_adf(markdown)['content'][0]

        assert table['content'] == [build_row('hh', 'Title', 'New value')]

    def test_table_preserves_literal_markup_and_code_spacing(self):
        row = build_row('ddd', 'a  <br>b', 'a  <br>b', '<!--gojeera:th-->literal')
        row['content'][1]['content'][0]['content'][0]['marks'] = [{'type': 'code'}]
        adf = build_adf_doc({'type': 'table', 'content': [row]})

        assert text_to_adf(convert_adf_to_markdown(adf), track_warnings=True) == (adf, [])

    async def test_rendered_table_uses_jira_headers_and_spans(self):
        from textual.app import App
        from textual.widgets._markdown import MarkdownTableContent

        from gojeera.widgets.markdown.gojeera_markdown import GojeeraMarkdown

        first = build_row('d', 'Title')
        first['content'][0]['attrs'] = {'colspan': 2}
        second = build_row('hd', 'Label', 'First')
        second['content'][0]['attrs'] = {'rowspan': 2}
        rows = [first, second, build_row('d', 'Second')]
        adf = build_adf_doc({'type': 'table', 'content': rows})
        markdown = convert_adf_to_markdown(adf)
        assert text_to_adf(markdown) == adf

        class TableApp(App):
            def compose(self):
                yield GojeeraMarkdown(markdown)

        async with TableApp().run_test() as pilot:
            await pilot.pause()
            table = pilot.app.query_one(MarkdownTableContent)
            title, label, first_value, second_value = table.children
            assert title.has_class('cell') and not title.has_class('header')
            assert title.styles.column_span == 2
            assert label.has_class('header') and not label.has_class('cell')
            assert label.styles.row_span == 2
            assert first_value.region.x == second_value.region.x > label.region.x

    @pytest.mark.parametrize('newline', ['\r\n', '\r', '\n'])
    def test_plain_cell_line_endings_keep_rows_and_columns(self, newline):
        from gojeera.widgets.markdown.gojeera_markdown import GojeeraMarkdown

        row = build_row('dd', f'First{newline}Second', 'Keep me')
        table = {'type': 'table', 'content': [build_row('hh', 'Steps', 'Result'), row]}
        markdown = convert_adf_to_markdown(build_adf_doc(table))

        tokens = GojeeraMarkdown._create_parser().parse(markdown)
        assert sum(token.type == 'tr_open' for token in tokens) == 2
        result, warnings = text_to_adf(markdown, track_warnings=True)
        assert not warnings
        first, second = result['content'][0]['content'][1]['content']
        assert first['content'] == [
            build_paragraph(
                build_text_node('First'), {'type': 'hardBreak'}, build_text_node('Second')
            )
        ]
        assert second == row['content'][1]

    @pytest.mark.parametrize('value', [r'a\|b', r'a\\|b', r'C:\work\|test', 'a&#92;|b'])
    def test_literal_backslashes_next_to_pipes(self, value):
        row = build_row('dd', value, 'Keep me')
        adf = build_adf_doc({'type': 'table', 'content': [row]})

        assert text_to_adf(convert_adf_to_markdown(adf), track_warnings=True) == (adf, [])

    def test_edit_preserves_table_formatting_and_merged_cell(self):
        from gojeera.widgets.markdown.gojeera_markdown import GojeeraMarkdown

        first = build_row('d', 'Title')
        first['content'][0]['attrs'] = {
            'colspan': 2,
            'colwidth': [120, 200],
            'background': '#ffebe6',
        }
        second = build_row('hd', 'Key', 'Value')
        second['content'][0]['attrs'] = {'background': '#abcdef', 'colwidth': [120]}
        table = {
            'type': 'table',
            'attrs': {
                'layout': 'wide',
                'isNumberColumnEnabled': True,
                'width': 320,
                'displayMode': 'fixed',
            },
            'content': [first, second],
        }
        adf = build_adf_doc(table)
        markdown = convert_adf_to_markdown(adf).replace('Title', 'Edited')

        tokens = GojeeraMarkdown._create_parser().parse(markdown)
        assert [child.content for token in tokens for child in token.children or []] == [
            'Edited',
            'Key',
            'Value',
        ]
        first['content'][0]['content'] = [build_paragraph(build_text_node('Edited'))]
        assert text_to_adf(markdown, track_warnings=True) == (adf, [])

    def test_edit_preserves_nested_lists_in_table_cells(self):
        def item(value, *blocks):
            return {
                'type': 'listItem',
                'content': [build_paragraph(build_text_node(value)), *blocks],
            }

        nested = {
            'type': 'orderedList',
            'attrs': {'order': 4},
            'content': [item('Four'), item('Five')],
        }
        bullets = {'type': 'bulletList', 'content': [item(r'A\|B', nested), item('Last')]}
        row = build_row('dd', 'Before', '- plain text')
        row['content'][0]['content'].extend([bullets, build_paragraph(build_text_node('After'))])
        adf = build_adf_doc({'type': 'table', 'content': [row]})

        markdown = convert_adf_to_markdown(adf).replace('Five', 'Edited')

        nested['content'][1] = item('Edited')
        assert text_to_adf(markdown, track_warnings=True) == (adf, [])
        assert text_to_adf(markdown) == adf

    def test_list_markup_inside_code_is_literal(self):
        literal = {
            'type': 'text',
            'text': '<br /><!--gojeera:/list-->',
            'marks': [{'type': 'code'}],
        }
        item = {'type': 'listItem', 'content': [build_paragraph(literal)]}
        row = build_row('d', 'Before')
        row['content'][0]['content'].append({'type': 'bulletList', 'content': [item]})
        adf = build_adf_doc({'type': 'table', 'content': [row]})

        assert text_to_adf(convert_adf_to_markdown(adf), track_warnings=True) == (adf, [])

    def test_multiline_table_cells(self):
        row = build_row('dd', 'First', 'A')
        row['content'][0]['content'].append(build_paragraph(build_text_node('Second')))
        row['content'][1]['content'][0]['content'].extend(
            [{'type': 'hardBreak'}, build_text_node('B')]
        )
        table = {'type': 'table', 'content': [build_row('hh', 'Steps', 'Values'), row]}

        markdown = convert_adf_to_markdown(build_adf_doc(table))

        assert markdown.rstrip().endswith('| First<br>Second | A<br>B |')
        result, warnings = text_to_adf(markdown, track_warnings=True)
        assert not warnings
        cells = result['content'][0]['content'][1]['content']
        assert cells[0]['content'] == [
            build_paragraph(
                build_text_node('First'), {'type': 'hardBreak'}, build_text_node('Second')
            )
        ]
        assert cells[1] == row['content'][1]

    def test_table_markup_in_tui_parser(self):
        from gojeera.widgets.markdown.gojeera_markdown import GojeeraMarkdown

        markdown = '| <!--gojeera:td-->A | B |\n| --- | --- |\n| one<br/>two | `<br>` |'
        tokens = GojeeraMarkdown._create_parser().parse(markdown)
        cells = [token.children or [] for token in tokens if token.type == 'inline']

        assert [child.content for child in cells[0]] == ['A']
        assert [child.type for child in cells[2]] == ['text', 'hardbreak', 'text']
        assert cells[3][0].type == 'code_inline'
        assert cells[3][0].content == '<br>'

    def test_jira_browse_link_markdown_is_preserved(self):
        adf = {
            'type': 'doc',
            'version': 1,
            'content': [
                {
                    'type': 'paragraph',
                    'content': [
                        {
                            'type': 'text',
                            'text': 'ENG-1',
                            'marks': [
                                {
                                    'type': 'link',
                                    'attrs': {
                                        'href': 'https://example.atlassian.acme.net/browse/ENG-1'
                                    },
                                }
                            ],
                        }
                    ],
                }
            ],
        }

        markdown = convert_adf_to_markdown(adf, base_url='https://example.atlassian.acme.net')

        assert markdown.strip() == '[ENG-1](https://example.atlassian.acme.net/browse/ENG-1)'

    def test_zero_width_prefixed_link_text_is_not_misparsed_as_date(self):
        adf = build_adf_doc(
            build_paragraph(
                build_text_node('Source: '),
                {
                    'type': 'text',
                    'text': '\u200bhttps://global-services.us1.plainid.io/',
                    'marks': [
                        {
                            'type': 'link',
                            'attrs': {'href': 'https://global-services.us1.plainid.io/'},
                        }
                    ],
                },
            )
        )

        markdown = convert_adf_to_markdown(adf)

        assert '[date]https://global-services.us1.plainid.io/' not in markdown
        assert 'global-services.us1.plainid.io' in markdown

    def test_media_single_renders_internal_attachment_link(self):
        adf = build_media_single_doc('attachment-1', alt='image-20260205-112310.png')

        markdown = convert_adf_to_markdown(
            adf,
            media_attachment_details={
                'attachment-1': (
                    'image-20260205-112310.png',
                    'https://example.atlassian.acme.net/secure/attachment/66811/image-20260205-112310.png',
                )
            },
        )

        assert (
            markdown.strip()
            == '[image-20260205-112310.png](https://example.atlassian.acme.net/secure/attachment/66811/image-20260205-112310.png)'
        )

    def test_media_inline_without_filename_renders_generic_attachment_link(self):
        adf = build_media_inline_paragraph_doc('End result:', 'media-1')

        markdown = convert_adf_to_markdown(
            adf,
            media_attachment_details={
                'media-1': (
                    'Attachment',
                    'https://example.atlassian.acme.net/secure/attachment/66811/Attachment',
                )
            },
        )

        assert (
            markdown.strip()
            == 'End result:  \n[Attachment](https://example.atlassian.acme.net/secure/attachment/66811/Attachment)'
        )

    def test_media_inline_uses_rendered_body_to_resolve_attachment_filename(self):
        adf = build_media_inline_paragraph_doc(
            'End result:', 'e2efe69b-4f1f-4ee0-a223-b915c960bbb5'
        )
        rendered_body = (
            '<p>End result:<br/>'
            '<span class="nobr"><a href="/rest/api/3/attachment/content/74914" '
            'data-attachment-name="API Telemetry_2026-03-29-2026-04-05.pdf" '
            'data-media-services-id="e2efe69b-4f1f-4ee0-a223-b915c960bbb5" '
            'rel="noreferrer">API Telemetry_2026-03-29-2026-04-05.pdf</a></span></p>'
        )

        markdown = convert_adf_to_markdown(
            adf,
            base_url='https://example.atlassian.acme.net',
            rendered_body=rendered_body,
        )

        assert markdown.strip() == (
            'End result:  \n'
            '[API Telemetry_2026-03-29-2026-04-05.pdf](https://example.atlassian.acme.net/secure/attachment/74914/API%20Telemetry_2026-03-29-2026-04-05.pdf)'
        )

    def test_media_group_renders_one_attachment_link_per_media_node(self):
        adf = build_media_group_doc('attachment-1', 'attachment-2')

        markdown = convert_adf_to_markdown(
            adf,
            media_attachment_details={
                'attachment-1': (
                    'rollout-diagram.png',
                    'https://example.atlassian.acme.net/secure/attachment/20001/rollout-diagram.png',
                ),
                'attachment-2': (
                    'field-notes.pdf',
                    'https://example.atlassian.acme.net/secure/attachment/20002/field-notes.pdf',
                ),
            },
        )

        assert markdown.strip() == (
            '[rollout-diagram.png](https://example.atlassian.acme.net/secure/attachment/20001/rollout-diagram.png)\n\n'
            '[field-notes.pdf](https://example.atlassian.acme.net/secure/attachment/20002/field-notes.pdf)'
        )

    def test_media_inline_falls_back_to_ordered_attachment_details(self):
        adf = build_adf_doc(
            build_paragraph(
                build_text_node('Please review the logs'),
                {'type': 'hardBreak'},
                build_media_inline_node('inline-1'),
                build_text_node(' '),
                build_media_inline_node('inline-2'),
            ),
            {
                'type': 'mediaSingle',
                'attrs': {'layout': 'align-start'},
                'content': [build_media_node('image-1', alt='image-20260423-145323.png')],
            },
        )

        markdown = convert_adf_to_markdown(
            adf,
            media_attachment_details={
                'image-20260423-145323.png': (
                    'image-20260423-145323.png',
                    'https://example.atlassian.acme.net/secure/attachment/10003/image-20260423-145323.png',
                )
            },
            ordered_attachment_details=[
                (
                    'server_0422.zip',
                    'https://example.atlassian.acme.net/secure/attachment/10001/server_0422.zip',
                ),
                (
                    'pip_0422.zip',
                    'https://example.atlassian.acme.net/secure/attachment/10002/pip_0422.zip',
                ),
                (
                    'image-20260423-145323.png',
                    'https://example.atlassian.acme.net/secure/attachment/10003/image-20260423-145323.png',
                ),
            ],
        )

        assert markdown.strip() == (
            'Please review the logs  \n'
            '[server_0422.zip](https://example.atlassian.acme.net/secure/attachment/10001/server_0422.zip) '
            '[pip_0422.zip](https://example.atlassian.acme.net/secure/attachment/10002/pip_0422.zip)\n\n'
            '[image-20260423-145323.png](https://example.atlassian.acme.net/secure/attachment/10003/image-20260423-145323.png)'
        )

    def test_code_block_strips_ansi_escape_sequences_from_adf_text(self):
        adf = build_adf_doc(
            {
                'type': 'codeBlock',
                'content': [
                    build_text_node(
                        'Apr 29 13:23:51.815  \x1b[34mINFO\x1b[0;39m main\n'
                        'Apr 29 13:23:52.207  \x1b[31mWARN\x1b[0;39m main'
                    )
                ],
            },
            build_paragraph(
                build_text_node('status moves to'),
                {
                    'type': 'text',
                    'text': ' Waiting For Tag ',
                    'marks': [{'type': 'code'}],
                },
                build_text_node('.'),
            ),
        )

        markdown = convert_adf_to_markdown(adf)

        assert '\x1b' not in markdown
        assert 'INFO main' in markdown
        assert 'WARN main' in markdown
        assert 'status moves to `Waiting For Tag`.' in markdown
        assert '`` Waiting For Tag ``' not in markdown
