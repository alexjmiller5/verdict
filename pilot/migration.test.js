import { afterAll, beforeAll, expect, test } from "bun:test";
import { migration, writesAllowed } from "./migration.js";

const schema = await Bun.file(new URL("./schema.sql", import.meta.url)).text();
const production = await Bun.file(new URL("./migration.sql", import.meta.url)).text();
const { Database } = await import("bun:sqlite");

let sqlite, env, files;
beforeAll(() => {
  sqlite = new Database(":memory:");
  sqlite.exec(schema + "\n" + production);
  files = new Map();
  let loseAck = false;
  function statement(sql, args = []) {
    return {
      bind: (...values) => statement(sql, values),
      first: async () => sqlite.query(sql).get(...args),
      all: async () => ({ results: sqlite.query(sql).all(...args) }),
      run: async () => {
        const { changes } = sqlite.query(sql).run(...args);
        if (loseAck && sql.startsWith("INSERT INTO reviews")) {
          loseAck = false;
          throw new Error("lost acknowledgement after commit");
        }
        return { meta: { changes } };
      },
    };
  }
  env = {
    REVIEWS: {
      prepare: statement,
      batch: statements => {
        // Promise callbacks execute their database work synchronously.
        return sqlite.transaction(() => Promise.all(statements.map(stmt => stmt.run())))();
      },
      loseAck: () => { loseAck = true; },
    },
    FILES: {
      put: async (key, body, options) => {
        if (files.has(key)) return null;
        files.set(key, { body: new Uint8Array(body), customMetadata: options.customMetadata });
        return files.get(key);
      },
      list: async ({ prefix, limit }) => ({
        objects: [...files].filter(([key]) => key.startsWith(prefix ?? "")).slice(0, limit)
          .map(([key, object]) => ({ key, customMetadata: object.customMetadata })),
      }),
      get: async key => files.get(key),
    },
  };
});
afterAll(() => sqlite?.close());

const hash = "a".repeat(64);
const checksum = "c22fea5d7428e5cf47ef6354c97c9223c95d6dcdc3e0d2300ff79056b1ff3d85";
const bytes = new TextEncoder().encode("a=1");
const rid = "synthe01";
const control = "/_migration";
const state = { id: rid, number: 3, status: "closed" };
const row = { stateJSON: JSON.stringify(state), files: { "index.html": checksum } };
function call(method, suffix = "", data, extra = {}) {
  return migration(new Request("https://example.test" + control + suffix, {
    method, body: data instanceof Uint8Array ? data : data === undefined ? undefined : JSON.stringify(data),
    headers: extra,
  }), env);
}

test("admission refuses both unrelated rows and unrelated assets", async () => {
  expect(await writesAllowed(env)).toBe(false);
  sqlite.run("INSERT INTO reviews(number,id,state,asset_prefix) VALUES(1,'synthe02','{}','foreign/')");
  expect((await call("POST", "/begin", { digest: hash, count: 1, lastNumber: 7 })).status).toBe(409);
  sqlite.run("DELETE FROM reviews");
  sqlite.run("DELETE FROM sqlite_sequence WHERE name='reviews'");
  files.set("unexpected/file", {});
  expect((await call("POST", "/begin", { digest: hash, count: 1, lastNumber: 7 })).status).toBe(409);
  files.clear();
});

test("an ambiguous commit resumes, conflicting numbers fail, and readback restores the exact high-water", async () => {
  expect((await call("POST", "/begin", { digest: hash, count: 1, lastNumber: 7 })).status).toBe(200);
  const file = "/" + hash + "/" + rid + "/file/index.html";
  expect((await call("PUT", file, bytes, { "X-Content-SHA256": checksum })).status).toBe(200);
  expect((await call("PUT", file, bytes, { "X-Content-SHA256": checksum })).status).toBe(200);
  env.REVIEWS.loseAck();
  expect((await call("PUT", "/" + hash + "/" + rid, row)).status).toBe(503);
  expect((await call("PUT", "/" + hash + "/" + rid, row)).status).toBe(200);
  expect((await call("PUT", "/" + hash + "/" + rid, {
    ...row, stateJSON: JSON.stringify({ ...state, status: "open" }),
  })).status).toBe(409);
  expect((await call("PUT", "/" + hash + "/synthe03", {
    ...row, stateJSON: JSON.stringify({ ...state, id: "synthe03" }),
  })).status).toBe(409);
  expect((await call("POST", "/finish", { digest: hash })).status).toBe(200);
  expect((await call("POST", "/finish", { digest: hash })).status).toBe(200);
  expect(await (await call("GET")).json()).toMatchObject({ mode: "fenced", count: 1, lastNumber: 7 });
  expect(await (await call("GET", "/" + rid)).json()).toEqual({ stateJSON: row.stateJSON, number: 3, files: ["index.html"] });
  expect(await (await call("GET", "/" + rid + "/file/index.html")).text()).toBe("a=1");
  expect(await writesAllowed(env)).toBe(false);
  expect((await call("POST", "/activate", { digest: "b".repeat(64) })).status).toBe(409);
  expect((await call("POST", "/activate", { digest: hash, epoch: 1 })).status).toBe(200);
  expect(await writesAllowed(env)).toBe(true);
  expect((await call("GET", "/" + rid)).status).toBe(409);
  expect((await call("POST", "/fence")).status).toBe(200);
  expect(await writesAllowed(env)).toBe(false);
});
