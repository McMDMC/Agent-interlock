# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub:
**Security → Report a vulnerability** on this repository
(<https://github.com/McMDMC/Agent-interlock/security/advisories/new>).
Do not open a public issue for them.

Useful in a report: affected version, policy snippet or call that shows
the problem, what you expected the interlock to do and what it did.

## What counts

Anything that lets a call through that the policy should refuse, or lets a
latch (lockout, E-stop) clear without a named operator, is a
vulnerability. Examples:

* a value or encoding that passes a `min`/`max`, `enum`, `pattern` or
  keep-out check it should fail (fail-open);
* a way to reach the upstream tool, MCP server or ROS output around the
  gateway because of the gateway's own behaviour;
* audit records that can be changed without breaking `verify-audit`;
* operator names leaking into the log while pseudonymisation is on.

Misconfiguration in a deployment (an agent with a second network path to
the controller, a missing SROS2 permission, an `allUsers` invoker on Cloud
Run) is not a vulnerability in this project, but tell us if the
documentation made it easy to get wrong.

## Supported versions

| Version | Security fixes |
|---|---|
| 1.x | yes |
| 0.x | no; update to 1.x (see [docs/stability.md](docs/stability.md)) |

## Releases

Release artifacts on GitHub come with `SHA256SUMS` and a signed build
provenance attestation. Verify a downloaded file with:

```bash
gh attestation verify mcm_agent_interlock-1.1.0-py3-none-any.whl --repo McMDMC/Agent-interlock
```

agent-interlock is not a safety component. A vulnerability here does not
change the protection the machine's safety-related control system gives;
it can change which commands reach it.
