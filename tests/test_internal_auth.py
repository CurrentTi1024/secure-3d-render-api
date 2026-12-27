import pytest
from starlette.datastructures import Headers

from workshop_api.internal_auth import configured_key, matches_key, validate_key


def test_dev_requires_explicit_mode(monkeypatch):
    monkeypatch.delenv("WORKSHOP_ENV", raising=False)
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    with pytest.raises(ValueError):
        configured_key("WORKSHOP_INTERNAL_API_KEY")
    monkeypatch.setenv("WORKSHOP_ENV", "development")
    assert configured_key("WORKSHOP_INTERNAL_API_KEY") == "test-internal"
    with pytest.raises(ValueError):
        validate_key("test-browser", name="WORKSHOP_INTERNAL_API_KEY")
    monkeypatch.delenv("WORKSHOP_INTERNAL_API_KEY")
    with pytest.raises(ValueError):
        configured_key("WORKSHOP_INTERNAL_API_KEY")


@pytest.mark.parametrize("key", ["", "test", "test-image", "test-text", "test-render", "test-browser", "short", "a"*31, "a"*513, "a"*32+"\n", "a"*32+" ", "a"*31+"!"])
def test_production_rejects_invalid_key(key):
    with pytest.raises(ValueError):
        validate_key(key, mode="production")


def test_exact_single_header_only():
    key = "a" * 32
    assert validate_key(key, mode="production") == key
    assert matches_key(Headers({"X-API-Key": key}), key)
    assert not matches_key(Headers({"X-API-Key": key+" "}), key)
    assert not matches_key(Headers({"Authorization": "Bearer "+key}), key)
    assert not matches_key(Headers(raw=[(b"x-api-key",key.encode()),(b"x-api-key",key.encode())]),key)

def test_production_rejects_shared_public_private_keys(monkeypatch):
    monkeypatch.setenv("WORKSHOP_ENV", "production")
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "i"*32)
    monkeypatch.setenv("IMAGE_CAD_BROWSER_API_KEY", "i"*32)
    with pytest.raises(ValueError):
        configured_key("WORKSHOP_INTERNAL_API_KEY")
    monkeypatch.setenv("IMAGE_CAD_BROWSER_API_KEY", "b"*32)
    assert configured_key("WORKSHOP_INTERNAL_API_KEY") == "i"*32
