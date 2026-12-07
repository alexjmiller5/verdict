"""Exercise the installed CLI against an isolated Wrangler Worker."""

import argparse
import base64
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote

import httpx
from package_cloud_pilot import ROOT, write_bundle

from verdict.store import Store


def start(worker, client, log):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and worker.poll() is None:
        try:
            if client.get("/api/reviews").status_code in (200, 403):
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    log.flush()
    raise RuntimeError(Path(log.name).read_text())


def command(root, env, args, text=None):
    return subprocess.run(
        args, cwd=root, env=env, input=text, text=True, capture_output=True, timeout=25, check=True
    ).stdout


BROWSER_FIXTURE = r"""
<script>
const fetchOriginal = window.fetch;
window.fetch = (url, options) => fetchOriginal(String(url).replace(/wait=\d+/, "wait=0"), options);
const pause = () => new Promise(resolve => setTimeout(resolve, 50));
(async () => {
  if (!new URLSearchParams(location.search).has("submit-fixture")) return;
  while (!document.querySelector(".vd-submit-action")) await pause();
  const notes = document.querySelector(".vd-general");
  notes.value = "Saved";
  notes.dispatchEvent(new Event("input"));
  document.querySelector(".vd-submit-action").click();
  document.querySelector(".vd-confirm button.vd-primary")?.click();
})();
</script>
"""


def browser_result(root, env, browser, url):
    initial = "data:text/html," + quote(f"<script>location.href={json.dumps(url)}</script>")
    return command(
        root,
        env,
        [
            browser,
            "--headless",
            "--no-first-run",
            f"--user-data-dir={root / 'chrome'}",
            "--virtual-time-budget=6000",
            "--dump-dom",
            initial,
        ],
    )


BROWSER_INDEX = r"""
<!doctype html><html><head><title>Synthetic Feed and List check</title></head><body>
<iframe src="/list" style="width:1200px;height:650px"></iframe>
<script>
const originalFetch = window.fetch;
window.fetch = (url, options) => originalFetch(String(url).replace(/wait=\d+/, "wait=0"), options);
const pause = () => new Promise(resolve => setTimeout(resolve, 30));
async function until(test) { while (!test()) await pause(); }
(async () => {
  const frame = document.querySelector("iframe");
  await until(() => frame.contentDocument?.querySelector(".vd-width-toggle"));
  const doc = frame.contentDocument;
  const list = doc.querySelector("#vd-list"), feed = doc.querySelector("#vd-feed");
  const row = list.querySelector('[data-review="REVIEW"]');
  if (list.hidden || !feed.hidden || row.dataset.status !== "open") throw Error("List");
  doc.querySelector("[data-view=feed]").click();
  const post = feed.querySelector('[data-review="REVIEW"]');
  if (feed.hidden || frame.contentWindow.location.pathname !== "/feed" || !post) throw Error("Feed");
  post.querySelector(".vd-post-toggle").click();
  await until(() => post.querySelector("iframe").verdictControls);
  doc.querySelector("[data-view=list]").click();
  row.querySelector("button").click();
  doc.querySelector(".vd-confirm .vd-primary").click();
  await until(() => row.dataset.status === "closed");
  row.querySelector("button").click();
  doc.querySelector(".vd-confirm .vd-primary").click();
  await until(() => row.dataset.status === "open");
  doc.querySelector("[data-view=feed]").click();
  if (!feed.querySelector('[data-review="REVIEW"]')) throw Error("Reopen");
  document.body.dataset.pilotResult = "index";
})().catch(error => { document.body.dataset.pilotResult = String(error); });
</script>
</body></html>
"""


def source_fixture(root, env):
    store = Store(root / "synthetic-source")
    seed = store.create("Deleted prior synthetic", None, {"index.html": b"Synthetic"})
    store.delete(seed)
    reviews = []
    for status in ("open", "done", "closed"):
        files = {
            "index.html": f"<!doctype html><title>Synthetic {status}</title>".encode(),
            "assets/bytes.bin": b"\x00\x80\xfe\xff" + status.encode(),
        }
        rid = store.create(f"Synthetic {status}", None, files)
        store.update(rid, {"answers": {"q": {"text": status}}, "general": "Synthetic note"})
        if status != "open":
            store.update(rid, {"status": "done"})
        if status == "closed":
            store.close(rid)
        else:
            store.waiter(rid, 120 + len(reviews), "synthetic")
            store.touch_waiter(rid, 120 + len(reviews), datetime(2000, 1, 1, tzinfo=UTC))
            store.touch(rid, updated=datetime(2000, 1, 1, tzinfo=UTC))
        reviews.append(rid)
    discarded = store.create("Deleted synthetic", None, {"index.html": b"Synthetic"})
    store.delete(discarded)
    archive = root / "mini-export.json"
    command(root, env, ["verdict", "export", str(store.root), str(archive), "--fenced"])
    snapshot = json.loads(archive.read_bytes())
    for entry, rid in zip(snapshot["reviews"], reviews, strict=True):
        assert entry["state"] == store.get(rid)
    return snapshot


