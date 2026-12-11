function entitiesFromConfig({ meter, price, grid_estimate } = {}) {
  const ids = {meter, price, grid_estimate};
  for (const [field, id] of Object.entries(ids)) {
    if (field !== "meter" && id == null) continue;
    if (typeof id !== "string" || !/^sensor\.[a-z0-9_]+$/.test(id)) {
      throw new Error(`Indica un’entità sensor valida per ${field}.`);
    }
  }
  const selected = Object.values(ids).filter(Boolean);
  if (new Set(selected).size !== selected.length) throw new Error("Indica sensori distinti.");
  if (grid_estimate && !price) throw new Error("La stima di rete richiede il sensore price.");
  return ids;
}
const ROME = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Europe/Rome",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});
const MONTH_LABEL = new Intl.DateTimeFormat("it-IT", {
  timeZone: "Europe/Rome",
  month: "short",
  year: "numeric",
});
const DAY_LABEL = new Intl.DateTimeFormat("it-IT", {
  timeZone: "Europe/Rome",
  weekday: "short",
  day: "numeric",
});
const KWH = new Intl.NumberFormat("it-IT", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});
const EUR = new Intl.NumberFormat("it-IT", {
  style: "currency",
  currency: "EUR",
});

function finite(value) {
  if (value === null || value === undefined || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function dateKey(timestamp) {
  const parts = Object.fromEntries(
    ROME.formatToParts(new Date(timestamp)).map(({ type, value }) => [type, value]),
  );
  return `${parts.year}-${parts.month}-${parts.day}`;
}

function monthKey(timestamp) {
  return dateKey(timestamp).slice(0, 7);
}

function rows(response, entityId) {
  const data = response?.result ?? response;
  return Array.isArray(data?.[entityId]) ? data[entityId] : [];
}

function ratio(covered, total) {
  return total <= 0 ? 1 : Math.min(1, Math.max(0, covered / total));
}

// Generous presentation limit, not a charging guard. An implausible increment
// invalidates its period; never silently remove it and display a partial total.
const MAX_HOURLY_KWH = 12;
const MAX_DAILY_KWH = MAX_HOURLY_KWH * 25; // Includes the autumn DST day.
// Allow small counter corrections without accepting large negative jumps.
const COUNTER_JITTER_KWH = 0.05;
const ENERGY_EPSILON_KWH = 1e-8;
const isNegativeJump = (value) => value < -COUNTER_JITTER_KWH - ENERGY_EPSILON_KWH;
const ANOMALY = "Dato anomalo del meter";
const MISSING = "Dati energia mancanti";
const formatEnergy = (value) => finite(value) === null ? "n.d." : KWH.format(value);

export function summarizeEv3History({ monthly, daily, hourly, live, now = Date.now(), config }) {
  const {meter: METER, price: PRICE, grid_estimate: GRID_ESTIMATE} = entitiesFromConfig(config);
  const currentDate = dateKey(now);
  const currentMonth = currentDate.slice(0, 7);
  const currentYear = currentDate.slice(0, 4);
  const meterHours = rows(hourly, METER);
  const prices = new Map(rows(hourly, PRICE).map((row) => [row.start, row]));
  const grid = new Map(rows(hourly, GRID_ESTIMATE).map((row) => [row.start, row]));
  const hourlyMonths = new Map();
  const dayIssues = new Map();
  const monthIssues = new Map();
  const markDay = (key, reason) => {
    dayIssues.set(key, dayIssues.get(key) === ANOMALY ? ANOMALY : reason);
    const month = key.slice(0, 7);
    monthIssues.set(month, monthIssues.get(month) === ANOMALY ? ANOMALY : reason);
  };

  for (const row of meterHours) {
    const energy = finite(row.change);
    if (energy !== null && (isNegativeJump(energy) || energy > MAX_HOURLY_KWH + ENERGY_EPSILON_KWH)) {
      markDay(dateKey(row.start), ANOMALY);
    }
    if (energy === null || energy <= 0) continue;
    const key = monthKey(row.start);
    const item = hourlyMonths.get(key) ?? {
      energy: 0,
      priced: 0,
      gridCovered: 0,
      allGridCost: 0,
      gridCost: 0,
      gridEnergy: 0,
      suspicious: 0,
    };
    item.energy += energy;
    if (energy > MAX_HOURLY_KWH + ENERGY_EPSILON_KWH) item.suspicious += energy;
    const price = finite(prices.get(row.start)?.mean);
    const gridChange = finite(grid.get(row.start)?.change);
    if (price !== null && price > 0) {
      item.priced += energy;
      item.allGridCost += energy * price;
    }
    if (gridChange !== null) {
      item.gridCovered += energy;
      const share = Math.min(energy, Math.max(0, gridChange));
      item.gridEnergy += share;
      if (price !== null && price > 0) item.gridCost += share * price;
    }
    hourlyMonths.set(key, item);
  }

  const monthRows = rows(monthly, METER);
  const dayRows = rows(daily, METER);
  const firstHour = meterHours.find((row) => finite(row.state) !== null);
  const lastHour = meterHours.at(-1);
  const lastMonth = monthRows.at(-1);
  const lastDay = dayRows.at(-1);
  const currentMeter = finite(live?.[METER]?.state);
  const currentPrice = finite(live?.[PRICE]?.state);
  const tail = (row, matchesPeriod) => {
    const previous = finite(row?.state);
    if (!matchesPeriod || currentMeter === null || previous === null) return 0;
    const delta = currentMeter - previous;
    // The hour's start is a conservative age bound for its closing counter.
    // If hourly history is absent, use the containing period's start instead.
    const sampleStart = finite(lastHour?.start) ?? finite(row.start);
    const hours = sampleStart === null ? 0 : (now - sampleStart) / 3600000;
    if (isNegativeJump(delta) || hours < 0 || delta > MAX_HOURLY_KWH * hours + 0.02) {
      markDay(currentDate, ANOMALY);
      return 0;
    }
    return Math.max(0, delta);
  };
  const monthTail = tail(lastMonth, monthKey(lastMonth?.start ?? 0) === currentMonth);
  const dayTail = tail(lastDay, dateKey(lastDay?.start ?? 0) === currentDate);
  const hourTail =
    currentMeter !== null &&
    finite(lastHour?.start) !== null &&
    now - lastHour.start >= 0 &&
    now - lastHour.start < 3600000
      ? Math.max(0, currentMeter - (finite(lastHour?.state) ?? currentMeter))
      : 0;

  if (hourTail > MAX_HOURLY_KWH + ENERGY_EPSILON_KWH) markDay(currentDate, ANOMALY);
  if (hourTail > 0 && hourTail <= MAX_HOURLY_KWH + ENERGY_EPSILON_KWH && !dayIssues.has(currentDate)) {
    const item = hourlyMonths.get(currentMonth) ?? {
      energy: 0,
      priced: 0,
      gridCovered: 0,
      allGridCost: 0,
      gridCost: 0,
      gridEnergy: 0,
      suspicious: 0,
    };
    item.energy += hourTail;
    if (currentPrice !== null && currentPrice > 0) {
      item.priced += hourTail;
      item.allGridCost += hourTail * currentPrice;
    }
    hourlyMonths.set(currentMonth, item);
  }

  // Validate day/month aggregates as well: hourly history may be unavailable.
  for (const row of dayRows) {
    const energy = finite(row.change);
    if (energy === null) markDay(dateKey(row.start), MISSING);
    else if (isNegativeJump(energy) || energy > MAX_DAILY_KWH + ENERGY_EPSILON_KWH) markDay(dateKey(row.start), ANOMALY);
  }
  const months = monthRows
    .filter((row) => monthKey(row.start).startsWith(currentYear))
    .map((row) => {
      const key = monthKey(row.start);
      const rawEnergy = finite(row.change);
      if (rawEnergy === null && !monthIssues.has(key)) monthIssues.set(key, MISSING);
      else if (isNegativeJump(rawEnergy)) monthIssues.set(key, ANOMALY);
      const energyIssue = monthIssues.get(key) ?? null;
      const measured = energyIssue ? null : Math.max(0, rawEnergy) +
        (key === currentMonth ? monthTail : 0);
      const hours = hourlyMonths.get(key);
      const hourEnergy = hours?.energy ?? 0;
      const priceCoverage = ratio(hours?.priced ?? 0, hourEnergy);
      const gridCoverage = ratio(hours?.gridCovered ?? 0, hourEnergy);
      const hourMismatch = measured === null ? null : Math.abs(measured - hourEnergy);
      const aligned = measured !== null && hourMismatch <= Math.max(0.05, measured * 0.02);
      const completePrice = Boolean(PRICE) && measured !== null && (measured === 0 ||
        (aligned && priceCoverage >= 0.999 && !(hours?.suspicious > 0)));
      const completeGrid = Boolean(GRID_ESTIMATE) && (measured === 0 ||
        (completePrice && gridCoverage >= 0.999));
      return {
        key,
        label: MONTH_LABEL.format(new Date(row.start)),
        measured,
        energyIssue,
        priceCoverage,
        gridCoverage,
        completePrice,
        allGridCost: completePrice ? (hours?.allGridCost ?? 0) : null,
        gridEnergy: completeGrid ? (hours?.gridEnergy ?? 0) : null,
        gridCost: completeGrid ? (hours?.gridCost ?? 0) : null,
        hourMismatch,
      };
    });

  const days = dayRows.map((row) => {
    const key = dateKey(row.start);
    const energyIssue = dayIssues.get(key) ?? null;
    return {
      key,
      label: DAY_LABEL.format(new Date(row.start)),
      measured: energyIssue ? null : Math.max(0, finite(row.change)) + (key === currentDate ? dayTail : 0),
      energyIssue,
    };
  });
  const today = days.find((row) => row.key === currentDate);
  const recentDays = days.slice(-7);
  const current = months.find((month) => month.key === currentMonth) ?? null;
  const energyIssues = [...monthIssues].filter(([key]) => key.startsWith(currentYear))
    .map(([key, reason]) => ({ key, reason }));
  const yearEnergy = !months.length || energyIssues.length
    ? null : months.reduce((total, month) => total + month.measured, 0);
  const pricedMonths = months.filter((month) => month.completePrice);
  const estimatedGridMonths = months.filter((month) => month.gridCost !== null);
  return {
    firstDate: firstHour ? dateKey(firstHour.start) : null,
    currentYear,
    energyIssues,
    todayEnergy: today?.measured ?? null,
    recentDays,
    current,
    yearEnergy,
    pricedYearEnergy: pricedMonths.reduce((total, month) => total + month.measured, 0),
    pricedYearCost: pricedMonths.reduce((total, month) => total + month.allGridCost, 0),
    pricedMonthCount: pricedMonths.filter((month) => month.measured > 0).length,
    estimatedMonthCount: estimatedGridMonths.filter((month) => month.measured > 0).length,
    estimatedGridEnergy: estimatedGridMonths.reduce((total, month) => total + month.gridEnergy, 0),
    estimatedGridCost: estimatedGridMonths.reduce((total, month) => total + month.gridCost, 0),
    months,
  };
}

const STYLE = `
  :host { display: block; }
  ha-card { display: block; overflow: hidden; border-radius: 18px; background: radial-gradient(circle at 95% 0%, color-mix(in srgb, #d78421 10%, transparent), transparent 40%), var(--card-background-color); }
  .wrap { max-width: 1480px; margin: auto; padding: 28px; color: var(--primary-text-color); }
  .head { display: flex; align-items: start; justify-content: space-between; gap: 16px; }
  .eyebrow { color: #b56a19; font-size: 11px; font-weight: 800; letter-spacing: .16em; text-transform: uppercase; }
  h2 { margin: 5px 0 6px; font-size: clamp(24px, 3vw, 34px); line-height: 1.08; }
  .sub { color: var(--secondary-text-color); font-size: 13px; line-height: 1.5; }
  button { border: 1px solid var(--divider-color); border-radius: 999px; background: transparent; color: var(--primary-text-color); padding: 8px 12px; cursor: pointer; }
  button:hover { background: var(--secondary-background-color); }
  .metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin: 25px 0 16px; }
  .metric { background: var(--secondary-background-color); border: 1px solid var(--divider-color); border-top: 3px solid #d78421; border-radius: 14px; padding: 17px; min-width: 0; }
  .metric strong { display: block; font-size: clamp(23px, 2.5vw, 36px); line-height: 1.1; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
  .metric span { display: block; margin-top: 8px; color: var(--secondary-text-color); font-size: 12px; }
  .metric.accent { background: color-mix(in srgb, #d78421 11%, var(--card-background-color)); border-color: color-mix(in srgb, #d78421 36%, var(--divider-color)); }
  .metric.accent strong { color: #a9580e; }
  details { margin-top: 20px; padding: 13px 16px; border: 1px solid var(--divider-color); border-radius: 11px; font-size: 12px; line-height: 1.6; }
  summary { cursor: pointer; font-weight: 700; }
  details p { max-width: 900px; margin-bottom: 0; color: var(--secondary-text-color); }
  .subtotals { display: flex; flex-wrap: wrap; gap: 10px; margin: 12px 0; }
  .subtotal { flex: 1 1 230px; border: 1px solid var(--divider-color); border-radius: 10px; padding: 11px 13px; font-size: 12px; }
  .subtotal strong { display: block; margin-top: 3px; font-size: 18px; font-variant-numeric: tabular-nums; }
  .trend { margin: 20px 0 8px; padding: 18px 20px; border: 1px solid var(--divider-color); border-radius: 14px; background: color-mix(in srgb, #d78421 4%, var(--card-background-color)); }
  .trend h3 { margin: 0 0 3px; font-size: 16px; }
  .trend small { color: var(--secondary-text-color); }
  .plot { display: flex; gap: 10px; height: 165px; margin-top: 16px; }
  .plot-col { display: flex; flex: 1; min-width: 0; height: 100%; flex-direction: column; align-items: center; }
  .plot-value, .plot-label { color: var(--secondary-text-color); font-size: 11px; white-space: nowrap; }
  .plot-track { display: flex; align-items: flex-end; justify-content: center; flex: 1; width: 100%; border-bottom: 1px solid var(--divider-color); }
  .plot-bar { width: min(70%, 74px); min-height: 2px; border-radius: 6px 6px 0 0; background: linear-gradient(180deg, #eea650, #c66a13); }
  .plot-label { margin-top: 7px; text-transform: capitalize; }
  .section { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin: 24px 0 10px; }
  .section h3 { margin: 0; font-size: 17px; }
  .section small { color: var(--secondary-text-color); }
  .table-scroll { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; min-width: 760px; font-size: 13px; }
  th { padding: 9px 8px; color: var(--secondary-text-color); text-align: right; font-size: 11px; text-transform: uppercase; letter-spacing: .05em; }
  th:first-child, td:first-child { text-align: left; }
  td { border-top: 1px solid var(--divider-color); padding: 11px 8px; text-align: right; font-variant-numeric: tabular-nums; }
  tr.current { background: color-mix(in srgb, #d78421 7%, var(--card-background-color)); }
  .month { font-weight: 700; text-transform: capitalize; white-space: nowrap; }
  .bar { display: block; width: 100%; height: 4px; margin-top: 5px; background: var(--divider-color); border-radius: 99px; overflow: hidden; }
  .bar i { display: block; height: 100%; background: #d78421; border-radius: inherit; }
  .muted { color: var(--secondary-text-color); }
  .foot { margin: 18px 0 0; color: var(--secondary-text-color); font-size: 12px; line-height: 1.55; }
  .error { color: var(--error-color); }
  .quality-warning { padding: 12px 14px; border: 1px solid #d78421; border-radius: 10px; font-size: 13px; line-height: 1.5; }
  .plot-col.invalid .plot-track { color: var(--secondary-text-color); font-size: 11px; align-items: center; }
  @media (max-width: 1050px) { .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 760px) { .wrap { padding: 17px; } .plot { gap: 4px; } .plot-value { font-size: 9px; } }
`;

class Ev3StoricoCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.shadowRoot.addEventListener("click", (event) => {
      if (event.target.closest("[data-refresh]")) this.load(true);
    });
  }

  setConfig(config) {
    this.config = entitiesFromConfig(config);
    this._model = null;
    this._lastFetch = 0;
    this._error = null;
    this.render();
    if (this._hass) this.load();
  }

  set hass(value) {
    this._hass = value;
    if (!this._loading && (!this._lastFetch || Date.now() - this._lastFetch > 300000)) {
      this.load();
    }
  }

  getCardSize() {
    return 8;
  }

  async load(force = false) {
    if (!this._hass?.connection || !this.config || this._loading) return;
    const config = this.config;
    const {meter: METER, price: PRICE, grid_estimate: GRID_ESTIMATE} = config;
    if (!force && this._lastFetch && Date.now() - this._lastFetch < 300000) return;
    this._loading = true;
    this._error = null;
    this.render();
    const year = dateKey(Date.now()).slice(0, 4);
    const start = `${year}-01-01T00:00:00+01:00`;
    const end = new Date().toISOString();
    try {
      const [monthly, daily, hourly] = await Promise.all([
        this._hass.connection.sendMessagePromise({
          type: "recorder/statistics_during_period",
          start_time: start,
          end_time: end,
          statistic_ids: [METER],
          period: "month",
          types: ["state", "change"],
        }),
        this._hass.connection.sendMessagePromise({
          type: "recorder/statistics_during_period",
          start_time: start,
          end_time: end,
          statistic_ids: [METER],
          period: "day",
          types: ["state", "change"],
        }),
        this._hass.connection.sendMessagePromise({
          type: "recorder/statistics_during_period",
          start_time: start,
          end_time: end,
          statistic_ids: [METER, PRICE, GRID_ESTIMATE].filter(Boolean),
          period: "hour",
          types: ["state", "change", "mean"],
        }),
      ]);
      if (config !== this.config) return;
      this._model = summarizeEv3History({
        config,
        monthly,
        daily,
        hourly,
        live: this._hass.states,
      });
      this._lastFetch = Date.now();
    } catch (error) {
      if (config !== this.config) return;
      this._error = error?.message ?? String(error);
      this._lastFetch = Date.now();
    } finally {
      this._loading = false;
      if (config !== this.config) this.load();
      else this.render();
    }
  }

  render() {
    if (!this.shadowRoot) return;
    const model = this._model;
    const month = model?.current;
    const maxMonth = Math.max(1, ...(model?.months ?? []).map((row) => row.measured).filter(Number.isFinite));
    const maxDay = Math.max(1, ...(model?.recentDays ?? []).map((row) => row.measured).filter(Number.isFinite));
    const dailyBars = (model?.recentDays ?? []).map((row) => {
      const valid = row.measured !== null;
      const height = valid ? Math.max(1, (row.measured / maxDay) * 100) : 0;
      return `<div class="plot-col${valid ? "" : " invalid"}" title="${row.label}: ${row.energyIssue ?? `${KWH.format(row.measured)} kWh`}">
        <span class="plot-value">${formatEnergy(row.measured)}</span>
        <span class="plot-track">${valid ? `<span class="plot-bar" style="height:${height}%"></span>` : "Da verificare"}</span>
        <span class="plot-label">${row.label}</span>
      </div>`;
    }).join("");
    const rowsHtml = (model?.months ?? [])
      .slice()
      .reverse()
      .map((row) => {
        const price = row.completePrice ? EUR.format(row.allGridCost) : "n.d.";
        const grid = row.gridCost === null ? "n.d." : EUR.format(row.gridCost);
        const coverage = row.energyIssue ?? (row.completePrice
          ? "Prezzo completo"
          : row.hourMismatch > Math.max(0.05, row.measured * 0.02)
            ? "Statistiche orarie non allineate"
            : `Prezzo ${Math.round(row.priceCoverage * 100)}% dei kWh`);
        const width = row.measured === null ? 0 : Math.max(1, (row.measured / maxMonth) * 100);
        return `<tr class="${row.key === month?.key ? "current" : ""}">
          <td class="month">${row.label}</td>
          <td>${formatEnergy(row.measured)}${row.measured === null ? "" : `<span class="bar"><i style="width:${width}%"></i></span>`}</td>
          <td>${price}</td><td>${row.gridEnergy === null ? "n.d." : KWH.format(row.gridEnergy)}</td>
          <td>${grid}</td><td class="muted">${coverage}</td>
        </tr>`;
      })
      .join("");
    const priceMonth = month?.completePrice ? EUR.format(month.allGridCost) : "n.d.";
    const period = model?.firstDate
      ? new Intl.DateTimeFormat("it-IT", { day: "numeric", month: "long", year: "numeric" })
          .format(new Date(`${model.firstDate}T12:00:00+02:00`))
      : "prima lettura disponibile";
    this.shadowRoot.innerHTML = `<style>${STYLE}</style><ha-card><div class="wrap">
      <div class="head"><div><div class="eyebrow">Wallbox / archivio fisico</div>
      <h2>Bilancio wallbox</h2><div class="sub">Energia misurata al cavo · ${period}</div></div>
      <button type="button" data-refresh aria-label="Aggiorna bilancio">Aggiorna</button></div>
      ${this._error ? `<p class="error">Storico non disponibile: ${String(this._error).replaceAll("<", "&lt;")}</p>` : ""}
      ${this._loading && !model ? `<p class="sub">Carico le statistiche del meter e i prezzi storici...</p>` : ""}
      ${model?.energyIssues.length ? `<p class="quality-warning" role="status">Energia da verificare: ${model.energyIssues.map((issue) => `${issue.key} — ${issue.reason.toLowerCase()}`).join("; ")}. I periodi interessati e il totale annuale sono indicati come n.d.; nessun incremento sospetto viene presentato come consumo valido. Occorre verificare le statistiche del meter in Home Assistant.</p>` : ""}
      ${model ? `<div class="metrics">
        <div class="metric"><strong>${formatEnergy(model.todayEnergy)}</strong><span>kWh oggi / meter</span></div>
        <div class="metric"><strong>${formatEnergy(month?.measured)}</strong><span>kWh questo mese / meter</span></div>
        <div class="metric"><strong>${formatEnergy(model.yearEnergy)}</strong><span>kWh rilevati nel ${model.currentYear} dal ${period}${model.energyIssues.length ? " · totale non disponibile" : ""}</span></div>
        <div class="metric accent"><strong>${priceMonth}</strong><span>Mese, se tutta da rete</span></div>
      </div>
      <div class="subtotals">
        <div class="subtotal">${model.pricedMonthCount} mesi con prezzi completi<strong>${model.pricedMonthCount ? EUR.format(model.pricedYearCost) : "n.d."} se tutta da rete</strong></div>
        <div class="subtotal">${model.estimatedMonthCount} mesi con quota rete e prezzi completi<strong>${model.estimatedMonthCount ? KWH.format(model.estimatedGridEnergy) + " kWh · " + EUR.format(model.estimatedGridCost) : "n.d."} stimati</strong></div>
      </div>
      <div class="trend"><h3>Ultimi 7 giorni</h3><small>Energia misurata dal contatore della wallbox</small>
        <div class="plot">${dailyBars || `<span class="muted">Nessun dato giornaliero.</span>`}</div></div>
      <div class="section"><h3>Archivio mensile</h3><small>Misura fisica e prezzo storico</small></div>
      <div class="table-scroll"><table><thead><tr><th>Mese</th><th>Wallbox kWh</th><th>Se tutta rete</th><th>Rete kWh stimati</th><th>Rete € stimati</th><th>Copertura</th></tr></thead>
      <tbody>${rowsHtml || `<tr><td colspan="6">Nessuno storico disponibile.</td></tr>`}</tbody></table></div>
      <details><summary>Come leggere costi e stime</summary><p>“Se tutta da rete” usa il prezzo orario registrato e i kWh misurati dalla wallbox. “Rete stimata” usa la quota attribuita alla ricarica, limitata ai kWh misurati. Prezzi mancanti e stime assenti compaiono come n.d. Sono escluse le quote fisse e la valorizzazione di FV e accumulo.</p></details>
      <p class="foot">I kWh prima della prima lettura non sono attribuibili ai mesi. Il totale ${model.currentYear} qui sopra indica soltanto lo storico misurato disponibile; con anomalie o dati energia mancanti resta n.d. Il costo annuale non viene inventato per i mesi senza prezzo. Dati ricalcolati dalle statistiche HA ogni cinque minuti.</p>` : ""}
    </div></ha-card>`;
  }
}

if (!customElements.get("ev3-storico-card")) {
  customElements.define("ev3-storico-card", Ev3StoricoCard);
}
