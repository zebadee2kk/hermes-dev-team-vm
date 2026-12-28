"""The example key values are public, so Forge must never run with them."""

import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from forge_controller.api import create_app
from forge_controller.assurance_token import usable_key
from forge_controller.example_keys import is_example_value
from forge_controller.sandbox_broker import create_broker_app

ROOT = Path(__file__).resolve().parents[1]


def _settings(path: Path) -> dict[str, str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if re.match(r"[A-Z_]+=", line))


EXAMPLES = [
    (str(path.relative_to(ROOT)), name, value)
    for path in [ROOT / ".env.example", *sorted(ROOT.glob("infra/**/*.env.example"))]
    for name, value in _settings(path).items()
    if name.startswith("FORGE_") and name.endswith("_KEY") and not name.startswith("FORGE_ALLOW_")
]
FORGE_KEYS = sorted({name for _, name, _ in EXAMPLES} | {"FORGE_ASSURANCE_WRITE_KEY"})


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    for name in FORGE_KEYS:
        monkeypatch.delenv(name, raising=False)


def _start(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'forge.db'}"
    with TestClient(create_app(database_url=url, auto_create_schema=True)) as client:
        return client.get("/healthz").status_code


def test_every_key_in_the_example_files_is_covered():
    assert {name for _, name, _ in EXAMPLES} == {
        "FORGE_GATEWAY_KEY", "FORGE_CONTROL_KEY", "FORGE_ASSURANCE_SIGNING_KEY",
        "FORGE_ASSURANCE_ISSUE_KEY", "FORGE_SANDBOX_BROKER_KEY",
    }


@pytest.mark.parametrize("path, name, value", EXAMPLES)
def test_the_controller_does_not_start_with_an_example_key(tmp_path, monkeypatch, path, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=name) as error:
        _start(tmp_path)
    assert value not in str(error.value)


@pytest.mark.parametrize("name", FORGE_KEYS)
@pytest.mark.parametrize("value", ["change-me-and-more-" + "x" * 40, '"Change-Me-long-random-value"'])
def test_an_edited_or_quoted_example_is_still_refused(tmp_path, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=name):
        _start(tmp_path)


def test_all_the_affected_keys_are_named(tmp_path, monkeypatch):
    for name in FORGE_KEYS:
        monkeypatch.setenv(name, "change-me")
    with pytest.raises(RuntimeError) as error:
        _start(tmp_path)
    assert all(name in str(error.value) for name in FORGE_KEYS)


def test_real_or_empty_keys_start(tmp_path, monkeypatch):
    assert _start(tmp_path) == 200
    for name in FORGE_KEYS:
        monkeypatch.setenv(name, name.lower() + "f3" * 20)
    monkeypatch.setenv("FORGE_ASSURANCE_WRITE_KEY", "")
    assert _start(tmp_path) == 200


def test_the_long_example_cannot_sign_a_credential():
    signing = _settings(ROOT / ".env.example")["FORGE_ASSURANCE_SIGNING_KEY"]
    assert len(signing) >= 32  # long enough to pass the length check alone
    assert not usable_key(signing)


@pytest.mark.parametrize(
    "value", [value for _, name, value in EXAMPLES if name == "FORGE_SANDBOX_BROKER_KEY"]
)
def test_the_sandbox_broker_does_not_start_with_an_example_key(tmp_path, monkeypatch, value):
    with pytest.raises(RuntimeError, match="FORGE_SANDBOX_BROKER_KEY"):
        create_broker_app(workspace_root=tmp_path, broker_key=value)
    monkeypatch.setenv("FORGE_SANDBOX_BROKER_KEY", value)
    with pytest.raises(RuntimeError, match="FORGE_SANDBOX_BROKER_KEY"):
        create_broker_app(workspace_root=tmp_path)


def _compose() -> dict:
    return yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))["services"]


def test_no_container_gets_the_whole_env_file():
    assert [name for name, service in _compose().items() if "env_file" in service] == []


def test_each_container_gets_only_its_own_secrets():
    services = {name: set(s.get("environment", {})) for name, s in _compose().items()}
    assert [name for name in services["litellm"] if name.startswith("FORGE_")] == []
    assert "DATABASE_URL" not in services["litellm"]
    assert services["redis"] == set()
    assert all(name.startswith("POSTGRES_") for name in services["postgres"])
    provider = {name for name in services["litellm"] if not name.startswith("LITELLM_")}
    assert not services["controller"] & (provider | {"FORGE_SANDBOX_BROKER_KEY", "LITELLM_SALT_KEY"})


def test_containers_still_get_what_they_read():
    services = {name: set(s.get("environment", {})) for name, s in _compose().items()}
    example = _settings(ROOT / ".env.example")
    mapped = set(yaml.safe_load(example["FORGE_CREDENTIAL_ENV_JSON"]).values())
    config = (ROOT / "config/litellm.yaml").read_text(encoding="utf-8")
    assert mapped | set(re.findall(r"os\.environ/(\w+)", config)) <= services["litellm"]
    # Everything the controller application reads.
    source = "".join(
        (ROOT / "src/forge_controller" / name).read_text(encoding="utf-8")
        for name in ("api.py", "governance_api.py")
    )
    assert set(re.findall(r'os\.environ\.get\("(\w+)"', source)) <= services["controller"]


def test_example_detection_does_not_catch_generated_keys():
    assert not is_example_value("9f" * 32)
    assert not is_example_value("")
