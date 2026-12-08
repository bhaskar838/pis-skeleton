"""The in-memory policy and meter as fixtures."""

from __future__ import annotations

import pytest

from dcs_model_gateway.testing import FixedPolicy, ListMeter


@pytest.fixture
def policy() -> FixedPolicy:
    return FixedPolicy()


@pytest.fixture
def meter() -> ListMeter:
    return ListMeter()
