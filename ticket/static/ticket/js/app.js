// MeroTicket UI helpers
(function () {
  function fmt(n) { return "Rs. " + Math.round(n).toLocaleString("en-IN"); }

  // Quantity steppers: <div class="qty-stepper"><button data-step="-1">…<input>…<button data-step="1">
  document.addEventListener("click", function (e) {
    const btn = e.target.closest(".qty-stepper [data-step]");
    if (!btn) return;
    e.preventDefault();
    const input = btn.parentElement.querySelector("input");
    const min = parseInt(input.min || "0", 10);
    const max = parseInt(input.max || "99", 10);
    let v = parseInt(input.value || "0", 10) + parseInt(btn.dataset.step, 10);
    input.value = Math.max(min, Math.min(max, v));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  });

  // Share buttons
  document.addEventListener("click", function (e) {
    const b = e.target.closest("[data-share]");
    if (!b) return;
    const url = b.dataset.share, title = b.dataset.title || document.title;
    if (navigator.share) { navigator.share({ title: title, url: url }).catch(function () {}); return; }
    if (navigator.clipboard) navigator.clipboard.writeText(url).then(function () {
      const old = b.innerHTML; b.textContent = "Link copied!"; setTimeout(function () { b.innerHTML = old; }, 1500);
    });
  });

  // Auto-dismiss toasts
  document.querySelectorAll(".toast-stack .alert").forEach(function (el, i) {
    setTimeout(function () { const a = bootstrap.Alert.getOrCreateInstance(el); a && a.close(); }, 5000 + i * 600);
  });

  // Event detail: live sub-totals, order summary and total
  const form = document.getElementById("booking-form");
  if (form) {
    const update = function () {
      let total = 0, count = 0;
      form.querySelectorAll("input[data-price]").forEach(function (inp) {
        const q = parseInt(inp.value || "0", 10) || 0;
        const line = q * parseFloat(inp.dataset.price);
        total += line; count += q;
        const sub = document.getElementById("sub-" + inp.dataset.id);
        if (sub) sub.textContent = fmt(line);
        const os = document.getElementById("os-" + inp.dataset.id);
        if (os) os.innerHTML = q ? "<span>" + q + " ×</span><span>" + fmt(line) + "</span>" : "<span>-</span><span>-</span>";
      });
      const t = document.getElementById("booking-total");
      if (t) t.textContent = fmt(total);
      form.querySelectorAll("button[name=action]").forEach(function (b) { b.disabled = count === 0; });
    };
    form.addEventListener("change", update);
    form.addEventListener("input", update);
    update();
  }

  // Confirm dialogs: <form data-confirm="Are you sure?">
  document.addEventListener("submit", function (e) {
    const msg = e.target.dataset && e.target.dataset.confirm;
    if (msg && !window.confirm(msg)) e.preventDefault();
  });

  // (Ticket cards scale on phones with pure CSS - see ".tc-list" in app.css.)

  // Data tables: copy each column header onto its cells (data-label) so the phone layout in
  // app.css can show rows as "label  value" cards instead of a table you have to swipe.
  document.querySelectorAll("table.table-clean").forEach(function (table) {
    const heads = Array.prototype.map.call(table.querySelectorAll("thead th"), function (th) { return th.textContent.trim(); });
    if (!heads.length) return;
    table.querySelectorAll("tbody tr").forEach(function (tr) {
      let col = 0;
      Array.prototype.forEach.call(tr.children, function (td) {
        const span = parseInt(td.getAttribute("colspan") || "1", 10);
        if (span === 1 && heads[col] && !td.hasAttribute("data-label")) td.setAttribute("data-label", heads[col]);
        col += span;
      });
    });
  });

  // ---------------------------------------------------------------------------
  // Inactivity logout (logged-in users only). The server ends a session SESSION_IDLE_MINUTES after
  // the last request. Here: real activity (typing, tapping, scrolling) keeps it alive with a ping,
  // a warning shows 1 minute before, and at the limit the page logs out and goes to the login page
  // (which returns the user here afterwards). Activity in another tab counts too (localStorage).
  // A page can keep the session alive by itself via window.MT_KEEPALIVE() (the ticket scanner does).
  (function () {
    const body = document.body, idleSec = parseInt(body.dataset.idleSeconds || "0", 10);
    if (!idleSec) return;
    const IDLE = idleSec * 1000, WARN = Math.min(60000, IDLE / 4), PING_EVERY = Math.min(60000, IDLE / 4);
    const KEY = "mt-last-activity";
    const store = {
      get: function () { try { return parseInt(localStorage.getItem(KEY) || "0", 10); } catch (e) { return 0; } },
      set: function (v) { try { localStorage.setItem(KEY, String(v)); } catch (e) {} }
    };
    let lastActivity = Date.now(), lastPing = Date.now(), loggingOut = false, warnEl = null;
    store.set(lastActivity);

    function activity() {
      lastActivity = Date.now();
      if (lastActivity - store.get() > 5000) store.set(lastActivity);  // share with other tabs (throttled)
      if (warnEl) hideWarning();
    }
    ["pointerdown", "keydown", "input", "scroll", "touchstart", "wheel"].forEach(function (ev) {
      window.addEventListener(ev, activity, { passive: true, capture: true });
    });
    let moveTimer = 0;
    window.addEventListener("mousemove", function () { const n = Date.now(); if (n - moveTimer > 15000) { moveTimer = n; activity(); } }, { passive: true });

    function ping() {
      lastPing = Date.now();
      fetch(body.dataset.keepaliveUrl, { credentials: "same-origin", cache: "no-store" })
        .then(function (r) { return r.json(); })
        .then(function (d) { if (d && d.authenticated === false) logout(); })
        .catch(function () {});
    }
    function logout() {
      if (loggingOut) return;
      loggingOut = true;
      location.href = body.dataset.timeoutUrl + "&next=" + encodeURIComponent(location.pathname + location.search);
    }
    function showWarning(secondsLeft) {
      if (!warnEl) {
        warnEl = document.createElement("div");
        warnEl.className = "idle-warning";
        warnEl.setAttribute("role", "alertdialog");
        warnEl.innerHTML = '<div><i class="bi bi-clock-history me-1"></i> <span class="msg"></span></div>' +
          '<button type="button" class="btn btn-sm btn-primary">Stay signed in</button>';
        warnEl.querySelector("button").addEventListener("click", function () { activity(); ping(); });
        document.body.appendChild(warnEl);
      }
      warnEl.querySelector(".msg").textContent = "You'll be logged out in " + secondsLeft + "s because of inactivity.";
    }
    function hideWarning() { if (warnEl) { warnEl.remove(); warnEl = null; } }

    function tick() {
      if (loggingOut) return;
      const now = Date.now();
      if (typeof window.MT_KEEPALIVE === "function" && window.MT_KEEPALIVE()) activity();  // e.g. scanner open
      const last = Math.max(lastActivity, store.get());
      const idle = now - last;
      if (idle >= IDLE) { logout(); return; }
      if (last > lastPing && now - lastPing >= PING_EVERY) ping();         // was active since the last ping
      if (idle >= IDLE - WARN) showWarning(Math.ceil((IDLE - idle) / 1000)); else hideWarning();
    }
    setInterval(tick, 1000);
    // Phones pause timers while the screen is off: check straight away when the page comes back
    document.addEventListener("visibilitychange", function () { if (document.visibilityState === "visible") tick(); });
    window.addEventListener("storage", function (e) { if (e.key === KEY) tick(); });
  })();

  // Re-open the auth modal when the server asks for it (?auth=login|register)
  const want = new URLSearchParams(location.search).get("auth");
  const m = want && document.getElementById(want + "Modal");
  if (m) bootstrap.Modal.getOrCreateInstance(m).show();
})();
