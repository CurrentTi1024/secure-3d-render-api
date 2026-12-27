"""Canonical AP-specific API namespaces."""
WORKBENCH = "/api/workbench/v1"
IMAGE2CAD = "/api/image2cad/v1"
TEXT2CAD = "/api/text2cad/v1"
RENDER = "/api/render/v1"
ACCESS_CONTEXT = WORKBENCH + "/access/context"
ROLE_PATHS = frozenset(WORKBENCH+"/role/"+action for action in ("list","create","delete"))
PRIVATE_READY = WORKBENCH+"/system/ready"
PRIVATE_CALLBACK = WORKBENCH+"/internal/job-callback"
