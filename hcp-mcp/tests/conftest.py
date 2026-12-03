import pytest

from hcp_mcp.config import ClusterConfig


@pytest.fixture
def cluster():
    return ClusterConfig(name="lab", domain="hcp.example.com", user="u", password="pw#Secret1",
                         hash="sha256", tenant="t1", write_allowlist=("dev",))


@pytest.fixture
def admin_cluster():
    return ClusterConfig(name="lab", domain="hcp.example.com", user="admin", password="pw#Secret1",
                         hash="sha256", tenant=None, write_allowlist=())


async def no_sleep(_seconds):
    return None
