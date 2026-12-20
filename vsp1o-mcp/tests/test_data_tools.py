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


# Every data tool is classed here. A new tool fails test_every_data_tool_is_classified until it
# is added to one set, and every write tool must be refused for a read-only identity.
READ_TOOLS = {"ping", "list_buckets", "bucket_info", "list_objects", "list_versions", "stat_object",
              "get_object", "presign_url", "bucket_usage", "list_multipart_uploads",
              "tables_catalog_config", "tables_namespaces", "tables_list", "tables_describe",
              "reset_auth_latch", "hash_objects"}
WRITE_CALLS = {
    "put_object": {"key": "k", "content": "x"},
    "copy_object": {"source_bucket": "cmt4-m3a", "source_key": "a", "key": "b"},
    "restore_version": {"key": "k", "version_id": "v"},
    "delete_object": {"key": "k"},
    "delete_version": {"key": "k", "version_id": "v", "acknowledge": "cmt4-m3a/k@v"},
    "set_object_tags": {"key": "k", "tags": {"a": "b"}},
    "set_legal_hold": {"key": "k", "on": True},
    "set_retention": {"key": "k", "retain_until": "2030-01-01T00:00:00Z", "acknowledge": "cmt4-m3a/k"},
    "abort_multipart_upload": {"key": "k", "upload_id": "u"},
    "create_bucket": {"acknowledge": "cmt4-m3a"},
    "delete_bucket": {"acknowledge": "cmt4-m3a"},
    "s3_compat_report": {},
}


@pytest.fixture
def two_identities(make, lab_env):
    """The lab identity plus a read-only one (empty write allowlist) for another user's bucket."""
    tmp, _ = lab_env
    env = tmp / "cmt4.env"
    env.write_text("\n".join(["VSP1O_ACCESS_DOMAIN=vsp1o.example.com", "VSP1O_REGION=r1",
                              "VSP1O_S3_ACCESS_KEY=AKIAREADER", "VSP1O_S3_SECRET_KEY=reader-secret-value",
                              "VSP1O_WRITE_ALLOWLIST=", "VSP1O_LAB=true", ""]))
    mcp, rt = make("data", VSP1O_MCP_CLUSTERS="lab,cmt4", VSP1O_MCP_CMT4_ENV=str(env))
    stub = Stubber(rt.s3("cmt4")._client)
    stub.activate()
    yield mcp, rt, stub
    stub.deactivate()


def test_every_data_tool_is_classified(data):
    mcp, _ = data
    names = {t.name for t in mcp._tool_manager.list_tools()}
    assert names == READ_TOOLS | set(WRITE_CALLS), (names - READ_TOOLS - set(WRITE_CALLS),
                                                    (READ_TOOLS | set(WRITE_CALLS)) - names)


async def test_read_only_identity_refuses_every_write(two_identities):
    mcp, rt, stub = two_identities
    assert rt.cluster("cmt4").write_allowlist == ()
    for tool, args in WRITE_CALLS.items():
        if tool != "s3_compat_report":
            args = {"bucket": "cmt4-m3a", **args}
        ok, err = await call(mcp, tool, confirm=True, cluster="cmt4", **args)
        assert not ok and "allowlist" in err, (tool, err)
    stub.assert_no_pending_responses()


async def test_read_only_identity_still_reads(two_identities):
    mcp, _, stub = two_identities
    stub.add_response("list_buckets", {"Buckets": [{"Name": "cmt4-m3a"}], "Owner": {"DisplayName": "cmt4"}})
    ok, rows = await call(mcp, "list_buckets", cluster="cmt4")
    assert ok and [(r["bucket"], r["writable_here"]) for r in rows] == [("cmt4-m3a", False)]


