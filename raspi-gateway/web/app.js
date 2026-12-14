const $ = (id) => document.getElementById(id);

const state = {
  busy: false,
  stopping: false,
  commandVersion: 0,
  manualSession: null,
  controlEnabled: false,
  profileEnabled: false,
  historyEnabled: false,
  minAmps: 8,
  maxAmps: 32,
  sliderTouched: false,
  pvBatterySliderTouched: false,
  evLowSocSliderTouched: false,
  evGridBoostSliderTouched: false,
  evGridBoostAvailable: false,
  pvThresholdAvailable: false,
  evThresholdAvailable: false,
  solarSamples: [],
  solarHistory: null,
  solarHistoryFetchedAt: 0,
  solarHoverTs: null,
  solarLayout: null,
  wallboxOperational: false,
  kitcomFresh: false,
  operationalSource: "none",
  backend: "kitcom_usb",
  kitcomCurrentCommand: "CC",
  rs485ReadOnly: true,
  wallboxSetpoint: null,
  editVersions: {},
  pendingEdits: {},
  uncertainCommand: null,
  commandFeedbackUntil: 0,
  lastLiveControl: null,
  lastLiveControlAt: null,
};

const EDIT_FIELDS = {
  currentSlider: { flag: "sliderTouched", valueId: "sliderValue" },
  pvBatteryStartSlider: { flag: "pvBatterySliderTouched", valueId: "pvBatteryStartValue", field: "pv_battery_start_soc_pct" },
  evLowSocStartSlider: { flag: "evLowSocSliderTouched", valueId: "evLowSocStartValue", field: "ev_low_soc_force_start_pct" },
  evGridBoostSlider: { flag: "evGridBoostSliderTouched", valueId: "evGridBoostValue", field: "ev_grid_boost_until_soc_pct" },
};

function bindEditableSlider(id) {
  const node = $(id), field = EDIT_FIELDS[id];
  if (!node || !field) return;
  const edit = () => {
    state[field.flag] = true;
    state.editVersions[id] = (state.editVersions[id] || 0) + 1;
    delete state.pendingEdits[id];
    setText(field.valueId, node.value);
    node.title = "Modifica da applicare. Premi Applica per inviarla oppure Esc per annullarla.";
  };
  node.addEventListener("input", edit);
  node.addEventListener("change", edit);
  node.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    state[field.flag] = false;
    delete state.pendingEdits[id];
    node.title = "";
    node.blur();
    refreshAll().catch(() => {});
  });
}

function editableCanSync(id, value) {
  const field = EDIT_FIELDS[id], node = $(id), pending = state.pendingEdits[id];
  if (pending && Number(value) === pending.value && Number(node.value) === pending.value
      && (state.editVersions[id] || 0) === pending.version) {
    state[field.flag] = false;
    delete state.pendingEdits[id];
    node.title = "";
    if (state.uncertainCommand && pending.commandKey === state.uncertainCommand.key) {
      state.uncertainCommand = null;
      setText("lastCommand", "Valore confermato dalla lettura del Raspberry");
      state.commandFeedbackUntil = Date.now() + 60000;
    }
  }
  return !state[field.flag] && document.activeElement !== node;
}

function syncGridBoostControl(config) {
  const value = numberOrNull(config.ev_grid_boost_until_soc_pct);
  state.evGridBoostAvailable = value != null && value >= 0 && value <= 100;
  const slider = $("evGridBoostSlider"), button = $("applyEvGridBoostBtn");
  if (slider) slider.disabled = !state.controlEnabled || !state.evGridBoostAvailable;
  if (button) button.disabled = !state.controlEnabled || state.busy || state.stopping || !state.evGridBoostAvailable;
  setText("evGridBoostSaved", state.evGridBoostAvailable
    ? `Soglia sul Raspberry: ${value === 0 ? "disabilitata (0%)" : `${value}%`}`
    : "Soglia sul Raspberry non disponibile");
  if (slider && state.evGridBoostAvailable && editableCanSync("evGridBoostSlider", value)) {
    slider.value = String(value);
    setText("evGridBoostValue", String(value));
  }
}

function chargePolicyText(config) {
  if (config.grid_charge_enabled === true) {
    return "Rete continua abilitata: Raspi Auto usa FV e rete entro i limiti impostati. La soglia rete rapida non limita questa modalità.";
  }
  const boost = numberOrNull(config.ev_grid_boost_until_soc_pct);
  if (boost == null) return "In attesa delle impostazioni di ricarica dal Raspberry.";
  if (boost > 0) {
    return `Raspi Auto: rete rapida fino al ${boost}% con SOC valido; poi FV e accumulo disponibile, sempre entro i limiti impostati. Il limite finale resta impostato sull’auto.`;
  }
  const urgent = numberOrNull(config.ev_low_soc_force_start_pct);
  return `Rete rapida disabilitata. Regolazione con FV e accumulo${urgent > 0 ? ` e avvio al minimo sotto il ${urgent}% auto` : ""}, entro i limiti impostati.`;
}

function applyEvGridBoost() {
  const value = numberOrNull($("evGridBoostSlider").value);
  if (!state.evGridBoostAvailable || value == null || value < 0 || value > 100) {
    throw new Error("Soglia rete rapida non disponibile o non valida: aggiorna lo stato del Raspberry.");
  }
  return postJson("/api/control/config", { ev_grid_boost_until_soc_pct: value });
}

function commandExpectation(url, payload) {
  let fields = null, kind = null;
  if (url === "/api/control/config") { kind = "config"; fields = { ...payload }; delete fields.source; delete fields.reason; }
  else if (Number.isFinite(Number(payload.amps)) && /(?:current\/set|target-current)$/.test(url)) {
    kind = "current"; fields = { amps: Number(payload.amps) };
  }
  if (!kind) return null;
  // A later manual session must never reuse the outcome of an earlier request.
  const key = JSON.stringify([url, fields, payload.manual_session]);
  const edits = Object.entries(EDIT_FIELDS).flatMap(([id, field]) => {
    const value = kind === "current" && id === "currentSlider" ? fields.amps : fields[field.field];
    return value == null ? [] : [{ id, value: Number(value), version: state.editVersions[id] || 0 }];
  });
  return { kind, fields, key, edits };
}

function retainSubmittedEdits(expectation) {
  if (!expectation) return;
  for (const edit of expectation.edits) {
    const node = $(edit.id), field = EDIT_FIELDS[edit.id];
    if (node && Number(node.value) === edit.value && (state.editVersions[edit.id] || 0) === edit.version) {
      state[field.flag] = true;
      state.pendingEdits[edit.id] = { ...edit, commandKey: expectation.key };
      node.title = "Richiesta inviata; la selezione resta visibile fino alla lettura di conferma. Esc annulla la modifica locale.";
    }
  }
}

async function confirmCommandReadback(expectation) {
  if (!expectation) return false;
  if (expectation.kind === "config") {
    const result = await getJson("/api/control/config", 5000);
    return Object.entries(expectation.fields).every(([key, value]) => result.config && result.config[key] === value);
  }
  const result = await getJsonAllowFalse("/api/kitcom/current/snapshot", 8000);
  const age = numberOrNull(result.kitcom_age_s ?? result.freshness_s);
  return result.ok === true && result.read_ok !== false && result.kitcom_stale !== true
    && age != null && age >= 0 && age <= 15
    && numberOrNull(result.values?.cc) === expectation.fields.amps;
}

function setText(id, value) {
  const node = $(id);
  if (node) node.textContent = value;
}

function fmt(value, digits = 1, fallback = "--") {
  const number = numberOrNull(value);
  if (number === null) return fallback;
  return number.toFixed(digits);
}

function numberOrNull(value) {
  if (value == null || (typeof value !== "string" && typeof value !== "number") || String(value).trim() === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function ampText(value, digits = 0) {
  const number = numberOrNull(value);
  return number == null ? "-- A" : `${fmt(number, digits)} A`;
}

function profileNumber(value, min = 0, max = Infinity) {
  return typeof value === "number" && Number.isFinite(value) && value >= min && value <= max ? value : null;
}

function profileValue(value, unit, digits = 0) {
  if (value === null) return `-- ${unit}`;
  return `${value.toLocaleString("it-IT", { minimumFractionDigits: digits, maximumFractionDigits: digits })} ${unit}`;
}

function renderTripProfile(profile) {
  const panel = $("tripProfile");
  if (!panel) return;
  const target = profileNumber(profile?.target_soc_pct, 0, 100);
  const soc = profileNumber(profile?.soc_pct, 0, 100);
  const kiaLimit = profileNumber(profile?.kia_limit_pct, 0, 100);
  const expectedKiaLimit = profileNumber(profile?.expected_kia_limit_pct, 0, 100) ?? target;
  const grid = profileNumber(profile?.grid_target_w);
  const hardLimit = profileNumber(profile?.contract_hard_w);
  setText("tripProfileTarget", profileValue(target, "%"));
  setText("tripProfileSoc", profileValue(soc, "%", soc !== null && !Number.isInteger(soc) ? 1 : 0));
  setText("tripProfileLimit", `Limite auto: ${profileValue(kiaLimit, "%")}`);
  setText("tripProfileGrid", profileValue(grid === null ? null : grid / 1000, "kW", 1));
  setText("tripProfileHardLimit", profileValue(hardLimit === null ? null : hardLimit / 1000, "kW", 1));
  $("tripProfileSocFill").style.width = `${soc ?? 0}%`;

  const age = profile ? Date.now() / 1000 - profile.updated_at : null;
  const fresh = age !== null && age >= -30 && age <= 120;
  const limitMismatch = expectedKiaLimit !== null && kiaLimit !== null && expectedKiaLimit !== kiaLimit;
  let status = "Stato non disponibile";
  let summary = "Non è possibile verificare il profilo. Lo stato verrà controllato di nuovo automaticamente.";
  let displayState = "unavailable";
  if (profile) {
    displayState = "verify";
    status = "Stato da verificare";
    if (profile.phase === "completed") {
      displayState = "completed";
      status = "Terminato";
      const reasons = {
        soc_100_reached: "Obiettivo di carica raggiunto.",
        ev_unplugged: "Auto scollegata.",
        configuration_changed: "Impostazioni modificate: il profilo temporaneo è concluso.",
        kia_limit_changed: "Limite auto modificato: il profilo temporaneo è concluso.",
        mode_changed_by_user: "Modalità di controllo modificata: il profilo temporaneo è concluso.",
        manual_command_by_user: "Comando manuale ricevuto: il profilo temporaneo è concluso.",
      };
      summary = `${reasons[profile.reason] || "Il profilo temporaneo è concluso."} I valori mostrati sono l'ultimo stato del profilo, non misure attuali.`;
    } else if (!fresh) {
      summary = "I dati del profilo non sono aggiornati: attività e carica attuale non sono confermate.";
    } else if (profile.phase === "error") {
      summary = "Il profilo segnala un problema. Verifica lo stato della carica nei pannelli sopra.";
    } else if (limitMismatch) {
      summary = "Il limite auto è diverso dall'obiettivo del profilo. Verifica le impostazioni di carica.";
    } else {
      displayState = "active";
      status = "Attivo";
      summary = profile.charging === true
        ? "Auto in carica verso l'obiettivo, con i limiti di rete e le protezioni attivi."
        : profile.charging === false
          ? "Profilo attivo. Auto al momento non in carica; l'avvio resta soggetto alle condizioni di controllo."
          : "Profilo attivo. Stato della carica non disponibile.";
      if (profile.planning?.target_at_risk === true) {
        summary += " Il tempo o la potenza disponibili potrebbero non bastare per raggiungere l’obiettivo.";
      }
    }
  }
  panel.dataset.state = displayState;
  setText("tripProfileStatus", status);
  setText("tripProfileSummary", summary);

  const restoration = profile?.restoration || {};
  const previousGrid = profileNumber(restoration.grid_target_w, -Infinity);
  const previousSoc = profileNumber(restoration.ev_low_soc_force_start_pct, 0, 100);
  const previousAmps = profileNumber(restoration.min_amps);
  const restoreValues = [];
  if (previousGrid !== null) restoreValues.push(`rete: ${profileValue(Math.abs(previousGrid), "W")} ${previousGrid < 0 ? "export" : "import"}`);
  if (previousSoc !== null) restoreValues.push(`avvio urgente EV sotto ${profileValue(previousSoc, "%")}`);
  if (previousAmps !== null) restoreValues.push(`corrente minima ${profileValue(previousAmps, "A")}`);
  setText("tripProfileRestoration", restoreValues.length ? `Valori precedenti: ${restoreValues.join(" · ")}.` : "Valori precedenti non disponibili.");
  setText("tripProfileEditable", profile?.settings_editable === true
    ? "Puoi usare i controlli esistenti. La modifica delle impostazioni del profilo lo conclude: il campo cambiato viene mantenuto e gli altri vengono ripristinati."
    : "I controlli restano disponibili. Lo stato delle modifiche al profilo non è confermato; verifica il suo aggiornamento prima di fare affidamento sul ripristino.");
  if (profile) {
    const updated = new Date(profile.updated_at * 1000).toLocaleString("it-IT", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });
    const startedAt = profileNumber(profile.started_at);
    const started = startedAt === null ? "" : ` · Avviato il ${new Date(startedAt * 1000).toLocaleString("it-IT", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })}`;
    const updatedLabel = profile.phase === "completed" ? "Ultimo dato del profilo" : fresh ? "Aggiornato" : "Ultimo dato ricevuto";
    setText("tripProfileUpdated", `${updatedLabel} il ${updated}${started}`);
  } else {
    setText("tripProfileUpdated", "Stato del profilo non disponibile · nuovo controllo ogni 15 secondi.");
  }
}

let tripProfileFetching = false;
async function refreshTripProfile() {
  if (!state.profileEnabled || tripProfileFetching || !$("tripProfile")) return;
  tripProfileFetching = true;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const response = await fetch("/static/charging-profile.json", { cache: "no-store", signal: controller.signal });
    if (!response.ok) throw new Error("Profile unavailable");
    const profile = await response.json();
    if (!profile || profile.schema_version !== 1 || !["active", "completed", "error"].includes(profile.phase)
        || profileNumber(profile.updated_at, 1) === null) throw new Error("Invalid profile status");
    renderTripProfile(profile);
  } catch (_error) {
    renderTripProfile(null);
  } finally {
    clearTimeout(timeout);
    tripProfileFetching = false;
  }
}

