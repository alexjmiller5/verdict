// The operator reads and writes through this Worker's own bindings.
const base = "/_migration";
const idPattern = "(?:[A-Za-z0-9]{8}|[0-9a-f]{16})";
const hashPattern = "[a-f0-9]{64}";
const hash = new RegExp("^" + hashPattern + "$");
const target = new RegExp("^/(?:" + "(" + hashPattern + ")/)?(" + idPattern + ")(?:/file/(.+))?$");
const limit = 128;
const maxBody = 1024 * 1024;
const reply = (data, status = 200) => Response.json(data, { status, headers: { "Cache-Control": "no-store" } });
const rejected = (status = 409) => reply({ error: "Migration request refused" }, status);
const validNumber = (number, minimum = 0) => Number.isSafeInteger(number) && number >= minimum;
const lookup = (db, id) => db.prepare(
  "SELECT number,state,asset_prefix FROM reviews WHERE id=? COLLATE NOCASE"
).bind(id).first();
const status = db => db.prepare(
  "SELECT mode,digest,expected,high_water,epoch, (SELECT count(*) FROM reviews) AS count," +
  " coalesce((SELECT seq FROM sqlite_sequence WHERE name='reviews'),0) AS lastNumber" +
  " FROM migration WHERE singleton=1"
).first();

export const writeGate = "EXISTS (SELECT 1 FROM migration WHERE singleton=1 AND mode='live' AND epoch=?)";
export const writeEpoch = db => db.prepare("SELECT epoch FROM migration WHERE singleton=1 AND mode='live'").first();
export const writesAllowed = async env => Boolean(await writeEpoch(env.REVIEWS));

async function body(request) {
  const reader = request.body?.getReader();
  if (!reader) throw new SyntaxError("missing body");
  const chunks = [];
  let total = 0;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBody) {
      await reader.cancel();
      throw new SyntaxError("body too large");
    }
    chunks.push(value);
  }
  return new Uint8Array(await new Blob(chunks).arrayBuffer());
}

const input = async request => JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(await body(request)));
const validName = name => /^[A-Za-z0-9][A-Za-z0-9._/-]*$/.test(name) &&
  !name.split("/").some(part => ["", ".", ".."].includes(part));
const prefixFor = (digest, id) => "migration/" + digest + "/" + id + "/";

async function begin(db, bucket, control, request) {
  const { digest, count, lastNumber } = await input(request);
  if (!hash.test(digest) || !validNumber(count) || !validNumber(lastNumber, count))
    return rejected(400);
  if (control.mode !== "empty") return control.digest === digest &&
    control.expected === count && control.high_water === lastNumber &&
    ["importing", "fenced"].includes(control.mode) ? reply({ mode: control.mode }) : rejected();
  if (control.count || control.lastNumber || (await bucket.list({ limit: 1 })).objects.length)
    return rejected();
  const result = await db.prepare(
    "UPDATE migration SET mode='importing',digest=?,expected=?,high_water=? WHERE singleton=1 AND mode='empty'" +
    " AND NOT EXISTS (SELECT 1 FROM reviews) AND NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name='reviews' AND seq<>0)"
  ).bind(digest, count, lastNumber).run();
  if (result.meta.changes) return reply({ mode: "importing" });
  const current = await status(db);
  return current.mode === "importing" && current.digest === digest &&
    current.expected === count && current.high_water === lastNumber ? reply({ mode: current.mode }) : rejected();
}

async function putFile(request, db, bucket, prefix, id, name) {
  const checksum = request.headers.get("X-Content-SHA256");
  if (!hash.test(checksum) || !validName(name)) return rejected(400);
  const bytes = await body(request);
  const actual = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
    byte => byte.toString(16).padStart(2, "0")).join("");
  if (actual !== checksum) return rejected(400);
  const key = prefix + name;
  const existing = await bucket.get(key);
  if (existing) {
    await existing.body?.cancel?.();
    return existing.customMetadata?.sha256 === checksum ? reply({ ok: true }) : rejected();
  }
  if (await lookup(db, id)) return rejected();
  const stored = await bucket.put(key, bytes, {
    onlyIf: { etagDoesNotMatch: "*" },
    sha256: checksum,
    customMetadata: { sha256: checksum },
  });
  // If a retry won the write, re-read its checksum instead of replacing the bytes.
  if (stored) return reply({ ok: true });
  const winner = await bucket.get(key);
  await winner?.body?.cancel?.();
  return winner?.customMetadata?.sha256 === checksum ? reply({ ok: true }) : rejected();
}

