"""Command line: validate policies, dry-run calls, run the MCP gateway, operate latches."""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from typing import Any

from . import audit
from .decision import ToolCall
from .engine import Interlock
from .policy import Policy, PolicyError
from .state import open_store


def _audit_log(target: str) -> audit.AuditLog:
    """``-`` = stdout. Operator ids are pseudonymised if INTERLOCK_OPERATOR_KEY_FILE is set."""
    key = audit.operator_key_from_env()
    if target == "-":
        return audit.AuditLog(stream=sys.stdout, operator_key=key)
    return audit.AuditLog(target, operator_key=key)


def _checked(path: str) -> Policy:
    """The policy, with its [opcua] wiring checked if it has one."""
    from .adapters.opcua import load_config

    policy = Policy.from_file(path)
    load_config(path, policy)
    return policy


def _validate(a: argparse.Namespace) -> int:
    try:
        p = _checked(a.policy)
    except (PolicyError, OSError, ValueError) as e:
        print(f"INVALID: {e}", file=sys.stderr)
        return 1
    print(f"OK: mode={p.mode}, {len(p.tools)} tools")
    for t in p.tools.values():
        flags = [t.tool_class]
        if t.require_approval:
            flags.append("approval")
        if t.rate:
            flags.append(f"rate {t.rate.max_calls}/{t.rate.per_s:g}s")
        if t.keepout:
            flags.append(f"{len(t.keepout)} keep-out")
        flags += [f"needs {r} ({r.signals} signal{'s' * (r.signals > 1)})" for r in t.require]
        if t.path:
            flags.append(f"path check ({t.path.motion}, +{t.path.margin:g} m)")
        print(f"  {t.name:24} {', '.join(flags)}")
    return 0


def _faults(a: argparse.Namespace) -> int:
    from . import faults

    try:
        report = faults.analyse(_checked(a.policy))
    except (PolicyError, OSError, ValueError) as e:
        print(f"INVALID: {e}", file=sys.stderr)
        return 1
    if a.markdown:
        with open(a.markdown, "w", encoding="utf-8") as f:
            f.write(faults.to_markdown(report))
    if a.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(faults.to_text(report, a.verbose))
    return 0 if report.ok else 1


def _permit(a: argparse.Namespace) -> int:
    from .permit import PermitStore

    store = PermitStore(a.permits)
    try:
        if a.action == "list":
            for id_, p in store.waiting().items():
                state = {None: "waiting", True: "approved", False: "rejected"}[p["approved"]]
                print(f"{id_}  {state}  {p['agent']}  {p['tool']} {json.dumps(p['args'])}")
                for name, r in (p.get("signals") or {}).items():
                    print(f"    {name} = {r['value']} ({r['age_s']} s old at the request)")
            return 0
        if not a.id or not a.operator:
            print(f"permit {a.action}: give the request id and --operator", file=sys.stderr)
            return 2
        p = store.answer(a.id, a.action == "approve", a.operator)
    except (KeyError, OSError) as e:
        print(f"permit {a.action}: FAILED: {e.args[0]}", file=sys.stderr)
        return 1
    print(f"{a.id}: {a.action} done ({p['tool']} for {p['agent']}, one attempt, {p['ttl_s']:g} s)")
    return 0


def _load(a: argparse.Namespace) -> tuple[Policy, Any]:
    """Policy and signal source of a gateway. Exits with a message if they do not work."""
    from .adapters.opcua import OpcUaSignals, load_config

    try:
        policy = Policy.from_file(a.policy)
        if a.self_test:
            from .faults import require_pass

            n = len(require_pass(policy).cases)
            print(f"interlock: self-test passed ({n} faults and wrong calls)", file=sys.stderr)
        cfg = load_config(a.policy, policy)
        if cfg is None and any(t.require for t in policy.tools.values()):
            raise PolicyError("tools have a require condition but there is no [opcua] table")
    except (PolicyError, OSError, ValueError) as e:
        raise SystemExit(f"interlock: {a.policy}: {e}") from None
    if cfg is None:
        return policy, None
    try:
        import asyncua  # noqa: F401
    except ImportError:
        raise SystemExit(
            "[opcua] needs asyncua: pip install 'mcm-agent-interlock[opcua]'"
        ) from None
    return policy, OpcUaSignals(cfg, policy).start()


def _permits(a: argparse.Namespace) -> Any:
    from .permit import PermitStore

    return PermitStore(a.permits, a.permit_ttl) if a.permits else None


def _check(a: argparse.Namespace) -> int:
    il = Interlock.from_file(a.policy)
    d = il.check(ToolCall(a.agent, a.tool, json.loads(a.args)))
    print(
        json.dumps(
            {
                "verdict": d.verdict.value,
                "rule": d.rule,
                "reason": d.reason,
                "enforced": d.enforced,
                "latency_us": round(d.latency_us, 2),
            }
        )
    )
    return 0 if d.allowed else 2


