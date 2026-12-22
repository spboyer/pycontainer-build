"""Fixtures shared across test modules."""
import pytest

from lockfile_helpers import _SimpleIndex
from skip_policy import pytest_collection_modifyitems as pytest_collection_modifyitems


@pytest.fixture
def indexes():
    servers = []

    def create(*wheels):
        servers.append(_SimpleIndex(wheels))
        return servers[-1]

    yield create
    for server in servers:
        server.close()
