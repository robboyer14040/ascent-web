/**
 * hre_chart.js — Heart Rate Efficiency trend chart for the Summary dashboard.
 *
 * Two modes:
 *   power  — watts ÷ HR (W/bpm). Rising = more power per heartbeat.
 *   speed  — speed ÷ HR (×100). Rising = faster per heartbeat.
 *
 * Follows the dashboard period filter (week / month / year) via getFilterParams()
 * and currentPeriod, which are defined in the inline dashboard script.
 *
 * Requires: Chart.js, globals selVal(), getFilterParams(), getPeriodLabel(),
 *           currentPeriod, _uiPrefs  (all in dashboard.html).
 */

(function () {
  'use strict';

  let _hreChart = null;
  const DAY_S = 86400;

  // ── color per activity type ───────────────────────────────────────────────
  function typeColor(type, alpha) {
    const t = (type || '').toLowerCase();
    if (t.includes('run') || t.includes('hike') || t.includes('walk'))
      return `rgba(48,209,88,${alpha})`;
    if (t.includes('ride') || t.includes('cycl'))
      return `rgba(249,115,22,${alpha})`;
    if (t.includes('swim'))
      return `rgba(59,130,246,${alpha})`;
    return `rgba(142,142,147,${alpha})`;
  }

  // ── centered moving average ───────────────────────────────────────────────
  function movingAvg(values, win) {
    const half = Math.floor(win / 2);
    return values.map((_, i) => {
      const s = Math.max(0, i - half);
      const e = Math.min(values.length, i + half + 1);
      const sl = values.slice(s, e);
      return sl.reduce((a, b) => a + b, 0) / sl.length;
    });
  }

  function fmtDate(ts) {
    return new Date(ts * 1000).toLocaleDateString('en-US',
      { month: 'short', day: 'numeric', year: 'numeric' });
  }

  // Activity types come from the page-wide sport selector, so this chart shows
  // the same sports as everything else on the Summary.
  function selectedTypeLabel() {
    const t = (typeof _selTypes !== 'undefined' && _selTypes) ? _selTypes : [];
    return t.length ? ' · ' + t.join(', ') : '';
  }

  // ── build HRE-specific query params, mirroring getFilterParams() ──────────
  function hreParams() {
    // getFilterParams() and currentPeriod are globals from the inline dashboard script
    if (typeof getFilterParams === 'function') return getFilterParams();
    // Fallback if somehow not available
    const year = selVal('yearSel');
    return year ? `?year=${year}` : '';
  }

  // ── main entry point ──────────────────────────────────────────────────────
  window.loadHreChart = async function () {
    // Stamp the run so a pass overtaken by a newer filter stops rather than
    // drawing its stale result over the current one.
    const gen     = typeof _loadGen === 'number' ? _loadGen : 0;
    const current = () => typeof loadGenCurrent !== 'function' || loadGenCurrent(gen);
    const params  = hreParams();
    const metric  = selVal('hreMetricSel') || 'power';

    let raw;
    try {
      const r = await fetch(`/api/stats/hre${params}`);
      if (!r.ok) return;
      raw = await r.json();
    } catch (_) { return; }
    if (!current()) return;

    // The server already applied the sport filter; keep whatever has the metric.
    const hreKey = metric === 'power' ? 'hre_power' : 'hre_speed';
    const data = raw.filter(d => d[hreKey] != null);

    const titleEl  = document.getElementById('hreSectionTitle');
    const noDataEl = document.getElementById('hreNoData');
    const descEl   = document.getElementById('hreDesc');

    // No period here: the Distance & Ascent heading states it once for the page.
    const typeLabel = selectedTypeLabel();
    const modeLabel = metric === 'power' ? 'Power÷HR' : 'Speed÷HR';
    if (titleEl) titleEl.textContent = `HR Efficiency — ${modeLabel}${typeLabel}`;

    if (descEl) {
      descEl.textContent = metric === 'power'
        ? 'Watts ÷ HR — a rising trend means more power output per heartbeat (fitness improving). Dots are clickable.'
        : 'Speed ÷ HR ×100 — a rising trend means faster pace per heartbeat (fitness improving). Dots are clickable.';
    }

    const filtered = (typeof _selTypes !== 'undefined' && _selTypes && _selTypes.length)
      ? ` for ${_selTypes.join(', ')}` : '';
    const noDataMsg = !data.length
      ? (metric === 'power'
          ? `No power data${filtered} in this period. Switch to Speed÷HR, or pick activity types recorded with a power meter.`
          : `No activities with both heart rate and speed data${filtered} in this period.`)
      : '';

    if (noDataMsg) {
      if (noDataEl) { noDataEl.textContent = noDataMsg; noDataEl.style.display = ''; }
      if (_hreChart) { _hreChart.destroy(); _hreChart = null; }
      const canvas = document.getElementById('hreChart');
      if (canvas) canvas.style.display = 'none';
      return;
    }
    if (noDataEl) noDataEl.style.display = 'none';
    const canvas = document.getElementById('hreChart');
    if (canvas) canvas.style.display = '';

    data.sort((a, b) => a.ts - b.ts);

    const useMetric = window._uiPrefs?.use_metric;

    const yVals     = data.map(d => d[hreKey]);
    const scatterPts = data.map((d, i) => ({
      x: Math.floor(d.ts / DAY_S),
      y: yVals[i],
      _d: d,
    }));

    const win    = Math.min(12, Math.max(3, Math.round(data.length / 6)));
    const maVals = movingAvg(yVals, win);
    const maPts  = data.map((d, i) => ({
      x: Math.floor(d.ts / DAY_S),
      y: maVals[i],
    }));

    const cs     = getComputedStyle(document.documentElement);
    const textC  = cs.getPropertyValue('--text').trim();
    const mutedC = cs.getPropertyValue('--muted').trim();
    const gridC  = cs.getPropertyValue('--border').trim();

    const ctx = document.getElementById('hreChart')?.getContext('2d');
    if (!ctx) return;
    if (_hreChart) _hreChart.destroy();

    // X-axis tick formatter (days-since-epoch → date string)
    const spanDays = scatterPts.length > 1
      ? scatterPts[scatterPts.length - 1].x - scatterPts[0].x : 30;

    // Years are only worth the space when they distinguish something. If every
    // activity shown is from one year, repeating it on each tick says nothing —
    // except on a tick that falls outside that year, where it is the whole point.
    const yearOf    = day => new Date(day * DAY_S * 1000).getUTCFullYear();
    const firstYear = scatterPts.length ? yearOf(scatterPts[0].x) : null;
    const lastYear  = scatterPts.length ? yearOf(scatterPts[scatterPts.length - 1].x) : null;
    const oneYear   = firstYear !== null && firstYear === lastYear;

    // x values are whole days since the epoch, i.e. UTC midnights. Formatting
    // them in local time slips them back a day west of Greenwich, which renamed
    // a tick sitting on Jul 1 to "Jun".
    function tickFmt(v) {
      const d = new Date(v * DAY_S * 1000);
      const opts = { timeZone: 'UTC', month: 'short' };
      if (spanDays <= 70) opts.day = 'numeric';          // day ticks name their day
      if (!oneYear || yearOf(v) !== firstYear) opts.year = '2-digit';
      return d.toLocaleDateString('en-US', opts);
    }

    // Day numbers of the first of each month in view. A linear axis spaces its
    // ticks by round numbers of days, so a tick labelled "Feb 26" could land on
    // Feb 16 and every dot near it looked misaligned with the scale.
    function monthStartDays(minDay, maxDay) {
      const d = new Date(minDay * DAY_S * 1000);
      let y = d.getUTCFullYear(), m = d.getUTCMonth();
      if (d.getUTCDate() > 1) { m += 1; if (m > 11) { m = 0; y += 1; } }
      const out = [];
      for (;;) {
        const day = Math.floor(Date.UTC(y, m, 1) / 1000 / DAY_S);
        if (day > maxDay) break;
        if (day >= minDay) out.push(day);
        m += 1; if (m > 11) { m = 0; y += 1; }
      }
      return out;
    }

    // Y-axis formatting
    const yTickFmt = metric === 'power'
      ? v => v.toFixed(2)
      : v => (v * 100).toFixed(1);
    const yTitle = metric === 'power'
      ? 'W÷HR (watts per bpm)'
      : 'Speed÷HR ×100';

    // Tooltip label builder
    function tooltipLabel(d) {
      const lines = [` ${d.name}`];
      if (metric === 'power' && d.power_w != null) {
        lines.push(` Power: ${Math.round(d.power_w)} W`);
        lines.push(` HR: ${Math.round(d.hr)} bpm`);
        lines.push(` Efficiency: ${d.hre_power.toFixed(3)}`);
      } else if (d.speed_mph != null) {
        const spd = useMetric
          ? `${(d.speed_mph * 1.60934).toFixed(1)} km/h`
          : `${d.speed_mph.toFixed(1)} mph`;
        lines.push(` Speed: ${spd}`);
        lines.push(` HR: ${Math.round(d.hr)} bpm`);
        lines.push(` Efficiency: ${(d.hre_speed * 100).toFixed(2)}`);
      }
      return lines;
    }

    _hreChart = new Chart(ctx, {
      type: 'scatter',
      data: {
        datasets: [
          {
            label: 'Activities',
            data: scatterPts,
            backgroundColor: scatterPts.map(p => typeColor(p._d.activity_type, 0.7)),
            pointRadius: 4,
            pointHoverRadius: 7,
            order: 2,
          },
          {
            label: 'Trend',
            data: maPts,
            type: 'line',
            borderColor: textC,
            borderWidth: 2.5,
            pointRadius: 0,
            tension: 0.4,
            fill: false,
            order: 1,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { display: false },
          tooltip: {
            filter: item => item.datasetIndex === 0,
            callbacks: {
              title: items => fmtDate(items[0]?.raw?._d?.ts),
              label: item => tooltipLabel(item.raw._d),
            },
          },
        },
        scales: {
          x: {
            type: 'linear',
            // Pin ticks to the first of the month so a label names the place it
            // marks. Too short a span for that, and the default day ticks read
            // fine on their own.
            afterBuildTicks: (scale) => {
              if (spanDays <= 70) return;
              const starts = monthStartDays(scale.min, scale.max);
              if (starts.length < 2) return;
              const step = Math.max(1, Math.ceil(starts.length / 10));
              scale.ticks = starts.filter((_, i) => i % step === 0).map(v => ({ value: v }));
            },
            ticks: { color: mutedC, maxTicksLimit: 12, callback: tickFmt,
                     autoSkip: false, maxRotation: 0 },
            grid: { color: gridC },
          },
          y: {
            ticks: { color: mutedC, callback: yTickFmt },
            grid: { color: gridC },
            title: { display: true, text: yTitle, color: mutedC, font: { size: 10 } },
          },
        },
        onClick: (evt, elements) => {
          const el = elements.find(e => e.datasetIndex === 0);
          if (!el) return;
          const id = scatterPts[el.index]?._d?.id;
          if (id) window.location.href = `/activities/${id}`;
        },
        onHover: (evt, elements) => {
          const c = evt.native?.target;
          if (c) c.style.cursor =
            elements.some(e => e.datasetIndex === 0) ? 'pointer' : 'default';
        },
      },
    });
  };
})();

// Auto-load once the script is ready (defer runs after the init IIFE has set selectors)
window.loadHreChart();