async function fetchReadJson(url, timeoutMs = 8000, allowFalse = false) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(url, { cache: "no-store", signal: controller.signal });
    const data = await response.json();
    if (!response.ok || (!allowFalse && data.ok === false)) {
      throw new Error(data.error || `HTTP ${response.status}`);
    }
    return data;
  } catch (error) {
    if (error.name === "AbortError") {
      const timeoutError = new Error(`Risposta non ricevuta entro ${Math.ceil(timeoutMs / 1000)} s. Nuovo tentativo automatico.`);
      timeoutError.name = "TimeoutError";
      throw timeoutError;
    }
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

function getJson(url, timeoutMs = 8000) {
  return fetchReadJson(url, timeoutMs, false);
}

function getJsonAllowFalse(url, timeoutMs = 8000) {
  return fetchReadJson(url, timeoutMs, true);
}

async function postJson(url, payload = {}) {
  if (!state.controlEnabled && url !== "/api/control/stop") throw new Error("Gateway in sola lettura.");
  const version = state.commandVersion;
  let bodyPayload = payload;
  if (
    (url.startsWith("/api/control/") ||
      url.startsWith("/api/kitcom/") ||
      url.startsWith("/api/rs485/")) &&
    !bodyPayload.source
  ) {
    bodyPayload = {
      ...bodyPayload,
      source: "WEB_UI",
      reason: bodyPayload.reason || "web_ui",
    };
  }
  const expectation = commandExpectation(url, bodyPayload);
  if (expectation && state.uncertainCommand && expectation.key === state.uncertainCommand.key) {
    const confirmed = await confirmCommandReadback(expectation).catch(() => false);
    if (version !== state.commandVersion) return;
    if (confirmed) {
      state.uncertainCommand = null;
      retainSubmittedEdits(expectation);
      return { ok: true, readback_confirmed: true };
    }
    const error = new Error("Esito ancora non confermato: nessun duplicato inviato. Verifica la lettura o usa Stop.");
    error.ambiguous = true;
    throw error;
  }
  const controller = new AbortController();
  // Start may need a status poll, preparation and authorization. Stop can
  // still preempt this request independently while the gateway is busy.
  const timeout = setTimeout(() => controller.abort(), url === "/api/control/target-current" ? 45000 : 20000);
  try {
    const response = await fetch(url, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(bodyPayload), signal: controller.signal,
    });
    const data = await response.json();
    if (version !== state.commandVersion) return;
    if (!response.ok || data.ok === false) {
      if (url === "/api/control/stop" && (data.warning || data.pause_warning || data.pause_persisted === false)) {
        showPauseWarning(data, true);
      }
      const error = new Error(data.error || data.last_error || `HTTP ${response.status}`);
      error.commandRejected = true;
      throw error;
    }
    retainSubmittedEdits(expectation);
    return data;
  } catch (error) {
    if (version !== state.commandVersion) return;
    if (error.commandRejected) throw error;
    retainSubmittedEdits(expectation);
    state.uncertainCommand = expectation;
    setText("lastCommand", "Risposta non ricevuta: verifico la lettura del Raspberry…");
    const confirmed = await confirmCommandReadback(expectation).catch(() => false);
    if (version !== state.commandVersion) return;
    if (confirmed) {
      state.uncertainCommand = null;
      return { ok: true, readback_confirmed: true };
    }
    const uncertain = new Error("Esito non confermato: la richiesta può essere stata applicata. Nessun reinvio automatico.");
    uncertain.ambiguous = true;
    throw uncertain;
  } finally {
    clearTimeout(timeout);
  }
}

function clampAmps(amps) {
  return Math.max(state.minAmps, Math.min(state.maxAmps, Math.round(amps)));
}

function manualTargetAmps() {
  const value = Number($("currentSlider").value);
  if (!Number.isInteger(value) || value !== clampAmps(value)) throw new Error("Corrente fuori intervallo.");
  return value;
}

function syncManualSession(data) {
  const session = data?.mode === "manual" && data.ok !== false && data.safety_state !== "monitor_only"
    && typeof data.manual_session === "string" && data.manual_session.trim() ? data.manual_session : null;
  if (state.manualSession !== session && state.uncertainCommand?.kind === "current") state.uncertainCommand = null;
  state.manualSession = session;
}

function manualRequest() {
  if (!state.manualSession || state.stopping) throw new Error("Seleziona Manuale e attendi la conferma della modalità.");
  if (!state.kitcomFresh || !state.wallboxOperational) throw new Error("Attendi una lettura KitCom aggiornata.");
  return { amps: manualTargetAmps(), manual_session: state.manualSession };
}

function startWallbox() {
  return postJson("/api/control/target-current", { ...manualRequest(), reason: "web_manual_start_wallbox" });
}

function stopWallbox() {
  syncManualSession(null);
  return postJson("/api/control/stop", { reason: "web_manual_stop_wallbox" });
}

function applyCurrent() {
  return postJson("/api/kitcom/current/set", { ...manualRequest(), command: "CC",
    dry_run: false, confirm: "KITCOM_CURRENT_WRITE", reason: "web_kitcom_set_live_current" });
}

// Keep an unsaved-pause warning visible through polling, network loss and reloads.
// Only the flag is local. Access credentials and session IDs stay out of storage.
function showPauseWarning(data, stopReply = false) {
  const banner = $("pauseWarning");
  if (!banner) return false;
  const key = "evcharge.pauseUnsaved";
  const failed = !!(data?.pause_warning || data?.pause_persisted === false || (stopReply && data?.warning));
  const saved = data?.pause_persisted === true && !failed;
  let visible = failed || (!saved && !banner.hidden && !!banner.textContent);
  try {
    if (failed) localStorage.setItem(key, "1");
    if (saved) localStorage.removeItem(key);
    if (!saved && localStorage.getItem(key) === "1") visible = true;
  } catch { /* Browser storage is optional. The gateway also reports this condition. */ }
  if (visible && (banner.hidden || !banner.textContent)) {
    banner.textContent = "Pausa non salvata sul Raspberry. Dopo un riavvio può riprendere la modalità precedente. Verifica lo stato e la memoria del Raspberry. Per confermare la pausa ripeti Stop con i comandi abilitati.";
  }
  banner.hidden = !visible;
  return failed;
}

async function getOptionalJson(url, timeoutMs = 8000) {
  try {
    return await getJson(url, timeoutMs);
  } catch (error) {
    return { ok: false, error: error.message };
  }
}

function toast(message, isError = false) {
  const node = $("toast");
  node.textContent = message;
  node.classList.toggle("error", isError);
  node.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => {
    node.hidden = true;
  }, isError ? 7000 : 3800);
}

async function runCommand(label, callback) {
  // Stop has its own lane, even when another command is awaiting confirmation.
  const stopping = callback === stopWallbox;
  if (state.stopping || (!stopping && (!state.controlEnabled || state.busy))) return;
  const version = ++state.commandVersion;
  if (stopping) state.stopping = true;
  else state.busy = true;
  applyButtonState();
  state.commandFeedbackUntil = Date.now() + 60000;
  const activeButton = document.activeElement && document.activeElement.tagName === "BUTTON" ? document.activeElement : null;
  const buttonLabel = activeButton && activeButton.textContent;
  if (activeButton) { activeButton.textContent = "Invio…"; activeButton.setAttribute("aria-busy", "true"); }
  $("lastCommand").textContent = `${label} in corso`;
  try {
    const result = await callback();
    if (version !== state.commandVersion) return;
    if (result?.mode && !stopping) syncManualSession(result);
    const unsaved = showPauseWarning(result, stopping);
    const message = unsaved ? `${label} · pausa non salvata`
      : stopping && result?.pause_persisted === null ? "Stop accettato · nessuna pausa impostata"
      : result?.readback_confirmed ? `${label} · valore confermato` : `${label} · comando accettato`;
    setText("lastCommand", message);
    toast(message, unsaved);
    if (!stopping) refreshAll().catch(() => {});
    return result;
  } catch (error) {
    if (version !== state.commandVersion) return;
    $("lastCommand").textContent = error.ambiguous ? `${label}: esito non confermato` : `${label}: richiesta rifiutata`;
    toast(`${label}: ${error.message}`, true);
  } finally {
    if (stopping) {
      state.stopping = false;
      refreshAll().catch(() => {});
    } else state.busy = false;
    applyButtonState();
    if (activeButton) { activeButton.textContent = buttonLabel; activeButton.removeAttribute("aria-busy"); }
  }
}

