export const API_BASE = process.env.REACT_APP_API_URL || "";

export async function apiFetch(path, options = {}) {
  const token = localStorage.getItem("token");
  const headers = {
    "Content-Type": "application/json",
    ...(token ? { Authorization: "Bearer " + token } : {}),
    ...(options.headers || {}),
  };

  const url = API_BASE + path;
  let response;
  try {
    response = await fetch(url, { ...options, headers });
  } catch (err) {
    throw new Error("Network error — is the backend reachable? (" + err.message + ")");
  }

  const ct = response.headers.get("content-type") || "";
  let data;
  if (ct.includes("application/json")) {
    data = await response.json();
  } else {
    const text = await response.text();
    if (text.trim().startsWith("<")) {
      throw new Error(
        "API returned HTML — set REACT_APP_API_URL in your Vercel environment variables " +
        "to point at your Flask backend. Tried: " + url
      );
    }
    try { data = JSON.parse(text); }
    catch { throw new Error("Unexpected response: " + text.slice(0, 100)); }
  }

  if (!response.ok) {
    throw new Error((data && (data.error || data.message)) || "HTTP " + response.status);
  }
  return data;
}

// axios-style default export — used by Dashboard (.get / .post)
// Paths are relative to /api (e.g. api.get('/signals') → /api/signals)
const api = {
  get:  (path)       => apiFetch("/api" + path).then(data => ({ data })),
  post: (path, body) => apiFetch("/api" + path, { method: "POST", body: JSON.stringify(body) }).then(data => ({ data })),
};

export default api;
