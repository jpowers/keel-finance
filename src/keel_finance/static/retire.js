/* Retirement projection. Everything is in today's dollars (returns are above inflation), so
   Social Security and spending stay flat in real terms. A fixed mortgage payment shrinks in real
   terms each year until it ends.

   Each year: collect work income, Social Security and required minimum distributions, pay
   estimated taxes, cover spending from cash, then the taxable account, then pre-tax, then Roth
   (a 10% penalty applies to retirement-account withdrawals before 59 1/2), then grow what's left.
   Thousands of runs with random yearly returns give the chance the money lasts. Runs share the
   same random returns across scenarios, so moving a slider changes only what you changed. */

const Engine = (() => {
  // Approximate 2026 federal brackets, single filer (taxable income after the standard deduction).
  const STD_DEDUCTION = 16100;
  const BRACKETS = [[12400, 0.10], [50400, 0.12], [105700, 0.22], [201775, 0.24], [256225, 0.32], [640600, 0.35], [Infinity, 0.37]];
  const LTCG_RATE = 0.15;
  const SS_WAGE_BASE = 184500;
  // Social Security benefit as a share of the full-retirement-age (67) amount, by claiming age.
  const SS_FACTOR = {62: 0.70, 63: 0.75, 64: 0.80, 65: 0.8667, 66: 0.9333, 67: 1.0, 68: 1.08, 69: 1.16, 70: 1.24};
  // IRS Uniform Lifetime Table divisors; required withdrawals start at 75 for anyone born 1960 or later.
  const RMD_START = 75;
  const RMD = {75: 24.6, 76: 23.7, 77: 22.9, 78: 22.0, 79: 21.1, 80: 20.2, 81: 19.4, 82: 18.5, 83: 17.7, 84: 16.8,
    85: 16.0, 86: 15.2, 87: 14.4, 88: 13.7, 89: 12.9, 90: 12.2, 91: 11.5, 92: 10.8, 93: 10.1, 94: 9.5, 95: 8.9,
    96: 8.4, 97: 7.8, 98: 7.3, 99: 6.8, 100: 6.4};

  function bracketTax(income) {
    let tax = 0, prev = 0;
    for (const [top, rate] of BRACKETS) {
      if (income <= prev) break;
      tax += (Math.min(income, top) - prev) * rate;
      prev = top;
    }
    return tax;
  }

  /** Estimated yearly tax on work income, Social Security, pre-tax withdrawals and capital gains. */
  function tax(p, stateRate) {
    const ordinary = p.work + 0.85 * p.ss + p.pre;
    const fed = bracketTax(Math.max(0, ordinary - STD_DEDUCTION));
    const se = p.work > 0 ? 0.124 * Math.min(p.work * 0.9235, SS_WAGE_BASE) + 0.029 * p.work * 0.9235 : 0;
    const state = stateRate * (p.work + p.pre + p.gains);  // most states with an income tax don't tax Social Security
    return fed + se + LTCG_RATE * p.gains + state;
  }

  function ageOn(birth, today) {
    const [y, m] = birth.split("-").map(Number);
    return (today.getFullYear() - y) + (today.getMonth() + 1 - m) / 12;
  }

  function mulberry32(seed) {
    return () => {
      seed |= 0; seed = (seed + 0x6D2B79F5) | 0;
      let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  /** Two independent standard normal draws per (run, year): stocks and bonds. */
  function shocks(runs, years, seed = 20261124) {
    const rand = mulberry32(seed);
    const z = new Float64Array(runs * years * 2);
    for (let i = 0; i < z.length; i += 2) {
      const u = Math.max(rand(), 1e-12), v = rand();
      const r = Math.sqrt(-2 * Math.log(u));
      z[i] = r * Math.cos(2 * Math.PI * v);
      z[i + 1] = r * Math.sin(2 * Math.PI * v);
    }
    return {z, runs, years};
  }

  function returnOf(inp, z, idx) {  // z is the raw Float64Array
    const s = inp.stock_pct / 100;
    const stock = inp.stock_real / 100 + (inp.stock_vol / 100) * z[idx];
    const bond = inp.bond_real / 100 + (inp.bond_vol / 100) * z[idx + 1];
    return Math.max(-0.9, s * stock + (1 - s) * bond);
  }

  /**
   * Run the projection.
   * opts: {runs, retireAge, scale (multiplies spending + one-offs), keepPaths, today}
   * Returns {success, years, startAge, paths: {p10, p50, p90} (if keepPaths), penaltyShare, failAgeMedian}
   */
  function simulate(inp, bal, z, opts) {
    const today = opts.today || new Date();
    const age0 = ageOn(inp.birth, today);
    const year0 = today.getFullYear();
    const years = Math.max(1, Math.ceil(inp.end_age - age0));
    const runs = opts.runs;
    const retireAge = opts.retireAge ?? inp.retire_age;
    const scale = opts.scale ?? 1;
    const st = inp.state_tax / 100, gs = inp.gain_share / 100;
    const claim = Math.min(70, Math.max(62, Math.round(inp.ss_claim_age)));
    const ssAnnual = inp.ss_at_67 * 12 * SS_FACTOR[claim];
    const infl = inp.inflation / 100;
    const totals = opts.keepPaths ? Array.from({length: years + 1}, () => new Float64Array(runs)) : null;
    let ok = 0, penaltyRuns = 0;
    const failAges = [];
    if (runs > z.runs || years > z.years) throw new Error("not enough random draws for this projection");

    for (let r = 0; r < runs; r++) {
      let cash = bal.cash, tx = bal.taxable, pre = bal.pre_tax, roth = bal.roth;
      let failed = false, penalized = false;
      if (totals) totals[0][r] = cash + tx + pre + roth;
      for (let t = 0; t < years; t++) {
        const age = age0 + t, year = year0 + t;
        const workShare = Math.min(1, Math.max(0, retireAge - age));
        const retired = workShare < 1;
        const work = inp.work_income * workShare;
        const ss = age >= claim ? ssAnnual : 0;
        let mortgageAdj = 0;
        if (inp.mortgage > 0) {
          mortgageAdj = inp.mortgage_end && year > inp.mortgage_end ? inp.mortgage : inp.mortgage * (1 - 1 / Math.pow(1 + infl, t));
        }
        let spend = (inp.spending * (retired ? 1 + inp.retire_spend_change / 100 : 1) + inp.one_offs) * scale
          + (retired && age < 65 ? inp.health_pre65 : 0) - mortgageAdj;
        const rmd = age >= RMD_START && pre > 0 ? pre / (RMD[Math.min(100, Math.floor(age))] || 6.4) : 0;
        pre -= rmd;
        const base = {work, ss, pre: rmd, gains: 0};
        const baseTax = tax(base, st);
        let need = spend - (work + ss + rmd - baseTax);
        if (need < 0) { tx += -need; need = 0; }  // surplus gets invested
        const pen = age < 59.5 ? 0.10 : 0;

        const c = Math.min(cash, need); cash -= c; need -= c;
        if (need > 0 && tx > 0) {
          const drag = gs * (LTCG_RATE + st);
          const w = Math.min(need / (1 - drag), tx);
          tx -= w; need -= w * (1 - drag);
        }
        if (need > 0.5 && pre > 0) {
          const net = W => W - (tax({...base, pre: rmd + W}, st) - baseTax) - pen * W;
          let W = need;
          for (let k = 0; k < 6; k++) { const n = net(W); if (Math.abs(n - need) < 1) break; W += (need - n) / 0.6; }
          W = Math.min(W, pre);
          pre -= W; need -= net(W);
          if (pen > 0 && W > 0) penalized = true;
        }
        if (need > 0.5 && roth > 0) {
          const w = Math.min(need / (1 - pen), roth);
          roth -= w; need -= w * (1 - pen);
          if (pen > 0 && w > 0) penalized = true;
        }
        if (need > 0.5) {
          failed = true; failAges.push(age);
          if (totals) for (let k = t + 1; k <= years; k++) totals[k][r] = 0;
          break;
        }
        const g = 1 + returnOf(inp, z.z, (r * z.years + t) * 2);
        tx *= g; pre *= g; roth *= g;  // cash earns about inflation: flat in today's dollars
        if (totals) totals[t + 1][r] = cash + tx + pre + roth;
      }
      if (!failed) ok++;
      if (penalized) penaltyRuns++;
    }
    const out = {success: ok / runs, years, startAge: age0, penaltyShare: penaltyRuns / runs,
                 failAgeMedian: failAges.length ? failAges.sort((a, b) => a - b)[Math.floor(failAges.length / 2)] : null};
    if (totals) {
      const pct = (arr, q) => { const s = Array.from(arr).sort((a, b) => a - b); return s[Math.min(s.length - 1, Math.floor(q * s.length))]; };
      out.paths = {p10: totals.map(a => pct(a, 0.1)), p50: totals.map(a => pct(a, 0.5)), p90: totals.map(a => pct(a, 0.9))};
    }
    return out;
  }

  /** Largest yearly spending (baseline + one-offs, today's dollars) that meets the success target. */
  function sustainable(inp, bal, z, opts) {
    const target = inp.success_target / 100;
    let lo = 0, hi = 4;
    for (let i = 0; i < 14; i++) {
      const mid = (lo + hi) / 2;
      if (simulate(inp, bal, z, {...opts, scale: mid}).success >= target) lo = mid; else hi = mid;
    }
    return lo * (inp.spending + inp.one_offs);
  }

  return {simulate, sustainable, shocks, tax, ageOn, SS_FACTOR};
})();

if (typeof module !== "undefined") module.exports = Engine;

// ------------------------------------------------------------------------------------- page
if (typeof document !== "undefined") (() => {
  const data = JSON.parse(document.getElementById("plan-data").textContent);
  const inp = {...data.inputs};
  const bal = data.balances;
  const MAIN_RUNS = 2000, TABLE_RUNS = 400;
  const age0 = Engine.ageOn(inp.birth, new Date());
  const maxYears = Math.ceil(110 - Math.min(age0, 50));
  const z = Engine.shocks(MAIN_RUNS, maxYears);
  const css = getComputedStyle(document.documentElement);
  const v = n => css.getPropertyValue(n).trim();
  const money = x => (x < 0 ? "-$" : "$") + Math.abs(Math.round(x)).toLocaleString();
  const short = x => { const a = Math.abs(x); return a >= 1e6 ? "$" + (a / 1e6).toFixed(a >= 1e8 ? 0 : 1) + "M" : a >= 1e3 ? "$" + Math.round(a / 1e3) + "k" : "$" + Math.round(a); };
  const pct = x => Math.round(x * 100) + "%";
  const $ = id => document.getElementById(id);

  // Bind every [data-key] control to inp; numbers stay numbers.
  const controls = document.querySelectorAll("[data-key]");
  for (const el of controls) {
    const k = el.dataset.key;
    el.value = inp[k] ?? "";
    const out = document.querySelector(`[data-out="${k}"]`);
    const show = () => { if (out) out.textContent = el.dataset.fmt === "money" ? money(+el.value) : el.value + (el.dataset.unit || ""); };
    show();
    el.addEventListener("input", () => {
      inp[k] = el.type === "month" || el.type === "text" ? el.value : (el.value === "" ? null : +el.value);
      show(); schedule();
    });
  }

  let chart;
  function draw(res) {
    const ages = Array.from({length: res.years + 1}, (_, i) => Math.round(res.startAge + i));
    const ds = [
      {label: "Bad luck (10th percentile)", data: res.paths.p10, borderColor: v("--series-2"), borderWidth: 2, borderDash: [5, 4], pointRadius: 0, fill: false},
      {label: "Typical (median)", data: res.paths.p50, borderColor: v("--series-1"), borderWidth: 2, pointRadius: 0, fill: false},
      {label: "Good luck (90th percentile)", data: res.paths.p90, borderColor: v("--series-1"), borderWidth: 1, borderDash: [2, 3], pointRadius: 0, fill: false},
    ];
    if (chart) { chart.data.labels = ages; chart.data.datasets.forEach((d, i) => d.data = ds[i].data); chart.update("none"); return; }
    chart = new Chart($("proj"), {
      type: "line", data: {labels: ages, datasets: ds},
      options: {
        maintainAspectRatio: false, animation: false, interaction: {mode: "index", intersect: false},
        plugins: {legend: {display: false}, tooltip: {callbacks: {title: it => "Age " + it[0].label, label: c => ` ${c.dataset.label.split(" (")[0]}: ${money(c.raw)}`}},
        },
        scales: {
          x: {grid: {display: false}, border: {color: v("--line")}, ticks: {color: v("--muted"), maxTicksLimit: 10, maxRotation: 0}},
          y: {beginAtZero: true, grid: {color: v("--grid")}, border: {display: false}, ticks: {color: v("--muted"), callback: short, maxTicksLimit: 6}},
        },
      },
    });
  }

  let tableTimer, saveTimer, summary = {};
  let generation = 0;
  async function computeTable() {
    const gen = ++generation;
    const rows = [];
    const first = Math.max(Math.ceil(age0), 50);
    const body = $("ages");
    body.innerHTML = "";
    for (let a = first; a <= 70; a++) {
      await new Promise(r => setTimeout(r));  // yield so sliders stay responsive
      if (gen !== generation) return;          // inputs changed; a newer table is coming
      const r = Engine.simulate(inp, bal, z, {runs: MAIN_RUNS, retireAge: a});  // same runs as the tiles, so they agree
      const can = Engine.sustainable(inp, bal, z, {runs: TABLE_RUNS, retireAge: a});
      rows.push({age: a, success: +r.success.toFixed(3), sustainable_spending: Math.round(can)});
      const tr = document.createElement("tr");
      if (a === Math.round(inp.retire_age)) tr.className = "on";
      const cls = r.success >= inp.success_target / 100 ? "ok" : r.success >= 0.75 ? "mid" : "low";
      tr.innerHTML = `<td>${a}</td><td class="num"><span class="meter" aria-hidden="true"><i style="width:${r.success * 100}%" class="${cls}"></i></span>${pct(r.success)}</td><td class="num">${money(can)}</td>`;
      tr.title = "Click to plan for retiring at " + a;
      tr.addEventListener("click", () => { const el = document.querySelector('[data-key="retire_age"]'); el.value = a; el.dispatchEvent(new Event("input")); });
      body.appendChild(tr);
    }
    summary.by_retirement_age = rows;
    save();
  }

  function compute() {
    const res = Engine.simulate(inp, bal, z, {runs: MAIN_RUNS, keepPaths: true});
    const retireIdx = Math.max(0, Math.round(inp.retire_age - res.startAge));
    const can = Engine.sustainable(inp, bal, z, {runs: TABLE_RUNS});
    $("t-success").textContent = pct(res.success);
    $("t-success").parentElement.className = "tile " + (res.success >= inp.success_target / 100 ? "good" : res.success >= 0.75 ? "" : "bad");
    $("t-success-sub").textContent = `money lasts to ${inp.end_age} in ${Math.round(res.success * MAIN_RUNS).toLocaleString()} of ${MAIN_RUNS.toLocaleString()} scenarios`;
    $("t-can").textContent = money(can);
    $("t-can-sub").textContent = `a year, vs. ${money(inp.spending + inp.one_offs)} planned (${inp.success_target}% confidence)`;
    $("t-at").textContent = money(res.paths.p50[Math.min(retireIdx, res.years)]);
    $("t-at-sub").textContent = `typical balance at ${Math.round(inp.retire_age)} (bad luck: ${money(res.paths.p10[Math.min(retireIdx, res.years)])})`;
    $("t-end").textContent = money(res.paths.p50[res.years]);
    $("t-end-sub").textContent = `typical amount left at ${inp.end_age}` + (res.failAgeMedian
      ? `; in the ${pct(1 - res.success)} of scenarios that run out, typically around age ${Math.round(res.failAgeMedian)}` : "");
    const notes = [];
    if (res.penaltyShare > 0.05) notes.push(`In ${pct(res.penaltyShare)} of scenarios, regular accounts run out before 59½ and the plan draws on retirement accounts early. It assumes a 10% penalty on those withdrawals; there are penalty-free routes (the 401(k) "rule of 55", 72(t) payments, Roth contributions) worth asking a planner about.`);
    if (inp.work_income > 0 && inp.spending + inp.one_offs > inp.work_income * 0.7 && age0 < inp.retire_age) notes.push(`While working, spending is more than your after-tax income, so savings are being drawn down before retirement too.`);
    $("notes").innerHTML = notes.map(n => `<p>${n}</p>`).join("");
    $("table-body").innerHTML = res.paths.p50.map((m, i) => i % 5 === 0 || i === res.years ? `<tr><td>${Math.round(res.startAge + i)}</td><td class="num">${money(res.paths.p10[i])}</td><td class="num">${money(m)}</td><td class="num">${money(res.paths.p90[i])}</td></tr>` : "").join("");
    draw(res);
    summary = {retire_age: inp.retire_age, success: +res.success.toFixed(3), sustainable_spending: Math.round(can),
               planned_spending: inp.spending + inp.one_offs, median_at_retirement: Math.round(res.paths.p50[Math.min(retireIdx, res.years)]),
               p10_at_retirement: Math.round(res.paths.p10[Math.min(retireIdx, res.years)]),
               median_at_end: Math.round(res.paths.p50[res.years]), runs_out_age_median: res.failAgeMedian && Math.round(res.failAgeMedian),
               early_withdrawal_share: +res.penaltyShare.toFixed(3)};
    clearTimeout(tableTimer);
    tableTimer = setTimeout(computeTable, 250);
  }

  function save() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => fetch("/retirement/save", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({inputs: inp, summary})}).then(r => { $("saved").textContent = r.ok ? "Saved" : "Couldn't save"; }), 800);
  }

  let timer;
  function schedule() { clearTimeout(timer); $("saved").textContent = ""; timer = setTimeout(() => { compute(); save(); }, 60); }

  document.getElementById("reset-spending").addEventListener("click", e => {
    e.preventDefault();
    for (const [k, val] of [["spending", data.baseline.baseline_annual], ["one_offs", data.baseline.one_offs_annual]]) {
      const el = document.querySelector(`[data-key="${k}"]`); el.value = val; el.dispatchEvent(new Event("input"));
    }
  });
  compute();
})();