function operationalLabel(source) {
  if (source === "kitcom_usb") return "KitCom USB";
  if (source === "rs485_modbus") return "RS485";
  return source || "offline";
}

function kitcomStateLabel(raw) {
  const value = String(raw || "").trim();
  const labels = {
    A: "Pronta",
    B: "EV collegata · in attesa",
    C: "Avvio autorizzato · in attesa",
    D: "Erogazione indicata",
    E: "Erogazione indicata",
    F: "Presa domestica · in attesa",
    G: "Erogazione indicata",
    H: "Erogazione indicata",
    I: "Ricarica completata",
    J: "EV collegata (attesa)",
    M: "Gestita da Modbus",
    S: "Stop/standby",
    X: "Riavvio in corso",
    R: "Verificare la wallbox",
    Z: "Stato di errore",
  };
  return labels[value] ? `${labels[value]} (${value})` : value || "--";
}

// State C acknowledges authorization, not energy delivery. Read the current
// snapshot, never the previous command response (which can still contain C).
// The gateway owns the expiry threshold. Never infer freshness from the HTTP
// request succeeding or use a command echo as the latest USB measurement.
function kitcomFreshness(control) {
  const age = numberOrNull(control?.kitcom_age_s);
  const known = control?.ok !== false && age != null && age >= 0;
  const raw = control?.wallbox?.raw?.kitcom || control?.kitcom;
  const currentFresh = known && age <= 15 && control.kitcom_stale === false
    && control.wallbox_operational_source !== "rs485_modbus";
  const fresh = currentFresh && raw?.ok !== false && raw?.read_ok !== false;
  const stale = known && (control.kitcom_stale === true || age > 15);
  return { fresh, currentFresh, stale, age: known ? age : null };
}

function updateKitcomFreshness(data) {
  const { fresh, stale, age } = kitcomFreshness(data);
  state.kitcomFresh = fresh;
  const label = fresh ? "Valida" : stale ? "Scaduta" : "Non disponibile";
  setText("kitcomAge", age == null ? label : label + " · " + fmt(age, 1) + " s");
  $("kitcomAge")?.classList.toggle("unavailable", !fresh);
}

// The gateway discards the idle sample between setting CC and confirming
// CAUOK. Keep measurements and controls unavailable until a real poll returns.
function wallboxAuthorizationPending(control) {
  return control?.ok === true && control.wallbox_operational === false
    && control.target_reason === "actuation_in_progress" && control.safety_state === "cooldown";
}

function wallboxChargePresentation(control) {
  const wallbox = control && control.wallbox || {};
  const rawKitcom = wallbox.raw && wallbox.raw.kitcom || control && control.kitcom || {};
  const { fresh, currentFresh, stale } = kitcomFreshness(control);
  const rs485 = control?.wallbox_operational_source === "rs485_modbus";
  const useKitcomState = fresh && !rs485;
  const statusMatch = String(wallbox.status || "").match(/^KitComState:([A-Z])$/i);
  const code = useKitcomState
    ? String(rawKitcom.values && rawKitcom.values.state || (statusMatch && statusMatch[1]) || "").trim().toUpperCase() : "";
  const rs485Age = numberOrNull(control?.rs485_age_s);
  const recent = rs485 ? rs485Age != null && rs485Age >= 0 && rs485Age <= 15 : currentFresh;
  const operational = Boolean(recent && control.ok !== false && control.wallbox_operational === true && wallbox.connected !== false);
  const instant = operational ? numberOrNull(wallbox.instant_current_a) : null;
  const powerW = operational ? numberOrNull(wallbox.ev_power_w) : null;
  const hasMeasurement = instant != null || powerW != null;
  // The gateway watts can be estimated from current; a present zero-current
  // reading takes precedence over an inconsistent power value.
  const measuredDraw = operational && (instant != null ? instant > 0.5 : powerW != null && powerW > 150);
  const activeState = ["D", "E", "G", "H"].includes(code);
  const charging = measuredDraw;
  const connectedState = ["B", "C", "D", "E", "F", "G", "H", "I", "J"].includes(code);
  const plugged = !operational ? null : connectedState ? true : ["A", "S"].includes(code) ? false
    : typeof wallbox.ev_connected === "boolean" ? wallbox.ev_connected : null;
  const unknownDraw = operational && !hasMeasurement;
  const authorizing = wallboxAuthorizationPending(control);
  const sessionLabel = authorizing ? "Avvio in corso"
    : !operational ? (stale && !rs485 ? "Lettura KitCom scaduta" : "Stato non disponibile") : measuredDraw
    ? `In carica${code ? ` · stato ${code}` : ""}`
    : unknownDraw && plugged === false ? "Auto non collegata · misura assente"
    : unknownDraw ? `Assorbimento non verificato${code ? ` (${code})` : ""}` : code ? kitcomStateLabel(code)
      : plugged === true ? "Auto collegata · in attesa" : plugged === false ? "Auto non collegata" : "Stato non confermato";
  return { code, operational, authorizing, charging, plugged, sessionLabel, activeState, hasMeasurement, unknownDraw, instant, powerW };
}

function kitcomValuesFromControl(data) {
  if (!kitcomFreshness(data).fresh) return {};
  const raw = data.wallbox?.raw?.kitcom || data.kitcom;
  return raw?.values || {};
}

function requestedLimitFromControl(data) {
  const decisionTarget = numberOrNull(data && data.target_amps);
  if (decisionTarget != null) return decisionTarget;
  const age = numberOrNull(data?.last_command_age_s);
  if (data?.last_command?.ok !== true || age == null || age < 0 || age > 15) return null;
  const commandTarget = numberOrNull(data.last_command.target_amps);
  if (commandTarget != null) return commandTarget;
  const planned = data && data.last_command && data.last_command.response && data.last_command.response.planned_command;
  const match = typeof planned === "string" ? planned.match(/:(\d+)/) : null;
  return match ? numberOrNull(match[1]) : null;
}

function effectiveLimitFromControl(data, kitcomValues) {
  const wallbox = data && data.wallbox ? data.wallbox : {};
  const candidates = [
    numberOrNull(kitcomValues.cc),
    numberOrNull(kitcomValues.ccs),
    numberOrNull(kitcomValues.ccel),
    numberOrNull(wallbox.setpoint_a),
  ].filter((value) => value != null);
  if (!candidates.length) return null;
  return Math.min(...candidates);
}

function limitDetail(data, kitcomValues, requested, effective) {
  const parts = [];
  const cc = numberOrNull(kitcomValues.cc);
  const ccs = numberOrNull(kitcomValues.ccs);
  const ccel = numberOrNull(kitcomValues.ccel);
  if (cc != null) parts.push(`CC ${fmt(cc, 0)}A`);
  if (ccs != null) parts.push(`CCS ${fmt(ccs, 0)}A`);
  if (ccel != null) parts.push(`CCEl ${fmt(ccel, 0)}A`);
  if (requested != null && effective != null && effective < requested) {
    if (ccel != null && ccel <= effective) return `clamp CCEl (${parts.join(" / ")})`;
    if (ccs != null && ccs <= effective) return `clamp CCS (${parts.join(" / ")})`;
    return `clamp operativo (${parts.join(" / ")})`;
  }
  return parts.join(" / ") || "--";
}

// Traduzione dei reason code dello smart controller in frasi leggibili.
// Gruppi lamp: good = sta caricando/avvia, warn = attesa/riduzione, bad = sicurezza, idle = fermo.
const REASON_IT = {
  actuation_in_progress: ["Comando in corso sulla wallbox", "warn"],
  wallbox_offline: ["Collegamento wallbox non disponibile", "warn"],
  delta_below_threshold: ["Corrente già allineata (variazione minima)", "good"],
  ev_low_soc_hold_min: ["Batteria auto scarica: tengo il minimo garantito", "good"],
  ev_low_soc_hold_min_import: ["Batteria auto scarica: minimo garantito anche con prelievo", "good"],
  ev_low_soc_min_start: ["Batteria auto scarica: parto al minimo (urgente)", "good"],
  ev_low_soc_reduce_to_min: ["Batteria auto scarica: riduco al minimo garantito", "warn"],
  ev_low_soc_reduce_to_min_import: ["Batteria auto scarica: riduco al minimo, prelievo alto", "warn"],
  ev_low_soc_waiting_guardrail: ["Batteria auto scarica: in attesa dei guardrail", "warn"],
  ev_home_battery_start: ["Accumulo disponibile: avvio la carica entro i guard", "good"],
  ev_home_battery_waiting_guardrail: ["Accumulo disponibile: attendo margine elettrico", "warn"],
  ev_renewable_step: ["FV / accumulo: aumento entro il margine misurato", "good"],
  ev_renewable_grid_import_reduce: ["Prelievo da rete: riduco la carica da FV / accumulo", "warn"],
  ev_renewable_grid_import_stop: ["Prelievo da rete: sospendo la carica da FV / accumulo", "warn"],
  ev_renewable_source_unavailable: ["Attendo surplus SDM o accumulo disponibile", "warn"],
  ev_renewable_probe_backoff: ["Attendo prima di riprovare un aumento da accumulo", "warn"],
  ev_renewable_grid_hold: ["FV / accumulo: mantengo la corrente senza aumentare il prelievo", "good"],
  ev_not_connected: ["Auto non collegata", "idle"],
  export_stable_start: ["Surplus solare stabile: avvio la carica", "good"],
  export_waiting_stability: ["Surplus presente: attendo che sia stabile", "warn"],
  grid_balance_adjust: ["Regolo la corrente entro i limiti disponibili", "good"],
  grid_charge_min_start: ["Avvio la ricarica al minimo", "good"],
  grid_charge_waiting_guardrail: ["Attendo margine elettrico per avviare", "warn"],
  export_waiting_guardrail: ["Surplus disponibile: attendo margine elettrico", "warn"],
  grid_total_unavailable: ["Misura della rete non disponibile", "warn"],
  ha_primary_waiting_for_targets: ["In attesa del target da Home Assistant", "warn"],
  hard_limit_reduce: ["Limite di sicurezza: riduco la corrente", "bad"],
  hard_limit_stop: ["Limite di sicurezza: fermo la carica", "bad"],
  idle_park_min_current: ["In pausa: corrente parcheggiata al minimo", "idle"],
  import_stop_waiting_stability: ["Prelievo da rete alto: valuto lo stop", "warn"],
  manual_override_active: ["Controllo manuale attivo", "idle"],
  mode_off: ["Automatico spento", "idle"],
  not_enough_export: ["In attesa di più sole", "warn"],
  plug_auto_min_start: ["Auto appena collegata: parto al minimo", "good"],
  pv_battery_ready_grid_import: ["Accumulo pronto, ma c'è prelievo da rete", "warn"],
  pv_battery_ready_waiting_pv: ["Accumulo pronto: attendo più fotovoltaico", "warn"],
  pv_battery_soc_start: ["Accumulo di casa carico: avvio la carica EV", "good"],
  pv_battery_waiting_soc: ["Attendo che l'accumulo di casa si carichi", "warn"],
  restart_cooldown: ["Pausa tecnica dopo una ripartenza", "warn"],
  monitor_only: ["Solo monitoraggio", "idle"],
  safe_mode_idle: ["Ricarica in pausa", "idle"],
  safe_mode_stop: ["Pausa ricarica: arresto richiesto", "idle"],
  sensor_stale_no_increase: ["Sensori non aggiornati: non aumento", "warn"],
  sensor_stale_stop: ["Misure elettriche non valide: arresto di sicurezza", "bad"],
  sensor_stale_idle: ["In attesa di misure elettriche valide", "warn"],
  safety_restart_cooldown: ["Attesa di sicurezza prima della ripartenza", "warn"],
  safety_restart_waiting_stability: ["Attendo misure stabili prima della ripartenza", "warn"],
  target_below_min_hold_min: ["Poco sole: tengo il minimo", "warn"],
  target_below_min_reduce: ["Poco sole: riduco verso il minimo", "warn"],
  target_below_min_stop: ["Poco sole: fermo la carica", "warn"],
  target_below_min_waiting_stability: ["Poco sole: valuto lo stop", "warn"],
};

