"""Copy already validated generation input into private immutable asset ownership."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import re
import tempfile
from zipfile import ZIP_STORED, BadZipFile, ZipFile

from fastapi import HTTPException

from .generated_delivery import InvalidDelivery
from .generation_input import (
    MAX_IMAGE,
    MAX_MASK,
    MAX_MULTI_BYTES,
    MAX_MULTI_IMAGES,
    MAX_SELECTION,
    MAX_VIDEO_FRAME_BUNDLE,
    MAX_VIDEO_FRAME_BYTES,
    VIDEO_FRAME_COUNT,
    mask_png,
    strict_json,
)
from .generation_service import row, run
from .platform.file_ops import fail, register_key, reserve

_MIME_BY_EXT = {"png": "image/png", "jpg": "image/jpeg"}


async def _open_verified(storage, payload, *, selection=False, video=False):
    if selection:
        size, digest = payload.get("selectionBytes"), payload.get("selectionSha256")
        mime, key, maximum = "application/json", payload.get("selectionKey"), MAX_SELECTION
        allowed = {"application/json"}
    else:
        size, mime, digest = (payload.get(k) for k in ("mediaBytes", "mediaContentType", "mediaSha256"))
        key = payload.get("mediaKey")
        maximum = (
            (MAX_VIDEO_FRAME_BUNDLE if video else MAX_MULTI_BYTES) + 1024 * MAX_MULTI_IMAGES
            if mime == "application/zip" else MAX_IMAGE
        )
        allowed = {*_MIME_BY_EXT.values(), "application/zip"}
    if (
        type(size) is not int or not 1 <= size <= maximum or mime not in allowed
        or not isinstance(key, str) or
        not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        or payload.get("bucket") != storage.bucket
    ):
        raise InvalidDelivery("Invalid retained source metadata.")
    try:
        if hasattr(storage, "open_verified_file"):
            return await storage.open_verified_file(payload["bucket"], key, digest, size, mime)
        # Small test adapters may provide get only; production uses disk-spooled verified reads.
        if size > 32 * 1024**2:
            raise OSError("Verified source streaming is unavailable.")
        stored = await storage.get(payload["bucket"], key, size)
        if (
            stored.content_type != mime or len(stored.data) != size
            or hashlib.sha256(stored.data).hexdigest() != digest
        ):
            raise ValueError("Source integrity mismatch.")
        return io.BytesIO(stored.data)
    except (KeyError, FileNotFoundError, ValueError):
        raise InvalidDelivery("Original generation source is unavailable or invalid.") from None


async def _selection(storage, payload):
    with await _open_verified(storage,payload,selection=True) as source:
        data=source.read(MAX_SELECTION+1)
        try:
            if len(data)>MAX_SELECTION:
                raise ValueError()
            value=strict_json(data)
            if not isinstance(value,dict):
                raise ValueError()
            return value
        except (HTTPException,ValueError):
            raise InvalidDelivery("Invalid retained final selection.") from None


async def _write_mask(db, storage, op, name, selected, width, height):
    try:
        if type(width) is not int or type(height) is not int or not 1 <= width <= 8192 or not 1 <= height <= 8192 or width*height > 16_777_216:
            raise ValueError()
        encoded=selected["maskBase64"]
        await asyncio.to_thread(mask_png,encoded,width,height)
        raw=base64.b64decode(encoded,validate=True)
        if not 0 < len(raw)<=MAX_MASK:
            raise ValueError()
    except (KeyError,TypeError,ValueError,HTTPException):
        raise InvalidDelivery("Invalid final generation mask.") from None
    return await _write(db,storage,op,io.BytesIO(raw),name,"image/png",hashlib.sha256(raw).hexdigest(),len(raw))


async def _write(db, storage, op, file, name, mime, digest, size):
    key = op.prefix + "/source/" + name
    await register_key(db, op, key)
    file.seek(0)
    await storage.put_file(op.bucket, key, file, mime, digest, size)
    etag = await storage.verify(op.bucket, key, digest, size, mime)
    if not isinstance(etag, str) or not 1 <= len(etag) <= 256:
        raise OSError("Original source upload was not confirmed.")
    return {"key": key, "bytes": size, "sha256": digest, "contentType": mime, "etag": etag}


async def _copy_images(db, storage, op, payload, *, video=False):
    selected=await _selection(storage,payload)
    with await _open_verified(storage, payload, video=video) as source:
        if payload["mediaContentType"] != "application/zip":
            if video or set(selected)!={"width","height","maskBase64"}:
                raise InvalidDelivery("Invalid retained single-image selection.")
            ext = "png" if payload["mediaContentType"] == "image/png" else "jpg"
            item=await _write(db,storage,op,source,"000."+ext,payload["mediaContentType"],
                              payload["mediaSha256"],payload["mediaBytes"])
            item["mask"]=await _write_mask(db,storage,op,"000.mask.png",selected,selected["width"],selected["height"])
            return [item]
        try:
            with ZipFile(source) as archive:
                infos = archive.infolist()
                count=len(infos)
                expected_selection={"propagationId","width","height","frameCount","views"} if video else {"views"}
                if set(selected)!=expected_selection or not isinstance(selected["views"],list) or len(selected["views"])!=count:
                    raise InvalidDelivery("Original image bundle and selection mismatch.")
                if not (count == VIDEO_FRAME_COUNT if video else 2 <= count <= MAX_MULTI_IMAGES):
                    raise InvalidDelivery("Invalid retained source archive count.")
                total = 0
                max_one = MAX_VIDEO_FRAME_BYTES if video else MAX_IMAGE
                max_total = MAX_VIDEO_FRAME_BUNDLE if video else MAX_MULTI_BYTES
                for i, info in enumerate(infos):
                    ext = info.filename.rsplit(".", 1)[-1]
                    view=selected["views"][i]
                    keys={"fileName","mediaSha256","maskBase64"} | ({"frameIndex","ptsUs"} if video else {"width","height"})
                    if (
                        not isinstance(view,dict) or set(view)!=keys or view["fileName"]!=info.filename
                        or ext not in _MIME_BY_EXT
                        or info.filename != f"{i:03d}.{ext}"
                        or info.is_dir() or info.flag_bits & 1 or info.compress_type != ZIP_STORED
                        or not 1 <= info.file_size <= max_one or info.file_size != info.compress_size
                    ):
                        raise InvalidDelivery("Invalid retained source archive member.")
                    total += info.file_size
                if total > max_total:
                    raise InvalidDelivery("Retained source archive exceeds byte bound.")
                files = []
                for i,info in enumerate(infos):
                    view=selected["views"][i]
                    with (tempfile.TemporaryFile(mode="w+b") as original,archive.open(info) as member):
                        digest=hashlib.sha256()
                        size=0
                        for chunk in iter(lambda:member.read(65536),b""):
                            size+=len(chunk)
                            if size>info.file_size:
                                raise InvalidDelivery("Retained source member exceeded its declared length.")
                            digest.update(chunk)
                            original.write(chunk)
                        if size!=info.file_size or digest.hexdigest()!=view["mediaSha256"]:
                            raise InvalidDelivery("Retained source member digest or length mismatch.")
                        item=await _write(db,storage,op,original,info.filename,
                                          _MIME_BY_EXT[info.filename.rsplit(".",1)[-1]],digest.hexdigest(),size)
                        dim=selected if video else view
                        item["mask"]=await _write_mask(db,storage,op,f"{i:03d}.mask.png",view,dim["width"],dim["height"])
                        files.append(item)
                return files
        except (BadZipFile,NotImplementedError,KeyError,TypeError):
            raise InvalidDelivery("Original generation source archive is invalid.") from None


async def reserve_source(db, claim):
    """Use the current worker lease as publication fence; old candidates never reused."""
    root = claim.values["model_key"].rsplit("/", 1)[0]
    aid = claim.values["asset_id"]
    if not root.endswith("/assets/" + str(aid)):
        raise InvalidDelivery("Invalid retained source asset root.")
    async with db.transaction() as c:
        await row(
            c,
            "SELECT id FROM workbench.generation_jobs WHERE id=:id FOR UPDATE",
            id=claim.values["job_id"],
        )
        current = await row(
            c,
            """SELECT id FROM workbench.job_execute_log WHERE id=:id AND state='verifying'
            AND lease_token=:token AND lease_until>clock_timestamp() FOR UPDATE""",
            id=claim.id,
            token=claim.fence,
        )
        if not current:
            return None
        asset = await row(
            c,
            "SELECT id,revision FROM workbench.assets WHERE id=:id AND attempt_id=:e AND state='staging' FOR UPDATE",
            id=aid,
            e=claim.id,
        )
        if not asset:
            return None
        # A fresh active verification fence supersedes any old writer on a
        # still-staging asset. Retain exact candidate keys for ordinary GC.
        await run(
            c,
            """UPDATE workbench.file_ops SET state='failed',error_code='VERIFY_LEASE_REPLACED',
          error_message='Source copy ownership expired.',updated_at=clock_timestamp(),updated_by='worker'
          WHERE target_type='asset' AND target_id=:id AND state='writing' AND requested_by='worker'""",
            id=aid,
        )
        return await reserve(
            c,
            target_type="asset",
            target_id=aid,
            actor="worker",
            request_id=claim.fence,
            fingerprint=claim.values["input_payload"]["mediaSha256"],
            expected_revision=asset["revision"],
            bucket=claim.values["bucket"],
            root=root,
        )


async def prepare_source(db, storage, claim):
    source_type = claim.values["source_type"]
    payload = claim.values["input_payload"]
    if source_type == "video" and payload.get("mediaContentType") != "application/zip":
        return None, None  # Historical MP4 inputs have no recoverable exact frame bundle.
    if source_type == "text":
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 32000:
            raise InvalidDelivery("Final generation prompt is invalid.")
        return {"type": "text", "prompt": prompt}, None
    if source_type not in {"image", "video"}:
        raise InvalidDelivery("Unknown generation source type.")
    if (
        not isinstance(payload.get("mediaSha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", payload["mediaSha256"]) is None
    ):
        raise InvalidDelivery("Invalid original source digest.")
    try:
        op = await reserve_source(db, claim)
    except HTTPException as exc:
        if exc.status_code == 409:
            raise OSError("Original source copy ownership changed.") from None
        raise
    if op is None:
        return None, None
    try:
        files = await _copy_images(db, storage, op, payload, video=source_type=="video")
        return {"type": "image", "files": files}, op
    except BaseException as exc:
        # Best-effort cleanup; abandoned exact keys are already durable, so
        # a replaced lease or the daily stale-operation collector recovers them.
        try:
            await fail(
                db,
                op,
                code="SOURCE_COPY_FAILED",
                message="Original source copy did not complete.",
            )
        except Exception:
            pass
        if isinstance(exc, HTTPException) and exc.status_code == 409:
            raise OSError("Original source copy ownership changed.") from None
        raise
