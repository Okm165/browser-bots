#!/usr/bin/env node
// Minimal Chrome DevTools Protocol probe (Node >= 22 built-in WebSocket/fetch).
// Usage: node lib/cdp_probe.mjs <cdp-port|http-url> <target-url> [--expr <js>] [--wait-ms <ms>]
// Prints one JSON object: {ok,title,url,result,bodyTextLength,bodyHtmlLength}
// Exits 0 on success, 1 on failure (error printed as JSON on stderr).

const args = process.argv.slice(2);
if (args.length < 2) {
  console.error(JSON.stringify({ ok: false, error: "usage: cdp_probe.mjs <cdp> <url> [--expr js] [--wait-ms ms]" }));
  process.exit(2);
}

let cdpArg = args[0];
const targetUrl = args[1];
let expr = "document.title";
let waitMs = 3000;
for (let i = 2; i < args.length; i++) {
  if (args[i] === "--expr" && i + 1 < args.length) {
    expr = args[++i];
  } else if (args[i] === "--wait-ms" && i + 1 < args.length) {
    waitMs = Number(args[++i]) || 3000;
  } else {
    console.error(JSON.stringify({ ok: false, error: `unknown argument: ${args[i]}` }));
    process.exit(2);
  }
}

const base = cdpArg.startsWith("http://") || cdpArg.startsWith("https://")
  ? cdpArg.replace(/\/$/, "")
  : `http://127.0.0.1:${cdpArg}`;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function main() {
  const deadline = setTimeout(() => {
    console.error(JSON.stringify({ ok: false, error: "cdp_probe timed out" }));
    process.exit(1);
  }, 30000);
  deadline.unref();

  const versionResp = await fetch(`${base}/json/version`);
  if (!versionResp.ok) throw new Error(`/json/version HTTP ${versionResp.status}`);
  const version = await versionResp.json();
  if (!version.webSocketDebuggerUrl) throw new Error("no webSocketDebuggerUrl in /json/version");

  const ws = new WebSocket(version.webSocketDebuggerUrl);
  let nextId = 1;
  const pending = new Map();
  const eventWaiters = [];

  ws.addEventListener("message", (evt) => {
    let msg;
    try {
      msg = JSON.parse(typeof evt.data === "string" ? evt.data : String(evt.data));
    } catch {
      return;
    }
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(`${msg.error.message || JSON.stringify(msg.error)}`));
      else resolve(msg.result);
      return;
    }
    if (msg.method) {
      for (const waiter of [...eventWaiters]) {
        if (waiter.method === msg.method && (!waiter.sessionId || waiter.sessionId === msg.sessionId)) {
          eventWaiters.splice(eventWaiters.indexOf(waiter), 1);
          waiter.resolve(msg.params);
        }
      }
    }
  });

  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("websocket open timeout")), 5000);
    ws.addEventListener("open", () => { clearTimeout(timer); resolve(); });
    ws.addEventListener("error", () => { clearTimeout(timer); reject(new Error("websocket error")); });
  });

  const send = (method, params = {}, sessionId = undefined) => {
    const id = nextId++;
    const payload = { id, method, params };
    if (sessionId) payload.sessionId = sessionId;
    return new Promise((resolve, reject) => {
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify(payload));
      setTimeout(() => {
        if (pending.has(id)) {
          pending.delete(id);
          reject(new Error(`${method} timed out`));
        }
      }, 20000).unref();
    });
  };

  const waitEvent = (method, sessionId, timeoutMs) =>
    new Promise((resolve) => {
      const waiter = { method, sessionId, resolve };
      eventWaiters.push(waiter);
      setTimeout(() => {
        const idx = eventWaiters.indexOf(waiter);
        if (idx >= 0) {
          eventWaiters.splice(idx, 1);
          resolve(null);
        }
      }, timeoutMs).unref();
    });

  const { targetId } = await send("Target.createTarget", { url: "about:blank" });
  const { sessionId } = await send("Target.attachToTarget", { targetId, flatten: true });
  await send("Page.enable", {}, sessionId);
  await send("Runtime.enable", {}, sessionId);

  const loadPromise = waitEvent("Page.loadEventFired", sessionId, waitMs);
  await send("Page.navigate", { url: targetUrl }, sessionId);
  await loadPromise;
  await sleep(250);

  const evaluate = async (expression) => {
    const res = await send(
      "Runtime.evaluate",
      { expression, returnByValue: true, awaitPromise: true },
      sessionId,
    );
    if (res.exceptionDetails) {
      const desc = res.exceptionDetails.exception?.description || res.exceptionDetails.text || "eval exception";
      throw new Error(`Runtime.evaluate failed: ${desc}`);
    }
    return res.result ? res.result.value : undefined;
  };

  const title = await evaluate("document.title");
  const url = await evaluate("location.href");
  const result = await evaluate(expr);
  const bodyTextLength = await evaluate(
    "document.body ? (document.body.innerText || '').trim().length : 0",
  );
  const bodyHtmlLength = await evaluate(
    "document.body ? document.body.innerHTML.length : 0",
  );

  try {
    await send("Target.closeTarget", { targetId });
  } catch {
    // best effort cleanup
  }
  ws.close();
  console.log(JSON.stringify({
    ok: true,
    title: title ?? "",
    url: url ?? "",
    result: result ?? null,
    bodyTextLength: Number(bodyTextLength) || 0,
    bodyHtmlLength: Number(bodyHtmlLength) || 0,
  }));
}

main().catch((err) => {
  console.error(JSON.stringify({ ok: false, error: String(err && err.message ? err.message : err) }));
  process.exit(1);
});
