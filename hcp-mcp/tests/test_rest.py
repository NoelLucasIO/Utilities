import hashlib

import httpx
import pytest
import respx

from hcp_mcp import rest
from hcp_mcp.client import HcpClient
from tests.conftest import no_sleep

NS = "https://dev.t1.hcp.example.com/rest"

HEAD_HEADERS = {
    "X-HCP-Type": "object", "X-HCP-Size": "11", "X-HCP-Hash": "SHA-256 ABCDEF",
    "X-HCP-VersionId": "123", "X-HCP-IngestTime": "1796083200", "X-HCP-IngestTimeString": "2026-12-01T00:00:00+0000",
    "X-HCP-RetentionString": "Deletion Allowed", "X-HCP-RetentionHold": "false", "X-HCP-Shred": "false",
    "X-HCP-Index": "true", "X-HCP-CustomMetadata": "true",
    "X-HCP-CustomMetadataAnnotations": "default;120,invoice;48", "Content-Type": "text/plain",
}

LISTING = """<?xml version='1.0' encoding='UTF-8'?>
<directory path="/rest/docs" utf8Path="/rest/docs" parentDir="/rest" dirDeleted="false" showDeleted="false" namespaceName="dev">
  <entry urlName="a.txt" utf8Name="a.txt" type="object" size="11" hashScheme="SHA-256" hash="ABC" retentionString="Deletion Allowed" ingestTimeString="2026-12-01T00:00:00+0000" hold="false" version="1" state="created" customMetadata="false"/>
  <entry urlName="sub" utf8Name="sub" type="directory" state="created"/>
</directory>"""


@respx.mock
async def test_stat_object_parses_headers(cluster):
    respx.head(f"{NS}/docs/a.txt").mock(return_value=httpx.Response(200, headers=HEAD_HEADERS))
    out = await rest.stat_object(HcpClient(cluster, sleep=no_sleep), cluster, "dev", "docs/a.txt")
    assert out["size"] == 11 and out["hash"] == "SHA-256 ABCDEF" and out["index"] is True
    assert out["hold"] is False and out["retention"] == "Deletion Allowed"
    assert out["ingest_time"] == "2026-12-01T00:00:00+0000" and out["version"] == "123"
    assert out["annotations"] == [{"name": "default", "size": 120}, {"name": "invoice", "size": 48}]


@respx.mock
async def test_list_dir_parses_xml(cluster):
    respx.get(f"{NS}/docs").mock(return_value=httpx.Response(200, text=LISTING))
    rows = await rest.list_dir(HcpClient(cluster, sleep=no_sleep), cluster, "dev", "/docs/")
    assert rows[0] == {"name": "a.txt", "type": "object", "size": 11, "ingest_time": "2026-12-01T00:00:00+0000",
                       "hash": "SHA-256 ABC", "retention": "Deletion Allowed", "hold": False,
                       "custom_metadata": False}
    assert rows[1]["type"] == "directory" and rows[1]["size"] is None


@respx.mock
async def test_get_object_binary_returns_hash_only(cluster):
    data = bytes(range(256))
    respx.get(f"{NS}/bin").mock(return_value=httpx.Response(
        200, content=data, headers={"Content-Type": "application/octet-stream", "X-HCP-Size": "256"}))
    out = await rest.get_object(HcpClient(cluster, sleep=no_sleep), cluster, "dev", "bin")
    assert "text" not in out and out["binary"] is True
    assert out["sha256_of_preview"] == hashlib.sha256(data).hexdigest()


@respx.mock
async def test_get_object_truncates_at_cap(cluster):
    route = respx.get(f"{NS}/big.txt").mock(return_value=httpx.Response(
        206, content=b"x" * 10, headers={"Content-Type": "text/plain", "X-HCP-Size": "50"}))
    out = await rest.get_object(HcpClient(cluster, sleep=no_sleep), cluster, "dev", "big.txt", max_bytes=10)
    assert route.calls[0].request.headers["Range"] == "bytes=0-9"
    assert out["text"] == "x" * 10 and out["truncated"] is True and out["size"] == 50


@respx.mock
async def test_put_object_records_recent_write(cluster):
    rest.RECENT_WRITES.clear()
    route = respx.put(f"{NS}/smoke/a.txt").mock(return_value=httpx.Response(201))
    await rest.put_object(HcpClient(cluster, sleep=no_sleep), cluster, "dev", "smoke/a.txt", b"hi")
    assert route.calls[0].request.content == b"hi"
    assert ("lab", "dev", "/smoke/a.txt") in rest.RECENT_WRITES


@respx.mock
async def test_annotation_urls(cluster):
    g = respx.get(f"{NS}/a.txt", params={"type": "custom-metadata", "annotation": "invoice"}).mock(
        return_value=httpx.Response(200, text="<invoice/>"))
    p = respx.put(f"{NS}/a.txt", params={"type": "custom-metadata", "annotation": "invoice"}).mock(
        return_value=httpx.Response(201))
    c = HcpClient(cluster, sleep=no_sleep)
    assert (await rest.get_annotation(c, cluster, "dev", "a.txt", "invoice"))["content"] == "<invoice/>"
    await rest.put_annotation(c, cluster, "dev", "a.txt", "invoice", "<invoice/>")
    assert g.called and p.called


def test_path_traversal_rejected(cluster):
    with pytest.raises(ValueError):
        rest.object_url(cluster, "dev", "../../other")
