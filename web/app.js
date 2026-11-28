(function () {
  const $ = id => document.getElementById(id);
  let toastTimer = null;

  function toast(msg, bad) {
    const t = $("toast"); t.textContent = msg; t.className = "toast" + (bad ? " bad" : ""); t.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.hidden = true; }, bad ? 4000 : 1500);
  }
  async function api(path, body) {
    const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
    let r;
    try { r = await fetch(path, opt); }
    catch (e) { throw new Error("Cannot reach the bridge on the Mac. Is it running and on the same Wi-Fi?"); }
    const js = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(js.error || ("HTTP " + r.status));
    return js;
  }
  const buzz = () => { if (navigator.vibrate) navigator.vibrate(12); };

  async function refresh() {
    try {
      const s = await api("/api/status");
      $("tvname").textContent = s.name || "Philips TV";
      $("setupState").textContent = !s.host ? "No TV set up yet." :
        (s.paired ? `Paired with ${s.name} at ${s.host}.` : `TV found at ${s.host}; not paired yet.`);
      if (s.host) $("hostIn").value = s.host;
      if (s.mac) $("macIn").value = s.mac;
      if (!s.host || !s.paired) $("settings").hidden = false;
    } catch (e) { toast(e.message, true); }
  }

  // remote buttons — press feedback, then send
  document.querySelectorAll("[data-key]").forEach(b => b.addEventListener("click", async () => {
    buzz(); b.classList.add("hit"); setTimeout(() => b.classList.remove("hit"), 150);
    try { await api("/api/key", { key: b.dataset.key }); } catch (e) { toast(e.message, true); }
  }));
  // hold-to-repeat for volume, channel and arrows
  document.querySelectorAll('[data-key^="Volume"],[data-key^="Channel"],[data-key^="Cursor"]').forEach(b => {
    let t = null, iv = null;
    const stop = () => { clearTimeout(t); clearInterval(iv); };
    b.addEventListener("pointerdown", () => { t = setTimeout(() => { iv = setInterval(() => api("/api/key", { key: b.dataset.key }).catch(() => {}), 180); }, 450); });
    ["pointerup", "pointerleave", "pointercancel"].forEach(ev => b.addEventListener(ev, stop));
  });
  document.querySelector("[data-power]").addEventListener("click", async () => {
    buzz();
    try {
      const r = await api("/api/power", {});
      toast({ off: "Turning off", on: "Turning on…", wol: "Wake signal sent — the TV can take about 10 seconds" }[r.via] || "Power");
    }
    catch (e) { toast(e.message, true); }
  });
  document.querySelectorAll("[data-app]").forEach(b => b.addEventListener("click", async () => {
    buzz();
    try { await api("/api/app", { app: b.dataset.app }); toast("Opening " + b.textContent.trim()); }
    catch (e) { toast(e.message, true); }
  }));
  $("typeForm").addEventListener("submit", async ev => {
    ev.preventDefault();
    const s = $("typeText").value; if (!s) return;
    try { await api("/api/text", { text: s }); $("typeText").value = ""; toast("Sent to TV"); } catch (e) { toast(e.message, true); }
  });

  // settings sheet
  $("openSettings").onclick = () => { $("settings").hidden = false; refresh(); };
  $("closeSettings").onclick = () => { $("settings").hidden = true; };
  $("saveHost").onclick = async () => {
    try { const r = await api("/api/host", { host: $("hostIn").value }); toast("Found " + r.name); refresh(); }
    catch (e) { toast(e.message, true); }
  };
  $("scan").onclick = async () => {
    $("found").textContent = "Searching… (up to 30 s)";
    try {
      const r = await api("/api/discover");
      if (!r.tvs.length) { $("found").textContent = "No Philips TV answered. Check it is on and enter its IP address."; return; }
      $("found").innerHTML = "";
      r.tvs.forEach(tv => {
        const b = document.createElement("button"); b.className = "wide"; b.textContent = `${tv.name} — ${tv.ip}`;
        b.onclick = () => { $("hostIn").value = tv.ip; $("saveHost").click(); };
        $("found").appendChild(b);
      });
    } catch (e) { $("found").textContent = e.message; }
  };
  $("saveMac").onclick = async () => {
    try { await api("/api/mac", { mac: $("macIn").value }); toast("MAC address saved"); refresh(); } catch (e) { toast(e.message, true); }
  };
  $("pairStart").onclick = async () => {
    try { await api("/api/pair/start", {}); toast("Look at the TV for the PIN"); $("pinIn").focus(); } catch (e) { toast(e.message, true); }
  };
  $("pairFinish").onclick = async () => {
    try { await api("/api/pair/finish", { pin: $("pinIn").value }); toast("Paired"); $("pinIn").value = ""; refresh(); }
    catch (e) { toast(e.message, true); }
  };

  refresh();
})();
