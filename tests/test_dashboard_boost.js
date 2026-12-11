// Local presentation/command-contract tests. Fake fetch never contacts a gateway.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../raspi-gateway/web/app.js"), "utf8");
const html = fs.readFileSync(path.join(__dirname, "../raspi-gateway/web/index.html"), "utf8");
const end = source.indexOf('\nwindow.addEventListener("resize"');
assert(end > 0, "Dashboard bootstrap boundary must exist");

const enabled = {kitcom_configured: true, control_enabled: true, min_amps: 8, max_amps: 16};
function dashboard(access = enabled) {
  const nodes = new Map();
  const document = {activeElement: null, getElementById: id => nodes.get(id) || null,
    querySelectorAll: selector => selector === "button" ? [...nodes.values()].filter(n => n.tagName === "BUTTON") : []};
  for (const match of html.matchAll(/<(\w+)\b[^>]*\bid="([^"]+)"[^>]*>/g)) {
    const listeners = {};
    const node = {id: match[2], tagName: match[1].toUpperCase(), value: "", textContent: "", title: "",
      disabled: /\bdisabled\b/.test(match[0]), hidden: /\bhidden\b/.test(match[0]),
      classList: {add() {}, remove() {}, toggle() {}},
      setAttribute() {}, removeAttribute() {},
      blur() {document.activeElement = null;},
      addEventListener(name, fn) {(listeners[name] ||= []).push(fn);},
      async emit(name, data = {}) {for (const fn of listeners[name] || []) await fn(data);}};
    nodes.set(node.id, node);
  }
  const calls = [];
  const context = {document, AbortController, setTimeout: () => 1, clearTimeout() {},
    fetch: async (url, options = {}) => {
      calls.push({url, options});
      return {ok: true, json: async () => ({ok: true})};
    }};
  vm.createContext(context);
  vm.runInContext(source.slice(0, end), context);
  // Keep real binding, editable handling, POST/readback and command feedback.
  context.refreshAll = async () => {};
  context.bindControls();
  if (access) context.applyAccess(access);
  const slider = nodes.get("evGridBoostSlider");
  const button = nodes.get("applyEvGridBoostBtn");
  const sync = value => context.syncGridBoostControl({ev_grid_boost_until_soc_pct: value});
  const edit = async value => {slider.value = String(value); await slider.emit("input");};
  const apply = async () => {document.activeElement = button; await button.emit("click");};
  return {context, document, nodes, slider, button, sync, edit, apply, calls};
}

