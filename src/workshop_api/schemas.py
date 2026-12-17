from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


Number = Annotated[float, Field(ge=-100000, le=100000)]
Vec = tuple[Number, Number, Number]
Unit = Annotated[float, Field(ge=0, le=1)]


class Edit(Strict):
    revision: int
    action: Literal[
        "demo", "add", "remove", "pose", "resize", "rename", "undo", "redo", "submit"
    ]
    id: str = ""
    name: str = ""
    position: Vec = (0, 0, 0)
    rotation: Vec = (0, 0, 0)
    dimensions: Vec = (0, 0, 0)


class Frame(Strict):
    revision: int
    view: Literal["iso", "front", "right", "left", "back", "top", "bottom", "orbit"] = "iso"
    azimuth: float = Field(default=0, ge=-360, le=360)
    elevation: float = Field(default=0, ge=-89.99, le=89.99)
    span: float = Field(default=0, ge=0, le=1000000)
    center: Vec = (0, 0, 0)
    selected: str = Field(default="", max_length=32)
    interactive: bool = False
    previewRotation: Vec | None = None
    points: list[tuple[Unit, Unit]] = Field(default_factory=list, max_length=2)


class Instance(Strict):
    id: str = Field(pattern="^[a-zA-Z0-9-]{1,32}$")
    assetId: str
    assetVersion: int = Field(ge=1)
    name: str = Field(default="", max_length=64)
    positionMm: Vec = (0, 0, 0)
    rotationDeg: Vec = (0, 0, 0)
    dimensionsMm: Vec | None = None
    parentId: str = ""
    linkId: str = ""
    joints: dict[str, Number] = Field(default_factory=dict, max_length=256)


class Scene(Strict):
    schemaVersion: Literal[1]
    instances: list[Instance] = Field(min_length=1, max_length=24)


class DraftFrame(Frame):
    draftId: str = ""
    scene: Scene
    frameSeq: int = Field(ge=0)


class Save(Strict):
    expectedRevision: int
    requestId: str = Field(pattern="^[a-zA-Z0-9-]{1,64}$")
    kind: Literal["single", "assembly", "publish"]
    id: str = ""
    name: str = ""
    scene: Scene


MAX_UPLOAD_BYTES = 32 * 1024**2


class DeleteAsset(Strict):
    expectedRevision: int = Field(ge=0)
    requestId: str = Field(pattern="^[a-zA-Z0-9-]{1,64}$")
