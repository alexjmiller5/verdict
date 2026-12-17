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
answer, `data-choices="a|b|c"` (with `data-default`) makes it a pick-one
(add `data-multiple` for pick-any, with several `|`-separated defaults),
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

For protected origins, set `programs.verdict.proxyHeadersCommand` to an argv
list, for example `[ "/path/to/credential-helper" "headers" ]`. The module
exports the same JSON argv in its session variables and `.zshenv`. Outside
Home Manager the equivalent configuration is:

```sh
export VERDICT_URL='https://verdict.example.test'
export VERDICT_PROXY_HEADERS_COMMAND='["/path/to/credential-helper","headers"]'
```

Verdict executes the argv directly once per CLI invocation that uses HTTP.
For `verdict wait`, the same headers cover each heartbeat and long poll.
The command has five seconds to return a nonempty JSON object of header names
and string values on stdout. An execution error, timeout, or invalid output
stops the CLI before any HTTP request. Verdict discards the helper's stderr
and keeps its output in memory. An explicitly set `VERDICT_PROXY_HEADERS`
JSON object takes precedence, including `{}`.

For an `agent-wake` job that runs `verdict wait`, carry the two non-secret
variables shown above through the job's environment, including the exact
JSON string in `VERDICT_PROXY_HEADERS_COMMAND`. Keep only executable paths
and non-secret arguments there. Leave `VERDICT_PROXY_HEADERS` unset in the
job so the helper can resolve credentials in the job's own execution context.

### macOS client credentials

Enroll the device's two Access header values into its login Keychain by
passing the JSON directly from the authorized mint to
`verdict macos-credentials enroll` on that Mac. For example, use the
installed `/absolute/path/to/verdict macos-credentials enroll` as the
recipient command in the enrollment instructions below. The helper accepts
input only through a pipe and stores it under service
`com.verdict.proxy-headers`, account `access`. It verifies enrollment by
reading back the item. A different credential already in that item must be
removed in the native Keychain before re-enrolling.

Use this Home Manager setting for retrieval:

```nix
programs.verdict.proxyHeadersCommand = [
  "${lib.getExe' config.programs.verdict.package "verdict"}"
  "macos-credentials"
  "read"
];
```

For a wake job, the equivalent non-secret value is
`VERDICT_PROXY_HEADERS_COMMAND='["/absolute/path/to/verdict","macos-credentials","read"]'`.
Carry the same `VERDICT_URL` and leave direct `VERDICT_PROXY_HEADERS` unset.
The helper starts a short-lived Aqua job, so the Mac needs an active login
session with its login Keychain available. Native and SSH-started callers
use the same interface. The read command writes only to a pipe, as supplied
by Verdict's command runner. To check retrieval without displaying values:

```sh
verdict macos-credentials read | python3 -c 'import json, sys; assert json.load(sys.stdin); print("Verdict credentials readable")'
```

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
the dedicated CLI credential. Pilot, rehearsal and production all require
one Cloudflare account provider and one email one-time PIN provider. The
named reviewer can choose either method, with automatic redirect disabled
and a 730-hour app session. CLI and operator roles use service tokens.

Pilot activation also needs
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

### Prepare the Cloudflare destination

The production Worker uses its own D1 and private R2 bucket. The rehearsal
uses the same code with a different Worker, Access app, database, bucket and
service tokens. The hosted pilot remains independent. The production
application starts fenced in D1. Deployment and redeployment leave the fence
state intact. Preview URLs stay disabled.

1. With the provisioning credential in `CLOUDFLARE_API_TOKEN`, run
   `just cloud rehearsal prepare` and `just cloud production prepare`.
   Each Worker starts with a rejecting placeholder and a disabled public URL.
2. Run project bootstrap for the scoped CI deployment token and the operator
   and rehearsal Access credentials. With the verified reviewer in
   `VERDICT_REVIEWER`, run `just cloud production stage-access` to attach
   Access while the production URL is disabled. It admits the named reviewer
   and adds the migration operator when that role exists.
3. Verify each client's native credential recipient in the context that
   will use it, then independently mint its token. The command starts the
   recipient and sends the Access credential JSON only to its stdin. The
   recipient must read it in memory, store it securely, and return success.
   Its stdout and stderr are discarded. The command prints just the intended
   label, the policy's token ID and the recipient's exit status as a
   `delivered` boolean. Minting refuses an existing token with the same role.

   ```sh
   uv run scripts/provision.py --client mini -- /absolute/path/to/verdict macos-credentials enroll
   uv run scripts/provision.py --client laptop -- /absolute/path/to/verdict macos-credentials enroll
   ```

   Run each command on its corresponding Mac using its installed Verdict
   path. The intended labels are `Verdict Mini CLI` and `Verdict Laptop CLI`.
   Keep each successful `token_id` as policy metadata. If delivery fails,
   resolve the reported token ID before retrying. Never send credentials
   through a terminal transcript or save them in the CI/operator vault fields.
