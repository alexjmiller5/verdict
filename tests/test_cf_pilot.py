"""Contract for the isolated hosted pilot's Cloudflare Access policy."""

import runpy
from pathlib import Path

PILOT = Path(__file__).resolve().parents[1] / "scripts" / "cf-pilot.py"


def test_access_policy_is_restricted_to_one_worker_reviewer_and_cli():
    policy = runpy.run_path(str(PILOT))["access_app"](
        "worker-id", "reader@example.test", "token-id", "idp-id"
    )
    assert policy["allowed_idps"] == ["idp-id"]
    assert policy["destinations"] == [{"type": "worker", "worker_id": "worker-id"}]
    assert [(p["decision"], p["include"]) for p in policy["policies"]] == [
        ("allow", [{"email": {"email": "reader@example.test"}}]),
        ("non_identity", [{"service_token": {"token_id": "token-id"}}]),
    ]


def test_ci_token_policy_targets_the_dedicated_worker_only():
    provision = PILOT.with_name("provision.py")
    policy = runpy.run_path(str(provision))["editor_policy"]("account", "worker", "editor")
    assert policy == {
        "effect": "allow",
        "permission_groups": [{"id": "editor"}],
        "resources": {
            "com.cloudflare.api.account.account": {"com.cloudflare.edge.worker.script.worker": "*"}
        },
    }
