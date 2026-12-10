"""Unlink billing from this project when its budget is exceeded.

Triggered by the budget's Pub/Sub notifications. Adapted from Google's
"Disable billing usage with notifications" sample (Apache-2.0), with the
mode taken from the MODE environment variable:

    simulate  log what would happen (default)
    live      unlink the billing account; every service in the project stops

A notification that can't be read is logged and ignored: it carries no
amount to compare, and the budget sends updates several times a day.
If the billing state can't be read, the function assumes billing is on
and unlinks.
"""

import base64
import json
import os
import urllib.request

import functions_framework
from cloudevents.http.event import CloudEvent
from google.api_core import exceptions
from google.cloud import billing_v1

billing = billing_v1.CloudBillingClient()


def log(severity: str, message: str, **fields: object) -> None:
    """One structured Cloud Logging entry per line on stdout."""
    print(json.dumps({"severity": severity, "message": message, **fields}))


def project_id() -> str:
    pid = os.getenv("GOOGLE_CLOUD_PROJECT")
    if pid:
        return pid
    req = urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/project/project-id",
        headers={"Metadata-Flavor": "Google"},
    )
    return urllib.request.urlopen(req, timeout=5).read().decode()


@functions_framework.cloud_event
def stop_billing(event: CloudEvent) -> None:
    mode = os.getenv("MODE", "simulate")
    try:
        data = json.loads(base64.b64decode(event.data["message"]["data"]).decode())
        cost, budget = float(data["costAmount"]), float(data["budgetAmount"])
    except (KeyError, ValueError, TypeError) as e:
        log("ERROR", f"unreadable budget notification: {e!r}")
        return

    log("INFO", "budget update", cost=cost, budget=budget)
    if cost <= budget:
        return

    name = f"projects/{project_id()}"
    if mode != "live":
        log("CRITICAL", f"budget exceeded: would unlink billing from {name} (simulate)")
        return
    try:
        if not billing.get_project_billing_info(name=name).billing_enabled:
            return
    except exceptions.GoogleAPIError:
        pass  # can't tell: assume it is enabled and unlink
    try:
        billing.update_project_billing_info(
            name=name, project_billing_info=billing_v1.ProjectBillingInfo(billing_account_name="")
        )
        log("CRITICAL", f"budget exceeded: billing unlinked from {name}")
    except exceptions.PermissionDenied as e:
        log("CRITICAL", f"budget exceeded, unlink refused: {e}")
        raise  # retried by the trigger; the alert e-mail still went out
