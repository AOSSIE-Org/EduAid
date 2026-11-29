export const DEFAULT_REQUEST_TIMEOUT_MS = 120000;

const BODY_METHODS = new Set([
  "arrayBuffer",
  "blob",
  "bytes",
  "formData",
  "json",
  "text",
]);

function timeoutRejection(signal) {
  return (
    signal.reason ?? new DOMException("Request timed out", "TimeoutError")
  );
}

export async function fetchWithTimeout(
  url,
  options = {},
  timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS
) {
  const controller = new AbortController();
  const externalSignal = options.signal;

  const onExternalAbort = () => controller.abort(externalSignal.reason);
  if (externalSignal) {
    if (externalSignal.aborted) {
      controller.abort(externalSignal.reason);
    } else {
      externalSignal.addEventListener("abort", onExternalAbort, { once: true });
    }
  }

  let settled = false;
  let timeoutId;
  const cleanup = () => {
    if (settled) {
      return;
    }
    settled = true;
    if (timeoutId !== undefined) {
      clearTimeout(timeoutId);
      timeoutId = undefined;
    }
    if (externalSignal) {
      externalSignal.removeEventListener("abort", onExternalAbort);
    }
  };

  controller.signal.addEventListener("abort", cleanup, { once: true });
  timeoutId = setTimeout(() => {
    controller.abort(new DOMException("Request timed out", "TimeoutError"));
  }, timeoutMs);
  timeoutId.unref?.();

  try {
    const response = await fetch(url, { ...options, signal: controller.signal });
    if (!response || typeof response !== "object") {
      cleanup();
      return response;
    }
    return new Proxy(response, {
      get(target, prop) {
        const value = Reflect.get(target, prop, target);
        if (BODY_METHODS.has(prop) && typeof value === "function") {
          return (...args) => {
            if (controller.signal.aborted) {
              cleanup();
              return Promise.reject(timeoutRejection(controller.signal));
            }
            let onAbort;
            const abortPromise = new Promise((_, reject) => {
              onAbort = () => reject(timeoutRejection(controller.signal));
              controller.signal.addEventListener("abort", onAbort, {
                once: true,
              });
            });
            const readPromise = Promise.resolve().then(() =>
              value.apply(target, args)
            );
            return Promise.race([readPromise, abortPromise]).finally(() => {
              controller.signal.removeEventListener("abort", onAbort);
              cleanup();
            });
          };
        }
        return typeof value === "function" ? value.bind(target) : value;
      },
    });
  } catch (error) {
    cleanup();
    throw error;
  }
}
