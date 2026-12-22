"""Generate small redistributable catalog test models in a disposable directory.

Run in the Render project's test environment (trimesh and py7zr).
"""

import hashlib
import sys
from pathlib import Path
from zipfile import ZipFile

import py7zr
import trimesh

DEST = Path(sys.argv[1])
DEST.mkdir(parents=True, exist_ok=True)
GLB = trimesh.creation.box(extents=[0.25, 0.38, 0.12]).export(file_type="glb")
(DEST / "fixture.glb").write_bytes(GLB)
URDF = b"""<robot name="synthetic_gripper">
<link name="base"><visual><geometry><box size=".18 .15 .1"/></geometry></visual></link>
<link name="jaw"><visual><geometry><box size=".05 .025 .2"/></geometry></visual></link>
<joint name="open" type="prismatic"><parent link="base"/><child link="jaw"/>
<origin xyz=".05 0 .14"/><axis xyz="1 0 0"/><limit lower="0" upper=".08"/></joint>
</robot>"""
(DEST / "fixture.urdf").write_bytes(URDF)
PACKAGE = URDF.replace(b'<box size=".18 .15 .1"/>',
                       b'<mesh filename="package://fixture/mesh.glb"/>')
(DEST / "missing.urdf").write_bytes(PACKAGE)
paths = {"fixture/gripper.urdf": PACKAGE, "fixture/mesh.glb": GLB}
with ZipFile(DEST / "fixture.zip", "w") as output:
    for name, data in paths.items():
        output.writestr(name, data)
with py7zr.SevenZipFile(DEST / "fixture.7z", "w") as output:
    for name, data in paths.items():
        output.writestr(data, name)

for fixture_file in sorted(DEST.glob("fixture.*")):

    print(f"{hashlib.sha256(fixture_file.read_bytes()).hexdigest()}  {fixture_file.name}")
