"""Canonical AP-specific API namespaces."""
WORKBENCH = "/api/workbench/v1"
IMAGE2CAD = "/api/image2cad/v1"
TEXT2CAD = "/api/text2cad/v1"
RENDER = "/api/render/v1"
ACCESS_CONTEXT = WORKBENCH + "/access/context"
ROLE_PATHS = frozenset(WORKBENCH+"/role/"+action for action in ("list","create","delete"))
TEAM_PATHS = frozenset(WORKBENCH+"/team/"+action for action in ("list","set-readonly"))
GLOBAL_ADMIN_PATHS = ROLE_PATHS | TEAM_PATHS
PRIVATE_LIVE = "/health/live"
PRIVATE_READY = "/health/ready"
PRIVATE_HEALTH_PATHS = frozenset((PRIVATE_LIVE, PRIVATE_READY))
PRIVATE_CALLBACK = WORKBENCH+"/internal/job-callback"
