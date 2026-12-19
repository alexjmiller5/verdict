"""Contract for the production and rehearsal Cloudflare Access policy."""

import runpy
import sys
from pathlib import Path

import pytest

PRODUCTION = Path(__file__).resolve().parents[1] / "scripts" / "cf-production.py"


IDPS = [
    {"type": "onetimepin", "id": "pin"},
    {"type": "other", "id": "unused"},
    {"type": "cloudflare", "id": "account"},
]


@pytest.mark.parametrize("providers", [IDPS[1:], IDPS[:2], IDPS + IDPS[:1], IDPS + IDPS[-1:]])
def test_access_requires_exactly_one_of_each_browser_provider(providers):
    with pytest.raises(SystemExit, match="identity provider"):
        runpy.run_path(str(PRODUCTION))["access_app"](
            "worker", "reviewer", "cli", providers, name="Verdict"
        )


def test_access_policy_is_restricted_to_one_worker_reviewer_and_cli():
    policy = runpy.run_path(str(PRODUCTION))["access_app"](
        "worker-id", "reader@example.test", "token-id", IDPS, name="Verdict"
    )
    assert policy["allowed_idps"] == ["account", "pin"]
    assert policy["session_duration"] == "730h"
    assert policy["auto_redirect_to_identity"] is False
    assert policy["destinations"] == [{"type": "worker", "worker_id": "worker-id"}]
    assert [(p["decision"], p["include"]) for p in policy["policies"]] == [
        ("allow", [{"email": {"email": "reader@example.test"}}]),
        ("non_identity", [{"service_token": {"token_id": "token-id"}}]),
    ]


def test_ci_token_policy_targets_the_dedicated_worker_only():
    provision = PRODUCTION.with_name("provision.py")
    policy = runpy.run_path(str(provision))["editor_policy"]("account", "worker", "editor")
    assert policy == {
        "effect": "allow",
        "permission_groups": [{"id": "editor"}],
        "resources": {
            "com.cloudflare.api.account.account": {"com.cloudflare.edge.worker.script.worker": "*"}
        },
    }


def test_client_enrollment_only_reports_policy_id_and_feeds_secret_on_stdin(monkeypatch, capfd):
    provision = runpy.run_path(str(PRODUCTION.with_name("provision.py")))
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
    policy = runpy.run_path(str(PRODUCTION))["access_app"](
        "worker-id", "reader@example.test", [], IDPS, name="Verdict", operator="operator-id"
    )
    assert [entry["name"] for entry in policy["policies"]] == ["Reviewer", "Operator"]


def test_production_access_selects_the_captured_id_for_each_named_client():
    production = runpy.run_path(str(PRODUCTION))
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


@pytest.mark.parametrize("target", ["production", "rehearsal"])
def test_access_readback_checks_browser_settings_in_any_provider_order(target, monkeypatch):
    production = runpy.run_path(str(PRODUCTION))
    ensure = production["ensure_access"]
    monkeypatch.setitem(ensure.__globals__, "result", lambda value: value)
    tokens = [
        {"name": name, "id": str(i), "client_id": str(i)}
        for i, name in enumerate(production["SERVICE_NAMES"][target])
    ]
    name = "Verdict" if target == "production" else "Verdict Rehearsal"
    app = production["access_app"](
        "worker",
        "reviewer",
        [t["id"] for t in tokens[:-1]],
        IDPS,
        name=name,
        operator=tokens[-1]["id"],
    )
    app.update(id="app", aud="aud", allowed_idps=["pin", "account"])

    class API:
        def get(self, path, **kwargs):
            return {
                "service_tokens": tokens,
                "identity_providers": IDPS,
                "apps": [app],
                "app": app,
                "policies": app["policies"],
            }[path.split("/")[-1]]

    def check():
        return ensure(
            API(), "account", target, "worker", "reviewer", False, ("0", "1"), staging=False
        )

    assert check()["audience"] == "aud"
    for field, stale in [
        ("session_duration", "24h"),
        ("auto_redirect_to_identity", True),
        ("allowed_idps", ["account"]),
    ]:
        with monkeypatch.context() as patch:
            patch.setitem(app, field, stale)
            with pytest.raises(SystemExit, match="Access"):
                check()


def test_worker_lookup_finds_dedicated_worker_on_second_page():
    import httpx

    def respond(request):
        page = request.url.params.get("page", "1")
        name = {"1": "other", "2": "verdict"}[page]
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": [{"name": name, "id": page}],
                "result_info": {"page": int(page), "per_page": 1, "total_count": 2},
            },
        )

    production = runpy.run_path(str(PRODUCTION))
    with httpx.Client(
        base_url="https://example.test", transport=httpx.MockTransport(respond)
    ) as api:
        assert production["owned_workers"](api, "/account")["verdict"] == "2"
