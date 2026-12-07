import json
import runpy
from pathlib import Path

import httpx

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "cloud-migrate.py"


def test_retries_only_a_bounded_ambiguous_operator_request():
    tool = runpy.run_path(str(SCRIPT))
    requests = []

    def reply(request):
        requests.append((request.method, request.url.path, json.loads(request.content)))
        if len(requests) == 1:
            raise httpx.ReadTimeout("ambiguous acknowledgement")
        return httpx.Response(200, json={"mode": "importing"})

    with httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(reply)) as api:
        assert tool["call"](api, "POST", "/begin", json={"digest": "synthetic"}).json() == {
            "mode": "importing"
        }
    assert requests == [("POST", "/_migration/begin", {"digest": "synthetic"})] * 2