let passed = 0;
async function test(name, fn) {await fn(); passed++; console.log("PASS " + name);}
(async () => {
  await test("bootstrap and read-only refresh lock every write except Stop", async () => {
    const d = dashboard(null);
    assert.match(html, /id="accessLabel">Sola lettura/);
    assert.doesNotMatch(html, /storico\.html|\.webp|kitcom(?:Permanent|Modbus|Hphc|Reset)Btn/);
    for (const tag of html.matchAll(/<(?:button|input)\b[^>]+>/g)) {
      if (!/stopBtn|refreshBtn/.test(tag[0])) assert.match(tag[0], /disabled/);
    }
    for (const access of [null, {...enabled, control_enabled: false}, {...enabled, kitcom_configured: false},
      {...enabled, max_amps: 55}, {...enabled, max_amps: 7}, {...enabled, control_enabled: "false"}]) {
      d.context.applyAccess(access);
      d.sync(60);
      assert.equal(d.nodes.get("accessLabel").textContent, "Sola lettura");
      assert.equal(d.nodes.get("tripProfile").hidden, true);
      for (const node of d.nodes.values()) {
        if (["BUTTON", "INPUT"].includes(node.tagName)) {
          assert.equal(node.disabled, !["stopBtn", "refreshBtn"].includes(node.id), node.id);
        }
      }
      await d.apply();
      await d.context.refreshTripProfile();
      await d.context.refreshSolarFollowHistory();
      await assert.rejects(d.context.postJson("/api/control/mode", {mode: "manual"}), /sola lettura/);
    }
    assert.equal(d.calls.length, 0);
    await d.nodes.get("stopBtn").emit("click");
    assert.equal(d.calls.length, 1);
    assert.equal(d.calls[0].url, "/api/control/stop");
  });
  await test("configured current bounds, separate Apply and Start, failure closes access", async () => {
    const d = dashboard({...enabled, min_amps: 10, max_amps: 12});
    const slider = d.nodes.get("currentSlider");
    assert.equal(slider.min, "10"); assert.equal(slider.max, "12");
    slider.value = "13";
    assert.throws(() => d.context.manualTargetAmps(), /fuori intervallo/);
    slider.value = "11";
    vm.runInContext("state.wallboxOperational = true; state.kitcomFresh = true", d.context);
    d.context.syncManualSession({mode: "manual", manual_session: "example-session"});
    await d.context.applyCurrent();
    await d.context.startWallbox();
    assert.deepEqual(d.calls.map(c => c.url), ["/api/kitcom/current/set", "/api/control/target-current"]);
    assert.equal(JSON.parse(d.calls[0].options.body).command, "CC");
    assert(d.calls.every(c => JSON.parse(c.options.body).amps === 11));
    assert(d.calls.every(c => JSON.parse(c.options.body).manual_session === "example-session"));
    d.context.fetch = async url => {assert.equal(url, "/api/access"); throw new Error("Offline");};
    await d.context.refreshAccess();
    assert.equal(slider.disabled, true);
    assert.equal(d.nodes.get("stopBtn").disabled, false);
  });
  await test("Start and Apply require explicit Manuale and cannot rearm after Stop", async () => {
    const d = dashboard();
    const manual = {mode: "manual", manual_session: "session-a"};
    d.nodes.get("currentSlider").value = "10";
    vm.runInContext("state.wallboxOperational = true; state.kitcomFresh = true", d.context);
    for (const status of [null, {mode:"safe"}, {mode:"manual"}, {...manual,mode:"raspi_auto"}, {...manual,safety_state:"monitor_only"}]) {
      d.context.syncManualSession(status);
      d.context.applyButtonState();
      assert.equal(d.nodes.get("startBtn").disabled, true);
      assert.equal(d.nodes.get("applyCurrentBtn").disabled, true);
      assert.throws(() => d.context.startWallbox(), /Manuale/);
      assert.throws(() => d.context.applyCurrent(), /Manuale/);
    }
    assert.equal(d.calls.length, 0);
    d.context.fetch = async (url, options) => {
      d.calls.push({url, options});
      return {ok:true, json:async () => url === "/api/control/mode" ? {...manual, ok:true} : {ok:true}};
    };
    await d.nodes.get("smartManualBtn").emit("click");
    assert.equal(d.nodes.get("startBtn").disabled, false);
    await d.nodes.get("startBtn").emit("click");
    assert.equal(JSON.parse(d.calls[1].options.body).manual_session, "session-a");
    await d.nodes.get("stopBtn").emit("click");
    assert.equal(d.nodes.get("applyCurrentBtn").disabled, true);
    assert.equal(d.nodes.get("startBtn").disabled, true);
    assert.throws(() => d.context.startWallbox(), /Manuale/);
    assert.equal(d.calls.length, 3);
    d.context.syncManualSession({...manual,manual_session:"session-b"});
    await d.context.applyCurrent();
    assert.equal(JSON.parse(d.calls[3].options.body).manual_session, "session-b");
    d.context.updateKitcomFreshness({kitcom_age_s:30, kitcom_stale:true});
    d.context.applyButtonState();
    for (const id of ["startBtn", "applyCurrentBtn"]) assert.equal(d.nodes.get(id).disabled, true);
    for (const send of [d.context.applyCurrent, d.context.startWallbox]) assert.throws(() => send(), /KitCom/);
    assert.equal(d.calls.length, 4);
    await d.nodes.get("stopBtn").emit("click");
    assert.equal(d.calls[4].url, "/api/control/stop");
    assert.equal(vm.runInContext("state.manualSession", d.context), null);
  });
  await test("Stop warning remains visible during refresh, browser reload and outage until saved", async () => {
    const memory = new Map();
    const storage = {getItem:key=>memory.get(key),setItem:(key,v)=>memory.set(key,v),removeItem:key=>memory.delete(key)};
    const d = dashboard();
    d.context.localStorage = storage;
    d.context.fetch = async () => ({ok:true, json:async () => ({ok:true, warning:"Pause is only in memory"})});
    await d.nodes.get("stopBtn").emit("click");
    const alert = d.nodes.get("pauseWarning");
    assert.equal(alert.hidden, false);
    assert.match(alert.textContent, /Pausa non salvata/);
    assert.match(d.nodes.get("lastCommand").textContent, /pausa non salvata/);
    d.context.updateSmartControl({ok:false});
    assert.equal(alert.hidden, false);
    const fresh = dashboard();
    fresh.context.localStorage = storage;
    fresh.context.showPauseWarning(null);
    assert.equal(fresh.nodes.get("pauseWarning").hidden, false);
    fresh.context.showPauseWarning({pause_persisted:null});
    assert.equal(fresh.nodes.get("pauseWarning").hidden, false);
    fresh.context.showPauseWarning({pause_persisted:true});
    assert.equal(fresh.nodes.get("pauseWarning").hidden, true);
    assert.equal(memory.size, 0);
    fresh.context.updateSmartControl({ok:true,mode:"safe",pause_persisted:false,pause_warning:"storage error"});
    assert.equal(fresh.nodes.get("pauseWarning").hidden, false);
  });
  await test("Stop in monitor mode makes no persistence claim", async () => {
    const d = dashboard({...enabled,control_enabled:false});
    d.context.fetch = async () => ({ok:true, json:async () => ({ok:true,pause_persisted:null})});
    await d.nodes.get("stopBtn").emit("click");
    assert.match(d.nodes.get("lastCommand").textContent, /nessuna pausa impostata/);
    assert.equal(d.nodes.get("pauseWarning").hidden, true);
  });
  await test("Stop remains available while a command awaits confirmation", async () => {
    const d = dashboard();
    let done;
    const pending = d.context.runCommand("Test", () => new Promise(resolve => {done = resolve;}));
    assert.equal(d.nodes.get("smartManualBtn").disabled, true);
    assert.equal(d.nodes.get("stopBtn").disabled, false);
    await d.nodes.get("stopBtn").emit("click");
    assert.equal(d.calls[0].url, "/api/control/stop");
    done(); await pending;
    assert.match(d.nodes.get("lastCommand").textContent, /Stop/);
  });
  await test("a timed-out write cannot be confirmed by an expired or incomplete readback", async () => {
    const d = dashboard();
    const response = {ok:true,read_ok:true,freshness_s:1,values:{cc:"14"}};
    for (const [extra, expected] of [[{},true], [{freshness_s:null},false], [{freshness_s:16},false],
      [{kitcom_stale:true},false], [{read_ok:false},false], [{ok:false},false], [{values:{cc:"12"}},false]]) {
      d.context.fetch = async url => {
        assert.equal(url, "/api/kitcom/current/snapshot");
        return {ok:true, json:async () => ({...response,...extra})};
      };
      assert.equal(await d.context.confirmCommandReadback({kind:"current",fields:{amps:14}}), expected);
    }
  });
  await test("a delayed manual response or timeout cannot supersede Stop", async () => {
    for (const timeout of [false, true]) {
      const d = dashboard();
      let resolve, reject;
      d.context.fetch = async (url) => {
        if (url === "/api/control/stop") return {ok:true, json:async () => ({ok:true, pause_persisted:true})};
        return new Promise((ok, fail) => {resolve = ok; reject = fail;});
      };
      const manual = d.nodes.get("smartManualBtn").emit("click");
      await d.nodes.get("stopBtn").emit("click");
      if (timeout) reject(new Error("timeout"));
      else resolve({ok:true, json:async () => ({ok:true, mode:"manual", manual_session:"old-session"})});
      await manual;
      assert.equal(vm.runInContext("state.manualSession", d.context), null);
      assert.match(d.nodes.get("lastCommand").textContent, /Stop/);
      assert.equal(d.nodes.get("startBtn").disabled, true);
    }
  });
  await test("missing sensor data stays unknown, and unavailable thresholds cannot be applied", () => {
    const d = dashboard();
    assert.equal(d.context.fmt(null), "--");
    d.context.pushSolarSample({values: {grid_import_w: 0, pv_w: null}});
    const series = d.context.collectSolarSeries();
    assert.equal(series.grid_import_w[0].value, 0);
    assert.equal(series.pv_w.length, 0);
    d.context.updateSmartControl({ok: true, mode: "raspi_auto",
      control_config: {pv_battery_start_soc_pct: 45, ev_low_soc_force_start_pct: 0}});
    for (const id of ["applyPvBatteryStartBtn", "applyEvLowSocStartBtn"]) assert.equal(d.nodes.get(id).disabled, false);
    d.context.updateSmartControl({ok: false});
    for (const id of ["applyPvBatteryStartBtn", "applyEvLowSocStartBtn"]) assert.equal(d.nodes.get(id).disabled, true);
  });
  await test("markup separates boost from legacy minimum and permits 0..100 in 0.1 steps", () => {
    assert.match(html, /id="evGridBoostSlider"[^>]*min="0"[^>]*max="100"[^>]*step="0.1"/);
    assert.match(html, /Rete rapida fino al SOC auto/);
    assert.match(html, /Avvio al minimo sotto SOC auto/);
    assert(html.indexOf('id="evGridBoostSlider"') < html.indexOf('id="evLowSocStartSlider"'));
  });
  await test("readback follows HA changes when there is no local edit", () => {
    const d = dashboard(); d.sync(50.1);
    assert.equal(d.slider.value, "50.1"); assert.equal(d.button.disabled, false);
    d.sync(63.4); assert.equal(d.slider.value, "63.4");
    assert.equal(d.nodes.get("evGridBoostValue").textContent, "63.4");
    assert.match(d.nodes.get("evGridBoostSaved").textContent, /63\.4%/);
  });
  await test("normal status refresh wires the boost readback and disables it on unavailable status", () => {
    const d = dashboard();
    d.context.updateSmartControl({ok: true, mode: "raspi_auto", wallbox_operational: false,
      control_config: {ev_grid_boost_until_soc_pct: 54.2}});
    assert.equal(d.slider.value, "54.2");
    assert.match(d.nodes.get("chargePolicy").textContent, /54\.2%/);
    d.context.updateSmartControl({ok: false, error: "Offline"});
    assert.equal(d.button.disabled, true);
    assert.match(d.nodes.get("chargePolicy").textContent, /non disponibili/);
  });
  await test("focus and dirty editing resist refresh; Escape restores latest external setting", async () => {
    const d = dashboard(); d.sync(50.1); d.document.activeElement = d.slider;
    d.sync(55); assert.equal(d.slider.value, "50.1");
    await d.edit(70.2); d.document.activeElement = null; d.sync(55);
    assert.equal(d.slider.value, "70.2");
    assert.match(d.nodes.get("evGridBoostSaved").textContent, /55%/);
    await d.slider.emit("keydown", {key: "Escape"}); d.sync(55);
    assert.equal(d.slider.value, "55");
  });
  await test("Apply changes only boost and waits for matching readback", async () => {
    const d = dashboard(); d.sync(50.1); await d.edit(62.3); await d.apply();
    assert.equal(d.calls.length, 1); assert.equal(d.calls[0].url, "/api/control/config");
    assert.deepEqual(JSON.parse(d.calls[0].options.body), {
      ev_grid_boost_until_soc_pct: 62.3, source: "WEB_UI", reason: "web_ui"});
    assert.match(d.nodes.get("lastCommand").textContent, /comando accettato/);
    d.sync(50.1); assert.equal(d.slider.value, "62.3");
    d.sync(62.3); assert.equal(d.slider.title, "");
    d.sync(66); assert.equal(d.slider.value, "66");
  });
  await test("zero is sent as an explicit disabled threshold", async () => {
    const d = dashboard(); d.sync(50.1); await d.edit(0); await d.apply(); d.sync(0);
    assert.equal(JSON.parse(d.calls[0].options.body).ev_grid_boost_until_soc_pct, 0);
    assert.match(d.nodes.get("evGridBoostSaved").textContent, /disabilitata \(0%\)/);
    assert.match(d.context.chargePolicyText({ev_grid_boost_until_soc_pct: 0}), /disabilitata/);
  });
  await test("an older acknowledgment cannot overwrite a newer unsent edit", async () => {
    const d = dashboard(); d.sync(50); await d.edit(65); await d.apply(); await d.edit(75);
    d.sync(65); assert.equal(d.slider.value, "75");
    assert.match(d.slider.title, /Modifica da applicare/);
  });
  await test("rejected command shows an error and preserves the selected value", async () => {
    const d = dashboard(); d.sync(50); await d.edit(70);
    d.context.fetch = async () => ({ok: false, status: 400, json: async () => ({ok: false, error: "Valore rifiutato"})});
    await d.apply(); d.sync(50);
    assert.equal(d.slider.value, "70");
    assert.match(d.nodes.get("lastCommand").textContent, /richiesta rifiutata/);
    assert.match(d.nodes.get("toast").textContent, /Valore rifiutato/);
    assert.equal(d.button.disabled, false);
  });
  await test("lost response uses readback and never resends the same unconfirmed command", async () => {
    const d = dashboard(); d.sync(50); await d.edit(70);
    let posts = 0;
    d.context.fetch = async (_url, options = {}) => {
      if (options.method === "POST") {posts++; throw new Error("Connection lost");}
      return {ok: true, json: async () => ({ok: true, config: {ev_grid_boost_until_soc_pct: 50}})};
    };
    await d.apply(); assert.match(d.nodes.get("lastCommand").textContent, /esito non confermato/);
    await d.apply(); assert.equal(posts, 1); assert.equal(d.slider.value, "70");
    d.sync(70); assert.match(d.nodes.get("lastCommand").textContent, /Valore confermato/);
    d.sync(71); assert.equal(d.slider.value, "71");
  });
  await test("missing or invalid server threshold cannot silently become zero", () => {
    const d = dashboard(); d.sync(50);
    for (const value of [undefined, null, false, "", -1, 101, "invalid"]) {
      d.sync(value); d.context.applyButtonState();
      assert.equal(d.button.disabled, true); assert.equal(d.slider.disabled, true);
      assert.throws(() => d.context.applyEvGridBoost(), /non disponibile o non valida/);
      assert.equal(d.slider.value, "50");
    }
    assert.equal(d.calls.length, 0);
  });
  await test("policy summary distinguishes explicit grid mode and boost from legacy urgent minimum", () => {
    const d = dashboard();
    assert.match(d.context.chargePolicyText({ev_grid_boost_until_soc_pct: 50.1}), /rete rapida fino al 50\.1%/);
    assert.match(d.context.chargePolicyText({ev_grid_boost_until_soc_pct: 50, grid_charge_enabled: true}), /Rete continua/);
    assert.match(d.context.chargePolicyText({ev_grid_boost_until_soc_pct: 0, ev_low_soc_force_start_pct: 30}), /avvio al minimo sotto il 30%/);
    assert.match(d.context.reasonToItalian("ev_renewable_grid_import_reduce")[0], /Prelievo da rete/);
  });
  console.log(`${passed} dashboard boost tests passed`);
})().catch(error => {console.error(error); process.exitCode = 1;});
