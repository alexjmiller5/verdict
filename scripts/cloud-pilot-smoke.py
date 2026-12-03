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
from pathlib import Path
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parents[1]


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
  while (!document.querySelector(".vd-submit-action")) await pause();
  const notes = document.querySelector(".vd-general");
  notes.value = "Saved";
  notes.dispatchEvent(new Event("input"));
  document.querySelector(".vd-submit-action").click();
  document.querySelector(".vd-confirm button.vd-primary")?.click();
  while (!document.body.classList.contains("vd-done")) await pause();
  document.body.dataset.pilotResult = "done";
})();
</script>
"""


def browser_submit(root, env, browser, url):
    initial = "data:text/html," + quote(f"<script>location.href={json.dumps(url)}</script>")
    rendered = command(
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
    assert 'data-pilot-result="done"' in rendered, rendered[-1000:]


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
    assert "/r/" in client.get("/").raise_for_status().text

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
    assert fixture["number"] == 2

    with ThreadPoolExecutor(max_workers=2) as pool:
        writes = (
            pool.submit(client.put, endpoint + "/state", json={"answers": {key: {"text": key}}})
            for key in ("one", "two")
        )
        for response in list(writes):
            response.result().raise_for_status()

    with subprocess.Popen(
        ["verdict", "wait", rid, "--timeout", "8"],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    ) as waiter:
        try:
            if browser:
                browser_submit(root, env, browser, link)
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
    assert state["status"] == "done" and state["general"] == "Saved"
    assert state["answers"] == {"one": {"text": "one"}, "two": {"text": "two"}}
    command(root, env, ["verdict", "close", rid])
    assert json.loads(command(root, env, ["verdict", "show", rid]))["status"] == "closed"
    assert client.post("/api/gc", json={"purge_days": 0}).raise_for_status().json()["purged"] == []
    assert client.get(link).status_code == 200


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", help="Path to Chrome for a separate headless reviewer")
    options = parser.parse_args()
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
        }
        config = {
            "name": "verdict-local-pilot",
            "main": "worker.js",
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
        shutil.copy(ROOT / "pilot" / "worker.js", root / "worker.js")
        assets = {
            item.name: base64.b64encode(item.read_bytes()).decode()
            for item in (ROOT / "src" / "verdict" / "static").iterdir()
        }
        (root / "assets.js").write_text("export default " + json.dumps(assets) + ";\n")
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
                        exercise(root, env, client, options.browser)
                    else:
                        assert client.get("/api/reviews").status_code == 403
                        assert client.get("/_verdict/verdict.js").status_code == 403
                        assert client.post("/api/reviews", json={}).status_code == 403
                finally:
                    worker.terminate()
                    worker.wait(timeout=5)
    print(
        "Local Access denial, installed CLI publish/wait/show/close, D1 state, and R2 pages/assets passed."
    )
    if options.browser:
        print("The bundled reviewer submitted the synthetic response in isolated headless Chrome.")


if __name__ == "__main__":
    main()
