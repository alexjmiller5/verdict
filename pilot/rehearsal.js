// Wrangler local entry point. The hosted bundle only ships worker.js and Access.
import worker, { decodeFiles } from "./worker.js";
import { apiPath } from "./access.js";

const prefixRoot = "synthetic-rehearsal/";
const select = "SELECT number,state,asset_prefix FROM reviews WHERE id=?";
const insert = "INSERT INTO reviews(number,id,state,asset_prefix)";

class Conflict extends Error {}

async function digest(bytes) {
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  return Array.from(hash, byte => byte.toString(16).padStart(2, "0")).join("");
}

async function verifyAssets(bucket, review, prefix) {
  for (const [name, , expected] of review.files) {
    const object = await bucket.get(prefix + name);
    if (!object || await digest(await object.arrayBuffer()) !== expected)
      throw new Conflict("Attachment checksum differs");
  }
}

async function parseSnapshot(snapshot) {
  const { lastNumber, reviews } = snapshot;
  const ids = new Set();
  const numbers = new Set();
  if (!Array.isArray(reviews) || !reviews.length || !Number.isSafeInteger(lastNumber))
    throw new SyntaxError("Invalid synthetic snapshot");
  const result = [];
  for (const { state: { number, ...state }, files: source } of reviews) {
    if (typeof state.id !== "string" || apiPath.exec("/api/reviews/" + state.id)?.[1] !== state.id || ids.has(state.id)
      || !Number.isSafeInteger(number) || number < 1 || number > lastNumber || numbers.has(number)
      || !["open", "done", "closed"].includes(state.status) || !Array.isArray(state.waiters))
      throw new SyntaxError("Invalid synthetic review identity or state");
    ids.add(state.id);
    numbers.add(number);
    const files = decodeFiles(Object.fromEntries(
      Object.entries(source).map(([name, value]) => [name, value.base64])
    ));
    for (const [name, bytes] of files) {
      if (await digest(bytes) !== source[name].sha256) throw new SyntaxError("Invalid source checksum");
    }
    result.push({
      id: state.id, number, state: JSON.stringify(state),
      files: files.map(([name, bytes]) => [name, bytes, source[name].sha256]),
    });
  }
  return { lastNumber, reviews: result, numbers };
}

function readRows(db, reviews) {
  return Promise.all(reviews.map(({ id }) => db.prepare(select).bind(id).first()));
}

async function sameImport(db, bucket, snapshot, rows) {
  const { results } = await db.prepare("SELECT seq FROM sqlite_sequence WHERE name='reviews'").all();
  if ((results[0]?.seq ?? 0) < snapshot.lastNumber) return false;
  for (const [index, review] of snapshot.reviews.entries()) {
    const row = rows[index];
    if (row?.number !== review.number || row.state !== review.state
      || !row.asset_prefix.startsWith(prefixRoot)) return false;
    await verifyAssets(bucket, review, row.asset_prefix);
  }
  return true;
}

