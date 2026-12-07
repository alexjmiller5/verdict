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

test("keeps review lifecycle and legacy review IDs usable by the appropriate role", async () => {
  for (const review of [id, "Ab012Cd3"]) {
    const base = "/api/reviews/" + review;
    for (const action of ["close", "reopen"]) {
      expect(await permits(env, browser, "POST", base + "/" + action)).toBe(true);
      expect(await permits(env, caller, "POST", base + "/" + action)).toBe(true);
    }
    expect(await permits(env, caller, "PUT", base + "/files")).toBe(true);
    expect(await permits(env, browser, "PUT", base + "/files")).toBe(false);
    expect(await permits(env, browser, "POST", base + "/waiters")).toBe(false);
    expect(await permits(env, caller, "PUT", base + "/state")).toBe(false);
    expect(await permits(env, caller, "GET", "/r/" + review + "/")).toBe(false);
  }
});

test("recognizes the signed Access service-token claims and rejects tampering", async () => {
  const { signedIdentity } = await import("./access.js");
  const algorithm = { name: "RSASSA-PKCS1-v1_5", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" };
  const keys = await crypto.subtle.generateKey(algorithm, true, ["sign", "verify"]);
  const publicKey = await crypto.subtle.exportKey("jwk", keys.publicKey);
  const issuer = "https://example.cloudflareaccess.com";
  const encode = value => Buffer.from(value).toString("base64url");
  const jwt = async (claims, signatureKey = keys.privateKey) => {
    const token = encode(JSON.stringify({ alg: "RS256", kid: "test" })) + "." + encode(JSON.stringify(claims));
    return token + "." + encode(await crypto.subtle.sign(algorithm, signatureKey, new TextEncoder().encode(token)));
  };
  const claims = { type: "app", aud: ["pilot"], iss: issuer, exp: Math.floor(Date.now() / 1000) + 60, common_name: env.CLI_CLIENT_ID, sub: "" };
  const load = async () => [{ ...publicKey, kid: "test" }];
  const settings = { ...env, ACCESS_ISSUER: issuer };
  const token = await jwt(claims);
  expect(await signedIdentity(settings, token, load)).toEqual({
    service_token_status: true, service_token_id: env.CLI_CLIENT_ID,
  });
  expect(await signedIdentity(settings, await jwt({ ...claims, aud: "pilot" }), load)).toEqual({
    service_token_status: true, service_token_id: env.CLI_CLIENT_ID,
  });
  expect(await signedIdentity(settings, await jwt({ ...claims, aud: "other" }), load)).toBeNull();
  expect(await signedIdentity(settings, await jwt({ ...claims, aud: ["other"] }), load)).toBeNull();
  expect(await signedIdentity(settings, await jwt({ ...claims, exp: 1 }), load)).toBeNull();
  const [header, _, signature] = token.split(".");
  const tampered = [header, encode(JSON.stringify({ ...claims, email: env.REVIEWER_EMAIL, sub: "reviewer" })), signature].join(".");
  expect(await signedIdentity(settings, tampered, load)).toBeNull();
});

test("separates both production clients from the migration operator", async () => {
  const production = { ...env, CLI_CLIENT_ID: "mini.access,laptop.access", OPERATOR_CLIENT_ID: "operator.access", PRODUCTION: "1", REVIEWER_EMAIL_SHA256: "configured" };
  const token = service_token_id => identity({ service_token_status: true, service_token_id });
  for (const client of ["mini.access", "laptop.access"]) {
    expect(await permits(production, token(client), "GET", "/api/reviews")).toBe(true);
    expect(await permits(production, token(client), "GET", "/_migration")).toBe(false);
  }
  expect(await permits(production, browser, "GET", "/_migration")).toBe(false);
  expect(await permits(production, token("operator.access"), "POST", "/_migration/begin")).toBe(true);
  expect(await permits(production, token("operator.access"), "GET", "/api/reviews")).toBe(false);
});


test("hosted production authorizes a reviewer by the configured identity digest", async () => {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(env.REVIEWER_EMAIL));
  const digest = Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, "0")).join("");
  const production = { ...env, PRODUCTION: "1", REVIEWER_EMAIL: "", REVIEWER_EMAIL_SHA256: digest };
  expect(await permits(production, browser, "GET", "/")).toBe(true);
  expect(await permits(production, identity({ email: "somebody@example.test" }), "GET", "/")).toBe(false);
});