function reasonToItalian(reason) {
  const entry = REASON_IT[String(reason || "").trim()];
  if (entry) return entry;
  return [reason || "--", "idle"];
}

function updateOperationalSummary(data) {
  if (!data || data.ok === false) {
    setText("opsBackend", "--");
    setText("opsBackendDetail", data && data.error ? data.error : "--");
    setText("opsWallboxState", "--");
    setText("opsWallboxMode", "--");
    setText("opsCurrent", "-- A");
    setText("opsPower", "-- kW");
    setText("opsRequestedLimit", "-- A");
    setText("opsRequestedDetail", "--");
    setText("opsEffectiveLimit", "-- A");
    setText("opsLimitDetail", "--");
    setText("opsReason", "--");
    setText("opsReasonDetail", "--");
    const lampOff = $("decisionLamp");
    if (lampOff) lampOff.className = "hb-lamp idle";
    return;
  }
  const wallbox = data.wallbox || {};
  const kitcomValues = kitcomValuesFromControl(data);
  const actuation = data.actuation_backend || (data.control_config && data.control_config.actuation_backend) || "--";
  const source = data.wallbox_operational_source || "none";
  const { operational, sessionLabel: stateLabel, instant: current, powerW } = wallboxChargePresentation(data);
  const mode = wallbox.mode || (data.wallbox_operational_source === "rs485_modbus" ? "Modbus" : "--");
  const powerKw = powerW === null ? null : powerW / 1000;
  const freshLimit = operational && kitcomFreshness(data).fresh;
  const requested = freshLimit ? requestedLimitFromControl(data) : null;
  const effective = freshLimit ? effectiveLimitFromControl(data, kitcomValues) : null;
  const reason = data.target_reason || (data.decision && data.decision.reason) || "--";
  const decision = data.decision || {};
  const details = decision.details || {};
  const action = decision.action || "noop";

  setText("opsBackend", actuation === source ? operationalLabel(source) : `${operationalLabel(actuation)} / ${operationalLabel(source)}`);
  setText("opsBackendDetail", `Provider ${data.sensor_source || "--"}`);
  setText("opsWallboxState", stateLabel);
  setText("opsWallboxMode", operational ? mode : "--");
  setText("opsCurrent", ampText(current, 1));
  setText("opsPower", powerKw == null ? "-- kW" : `${fmt(powerKw, 2)} kW`);
  setText("opsRequestedLimit", ampText(requested, 0));
  setText("opsRequestedDetail", data.owner ? `${data.owner} / ${data.effective_mode || data.mode || "--"}` : "--");
  setText("opsEffectiveLimit", ampText(effective, 0));
  setText("opsLimitDetail", freshLimit ? limitDetail(data, kitcomValues, requested, effective) : "--");
  const [reasonIt, lampClass] = reasonToItalian(reason);
  setText("opsReason", reasonIt);
  const grid = details.grid_total_w ?? data.sensors?.grid_total_w;
  setText("opsReasonDetail", reason === "monitor_only"
    ? `Saldo rete ${fmt(grid, 0, "--")} W · regolazione disattivata`
    : `${reason} · azione ${action} · rete ${fmt(grid, 0, "--")} W`);
  const lamp = $("decisionLamp");
  if (lamp) lamp.className = `hb-lamp ${lampClass}`;
}

function applyAccess(access) {
  const configured = access?.kitcom_configured === true;
  const min = access?.min_amps;
  const max = access?.max_amps;
  const valid = Number.isInteger(min) && Number.isInteger(max) && min >= 8 && min <= max && max <= 32;
  state.controlEnabled = configured && access?.control_enabled === true && valid;
  if (!state.controlEnabled) syncManualSession(null);
  if (valid && (state.minAmps !== min || state.maxAmps !== max)) {
    state.minAmps = min;
    state.maxAmps = max;
    const slider = $("currentSlider");
    slider.min = String(min);
    slider.max = String(max);
    slider.value = String(clampAmps(Number(slider.value)));
    setText("sliderValue", slider.value);
  }
  const range = min === max ? min : min + "–" + max;
  const limits = valid ? " Corrente configurata " + range + " A." : "";
  setText("accessLabel", state.controlEnabled ? "Comandi abilitati" : "Sola lettura");
  const hint = !access ? "Permessi non verificati."
    : !configured ? "KitCom da configurare."
    : !valid ? "Limiti di corrente non validi."
    : state.controlEnabled ? "Controllo locale tramite KitCom." : "Comandi disattivati sul gateway.";
  setText("accessHint", hint + limits + (state.controlEnabled ? "" : " In monitoraggio Stop richiede solo l’arresto."));
  $("accessCard").classList.toggle("enabled", state.controlEnabled);
  const guard = $("autopilotGuard");
  if (guard && !state.controlEnabled) guard.hidden = true;
  const wasEnabled = state.profileEnabled;
  state.profileEnabled = access?.profile_enabled === true;
  $("tripProfile").hidden = !state.profileEnabled;
  if (state.profileEnabled && !wasEnabled) refreshTripProfile();
  state.historyEnabled = access?.history_enabled === true;
  if (!state.historyEnabled) state.solarHistory = null;
  applyButtonState();
}

async function refreshAccess() {
  const access = await getJson("/api/access", 5000).catch(() => null);
  applyAccess(access);
}

function applyButtonState() {
  const locked = !state.controlEnabled || state.busy || state.stopping;
  const offline = !state.wallboxOperational || !state.kitcomFresh;
  document.querySelectorAll("button").forEach((button) => {
    if (button.id === "stopBtn") button.disabled = state.stopping;
    else if (button.id === "refreshBtn") button.disabled = false;
    else if (button.id === "applyEvGridBoostBtn") button.disabled = locked || !state.evGridBoostAvailable;
    else if (button.id === "applyPvBatteryStartBtn") button.disabled = locked || !state.pvThresholdAvailable;
    else if (button.id === "applyEvLowSocStartBtn") button.disabled = locked || !state.evThresholdAvailable;
    else if (button.id === "startBtn" || button.id === "applyCurrentBtn") button.disabled = locked || offline || !state.manualSession;
    else button.disabled = locked;
  });
  for (const id of Object.keys(EDIT_FIELDS)) {
    const slider = $(id);
    if (slider) slider.disabled = !state.controlEnabled
      || (id === "evGridBoostSlider" && !state.evGridBoostAvailable)
      || (id === "pvBatteryStartSlider" && !state.pvThresholdAvailable)
      || (id === "evLowSocStartSlider" && !state.evThresholdAvailable);
  }
  const guard = $("wallboxCommandGuard");
  if (guard) {
    guard.hidden = !offline;
    guard.textContent = "In attesa di dati KitCom aggiornati. Se invii Stop, verifica l’arresto sulla wallbox.";
  }
}

function clearWallboxReadings(authorizing = false) {
  syncManualSession(null);
  state.wallboxOperational = false;
  state.wallboxSetpoint = null;
  if (document.body) {
    document.body.classList.remove("is-charging", "is-online");
    document.body.classList.toggle("is-offline", !authorizing);
  }
  $("connectionPill").classList.remove("online");
  setText("connectionText", authorizing ? "in attesa" : "offline");
  setText("heroSubtitle", authorizing ? "Attendo conferma dalla wallbox" : "Wallbox non raggiungibile");
  for (const id of ["heroBackend", "heroWallbox", "heroMode", "heroCurrent", "heroPower",
      "heroSetpoint", "instantCurrent", "ternaLive", "estimatedPower", "settingCurrent", "modeValue", "opsCurrent", "opsPower"]) {
    setText(id, "--");
  }
  if (document.body) drawGauge(null, null);
  applyButtonState();
}

function updateOperationalWallbox(data) {
  updateKitcomFreshness(data);
  if (!data || data.ok === false) {
    clearWallboxReadings();
    setText("heroSession", "Stato non disponibile");
    setText("chargeStatus", "Stato non disponibile");
    return;
  }
  const wallbox = data.wallbox || {};
  const rawKitcom = state.kitcomFresh ? wallbox.raw?.kitcom || {} : {};
  const charge = wallboxChargePresentation(data);
  const operational = charge.operational;
  const source = data.wallbox_operational_source || wallbox.mode || "none";
  state.wallboxOperational = operational;
  state.operationalSource = source;
  state.backend = data.actuation_backend || state.backend;
  state.wallboxSetpoint = operational && state.kitcomFresh ? numberOrNull(wallbox.setpoint_a) : null;

  if (!operational) {
    clearWallboxReadings(charge.authorizing);
    setText("heroSession", charge.sessionLabel);
    setText("chargeStatus", charge.sessionLabel);
    return;
  }

  const linkLabel = operationalLabel(source);
  $("connectionPill").classList.add("online");
  $("connectionText").textContent = linkLabel;
  document.body.classList.add("is-online");
  document.body.classList.remove("is-offline");
  setText("heroBackend", linkLabel);
  setText("heroSubtitle", "Wallbox connessa");

  const sessionLabel = charge.sessionLabel;
  const { instant, powerW } = charge;
  const setpoint = state.wallboxSetpoint;
  const estimatedKw = powerW === null ? null : powerW / 1000;
  const mode = rawKitcom.decoded && rawKitcom.decoded.fm && rawKitcom.decoded.fm.label
    ? rawKitcom.decoded.fm.label
    : wallbox.mode || "--";

  setText("heroSession", sessionLabel);
  setText("heroWallbox", wallbox.general_status || "Operativa");
  setText("heroMode", mode);
  setText("heroSetpoint", Number.isFinite(setpoint) ? `${fmt(setpoint, 0)} A` : "-- A");
  setText("heroCurrent", Number.isFinite(instant) ? `${fmt(instant, 1)} A` : "-- A");
  setText("heroPower", `${fmt(estimatedKw, 2)} kW`);
  setText("chargeStatus", `${sessionLabel} / ${wallbox.general_status || "Operativa"}`);
  setText("modeValue", mode);
  setText("instantCurrent", Number.isFinite(instant) ? fmt(instant, 1) : "--");
  setText("ternaLive", Number.isFinite(instant) ? `${fmt(instant, 1)} A` : "-- A");
  setText("settingCurrent", Number.isFinite(setpoint) ? `${fmt(setpoint, 0)} A` : "-- A");
  setText("estimatedPower", `${fmt(estimatedKw, 2)} kW`);
  if (Number.isFinite(setpoint) && editableCanSync("currentSlider", setpoint)) {
    $("currentSlider").value = String(clampAmps(setpoint));
    $("sliderValue").textContent = $("currentSlider").value;
  }
  document.body.classList.toggle("is-charging", charge.charging);
  drawGauge(instant, setpoint);
  applyButtonState();
}

