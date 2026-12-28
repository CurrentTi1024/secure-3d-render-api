"""Typed result of guarded native model inspection."""
from dataclasses import dataclass

MAX_UPLOAD = 32 * 1024 * 1024
MAX_VIEW = 4 * 1024 * 1024
VIEWS = ("iso", "front", "back", "left", "right", "top", "bottom")


class InvalidRobotUpload(ValueError):
    """A native or structural model validator rejected content."""


@dataclass(frozen=True)
class ValidatedRobot:
    file_format: str
    png_previews: dict[str, bytes]
    render_glb: bytes | None = None
    metadata_json: bytes | None = None
