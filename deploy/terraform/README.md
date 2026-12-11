# Deploy to Google Cloud (Terraform)

One `terraform apply` sets up the MCP gateway on Cloud Run with everything
around it:

| Part | What it does |
|---|---|
| `run.tf` | Cloud Run service: gateway as ingress container, demo MCP robot server as a sidecar on `127.0.0.1:8081`. Private (IAM invokers only), 0 to 1 instance. Runtime service account with Firestore and one secret, nothing else. |
| `main.tf` | APIs, Artifact Registry (keeps the last two images), Firestore for the shared latches, the policy in Secret Manager. |
| `github.tf` | Keyless deploys: Workload Identity Federation for this repository's `main` branch only, and a deployer account that can push images, roll out revisions and run them as the gateway account. |
| `monitoring.tf` | Log-based metrics from the audit chain (E-stop, lockout, blocked calls, tool faults), e-mail alerts for E-stop, lockout and fault, a dashboard. |
| `budget.tf` | Budget with alerts at 50, 90 and 100 %, and a kill switch that unlinks billing from the project when the budget is exceeded. |

`.github/workflows/deploy.yml` builds the image and rolls it out. It only
runs when you start it by hand.

## What it costs

The setup is sized for the always-free tier: no instance runs while nobody
calls, at most one runs when someone does, one Firestore database, small
images. Check the current limits at <https://cloud.google.com/free> before
you apply. Two things to know:

* Google Cloud has no hard spending cap. A budget only sends notifications,
  and they arrive with a delay. Anything above the free tier is charged to
  the billing account.
* The kill switch is the stop for that case. With `kill_switch = "live"` it
  unlinks billing from the whole project, which shuts down every service in
  it, the free ones included. Re-linking is manual. That's why it belongs in
  a project of its own. Start with `simulate`, check the function's log
  once, then switch to `live`.

The gateway keeps CPU allocated between requests (`cpu_idle = false`),
because the latch poller has to keep running; an idle instance stays up
for a while after the last request. For a demo: apply, record, destroy on
the same day.

## Steps

Cloud Shell has `terraform` and `gcloud` installed and costs nothing.

1. Create a new project and link your billing account to it.
2. In Cloud Shell:
   ```bash
   git clone https://github.com/McMDMC/Agent-interlock && cd Agent-interlock/deploy/terraform
   cp terraform.tfvars.example terraform.tfvars   # fill in project, billing account, e-mail
   terraform init
   terraform apply                                # everything except the Cloud Run service
   terraform output github_variables
   ```
3. On GitHub: **Settings → Secrets and variables → Actions → Variables**,
   add the four values from the output. None of them is a secret.
4. **Actions → deploy → Run workflow**. It prints the image reference.
5. Back in Cloud Shell:
   ```bash
   terraform apply -var image=REGION-docker.pkg.dev/PROJECT/agent-interlock/gateway:SHA
   URL=$(terraform output -raw service_url)
   curl -H "Authorization: Bearer $(gcloud auth print-identity-token)" "$URL/healthz"
   ```
6. Trip the E-stop from Cloud Shell, send a tool call, and watch the
   alert arrive:
   ```bash
   pip install "mcm-agent-interlock[gcp]"
   STATE="firestore://agent-interlock/robot-cell?project=PROJECT"
   interlock estop --state "$STATE" --source demo --reason "test from Cloud Shell"
   curl -s -X POST "$URL/mcp" \
     -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
     -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
     -H 'MCP-Protocol-Version: 2026-07-28' -H 'Mcp-Method: tools/call' -H 'Mcp-Name: move_arm' \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"move_arm","arguments":{"x":0.1,"y":0.1,"z":0.4,"speed":0.1}}}'
   # -> "Blocked by agent-interlock [lockout estop]: E-stop latched: test from Cloud Shell (from demo)"
   interlock reset --state "$STATE" --operator YOUR_NAME
   ```
   The blocked call is an audit record with `rule = "estop"`; the E-stop
   alert fires on it within a few minutes.
7. Take your screenshots (dashboard, alert mail, logs), then:
   ```bash
   terraform destroy
   ```
   Firestore databases are abandoned on destroy, not deleted (the provider
   default). Delete it in the console if you want the project empty, or
   delete the whole project.

## Checked in CI

`terraform fmt`, `terraform validate` and `tflint` run on every push
(`terraform` job in `.github/workflows/ci.yml`), and the `image` job checks
that the same image starts both the gateway and the sidecar server.
