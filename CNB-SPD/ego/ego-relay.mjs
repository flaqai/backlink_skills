// The Python host supplies config. Only pages owned by this run enter the relay.
const fs = await import("node:fs");
let task;
async function checkSpace() {
  if (fs.existsSync(config.stop) && !config.cleanup) throw Error("run stopped");
  const spaces = await listTaskSpaces();
  const matching = spaces.filter(s => s.name === config.name);
  if (matching.length > 1) throw Error("ambiguous run space");
  const found = matching[0];
  if (found && (found.ownership !== "agent" || found.profileId !== config.profile ||
      found.profileName !== config.profileName || (task && found.id !== task.spaceId))) {
    throw Error("brand, space, or ownership mismatch");
  }
  if (task && !found) throw Error("run space no longer exists");
  return found;
}
const profile = (await profiles()).find(p => p.id === config.profile);
if (!profile || profile.name !== config.profileName) throw Error("brand profile mismatch");
const existing = await checkSpace();
if (config.cleanup) {
  if (existing) {
    if (config.preserve || !config.spaceId || existing.id !== config.spaceId) throw Error("refusing to release a different space");
    task = await useTaskSpace(existing.id);
    await checkSpace();
    if ((await task.tabs()).some(p => p.openedBy !== "agent")) throw Error("shared space");
    await task.finish({keep: []});
  }
  if ((await listTaskSpaces()).some(s => s.name === config.name || s.id === config.spaceId))
    throw Error("space release not confirmed");
  console.log("CNB_SPACE_RELEASED");
} else {
  // A crash can leave pages with unresolved receipts. Starting over is explicit.
  if (existing) throw Error("run space already exists");
  task = await createTaskSpace(config.name, {profileId: config.profile});
  await checkSpace();
  await relay();
}

