"""The repository must never carry a private key, an env file with values, or Hitachi's OpenAPI
document (copyrighted). Fails the build if one appears."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKIP = {".git", "__pycache__", ".pytest_cache", ".venv"}
KEY = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----")


def files():
    for p in ROOT.rglob("*"):
        if p.is_file() and not (set(p.relative_to(ROOT).parts) & SKIP):
            yield p


def test_no_private_keys():
    hits = [str(p.relative_to(ROOT)) for p in files()
            if p.suffix not in (".pyc",) and KEY.search(p.read_text(errors="ignore"))
            and p.name != "test_repo.py"]
    assert not hits, f"private key material in: {hits}"


def test_no_spec_or_env_files():
    bad = [str(p.relative_to(ROOT)) for p in files()
           if (p.suffix == ".env") or re.search(r"mapi.*\.json$", p.name)
           or (p.suffix == ".json" and '"openapi"' in p.read_text(errors="ignore")[:200])
           or p.name in ("platform_key", "id_rsa", "id_ed25519")]
    assert not bad, f"must not be committed: {bad}"


def test_example_env_has_no_values_for_secrets():
    for line in (ROOT / "vsp1o.env.example").read_text().splitlines():
        if re.match(r"\s*(VSP1O_\w*(SECRET|PASSWORD|KEY)\w*)=(.+)", line) and "SSH_KEY" not in line:
            raise AssertionError(f"example env carries a value: {line}")
