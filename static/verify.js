/**

 * Singulr verification page — fingerprint + keystroke capture.

 */



const params = new URLSearchParams(window.location.search);

const token = params.get("token");



const $ = (id) => document.getElementById(id);

const states = ["loading", "blocked", "expired", "pending", "form", "success", "error"];



function show(id) {

  states.forEach((s) => $(s).classList.toggle("hidden", s !== id));

}



async function readErrorDetail(res) {
  try {
    const body = await res.json();
    return body.detail ?? null;
  } catch (err) {
    console.warn("verify error body unreadable", err);
    return null;
  }
}



function isLinkExpiredDetail(detail, status) {
  if (status === 410) return true;
  if (typeof detail === "string") return detail === "link_expired";
  if (detail && typeof detail === "object") return detail.code === "link_expired";
  return false;
}



function showExpiredLink(detail) {
  const channelTitle =
    detail && typeof detail === "object" && detail.channel_title
      ? detail.channel_title
      : null;
  const channelUrl =
    detail && typeof detail === "object" && detail.channel_url
      ? detail.channel_url
      : null;

  $("expired-text").textContent =
    (detail && typeof detail === "object" && detail.message) ||
    "This verification link is no longer valid.";

  const used = detail?.code === "link_used";
  $("expired-title").textContent = used ? "Link already used" : "Link expired";

  if (used) {
    // The message already says what to do next.
    $("expired-instructions").textContent = "";
  } else {
    // The join request is still open, so Telegram offers no second one.
    $("expired-instructions").textContent =
      `To get a new link for ${channelTitle || "the channel"}, send /verify to the bot that sent you this link, in a private chat.`;
  }

  const link = $("channel-link");
  if (channelUrl) {
    link.href = channelUrl;
    link.textContent = channelTitle ? `Open ${channelTitle}` : "Open channel in Telegram";
    link.classList.remove("hidden");
  } else {
    link.classList.add("hidden");
  }

  show("expired");
}



const RATE_LIMIT_MESSAGE =
  "Too many attempts from your network. Wait a minute, then reload this page.";
const SERVER_ERROR_MESSAGE =
  "Something went wrong on our side. Reload this page in a moment; your link is still valid.";
// A failed submit may or may not have spent the link; retrying shows which.
const SUBMIT_SERVER_ERROR_MESSAGE =
  "Something went wrong on our side. Tap Continue to try again.";

const OTHER_BROWSER_MESSAGE =
  "This link was first opened in another browser. Go back to that browser and reload the page there, or send /verify to the bot that sent you this link, in a private chat, to get a new link.";
// The server's refusal codes, in words with a way out. A code is never shown.
const SUBMIT_REFUSAL_MESSAGES = {
  challenge_invalid:
    "This link was opened again, so this page is out of date. Reload this page and type the sentence again.",
  visitor_id_mismatch: OTHER_BROWSER_MESSAGE,
  privacy_required:
    "Tick the box to accept the privacy policy and terms of service, then tap Continue.",
  sentence_mismatch: "The sentence did not match. Reload this page and type it again.",
  typing_required: "No typing was recorded. Clear the box and type the sentence by hand.",
  payload_too_large:
    "The page had too much to send. Reload this page and type the sentence again.",
};
const SUBMIT_FAILED_MESSAGE = "Verification failed. Reload this page and try again.";

function showError(message) {
  $("error-text").textContent = message;
  show("error");
}

async function handlePrecheckFailure(res) {
  const detail = await readErrorDetail(res);
  if (isLinkExpiredDetail(detail, res.status)) {
    showExpiredLink(detail);
    return true;
  }
  if (res.status === 429) {
    showError(RATE_LIMIT_MESSAGE);
  } else if (res.status >= 500) {
    showError(SERVER_ERROR_MESSAGE);
  } else if (detail?.code === "chat_not_protected") {
    showError(detail.message);
  } else if (detail === "visitor_id_mismatch") {
    showError(OTHER_BROWSER_MESSAGE);
  } else {
    showError("This page could not check your link. Reload it, or send /verify to the bot that sent you this link, in a private chat, to get a new link.");
  }
  return true;
}



function deviceType() {

  return /iPhone|iPad|Android/i.test(navigator.userAgent) ? "mobile" : "desktop";

}



