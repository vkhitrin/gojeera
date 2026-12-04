from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

from httpx import Response
import pytest
import respx
from textual.widgets import TextArea

from gojeera.app import JiraApp
from gojeera.components.screens.comment_screen import CommentScreen
from gojeera.components.screens.confirmation_screen import ConfirmationScreen
from gojeera.components.work_item.work_item_comments import (
    CommentsScrollView,
    WorkItemCommentsWidget,
    _convert_comment_bodies,
)
from gojeera.internal.jira.controller import APIController, APIControllerResponse
from gojeera.internal.models.jira import JiraUser
from gojeera.internal.models.work_items import WorkItemComment
from gojeera.widgets.markdown.gojeera_markdown import (
    ExtendedMarkdownParagraph,
    get_attachment_reference_filename,
)
from gojeera.widgets.navigation.extended_tabbed_content import ExtendedTabbedContent
from gojeera.widgets.selection.vim_select import VimSelect

from .test_comment_screen import with_comment_snapshot_assertion
from .test_helpers import (
    accept_confirmation,
    find_markdown_paragraph_containing_text,
    focus_work_item_tab,
    navigate_to_comments_tab,
    wait_for_screen_to_settle,
    wait_for_worker_idle,
    wait_until,
)

SUPPORT_WORK_ITEM_KEY = 'SUP-1'
MISSING_ADD_COMMENT_PERMISSION_ERROR = (
    'Missing required permission(s) to add comments: ADD_COMMENTS'
)
SUPPORT_INTERNAL_COMMENT_TEXT = (
    'Follow-up internal note: dispatch checklist is ready for field engineering.'
)


@asynccontextmanager
async def _comment_widget_context(mock_configuration, mock_user_info):
    app = JiraApp(settings=mock_configuration, user_info=mock_user_info)
    async with app.run_test() as pilot:
        await navigate_to_comments_tab(pilot, 'ENG-3')
        yield pilot, app.query_one(WorkItemCommentsWidget)


@pytest.fixture
def comment_widget_context(
    mock_configuration,
    mock_jira_api_with_search_results,
    mock_user_info,
):
    del mock_jira_api_with_search_results
    return lambda: _comment_widget_context(mock_configuration, mock_user_info)


@pytest.fixture
def tracked_comment_context(comment_widget_context):
    @asynccontextmanager
    async def context(monkeypatch):
        async with comment_widget_context() as (_pilot, comments_widget):
            mount, author = _track_comment_mount(monkeypatch, comments_widget)
            yield comments_widget, mount, author

    return context


def _track_comment_mount(monkeypatch, comments_widget: WorkItemCommentsWidget):
    scroll_view = comments_widget.comments_scroll_view
    mount = AsyncMock(side_effect=scroll_view.mount)
    monkeypatch.setattr(scroll_view, 'mount', mount)
    author = JiraUser(account_id='user-1', active=True, display_name='User One')
    return mount, author


async def _set_comments_and_wait(
    comments_widget: WorkItemCommentsWidget,
    mount: AsyncMock,
    comments: list[WorkItemComment],
    *,
    expected_mounts: int,
    timeout: float,
) -> None:
    comments_widget.comments = comments
    await wait_until(
        lambda: (
            mount.await_count == expected_mounts
            and comments_widget.displayed_count == len(comments)
        ),
        timeout=timeout,
    )


def test_comment_body_batch_conversion_preserves_plain_and_adf_content() -> None:
    author = JiraUser(account_id='user-1', active=True, display_name='User One')
    comments = [
        WorkItemComment(id='plain', author=author, body='Plain text'),
        WorkItemComment(
            id='adf',
            author=author,
            body=_adf_doc({'type': 'paragraph', 'content': [{'type': 'text', 'text': 'ADF text'}]}),
        ),
    ]

    assert _convert_comment_bodies(comments, None, {}, []) == ['Plain text', 'ADF text\n']


