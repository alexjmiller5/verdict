import { apiPath, migrationPath, pagePath, permits, signedIdentity } from "./access.js";
import { migration, writeEpoch, writeGate } from "./migration.js";
import assets from "./assets.js";

const headers = { "Cache-Control": "no-store" };
const types = {
  css: "text/css", js: "text/javascript", svg: "image/svg+xml", png: "image/png",
  html: "text/html", txt: "text/plain", md: "text/markdown",
  jpeg: "image/jpeg", jpg: "image/jpeg", gif: "image/gif", webp: "image/webp", pdf: "application/pdf",
  json: "application/json", webmanifest: "application/manifest+json",
};

const json = (value, status = 200) => Response.json(value, { status, headers });
const error = (message, status) => json({ error: message }, status);
const time = () => new Date().toISOString();
const clientTags = '<link rel="stylesheet" href="/_verdict/verdict.css"><script defer src="/_verdict/verdict.js"></script>';
const navigation = '<nav class="vd-home"><a href="/">All reviews</a></nav>';

function contentType(name) {
  const type = types[name.split(".").at(-1).toLowerCase()] || "application/octet-stream";
  return type.startsWith("text/") ? type + "; charset=utf-8" : type;
}

function publicState(row) {
  return { ...JSON.parse(row.state), number: row.number };
}

async function getReview(env, id) {
  return env.REVIEWS.prepare("SELECT number, state, asset_prefix FROM reviews WHERE id=?")
    .bind(id).first();
}

async function changeReview(env, id, apply) {
  for (let attempt = 0; attempt < 8; attempt++) {
    const row = await getReview(env, id);
    if (!row) return null;
    const state = JSON.parse(row.state);
    const value = apply(state);
    const serialized = JSON.stringify(state);
    const prefix = value?.prefix ?? row.asset_prefix;
    if (serialized === row.state && prefix === row.asset_prefix)
      return { state: publicState(row), value };
    const guarded = env.PRODUCTION === "1";
    const result = await env.REVIEWS.prepare(
      "UPDATE reviews SET state=?,asset_prefix=? WHERE id=? AND state=? AND asset_prefix=?" +
      (guarded ? " AND " + writeGate : "")
    ).bind(serialized, prefix, id, row.state, row.asset_prefix, ...(guarded ? [env.writeEpoch] : [])).run();
    if (!result.meta.changes && guarded && (await writeEpoch(env.REVIEWS))?.epoch !== env.writeEpoch)
      return false;
    if (result.meta.changes)
      return { state: { ...state, number: row.number }, value };
  }
  return false;
}

function changeResponse(change, body = change?.state) {
  if (change === null) return error("no such review", 404);
  if (change === false) return error("review changed concurrently, please retry", 409);
  return json(body);
}

function bump(state) {
  state.version++;
  state.updated = time();
}

function patchReview(state, patch) {
  const answers = new Map(Object.entries(state.answers));
  for (const [item, answer] of Object.entries(patch.answers || {})) {
    const merged = { ...answers.get(item), ...answer };
    if (answer.choice === null) {
      delete merged.choice;
      delete merged.defaulted;
    }
    if (Object.keys(merged).length) answers.set(item, merged);
    else answers.delete(item);
  }
  state.answers = Object.fromEntries(answers);
  if (Array.isArray(patch.comments)) state.comments = patch.comments;
  if (typeof patch.general === "string") state.general = patch.general;
  if (state.status !== "closed" && ["open", "done"].includes(patch.status)) {
    state.status = patch.status;
    state.done_at = patch.status === "done" ? time() : null;
  }
  bump(state);
}

export function decodeFiles(files) {
  if (!files || !Object.hasOwn(files, "index.html")) throw new SyntaxError("index.html is required");
  const entries = Object.entries(files);
  for (const [name, data] of entries) {
    if (!/^[A-Za-z0-9][A-Za-z0-9._/-]*$/.test(name)
      || name.split("/").some(part => ["", ".", ".."].includes(part))
      || typeof data !== "string") throw new SyntaxError("invalid file");
  }
  return entries.map(([name, data]) => [name, Uint8Array.from(atob(data), c => c.charCodeAt(0))]);
}

