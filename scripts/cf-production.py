# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx"]
# ///
"""Provision or verify Verdict's isolated production and synthetic rehearsal targets."""

import argparse
import json
import os
import runpy
import subprocess
from pathlib import Path

import httpx

PILOT = runpy.run_path(str(Path(__file__).with_name("cf-pilot.py")))
result, account_path, provision, access_app = (
    PILOT[name] for name in ("result", "account_path", "provision", "access_app")
)
TARGETS = {"production": "verdict", "rehearsal": "verdict-rehearsal"}
SERVICE_NAMES = {
    "production": ("Verdict Mini CLI", "Verdict Laptop CLI", "Verdict Migration Operator"),
    "rehearsal": ("Verdict Rehearsal CLI", "Verdict Rehearsal Operator"),
}


def owned_workers(api, account):
    workers = result(api.get(f"{account}/workers/workers"))
    return {worker["name"]: worker["id"] for worker in workers}


def private_bucket(api, account, name):
    bucket = f"{account}/r2/buckets/{name}/domains"
    managed = result(api.get(f"{bucket}/managed"))
    domains = result(api.get(f"{bucket}/custom"))
    if managed.get("enabled") or domains.get("domains"):
        raise SystemExit("Verdict R2 has a public domain")
    return True


def worker_domains(api, account, name):
    custom = result(api.get(f"{account}/workers/domains"))
    routes = result(api.get(f"{account}/workers/scripts/{name}/routes"))
    if any(domain.get("service") == name for domain in custom) or routes:
        raise SystemExit("Verdict Worker has an alternate route or custom domain")


def select_access_roles(tokens, target, client_token_ids=(), *, staging=False):
    names = SERVICE_NAMES[target]
    if (
        target == "production"
        and not staging
        and (
            len(client_token_ids) != 2
            or len(set(client_token_ids)) != 2
            or not all(client_token_ids)
        )
    ):
        raise SystemExit("Supply the two separately enrolled production Access token IDs")
    selected = []
    candidates = names[-1:] if staging else names
    for index, name in enumerate(candidates):
        matches = [token for token in tokens if token["name"] == name]
        if target == "production" and not staging and index < 2:
            matches = [token for token in matches if token["id"] == client_token_ids[index]]
        if not matches and staging:
            continue
        if len(matches) != 1:
            raise SystemExit(f"Expected exactly one matching Access token named {name}")
        selected.append(matches[0])
    return selected


def ensure_access(api, account, target, worker_id, reviewer, apply, client_token_ids, *, staging):
    if not reviewer:
        raise SystemExit("Resolve VERDICT_REVIEWER before inspecting or configuring Access")
    tokens = result(api.get(f"{account}/access/service_tokens", params={"per_page": 100}))
    roles = select_access_roles(tokens, target, client_token_ids, staging=staging)
    operator = roles[-1] if roles else None
    clients = roles[:-1]
    path = f"{account}/access/apps"
    apps = result(api.get(path))
    owned = [
        app
        for app in apps
        if any(
            dest.get("type") == "worker" and dest.get("worker_id") == worker_id
            for dest in app.get("destinations") or []
        )
    ]
    idps = result(api.get(f"{account}/access/identity_providers"))
    pin = [entry["id"] for entry in idps if entry["type"] == "cloudflare"]
    if len(pin) != 1:
        raise SystemExit("Expected a single existing Cloudflare identity provider")
    name = {"production": "Verdict", "rehearsal": "Verdict Rehearsal"}[target]
    spec = access_app(
        worker_id,
        reviewer,
        [token["id"] for token in clients],
        pin[0],
        name=name,
        operator=operator["id"] if operator else None,
    )
    if owned and (len(owned) != 1 or owned[0]["name"] != name):
        raise SystemExit("Worker already belongs to another Access application")
    if apply and not owned:
        app = result(api.post(path, json=spec))
    elif apply:
        if staging:
            current = result(api.get(f"{path}/{owned[0]['id']}/policies"))
            if any(policy["name"] == "CLI" for policy in current):
                raise SystemExit(
                    "Production client policy already exists; refusing to stage over it"
                )
        app = result(api.put(f"{path}/{owned[0]['id']}", json=spec))
    elif not owned:
        raise SystemExit("Worker has no Access application")
    else:
        app = owned[0]
    actual = result(api.get(f"{path}/{app['id']}"))
    policies = result(api.get(f"{path}/{app['id']}/policies"))
    expected = {p["name"]: (p["decision"], p["include"]) for p in spec["policies"]}
    if (
        actual["aud"] != app["aud"]
        or actual.get("destinations") != spec["destinations"]
        or actual.get("allowed_idps") != spec["allowed_idps"]
        or len(policies) != len(expected)
        or any(
            p["name"] not in expected
            or p["decision"] != expected[p["name"]][0]
            or sorted(p["include"], key=json.dumps)
            != sorted(expected[p["name"]][1], key=json.dumps)
            or p.get("exclude")
            or p.get("require")
            for p in policies
        )
    ):
        raise SystemExit("Worker Access policy differs from the dedicated roles")
    return {
        "access_app_id": app["id"],
        "audience": app["aud"],
        "cli_client_ids": ",".join(token["client_id"] for token in clients),
        "operator_client_id": operator["client_id"] if operator else None,
    }