@pytest.mark.parametrize(
    ('comment_count', 'expected_mount_sizes'),
    [
        (2, [2]),
        (41, [20, 20, 1]),
    ],
)
async def test_comment_refresh_batches_rendered_comments(
    monkeypatch,
    tracked_comment_context,
    comment_count: int,
    expected_mount_sizes: list[int],
) -> None:
    async with tracked_comment_context(monkeypatch) as (comments_widget, mount, author):
        await _set_comments_and_wait(
            comments_widget,
            mount,
            [
                WorkItemComment(id=f'batch-{index}', author=author, body=f'Comment {index}')
                for index in range(comment_count)
            ],
            expected_mounts=len(expected_mount_sizes),
            timeout=5.0,
        )
        assert [len(call.args) for call in mount.await_args_list] == expected_mount_sizes


async def test_comment_pagination_converts_and_mounts_only_the_new_page(
    monkeypatch,
    comment_widget_context,
) -> None:
    async with comment_widget_context() as (_pilot, comments_widget):
        scroll_view = comments_widget.comments_scroll_view
        author = JiraUser(account_id='user-1', active=True, display_name='User One')
        existing = [
            WorkItemComment(
                id=f'page-1-{index}',
                author=author,
                body=f'Existing {index}',
                updated=datetime(2026, 8, 8 - index, tzinfo=UTC),
            )
            for index in range(2)
        ]
        comments_widget.comments = existing
        await wait_until(lambda: comments_widget.displayed_count == 2, timeout=3.0)

        original_mount = scroll_view.mount
        mount = AsyncMock(side_effect=original_mount)
        monkeypatch.setattr(scroll_view, 'mount', mount)
        convert = Mock(wraps=_convert_comment_bodies)
        monkeypatch.setattr(
            'gojeera.components.work_item.work_item_comments._convert_comment_bodies',
            convert,
        )
        older_comment = WorkItemComment(
            id='page-2-1',
            author=author,
            body='Older page',
            updated=datetime(2026, 8, 1, tzinfo=UTC),
        )

        comments_widget.comments = [*existing, older_comment]
        await wait_until(lambda: comments_widget.displayed_count == 3, timeout=3.0)

        convert.assert_called_once()
        converted_comments = convert.call_args.args[0]
        assert [comment.id for comment in converted_comments] == ['page-2-1']
        mount.assert_awaited_once()
        mount_call = mount.await_args
        assert mount_call is not None
        assert len(mount_call.args) == 1


@pytest.mark.parametrize('edited_index', [0, 1])
async def test_comment_edit_reuses_unchanged_widgets_and_keeps_selection(
    monkeypatch,
    comment_widget_context,
    edited_index,
) -> None:
    async with comment_widget_context() as (_pilot, comments_widget):
        author = JiraUser(account_id='user-1', active=True, display_name='User One')
        existing = [
            WorkItemComment(
                id=f'edit-{index}',
                author=author,
                body=f'Before {index}',
                updated=datetime(2026, 8, 7 - index, tzinfo=UTC),
            )
            for index in range(2)
        ]
        comments_widget.comments = existing
        await wait_until(lambda: comments_widget.displayed_count == 2, timeout=3.0)

        previous_containers = list(comments_widget.comment_containers)
        scroll_view = comments_widget.comments_scroll_view
        assert scroll_view.select_comment_at(0)
        convert = Mock(wraps=_convert_comment_bodies)
        monkeypatch.setattr(
            'gojeera.components.work_item.work_item_comments._convert_comment_bodies',
            convert,
        )
        edited = WorkItemComment(
            id=existing[edited_index].id,
            author=author,
            body='After edit',
            updated=(
                existing[0].updated if edited_index == 0 else datetime(2026, 8, 8, tzinfo=UTC)
            ),
        )

        unchanged_index = 1 - edited_index
        comments_widget.comments = [edited, existing[unchanged_index]]
        await wait_until(
            lambda: (
                len(comments_widget.comment_containers) == 2
                and comments_widget.comment_containers[0]._comment_body == 'After edit'
            ),
            timeout=3.0,
        )

        convert.assert_called_once()
        converted_comments = convert.call_args.args[0]
        assert converted_comments == [edited]
        assert comments_widget.comment_containers[1] is previous_containers[unchanged_index]
        assert list(scroll_view.children) == comments_widget.comment_containers
        assert scroll_view.selected_comment is not None
        assert scroll_view.selected_comment._comment_id == 'edit-0'