async function stageFiles(env, prefix, files) {
  try {
    for (const [name, bytes] of files) await env.FILES.put(prefix + name, bytes);
  } catch (cause) {
    await env.FILES.delete(files.map(([name]) => prefix + name));
    throw cause;
  }
}

async function createReview(request, env, url) {
  const { files, title, task } = await request.json();
  const decoded = decodeFiles(files);
  const id = crypto.randomUUID().replaceAll("-", "").slice(0, 16);
  const prefix = id + "/1/";
  await stageFiles(env, prefix, decoded);
  const created = time();
  const state = {
    id, title: String(title || "Review"), task: task ?? null, status: "open", version: 1, revision: 1, created,
    updated: created, done_at: null, closed_at: null, answers: {}, comments: [], general: "", waiters: [],
  };
  const guarded = env.PRODUCTION === "1";
  const createdRow = await env.REVIEWS.prepare(
    "INSERT INTO reviews(id,state,asset_prefix)" +
    (guarded ? " SELECT ?,?,? WHERE " + writeGate : " VALUES(?,?,?)") + " RETURNING number"
  ).bind(id, JSON.stringify(state), prefix, ...(guarded ? [env.writeEpoch] : [])).first();
  if (!createdRow) {
    await env.FILES.delete(decoded.map(([name]) => prefix + name));
    return error("production writes are fenced", 503);
  }
  const { number } = createdRow;
  return json({ id, number, url: new URL("/r/" + id + "/", url).href }, 201);
}

async function replaceFiles(request, env, url, id) {
  const { files, title } = await request.json();
  const decoded = decodeFiles(files);
  if (!await getReview(env, id)) return error("no such review", 404);
  const prefix = id + "/" + crypto.randomUUID() + "/";
  await stageFiles(env, prefix, decoded);
  const change = await changeReview(env, id, state => {
    const reopened = state.status !== "open";
    state.revision = (state.revision ?? 1) + 1;
    if (title) state.title = String(title);
    reopen(state);
    return { prefix, reopened };
  });
  if (!change) {
    await env.FILES.delete(decoded.map(([name]) => prefix + name));
    return changeResponse(change);
  }
  return json({ id, url: new URL("/r/" + id + "/", url).href, reopened: change.value.reopened });
}

function reopen(state) {
  Object.assign(state, { status: "open", done_at: null, closed_at: null });
  bump(state);
}

async function summaries(env, after = 0) {
  const { results } = await env.REVIEWS.prepare(
    "SELECT number,state FROM reviews WHERE number > ? ORDER BY number DESC"
  ).bind(after).all();
  return results.map(row => {
    const { answers, comments, general, ...summary } = publicState(row);
    return { ...summary, items: Object.keys(answers).length, comment_count: comments.length };
  }).sort((a, b) => b.created.localeCompare(a.created) || b.number - a.number);
}

const escapeHtml = text => String(text).replace(/[&<>"']/g, char => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#x27;",
})[char]);

const metadata = {
  viewport: '<meta name="viewport" content="width=device-width, initial-scale=1">',
  icon: '<link rel="icon" type="image/svg+xml" href="/_verdict/favicon.svg">',
  // The iOS share sheet can resolve the inline icon without the browser's Access cookie.
  "apple-touch-icon": '<link rel="apple-touch-icon" sizes="180x180" href="/_verdict/apple-touch-icon.png">'
    + `<link rel="apple-touch-icon" sizes="180x180" href="data:image/png;base64,${assets["apple-touch-icon.png"]}">`,
  manifest: '<link rel="manifest" href="/_verdict/manifest.webmanifest" crossorigin="use-credentials">',
  "theme-color": '<meta name="theme-color" content="#10213d">',
  "apple-mobile-web-app-capable": '<meta name="apple-mobile-web-app-capable" content="yes">',
  "apple-mobile-web-app-title": '<meta name="apple-mobile-web-app-title" content="Verdict">',
};