4. With `VERDICT_REVIEWER` resolved from the verified reviewer identity and
   `CLOUDFLARE_API_TOKEN` set to the provisioning credential, run
   `uv run scripts/cf-production.py rehearsal access --set-ci-vars`.
   Compare the protected Worker and token roles, set
   `gh variable set VERDICT_REHEARSAL_ENABLED --body true`, and dispatch
   `gh workflow run deploy-cloud.yml -f target=rehearsal`. Verify the workflow
   result and `just cloud rehearsal check` before testing the live rehearsal.
5. With the rehearsal credentials in `VERDICT_OPERATOR_HEADERS` and
   `VERDICT_PROXY_HEADERS`, run
   `uv run scripts/cloud-production-smoke.py --rehearsal-origin "$rehearsal_origin"`.
   This exercises the real D1 and R2 bindings with synthetic data and
   checks responses lost after file, row and finish commits. The rehearsal
   starts empty and ends fenced with its synthetic checkpoint. The runner
   refuses origins outside the dedicated rehearsal Worker.
6. After the rehearsal passes and both clients are enrolled, configure
   Access using the recorded policy IDs, then deploy with
   `VERDICT_PRODUCTION_ENABLED` set. The two ID environment variables can
   also be supplied as `--mini-token-id` and `--laptop-token-id`.

   ```sh
   export VERDICT_PRODUCTION_MINI_TOKEN_ID="$mini_token_id"
   export VERDICT_PRODUCTION_LAPTOP_TOKEN_ID="$laptop_token_id"
   uv run scripts/cf-production.py production access --set-ci-vars
   gh variable set VERDICT_PRODUCTION_ENABLED --body true
   gh workflow run deploy-cloud.yml -f target=production
   just cloud production check
   ```

   Verify the deployment and confirm the Access operator reports
   `mode=empty`, `count=0`, `lastNumber=0`. Both clients must be denied the
   operator endpoints. Check anonymous denial on the Worker origin before any
   source transfer. The app validates the Access assertion and role.
   Reviewers and clients have distinct application routes. Neither CI nor
   clients receive account-wide D1 or R2 access.

### Production cutover and rollback

The transfer commands accept the snapshot checked by the installed offline
CLI. Load `VERDICT_OPERATOR_HEADERS` from the operator's secure credential
source as a JSON map of Access headers. Use the HTTPS origin verified above.
Each request sends at most one attachment or review, up to 1 MiB, with up to
128 attachments per imported review. Validate these bounds before sending any
bytes. A row is imported only after its complete manifest matches the staged
objects. The target admits exactly one snapshot digest and only into an empty
database, number sequence and bucket. Retrying an ambiguous request keeps
the same digest and keys. Conflicting IDs, numbers or bytes abort the run.
Leave any staged data fenced while investigating. No repair requires deleting
or replacing the source checkpoint.

1. Pause publishers and review submissions, stop the mini writer, and prevent
   automatic restart. Verify that the old endpoint can no longer write from
   either Mac. Export and verify the fenced mini snapshot. Keep the mini state
   and the snapshot as rollback checkpoints. Record the freeze time, digest,
   review and asset counts, statuses, and last allocated number.
2. With production clients still paused and writes fenced, import and confirm
   readback. The importer does not print review content. It compares every
   review, attachment byte and checksum, and the original number high-water.

   ```sh
   uv run scripts/cloud-migrate.py "$origin" status
   uv run scripts/cloud-migrate.py "$origin" import "$snapshot" --sha256 "$snapshot_sha256"
   uv run scripts/cloud-migrate.py "$origin" verify "$snapshot" --sha256 "$snapshot_sha256"
   ```

3. Verify open, done and closed links and attachment bytes through reviewer
   Access. Existing links use the old origin. Remap those links to the hosted
   origin while preserving the IDs. Set both Macs' client origin and re-arm
   outstanding wakes for the new origin. Prove reviewer and both independent
   client identities can read before allowing hosted writes. Only after the
   mini has been fenced and client routing and readback are verified, run:

   ```sh
   uv run scripts/cloud-migrate.py "$origin" activate "$snapshot" --sha256 "$snapshot_sha256"
   ```

   Activation checks the full checkpoint again and uses its fence epoch.
   Every ordinary D1 mutation checks its admitted epoch at commit, so an old
   request cannot start writing again after a fence-and-reactivate cycle.
4. If verification fails before the first hosted write, keep hosted writes
   fenced, route clients and wakes back to the mini and resume the mini
   checkpoint. If hosted writes were accepted, fence the Worker and capture
   its current checkpoint before changing routes:

   ```sh
   uv run scripts/cloud-migrate.py "$origin" fence
   uv run scripts/cloud-migrate.py "$origin" export "$rollback_snapshot"
   verdict verify "$rollback_snapshot" --sha256 "$rollback_sha256"
   verdict restore "$rollback_snapshot" "$fresh_mini_store" --inactive --sha256 "$rollback_sha256"
   ```

   Use the digest printed by cloud export for `rollback_sha256`. Export
   checks that the fence epoch stays fixed while reading. Verify the restored
   directory before starting the mini. If cloud export or restoration fails,
   keep the write freeze and identify the missing interval. Resuming the old
   checkpoint after hosted writes requires an explicit data-loss decision.