function setSocBar(valueId, fillId, pct, warnBelow) {
  const value = $(valueId);
  const fill = $(fillId);
  if (!value || !fill) return;
  const number = numberOrNull(pct);
  if (number == null) {
    value.textContent = "-- %";
    fill.style.width = "0%";
    fill.classList.remove("warn");
    return;
  }
  value.textContent = `${fmt(number, 0)} %`;
  fill.style.width = `${Math.max(0, Math.min(100, number))}%`;
  fill.classList.toggle("warn", number < warnBelow);
}

// Indica chi comanda il setpoint e avvisa che l'autopilot sovrascrive i comandi manuali.
function updateAutopilotIndicators(control) {
  const guard = $("autopilotGuard");
  const owner = $("setpointOwner");
  if (!control || control.ok === false) {
    if (guard) guard.hidden = true;
    if (owner) owner.textContent = "--";
    return;
  }
  const mode = control.effective_mode || control.mode || "off";
  const autoActive = mode === "raspi_auto" || mode === "ha_primary" || mode === "safe";
  const overrideS = numberOrNull(control.manual_override_remaining_s) || 0;
  if (owner) {
    if (mode === "manual") owner.textContent = (control.control_config || {}).auto_restore_mode_on_unplug === false
      ? "manuale fino al ritorno in automatico" : "manuale fino allo scollegamento";
    else if (overrideS > 0) owner.textContent = `manuale (override ${fmt(overrideS / 60, 0)} min)`;
    else if (mode === "safe") owner.textContent = "ricarica in pausa";
    else if (autoActive) owner.textContent = `deciso dall'autopilot (${mode})`;
    else owner.textContent = "manuale";
  }
  if (guard) {
    guard.hidden = !state.controlEnabled || !!state.manualSession;
    setText("autopilotGuardMode", mode);
  }
}

// Local wallbox feedback describes charging. Kia is optional SOC metadata;
// an unknown remote plug must never become a physical unplug indication.
function heroBannerPresentation(control) {
  const result = (cls, headText, detailText) => ({ cls, headText, detailText });
  if (!control || control.ok === false) {
    return result("warn", "Gateway non raggiungibile",
      control && control.error ? control.error : "Nessuna risposta dal Raspberry");
  }
  const wallbox = control.wallbox || {};
  const { code, operational, authorizing, plugged, charging, activeState, unknownDraw, instant, powerW } = wallboxChargePresentation(control);
  const reason = control.target_reason || (control.decision && control.decision.reason) || "";
  const safety = control.safety_state || "ok";
  const mode = control.effective_mode || control.mode;
  const recovery = control.safety_recovery || {};
  const seconds = numberOrNull(recovery.cooldown_remaining_s) ?? numberOrNull(control.cooldown_remaining_s);
  const remaining = seconds != null && seconds > 0 ? ` Attesa residua: ${Math.ceil(seconds)} s.` : "";

  const station = wallbox.raw || {};
  // A recent fault response may be valid even when it lacks a live CC.
  const faultAge = kitcomFreshness(control).age;
  const kitState = faultAge != null && faultAge <= 15
    ? String(station.kitcom?.values?.state || "").trim().toUpperCase() : "";
  const wordAge = numberOrNull(control?.rs485_age_s);
  const word = station.rs485?.ok === true && wordAge != null && wordAge >= 0 && wordAge <= 15
    ? numberOrNull(station.rs485_values?.error_word) : null;
  if (["R", "Z"].includes(kitState) || (word != null && word > 0)) {
    const report = [kitState ? "KitCom " + kitState : "",
      word > 0 ? "RS485 0x" + word.toString(16).toUpperCase().padStart(4, "0") : ""].filter(Boolean).join(" · ");
    return result("bad", "Segnalazione wallbox · " + report,
      "Controlla lo stato alla stazione prima di riprovare. Il solo dato di comunicazione non conferma che il guasto sia rientrato.");
  }
  if (safety === "monitor_only") {
    const title = !operational ? "Collegamento wallbox da verificare"
      : charging ? "In carica · monitoraggio"
      : unknownDraw ? "Assorbimento non verificato"
      : plugged === true ? "Auto collegata · in attesa"
      : plugged === false ? "Auto non collegata" : "Stato auto non confermato";
    return result("idle", title,
      "Controllo automatico e protezioni software disattivati. Stop richiede solo l’arresto. In monitoraggio non viene salvata alcuna pausa.");
  }
  // Genuine electrical protection always outranks a cached charging indication.
  if (safety === "hard_limit" || /^hard_limit_/.test(reason)) {
    return result("bad", "Protezione elettrica attiva",
      "Limite di rete o L1 raggiunto: il controller riduce o arresta la carica.");
  }
  if (["sensor_stale", "sensor_incomplete"].includes(safety) || /^sensor_stale_/.test(reason)) {
    return result("bad", "Misure elettriche non valide",
      "Dati elettrici mancanti, scaduti o non validi: il controller mantiene l’arresto di sicurezza fino al ripristino.");
  }
  if (mode === "safe" || safety === "safe") {
    if (!operational || unknownDraw) return result("warn", "Pausa richiesta · arresto da verificare",
      "Manca la misura locale. Controlla la corrente sulla wallbox.");
    return result("idle", charging ? "Pausa richiesta · arresto in corso" : "Ricarica in pausa",
      "La ripartenza automatica è sospesa. Premi Raspi Auto per riprendere; le protezioni restano attive.");
  }
  if (authorizing) {
    return result("warn", "Avvio in corso", "Attendo la conferma locale dello stato di ricarica.");
  }
  if (!operational && kitcomFreshness(control).stale) {
    return result("warn", "Lettura KitCom scaduta",
      "Corrente, potenza e stato del cavo da verificare. Attendo una nuova lettura dalla wallbox.");
  }
  if (control.restart_lockout === true || safety === "recovery" || /^safety_restart_/.test(reason)) {
    return result("warn", "Ripartenza protetta in attesa",
      `Il controller attende il tempo di sicurezza e misure fresche con margine prima di ripartire.${remaining}`);
  }
  if (!operational || safety === "offline") {
    return result("warn", "Stato wallbox non disponibile",
      "Il collegamento locale non conferma se l’auto sia collegata o in carica. Verifica KitCom USB / RS485.");
  }
  if (!["ok", "unknown", "cooldown", "guardrail"].includes(safety)) {
    return result("warn", "Stato di sicurezza da verificare", `Il controller segnala: ${safety}.`);
  }
  if (unknownDraw && plugged === false) return result("warn", "Auto non collegata · misura assente",
    "Lo stato del cavo è disponibile. Corrente e potenza non sono state misurate.");
  if (unknownDraw) return result("warn", activeState
    ? "Erogazione indicata · misura da verificare" : "Assorbimento non verificato",
    "Mancano le misure locali di corrente e potenza. Verifica lo stato sulla wallbox.");
  if (safety === "guardrail" || /waiting_guardrail$/.test(reason)) {
    return result("warn", "In attesa di margine elettrico",
      "Il controller attende che i limiti di rete e L1 consentano la ricarica.");
  }
  if (charging) {
    const amps = instant != null ? ` a ${fmt(instant, 1)} A` : "";
    const power = powerW != null ? ` · ${fmt(powerW / 1000, 1)} kW` : "";
    const suffix = mode === "off" ? " · automatico spento" : "";
    let detailText = "Ricarica in corso, con le protezioni elettriche attive.";
    if (mode === "off") detailText = "La carica prosegue con la corrente impostata; la regolazione automatica è disattivata.";
    else if (reason === "actuation_in_progress") detailText = "Regolazione della corrente in corso. La carica prosegue con le protezioni attive.";
    else if (safety === "cooldown" || reason === "restart_cooldown") detailText = `Ricarica in corso; attesa tecnica prima del prossimo aumento.${remaining}`;
    else if (mode === "manual") detailText = "Corrente gestita in manuale; le protezioni elettriche restano attive.";
    return result("good", `In carica${amps}${power}${suffix}`, detailText);
  }
  if (mode === "off") {
    return result("idle", "Controllo automatico spento",
      "Avvio e regolazione automatici disattivati. Seleziona Raspi Auto per riattivarli.");
  }
  if (plugged === false) {
    return result("idle", "Auto non collegata", (control.control_config || {}).grid_charge_enabled === true
      ? "Collega l’auto: ricarica con FV e rete entro i limiti disponibili."
      : "Collega l’auto: il controller avvierà la ricarica secondo le impostazioni e la potenza disponibile.");
  }
  if (reason === "actuation_in_progress") {
    return result("warn", "Comando wallbox in corso", "Attendo la conferma locale dello stato di ricarica.");
  }
  if (safety === "cooldown" || reason === "restart_cooldown") {
    return result("warn", "Attesa tecnica prima della ripartenza",
      `Il controller attende prima di avviare nuovamente la carica.${remaining}`);
  }
  if (activeState) {
    return result("warn", "Erogazione indicata · corrente non rilevata",
      "Lo stato KitCom indica erogazione, ma le misure locali non confermano assorbimento. Attendo una nuova lettura.");
  }
  if (code === "C") {
    return result("warn", "Auto collegata · in attesa",
      "Avvio autorizzato dalla wallbox; attendo l’erogazione di corrente.");
  }
  if (code === "I") {
    return result("idle", "Ricarica completata", "La wallbox segnala la sessione conclusa; l’auto è ancora collegata.");
  }
  if (plugged === null) {
    return result("warn", "Collegamento auto non confermato",
      "La wallbox non ha ancora confermato la presenza dell’auto. Attendo una nuova lettura locale.");
  }
  const gridEnabled = (control.control_config || {}).grid_charge_enabled === true;
  const waitingText = reason ? reasonToItalian(reason)[0] : "Attendo il consenso del controller.";
  return result("warn", "Auto collegata · in attesa", gridEnabled
    ? `Ricarica con FV e rete entro i limiti disponibili. ${waitingText}`
    : waitingText);
}

