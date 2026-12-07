const reviewId = "[A-Za-z0-9]{8}|[0-9a-f]{16}";
export const pagePath = new RegExp(`^/r/(${reviewId})(?:/(.*))?$`);
export const apiPath = new RegExp(`^/api/reviews/(${reviewId})(?:/(state|files|waiters|close|reopen))?$`);

export const migrationPath = path => path === "/_migration" || path.startsWith("/_migration/");

export async function permits(env, access, method, path) {
  if (!env.ACCESS_AUDIENCE || access?.aud !== env.ACCESS_AUDIENCE) return false;
  if (env.LOCAL_PILOT === "1" && env.PRODUCTION !== "1") return true;
  const production = env.PRODUCTION === "1";
  if (!(production ? env.REVIEWER_EMAIL_SHA256 : env.REVIEWER_EMAIL) || !env.CLI_CLIENT_ID) return false;

  const identity = await access.getIdentity();
  if (migrationPath(path)) return env.PRODUCTION === "1" && Boolean(env.OPERATOR_CLIENT_ID)
    && identity?.service_token_status === true && identity.service_token_id === env.OPERATOR_CLIENT_ID;
  const review = path.match(apiPath);
  const action = review?.[2];
  const lifecycle = method === "POST" && ["close", "reopen"].includes(action);
  if (identity?.service_token_status === true) {
    if (!env.CLI_CLIENT_ID.split(",").includes(identity.service_token_id)) return false;
    return path === "/api/reviews" && ["GET", "POST"].includes(method)
      || path === "/api/gc" && method === "POST"
      || review !== null && (lifecycle || method === "GET" && !action
        || method === "PUT" && action === "files" || method === "POST" && action === "waiters");
  }
  if (typeof identity?.email !== "string") return false;
  if (production) {
    const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(identity.email)));
    const hex = Array.from(hash, byte => byte.toString(16).padStart(2, "0")).join("");
    if (hex !== env.REVIEWER_EMAIL_SHA256) return false;
  } else if (identity.email !== env.REVIEWER_EMAIL) return false;
  return method === "GET" || lifecycle || method === "PUT" && action === "state";
}

const algorithm = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" };
const decode = encoded => Uint8Array.from(
  atob(encoded.replaceAll("-", "+").replaceAll("_", "/") + "=".repeat((4 - encoded.length % 4) % 4)),
  char => char.charCodeAt(0),
);

async function accessKeys(issuer, fallback) {
  try {
    const response = await fetch(issuer + "/cdn-cgi/access/certs", { redirect: "manual" });
    if (response.ok) return (await response.json()).keys || [];
  } catch {
    // A time-boxed pilot can still use the public keys fetched by its deploy job.
  }
  return fallback ? JSON.parse(fallback) : [];
}

export async function signedIdentity(env, jwt, loadKeys = accessKeys) {
  const issuer = env.ACCESS_ISSUER;
  if (!jwt || jwt.length > 16384 || !/^https:\/\/[a-z0-9-]+\.cloudflareaccess\.com$/.test(issuer || ""))
    return null;
  try {
    const pieces = jwt.split(".");
    if (pieces.length !== 3) return null;
    const [header, payload, signature] = pieces;
    const parse = part => JSON.parse(new TextDecoder().decode(decode(part)));
    const { alg, kid } = parse(header);
    const claims = parse(payload);
    const now = Math.floor(Date.now() / 1000);
    const audience = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
    if (alg !== "RS256" || typeof kid !== "string" || claims.type !== "app" ||
        claims.iss !== issuer || !env.ACCESS_AUDIENCE || !audience.includes(env.ACCESS_AUDIENCE) ||
        !Number.isFinite(claims.exp) || now >= claims.exp ||
        (claims.nbf !== undefined && (!Number.isFinite(claims.nbf) || now < claims.nbf))) return null;
    const jwk = (await loadKeys(issuer, env.ACCESS_JWKS)).find(key => key.kid === kid && key.kty === "RSA");
    if (!jwk) return null;
    const key = await crypto.subtle.importKey("jwk", jwk, algorithm, false, ["verify"]);
    const verified = await crypto.subtle.verify(
      algorithm, key, decode(signature), new TextEncoder().encode(header + "." + payload),
    );
    if (!verified) return null;
    if (claims.sub === "" && typeof claims.common_name === "string") {
      return { service_token_status: true, service_token_id: claims.common_name };
    }
    return typeof claims.email === "string" && claims.sub
      ? { email: claims.email }
      : null;
  } catch {
    return null;
  }
}
