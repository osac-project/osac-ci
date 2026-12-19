from __future__ import annotations

from collections.abc import Iterator

import pytest
from helpers import ROOT

from osac_ci.policy import Policy, load_policy


@pytest.fixture(scope="session")
def osac_policy() -> Policy:
    return load_policy(ROOT / "policy" / "osac.yml")


@pytest.fixture(scope="session")
def toy_policy() -> Policy:
    return load_policy(ROOT / "policy" / "toy.yml")


@pytest.fixture(autouse=True)
def _no_dispatch_remembered_between_tests() -> Iterator[None]:
    """The service remembers in memory which E2E runs it started (a started run is not started twice); a test must not
    inherit that of another."""
    from osac_ci.service import reconcile

    reconcile._DISPATCHED.clear()  # noqa: SLF001 - the state is the module's
    yield
    reconcile._DISPATCHED.clear()  # noqa: SLF001