// Banner "cosa succede ora": pure presentation above, DOM updates below.
function updateHeroBanner(control) {
  const lamp = $("hbLamp"), head = $("hbHead"), detail = $("hbDetail");
  if (!lamp || !head || !detail) return;
  const view = heroBannerPresentation(control);
  lamp.className = `hb-lamp ${view.cls}`;
  head.textContent = view.headText;
  detail.textContent = view.detailText;
  const sensors = control && control.ok !== false ? control.sensors || {} : {};
  setSocBar("hbEvSoc", "hbEvFill", sensors.ev_soc_pct, 40);
  setSocBar("hbHomeSoc", "hbHomeFill", sensors.pv_battery_soc_pct, 25);
}

function updateSmartControl(data) {
  showPauseWarning(data);
  syncManualSession(data);
  if (!data || data.ok === false) {
    state.pvThresholdAvailable = false;
    state.evThresholdAvailable = false;
    updateOperationalWallbox(data);
    updateOperationalSummary(data);
    updateKitcomCurrent(data);
    updateKitcomModeSnapshot(data);
    syncGridBoostControl({});
    setText("chargePolicy", "Impostazioni non disponibili: attendo la risposta del Raspberry.");
    setText("smartMode", "--");
    setText("smartOwner", "--");
    setText("smartTarget", "-- A");
    setText("smartProvider", "none");
    setText("smartProviderStatus", "--");
    setText("smartFallback", "--");
    setText("smartHeartbeat", "-- s");
    setText("smartDryRun", "--");
    setText("smartBackend", "--");
    setText("smartKitcomCommand", "--");
    setText("smartEsphome", "--");
    setText("smartGrid", "-- W");
    setText("smartL1", "--");
    setText("smartExport", "-- W");
    setText("smartPvBattery", "-- %");
    setText("smartPvPower", "-- W");
    setText("smartPvBatteryStart", "-- %");
    setText("smartPvBatteryGate", "--");
    setText("smartCooldown", "-- s");
    setText("smartReason", data && data.error ? data.error : "--");
    setText("smartSafety", "offline");
    return;
  }
  const sensors = data.sensors || {};
  const target = data.target_amps == null ? "--" : `${data.target_amps} A`;
  const heartbeat = data.ha_heartbeat_age_s == null ? "--" : fmt(data.ha_heartbeat_age_s, 0);
  const grid = sensors.grid_total_w == null ? "--" : fmt(sensors.grid_total_w, 0);
  const l1Current = sensors.l1_current_a == null ? "--" : `${fmt(sensors.l1_current_a, 1)} A`;
  const l1Power = sensors.l1_power_w == null ? "--" : `${fmt(sensors.l1_power_w, 0)} W`;
  const exportW = sensors.export_total_w == null ? "--" : fmt(sensors.export_total_w, 0);
  const pvBattery = sensors.pv_battery_soc_pct == null ? "--" : fmt(sensors.pv_battery_soc_pct, 0);
  const pvPower = sensors.pv_power_w == null ? "--" : fmt(sensors.pv_power_w, 0);
  const config = data.control_config || {};
  syncGridBoostControl(config);
  setText("chargePolicy", chargePolicyText(config));
  state.backend = data.actuation_backend || config.actuation_backend || state.backend;
  state.kitcomCurrentCommand = data.kitcom_current_command || config.kitcom_current_command || state.kitcomCurrentCommand;
  state.wallboxOperational = Boolean(data.wallbox_operational);
  state.operationalSource = data.wallbox_operational_source || state.operationalSource;
  const kitcomValues = kitcomValuesFromControl(data);
  const pvBatteryStart = numberOrNull(config.pv_battery_start_soc_pct);
  const evLowSocStart = numberOrNull(config.ev_low_soc_force_start_pct);
  state.pvThresholdAvailable = pvBatteryStart != null && pvBatteryStart >= 22 && pvBatteryStart <= 100;
  state.evThresholdAvailable = evLowSocStart != null && evLowSocStart >= 0 && evLowSocStart <= 100;
  const details = data.decision && data.decision.details ? data.decision.details : {};
  const pvGate = details.pv_battery_ready && details.pv_power_ready && details.grid_start_ok
    ? "pronto"
    : details.pv_battery_ready
      ? "attesa FV o rete"
      : "attesa SOC";
  const cooldown = data.cooldown_remaining_s == null ? "--" : fmt(data.cooldown_remaining_s, 0);
  setText("smartMode", data.effective_mode || data.mode || "--");
  setText("smartOwner", data.owner || "--");
  setText("smartTarget", target);
  setText("smartProvider", data.sensor_source || "--");
  setText("smartProviderStatus", data.sensor_provider_status || "--");
  setText("smartFallback", data.local_fallback_available ? "disponibile" : "non attivo");
  setText("smartHeartbeat", `${heartbeat} s`);
  setText("smartDryRun", data.autopilot_dry_run ? "on" : "off");
  setText("smartBackend", data.actuation_backend || config.actuation_backend || "--");
  setText("smartKitcomCommand", data.kitcom_current_command || config.kitcom_current_command || "--");
  updateKitcomCurrent({ ok: Object.keys(kitcomValues).length > 0, values: kitcomValues },
    wallboxAuthorizationPending(data));
  setText("smartEsphome", data.esphome_host ? `${data.esphome_host}:${data.esphome_port || 6053}` : "--");
  setText("smartGrid", `${grid} W`);
  setText("smartL1", `${l1Current} / ${l1Power}`);
  setText("smartExport", `${exportW} W`);
  setText("smartPvBattery", `${pvBattery} %`);
  setText("smartPvPower", `${pvPower} W`);
  setText("smartPvBatteryStart", `${fmt(pvBatteryStart, 0)} %`);
  setText("smartEvLowSocStart", `${fmt(evLowSocStart, Number.isInteger(evLowSocStart) ? 0 : 1)} %`);
  setText("smartPvBatteryGate", pvGate);
  setText("smartCooldown", `${cooldown} s`);
  setText("smartReason", data.target_reason || "--");
  setText("smartSafety", data.safety_state === "monitor_only" ? "Osservazione" : data.safety_state || "--");
  if (state.pvThresholdAvailable && $("pvBatteryStartSlider") && editableCanSync("pvBatteryStartSlider", pvBatteryStart)) {
    $("pvBatteryStartSlider").value = String(Math.round(pvBatteryStart));
    $("pvBatteryStartValue").textContent = String(Math.round(pvBatteryStart));
  }
  if (state.evThresholdAvailable && $("evLowSocStartSlider") && editableCanSync("evLowSocStartSlider", evLowSocStart)) {
    $("evLowSocStartSlider").value = String(evLowSocStart);
    $("evLowSocStartValue").textContent = String(evLowSocStart);
  }

  document.querySelectorAll(".smart-actions button").forEach((button) => {
    button.classList.remove("active");
  });
  const mode = data.effective_mode || data.mode;
  if (mode === "ha_primary") $("smartHaBtn").classList.add("active");
  if (mode === "raspi_auto") $("smartRaspiBtn").classList.add("active");
  if (mode === "safe") $("smartSafeBtn").classList.add("active");
  if (mode === "manual") $("smartManualBtn").classList.add("active");
  updateOperationalSummary(data);
  updateOperationalWallbox(data);
  updateKitcomModeSnapshot(state.kitcomFresh ? data.wallbox?.raw?.kitcom || data.kitcom || {} : { ok: false },
    wallboxChargePresentation(data).unknownDraw);
}

function updateKitcomCurrent(data, authorizing = false) {
  if (!data || data.ok === false) {
    setText("kitcomUsbState", authorizing ? "Avvio in corso" : data && data.last_error ? "errore" : "offline");
    setText("kitcomCc", "--");
    setText("kitcomCcs", "--");
    setText("kitcomCcel", "--");
    setText("kitcomCcca", "--");
    setText("kitcomCcsl", "--");
    return;
  }
  const values = data.values || {};
  setText("kitcomUsbState", values.state ? `State ${values.state}` : "online");
  setText("kitcomCc", values.cc == null ? "--" : `${values.cc} A`);
  setText("kitcomCcs", values.ccs == null ? "--" : `${values.ccs} A`);
  setText("kitcomCcel", values.ccel == null ? "--" : `${values.ccel} A`);
  setText("kitcomCcca", values.ccca == null ? "--" : `${values.ccca} A`);
  const levels = [values.ccsl1, values.ccsl2, values.ccsl3, values.ccsl4].filter((value) => value != null && value !== "");
  setText("kitcomCcsl", levels.length ? levels.map((value) => `${value}A`).join(" / ") : "--");
}

// Testo UI per Initialized. Fonte primaria: label/operational/provisioning
// esposti dal decoder nativo KitCom.
const KITCOM_INITIALIZED_TEXT = {
  operational: "operativo",
  provisioning: "provisioning/init",
  unknown: "sconosciuto",
};

function kitcomInitializedText(initialized) {
  const info = initialized || {};
  if (info.label) {
    return KITCOM_INITIALIZED_TEXT[info.label] || info.label;
  }
  if (info.operational === true) {
    return "operativo";
  }
  if (info.provisioning === true) {
    return "provisioning/init";
  }
  return "--";
}

function updateKitcomModeSnapshot(data, unknownDraw = false) {
  if (!data || data.ok === false) {
    setText("kitcomMode", "--");
    setText("kitcomInitialized", "--");
    setText("kitcomModbus", "--");
    setText("kitcomStateLabel", "--");
    setText("kitcomError", data && data.last_error ? data.last_error : "--");
    return;
  }
  const values = data.values || {};
  const decoded = data.decoded || {};
  const fm = decoded.fm || {};
  const initialized = decoded.initialized || {};
  const modbus = decoded.modbus || {};
  const kitcomError = decoded.error || {};
  const modbusLine = modbus.address
    ? `${modbus.address} / ${modbus.baudrate_label || values.modbus_b || "?"} ${modbus.parity_label || "?"}${modbus.stop_bit_label || ""}`
    : "--";
  setText("kitcomMode", fm.label ? `${fm.label} (${values.fm})` : values.fm == null ? "--" : `FM ${values.fm}`);
  setText("kitcomInitialized", kitcomInitializedText(initialized));
  setText("kitcomModbus", modbusLine);
  setText("kitcomStateLabel", unknownDraw ? `Stato ${values.state || "--"} · misura assente` : kitcomStateLabel(values.state));
  setText("kitcomError", ["R", "Z"].includes(values.state)
    ? "Controllare la stazione · stato " + values.state : kitcomError.label || values.error || "--");
}