def reverse_restore(root, env, client, label):
    # Only the local fixture driver can write during this sequential exercise.
    response = client.get("/__rehearse/snapshot").raise_for_status()
    archive, destination = root / f"{label}.json", root / label
    archive.write_bytes(response.content)
    digest = sha256(response.content).hexdigest()
    command(root, env, ["verdict", "verify", str(archive), "--sha256", digest])
    command(
        root,
        env,
        ["verdict", "restore", str(archive), str(destination), "--inactive", "--sha256", digest],
    )
    snapshot = response.json()
    store = Store(destination)
    assert store.last_number == snapshot["lastNumber"]
    assert len(store.list()) == len(snapshot["reviews"])
    for entry in snapshot["reviews"]:
        rid = entry["state"]["id"]
        assert store.get(rid) == client.get(f"/api/reviews/{rid}").raise_for_status().json()
        assert store.get(rid) == entry["state"]
        for name, file in entry["files"].items():
            actual = store.file_path(rid, name).read_bytes()
            assert actual == base64.b64decode(file["base64"])
            assert sha256(actual).hexdigest() == file["sha256"]
            if name != "index.html":
                assert client.get(f"/r/{rid}/{quote(name)}").raise_for_status().content == actual
    return store


def exercise_migration(root, env, client):
    snapshot = source_fixture(root, env)
    existing = (
        client.post(
            "/api/reviews",
            json={"title": "Existing pilot fixture", "files": {"index.html": "SGk="}},
        )
        .raise_for_status()
        .json()
    )
    assert existing["number"] == 1
    corrupt = json.loads(json.dumps(snapshot))
    corrupt["reviews"][0]["files"]["assets/bytes.bin"]["sha256"] = "0" * 64
    assert client.post("/__rehearse", json=corrupt).status_code == 400
    # Start with an interrupted R2 stage and then a D1 number collision on the second row.
    assert client.post("/__rehearse?fail=asset", json=snapshot).status_code == 503
    conflict = json.loads(json.dumps(snapshot))
    conflict["reviews"][1]["state"]["number"] = existing["number"]
    assert client.post("/__rehearse?fail=asset", json=conflict).status_code == 409
    assert client.get("/__rehearse").json() == {"staged": 0}
    assert client.get(f"/api/reviews/{existing['id']}").json()["title"] == "Existing pilot fixture"
    for entry in snapshot["reviews"]:
        rid = entry["state"]["id"]
        assert client.get(f"/api/reviews/{rid}").status_code == 404
    publish = client.post("/__rehearse", json=snapshot)
    assert publish.status_code == 201, publish.text
    assert client.post("/__rehearse", json=snapshot).status_code == 200
    for entry in snapshot["reviews"]:
        expected = entry["state"]
        rid = expected["id"]
        assert client.get(f"/api/reviews/{rid}").raise_for_status().json() == expected
        name = "assets/bytes.bin"
        assert client.get(f"/r/{rid}/{name}").raise_for_status().content == base64.b64decode(
            entry["files"][name]["base64"]
        )
    listed = client.get("/feed").raise_for_status().text
    positions = [
        listed.index(f'data-review="{entry["state"]["id"]}"') for entry in snapshot["reviews"]
    ]
    assert positions == sorted(positions)
    restored = reverse_restore(root, env, client, "before-cloud-writes")
    assert restored.last_number == snapshot["lastNumber"]
    assert restored.last_number > max(review["number"] for review in restored.list())
    next_id = restored.create("Next mini fixture", None, {"index.html": b"fixture"})
    assert restored.get(next_id)["number"] == snapshot["lastNumber"] + 1

    new = (
        client.post(
            "/api/reviews",
            json={"files": {"index.html": "SGk=", "discard.bin": "AAE="}},
        )
        .raise_for_status()
        .json()
    )
    assert new["number"] == snapshot["lastNumber"] + 1
    rid = new["id"]
    assert len(rid) == 16
    cloud_bytes = b"\x00\x81\xfe\xff"
    client.put(
        f"/api/reviews/{rid}/files",
        json={
            "files": {
                "index.html": "SGk=",
                "assets/cloud.bin": base64.b64encode(cloud_bytes).decode(),
            }
        },
    ).raise_for_status()
    note = {"item": "answer", "selector": "#answer", "text": "Synthetic cloud comment"}
    client.put(
        f"/api/reviews/{rid}/state",
        json={
            "answers": {"answer": {"choice": "Fixture", "text": "Cloud note"}},
            "comments": [note],
            "status": "done",
        },
    ).raise_for_status()
    restored = reverse_restore(root, env, client, "after-cloud-writes")
    assert restored.get(rid)["status"] == "done"
    assert restored.get(rid)["answers"] == {"answer": {"choice": "Fixture", "text": "Cloud note"}}
    assert restored.get(rid)["comments"] == [note]
    assert restored.file_path(rid, "assets/cloud.bin").read_bytes() == cloud_bytes
    assert restored.file_path(rid, "discard.bin") is None

    report = client.post("/api/gc", json={"stale_days": 7}).raise_for_status().json()
    assert set(report["stale_open"]) == {entry["state"]["id"] for entry in snapshot["reviews"][:2]}
    assert report["purged"] == []
    assert {waiter["pid"] for waiter in report["dead_waiters"]} == {120, 121}
    assert client.post("/__rehearse", json=snapshot).status_code == 409