async def test_list_objects_tables_keep_folders(data):
    """csv and markdown show the sub-prefixes too (they used to drop them), in key order."""
    mcp, stub = data
    resp = {"Contents": [{"Key": "d/b.bin", "Size": 4, "ETag": '"e"', "StorageClass": "STANDARD"}],
            "CommonPrefixes": [{"Prefix": "d/a/"}, {"Prefix": "d/c/"}], "IsTruncated": False}
    for fmt in ("csv", "markdown"):
        stub.add_response("list_objects_v2", resp)
        ok, out = await call(mcp, "list_objects", bucket="prod", prefix="d/", format=fmt)
        assert ok, out
        lines = [l for l in out.splitlines() if "d/" in l]
        assert [l.split("d/")[1].split(",")[0].split(" ")[0] for l in lines] == ["a/", "b.bin", "c/"], out
        assert "folder" in lines[0] and "object" in lines[1], out


# --- hash_objects ------------------------------------------------------------------------------
def _body(raw: bytes):
    import io

    from botocore.response import StreamingBody
    return StreamingBody(io.BytesIO(raw), len(raw))


def _sha(raw: bytes) -> str:
    import hashlib
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def serial(monkeypatch):
    """One object at a time, so the stubbed responses come back in order."""
    import vsp1o_mcp.tools_data as td
    monkeypatch.setattr(td, "HASH_PARALLEL", 1)
    return td


async def test_hash_objects_lists_flat_and_returns_no_content(data, serial):
    mcp, stub = data
    stub.add_response("list_objects_v2", {"Contents": [{"Key": "p/a", "Size": 1}, {"Key": "p/s/b", "Size": 2}],
                                          "IsTruncated": False},
                      {"Bucket": "b", "Prefix": "p/", "MaxKeys": 1000})
    stub.add_response("get_object", {"Body": _body(b"a")}, {"Bucket": "b", "Key": "p/a"})
    stub.add_response("get_object", {"Body": _body(b"bb")}, {"Bucket": "b", "Key": "p/s/b"})
    ok, r = await call(mcp, "hash_objects", bucket="b", prefix="p/")
    assert ok, r
    assert [(x["key"], x["size"], x["sha256"]) for x in r["rows"]] == [("p/a", 1, _sha(b"a")), ("p/s/b", 2, _sha(b"bb"))]
    assert r["objects"] == 2 and r["bytes"] == 3 and r["next_cursor"] is None and r["stopped"] is None
    assert "content" not in str(r)


async def test_hash_objects_stops_at_the_byte_budget_with_a_cursor(data, serial, monkeypatch):
    mcp, stub = data
    monkeypatch.setattr(serial, "HASH_MAX_BYTES", 15)
    stub.add_response("list_objects_v2", {"Contents": [{"Key": k, "Size": 10} for k in ("a", "b", "c")],
                                          "IsTruncated": False},
                      {"Bucket": "b", "Prefix": "", "MaxKeys": 1000, "StartAfter": "0"})
    stub.add_response("get_object", {"Body": _body(b"x" * 10)}, {"Bucket": "b", "Key": "a"})
    ok, r = await call(mcp, "hash_objects", bucket="b", cursor="0")
    assert ok, r
    assert [x["key"] for x in r["rows"]] == ["a"] and r["stopped"] == "bytes" and r["next_cursor"] == "a"


async def test_hash_objects_versions(data, serial):
    mcp, stub = data
    stub.add_response("list_object_versions",
                      {"Versions": [{"Key": "k", "VersionId": "v2", "Size": 1, "IsLatest": True},
                                    {"Key": "k", "VersionId": "v1", "Size": 1, "IsLatest": False}],
                       "DeleteMarkers": [{"Key": "k", "VersionId": "d1"}], "IsTruncated": False},
                      {"Bucket": "b", "Prefix": "k", "MaxKeys": 1000})
    stub.add_response("get_object", {"Body": _body(b"2")}, {"Bucket": "b", "Key": "k", "VersionId": "v2"})
    stub.add_response("get_object", {"Body": _body(b"1")}, {"Bucket": "b", "Key": "k", "VersionId": "v1"})
    ok, r = await call(mcp, "hash_objects", bucket="b", prefix="k", versions=True)
    assert ok, r
    assert [(x["version_id"], x["sha256"]) for x in r["rows"]] == [("v2", _sha(b"2")), ("v1", _sha(b"1"))]


