type ErrorPayload = {
  detail?: unknown;
  code?: string;
  message?: string;
};

export class ApiError extends Error {
  status: number;
  code: string | null;
  retryAfter: number | null;

  constructor({
    status,
    code,
    message,
    retryAfter,
  }: {
    status: number;
    code?: string | null;
    message: string;
    retryAfter?: number | null;
  }) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code ?? null;
    this.retryAfter = retryAfter ?? null;
  }
}

export class AuthError extends ApiError {
  constructor(message = "Unauthorized") {
    super({ status: 401, message });
    this.name = "AuthError";
  }
}

function parseRetryAfter(value: string | null) {
  if (!value) return null;
  const seconds = Number.parseInt(value, 10);
  return Number.isFinite(seconds) ? seconds : null;
}

export async function parseErrorResponse(response: Response): Promise<ApiError> {
  const retryAfter = parseRetryAfter(response.headers.get("Retry-After"));
  const contentType = response.headers.get("content-type") ?? "";
  let payload: ErrorPayload | null = null;
  let fallbackText = "";

  if (contentType.includes("application/json")) {
    payload = (await response.json().catch(() => null)) as ErrorPayload | null;
  } else {
    fallbackText = (await response.text().catch(() => "")).trim();
  }

  const payloadCode = typeof payload?.code === "string" ? payload.code : null;
  const detail = payload?.detail;
  if (typeof detail === "string" && detail) {
    return new ApiError({ status: response.status, code: payloadCode, message: detail, retryAfter });
  }
  if (detail && typeof detail === "object") {
    const d = detail as { code?: unknown; message?: unknown };
    const code = typeof d.code === "string" ? d.code : payloadCode;
    const message =
      typeof d.message === "string"
        ? d.message
        : typeof payload?.message === "string"
          ? payload.message
          : `HTTP ${response.status}`;
    return new ApiError({ status: response.status, code, message, retryAfter });
  }
  if (typeof payload?.message === "string" && payload.message) {
    return new ApiError({ status: response.status, code: payloadCode, message: payload.message, retryAfter });
  }
  return new ApiError({
    status: response.status,
    code: null,
    message: fallbackText || `HTTP ${response.status}`,
    retryAfter,
  });
}
