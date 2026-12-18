"""Fixtures shared across test modules."""
import pytest

from lockfile_helpers import _SimpleIndex


@pytest.fixture
def indexes():
    servers = []

    def create(*wheels):
        servers.append(_SimpleIndex(wheels))
        return servers[-1]

    yield create
    for server in servers:
        server.close()
