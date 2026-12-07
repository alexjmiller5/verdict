# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx"]
# ///
"""Repair or provision the Verdict fields through project bootstrap."""

import json
import os
import subprocess
import sys

import httpx

OPERATOR = "op://4eeyrkqibibn7k4j6rz2fbzvxm/mxxpo6neiz3grdyrjj7rv7nume/credential"
PILOT = "verdict-pilot"
TOKEN_NAME = "Verdict CI Cloudflare Token"
PILOT_CLI = "Verdict Pilot CLI"
PRODUCTION_CI = "Verdict CI Cloudflare Production Token"
HOSTED_WORKERS = ("verdict", "verdict-rehearsal")
BOOTSTRAP_TOKENS = {
    "production-operator": ("Verdict Migration Operator", "VERDICT_PRODUCTION_OPERATOR", "8760h"),
    "rehearsal-operator": ("Verdict Rehearsal Operator", "VERDICT_REHEARSAL_OPERATOR", "168h"),
    "rehearsal-cli": ("Verdict Rehearsal CLI", "VERDICT_REHEARSAL_CLI", "168h"),
}
CLIENT_TOKENS = {"mini": "Verdict Mini CLI", "laptop": "Verdict Laptop CLI"}
CLI_FIELDS = {
    "VERDICT_PILOT_CLI_TOKEN_ID": "id",
    "VERDICT_PILOT_CLI_CLIENT_ID": "client_id",
    "VERDICT_PILOT_CLI_CLIENT_SECRET": "client_secret",
}
API = "https://api.cloudflare.com/client/v4"


def operator_client():
    token = (
        os.environ.get("VERDICT_PROVISION_TOKEN")
        or subprocess.run(
            ["op", "read", OPERATOR], check=True, capture_output=True, text=True
        ).stdout.strip()
    )
    return httpx.Client(base_url=API, headers={"Authorization": f"Bearer {token}"}, timeout=20)


def response_result(response):
    body = response.json()
    if not response.is_success or not body.get("success"):
        codes = [entry.get("code") for entry in body.get("errors", [])]
        raise SystemExit(f"Cloudflare returned HTTP {response.status_code}, error codes {codes}")
    return body["result"]


def account_id(api):
    if account := os.environ.get("CLOUDFLARE_ACCOUNT_ID"):
        return account
    accounts = response_result(api.get("/accounts"))
    if len(accounts) != 1:
        raise SystemExit("Set CLOUDFLARE_ACCOUNT_ID to select the pilot account")
    return accounts[0]["id"]


def editor_policy(account, worker, editor_group):
    return {
        "effect": "allow",
        "permission_groups": [{"id": editor_group}],
        "resources": {
            f"com.cloudflare.api.account.{account}": {
                f"com.cloudflare.edge.worker.script.{worker}": "*"
            }
        },
    }


def deploy_token(api, account, *, production=False):
    if not production and (value := os.environ.get("VERDICT_SCOPED_EDITOR_TOKEN")):
        return value
    names = HOSTED_WORKERS if production else (PILOT,)
    token_name = PRODUCTION_CI if production else TOKEN_NAME
    prefix = f"/accounts/{account}"
    workers = response_result(api.get(f"{prefix}/workers/workers"))
    selected = [entry for entry in workers if entry["name"] in names]
    if sorted(entry["name"] for entry in selected) != sorted(names):
        raise SystemExit("Expected one existing Worker per Verdict target")
    groups = response_result(api.get(f"{prefix}/tokens/permission_groups"))
    editor = [group for group in groups if group["name"] == "Workers Editor"]
    if len(editor) != 1:
        raise SystemExit("Could not identify Cloudflare's Workers Editor permission")
    active = response_result(api.get(f"{prefix}/tokens"))
    if any(token["name"] == token_name and token["status"] == "active" for token in active):
        raise SystemExit(
            "A live token already exists with this name; recover it before minting another"
        )
    policy = editor_policy(account, selected[0]["id"], editor[0]["id"])
    scope = policy["resources"][f"com.cloudflare.api.account.{account}"]
    for worker in selected[1:]:
        scope[f"com.cloudflare.edge.worker.script.{worker['id']}"] = "*"
    minted = response_result(
        api.post(f"{prefix}/tokens", json={"name": token_name, "policies": [policy]})
    )
    with httpx.Client(
        base_url=API,
        headers={"Authorization": "Bearer " + minted["value"]},
        timeout=20,
    ) as scoped:
        for worker_name in names:
            response_result(scoped.get(f"{prefix}/workers/scripts/{worker_name}/settings"))
        other = (
            PILOT
            if production
            else next((entry["name"] for entry in workers if entry["name"] != PILOT), None)
        )
        if other:
            denied = scoped.get(f"{prefix}/workers/scripts/{other}/settings")
            if denied.status_code not in (403, 404):
                raise SystemExit("The provisioned editor token can access an unrelated Worker")
    return minted["value"]


