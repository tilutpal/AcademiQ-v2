export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export async function apiRequest(path, { token, method = "GET", body, rawPdf, signal } = {}) {
  if (!path.startsWith("/api/") && path !== "/health") throw new Error("Invalid API path.");
  const headers = { Accept: "application/json" };
  if (token) headers.Authorization = "Bearer " + token;
  if (body !== undefined && rawPdf !== undefined) throw new Error("Choose one request body.");
  if (rawPdf !== undefined) headers["Content-Type"] = "application/pdf";
  else if (body !== undefined) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch(path, {
      method, headers, credentials: "omit", cache: "no-store",
      redirect: "error", signal, body: rawPdf !== undefined ? rawPdf : (body === undefined ? undefined : JSON.stringify(body)),
    });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new ApiError(0, "Cannot reach the local API. Check that AcademiQ's FastAPI server is running.");
  }
  if (!response.ok) {
    const safe = {
      400: "The upload or request was invalid or incomplete.",
      408: "Upload timed out. An earlier copy may already be staged.",
      413: "The PDF exceeds the staging size limit or is empty.",
      415: "Only an uncompressed PDF request is accepted.",
      507: "Staging capacity reached. Contact the local administrator.",
      401: "Invalid credentials or session. Sign in again.",
      403: "This action is not permitted for your account, or it is disabled.",
      404: "The requested record was not found.",
      409: "The record or revision changed. Reload before trying again.",
      422: rawPdf !== undefined ? "PDF inspection rejected this file (unreadable, encrypted, repaired, embedded files, too many pages, or timeout)." : "The request failed validation. Check the submitted fields.",
      429: "Too many attempts. Wait before trying again.",
      503: "The service is unavailable. If a save was attempted, reload the draft before retrying.",
    };
    if (response.status === 422) {
      try {
        const error = await response.json();
        const issues = error?.detail?.blocking_issues;
        if (Array.isArray(issues) && issues.every((v) => typeof v === "string" && /^[A-Z0-9_]+$/.test(v))) {
          throw new ApiError(422, "Draft blocked: " + issues.map(v => v.replaceAll("_", " ").toLowerCase()).join("; "));
        }
      } catch (error) {
        if (error instanceof ApiError) throw error;
      }
    }
    throw new ApiError(response.status, safe[response.status] || "The request could not be completed.");
  }
  if (response.status === 204) return null;
  try { return await response.json(); }
  catch { throw new ApiError(response.status, "The API did not return a valid response."); }
}
