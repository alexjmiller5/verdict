import { permits, signedIdentity } from "./access.js";
import assets from "./assets.js";

const headers = { "Cache-Control": "no-store" };
const types = {
  css: "text/css", js: "text/javascript", svg: "image/svg+xml", png: "image/png",
  html: "text/html", txt: "text/plain", webmanifest: "application/manifest+json",
};

const json = (value, status = 200) => Response.json(value, { status, headers });
const error = (message, status) => json({ error: message }, status);
const time = () => new Date().toISOString();

function contentType(name) {
  return types[name.split(".").at(-1)] || "application/octet-stream";
}

function publicState(row) {
  return { ...JSON.parse(row.state), number: row.number };
}

async function getReview(env, id) {
  return env.REVIEWS.prepare("SELECT number, state, asset_prefix FROM reviews WHERE id=?")
    .bind(id).first();
}

async function updateReview(env, id, apply) {
  for (let attempt = 0; attempt < 8; attempt++) {
    const row = await getReview(env, id);
    if (!row) return error("no such review", 404);
    const state = JSON.parse(row.state);
    apply(state);
    const result = await env.REVIEWS.prepare("UPDATE reviews SET state=? WHERE id=? AND state=?")
      .bind(JSON.stringify(state), id, row.state).run();
    if (result.meta.changes) return json({ ...state, number: row.number });
  }
  return error("review changed concurrently, please retry", 409);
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

async function createReview(request, env, url) {
  const { files, title, task } = await request.json();
  if (!files?.["index.html"] || typeof title !== "string")
    return error("title and index.html are required", 400);
  const entries = Object.entries(files);
  for (const [name, data] of entries) {
    if (!/^[A-Za-z0-9][A-Za-z0-9._/-]*$/.test(name)
      || name.split("/").some(part => ["", ".", ".."].includes(part))
      || typeof data !== "string") return error("invalid file", 400);
  }
  const id = crypto.randomUUID().replaceAll("-", "").slice(0, 16);
  const prefix = id + "/1/";
  const decoded = entries.map(([name, data]) => [name, Uint8Array.from(atob(data), c => c.charCodeAt(0))]);
  for (const [name, bytes] of decoded) await env.FILES.put(prefix + name, bytes);
  const created = time();
  const state = {
    id, title, task: task ?? null, status: "open", version: 1, revision: 1, created,
    updated: created, done_at: null, closed_at: null, answers: {}, comments: [], general: "", waiters: [],
  };
  const { number } = await env.REVIEWS.prepare(
    "INSERT INTO reviews(id,state,asset_prefix) VALUES(?,?,?) RETURNING number"
  ).bind(id, JSON.stringify(state), prefix).first();
  return json({ id, number, url: new URL("/r/" + id + "/", url).href }, 201);
}

async function summaries(env) {
  const { results } = await env.REVIEWS.prepare("SELECT number,state FROM reviews ORDER BY number DESC").all();
  return results.map(row => {
    const { answers, comments, general, ...summary } = publicState(row);
    return { ...summary, items: Object.keys(answers).length, comment_count: comments.length };
  });
}

function indexPage(reviews) {
  const rows = reviews.map(review => '<li><a href="/r/' + review.id + '/">Review #' + review.number + '</a></li>');
  return new Response('<!doctype html><title>Verdict pilot</title><h1>Verdict pilot</h1><ul>' + rows.join("") + '</ul>', {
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
  return new HTMLRewriter()
    .on("head", { element(head) {
      head.append('<link rel="stylesheet" href="/_verdict/verdict.css"><script defer src="/_verdict/verdict.js"></script>', { html: true });
    } })
    .on("body", { element(body) {
      body.prepend('<nav class="vd-home"><a href="/">All reviews</a></nav>', { html: true });
    } })
    .transform(response);
}

async function route(request, env) {
  const url = new URL(request.url);
  const method = request.method;
  const path = url.pathname;
  if (method === "GET" && ["/", "/list"].includes(path)) return indexPage(await summaries(env));
  if (path === "/api/reviews") {
    if (method === "GET") return json({ reviews: await summaries(env) });
    if (method === "POST") return createReview(request, env, url);
  }
  if (path === "/api/gc" && method === "POST") {
    return json({ stale_open: [], purged: [], dead_waiters: [] });
  }
  if (method === "GET" && path.startsWith("/_verdict/")) {
    const name = path.slice("/_verdict/".length);
    if (Object.hasOwn(assets, name)) {
      const bytes = Uint8Array.from(atob(assets[name]), c => c.charCodeAt(0));
      return new Response(bytes, { headers: { ...headers, "Content-Type": contentType(name) } });
    }
  }

  const page = path.match(/^\/r\/([0-9a-f]{16})(?:\/(.*))?$/);
  if (page && method === "GET") {
    if (page[2] === undefined) return Response.redirect(new URL(path + "/", url), 301);
    return serveFile(env, page[1], page[2] || "index.html");
  }
  const api = path.match(/^\/api\/reviews\/([0-9a-f]{16})(?:\/(state|waiters|close))?$/);
  if (!api) return error("not found", 404);
  const [, id, action] = api;
  if (!action && method === "GET") {
    let row = await getReview(env, id);
    if (row && url.searchParams.has("wait") && publicState(row).version === Number(url.searchParams.get("version"))) {
      await new Promise(resolve => setTimeout(resolve, 1000));
      row = await getReview(env, id);
    }
    return row ? json(publicState(row)) : error("no such review", 404);
  }
  if (action === "state" && method === "PUT") {
    const patch = await request.json();
    return updateReview(env, id, state => patchReview(state, patch));
  }
  if (action === "waiters" && method === "POST") {
    const { pid, host } = await request.json();
    return updateReview(env, id, state => {
      state.waiters = state.waiters.filter(waiter => waiter.pid !== pid || waiter.host !== host);
      state.waiters.push({ pid, host, seen: time() });
    });
  }
  if (action === "close" && method === "POST") {
    return updateReview(env, id, state => {
      state.status = "closed";
      state.closed_at = time();
      state.waiters = [];
      bump(state);
    });
  }
  return error("not found", 404);
}

export default {
  async fetch(request, env, ctx) {
    let access = ctx.access;
    let probe;
    if (env.LOCAL_PILOT !== "1") {
      const assertion = request.headers.get("Cf-Access-Jwt-Assertion");
      const cookie = request.headers.get("Cookie")?.match(/(?:^|;\s*)CF_Authorization=([^;]+)/)?.[1];
      const stage = [];
      const identity = await signedIdentity(env, assertion || cookie, undefined, step => stage.push(step));
      probe = { assertion: !!assertion, cookie: !!cookie,
        context: !!ctx.access, issuerBound: !!env.ACCESS_ISSUER, stage };
      if (identity) access = { aud: env.ACCESS_AUDIENCE, getIdentity: () => identity };
    }
    if (!await permits(env, access, request.method, new URL(request.url).pathname)) {
      const response = error("Access required", 403);
      if (probe && request.headers.get("X-Verdict-Pilot-Test") === "identity-check") {
        response.headers.set("X-Verdict-Pilot-Trace", JSON.stringify(probe));
      }
      return response;
    }
    try {
      return await route(request, env);
    } catch (cause) {
      if (cause instanceof SyntaxError || cause instanceof DOMException && cause.name === "InvalidCharacterError")
        return error("invalid request", 400);
      throw cause;
    }
  },
};