function updateRs485Status(data) {
  state.rs485ReadOnly = !data || Boolean(data.read_only);
  setText("rs485Status", data && data.ok ? "Lettura valida" : "Non disponibile");
  setText("rs485Port", data && data.port || "--");
  setText("rs485Link", data && data.baudrate ? `${data.baudrate} ${data.parity || ""} · slave ${data.slave}` : "--");
  setText("rs485Freshness", data && data.ok && numberOrNull(data.freshness_s) != null ? `${fmt(data.freshness_s, 1)} s` : "--");
  const register = data?.ok && Array.isArray(data.registers) && Number.isInteger(data.start_register)
    ? data.registers[0xB001 - data.start_register] : null;
  setText("rs485Error", register > 0 ? "Registro B001 · 0x" + register.toString(16).toUpperCase().padStart(4, "0")
    : data && (data.last_error || data.error) || "--");
  applyButtonState();
}

function resizeCanvas(canvas) {
  const ratio = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  canvas.width = Math.max(1, Math.round(rect.width * ratio));
  canvas.height = Math.max(1, Math.round(rect.height * ratio));
  const ctx = canvas.getContext("2d");
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  return { ctx, width: rect.width, height: rect.height };
}

function drawGauge(current, setting) {
  const canvas = $("gaugeCanvas");
  const { ctx, width, height } = resizeCanvas(canvas);
  const cx = width / 2;
  const cy = height / 2;
  const radius = Math.min(width, height) / 2 - 18;
  const start = Math.PI * 0.78;
  const end = Math.PI * 2.22;
  const max = state.maxAmps;
  const valueAngle = start + (Math.min(current, max) / max) * (end - start);
  const settingAngle = start + (Math.min(setting, max) / max) * (end - start);

  ctx.clearRect(0, 0, width, height);
  ctx.lineCap = "round";
  ctx.lineWidth = 18;
  ctx.strokeStyle = "rgba(116, 244, 255, 0.12)";
  ctx.beginPath();
  ctx.arc(cx, cy, radius, start, end);
  ctx.stroke();

  if (current != null) {
    ctx.strokeStyle = current > 0.5 ? "#8dff72" : "#22e7ff";
    ctx.beginPath();
    ctx.arc(cx, cy, radius, start, valueAngle);
    ctx.stroke();
  }

  if (setting == null) return;
  const sx = cx + Math.cos(settingAngle) * radius;
  const sy = cy + Math.sin(settingAngle) * radius;
  ctx.fillStyle = "#ffb84c";
  ctx.beginPath();
  ctx.arc(sx, sy, 7, 0, Math.PI * 2);
  ctx.fill();
}

function pushSolarSample(data) {
  if (!data || data.ok === false || !data.values) return;
  const values = data.values || {};
  const sample = {
    ts: Number(data.ts || Date.now() / 1000),
    pv_w: numberOrNull(values.pv_w),
    total_consumption_w: numberOrNull(values.total_consumption_w),
    wallbox_power_w: numberOrNull(values.wallbox_power_w),
    ev_consumable_w: numberOrNull(values.ev_consumable_w),
    target_power_w: numberOrNull(values.target_power_w),
    grid_import_w: numberOrNull(values.grid_import_w),
    grid_export_w: numberOrNull(values.grid_export_w),
    battery_charge_w: numberOrNull(values.battery_charge_w),
    battery_discharge_w: numberOrNull(values.battery_discharge_w),
  };
  if (!Number.isFinite(sample.ts) || !SOLAR_KEYS.some(key => Number.isFinite(sample[key]))) return;
  state.solarSamples.push(sample);
  const cutoff = Date.now() / 1000 - 12 * 3600;
  state.solarSamples = state.solarSamples.filter((item) => item.ts >= cutoff).slice(-1800);
}

function updateSolarFollow(data) {
  const status = $("solarFollowStatus");
  if (!status) return;
  if (!data || data.ok === false) {
    status.textContent = data && data.error ? `FV non disponibile: ${data.error}` : "FV non disponibile";
  } else {
    status.textContent = state.historyEnabled && state.solarHistory ? "Storico e dati in tempo reale" : "Dati della sessione";
    pushSolarSample(data);
  }
  drawSolarFollow();
}

async function refreshSolarFollowHistory(force = false) {
  if (!state.historyEnabled) return;
  const now = Date.now();
  if (!force && state.solarHistoryFetchedAt && now - state.solarHistoryFetchedAt < 60000) return;
  return refreshLane("solar-history", async () => {
    state.solarHistoryFetchedAt = Date.now();
    const history = await backgroundRead(() => getOptionalJson("/api/solar-follow/history?hours=12&limit=1600", 12000));
    if (history.ok !== false) state.solarHistory = history;
    drawSolarFollow();
  });
}

const SOLAR_KEYS = [
  "pv_w",
  "total_consumption_w",
  "wallbox_power_w",
  "grid_import_w",
  "grid_export_w",
  "battery_charge_w",
  "battery_discharge_w",
];

function collectSolarSeries() {
  const series = {};
  for (const key of SOLAR_KEYS) series[key] = [];
  if (state.solarHistory && state.solarHistory.series) {
    for (const key of SOLAR_KEYS) {
      const items = state.solarHistory.series[key] || [];
      series[key] = items
        .map((item) => ({ ts: Number(item.ts), value: Number(item.value) }))
        .filter((item) => Number.isFinite(item.ts) && Number.isFinite(item.value));
    }
  }
  for (const sample of state.solarSamples) {
    for (const key of SOLAR_KEYS) {
      const value = sample[key];
      if (Number.isFinite(value)) series[key].push({ ts: Number(sample.ts), value });
    }
  }
  for (const key of SOLAR_KEYS) series[key].sort((a, b) => a.ts - b.ts);
  return series;
}

// Combina due serie sparse (positiva - negativa) con step-hold sui buchi.
function signedSeries(positive, negative) {
  const events = [];
  positive.forEach((item) => events.push([item.ts, "p", item.value]));
  negative.forEach((item) => events.push([item.ts, "n", item.value]));
  events.sort((a, b) => a[0] - b[0]);
  let lastP = null;
  let lastN = null;
  const out = [];
  for (const [ts, kind, value] of events) {
    if (kind === "p") lastP = value;
    else lastN = value;
    out.push({ ts, value: (lastP || 0) - (lastN || 0) });
  }
  return out;
}

