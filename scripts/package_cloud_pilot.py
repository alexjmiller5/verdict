"""Package the Verdict Cloudflare Worker and its bundled review assets."""

import argparse
import base64
import json
import os
import re
import shutil
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
NAME = "verdict-pilot"


def write_bundle(destination):
    destination.mkdir(parents=True, exist_ok=True)
    for module in ("worker.js", "access.js"):
        shutil.copy(ROOT / "pilot" / module, destination / module)
    assets = {
        item.name: base64.b64encode(item.read_bytes()).decode()
        for item in (ROOT / "src" / "verdict" / "static").iterdir()
        if item.is_file()
    }
    (destination / "assets.js").write_text("export default " + json.dumps(assets) + ";\n")


def hosted_config(database_id, access, enabled):
    if enabled and not all(access.values()):
        raise SystemExit("An enabled pilot requires Access audience, reviewer and CLI client ID")
    return {
        "name": NAME,
        "main": "worker.js",
        "compatibility_date": "2026-10-13",
        "workers_dev": enabled,
        "preview_urls": False,
        "vars": access,
        "d1_databases": [{"binding": "REVIEWS", "database_name": NAME, "database_id": database_id}],
        "r2_buckets": [{"binding": "FILES", "bucket_name": NAME}],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    database_id = os.environ.get("VERDICT_PILOT_D1_ID")
    if not database_id:
        raise SystemExit("Set VERDICT_PILOT_D1_ID to the pilot database UUID")
    access = {
        "ACCESS_AUDIENCE": os.environ.get("VERDICT_PILOT_ACCESS_AUDIENCE", ""),
        "ACCESS_ISSUER": os.environ.get("VERDICT_PILOT_ACCESS_ISSUER", ""),
        "REVIEWER_EMAIL": os.environ.get("VERDICT_PILOT_REVIEWER", ""),
        "CLI_CLIENT_ID": os.environ.get("VERDICT_PILOT_CLI_CLIENT_ID", ""),
    }
    enabled = os.environ.get("VERDICT_PILOT_ENABLED") == "true"
    config = hosted_config(database_id, access, enabled)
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