def service_token(api, account, name, duration):
    path = f"/accounts/{account}/access/service_tokens"
    existing = response_result(api.get(path, params={"per_page": 100}))
    if any(token["name"] == name for token in existing):
        raise SystemExit(
            "The dedicated CLI token already exists; recover its secret before minting another"
        )
    return response_result(api.post(path, json={"name": name, "duration": duration}))


def token_fields(prefix):
    return {f"{prefix}_CLIENT_ID": "client_id", f"{prefix}_CLIENT_SECRET": "client_secret"}


def enroll_client(api, account, role, recipient):
    label = CLIENT_TOKENS[role]
    env = os.environ.copy()
    provisioning_vars = {
        "VERDICT_PROVISION_TOKEN",
        "VERDICT_OPERATOR_HEADERS",
        "VERDICT_PROXY_HEADERS",
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_API_KEY",
        "OP_SERVICE_ACCOUNT_TOKEN",
        "OP_CONNECT_TOKEN",
        "OP_SESSION",
    }
    for name in tuple(env):
        if (
            name in provisioning_vars
            or name.startswith("OP_SESSION_")
            or name.startswith("VERDICT_")
            and name.endswith("_CLIENT_SECRET")
        ):
            del env[name]
    try:
        sink = subprocess.Popen(
            recipient,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
    except OSError:
        raise SystemExit("Could not start the credential recipient; no token was minted") from None
    try:
        if sink.poll() is not None:
            raise SystemExit("Credential recipient exited before minting")
        minted = service_token(api, account, label, "8760h")
        payload = json.dumps(
            {
                "CF-Access-Client-Id": minted["client_id"],
                "CF-Access-Client-Secret": minted["client_secret"],
            }
        ).encode()
        try:
            with sink.stdin as stream:
                stream.write(payload)
            delivered = sink.wait(timeout=120) == 0
        except (OSError, subprocess.TimeoutExpired):
            delivered = False
        return {"label": label, "token_id": minted["id"], "delivered": delivered}
    finally:
        if sink.poll() is None:
            sink.kill()
        sink.wait()
        if not sink.stdin.closed:
            sink.stdin.close()


def main():
    hosted_batches = {
        batch: token_fields(prefix) for batch, (_, prefix, _) in BOOTSTRAP_TOKENS.items()
    }
    if sys.argv[1:] == ["--list"]:
        names = [field for fields in hosted_batches.values() for field in fields]
        print(
            *(
                "account-id",
                "api-token",
                "production-api-token",
                "VERDICT_PILOT_REVIEWER",
                *CLI_FIELDS,
                *names,
            ),
            sep="\n",
        )
        return
    if sys.argv[1:] == ["--batches"]:
        print(
            json.dumps(
                {"pilot-cli": list(CLI_FIELDS)}
                | {batch: list(fields) for batch, fields in hosted_batches.items()}
            )
        )
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--batch":
        batch = sys.argv[2]
        if batch == "pilot-cli":
            name, duration, fields = PILOT_CLI, "168h", CLI_FIELDS
        elif batch in BOOTSTRAP_TOKENS:
            name, _, duration = BOOTSTRAP_TOKENS[batch]
            fields = hosted_batches[batch]
        else:
            raise SystemExit("Unknown bootstrap batch")
        with operator_client() as api:
            minted = service_token(api, account_id(api), name, duration)
            print(json.dumps({field: minted[key] for field, key in fields.items()}))
        return
    if sys.argv[1:2] == ["--client"]:
        if len(sys.argv) < 5 or sys.argv[2] not in CLIENT_TOKENS or sys.argv[3] != "--":
            raise SystemExit(
                "Usage: provision.py --client mini|laptop -- <verified recipient> [args]"
            )
        with operator_client() as api:
            report = enroll_client(api, account_id(api), sys.argv[2], sys.argv[4:])
        print(json.dumps(report))
        if not report["delivered"]:
            raise SystemExit(
                "Recipient did not confirm storage; inspect the recorded token ID before retrying"
            )
        return
    if len(sys.argv) != 3 or sys.argv[1] != "--field":
        raise SystemExit("Usage: provision.py --list | --field NAME")
    field = sys.argv[2]
    if field == "VERDICT_PILOT_REVIEWER":
        email = os.environ.get("VERDICT_PILOT_REVIEWER")
        if not email:
            raise SystemExit(
                "Resolve the authenticated Cloudflare reviewer's email before bootstrap"
            )
        print(email)
        return
    with operator_client() as api:
        account = account_id(api)
        if field == "api-token":
            print(deploy_token(api, account))
        elif field == "production-api-token":
            print(deploy_token(api, account, production=True))
        elif field == "account-id":
            print(account)
        else:
            raise SystemExit("Unknown bootstrap field")


if __name__ == "__main__":
    main()
