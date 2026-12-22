const INVALID_ERROR_STRINGS = new Set(["[object Object]", "undefined", "null", ""]);

const pickResponseMessage = (responseData) => {
  if (typeof responseData === "string") {
    return responseData.trim();
  }
  if (!responseData || typeof responseData !== "object") {
    return "";
  }

  const keys = ["message", "error", "detail", "details", "msg"];
  for (const key of keys) {
    const value = responseData[key];
    if (typeof value === "string" && value.trim()) {
      return value.trim();
    }
  }
  return "";
};

const cleanMessage = (value) => {
  if (typeof value !== "string") return "";
  const trimmed = value.trim();
  return INVALID_ERROR_STRINGS.has(trimmed) ? "" : trimmed;
};

export const resolveErrorMessage = (err, fallbackMessage = "") => {
  if (typeof err === "string") return cleanMessage(err) || fallbackMessage;
  if (typeof err === "number" || typeof err === "boolean") return fallbackMessage;
  const fromResponse =
    cleanMessage(pickResponseMessage(err?.response?.data)) ||
    cleanMessage(err?.response?.statusText);
  const fromError = cleanMessage(err?.message);
  if (fromResponse || fromError) return fromResponse || fromError;
  try {
    return cleanMessage(err?.toString?.()) || fallbackMessage;
  } catch {
    return fallbackMessage;
  }
};