async function putRow(request, db, bucket, control, id, prefix) {
  const { stateJSON, files } = await input(request);
  if (typeof stateJSON !== "string") return rejected(400);
  const state = JSON.parse(stateJSON);
  if (state?.id !== id || !validNumber(state.number, 1) || state.number > control.high_water ||
      !["open", "done", "closed"].includes(state.status) || typeof files?.["index.html"] !== "string")
    return rejected(400);
  const entries = Object.entries(files);
  if (entries.length > limit || entries.some(([name, digest]) => !validName(name) || !hash.test(digest)))
    return rejected(400);
  const previous = await db.prepare(
    "SELECT state,asset_prefix FROM reviews WHERE id=? COLLATE NOCASE OR number=?"
  ).bind(id, state.number).all();
  if (previous.results.some(row => row.state !== stateJSON || row.asset_prefix !== prefix)) return rejected();
  const contents = await bucket.list({ prefix, limit: limit + 1, include: ["customMetadata"] });
  if (contents.truncated || contents.objects.length !== entries.length ||
      contents.objects.some(({ key, customMetadata }) => files[key.slice(prefix.length)] !== customMetadata?.sha256))
    return rejected();
  if (previous.results.length) return reply({ ok: true });
  const added = await db.prepare(
    "INSERT INTO reviews(number,id,state,asset_prefix) SELECT ?,?,?,? FROM migration" +
    " WHERE singleton=1 AND mode='importing' AND digest=? AND (SELECT count(*) FROM reviews)<expected" +
    " ON CONFLICT DO NOTHING"
  ).bind(state.number, id, stateJSON, prefix, control.digest).run();
  if (added.meta.changes) return reply({ ok: true });
  const winner = await lookup(db, id);
  return winner?.state === stateJSON && winner.asset_prefix === prefix ? reply({ ok: true }) : rejected();
}

async function finish(db, control, digest) {
  if (control.digest !== digest || control.count !== control.expected) return rejected();
  if (control.mode === "fenced") return reply({ mode: "fenced" });
  if (control.mode !== "importing" || control.lastNumber > control.high_water) return rejected();
  // The marker and its deletion share one D1 transaction, advancing AUTOINCREMENT without leaving a row.
  const marker = "!migration-sequence!";
  await db.batch([
    db.prepare("INSERT INTO reviews(number,id,state,asset_prefix) SELECT high_water,?,'{}','' FROM migration" +
      " WHERE singleton=1 AND mode='importing' AND digest=? AND high_water>" +
      " coalesce((SELECT seq FROM sqlite_sequence WHERE name='reviews'),0)").bind(marker, digest),
    db.prepare("DELETE FROM reviews WHERE id=?").bind(marker),
    db.prepare("UPDATE migration SET mode='fenced',epoch=epoch+1 WHERE singleton=1 AND mode='importing'" +
      " AND digest=? AND (SELECT count(*) FROM reviews)=expected").bind(digest),
  ]);
  return (await status(db)).mode === "fenced" ? reply({ mode: "fenced" }) : rejected();
}

async function exportReview(db, bucket, id, name) {
  const row = await lookup(db, id);
  if (!row) return rejected(404);
  if (name) {
    const object = validName(name) && await bucket.get(row.asset_prefix + name);
    return object ? new Response(object.body, { headers: { "Cache-Control": "no-store" } }) : rejected(404);
  }
  const names = [];
  let cursor;
  do {
    const page = await bucket.list({ prefix: row.asset_prefix, cursor, limit: 1000 });
    names.push(...page.objects.map(object => object.key.slice(row.asset_prefix.length)));
    cursor = page.truncated ? page.cursor : undefined;
  } while (cursor);
  return reply({ stateJSON: row.state, number: row.number, files: names });
}

export async function migration(request, { REVIEWS: db, FILES: bucket }) {
  try {
    const url = new URL(request.url);
    const path = url.pathname.slice(base.length);
    const method = request.method;
    const control = await status(db);
    if (method === "GET") {
      if (!path) return reply(control);
      if (control.mode !== "fenced") return rejected();
      if (path === "/rows") {
        const after = Number(url.searchParams.get("after"));
        if (!validNumber(after)) return rejected(400);
        const rows = await db.prepare("SELECT id,number FROM reviews WHERE number>? ORDER BY number LIMIT 100")
          .bind(after).all();
        return reply(rows.results);
      }
      const match = target.exec(path);
      return match && !match[1] ? exportReview(db, bucket, match[2], match[3]) : rejected(404);
    }
    if (method === "POST" && path === "/begin") return await begin(db, bucket, control, request);
    if (method === "POST" && path === "/finish") return await finish(db, control, (await input(request)).digest);
    if (method === "POST" && path === "/activate") {
      const { digest, epoch } = await input(request);
      if (control.digest !== digest || !["fenced", "live"].includes(control.mode)) return rejected();
      if (control.mode === "live") return control.epoch === epoch + 1 ? reply(control) : rejected();
      const activated = await db.prepare(
        "UPDATE migration SET mode='live',epoch=epoch+1 WHERE singleton=1 AND mode='fenced' AND digest=? AND epoch=?"
      ).bind(digest, epoch).run();
      return activated.meta.changes ? reply(await status(db)) : rejected();
    }
    if (method === "POST" && path === "/fence") {
      await db.prepare(
        "UPDATE migration SET mode='fenced',epoch=epoch+1 WHERE singleton=1 AND mode='live'"
      ).run();
      return reply(await status(db));
    }
    const match = target.exec(path);
    if (!match || method !== "PUT") return rejected(404);
    const [, digest, id, name] = match;
    if (control.mode !== "importing" || digest !== control.digest) return rejected();
    const prefix = prefixFor(digest, id);
    return name ? await putFile(request, db, bucket, prefix, id, name)
      : await putRow(request, db, bucket, control, id, prefix);
  } catch (cause) {
    return rejected(cause instanceof SyntaxError ? 400 : 503);
  }
}
