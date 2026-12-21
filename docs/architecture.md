# Architecture

Four views of the codebase (v1.1.0). GitHub renders these diagrams inline.

## 1. Modules and how they connect

Entry points on top. Every path into a tool goes through `Interlock.check()`.

```mermaid
flowchart TB
    subgraph clients["Who calls tools"]
        ADKAgent["Google ADK agent"]
        MCPClient["MCP client<br/>(Claude Code, Gemini CLI, ...)"]
        PyCode["Plain Python code"]
        ROSAgent["ROS 2 agent<br/>/agent/cmd_vel · /agent/... action"]
        Operator["Operator shell"]
    end

    subgraph entry["Entry points"]
        adk["adapters/adk.py<br/>InterlockPlugin<br/>before / after / on_error"]
        gw["mcp_gateway.py<br/>McpGateway + run_stdio"]
        http["mcp_http.py<br/>HttpGateway (Streamable HTTP)"]
        idtoken["idtoken.py<br/>Cloud Run ID token (optional)"]
        guard["guard.py<br/>@guarded"]
        ros2["adapters/ros2.py + ros2_node.py<br/>VelocityGate · ActionGate"]
        cli["cli.py<br/>interlock ..."]
        opcua["adapters/opcua.py<br/>OpcUaSignals (read only)"]
    end

    subgraph core["Core (stdlib only)"]
        engine["engine.py<br/>Interlock.check()<br/>lockout · E-stop · reload"]
        policy["policy.py<br/>Policy · ToolRule · ParamRule<br/>KeepOut · RateLimit"]
        decision["decision.py<br/>ToolCall · Decision · Verdict"]
        signals["signals.py<br/>live conditions, plausibility"]
        faults["faults.py<br/>breaks signals and arguments"]
        permit["permit.py<br/>PermitStore (one call, one attempt)"]
    end

    subgraph persist["Persistence"]
        audit["audit.py<br/>AuditLog (SHA-256 chain, operator pseudonyms)"]
        retention["retention.py<br/>audit-export (segments + manifest)"]
        state["state.py<br/>LatchStore (flock + atomic write)"]
        fstate["state_firestore.py<br/>FirestoreLatchStore (multi-host)"]
    end

    toml[("policies/*.toml")]
    auditfile[("audit.jsonl")]
    latch[("latch.json<br/>shared by all processes")]
    fsdoc[("Firestore document<br/>shared by all hosts")]
    server["Real tool / MCP server / robot"]

    ADKAgent --> adk
    MCPClient -->|stdio JSON-RPC| gw
    MCPClient -->|HTTP POST / SSE| http
    http -->|shared protocol logic| gw
    http -->|--upstream-id-token| idtoken
    idtoken -->|identity?audience=| metadata[("metadata server")]
    PyCode --> guard
    ROSAgent --> ros2
    Operator --> cli

    adk --> engine
    gw --> engine
    guard --> engine
    ros2 --> engine
    cli -->|validate · check · bench · mcp-proxy · mcp-http| engine
    cli -->|estop · reset · release · status| state

    plc[("PLC / OPC UA server")] -->|background poll| opcua
    opcua -->|last readings| engine
    engine --> signals
    faults -->|every fault, real decision| engine
    cli -->|faults · --self-test| faults
    cli -->|permit approve / reject| permit
    gw -->|request / take| permit
    permit --> permitfile[("permits.json<br/>operator only")]

    engine --> policy
    engine --> decision
    engine --> audit
    engine --> state
    state -->|firestore://| fstate
    policy -->|load + digest| toml
    audit --> auditfile
    cli -->|audit-export · verify-export| retention
    retention -->|verify chain, read| auditfile
    retention -->|read-only / Object Lock| archive[("archive<br/>WORM / S3 Object Lock")]
    state --> latch
    fstate -->|poll 0.5 s · per-field writes| fsdoc

    gw -->|only if allowed| server
    http -->|only if allowed| server
    adk -->|only if allowed| server
    guard -->|only if allowed| server
    ros2 -->|only if allowed · stop burst · cancel on latch| server
```

