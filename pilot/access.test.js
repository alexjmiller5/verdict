import { expect, test } from "bun:test";
import { permits } from "./access.js";

const env = {
  ACCESS_AUDIENCE: "pilot",
  REVIEWER_EMAIL: "reviewer@example.test",
  CLI_CLIENT_ID: "synthetic.access",
};
const identity = (claims, aud = "pilot") => ({ aud, getIdentity: async () => claims });
const browser = identity({ email: env.REVIEWER_EMAIL });
const caller = identity({ service_token_status: true, service_token_id: env.CLI_CLIENT_ID });
const id = "0123456789abcdef";

test("protects everything unless Access supplies the configured identity", async () => {
  for (const denied of [
    undefined, identity({ email: env.REVIEWER_EMAIL }, "other"),
    identity({ email: "other@example.test" }), identity({ service_token_id: env.CLI_CLIENT_ID }),
  ]) {
    expect(await permits(env, denied, "GET", "/_verdict/verdict.js")).toBe(false);
  }
});

test("allows the reviewer to view and answer and the CLI to publish and receive", async () => {
  expect(await permits(env, browser, "GET", "/_verdict/verdict.js")).toBe(true);
  expect(await permits(env, browser, "PUT", "/api/reviews/" + id + "/state")).toBe(true);
  expect(await permits(env, browser, "POST", "/api/reviews")).toBe(false);
  expect(await permits(env, caller, "POST", "/api/reviews")).toBe(true);
  expect(await permits(env, caller, "GET", "/api/reviews/" + id)).toBe(true);
  expect(await permits(env, caller, "POST", "/api/reviews/" + id + "/waiters")).toBe(true);
  expect(await permits(env, caller, "GET", "/r/" + id + "/")).toBe(false);
  expect(await permits(env, caller, "PUT", "/api/reviews/" + id + "/state")).toBe(false);
});

test("hosted mode refuses missing identity configuration", async () => {
  expect(await permits({ ...env, CLI_CLIENT_ID: "" }, browser, "GET", "/")).toBe(false);
});
