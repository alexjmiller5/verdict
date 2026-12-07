"""Contract for the isolated hosted pilot's Cloudflare Access policy."""

import runpy
import sys
from pathlib import Path

import pytest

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


def test_client_enrollment_only_reports_policy_id_and_feeds_secret_on_stdin(monkeypatch, capfd):
    provision = runpy.run_path(str(PILOT.with_name("provision.py")))
    enroll = provision.get("enroll_client")
    assert enroll is not None
    minted = []

    def mint(api, account, label, duration):
        minted.append((account, label, duration))
        return {"id": "policy-id", "client_id": "client", "client_secret": "fixture-secret"}

    monkeypatch.setitem(enroll.__globals__, "service_token", mint)
    monkeypatch.setenv("VERDICT_PROVISION_TOKEN", "fixture-provision-token")
    receiver = [
        sys.executable,
        "-c",
        (
            "import json, os, sys; assert 'VERDICT_PROVISION_TOKEN' not in os.environ; "
            "p = json.load(sys.stdin); assert p == "
            '{"CF-Access-Client-Id":"client","CF-Access-Client-Secret":"fixture-secret"}; print(p); print(p, file=sys.stderr)'
        ),
    ]
    report = enroll(None, "account", "mini", receiver)
    assert report == {"label": "Verdict Mini CLI", "token_id": "policy-id", "delivered": True}
    assert minted == [("account", "Verdict Mini CLI", "8760h")]
    assert capfd.readouterr() == ("", "")


def test_staged_access_omits_the_cli_policy():
    policy = runpy.run_path(str(PILOT))["access_app"](
        "worker-id", "reader@example.test", [], "idp-id", operator="operator-id"
    )
    assert [entry["name"] for entry in policy["policies"]] == ["Reviewer", "Operator"]


def test_production_access_selects_the_captured_id_for_each_named_client():
    production = runpy.run_path(str(PILOT.with_name("cf-production.py")))
    select = production.get("select_access_roles")
    assert select is not None
    tokens = [
        {"id": "m", "name": "Verdict Mini CLI"},
        {"id": "l", "name": "Verdict Laptop CLI"},
        {"id": "o", "name": "Verdict Migration Operator"},
    ]
    assert select(tokens, "production", ("m", "l")) == tokens
    assert select(tokens, "production", staging=True) == tokens[-1:]
    assert select(tokens[:2], "production", staging=True) == []

    with pytest.raises(SystemExit, match="Verdict Mini CLI"):
        select(tokens, "production", ("l", "m"))