def exercise(root, env, client, browser):
    link = command(
        root,
        env,
        ["verdict", "publish", "-"],
        "# Pilot\n\nSynthetic only.\n\n" + (BROWSER_FIXTURE if browser else ""),
    ).strip()
    rid = link.rstrip("/").rsplit("/", 1)[-1]
    endpoint = f"/api/reviews/{rid}"
    page = client.get(link).raise_for_status().text
    assert "Synthetic only." in page and "/_verdict/verdict.js" in page
    assert "verdict client" in client.get("/_verdict/verdict.js").raise_for_status().text.lower()
    for path in ("/", "/feed", "/list"):
        index = client.get(path).raise_for_status().text
        assert f'data-review="{rid}"' in index
        assert 'id="vd-list"' in index and 'id="vd-feed"' in index
        assert 'data-view="feed"' in index and "/_verdict/verdict.js" in index
    if browser:
        driver = (
            client.post(
                "/api/reviews",
                json={
                    "files": {
                        "index.html": base64.b64encode(
                            BROWSER_INDEX.replace("REVIEW", rid).encode()
                        ).decode()
                    }
                },
            )
            .raise_for_status()
            .json()
        )
        client.post(f"/api/reviews/{driver['id']}/close").raise_for_status()
        rendered = browser_result(root, env, browser, driver["url"])
        assert 'data-pilot-result="index"' in rendered, rendered[-1000:]

    fixture = (
        client.post(
            "/api/reviews",
            json={
                "title": "Assets",
                "files": {
                    "index.html": base64.b64encode(b"<main>Review</main>").decode(),
                    "img/test.txt": base64.b64encode(b"attachment").decode(),
                },
            },
        )
        .raise_for_status()
        .json()
    )
    assert client.get(f"/r/{fixture['id']}/img/test.txt").raise_for_status().text == "attachment"
    assert fixture["number"] > 1

    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = (
            pool.submit(client.put, endpoint + "/state", json={"answers": {key: {"text": key}}})
            for key in ("one", "two")
        )
        for response in list(writes):
            response.result().raise_for_status()

    before = client.get(endpoint).raise_for_status().json()
    assert before["status"] == "open", "The submit fixture ran inside Feed"
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(client.get, endpoint, params={"wait": 3, "version": before["version"]})
        time.sleep(1.25)
        assert not result.done(), "an unchanged review returned before the requested wait"
        changed = (
            client.put(endpoint + "/state", json={"general": "Wake"}).raise_for_status().json()
        )
        assert result.result().raise_for_status().json() == changed

    with subprocess.Popen(
        ["verdict", "wait", rid, "--timeout", "8"],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    ) as waiter:
        try:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                waiting = client.get(endpoint).raise_for_status().json()
                if any(entry["pid"] == waiter.pid for entry in waiting["waiters"]):
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("The CLI did not register a heartbeat")
            if browser:
                rendered = browser_result(root, env, browser, link + "?submit-fixture=1")
                assert 'class="vd-sent-help"' in rendered, rendered[-1000:]
            else:
                client.put(
                    endpoint + "/state", json={"status": "done", "general": "Saved"}
                ).raise_for_status()
            stdout, _ = waiter.communicate(timeout=10)
            assert waiter.returncode == 0
        finally:
            if waiter.poll() is None:
                waiter.kill()
        state = json.loads(stdout)
    assert (state["status"], state["general"]) == ("done", "Saved")
    assert state["answers"] == {"one": {"text": "one"}, "two": {"text": "two"}}
    command(root, env, ["verdict", "close", rid])
    closed = json.loads(command(root, env, ["verdict", "show", rid]))
    assert closed["status"] == "closed" and closed["waiters"] == []
    assert f'data-review="{rid}" data-status="closed"' in client.get("/list").text
    reopened = client.post(endpoint + "/reopen").raise_for_status().json()
    assert reopened == closed | {
        "status": "open",
        "done_at": None,
        "closed_at": None,
        "updated": reopened["updated"],
        "version": closed["version"] + 1,
    }
    # A bad replacement leaves the existing revision, assets, and answers visible.
    assert client.put(endpoint + "/files", json={"files": {"index.html": "!!"}}).status_code == 400
    assert client.get(endpoint).json() == reopened
    client.post(endpoint + "/close").raise_for_status()
    changed = (
        client.put(
            endpoint + "/files",
            json={
                "title": "Revised <b>pilot</b>",
                "files": {"index.html": "PG1haW4+TmV3PC9tYWluPg=="},
            },
        )
        .raise_for_status()
        .json()
    )
    assert changed == {"id": rid, "url": link, "reopened": True}
    updated = client.get(endpoint).json()
    assert updated["revision"] == reopened["revision"] + 1
    assert updated["number"] == reopened["number"] and updated["answers"] == reopened["answers"]
    assert "/_verdict/verdict.js" in client.get(link).text
    assert "&lt;b&gt;pilot&lt;/b&gt;" in client.get("/list").text
    assert client.post("/api/gc", json={"purge_days": 0}).raise_for_status().json()["purged"] == []
    assert client.get(link).status_code == 200


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", help="Path to Chrome for a separate headless reviewer")
    options = parser.parse_args()
    if shutil.disk_usage(tempfile.gettempdir()).free < 2 * 1024**3 + 64 * 1024**2:
        raise SystemExit("Need 2 GiB free after local Wrangler fixture staging")
    with tempfile.TemporaryDirectory(prefix="verdict-cloud-pilot-") as directory:
        root = Path(directory)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        env = os.environ | {
            "CLOUDFLARE_API_TOKEN": "local-only",
            "WRANGLER_LOG_PATH": str(root / "wrangler.log"),
            "WRANGLER_SEND_METRICS": "false",
            "VERDICT_URL": url,
            "VERDICT_PUBLISH_HOOK": "",
            "VERDICT_PROXY_HEADERS": "{}",
        }
        config = {
            "name": "verdict-local-pilot",
            "main": "rehearsal.js",
            "compatibility_date": "2026-10-13",
            "workers_dev": False,
            "preview_urls": False,
            "vars": {"ACCESS_AUDIENCE": "synthetic", "LOCAL_PILOT": "1"},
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
        assert not (root / "rehearsal.js").exists()
        shutil.copy(ROOT / "pilot" / "rehearsal.js", root / "rehearsal.js")
        (root / "wrangler.json").write_text(json.dumps(config))
        command(
            root,
            env,
            [
                "wrangler",
                "d1",
                "execute",
                "verdict-local",
                "--local",
                "--file",
                str(ROOT / "pilot" / "schema.sql"),
            ],
        )
        for authorized in (False, True):
            if authorized:
                config["access"] = {
                    "dev": {"aud": "synthetic", "identity": {"email": "reviewer@example.test"}}
                }
                (root / "wrangler.json").write_text(json.dumps(config))
            with (
                (root / "runtime.log").open("w") as log,
                httpx.Client(base_url=url, timeout=8, trust_env=False) as client,
                subprocess.Popen(
                    ["wrangler", "dev", "--local", "--ip", "127.0.0.1", "--port", str(port)],
                    cwd=root,
                    env=env,
                    stdout=log,
                    stderr=log,
                ) as worker,
            ):
                try:
                    start(worker, client, log)
                    if authorized:
                        exercise_migration(root, env, client)
                        exercise(root, env, client, options.browser)
                    else:
                        assert client.get("/api/reviews").status_code == 403
                        assert client.get("/_verdict/verdict.js").status_code == 403
                        assert client.post("/api/reviews", json={}).status_code == 403
                        assert client.post("/__rehearse", json={}).status_code == 403
                        assert client.get("/__rehearse/snapshot").status_code == 403
                finally:
                    worker.terminate()
                    worker.wait(timeout=5)
    print("Local Access, Feed/List, CLI lifecycle, and synthetic D1/R2 migration passed.")
    if options.browser:
        print("Feed/List and review submission passed in isolated headless Chrome.")


if __name__ == "__main__":
    main()
