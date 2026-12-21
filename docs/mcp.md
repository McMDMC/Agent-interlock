# MCP gateway

## stdio (any MCP server, any language)

`interlock mcp-proxy` sits between an MCP client and a stdio MCP server
(spec 2026-07-28). It changes two things and relays the rest untouched:

* **`tools/call`** is checked first. A blocked call never reaches the server.
  The client gets a normal tool result with `isError: true` and the reason,
  so the model can correct itself.
* **`tools/list`** is cut down to the tools the policy declares. The model
  never sees a tool it may not use. `--show-all` turns this off.
* **Results** of calls it let through run the policy's `trip` rules against
  `structuredContent`, the same rules the ADK plugin uses. An `isError`
  result from a tool class in `estop_on_fault` latches the E-stop. Either
  way the reason is appended to the result so the model sees it.

Every forwarded message is re-serialised from what the gateway parsed, never
passed through as raw bytes. A trick like duplicate JSON keys
(`{"name":"format_disk","name":"read_sensor"}`) therefore cannot show the
server a different call from the one that was checked.

```bash
interlock mcp-proxy --policy policies/robot_cell.toml --agent planner-01 \
    --state /var/lib/interlock/latch.json --audit audit.jsonl \
    -- python examples/mcp_robot_server.py
```

Claude Code `.mcp.json`, or any client config: point the server entry at the gateway.

```json
{
  "mcpServers": {
    "robot-cell": {
      "command": "interlock",
      "args": ["mcp-proxy", "--policy", "policies/robot_cell.toml", "--agent", "claude",
               "--state", "/tmp/cell-latch.json", "--", "python", "examples/mcp_robot_server.py"]
    }
  }
}
```

Tested with the official MCP Python SDK 2.3.0 on both sides
(`tests/test_mcp_sdk_interop.py`). `kill -HUP <pid>` reloads the policy
without dropping the session. A broken policy is rejected, the old one stays
active, and both outcomes are written to the audit log.

## Approvals: `interlock permit`

A tool with `require_approval = true` needs a person. Start either gateway
with `--permits FILE` and the call waits for one:

```bash
interlock mcp-http --policy cell.toml --agent assistant --upstream ... \
    --permits /var/lib/interlock/permits.json --permit-ttl 300

interlock permit list    --permits /var/lib/interlock/permits.json
interlock permit approve P-3f9a1c --operator m.mustermann --permits /var/lib/interlock/permits.json
interlock permit reject  P-3f9a1c --operator m.mustermann --permits /var/lib/interlock/permits.json
```

1. The agent calls the tool. The gateway answers with `hold` and a request
   number. `permit list` shows the operator the call and the readings.
2. The operator approves or rejects.
3. The agent repeats exactly the same call. The gateway takes the answer out
   of the file and decides again from scratch.

An approval covers one agent, one tool, one set of arguments and one version
of the policy, for `--permit-ttl` seconds and one attempt. If the pressure is
back when the call runs, the call is refused and the approval is gone: the
operator agreed to a machine in another state.

* **Whoever can write the file can approve.** The agent must have no shell,
  file tool or shared volume that reaches it.
* Run `interlock permit` as the user the gateway runs as. The file is
  readable for that user only.
* The operator's name is typed in, not verified. Access to that shell is the
  check.
* The file belongs to one host. Cloud Run instances do not share it, so
  approvals need a single instance there.
* Without `--permits` nobody can answer, and the call stays on hold as in
  1.0.

## Live signals and the self-test

