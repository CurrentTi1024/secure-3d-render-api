import pytest

from workshop_api.job_policy_defaults import scoped_dispatch_keys


def test_source_specific_dispatch_keys():
    image = scoped_dispatch_keys("image_video")
    text = scoped_dispatch_keys("text")
    assert image == {
        "max_dispatch_retries": "image_video_max_dispatch_retries",
        "busy_base_seconds": "image_video_dispatch_retry_base_seconds",
        "busy_max_seconds": "image_video_dispatch_retry_max_seconds",
    }
    assert set(image.values()).isdisjoint(text.values())
    assert text["max_dispatch_retries"] == "text_max_dispatch_retries"
    with pytest.raises(ValueError):
        scoped_dispatch_keys("global")
