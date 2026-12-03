from hcp_mcp.output import Redactor, render


def test_markdown_table():
    out = render([{"a": 1, "b": "x|y"}, {"a": 2, "b": None}], "markdown")
    assert out.splitlines() == ["| a | b |", "|---|---|", "| 1 | x\\|y |", "| 2 |  |"]


def test_csv_quotes_commas():
    out = render([{"name": "a,b", "n": 3}], "csv")
    assert out.splitlines() == ["name,n", '"a,b",3']


def test_json_returns_rows():
    rows = [{"a": 1}]
    assert render(rows, "json") == rows


def test_redact_inside_urls_and_messages(cluster):
    r = Redactor.for_cluster(cluster, extra_names=["finance"])
    out = r.redact({
        "url": "https://dev.t1.hcp.example.com/rest/a.txt",
        "msg": "HTTP 403 from admin.hcp.example.com:9090 (198.51.100.30) for user u in t1/finance",
        "list": ["t1", "hcp.example.com"],
    })
    flat = repr(out)
    for secret in ("hcp.example.com", "198.51.100.30", "t1", "finance"):
        assert secret not in flat
    assert out["url"].startswith("https://") and "cluster-A" in out["url"]
    assert "10.0.0.1" in out["msg"]


def test_redact_is_stable_within_run(cluster):
    r = Redactor.for_cluster(cluster, extra_names=["finance", "hr"])
    a = r.redact("finance hr 10.1.1.1 10.1.1.2 finance 10.1.1.1")
    assert a == "namespace-1 namespace-2 10.0.0.1 10.0.0.2 namespace-1 10.0.0.1"


def test_redact_leaves_numbers_alone(cluster):
    r = Redactor.for_cluster(cluster, extra_names=[])
    assert r.redact({"used_bytes": 123456, "pct": 12.5, "v": "10.1.1"}) == \
        {"used_bytes": 123456, "pct": 12.5, "v": "10.1.1"}


def test_redact_whole_words_only(cluster):
    r = Redactor.for_cluster(cluster, extra_names=["dev"])
    assert r.redact("device dev") == "device namespace-1"