If the policy has an `[opcua]` table ([format](policy.md#conditions-on-the-machine-state)),
both gateways read the signals in the background. A lost connection makes the
values old, and the calls that need them are refused. `--self-test` runs the
[fault analysis](faults.md) first and refuses to start with a policy that
fails it.

## Over Streamable HTTP (Cloud Run)

`interlock mcp-http` is a reverse proxy for one MCP endpoint. It applies the
same gating, filtering and trips, and relays JSON and SSE responses one
re-serialised message at a time.

```bash
python examples/mcp_robot_server.py --http 8081           # the real server
interlock mcp-http --policy policies/robot_cell.toml --agent planner-01 \
    --upstream http://127.0.0.1:8081/mcp --listen 127.0.0.1:8080 \
    --state latch.json --audit audit.jsonl                # clients use :8080/mcp
```

Spec 2026-07-28 mirrors body fields into headers (`Mcp-Method`, `Mcp-Name`,
`Mcp-Param-*`) so load balancers and WAFs can route without reading JSON.
That allows a split-brain bypass: the body says `read_sensor`, the header
says `format_disk`, and whatever trusts the header acts on the wrong call.
The gateway validates every mirrored header against the body *before* the
policy check (spec: any server that processes the body MUST). A mismatch,
a duplicated routing header or malformed base64 gets
`400` / `-32020 HeaderMismatch`, is written to the audit log and is never
forwarded. Upstream gets routing headers the gateway regenerated from the
body it checked. `Mcp-Param-*` are checked against the tool's
`x-mcp-header` schema, learned from `tools/list` (fetched on demand).

Other guards: binds `127.0.0.1` by default; a request with an `Origin` not
in `--allow-origin` gets `403` (DNS rebinding); bodies over `--max-body`
get `413`; batches are refused. `Authorization` is passed through and
`401` / `WWW-Authenticate` relayed, so OAuth flows still work. Earlier
protocol revisions (`initialize`, `Mcp-Session-Id`, `GET` streams,
`DELETE`) are relayed with the same gating. `GET /healthz` reports E-stop
and lockout state.

**No answer = fault.** If an allowed call goes out and no valid answer comes
back (upstream drops the connection, answers `200` with something that is
not JSON-RPC, a 2026-07-28 event stream ends early, the stdio server exits),
the result was never checked. The gateway returns `502` / `-32603` instead
of relaying anything unchecked, and records a `tool_fault`. For classes in
`estop_on_fault` (`actuate` by default) that latches the E-stop: the command
may have reached the drive, so its state is unknown. A refused connection is
not a fault; the request never left. `--audit -` writes the hash chain to stdout as JSON
lines, which Cloud Logging stores as structured `jsonPayload`.

Tested with the official MCP Python SDK 2.3.0 client and server over real
HTTP, both in 2026-07-28 mode and in legacy session mode
(`tests/test_mcp_sdk_interop.py`). Header smuggling cases are in
`tests/test_mcp_http.py`.

**Cloud Run:** `deploy/cloudrun/service.yaml` runs the gateway as the
ingress container and the MCP server as a sidecar on `127.0.0.1:8081`. The
server has no route of its own, so every call goes through the interlock.
The policy is mounted from Secret Manager. Callers authenticate with Cloud
Run IAM. Latches live in Firestore, so the service can scale out and still
has one E-stop: give the service account `roles/datastore.user`.

```bash
docker build -t REGION-docker.pkg.dev/PROJECT_ID/agent-interlock/gateway:1.1.0 .
gcloud run services replace deploy/cloudrun/service.yaml --region REGION
```

**MCP server as its own Cloud Run service.** If the server cannot run as a
sidecar, deploy it with authentication required and let the gateway prove
its identity:

```bash
interlock mcp-http --policy cell.toml --agent planner-01 \
  --upstream https://robot-mcp-HASH-REGION.a.run.app/mcp --upstream-id-token
```

The gateway fetches a Google-signed ID token from the metadata server
(audience: the upstream's origin URL, or `--upstream-audience` for a custom
audience), caches it until 5 min before `exp`, and sends it as
`X-Serverless-Authorization: Bearer ...`. Cloud Run checks that header
instead of `Authorization` when both are present, so the client's own
`Authorization` still reaches the server. A client-supplied
`X-Serverless-Authorization` is replaced. No token, no request: the gateway
answers `502`, audits `mcp_upstream_error`, and nothing reaches the
upstream (so no fault, no E-stop). Only `https://` upstreams are accepted.

The upstream now has a route of its own, so the "one way in" property
depends on IAM:

* Grant `roles/run.invoker` on the upstream to the gateway's service
  account **only**. Anyone else with that role bypasses the interlock.
* Optionally set the upstream's ingress to `internal` and send the
  gateway's egress through the VPC (Direct VPC egress, all traffic, Private
  Google Access). Requests from another Cloud Run service count as internal
  only on that path.

```bash
gcloud run services add-iam-policy-binding robot-mcp --region REGION \
  --member serviceAccount:GATEWAY_SA@PROJECT_ID.iam.gserviceaccount.com \
  --role roles/run.invoker
```


---
[← README](../README.md)