## 2. What `check()` does, in order

The first check that fails decides the verdict. Anything not explicitly
allowed is denied.

```mermaid
flowchart TD
    start(["ToolCall(agent, tool, args)"]) --> sync["Sync latches from latch.json<br/>(other processes, operator CLI)"]
    sync --> lo{"Agent locked out?"}
    lo -->|yes| LOCK["LOCKOUT"]
    lo -->|no| known{"Tool in policy?"}
    known -->|no| DENY["DENY"]
    known -->|yes| es{"E-stop latched and<br/>tool class in estop_blocks?"}
    es -->|yes| LOCK
    es -->|no| ag{"Agent allowed<br/>for this tool?"}
    ag -->|no| DENY
    ag -->|yes| ex{"Undeclared args?<br/>(strict)"}
    ex -->|yes| DENY
    ex -->|no| pr{"Params OK?<br/>type · min/max · enum<br/>pattern · max_len · no NaN"}
    pr -->|no| DENY
    pr -->|yes| ko{"Target inside a<br/>keep-out zone?"}
    ko -->|yes| DENY
    ko -->|no| st{"Machine state proven?<br/>signals usable, no contradiction,<br/>enough proofs"}
    st -->|no| DENYS["DENY<br/>(not counted as a violation)"]
    st -->|yes| rt{"Rate limit<br/>exceeded?"}
    rt -->|yes| DENY
    rt -->|no| ap{"require_approval?"}
    ap -->|no| ALLOW["ALLOW"]
    ap -->|yes| who{"Approver<br/>configured?"}
    who -->|no| HOLD["HOLD"]
    who -->|yes, approves| ALLOW
    who -->|yes, rejects| REJ["DENY (always enforced)"]

    DENY --> viol["Count violation<br/>(enforce mode only)"]
    viol --> n{"lockout_after reached<br/>within window?"}
    n -->|yes| latchagent["Latch agent lockout<br/>→ latch.json"]

    LOCK & DENY & DENYS & HOLD & ALLOW & REJ --> log[("Audit record<br/>hash-chained")]

    classDef ok fill:#d8f3dc,stroke:#2d6a4f,color:#1b4332
    classDef bad fill:#ffe5e5,stroke:#c0392b,color:#7b241c
    classDef wait fill:#fff3cd,stroke:#b7950b,color:#7d6608
    class ALLOW ok
    class DENY,DENYS,LOCK,REJ bad
    class HOLD wait
```

After an approval the whole chain runs again: a latch, a limit or a machine
state that changed in the meantime beats the yes.

In **observe** mode, DENY and HOLD are logged but not enforced.
LOCKOUT (lockouts and the E-stop) and an operator's rejection are always
enforced.

## 3. MCP gateway: one session

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client
    participant G as interlock mcp-proxy
    participant I as Interlock
    participant S as MCP server
    participant L as latch.json

    C->>G: tools/list
    G->>S: tools/list (re-serialised)
    S-->>G: [move_arm, read_sensor, format_controller_disk]
    G-->>C: [move_arm, read_sensor] (unlisted tools hidden)

    C->>G: tools/call move_arm {speed: 0.1}
    G->>I: check()
    I->>L: stat (changed?)
    I-->>G: ALLOW
    G->>S: tools/call (re-serialised)
    S-->>G: result
    G-->>C: result

    C->>G: tools/call move_arm {speed: 3.0}
    G->>I: check()
    I-->>G: DENY param:speed
    Note over G,S: never forwarded
    G-->>C: result {isError: true, "Blocked ... speed=3.0 above max 0.25"}

    Note over L: operator runs `interlock estop`<br/>(or another gateway latches it)
    C->>G: tools/call move_arm {speed: 0.1}
    G->>I: check()
    I->>L: stat → changed → reload latches
    I-->>G: LOCKOUT estop
    G-->>C: result {isError: true, "E-stop latched ..."}
