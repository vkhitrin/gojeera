from gojeera.components.work_item.work_item_attachments import WorkItemAttachmentsWidget
from tests.support.test_helpers import (
    assert_confirmation_screen,
    assert_snapshot_matches,
    focus_work_item_tab,
)


async def open_confirmation_screen_via_delete_attachment(pilot):
    await focus_work_item_tab(pilot, work_item_key='ENG-3', right_presses=1)

    attachments_widget = pilot.app.screen.query_one(WorkItemAttachmentsWidget)
    attachments_widget.table.focus()
    await pilot.pause()

    await pilot.press('ctrl+d')
    await pilot.pause()

    screen = assert_confirmation_screen(pilot.app.screen)
    assert screen.message == 'Are you sure you want to delete the file?', (
        f'Expected delete file message, got: {screen.message}'
    )


OPEN = open_confirmation_screen_via_delete_attachment


class TestConfirmationScreen:
    def test_confirmation_screen_via_delete_attachment(
        self, snap_compare, mock_configuration, mock_jira_api_with_search_results, mock_user_info
    ):
        assert_snapshot_matches(snap_compare, mock_configuration, mock_user_info, OPEN)
