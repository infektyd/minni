import { redactValue } from "./redaction.js";

/** Drain-queue default. Omitting status used to SELECT every status. */
export const LIST_CANDIDATES_DEFAULT_STATUS = "proposed";

/** Terminal statuses whose content is not cleared on resolve. The hide rule
 *  is any non-proposed status — this set is the documented subset. */
export const MODEL_HIDDEN_CANDIDATE_STATUSES = new Set([
  "redacted",
  "rejected",
  "log_only",
  "do_not_store",
  "accepted",
  "merged",
  "superseded",
  "expired",
]);

export function isModelHiddenCandidateStatus(status: string | undefined): boolean {
  return (
    typeof status === "string" &&
    (MODEL_HIDDEN_CANDIDATE_STATUSES.has(status) ||
      status !== LIST_CANDIDATES_DEFAULT_STATUS)
  );
}

const MODEL_CANDIDATE_KEYS = [
  "candidate_id",
  "status",
  "proposed_at",
  "instruction_like",
  "layer",
  "privacy_level",
  "workspace_id",
  "content",
] as const;

export function drainStatusForModel(status: string | undefined): string {
  const trimmed = typeof status === "string" ? status.trim() : "";
  return trimmed || LIST_CANDIDATES_DEFAULT_STATUS;
}

/** Model-surface redaction. Ports the daemon `redact_value` secret classes
 *  (JSON-quoted credentials, bare provider tokens, PEM blocks) so MCP output
 *  to cloud models is covered the same way. Naming split is deliberate and
 *  covered by tests: this surface emits `[local-path]` / `key=[REDACTED]` /
 *  `[REDACTED]` where the daemon emits `[REDACTED_PATH]` / `key=[REDACTED]` /
 *  `[REDACTED]` — same redaction, different path token. */
export function redactLocalValue(value: unknown): unknown {
  return redactValue(value, {
    pathPlaceholder: "[local-path]",
    includeHomeDir: true,
    includeLegacySocket: true,
  }).value;
}

/** Shared-gate failures return from MCP before jsonRpc. Redact the same
 *  as daemon JsonResult so socket/db paths never reach the model. */
export function modelSharedGatePayload(
  payload: Record<string, unknown>,
): Record<string, unknown> {
  return redactLocalValue(payload) as Record<string, unknown>;
}

function projectModelCandidate(row: unknown): Record<string, unknown> {
  const obj = row && typeof row === "object" ? (row as Record<string, unknown>) : {};
  const projected: Record<string, unknown> = {};
  for (const key of MODEL_CANDIDATE_KEYS) {
    if (key in obj) projected[key] = obj[key];
  }
  return projected;
}

function candidatesFromRpc(rpc: unknown): { envelope: Record<string, unknown>; candidates: unknown[] } {
  const root = rpc && typeof rpc === "object" ? (rpc as Record<string, unknown>) : {};
  const data =
    root.data && typeof root.data === "object" ? (root.data as Record<string, unknown>) : root;
  const candidates = Array.isArray(data.candidates) ? data.candidates : [];
  return { envelope: data, candidates };
}

/**
 * Model-facing list_candidates view: redact, drop SELECT * internals
 * (evidence_refs / derived_from / paths), and never return non-proposed
 * packet content even if the caller asked for those statuses.
 */
export function modelListCandidatesPayload(rpc: unknown, requestedStatus: string): Record<string, unknown> {
  const root = rpc && typeof rpc === "object" ? (rpc as Record<string, unknown>) : {};
  if (root.ok === false) {
    return redactLocalValue({
      ok: false,
      error: root.error,
    }) as Record<string, unknown>;
  }

  if (isModelHiddenCandidateStatus(requestedStatus)) {
    return {
      ok: true,
      hidden: true,
      status: requestedStatus,
      candidates: [],
      count: 0,
      total: 0,
      has_more: false,
      reason: "only proposed candidate content is returned to the model",
    };
  }

  const { envelope, candidates: raw } = candidatesFromRpc(rpc);
  const candidates = raw
    .filter((row) => {
      const status =
        row && typeof row === "object" ? (row as Record<string, unknown>).status : undefined;
      return status === LIST_CANDIDATES_DEFAULT_STATUS;
    })
    .map(projectModelCandidate);

  return redactLocalValue({
    ok: root.ok !== false,
    error: root.error,
    principal: envelope.principal,
    status: envelope.status ?? requestedStatus,
    candidates,
    count: candidates.length,
    total: envelope.total,
    has_more: envelope.has_more,
    limit: envelope.limit,
  }) as Record<string, unknown>;
}
