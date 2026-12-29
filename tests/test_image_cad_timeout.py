import pytest

from workshop_api.image_cad_timeout import (
    configured_image_generation_timeout,
    first_reconcile_seconds,
)


def test_image_deadline_is_not_text_or_queue_deadline(monkeypatch):
    monkeypatch.delenv("IMAGE_CAD_GENERATION_TIMEOUT_SECONDS", raising=False)
    assert configured_image_generation_timeout() == 600
    assert first_reconcile_seconds("image_video", {"reconcile_after_seconds": 900}) == 600
    assert first_reconcile_seconds("text", {"reconcile_after_seconds": 900}) == 900
    assert first_reconcile_seconds("image_video", {"reconcile_after_seconds": 30}) == 30
    monkeypatch.setenv("IMAGE_CAD_GENERATION_TIMEOUT_SECONDS", "720")
    assert first_reconcile_seconds("image_video", {"reconcile_after_seconds": 900}) == 720


@pytest.mark.parametrize("value", ["0", "3601", "-1", "1.5", "0600", ""])
def test_invalid_timeout_config_fails_closed(monkeypatch, value):
    monkeypatch.setenv("IMAGE_CAD_GENERATION_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError):
        configured_image_generation_timeout()
