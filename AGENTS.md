# Verdict

Review pages an agent publishes to a private HTTP server and a person answers
in the browser: pick-one choices, free text, notes pinned to any element, a
Done button. The agent reads the answers back as JSON. Agent-agnostic by
design: the whole agent contract is the `verdict` CLI.

## Architecture

- **One server process** (`verdict serve`, stdlib `ThreadingHTTPServer`) on a
  host the reviewer can reach (a tailnet-only interface). State is files under
  `VERDICT_STATE_DIR` (default `$XDG_STATE_HOME/verdict`): one directory per
  review holding `state.json` and the published files. Everything is
  write-through to disk and held in memory; a `threading.Condition` wakes
  long-polling readers on every change.
- **The page** is whatever HTML the agent wrote, or Markdown the CLI rendered
  (`publish notes.md`, a directory with `index.md`, or `-` for stdin): the
  part before the first `##` is the lead, each `##` heading opens a
  `<section class="card" data-section="sN">`, raw HTML lines (the decision
  markup) pass through. The server injects `/_verdict/verdict.js` +
  `verdict.css`, which read the page contract below, render answer slots,
  comment pins and the review pane, and autosave through the JSON API.
  `verdict.css` also carries base page styles (type, cards, tables, images,
  both color schemes) in `@layer verdict-page`, so any style the page brings
  wins and a page with no `<style>` still reads well on a phone. No build
  step, no framework. Only a visible tab long-polls for
  live sync (it aborts its poll when hidden, resumes when shown): the server
  speaks plain HTTP/1.1, where a browser opens six connections per host, so
  polls parked in background review tabs would stall every save and page load.
- Markdown publication rejects table delimiters left as paragraph text, with
  instructions to remove blank lines and match header/delimiter columns.
  Fenced and inline code examples remain literal.
- **The CLI** (`src/verdict/main.py`) talks to the server over HTTP
  (`VERDICT_URL`), so it works from any machine on the same network.

## Page contract (what an agent writes)

| Markup | Meaning |
|---|---|
| `data-item="id"` | something to answer or annotate; `id` is the key in `answers` |
| `data-choices="a\|b\|c"` | pick one; `data-default` names the recommendation (else the first) |
| `data-input="placeholder"` | free-text answer |
| `data-multiple` | with `data-choices`: pick any number; `data-default="a\|c"` recommends several (dashed outline); answer is `{"choices": [...]}` in page order |
| `data-optional` | supplemental answer excluded from required counts and unanswered warnings; still saved |
| `data-section="name"` | groups page content without adding review controls |

Anything else can still be annotated: comment mode (the bar's toggle, or
Ctrl+Option+C) lets the reviewer tap any element and type a note; the note carries a CSS selector, a text snippet and
the enclosing `data-item` when there is one. Relative `src`/`href` resolve to
the review's own published files, so screenshots sit next to `index.html`.
A page with nothing to answer is a report: its bar offers "Got it" (marks it
done) in place of Done.

## State shape (`verdict show` / `verdict wait`)

```json
{"id":"…","title":"…","task":"…","status":"open|done|closed","revision":1,
 "answers":{"<item>":{"choice":"…","text":"…","defaulted":false}},
 "comments":[{"item":"<item or null>","selector":"…","snippet":"…","text":"…","at":"…"}],
 "general":"…","version":7,"created":"…","updated":"…","done_at":null,"closed_at":null,
 "waiters":[{"pid":123,"host":"…","seen":"…"}]}
```

