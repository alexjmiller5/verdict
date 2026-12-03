# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx"]
# ///
"""Supply the Verdict Cloudflare account ID to project bootstrap.

The deploy token must use Cloudflare's Specified Workers scope and the
Editor role on the existing Verdict pilot. Project bootstrap prompts for
that token. The legacy account-wide token API is not used here.
"""

import os
import subprocess
import sys

import httpx

OPERATOR = "op://4eeyrkqibibn7k4j6rz2fbzvxm/mxxpo6neiz3grdyrjj7rv7nume/credential"


def account_id():
    if account := os.environ.get("CLOUDFLARE_ACCOUNT_ID"):
        return account
    token = subprocess.run(
        ["op", "read", OPERATOR], check=True, capture_output=True, text=True
    ).stdout.strip()
    accounts = (
        httpx.get(
            "https://api.cloudflare.com/client/v4/accounts",
            headers={"Authorization": f"Bearer {token}"},
            timeout=20,
        )
        .raise_for_status()
        .json()["result"]
    )
    if len(accounts) != 1:
        raise SystemExit("Set CLOUDFLARE_ACCOUNT_ID to select the pilot account")
    return accounts[0]["id"]


if __name__ == "__main__":
    if sys.argv[1:] == ["--list"]:
        print("account-id")
    elif sys.argv[1:] == ["--field", "account-id"]:
        print(account_id())
    else:
        raise SystemExit("Usage: provision.py --list | --field account-id")
