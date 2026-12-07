import pytest
from botocore.stub import Stubber

from conftest import call


@pytest.fixture
def data(make):
    mcp, rt = make("data")
    s3 = rt.s3("lab")
    stub = Stubber(s3._client)
    stub.activate()
    yield mcp, stub
    stub.deactivate()


async def test_ping_and_list(data):
    mcp, stub = data
    resp = {"Buckets": [{"Name": "mcp-scratch"}, {"Name": "prod"}], "Owner": {"DisplayName": "vsp1o-mcp-data"}}
    stub.add_response("list_buckets", resp)
    stub.add_response("list_buckets", resp)
    ok, p = await call(mcp, "ping")
    assert ok and p["owner"] == "vsp1o-mcp-data" and p["write_allowlist"] == ["mcp-scratch"]
    ok, rows = await call(mcp, "list_buckets")
    assert [r["writable_here"] for r in rows] == [True, False]


async def test_writes_outside_allowlist_refused_before_any_call(data):
    mcp, stub = data
    for tool, args in [("put_object", {"key": "k", "content": "x", "confirm": True}),
                       ("delete_object", {"key": "k", "confirm": True}),
                       ("delete_version", {"key": "k", "version_id": "v", "confirm": True, "acknowledge": "prod/k@v"}),
                       ("set_retention", {"key": "k", "retain_until": "2030-01-01T00:00:00Z"}),
                       ("create_bucket", {"confirm": True})]:
        ok, err = await call(mcp, tool, bucket="prod", **args)
        assert not ok and "allowlist" in err, tool
    stub.assert_no_pending_responses()


async def test_put_dry_run_then_write(data):
    mcp, stub = data
    ok, d = await call(mcp, "put_object", bucket="mcp-scratch", key="a.txt", content="hello")
    assert d["dry_run"] and d["would_send"]["bytes"] == 5
    stub.add_response("put_object", {"VersionId": "v2", "ETag": '"5d41402abc4b2a76b9719d911017c592"'},
                      {"Bucket": "mcp-scratch", "Key": "a.txt", "Body": b"hello"})
    ok, r = await call(mcp, "put_object", bucket="mcp-scratch", key="a.txt", content="hello", confirm=True)
    assert ok and r["version_id"] == "v2"


async def test_delete_version_needs_exact_target(data):
    mcp, stub = data
    ok, d = await call(mcp, "delete_version", bucket="mcp-scratch", key="a", version_id="v1")
    assert d["one_way"] and "mcp-scratch/a@v1" in d["to_execute"]
    ok, err = await call(mcp, "delete_version", bucket="mcp-scratch", key="a", version_id="v1", confirm=True,
                         acknowledge="mcp-scratch/a")
    assert not ok
    stub.add_response("delete_object", {}, {"Bucket": "mcp-scratch", "Key": "a", "VersionId": "v1"})
    ok, r = await call(mcp, "delete_version", bucket="mcp-scratch", key="a", version_id="v1", confirm=True,
                       acknowledge="mcp-scratch/a@v1")
    assert ok and r["deleted"] == "mcp-scratch/a@v1"


async def test_restore_version_copies_old_version_on_top(data):
    mcp, stub = data
    stub.add_response("copy_object", {"VersionId": "v9"},
                      {"Bucket": "mcp-scratch", "Key": "a",
                       "CopySource": {"Bucket": "mcp-scratch", "Key": "a", "VersionId": "v1"}})
    ok, r = await call(mcp, "restore_version", bucket="mcp-scratch", key="a", version_id="v1", confirm=True)
    assert ok and r["version_id"] == "v9"


async def test_retention_is_compliance_and_one_way(data):
    mcp, stub = data
    ok, d = await call(mcp, "set_retention", bucket="mcp-scratch", key="a", retain_until="2030-01-01T00:00:00Z")
    assert d["one_way"] and d["would_send"]["retain_until"].startswith("2030-01-01")
    ok, err = await call(mcp, "set_retention", bucket="mcp-scratch", key="a", retain_until="next week")
    assert not ok and "ISO 8601" in err


async def test_bad_key_latches(data):
    mcp, stub = data
    stub.add_client_error("list_buckets", "InvalidAccessKeyId", "nope", 403)
    ok, err = await call(mcp, "list_buckets")
    assert not ok and err.startswith("AUTH_LATCHED")
    ok, err = await call(mcp, "list_buckets")              # no second request is made
    assert not ok and err.startswith("AUTH_LATCHED")
    stub.assert_no_pending_responses()


async def test_get_object_text_preview(data):
    import io

    from botocore.response import StreamingBody
    mcp, stub = data
    raw = b"hello world"
    stub.add_response("get_object", {"Body": StreamingBody(io.BytesIO(raw), len(raw)),
                                     "ContentRange": "bytes 0-10/11", "ContentType": "text/plain"},
                      {"Bucket": "b", "Key": "k", "Range": "bytes=0-65535"})
    ok, r = await call(mcp, "get_object", bucket="b", key="k")
    assert ok and r["content"] == "hello world" and not r["truncated"]


async def test_catalog_paths_are_validated(data):
    mcp, _ = data
    ok, err = await call(mcp, "tables_list", prefix="p", namespace="../../admin")
    assert not ok and "invalid catalog path" in err
