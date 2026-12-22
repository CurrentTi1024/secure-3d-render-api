"""Explicit staging-only composition of trusted Render and catalog object storage."""

from workshop_api.db import AsyncDatabase
from workshop_api.render_client_v1 import PostRenderClient
from workshop_api.robot_library_import import RenderRobotUploadValidator
from workshop_api.robot_library_s3 import RobotLibraryS3Store
from workshop_api.robot_library_upload import RobotLibraryUploader


def bind_native_catalog(
    db: AsyncDatabase, *, bucket: str, storage: RobotLibraryS3Store, render: PostRenderClient,
) -> RobotLibraryUploader:
    """The caller owns both transports; run storage.assert_ready() before serving traffic."""
    return RobotLibraryUploader(db, bucket=bucket, storage=storage, verification=storage,
                                validator=RenderRobotUploadValidator(render))
