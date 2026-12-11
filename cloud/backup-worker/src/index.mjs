import { BackupFailure, runBackup } from "./backup.mjs";

function json(body, status) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      "x-content-type-options": "nosniff",
    },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname !== "/backup/run") return json({ code: "not_found" }, 404);
    if (request.method !== "POST") return json({ code: "method_not_allowed" }, 405);
    if (request.headers.get("x-local-owner-id") !== "owner-mvp") return json({ code: "forbidden" }, 403);
    // Wrangler exposes this endpoint only through the configured internal service binding.
    if (request.body) {
      try { await request.body.cancel(); } catch { /* Do not consume or log caller data. */ }
      return json({ code: "invalid_request" }, 400);
    }

    try {
      const result = await runBackup(env);
      return json({ status: "ok", ...result }, 200);
    } catch (error) {
      if (error instanceof BackupFailure) return json({ code: error.code }, error.status);
      return json({ code: "backup_unavailable" }, 503);
    }
  },

  async scheduled(_controller, env) {
    try {
      await runBackup(env);
    } catch {
      // Keep platform diagnostics generic; backup bodies, keys, and backend errors are never logged.
      throw new Error("backup_failed");
    }
  },
};
