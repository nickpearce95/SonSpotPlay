import asyncio

import pytest


@pytest.fixture
def run():
    """Run a coroutine to completion (keeps the tests free of pytest plugins)."""
    return lambda coro: asyncio.run(coro)
