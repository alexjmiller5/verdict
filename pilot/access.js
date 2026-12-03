export async function permits(env, access, method, path) {
  if (!env.ACCESS_AUDIENCE || access?.aud !== env.ACCESS_AUDIENCE) return false;
  if (env.LOCAL_PILOT === "1") return true;
  if (!env.REVIEWER_EMAIL || !env.CLI_CLIENT_ID) return false;

  const identity = await access.getIdentity();
  if (identity?.service_token_status === true) {
    if (identity.service_token_id !== env.CLI_CLIENT_ID) return false;
    return ["/api/reviews", "/api/gc"].includes(path)
      || /^\/api\/reviews\/[0-9a-f]{16}(?:\/(waiters|close))?$/.test(path);
  }
  if (identity?.email !== env.REVIEWER_EMAIL) return false;
  return method === "GET"
    || method === "PUT" && /^\/api\/reviews\/[0-9a-f]{16}\/state$/.test(path);
}

const algorithm = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" };
const decode = encoded => Uint8Array.from(
  atob(encoded.replaceAll("-", "+").replaceAll("_", "/") + "=".repeat((4 - encoded.length % 4) % 4)),
  char => char.charCodeAt(0),
);

async function accessKeys(issuer) {
  const response = await fetch(issuer + "/cdn-cgi/access/certs", {
    redirect: "error",
    cf: { cacheTtl: 60 },
  });
  if (!response.ok) return [];
  return (await response.json()).keys || [];
}

export async function signedIdentity(env, jwt, loadKeys = accessKeys, trace = () => {}) {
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
    trace("parsed");
    const now = Math.floor(Date.now() / 1000);
    const audience = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
    if (alg !== "RS256" || typeof kid !== "string" || claims.type !== "app" ||
        claims.iss !== issuer || !env.ACCESS_AUDIENCE || !audience.includes(env.ACCESS_AUDIENCE) ||
        !Number.isFinite(claims.exp) || now >= claims.exp ||
        (claims.nbf !== undefined && (!Number.isFinite(claims.nbf) || now < claims.nbf))) return null;
    trace("claims matched");
    const jwk = (await loadKeys(issuer)).find(key => key.kid === kid && key.kty === "RSA");
    if (!jwk) return null;
    trace("key available");
    const key = await crypto.subtle.importKey("jwk", jwk, algorithm, false, ["verify"]);
    const verified = await crypto.subtle.verify(
      algorithm, key, decode(signature), new TextEncoder().encode(header + "." + payload),
    );
    if (!verified) return null;
    trace("verified");
    if (claims.sub === "" && typeof claims.common_name === "string") {
      return { service_token_status: true, service_token_id: claims.common_name };
    }
    return typeof claims.email === "string" && claims.sub
      ? { email: claims.email }
      : null;
  } catch {
    trace("verification exception");
    return null;
  }
}
