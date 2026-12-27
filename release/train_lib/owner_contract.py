"""Owner socket and owner-action contract constants shared by release/train_lib and Maestro.

Layer 1 shared module: stdlib only, zero import-time side effects, never imports train_lib.common.
"""

import re

PROTOCOL = 1  # wire version shared by controller.sock and o.sock
# Short on purpose: no longer than c.sock, the shortest name the dev harness gives the controller's socket, so
# it fits wherever that one does (a Unix socket path takes about 100 bytes).
SOCKET_FILE = "o.sock"

# The browser-exposed owner API routes and the HTTP method each takes (release/train_lib/owner_api.py, OwnerApi.routes).
ROUTES = {
    "state": "GET",
    "approve": "POST",
    "lift-hold": "POST",
    "hold": "POST",
    "try-again": "POST",
    "release-deploy": "POST",
    "hold-deploys": "POST",
    "deploy-now": "POST",
    "retry-pin": "POST",
    "publish-consent": "POST",
    "override": "POST",
    "request": "POST",
    "abandon": "POST",
    "write-approve": "POST",
    "write-reject": "POST",
    "write-show": "GET",
    "live-update": "POST",
}

WRITE_ID = re.compile(r"[1-9][0-9]{0,8}")  # owner_api.read_fields' "id": a write's number, at most nine digits
RUN_ID = re.compile(r"[1-9][0-9]{0,8}")  # confirm-deploy run id