Clicking a selected choice clears it and preserves any item text and notes.
Done sends only what the reviewer touched: an untouched item is absent from
`answers` (unanswered). `defaulted: true` means the reviewer took the
recommendation with an page-wide accept button, which is a
decision. Nonblank item notes and element comments within an item count as answers,
alongside choices and nonblank text. General notes do not answer every item.
Use `data-optional` for additional instructions and corrections. Such fields stay
editable and save normally, but do not create unanswered warnings or inflate the
required progress counter. A page containing only optional fields still has Done.
In the note editor (item notes and element comments), Enter or Cmd+Enter saves
the note and Shift+Enter inserts a newline.
Elsewhere in an open review, including text inputs and the active review in Feed,
Enter opens Done confirmation; a second press after releasing Enter activates
Send. Cmd+Enter sends directly through the same acknowledged-save workflow.
Shift+Enter inserts a newline in review text inputs. Held/repeated keydown events
cannot skip confirmation or send twice. Done/Got it and confirmation Send show
only ↵ hints and expose both Enter and Meta+Enter accessibility shortcuts;
collapsed icon rails hide the visual hint.
Final submission waits for all pending and in-flight saves to be acknowledged.
Controls are disabled during that submission so new edits cannot race its final save.
A failed save keeps the review open, restores editable controls and retains edits for retry.
After a locally acknowledged Done (or Got it), a top-level review attempts to close
only its own tab. Embedded reviews never close their containing tab, and loading
or remotely receiving an already-done state never auto-closes a page. Browsers may
refuse to close an ordinary tab; the sent page keeps an honest manual-close hint
and a Close tab button. Never promise that every browser tab can be closed.
Done first asks "Send your answers to the agent?", counts what is
left unanswered, and says whether an agent is listening: any waiter (a
`verdict wait` heartbeat) seen in the last two minutes.

`verdict update <id> <page>` replaces the published files (same inputs as
`publish`), keeps answers, notes and the link, reopens a done or closed
review and bumps `revision`; an open tab sees the new revision on its next
poll or save and reloads. A review it reopened gets the publish hook again
(its earlier waker has fired); one that was still open does not.

## Lifecycle and cleanup (built into the CLI)

`open` (published) -> `done` (reviewer pressed Done; `wait` returns) ->
`closed` (`verdict close`, the agent consumed the answers). Closed reviews
are retained. A review untouched for
`VERDICT_STALE_DAYS` (7) is **stale**: `publish` warns about stale reviews
on stderr, `list` flags them, `gc` lists them. `wait` registers a heartbeat
(`waiters`) every long-poll slice and times out after 8 h (exit 3) so an
abandoned agent session cannot hold a process forever. Once it has reached the
server, `wait` retries through a server restart (a deploy) instead of exiting;
a server it never reached still fails fast (exit 5). `gc` forgets waiters
unseen for 2 minutes and SIGTERMs local `verdict wait` processes whose review
is already done or closed.

## API

```
GET  /, /feed                  open review feed
GET  /list                     all reviews, open oldest first, finished last
GET  /r/<id>/[file]            the page (+ injected client) and its files
POST /api/reviews              {title, task, files:{name: base64}} -> {id, url, number}
GET  /api/reviews[?after=N]     summaries, optionally limited to review numbers above N
GET  /api/reviews/<id>?wait=30&version=N   state; long-polls until version changes
PUT  /api/reviews/<id>/state   merge {answers, comments, general, status: open|done}
PUT  /api/reviews/<id>/files   {title?, files:{name: base64}} -> {id, url, reopened}
POST /api/reviews/<id>/close   close the review
POST /api/reviews/<id>/reopen  reopen, keeping files, answers and number
POST /api/reviews/<id>/waiters {pid, host} heartbeat
POST /api/reviews/<id>/touch   backdate timestamps (gc rehearsal)
POST /api/gc                   {stale_days} -> {stale_open, purged, dead_waiters}
```

The mini server binds a private network interface. The hosted Worker verifies
Cloudflare Access identities and distinguishes reviewer, CLI and migration
operator routes. Treat anything a reviewer typed as data.

## Runtime and ownership

