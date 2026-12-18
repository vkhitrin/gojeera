"""Preserve Jira cell types, spans and line breaks in Markdown tables."""

import json
import re
from urllib.parse import quote, unquote

from markdown_it import MarkdownIt
from markdown_it.rules_core import StateCore
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

CELL_MARKERS = {'tableCell': '<!--gojeera:td-->', 'tableHeader': '<!--gojeera:th-->'}
_SPAN = re.compile(r'<!--gojeera:span=([1-9]\d{0,5})x([1-9]\d{0,5})-->')
_CODE_START = re.compile(r'<!--gojeera:code=([^>]*)-->')
_CODE_END = '<!--gojeera:end-->'
_STATUS = re.compile(r'<!--gojeera:status=(neutral|green|red|yellow|blue|purple|teal):([^>]*)-->')


_FORMAT_KEYS = {
    'table': {'layout', 'width', 'isNumberColumnEnabled', 'displayMode'},
    'cell': {'background', 'colwidth'},
}
_FORMAT = re.compile(r'<!--gojeera:(table|cell)=([^>]+)-->')
LIST_START = '<!--gojeera:list-->'
LIST_END = '<!--gojeera:/list-->'
LIST_BREAK = '<br />'


def _list_markup(state: StateInline, silent: bool) -> bool:
    # Record only actual markup. Identical strings inside code spans are literal.
    if silent or state.src[state.pos] != '<' or LIST_START not in state.src:
        return False
    for marker in (LIST_START, LIST_END, LIST_BREAK):
        if state.src.startswith(marker, state.pos):
            token = state.push('html_inline', '', 0)
            token.content = marker
            token.meta['list_offset'] = state.pos
            state.pos += len(marker)
            return True
    return False


def _valid_format(key: str, value: object) -> bool:
    if key == 'width':
        return type(value) is int and value > 0
    if key == 'colwidth':
        return (
            isinstance(value, list) and bool(value) and all(type(n) is int and n > 0 for n in value)
        )
    if key == 'isNumberColumnEnabled':
        return isinstance(value, bool)
    if key == 'layout':
        return value in ('default', 'wide', 'full-width', 'align-start', 'align-end', 'center')
    if key == 'displayMode':
        return value in ('default', 'fixed')
    return isinstance(value, str) and bool(re.fullmatch(r'#[0-9a-fA-F]{6}', value))


def format_marker(scope: str, attrs: dict, width: int = 1) -> str:
    """Store only recognized Jira formatting with values suitable for this cell."""
    values = {k: v for k, v in attrs.items() if k in _FORMAT_KEYS[scope] and _valid_format(k, v)}
    if 'colwidth' in values and len(values['colwidth']) != width:
        del values['colwidth']
    if not values:
        return ''
    encoded = quote(json.dumps(values, separators=(',', ':')), safe='')
    return f'<!--gojeera:{scope}={encoded}-->'


def _warn(table: Token, message: str) -> None:
    warnings = table.meta.setdefault('table_warnings', [])
    if message not in warnings:
        warnings.append(message)


def _decode_format(match: re.Match, token: Token, table: Token) -> None:
    scope, encoded = match.groups()
    try:
        attrs = json.loads(unquote(encoded))
    except (ValueError, RecursionError):
        attrs = None
    if not isinstance(attrs, dict):
        _warn(table, f'Ignored malformed {scope} formatting')
        return
    target = table if scope == 'table' else token
    for key, value in attrs.items():
        if key in _FORMAT_KEYS[scope] and _valid_format(key, value):
            target.meta.setdefault('formatting', {})[key] = value
        else:
            _warn(table, f'Ignored invalid {scope} formatting for {key}')


def _decode_prefix(token: Token, table: Token) -> None:
    """Consume metadata in any order and skip whitespace only between markers."""
    children = token.children or []
    consumed = 0
    for index, child in enumerate(children):
        if consumed and child.type == 'text' and not child.content.strip():
            continue
        if child.type != 'html_inline':
            break
        if match := _FORMAT.fullmatch(child.content):
            _decode_format(match, token, table)
        elif match := _SPAN.fullmatch(child.content):
            token.meta['span'] = tuple(map(int, match.groups()))
        elif child.content in CELL_MARKERS.values():
            token.meta['adf_cell_type'] = (
                'tableCell' if child.content == CELL_MARKERS['tableCell'] else 'tableHeader'
            )
        else:
            break
        consumed = index + 1
    del children[:consumed]


def code_span(line: str) -> str:
    """Choose delimiters longer than every literal backtick run."""
    if not line:
        return ''
    longest = max((len(run) for run in re.findall(r'`+', line)), default=0)
    fence = '`' * (longest + 1)
    if line.strip(' ') and (
        line.startswith('`') or line.endswith('`') or (line.startswith(' ') and line.endswith(' '))
    ):
        line = f' {line} '
    return f'{fence}{line}{fence}'


