import asyncio
import inspect
from pathlib import Path

import pytest
import pytest_textual_snapshot
from rich.console import Console
from syrupy import SnapshotAssertion
from textual.app import App
from textual.pilot import Pilot


class GojeeraSVGExtension(pytest_textual_snapshot.SVGImageExtension):
    file_extension = 'svg'

    @classmethod
    def dirname(cls, *, test_location) -> str:
        # Keep the shared baseline directory independent of test package depth.
        return str(Path(__file__).parents[1] / '__snapshots__' / test_location.basename)


def _main_screen_loading_in_progress(screen) -> bool:
    if hasattr(screen, 'search_results_container'):
        if bool(getattr(screen, '_active_work_item_load_key', None)):
            return True
        if bool(getattr(screen, 'is_loading', False)):
            return True
        if bool(getattr(getattr(screen, 'details_container', None), 'loading', False)):
            return True
        if bool(getattr(getattr(screen, 'unified_search_bar', None), 'search_in_progress', False)):
            return True
        if bool(getattr(getattr(screen, 'search_results_container', None), 'is_loading', False)):
            return True
        if bool(
            getattr(
                getattr(screen, 'search_results_list', None), 'is_pending_initial_render', False
            )
        ):
            return True
    return False


def _screen_loading_in_progress(screen) -> bool:
    if _main_screen_loading_in_progress(screen):
        return True

    for node in screen.walk_children(with_self=True):
        if not bool(getattr(node, 'display', True)) or not bool(getattr(node, 'visible', True)):
            continue
        for attribute_name in ('is_loading', 'search_in_progress', '_is_loading'):
            if bool(getattr(node, attribute_name, False)):
                return True
    return False


def _snapshot_loading_in_progress(app: App) -> bool:
    for screen in app.screen_stack:
        if _screen_loading_in_progress(screen):
            return True

    return _screen_loading_in_progress(app.screen)


async def wait_for_snapshot_stability(pilot: Pilot, *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout

    while True:
        await pilot.wait_for_scheduled_animations()
        await pilot.pause()

        if not _snapshot_loading_in_progress(pilot.app):
            await pilot.wait_for_scheduled_animations()
            await pilot.pause()
            if not _snapshot_loading_in_progress(pilot.app):
                return

        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError('Timed out waiting for snapshot state to settle')


@pytest.fixture
def snap_compare(snapshot: SnapshotAssertion, request: pytest.FixtureRequest):
    """Compare snapshots after globally settling async UI state."""
    snapshot = snapshot.use_extension(GojeeraSVGExtension)

    def compare(
        app: str | Path | App,
        press=(),
        terminal_size: tuple[int, int] = (80, 24),
        run_before=None,
    ) -> bool:
        from textual._doc import take_svg_screenshot
        from textual._import_app import import_app

        node = request.node

        if isinstance(app, App):
            app_instance = app
            app_path = ''
        else:
            path = Path(app)
            if path.is_absolute():
                app_path = str(path.resolve())
                app_instance = import_app(app_path)
            else:
                resolved = (node.path.parent / app).resolve()
                app_path = str(resolved)
                app_instance = import_app(app_path)

        async def run_before_settled(pilot: Pilot) -> None:
            if run_before is not None:
                result = run_before(pilot)
                if inspect.isawaitable(result):
                    await result
            await wait_for_snapshot_stability(pilot)

        actual_screenshot = take_svg_screenshot(
            app=app_instance,
            press=press,
            terminal_size=terminal_size,
            run_before=run_before_settled,
        )
        console = Console(legacy_windows=False, force_terminal=True)
        pseudo_app = pytest_textual_snapshot.PseudoApp(
            pytest_textual_snapshot.PseudoConsole(console.legacy_windows, console.size)
        )

        result = snapshot == actual_screenshot

        custom_execution_index = (
            snapshot._execution_name_index.get(snapshot._custom_index)
            if snapshot._custom_index
            else None
        )
        execution_index = (
            custom_execution_index
            if isinstance(custom_execution_index, int)
            else snapshot.num_executions - 1
        )
        assertion_result = snapshot.executions.get(execution_index)
        snapshot_exists = (
            execution_index in snapshot.executions
            and assertion_result
            and assertion_result.final_data is not None
        )

        expected_svg_text = str(snapshot)
        full_path, line_number, name = node.reportinfo()
        data = (
            result,
            expected_svg_text,
            actual_screenshot,
            pseudo_app,
            full_path,
            line_number,
            name,
            inspect.getdoc(node.function) or '',
            app_path,
            snapshot_exists,
        )
        data_path = pytest_textual_snapshot.node_to_report_path(request.node)
        data_path.write_bytes(pytest_textual_snapshot.pickle.dumps(data))

        return result

    return compare