function indexPage(reviews) {
  const rows = reviews.sort((a, b) =>
    Number(a.status !== "open") - Number(b.status !== "open")
    || a.created.localeCompare(b.created) || a.number - b.number
  ).map(({ id, number, title, status, created }) => {
    const action = status === "closed" ? "Reopen" : "Close";
    return `<li data-review="${id}" data-status="${status}" data-number="${number}" class="${status === "open" ? "vd-open" : "vd-finished"}">`
      + `<a href="/r/${id}/">#${number} ${escapeHtml(title)}</a> <small>${status} · ${created.slice(0, 10)}</small> `
      + `<button type="button" data-action="${action.toLowerCase()}" aria-label="${action} review #${number}">${action}</button></li>`;
  }).join("");
  return new Response(
    '<!doctype html><meta charset=utf-8><title>Verdict</title>' + Object.values(metadata).join("") + clientTags
    + '<main class=vd-index><h1>Reviews</h1><div class="vd-view-switch" role="group" aria-label="Review view">'
    + '<button type="button" data-view="list" aria-pressed="true" aria-controls="vd-list">List</button>'
    + '<button type="button" data-view="feed" aria-pressed="false" aria-controls="vd-feed">Feed</button></div>'
    + `<ul id="vd-list">${rows || "<li>No reviews yet.</li>"}</ul>`
    + '<section id="vd-feed" aria-label="Open reviews" hidden><p class="vd-feed-empty">No open reviews.</p></section></main>', {
    headers: { ...headers, "Content-Type": "text/html; charset=utf-8" },
  });
}

async function serveFile(env, id, name) {
  const row = await getReview(env, id);
  const object = row && await env.FILES.get(row.asset_prefix + name);
  if (!object) return error("file not found", 404);
  const response = new Response(object.body, {
    headers: { ...headers, "Content-Type": contentType(name) },
  });
  if (name !== "index.html") return response;
  const seen = new Set();
  let headInjected = false;
  let bodyInjected = false;
  const headTags = () => Object.entries(metadata).filter(([key]) => !seen.has(key))
    .map(([, tag]) => tag).join("") + clientTags;
  return new HTMLRewriter()
    .on("meta[name]", { element(meta) { seen.add(meta.getAttribute("name").toLowerCase()); } })
    .on("link[rel]", { element(link) {
      for (const rel of link.getAttribute("rel").toLowerCase().split(/\s+/))
        seen.add(rel === "apple-touch-icon-precomposed" ? "apple-touch-icon" : rel);
    } })
    .on("head", { element(head) {
      head.onEndTag(end => {
        end.before(headTags(), { html: true });
        headInjected = true;
      });
    } })
    .on("body", { element(body) {
      body.prepend(navigation, { html: true });
      bodyInjected = true;
    } })
    .onDocument({ end(end) {
      if (!headInjected) end.append(headTags(), { html: true });
      if (!bodyInjected) end.append(navigation, { html: true });
    } })
    .transform(response);
}

async function waitForReview(env, id, query, signal) {
  const wait = Math.min(30, Number(query.get("wait")));
  const version = Number(query.get("version") ?? -1);
  const deadline = Date.now() + wait * 1000;
  let row = await getReview(env, id);
  let delay = 250;
  while (row && publicState(row).version === version && !signal.aborted && Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, Math.min(delay, deadline - Date.now())));
    row = await getReview(env, id);
    delay = Math.min(delay * 2, 2000);
  }
  return row ? json(publicState(row)) : error("no such review", 404);
}

async function collectReviews(env, staleDays) {
  const current = Date.now();
  const report = { stale_open: [], purged: [], dead_waiters: [] };
  for (const review of await summaries(env)) {
    if (review.status !== "closed" && current - Date.parse(review.updated) > staleDays * 86400000)
      report.stale_open.push(review.id);
    const expired = waiter => current - Date.parse(waiter.seen) > 120000;
    if (!review.waiters.some(expired)) continue;
    const change = await changeReview(env, review.id, state => {
      const dead = state.waiters.filter(expired);
      state.waiters = state.waiters.filter(waiter => !expired(waiter));
      return dead.map(({ pid, host }) => ({ review: review.id, pid, host }));
    });
    if (change === false) return changeResponse(change);
    if (change) report.dead_waiters.push(...change.value);
  }
  return json(report);
}