def _verify(a: argparse.Namespace) -> int:
    records = audit.load(a.log)
    # Logs from before 1.0 have no format field; they use the same layout.
    formats = {r["format"] for r in records if r.get("kind") == "start" and "format" in r}
    unknown = formats - {audit.FORMAT}
    if unknown:
        print(f"unknown audit format {sorted(unknown)}; this tool reads {audit.FORMAT}")
        return 1
    ok, bad = audit.verify(records)
    print(f"chain OK ({len(records)} records)" if ok else f"chain BROKEN at record {bad}")
    return 0 if ok else 1


def _bench(a: argparse.Namespace) -> int:
    il = Interlock(Policy.from_file(a.policy), audit=audit.NullAudit())
    call = ToolCall(a.agent, a.tool, json.loads(a.args))
    samples = []
    for _ in range(a.n):
        t0 = time.perf_counter_ns()
        il.check(call)  # full check incl. locking; audit I/O excluded via NullAudit
        samples.append((time.perf_counter_ns() - t0) / 1000)
    samples.sort()
    print(
        f"n={a.n}  p50={statistics.median(samples):.2f}us  "
        f"p99={samples[int(len(samples) * 0.99) - 1]:.2f}us  max={samples[-1]:.2f}us"
    )
    return 0


def _mcp_proxy(a: argparse.Namespace) -> int:
    from .mcp_gateway import McpGateway, run_stdio

    if not a.command:
        print("interlock mcp-proxy: give the server command after --", file=sys.stderr)
        return 2
    policy, signals = _load(a)
    il = Interlock(policy, audit=_audit_log(a.audit), state_path=a.state, signals=signals)
    gw = McpGateway(il, agent=a.agent, hide_unlisted=not a.show_all, permits=_permits(a))
    return run_stdio(gw, a.command, policy_path=a.policy, self_test=a.self_test)


def _mcp_http(a: argparse.Namespace) -> int:
    import os

    from .mcp_gateway import McpGateway
    from .mcp_http import HttpGateway, serve_http

    listen = a.listen or (f"0.0.0.0:{os.environ['PORT']}" if "PORT" in os.environ else None)
    host, _, port = (listen or "127.0.0.1:8080").rpartition(":")
    auth = None
    if a.upstream_id_token or a.upstream_audience:
        from .idtoken import IdTokenSource, audience_for

        if not a.upstream.startswith("https://"):
            raise SystemExit("--upstream-id-token needs an https:// upstream (bearer token)")
        auth = IdTokenSource(a.upstream_audience or audience_for(a.upstream)).headers
    log = _audit_log(a.audit)
    policy, signals = _load(a)
    il = Interlock(policy, audit=log, state_path=a.state, signals=signals)
    gw = HttpGateway(
        McpGateway(il, agent=a.agent, hide_unlisted=not a.show_all, permits=_permits(a)),
        upstream=a.upstream,
        path=a.path,
        allowed_origins=a.allow_origin,
        max_body=a.max_body,
        timeout=a.timeout,
        upstream_auth=auth,
    )
    serve_http(gw, host.strip("[]") or "127.0.0.1", int(port), a.policy, a.self_test)
    return 0


def _ros2(a: argparse.Namespace) -> int:
    from .adapters.ros2 import load_config

    try:
        policy = Policy.from_file(a.policy)
        cfg = load_config(a.policy, policy)  # validate before anything touches ROS
    except (PolicyError, OSError, ValueError) as e:
        print(f"INVALID: {e}", file=sys.stderr)
        return 1
    if a.check_only:
        print(
            f"ok: agent {cfg.agent!r}, {len(cfg.velocity)} velocity route(s), "
            f"{len(cfg.actions)} action route(s), policy sha256 {policy.digest[:12]}"
        )
        return 0
    try:
        import rclpy  # noqa: F401
    except ImportError:
        print("rclpy not found: source a ROS 2 environment (Jazzy or newer)", file=sys.stderr)
        return 1
    from .adapters.ros2_node import run

    policy, signals = _load(a)
    il = Interlock(policy, audit=_audit_log(a.audit), state_path=a.state, signals=signals)
    ros_args = a.ros_args[1:] if a.ros_args[:1] == ["--"] else a.ros_args
    run(il, cfg, ros_args)
    return 0


