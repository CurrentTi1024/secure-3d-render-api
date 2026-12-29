import pytest

from workshop_api.image_cad_timeout import (
    configured_delivery_timeout,
    configured_image_generation_timeout,
    configured_reconcile_grace,
    configured_text_generation_timeout,
    generation_timeout_seconds,
)


def test_image_deadline_is_not_text_or_queue_deadline(monkeypatch):
    monkeypatch.delenv("IMAGE_CAD_GENERATION_TIMEOUT_SECONDS", raising=False)
    assert configured_image_generation_timeout() == 600
    assert generation_timeout_seconds("image_video") == 600
    assert generation_timeout_seconds("text") == 900
    monkeypatch.setenv("IMAGE_CAD_GENERATION_TIMEOUT_SECONDS", "720")
    assert generation_timeout_seconds("image_video") == 720


@pytest.mark.parametrize("value", ["0", "3601", "-1", "1.5", "0600", ""])
def test_invalid_timeout_config_fails_closed(monkeypatch, value):
    monkeypatch.setenv("IMAGE_CAD_GENERATION_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError):
        configured_image_generation_timeout()


def test_platform_generation_deadline_configuration(monkeypatch):
    for k in ("TEXT_CAD_GENERATION_TIMEOUT_SECONDS","GENERATION_DELIVERY_TIMEOUT_SECONDS","GENERATION_RECONCILE_GRACE_SECONDS"):
        monkeypatch.delenv(k,raising=False)
    assert configured_text_generation_timeout()==900
    assert configured_delivery_timeout()==120
    assert configured_reconcile_grace()==60
    monkeypatch.setenv("TEXT_CAD_GENERATION_TIMEOUT_SECONDS","1200")
    assert generation_timeout_seconds("text")==1200
    monkeypatch.setenv("GENERATION_RECONCILE_GRACE_SECONDS","301")
    with pytest.raises(ValueError):
        configured_reconcile_grace()