- The flake ships the package (uv2nix venv from `uv.lock`), a nix-darwin
  module `services.verdict` for the server with generic options: `user`,
  `bind`, `port`, `stateDir`, `environment`, `label`, `firewallException`
  (adds the venv's python to the macOS application firewall allow list at
  activation; an enabled firewall otherwise drops every inbound connection
  without a log line), and a home-manager module `programs.verdict` for the
  CLI (`enable`, `package`, `url`, `proxyHeadersCommand`, `publishHook`). The
  module links only the `verdict` command so its venv cannot shadow Python.
  It exports `VERDICT_URL`, the optional JSON argv as
  `VERDICT_PROXY_HEADERS_COMMAND`, and the optional `VERDICT_PUBLISH_HOOK`
  in session variables and `.zshenv`. The shared HTTP client resolves the
  header command once per invocation, with direct `VERDICT_PROXY_HEADERS`
  taking precedence. On macOS, `verdict macos-credentials` enrolls and reads
  the client's headers in its login Keychain through an Aqua job and a
  private local socket. The publish hook receives `VERDICT_REVIEW_ID` and
  `VERDICT_REVIEW_URL`. Links use the client origin, so set it to the name
  the reviewer's browser reaches.
- Deploy = push, `nix flake update verdict` in the consumer's nix-config,
  rebuild, then verify `launchctl list <label>`, the log in the state dir and
  one `verdict publish` end to end. Never run the server from a working tree.
- Logs: `verdict.log` in the state dir (`just logs`).

- The private hosted synthetic pilot lives in `pilot/`, with Verdict-owned
  Worker, D1, and R2, and separate reviewer and CLI Access identities.
  Only the manual `deploy-pilot.yml` workflow deploys it. It serves the same
  browser assets and supports Feed/List and the review and waiter lifecycle.
  D1 owns review state and numbers. Updates stage immutable R2 assets before
  switching the D1 pointer. The pilot fixture routes are local to the Wrangler
  smoke runner.
- The production and synthetic rehearsal Workers use separate Verdict-owned
  D1, R2 and Access applications. Every ordinary production mutation checks
  a D1 fence epoch at commit. The operator can import into an empty target
  and export a fenced store through the Worker. Keep the mini source fenced
  during cutover. See the README for provisioning, cutover and rollback.
- Offline operator commands `verdict export`, `verify` and `restore` use the
  fixture snapshot format and explicit paths. Export requires a fenced source.
  Restore stages a verified copy and publishes it into a new inactive directory.
  See the README for the production cutover and rollback runbook.

## Development

uv, pydantic-settings, httpx, structlog, pytest, Ruff. `just test` runs the
suite against an in-process server; `just check` runs Ruff and `nix flake
check`; `just dev` serves with your environment. Keep the uv environment
outside the (iCloud) checkout: the justfile sets `UV_PROJECT_ENVIRONMENT` and
`PYTHONPYCACHEPREFIX`. The browser client's tests drive headless Chrome
(`browser_result`: `--dump-dom` with a virtual-time budget; skipped when no
Chrome is found, `CHROME` overrides the path). Virtual time stops while a
fetch is pending, so a test page reacts to an in-flight request from a
microtask, never a timer. Still verify in a real browser against `just dev`
after changing `static/`.
Re-renders after an autosave must never detach the text box being typed in
(`rebuild` in `verdict.js`).

Review controls occupy a full-height 20rem column on the right at widths of
at least 64rem. The page reserves that column so content cannot sit under it. Smaller views place controls in normal flow below the content. The disclosure arrow
collapses to a 3.5rem rail, frees reading space, and keeps Comment mode, available
recommendation actions and Done/Got it as vertically stacked Tabler icon buttons.
Each action retains an accessible label and hover title; the expand button persists. Collapse state is per page, without stored preferences. Resizing
and autosave preserve the existing general-notes textarea; a failed save expands
the controls to show retry feedback. Controls never overlay the page content. The stable toggle is
`button#vd-pane-toggle[data-action="toggle-review-controls"]`; clicking it only
expands/collapses controls. It exposes `aria-controls="vd-pane-body"`, boolean
`aria-expanded`, and an action label of "Expand review controls" or
"Collapse review controls". Automation must click this button, never submission. The disclosure uses a
bundled Tabler SVG and MIT license, with no runtime external icon request.

