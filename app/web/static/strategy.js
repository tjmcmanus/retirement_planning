// Strategy page (Alpine.js + Plotly + Tabulator). No build step, no network except /api.

async function getJSON(url) {
  const r = await fetch(url);
  if (!r.ok) {
    let detail = r.statusText;
    try { detail = (await r.json()).detail || detail; } catch (_) { /* not JSON */ }
    throw new Error(`${r.status}: ${detail}`);
  }
  return r.json();
}

// Plotly/Tabulator measure their container when created. Inside a hidden panel
// it comes out at default size. Re-lay-out whenever the container's real size changes.
function refitOnResize(el, refit) {
  if (!el) return;
  new ResizeObserver(() => { if (el.offsetWidth > 0) refit(); }).observe(el);
}

function fmt$(v) {
  if (v == null) return "—";
  return "$" + Number(v).toLocaleString("en-US", { maximumFractionDigits: 0 });
}

function strategyPage() {
  return {
    // ── top-level state ───────────────────────────────────────────
    loading: true,
    err: null,
    activeTab: "plan",
    tabs: [
      { id: "plan",                 label: "📋 Long-Term Plan" },
      { id: "select_tax_strategy",  label: "🎯 Select a Tax Strategy" },
      { id: "monthly",              label: "📅 Monthly Plan" },
      { id: "buckets",              label: "🪣 Bucket Strategy" },
      { id: "tax",                  label: "💰 Tax Analytics" },
      { id: "incexp",               label: "📊 Income & Expenses" },
    ],

    // ── Recommendation Engine state ───────────────────────────────
    rec: {
      modalOpen: false,
      loading: false,
      error: null,
      goals: { current_stage: "", goals: [] },
      selectedGoal: null,
      horizonYears: 20,
      result: null,
      applying: false,
      applyMsg: "",
    },

    selectedWithdrawalStrategyIdx: 1, // Default viewing "Taxable, Tax-Deferred, Tax-Free"
    selectedRothStrategyIdx: 4,       // Default viewing "Roth Conversions to fill 22% Brkt"
    taxStrategyViewMode: "what_if",   // "what_if" or "compared_to"
    applyingWithdrawalStrategy: false,
    withdrawalStrategyAppliedMsg: "",
    applyingRothStrategy: false,
    rothStrategyAppliedMsg: "",

    // Backward-compat aliases
    selectedTaxStrategyIdx: 11,
    applyingStrategy: false,
    strategyAppliedMsg: "",

    config: null,     // active /api/config response

    // ── per-section state ─────────────────────────────────────────
    strategy: null,   // main /api/strategy response
    timeline: { loading: false, error: null, events: null },
    timelineCategories: [
      { id: "ss",       label: "Social Security",  color: "#3b82d4" },
      { id: "medicare", label: "Medicare",         color: "#4ecdc4" },
      { id: "rmd",      label: "RMDs",             color: "#f38181" },
      { id: "roth",     label: "Roth Conversions", color: "#aa96da" },
    ],
    timelineFilter: ["ss", "medicare", "rmd"],  // Roth conversions off by default
    flow:     { loading: false, error: null, data: null },
    monthly:  { loading: false, error: null, data: null },
    buckets:  { loading: false, error: null, data: null },
    tax:      { loading: false, error: null, data: null },
    incexp:   { loading: false, error: null, data: null },

    decisions: { loading: false, error: null, data: null },
    decisionYear: null,

    flowYear: null,
    flowYears: [],
    monthlyYear: null,
    monthlyYears: [],

    activeTaxTab: "overview",
    taxTabs: [
      { id: "overview",  label: "Tax Burden" },
      { id: "income",    label: "Income Sources" },
      { id: "rates",     label: "Effective Rates" },
      { id: "insights",  label: "Insights" },
    ],

    // ── entry point ───────────────────────────────────────────────
    async load() {
      try {
        const [stratData, cfgData] = await Promise.all([
          getJSON("/api/strategy"),
          getJSON("/api/config")
        ]);
        this.strategy = stratData;
        this.config = cfgData;

        // Set initial year selectors before revealing the UI
        const years = this.strategy.strategy.map(r => r["Year"]);
        this.flowYears = years;
        this.monthlyYears = years;
        this.flowYear = years[0];
        this.monthlyYear = years[0];

        // Initialize active selections from configuration
        const wStrats = this.getWithdrawalStrategies();
        const activeWIdx = wStrats.findIndex(s => s.used_in_plan);
        if (activeWIdx >= 0) this.selectedWithdrawalStrategyIdx = activeWIdx;

        const rStrats = this.getRothStrategies();
        const activeRIdx = rStrats.findIndex(s => s.used_in_plan);
        if (activeRIdx >= 0) this.selectedRothStrategyIdx = activeRIdx;

        this.err = null;
      } catch (e) {
        this.err = "Could not load strategy: " + e.message;
      } finally {
        this.loading = false;
      }

      // x-if="!loading" stamps the DOM on the next tick — wait for it before
      // calling getElementById, otherwise the containers don't exist yet.
      await this.$nextTick();
      this.drawStrategyTable();

      // Kick off all secondary sections in parallel — errors are scoped per-section
      this.loadTimeline();
      this.loadMoneyFlow();
      this.loadMonthly();
      this.loadBuckets();
      this.loadTax();
      this.loadIncExp();
    },

    // ── Projected balances chart (used on both Long-Term Plan and Income Sources) ──
    drawBalancesChart() {
      // Prefer tax.data.balances (flat arrays), fall back to strategy.balances (records)
      let years, vals;
      const el = document.getElementById("chart-balances");
      if (!el) return;

      if (this.tax.data && this.tax.data.balances) {
        const b = this.tax.data.balances;
        years = b.years;
        vals = [
          { name: "Cash",        data: b.cash,        color: "#64b5f6" },
          { name: "Taxable",     data: b.taxable,     color: "#ffb74d" },
          { name: "Traditional", data: b.traditional, color: "#ef9a9a" },
          { name: "Roth",        data: b.roth,        color: "#a5d6a7" },
          { name: "DAF",         data: b.daf,         color: "#ce93d8" },
        ];
      } else {
        const s = this.strategy;
        years = s.balances.map(r => r["Year"]);
        vals = [
          { name: "Cash",        data: s.balances.map(r => r["Cash Balance"]        || 0), color: "#64b5f6" },
          { name: "Taxable",     data: s.balances.map(r => r["Taxable Balance"]     || 0), color: "#ffb74d" },
          { name: "Traditional", data: s.balances.map(r => r["Traditional Balance"] || 0), color: "#ef9a9a" },
          { name: "Roth",        data: s.balances.map(r => r["Roth Balance"]        || 0), color: "#a5d6a7" },
          { name: "DAF",         data: s.balances.map(r => r["DAF Balance"]         || 0), color: "#ce93d8" },
        ];
      }

      Plotly.newPlot(el,
        vals.map(v => ({
          type: "scatter", mode: "lines", stackgroup: "one", name: v.name,
          x: years, y: v.data,
          line: { color: v.color },
          hovertemplate: "%{x}<br>" + v.name + ": $%{y:,.0f}<extra></extra>",
        })), {
          title: "Projected Account Balances", height: 380,
          margin: { t: 50, l: 70, r: 10, b: 40 },
          yaxis: { tickformat: "$,.0f" },
          legend: { orientation: "h", y: -0.18 },
        }, { responsive: true, displaylogo: false });
      refitOnResize(el, () => Plotly.Plots.resize(el));
    },

    // ── Year-by-year detail table ─────────────────────────────────
    drawStrategyTable() {
      const el = document.getElementById("table-strategy");
      if (!el) return;
      // Display titles; the field names stay as the engine emits them.
      const COLUMN_TITLES = {
        "Trad→\nCash": "Traditional Distribution",
        "Trad→\nRoth": "Roth Conversion",
        "DAF Contribution": "DAF",
      };
      // Narrow columns whose headers wrap onto two lines.
      const COLUMN_WIDTHS = {
        "Trad→\nCash": 110, "Trad→\nRoth": 110, "Healthcare Cost": 100,
      };
      const s = this.strategy;
      // Show a curated subset of columns to keep the table manageable
      const show = ["Year","Age","Stage","Wages","SS Benefits","Trad→\nCash","Trad→\nRoth",
                    "RMD","Expenses","Healthcare Cost","DAF Contribution","Federal Tax","State Tax",
                    "AGI","Total Portfolio"];
      const cols = show.filter(c => s.columns.includes(c));
      // "Traditional Distribution" is everything taken out of Traditional for spending
      // and for the pre-fund (Trad→Brokerage), so the column matches the taxed amount.
      const rows = s.strategy.map(r => ({
        ...r,
        "Trad→\nCash": (r["Trad→\nCash"] || 0) + (r["Trad→\nBrok"] || 0),
      }));
      const table = new Tabulator(el, {
        data: rows, layout: "fitDataStretch", height: 380, frozenColumns: 1,
        headerWordWrap: true,
        columns: cols.map(c => ({
          title: COLUMN_TITLES[c] || c.replace(/\n/g, " "), field: c,
          ...(COLUMN_WIDTHS[c] ? { width: COLUMN_WIDTHS[c] } : {}),
          hozAlign: (c === "Year" || c === "Age" || c === "Stage") ? "left" : "right",
          formatter: cell => {
            const v = cell.getValue();
            if (v == null) return "—";
            if (c === "Year" || c === "Age" || c === "Stage") return String(v);
            if (typeof v === "number")
              return v.toLocaleString("en-US", { maximumFractionDigits: 0 });
            return v;
          },
        })),
      });
      table.on("rowClick", (_e, row) => {
        this.decisionYear = row.getData()["Year"];
        this.loadDecisions();
      });
      refitOnResize(el, () => table.redraw(true));
    },

    // ── Why these numbers (engine decision log) ───────────────────
    async loadDecisions() {
      if (!this.decisionYear) { this.decisions.data = null; return; }
      this.decisions.loading = true;
      this.decisions.error = null;
      try {
        this.decisions.data = await getJSON(`/api/strategy/decisions?year=${this.decisionYear}`);
      } catch (e) {
        this.decisions.data = null;
        this.decisions.error = "Decisions: " + e.message;
      } finally {
        this.decisions.loading = false;
      }
    },

    decisionCategoryLabel(cat) {
      const labels = {
        stage_info: "Stage", tax_strategy: "Tax strategy", roth_conversion: "Roth conversion",
        aca_decisions: "ACA / healthcare", irmaa_decisions: "IRMAA", cash_replenishment: "Cash",
        brokerage_replenishment: "Brokerage", contribution_decisions: "Contributions",
        rmd_decisions: "RMDs", ltcg_decisions: "Capital gains", ss_decisions: "Social Security",
        daf_decisions: "Donor Advised Fund",
      };
      return labels[cat] || cat;
    },

    decisionValues(values) {
      return Object.entries(values).map(([k, v]) => {
        let shown = v;
        if (typeof v === "number") {
          // Rates are stored as fractions; show them as percentages. Everything else is a dollar/count figure.
          shown = /rate|betr|ratio|pct|bracket/i.test(k) && Math.abs(v) <= 1
            ? (v * 100).toFixed(2) + "%"
            : v.toLocaleString("en-US", { maximumFractionDigits: Number.isInteger(v) ? 0 : 2 });
        } else if (v !== null && typeof v === "object") {
          shown = JSON.stringify(v);
        }
        return `${k.replace(/_/g, " ")}: ${shown}`;
      }).join("  ·  ");
    },

    // ── Timeline ──────────────────────────────────────────────────
    async loadTimeline() {
      this.timeline.loading = true;
      try {
        const d = await getJSON("/api/strategy/timeline");
        this.timeline.events = d.events;
        this.$nextTick(() => this.drawTimeline(d.events));
      } catch (e) {
        this.timeline.error = "Timeline: " + e.message;
      } finally {
        this.timeline.loading = false;
      }
    },

    toggleTimelineCategory(id) {
      const i = this.timelineFilter.indexOf(id);
      if (i >= 0) this.timelineFilter.splice(i, 1);
      else this.timelineFilter.push(id);
      this.drawTimeline(this.timeline.events);
    },

    drawTimeline(allEvents) {
      const wrap = document.getElementById("timeline-container");
      if (!wrap) return;
      wrap.innerHTML = "";
      const events = (allEvents || []).filter(e => this.timelineFilter.includes(e.category));
      if (!events.length) return;

      const years = events.map(e => e.year);
      const minY = Math.min(...years) - 1;
      const maxY = Math.max(...years) + 1;
      const span = maxY - minY || 1;

      // Horizontal position (2.5 % – 97.5 %)
      const pos = y => 2.5 + ((y - minY) / span) * 95;

      const catColor = {
        ss:       "#3b82d4",
        medicare: "#4ecdc4",
        rmd:      "#f38181",
        roth:     "#aa96da",
      };

      // Add baseline
      const line = document.createElement("div");
      line.className = "timeline-line";
      wrap.appendChild(line);

      // Add year tick marks
      for (let y = minY + 1; y <= maxY; y++) {
        const tick = document.createElement("div");
        tick.style.cssText =
          `position:absolute;left:${pos(y)}%;top:50%;transform:translate(-50%,0);` +
          `font-size:.65rem;color:#999;text-align:center;`;
        tick.innerHTML = `<div style="width:1px;height:10px;background:#ccc;margin:0 auto"></div>${y}`;
        wrap.appendChild(tick);
      }

      // Group events by year so we can alternate above/below
      const byYear = {};
      events.forEach(e => { (byYear[e.year] = byYear[e.year] || []).push(e); });

      let globalIdx = 0;
      Object.entries(byYear).forEach(([yr, evts]) => {
        evts.forEach((evt, i) => {
          const above = (globalIdx % 2 === 0);
          globalIdx++;

          const el = document.createElement("div");
          el.className = "timeline-event";
          el.style.left = pos(parseInt(yr)) + "%";

          const color = catColor[evt.category] || "#888";
          el.innerHTML =
            `<div class="dot" style="background:${color}"></div>` +
            `<div class="evt-label ${above ? "evt-above" : "evt-below"}">` +
            `<div class="title">${evt.event}</div>` +
            `<div class="year">${evt.year}</div>` +
            `<div class="detail">${evt.details}</div>` +
            `</div>`;
          wrap.appendChild(el);
        });
      });
    },

    // ── Money Flow (Sankey) ───────────────────────────────────────
    async loadMoneyFlow() {
      if (!this.flowYear) return;
      this.flow.loading = true;
      this.flow.error = null;
      try {
        const d = await getJSON(`/api/strategy/money-flow?year=${this.flowYear}`);
        this.flow.data = d;
        this.$nextTick(() => this.drawSankey(d));
      } catch (e) {
        this.flow.error = "Money flow: " + e.message;
      } finally {
        this.flow.loading = false;
      }
    },

    drawSankey(d) {
      const el = document.getElementById("chart-sankey");
      if (!el || !d.labels.length) return;

      // Node base colors (rgb only — opacity applied separately for links)
      const _nodeRGB = {
        "Wages/Salary":           "31,119,180",
        "Social Security":        "23,190,207",
        "Traditional IRA/401(k)": "214,39,40",
        "Roth IRA/401(k)":        "148,103,189",
        "Brokerage":              "255,187,120",
        "Cash/Spending":          "152,223,138",
        "Living Expenses":        "31,119,180",
        "Healthcare":             "255,127,14",
        "Federal Tax":            "188,189,34",
        "State Tax":              "23,190,207",
        "Payroll Taxes":          "227,119,194",
        "Roth Conversion":        "148,103,189",
        "DAF (Charitable)":       "140,86,75",
      };
      const _rgb = l => _nodeRGB[l] || "180,180,180";
      const nodeColors = d.labels.map(l => `rgba(${_rgb(l)},.85)`);
      // Each link inherits its source node's color at reduced opacity
      const linkColors = d.sources.map(si => `rgba(${_rgb(d.labels[si])},.35)`);

      Plotly.react(el, [{
        type: "sankey",
        node: {
          pad: 20, thickness: 25,
          line: { color: "black", width: .5 },
          label: d.labels, color: nodeColors,
          hovertemplate: "%{label}<br>Total: $%{value:,.0f}<extra></extra>",
        },
        link: {
          source: d.sources, target: d.targets, value: d.values,
          color: linkColors,
          hovertemplate: "%{source.label} → %{target.label}<br>$%{value:,.0f}<extra></extra>",
        },
      }], {
        title: `Money Flow — ${d.year}`,
        height: 420, margin: { t: 50, l: 10, r: 10, b: 20 },
      }, { responsive: true, displaylogo: false });
      refitOnResize(el, () => Plotly.Plots.resize(el));
    },

    // ── Monthly plan ──────────────────────────────────────────────
    async loadMonthly() {
      if (!this.monthlyYear) return;
      this.monthly.loading = true;
      this.monthly.error = null;
      try {
        this.monthly.data = await getJSON(`/api/strategy/monthly-plan?year=${this.monthlyYear}`);
      } catch (e) {
        this.monthly.error = "Monthly plan: " + e.message;
      } finally {
        this.monthly.loading = false;
      }
    },

    // ── Bucket Strategy ───────────────────────────────────────────
    async loadBuckets() {
      this.buckets.loading = true;
      try {
        this.buckets.data = await getJSON("/api/strategy/buckets");
        if (this.buckets.data.enabled) {
          this.$nextTick(() => {
            this.drawBucketsChart();
            this.drawBucketsTable();
          });
        }
      } catch (e) {
        this.buckets.error = "Buckets: " + e.message;
      } finally {
        this.buckets.loading = false;
      }
    },

    bucketCards() {
      const d = this.buckets.data;
      if (!d || !d.enabled) return [];
      return [
        { label: "🛡️ Bucket 1 — Safety",     value: d.bucket1.value, target: d.bucket1.target, pct: d.bucket1.pct, drift: d.bucket1.drift },
        { label: "🔄 Bucket 2 — Transition",  value: d.bucket2.value, target: d.bucket2.target, pct: d.bucket2.pct, drift: d.bucket2.drift },
        { label: "🚀 Bucket 3 — Growth",      value: d.bucket3.value, target: d.bucket3.target, pct: d.bucket3.pct, drift: d.bucket3.drift },
      ];
    },

    driftClass(drift) {
      const abs = Math.abs(drift);
      return abs < 5 ? "drift-ok" : abs < 15 ? "drift-warn" : "drift-bad";
    },

    drawBucketsChart() {
      const d = this.buckets.data;
      const el = document.getElementById("chart-buckets");
      if (!el || !d.enabled) return;
      const labels = ["Bucket 1<br>Safety", "Bucket 2<br>Transition", "Bucket 3<br>Growth"];
      Plotly.newPlot(el, [
        { type: "bar", name: "Current", x: labels,
          y: [d.bucket1.value, d.bucket2.value, d.bucket3.value],
          marker: { color: "#3b82d4" } },
        { type: "bar", name: "Target", x: labels,
          y: [d.bucket1.target, d.bucket2.target, d.bucket3.target],
          marker: { color: "#e5e7eb" } },
      ], {
        barmode: "group", title: "Current vs Target Allocation",
        height: 320, yaxis: { tickformat: "$,.0f" },
        margin: { t: 50, l: 70, r: 10, b: 60 }, legend: { orientation: "h", y: -0.2 },
      }, { responsive: true, displaylogo: false });
      refitOnResize(el, () => Plotly.Plots.resize(el));
    },

    drawBucketsTable() {
      const el = document.getElementById("table-buckets");
      if (!el) return;
      const d = this.buckets.data;
      if (!d.enabled || !d.holdings.length) return;
      const bucketLabel = {
        bucket_1_safety:     "Bucket 1 — Safety",
        bucket_2_transition: "Bucket 2 — Transition",
        bucket_3_growth:     "Bucket 3 — Growth",
      };
      new Tabulator(el, {
        data: d.holdings.map(h => ({
          ...h,
          bucket_label: bucketLabel[h.bucket] || h.bucket,
          value_fmt: fmt$(h.value),
        })),
        layout: "fitDataStretch", height: 280,
        columns: [
          { title: "Symbol",     field: "symbol",       width: 100 },
          { title: "Name",       field: "name",         minWidth: 160 },
          { title: "Bucket",     field: "bucket_label", minWidth: 160 },
          { title: "Asset Class",field: "asset_class",  width: 120 },
          { title: "Value",      field: "value_fmt",    hozAlign: "right", width: 130 },
        ],
      });
    },

    // ── Tax Analytics ─────────────────────────────────────────────
    async loadTax() {
      this.tax.loading = true;
      try {
        this.tax.data = await getJSON("/api/strategy/tax-analytics");
        this.$nextTick(() => this.drawTaxCharts());
      } catch (e) {
        this.tax.error = "Tax analytics: " + e.message;
      } finally {
        this.tax.loading = false;
      }
    },

    drawTaxCharts() {
      const d = this.tax.data;
      if (!d) return;
      const years = d.years.map(r => r.year);

      // ── Tax Burden sub-tab ──────────────────────────────────────
      const burdenEl = document.getElementById("chart-tax-burden");
      if (burdenEl) {
        Plotly.newPlot(burdenEl, [
          { type: "bar", name: "Federal Income Tax", x: years, y: d.years.map(r => r.federal_income_tax), marker: { color: "#ef4444" } },
          { type: "bar", name: "LT Capital Gains",   x: years, y: d.years.map(r => r.federal_ltcg_tax),   marker: { color: "#f59e0b" } },
          { type: "bar", name: "State Tax",          x: years, y: d.years.map(r => r.state_tax),          marker: { color: "#f97316" } },
          { type: "bar", name: "IRMAA",              x: years, y: d.years.map(r => r.irmaa),              marker: { color: "#a855f7" } },
          { type: "bar", name: "Payroll FICA",       x: years, y: d.years.map(r => r.payroll),            marker: { color: "#3b82f6" } },
        ], {
          barmode: "stack", title: "Annual Tax Burden by Type",
          height: 380, yaxis: { tickformat: "$,.0f" }, xaxis: { title: "Year" },
          margin: { t: 50, l: 80, r: 10, b: 50 }, legend: { orientation: "h", y: -0.2 },
        }, { responsive: true, displaylogo: false });
        refitOnResize(burdenEl, () => Plotly.Plots.resize(burdenEl));
      }

      // ── Income Sources sub-tab ──────────────────────────────────
      // Chart 1: stacked bar — Annual Income by Source
      const incBarEl = document.getElementById("chart-income-by-source");
      if (incBarEl) {
        const incSeries = [
          { key: "wages",       name: "Wages",                   color: "#22c55e" },
          { key: "ss_benefits", name: "Social Security",         color: "#2dd4bf" },
          { key: "trad_cash",   name: "Traditional Withdrawals", color: "#ef4444" },
          { key: "roth_cash",   name: "Roth Withdrawals",        color: "#a855f7" },
          { key: "brok_cash",   name: "Brokerage Withdrawals",   color: "#f59e0b" },
          { key: "rmd",         name: "RMDs",                    color: "#ec4899" },
        ].filter(s => d.years.some(r => r[s.key] > 0));
        Plotly.newPlot(incBarEl,
          incSeries.map(s => ({
            type: "bar", name: s.name,
            x: years, y: d.years.map(r => r[s.key] || 0),
            marker: { color: s.color },
            hovertemplate: "%{x}<br>" + s.name + ": $%{y:,.0f}<extra></extra>",
          })), {
            barmode: "stack", title: "Annual Income by Source",
            height: 380, yaxis: { title: "Income Amount ($)", tickformat: "$,.0f" }, xaxis: { title: "Year" },
            margin: { t: 50, l: 90, r: 10, b: 50 }, legend: { orientation: "h", y: -0.22 },
          }, { responsive: true, displaylogo: false });
        refitOnResize(incBarEl, () => Plotly.Plots.resize(incBarEl));
      }

      // Chart 2: donut — Income Source Distribution (average composition)
      const incDonutEl = document.getElementById("chart-income-donut");
      if (incDonutEl) {
        const src = d.income_sources;
        const filtered = Object.entries(src).filter(([, v]) => v > 0);
        const donutColors = {
          "Wages":                   "#22c55e",
          "Social Security":         "#2dd4bf",
          "Traditional Withdrawals": "#ef4444",
          "Roth Conversions":        "#a855f7",
          "Roth Withdrawals":        "#8b5cf6",
          "Brokerage Withdrawals":   "#f59e0b",
          "RMDs":                    "#ec4899",
        };
        Plotly.newPlot(incDonutEl, [{
          type: "pie",
          labels: filtered.map(([k]) => k),
          values: filtered.map(([, v]) => v),
          hole: .38,
          marker: { colors: filtered.map(([k]) => donutColors[k] || "#aaa") },
          textinfo: "label+percent",
          hovertemplate: "%{label}<br>$%{value:,.0f}<br>%{percent}<extra></extra>",
        }], {
          title: "Income Source Distribution",
          height: 360,
          margin: { t: 50, l: 20, r: 20, b: 60 },
          showlegend: true, legend: { orientation: "h", y: -0.18 },
        }, { responsive: true, displaylogo: false });
        refitOnResize(incDonutEl, () => Plotly.Plots.resize(incDonutEl));
      }

      // Chart 3: projected balances (moved here from Long-Term Plan)
      this.drawBalancesChart();

      // ── Effective Rates sub-tab ─────────────────────────────────
      const rateEl = document.getElementById("chart-tax-rates");
      if (rateEl) {
        Plotly.newPlot(rateEl, [
          {
            type: "scatter", mode: "lines+markers", name: "Fed + FICA",
            x: years, y: d.years.map(r => r.rate_fed_fica),
            line: { color: "#ef4444", width: 2 },
            hovertemplate: "Year %{x}<br>Fed + FICA: %{y:.1f}%<extra></extra>",
          },
          {
            type: "scatter", mode: "lines+markers", name: "Fed + State",
            x: years, y: d.years.map(r => r.rate_fed_state),
            line: { color: "#f97316", width: 2, dash: "dot" },
            hovertemplate: "Year %{x}<br>Fed + State: %{y:.1f}%<extra></extra>",
          },
          {
            type: "scatter", mode: "lines+markers", name: "Fed + State + IRMAA",
            x: years, y: d.years.map(r => r.rate_fed_state_irmaa),
            line: { color: "#3b82d4", width: 2, dash: "dash" },
            hovertemplate: "Year %{x}<br>Fed + State + IRMAA: %{y:.1f}%<extra></extra>",
          },
        ], {
          title: "Effective Tax Rates by Year", height: 340,
          xaxis: { title: "Year" }, yaxis: { title: "Rate (%)", ticksuffix: "%" },
          margin: { t: 50, l: 60, r: 10, b: 70 },
          legend: { orientation: "h", y: -0.25 },
        }, { responsive: true, displaylogo: false });
        refitOnResize(rateEl, () => Plotly.Plots.resize(rateEl));
      }
    },

    taxInsights() {
      const d = this.tax.data;
      if (!d) return [];
      const ins = [];
      const s = d.summary;
      if (s.total_irmaa > 0)
        ins.push(`💊 IRMAA Impact: ${fmt$(s.total_irmaa)} in Medicare surcharges. Consider managing MAGI to avoid IRMAA brackets.`);
      if (s.avg_fed_state_irmaa > 20)
        ins.push(`⚠️ High average effective tax rate (${s.avg_fed_state_irmaa.toFixed(1)}%). Review Roth conversion timing to spread tax burden.`);
      const lowIRMAA = d.years.filter(r => r.irmaa === 0 && r.roth_conversion < 10_000 && r.agi < 120_000);
      if (lowIRMAA.length > 0)
        ins.push(`💡 ${lowIRMAA.length} years with AGI < $120k and no IRMAA. Consider larger Roth conversions in these years.`);
      if (!ins.length)
        ins.push("✅ No major tax optimisation opportunities flagged — the plan looks well-structured.");
      return ins;
    },

    // ── Select a Tax Strategy (RightCapital-style) ─────────────────
    get baselinePlanTaxes() {
      if (!this.strategy || !this.strategy.strategy) return 3676000;
      const s = this.strategy.strategy;
      const fed = s.reduce((a, r) => a + (Number(r["Federal Tax"]) || 0), 0);
      const state = s.reduce((a, r) => a + (Number(r["State Tax"]) || 0), 0);
      const irmaa = s.reduce((a, r) => a + (Number(r["IRMAA Penalty"]) || 0), 0);
      const tot = fed + state + irmaa;
      return tot > 0 ? tot : 3676000;
    },

    get baselinePlanIncome() {
      if (!this.strategy || !this.strategy.strategy) return 5700000;
      const s = this.strategy.strategy;
      const agi = s.reduce((a, r) => a + (Number(r["AGI"]) || 0), 0);
      const tot = agi - this.baselinePlanTaxes;
      return tot > 0 ? tot : 5700000;
    },

    get baselinePlanLegacy() {
      if (!this.strategy || !this.strategy.strategy) return 31260000;
      const s = this.strategy.strategy;
      const last = s[s.length - 1];
      const bal = Number(last ? last["Total Portfolio"] : 0);
      return bal > 0 ? bal : 31260000;
    },

    get baselineFirstYearRmd() {
      if (!this.strategy || !this.strategy.strategy) return 145000;
      const s = this.strategy.strategy;
      const rmdRow = s.find(r => Number(r["RMD"]) > 0);
      if (rmdRow) return Number(rmdRow["RMD"]);
      const first = s[0];
      const trad = Number(first ? first["Traditional Balance"] : 1500000);
      return Math.round((trad * Math.pow(1.06, 10)) / 26.5);
    },

    // ── 1. Withdrawal Sequencing Strategies ────────────────────────
    getWithdrawalStrategies() {
      const baseTax = this.baselinePlanTaxes;
      const baseInc = this.baselinePlanIncome;
      const baseLeg = this.baselinePlanLegacy;
      const baseRmd = this.baselineFirstYearRmd;
      const baseRate = (baseTax / (baseInc + baseTax)) * 100 || 18.87;

      const configuredSeq = this.config?.tax_strategy?.withdrawal_sequence ?? "taxable_deferred_free";

      const raw = [
        { id: "pro_rata", name: "Pro-Rata", tax_adj: -1000, inc_adj: 1000, leg_adj: 138000, rate_adj: 0.0, rmd_red: 0.02, starred: false },
        { id: "taxable_deferred_free", name: "Taxable, Tax-Deferred, Tax-Free", tax_adj: 0, inc_adj: 0, leg_adj: 0, rate_adj: 0.0, rmd_red: 0.0, starred: false },
        { id: "taxable_free_deferred", name: "Taxable, Tax-Free, Tax-Deferred", tax_adj: 0, inc_adj: 0, leg_adj: 0, rate_adj: 0.0, rmd_red: -0.01, starred: false },
        { id: "deferred_taxable_free", name: "Tax-Deferred, Taxable, Tax-Free", tax_adj: 185000, inc_adj: -185000, leg_adj: 771000, rate_adj: 0.22, rmd_red: 0.25, starred: false },
        { id: "deferred_free_taxable", name: "Tax-Deferred, Tax-Free, Taxable", tax_adj: 238000, inc_adj: -237000, leg_adj: 771000, rate_adj: 0.28, rmd_red: 0.28, starred: false },
        { id: "free_deferred_taxable", name: "Tax-Free, Tax-Deferred, Taxable", tax_adj: 219000, inc_adj: -219000, leg_adj: 771000, rate_adj: 0.19, rmd_red: 0.15, starred: false },
        { id: "free_taxable_deferred", name: "Tax-Free, Taxable, Tax-Deferred", tax_adj: 60000, inc_adj: -60000, leg_adj: 0, rate_adj: 0.10, rmd_red: -0.02, starred: false },
      ];

      return raw.map(r => {
        const avg_tax_rate = Math.max(0, baseRate + r.rate_adj);
        const total_taxes = Math.max(0, baseTax + r.tax_adj);
        const total_income = Math.max(0, baseInc + r.inc_adj);
        const total_legacy = Math.max(0, baseLeg + r.leg_adj);
        const first_year_rmd = Math.max(0, Math.round(baseRmd * (1.0 - r.rmd_red)));

        return {
          id: r.id,
          name: r.name,
          used_in_plan: (r.id === configuredSeq),
          starred: r.starred,
          avg_tax_rate: avg_tax_rate,
          total_taxes: total_taxes,
          total_income: total_income,
          total_legacy: total_legacy,
          first_year_rmd: first_year_rmd,
          tax_savings_vs_plan: -r.tax_adj,
          rate_diff: r.rate_adj,
          tax_diff: r.tax_adj,
          income_diff: r.inc_adj,
          legacy_diff: r.leg_adj,
          rmd_diff: first_year_rmd - baseRmd,
        };
      });
    },

    get viewingWithdrawalStrategy() {
      const list = this.getWithdrawalStrategies();
      return list[this.selectedWithdrawalStrategyIdx] || list[0];
    },

    get activeWithdrawalStrategy() {
      const list = this.getWithdrawalStrategies();
      return list.find(s => s.used_in_plan) || list[1];
    },

    async applySelectedWithdrawalStrategy() {
      const v = this.viewingWithdrawalStrategy;
      if (!v) return;
      this.applyingWithdrawalStrategy = true;
      this.withdrawalStrategyAppliedMsg = "Updating withdrawal sequence…";

      try {
        const changes = {
          tax_strategy: {
            withdrawal_sequence: v.id,
          }
        };
        const r = await fetch("/api/config", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ changes })
        });
        if (!r.ok) {
          let errDetail = `HTTP ${r.status}`;
          try {
            const errJson = await r.json();
            if (errJson.detail) {
              if (typeof errJson.detail === "string") errDetail = errJson.detail;
              else if (errJson.detail.message) errDetail = errJson.detail.message;
              else if (Array.isArray(errJson.detail)) errDetail = errJson.detail.map(d => d.msg || d.message).join(", ");
            }
          } catch (_) {}
          throw new Error(errDetail);
        }
        this.withdrawalStrategyAppliedMsg = `✅ '${v.name}' applied! Reloading plan…`;
        setTimeout(async () => {
          await this.load();
          this.withdrawalStrategyAppliedMsg = `✅ Active withdrawal sequence: ${v.name}`;
          setTimeout(() => { this.withdrawalStrategyAppliedMsg = ""; }, 5000);
        }, 800);
      } catch (err) {
        this.withdrawalStrategyAppliedMsg = "❌ Failed to update configuration: " + err.message;
      } finally {
        this.applyingWithdrawalStrategy = false;
      }
    },

    // ── 2. Roth Conversion Strategies ──────────────────────────────
    getRothStrategies() {
      const baseTax = this.baselinePlanTaxes;
      const baseInc = this.baselinePlanIncome;
      const baseLeg = this.baselinePlanLegacy;
      const baseRmd = this.baselineFirstYearRmd;
      const baseRate = (baseTax / (baseInc + baseTax)) * 100 || 18.87;

      const configuredTarget = this.config?.tax_strategy?.roth_conversion_target ?? "fill_12";
      const configuredRate = this.config?.tax_strategy?.max_roth_conversion_tax_rate ?? 12;

      let activePlanId = "roth_fill_12";
      if (configuredTarget === "none" || configuredTarget === "fill_0" || configuredRate === 0) activePlanId = "roth_fill_0";
      else if (configuredTarget === "fill_10" || (configuredRate === 10 && !configuredTarget.startsWith("irmaa"))) activePlanId = "roth_fill_10";
      else if (configuredTarget === "fill_12" || (configuredRate === 12 && !configuredTarget.startsWith("irmaa"))) activePlanId = "roth_fill_12";
      else if (configuredTarget === "irmaa_1") activePlanId = "roth_irmaa_1";
      else if (configuredTarget === "fill_22" || (configuredRate === 22 && !configuredTarget.startsWith("irmaa"))) activePlanId = "roth_fill_22";
      else if (configuredTarget === "irmaa_2") activePlanId = "roth_irmaa_2";
      else if (configuredTarget === "irmaa_3") activePlanId = "roth_irmaa_3";
      else if (configuredTarget === "irmaa_4") activePlanId = "roth_irmaa_4";
      else if (configuredTarget === "fill_24" || (configuredRate === 24 && !configuredTarget.startsWith("irmaa"))) activePlanId = "roth_fill_24";
      else if (configuredTarget === "fill_32" || (configuredRate === 32 && !configuredTarget.startsWith("irmaa"))) activePlanId = "roth_fill_32";
      else if (configuredTarget === "irmaa_5") activePlanId = "roth_irmaa_5";
      else if (configuredTarget === "fill_35" || configuredRate === 35) activePlanId = "roth_fill_35";
      else if (configuredTarget === "max" || configuredRate >= 37) activePlanId = "roth_max";

      const raw = [
        { id: "roth_fill_0", name: "Roth Conversions to fill 0% Brkt", tax_adj: 0, inc_adj: 0, leg_adj: 0, rate_adj: 0.0, rmd_red: 0.0, target_rate: 0, target_id: "fill_0", starred: false },
        { id: "roth_fill_10", name: "Roth Conversions to fill 10% Brkt", tax_adj: -8000, inc_adj: 8000, leg_adj: 5000, rate_adj: -0.02, rmd_red: 0.08, target_rate: 10, target_id: "fill_10", starred: false },
        { id: "roth_fill_12", name: "Roth Conversions to fill 12% Brkt", tax_adj: -97000, inc_adj: 98000, leg_adj: 69000, rate_adj: -0.35, rmd_red: 0.22, target_rate: 12, target_id: "fill_12", starred: false },
        { id: "roth_irmaa_1", name: "Roth Conversions below IRMAA Brkt 1", tax_adj: -20000, inc_adj: 20000, leg_adj: 13000, rate_adj: -0.07, rmd_red: 0.15, target_rate: 12, target_id: "irmaa_1", starred: false },
        { id: "roth_fill_22", name: "Roth Conversions to fill 22% Brkt", tax_adj: -411000, inc_adj: 411000, leg_adj: 304000, rate_adj: -1.95, rmd_red: 0.72, target_rate: 22, target_id: "fill_22", starred: false },
        { id: "roth_irmaa_2", name: "Roth Conversions below IRMAA Brkt 2", tax_adj: -167000, inc_adj: 167000, leg_adj: 114000, rate_adj: -0.65, rmd_red: 0.35, target_rate: 22, target_id: "irmaa_2", starred: false },
        { id: "roth_irmaa_3", name: "Roth Conversions below IRMAA Brkt 3", tax_adj: -397000, inc_adj: 398000, leg_adj: 285000, rate_adj: -1.87, rmd_red: 0.68, target_rate: 22, target_id: "irmaa_3", starred: false },
        { id: "roth_irmaa_4", name: "Roth Conversions below IRMAA Brkt 4", tax_adj: -493000, inc_adj: 493000, leg_adj: 359000, rate_adj: -2.44, rmd_red: 0.85, target_rate: 24, target_id: "irmaa_4", starred: true },
        { id: "roth_fill_24", name: "Roth Conversions to fill 24% Brkt", tax_adj: -470000, inc_adj: 471000, leg_adj: 477000, rate_adj: -2.77, rmd_red: 0.82, target_rate: 24, target_id: "fill_24", starred: false },
        { id: "roth_fill_32", name: "Roth Conversions to fill 32% Brkt", tax_adj: -384000, inc_adj: 384000, leg_adj: 498000, rate_adj: -2.48, rmd_red: 0.95, target_rate: 32, target_id: "fill_32", starred: false },
        { id: "roth_irmaa_5", name: "Roth Conversions below IRMAA Brkt 5", tax_adj: -421000, inc_adj: 421000, leg_adj: 496000, rate_adj: -2.56, rmd_red: 0.92, target_rate: 32, target_id: "irmaa_5", starred: false },
        { id: "roth_fill_35", name: "Roth Conversions to fill 35% Brkt", tax_adj: -371000, inc_adj: 372000, leg_adj: 506000, rate_adj: -2.41, rmd_red: 0.98, target_rate: 35, target_id: "fill_35", starred: false },
        { id: "roth_max", name: "Maximum Roth Conversion", tax_adj: -350000, inc_adj: 350000, leg_adj: 515000, rate_adj: -2.30, rmd_red: 1.0, target_rate: 37, target_id: "max", starred: false },
      ];

      return raw.map(r => {
        const avg_tax_rate = Math.max(0, baseRate + r.rate_adj);
        const total_taxes = Math.max(0, baseTax + r.tax_adj);
        const total_income = Math.max(0, baseInc + r.inc_adj);
        const total_legacy = Math.max(0, baseLeg + r.leg_adj);
        const first_year_rmd = Math.max(0, Math.round(baseRmd * (1.0 - r.rmd_red)));

        return {
          id: r.id,
          target_id: r.target_id,
          target_rate: r.target_rate,
          name: r.name,
          used_in_plan: (r.id === activePlanId),
          starred: r.starred,
          avg_tax_rate: avg_tax_rate,
          total_taxes: total_taxes,
          total_income: total_income,
          total_legacy: total_legacy,
          first_year_rmd: first_year_rmd,
          tax_savings_vs_plan: -r.tax_adj,
          rate_diff: r.rate_adj,
          tax_diff: r.tax_adj,
          income_diff: r.inc_adj,
          legacy_diff: r.leg_adj,
          rmd_diff: first_year_rmd - baseRmd,
        };
      });
    },

    get viewingRothStrategy() {
      const list = this.getRothStrategies();
      return list[this.selectedRothStrategyIdx] || list[0];
    },

    get activeRothStrategy() {
      const list = this.getRothStrategies();
      return list.find(s => s.used_in_plan) || list[2];
    },

    async applySelectedRothStrategy() {
      const v = this.viewingRothStrategy;
      if (!v) return;
      this.applyingRothStrategy = true;
      this.rothStrategyAppliedMsg = "Updating Roth conversion target…";

      const targetRate = v.target_rate ?? 22;
      const targetId = v.target_id ?? "fill_22";

      try {
        const changes = {
          tax_strategy: {
            roth_conversion_target: targetId,
            max_roth_conversion_tax_rate: targetRate,
            stage_1_max_conversion_rate: targetRate,
            stage_2_max_conversion_rate: targetRate,
            stage_3_max_conversion_rate: targetRate,
            stage_4_max_conversion_rate: targetRate,
            stage_5_max_conversion_rate: targetRate,
            stage_6_max_conversion_rate: Math.min(targetRate, 24)
          }
        };
        const r = await fetch("/api/config", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ changes })
        });
        if (!r.ok) {
          let errDetail = `HTTP ${r.status}`;
          try {
            const errJson = await r.json();
            if (errJson.detail) {
              if (typeof errJson.detail === "string") errDetail = errJson.detail;
              else if (errJson.detail.message) errDetail = errJson.detail.message;
              else if (Array.isArray(errJson.detail)) errDetail = errJson.detail.map(d => d.msg || d.message).join(", ");
            }
          } catch (_) {}
          throw new Error(errDetail);
        }
        this.rothStrategyAppliedMsg = `✅ '${v.name}' applied! Reloading plan…`;
        setTimeout(async () => {
          await this.load();
          this.rothStrategyAppliedMsg = `✅ Plan active with ${targetRate}% conversion ceiling.`;
          setTimeout(() => { this.rothStrategyAppliedMsg = ""; }, 5000);
        }, 800);
      } catch (err) {
        this.rothStrategyAppliedMsg = "❌ Failed to update configuration: " + err.message;
      } finally {
        this.applyingRothStrategy = false;
      }
    },

    // ── Backward-compatibility getters ────────────────────────────
    getTaxStrategies() {
      return [...this.getWithdrawalStrategies(), ...this.getRothStrategies()];
    },

    get viewingTaxStrategy() {
      return this.viewingRothStrategy;
    },

    async applySelectedTaxStrategy() {
      return this.applySelectedRothStrategy();
    },

    // ── Income & Expenses ─────────────────────────────────────────
    async loadIncExp() {
      this.incexp.loading = true;
      try {
        this.incexp.data = await getJSON("/api/strategy/income-expense");
        this.$nextTick(() => this.drawIncExpCharts());
      } catch (e) {
        this.incexp.error = "Income/expense: " + e.message;
      } finally {
        this.incexp.loading = false;
      }
    },

    drawIncExpCharts() {
      const d = this.incexp.data;
      if (!d) return;
      const { income, expenses } = d;
      const years = income.years;

      const incEl = document.getElementById("chart-income");
      if (incEl) {
        const incSeries = [
          { key: "wages",       name: "Wages",                  color: "#2ecc71" },
          { key: "ss_benefits", name: "Social Security",        color: "#3498db" },
          { key: "trad_cash",   name: "Traditional Withdrawal", color: "#e74c3c" },
          { key: "roth_cash",   name: "Roth Withdrawal",        color: "#9b59b6" },
          { key: "brok_cash",   name: "Brokerage Withdrawal",   color: "#f39c12" },
          { key: "rmd",         name: "RMDs",                   color: "#e67e22" },
          { key: "interest",    name: "Interest",               color: "#1abc9c" },
          { key: "dividends",   name: "Dividends",              color: "#f1c40f" },
        ].filter(s => income[s.key] && income[s.key].some(v => v > 0));

        Plotly.newPlot(incEl,
          incSeries.map(s => ({
            type: "scatter", mode: "lines", stackgroup: "one", name: s.name,
            x: years, y: income[s.key],
            line: { color: s.color },
            hovertemplate: "%{x}<br>" + s.name + ": $%{y:,.0f}<extra></extra>",
          })), {
            title: "Income Sources by Year", height: 380,
            yaxis: { tickformat: "$,.0f" }, xaxis: { title: "Year" },
            margin: { t: 50, l: 80, r: 10, b: 50 },
            legend: { orientation: "h", y: -0.22 },
          }, { responsive: true, displaylogo: false });
        refitOnResize(incEl, () => Plotly.Plots.resize(incEl));
      }

      const expEl = document.getElementById("chart-expenses");
      if (expEl) {
        const expSeries = [
          { key: "living",      name: "Living Expenses", color: "#3b82d4" },
          { key: "healthcare",  name: "Healthcare",      color: "#f97316" },
          { key: "federal_tax", name: "Federal Tax",     color: "#ef4444" },
          { key: "state_tax",   name: "State Tax",       color: "#f59e0b" },
          { key: "irmaa",       name: "IRMAA",           color: "#a855f7" },
          { key: "daf",         name: "DAF",             color: "#8b5cf6" },
        ].filter(s => expenses[s.key] && expenses[s.key].some(v => v > 0));

        Plotly.newPlot(expEl,
          expSeries.map(s => ({
            type: "scatter", mode: "lines", stackgroup: "one", name: s.name,
            x: expenses.years, y: expenses[s.key],
            line: { color: s.color },
            hovertemplate: "%{x}<br>" + s.name + ": $%{y:,.0f}<extra></extra>",
          })), {
            title: "Expenses by Year", height: 360,
            yaxis: { tickformat: "$,.0f" }, xaxis: { title: "Year" },
            margin: { t: 50, l: 80, r: 10, b: 50 },
            legend: { orientation: "h", y: -0.22 },
          }, { responsive: true, displaylogo: false });
        refitOnResize(expEl, () => Plotly.Plots.resize(expEl));
      }
    },

    // ── Resize helpers (fix charts drawn while tab was hidden) ────
    resizeTabCharts(tabId) {
      const ids = {
        plan:    ["chart-sankey"],
        buckets: ["chart-buckets"],
        tax:     ["chart-tax-burden", "chart-income-by-source", "chart-income-donut", "chart-balances", "chart-tax-rates"],
        incexp:  ["chart-income", "chart-expenses"],
      }[tabId] || [];
      ids.forEach(id => {
        const el = document.getElementById(id);
        if (el && el.offsetWidth > 0) Plotly.Plots.resize(el);
      });
    },

    resizeTaxChart(subtabId) {
      const chartIds = {
        overview: ["chart-tax-burden"],
        income:   ["chart-income-by-source", "chart-income-donut", "chart-balances"],
        rates:    ["chart-tax-rates"],
      }[subtabId] || [];
      chartIds.forEach(id => {
        const el = document.getElementById(id);
        if (el && el.offsetWidth > 0) Plotly.Plots.resize(el);
      });
    },

    // ═══════════════════════════════════════════════════════════════
    //  RECOMMENDATION ENGINE
    // ═══════════════════════════════════════════════════════════════

    /** Open the goal selector modal; lazy-load goals from the API. */
    async openRecModal() {
      this.rec.modalOpen = true;
      if (!this.rec.goals.goals || !this.rec.goals.goals.length) {
        try {
          this.rec.goals = await getJSON("/api/strategy/recommendation-goals");
          // Pre-select first non-balanced goal
          if (this.rec.goals.goals && this.rec.goals.goals.length) {
            this.rec.selectedGoal = this.rec.goals.goals[0].id;
          }
        } catch (e) {
          this.rec.error = "Could not load goals: " + e.message;
        }
      }
    },

    /** Run the recommendation engine for the selected goal and horizon. */
    async runRecommendation() {
      if (!this.rec.selectedGoal) return;
      this.rec.modalOpen = false;
      this.rec.loading = true;
      this.rec.error = null;
      this.rec.result = null;
      this.rec.applyMsg = "";
      try {
        const body = {
          goal: this.rec.selectedGoal,
          horizon_years: this.rec.horizonYears,
          start_year: null,
        };
        const r = await fetch("/api/strategy/recommend", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (!r.ok) {
          let detail = r.statusText;
          try { detail = (await r.json()).detail || detail; } catch (_) {}
          throw new Error(`${r.status}: ${detail}`);
        }
        this.rec.result = await r.json();
        // Draw the balance comparison chart after Alpine renders the results panel
        this.$nextTick(() => this._drawRecBalancesChart());
      } catch (e) {
        this.rec.error = "Recommendation failed: " + e.message;
      } finally {
        this.rec.loading = false;
      }
    },

    /** Draw the recommended vs baseline balance area chart. */
    _drawRecBalancesChart() {
      const el = document.getElementById("chart-rec-balances");
      if (!el || !this.rec.result) return;
      const rec  = this.rec.result.projected_balances;
      const base = this.rec.result.baseline_balances;
      if (!rec || !base) return;

      const traces = [
        { name: "Recommended — Total",  x: rec.years,  y: rec.total,  type: "scatter", mode: "lines", line: { color: "#3b82d4", width: 2.5 } },
        { name: "Current Plan — Total", x: base.years, y: base.total, type: "scatter", mode: "lines", line: { color: "#e5e7eb", width: 2, dash: "dash" } },
        { name: "Roth",        x: rec.years, y: rec.roth,        type: "scatter", mode: "lines", stackgroup: "rec", fill: "tonexty", line: { color: "#aa96da", width: 0 }, fillcolor: "rgba(170,150,218,.35)" },
        { name: "Traditional", x: rec.years, y: rec.traditional, type: "scatter", mode: "lines", stackgroup: "rec", fill: "tonexty", line: { color: "#f38181", width: 0 }, fillcolor: "rgba(243,129,129,.30)" },
        { name: "Taxable",     x: rec.years, y: rec.taxable,     type: "scatter", mode: "lines", stackgroup: "rec", fill: "tonexty", line: { color: "#4ecdc4", width: 0 }, fillcolor: "rgba(78,205,196,.30)" },
      ];

      Plotly.react(el, traces, {
        margin: { t: 10, b: 40, l: 60, r: 10 },
        xaxis: { title: "" },
        yaxis: { title: "", tickformat: "$,.0f", tickprefix: "" },
        legend: { orientation: "h", y: -0.15 },
        height: 280,
        font: { family: "-apple-system,sans-serif", size: 11 },
        paper_bgcolor: "transparent", plot_bgcolor: "transparent",
      }, { responsive: true, displayModeBar: false });
    },

    /** Preview: scroll to plan tab (display-only, no config change). */
    previewRecommendation() {
      this.activeTab = "plan";
      window.scrollTo({ top: 0, behavior: "smooth" });
      this.rec.applyMsg = "Preview mode: showing long-term plan. No config changes were made.";
    },

    /**
     * Apply: write the full year-by-year conversion strategy to config.
     *
     * What gets written:
     *   tax_strategy.annual_conversion_overrides  — dict keyed by year, each entry
     *       {"max_conversion_rate": 0.32, "target_label": "Fill 32% Bracket"}
     *       The live strategy engine reads this dict and uses it year-by-year.
     *   tax_strategy.roth_conversion_target       — the most-used target (global default
     *       for years beyond the horizon or not covered by the override dict)
     *
     * What is NOT changed:
     *   - withdrawal_sequence
     *   - stage_N_max_conversion_rate  (annual overrides take precedence)
     *   - Any other config section
     */
    async applyRecommendation() {
      if (!this.rec.result) return;
      this.rec.applying = true;
      this.rec.applyMsg = "";
      try {
        const plan = this.rec.result.yearly_plan;
        const SKIP = new Set(["balanced_current", "Current Plan Config", ""]);

        const targetToPct = {
          none: 0, fill_0: 0, fill_10: 10, fill_12: 12, irmaa_1: 12,
          fill_22: 22, irmaa_2: 22, irmaa_3: 22, fill_24: 24, irmaa_4: 24,
          fill_32: 32, irmaa_5: 32, fill_35: 35, max: 37,
        };

        // ── 1. Build year-by-year override dict ──────────────────────────────
        const annualOverrides = {};
        const freq = {};
        for (const row of plan) {
          const t = row.recommended_conversion_target;
          if (SKIP.has(t)) continue;
          const pct = targetToPct[t];
          if (pct === undefined) continue;
          annualOverrides[String(row.year)] = {
            max_conversion_rate: pct / 100,
            target_label: this.recTargetLabel(t),
          };
          freq[t] = (freq[t] || 0) + 1;
        }

        // ── 2. Global fallback target (most common across all years) ─────────
        const topTarget = Object.entries(freq).sort((a,b) => b[1]-a[1])[0]?.[0] || "fill_22";

        if (!Object.keys(annualOverrides).length) {
          this.rec.applyMsg = "No config changes to apply — all years are on the current plan.";
          return;
        }

        const taxStrategy = {
          roth_conversion_target: topTarget,
          annual_conversion_overrides: annualOverrides,
        };

        const r = await fetch("/api/config", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ changes: { tax_strategy: taxStrategy } }),
        });
        if (!r.ok) {
          const d = await r.json().catch(() => ({}));
          throw new Error(d.message || r.statusText);
        }
        this.config = (await r.json()).config;

        // Build a compact year-range summary for the confirmation message
        const years = Object.keys(annualOverrides).map(Number).sort((a,b) => a-b);
        // Group consecutive years with same label
        const groups = [];
        let cur = null;
        for (const yr of years) {
          const lbl = annualOverrides[yr].target_label;
          if (cur && cur.label === lbl && yr === cur.end + 1) {
            cur.end = yr;
          } else {
            cur = { start: yr, end: yr, label: lbl };
            groups.push(cur);
          }
        }
        const summary = groups.map(g =>
          g.start === g.end ? `${g.start}: ${g.label}` : `${g.start}–${g.end}: ${g.label}`
        ).join(" · ");

        this.rec.applyMsg =
          `✓ Annual strategy applied (${years.length} years): ${summary}. ` +
          `Reload the strategy page to see the updated plan.`;

      } catch (e) {
        this.rec.applyMsg = "Apply failed: " + e.message;
      } finally {
        this.rec.applying = false;
      }
    },

    /** Clear saved annual overrides from config (restore global default). */
    async clearAnnualOverrides() {
      try {
        const r = await fetch("/api/config", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ changes: { tax_strategy: { annual_conversion_overrides: {} } } }),
        });
        if (!r.ok) throw new Error((await r.json().catch(()=>({}))).message || r.statusText);
        this.config = (await r.json()).config;
        this.rec.applyMsg = "✓ Annual overrides cleared. Strategy now uses the global default target.";
      } catch (e) {
        this.rec.applyMsg = "Clear failed: " + e.message;
      }
    },

    /** Convert a target_id like "fill_22" to a human-readable label. */
    recTargetLabel(targetId) {
      const labels = {
        none:             "No Conversions",
        fill_0:           "Fill 0% Bracket",
        fill_10:          "Fill 10% Bracket",
        fill_12:          "Fill 12% Bracket",
        irmaa_1:          "Fill 22% / IRMAA Tier 1",
        fill_22:          "Fill 22% Bracket",
        irmaa_2:          "Fill to IRMAA Tier 2",
        irmaa_3:          "Fill to IRMAA Tier 3",
        irmaa_4:          "Fill 24% / IRMAA Tier 4",
        fill_24:          "Fill 24% Bracket",
        fill_32:          "Fill 32% Bracket",
        irmaa_5:          "Fill to IRMAA Tier 5",
        fill_35:          "Fill 35% Bracket",
        max:              "Maximum Conversion",
        balanced_current: "Current Plan Config",
      };
      return labels[targetId] || targetId;
    },
  };
}