def _latch_op(a: argparse.Namespace) -> int:
    store = open_store(a.state)
    log = _audit_log(a.audit) if a.audit else None
    try:
        if a.cmd == "status":
            locked, estop = store.load()
            print(json.dumps({"estop": estop, "locked_out": locked}, indent=2))
            return 0
        # commit(), not update(): this process exits next, so a write must land or fail loudly.
        if a.cmd == "estop":
            store.commit(lambda locked, _: (locked, f"{a.reason or 'stop'} (from {a.source})"))
            if log:
                log.event("estop", source=a.source, reason=a.reason)
        elif a.cmd == "reset":
            store.commit(lambda locked, _: (locked, None))
            if log:
                log.event("estop_reset", operator=a.operator)
        elif a.cmd == "release":
            store.commit(lambda locked, e: ({k: v for k, v in locked.items() if k != a.agent}, e))
            if log:
                log.event("release", agent=a.agent, operator=a.operator)
    except Exception as e:  # noqa: BLE001 - report any backend failure as a failed operation
        print(f"{a.cmd}: FAILED: {e}", file=sys.stderr)
        return 1
    finally:
        store.close()
    print(f"{a.cmd}: done")
    return 0


def _audit_export(a: argparse.Namespace) -> int:
    from . import retention

    years = a.retain_years or retention.PROFILES[a.profile]
    since = audit.GENESIS
    if a.since_manifest:
        since = json.loads(open(a.since_manifest).read())["chain_tail"]
    try:
        seg, man, m = retention.export(a.log, a.out, years, since=since)
        print(f"exported {m['records']} records -> {seg}")
        print(f"manifest {man} (retain until {m['retain_until']})")
        if a.s3:
            from datetime import datetime

            import boto3  # optional: pip install boto3

            bucket, prefix = retention.parse_s3_url(a.s3)
            client = boto3.client("s3", endpoint_url=a.s3_endpoint)
            until = datetime.fromisoformat(m["retain_until"])
            for key in retention.upload_locked(client, bucket, prefix, [seg, man], until):
                print(f"uploaded s3://{bucket}/{key} (Object Lock COMPLIANCE)")
    except (retention.ExportError, OSError, ValueError, KeyError) as e:
        print(f"audit-export: FAILED: {e}", file=sys.stderr)
        return 1
    return 0


def _verify_export(a: argparse.Namespace) -> int:
    from . import retention

    try:
        m = retention.verify_export(a.manifest)
    except (retention.ExportError, OSError, ValueError, KeyError) as e:
        print(f"export BROKEN: {e}", file=sys.stderr)
        return 1
    print(f"export OK: {m['records']} records, {m['first_ts']} .. {m['last_ts']}")
    return 0


