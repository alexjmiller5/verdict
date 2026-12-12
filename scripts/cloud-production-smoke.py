"""Exercise the production Worker protocol against isolated synthetic data only."""

import argparse
import base64
import json
import os
import runpy
import shutil
import socket
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx
from package_cloud_pilot import ROOT, write_bundle

from verdict.migration import file_entry, read_store, restore_store, sha256, write_snapshot

HERE = Path(__file__).resolve().parent
PILOT = runpy.run_path(str(HERE / "cloud-pilot-smoke.py"))
MIGRATE = runpy.run_path(str(HERE / "cloud-migrate.py"))
ROUTE = MIGRATE["ROUTE"]

LOCAL_WORKER = """
import worker from "./worker.js";
const identities = {
  operator: { service_token_status: true, service_token_id: "operator" },
  client: { service_token_status: true, service_token_id: "client" },
  reviewer: { email: "reviewer@example.test" },
};
export default {
  fetch(request, env) {
    const role = request.headers.get("X-Synthetic-Role");
    const access = role && { aud: env.ACCESS_AUDIENCE, getIdentity: () => identities[role] };
    return worker.fetch(request, env, { access });
  }
};
"""


def check_install_metadata(reviewer, path):
    class PageLinks(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = []

        def handle_starttag(self, tag, attrs):
            if tag == "link":
                self.links.append(dict(attrs))

    page = PageLinks()
    page.feed(reviewer.get(path).raise_for_status().text)
    touch_icons = [link["href"] for link in page.links if link.get("rel") == "apple-touch-icon"]
    assert len(touch_icons) == 2
    assert touch_icons[0] == "/_verdict/apple-touch-icon.png"
    prefix, image = touch_icons[-1].split(",", 1)
    assert prefix == "data:image/png;base64"
    touch_icon = reviewer.get(touch_icons[0]).raise_for_status()
    assert touch_icon.headers["content-type"] == "image/png"
    assert base64.b64decode(image, validate=True) == touch_icon.content
    assert touch_icon.content == (ROOT / "src/verdict/static/apple-touch-icon.png").read_bytes()

    manifest = next(link for link in page.links if link.get("rel") == "manifest")
    assert manifest["crossorigin"] == "use-credentials"
    assert manifest["href"] == "/_verdict/manifest.webmanifest"
    response = reviewer.get(manifest["href"]).raise_for_status()
    assert response.headers["content-type"] == "application/manifest+json"
    assert response.json()["start_url"] == "/"


def exercise(root, env, anonymous, operator, client, reviewer=None):
    call, readback = (MIGRATE[name] for name in ("call", "readback"))
    assert anonymous.get(
        ROUTE,
        headers={
            "CF-Access-Jwt-Assertion": "untrusted",
            "CF-Access-Authenticated-User-Email": "reviewer@example.test",
        },
    ).status_code in (302, 401, 403)
    assert anonymous.get("/api/reviews").status_code in (302, 401, 403)
    assert client.get(ROUTE).status_code == 403
    assert operator.get("/api/reviews").status_code == 403
    if reviewer:
        assert reviewer.get(ROUTE).status_code == 403

    assert call(operator, "GET").json()["mode"] == "empty"
    assert client.post("/api/reviews", json={}).status_code == 503
    source = PILOT["source_fixture"](root, env)
    source["reviews"][0]["state"]["general"] = "x" * 369996
    source["reviews"][0]["state"]["extension"] = {"number": 9007199254740993, "decimal": 1.0}
    source["reviews"][0]["files"]["assets/representative.bin"] = file_entry(bytes(653766))
    digest = write_snapshot(source, root / "representative.json")
    payload = {
        "digest": digest,
        "count": len(source["reviews"]),
        "lastNumber": source["lastNumber"],
    }
    call(operator, "POST", "/begin", json=payload)
    assert client.get("/api/reviews").status_code == 503
    assert operator.post(ROUTE + "/begin", json=payload | {"digest": "f" * 64}).status_code == 409
    assert operator.post(ROUTE + "/finish", json={"digest": digest}).status_code == 409

    first = source["reviews"][0]
    rid = first["state"]["id"]
    path = f"/{digest}/{rid}"
    invalid = operator.put(
        ROUTE + path + "/file/index.html",
        content=b"corrupt",
        headers={"X-Content-SHA256": sha256(b"expected")},
    )
    assert invalid.status_code == 400
    original_request = operator.request
    dropped = set()

    def lose_committed_response(method, path_in, **kwargs):
        response = original_request(method, path_in, **kwargs)
        lost_paths = {ROUTE + path, ROUTE + path + "/file/index.html", ROUTE + "/finish"}
        if method in {"PUT", "POST"} and path_in in lost_paths and path_in not in dropped:
            assert response.status_code == 200
            dropped.add(path_in)
            if path_in == ROUTE + path:
                collision_id = "conflic1"
                conflict = operator.put(
                    ROUTE + f"/{digest}/{collision_id}",
                    json={
                        "stateJSON": json.dumps(first["state"] | {"id": collision_id}),
                        "files": {"index.html": first["files"]["index.html"]["sha256"]},
                    },
                )
                assert conflict.status_code == 409
            raise httpx.ReadTimeout("synthetic loss after successful provider response")
        return response

    operator.request = lose_committed_response
    MIGRATE["send_snapshot"](operator, source, digest)
    operator.request = original_request
    assert dropped == {ROUTE + path, ROUTE + path + "/file/index.html", ROUTE + "/finish"}
    assert operator.post(ROUTE + "/begin", json=payload | {"digest": "f" * 64}).status_code == 409
    MIGRATE["send_snapshot"](operator, source, digest)
    actual, control = readback(operator)
    assert actual == source
    assert client.get("/api/reviews").status_code == 200
    assert client.post("/api/reviews", json={}).status_code == 503
    if reviewer:
        for page in ("/", "/feed", "/list", f"/r/{rid}/"):
            check_install_metadata(reviewer, page)
        assert anonymous.get("/_verdict/apple-touch-icon.png").status_code in (302, 401, 403)
        assert anonymous.get("/_verdict/manifest.webmanifest").status_code in (302, 401, 403)
        for review in source["reviews"]:
            link = "/r/" + review["state"]["id"] + "/"
            assert reviewer.get(link).status_code == 200
        link = f"/r/{rid}/assets/representative.bin"
        assert (
            sha256(reviewer.get(link).content)
            == first["files"]["assets/representative.bin"]["sha256"]
        )

    call(operator, "POST", "/activate", json={"digest": digest, "epoch": control["epoch"]})
    created = (
        client.post(
            "/api/reviews",
            json={
                "title": "Hosted synthetic successor",
                "files": {"index.html": "c3ludGhldGlj"},
            },
        )
        .raise_for_status()
        .json()
    )
    assert created["number"] == source["lastNumber"] + 1
    feed_client = reviewer if reviewer is not None else client
    new_reviews = (
        feed_client.get("/api/reviews", params={"after": source["lastNumber"]})
        .raise_for_status()
        .json()["reviews"]
    )
    assert [review["id"] for review in new_reviews] == [created["id"]]
    assert operator.get(ROUTE + "/rows").status_code == 409
    call(operator, "POST", "/fence")
    assert client.post("/api/reviews", json={}).status_code == 503
    cloud, _ = readback(operator)
    checkpoint = root / "hosted-checkpoint.json"
    reverse_digest = write_snapshot(cloud, checkpoint)
    vetted, _ = MIGRATE["read_snapshot"](checkpoint, reverse_digest)
    reverse = root / "fresh-mini"
    restore_store(vetted, reverse)
    assert read_store(reverse) == cloud
    assert cloud["reviews"][-1]["state"]["id"] == created["id"]
    print(
        "Synthetic import, lost acknowledgements, raw readback, next number, fence and reverse restore passed."
    )


def local(root):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    env = os.environ | {
        "CLOUDFLARE_API_TOKEN": "local-only",
        "WRANGLER_LOG_PATH": str(root / "wrangler.log"),
        "WRANGLER_SEND_METRICS": "false",
        "VERDICT_PUBLISH_HOOK": "",
    }
    config = {
        "name": "verdict-local-rehearsal",
        "main": "fixture.js",
        "compatibility_date": "2026-10-13",
        "workers_dev": False,
        "preview_urls": False,
        "vars": {
            "LOCAL_PILOT": "1",
            "PRODUCTION": "1",
            "ACCESS_AUDIENCE": "fixture",
            "REVIEWER_EMAIL_SHA256": sha256(b"reviewer@example.test"),
            "CLI_CLIENT_ID": "client",
            "OPERATOR_CLIENT_ID": "operator",
        },
        "d1_databases": [
            {
                "binding": "REVIEWS",
                "database_name": "verdict-local",
                "database_id": "00000000-0000-4000-8000-000000000000",
            }
        ],
        "r2_buckets": [{"binding": "FILES", "bucket_name": "verdict-local"}],
    }
    write_bundle(root)
    (root / "fixture.js").write_text(LOCAL_WORKER)
    (root / "wrangler.json").write_text(json.dumps(config))
    for name in ("schema.sql", "migration.sql"):
        PILOT["command"](
            root,
            env,
            [
                "wrangler",
                "d1",
                "execute",
                "verdict-local",
                "--local",
                "--file",
                str(ROOT / "pilot" / name),
            ],
        )
    with (
        (root / "runtime.log").open("w") as log,
        subprocess.Popen(
            ["wrangler", "dev", "--local", "--ip", "127.0.0.1", "--port", str(port)],
            cwd=root,
            env=env,
            stdout=log,
            stderr=log,
        ) as worker,
        httpx.Client(base_url=origin, timeout=15, trust_env=False) as anonymous,
        httpx.Client(
            base_url=origin, timeout=15, trust_env=False, headers={"X-Synthetic-Role": "operator"}
        ) as operator,
        httpx.Client(
            base_url=origin, timeout=15, trust_env=False, headers={"X-Synthetic-Role": "client"}
        ) as client,
        httpx.Client(
            base_url=origin, timeout=15, trust_env=False, headers={"X-Synthetic-Role": "reviewer"}
        ) as reviewer,
    ):
        try:
            PILOT["start"](worker, anonymous, log)
            exercise(root, env, anonymous, operator, client, reviewer)
        finally:
            worker.terminate()
            worker.wait(timeout=8)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rehearsal-origin", help="Dedicated hosted verdict-rehearsal Worker only")
    args = parser.parse_args()
    if shutil.disk_usage(Path.cwd()).free < 2 * 1024**3 + 64 * 1024**2:
        parser.error("Need 2 GiB free after synthetic fixture staging")
    with TemporaryDirectory(prefix="verdict-production-smoke-") as scratch:
        root = Path(scratch)
        if not args.rehearsal_origin:
            return local(root)
        origin = urlsplit(args.rehearsal_origin)
        if (
            origin.scheme != "https"
            or not origin.hostname
            or not origin.hostname.startswith("verdict-rehearsal.")
            or not origin.hostname.endswith(".workers.dev")
            or origin.netloc != origin.hostname
            or (origin.path not in ("", "/") or origin.query or origin.fragment)
        ):
            parser.error("Use the dedicated HTTPS verdict-rehearsal Worker")
        common = {"base_url": args.rehearsal_origin, "timeout": 30, "trust_env": False}
        with (
            httpx.Client(**common) as anonymous,
            httpx.Client(
                **common, headers=json.loads(os.environ["VERDICT_OPERATOR_HEADERS"])
            ) as operator,
            httpx.Client(
                **common, headers=json.loads(os.environ["VERDICT_PROXY_HEADERS"])
            ) as client,
        ):
            exercise(root, os.environ, anonymous, operator, client)


if __name__ == "__main__":
    main()
