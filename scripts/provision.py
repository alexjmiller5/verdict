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


def deploy_token(api, account):
    if value := os.environ.get("VERDICT_SCOPED_EDITOR_TOKEN"):
        return value
    prefix = f"/accounts/{account}"
    workers = response_result(api.get(f"{prefix}/workers/workers"))
    worker = [entry for entry in workers if entry["name"] == PILOT]
    if len(worker) != 1:
        raise SystemExit("Expected a single existing Verdict pilot Worker")
    groups = response_result(api.get(f"{prefix}/tokens/permission_groups"))
    editor = [group for group in groups if group["name"] == "Workers Editor"]
    if len(editor) != 1:
        raise SystemExit("Could not identify Cloudflare's Workers Editor permission")
    active = response_result(api.get(f"{prefix}/tokens"))
    if any(token["name"] == TOKEN_NAME and token["status"] == "active" for token in active):
        raise SystemExit(
            "A live token already exists with this name; recover it before minting another"
        )
    policy = editor_policy(account, worker[0]["id"], editor[0]["id"])
    minted = response_result(
        api.post(f"{prefix}/tokens", json={"name": TOKEN_NAME, "policies": [policy]})
    )
    with httpx.Client(
        base_url=API,
        headers={"Authorization": "Bearer " + minted["value"]},
        timeout=20,
    ) as scoped:
        response_result(scoped.get(f"{prefix}/workers/scripts/{PILOT}/settings"))
        other = next((entry["name"] for entry in workers if entry["name"] != PILOT), None)
        if other:
            denied = scoped.get(f"{prefix}/workers/scripts/{other}/settings")
            if denied.status_code not in (403, 404):
                raise SystemExit("The provisioned editor token can access an unrelated Worker")
    return minted["value"]


def pilot_cli_token(api, account):
    path = f"/accounts/{account}/access/service_tokens"
    existing = response_result(api.get(path, params={"per_page": 100}))
    if any(token["name"] == PILOT_CLI for token in existing):
        raise SystemExit(
            "The dedicated CLI token already exists; recover its secret before minting another"
        )
    minted = response_result(api.post(path, json={"name": PILOT_CLI, "duration": "168h"}))
    return {field: minted[key] for field, key in CLI_FIELDS.items()}


def main():
    if sys.argv[1:] == ["--list"]:
        print(*("account-id", "api-token", "VERDICT_PILOT_REVIEWER", *CLI_FIELDS), sep="\n")
        return
    if sys.argv[1:] == ["--batches"]:
        print(json.dumps({"pilot-cli": list(CLI_FIELDS)}))
        return
    if sys.argv[1:] == ["--batch", "pilot-cli"]:
        with operator_client() as api:
            print(json.dumps(pilot_cli_token(api, account_id(api))))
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
        elif field == "account-id":
            print(account)
        else:
            raise SystemExit("Unknown bootstrap field")


if __name__ == "__main__":
    main()
