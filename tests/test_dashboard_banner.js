// Presentation regressions: no network, DOM commands, or charging mutations.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../raspi-gateway/web/app.js"), "utf8");
const end = source.indexOf('\nwindow.addEventListener("resize"');
assert(end > 0, "Dashboard bootstrap boundary must exist");
const context = {};
vm.createContext(context);
vm.runInContext(source.slice(0, end), context);
const banner = context.heroBannerPresentation;
assert.equal(typeof banner, "function");
const base = () => ({
  ok: true, kitcom_age_s: 1.5, kitcom_stale: false, mode: "raspi_auto", safety_state: "ok", wallbox_operational: true,
  target_reason: "delta_below_threshold", control_config: {grid_charge_enabled: true},
  sensors: {ev_plugged: null, ev_charging: true, ev_soc_pct: 70},
  wallbox: {connected: true, ev_connected: true, charging: true,
    instant_current_a: 16.56, ev_power_w: 3619.07},
});
let passed = 0;
function test(name, fn) {fn(); passed++; console.log("PASS " + name);}

test("live payload: native charging wins over missing or false Kia plug", () => {
  for (const kiaPlug of [null, false, undefined]) {
    const data = base(); data.sensors.ev_plugged = kiaPlug;
    const got = banner(data);
    assert.equal(got.cls, "good"); assert.match(got.headText, /^In carica/);
    assert.match(got.headText, /16\.6 A · 3\.6 kW/);
    assert.doesNotMatch(got.headText, /non collegata/);
  }
});
test("ordinary actuation cooldown keeps charging green", () => {
  const data = base(); data.safety_state = "cooldown"; data.target_reason = "actuation_in_progress";
  const got = banner(data);
  assert.equal(got.cls, "good"); assert.match(got.headText, /^In carica/);
  assert.match(got.detailText, /Regolazione della corrente/);
  assert.doesNotMatch(got.detailText, /sistema è in protezione/);
});
test("missing raw KitCom is supported and unknown local plug does not hide real draw", () => {
  const data = base(); delete data.wallbox.ev_connected; data.wallbox.charging = false;
  assert.match(banner(data).headText, /^In carica/);
});
test("Kia charging does not override confirmed native disconnect", () => {
  const data = base(); Object.assign(data.wallbox,{ev_connected:false,charging:false,instant_current_a:0,ev_power_w:0});
  assert.equal(banner(data).headText, "Auto non collegata");
});
test("unknown native presence stays unknown even if Kia says plugged", () => {
  const data = base(); data.sensors.ev_plugged = true;
  Object.assign(data.wallbox,{ev_connected:null,charging:false,instant_current_a:0,ev_power_w:0});
  const got = banner(data); assert.equal(got.cls,"warn");
  assert.equal(got.headText,"Collegamento auto non confermato");
});
test("unavailable wallbox does not reuse old charging values", () => {
  const data = base(); data.wallbox_operational = false;
  assert.equal(banner(data).headText,"Stato wallbox non disponibile");
});
test("real electrical faults outrank charging", () => {
  for (const safety of ["hard_limit","sensor_stale","sensor_incomplete"]) {
    const data = base(); data.safety_state = safety;
    const got=banner(data); assert.equal(got.cls,"bad");
    assert.doesNotMatch(got.headText,/^In carica/);
  }
});
test("restart lockout and recovery have a real remaining countdown", () => {
  const data=base(); data.safety_state="recovery"; data.restart_lockout=true;
  data.safety_recovery={cooldown_remaining_s:97.2};
  const got=banner(data); assert.equal(got.cls,"warn");
  assert.equal(got.headText,"Ripartenza protetta in attesa");
  assert.match(got.detailText,/98 s/);
});
test("safe mode describes requested pause and later physical stop", () => {
  const data=base(); data.mode="safe"; data.safety_state="safe";
  assert.equal(banner(data).headText,"Pausa richiesta · arresto in corso");
  Object.assign(data.wallbox,{charging:false,instant_current_a:0,ev_power_w:0});
  assert.equal(banner(data).headText,"Ricarica in pausa");
});
test("off does not claim an ongoing charge has stopped", () => {
  const data=base(); data.mode="off";
  assert.match(banner(data).headText,/In carica.*automatico spento/);
  Object.assign(data.wallbox,{charging:false,instant_current_a:0,ev_power_w:0});
  assert.equal(banner(data).headText,"Controllo automatico spento");
});
test("idle actuation is a pending command without an alarm", () => {
  const data=base(); data.safety_state="cooldown"; data.target_reason="actuation_in_progress";
  Object.assign(data.wallbox,{charging:false,instant_current_a:0,ev_power_w:0});
  const got=banner(data); assert.equal(got.cls,"warn");
  assert.equal(got.headText,"Comando wallbox in corso");
});
test("grid-enabled waiting does not falsely require more sunshine", () => {
  const data=base(); data.target_reason="grid_charge_min_start";
  Object.assign(data.wallbox,{charging:false,instant_current_a:0,ev_power_w:0});
  const got=banner(data); assert.match(got.headText,/Auto collegata/);
  assert.match(got.detailText,/FV e rete/); assert.doesNotMatch(got.headText,/sole/);
});
test("power uses actual watts and never fabricates 230V conversion", () => {
  const data=base(); data.wallbox.instant_current_a=20; data.wallbox.ev_power_w=4100;
  assert.match(banner(data).headText,/4\.1 kW/);
  delete data.wallbox.ev_power_w;
  assert.doesNotMatch(banner(data).headText,/kW/);
});
test("gateway failure cannot claim charging", () => {
  assert.equal(banner(null).headText,"Gateway non raggiungibile");
  assert.equal(banner({ok:false,error:"timeout"}).detailText,"timeout");
});
test("unexpected safety status remains visible", () => {
  const data=base(); data.safety_state="new_fault";
  const got=banner(data); assert.equal(got.cls,"warn"); assert.match(got.detailText,/new_fault/);
});