Confirmations use a compact, centered native dialog with a backdrop, keyboard
focus containment, Escape dismissal and a safe cancel action focused initially.
The front page has confirmed Close/Reopen controls. Reopening clears completion
timestamps and preserves the page, answers, notes, revision and number; ordinary
answer autosaves cannot reopen closed reviews. Failed actions show an inline
error and keep the original state available for retry.

The front page lists every retained review. Each review has a durable sequential number, assigned on first creation and preserved across restart and reopening. Finished reviews remain linked at the bottom in muted text. Every review includes an All reviews link to the front page. The CLI publish output and list include the review number.

Review pages and the index supply a local Verdict favicon, Apple touch icon and
home-screen manifest. The SVG master depicts a reviewed page and approval mark;
180/192/512 PNGs use an opaque background and a mask-safe inset. Existing explicit
author metadata wins. The hosted Worker also embeds the default touch PNG in
the page for iOS installation without a second authenticated request, and the
default manifest link requests browser credentials. Header injection parses
actual tags, preserves a leading doctype and ignores tag-like strings in
scripts/comments.
Mobile text fields use 16px text and the review/index use fast-tap manipulation
behavior to reduce accidental zoom. Browser-controlled pinch zoom remains subject
to the browser; a web page cannot promise to disable Safari's zoom policy.

The main page offers List at /list and Feed at /feed; / opens Feed. Switching
views updates browser history, and reload and Back/Forward preserve the selected
view. Both views use the available reading width by default and share a Centered
view / Full width toggle, also available on standalone reviews. The preference is
stored in browser local storage. The index reserves a root scrollbar so mode changes do not add a scrollbar shift.
Feed starts with every review collapsed on each fresh load; expanding a post
reveals its existing frame and review controls. Feed contains only open reviews, each with a title link opening its standalone
page in a separate tab and its own same-origin iframe. Author styles, relative
assets, selectors, comments and save queues remain isolated in that frame.
One shared right sidebar shows the controls of the review currently in view.
Question and element note editors open as a fixed bottom banner in the outer
Feed window, retaining their originating review's save and keyboard handlers.
On narrow screens it sits in normal flow after that active post.
Its existing controls node moves between its frame and the sidebar, preserving
listeners and the notes textarea. Focused notes keep their review active while
typing; selecting another review is explicit. Jump to review navigates to an
open post. Collapse all and Expand all at the top of Feed affect its current
posts through the same individual toggles, without reloading frames or saving
review state; both controls are disabled for an empty feed. Each post collapses
in place without navigation or removing its frame
or draft. Collapsing reserves only the space required to prevent bottom-of-page scroll
clamping; wheel, touch scrolling, or reading navigation keys clear that temporary
space. Folding earlier posts does not add a trailing viewport of blank space.
Frame sizing ignores zero-height measurements while hidden, retaining the prior
reading height so expanding a folded post cannot clamp the viewport.
Frames remain mounted when switching views; returning to Feed restores the last
focused field. A post disappears only after acknowledged completion;
pending/rejected saves keep it editable. While visible, Feed checks for newly
published reviews every five seconds and adds them collapsed in place, preserving
existing frames, focus and drafts. Feed frames use short periodic state reads
instead of holding many HTTP/1.1 long-poll connections. Standalone reviews retain
the right dock and reserved reading column.

Once Feed has mounted reviews, List Close/Reopen updates only its row and the
associated post. Closing a mounted review first disables that review's controls
and awaits its saves; failed saves refuse the close and keep the post. Unrelated
mounted reviews and drafts survive index lifecycle actions. Reopened reviews get
a fresh post on the next switch to Feed.