async function relay() {
  const tabs = new Map();
  const clients = new Map();
  const inspectors = new Set();
  const ws = new WebSocket(config.relay);
  await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
  const send = msg => { if (ws.readyState === 1) ws.send(JSON.stringify(msg)); };
  let open = true;
  let active = false;
  let serial = 0;
  const notify = (method, params, sessionId) => send({method, params, sessionId});
  const first = task.page("p1");
  const version = await first.cdp("Browser.getVersion");

  function attach(entry) {
    const sessionId = "page-" + ++serial;
    clients.set(sessionId, entry);
    notify("Target.attachedToTarget", {sessionId, targetInfo: entry.info, waitingForDebugger: false});
    return sessionId;
  }

  async function enroll(page) {
    const tab = (await task.tabs()).find(t => t.label === page.label);
    if (tab?.openedBy !== "agent") throw Error("page belongs to the user");
    // The shell's new-tab page can emit old subframe events during attach.
    await page.goto("about:blank");
    await page.events();
    const {targetInfo: info} = await page.cdp("Target.getTargetInfo");
    if (info.targetId !== page.targetId || info.type !== "page" ||
        !["about:blank", "chrome://newtab/", "chrome://new-tab-page/", ""].includes(info.url)) {
      throw Error("new blank page required");
    }
    const entry = {page, info};
    tabs.set(info.targetId, entry);
    if (active) attach(entry);
    return entry;
  }

  async function closePage(entry) {
    if (!entry || !tabs.has(entry.info.targetId)) throw Error("unmanaged page");
    await entry.page.close();
    tabs.delete(entry.info.targetId);
    for (const [sessionId, value] of clients) {
      if (value === entry) {
        clients.delete(sessionId);
        notify("Target.detachedFromTarget", {sessionId, targetId: entry.info.targetId});
      }
    }
    return {success: true};
  }

  function checkNavigation(url) {
    // Only the new brand session can request a single, exact public target preview.
    if (config.preview && url === config.preview) {
      delete config.preview;
      return;
    }
    const origin = new URL(url).origin;
    const origins = JSON.parse(fs.readFileSync(config.origins, "utf8"));
    if (!origins.includes(origin)) throw Error("navigation outside assigned origins");
  }

  async function handle({method, params = {}, sessionId}) {
    if (fs.existsSync(config.stop)) throw Error("run stopped");
    // CNB captures the original tab/window through short-lived inspection sessions.
    // Do not expose the real browser session or targets outside this space.
    if (!sessionId && method === "Target.attachToBrowserTarget") {
      await checkSpace();
      const id = "inspect-" + ++serial;
      inspectors.add(id);
      return {sessionId: id};
    }
    if (inspectors.has(sessionId)) {
      await checkSpace();
      if (method === "Target.attachToTarget" && tabs.has(params.targetId)) {
        const tab = tabs.get(params.targetId);
        const id = "inspect-page-" + ++serial;
        clients.set(id, tab);
        notify("Target.attachedToTarget", {sessionId: id, targetInfo: tab.info, waitingForDebugger: false}, sessionId);
        return {sessionId: id};
      }
      if (method === "Target.detachFromTarget" && params.sessionId?.startsWith("inspect-page-")) {
        clients.delete(params.sessionId);
        return {};
      }
      if (method === "Browser.getWindowForTarget" && tabs.has(params.targetId)) {
        return task.cdp(method, {targetId: params.targetId});
      }
      throw Error("unsupported inspection command");
    }
    const entry = clients.get(sessionId);
    if (sessionId && !entry) throw Error("unknown page");
    if (!sessionId) {
      if (method === "Browser.getVersion") return version;
      if (method === "Target.setAutoAttach") {
        if (!active && params.autoAttach) {
          active = true;
          for (const tab of tabs.values()) attach(tab);
        }
        return {};
      }
      if (method === "Target.createTarget") {
        if (params.url !== "about:blank") throw Error("new blank page required");
        await checkSpace();
        const tab = await enroll(await task.newPage());
        return {targetId: tab.info.targetId};
      }
      if (method === "Target.getTargets") return {targetInfos: [...tabs.values()].map(t => t.info)};
      if (method === "Target.getTargetInfo") {
        const info = tabs.get(params.targetId)?.info;
        if (params.targetId && !info) throw Error("unmanaged page");
        return {targetInfo: info || {type: "browser", targetId: "cnb-ego-space", url: "", title: "", attached: true}};
      }
      if (method === "Target.attachToTarget" && tabs.has(params.targetId)) {
        return {sessionId: attach(tabs.get(params.targetId))};
      }
      if (method === "Target.detachFromTarget") {
        inspectors.delete(params.sessionId);
        clients.delete(params.sessionId);
        return {};
      }
      if (method === "Target.closeTarget") {
        await checkSpace();
        return closePage(tabs.get(params.targetId));
      }
      if (method === "Browser.getWindowForTarget" && tabs.has(params.targetId)) return task.cdp(method, params);
      throw Error("unsupported browser command");
    }
    if (method === "Target.getTargetInfo") return {targetInfo: entry.info};
    if (sessionId.startsWith("inspect-page-")) throw Error("inspection only");
    if (method === "Target.setAutoAttach" || method === "Runtime.runIfWaitingForDebugger") return {};
    if (/^(Target|Browser|Storage)\./.test(method) || /cookie|clearBrowser|bypass/i.test(method)) {
      throw Error("outside page scope");
    }
    if (/^(Input|Runtime)\./.test(method) || method === "Page.navigate" || method === "Page.close") {
      await checkSpace();
    }
    if (method === "Page.close") return closePage(entry);
    if (method === "Page.navigate") checkNavigation(params.url);
    if (fs.existsSync(config.stop)) throw Error("run stopped");
    return entry.page.cdp(method, params, {timeout: 20000});
  }

  await enroll(first);
  ws.onclose = () => { open = false; };
  // Concurrent space checks can invert mousePressed/mouseReleased. Keep input
  // ordered within this space without blocking reads or navigation responses.
  let inputs = Promise.resolve();
  ws.onmessage = event => {
    const message = JSON.parse(event.data);
    if (message.method.startsWith("Input.")) {
      inputs = inputs.then(() => dispatch(message));
    } else {
      void dispatch(message);
    }
  };
  async function dispatch(message) {
    try {
      const result = await handle(message);
      send({id: message.id, sessionId: message.sessionId, result: result || {}});
    } catch (error) {
      send({id: message.id, sessionId: message.sessionId, error: {
        code: -32000, message: String(error.message).replace(/https?:\S+/g, "[url]").slice(0, 120)
      }});
    }
  }
  send({ready: true, spaceId: task.spaceId, profileId: profile.id, name: config.name});
  while (open && !fs.existsSync(config.stop)) {
    for (const entry of tabs.values()) {
      if (!active) continue;
      let events;
      try {
        events = await entry.page.events();
      } catch (error) {
        if (!tabs.has(entry.info.targetId)) continue;
        throw error;
      }
      for (const event of events) {
        if (/^(Target|Browser)\./.test(event.method)) continue;
        for (const [sessionId, tab] of clients) {
          if (tab === entry) notify(event.method, event.params, sessionId);
        }
      }
    }
    await new Promise(resolve => setTimeout(resolve, 35));
  }
  ws.close();
}