def _operator_id(a: argparse.Namespace) -> int:
    key = audit.operator_key_from_env()
    if key is None:
        print(f"set {audit.OPERATOR_KEY_ENV} to the key file", file=sys.stderr)
        return 2
    print(audit.AuditLog(operator_key=key).operator_id(a.name))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="interlock", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("validate", help="load and summarise a policy")
    v.add_argument("policy")
    v.set_defaults(fn=_validate)

    f = sub.add_parser("faults", help="break sensors and arguments: does a call still run?")
    f.add_argument("policy")
    f.add_argument("-v", "--verbose", action="store_true", help="list every refused case")
    f.add_argument("--json", action="store_true", help="full report as JSON")
    f.add_argument("--markdown", metavar="FILE", help="also write the full report as Markdown")
    f.set_defaults(fn=_faults)

    pm = sub.add_parser("permit", help="answer calls that wait for approval at a gateway")
    pm.add_argument("action", choices=["list", "approve", "reject"])
    pm.add_argument("id", nargs="?")
    pm.add_argument("--permits", required=True, help="the gateway's permit file")
    pm.add_argument("--operator")
    pm.set_defaults(fn=_permit)

    for name, fn, helptext in (
        ("check", _check, "dry-run one tool call"),
        ("bench", _bench, "measure decision latency"),
    ):
        c = sub.add_parser(name, help=helptext)
        c.add_argument("policy")
        c.add_argument("--agent", default="cli")
        c.add_argument("--tool", required=True)
        c.add_argument("--args", default="{}", help="JSON object")
        if name == "bench":
            c.add_argument("-n", type=int, default=100_000)
        c.set_defaults(fn=fn)

    r = sub.add_parser("verify-audit", help="verify an audit log hash chain")
    r.add_argument("log")
    r.set_defaults(fn=_verify)

    x = sub.add_parser("audit-export", help="export a verified, write-once audit segment")
    x.add_argument("log")
    x.add_argument("--out", required=True, help="archive directory")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--profile", choices=["1y", "5y"], help="retention profile (see COMPLIANCE.md)")
    g.add_argument("--retain-years", type=int, help="retention in years")
    x.add_argument("--since-manifest", help="export only what came after this earlier export")
    x.add_argument("--s3", help="also upload with Object Lock: s3://bucket/prefix (needs boto3)")
    x.add_argument("--s3-endpoint", help="S3-compatible endpoint URL (on-prem object store)")
    x.set_defaults(fn=_audit_export)

    ve = sub.add_parser("verify-export", help="check an exported segment against its manifest")
    ve.add_argument("manifest")
    ve.set_defaults(fn=_verify_export)

    oi = sub.add_parser(
        "operator-id", help=f"pseudonym for a name (key file from ${audit.OPERATOR_KEY_ENV})"
    )
    oi.add_argument("name")
    oi.set_defaults(fn=_operator_id)

    m = sub.add_parser("mcp-proxy", help="gate a stdio MCP server: ... -- <server command>")
    m.add_argument("--policy", required=True)
    m.add_argument("--agent", default="mcp-client", help="agent identity used in the policy")
    m.add_argument("--audit", default="interlock-audit.jsonl")
    m.add_argument(
        "--state", default=None, help="shared latches: file path or firestore://coll/doc"
    )
    m.add_argument("--show-all", action="store_true", help="don't hide tools missing from policy")
    m.add_argument("command", nargs=argparse.REMAINDER)
    m.set_defaults(fn=_mcp_proxy)

    h = sub.add_parser("mcp-http", help="gate a Streamable HTTP MCP server (reverse proxy)")
    h.add_argument("--policy", required=True)
    h.add_argument(
        "--upstream", required=True, help="MCP endpoint URL, e.g. http://127.0.0.1:8081/mcp"
    )
    h.add_argument("--agent", default="mcp-client", help="agent identity used in the policy")
    h.add_argument(
        "--listen", default=None, help="host:port (default 127.0.0.1:8080, or 0.0.0.0:$PORT)"
    )
    h.add_argument("--path", default="/mcp", help="endpoint path served by the gateway")
    h.add_argument(
        "--allow-origin", action="append", default=[], help="allowed Origin (repeatable)"
    )
    h.add_argument("--max-body", type=int, default=1 << 20, help="max request body in bytes")
    h.add_argument("--timeout", type=float, default=300.0, help="upstream socket timeout (s)")
    h.add_argument(
        "--upstream-id-token",
        action="store_true",
        help="send a Google-signed ID token (metadata server) in X-Serverless-Authorization; "
        "for an upstream on Cloud Run that requires authentication",
    )
    h.add_argument(
        "--upstream-audience",
        default=None,
        help="ID token audience (implies --upstream-id-token; default: upstream origin URL)",
    )
    h.add_argument("--audit", default="interlock-audit.jsonl", help="audit file, or - for stdout")
    h.add_argument(
        "--state", default=None, help="shared latches: file path or firestore://coll/doc"
    )
    h.add_argument("--show-all", action="store_true", help="don't hide tools missing from policy")
    h.set_defaults(fn=_mcp_http)

    r = sub.add_parser("ros2", help="gate ROS 2 velocity topics and action goals ([ros2] table)")
    r.add_argument("--policy", required=True, help="policy file with [tools] and [ros2]")
    r.add_argument("--audit", default="interlock-audit.jsonl", help="audit file, or - for stdout")
    r.add_argument(
        "--state", default=None, help="shared latches: file path or firestore://coll/doc"
    )
    r.add_argument("--check-only", action="store_true", help="validate the config, don't start")
    r.add_argument("ros_args", nargs=argparse.REMAINDER, help="-- --ros-args ... for rclpy")
    r.set_defaults(fn=_ros2)

    for name, helptext in (
        ("status", "show latched E-stop and lockouts"),
        ("estop", "latch the E-stop for every interlock sharing the state file"),
        ("reset", "reset the E-stop"),
        ("release", "release a locked-out agent"),
    ):
        o = sub.add_parser(name, help=helptext)
        o.add_argument("--state", required=True, help="latch file or firestore://coll/doc")
        o.add_argument("--audit", default=None)
        if name == "estop":
            o.add_argument("--source", default="cli")
            o.add_argument("--reason", default="")
        if name in ("reset", "release"):
            o.add_argument("--operator", required=True)
        if name == "release":
            o.add_argument("--agent", required=True)
        o.set_defaults(fn=_latch_op)

    for p in (m, h):
        p.add_argument("--permits", help="file for approval requests (see `interlock permit`)")
        p.add_argument("--permit-ttl", type=float, default=300.0, help="seconds an answer holds")
    for p in (m, h, r):
        p.add_argument(
            "--self-test",
            action="store_true",
            help="run `interlock faults` first and refuse a policy that fails it",
        )

    a = ap.parse_args(argv)
    if a.cmd == "mcp-proxy" and a.command[:1] == ["--"]:
        a.command = a.command[1:]
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
