# Third-party notices

## HAPI 0.35.0 + Fanxin patch 1

- License: AGPL-3.0-only, upstream LICENSE included in the deployment source package. `deploy/hapi/upstream.patch` is a modification of HAPI and is provided under the same AGPL-3.0 license; the rest of this repository is MIT (see LICENSE).
- Source: https://github.com/tiann/hapi/tree/06d9e51f5c6a3812ddf84bfdb4782596b392fbf1
- Fanxin changes: `deploy/hapi/upstream.patch` permits explicitly machine-scoped native-history import within the caller's namespace, adds optional durable acknowledgements for CLI history messages and imports process-local log redaction before CLI startup. Other management routes remain owner-only.
- Use: independent Hub and original CLI/Runner. Fanxin communicates using REST, SSE and the authenticated CLI Socket.IO namespace. Runtime-only log redaction is in `deploy/hapi/redact.cjs`.

## websockets 15.0.1

- License: BSD-3-Clause.
- Source: https://github.com/python-websockets/websockets/tree/15.0.1
- Use: authenticated, revocable forwarding of the existing native HAPI CLI WebSocket transport.

## Lucide Icons

- License: ISC
- Source: https://github.com/lucide-icons/lucide
- Use in this project: inline SVG notification icon in pwa/chat.html. No icon runtime is bundled.
