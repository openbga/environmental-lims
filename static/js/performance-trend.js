// Laboratory performance: the two trend charts (shares in percent, turnaround in days).
// Presentation only. The numbers a person reads are the exact strings in the trend table under
// the charts and in the payload; the numbers drawn here are display positions. Colours come from
// the theme's CSS variables, so light and dark need no palette in this file, and each line also
// has its own marker shape and dash so colour is never the only cue.
(function () {
  "use strict";

  var dataElement = document.getElementById("performance-trend-data");
  var sharesCanvas = document.getElementById("performance-shares");
  var daysCanvas = document.getElementById("performance-days");
  if (!dataElement || !sharesCanvas || !daysCanvas) {
    return;
  }
  var payload = JSON.parse(dataElement.textContent);
  var charts = [];

  function css(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  var STYLES = [
    { color: "--vr-line-intake", shape: "circle", dash: [] },
    { color: "--vr-line-bench", shape: "triangle", dash: [6, 4] },
    { color: "--vr-line-release", shape: "rect", dash: [2, 3] },
    { color: "--vr-line-lab", shape: "rectRot", dash: [8, 3, 2, 3] },
    { color: "--vr-line-sales", shape: "star", dash: [] },
    { color: "--vr-line-setup", shape: "crossRot", dash: [4, 4] },
  ];

  function datasets(series) {
    return series.map(function (item, index) {
      var style = STYLES[index % STYLES.length];
      var color = css(style.color);
      return {
        label: item.label,
        data: item.values.map(function (value) { return value === null ? null : Number(value); }),
        borderColor: color,
        backgroundColor: color,
        borderWidth: 2,
        borderDash: style.dash,
        pointStyle: style.shape,
        pointRadius: 4,
        pointHoverRadius: 6,
        spanGaps: false,
        tension: 0,
      };
    });
  }

  function draw(canvas, series, unit, suffix) {
    Chart.defaults.font.family = css("--vr-font-sans");
    Chart.defaults.color = css("--vr-text");
    Chart.defaults.borderColor = css("--vr-border");
    var scale = { title: { display: true, text: unit }, beginAtZero: true };
    if (suffix === "%") {
      scale.max = 100;
    }
    return new Chart(canvas, {
      type: "line",
      data: { labels: payload.labels, datasets: datasets(series) },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        interaction: { mode: "nearest", intersect: true },
        scales: { x: { ticks: { maxRotation: 45, autoSkip: false } }, y: scale },
        plugins: {
          legend: { position: "bottom", labels: { usePointStyle: true } },
          tooltip: {
            callbacks: {
              label: function (item) {
                return item.dataset.label + ": " + (item.raw === null ? "no records" : item.raw + suffix);
              },
            },
          },
        },
      },
    });
  }

  function build() {
    charts = [
      draw(sharesCanvas, payload.shares, "Percent of records counted", "%"),
      draw(daysCanvas, payload.days, "Days", " days"),
    ];
  }

  build();
  // Light, dark and system modes switch data-bs-theme on <html>: redraw with the new variables.
  new MutationObserver(function () {
    charts.forEach(function (chart) { chart.destroy(); });
    build();
  }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-bs-theme"] });
})();
