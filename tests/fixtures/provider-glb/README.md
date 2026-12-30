# Provider-format verification fixtures

Original synthetic textured cube (0.2 × 0.1 × 0.15 m), generated with trimesh and Pillow.
No external files or vendor models are included. The variants were produced with
the pinned Render repository script `glb_compat/generate-test-fixtures.mjs`:

```sh
node /path/to/render/glb_compat/generate-test-fixtures.mjs source.glb . tex.webp
```

- source.glb: regular embedded PNG / core GLB
- draco.glb: real Draco compressed geometry
- meshopt.glb: real meshoptimizer compressed / quantized geometry
- texture-transform.glb: KHR_texture_transform texture coordinates
- webp.glb: embedded WebP resource extension

Verify tests assert original bytes are accepted without Render, while the real
native test separately exercises the existing Render inspect API for each.
