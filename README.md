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

Run the synthetic-only pilot with Wrangler on PATH. Use the Chrome executable
to exercise Feed, List, and review submission in an isolated browser profile.

```sh
uv run scripts/cloud-pilot-smoke.py --browser /path/to/chrome
```

The runner uses isolated Wrangler Access, D1, and R2 in a temporary directory.
It exercises anonymous denial, the bundled reviewer, open-first List ordering,
file replacement, reopen, wait, and cleanup of expired heartbeats. The driver
exports a fenced synthetic mini-format store with the Verdict CLI and loads it
into local D1/R2. It checks conflicts before staging, rejects a corrupt file,
and confirms an interrupted asset write leaves no published rows or staged
objects. It then snapshots D1 and the current R2 asset prefixes and uses the
Verdict CLI to verify and restore them into fresh mini directories. The round
trip checks exact review state, byte-identical files and SHA-256 hashes,
8- and 16-character IDs, and the next number after deleted reviews. A second
reverse restore includes new hosted state and a replaced attachment. The
fixture import and export routes are included only in the local Wrangler
rehearsal bundle. Omit `--browser` to run HTTP and migration checks without
starting Chrome.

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

For a scoped hosted parity check, pass `--parity <closed-synthetic-review-id>`
with the same dedicated CLI headers. It uses an existing acceptance fixture,
checks the Access role boundary, reopens and replaces the synthetic page while
the API waits, then closes it again. The local browser check exercises the
reviewer role's Feed, List, and submission controls.

### Offline store snapshots

Use the installed Verdict CLI. Both paths are explicit and the export and
restore targets must be new paths under existing directories. Keep the
snapshot outside the source store.

```sh
verdict export /path/to/fenced-store /path/to/snapshot.json --fenced
verdict verify /path/to/snapshot.json --sha256 "$snapshot_sha256"
verdict restore /path/to/snapshot.json /path/to/fresh-store --inactive --sha256 "$snapshot_sha256"
```

Stop the source writer and prevent it from restarting before export.
`--fenced` records the operator's confirmation. Keep the destination stopped
while restoring and checking it. The commands print JSON with the review count,
true number high-water mark and snapshot SHA-256. Record the export digest
separately and pass it to `verify` and `restore` to check the entire artifact.
Both commands always validate the file digests and review structure. The
snapshot contains review content in plaintext JSON with base64-encoded files.
Keep it in restricted storage and handle its transfer as review data.

The exporter reads the source files without initializing the store. Resolve
unfinished writes, unnumbered legacy reviews, missing counters and path
conflicts before retrying. The mini indexes waiters by PID. A snapshot with
multiple waiters for one PID is refused so none are silently dropped.
Restore preserves the full saved review state and writes the original
`last-number`, including a tail of deleted numbers. On macOS and Linux the
CLI publishes the verified staging directory atomically and refuses existing
destinations, including empty directories. Export likewise refuses to replace
an existing artifact. If an interrupted command left only a private
`.verdict-export-*` or `.verdict-restore-*` sibling, confirm its process
has exited, remove that staging directory, and retry. If the final target
exists, verify it before use or choose a new destination. The commands load
the snapshot into memory and budget staged disk writes to retain 2 GiB free.

### Proposed production cutover and rollback

Production still uses the mini. Obtain approval for the transfer and the
maintenance window before reading or copying real review content for migration.
Confirm the destination and permissions, test the access method from both Macs,
measure a representative wait workload, and agree on asset retention for
superseded revisions. The Worker polls D1 during long waits and retains prior
asset prefixes after file replacement so an in-flight read can finish. Before
scheduling the switch, approve the exact production importer and exporter
and their scoped D1/R2 read and write permissions. Check the largest
attachment, total snapshot, available memory and disk, R2 listing/readback
and D1 transaction limits against representative sizes in the approved
environment. Rehearse provider-side timeout and ambiguous commit recovery,
confirm the hosted write fence and access denial, and agree on the pilot
rollout and rollback criteria. The Wrangler rehearsal uses local bindings
and test Access identity. Hosted state transfer and production maintenance
require separate approval.

1. Keep cloud production writes disabled. Pause publishers and review
   submissions, stop the mini writer, and confirm old write requests fail
   independently from both Macs. Prevent automatic restart during the window.
   Record the freeze time, source count, statuses, highest allocated review
   number, and verified snapshot digest. Preserve the fenced mini
   state as a rollback checkpoint.
2. Stage assets under a fresh import prefix and read back their hashes before
   exposing rows. Commit rows and the number high-water mark in D1 after
   confirming the destination has no colliding IDs or review numbers. If an
   import attempt fails, resolve any ambiguous commit against the destination
   before removing staged assets or retrying. Stop on a conflict. Never
   overwrite a conflicting review to get through cutover.
3. While clients are still paused, compare the complete source and destination
   manifests. Check open, done, and closed links and attachment bytes through
   the reviewer access path. Old mini-hosted links keep their original origin
   in existing messages. Provide the hosted index and remapped links containing
   the same review IDs. Keep old writes fenced even if a read-only redirect is
   later deployed. Change the CLI origin from both Macs and explicitly re-arm
   outstanding wakes against the hosted origin. Confirm reviewer access and
   CLI reachability from both Macs before allowing hosted production writes.
4. If verification fails before the first hosted production write, keep hosted
   writes disabled, put client and wake routing back on the mini, and resume
   the fenced mini from its checkpoint. If the hosted service has accepted any
   production writes, fence it and capture a new verified checkpoint first.
   Restore that checkpoint into a separate inactive mini state directory and
   compare every ID, status, answer, attachment checksum, and the number
   high-water mark before resuming the mini. If hosted state is unavailable
   or the reverse check fails, keep the write freeze and report the missing
   interval. Resuming the old checkpoint after hosted writes requires an
   explicit data-loss decision.
