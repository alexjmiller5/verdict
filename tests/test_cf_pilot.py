"""Contract for the isolated hosted pilot's Cloudflare Access policy."""

import runpy
from pathlib import Path

PILOT = Path(__file__).resolve().parents[1] / "scripts" / "cf-pilot.py"


def test_access_policy_is_restricted_to_one_worker_reviewer_and_cli():
    policy = runpy.run_path(str(PILOT))["access_app"](
        "worker-id", "reader@example.test", "token-id"
    )
    assert policy["destinations"] == [{"type": "worker", "worker_id": "worker-id"}]
    assert [(p["decision"], p["include"]) for p in policy["policies"]] == [
        ("allow", [{"email": {"email": "reader@example.test"}}]),
        ("non_identity", [{"service_token": {"token_id": "token-id"}}]),
    ]
