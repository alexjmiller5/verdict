# Verdict

Review pages an agent publishes and a person answers in the browser.

Bookmark the server root to see every review: open reviews appear oldest first, followed by finished reviews in muted text. Stable review numbers appear in the list and CLI output. Each review links back to the list.

An agent that needs decisions, feedback on a design, or a look at screenshots
writes an HTML or Markdown page, publishes it with one command, and sends the
link. The reviewer opens it on any device, picks answers, pins notes to any
part of the page and presses Done; untouched items stay unanswered. The agent
reads the answers back as JSON.
Any agent that can run a shell command can use it.

```sh
verdict publish ./review/ --title "Finance categories" --task 42   # prints the link
verdict publish notes.md   # Markdown works too (or - for stdin); each ## heading is a card
verdict update <id> notes.md   # replace the page on the same link; answers and notes stay
verdict wait <id>          # blocks until Done, prints answers as JSON (exit 3 on timeout)
verdict show <id>          # the current state, any time
verdict close <id>         # answers consumed, review retained
verdict list               # open and done reviews, stale ones flagged
verdict gc                 # remove dead waiters, kill orphan waits, list stale reviews
```

The page contract is three attributes: `data-item="id"` marks something to
answer, `data-choices="a|b|c"` (with `data-default`) makes it a pick-one,
`data-input` makes it free text. Everything else is still annotatable in
comment mode (Ctrl+Option+C toggles it). Images next to `index.html` are published with it.

## Install

The flake ships the package, a nix-darwin module for the server and a
home-manager module for the CLI:

```nix
# the server's machine (nix-darwin)
services.verdict = {
  enable = true;
  user = "me";
  bind = "<tailnet ip>";                       # a private interface, never 0.0.0.0
  port = 7071;
  label = "com.example.verdict";
};

# every machine whose agents publish, the server's included (home-manager)
programs.verdict = {
  enable = true;
  url = "http://host.example.ts.net:7071";     # exported as VERDICT_URL
};
```

The client module puts only the `verdict` command on PATH and exports
`VERDICT_URL` both as a session variable and from `.zshenv`, so shells that
inherit an older environment (terminal multiplexer panes, ssh commands) see
it too. Without the module a client needs only `VERDICT_URL` and the package
on PATH. The server has no authentication; its privacy is the network
interface it binds to.

Configuration is `VERDICT_*` environment variables: `VERDICT_URL` (client),
`VERDICT_BIND`, `VERDICT_PORT`, `VERDICT_STATE_DIR` (server),
`VERDICT_STALE_DAYS` (7). Closed reviews are retained. The CLI still sends
`VERDICT_PURGE_DAYS` for compatibility with older servers.

See [AGENTS.md](AGENTS.md) for the architecture, page contract and API.

## Local Cloudflare pilot

Run the synthetic-only pilot with Wrangler and the installed Verdict CLI on
PATH. Use the Chrome executable to exercise the real standalone reviewer in
an isolated browser profile.

```sh
uv run scripts/cloud-pilot-smoke.py --browser /path/to/chrome
```

The runner builds the browser asset module in a temporary directory and uses
Wrangler's local Access simulation, D1 and R2. It verifies denied anonymous
requests and the publish, submit, wait, show and close round trip. The pilot
Worker exposes a deliberately small review API and accepts requests only in
the local pilot configuration with a matching Access audience.

For a hosted pilot, use Verdict-owned resources and scoped deploy, browser
and CLI identities. Prove those identities, denial through alternative
hostnames, and the live synthetic round trip before proposing a data cutover.

### Hosted synthetic pilot

`scripts/cf-pilot.py` inspects the dedicated Worker, private R2 bucket and D1
database by default. Its `--apply` option uses an operator credential to
initialize those resources and the pilot schema. The initial Worker returns
403 and its production and preview URLs are disabled.

The manual **Deploy isolated Verdict pilot** workflow uses a Verdict-owned
Cloudflare **Editor** account token scoped to the existing `verdict-pilot`
Worker. Project bootstrap provisions the scoped Editor token and the test
CLI credential, and stores them with the verified reviewer identity in the
Verdict vault. The deployment requires `VERDICT_PILOT_D1_ID` as a
repository variable. Keep `VERDICT_PILOT_ENABLED` unset until the Worker-level
Access policy is installed. With the reviewer resolved in the environment,
`scripts/cf-pilot.py --access <service-token-id>` configures that policy for
the dedicated CLI credential. Activation also needs
`VERDICT_PILOT_ACCESS_AUDIENCE`, `VERDICT_PILOT_ACCESS_ISSUER`, and
`VERDICT_PILOT_CLI_CLIENT_ID`. Preview URLs
stay disabled. Use `VERDICT_PROXY_HEADERS` for optional JSON HTTP headers on
the CLI; supply credentials at runtime from the caller's secure storage.

Once the isolated pilot is deployed behind Access, run
`uv run scripts/cloud-pilot-remote.py <pilot-origin>` with the dedicated CLI
headers loaded. Submit the printed synthetic review through the browser, then
run the same command with `--verify <review-id>`. The verifier checks anonymous
and role-based denial, the browser's saved answer, and CLI closure.
