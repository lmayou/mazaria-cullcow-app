/* MAZARIA cull-cow app: one screen set for the web and the Android app.
   The server decides what each person sees (cards, buttons, forms); this file only draws it,
   uploads photos, and shares location during pickups. */
(function () {
  "use strict";
  const Cap = window.Capacitor;
  const NATIVE = !!(Cap && Cap.isNativePlatform && Cap.isNativePlatform());
  const BASE = NATIVE ? (localStorage.getItem("server") || window.MAZARIA_SERVER || "").replace(/\/$/, "") : "";
  const $ = (s, el) => (el || document).querySelector(s);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const UI = {
    ar: { code: "دخل الكود اللي عطاتك MAZARIA", join: "دخول", menu: "القائمة", inbox: "الإشعارات", home: "الرئيسية",
      send: "صيفط", cancel: "إلغاء", close: "سد", nothing: "ما كاين والو دابا.", uploading: "كيتصيفط...",
      logout: "خروج", tools: "الأدوات", loc_off: "📍 شعل الموقع (السماح ديما) باش يتشارك أثناء الهزان.",
      sure: "متأكد؟", here: "استعمل الموقع ديالي دابا", offline: "ما كاينش الاتصال. غادي نعاودو.", pick: "اختار التصاور / الفيديو" },
    fr: { code: "Entrez le code reçu de MAZARIA", join: "Entrer", menu: "Menu", inbox: "Notifications", home: "Accueil",
      send: "Envoyer", cancel: "Annuler", close: "Fermer", nothing: "Rien pour le moment.", uploading: "Envoi...",
      logout: "Déconnexion", tools: "Outils", loc_off: "📍 Activez la localisation (« Toujours autoriser ») pour la partager pendant l'enlèvement.",
      sure: "Sûr ?", here: "Utiliser ma position actuelle", offline: "Pas de connexion. Nouvel essai bientôt.", pick: "Choisir photos / vidéos" },
    en: { code: "Enter the code you received from MAZARIA", join: "Sign in", menu: "Menu", inbox: "Notifications",
      home: "Home", send: "Send", cancel: "Cancel", close: "Close", nothing: "Nothing to do right now.",
      uploading: "Uploading...", logout: "Sign out", tools: "Tools",
      loc_off: "📍 Turn location on (\"Allow all the time\") so it is shared during the pickup.",
      sure: "Are you sure?", here: "Use my current location", offline: "No connection. Retrying soon.", pick: "Choose photos / videos" },
  };
  let lang = localStorage.getItem("lang") || (navigator.language || "ar").slice(0, 2);
  if (!UI[lang]) lang = "ar";
  const u = (k) => UI[lang][k] || UI.en[k];
  let token = localStorage.getItem("token");
  let feed = null, view = "home", timer = null;

  function setLang(l) {
    lang = UI[l] ? l : "en";
    localStorage.setItem("lang", lang);
    document.documentElement.lang = lang;
    document.documentElement.dir = lang === "ar" ? "rtl" : "ltr";
  }
  setLang(lang);

  async function api(path, opts) {
    opts = opts || {};
    const headers = Object.assign({}, opts.headers || {});
    if (token) headers.Authorization = "Bearer " + token;
    if (opts.json !== undefined) { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); }
    const r = await fetch(BASE + path, { method: opts.method || (opts.body ? "POST" : "GET"), headers, body: opts.body });
    if (r.status === 401) { logout(); throw new Error("login"); }
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || data.detail || ("HTTP " + r.status));
    return data;
  }
  const url = (p) => (p && p.startsWith("/") ? BASE + p : p);

  function toast(text, err) {
    const t = $("#toast");
    t.textContent = text;
    t.className = "toast" + (err ? " err" : "");
    clearTimeout(t._h);
    t._h = setTimeout(() => t.classList.add("hidden"), err ? 9000 : 6000);
    t.onclick = () => t.classList.add("hidden");
  }

  // ------------------------------------------------------------ login
  function loginScreen() {
    const code = new URLSearchParams(location.search).get("code") || "";
    $("#app").innerHTML = `<div class="login"><div class="logo">M</div><h2>MAZARIA</h2>
      <p>${esc(u("code"))}</p><input id="code" maxlength="8" autocomplete="one-time-code" value="${esc(code)}">
      <button class="btn primary" id="go" style="width:100%">${esc(u("join"))}</button>
      <div class="langs"><button data-l="ar">الدارجة</button><button data-l="fr">Français</button><button data-l="en">English</button></div>
      ${NATIVE ? `<p style="margin-top:30px"><small id="srv" style="color:#999">${esc(BASE)}</small></p>` : ""}</div>`;
    $("#go").onclick = async () => {
      const c = $("#code").value.trim();
      if (!c) return;
      $("#go").disabled = true;
      try {
        const r = await api("/api/join", { json: { code: c, device: navigator.userAgent.slice(0, 80) } });
        token = r.token; localStorage.setItem("token", token);
        history.replaceState(null, "", location.pathname);
        start();
      } catch (e) { toast(e.message, true); $("#go").disabled = false; }
    };
    document.querySelectorAll(".langs button").forEach((b) => (b.onclick = () => { setLang(b.dataset.l); loginScreen(); }));
    const srv = $("#srv");
    if (srv) srv.onclick = () => { const s = prompt("Server", BASE); if (s) { localStorage.setItem("server", s); location.reload(); } };
  }

  function logout() {
    token = null; localStorage.removeItem("token"); stopTracking(); clearInterval(timer); loginScreen();
  }

  // ------------------------------------------------------------ main screens
  async function refresh(quiet) {
    try {
      feed = await api("/api/feed");
      if (feed.me.lang && feed.me.lang !== lang) setLang(feed.me.lang);
      render();
      syncTracking();
    } catch (e) { if (!quiet && e.message !== "login") toast(u("offline"), true); }
  }

  function render() {
    const f = feed, me = f.me;
    const roleLabel = { owner: "Owner", supervisor: "Supervisor", cashier: "Cashier", manager: "Farm manager", vet: "Vet",
      guard: "Guard", controller: "Controller", board: "Board", butcher: lang === "ar" ? "جزار" : "Boucher",
      driver: lang === "ar" ? "خدام الجزار" : "Employé" }[me.role] || me.role;
    let html = `<div class="top"><div class="who"><b>${esc(me.name)}</b><span>${esc(roleLabel)}${me.farms && me.farms.length ? " · " + esc(me.farms.join(", ")) : ""}</span></div>
      <button class="iconbtn" id="b-home" title="${esc(u("home"))}">🏠</button>
      <button class="iconbtn" id="b-inbox" title="${esc(u("inbox"))}">🔔${f.unread ? `<span class="badge">${f.unread}</span>` : ""}</button>
      <button class="iconbtn" id="b-menu" title="${esc(u("menu"))}">☰</button></div>`;
    if (f.tracking.active) html += `<div class="track ${trackState.denied ? "off" : ""}">${esc(trackState.denied ? u("loc_off") : f.tracking.text)}</div>`;
    html += "<main>";
    if (view === "home") {
      if (f.welcome && !f.cards.length) html += `<div class="welcome">${esc(f.welcome)}</div>`;
      if (!f.cards.length) html += `<div class="empty">${esc(u("nothing"))}</div>`;
      f.cards.forEach((c, i) => { html += cardHtml(c, i); });
    } else if (view === "inbox") {
      if (!f.inbox.length) html += `<div class="empty">${esc(u("nothing"))}</div>`;
      f.inbox.forEach((m) => { html += `<div class="inbox-item ${m.seen ? "" : "unseen"}"><small>${esc(m.ts)}</small><div>${esc(m.text)}</div></div>`; });
    } else {
      html += `<div class="section-title">${esc(u("tools"))}</div>`;
      f.menu.forEach((m, i) => { html += `<button class="menu-item" data-menu="${i}">${esc(m.label)}</button>`; });
      html += `<button class="menu-item" id="b-logout" style="color:#b3261e">${esc(u("logout"))}</button>`;
    }
    html += "</main>";
    $("#app").innerHTML = html;
    $("#b-home").onclick = () => { view = "home"; render(); };
    $("#b-inbox").onclick = () => { view = "inbox"; render(); if (f.unread) api("/api/seen", { json: {} }).then(() => { f.unread = 0; f.inbox.forEach((x) => (x.seen = true)); }); };
    $("#b-menu").onclick = () => { view = "menu"; render(); };
    const lo = $("#b-logout"); if (lo) lo.onclick = () => confirm(u("sure")) && logout();
    document.querySelectorAll("[data-act]").forEach((b) => {
      const [ci, ai] = b.dataset.act.split(":").map(Number);
      b.onclick = () => runAction(f.cards[ci].actions[ai], f.cards[ci].title);
    });
    document.querySelectorAll("[data-menu]").forEach((b) => {
      const m = f.menu[Number(b.dataset.menu)];
      b.onclick = () => runAction({ action: m.action, label: m.label, params: {}, fields: m.fields || [] }, m.label);
    });
  }

  function mediaHtml(list) {
    if (!list || !list.length) return "";
    return `<div class="media">${list.map((m) => m.kind === "video"
      ? `<video src="${esc(url(m.url))}" controls preload="metadata" playsinline></video>`
      : m.kind === "document" ? `<a class="doc" href="${esc(url(m.url))}" target="_blank">📄 PDF</a>`
      : `<img src="${esc(url(m.url))}" loading="lazy" onclick="window.open(this.src,'_blank')">`).join("")}</div>`;
  }

  function cardHtml(c, i) {
    return `<div class="card ${esc(c.tone)}"><h3>${esc(c.title)}</h3>${c.body ? `<div class="body">${esc(c.body)}</div>` : ""}
      ${mediaHtml(c.media)}${c.actions.length ? `<div class="actions">${c.actions.map((a, j) =>
        `<button class="btn ${esc(a.style)}" data-act="${i}:${j}">${esc(a.label)}</button>`).join("")}</div>` : ""}</div>`;
  }

  // ------------------------------------------------------------ actions and forms
  async function runAction(a, title) {
    if (a.fields && a.fields.length) return openForm(a, title);
    if (a.confirm && !confirm(a.confirm)) return;
    await send(a.action, a.params);
  }

  async function send(action, params, btn) {
    if (btn) btn.disabled = true;
    try {
      const r = await api("/api/action", { json: { action, params } });
      closeModal();
      if (r.error) toast(r.error, true);
      else if (r.report) showReport(r.report);
      else if (r.download) { window.open(url(r.download), "_blank"); toast(r.message || "✅"); }
      else if (r.message) toast(r.message);
      if (r.refresh) refresh(true);
    } catch (e) { toast(e.message, true); }
    if (btn) btn.disabled = false;
  }

  function openForm(a, title) {
    const files = {};
    let html = `<h2>${esc(a.label || title)}</h2><form id="frm">`;
    a.fields.forEach((f) => {
      const req = f.required ? "required" : "";
      const val = f.value == null ? "" : esc(f.value);
      html += `<label class="f">${esc(f.label)}`;
      if (f.type === "select") {
        html += `<select name="${esc(f.name)}" ${req}>${(f.options || []).map((o) =>
          `<option value="${esc(o.value)}" ${String(o.value) === String(f.value) ? "selected" : ""}>${esc(o.label)}</option>`).join("")}</select>`;
      } else if (f.type === "location") {
        html += `<input name="${esc(f.name)}" type="text" value="${val}" ${req} placeholder="35.12345, -6.12345">
          <button type="button" class="btn secondary" data-locate="${esc(f.name)}" style="margin-top:6px;width:100%">📍 ${esc(u("here"))}</button>`;
      } else if (f.type === "textarea") {
        html += `<textarea name="${esc(f.name)}" ${req}>${val}</textarea>`;
      } else if (f.type === "files") {
        html += `<div style="margin-top:6px">📷 <input type="file" data-files="${esc(f.name)}" accept="image/*" capture="environment"></div>
          <div style="margin-top:6px">🖼 <input type="file" data-files="${esc(f.name)}" multiple accept="image/*,video/*,application/pdf"></div>
          <div class="files" id="fl-${esc(f.name)}"></div>`;
        files[f.name] = { ids: [], required: f.required };
      } else {
        html += `<input name="${esc(f.name)}" ${f.type === "number" ? 'type="text" inputmode="decimal"' : 'type="text"'} value="${val}" ${req}>`;
      }
      html += "</label>";
    });
    html += `<div class="actions"><button type="button" class="btn secondary" id="f-cancel">${esc(u("cancel"))}</button>
      <button type="submit" class="btn primary" id="f-send">${esc(u("send"))}</button></div></form>`;
    openModal(html);
    $("#f-cancel").onclick = closeModal;
    document.querySelectorAll("[data-locate]").forEach((b) => {
      b.onclick = () => {
        if (!navigator.geolocation) return toast("GPS?", true);
        b.disabled = true; b.textContent = "📍 …";
        navigator.geolocation.getCurrentPosition((pos) => {
          const c = pos.coords;
          $(`#frm [name="${b.dataset.locate}"]`).value = c.latitude.toFixed(6) + ", " + c.longitude.toFixed(6);
          b.disabled = false; b.textContent = `📍 ±${Math.round(c.accuracy)} m`;
        }, (e) => { b.disabled = false; b.textContent = "📍 " + u("here"); toast(e.message, true); },
        { enableHighAccuracy: true, timeout: 20000, maximumAge: 0 });
      };
    });
    let pending = 0;
    document.querySelectorAll("[data-files]").forEach((inp) => {
      inp.onchange = async () => {
        const name = inp.dataset.files, box = $("#fl-" + name);
        for (const file of inp.files) {
          const tag = document.createElement("span");
          tag.textContent = "⏳ " + file.name.slice(0, 18);
          box.appendChild(tag);
          pending++; $("#f-send").disabled = true;
          try {
            const fd = new FormData();
            fd.append("file", await shrink(file), file.name);
            const r = await api("/api/upload", { body: fd, method: "POST" });
            files[name].ids.push(r.id);
            tag.textContent = "✅ " + file.name.slice(0, 18);
          } catch (e) { tag.textContent = "❌ " + file.name.slice(0, 18); toast(e.message, true); }
          pending--; if (!pending) $("#f-send").disabled = false;
        }
        inp.value = "";
      };
    });
    $("#frm").onsubmit = (ev) => {
      ev.preventDefault();
      const params = Object.assign({}, a.params);
      new FormData($("#frm")).forEach((v, k) => { if (!(v instanceof File)) params[k] = v; });
      for (const [k, f] of Object.entries(files)) {
        if (f.required && !f.ids.length) { toast("📷 " + u("pick"), true); return; }
        params[k] = f.ids;
      }
      if (a.action === "language" && params.lang) setLang(params.lang);
      send(a.action, params, $("#f-send"));
    };
  }

  // photos are shrunk before upload so they go fast on a farm connection
  function shrink(file) {
    return new Promise((resolve) => {
      if (!file.type.startsWith("image/") || file.size < 900000) return resolve(file);
      const img = new Image();
      img.onload = () => {
        const k = Math.min(1, 1800 / Math.max(img.width, img.height));
        const c = document.createElement("canvas");
        c.width = Math.round(img.width * k); c.height = Math.round(img.height * k);
        c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
        c.toBlob((b) => resolve(b || file), "image/jpeg", 0.85);
        URL.revokeObjectURL(img.src);
      };
      img.onerror = () => resolve(file);
      img.src = URL.createObjectURL(file);
    });
  }

  function showReport(rep) {
    openModal(`<h2>${esc(rep.title)}</h2><pre>${esc(rep.text)}</pre>${mediaHtml(rep.media)}
      <div class="actions"><button class="btn primary" id="r-close">${esc(u("close"))}</button></div>`);
    $("#r-close").onclick = closeModal;
  }
  function openModal(html) { $("#sheet").innerHTML = html; $("#modal").classList.remove("hidden"); }
  function closeModal() { $("#modal").classList.add("hidden"); $("#sheet").innerHTML = ""; }
  $("#modal").onclick = (e) => { if (e.target.id === "modal") closeModal(); };

  // ------------------------------------------------------------ location during pickups
  const trackState = { on: false, watcher: null, queue: [], denied: false, last: 0 };

  function syncTracking() {
    if (feed && feed.tracking.active && !trackState.on) startTracking();
    if (feed && !feed.tracking.active && trackState.on) stopTracking();
  }

  function queuePoint(lat, lon) {
    trackState.queue.push({ lat, lon });
    if (Date.now() - trackState.last > 45000) flushPoints();
  }

  async function flushPoints() {
    if (!trackState.queue.length || !token) return;
    const batch = trackState.queue.splice(0, trackState.queue.length);
    trackState.last = Date.now();
    try {
      const NH = NATIVE && Cap.Plugins && Cap.Plugins.CapacitorHttp;
      const r = NH
        ? (await NH.request({ url: BASE + "/api/ping", method: "POST", data: batch,
            headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" } })).data
        : await api("/api/ping", { json: batch });
      if (r.events && r.events.length) refresh(true);
      if (!r.tracking) { stopTracking(); refresh(true); }
    } catch (e) { trackState.queue.unshift(...batch.slice(-200)); }
  }

  async function startTracking() {
    trackState.on = true;
    const BG = NATIVE && Cap.Plugins && Cap.Plugins.BackgroundGeolocation;
    if (BG) {
      try {
        const PN = Cap.Plugins.PushNotifications;
        if (PN) await PN.requestPermissions().catch(() => {});
        trackState.watcher = await BG.addWatcher({
          backgroundTitle: "MAZARIA",
          backgroundMessage: lang === "ar" ? "الموقع كيتشارك حتى الذبيحة" : lang === "fr" ? "Position partagée jusqu'à l'abattage" : "Sharing location until slaughter",
          requestPermissions: true, stale: false, distanceFilter: 40,
        }, (loc, err) => {
          if (err) { if (err.code === "NOT_AUTHORIZED") { trackState.denied = true; render(); } return; }
          trackState.denied = false;
          queuePoint(loc.latitude, loc.longitude);
        });
      } catch (e) { trackState.denied = true; }
    } else if (navigator.geolocation) {
      trackState.watcher = navigator.geolocation.watchPosition(
        (p) => { trackState.denied = false; queuePoint(p.coords.latitude, p.coords.longitude); },
        () => { trackState.denied = true; render(); },
        { enableHighAccuracy: true, maximumAge: 30000 });
    }
    trackState.flusher = setInterval(flushPoints, 60000);
  }

  function stopTracking() {
    if (!trackState.on) return;
    const BG = NATIVE && Cap.Plugins && Cap.Plugins.BackgroundGeolocation;
    if (BG && trackState.watcher) BG.removeWatcher({ id: trackState.watcher });
    else if (trackState.watcher != null && navigator.geolocation) navigator.geolocation.clearWatch(trackState.watcher);
    clearInterval(trackState.flusher);
    flushPoints();
    Object.assign(trackState, { on: false, watcher: null });
  }

  // ------------------------------------------------------------ push notifications (Android, Firebase)
  async function setupPush() {
    const PN = NATIVE && window.MAZARIA_PUSH && Cap.Plugins && Cap.Plugins.PushNotifications;
    if (!PN) return;
    try {
      const perm = await PN.requestPermissions();
      if (perm.receive !== "granted") return;
      PN.addListener("registration", (t) => api("/api/push-token", { json: { token: t.value } }).catch(() => {}));
      PN.addListener("pushNotificationReceived", () => refresh(true));
      PN.addListener("pushNotificationActionPerformed", () => { view = "home"; refresh(true); });
      await PN.register();
    } catch (e) { /* app works without push: it refreshes every 30 s while open */ }
  }

  function start() {
    view = "home";
    refresh();
    clearInterval(timer);
    timer = setInterval(() => refresh(true), 30000);
    setupPush();
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(true); });
    const App = NATIVE && Cap.Plugins && Cap.Plugins.App;
    if (App) App.addListener("resume", () => refresh(true));
  }

  if (token) start(); else loginScreen();
})();