async function route(request, env) {
  const url = new URL(request.url);
  const method = request.method;
  const path = url.pathname;
  if (method === "GET" && ["/", "/feed", "/list"].includes(path)) return indexPage(await summaries(env));
  if (path === "/api/reviews") {
    if (method === "GET") {
      const cursor = url.searchParams.getAll("after").find(Boolean) ?? "0";
      const after = Number(cursor);
      if (!/^[0-9]{1,16}$/.test(cursor) || !Number.isSafeInteger(after)) return error("invalid review number", 400);
      return json({ reviews: await summaries(env, after) });
    }
    if (method === "POST") return createReview(request, env, url);
  }
  if (path === "/api/gc" && method === "POST") {
    const { stale_days = 7 } = await request.json();
    return collectReviews(env, Number(stale_days));
  }
  if (method === "GET" && path.startsWith("/_verdict/")) {
    const name = path.slice("/_verdict/".length);
    if (Object.hasOwn(assets, name)) {
      const bytes = Uint8Array.from(atob(assets[name]), c => c.charCodeAt(0));
      return new Response(bytes, { headers: { ...headers, "Content-Type": contentType(name) } });
    }
  }

  const page = path.match(pagePath);
  if (page && method === "GET") {
    if (page[2] === undefined) return Response.redirect(new URL(path + "/", url), 301);
    return serveFile(env, page[1], page[2] || "index.html");
  }
  const api = path.match(apiPath);
  if (!api) return error("not found", 404);
  const [, id, action] = api;
  if (!action && method === "GET") return waitForReview(env, id, url.searchParams, request.signal);
  if (action === "state" && method === "PUT") {
    const patch = await request.json();
    return changeResponse(await changeReview(env, id, state => patchReview(state, patch)));
  }
  if (action === "files" && method === "PUT") return replaceFiles(request, env, url, id);
  if (action === "waiters" && method === "POST") {
    const { pid, host = "" } = await request.json();
    if (!Number.isSafeInteger(pid) || typeof host !== "string") return error("invalid waiter", 400);
    const change = await changeReview(env, id, state => {
      state.waiters = state.waiters.filter(waiter => waiter.pid !== pid
        || env.PRODUCTION !== "1" && waiter.host !== host);
      state.waiters.push({ pid, host, seen: time() });
    });
    return changeResponse(change, { ok: true });
  }
  if (action === "close" && method === "POST") {
    return changeResponse(await changeReview(env, id, state => {
      state.status = "closed";
      state.closed_at = time();
      state.waiters = [];
      bump(state);
    }));
  }
  if (action === "reopen" && method === "POST")
    return changeResponse(await changeReview(env, id, reopen));
  return error("not found", 404);
}

export default {
  async fetch(request, env, ctx) {
    let access = ctx.access;
    if (env.LOCAL_PILOT !== "1") {
      access = null;
      const assertion = request.headers.get("Cf-Access-Jwt-Assertion");
      const cookie = request.headers.get("Cookie")?.match(/(?:^|;\s*)CF_Authorization=([^;]+)/)?.[1];
      const identity = await signedIdentity(env, assertion || cookie);
      if (identity) access = { aud: env.ACCESS_AUDIENCE, getIdentity: () => identity };
    }
    const path = new URL(request.url).pathname;
    if (!await permits(env, access, request.method, path))
      return error("Access required", 403);
    try {
      if (env.PRODUCTION === "1") {
        if (migrationPath(path)) return await migration(request, env);
        if (request.method !== "GET") {
          const gate = await writeEpoch(env.REVIEWS);
          if (!gate) return error("production writes are fenced", 503);
          env = { ...env, writeEpoch: gate.epoch };
        } else {
          const control = await env.REVIEWS.prepare("SELECT mode FROM migration WHERE singleton=1").first();
          if (!["fenced", "live"].includes(control?.mode)) return error("production is staging", 503);
        }
      }
      return await route(request, env);
    } catch (cause) {
      if (cause instanceof SyntaxError || cause instanceof DOMException && cause.name === "InvalidCharacterError")
        return error("invalid request", 400);
      throw cause;
    }
  },
};