function drawSolarFollow() {
  const canvas = $("solarFollowCanvas");
  if (!canvas) return;
  const { ctx, width, height } = resizeCanvas(canvas);
  ctx.clearRect(0, 0, width, height);

  const series = collectSolarSeries();
  const grid = signedSeries(series.grid_import_w, series.grid_export_w);
  const batt = signedSeries(series.battery_discharge_w, series.battery_charge_w);

  const positives = [...series.pv_w, ...series.total_consumption_w, ...series.wallbox_power_w, ...grid.filter((i) => i.value > 0)];
  const negatives = [...grid.filter((i) => i.value < 0), ...batt.filter((i) => i.value < 0)];
  const pad = { left: 56, right: 18, top: 16, bottom: 30 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;

  ctx.font = "11px system-ui";
  ctx.fillStyle = "#8aa5b3";
  if (!positives.length && !negatives.length) {
    ctx.fillText("In attesa dei dati energetici", pad.left, pad.top + 28);
    state.solarLayout = null;
    return;
  }

  const allTs = [...positives, ...negatives, ...batt].map((item) => item.ts);
  const minTs = Math.min(...allTs);
  const maxTs = Math.max(...allTs);
  const span = Math.max(1, maxTs - minTs);
  const yMax = Math.max(1000, Math.ceil(Math.max(...positives.map((i) => i.value), 0) / 1000) * 1000);
  const yMin = Math.min(-500, Math.floor(Math.min(...negatives.map((i) => i.value), 0) / 500) * 500);
  const Y = (value) => pad.top + ((yMax - value) / (yMax - yMin)) * plotH;
  const X = (ts) => pad.left + ((ts - minTs) / span) * plotW;
  state.solarLayout = { minTs, maxTs, yMax, yMin, pad, plotW, plotH, width, height };

  // griglia orizzontale + etichette kW
  ctx.lineWidth = 1;
  const stepW = yMax - yMin > 6000 ? 2000 : 1000;
  for (let value = yMin; value <= yMax; value += stepW) {
    const y = Y(value);
    ctx.strokeStyle = value === 0 ? "rgba(96, 228, 255, 0.35)" : "rgba(96, 228, 255, 0.09)";
    ctx.beginPath();
    ctx.moveTo(pad.left, y);
    ctx.lineTo(width - pad.right, y);
    ctx.stroke();
    ctx.fillStyle = "#6d8b9c";
    ctx.fillText(`${(value / 1000).toFixed(0)} kW`, 8, y + 4);
  }
  ctx.fillStyle = "rgba(255, 89, 109, 0.85)";
  ctx.fillText("IMPORT ▲", pad.left + 6, Y(0) - 6);
  ctx.fillStyle = "rgba(93, 140, 255, 0.9)";
  ctx.fillText("EXPORT ▼", pad.left + 6, Y(0) + 13);

  // etichette orarie ogni ~2 ore
  const hourStep = span > 8 * 3600 ? 2 * 3600 : 3600;
  ctx.fillStyle = "#6d8b9c";
  ctx.textAlign = "center";
  const firstHour = Math.ceil(minTs / hourStep) * hourStep;
  for (let ts = firstHour; ts <= maxTs; ts += hourStep) {
    const label = new Date(ts * 1000).toLocaleTimeString("it-IT", { hour: "2-digit", minute: "2-digit" });
    ctx.fillText(label, X(ts), height - 8);
    ctx.strokeStyle = "rgba(96, 228, 255, 0.05)";
    ctx.beginPath();
    ctx.moveTo(X(ts), pad.top);
    ctx.lineTo(X(ts), pad.top + plotH);
    ctx.stroke();
  }
  ctx.textAlign = "left";

  const drawArea = (items, clampFn, fillStyle) => {
    if (!items.length) return;
    ctx.beginPath();
    ctx.moveTo(X(items[0].ts), Y(0));
    items.forEach((item) => ctx.lineTo(X(item.ts), Y(clampFn(item.value))));
    ctx.lineTo(X(items[items.length - 1].ts), Y(0));
    ctx.closePath();
    ctx.fillStyle = fillStyle;
    ctx.fill();
  };
  const drawLine = (items, color, widthPx, glow, dash) => {
    if (!items.length) return;
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = widthPx;
    if (glow) {
      ctx.shadowColor = glow;
      ctx.shadowBlur = 10;
    }
    ctx.setLineDash(dash || []);
    ctx.beginPath();
    items.forEach((item, index) => {
      const x = X(item.ts);
      const y = Y(item.value);
      if (index === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();
    ctx.restore();
  };

  // FV: area con gradiente verde
  const pvGradient = ctx.createLinearGradient(0, pad.top, 0, Y(0));
  pvGradient.addColorStop(0, "rgba(25, 213, 138, 0.4)");
  pvGradient.addColorStop(1, "rgba(25, 213, 138, 0.04)");
  drawArea(series.pv_w, (v) => Math.max(0, v), pvGradient);
  drawLine(series.pv_w, "#19d58a", 1.6, "rgba(25,213,138,.5)");

  // RETE a segno: import rosso sopra lo zero, export blu sotto
  drawArea(grid, (v) => Math.max(0, v), "rgba(255, 89, 109, 0.22)");
  drawArea(grid, (v) => Math.min(0, v), "rgba(61, 110, 240, 0.30)");
  drawLine(grid, "rgba(190, 205, 255, 0.5)", 1);

  // batteria: scarica sopra, carica sotto (linea ambra sottile)
  drawLine(batt, "#facc15", 1.2, "rgba(250,204,21,.35)", [5, 4]);

  // consumo e wallbox in evidenza
  drawLine(series.total_consumption_w, "#ff7a18", 1.8, "rgba(255,122,24,.4)");
  drawLine(series.wallbox_power_w, "#b96cff", 2.6, "rgba(185,108,255,.65)");

  // tooltip al passaggio del mouse
  if (state.solarHoverTs != null) {
    const ts = state.solarHoverTs;
    const x = X(ts);
    ctx.strokeStyle = "rgba(233, 251, 255, 0.35)";
    ctx.lineWidth = 1;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(x, pad.top);
    ctx.lineTo(x, pad.top + plotH);
    ctx.stroke();
    ctx.setLineDash([]);

    const nearest = (items) => {
      let best = null;
      for (const item of items) {
        if (!best || Math.abs(item.ts - ts) < Math.abs(best.ts - ts)) best = item;
      }
      return best && Math.abs(best.ts - ts) < 900 ? best.value : null;
    };
    const rows = [
      ["FV", nearest(series.pv_w), "#19d58a"],
      ["Consumo", nearest(series.total_consumption_w), "#ff7a18"],
      ["Wallbox", nearest(series.wallbox_power_w), "#b96cff"],
      ["Rete", nearest(grid), "#becdff"],
      ["Batteria", nearest(batt), "#facc15"],
    ].filter((row) => row[1] != null);
    if (rows.length) {
      const label = new Date(ts * 1000).toLocaleTimeString("it-IT", { hour: "2-digit", minute: "2-digit" });
      const boxW = 148;
      const boxH = 18 + rows.length * 16;
      const boxX = Math.min(Math.max(x + 10, pad.left), width - pad.right - boxW);
      const boxY = pad.top + 6;
      ctx.fillStyle = "rgba(4, 18, 30, 0.92)";
      ctx.strokeStyle = "rgba(96, 228, 255, 0.4)";
      ctx.beginPath();
      ctx.roundRect(boxX, boxY, boxW, boxH, 6);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = "#8aa5b3";
      ctx.fillText(label, boxX + 8, boxY + 13);
      rows.forEach(([name, value, color], index) => {
        const y = boxY + 29 + index * 16;
        ctx.fillStyle = color;
        ctx.fillText(name, boxX + 8, y);
        ctx.fillStyle = "#e9fbff";
        ctx.textAlign = "right";
        ctx.fillText(`${(value / 1000).toFixed(2)} kW`, boxX + boxW - 8, y);
        ctx.textAlign = "left";
      });
    }
  }
}

function bindSolarFollowHover() {
  const canvas = $("solarFollowCanvas");
  if (!canvas) return;
  canvas.addEventListener("mousemove", (event) => {
    const layout = state.solarLayout;
    if (!layout) return;
    const rect = canvas.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const ratio = Math.min(1, Math.max(0, (x - layout.pad.left) / layout.plotW));
    state.solarHoverTs = layout.minTs + ratio * (layout.maxTs - layout.minTs);
    drawSolarFollow();
  });
  canvas.addEventListener("mouseleave", () => {
    state.solarHoverTs = null;
    drawSolarFollow();
  });
}

const refreshFlights = new Map();
const passiveFetchedAt = new Map();
const backgroundQueue = [];
let backgroundActive = 0;

function backgroundRead(run) {
  return new Promise((resolve, reject) => {
    const start = () => {
      backgroundActive += 1;
      Promise.resolve().then(run).then(resolve, reject).finally(() => {
        backgroundActive -= 1;
        const next = backgroundQueue.shift();
        if (next) next();
      });
    };
    if (backgroundActive < 2) start(); else backgroundQueue.push(start);
  });
}

function refreshLane(name, run) {
  if (refreshFlights.has(name)) return refreshFlights.get(name);
  const flight = Promise.resolve().then(run).finally(() => refreshFlights.delete(name));
  refreshFlights.set(name, flight);
  return flight;
}

function refreshPassiveLane(name, intervalMs, run, force) {
  if (!force && passiveFetchedAt.has(name) && Date.now() - passiveFetchedAt.get(name) < intervalMs) return;
  refreshLane(name, () => {
    passiveFetchedAt.set(name, Date.now());
    return run();
  }).catch(() => {});
}

function refreshPassivePanels(force = false) {
  refreshPassiveLane("rs485", 30000, () => backgroundRead(() => getJsonAllowFalse("/api/rs485/status"))
    .catch((error) => ({ ok: false, error: error.message })).then(updateRs485Status), force);
  refreshPassiveLane("solar", 15000, async () => {
    updateSolarFollow(await backgroundRead(() => getOptionalJson("/api/solar-follow")));
    refreshSolarFollowHistory().catch(() => {});
  }, force);
}

function showControlUnavailable(error) {
  state.pvThresholdAvailable = false;
  state.evThresholdAvailable = false;
  syncGridBoostControl({});
  updateOperationalWallbox({ ok: false });
  updateOperationalSummary({ ok: false });
  updateKitcomCurrent({ ok: false });
  updateKitcomModeSnapshot({ ok: false });
  setText("opsWallboxState", "Stato non aggiornato");
  if (!state.lastLiveControl) {
    updateSmartControl({ ok: false, error: error.message });
    updateHeroBanner({ ok: false, error: error.message });
    return;
  }
  setText("smartProviderStatus", "lettura non aggiornata");
  setText("smartReason", "Risposta non ricevuta; visualizzati gli ultimi dati disponibili");
  setText("hbHead", "Stato non aggiornato");
  const at = new Date(state.lastLiveControlAt).toLocaleTimeString("it-IT");
  setText("hbDetail", `Ultimi dati ricevuti alle ${at}. Nuovo tentativo automatico in corso.`);
  const lamp = $("hbLamp");
  if (lamp) lamp.className = "hb-lamp warn";
}

function refreshAll(force = false) {
  if (state.stopping) return Promise.resolve();
  // Reserve browser connections for control: it is always dispatched first.
  // Passive work starts after that response, with at most two fetches in flight.
  force = force === true;

  return refreshLane("live", async () => {
    const version = state.commandVersion;
    const renderControl = (control) => {
      updateSmartControl(control);
      updateHeroBanner(control);
      updateAutopilotIndicators(control);
    };
    const results = await Promise.allSettled([
      getJsonAllowFalse("/api/control/status", 8000).then((control) => {
        // A poll started before a command must not restore an expired manual
        // session or clear a more recent unsaved-pause warning.
        if (version !== state.commandVersion || state.stopping) return;
        if (control.ok === false) { showControlUnavailable(new Error(control.error || "Stato non disponibile")); return; }
        state.lastLiveControl = control;
        state.lastLiveControlAt = Date.now();
        renderControl(control);
      }, (error) => {
        if (version !== state.commandVersion || state.stopping) return;
        showControlUnavailable(error);
        throw error;
      }).finally(() => refreshPassivePanels(force)),
      refreshAccess(),
    ]);
    if (results[0].status === "rejected") {
      throw results[0].reason;
    }
  });
}

// Descrizioni dei modi mostrate al passaggio del mouse sui pulsanti Smart Control.
const MODE_DESC = {
  smartRaspiBtn: ["Raspi Auto", "Il Raspberry regola la corrente secondo disponibilità e impostazioni di ricarica, con le protezioni elettriche attive."],
  smartHaBtn: ["HA Primary", "È Home Assistant a decidere la corrente. Fallback quando il Raspberry non deve modulare."],
  smartSafeBtn: ["Pausa ricarica", "Richiede l'arresto e sospende la ripartenza automatica. Per riprendere premi Raspi Auto."],
  smartManualBtn: ["Manuale", "Scegli gli ampere e premi Applica. Resta manuale fino allo scollegamento del cavo o al ritorno in Raspi Auto. Le protezioni possono ridurre o fermare la carica."],
};

function bindModeDescriptions() {
  const box = $("modeDesc");
  if (!box) return;
  Object.entries(MODE_DESC).forEach(([id, [title, text]]) => {
    const button = $(id);
    if (!button) return;
    button.title = text;
    button.addEventListener("mouseenter", () => {
      box.innerHTML = `<span class="mode-desc-tag">${title}</span><span>${text}</span>`;
      box.hidden = false;
    });
    button.addEventListener("mouseleave", () => {
      box.hidden = true;
    });
  });
}

function bindControls() {
  bindModeDescriptions();
  $("showThresholds").addEventListener("click", () => { $("thresholds").open = true; });
  applyButtonState();
  bindSolarFollowHover();
  Object.keys(EDIT_FIELDS).forEach(bindEditableSlider);

  $("startBtn").addEventListener("click", () => runCommand("Avvio", startWallbox));
  $("stopBtn").addEventListener("click", () => runCommand("Stop", stopWallbox));
  $("applyCurrentBtn").addEventListener("click", () =>
    runCommand("Applica corrente", applyCurrent)
  );
  $("smartHaBtn").addEventListener("click", () =>
    runCommand("Smart HA Primary", () => postJson("/api/control/mode", { mode: "ha_primary" }))
  );
  $("smartRaspiBtn").addEventListener("click", () =>
    runCommand("Smart Raspi Auto", () => postJson("/api/control/mode", { mode: "raspi_auto" }))
  );
  $("smartSafeBtn").addEventListener("click", () =>
    runCommand("Pausa ricarica", () => postJson("/api/control/mode", { mode: "safe" }))
  );
  $("smartManualBtn").addEventListener("click", () =>
    runCommand("Manuale fino allo scollegamento", () => postJson("/api/control/mode", { mode: "manual" }))
  );
  $("applyPvBatteryStartBtn").addEventListener("click", () =>
    runCommand("Soglia accumulo FV", () =>
      postJson("/api/control/config", { pv_battery_start_soc_pct: Number($("pvBatteryStartSlider").value) })
    )
  );
  $("applyEvLowSocStartBtn").addEventListener("click", () =>
    runCommand("Soglia avvio al minimo EV", () =>
      postJson("/api/control/config", { ev_low_soc_force_start_pct: Number($("evLowSocStartSlider").value) })
    )
  );
  $("applyEvGridBoostBtn").addEventListener("click", () =>
    runCommand("Rete rapida fino al SOC auto", applyEvGridBoost)
  );
  $("refreshBtn").addEventListener("click", () => refreshAll(true));
}

window.addEventListener("resize", () => {
  drawGauge(numberOrNull($("instantCurrent").textContent), state.wallboxOperational ? state.wallboxSetpoint : null);
  drawSolarFollow();
});

bindControls();
showPauseWarning(null);
setInterval(refreshTripProfile, 15000);
refreshAll().catch((error) => toast(error.message, true));
setInterval(() => {
  refreshAll().catch((error) => toast(error.message, true));
}, 5000);
