"""Safety and completion checks for the hosted synthetic smoke test."""

import runpy
from pathlib import Path

import httpx
import pytest

REMOTE_SMOKE = Path(__file__).resolve().parents[1] / "scripts" / "cloud-pilot-remote.py"


def test_hosted_smoke_accepts_only_the_pilot_origin():
    origin = runpy.run_path(str(REMOTE_SMOKE))["pilot_origin"]
    assert origin("https://verdict-pilot.example.workers.dev/") == (
        "https://verdict-pilot.example.workers.dev"
    )
    for invalid in (
        "http://verdict-pilot.example.workers.dev",
        "https://verdict.example.workers.dev",
        "https://verdict-pilot.example.workers.dev/r/test",
        "https://verdict-pilot.example.workers.dev@other.example",
    ):
        with pytest.raises(SystemExit):
            origin(invalid)


def test_hosted_smoke_requires_access_denial_including_assets():
    assert_private = runpy.run_path(str(REMOTE_SMOKE))["assert_private"]
    routes = []

    def protected(request):
        routes.append(request.url.path)
        return httpx.Response(403)

    with httpx.Client(
        base_url="https://verdict-pilot.example.workers.dev",
        transport=httpx.MockTransport(protected),
    ) as client:
        assert_private(client)
    assert set(routes) >= {"/", "/api/reviews", "/_verdict/verdict.js"}

    with (
        httpx.Client(
            base_url="https://verdict-pilot.example.workers.dev",
            transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        ) as client,
        pytest.raises(SystemExit, match="Anonymous"),
    ):
        assert_private(client)
