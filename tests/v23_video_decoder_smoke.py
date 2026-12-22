"""Explicit actual ffmpeg/ffprobe smoke. Run in local API Docker image with decoder installed."""

import base64
import io
import json
import shutil
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path

from fastapi import HTTPException
from PIL import Image

from workshop_api.v23_generation_input import FFprobeDecoder


def check():
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("Actual ffmpeg and ffprobe are required for this smoke.")
    decoder = FFprobeDecoder(ffprobe)
    mask = Image.new("L", (64, 48), 255)
    buf = io.BytesIO()
    mask.save(buf, format="PNG")
    encoded = base64.b64encode(buf.getvalue()).decode()
    with tempfile.TemporaryDirectory() as d:
        for ext, codec in (("mp4", "libx264"), ("webm", "libvpx-vp9")):
            path = Path(d) / f"offset-vfr.{ext}"
            command = [
                ffmpeg,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=64x48:rate=10",
                "-frames:v",
                "16",
                "-vf",
                "setpts=(N+floor(N/3))/(10*TB)",
                "-fps_mode",
                "vfr",
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                codec,
                "-output_ts_offset",
                "3",
                str(path),
            ]
            subprocess.run(command, check=True)
            output = subprocess.check_output(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_frames",
                    "-show_entries",
                    "frame=best_effort_timestamp_time",
                    "-of",
                    "json",
                    str(path),
                ]
            )
            pts = [
                int(Decimal(f["best_effort_timestamp_time"]) * 1_000_000)
                for f in json.loads(output)["frames"]
            ]
            assert (
                len(pts) == 16 and pts[0] > 0 and len({b - a for a, b in zip(pts, pts[1:])}) > 1
            ), pts
            selection = {
                "width": 64,
                "height": 48,
                "frameCount": 16,
                "masks": [
                    {"frameIndex": i, "ptsUs": p - pts[0], "maskBase64": encoded}
                    for i, p in enumerate(pts)
                ],
            }
            with path.open("rb") as f:
                assert decoder(f, selection) == (ext, "video/" + ext)
            selection["masks"][2]["ptsUs"] += 1
            with path.open("rb") as f:
                try:
                    decoder(f, selection)
                except HTTPException as exc:
                    assert exc.status_code == 422
                else:
                    raise AssertionError("Wrong frame PTS accepted.")
            print(
                f"{ext}: 16 real frames, nonzero first PTS {pts[0]}us, VFR, byte-correct select and wrong PTS rejection"
            )

        def reject(label, path, selection):
            try:
                with path.open("rb") as f:
                    decoder(f, selection)
            except HTTPException as exc:
                assert exc.status_code == 422, (label, exc.status_code)
                print(label + ": rejected 422")
            else:
                raise AssertionError(label + " unexpectedly accepted")

        source = Path(d) / "offset-vfr.mp4"
        ordinary = {"width": 64, "height": 48, "frameCount": 16, "masks": []}
        rotated = Path(d) / "rotated.mp4"
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-i",
                str(source),
                "-c",
                "copy",
                "-metadata:s:v:0",
                "rotate=90",
                str(rotated),
            ],
            check=True,
        )
        reject("rotation metadata not yet agreed with provider", rotated, ordinary)
        multi = Path(d) / "two-tracks.mp4"
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-map",
                "0:v:0",
                "-c",
                "copy",
                str(multi),
            ],
            check=True,
        )
        reject("multiple video tracks", multi, ordinary)
        truncated = Path(d) / "truncated.mp4"
        truncated.write_bytes(source.read_bytes()[:64])
        reject("truncated actual MP4", truncated, ordinary)
        long_clip = Path(d) / "duration-over-limit.mp4"
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=size=64x48:rate=1/100",
                "-frames:v",
                "2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(long_clip),
            ],
            check=True,
        )
        reject("actual clip exceeding duration cap", long_clip, ordinary)

        huge = Path(d) / "over-pixel-budget.mp4"
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-threads",
                "1",
                "-f",
                "lavfi",
                "-i",
                "color=size=4200x4000:rate=1",
                "-frames:v",
                "1",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                str(huge),
            ],
            check=True,
        )
        reject(
            "actual oversized decoded pixel dimensions",
            huge,
            {"width": 4200, "height": 4000, "frameCount": 1, "masks": []},
        )

        try:
            decoder(io.BytesIO(b"ffconcat version 1.0\nfile '/etc/passwd'\n"), {})
        except HTTPException as exc:
            assert exc.status_code == 422
        else:
            raise AssertionError("Playlist was not rejected.")
        print("Playlist/concat sniff rejected before decoder.")


if __name__ == "__main__":
    check()
