"""Publish and verify one synthetic review on the protected hosted pilot."""

import argparse
import json
import os
import re
import subprocess
import sys
from urllib.parse import urlsplit

import httpx

TITLE = "Hosted Verdict pilot acceptance"
ITEM = "synthetic-result"
CHOICE = "Synthetic verified"


def pilot_origin(raw):
    url = urlsplit(raw)
    if (
        url.scheme != "https"
        or not re.fullmatch(r"verdict-pilot\.[a-z0-9-]+\.workers\.dev", url.netloc)
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        raise SystemExit("Use the HTTPS verdict-pilot Workers origin without a path")
    return f"https://{url.netloc}"


def assert_private(client):
    for method, path in (
        ("GET", "/"),
        ("GET", "/api/reviews"),
        ("GET", "/_verdict/verdict.js"),
        ("POST", "/api/reviews"),
    ):
        response = client.request(method, path, json={} if method == "POST" else None)
        if response.status_code in (401, 403):
            continue
        redirect = urlsplit(response.headers.get("location", ""))
        is_access_redirect = (
            redirect.scheme == "https"
            and (redirect.hostname or "").endswith(".cloudflareaccess.com")
            and redirect.path.startswith("/cdn-cgi/access/")
        )
        if response.status_code not in (302, 303, 307) or not is_access_redirect:
            raise SystemExit(f"Anonymous {method} {path} returned HTTP {response.status_code}")


def verdict(args, env, text=None):
    run = subprocess.run(
        [sys.executable, "-m", "verdict.main", *args],
        env=env,
        input=text,
        text=True,
        capture_output=True,
        timeout=45,
        check=False,
    )
    if run.returncode:
        raise SystemExit(f"Verdict {args[0]} failed with exit {run.returncode}")
    return run.stdout.strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin")
    parser.add_argument("--verify", metavar="REVIEW_ID")
    args = parser.parse_args()
    origin = pilot_origin(args.origin)
    with httpx.Client(
        base_url=origin, timeout=8, follow_redirects=False, trust_env=False
    ) as public:
        assert_private(public)

    raw_headers = os.environ.get("VERDICT_PROXY_HEADERS")
    if not raw_headers:
        raise SystemExit("Load the dedicated pilot CLI proxy headers")
    env = os.environ | {"VERDICT_URL": origin, "VERDICT_PUBLISH_HOOK": ""}
    if not args.verify:
        print(
            verdict(
                ["publish", "-", "--title", TITLE],
                env,
                text=f"""
# {TITLE}

This review contains synthetic data. Select **{CHOICE}**, then press Done.

<div data-item="{ITEM}" data-choices="{CHOICE}|Synthetic check failed">Synthetic browser result</div>
""",
            )
        )
        return

    rid = args.verify
    if not re.fullmatch(r"[0-9a-f]{16}", rid):
        raise SystemExit("Provide the synthetic pilot review ID")
    with httpx.Client(
        base_url=origin, headers=json.loads(raw_headers), timeout=8, trust_env=False
    ) as machine:
        if machine.get(f"/r/{rid}/").status_code != 403:
            raise SystemExit("The CLI identity must be denied the browser review page")
    state = json.loads(verdict(["wait", rid, "--timeout", "10"], env))
    if state["id"] != rid or state["title"] != TITLE:
        raise SystemExit("Review identity does not match the synthetic fixture")
    if state["status"] not in ("done", "closed") or (
        state["answers"].get(ITEM, {}).get("choice") != CHOICE
    ):
        raise SystemExit("The browser has not submitted the expected synthetic result")
    if state["status"] == "done":
        verdict(["close", rid], env)
    if json.loads(verdict(["show", rid], env))["status"] != "closed":
        raise SystemExit("Pilot review did not close")
    print("Hosted Access denial, CLI publishing and waiting, and browser submission verified.")


if __name__ == "__main__":
    main()
