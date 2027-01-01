# version: 0.1.0
"""Shared fixtures. `async def` tests run with asyncio.run, so no pytest plugin is needed."""

import asyncio
import inspect

import pytest

from fakes import make_app


def pytest_pyfunc_call(pyfuncitem):
    if not inspect.iscoroutinefunction(pyfuncitem.obj):
        return None
    arguments = {name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}
    asyncio.run(pyfuncitem.obj(**arguments))
    return True


@pytest.fixture
def app(tmp_path):
    app = make_app(tmp_path)
    yield app
    app.db.close()
