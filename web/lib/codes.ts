// What a sign-in code field keeps: the 6 digits of the authenticator app, or a recovery code (k3x9m-p7qfa).
export function cleanCode(value: string): string {
  return value.replace(/[^0-9a-zA-Z-]/g, "").toLowerCase().slice(0, 11);
}

// Where to go after signing in: a path of this site only. A check on the text alone lets "/\evil.example" or
// "/<tab>/evil.example" through (browsers read both as another site), so the browser's own parser decides.
export function safeNext(raw: string | null, origin: string): string {
  try {
    const url = new URL(raw || "/", origin);
    if (url.origin === origin) return url.pathname + url.search + url.hash;
  } catch {
    // not an address
  }
  return "/";
}
