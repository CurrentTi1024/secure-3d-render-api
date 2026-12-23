# Protected raster golden fixtures

These exact 1000x700 paired PNGs are the synthetic shallow box ISO before/after
images from the prior local private Render HTTP verification at commit 441677b,
using Linux Docker CPU VTK. They contain no company data, original GLB, or user
upload. They are included here to assert original raster compatibility without
re-encoding, not as a production model or performance benchmark.

SHA256:
762b60219ae4303e424f74f683fd718d4709ac8669f8c2f3c5acdf8872bc5383  shallow-iso-before.png
9ee93b7be534fed207d614bd3ffb51d0729a2f5d6fcd5400d8a447d933aad0cb  shallow-iso-after.png

These six additional 512x360 images are actual normal six-view outputs from the
single-pod Linux CPU VTK standard-profile fixture produced during the later
Render security/dense study (final source ef79207). They are from a synthetic
scene only; no original geometry or company material is stored.
SHA256:
30826d4f28a463c84ede70e68abf1369a0a0f6b0eb71f3ddc1a81e113074b386  front.png
30826d4f28a463c84ede70e68abf1369a0a0f6b0eb71f3ddc1a81e113074b386  back.png
1eae87a0406ec7b9fe0babaaedfd1893476635bcb0642cf9a604b19841cf4c76  left.png
1eae87a0406ec7b9fe0babaaedfd1893476635bcb0642cf9a604b19841cf4c76  right.png
19bb6ec1376f5476b550c1452cce0be84057ed2b79be692dbe1c44f982d101df  top.png
19bb6ec1376f5476b550c1452cce0be84057ed2b79be692dbe1c44f982d101df  bottom.png
