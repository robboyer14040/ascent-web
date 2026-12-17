/**
 * training_fingerprint.js — Training Fingerprint radar chart for the Summary dashboard.
 *
 * Six training identity dimensions rendered as a radar/spider chart:
 *   Volume      – total distance vs your personal best (same period granularity)
 *   Consistency – active days / days in the period
 *   Climbing    – climb density (ft/mi) vs your personal best
 *   Speed       – avg speed vs your personal best
 *   Endurance   – Z1+Z2 time as % of total HR-zone time  (requires Max HR)
 *   Intensity   – Z4+Z5 time as % of total HR-zone time  (requires Max HR)
 *
 * Two-phase loading:
 *   Phase 1  – fast activity-table query; chart renders and animates from 0.
 *   Phase 2  – zone data fetched sub-period by sub-period (month-by-month for a
 *               year view, week-by-week for a month view, etc.).  The chart updates
 *               after every sub-period so the user sees endurance/intensity fill in.
 *
 * Requires: Chart.js, dashboard globals getFilterParams(), getPeriodLabel(),
 *           currentPeriod, selVal(), getWeeksInMonth().
 */
(function () {
  'use strict';

  let _fpChart  = null;
  let _lastData = null;

  const AXES = [
    { key: 'volume',      label: 'Volume',      color: '#a855f7' },
    { key: 'consistency', label: 'Consistency',  color: '#eab308' },
    { key: 'climbing',    label: 'Climbing',     color: '#22c55e' },
    { key: 'speed',       label: 'Speed',        color: '#f97316' },
    { key: 'endurance',   label: 'Endurance',    color: '#3b82f6' },
    { key: 'intensity',   label: 'Intensity',    color: '#ef4444' },
  ];

  // ── helpers ──────────────────────────────────────────────────────────────────

  function updateLegend(data) {
    const legendEl = document.getElementById('fingerprintLegend');
    if (!legendEl) return;
    legendEl.innerHTML = AXES.map(a => {
      const v    = data[a.key] ?? 0;
      const noHR = !data.has_hr && (a.key === 'endurance' || a.key === 'intensity');
      const note = noHR ? ' <span style="color:var(--muted);font-size:.68rem">(no HR)</span>' : '';
      const bar  = `<span style="display:inline-block;width:${Math.max(4, Math.round(v * 0.7))}px;` +
                   `height:6px;background:${a.color};border-radius:3px;` +
                   `vertical-align:middle;margin:0 6px 1px 0"></span>`;
      return `<div>${bar}<span style="color:${a.color};font-weight:600">${a.label}</span>` +
             `<span style="color:var(--muted);margin-left:4px">${v}%</span>${note}</div>`;
    }).join('');
  }

  function createChart(ctx, data) {
    const cs     = getComputedStyle(document.documentElement);
    const mutedC = cs.getPropertyValue('--muted').trim();
    const surfC  = cs.getPropertyValue('--surface2').trim();
    return new Chart(ctx, {
      type: 'radar',
      data: {
        labels: AXES.map(a => a.label),
        datasets: [{
          data: AXES.map(a => data[a.key] ?? 0),
          backgroundColor: 'rgba(249,115,22,.1)',
          borderColor: '#f97316',
          borderWidth: 2,
          pointBackgroundColor: AXES.map(a => a.color),
          pointBorderColor:     AXES.map(a => a.color),
          pointRadius: 4,
          pointHoverRadius: 6,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        layout: { padding: { top: 15, bottom: 0, left: 0, right: 0 } },
        animation: { duration: 600, easing: 'easeOutQuart' },
        scales: {
          r: {
            min: 0, max: 100,
            ticks: {
              stepSize: 25, color: mutedC, backdropColor: 'transparent',
              font: { size: 9 }, callback: v => v + '%',
            },
            grid:        { color: surfC },
            angleLines:  { color: surfC },
            pointLabels: { color: AXES.map(a => a.color), font: { size: 11, weight: 'bold' } },
          },
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: item => {
                const axis = AXES[item.dataIndex];
                const noHR = !_lastData?.has_hr && (axis.key === 'endurance' || axis.key === 'intensity');
                return noHR ? ` ${item.raw}% (no HR data)` : ` ${item.raw}%`;
              },
            },
          },
        },
      },
    });
  }

  // Build a list of /api/stats/zones query strings to fetch incrementally.
  // For week→one call; month→weeks; year→months; all-time→years.


  // ── main ────────────────────────────────────────────────────────────────────

  window.loadFingerprintChart = async function () {
    // Stamp the run: phase 2 issues one request per sub-period, so a pass the
    // user has already moved on from would otherwise keep going for seconds.
    const gen     = typeof _loadGen === 'number' ? _loadGen : 0;
    const current = () => typeof loadGenCurrent !== 'function' || loadGenCurrent(gen);
    const params      = typeof getFilterParams === 'function' ? getFilterParams() : '';

    const titleEl  = document.getElementById('fingerprintTitle');
    const noDataEl = document.getElementById('fingerprintNoData');
    const noHREl   = document.getElementById('fingerprintNoHR');
    const canvas   = document.getElementById('fingerprintChart');

    // No period here: the Distance & Ascent heading states it once for the page.
    if (titleEl) titleEl.textContent = 'Training Fingerprint';

    // The old chart stays until the new one is ready. Destroying it here blanked
    // the panel for the whole calculation, which looks like a failure rather
    // than like work in progress — and nothing should change until it is done.
    if (noHREl) noHREl.style.display = 'none';

    // ── Phase 1: fast — activity-table query, no zone join ───────────────────
    let phase1;
    try {
      const sep = params ? '&' : '?';
      const r   = await fetch(`/api/stats/fingerprint${params}${sep}skip_zones=true`);
      if (!r.ok) return;
      phase1 = await r.json();
    } catch (_) { return; }

    if (!phase1.has_data) {
      if (noDataEl) { noDataEl.textContent = 'No activity data for this period.'; noDataEl.style.display = ''; }
      if (canvas)   canvas.style.display = 'none';
      const legendEl = document.getElementById('fingerprintLegend');
      if (legendEl) legendEl.innerHTML = '';
      return;
    }

    if (noDataEl) noDataEl.style.display = 'none';
    if (canvas)   canvas.style.display = '';

    const ctx = canvas?.getContext('2d');
    if (!ctx) return;

    const draw = (data) => {
      _lastData = data;
      if (_fpChart) _fpChart.destroy();
      _fpChart = createChart(ctx, data);
      updateLegend(data);
    };

    // ── Zone data, gathered before anything is drawn ─────────────────────────
    // Endurance and intensity are shares of the same HR-zone totals the Time
    // in Zone panel already fetched for this very period. Read its result
    // rather than re-deriving it: doing so period-by-period cost one scan of
    // twenty million points per sub-period, seven of them on an all-time view,
    // for figures that were already on the page.
    let zd = null;
    try { zd = await window._zonesReady; } catch (_) { zd = null; }
    if (!current()) return;                 // a newer filter owns the panel now

    if (!zd || !zd.max_hr) {
      if (noHREl) noHREl.style.display = '';
      draw(phase1);
      return;
    }

    const hz     = zd.hr_zones_min || [];
    const zTotal = hz.reduce((a, b) => a + b, 0);
    draw(zTotal > 0
      ? { ...phase1, has_hr: true,
          endurance: Math.round((hz[0] + hz[1]) / zTotal * 100),
          intensity: Math.round((hz[3] + hz[4]) / zTotal * 100) }
      : phase1);

    if (noHREl && zTotal > 0) noHREl.style.display = 'none';
  };
})();

// Initial load (deferred — runs after inline dashboard script)
window.loadFingerprintChart();
