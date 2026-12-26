import pytest


@pytest.fixture(autouse=True)
def synthetic_internal_keys(monkeypatch):
    monkeypatch.setenv("WORKSHOP_ENV", "development")
    monkeypatch.setenv("WORKSHOP_INTERNAL_API_KEY", "test-internal")
    monkeypatch.setenv("IMAGE_CAD_BROWSER_API_KEY", "test-browser")


def assert_result(response, expected):
    assert response.status_code == 200, response.text[:180]
    body = response.json()
    assert set(body) == {"code", "message", "data"}
    assert body["code"] == (0 if expected == 200 else expected), body["message"]
    assert isinstance(body["message"], str) and body["message"]
    if expected != 200:
        assert body["data"] is None