async def test_hash_objects_compare_to_reports_only_problems(data, serial):
    mcp, stub = data
    stub.add_response("get_object", {"Body": _body(b"a")}, {"Bucket": "b", "Key": "a"})
    stub.add_response("get_object", {"Body": _body(b"changed")}, {"Bucket": "b", "Key": "b"})
    stub.add_client_error("get_object", "NoSuchKey", http_status_code=404, expected_params={"Bucket": "b", "Key": "c"})
    want = {"a": _sha(b"a"), "b": _sha(b"b"), "c": _sha(b"c")}
    ok, r = await call(mcp, "hash_objects", bucket="b", compare_to=want)
    assert ok, r
    assert (r["checked"], r["match"], r["mismatch"], r["missing"]) == (3, 1, 1, 1)
    assert [(p["key"], p["result"]) for p in r["problems"]] == [("b", "mismatch"), ("c", "missing")]
    assert r["problems"][0]["sha256"] == _sha(b"changed")


async def test_hash_objects_compare_to_needs_sha256_hex(data):
    mcp, _ = data
    ok, err = await call(mcp, "hash_objects", bucket="b", compare_to={"a": "nothex"})
    assert not ok and "sha256" in err


@pytest.fixture
def manifests(serial, tmp_path, monkeypatch):
    monkeypatch.setattr(serial, "MANIFEST_DIR", str(tmp_path))
    return tmp_path


async def test_hash_objects_compare_file_pages_by_line(data, manifests):
    """A sha256sum-format manifest on the server: the key list never passes through the chat."""
    mcp, stub = data
    (manifests / "run97.sha256").write_text(
        f"{_sha(b'a')}  a\n{_sha(b'b')}  b\n{_sha(b'c')} *dir/c d\n")
    stub.add_response("get_object", {"Body": _body(b"a")}, {"Bucket": "b", "Key": "a"})
    stub.add_response("get_object", {"Body": _body(b"x")}, {"Bucket": "b", "Key": "b"})
    ok, r = await call(mcp, "hash_objects", bucket="b", compare_file="run97.sha256", limit=2)
    assert ok, r
    assert (r["lines"], r["checked"], r["match"], r["mismatch"], r["next_cursor"]) == (3, 2, 1, 1, "2"), r
    stub.add_client_error("get_object", "NoSuchKey", http_status_code=404,
                          expected_params={"Bucket": "b", "Key": "dir/c d"})
    ok, r = await call(mcp, "hash_objects", bucket="b", compare_file="run97.sha256", cursor="2")
    assert ok, r
    assert (r["checked"], r["missing"], r["next_cursor"]) == (1, 1, None), r
    assert r["problems"][0]["line"] == 3


async def test_hash_objects_compare_file_stays_in_its_directory(data, manifests):
    mcp, _ = data
    for name in ("../etc/passwd", "a/b", ".hidden", ""):
        ok, err = await call(mcp, "hash_objects", bucket="b", compare_file=name)
        assert not ok and "compare_file" in err, (name, err)


async def test_hash_objects_compare_file_rejects_a_bad_line(data, manifests):
    mcp, _ = data
    (manifests / "bad.sha256").write_text(f"{_sha(b'a')}  a\nnot a sha line\n")
    ok, err = await call(mcp, "hash_objects", bucket="b", compare_file="bad.sha256")
    assert not ok and "line 2" in err


async def test_hash_objects_compare_stops_at_the_byte_budget(data, serial, manifests, monkeypatch):
    mcp, stub = data
    monkeypatch.setattr(serial, "HASH_MAX_BYTES", 3)
    (manifests / "m.sha256").write_text(f"{_sha(b'aaaa')}  a\n{_sha(b'bbbb')}  b\n")
    stub.add_response("get_object", {"Body": _body(b"aaaa")}, {"Bucket": "b", "Key": "a"})
    ok, r = await call(mcp, "hash_objects", bucket="b", compare_file="m.sha256")
    assert ok, r
    assert (r["checked"], r["match"], r["next_cursor"], r["stopped"]) == (1, 1, "1", "bytes"), r