/** Obvious VM / automation signals from the browser environment. */

function collectEnvFlags() {

  const ua = navigator.userAgent || "";

  let webglRenderer = null;

  try {

    const canvas = document.createElement("canvas");

    const gl =

      canvas.getContext("webgl") || canvas.getContext("experimental-webgl");

    if (gl) {

      const debugInfo = gl.getExtension("WEBGL_debug_renderer_info");

      if (debugInfo) {

        webglRenderer = gl.getParameter(debugInfo.UNMASKED_RENDERER_WEBGL);

      }

    }

  } catch (err) {

    console.warn("WebGL probe unavailable", err);

  }



  return {

    webdriver: Boolean(navigator.webdriver),

    headless_ua: /HeadlessChrome/i.test(ua),

    plugins_count: navigator.plugins ? navigator.plugins.length : 0,

    languages_count: navigator.languages ? navigator.languages.length : 0,

    webgl_renderer: webglRenderer,

    outer_dims_zero: window.outerWidth === 0 && window.outerHeight === 0,

  };

}



/** Durable first-party device id (most users never clear site data). */
const DEVICE_TOKEN_KEY = "singulr_device_token";

function getOrCreateDeviceToken() {
  try {
    const existing = localStorage.getItem(DEVICE_TOKEN_KEY);
    if (existing && /^[A-Za-z0-9_-]{16,128}$/.test(existing)) {
      return existing;
    }
    const created =
      (globalThis.crypto && typeof crypto.randomUUID === "function"
        ? crypto.randomUUID()
        : null) ||
      `dt_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
    localStorage.setItem(DEVICE_TOKEN_KEY, created);
    return created;
  } catch (err) {
    console.warn("device token unavailable", err);
    return null;
  }
}



/** One device value, or null when the browser does not give a usable one. */
function readDeviceValue(read, max = 100000) {
  try {
    const value = read();
    if (typeof value === "number") {
      return value >= 0 && value <= max ? value : null;
    }
    return typeof value === "string" && value && value.length <= 64 ? value : null;
  } catch (err) {
    console.warn("device value unavailable", err);
    return null;
  }
}

/** Width and height of the screen, upright on a phone or tablet. */
function screenSides() {
  // Some phones swap width and height when turned, so there the sides are read upright.
  const sides = [screen.width, screen.height];
  if (window.matchMedia("(pointer: coarse)").matches) sides.sort((a, b) => a - b);
  return sides;
}

/** Values every browser on one device reports alike. */
function collectDeviceProfile() {
  return {
    screen_w: readDeviceValue(() => screenSides()[0]),
    screen_h: readDeviceValue(() => screenSides()[1]),
    pixel_ratio: readDeviceValue(() => window.devicePixelRatio, 16),
    color_depth: readDeviceValue(() => screen.colorDepth),
    time_zone: readDeviceValue(() => Intl.DateTimeFormat().resolvedOptions().timeZone),
    platform: readDeviceValue(() => navigator.platform),
    touch_points: readDeviceValue(() => navigator.maxTouchPoints),
  };
}

/** Fallback visitor id when FingerprintJS is not configured. */

function fallbackVisitorId() {

  const parts = [

    navigator.userAgent,

    navigator.language,

    ...screenSides(),

    screen.colorDepth,

    Intl.DateTimeFormat().resolvedOptions().timeZone,

  ].join("|");

  let hash = 0;

  for (let i = 0; i < parts.length; i += 1) {

    hash = (hash << 5) - hash + parts.charCodeAt(i);

    hash |= 0;

  }

  return `fb_${Math.abs(hash)}`;

}



/** True when SubtleCrypto is safe to use (HTTPS or localhost). */
function canUseSubtleCrypto() {
  return Boolean(globalThis.isSecureContext && globalThis.crypto?.subtle);
}

/** HMAC-SHA256 hex digest; SubtleCrypto on secure contexts, pure JS otherwise. */
async function hmacSha256Hex(key, message) {
  if (!key) {
    throw new Error("challenge_secret_missing");
  }
  if (canUseSubtleCrypto()) {
    try {
      const enc = new TextEncoder();
      const cryptoKey = await crypto.subtle.importKey(
        "raw",
        enc.encode(key),
        { name: "HMAC", hash: "SHA-256" },
        false,
        ["sign"],
      );
      const sig = await crypto.subtle.sign("HMAC", cryptoKey, enc.encode(message));
      return Array.from(new Uint8Array(sig))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
    } catch (err) {
      console.warn("SubtleCrypto HMAC failed, using pure JS", err);
    }
  }
  return pureHmacSha256Hex(key, message);
}

/** HMAC proof binding token + visitor_id to the precheck-issued secret. */
async function computeChallengeProof(secret, verifyToken, visitorId) {
  return hmacSha256Hex(secret, `${verifyToken}:${visitorId}`);
}

/** Pure-JS HMAC-SHA256 for LAN HTTP dev (no secure context / no crypto.subtle). */
function pureHmacSha256Hex(key, message) {
  const enc = new TextEncoder();
  let keyBytes = enc.encode(key);
  const msgBytes = enc.encode(message);
  if (keyBytes.length > 64) {
    keyBytes = sha256Bytes(keyBytes);
  }
  if (keyBytes.length < 64) {
    const padded = new Uint8Array(64);
    padded.set(keyBytes);
    keyBytes = padded;
  }
  const outerKeyPad = new Uint8Array(64);
  const innerKeyPad = new Uint8Array(64);
  for (let i = 0; i < 64; i += 1) {
    outerKeyPad[i] = keyBytes[i] ^ 0x5c;
    innerKeyPad[i] = keyBytes[i] ^ 0x36;
  }
  const inner = sha256Bytes(concatBytes(innerKeyPad, msgBytes));
  return bytesToHex(sha256Bytes(concatBytes(outerKeyPad, inner)));
}

function concatBytes(a, b) {
  const out = new Uint8Array(a.length + b.length);
  out.set(a, 0);
  out.set(b, a.length);
  return out;
}

function bytesToHex(bytes) {
  return Array.from(bytes)
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function sha256Bytes(data) {
  const K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ]);
  let h0 = 0x6a09e667;
  let h1 = 0xbb67ae85;
  let h2 = 0x3c6ef372;
  let h3 = 0xa54ff53a;
  let h4 = 0x510e527f;
  let h5 = 0x9b05688c;
  let h6 = 0x1f83d9ab;
  let h7 = 0x5be0cd19;
  const withLength = new Uint8Array(((data.length + 9 + 63) >> 6) << 6);
  withLength.set(data);
  withLength[data.length] = 0x80;
  const bitLen = data.length * 8;
  const view = new DataView(withLength.buffer);
  view.setUint32(withLength.length - 4, bitLen >>> 0, false);
  view.setUint32(withLength.length - 8, Math.floor(bitLen / 0x100000000), false);
  const w = new Uint32Array(64);
  for (let offset = 0; offset < withLength.length; offset += 64) {
    for (let i = 0; i < 16; i += 1) {
      w[i] = view.getUint32(offset + i * 4, false);
    }
    for (let i = 16; i < 64; i += 1) {
      const s0 =
        rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3);
      const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let a = h0;
    let b = h1;
    let c = h2;
    let d = h3;
    let e = h4;
    let f = h5;
    let g = h6;
    let h = h7;
    for (let i = 0; i < 64; i += 1) {
      const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const t1 = (h + S1 + ch + K[i] + w[i]) >>> 0;
      const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (S0 + maj) >>> 0;
      h = g;
      g = f;
      f = e;
      e = (d + t1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (t1 + t2) >>> 0;
    }
    h0 = (h0 + a) >>> 0;
    h1 = (h1 + b) >>> 0;
    h2 = (h2 + c) >>> 0;
    h3 = (h3 + d) >>> 0;
    h4 = (h4 + e) >>> 0;
    h5 = (h5 + f) >>> 0;
    h6 = (h6 + g) >>> 0;
    h7 = (h7 + h) >>> 0;
  }
  const out = new Uint8Array(32);
  const outView = new DataView(out.buffer);
  outView.setUint32(0, h0, false);
  outView.setUint32(4, h1, false);
  outView.setUint32(8, h2, false);
  outView.setUint32(12, h3, false);
  outView.setUint32(16, h4, false);
  outView.setUint32(20, h5, false);
  outView.setUint32(24, h6, false);
  outView.setUint32(28, h7, false);
  return out;
}

function rotr(x, n) {
  return (x >>> n) | (x << (32 - n));
}


const FINGERPRINT_WAIT_MS = 4000;

/** The library is a third-party request that may never be answered: wait only so long. */
function fingerprintScriptSettled() {
  // The window's load event follows every script that loaded or failed.
  if (window.FingerprintJS || document.readyState === "complete") return Promise.resolve();
  return new Promise((resolve) => {
    window.addEventListener("load", resolve, { once: true });
    setTimeout(resolve, FINGERPRINT_WAIT_MS);
  });
}

async function loadFingerprint() {
  const deviceToken = getOrCreateDeviceToken();

  const pre = await fetch("/api/verify/precheck", {

    method: "POST",

    headers: { "Content-Type": "application/json" },

    body: JSON.stringify({
      token,
      visitor_id: fallbackVisitorId(),
      device_token: deviceToken,
      device_profile: collectDeviceProfile(),
    }),

  });



  if (!pre.ok) {
    await handlePrecheckFailure(pre);
    return null;
  }



  const data = await pre.json();

  if (!data.allowed) {

    show("blocked");

    return null;

  }



  let visitorId = fallbackVisitorId();

  let requestId = null;
  let fingerprintConfidence = null;

  await fingerprintScriptSettled();



  if (data.fingerprint_public_key) {

    try {

      if (window.FingerprintJS) {

        const agent = await window.FingerprintJS.load();

        const result = await agent.get();

        visitorId = result.visitorId;

        requestId = result.requestId;
        fingerprintConfidence = result.confidence?.score ?? null;

      }

    } catch (err) {

      console.warn("FingerprintJS unavailable, using fallback", err);

    }

  } else if (window.FingerprintJS) {

    try {

      const agent = await window.FingerprintJS.load();

      const result = await agent.get();

      visitorId = result.visitorId;

      requestId = result.requestId;
      fingerprintConfidence = result.confidence?.score ?? null;

    } catch (err) {

      console.warn("FingerprintJS OSS failed", err);

    }

  }



  const pre2 = await fetch("/api/verify/precheck", {

    method: "POST",

    headers: { "Content-Type": "application/json" },

    body: JSON.stringify({
      token,
      visitor_id: visitorId,
      request_id: requestId,
      fingerprint_confidence: fingerprintConfidence,
      device_token: deviceToken,
      device_profile: collectDeviceProfile(),
    }),

  });

  if (!pre2.ok) {
    await handlePrecheckFailure(pre2);
    return null;
  }

  const finalCheck = await pre2.json();

  if (!finalCheck.allowed) {

    show("blocked");

    return null;

  }



  return {

    visitorId,

    requestId,
    fingerprintConfidence,

    deviceToken,

    sentence: finalCheck.sentence,

    challengeSecret: finalCheck.challenge_secret,

  };

}



const keystrokes = [];
const inputTimings = [];
const MIN_KEY_EVENTS_FOR_RHYTHM = 8;
const MAX_SENT_EVENTS = 500; // the server refuses a longer list
const MIN_TYPING_MS = 3000; // the server's floor for a sample (R9c)

let startTime = null;
// When the box was tapped, and how much of its text came more than one character at a time.
let focusTime = null;
let bulkChars = 0;

let errorCount = 0;



function attachKeystrokeCapture(input) {

  let lastUp = null;
  let lastInput = null;
  let lastLength = 0;



  input.addEventListener("keydown", (e) => {

    if (e.isComposing) return;

    if (["Shift", "Control", "Alt", "Meta", "CapsLock"].includes(e.key)) return;

    const now = performance.now();

    if (!startTime) startTime = now;

    const flight = lastUp === null ? 0 : now - lastUp;

    keystrokes.push({

      key: e.key,

      down: now - startTime,

      up: null,

      flight,

    });

  });



  input.addEventListener("keyup", (e) => {

    if (["Shift", "Control", "Alt", "Meta", "CapsLock"].includes(e.key)) return;

    const now = performance.now();

    lastUp = now;

    for (let i = keystrokes.length - 1; i >= 0; i -= 1) {

      if (keystrokes[i].key === e.key && keystrokes[i].up === null) {

        keystrokes[i].up = now - startTime;

        break;

      }

    }

  });

  // What was typed before the box was emptied is not part of the sample that is sent.
  const restart = () => {
    keystrokes.length = 0;
    inputTimings.length = 0;
    startTime = null;
    lastUp = null;
    lastInput = null;
    lastLength = 0;
    bulkChars = 0;
    focusTime = document.activeElement === input ? performance.now() : null;
  };

  input.addEventListener("focus", () => {
    if (focusTime === null) focusTime = performance.now();
  });

  input.addEventListener("input", () => {
    if (!input.value) {
      restart();
      return;
    }
    const grown = input.value.length - lastLength;
    if (grown > 1) bulkChars += grown;
    lastLength = input.value.length;
    const now = performance.now();
    if (!startTime) startTime = now;
    inputTimings.push({
      key: "input",
      down: now - startTime,
      up: now - startTime,
      flight: lastInput === null ? 0 : now - lastInput,
    });
    lastInput = now;
  });



  input.addEventListener("paste", (e) => {

    e.preventDefault();

    errorCount += 1;

    $("match-hint").textContent = "Please type the sentence manually.";

    $("match-hint").className = "hint match-bad";

    input.value = "";
    restart(); // emptying the box from here fires no input event

  });

}

/** The newest events the server takes, with their clock starting at the first one kept. */
function newestEvents(events) {
  if (events.length <= MAX_SENT_EVENTS) return events;
  const kept = events.slice(-MAX_SENT_EVENTS);
  const start = kept[0].down;
  return kept.map((e) => ({ ...e, down: e.down - start, up: e.up - start }));
}

function spanMs(events) {
  return events.length ? events[events.length - 1].up - events[0].down : 0;
}

/** True when the server would read these input timings as constant (its R9c floors). */
function isConstant(events) {
  const gaps = events.slice(1).map((e) => e.flight);
  if (gaps.length < 3) return false;
  const mean = gaps.reduce((sum, gap) => sum + gap, 0) / gaps.length;
  const variance = gaps.reduce((sum, gap) => sum + (gap - mean) ** 2, 0) / gaps.length;
  return Math.sqrt(variance) / mean < (gaps.length >= 10 ? 0.12 : 0.08);
}

/** The input events with their clock started when the box was tapped. */
function sinceFocus(events) {
  // The wait in front would be one outlier that makes constant timing look varied.
  if (focusTime === null || !events.length || isConstant(events)) return events;
  const wait = events[0].down + startTime - focusTime;
  if (wait <= 0 || wait + spanMs(events) < MIN_TYPING_MS) return events;
  const shifted = events.map((e) => ({ ...e, down: e.down + wait, up: e.up + wait }));
  shifted[0].flight = wait;
  return [{ key: "input", down: events[0].down, up: events[0].down, flight: 0 }, ...shifted];
}

function selectedKeystrokeCapture(text) {
  const usableKeyEvents = keystrokes.filter(
    (event) => event.up !== null && Number.isFinite(event.flight),
  );
  const mostlyBulk = bulkChars > text.length / 2;
  // A quick correction must not stand for the whole of a sentence that was not typed by keys.
  const keysCoverTheTyping =
    spanMs(usableKeyEvents) >= MIN_TYPING_MS ||
    (!mostlyBulk && spanMs(inputTimings) < MIN_TYPING_MS);
  if (usableKeyEvents.length >= MIN_KEY_EVENTS_FOR_RHYTHM && keysCoverTheTyping) {
    return { events: newestEvents(usableKeyEvents), method: "key_events" };
  }
  const events =
    mostlyBulk && spanMs(inputTimings) < MIN_TYPING_MS ? sinceFocus(inputTimings) : inputTimings;
  return { events: newestEvents(events), method: "input_timing" };
}



function validateTyping(input, expected) {

  // What is sent is trimmed, so white space around the sentence is not a mistake.
  const typed = input.value.trim();

  if (typed === expected) {

    $("match-hint").textContent = "Sentence matches.";

    $("match-hint").className = "hint match-ok";

    return true;

  }

  if (expected.startsWith(typed)) {

    $("match-hint").textContent = "Keep typing…";

    $("match-hint").className = "hint";

    return false;

  }

  $("match-hint").textContent = "Character mismatch — check spelling.";

  $("match-hint").className = "hint match-bad";

  errorCount += 1;

  return false;

}



function calcWpm(text, durationMs) {

  if (!durationMs) return null;

  const words = text.trim().split(/\s+/).length;

  return Math.round((words / durationMs) * 60000);

}



async function submit(session) {
  const input = $("typed");
  const privacy = $("privacy");
  const sentence = session.sentence;

  if (!validateTyping(input, sentence) || !privacy.checked) return;

  $("submit").disabled = true;
  $("match-hint").textContent = "Submitting…";
  $("match-hint").className = "hint";

  try {
    const capture = selectedKeystrokeCapture(input.value);
    const durationMs =
      capture.events.length > 0
        ? capture.events[capture.events.length - 1].down + 500
        : 0;

    if (!session.challengeSecret) {
      throw new Error("challenge_secret_missing");
    }

    const challengeProof = await computeChallengeProof(
      session.challengeSecret,
      token,
      session.visitorId,
    );

    const res = await fetch("/api/verify/submit", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        token,
        visitor_id: session.visitorId,
        request_id: session.requestId,
        fingerprint_confidence: session.fingerprintConfidence,
        device_token: session.deviceToken,
        device_profile: collectDeviceProfile(),
        device_type: deviceType(),
        capture_method: capture.method,
        typed_text: input.value.trim(),
        keystrokes: capture.events,
        wpm: calcWpm(input.value, durationMs),
        error_count: errorCount,
        privacy_accepted: true,
        env_flags: collectEnvFlags(),
        challenge_proof: challengeProof,
      }),
    });

    if (!res.ok) {
      const detail = await readErrorDetail(res);
      if (isLinkExpiredDetail(detail, res.status)) {
        showExpiredLink(detail);
        return;
      }
      let msg = SUBMIT_FAILED_MESSAGE;
      if (typeof detail === "string") {
        msg = SUBMIT_REFUSAL_MESSAGES[detail] || SUBMIT_FAILED_MESSAGE;
      } else if (detail && typeof detail === "object" && detail.message) {
        msg = String(detail.message);
      }
      if (res.status === 429) msg = RATE_LIMIT_MESSAGE;
      if (res.status >= 500) msg = SUBMIT_SERVER_ERROR_MESSAGE;
      $("match-hint").textContent = msg;
      $("match-hint").className = "hint match-bad";
      $("submit").disabled = false;
      return;
    }

    const result = await res.json();
    if (result.decision === "approve") {
      show("success");
      setTimeout(() => {
        window.location.href = "tg://";
      }, 1200);
    } else if (result.decision === "pending" || result.decision === "flag") {
      show("pending");
    } else if (result.decision === "request_gone") {
      showError("Your request to join is no longer open. Ask to join the chat again.");
    } else if (result.decision === "unavailable") {
      show("error");
      $("error-text").textContent = "This verification could not be completed.";
    } else {
      show("blocked");
    }
  } catch (err) {
    console.error("verify submit failed", err);
    $("match-hint").textContent =
      `Could not submit verification. ${SUBMIT_SERVER_ERROR_MESSAGE}`;
    $("match-hint").className = "hint match-bad";
    $("submit").disabled = false;
  }
}



async function main() {

  if (!token) {

    show("error");

    $("error-text").textContent = "Missing verification token.";

    return;

  }



  let session = null;
  try {
    session = await loadFingerprint();
  } catch (err) {
    console.error("verify precheck failed", err);
    showError(SERVER_ERROR_MESSAGE);
    return;
  }

  if (!session) return;



  $("sentence").textContent = `"${session.sentence}"`;

  const input = $("typed");

  attachKeystrokeCapture(input);



  const update = () => {

    const ok = validateTyping(input, session.sentence);

    $("submit").disabled = !(ok && $("privacy").checked);

  };



  input.addEventListener("input", update);

  $("privacy").addEventListener("change", update);

  $("submit").addEventListener("click", () => submit(session));



  show("form");

}



main();