function withKitcom(code, current = 0) {
  const data = base();
  Object.assign(data.wallbox, {
    status: `KitComState:${code}`, instant_current_a: current, ev_power_w: current * 230,
    raw: {kitcom: {values: {state: code}, decoded: {state: {label: "charging"}}}},
  });
  return data;
}
test("authorized C at zero current is waiting even with the deployed charging=true flag", () => {
  const data = withKitcom("C");
  const got = banner(data);
  assert.equal(got.cls, "warn");
  assert.equal(got.headText, "Auto collegata · in attesa");
  assert.match(got.detailText, /Avvio autorizzato.*attendo l’erogazione/);
  delete data.wallbox.raw;
  assert.equal(banner(data).headText, got.headText, "current native status also resolves C");
});
test("B and J are waiting, I is complete, and D E G H require measured draw", () => {
  for (const code of ["B", "J"]) {
    assert.equal(banner(withKitcom(code)).headText, "Auto collegata · in attesa");
    assert.match(context.kitcomStateLabel(code), /attesa/);
  }
  assert.equal(banner(withKitcom("I")).headText, "Ricarica completata");
  for (const code of ["D", "E", "G", "H"]) {
    const data = withKitcom(code); data.wallbox.charging = false;
    assert.equal(banner(data).headText, "Erogazione indicata · corrente non rilevata");
    assert.equal(context.wallboxChargePresentation(data).charging, false);
    assert.match(context.kitcomStateLabel(code), /^Erogazione indicata/);
    delete data.wallbox.instant_current_a; delete data.wallbox.ev_power_w;
    assert.equal(banner(data).headText, "Erogazione indicata · misura da verificare");
    assert.equal(context.wallboxChargePresentation(data).charging, false);
    data.wallbox.instant_current_a = 14;
    assert.match(banner(data).headText, /^In carica a 14\.0 A/);
  }
});
test("power proves draw only when current is missing, above the standby threshold", () => {
  const data = withKitcom("C");
  data.wallbox.ev_power_w = 3300;
  assert.equal(banner(data).headText, "Auto collegata · in attesa", "explicit zero current wins over estimated watts");
  data.wallbox.instant_current_a = null;
  assert.match(banner(data).headText, /^In carica · 3\.3 kW/);
  data.wallbox.ev_power_w = 150;
  assert.equal(banner(data).headText, "Auto collegata · in attesa");
});
test("RS485 fallback and invalid KitCom snapshots cannot reuse cached native state", () => {
  for (const invalid of ["rs485", "ok", "read_ok"]) {
    const data = withKitcom("E");
    if (invalid === "rs485") Object.assign(data, {wallbox_operational_source: "rs485_modbus", rs485_age_s: 2});
    else data.wallbox.raw.kitcom[invalid] = false;
    assert.equal(banner(data).headText, "Auto collegata · in attesa");
    assert.equal(context.wallboxChargePresentation(data).sessionLabel, "Auto collegata · in attesa");
    data.wallbox.instant_current_a = 14;
    assert.match(banner(data).headText, /^In carica/);
  }
});
test("real local current outranks a lagging waiting or disconnected state", () => {
  for (const code of ["A", "B", "C", "J"]) {
    const data = withKitcom(code, 14.5); data.wallbox.ev_connected = false;
    assert.match(banner(data).headText, /^In carica a 14\.5 A/);
    assert.match(context.wallboxChargePresentation(data).sessionLabel, /^In carica/);
    data.wallbox_operational = false;
    assert.equal(banner(data).headText, "Stato wallbox non disponibile");
  }
});
test("standby draw cannot turn a connected wait into charging", () => {
  const data = withKitcom("C", 0.04); data.wallbox.ev_power_w = 8;
  assert.equal(banner(data).headText, "Auto collegata · in attesa");
  data.wallbox.instant_current_a = 0.5;
  assert.equal(context.wallboxChargePresentation(data).charging, false);
});
test("old command state cannot override the current wallbox snapshot", () => {
  const data = withKitcom("C");
  data.last_command = {response: {after: {values: {state: "E"}}, writes: [{values: {state: "E"}}]}};
  assert.equal(banner(data).headText, "Auto collegata · in attesa");
  assert.match(context.wallboxChargePresentation(data).sessionLabel, /attesa \(C\)/);
  data.wallbox.raw.kitcom.values.state = "E";
  data.last_command.response.after.values.state = "C";
  assert.equal(banner(data).headText, "Erogazione indicata · corrente non rilevata");
});
test("waiting C retains protection, pause, and restart priority", () => {
  const data = withKitcom("C"); data.mode = "safe";
  assert.equal(banner(data).headText, "Ricarica in pausa");
  data.mode = "raspi_auto"; data.safety_state = "sensor_stale";
  assert.equal(banner(data).headText, "Misure elettriche non valide");
  data.safety_state = "recovery"; data.restart_lockout = true;
  assert.equal(banner(data).headText, "Ripartenza protetta in attesa");
});

