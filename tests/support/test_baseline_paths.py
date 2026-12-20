from pathlib import Path

from syrupy.location import PyTestLocation

from tests.support.snapshots import GojeeraSVGExtension


def test_baseline_directory_is_shared_across_test_packages(request):
    location = PyTestLocation(request.node)
    directory = GojeeraSVGExtension.dirname(test_location=location)
    assert Path(directory) == Path(__file__).parents[1] / '__snapshots__' / Path(__file__).stem
