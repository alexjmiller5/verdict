"""Package the Verdict Cloudflare Worker and its bundled review assets."""

import argparse
import base64
import json
import os
import re
import shutil
from hashlib import sha256
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
NAME = "verdict-pilot"


def write_bundle(destination):
    destination.mkdir(parents=True, exist_ok=True)
    for module in ("worker.js", "access.js", "migration.js"):
        shutil.copy(ROOT / "pilot" / module, destination / module)
    assets = {
        item.name: base64.b64encode(item.read_bytes()).decode()
        for item in (ROOT / "src" / "verdict" / "static").iterdir()
        if item.is_file()
    }
    (destination / "assets.js").write_text("export default " + json.dumps(assets) + ";\n")


def hosted_config(database_id, access, enabled, name=NAME):
    if enabled and not all(access.values()):
        raise SystemExit("An enabled pilot requires Access audience, reviewer and CLI client ID")
    return {
        "name": name,
        "main": "worker.js",
        "compatibility_date": "2026-10-13",
        "workers_dev": enabled,
        "preview_urls": False,
        "vars": access,
        "d1_databases": [{"binding": "REVIEWS", "database_name": name, "database_id": database_id}],
        "r2_buckets": [{"binding": "FILES", "bucket_name": name}],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--target", choices=("pilot", "rehearsal", "production"), default="pilot")
    args = parser.parse_args()
    target = args.target
    prefix = f"VERDICT_{target.upper()}_"
    database_id = os.environ.get(prefix + "D1_ID")
    if not database_id:
        raise SystemExit(f"Set {prefix}D1_ID to the target database UUID")
    name = {"pilot": NAME, "rehearsal": "verdict-rehearsal", "production": "verdict"}[target]
    access = {
        "ACCESS_AUDIENCE": os.environ.get(prefix + "ACCESS_AUDIENCE", ""),
        "ACCESS_ISSUER": os.environ.get(prefix + "ACCESS_ISSUER", ""),
        "REVIEWER_EMAIL": os.environ.get("VERDICT_PILOT_REVIEWER", ""),
        "CLI_CLIENT_ID": os.environ.get(prefix + "CLI_CLIENT_ID", ""),
    }
    enabled = os.environ.get(prefix + "ENABLED") == "true"
    if target != "pilot":
        reviewer = access.pop("REVIEWER_EMAIL")
        if not reviewer:
            raise SystemExit("Resolve the verified reviewer before packaging")
        access["REVIEWER_EMAIL_SHA256"] = sha256(reviewer.encode()).hexdigest()
        access.update(
            {
                "PRODUCTION": "1",
                "OPERATOR_CLIENT_ID": os.environ.get(prefix + "OPERATOR_CLIENT_ID", ""),
            }
        )
        roles = access["CLI_CLIENT_ID"].split(",") + [access["OPERATOR_CLIENT_ID"]]
        if len(roles) != {"production": 3, "rehearsal": 2}[target] or len(set(roles)) != len(roles):
            raise SystemExit("Configure distinct Access service tokens for the target")
        if any(not re.fullmatch(r"[a-f0-9]{32}\.access", role) for role in roles):
            raise SystemExit("Invalid Access service token client ID")
        if not enabled:
            raise SystemExit("Deploy new targets only after Access policy verification")
    config = hosted_config(database_id, access, enabled, name)
    if enabled:
        issuer = access["ACCESS_ISSUER"]
        if not re.fullmatch(r"https://[a-z0-9-]+\.cloudflareaccess\.com", issuer):
            raise SystemExit("Set the HTTPS Cloudflare Access team issuer")
        with urlopen(issuer + "/cdn-cgi/access/certs", timeout=10) as response:
            keys = json.load(response)["keys"]
        if not keys or any(key.get("alg") != "RS256" for key in keys):
            raise SystemExit("Access issuer did not publish RS256 signing keys")
        access["ACCESS_JWKS"] = json.dumps(keys, separators=(",", ":"))

    write_bundle(args.output)
    (args.output / "wrangler.json").write_text(json.dumps(config, indent=2) + "\n")


if __name__ == "__main__":
    main()
