import json
import subprocess

import pytest


def test_rejects_duplicate_extra_or_unsafe_credential_fields():
    from verdict.macos_credentials import parse_headers

    for raw in (
        b'{"CF-Access-Client-Id":"a","CF-Access-Client-Id":"b","CF-Access-Client-Secret":"c"}',
        b'{"CF-Access-Client-Id":"a","CF-Access-Client-Secret":"b","X-Other":"c"}',
        b'{"CF-Access-Client-Id":"a","CF-Access-Client-Secret":"b\\nunsafe"}',
        b'{"CF-Access-Client-Id":"a","CF-Access-Client-Secret":45}',
        b'{"CF-Access-Client-Id":"a","CF-Access-Client-Secret":""}',
    ):
        with pytest.raises(ValueError):
            parse_headers(raw)


def test_keychain_enrollment_sends_credential_only_via_security_stdin(monkeypatch):
    from verdict import macos_credentials as credentials

    data = {
        "CF-Access-Client-Id": "synthetic.access",
        "CF-Access-Client-Secret": "synthetic-marker",
    }
    payload = json.dumps(data, separators=(",", ":")).encode()
    calls = []

    def security(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[1] == "login-keychain":
            return subprocess.CompletedProcess(argv, 0, b'"/keychain/test login.keychain-db"\n')
        if argv[1] == "find-generic-password":
            return subprocess.CompletedProcess(argv, 0, payload + b"\n")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(credentials.subprocess, "run", security)
    assert credentials.keychain("enroll", payload, account="test-fixture") == b""
    assert credentials.keychain("read", b"", account="test-fixture") == payload
    mint, options = next((argv, options) for argv, options in calls if argv[1] == "-i")
    assert mint == ["/usr/bin/security", "-i"]
    assert payload.hex().encode() in options["input"]
    assert options["stdout"] == options["stderr"] == subprocess.DEVNULL
    assert all("synthetic-marker" not in argument for argv, _ in calls for argument in argv)


def test_invalid_pipe_input_fails_before_launch_and_redacts_output(monkeypatch, capsys):
    import os
    import sys

    from verdict import macos_credentials as credentials

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        credentials, "bridge", lambda *args: pytest.fail("invalid input reached the native job")
    )
    reader, writer = os.pipe()
    with os.fdopen(writer, "wb") as stream:
        stream.write(b"synthetic secret on invalid stdin")
    with os.fdopen(reader) as stream:
        monkeypatch.setattr(sys, "stdin", stream)
        assert credentials.run("enroll") == 1
    assert capsys.readouterr() == ("", credentials.ERROR + "\n")


def test_read_refuses_output_to_a_regular_file(monkeypatch, tmp_path, capsys):
    import sys

    from verdict import macos_credentials as credentials

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        credentials, "bridge", lambda *args: pytest.fail("non-pipe read reached the native job")
    )
    output = tmp_path / "stdout"
    with output.open("w") as stream, monkeypatch.context() as context:
        context.setattr(sys, "stdout", stream)
        assert credentials.run("read") == 1
    assert not output.read_bytes()
    assert capsys.readouterr().err == credentials.ERROR + "\n"