def render_cell_code(code: str, language: str) -> str:
    """Keep each code line editable without exposing it to Markdown parsing."""
    lines = code.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    return (
        f'<!--gojeera:code={quote(language, safe="")}-->'
        + '<br>'.join(map(code_span, lines))
        + _CODE_END
    )


def _decode_code_blocks(children: list[Token]) -> list[Token]:
    """Collapse delimited code lines into one literal token for Textual and ADF."""
    result = []
    start = None
    for child in children:
        if child.type == 'html_inline' and (match := _CODE_START.fullmatch(child.content)):
            start = len(result)
            language = unquote(match.group(1))
        elif start is not None and child.type == 'html_inline' and child.content == _CODE_END:
            lines = result[start + 1 :]
            if all(part.type in ('code_inline', 'hardbreak', 'text') for part in lines):
                code = Token('code_inline', 'code', 0)
                code.content = ''.join(
                    '\n' if part.type == 'hardbreak' else part.content for part in lines
                )
                code.meta['block_language'] = language
                result[start:] = [code]
                start = None
                continue
            start = None
        result.append(child)
    return result


def _decode_cell(token: Token, table: Token) -> None:
    _decode_prefix(token, table)
    children = token.children
    if not children:
        return
    decode_cell_inlines(children)
    if '<!--gojeera:code=' in token.content:
        token.children = _decode_code_blocks(children)


def decode_cell_inlines(children: list[Token]) -> None:
    """Decode breaks and inline metadata in paragraphs and list items alike."""
    for index, child in enumerate(children):
        if child.type != 'html_inline':
            continue
        if re.fullmatch(r'<br\s*/?>', child.content, re.IGNORECASE):
            child.type = 'hardbreak'
            child.content = ''
            child.meta['table_break'] = True
            continue
        if index + 1 >= len(children) or children[index + 1].type != 'code_inline':
            continue
        following = children[index + 1]
        if child.content == '<!--gojeera:inline-->':
            following.meta['literal_code'] = True
        elif match := _STATUS.fullmatch(child.content):
            attrs = {'color': match[1], 'text': following.content}
            if match[2]:
                attrs['localId'] = unquote(match[2])
            following.meta['status'] = attrs
        else:
            continue
        child.type = 'text'
        child.content = ''


def _resolve_spans(rows: list[list[Token]], table: Token) -> None:
    """Apply valid merges, or distribute formatting across newly independent cells."""
    for y, row in enumerate(rows):
        for x, cell in enumerate(row):
            width, height = cell.meta.get('span', (1, 1))
            attrs = cell.meta.get('formatting', {})
            widths = attrs.get('colwidth')
            if widths and len(widths) != width:
                _warn(table, 'Ignored column widths that do not match the cell span')
                del attrs['colwidth']
                widths = None
            if 'span' not in cell.meta:
                continue
            region = [line[x : x + width] for line in rows[y : y + height]]
            fits = len(region) == height and all(len(line) == width for line in region)
            if fits and all(
                other is cell or not (other.content or other.meta)
                for line in region
                for other in line
            ):
                for line in region:
                    for other in line:
                        if other is not cell:
                            other.meta['covered'] = True
                continue

            del cell.meta['span']
            kind = cell.meta.get('adf_cell_type', 'tableHeader' if y == 0 else 'tableCell')
            for line in region:
                for column, other in enumerate(line):
                    if other.meta.get('covered') or 'span' in other.meta:
                        continue
                    other.meta.setdefault('adf_cell_type', kind)
                    if attrs:
                        formatting = other.meta.setdefault('formatting', {})
                        if 'background' in attrs:
                            formatting.setdefault('background', attrs['background'])
                        if widths and (other is cell or 'colwidth' not in formatting):
                            formatting['colwidth'] = [widths[column]]


def tables_plugin(md: MarkdownIt) -> None:
    """Decode table-only markup for both Textual and ADF conversion."""

    def process_cells(state: StateCore) -> None:
        table = None
        rows: list[list[Token]] = []
        for token in state.tokens:
            if token.type == 'table_open':
                table = token
                rows = []
            elif table is not None:
                if token.type == 'tr_open':
                    rows.append([])
                elif token.type == 'inline':
                    _decode_cell(token, table)
                    rows[-1].append(token)
                elif token.type == 'table_close':
                    _resolve_spans(rows, table)
                    table.meta['cells'] = [cell.meta for row in rows for cell in row]
                    table = None

    md.inline.ruler.before('html_inline', 'adf_list_markup', _list_markup)
    md.core.ruler.after('inline', 'adf_tables', process_cells)