def repository_variables(target, info):
    variables = {
        "D1_ID": info["d1_id"],
        "ACCESS_AUDIENCE": info["audience"],
        "ACCESS_ISSUER": info["issuer"],
        "CLI_CLIENT_ID": info["cli_client_ids"],
        "OPERATOR_CLIENT_ID": info["operator_client_id"],
    }
    for name, value in variables.items():
        subprocess.run(
            ["gh", "variable", "set", f"VERDICT_{target.upper()}_{name}"],
            input=value,
            text=True,
            check=True,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=TARGETS)
    parser.add_argument("action", choices=("prepare", "stage-access", "access", "check"))
    parser.add_argument("--set-ci-vars", action="store_true")
    parser.add_argument(
        "--mini-token-id", default=os.environ.get("VERDICT_PRODUCTION_MINI_TOKEN_ID")
    )
    parser.add_argument(
        "--laptop-token-id", default=os.environ.get("VERDICT_PRODUCTION_LAPTOP_TOKEN_ID")
    )
    args = parser.parse_args()
    staging = args.action == "stage-access"
    if staging and args.target != "production":
        parser.error("Only production can stage Access without enrolled CLI tokens")
    if args.set_ci_vars and args.action in ("prepare", "stage-access"):
        parser.error("Access must be configured first")
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    if not token:
        parser.error("Provide the provisioning credential in CLOUDFLARE_API_TOKEN")
    with httpx.Client(
        base_url="https://api.cloudflare.com/client/v4",
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    ) as api:
        account = account_path(api)
        name = TARGETS[args.target]
        if args.action == "prepare":
            d1_id = provision(
                api, account, True, name, schema_files=("schema.sql", "migration.sql")
            )
        else:
            databases = result(api.get(f"{account}/d1/database", params={"name": name}))
            choices = [db["uuid"] for db in databases if db["name"] == name]
            if len(choices) != 1:
                raise SystemExit("Expected one dedicated D1 database")
            d1_id = choices[0]
        private_bucket(api, account, name)
        worker_domains(api, account, name)
        worker_id = owned_workers(api, account)[name]
        worker_path = f"{account}/workers/scripts/{name}"
        subdomain = result(api.get(f"{worker_path}/subdomain"))
        if staging and subdomain["enabled"]:
            raise SystemExit("Stage production Access only while the public URL is disabled")
        if subdomain.get("previews_enabled"):
            raise SystemExit("Verdict Worker must have preview URLs disabled")
        metadata = result(api.get(f"{worker_path}/settings"))
        binding_ids = {entry["name"]: entry for entry in metadata.get("bindings", [])}
        if subdomain["enabled"] and (
            binding_ids.get("REVIEWS", {}).get("id") != d1_id
            or binding_ids.get("FILES", {}).get("bucket_name") != name
        ):
            raise SystemExit("Enabled Worker bindings differ from the dedicated resources")
        info = {
            "worker": name,
            "worker_id": worker_id,
            "d1_id": d1_id,
            "r2_bucket": name,
            "r2_private": True,
            "workers_dev": subdomain["enabled"],
            "previews": False,
        }
        if args.action != "prepare":
            info |= ensure_access(
                api,
                account,
                args.target,
                worker_id,
                os.environ.get("VERDICT_REVIEWER"),
                args.action in ("access", "stage-access"),
                (args.mini_token_id, args.laptop_token_id),
                staging=staging,
            )
            team = result(api.get(f"{account}/access/organizations"))
            info["issuer"] = "https://" + team["auth_domain"]
            account_subdomain = result(api.get(f"{account}/workers/subdomain"))["subdomain"]
            info["origin"] = f"https://{name}.{account_subdomain}.workers.dev"
        if args.set_ci_vars:
            repository_variables(args.target, info)
        print(json.dumps(info))


if __name__ == "__main__":
    main()
