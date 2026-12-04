// Wrangler local entry point. The hosted bundle only ships worker.js and Access.
import worker, { decodeFiles } from "./worker.js";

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
    if (!/^[A-Za-z0-9]{8}$/.test(state.id) || ids.has(state.id)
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

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname !== "/__rehearse") return worker.fetch(request, env, ctx);
    if (env.LOCAL_PILOT !== "1" || ctx.access?.aud !== env.ACCESS_AUDIENCE)
      return Response.json({ error: "Access required" }, { status: 403 });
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
