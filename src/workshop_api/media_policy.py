"""Live DBA-managed media limits, independent of provider transport safety caps."""
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import text

from .generation_input import (
    MAX_DURATION_US,
    MAX_IMAGE,
    MAX_MULTI_BYTES,
    MAX_MULTI_IMAGES,
    MAX_VIDEO,
    MAX_VIDEO_FRAME_BUNDLE,
    MAX_VIDEO_FRAME_BYTES,
    VIDEO_FRAME_COUNT,
    MultiImageLimits,
)

NUMERIC_KEYS = ("image_max_mb", "video_max_mb", "multi_image_max_count", "video_max_seconds")
IMAGE_TYPES = {"image/jpeg": (".jpg", ".jpeg"), "image/png": (".png",)}
VIDEO_TYPES = {"video/mp4": (".mp4",), "video/webm": (".webm",)}
KEYS = (*NUMERIC_KEYS, "image_file_types", "video_file_types")


def file_types(value, supported):
    # A DBA controls the enabled formats, not the decoder implementation.
    if not isinstance(value, list) or not value or any(
        not isinstance(kind, str) or kind not in supported for kind in value
    ) or len(set(value)) != len(value):
        raise HTTPException(503, "Generation media type policy is invalid.")
    return tuple(value)


def describe_types(values, aliases):
    return [{"mimeType": kind, "extensions": list(aliases[kind])} for kind in values]


@dataclass(frozen=True)
class MediaPolicy:
    image_max_bytes: int
    video_max_bytes: int
    multi_max_count: int
    video_max_seconds: int
    image_file_types: tuple[str, ...] = tuple(IMAGE_TYPES)
    video_file_types: tuple[str, ...] = tuple(VIDEO_TYPES)

    def describe(self):
        return {"imageMaxBytes": self.image_max_bytes, "videoMaxBytes": self.video_max_bytes,
                "videoMaxSeconds": self.video_max_seconds,
                "imageFileTypes": describe_types(self.image_file_types, IMAGE_TYPES),
                "videoFileTypes": describe_types(self.video_file_types, VIDEO_TYPES)}

    def multi_limits(self, enabled):
        if not enabled:
            return None
        return MultiImageLimits(
            max_images=self.multi_max_count,
            max_bytes=min(self.image_max_bytes*self.multi_max_count, MAX_MULTI_BYTES),
        )

    def check_image_types(self, media_types):
        if any(kind not in self.image_file_types for kind in media_types):
            raise HTTPException(422, "Image file type is not enabled by the current upload policy.")

    def check_upload(self, source, sizes, *, multi=False, enabled=False, duration_us=None):
        if source == "video":
            if len(sizes) != VIDEO_FRAME_COUNT:
                raise HTTPException(422, "Exactly 16 extracted video frames are required.")
            if any(type(n) is not int or not 0 < n <= MAX_VIDEO_FRAME_BYTES for n in sizes) or sum(sizes) > MAX_VIDEO_FRAME_BUNDLE:
                raise HTTPException(413, "Video frame bundle exceeds the upload limit.")
            # Only reported selected PTS can be checked here; the actual video upload
            # and decoded duration/size limits are enforced by the A provider.
            if duration_us is None or not 0 < duration_us <= self.video_max_seconds*1_000_000:
                raise HTTPException(422, "Video frame timestamps exceed the current duration limit.")
            return
        if multi:
            limits = self.multi_limits(enabled)
            if limits is None or not 2 <= len(sizes) <= limits.max_images:
                raise HTTPException(422, "Multi-image count exceeds the current limit or is disabled.")
            if sum(sizes) > limits.max_bytes:
                raise HTTPException(413, "Multi-image media exceeds the current upload limit.")
        elif len(sizes) != 1:
            raise HTTPException(422, "Exactly one media file is required.")
        cap = self.image_max_bytes
        if any(type(n) is not int or not 0 < n <= cap for n in sizes):
            raise HTTPException(413, "Media exceeds the current upload limit.")


async def read_media_policy(conn, *, lock=False):
    # One SQL snapshot for all six values. A final enqueue transaction obtains
    # shared row locks, so concurrent DBA edits linearize with job acceptance.
    rows = (await conn.execute(text("""
        SELECT config_key,config_value FROM workbench.common_configs
        WHERE config_group='workbench_policy' AND is_active
        AND config_key IN ('image_max_mb','video_max_mb','multi_image_max_count','video_max_seconds','image_file_types','video_file_types')
        ORDER BY config_key
    """ + (" FOR SHARE" if lock else "")))).mappings().all()
    values = {r["config_key"]:r["config_value"] for r in rows}
    if set(values) != set(KEYS) or any(type(values[k]) is not int for k in NUMERIC_KEYS):
        raise HTTPException(503, "Generation media policy is unavailable.")
    image, video, count, seconds = (values[k] for k in NUMERIC_KEYS)
    if not (1 <= image <= MAX_IMAGE//1_000_000 and 1 <= video <= MAX_VIDEO//1_000_000
            and 2 <= count <= MAX_MULTI_IMAGES and 1 <= seconds <= MAX_DURATION_US//1_000_000):
        raise HTTPException(503, "Generation media policy is invalid.")
    return MediaPolicy(image*1_000_000, video*1_000_000, count, seconds,
                       file_types(values["image_file_types"], IMAGE_TYPES),
                       file_types(values["video_file_types"], VIDEO_TYPES))
