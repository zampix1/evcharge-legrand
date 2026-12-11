import assert from "node:assert/strict";
import fs from "node:fs";

const source = fs.readFileSync(new URL("../home-assistant/www/ev3-storico-card.js", import.meta.url), "utf8");
const registry = new Map();
globalThis.HTMLElement = class {
  attachShadow() { this.shadowRoot = {innerHTML: "", addEventListener() {}}; }
};
globalThis.customElements = {get: (key) => registry.get(key), define: (key, value) => registry.set(key, value)};
const {summarizeEv3History: summarizeConfigured} = await import(`data:text/javascript;base64,${Buffer.from(source).toString("base64")}`);
const Card = registry.get("ev3-storico-card");
const METER = "sensor.test_wall_energy";
const PRICE = "sensor.test_unit_price";
const GRID = "sensor.test_grid_share";
const config = {meter: METER, price: PRICE, grid_estimate: GRID};
const summarizeEv3History = data => summarizeConfigured({...data, config});
const at = (date) => Date.parse(`${date}+01:00`);
const close = (actual, expected) => assert(Math.abs(actual - expected) < 1e-8, `${actual} != ${expected}`);
let passed = 0;
function test(name, fn) { fn(); passed++; console.log(`PASS ${name}`); }

function fixture() {
  const amounts = [100,150,200,250,300,350,400,10];
  const monthly = {[METER]: amounts.map((change, i) => ({
    start: at(`2026-${String(i + 5).padStart(2,"0")}-01T00:00:00`), change,
    state: i === 6 ? 2012 : i === 7 ? 2022 : 0,
  }))};
  const hourly = {[METER]: [], [PRICE]: [], [GRID]: []};
  const addHour = (start, change, state = 0) => {
    hourly[METER].push({start,change,state});
    hourly[PRICE].push({start,mean:0.2});
    hourly[GRID].push({start,change:change * 0.4});
  };
  const fill = (start, amount) => {
    while (amount > 0) {
      const change = Math.min(10, amount);
      addHour(start,change); amount -= change; start += 3600000;
    }
  };
  amounts.slice(0,6).forEach((amount, i) => fill(at(`2026-${String(i+5).padStart(2,"0")}-07T00:00:00`),amount));
  fill(at("2026-11-20T00:00:00"), 389);
  addHour(at("2026-11-28T13:00:00"), 10.50,1999.50);
  addHour(at("2026-11-28T14:00:00"), 0.50,2000);
  addHour(at("2026-12-01T10:00:00"), 9,2021);
  addHour(at("2026-12-02T10:00:00"), 0.50,2021.50);
  addHour(at("2026-12-03T09:00:00"), 0.50,2022);
  const daily = {[METER]: [
    ["2026-11-27",12,1989], ["2026-11-28",11,2000],
    ["2026-11-29",11.5,2011.50], ["2026-11-30",0.50,2012],
    ["2026-12-01",9,2021], ["2026-12-02",0.50,2021.50],
    ["2026-12-03",0.50,2022],
  ].map(([date,change,state]) => ({start:at(`${date}T00:00:00`),change,state}))};
  return {monthly,daily,hourly,live:{[METER]:{state:"2022"},[PRICE]:{state:"0.2"}},now:at("2026-12-03T09:30:00")};
}
function spike(data) {
  data.monthly[METER][6].change += 2000;
  data.daily[METER][1].change += 2000;
  data.hourly[METER].find(row => row.start === at("2026-11-28T14:00:00")).change += 2000;
  return data;
}
function render(model) {
  const card = new Card(); card._model = model; card.render();
  return card.shadowRoot.innerHTML;
}

