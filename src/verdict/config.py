"""Settings from the environment (VERDICT_*), resolved when a command starts."""

import json
import os
import re
import subprocess
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

APP = "verdict"
PROXY_HEADERS_COMMAND_TIMEOUT = 5


def default_state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / APP


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="VERDICT_")

    # client side: where the agent's CLI sends reviews
    url: str = "http://127.0.0.1:7071"
    proxy_headers: dict[str, str] = Field(default_factory=dict, repr=False)
    # Delay argv parsing until a client needs it, so an explicit direct map takes precedence.
    proxy_headers_command: str | None = Field(default=None, repr=False)
    # a shell command `publish` runs after publishing, with VERDICT_REVIEW_ID and
    # VERDICT_REVIEW_URL set (e.g. something that wakes the agent on Done)
    publish_hook: str | None = None
    # server side
    bind: str = "127.0.0.1"
    port: int = Field(default=7071, ge=1, le=65535)
    state_dir: Path = Field(default_factory=default_state_dir)
    # lifecycle (also the CLI defaults)
    stale_days: int = 7
    purge_days: int = 30

    def request_headers(self) -> dict[str, str]:
        if "proxy_headers" in self.model_fields_set or self.proxy_headers_command is None:
            return self.proxy_headers
        try:
            argv = json.loads(self.proxy_headers_command)
            if not (
                isinstance(argv, list)
                and argv
                and all(isinstance(arg, str) for arg in argv)
                and argv[0]
            ):
                raise ValueError
            output = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=PROXY_HEADERS_COMMAND_TIMEOUT,
                check=True,
            ).stdout
            headers = json.loads(output)
            if (
                not isinstance(headers, dict)
                or not headers
                or any(
                    not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                    or not isinstance(value, str)
                    or value.strip(" \t") != value
                    or not re.fullmatch(r"[\t -~]*", value)
                    for name, value in headers.items()
                )
            ):
                raise ValueError
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            raise SystemExit("verdict: proxy headers command failed") from None
        return headers