```

## 4. Streamable HTTP gateway: one POST (spec 2026-07-28)

Each request is self-contained. Headers mirror body fields so routers can
act without parsing JSON. The gateway parses the body, so it must prove the
two agree before the policy check means anything.

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP client
    participant G as interlock mcp-http
    participant I as Interlock
    participant S as MCP server (sidecar)

    C->>G: POST /mcp  Mcp-Method: tools/call · Mcp-Name: read_sensor<br/>body: tools/call read_sensor
    G->>G: Origin allow-listed? body ≤ limit? one object?
    G->>G: MCP-Protocol-Version = _meta? Mcp-Method = method?<br/>Mcp-Name = params.name? Mcp-Param-* = arguments?
    alt any header disagrees with the body
        G-->>C: 400 · -32020 HeaderMismatch (audited, never forwarded)
    else headers match
        G->>I: check()
        alt blocked
            I-->>G: DENY / LOCKOUT
            G-->>C: 200 result {isError: true, reason}
        else allowed
            G->>S: POST, body + routing headers regenerated by the gateway
            S-->>G: JSON or SSE stream
            G->>I: check_result(structuredContent) / fault(isError)
            Note over G,I: a trip latches the E-stop
            G-->>C: same shape, each message re-serialised
        end
    end
```

## File map

| Path | Role |
|---|---|
| `src/agent_interlock/engine.py` | `Interlock`: check pipeline, violation counting, lockout, E-stop, reload |
| `src/agent_interlock/policy.py` | TOML → compiled, validated `Policy` (fails at load, never at call time) |
| `src/agent_interlock/decision.py` | `ToolCall`, `Decision`, `Verdict` value types |
| `src/agent_interlock/signals.py` | `Signal`, `Quantity`, `Require`: what a reading proves, contradictions between signals |
| `src/agent_interlock/faults.py`, `_fault_signals.py` | `interlock faults`: breaks arguments, signals, latches, trips and pose on the real engine |
| `src/agent_interlock/permit.py` | `PermitStore`: approvals for one exact call and one attempt |
| `src/agent_interlock/adapters/opcua.py` | Reads the signals from an OPC UA server in a background thread |
| `src/agent_interlock/audit.py` | Hash-chained JSONL audit log, `verify()` |
| `src/agent_interlock/state.py` | `LatchStore`: persistent, cross-process lockouts and E-stop; `open_store()` picks file or `firestore://` |
| `src/agent_interlock/retention.py` | Audit export: verified read-only segments + manifest, Object Lock upload |
| `src/agent_interlock/state_firestore.py` | `FirestoreLatchStore`: latches shared across hosts, background poll, fail safe when unreachable |
| `src/agent_interlock/mcp_gateway.py` | MCP protocol logic + stdio proxy: gates `tools/call`, filters `tools/list`, trips on results |
| `src/agent_interlock/mcp_http.py` | Streamable HTTP reverse proxy: header/body validation, JSON + SSE relay |
| `src/agent_interlock/adapters/ros2.py` | ROS 2 decision logic without rclpy: `[ros2]` config, velocity gate (dead man, stop burst, episodes), action gate |
| `src/agent_interlock/adapters/ros2_node.py` | rclpy node: velocity topics, action proxy with feedback relay, cancel on latch and shutdown |
| `src/agent_interlock/idtoken.py` | Google-signed ID token from the metadata server, cached, sent as `X-Serverless-Authorization` |
| `src/agent_interlock/adapters/adk.py` | Google ADK plugin and callback |
| `src/agent_interlock/guard.py` | `@guarded` decorator for any Python callable |
| `src/agent_interlock/cli.py` | `interlock` command |
| `policies/robot_cell.toml` | Example policy for a robot cell |
| `examples/` | Scripted demo, ADK agent, MCP robot server (stdio or HTTP) |
| `examples/hydraulics/` | Simulated hydraulic station (OPC UA), MCP server, demo, Docker setup with separate networks |
| `deploy/cloudrun/service.yaml`, `Dockerfile` | Cloud Run: gateway as ingress, MCP server as sidecar |
| `tests/` | Includes real ADK (scripted-model end-to-end), MCP SDK interop (stdio + HTTP), a real OPC UA server and random policies against the fault analysis |
