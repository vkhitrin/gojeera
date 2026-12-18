"""Render Jira tables as editable Markdown without losing grid positions."""

import re
from urllib.parse import quote

from gojeera.utils.markdown.mdit_adf_tables import (
    CELL_MARKERS,
    LIST_BREAK,
    LIST_END,
    LIST_START,
    code_span,
    format_marker,
    render_cell_code,
)

_LITERAL = re.compile(
    r'https?://[^\s<>]+|&(?=(?:#\d+|#x[\da-f]+|[a-z]\w*);)|\[[ x]\](?![\[(])'
    r'|[<\\`*~\[\]]|(?<!\w)_+|_+(?!\w)|^ +| +$',
    re.IGNORECASE,
)


def _escape_literal(match: re.Match) -> str:
    value = match[0]
    if value.startswith('_'):
        return '&#95;' * len(value)
    if value.startswith(' '):
        return '&#32;' * len(value)
    return f'&#{ord(value)};' if len(value) == 1 else value


def _join_runs(children: list[dict]) -> list[dict]:
    """Jira can split one style run across nodes. Adjacent fences would collide."""
    runs: list[dict] = []
    for child in children:
        if (
            runs
            and child.get('type') == runs[-1].get('type') == 'text'
            and child.get('marks') == runs[-1].get('marks')
        ):
            runs[-1] = {**child, 'text': runs[-1]['text'] + child['text']}
        else:
            runs.append(child)
    return runs


def _cell_link(mark: dict) -> dict:
    """Delimit destinations whose punctuation could close the Markdown link."""
    href = (mark.get('attrs') or {}).get('href')
    if mark.get('type') != 'link' or not isinstance(href, str):
        return mark
    href = href.replace('<', '%3C').replace('>', '%3E').replace('|', '%7C')
    if re.search(r'[()\s]', href):
        href = f'<{href}>'
    return {**mark, 'attrs': {**mark['attrs'], 'href': href}}


def prepare_table_text(node: dict, *, inside: bool = False) -> dict:
    """Escape Jira literals before generating Markdown for mentions, attachments and marks."""
    if node.get('type') == 'codeBlock' or not node.get('content'):
        return node
    inside = inside or node.get('type') in ('tableCell', 'tableHeader')
    content = []
    children = _join_runs(node['content']) if inside else node['content']
    for child in children:
        if inside and child.get('type') == 'status':
            attrs = child.get('attrs') or {}
            label = attrs.get('text') or '[no status]'
            color = attrs.get('color') or 'neutral'
            local_id = quote(attrs.get('localId') or '', safe='')
            marker = f'<!--gojeera:status={color}:{local_id}-->'
            content.append({'type': 'text', 'text': marker + code_span(label)})
            continue
        if not inside or child.get('type') != 'text':
            content.append(prepare_table_text(child, inside=inside))
            continue
        lines = child['text'].replace('\r\n', '\n').replace('\r', '\n').split('\n')
        if child.get('marks'):
            child = {**child, 'marks': [_cell_link(mark) for mark in child['marks']]}
        is_code = any(mark['type'] == 'code' for mark in child.get('marks', []))
        for index, line in enumerate(lines):
            if index:
                content.append({'type': 'hardBreak'})
            if not line:
                continue
            if is_code:
                literal = '<!--gojeera:inline-->' if line.startswith('[date]') else ''
                content.append({'type': 'text', 'text': literal + code_span(line)})
            else:
                content.append({**child, 'text': _LITERAL.sub(_escape_literal, line)})
    return {**node, 'content': content}


def _cell_list_lines(node: dict, indent: str = '') -> list[str]:
    """Render list items as editable Markdown, with indentation for nested lists."""
    from atlas_doc_parser.api import parse_node

    lines = []
    start = (node.get('attrs') or {}).get('order')
    if not isinstance(start, int) or start < 1:
        start = 1
    for number, item in enumerate(node['content'], start):
        prefix = f'{number}. ' if node['type'] == 'orderedList' else '- '
        padding = indent + ' ' * len(prefix)
        lines.append(indent + prefix)
        for index, block in enumerate(item.get('content', [])):
            if block['type'] in ('orderedList', 'bulletList'):
                # Only a list starting at 1 can interrupt a paragraph in CommonMark.
                if (
                    block['type'] == 'orderedList'
                    and (block.get('attrs') or {}).get('order', 1) != 1
                ):
                    lines.append('')
                lines.extend(_cell_list_lines(block, padding))
            else:
                text = (
                    parse_node(_prepare_cell_content(block))
                    .to_markdown(ignore_error=True)
                    .rstrip('\n')
                )
                # A literal list prefix in a paragraph must not become a nested list.
                text = re.sub(
                    r'^(\s*(?:\d{1,9})?)([.)*+#>~-])(?=\s|$)',
                    lambda m: f'{m[1]}&#{ord(m[2])};',
                    text,
                )
                if index:
                    lines.extend(['', padding + text])
                else:
                    lines[-1] += text
    return lines


