"""Transfer an offline Verdict checkpoint through a dedicated Access operator identity."""

import argparse
import base64
import json
import os
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from verdict.migration import (
    REVIEW_ID,
    file_entry,
    read_json,
    read_snapshot,
    require,
    validate,
    write_snapshot,
)

ROUTE = "/_migration"
MAX_BODY = 1024**2
FILE_LIMIT = 128


class OperationError(Exception):
    pass


def call(api, method, path="", **kwargs):
    for attempt in range(3):
        try:
            response = api.request(method, ROUTE + path, **kwargs)
            if response.status_code == 200:
                return response
            if response.status_code not in (429, 502, 503, 504):
                raise OperationError(f"Worker refused {method} ({response.status_code})")
        except (httpx.TransportError, httpx.ProtocolError):
            pass
        if attempt < 2:
            time.sleep(0.25 * (attempt + 1))
    raise OperationError(f"{method} outcome unresolved after 3 attempts; inspect and resume")


def encode(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def manifest(review):
    return {
        "stateJSON": encode(review["state"]),
        "files": {name: entry["sha256"] for name, entry in review["files"].items()},
    }


def checked_size(snapshot):
    for review in snapshot["reviews"]:
        files = review["files"]
        require(len(files) <= FILE_LIMIT, "per-review attachment count exceeds the Worker limit")
        require(
            len(encode(manifest(review)).encode()) <= MAX_BODY,
            "review state and manifest exceed the Worker limit",
        )
        require(
            all(len(base64.b64decode(entry["base64"])) <= MAX_BODY for entry in files.values()),
            "attachment exceeds the Worker limit",
        )


def send_snapshot(api, snapshot, digest):
    checked_size(snapshot)
    started = call(
        api,
        "POST",
        "/begin",
        json={
            "digest": digest,
            "count": len(snapshot["reviews"]),
            "lastNumber": snapshot["lastNumber"],
        },
    ).json()
    if started["mode"] == "importing":
        for review in snapshot["reviews"]:
            state, files = review["state"], review["files"]
            row_path = f"/{digest}/{state['id']}"
            for name, entry in sorted(files.items()):
                call(
                    api,
                    "PUT",
                    row_path + "/file/" + quote(name),
                    content=base64.b64decode(entry["base64"]),
                    headers={"X-Content-SHA256": entry["sha256"]},
                )
            call(api, "PUT", row_path, json=manifest(review))
        call(api, "POST", "/finish", json={"digest": digest})
    report, _ = readback(api)
    require(compare(snapshot, report), "cloud readback differs from the source")


def compare(source, destination):
    def canonical(reviews):
        ordered = sorted(reviews, key=lambda review: review["state"]["number"])
        return json.dumps(ordered, sort_keys=True, allow_nan=False)

    return source["lastNumber"] == destination["lastNumber"] and canonical(
        source["reviews"]
    ) == canonical(destination["reviews"])


def readback(api):
    starting = call(api, "GET").json()
    require(starting["mode"] == "fenced", "cloud writes must be fenced first")
    after = 0
    reviews = []
    while True:
        page = call(api, "GET", f"/rows?after={after}").json()
        if not page:
            break
        for row in page:
            rid, number = row["id"], row["number"]
            require(REVIEW_ID.fullmatch(rid) and number > after, "invalid cloud review listing")
            entry = call(api, "GET", f"/{rid}").json()
            state = read_json(entry["stateJSON"])
            require(
                state["id"] == rid
                and entry["number"] == number
                and state.get("number", number) == number,
                "cloud ID or number differs",
            )
            state["number"] = number
            names = entry["files"]
            require(len(set(names)) == len(names), "duplicate cloud attachment")
            files = {
                name: file_entry(call(api, "GET", f"/{rid}/file/" + quote(name)).content)
                for name in names
            }
            reviews.append({"state": state, "files": files})
            after = number
        require(len(reviews) <= starting["count"], "cloud listing exceeds its fenced count")
    require(
        len(reviews) == starting["count"] and starting == call(api, "GET").json(),
        "cloud state or fence epoch changed during readback",
    )
    return validate({"lastNumber": starting["lastNumber"], "reviews": reviews}), starting


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin", help="HTTPS origin of the Verdict Worker")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("status", "fence"):
        sub.add_parser(command)
    sub.add_parser("export").add_argument("snapshot", type=Path)
    for command in ("import", "verify", "activate"):
        action = sub.add_parser(command)
        action.add_argument("snapshot", type=Path)
        action.add_argument("--sha256", required=True)
    args = parser.parse_args()
    origin = urlsplit(args.origin)
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.username
        or origin.password
        or origin.path not in ("", "/")
        or origin.query
        or origin.fragment
    ):
        parser.error("Use an HTTPS origin without path, credentials, query or fragment")
    try:
        headers = json.loads(os.environ.get("VERDICT_OPERATOR_HEADERS", "{}"))
        require(
            isinstance(headers, dict) and bool(headers),
            "VERDICT_OPERATOR_HEADERS must provide operator Access headers",
        )
        with httpx.Client(
            base_url=args.origin,
            headers=headers,
            timeout=30,
            trust_env=False,
            follow_redirects=False,
        ) as api:
            if args.command in ("status", "fence"):
                status = (
                    call(api, "GET") if args.command == "status" else call(api, "POST", "/fence")
                )
                print(json.dumps(status.json()))
                return
            if args.command == "export":
                snapshot, _ = readback(api)
                digest = write_snapshot(snapshot, args.snapshot)
            else:
                snapshot, digest = read_snapshot(args.snapshot, args.sha256)
                if args.command == "import":
                    send_snapshot(api, snapshot, digest)
                else:
                    actual, control = readback(api)
                    require(compare(snapshot, actual), "cloud readback differs from the checkpoint")
                    if args.command == "activate":
                        call(
                            api,
                            "POST",
                            "/activate",
                            json={"digest": control["digest"], "epoch": control["epoch"]},
                        )
            print(
                json.dumps(
                    {
                        "reviews": len(snapshot["reviews"]),
                        "lastNumber": snapshot["lastNumber"],
                        "sha256": digest,
                        "command": args.command,
                    }
                )
            )
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, OperationError) as report:
        # Snapshot validation and transport exceptions can include private paths or response text.
        if isinstance(report, OperationError):
            parser.exit(1, f"Verdict {args.command}: {report}\n")
        parser.exit(1, f"Verdict {args.command}: input or verification failed\n")


if __name__ == "__main__":
    main()
