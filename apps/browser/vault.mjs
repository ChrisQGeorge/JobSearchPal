// Vault helper for the auto-apply browser.
//
// The agent never sees stored passwords / TOTP codes. When it needs one it
// focuses the field (via Playwright MCP) and asks the JobSearchPal API,
// which decrypts the secret and posts it here; we type it into whatever
// element currently has focus — but only if that element's page/frame is
// on the credential's own domain, so a look-alike page can't harvest it.
//
//   GET  /health   → { ok, connected, tabs: [{ url, title }] }
//   POST /type     → { text, domain } — insert text into the focused field
//   POST /reset    → close extra tabs, leave one on about:blank
//
// Internal docker network only; every request carries x-browser-key.

import http from "node:http";
import { chromium } from "playwright-core";

const KEY = process.env.BROWSER_KEY || "";
const CDP = "http://127.0.0.1:9222";
const PORT = 8932;

let browserPromise = null;

async function browser() {
  if (browserPromise) {
    const b = await browserPromise.catch(() => null);
    if (b && b.isConnected()) return b;
  }
  browserPromise = chromium.connectOverCDP(CDP, { timeout: 15000 });
  return browserPromise;
}

async function pages() {
  const b = await browser();
  return b.contexts().flatMap((c) => c.pages());
}

function hostOf(url) {
  try {
    return new URL(url).hostname.toLowerCase();
  } catch {
    return "";
  }
}

function onDomain(host, domain) {
  const d = String(domain || "").toLowerCase().replace(/^\.+/, "");
  return Boolean(d) && (host === d || host.endsWith("." + d));
}

// The frame (any page, any depth) whose document has focus on an editable
// element. Most recently opened pages are checked first.
async function focusedFrame() {
  for (const page of (await pages()).reverse()) {
    for (const frame of page.frames()) {
      try {
        const ok = await frame.evaluate(() => {
          const e = document.activeElement;
          if (!e || !document.hasFocus()) return false;
          const tag = e.tagName;
          return tag === "INPUT" || tag === "TEXTAREA" || e.isContentEditable;
        });
        if (ok) return { page, frame };
      } catch {
        /* detached / cross-process frame — skip */
      }
    }
  }
  return null;
}

function send(res, status, body) {
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
}

async function readJson(req) {
  let raw = "";
  for await (const chunk of req) {
    raw += chunk;
    if (raw.length > 64 * 1024) throw new Error("body too large");
  }
  return raw ? JSON.parse(raw) : {};
}

const server = http.createServer(async (req, res) => {
  if (KEY && req.headers["x-browser-key"] !== KEY) return send(res, 401, { error: "unauthorized" });
  try {
    if (req.method === "GET" && req.url === "/health") {
      try {
        const ps = await pages();
        const tabs = await Promise.all(
          ps.map(async (p) => ({ url: p.url(), title: await p.title().catch(() => "") })),
        );
        return send(res, 200, { ok: true, connected: true, tabs });
      } catch (e) {
        return send(res, 200, { ok: true, connected: false, error: String(e).slice(0, 300) });
      }
    }
    if (req.method === "POST" && req.url === "/type") {
      const { text, domain } = await readJson(req);
      if (typeof text !== "string" || !text) return send(res, 400, { error: "text required" });
      const hit = await focusedFrame();
      if (!hit) {
        return send(res, 409, {
          error: "No input field has focus. Click the field first (browser_click), then ask again.",
        });
      }
      const url = hit.frame.url();
      const host = hostOf(url);
      if (!onDomain(host, domain)) {
        // Never type a secret into a page that isn't the credential's site.
        return send(res, 409, {
          error: `The focused field is on ${host || "an unknown page"}, not ${domain} — refusing to type this credential there.`,
          host,
        });
      }
      await hit.page.keyboard.insertText(text);
      return send(res, 200, { ok: true, host });
    }
    if (req.method === "POST" && req.url === "/reset") {
      const ps = await pages();
      for (const p of ps.slice(1)) await p.close().catch(() => {});
      if (ps[0]) await ps[0].goto("about:blank").catch(() => {});
      return send(res, 200, { ok: true });
    }
    return send(res, 404, { error: "not found" });
  } catch (e) {
    return send(res, 500, { error: String(e).slice(0, 500) });
  }
});

server.listen(PORT, "0.0.0.0", () => console.log(`vault helper on :${PORT}`));