test("synthetic meter reconciles day, month, year and prices", () => {
  const model = summarizeEv3History(fixture());
  close(model.recentDays[1].measured,11);
  close(model.months[6].measured,400);
  close(model.yearEnergy,1760);
  close(model.months[6].allGridCost,80);
  close(model.months[6].gridEnergy,160);
  close(model.current.measured,10);
  assert.deepEqual(model.energyIssues,[]);
  assert.doesNotMatch(render(model),/role="status"|Da verificare/);
});
test("synthetic false-reset spike invalidates affected period and entire annual total", () => {
  const model = summarizeEv3History(spike(fixture()));
  assert.equal(model.recentDays[1].measured,null);
  assert.equal(model.months[6].measured,null);
  assert.equal(model.months[6].allGridCost,null);
  assert.equal(model.months[6].gridCost,null);
  assert.equal(model.yearEnergy,null);
  assert.equal(model.months[6].energyIssue,"Dato anomalo del meter");
  close(model.months[5].measured,350);
  close(model.months[5].allGridCost,70);
  close(model.current.measured,10);
  assert.equal(model.pricedMonthCount,7);
});
test("anomalous bars and totals are not rendered as valid energy or silently reduced totals", () => {
  const html = render(summarizeEv3History(spike(fixture())));
  assert.match(html,/class="quality-warning" role="status"/);
  assert.match(html,/2026-11 — dato anomalo del meter/);
  assert.match(html,/class="plot-col invalid"/);
  assert.match(html,/Da verificare/);
  assert.match(html,/n\.d\.<\/strong><span>kWh rilevati/);
  assert.doesNotMatch(html,/2\.011,00|2\.400,00|3\.760,00|Prezzo 100%/);
  assert.doesNotMatch(html,/height:NaN|width:NaN|height:Infinity|width:Infinity/);
});
test("a low daily total still becomes unknown when an individual hour is impossible", () => {
  const data = fixture();
  data.hourly[METER].find(row => row.start === at("2026-11-28T14:00:00")).change=12.01;
  const model = summarizeEv3History(data);
  assert.equal(model.recentDays[1].measured,null);
  assert.equal(model.months[6].measured,null);
  assert.equal(model.yearEnergy,null);
});
test("missing aggregate data cannot hide the known meter anomaly", () => {
  const data=spike(fixture());data.daily[METER][2].change=null;data.monthly[METER][6].change=null;
  assert.equal(summarizeEv3History(data).months[6].energyIssue,"Dato anomalo del meter");
});
test("12 kWh boundary is accepted and a daily spike is detected without hourly history", () => {
  const data = fixture();
  data.hourly[METER].find(row => row.start === at("2026-11-28T14:00:00")).change=12.000000000001;
  assert.equal(summarizeEv3History(data).months[6].energyIssue,null);
  data.hourly[METER]=[]; data.daily[METER][1].change=2011;
  assert.equal(summarizeEv3History(data).months[6].energyIssue,"Dato anomalo del meter");
});
test("negative hourly increments are not silently clipped to zero", () => {
  const data = fixture(); data.hourly[METER][0].change=-1;
  const model=summarizeEv3History(data);
  assert.equal(model.months[0].measured,null);
  assert.equal(model.yearEnergy,null);
});
test("small historical recorder counter corrections do not invalidate legitimate months", () => {
  const data=fixture();
  for (const [i,value] of [-0.01,-0.02,-0.03,-0.040000000000190994,-0.0500000000001].entries()) {
    data.hourly[METER][i].change=value;
  }
  const model=summarizeEv3History(data);
  close(model.yearEnergy,1760);
  assert.deepEqual(model.energyIssues,[]);
});
test("implausible live tail cannot inflate current day, month or year", () => {
  const data = fixture(); data.live[METER].state="4022";
  const model=summarizeEv3History(data);
  assert.equal(model.todayEnergy,null);
  assert.equal(model.current.measured,null);
  assert.equal(model.yearEnergy,null);
  assert.equal(model.current.allGridCost,null);
});
test("different month/day closing counters cannot hide an impossible aggregate tail", () => {
  const data = fixture(); data.monthly[METER].at(-1).state=0;
  const model=summarizeEv3History(data);
  assert.equal(model.current.measured,null);
  assert.equal(model.todayEnergy,null);
});
test("transient live reset is unavailable until the counter returns", () => {
  const data=fixture(); data.live[METER].state="0.08";
  assert.equal(summarizeEv3History(data).current.measured,null);
  data.live[METER].state="2022";
  close(summarizeEv3History(data).current.measured,10);
});
test("plausible live tail keeps exact energy and price accounting", () => {
  const data=fixture(); data.live[METER].state="2023";
  const model=summarizeEv3History(data);
  close(model.todayEnergy,1.5);
  close(model.current.measured,11);
  close(model.yearEnergy,1761);
  close(model.current.allGridCost,2.20);
});
test("missing energy is unknown, while genuine zero remains zero", () => {
  const empty=summarizeEv3History({monthly:{},daily:{},hourly:{},live:{},now:at("2026-12-03T09:30:00")});
  assert.equal(empty.todayEnergy,null);assert.equal(empty.yearEnergy,null);
  assert.match(render(empty),/n\.d\.<\/strong><span>kWh questo mese/);
  const data=fixture(); data.monthly[METER][6].change=null;
  const model=summarizeEv3History(data);
  assert.equal(model.months[6].energyIssue,"Dati energia mancanti");
  assert.equal(model.yearEnergy,null);
  data.monthly[METER][6].change=0;data.daily[METER][1].change=0;
  const zero=summarizeEv3History(data);
  assert.equal(zero.months[6].measured,0);assert.equal(zero.recentDays[1].measured,0);
});
test("missing daily value propagates to month and is not shown as zero", () => {
  const data=fixture();data.daily[METER][1].change=null;
  const model=summarizeEv3History(data);
  assert.equal(model.recentDays[1].measured,null);
  assert.equal(model.months[6].measured,null);
  assert.equal(model.yearEnergy,null);
});
test("unavailable prices preserve valid energy and explicit cost uncertainty", () => {
  const data=fixture();data.hourly[PRICE]=[];data.hourly[GRID]=[];
  const model=summarizeEv3History(data);
  close(model.yearEnergy,1760);close(model.months[6].measured,400);
  assert.equal(model.months[6].allGridCost,null);
  assert.equal(model.months[6].gridEnergy,null);
  assert.match(render(model),/Prezzo 0% dei kWh/);
  assert.deepEqual(model.energyIssues,[]);
});
test("cost alignment failure is distinguished from missing tariff coverage", () => {
  const data=fixture();data.hourly[METER]=data.hourly[METER].filter(row=>row.start!==at("2026-11-28T13:00:00"));
  const model=summarizeEv3History(data);
  close(model.months[6].measured,400);
  assert.equal(model.months[6].allGridCost,null);
  assert.match(render(model),/Statistiche orarie non allineate/);
});
test("autumn DST has 25 real hours and does not invalidate a physically bounded day", () => {
  const start=Date.parse("2026-10-25T00:00:00+02:00");
  const hours=Array.from({length:25},(_,i)=>({start:start+i*3600000,change:12,state:(i+1)*12}));
  const model=summarizeEv3History({
    monthly:{[METER]:[{start:Date.parse("2026-10-01T00:00:00+02:00"),change:300,state:300}]},
    daily:{[METER]:[{start,change:300,state:300}]},
    hourly:{[METER]:hours,[PRICE]:hours.map(row=>({start:row.start,mean:0.2}))},
    live:{},now:at("2026-10-25T23:59:00"),
  });
  assert.equal(model.todayEnergy,300);assert.equal(model.yearEnergy,300);
  assert.deepEqual(model.energyIssues,[]);
});
test("tail age uses elapsed time rather than a fixed one-hour cap for delayed records", () => {
  const data=fixture();data.now=at("2026-12-03T10:30:00");data.live[METER].state="2037";
  const model=summarizeEv3History(data);
  close(model.todayEnergy,15.5);close(model.current.measured,25);
  assert.deepEqual(model.energyIssues,[]);
  assert.equal(model.current.allGridCost,null,"unpriced tail stays unavailable without a matching hourly record");
});
test("rejects missing, invalid and ambiguous sources", () => {
  const card = new Card();
  for (const bad of [{}, {meter:"switch.test"}, {meter:METER, price:METER},
                     {meter:METER, grid_estimate:GRID}, {meter:METER, price:"sensor.<bad>"}]) {
    assert.throws(() => card.setConfig(bad));
  }
});
test("meter-only setup preserves kWh and does not invent a zero cost", () => {
  const model = summarizeConfigured({...fixture(), config:{meter:METER}});
  close(model.yearEnergy,1760);
  assert.equal(model.current.allGridCost,null);
  assert.equal(model.current.gridCost,null);
  assert.equal(model.estimatedMonthCount,0);
  assert.doesNotMatch(render(model),/0,00.€/);
});
for (const selected of [{meter:METER}, {meter:METER,price:PRICE}, config]) {
  const card = new Card();
  const calls = [];
  const data = fixture();
  card.setConfig(selected);
  card._hass = {connection:{sendMessagePromise: async request => {
    calls.push(request.statistic_ids);
    return data[request.period === "month" ? "monthly" : request.period === "day" ? "daily" : "hourly"];
  }}, states: data.live};
  await card.load();
  assert.equal(card._error, null);
  assert.deepEqual(calls, [[METER], [METER], Object.values(selected)]);
  passed++;
}
console.log(`${passed} EV3 history card tests passed`);
