// Browser WebAuthn (Passkey) helpers for base64url encoding and credential ceremonies.

const IP_V4_RE = /^\d{1,3}(?:\.\d{1,3}){3}$/; // IPv4 literal check for WebAuthn RP ID eligibility

/**
 * Decode a base64url string into an ArrayBuffer.
 */
export function b64urlToBuf(str) {
  if (typeof str !== "string" || !str) return new ArrayBuffer(0);
  const b64 = str.replace(/-/g, "+").replace(/_/g, "/");
  const pad = b64.length % 4 === 0 ? "" : "=".repeat(4 - (b64.length % 4));
  const bin = atob(b64 + pad);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
  return bytes.buffer;
}

/**
 * Encode an ArrayBuffer or ArrayBufferView into an unpadded base64url string.
 */
export function bufToB64url(buf) {
  if (!buf) return "";
  const bytes = buf instanceof ArrayBuffer ? new Uint8Array(buf)
    : ArrayBuffer.isView(buf) ? new Uint8Array(buf.buffer, buf.byteOffset, buf.byteLength)
    : null;
  if (!bytes) return "";
  let bin = "";
  for (let i = 0; i < bytes.length; i += 1) bin += String.fromCharCode(bytes[i]);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/**
 * Return true if the current browser exposes the WebAuthn Credential Management API.
 */
export function webauthnSupported() {
  return Boolean(
    typeof window !== "undefined"
    && window.PublicKeyCredential
    && typeof navigator !== "undefined"
    && navigator.credentials
    && typeof navigator.credentials.get === "function"
    && typeof navigator.credentials.create === "function",
  );
}

/**
 * Return true if hostname is an IPv4 or IPv6 literal (not a valid WebAuthn RP ID).
 */
export function isIpHostname(hostname) {
  const raw = String(hostname || "").trim();
  if (!raw) return false;
  const unwrapped = raw.startsWith("[") && raw.endsWith("]") ? raw.slice(1, -1) : raw;
  if (unwrapped.includes(":")) return true;
  if (!IP_V4_RE.test(unwrapped)) return false;
  return unwrapped.split(".").every((part) => {
    const n = Number(part);
    return Number.isInteger(n) && n >= 0 && n <= 255;
  });
}

function mapCredentialDescriptors(list) {
  if (!Array.isArray(list)) return undefined;
  return list.map((item) => ({
    ...item,
    id: typeof item.id === "string" ? b64urlToBuf(item.id) : item.id,
  }));
}

/**
 * Run navigator.credentials.get() and serialize the assertion for the Hub API.
 */
export async function passkeyGet(publicKeyOptions) {
  const opts = publicKeyOptions || {};
  const publicKey = {
    ...opts,
    challenge: typeof opts.challenge === "string" ? b64urlToBuf(opts.challenge) : opts.challenge,
  };
  if (Array.isArray(opts.allowCredentials)) {
    publicKey.allowCredentials = mapCredentialDescriptors(opts.allowCredentials);
  }
  const cred = await navigator.credentials.get({ publicKey });
  if (!cred) throw new Error("No passkey credential returned");
  return {
    id: cred.id,
    rawId: bufToB64url(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: bufToB64url(cred.response.clientDataJSON),
      authenticatorData: bufToB64url(cred.response.authenticatorData),
      signature: bufToB64url(cred.response.signature),
      userHandle: cred.response.userHandle ? bufToB64url(cred.response.userHandle) : null,
    },
  };
}

/**
 * Run navigator.credentials.create() and serialize the attestation for the Hub API.
 */
export async function passkeyCreate(publicKeyOptions) {
  const opts = publicKeyOptions || {};
  const publicKey = {
    ...opts,
    challenge: typeof opts.challenge === "string" ? b64urlToBuf(opts.challenge) : opts.challenge,
    user: opts.user ? {
      ...opts.user,
      id: typeof opts.user.id === "string" ? b64urlToBuf(opts.user.id) : opts.user.id,
    } : opts.user,
  };
  if (Array.isArray(opts.excludeCredentials)) {
    publicKey.excludeCredentials = mapCredentialDescriptors(opts.excludeCredentials);
  }
  const cred = await navigator.credentials.create({ publicKey });
  if (!cred) throw new Error("No passkey credential created");
  const transports = typeof cred.response.getTransports === "function" ? cred.response.getTransports() : [];
  return {
    id: cred.id,
    rawId: bufToB64url(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: bufToB64url(cred.response.clientDataJSON),
      attestationObject: bufToB64url(cred.response.attestationObject),
      transports,
    },
  };
}
