"""Fixtures for ACWD Water Usage tests."""
from __future__ import annotations

from collections.abc import Generator

import pytest
import responses

from .fake_portal import FakePortal


@pytest.fixture(autouse=True)
def _home_assistant(request: pytest.FixtureRequest) -> None:
    """Start the recorder (a dependency) and load custom_components/.

    The recorder fixture must come before ``hass``. Client-only tests in
    test_api.py don't need Home Assistant at all.
    """
    if request.module.__name__.endswith("test_api"):
        return
    request.getfixturevalue("recorder_mock")
    request.getfixturevalue("enable_custom_integrations")


@pytest.fixture
def portal() -> Generator[FakePortal]:
    """A fake ACWD portal behind the requests library."""
    fake = FakePortal()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        fake.install(rsps)
        yield fake
