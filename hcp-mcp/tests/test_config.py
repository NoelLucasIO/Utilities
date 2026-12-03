import pytest

from hcp_mcp.config import ClusterConfig, load_settings, parse_env_file


def write(tmp_path, text, name="hcp.env"):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def test_password_with_hash_and_equals(tmp_path):
    env = parse_env_file(write(tmp_path, 'HCP_PASSWORD=ab#c=d"e\n'))
    assert env["HCP_PASSWORD"] == 'ab#c=d"e'


def test_inline_comment_after_space(tmp_path):
    env = parse_env_file(write(tmp_path, "HCP_HASH=sha256   # or md5\n"))
    assert env["HCP_HASH"] == "sha256"


def test_quoted_value(tmp_path):
    env = parse_env_file(write(tmp_path, 'HCP_USER="x y"\n'))
    assert env["HCP_USER"] == "x y"


def test_full_line_comment_and_blank(tmp_path):
    env = parse_env_file(write(tmp_path, "# comment\n\n   # indented\nA=1\r\n"))
    assert env == {"A": "1"}


def cluster_file(tmp_path, *, hash="sha256", tenant=None, name="lab.env"):
    lines = ["HCP_DOMAIN=hcp.example.com", "HCP_USER=u", "HCP_PASSWORD=p", f"HCP_HASH={hash}"]
    if tenant:
        lines += [f"HCP_TENANT={tenant}", "HCP_WRITE_ALLOWLIST=dev, scratch"]
    return write(tmp_path, "\n".join(lines) + "\n", name)


def environ(profile, path):
    return {"HCP_MCP_PROFILE": profile, "HCP_MCP_TOKEN": "t", "HCP_MCP_CLUSTERS": "lab",
            "HCP_MCP_LAB_ENV": path}


def test_hash_must_be_sha256_or_md5(tmp_path):
    with pytest.raises(ValueError, match="HCP_HASH"):
        load_settings(environ("admin", cluster_file(tmp_path, hash="sha1")))


def test_admin_profile_requires_no_tenant(tmp_path):
    s = load_settings(environ("admin", cluster_file(tmp_path)))
    assert s.profile == "admin"
    assert s.clusters["lab"].tenant is None
    assert s.port == 8712 and s.bind == "127.0.0.1"


def test_data_profile_requires_tenant(tmp_path):
    with pytest.raises(ValueError, match="HCP_TENANT"):
        load_settings(environ("data", cluster_file(tmp_path)))
    s = load_settings(environ("data", cluster_file(tmp_path, tenant="t1")))
    assert s.clusters["lab"].write_allowlist == ("dev", "scratch")
    assert s.port == 8711


def test_repr_hides_password(tmp_path):
    c = ClusterConfig(name="lab", domain="d", user="u", password="s3cret#x", hash="sha256",
                      tenant=None, write_allowlist=())
    assert "s3cret" not in repr(c)
    s = load_settings(environ("admin", cluster_file(tmp_path)))
    assert "'p'" not in repr(s) and "token='t'" not in repr(s)