async function restore(env, snapshot, interruptAssetWrite) {
  const db = env.REVIEWS;
  const bucket = env.FILES;
  const { lastNumber, reviews, numbers } = snapshot;
  const before = await readRows(db, reviews);
  if (before.some(Boolean)) {
    if (await sameImport(db, bucket, snapshot, before)) return 200;
    throw new Conflict("Review ID already exists with different state");
  }

  for (const { number } of reviews) {
    if (await db.prepare("SELECT id FROM reviews WHERE number=?").bind(number).first())
      throw new Conflict("Review number is already in use");
  }

  const nonce = crypto.randomUUID();
  const runPrefix = prefixRoot + nonce + "/";
  const keys = [];
  const statements = [];
  let writing = false;
  try {
    for (const review of reviews) {
      const prefix = runPrefix + review.id + "/";
      for (const [name, bytes] of review.files) {
        if (interruptAssetWrite && keys.length === 1) throw new Error("Interrupted staging");
        keys.push(prefix + name);
        await bucket.put(prefix + name, bytes);
      }
      await verifyAssets(bucket, review, prefix);
      statements.push(db.prepare(insert + " VALUES (?,?,?,?)")
        .bind(review.number, review.id, review.state, prefix));
    }
    if (!numbers.has(lastNumber)) {
      // Reserve a deleted source number without creating a visible extra review.
      const marker = "synthetic-sequence-" + nonce;
      statements.push(db.prepare(`${insert}
        SELECT ?,?,'{}',? WHERE NOT EXISTS (SELECT 1 FROM reviews WHERE number=?)`
      ).bind(lastNumber, marker, runPrefix, lastNumber));
      statements.push(db.prepare("DELETE FROM reviews WHERE id=?").bind(marker));
    }
    writing = true;
    await db.batch(statements);
    return 201;
  } catch (cause) {
    // If commit acknowledgement was lost, inspect D1 before deleting staged bytes.
    const rows = writing ? await readRows(db, reviews) : [];
    if (rows.some(row => row?.asset_prefix.startsWith(runPrefix))) {
      if (await sameImport(db, bucket, snapshot, rows)) return 200;
      throw cause;
    }
    if (keys.length) await bucket.delete(keys);
    if (writing && /UNIQUE constraint failed/.test(String(cause))) {
      if (await sameImport(db, bucket, snapshot, rows)) return 200;
      throw new Conflict("Review ID or number is already in use");
    }
    throw cause;
  }
}

function encode(bytes) {
  let binary = "";
  for (let offset = 0; offset < bytes.length; offset += 8192) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 8192));
  }
  return btoa(binary);
}

async function snapshotFixture({ REVIEWS: db, FILES: bucket }) {
  // This test driver owns all writes and calls this only between writes.
  const [rows, sequence] = await db.batch([
    db.prepare("SELECT id,number,state,asset_prefix FROM reviews ORDER BY number"),
    db.prepare("SELECT seq FROM sqlite_sequence WHERE name='reviews'"),
  ]);
  const reviews = [];
  for (const row of rows.results) {
    const state = { ...JSON.parse(row.state), number: row.number };
    if (state.id !== row.id) throw new Conflict("D1 review ID mismatch");
    const files = Object.create(null);
    let cursor;
    do {
      const page = await bucket.list({ prefix: row.asset_prefix, cursor });
      for (const { key } of page.objects) {
        const object = await bucket.get(key);
        if (!object) throw new Conflict("Attachment disappeared");
        const bytes = new Uint8Array(await object.arrayBuffer());
        const name = key.slice(row.asset_prefix.length);
        files[name] = { base64: encode(bytes), sha256: await digest(bytes) };
      }
      cursor = page.truncated ? page.cursor : undefined;
    } while (cursor);
    reviews.push({ state, files });
  }
  return { lastNumber: sequence.results[0]?.seq ?? 0, reviews };
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (!["/__rehearse", "/__rehearse/snapshot"].includes(url.pathname))
      return worker.fetch(request, env, ctx);
    if (env.LOCAL_PILOT !== "1" || ctx.access?.aud !== env.ACCESS_AUDIENCE)
      return Response.json({ error: "Access required" }, { status: 403 });
    if (url.pathname === "/__rehearse/snapshot") {
      if (request.method !== "GET") return new Response(null, { status: 405 });
      try {
        return Response.json(await snapshotFixture(env));
      } catch (cause) {
        return Response.json({ error: String(cause) }, { status: 503 });
      }
    }
    if (request.method === "GET")
      return Response.json({ staged: (await env.FILES.list({ prefix: prefixRoot })).objects.length });
    if (request.method !== "POST") return new Response(null, { status: 405 });
    try {
      const snapshot = await parseSnapshot(await request.json());
      const status = await restore(env, snapshot, url.searchParams.get("fail") === "asset");
      return Response.json({ reviews: snapshot.reviews.length }, { status });
    } catch (cause) {
      const status = cause instanceof Conflict ? 409 : cause instanceof SyntaxError ? 400 : 503;
      return Response.json({ error: String(cause) }, { status });
    }
  },
};
