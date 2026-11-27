/* Offload: UI for the iPhone Storage Manager helper. No build step, no dependencies. */
(() => {
  "use strict";

  // ---------- tiny helpers ----------
  const $app = document.getElementById("app");
  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
      else if (v === true) el.setAttribute(k, "");
      else el.setAttribute(k, v);
    }
    for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : document.createTextNode(kid));
    return el;
  }
  const fmtBytes = (n) => {
    if (!n) return "0 KB";
    const u = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (n >= 1000 && i < u.length - 1) { n /= 1000; i++; }
    return (n >= 100 || i === 0 ? n.toFixed(0) : n >= 10 ? n.toFixed(1) : n.toFixed(2).replace(/0$/, "")) + " " + u[i];
  };
  const fmtDate = (s) => (s ? new Date(s * 1000).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }) : "");
  const fmtDur = (s) => (s < 60 ? Math.round(s) + "s" : Math.floor(s / 60) + "m " + Math.round(s % 60) + "s");
  const base = (p) => p.slice(p.lastIndexOf("/") + 1);
  const dir = (p) => p.slice(0, p.lastIndexOf("/")) || "/";
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const toast = (msg) => { const t = h("div", { class: "toast", role: "status" }, msg); document.body.append(t); setTimeout(() => t.remove(), 4200); };

  const EXT = {
    photo: "jpg jpeg png heic heif gif webp tif tiff bmp dng raw cr2 nef arw".split(" "),
    video: "mov mp4 m4v avi 3gp mkv hevc".split(" "),
    audio: "m4a mp3 aac wav caf aif aiff flac amr".split(" "),
  };
  const CAT_OF = {};
  for (const [c, l] of Object.entries(EXT)) l.forEach((e) => (CAT_OF[e] = c));
  const catOf = (p) => CAT_OF[p.slice(p.lastIndexOf(".") + 1).toLowerCase()] || "other";
  const CAT_LABEL = { photo: "Photos", video: "Videos", audio: "Audio", other: "Other files", locked: "Read-only system" };
  const CAT_COLOR = { photo: "var(--photo)", video: "var(--video)", audio: "var(--audio)", other: "var(--other)", locked: "var(--locked)" };

  // ---------- connection ----------
  const S = {
    api: null, token: localStorage.getItem("offload.token") || "",
    status: null, device: null, files: null, tree: null,
    sel: new Set(), path: "/", view: "folders", cat: null, q: "", sort: "size", shown: 150,
    scanning: null, dest: "", laptopFree: 0, helperDown: false, needToken: false, job: null,
  };
  const hashTok = new URLSearchParams(location.hash.slice(1)).get("token");
  if (hashTok) { S.token = hashTok; localStorage.setItem("offload.token", hashTok); history.replaceState(null, "", location.pathname + location.search); }

  async function findApi() {
    const cands = [];
    if (/^https?:$/.test(location.protocol) && /^(127\.0\.0\.1|localhost)$/.test(location.hostname)) cands.push(location.origin);
    cands.push("http://127.0.0.1:8765", "http://localhost:8765");
    for (const c of [...new Set(cands)]) {
      try {
        const r = await fetch(c + "/api/ping", { cache: "no-store" });
        if (r.ok && (await r.json()).app === "iphone-storage-manager") return c;
      } catch (_) { /* try next */ }
    }
    return null;
  }
  async function api(path, body) {
    const r = await fetch(S.api + path, {
      method: body ? "POST" : "GET",
      headers: { "X-Token": S.token, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined, cache: "no-store",
    });
    if (r.status === 401) { S.needToken = true; render(); throw new Error("auth"); }
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || "Request failed");
    return j;
  }
  const mediaUrl = (p) => `${S.api}/api/media?token=${encodeURIComponent(S.token)}&path=${encodeURIComponent(p)}`;
  const thumbUrl = (p, w = 240) => `${S.api}/api/thumb?w=${w}&token=${encodeURIComponent(S.token)}&path=${encodeURIComponent(p)}`;

  // ---------- data model ----------
  function buildTree(files) {
    const root = { name: "", path: "/", dir: true, size: 0, count: 0, kids: new Map() };
    for (const [p, size, mtime, kind] of files) {
      const parts = p.split("/").filter(Boolean);
      let n = root;
      n.size += size; n.count++;
      let cur = "";
      parts.forEach((part, i) => {
        cur += "/" + part;
        const last = i === parts.length - 1;
        let k = n.kids.get(part);
        if (!k) { k = { name: part, path: cur, dir: !last, size: 0, count: 0, kids: new Map() }; n.kids.set(part, k); }
        if (last) { k.dir = false; k.size = size; k.mtime = mtime; k.locked = kind === "p"; k.cat = kind === "p" ? "locked" : catOf(p); k.count = 1; if (kind === "p") k.dir = true; }
        else { k.size += size; k.count++; }
        n = k;
      });
    }
    return root;
  }
  const nodeAt = (path) => { let n = S.tree; for (const part of path.split("/").filter(Boolean)) { n = n && n.kids.get(part); } return n; };
  const isSelected = (p) => { for (let q = p; q && q !== "/"; q = dir(q)) if (S.sel.has(q)) return true; return false; };
  function selection() {
    let count = 0, size = 0, ro = 0;
    if (S.files && S.sel.size) for (const f of S.files) if (f[3] === "f" && isSelected(f[0])) { count++; size += f[1]; }
    return { count, size, ro };
  }
  function catTotals() {
    const t = { photo: 0, video: 0, audio: 0, other: 0, locked: 0 }, c = { photo: 0, video: 0, audio: 0, other: 0, locked: 0 };
    for (const [p, s, , k] of S.files || []) { const cat = k === "p" ? "locked" : catOf(p); t[cat] += s; c[cat]++; }
    return { t, c };
  }

  // ---------- items for the current view ----------
  function currentItems() {
    const q = S.q.trim().toLowerCase();
    if (S.view === "all" || q || S.cat) {
      let arr = (S.files || []).filter((f) => f[3] === "f" || S.cat === "locked").map(([p, size, mtime, kind]) => ({
        path: p, name: base(p), dir: kind === "p", size, mtime, cat: kind === "p" ? "locked" : catOf(p), locked: kind === "p", count: 1,
      }));
      if (S.cat) arr = arr.filter((i) => i.cat === S.cat);
      if (q) arr = arr.filter((i) => i.path.toLowerCase().includes(q));
      return { items: sortItems(arr), flat: true };
    }
    const n = nodeAt(S.path) || S.tree;
    const arr = [...n.kids.values()].map((k) => ({ ...k, cat: k.dir && !k.locked ? "folder" : k.cat }));
    return { items: sortItems(arr), flat: false };
  }
  function sortItems(arr) {
    const by = { size: (a, b) => b.size - a.size, date: (a, b) => (b.mtime || 0) - (a.mtime || 0), name: (a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }) }[S.sort];
    return arr.sort((a, b) => (S.sort === "name" ? (b.dir - a.dir) || by(a, b) : by(a, b)));
  }

  // ---------- squarified treemap ----------
  function squarify(items, W, H) {
    const out = [];
    const total = items.reduce((a, b) => a + b.v, 0);
    if (!total) return out;
    let x = 0, y = 0, w = W, hh = H;
    const k = (W * H) / total;
    let rest = items.map((i) => ({ i, a: i.v * k }));
    const worst = (row, side) => {
      const s = row.reduce((a, b) => a + b.a, 0), mx = Math.max(...row.map((r) => r.a)), mn = Math.min(...row.map((r) => r.a));
      return Math.max((side * side * mx) / (s * s), (s * s) / (side * side * mn));
    };
    while (rest.length) {
      const side = Math.min(w, hh);
      let row = [rest[0]], n = 1;
      while (n < rest.length && worst([...row, rest[n]], side) <= worst(row, side)) { row.push(rest[n]); n++; }
      rest = rest.slice(row.length);
      const s = row.reduce((a, b) => a + b.a, 0);
      if (w >= hh) { const cw = s / hh; let cy = y; for (const r of row) { const rh = r.a / cw; out.push({ it: r.i, x, y: cy, w: cw, h: rh }); cy += rh; } x += cw; w -= cw; }
      else { const rh = s / w; let cx = x; for (const r of row) { const rw = r.a / rh; out.push({ it: r.i, x: cx, y, w: rw, h: rh }); cx += rw; } y += rh; hh -= rh; }
    }
    return out;
  }

  // ---------- actions ----------
  function toggleSel(p) {
    if (S.sel.has(p)) S.sel.delete(p);
    else { for (const s of [...S.sel]) if (s.startsWith(p + "/")) S.sel.delete(s); S.sel.add(p); }
    renderMain();
  }
  const selectedPaths = () => (S.files || []).filter((f) => f[3] === "f" && isSelected(f[0])).map((f) => f[0]);

  async function startScan() {
    if (S.scanning) return;
    S.scanning = { files: 0, where: "" };
    S.scanError = "";
    render();
    try {
      let job;
      try { job = await api("/api/scan", {}); }
      catch (e) {
        if (!/already running/i.test(e.message)) throw e;
        job = null; // another page started the scan: wait for its result
      }
      if (job) {
        while (job.state === "running") {
          S.scanning = { files: job.filesDone, where: job.current };
          const el = document.getElementById("scanline"); if (el) el.textContent = `${job.filesDone.toLocaleString()} files found${job.current ? " in " + job.current : ""}`;
          await sleep(500);
          job = await api("/api/jobs/" + job.id);
        }
        if (job.state !== "done") throw new Error(job.message || "Scan failed");
        await loadLibrary();
      } else {
        for (let i = 0; i < 1200 && !S.tree; i++) { await sleep(1500); await loadLibrary(); }
      }
    } catch (e) { if (e.message !== "auth") S.scanError = e.message; }
    S.scanning = null;
    render();
  }
  async function loadLibrary() {
    const { library } = await api("/api/library");
    if (!library) return;
    S.files = library.files; S.device = library.device; S.tree = buildTree(library.files);
    S.sel = new Set(); S.path = "/"; S.shown = 150;
  }

  function modal(node, opts = {}) {
    const scrim = h("div", { class: "scrim", role: "dialog", "aria-modal": "true", onclick: (e) => { if (e.target === scrim && !opts.sticky) close(); } }, node);
    const close = () => { if (opts.onclose) opts.onclose(); scrim.remove(); document.removeEventListener("keydown", esc); };
    const esc = (e) => { if (e.key === "Escape" && !opts.sticky) close(); };
    document.addEventListener("keydown", esc);
    document.body.append(scrim);
    return close;
  }

  function confirmMove(deleteAfter) {
    const { count, size } = selection();
    if (!count) return;
    const input = h("input", { type: "text", value: S.dest, "aria-label": "Folder on your laptop" });
    const enough = S.laptopFree > size + 5e8;
    const close = modal(h("div", { class: "modal" },
      h("h2", {}, deleteAfter ? `Move ${count.toLocaleString()} files to your laptop` : `Copy ${count.toLocaleString()} files to your laptop`),
      h("p", {}, `${fmtBytes(size)} in total. Your laptop has ${fmtBytes(S.laptopFree)} free.`),
      !enough && h("p", { class: "note warn" }, "That is more than your laptop can hold. Pick a folder on a bigger drive, or select fewer files."),
      h("label", {}, "Save to this folder"), input,
      deleteAfter
        ? h("ol", { class: "steps" }, h("li", {}, "Each file is copied to the folder above."), h("li", {}, "The copy is checked against the original, byte for byte."), h("li", {}, "Only then is that file deleted from your iPhone."))
        : h("p", { class: "note" }, "Files stay on your iPhone. Nothing is deleted."),
      deleteAfter && h("p", { class: "note" }, "If a copy fails the check or the cable comes out, that file stays on your iPhone."),
      h("div", { class: "foot" },
        h("button", { class: "btn", onclick: () => close() }, "Cancel"),
        h("button", { class: "btn primary", disabled: !enough, onclick: () => { S.dest = input.value.trim() || S.dest; localStorage.setItem("offload.dest", S.dest); close(); runJob("/api/transfer", { paths: selectedPaths(), dest: S.dest, deleteAfter }, deleteAfter ? "Moving to laptop" : "Copying to laptop"); } }, deleteAfter ? "Move files" : "Copy files"))));
    setTimeout(() => input.focus(), 0);
  }

  function confirmDelete() {
    const { count, size } = selection();
    if (!count) return;
    const input = h("input", { type: "text", placeholder: "Type DELETE", "aria-label": "Type DELETE to confirm", autocomplete: "off" });
    const go = h("button", { class: "btn solid-danger", disabled: true, onclick: () => { close(); runJob("/api/delete", { paths: selectedPaths(), confirm: "DELETE" }, "Deleting from iPhone"); } }, `Delete ${count.toLocaleString()} files`);
    input.addEventListener("input", () => { go.disabled = input.value.trim() !== "DELETE"; });
    const close = modal(h("div", { class: "modal" },
      h("h2", {}, `Delete ${count.toLocaleString()} files from your iPhone`),
      h("p", { class: "note warn" }, `This removes ${fmtBytes(size)} from the iPhone and cannot be undone. Deleted files skip Recently Deleted, and nothing is copied to your laptop.`),
      h("p", {}, "If you have not saved these files somewhere else, choose Move to laptop instead."),
      h("p", { class: "sub" }, "The iPhone can take a minute or more to show the freed space. Photos may show blank tiles for deleted items until it refreshes. With iCloud Photos on, they can come back from iCloud."),
      h("label", {}, "Type DELETE to confirm"), input,
      h("div", { class: "foot" }, h("button", { class: "btn", onclick: () => close() }, "Keep files"), go)));
    setTimeout(() => input.focus(), 0);
  }

  async function runJob(endpoint, body, title) {
    let job;
    try { job = await api(endpoint, body); } catch (e) { if (e.message !== "auth") toast(e.message); return; }
    const meter = h("i"), meterBox = h("div", { class: "meter" }, meter);
    const stats = h("div", { class: "stats" });
    const cur = h("p", { class: "sub", style: { overflowWrap: "anywhere", minHeight: "1.4em" } });
    const res = h("div", { class: "res", hidden: true });
    const foot = h("div", { class: "foot" });
    const head = h("h2", {}, title);
    const msg = h("p", {});
    const stop = h("button", { class: "btn", onclick: () => api(`/api/jobs/${job.id}/cancel`, {}).catch(() => {}) }, "Stop");
    foot.append(stop);
    const close = modal(h("div", { class: "modal wide" }, head, msg, meterBox, stats, cur, res, foot), { sticky: true });
    const t0 = Date.now();
    let last = job;
    while (true) {
      last = await api("/api/jobs/" + job.id).catch(() => last);
      const pct = last.bytesTotal ? last.bytesDone / last.bytesTotal : last.filesTotal ? last.filesDone / last.filesTotal : 0;
      meter.style.width = Math.min(100, pct * 100).toFixed(1) + "%";
      const secs = (Date.now() - t0) / 1000, speed = last.bytesDone / Math.max(secs, 1);
      stats.replaceChildren(
        h("span", {}, h("b", {}, `${last.filesDone}`), ` of ${last.filesTotal} files`),
        h("span", {}, h("b", {}, fmtBytes(last.bytesDone)), last.bytesTotal ? ` of ${fmtBytes(last.bytesTotal)}` : ""),
        endpoint === "/api/transfer" ? h("span", {}, h("b", {}, fmtBytes(speed) + "/s")) : null);
      cur.textContent = last.state === "running" ? last.current : "";
      if (last.state !== "running") break;
      await sleep(400);
    }
    const c = last.counts;
    meterBox.classList.add(last.state === "done" && !c.failed ? "done" : "bad");
    head.textContent = last.state === "cancelled" ? "Stopped" : last.state === "error" ? "Could not finish" : c.failed ? "Finished with problems" : "Done";
    const bits = [];
    if (c.moved) bits.push(`${c.moved} moved to your laptop and removed from the iPhone`);
    if (c.copied) bits.push(`${c.copied} copied`);
    if (c.skipped) bits.push(`${c.skipped} already on the laptop`);
    if (c.deleted) bits.push(`${c.deleted} deleted from the iPhone`);
    if (c.failed) bits.push(`${c.failed} failed and were left on the iPhone`);
    msg.textContent = (last.message ? last.message + " " : "") + (bits.length ? bits.join(", ") + "." : "");
    if (endpoint === "/api/selftest" && last.result) {
      const r = last.result;
      if (last.state === "done") {
        head.textContent = r.spaceReturned ? "Deleting works" : "Deleted, but the space has not shown up yet";
        msg.textContent = r.spaceReturned
          ? `The iPhone created a ${fmtBytes(r.size)} test file, deleted it, and reported the space as free again after ${Math.round(r.secondsToUpdate)} seconds. Deleting from here frees storage.`
          : `The test file was deleted and is gone from the iPhone, but the free-space number had not moved after 45 seconds. iOS can take a few minutes to refresh it. Check Settings > General > iPhone Storage later.`;
        meterBox.className = "meter " + (r.spaceReturned ? "done" : "bad");
      }
    }
    const freed = last.freedBytes || 0;
    if (freed > 0 && last.freeBefore != null && last.freeAfter != null) {
      const gained = last.freeAfter - last.freeBefore;
      const line = h("p", { class: "note" + (gained < freed * 0.5 ? " warn" : "") },
        `Removed ${fmtBytes(freed)} from the iPhone. Free space: ${fmtBytes(last.freeBefore)} before, ${fmtBytes(last.freeAfter)} now.`,
        gained < freed * 0.5 ? " The iPhone has not reported the space yet. iOS often takes a minute or more to update, and Photos may hold on to space until it refreshes. The files are gone from the phone." : "");
      msg.after(line);
    }
    const bad = last.items.filter((i) => i.status === "failed" || i.error);
    if (bad.length) { res.hidden = false; res.replaceChildren(...bad.slice(0, 100).map((i) => h("div", {}, h("span", { class: "s-" + i.status }, i.status), h("span", { title: i.path }, i.error ? `${base(i.path)}: ${i.error}` : base(i.path))))); }
    foot.replaceChildren(
      last.dest && (c.moved || c.copied || c.skipped) ? h("button", { class: "btn", onclick: () => api("/api/open-folder", { path: last.dest }).catch((e) => toast(e.message)) }, "Show folder on laptop") : null,
      h("button", { class: "btn primary", onclick: async () => { close(); await loadLibrary().catch(() => {}); S.sel = new Set(); poll(true); render(); } }, "Done"));
    await loadLibrary().catch(() => {});
    api("/api/config").then((cfg) => { S.laptopFree = cfg.laptopFree; }).catch(() => {});
    renderMain();
    refreshDeviceSoon();
  }

  // iOS reports freed space late, so keep asking for a minute after a delete.
  function refreshDeviceSoon() {
    [3000, 10000, 25000, 60000].forEach((ms) => setTimeout(async () => {
      try { const st = await api("/api/status"); if (st.state === "connected" && st.device) { S.device = st.device; const hdr = document.getElementById("hdr"); if (hdr) hdr.replaceChildren(header()); } } catch (e) { /* ignore */ }
    }, ms));
  }

  function preview(item) {
    const cat = item.cat && item.cat !== "folder" ? item.cat : catOf(item.path);
    const warn = h("p", { class: "note warn", hidden: true },
      "Your browser cannot play this file. iPhone videos often use the HEVC format. Copy it to your laptop and open it in a video player, or try Microsoft Edge or Safari, which play HEVC.");
    const bad = () => { warn.hidden = false; };
    let media;
    if (cat === "video") media = h("video", { controls: true, autoplay: true, playsinline: true, preload: "metadata", src: mediaUrl(item.path), onerror: bad });
    else if (cat === "audio") media = h("audio", { controls: true, autoplay: true, src: mediaUrl(item.path), onerror: bad, style: { width: "100%" } });
    else media = h("img", { src: thumbUrl(item.path, 800), alt: item.name });
    if (media.tagName === "VIDEO") media.addEventListener("error", bad);
    const pick = h("button", { class: "btn primary", onclick: () => { toggleSel(item.path); pick.textContent = isSelected(item.path) ? "Deselect this file" : "Select this file"; } },
      isSelected(item.path) ? "Deselect this file" : "Select this file");
    const close = modal(h("div", { class: "modal wide lightbox" }, media, warn,
      h("p", {}, h("b", {}, item.name), `  ${fmtBytes(item.size)}  ${fmtDate(item.mtime)}`), h("p", { class: "sub" }, item.path),
      h("div", { class: "foot" }, pick, h("button", { class: "btn", onclick: () => close() }, "Close"))),
      { onclose: () => { if (media.pause) media.pause(); media.removeAttribute("src"); if (media.load) media.load(); } });
  }

  // ---------- rendering ----------
  function connectScreen() {
    const cmd = "git clone https://github.com/sunnyrishy/iphone-storage-manager\ncd iphone-storage-manager\n./start.sh";
    const winCmd = "start.bat";
    return h("div", { class: "center" },
      h("div", { class: "brand" }, h("b", {}, "Offload")),
      h("h1", {}, "Free up your iPhone, one big file at a time"),
      h("p", { class: "sub" }, "Offload shows what is filling your iPhone, copies the big stuff to your laptop over USB, checks every copy, and only then removes it from the phone."),
      h("p", {}, "Browsers cannot read an iPhone over USB, so a small helper runs on your laptop. This page talks to it. Nothing is uploaded anywhere."),
      h("h2", { style: { fontSize: "18px", marginTop: "26px" } }, S.helperDown ? "Start the helper on your laptop" : "Helper found"),
      h("p", {}, "Plug in your iPhone, then in a terminal (Mac or Linux):"),
      h("div", { class: "cmd" }, h("code", {}, cmd), h("button", { class: "btn", onclick: () => navigator.clipboard.writeText(cmd.replace(/\n/g, " && ")).then(() => toast("Copied")) }, "Copy")),
      h("p", {}, "On Windows, double-click ", h("b", {}, winCmd), " in the downloaded folder. It needs Python 3.9+, and iTunes or Apple Devices from the Microsoft Store."),
      h("p", { class: "sub" }, "The helper opens this app on your laptop by itself. If this page cannot reach it (Safari blocks that), use the address the helper prints, which is http://127.0.0.1:8765."),
      h("div", { class: "foot", style: { justifyContent: "flex-start" } }, h("button", { class: "btn primary", onclick: () => boot() }, "Check again")),
      h("p", { class: "sub", style: { marginTop: "24px" } }, "Want to look around without a phone? Run ", h("code", {}, "./start.sh --mock"), " for a demo phone with sample files."));
  }
  function tokenScreen() {
    const input = h("input", { type: "text", placeholder: "Connection code", style: { width: "100%", padding: "10px 12px", border: "1px solid var(--line)", borderRadius: "6px" } });
    return h("div", { class: "center" }, h("div", { class: "brand" }, h("b", {}, "Offload")),
      h("h1", {}, "Enter the connection code"),
      h("p", {}, "The helper printed a connection code in its terminal window. Paste it here so only you can control it."),
      input, h("div", { class: "foot", style: { justifyContent: "flex-start" } }, h("button", { class: "btn primary", onclick: () => { S.token = input.value.trim(); localStorage.setItem("offload.token", S.token); S.needToken = false; boot(); } }, "Connect")));
  }
  function phoneScreen() {
    const st = S.status || {};
    const title = { no_device: "Plug in your iPhone", locked: "Unlock your iPhone", trust: "Tap Trust on your iPhone", denied: "Trust was declined", missing_lib: "A helper component is missing", no_driver: "Install Apple's USB driver" }[st.state] || "Cannot reach your iPhone";
    return h("div", { class: "center" }, h("div", { class: "brand" }, h("b", {}, "Offload")),
      h("h1", {}, h("span", { class: "pulse" }), title), h("p", {}, st.message || ""),
      st.state === "trust" && h("p", { class: "sub" }, "A prompt asking to trust this computer appears on the phone after you unlock it. Enter your passcode when asked."),
      h("p", { class: "sub" }, "Checking again every few seconds."));
  }
  function scanScreen() {
    const sc = S.scanning || { files: 0 };
    return h("div", { class: "center" }, h("div", { class: "brand" }, h("b", {}, "Offload")),
      h("h1", {}, h("span", { class: "pulse" }), "Reading your iPhone"),
      h("p", { id: "scanline" }, `${sc.files.toLocaleString()} files found`),
      h("p", { class: "sub" }, "Big libraries take a minute or two. Keep the cable plugged in and the screen unlocked."));
  }

  function scanErrorScreen() {
    return h("div", { class: "center" }, h("div", { class: "brand" }, h("b", {}, "Offload")),
      h("h1", {}, "Could not read your iPhone"), h("p", {}, S.scanError),
      h("p", { class: "sub" }, "Keep the cable plugged in and the phone unlocked, then try again."),
      h("div", { class: "foot", style: { justifyContent: "flex-start" } }, h("button", { class: "btn primary", onclick: () => { S.scanError = ""; startScan(); } }, "Scan again")));
  }

  function header() {
    const d = S.device || {}, { t } = catTotals();
    const seen = t.photo + t.video + t.audio + t.other + t.locked;
    const used = Math.max(0, d.total - d.free), apps = Math.max(0, used - seen);
    const seg = (v, c) => h("i", { style: { width: (v / d.total) * 100 + "%", background: c }, title: fmtBytes(v) });
    return h("header", { class: "top" },
      h("div", {}, h("div", { class: "brand" }, h("b", {}, "Offload"), d.mock && h("span", { class: "badge" }, "Demo phone")),
        h("h1", {}, d.name || "iPhone"), h("div", { class: "sub" }, [d.model, d.ios && "iOS " + d.ios].filter(Boolean).join("  "))),
      h("div", { class: "cap" },
        h("div", { class: "cap-bar", role: "img", "aria-label": `${fmtBytes(d.free)} free of ${fmtBytes(d.total)}` },
          seg(t.photo, "var(--photo)"), seg(t.video, "var(--video)"), seg(t.audio, "var(--audio)"), seg(t.other, "var(--other)"), seg(t.locked, "var(--locked)"), seg(apps, "#6b7b8b")),
        h("div", { class: "cap-text" }, h("span", {}, h("b", {}, fmtBytes(d.free)), " free of ", fmtBytes(d.total)),
          h("span", { title: "Apps, app data and iOS. Apple does not let any computer tool see inside these." }, `${fmtBytes(apps)} in apps and system (not visible here)`))));
  }

  function renderMain() {
    if (!S.tree) return;
    const root = document.getElementById("main");
    if (!root) return;
    const { items, flat } = currentItems();
    const { t, c } = catTotals();
    const sel = selection();
    const q = S.q.trim();

    // breadcrumbs
    const crumbs = h("div", { class: "crumbs" });
    if (flat) {
      crumbs.append(h("button", { onclick: () => { S.q = ""; S.cat = null; S.view = "folders"; renderMain(); } }, "All folders"), h("span", { class: "sep" }, "/"),
        h("span", { class: "here" }, q ? `Search: ${q}` : S.cat ? CAT_LABEL[S.cat] : "All files, largest first"));
    } else {
      const parts = S.path.split("/").filter(Boolean);
      crumbs.append(parts.length ? h("button", { onclick: () => { S.path = "/"; S.shown = 150; renderMain(); } }, "iPhone") : h("span", { class: "here" }, "iPhone"));
      let cur = "";
      parts.forEach((p, i) => {
        cur += "/" + p; const here = cur;
        crumbs.append(h("span", { class: "sep" }, "/"), i === parts.length - 1 ? h("span", { class: "here" }, p) : h("button", { onclick: () => { S.path = here; S.shown = 150; renderMain(); } }, p));
      });
    }
    crumbs.append(h("div", { class: "view", role: "group", "aria-label": "View" },
      h("button", { "aria-pressed": String(!flat), onclick: () => { S.view = "folders"; S.q = ""; S.cat = null; S.shown = 150; renderMain(); } }, "Folders"),
      h("button", { "aria-pressed": String(flat), onclick: () => { S.view = "all"; S.shown = 150; renderMain(); } }, "All files")));

    // treemap
    const tm = h("div", { class: "tm", id: "tm", role: "list", "aria-label": "Storage map" });
    // legend
    const legend = h("div", { class: "legend" }, ...["photo", "video", "audio", "other", "locked"].filter((k) => c[k]).map((k) =>
      h("button", { class: "chip", "aria-pressed": String(S.cat === k), onclick: () => { S.cat = S.cat === k ? null : k; S.view = S.cat ? "all" : "folders"; S.q = ""; S.shown = 150; renderMain(); } },
        h("i", { style: { background: CAT_COLOR[k] } }), CAT_LABEL[k], h("em", {}, fmtBytes(t[k])))));

    // list
    const visible = items.slice(0, S.shown);
    const allShownSel = items.length && items.filter((i) => !i.locked).every((i) => isSelected(i.path));
    const list = h("div", { class: "list" }, h("div", { class: "row head" },
      h("input", { type: "checkbox", "aria-label": "Select everything shown", checked: !!allShownSel, onchange: (e) => { items.filter((i) => !i.locked).forEach((i) => { if (e.target.checked) { if (!isSelected(i.path)) S.sel.add(i.path); } else { S.sel.delete(i.path); } }); renderMain(); } }),
      h("span"), h("span", {}, `${items.length.toLocaleString()} item${items.length === 1 ? "" : "s"}`), h("span", { class: "kd" }, "Type"), h("span", { class: "sz" }, "Size"), h("span", { class: "dt" }, "Date")));
    if (!items.length) list.append(h("div", { class: "empty" }, q ? `Nothing matches "${q}".` : "This folder is empty."));
    for (const it of visible) {
      const on = isSelected(it.path);
      const lbl = it.dir && !it.locked ? "DIR" : it.locked ? "SYS" : it.cat === "video" ? "VID" : it.cat === "audio" ? "AUD" : base(it.path).split(".").pop().slice(0, 4).toUpperCase();
      const th = !it.locked && !it.dir && (it.cat === "photo" || it.cat === "video" || it.cat === "audio")
        ? h("button", { class: "th " + it.cat, "aria-label": (it.cat === "photo" ? "Preview " : "Play ") + it.name, onclick: () => preview(it) },
            it.cat !== "photo" && h("span", { class: "lbl" }, lbl),
            it.cat !== "audio" && h("img", { loading: "lazy", src: thumbUrl(it.path, 120), alt: "", onerror: (e) => e.target.remove() }),
            it.cat !== "photo" && h("span", { class: "play" }, "\u25B6"))
        : h("span", { class: "th " + it.cat }, lbl);
      const name = it.dir && !it.locked
        ? h("button", { onclick: () => { S.path = it.path; S.view = "folders"; S.q = ""; S.cat = null; S.shown = 150; renderMain(); } }, h("b", {}, it.name + "/"))
        : h("b", {}, it.name);
      list.append(h("div", { class: "row" + (on ? " sel" : "") },
        h("input", { type: "checkbox", checked: on, disabled: it.locked, "aria-label": "Select " + it.name, onchange: () => toggleSel(it.path) }),
        th, h("div", { class: "nm" }, name, h("small", {}, it.locked ? "Read-only: Apple keeps this for the system" : flat ? dir(it.path) : it.dir ? `${it.count.toLocaleString()} files` : "")),
        h("span", { class: "kd" }, it.locked ? "System" : it.dir ? "Folder" : CAT_LABEL[it.cat].replace(" files", "")), h("span", { class: "sz" }, fmtBytes(it.size)), h("span", { class: "dt" }, fmtDate(it.mtime))));
    }
    if (items.length > S.shown) list.append(h("div", { class: "more" }, h("button", { class: "btn", onclick: () => { S.shown += 300; renderMain(); } }, `Show ${Math.min(300, items.length - S.shown)} more`)));

    const bar = h("div", { class: "bar" },
      h("input", { type: "search", placeholder: "Search by file name or folder", value: S.q, "aria-label": "Search", oninput: (e) => { S.q = e.target.value; S.shown = 150; clearTimeout(S._qt); S._qt = setTimeout(() => { renderMain(); const el = document.querySelector('input[type="search"]'); el && (el.focus(), el.setSelectionRange(el.value.length, el.value.length)); }, 220); } }),
      h("select", { "aria-label": "Sort by", onchange: (e) => { S.sort = e.target.value; renderMain(); } }, ...[["size", "Largest first"], ["date", "Newest first"], ["name", "Name"]].map(([v, l]) => h("option", { value: v, selected: S.sort === v }, l))),
      h("button", { class: "btn", onclick: () => { items.filter((i) => !i.locked).slice(0, 25).forEach((i) => S.sel.add(i.path)); renderMain(); } }, "Pick the 25 biggest"),
      sel.count ? h("button", { class: "btn", onclick: () => { S.sel = new Set(); renderMain(); } }, "Clear selection") : null,
      h("button", { class: "btn", title: "Writes a 64 MB temporary file to the iPhone, deletes it, and checks that the free space comes back", onclick: () => runJob("/api/selftest", { size: 64 * 1024 * 1024 }, "Testing delete") }, "Test deleting"));

    root.replaceChildren(crumbs, tm, legend, bar, list);
    root.append(actionBar(sel));
    drawTreemap(tm, items);
    const hdr = document.getElementById("hdr"); if (hdr) hdr.replaceChildren(header());
  }

  function layoutTree(items, x, y, w, hh, depth, out) {
    const pool = items.filter((i) => i.size > 0).sort((a, b) => b.size - a.size);
    const use = pool.slice(0, depth === 0 ? 70 : 28);
    const restSize = pool.reduce((a, b) => a + b.size, 0) - use.reduce((a, b) => a + b.size, 0);
    const vals = use.map((i) => ({ ...i, v: i.size }));
    if (restSize > 0) vals.push({ rest: true, name: `${pool.length - use.length} smaller items`, size: restSize, v: restSize, cat: "rest" });
    for (const b of squarify(vals, w, hh)) {
      const it = b.it, bx = x + b.x, by = y + b.y;
      const kids = it.dir && !it.locked && it.kids ? [...it.kids.values()].map((k) => ({ ...k, cat: k.dir && !k.locked ? "folder" : k.cat })) : null;
      const container = !!(kids && kids.length && b.w > 120 && b.h > 90 && depth < 2);
      out.push({ it, x: bx, y: by, w: b.w, h: b.h, depth, container });
      if (container) layoutTree(kids, bx + 2, by + 22, b.w - 4, b.h - 24, depth + 1, out);
    }
  }

  function drawTreemap(tm, items) {
    const W = tm.clientWidth, H = tm.clientHeight;
    if (!items.some((i) => i.size > 0)) { tm.append(h("div", { class: "empty" }, "Nothing to show here.")); return; }
    const boxes = [];
    layoutTree(items, 0, 0, W, H, 0, boxes);
    // containers first so their children paint on top
    boxes.sort((a, b) => (a.container === b.container ? a.depth - b.depth : a.container ? -1 : 1));
    let thumbs = 0, vthumbs = 0;
    for (const b of boxes) {
      const it = b.it;
      const big = b.w > 74 && b.h > 40;
      const cls = it.rest ? "rest" : it.locked ? "locked" : it.dir ? "folder" : it.cat;
      const on = !it.rest && !it.locked && isSelected(it.path);
      const drill = () => { S.path = it.path; S.view = "folders"; S.q = ""; S.cat = null; S.shown = 150; renderMain(); };
      const el = h(it.rest || it.locked ? "div" : "button", {
        class: `tm-b ${cls} d${Math.min(b.depth, 2)}${b.container ? " box" : ""}${on ? " sel" : ""}`, role: "listitem", title: `${it.path || it.name}  ${fmtBytes(it.size)}`,
        style: { left: b.x + "px", top: b.y + "px", width: b.w + "px", height: b.h + "px" },
        onclick: it.rest || it.locked ? null : () => (it.dir ? drill() : toggleSel(it.path)),
      }, (b.container || big) && h("span", { class: "lab" }, it.name + (it.dir && !it.locked ? "/" : "")), (b.container ? b.w > 150 : big) && h("span", { class: "siz" }, fmtBytes(it.size)));
      if (!it.rest && !it.locked) {
        el.append(h("span", { class: "tick", title: "Select", onclick: (e) => { e.stopPropagation(); toggleSel(it.path); } }, "\u2713"));
        if (!it.dir && (it.cat === "photo" || it.cat === "video" || it.cat === "audio") && b.w > 46 && b.h > 46)
          el.append(h("span", { class: "pv", title: it.cat === "photo" ? "Preview" : "Play", onclick: (e) => { e.stopPropagation(); preview(it); } }, it.cat === "photo" ? "\u2922" : "\u25B6"));
        if ((it.cat === "photo" || it.cat === "video") && b.w > 40 && b.h > 40 && (it.cat === "photo" ? thumbs++ < 60 : vthumbs++ < 12)) el.style.backgroundImage = `linear-gradient(rgba(0,0,0,0.12), rgba(0,0,0,0.34)), url("${thumbUrl(it.path, 200)}")`;
      }
      tm.append(el);
    }
  }

  function actionBar(sel) {
    if (!sel.count) return h("span");
    return h("div", { class: "act", role: "region", "aria-label": "Selected files" }, h("div", { class: "act-in" },
      h("div", { class: "info" }, h("b", {}, `${sel.count.toLocaleString()} file${sel.count === 1 ? "" : "s"}`), h("span", {}, fmtBytes(sel.size) + " selected")),
      h("button", { class: "btn danger", onclick: confirmDelete }, "Delete from iPhone"),
      h("button", { class: "btn", onclick: () => confirmMove(false) }, "Copy to laptop"),
      h("button", { class: "btn primary", onclick: () => confirmMove(true) }, "Move to laptop")));
  }

  function render() {
    $app.replaceChildren();
    if (S.helperDown) return $app.append(connectScreen());
    if (S.needToken) return $app.append(tokenScreen());
    if (S.scanning) return $app.append(scanScreen());
    if (!S.status || S.status.state !== "connected") return $app.append(phoneScreen());
    if (!S.tree) return $app.append(S.scanError ? scanErrorScreen() : scanScreen());
    $app.append(h("div", { class: "wrap" }, h("div", { id: "hdr" }, header()), h("main", { id: "main" })));
    renderMain();
  }

  // ---------- lifecycle ----------
  let pollTimer = null;
  async function poll(force) {
    clearTimeout(pollTimer);
    if (!S.api) return;
    try {
      const st = await api("/api/status");
      const wasOk = S.status && S.status.state === "connected";
      S.status = st;
      if (st.state === "connected") {
        S.device = st.device;
        if (!S.tree && !S.scanning && !S.scanError) { await loadLibrary().catch(() => {}); if (!S.tree) { startScan(); return; } }
        if (!wasOk || force) render();
      } else if (wasOk) { S.tree = null; S.files = null; render(); }
      else render();
    } catch (e) { if (e.message !== "auth") { S.helperDown = true; S.api = null; render(); return; } return; }
    pollTimer = setTimeout(poll, S.status.state === "connected" ? 6000 : 2500);
  }
  async function boot() {
    S.helperDown = false;
    S.api = await findApi();
    if (!S.api) { S.helperDown = true; render(); clearTimeout(S._bt); S._bt = setTimeout(() => S.helperDown && boot(), 4000); return; }
    try {
      const cfg = await api("/api/config");
      S.dest = localStorage.getItem("offload.dest") || cfg.dest; S.laptopFree = cfg.laptopFree;
    } catch (e) { if (e.message === "auth") return; }
    render();
    poll();
  }
  window.addEventListener("resize", () => { clearTimeout(S._rt); S._rt = setTimeout(renderMain, 150); });
  render();
  boot();
})();