// Render the same state into the session, operating panel, and CSS animation.
// Only the canvas drawing is stubbed; no bootstrap or request runs here.
function classList() {
  const classes = new Set();
  return {add: (...items) => items.forEach((item) => classes.add(item)),
    remove: (...items) => items.forEach((item) => classes.delete(item)),
    toggle: (item, enabled) => enabled ? classes.add(item) : classes.delete(item),
    contains: (item) => classes.has(item)};
}
const nodes = new Map();
context.document = {
  body: {classList: classList()}, querySelectorAll: () => [],
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, {textContent: "", value: "16", style: {}, classList: classList()});
    return nodes.get(id);
  },
};
context.drawGauge = () => {};
test("CC to CAUOK gap shows progress without claiming a link, draw or available start", () => {
  const data = Object.assign(base(), {
    wallbox_operational: false, wallbox_operational_source: "none", kitcom_stale: true,
    kitcom_age_s: null, target_reason: "actuation_in_progress", safety_state: "cooldown",
    wallbox: {connected: false, charging: false},
  });
  context.updateSmartControl(withKitcom("E", 16));
  const buttons = ["startBtn", "applyCurrentBtn", "stopBtn"].map(id => ({ id }));
  const original = context.document.querySelectorAll;
  context.document.querySelectorAll = selector => selector === "button" ? buttons : [];
  try {
    context.updateSmartControl(data);
    context.updateHeroBanner(data);
    assert.deepEqual(buttons.map(b => b.disabled), [true, true, false]);
    for (const id of ["heroSession", "chargeStatus", "opsWallboxState", "kitcomUsbState", "hbHead"]) {
      assert.equal(nodes.get(id).textContent, "Avvio in corso", id);
    }
    for (const id of ["instantCurrent", "heroPower", "heroSetpoint", "kitcomCc"]) {
      assert.equal(nodes.get(id).textContent, "--", id);
    }
    assert.equal(nodes.get("connectionText").textContent, "in attesa");
    for (const cls of ["is-charging", "is-online", "is-offline"]) {
      assert.equal(context.document.body.classList.contains(cls), false, cls);
    }
    assert.equal(banner({...data, safety_state: "hard_limit"}).cls, "bad");
    assert.equal(banner({...data, safety_state: "sensor_stale"}).cls, "bad");
    Object.assign(data, {target_reason: "wallbox_offline", safety_state: "offline"});
    context.updateSmartControl(data);
    assert.equal(nodes.get("connectionText").textContent, "offline");
    assert.equal(banner(data).headText, "Stato wallbox non disponibile");
  } finally {
    context.document.querySelectorAll = original;
  }
});
test("rendered C removes charging animation and labels in every operational panel", () => {
  context.updateOperationalWallbox(withKitcom("E", 16));
  assert.equal(context.document.body.classList.contains("is-charging"), true);
  const data = withKitcom("C");
  context.updateOperationalWallbox(data);
  context.updateOperationalSummary(data);
  context.updateKitcomModeSnapshot(data.wallbox.raw.kitcom);
  assert.equal(context.document.body.classList.contains("is-charging"), false);
  for (const id of ["heroSession", "chargeStatus", "opsWallboxState", "kitcomStateLabel"]) {
    assert.match(nodes.get(id).textContent, /Avvio autorizzato · in attesa \(C\)/, id);
    assert.doesNotMatch(nodes.get(id).textContent, /In carica|charging/, id);
  }
});
test("unavailable snapshot removes an earlier charging animation and session label", () => {
  context.updateOperationalWallbox(withKitcom("E", 16));
  const data = withKitcom("E", 16); data.wallbox_operational = false;
  context.updateOperationalWallbox(data);
  assert.equal(context.document.body.classList.contains("is-charging"), false);
  assert.equal(nodes.get("heroSession").textContent, "Stato non disponibile");
  assert.equal(nodes.get("chargeStatus").textContent, "Stato non disponibile");
});
test("active native state without measured draw does not animate or claim charging", () => {
  for (const current of [0, null]) {
    const data = withKitcom("E");
    data.wallbox.instant_current_a = current; data.wallbox.ev_power_w = current;
    context.updateOperationalWallbox(data);
    assert.equal(context.document.body.classList.contains("is-charging"), false);
    assert.equal(nodes.get("heroSession").textContent, current === null ? "Assorbimento non verificato (E)" : "Erogazione indicata (E)");
    assert.doesNotMatch(nodes.get("chargeStatus").textContent, /In carica/);
  }
});
test("missing local current and power do not become zero, waiting or charging", () => {
  for (const code of ["B", "C", "J", "E"]) {
    const data = withKitcom(code);
    data.wallbox.instant_current_a = null;
    data.wallbox.ev_power_w = null;
    context.updateSmartControl(data);
    for (const id of ["heroSession", "chargeStatus", "opsWallboxState", "kitcomStateLabel"]) {
      assert.doesNotMatch(nodes.get(id).textContent, /in carica|attesa/i, id);
    }
    for (const id of ["heroCurrent", "instantCurrent", "ternaLive", "opsCurrent", "heroPower", "estimatedPower", "opsPower"]) {
      assert.match(nodes.get(id).textContent, /^--/, id);
    }
    assert.doesNotMatch(banner(data).headText, /in carica|attesa/i);
    data.safety_state = "monitor_only";
    assert.equal(banner(data).headText, "Assorbimento non verificato");
    data.safety_state = "safe";
    assert.match(banner(data).headText, /arresto da verificare/);
  }
});
test("watts remain available without inventing amperage, including during monitor mode", () => {
  const data = withKitcom("C");
  data.wallbox.instant_current_a = null;
  data.wallbox.ev_power_w = 3550;
  context.updateOperationalWallbox(data);
  context.updateOperationalSummary(data);
  assert.equal(nodes.get("heroCurrent").textContent, "-- A");
  assert.equal(nodes.get("heroPower").textContent, "3.55 kW");
  assert.equal(nodes.get("opsPower").textContent, "3.55 kW");
  assert.match(nodes.get("heroSession").textContent, /^In carica/);
  data.safety_state = "monitor_only";
  assert.match(banner(data).headText, /^In carica/);
  data.wallbox_operational = false;
  context.updateOperationalSummary(data);
  assert.equal(nodes.get("opsPower").textContent, "-- kW");
});
test("stale or absent KitCom age clears charging, measurements and previous setpoints", () => {
  const data = withKitcom("E", 16);
  data.wallbox.setpoint_a = 20;
  data.wallbox.raw.kitcom.values.cc = 20;
  context.updateOperationalWallbox(data);
  assert.match(nodes.get("kitcomAge").textContent, /Valida .*1.5 s/);
  for (const meta of [{kitcom_age_s:32.7,kitcom_stale:true}, {kitcom_age_s:null}, {kitcom_age_s:-1}, {kitcom_stale:undefined}]) {
    const status = {...data, ...meta};
    const view = context.wallboxChargePresentation(status);
    assert.equal(view.charging, false);
    assert.equal(view.plugged, null);
    assert.equal(view.instant, null);
    assert.equal(view.powerW, null);
    context.updateOperationalSummary(status);
    context.updateOperationalWallbox(status);
    assert.equal(context.document.body.classList.contains("is-charging"), false);
    assert.equal(nodes.get("opsEffectiveLimit").textContent, "-- A");
    assert.equal(nodes.get("heroSetpoint").textContent, "--");
    assert.doesNotMatch(banner(status).headText, /In carica|non collegata/i);
    assert.match(nodes.get("kitcomAge").textContent, meta.kitcom_stale ? /Scaduta .*32.7 s/ : /Non disponibile/);
  }
  data.kitcom_age_s = 0;
  context.updateOperationalWallbox(data);
  assert.match(nodes.get("kitcomAge").textContent, /Valida .*0.0 s/);
  assert.equal(context.document.body.classList.contains("is-charging"), true);
});
test("RS485 fallback has its own age and cannot provide a KitCom pilot limit", () => {
  const data = withKitcom("E", 14);
  Object.assign(data, {wallbox_operational_source:"rs485_modbus", kitcom_stale:true,
    kitcom_age_s:31, rs485_age_s:2});
  data.wallbox.setpoint_a = 32;
  context.updateOperationalWallbox(data);
  assert.equal(nodes.get("heroSetpoint").textContent, "-- A");
  assert.equal(nodes.get("heroCurrent").textContent, "14.0 A");
  for (const age of [null, 16, -1]) {
    data.rs485_age_s = age;
    const view = context.wallboxChargePresentation(data);
    assert.equal(view.charging, false);
    assert.equal(view.instant, null);
  }
});
test("confirmed fresh CC wins over all previous command echoes", () => {
  const data = withKitcom("E", 12.55);
  data.wallbox.raw.kitcom.values.cc = 14;
  data.last_command = {ok: true, target_amps: 24, response: {
    before:{values:{cc:12}}, after:{values:{cc:17}}, writes:[{values:{cc:24}}]}};
  data.last_command_age_s = 16;
  assert.equal(context.kitcomValuesFromControl(data).cc, 14);
  assert.equal(context.requestedLimitFromControl(data), null);
  data.kitcom_stale = true;
  assert.equal(context.kitcomValuesFromControl(data).cc, undefined);
});
test("unplugged cable and missing measurements remain distinct from a measured zero", () => {
  const data = withKitcom("A", 0);
  context.updateOperationalWallbox(data);
  assert.equal(nodes.get("instantCurrent").textContent, "0.0");
  assert.doesNotMatch(banner(data).headText, /misura assente/);
  data.wallbox.instant_current_a = null;
  data.wallbox.ev_power_w = null;
  context.updateOperationalWallbox(data);
  assert.equal(nodes.get("instantCurrent").textContent, "--");
  assert.equal(nodes.get("heroPower").textContent, "-- kW");
  assert.equal(context.wallboxChargePresentation(data).plugged, false);
  assert.match(banner(data).headText, /Auto non collegata .*misura assente/);
  data.mode = "safe";
  assert.match(banner(data).headText, /arresto da verificare/);
});
test("gateway error removes an earlier charging animation and session label", () => {
  for (const data of [null, {ok: false, error: "timeout"}]) {
    context.updateOperationalWallbox(withKitcom("E", 16));
    context.updateOperationalWallbox(data);
    assert.equal(context.document.body.classList.contains("is-charging"), false);
    assert.equal(nodes.get("heroSession").textContent, "Stato non disponibile");
    assert.equal(nodes.get("chargeStatus").textContent, "Stato non disponibile");
  }
});
test("failed refresh marks cached values as stale and removes charging animation", () => {
  context.updateOperationalWallbox(withKitcom("E", 16));
  vm.runInContext("state.lastLiveControl = {ok: true}; state.lastLiveControlAt = Date.now();", context);
  context.showControlUnavailable(new Error("timeout"));
  assert.equal(context.document.body.classList.contains("is-charging"), false);
  assert.equal(nodes.get("heroSession").textContent, "Stato non disponibile");
  assert.equal(nodes.get("opsWallboxState").textContent, "Stato non aggiornato");
  assert.equal(nodes.get("hbHead").textContent, "Stato non aggiornato");
});
test("monitor mode never claims active protection or an automatic stop", () => {
  const data = base();
  data.safety_state = "monitor_only";
  assert.match(banner(data).headText, /In carica · monitoraggio/);
  assert.match(banner(data).detailText, /disattivati/);
  Object.assign(data.wallbox, {charging:false, instant_current_a:0, ev_power_w:0});
  assert.match(banner(data).headText, /in attesa/);
});
test("station R and a diagnostic word are visible even when the serial error label is empty", () => {
  const data = withKitcom("R");
  data.wallbox.raw.kitcom.ok = false;
  data.wallbox.raw.rs485 = {ok: true};
  data.rs485_age_s = 1;
  data.kitcom_stale = true;
  data.wallbox.raw.rs485_values = {error_word: 32};
  data.safety_state = "monitor_only";
  assert.equal(banner(data).cls, "bad");
  assert.match(banner(data).headText, /KitCom R .*RS485 0x0020/);
  data.wallbox.raw.rs485.ok = false;
  assert.doesNotMatch(banner(data).headText, /0x0020/);
  data.wallbox.raw.rs485.ok = true;
  data.kitcom_age_s = 35;
  data.rs485_age_s = 21;
  assert.doesNotMatch(banner(data).headText, /KitCom R|0x0020/);
});
console.log(`${passed} dashboard banner tests passed`);
