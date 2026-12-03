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
