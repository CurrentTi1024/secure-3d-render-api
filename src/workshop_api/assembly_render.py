"""Bounded private assembly render plan and six-view delivery."""
import asyncio
import base64
import hashlib
import json
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID

from .generated_delivery import VIEWS, AtomicObjectStore, Blob, _image
from .generation_worker import InvalidDelivery

if TYPE_CHECKING:
    from .normalized_assembly import Manifest
    from .render_client_v1 import PostRenderClient

MAX_RENDER_SOURCE_BYTES = 32 * 1024**2
MAX_RENDER_OPTIONS_BYTES = 256 * 1024
MAX_PREVIEW_BYTES = 1024**2
_KEY_VIEW_LIMIT = 64
PREVIEW_WIDTH, PREVIEW_HEIGHT = 512, 360


class AssemblyPreviewError(ValueError):
    """The canonical render plan or rendered preview cannot be accepted."""


@dataclass(frozen=True)
class RenderRef:
    source: Literal["workspace", "library"]
    asset_id: UUID
    format: str
    size_bytes: int
    checksum: str
    scale: tuple[float, float, float]

    @property
    def token(self):
        return f"{self.source}-{self.asset_id.hex}"


@dataclass(frozen=True)
class RenderPlan:
    workspace_id: UUID
    refs: tuple[RenderRef, ...]
    nodes: tuple[dict, ...]

    @property
    def rigs(self):
        return [ref.token for ref in self.refs if ref.format != "glb"]

    @property
    def fingerprint(self):
        payload = [
            [ref.token, ref.format, ref.size_bytes, ref.checksum, ref.scale] for ref in self.refs
        ]
        return hashlib.sha256(json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class BoundedAssemblySourceReader(Protocol):
    async def read(self, *, workspace_id: UUID, ref: RenderRef) -> bytes:
        """Look up only this eligible DB-selected source and read bounded private bytes.

        Never follow client-supplied paths. Enforce ref.size_bytes before allocating.
        The renderer checks the supplied digest and length again before transmission.
        """


def plan_render(workspace_id: UUID, manifest: "Manifest", refs: tuple[RenderRef, ...]) -> RenderPlan:
    refs = tuple(sorted(refs, key=lambda ref: ref.token))
    lookup = {(ref.source, ref.asset_id): ref for ref in refs}
    if len(lookup) != len(refs) or set(lookup) != {(i.source, i.assetId) for i in manifest.instances}:
        raise AssemblyPreviewError("Assembly render references are not fully resolved.")
    if any(not 0 < ref.size_bytes <= MAX_RENDER_SOURCE_BYTES for ref in refs):
        raise AssemblyPreviewError("Assembly render source exceeds the private Render limit.")
    nodes = []
    for i in manifest.instances:
        ref = lookup[i.source, i.assetId]
        scale = [x*y for x, y in zip(i.scaleXYZ, ref.scale, strict=True)]
        if any(not math.isfinite(value) or not 0.000001 <= value <= 100000 for value in scale):
            raise AssemblyPreviewError("Combined assembly scale is outside the Render budget.")
        if ref.format != "glb" and len(set(scale)) > 1:
            raise AssemblyPreviewError("Articulated models require uniform scale.")
        if any(len(j) > _KEY_VIEW_LIMIT for j in i.joints) or (
            i.linkId and len(i.linkId) > _KEY_VIEW_LIMIT
        ):
            raise AssemblyPreviewError("A native link or joint exceeds the Render identifier limit.")
        nodes.append({
            "id": i.id, "asset": ref.token, "position": list(i.positionMm),
            "rotation": list(i.rotationDeg), "scale": scale, "joints": i.joints,
            "parentId": i.parentId or "", "linkId": i.linkId or "",
        })
    plan = RenderPlan(workspace_id, refs, tuple(nodes))
    if len(json.dumps({"rigs": plan.rigs, "nodes": nodes}).encode()) > MAX_RENDER_OPTIONS_BYTES:
        raise AssemblyPreviewError("Assembly render options exceed the private Render limit.")
    return plan


class AssemblyPreviewRenderer:
    def __init__(self, reader: BoundedAssemblySourceReader, client: "PostRenderClient", *, slots=1, capacity=None):
        if type(slots) is not int or not 1 <= slots <= 4:
            raise ValueError("Invalid assembly preview Render concurrency.")
        self.reader, self.client = reader, client
        self._slots = capacity if capacity is not None else asyncio.Semaphore(slots)

    async def render(self, plan: RenderPlan) -> dict[str, Blob]:
        return await self._run(plan, self._render)

    async def frame(self, plan: RenderPlan, options: dict) -> dict:
        return await self._run(plan, lambda plan, files: self.client.call(
            "frame", files, nodes=list(plan.nodes), rigs=plan.rigs, **options,
        ))

    async def _run(self, plan, operation):
        try:
            async with asyncio.timeout(3):
                await self._slots.acquire()
        except TimeoutError:
            raise AssemblyPreviewError("Assembly preview capacity is busy.") from None
        worker = None
        try:
            files = {}
            for ref in plan.refs:
                raw = await self.reader.read(workspace_id=plan.workspace_id, ref=ref)
                if (not isinstance(raw, bytes) or len(raw) != ref.size_bytes
                        or hashlib.sha256(raw).hexdigest() != ref.checksum):
                    raise AssemblyPreviewError("An assembly source no longer matches its verified bytes.")
                files[ref.token] = raw
            # PostRenderClient owns its regular HTTP transport deadline. Keep the
            # permit until synchronous Render finishes even if caller disconnects.
            worker = asyncio.create_task(asyncio.to_thread(operation, plan, files))
            return await asyncio.shield(worker)
        finally:
            if worker is not None and not worker.done():
                worker.add_done_callback(self._release)
            else:
                self._slots.release()

    def _release(self, worker):
        self._slots.release()
        if not worker.cancelled():
            worker.exception()

    def _render(self, plan, files):
        payload = self.client.call("preview-six", files, nodes=list(plan.nodes), rigs=plan.rigs)
        views = payload.get("views") if isinstance(payload, dict) else None
        if not isinstance(views, dict) or set(views) != set(VIEWS):
            raise AssemblyPreviewError("Render did not return exactly six assembly views.")
        return {view: _decode_png(views[view]) for view in VIEWS}


def _decode_png(encoded):
    if (not isinstance(encoded, str) or not 0 < len(encoded) <= 4*((MAX_PREVIEW_BYTES+2)//3)):
        raise AssemblyPreviewError("Assembly preview exceeds the image byte budget.")
    try:
        raw = base64.b64decode(encoded, validate=True)
        # Render preview-six fixed PNG dimensions. Bound both wire bytes and decoded pixels.
        if not 24 <= len(raw) <= MAX_PREVIEW_BYTES or (
            int.from_bytes(raw[16:20]) != PREVIEW_WIDTH or int.from_bytes(raw[20:24]) != PREVIEW_HEIGHT
        ):
            raise ValueError
        kind, _ = _image(raw, PREVIEW_WIDTH, PREVIEW_WIDTH * PREVIEW_HEIGHT)
        if kind != "PNG":
            raise ValueError
    except (ValueError, InvalidDelivery) as exc:
        raise AssemblyPreviewError("Render returned an invalid assembly PNG.") from exc
    return Blob.of(raw, "image/png")


async def publish_assembly_previews(
    store: AtomicObjectStore, *, bucket: str, root: str,
    manifest_checksum: str, source_fingerprint: str, views: dict[str, Blob],
) -> dict[str, str]:
    if set(views) != set(VIEWS):
        raise AssemblyPreviewError("Render did not return exactly six assembly views.")
    named = {}
    for view in VIEWS:
        blob = views[view]
        if (not isinstance(blob, Blob) or not isinstance(blob.data, bytes)
                or not 0 < len(blob.data) <= MAX_PREVIEW_BYTES or blob.content_type != "image/png"):
            raise AssemblyPreviewError("Render returned an unsupported assembly image.")
        # Validate adapter output again at the commit boundary, including actual PNG bytes.
        checked = _decode_png(base64.b64encode(blob.data).decode("ascii"))
        if checked != blob:
            raise AssemblyPreviewError("Assembly preview digest is invalid.")
        named[view] = (f"{root}/assembly-previews/{view}.png", blob)
    manifest = {
        "assembly": manifest_checksum, "sources": source_fingerprint,
        "views": {view: {"contentType": blob.content_type, "sha256": blob.sha256,
                         "size": len(blob.data)} for view, (_, blob) in named.items()},
    }
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii")
    # Lock the entire outcome before writing any view, so retries across pods
    # cannot publish a mixed frame set.
    await store.create_or_same(bucket=bucket, key=f"{root}/assembly-preview-manifest.json",
                               blob=Blob.of(raw, "application/json"))
    for key, blob in named.values():
        await store.create_or_same(bucket=bucket, key=key, blob=blob)
    return {view: key for view, (key, _) in named.items()}
