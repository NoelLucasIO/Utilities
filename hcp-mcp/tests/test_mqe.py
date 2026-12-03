import json
import time

import httpx
import respx

from hcp_mcp import mqe, rest
from hcp_mcp.client import HcpClient
from tests.conftest import no_sleep

QURL = "https://t1.hcp.example.com/query"


def complete(rows, total=None):
    return {"queryResult": {"resultSet": rows, "status": {
        "code": "COMPLETE", "results": len(rows), "totalResults": total if total is not None else len(rows)}}}


def test_query_body_namespace_clause():
    q, warnings = mqe.build_query("dev.t1", name="*.pdf", path="reports/")
    assert q == '+namespace:"dev.t1" +objectPath:"*/*.pdf" +objectPath:"/reports/*"'
    assert warnings == []


def test_size_range():
    q, _ = mqe.build_query(None, size_min=1024)
    assert q == "+size:[1024 TO *]"
    assert mqe.build_query(None)[0] == mqe.MATCH_ALL


def test_ingest_range_uses_epoch_seconds():
    q, _ = mqe.build_query(None, ingested_after="2026-12-01T00:00:00Z")
    assert q == "+ingestTime:[1796083200 TO *]"


def test_element_search_warns_multiword():
    q, warnings = mqe.build_query(None, custom_metadata_element="number=INV-4242")
    assert q == '+customMetadataContent:"number.INV-4242.number"'
    assert warnings and "custom_metadata" in warnings[0]


def test_and_or_keywords_warn():
    _, warnings = mqe.build_query(None, raw="size:[0 TO 5] AND hold:true")
    assert any("AND/OR" in w for w in warnings)


@respx.mock
async def test_object_query_posts_json_and_shapes_result(cluster):
    route = respx.post(QURL).mock(return_value=httpx.Response(200, json=complete(
        [{"urlName": "https://dev.t1.hcp.example.com/rest/a", "size": 3}], total=7)))
    c = HcpClient(cluster, sleep=no_sleep)
    out = await mqe.object_query(c, cluster, query='+namespace:"dev.t1"', count=1, offset=2,
                                 sort="size+desc")
    body = json.loads(route.calls[0].request.content)
    assert body == {"object": {"query": '+namespace:"dev.t1"', "count": 1, "offset": 2,
                               "verbose": "true", "sort": "size+desc"}}
    assert route.calls[0].request.headers["Accept"] == "application/json"
    assert out["total"] == 7 and out["status"] == "COMPLETE" and len(out["results"]) == 1


@respx.mock
async def test_zero_results_recent_write_note(cluster):
    respx.post(QURL).mock(return_value=httpx.Response(200, json=complete([])))
    rest.RECENT_WRITES.clear()
    rest.RECENT_WRITES[("lab", "dev", "/smoke/a.txt")] = time.time()
    c = HcpClient(cluster, sleep=no_sleep)
    out = await mqe.object_query(c, cluster, query='+namespace:"dev.t1" +objectPath:"/smoke/*"')
    assert out["note"] == "indexing lag possible"
    rest.RECENT_WRITES.clear()
    out = await mqe.object_query(c, cluster, query='+namespace:"dev.t1"')
    assert "note" not in out


@respx.mock
async def test_operation_query_paging_uses_last_result(cluster):
    route = respx.post(QURL).mock(return_value=httpx.Response(200, json=complete([])))
    c = HcpClient(cluster, sleep=no_sleep)
    last = {"urlName": "u", "changeTimeMilliseconds": "1.00", "version": 5}
    out = await mqe.operation_query(c, cluster, namespaces=["dev"], start="2026-12-01T00:00:00Z",
                                    end=None, transactions=["delete"], count=10, last_result=last)
    op = json.loads(route.calls[0].request.content)["operation"]
    assert op["lastResult"] == last
    assert op["systemMetadata"]["namespaces"] == {"namespace": ["dev.t1"]}
    assert op["systemMetadata"]["transactions"] == {"transaction": ["delete"]}
    assert op["systemMetadata"]["changeTime"] == {"start": 1796083200000}
    assert out["next_last_result"] is None and "two minutes" in out["note"]


def test_operation_query_rejects_disposition():
    import pytest
    with pytest.raises(ValueError):
        mqe.validate_transactions(["dispose"])
