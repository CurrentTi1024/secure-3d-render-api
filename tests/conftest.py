def assert_result(response, expected):
    assert response.status_code == 200, response.text[:180]
    body = response.json()
    assert set(body) == {"code", "message", "data"}
    assert body["code"] == (0 if expected == 200 else expected), body["message"]
    assert isinstance(body["message"], str) and body["message"]
    if expected != 200:
        assert body["data"] is None
