# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx"]
# ///
"""Inspect or provision the isolated Verdict Cloudflare pilot."""

import argparse
import json
import os
from pathlib import Path

import httpx

NAME = "verdict-pilot"
ROOT = Path(__file__).resolve().parents[1]


def result(response):
    body = response.json()
    if not response.is_success or not body.get("success"):
        codes = [error.get("code") for error in body.get("errors", [])]
        raise SystemExit(
            f"Cloudflare {response.request.method} {response.request.url.path} "
            f"returned HTTP {response.status_code}, error codes {codes}"
        )
    return body["result"]


def account_path(api):
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    if not account:
        accounts = result(api.get("/accounts"))
        if len(accounts) != 1:
            raise SystemExit("Set CLOUDFLARE_ACCOUNT_ID to select the pilot account")
        account = accounts[0]["id"]
    return f"/accounts/{account}"


def provision(api, account, apply):
    databases = f"{account}/d1/database"
    matching = result(api.get(databases, params={"name": NAME}))
    database = next((entry for entry in matching if entry["name"] == NAME), None)
    bucket = f"{account}/r2/buckets/{NAME}"
    disk = api.get(bucket)
    if disk.status_code != 404:
        result(disk)
    worker = f"{account}/workers/scripts/{NAME}"
    existing = api.get(f"{worker}/settings")
    if existing.status_code != 404:
        result(existing)
    print(f"D1 {NAME}: {'present' if database else 'missing'}")
    print(f"R2 {NAME}: {'present' if disk.is_success else 'missing'}")
    print(f"Worker {NAME}: {'present' if existing.is_success else 'missing'}")
    if not apply:
        return

    if existing.is_success:
        surface = result(api.get(f"{worker}/subdomain"))
        if surface["enabled"] or surface.get("previews_enabled"):
            raise SystemExit(
                "The pilot already has an enabled URL; leave it to the deployment workflow."
            )
    if not database:
        database = result(api.post(databases, json={"name": NAME}))
    schema = (ROOT / "pilot" / "schema.sql").read_text()
    result(api.post(f"{databases}/{database['uuid']}/query", json={"sql": schema}))
    if not disk.is_success:
        result(api.post(f"{account}/r2/buckets", json={"name": NAME, "storageClass": "Standard"}))
    if not existing.is_success:
        result(
            api.put(
                worker,
                files={
                    "metadata": (
                        None,
                        json.dumps(
                            {
                                "main_module": "worker.js",
                                "compatibility_date": "2026-10-13",
                            }
                        ),
                        "application/json",
                    ),
                    "worker.js": (
                        "worker.js",
                        'export default {fetch(){return new Response("Pilot setup", {status:403})}}',
                        "application/javascript+module",
                    ),
                },
            )
        )
        result(api.post(f"{worker}/subdomain", json={"enabled": False, "previews_enabled": False}))
    surface = result(api.get(f"{worker}/subdomain"))
    if surface["enabled"] or surface.get("previews_enabled"):
        raise SystemExit(
            "An existing pilot URL is enabled. Check the current cloud owner before proceeding."
        )
    print(
        "Pilot D1 schema applied, private R2 present, and Worker public and preview URLs disabled."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true", help="Create missing isolated pilot resources"
    )
    args = parser.parse_args()
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    if not token:
        raise SystemExit("Provide the provisioning credential in CLOUDFLARE_API_TOKEN")
    with httpx.Client(
        base_url="https://api.cloudflare.com/client/v4",
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    ) as api:
        provision(api, account_path(api), args.apply)


if __name__ == "__main__":
    main()
