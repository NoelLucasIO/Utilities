import pytest

from vsp1o_mcp.mapi import MapiError

from conftest import call

COMPONENT = {"id": 7, "storageType": "HCPS_S3", "storageFaultDomainId": "fd1", "storageClassId": 1,
             "storageCustomMetadata": {},
             "storageComponentConfig": {"label": "rhino", "state": "ACTIVE", "host": "s3.rhino.example.com",
                                        "bucket": "vsp1o-r1", "accessKey": "AK", "secretKey": "SK"}}


class FakeMapi:
    def __init__(self, cluster):
        self.cluster = cluster
        self.calls = []
        self.identity = "service-account-vsp1o-mcp"
        self.status_answers = {}

        class L:
            latched, reason = False, None
        self.latch = L()

    async def call(self, method, path, body=None, **kw):
        self.calls.append((method, path, body))
        if path == "/v1/storage_component/list":
            return {"storageComponents": [COMPONENT]}
        if path == "/v1/storage_class/default/get":
            return {"id": 1}
        if path == "/v1/storage_class/list":
            return {"storageClasses": [{"id": 1, "name": "ec42"}, {"id": 2, "name": "ec84"}]}
        return {"ok": True}

    async def call_status(self, method, path, body=None, **kw):
        self.calls.append((method, path, body))
        return self.status_answers.get(path, (200, {}))


@pytest.fixture
def admin(make):
    mcp, rt = make("admin")
    fake = FakeMapi(rt.cluster("lab"))
    rt._mapi["lab"] = fake
    return mcp, fake


def changes(fake):
    return [c for c in fake.calls if not c[1].endswith(("/list", "/get"))]


@pytest.mark.asyncio
async def test_list_components_flattens_and_hides_secrets(admin):
    mcp, fake = admin
    ok, rows = await call(mcp, "list_storage_components")
    assert ok and rows[0]["label"] == "rhino" and rows[0]["state"] == "ACTIVE"
    assert "SK" not in str(rows)
    ok, one = await call(mcp, "get_storage_component", id=7)
    assert one["storageComponentConfig"]["secretKey"] == "<redacted>"


@pytest.mark.asyncio
async def test_update_is_dry_run_then_patch_merge(admin):
    mcp, fake = admin
    ok, d = await call(mcp, "update_storage_component", id=7, changes={"secretKey": "NEW"})
    assert d["dry_run"] and "NEW" not in str(d) and not changes(fake)
    ok, d = await call(mcp, "update_storage_component", id=7, changes={"secretKey": "NEW"}, confirm=True)
    method, path, body = changes(fake)[-1]
    assert (method, path) == ("PATCH", "/v1/storage_component/update")
    assert body["storageComponentConfig"] == {"secretKey": "NEW"} and body["storageFaultDomainId"] == "fd1"


@pytest.mark.asyncio
async def test_one_way_needs_exact_acknowledge(admin):
    mcp, fake = admin
    ok, d = await call(mcp, "decommission_storage_component", id=7)
    assert d["one_way"] and "'rhino'" in d["to_execute"]
    ok, err = await call(mcp, "decommission_storage_component", id=7, confirm=True)
    assert not ok and "acknowledge" in str(err)
    ok, err = await call(mcp, "decommission_storage_component", id=7, confirm=True, acknowledge="7")
    assert not ok and not changes(fake)
    ok, d = await call(mcp, "decommission_storage_component", id=7, confirm=True, acknowledge="rhino")
    assert ok and changes(fake)[-1][1] == "/v1/storage_component/decommission"


@pytest.mark.asyncio
async def test_activate_already_active_is_not_an_error(admin):
    mcp, fake = admin
    fake.status_answers["/v1/storage_component/activate"] = (
        400, {"code": "StorageComponentInvalidState", "details": "ACTIVE"})
    ok, d = await call(mcp, "activate_storage_component", id=7, confirm=True)
    assert ok and d["state"] == "ACTIVE"
    fake.status_answers["/v1/storage_component/activate"] = (400, {"code": "StorageComponentAlreadyOwned"})
    ok, err = await call(mcp, "activate_storage_component", id=7, confirm=True)
    assert not ok and "another VSP One Object" in str(err)


@pytest.mark.asyncio
async def test_storage_classes_mark_default(admin):
    mcp, _ = admin
    ok, rows = await call(mcp, "list_storage_classes")
    assert [r["default"] for r in rows] == [True, False]


@pytest.mark.asyncio
async def test_private_keys_never_come_through_the_conversation(admin, tmp_path):
    mcp, fake = admin
    pem = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
    ok, err = await call(mcp, "add_trusted_certificate", pem=pem + "-----BEGIN " + "PRIVATE KEY-----", confirm=True)
    assert not ok
    key = tmp_path / "k.pem"
    key.write_text("x")
    ok, err = await call(mcp, "replace_region_certificate", certificate_pem=pem, private_key_file=str(key),
                         confirm=True, acknowledge="region certificate")
    assert not ok and "/run/secrets" in str(err) and not changes(fake)


@pytest.mark.asyncio
async def test_upstream_error_becomes_tool_error(admin):
    mcp, fake = admin

    async def boom(*a, **k):
        raise MapiError(400, "/v1/jobs/status", code="JobNotFound", message="no such job")
    fake.call = boom
    ok, err = await call(mcp, "job_status", job_id="j1")
    assert not ok and "JobNotFound" in str(err)
