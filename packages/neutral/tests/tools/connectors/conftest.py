import pytest


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # Live vendor checks reach the internet, so they run only when selected by marker.
    selected = config.getoption("markexpr") or ""
    if "live_connectors" in selected and "not live_connectors" not in selected:
        return
    skip = pytest.mark.skip(reason="live vendor check; run with -m live_connectors")
    for item in items:
        if item.get_closest_marker("live_connectors"):
            item.add_marker(skip)