def _prepare_cell_content(node: dict) -> dict:
    """Distinguish actual breaks from literal markup before rendering the cell."""
    if node['type'] in ('orderedList', 'bulletList'):
        text = LIST_START + LIST_BREAK.join(_cell_list_lines(node)) + LIST_END
        return {'type': 'paragraph', 'content': [{'type': 'text', 'text': text}]}
    if node['type'] == 'codeBlock':
        code = ''.join(child.get('text', '') for child in node.get('content', []))
        language = (node.get('attrs') or {}).get('language') or ''
        return {
            'type': 'paragraph',
            'content': [{'type': 'text', 'text': render_cell_code(code, language)}],
        }
    if node['type'] == 'hardBreak':
        return {'type': 'text', 'text': '<br>'}
    if 'content' in node:
        return {**node, 'content': [_prepare_cell_content(child) for child in node['content']]}
    return node


# Bound the additional grid positions created by spans from external ADF.
_MAX_TABLE_GRID = 65536


def _span_size(value: object, limit: int) -> int:
    return value if type(value) is int and 1 <= value <= limit else 1


def _render_table(table: dict, *, merge: bool = True) -> str:
    """Expand merged cells into a rectangular GFM grid with one delimiter row."""
    from atlas_doc_parser.api import parse_node

    rows = table['content']
    max_columns = _MAX_TABLE_GRID // len(rows)
    grid: list[dict[int, str]] = [{} for _ in rows]
    for y, row in enumerate(rows):
        x = 0
        for cell in row.get('content', []):
            while x in grid[y]:
                x += 1
            attrs = cell.get('attrs')
            if not isinstance(attrs, dict):
                attrs = {}
            width = _span_size(attrs.get('colspan'), max_columns) if merge else 1
            height = _span_size(attrs.get('rowspan'), len(rows) - y) if merge else 1
            if merge and x + width > max_columns:
                return _render_table(table, merge=False)
            for line in grid[y : y + height]:
                for column in range(x, x + width):
                    if column in line:
                        return _render_table(table, merge=False)
                    line[column] = ''

            rendered = parse_node(_prepare_cell_content(cell)).to_markdown(ignore_error=True)
            value = rendered.removesuffix('<br>')
            if width > 1 or height > 1:
                value = f'<!--gojeera:span={width}x{height}-->' + value
            expected = 'tableHeader' if y == 0 else 'tableCell'
            if cell['type'] != expected:
                value = CELL_MARKERS[cell['type']] + value
            grid[y][x] = format_marker('cell', attrs, width) + value
            x += width

    if grid[0] and isinstance(table.get('attrs'), dict):
        grid[0][0] = format_marker('table', table['attrs']) + grid[0][0]
    columns = max(max(line, default=-1) for line in grid) + 1
    lines = ['| ' + ' | '.join(line.get(i, '') for i in range(columns)) + ' |' for line in grid]
    lines.insert(1, '|-|' if columns == 1 else '| ' + ' | '.join(['---'] * columns) + ' |')
    return '\n'.join(lines)


def render_document_tables(adf: dict, table_rows: dict[str, str]) -> dict:
    """Let the document renderer indent each row without rewriting cell contents."""
    if not adf.get('content'):
        return adf
    if adf.get('type') == 'table':
        # Sanitization strips NUL from Jira text. Keep one placeholder per line
        # so panels and quotes can prefix each row independently.
        placeholders = []
        for row in _render_table(adf).split('\n'):
            key = f'\x00row{len(table_rows)}\x00'
            table_rows[key] = row
            placeholders.append(key)
        return {'type': 'paragraph', 'content': [{'type': 'text', 'text': '\n'.join(placeholders)}]}
    return {
        **adf,
        'content': [render_document_tables(child, table_rows) for child in adf['content']],
    }
