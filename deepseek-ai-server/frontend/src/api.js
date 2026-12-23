/** Talks to the server that served this page. The key lives only in this browser's storage. */

const KEY = "deepseek.key";

export const session = {
  get key() { return sessionStorage.getItem(KEY) ?? localStorage.getItem(KEY); },
  save(key, remember) { (remember ? localStorage : sessionStorage).setItem(KEY, key); },
  clear() { sessionStorage.removeItem(KEY); localStorage.removeItem(KEY); },
};

export class ApiError extends Error {
  constructor(message, status = 0, code = "") {
    super(message);
    this.status = status;
    this.code = code;
  }
}

const OFFLINE = "Can't reach the server. Check that it is running, then try again.";

async function request(path, { method = "GET", body, signal } = {}) {
  let response;
  try {
    response = await fetch(path, {
      method, signal,
      headers: {
        ...(session.key && { Authorization: `Bearer ${session.key}` }),
        ...(body && { "Content-Type": "application/json" }),
      },
      body: body && JSON.stringify(body),
    });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new ApiError(OFFLINE);
  }
  if (response.ok) return response;
  const { error } = await response.json().catch(() => ({}));
  if (response.status === 401) dispatchEvent(new CustomEvent("signed-out"));
  throw new ApiError(error?.message ?? `The server answered with status ${response.status}.`,
    response.status, error?.code);
}

export const api = async (path, options) => (await request(path, options)).json();

/** Yields the JSON frames of a streamed completion. */
export async function* streamChat(body, signal) {
  const response = await request("/v1/chat/completions", {
    method: "POST", signal, body: { ...body, stream: true, stream_options: { include_usage: true } },
  });
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += value;
      const frames = buffer.split("\n\n");
      buffer = frames.pop();
      for (const frame of frames) {
        if (!frame.startsWith("data: ")) continue; // ": waiting" heartbeats
        const data = frame.slice(6);
        if (data === "[DONE]") return;
        const json = JSON.parse(data);
        if (json.error) throw new ApiError(json.error.message, 200, json.error.code);
        yield json;
      }
    }
  } catch (error) {
    if (error.name === "AbortError" || error instanceof ApiError) throw error;
    throw new ApiError("The connection dropped before the answer was finished.");
  }
  throw new ApiError("The connection closed before the answer was finished.");
}