async def test_comment_edit_preserves_scroll_position(comment_widget_context) -> None:
    async with comment_widget_context() as (pilot, comments_widget):
        author = JiraUser(account_id='user-1', active=True, display_name='User One')
        existing = [
            WorkItemComment(
                id=f'comment-{index}',
                author=author,
                body=f'Comment {index}\n\nAdditional context.',
                updated=datetime(2026, 8, 8, 0, 20 - index, tzinfo=UTC),
            )
            for index in range(20)
        ]
        comments_widget.comments = existing
        await wait_until(lambda: comments_widget.displayed_count == len(existing))
        scroll_view = comments_widget.comments_scroll_view
        await pilot.pause()
        scroll_view.scroll_to(y=scroll_view.max_scroll_y // 2, animate=False, immediate=True)
        await pilot.pause()
        previous_y = scroll_view.scroll_y
        assert previous_y > 0

        edited = WorkItemComment(
            id=existing[-1].id,
            author=author,
            body='Edited comment\n\nAdditional context.',
            updated=datetime(2026, 8, 8, 1, tzinfo=UTC),
        )
        comments_widget.comments = [*existing[:-1], edited]
        await wait_until(lambda: comments_widget.comment_containers[0]._comment_id == edited.id)
        await pilot.pause()

        assert scroll_view.scroll_y == previous_y


def test_assigning_work_item_does_not_preload_comment_permissions() -> None:
    comments_widget = WorkItemCommentsWidget()
    get_permissions = AsyncMock()
    comments_widget._permission_cache.get = get_permissions

    comments_widget.work_item_key = 'ENG-1'

    get_permissions.assert_not_awaited()


def _find_attachment_offset(paragraph: ExtendedMarkdownParagraph, filename: str) -> tuple[int, int]:
    return next(
        (x, y)
        for y in range(paragraph.size.height)
        for x in range(paragraph.size.width)
        if get_attachment_reference_filename(paragraph.get_style_at(x, y)) == filename
    )


def _build_rendered_comment(*, comment_id: str, body: dict, rendered_body: str) -> dict:
    return {
        'id': comment_id,
        'created': '2026-04-05T17:32:00.000+0000',
        'updated': '2026-04-05T17:32:00.000+0000',
        'author': {
            'accountId': 'user-1',
            'active': True,
            'displayName': 'Vadim Khitrin',
            'emailAddress': 'vadim@example.com',
        },
        'body': body,
        'renderedBody': rendered_body,
    }


def _adf_doc(*content: dict) -> dict:
    return {
        'type': 'doc',
        'version': 1,
        'content': list(content),
    }


def _media_file_node(file_id: str, **attrs: str) -> dict:
    return {
        'type': 'media',
        'attrs': {
            'id': file_id,
            'type': 'file',
            **attrs,
        },
    }


def _mock_rendered_comments(*comments: dict) -> None:
    respx.get(
        url__regex=r'https://example\.atlassian\.acme\.net/rest/api/3/issue/ENG-1/comment\?.*expand=renderedBody.*'
    ).mock(return_value=Response(200, json={'comments': list(comments)}))


def _assert_rendered_comments_snapshot(
    snap_compare,
    mock_configuration,
    mock_user_info,
    rendered_comment: dict,
) -> None:
    _mock_rendered_comments(rendered_comment)

    app = JiraApp(settings=mock_configuration, user_info=mock_user_info)

    assert snap_compare(
        app,
        terminal_size=(120, 40),
        run_before=open_comments_tab_with_fetched_inline_file,
    )


def _assert_comments_snapshot(snap_compare, app: JiraApp, run_before) -> None:
    assert snap_compare(app, terminal_size=(120, 40), run_before=run_before)


def _build_rendered_comments_snapshot_test(rendered_comment: dict):
    def decorator(_):
        def test_case(
            self,
            snap_compare,
            mock_configuration,
            mock_user_info,
            mock_jira_search_with_results,
            mock_jira_api_with_search_results,
        ):
            _assert_rendered_comments_snapshot(
                snap_compare,
                mock_configuration,
                mock_user_info,
                rendered_comment,
            )

        return test_case

    return decorator


@pytest.fixture
def mock_missing_add_comment_permission(monkeypatch):
    def apply(app: JiraApp) -> AsyncMock:
        validate_permissions = AsyncMock(
            return_value=APIControllerResponse(
                success=False,
                error=MISSING_ADD_COMMENT_PERMISSION_ERROR,
            )
        )
        monkeypatch.setattr(APIController, 'validate_work_item_permissions', validate_permissions)
        return validate_permissions

    return apply


@pytest.fixture
def created_internal_support_comment() -> WorkItemComment:
    return WorkItemComment(
        id='231771',
        author=JiraUser(
            account_id='555000:11111111-1111-1111-1111-111111111111',
            active=True,
            display_name='Rook Hydra',
            email='rook.hydra@acme.example.com',
        ),
        created=datetime.fromisoformat('2026-02-02T10:20:00+02:00'),
        updated=datetime.fromisoformat('2026-02-02T10:20:00+02:00'),
        body=SUPPORT_INTERNAL_COMMENT_TEXT,
        jsd_public=False,
    )


@pytest.fixture
def mock_created_internal_support_comment(monkeypatch, created_internal_support_comment):
    def apply(app: JiraApp) -> AsyncMock:
        add_comment = AsyncMock(
            return_value=APIControllerResponse(
                success=True,
                result=created_internal_support_comment,
            )
        )
        monkeypatch.setattr(app.api, 'add_comment', add_comment)
        return add_comment

    return apply


INLINE_FILE_RENDERED_COMMENT = _build_rendered_comment(
    comment_id='comment-inline-file',
    body=_adf_doc(
        {
            'type': 'paragraph',
            'content': [
                {'type': 'text', 'text': 'End result:'},
                _media_file_node(
                    'e2efe69b-4f1f-4ee0-a223-b915c960bbb5',
                    localId='b218b489a88a',
                ),
            ],
        }
    ),
    rendered_body=(
        '<p>End result: '
        '<a href="/rest/api/3/attachment/content/74914" '
        'data-media-services-id="e2efe69b-4f1f-4ee0-a223-b915c960bbb5" '
        'data-attachment-name="API Telemetry_2026-03-29-2026-04-05.pdf">'
        'API Telemetry_2026-03-29-2026-04-05.pdf'
        '</a></p>'
    ),
)


MEDIA_GROUP_RENDERED_COMMENT = _build_rendered_comment(
    comment_id='comment-media-group',
    body=_adf_doc(
        {
            'type': 'mediaGroup',
            'content': [
                _media_file_node('attachment-1', collection=''),
                _media_file_node('attachment-2', collection=''),
            ],
        }
    ),
    rendered_body=(
        '<div>'
        '<a href="/rest/api/3/attachment/content/20001" '
        'data-media-services-id="attachment-1" '
        'data-attachment-name="rollout-diagram.png">'
        'rollout-diagram.png'
        '</a>'
        '<a href="/rest/api/3/attachment/content/20002" '
        'data-media-services-id="attachment-2" '
        'data-attachment-name="field-notes.pdf">'
        'field-notes.pdf'
        '</a>'
        '</div>'
    ),
)


async def open_comments_tab_and_verify(pilot):
    await navigate_to_comments_tab(pilot, 'ENG-3')

    comments_scroll = pilot.app.screen.query_one(CommentsScrollView)
    comments_scroll.focus()
    await pilot.pause()


async def create_comment_and_verify(pilot):
    await navigate_to_comments_tab(pilot, 'ENG-3')
    comments_widget = pilot.app.screen.query_one(WorkItemCommentsWidget)
    initial_count = comments_widget.displayed_count

    await pilot.press('ctrl+n')
    await wait_until(lambda: isinstance(pilot.app.screen, CommentScreen), timeout=3.0)

    screen = pilot.app.screen
    assert isinstance(screen, CommentScreen)
    assert screen.mode == 'new'

    textarea = screen.query_one(TextArea)
    textarea.focus()
    await wait_until(lambda: textarea.has_focus, timeout=3.0)

    test_comment = 'This is a new test comment added via the UI.'
    textarea.insert(test_comment)
    await wait_until(lambda: not screen.save_button.disabled, timeout=3.0)

    assert not screen.save_button.disabled, 'Save button should be enabled'
    screen.save_button.press()

    await wait_until(lambda: not isinstance(pilot.app.screen, CommentScreen), timeout=3.0)
    await wait_for_screen_to_settle(pilot)

    assert not isinstance(pilot.app.screen, CommentScreen)
    comments_widget = pilot.app.screen.query_one(WorkItemCommentsWidget)
    await wait_until(lambda: comments_widget.displayed_count == initial_count + 1, timeout=3.0)
    await wait_for_worker_idle(pilot)


async def delete_comment_and_verify(pilot):
    await focus_work_item_tab(
        pilot,
        work_item_key='ENG-3',
        right_presses=5,
        step_delay=0.1,
        final_delay=0.5,
    )

    comments_widget = pilot.app.screen.query_one(WorkItemCommentsWidget)
    initial_count = comments_widget.displayed_count

    assert initial_count > 0, 'Should have at least one comment to delete'

    comments_scroll = pilot.app.screen.query_one(CommentsScrollView)
    comments_scroll.focus()
    await pilot.pause()

    await pilot.press('ctrl+d')
    await wait_until(lambda: isinstance(pilot.app.screen, ConfirmationScreen), timeout=3.0)
    await accept_confirmation(pilot)

    assert not isinstance(pilot.app.screen, ConfirmationScreen)

    comments_widget = pilot.app.screen.query_one(WorkItemCommentsWidget)
    await wait_until(lambda: comments_widget.displayed_count == initial_count - 1, timeout=3.0)
    new_count = comments_widget.displayed_count

    assert new_count == initial_count - 1, f'Expected {initial_count - 1} comments, got {new_count}'
    assert new_count == 0, f'Expected 0 comments after deletion, got {new_count}'


async def open_comments_tab_and_hover_attachment_tooltip(pilot):
    await focus_work_item_tab(
        pilot,
        work_item_key='ENG-1',
        right_presses=5,
        step_delay=0.1,
        final_delay=0.3,
    )

    comments_widget = pilot.app.screen.query_one(WorkItemCommentsWidget)
    comments_widget.comments = [
        WorkItemComment(
            id='comment-with-attachment',
            author=JiraUser(
                account_id='user-1',
                active=True,
                display_name='Rook Hydra',
                email='rook.hydra@acme.example.com',
            ),
            created=datetime(2026, 2, 5, 11, 23, tzinfo=UTC),
            updated=datetime(2026, 2, 5, 11, 23, tzinfo=UTC),
            body=_adf_doc(
                {
                    'type': 'paragraph',
                    'content': [{'type': 'text', 'text': 'Attached file:'}],
                },
                {
                    'type': 'mediaSingle',
                    'content': [_media_file_node('attachment-1', alt='image-20260205-112310.png')],
                },
            ),
        )
    ]
    await pilot.pause(0.5)

    attachment_paragraph = find_markdown_paragraph_containing_text(
        pilot.app.screen,
        'image-20260205-112310.png',
    )
    link_offset = _find_attachment_offset(attachment_paragraph, 'image-20260205-112310.png')
    await pilot.hover(attachment_paragraph, offset=link_offset)
    await pilot.pause(1.0)


async def open_comments_tab_with_fetched_inline_file(pilot):
    await focus_work_item_tab(
        pilot,
        work_item_key='ENG-1',
        right_presses=5,
        step_delay=0.1,
        final_delay=0.5,
    )


class TestWorkItemComments:
    @with_comment_snapshot_assertion(open_comments_tab_and_verify)
    def test_comments_display(self): ...

    def test_delete_comment(
        self,
        snap_compare,
        mock_configuration,
        mock_jira_api_with_comment_deletion,
        mock_user_info,
    ):
        app = JiraApp(settings=mock_configuration, user_info=mock_user_info)
        assert snap_compare(app, terminal_size=(120, 40), run_before=delete_comment_and_verify)

    def test_create_comment(
        self,
        snap_compare,
        mock_configuration,
        mock_jira_api_with_comment_creation,
        mock_user_info,
    ):
        app = JiraApp(settings=mock_configuration, user_info=mock_user_info)
        assert snap_compare(app, terminal_size=(120, 40), run_before=create_comment_and_verify)

    async def test_add_comment_action_is_hidden_without_add_comment_permission(
        self,
        mock_configuration,
        mock_jira_api_with_search_results,
        mock_missing_add_comment_permission,
        mock_user_info,
    ):
        app = JiraApp(settings=mock_configuration, user_info=mock_user_info)
        validate_permissions = mock_missing_add_comment_permission(app)

        async with app.run_test(size=(120, 40)) as pilot:
            await navigate_to_comments_tab(pilot, SUPPORT_WORK_ITEM_KEY)
            comments_widget = pilot.app.screen.query_one(WorkItemCommentsWidget)
            await wait_until(lambda: not comments_widget.can_add_comment, timeout=3.0)

            assert validate_permissions.await_count >= 1
            assert not comments_widget.can_add_comment
            assert pilot.app.check_action('new_comment', ()) is False

            comments_scroll_view = pilot.app.screen.query_one(CommentsScrollView)
            assert comments_scroll_view.check_action('new_comment', ()) is False

            tabs = pilot.app.screen.query_one(ExtendedTabbedContent)
            assert tabs.check_action('add_comment', ()) is False

            await pilot.press('ctrl+n')
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()

            assert not isinstance(pilot.app.screen, CommentScreen)
            assert any(
                call.args and call.args[0] == SUPPORT_WORK_ITEM_KEY
                for call in validate_permissions.await_args_list
            )

    def test_service_desk_internal_comment_creation_displays_two_comments(
        self,
        snap_compare,
        mock_configuration,
        mock_created_internal_support_comment,
        mock_jira_api_with_search_results,
        mock_user_info,
    ):
        app = JiraApp(settings=mock_configuration, user_info=mock_user_info)
        add_comment = mock_created_internal_support_comment(app)

        async def create_internal_service_desk_comment(pilot):
            await navigate_to_comments_tab(pilot, SUPPORT_WORK_ITEM_KEY)
            comments_widget = pilot.app.screen.query_one(WorkItemCommentsWidget)
            await wait_until(lambda: comments_widget.displayed_count == 1, timeout=3.0)

            await pilot.press('ctrl+n')
            await wait_until(lambda: isinstance(pilot.app.screen, CommentScreen), timeout=3.0)
            screen = pilot.app.screen
            assert isinstance(screen, CommentScreen)
            assert screen.show_service_desk_visibility_toggle

            visibility_select = screen.query_one('#comment-visibility-select', VimSelect)
            visibility_select.value = 'internal'
            await pilot.pause()
            assert screen.jsd_public is False

            textarea = screen.query_one(TextArea)
            textarea.insert(SUPPORT_INTERNAL_COMMENT_TEXT)
            await wait_until(lambda: not screen.save_button.disabled, timeout=3.0)
            screen.save_button.press()

            await wait_until(lambda: not isinstance(pilot.app.screen, CommentScreen), timeout=3.0)
            await wait_for_screen_to_settle(pilot)
            comments_widget = pilot.app.screen.query_one(WorkItemCommentsWidget)
            await wait_until(lambda: comments_widget.displayed_count == 2, timeout=3.0)

        _assert_comments_snapshot(
            snap_compare,
            app,
            create_internal_service_desk_comment,
        )
        add_comment.assert_awaited_once_with(
            SUPPORT_WORK_ITEM_KEY,
            SUPPORT_INTERNAL_COMMENT_TEXT,
            jsd_public=False,
        )

    @with_comment_snapshot_assertion(
        open_comments_tab_and_hover_attachment_tooltip,
        configure_app=lambda app: setattr(app, '_disable_tooltips', False),
    )
    def test_attachment_tooltip_snapshot(self): ...

    @_build_rendered_comments_snapshot_test(INLINE_FILE_RENDERED_COMMENT)
    def test_fetched_comments_use_rendered_body_for_inline_file_snapshot(self): ...

    @_build_rendered_comments_snapshot_test(MEDIA_GROUP_RENDERED_COMMENT)
    def test_fetched_comments_use_rendered_body_for_media_group_snapshot(self): ...
