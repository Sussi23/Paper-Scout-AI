// API error type and the mapping from error `code` to friendly text (never raw server details).
import { t, formatHcmTime } from "./i18n.js";

export class ApiError extends Error {
  /**
   * kind: "http" (server answered with an error), "timeout" or "network".
   * code: the API's `code` field, or one derived from the HTTP status.
   */
  constructor({ kind = "http", status = 0, code = "", retryAfter = null, resetAt = null, errors = null, planVersion = null, limit = null } = {}) {
    super(code || kind);
    this.kind = kind;
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
    this.resetAt = resetAt;
    this.errors = errors;
    this.planVersion = planVersion;
    this.limit = limit;
  }

  /** Network failures and timeouts deserve a retry button. */
  get retryable() {
    return this.kind === "timeout" || this.kind === "network" || this.status >= 500;
  }
}

export function friendlyError(err) {
  if (!(err instanceof ApiError)) return t("err.generic", { code: "client" });
  if (err.kind === "timeout") return t("err.timeout");
  if (err.kind === "network") return t("err.network");
  switch (err.code) {
    case "RATE_LIMITED":
      return err.retryAfter ? t("err.RATE_LIMITED", { s: err.retryAfter }) : t("err.RATE_LIMITED_nos");
    case "QUOTA_EXHAUSTED": {
      const time = err.resetAt ? formatHcmTime(err.resetAt) : "";
      return time ? t("err.QUOTA_EXHAUSTED", { time }) : t("err.QUOTA_EXHAUSTED_notime");
    }
    case "SESSION_NOT_FOUND": case "NO_PENDING_PLAN": case "PLAN_VERSION_MISMATCH": case "PLAN_INVALID":
    case "SESSION_BUSY": case "LLM_UNAVAILABLE": case "JOB_NOT_FOUND": case "RUN_NOT_FOUND":
    case "GAP_VERIFY_LIMIT": case "GAP_NOT_FOUND": case "PAPER_QUESTION_LIMIT": case "RUN_QUESTION_LIMIT":
    case "PAPER_NOT_IN_RUN": case "CONFIG_INCOMPLETE": case "INVALID_REQUEST":
      return t(`err.${err.code}`);
    default:
      if (err.status >= 500) return t("err.server", { status: err.status });
      return t("err.generic", { code: err.code || `HTTP ${err.status}` });
  }
}
