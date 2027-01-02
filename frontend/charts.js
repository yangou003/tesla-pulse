/**
 * Tesla Pulse — ECharts 5 Visualizations & Pure-Canvas Report Card Exporter
 */

// Single-source-of-truth semantic color dictionary across all 6 views, charts & manual
export const SEMANTIC_COLORS = Object.freeze({
  offline: '#64748b',         // 离线/深睡
  asleep: '#94a3b8',          // 休眠中
  driving: '#3b82f6',         // 行驶中
  charging: '#10b981',        // 充电中
  online: '#eab308',          // 在线待机（明亮金黄，与暖橘橙预热清晰区分）
  sentry: '#8b5cf6',          // 哨兵模式
  preheat: '#f97316',         // 远程预热/出行准备（暖橘橙，与电池加热语义统一）
  climate: '#0ea5e9',         // 空调（车厢气流，天蓝）
  battery_heating: '#f97316', // 电池加热
  cold_lock: '#06b6d4',       // 低温锁电
  alert: '#ef4444',           // 异常告警 / 真实高危掉电
  app_wake: '#84cc16',        // App/偶发无掉电唤醒（青柠黄绿，与哨兵紫彻底区分）
  ota_update: '#6366f1',      // OTA 系统更新（靛蓝）
  short_move: '#0ea5e9',      // 短时用车/挪车（天蓝）
  overheat: '#ec4899',        // 座舱过热保护
});

// Unified temperature gradient palette across entire app
export function getTempColor(tempC) {
  if (tempC == null || Number.isNaN(Number(tempC))) return '#64748b';
  const t = Number(tempC);
  if (t < 0) return '#06b6d4';   // 严寒 < 0°C
  if (t < 10) return '#38bdf8';  // 寒冷 0 ~ 10°C
  if (t <= 25) return '#10b981'; // 舒适 10 ~ 25°C
  if (t <= 32) return '#f59e0b'; // 偏暖 25 ~ 32°C
  return '#ef4444';              // 高温 > 32°C
}

const activeCharts = new Map();

function getPalette(theme) {
  const dark = theme === 'dark';
  return {
    text: dark ? '#f4f5f7' : '#171a20',
    subtext: dark ? '#a1a4ab' : '#5c5e62',
    grid: dark ? 'rgba(255,255,255,0.08)' : 'rgba(23,26,32,0.08)',
    tooltipBg: dark ? 'rgba(24,25,29,0.96)' : 'rgba(255,255,255,0.97)',
    tooltipBorder: dark ? 'rgba(255,255,255,0.14)' : 'rgba(23,26,32,0.10)',
    blue: SEMANTIC_COLORS.driving,
    green: SEMANTIC_COLORS.charging,
    orange: SEMANTIC_COLORS.online,
    red: SEMANTIC_COLORS.alert,
    indigo: '#6366f1',
    lime: dark ? '#a3e635' : '#65a30d',
    cyan: SEMANTIC_COLORS.preheat,
    heaterBg: dark ? 'rgba(249,115,22,0.16)' : 'rgba(249,115,22,0.10)',
  };
}

export function disposeChart(id) {
  const existing = activeCharts.get(id);
  if (existing) {
    try {
      existing.dispose();
    } catch (_) {
      // ignore
    }
    activeCharts.delete(id);
  }
}

export function resizeAllCharts() {
  for (const chart of activeCharts.values()) {
    try {
      chart.resize();
    } catch (_) {
      // ignore
    }
  }
}

function isMobileChart() {
  return typeof window !== 'undefined' && window.innerWidth <= 768;
}

function applyMobileChartAdjustments(option) {
  if (!option || !isMobileChart()) return option;
  let hasTopLegend = false;
  if (option.legend && !Array.isArray(option.legend)) {
    const leg = option.legend;
    const isBottom = leg.bottom !== undefined && leg.bottom !== null;
    if (!isBottom) {
      hasTopLegend = true;
      option.legend = {
        ...leg,
        type: 'scroll',
        top: 0,
        itemWidth: 12,
        itemHeight: 8,
        itemGap: 10,
        textStyle: {
          ...(leg.textStyle || {}),
          fontSize: 11,
        },
      };
    }
  }
  if (option.grid && !Array.isArray(option.grid)) {
    const curTop = Number(option.grid.top || 0);
    option.grid = {
      ...option.grid,
      top: hasTopLegend ? Math.max(curTop, 58) : Math.max(curTop, 38),
    };
  }
  if (option.yAxis) {
    const axes = Array.isArray(option.yAxis) ? option.yAxis : [option.yAxis];
    const mapped = axes.map((ya) => ({
      ...ya,
      nameGap: 12,
      nameTextStyle: {
        ...(ya.nameTextStyle || {}),
        fontSize: 11,
      },
    }));
    option.yAxis = Array.isArray(option.yAxis) ? mapped : mapped[0];
  }
  return option;
}

function mountChart(id, container, option) {
  if (!container || !window.echarts) return null;
  disposeChart(id);
  const chart = window.echarts.init(container);
  chart.setOption(applyMobileChartAdjustments(option));
  activeCharts.set(id, chart);
  return chart;
}

window.addEventListener('resize', () => resizeAllCharts());

// 1. Drive Telemetry Chart (Speed, Power, SOC, Temps + Battery Heater markArea) with hover callback
export function renderDriveChart(container, points, theme, onHoverPoint) {
  if (!container || !points || !points.length) return null;
  const p = getPalette(theme);
  const labels = points.map((pt) => (pt.date_local ? pt.date_local.slice(11, 19) : ''));

  // Compute contiguous battery_heater_on intervals for markArea highlight
  const heaterSpans = [];
  let spanStart = -1;
  for (let i = 0; i < points.length; i += 1) {
    const isOn = Boolean(points[i].battery_heater_on);
    if (isOn && spanStart === -1) {
      spanStart = i;
    } else if (!isOn && spanStart !== -1) {
      heaterSpans.push([
        { name: '电池加热', xAxis: spanStart },
        { xAxis: i - 1 },
      ]);
      spanStart = -1;
    }
  }
  if (spanStart !== -1) {
    heaterSpans.push([
      { name: '电池加热', xAxis: spanStart },
      { xAxis: points.length - 1 },
    ]);
  }

  const powerSeries = {
    name: '功率 (kW)',
    type: 'line',
    smooth: true,
    showSymbol: false,
    itemStyle: { color: p.orange },
    data: points.map((pt) => pt.power ?? null),
  };

  if (heaterSpans.length) {
    powerSeries.markArea = {
      silent: true,
      itemStyle: {
        color: p.heaterBg,
        borderColor: 'rgba(232,33,39,0.28)',
        borderWidth: 0.5,
      },
      label: {
        show: true,
        position: 'insideTop',
        color: p.red,
        fontSize: 10.5,
      },
      data: heaterSpans,
    };
  }

  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: (params) => {
        if (!params || !params.length) return '';
        const idx = params[0].dataIndex;
        const pt = points[idx];
        const lines = [`<b>${labels[idx] || ''}</b>`];
        params.forEach((item) => {
          if (item.value != null) {
            lines.push(`${item.marker}${item.seriesName}: <b>${item.value}</b>`);
          }
        });
        if (pt && pt.battery_heater_on) {
          lines.push(`<span style="color:${p.red};font-weight:600">电池加热: 开启</span>`);
        }
        return lines.join('<br/>');
      },
    },
    legend: {
      top: 0,
      textStyle: { color: p.subtext, fontSize: 12 },
    },
    grid: { left: 46, right: 48, top: 38, bottom: 52 },
    dataZoom: [
      { type: 'inside' },
      { type: 'slider', height: 18, bottom: 8 },
    ],
    xAxis: {
      type: 'category',
      data: labels,
      axisLabel: { color: p.subtext, fontSize: 11 },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis: [
      {
        type: 'value',
        name: '速度/功率',
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { lineStyle: { color: p.grid } },
      },
      {
        type: 'value',
        name: 'SOC% / °C',
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '速度 (km/h)',
        type: 'line',
        smooth: true,
        showSymbol: false,
        itemStyle: { color: p.blue },
        areaStyle: { color: p.blue, opacity: 0.08 },
        data: points.map((pt) => pt.speed ?? null),
      },
      powerSeries,
      {
        name: '电量 (%)',
        type: 'line',
        yAxisIndex: 1,
        smooth: true,
        showSymbol: false,
        itemStyle: { color: p.green },
        data: points.map((pt) => pt.battery_level ?? null),
      },
      {
        name: '车外温 (°C)',
        type: 'line',
        yAxisIndex: 1,
        smooth: true,
        showSymbol: false,
        lineStyle: { type: 'dashed' },
        itemStyle: { color: p.cyan },
        data: points.map((pt) => pt.outside_temp ?? null),
      },
      {
        name: '车内温 (°C)',
        type: 'line',
        yAxisIndex: 1,
        smooth: true,
        showSymbol: false,
        itemStyle: { color: p.red },
        data: points.map((pt) => pt.inside_temp ?? null),
      },
    ],
  };

  const chart = mountChart('drive-detail', container, option);
  if (chart && typeof onHoverPoint === 'function') {
    chart.on('updateAxisPointer', (ev) => {
      const idx = ev?.axesInfo?.[0]?.value;
      if (idx != null && points[idx]) {
        onHoverPoint(points[idx], idx);
      }
    });
  }
  return chart;
}

// 1b. TPMS History Chart (FL/FR/RL/RR + low-pressure warning line, supports per-drive & daily points)
export function renderTpmsHistoryChart(container, data, theme) {
  const pts = data?.points || [];
  if (!container || !pts.length) return null;
  const p = getPalette(theme);
  const warnBar = Number(data?.low_warning_bar ?? 2.3);
  const labels = pts.map((d) => (d.label ? d.label : (d.day ? d.day.slice(5) : '')));

  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: (params) => {
        if (!params || !params.length) return '';
        const idx = params[0].dataIndex;
        const pt = pts[idx] || {};
        const head = pt.time_local
          ? `<b>${pt.time_local.slice(0, 16)}</b>${pt.end_address_short ? ` · ${pt.end_address_short}` : ''}`
          : `<b>${labels[idx] || ''}</b>`;
        const lines = [head];
        params.forEach((item) => {
          if (item.value != null) {
            const fv = Number(item.value);
            const warnFlag = fv < warnBar ? ' <span style="color:#ef4444;font-weight:600;">(偏低)</span>' : '';
            lines.push(`${item.marker}${item.seriesName}: <b>${fv.toFixed(2)} bar</b>${warnFlag}`);
          }
        });
        if (pt.max_diff != null) {
          const diffStyle = Number(pt.max_diff) >= Number(data?.diff_warning_bar ?? 0.2) ? 'color:#f59e0b;font-weight:600;' : '';
          lines.push(`<span style="${diffStyle}">四轮最大压差: ${Number(pt.max_diff).toFixed(2)} bar</span>`);
        }
        return lines.join('<br/>');
      },
    },
    legend: { top: 0, textStyle: { color: p.subtext, fontSize: 12 } },
    grid: { left: 48, right: 24, top: 38, bottom: 36 },
    xAxis: {
      type: 'category',
      data: labels,
      axisLabel: { color: p.subtext, fontSize: 10.5 },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis: {
      type: 'value',
      name: '胎压 (bar)',
      scale: true,
      min: (v) => Math.max(1.8, Math.floor((Math.min(v.min, warnBar) - 0.15) * 10) / 10),
      nameTextStyle: { color: p.subtext, fontSize: 11 },
      axisLabel: { color: p.subtext, fontSize: 11, formatter: (v) => Number(v).toFixed(1) },
      splitLine: { lineStyle: { color: p.grid } },
    },
    series: [
      {
        name: '左前 (FL)',
        type: 'line',
        smooth: true,
        symbolSize: 5,
        itemStyle: { color: p.blue },
        data: pts.map((d) => d.fl ?? null),
        markLine: {
          silent: true,
          symbol: 'none',
          lineStyle: { color: p.red, type: 'dashed', width: 1.5 },
          label: {
            formatter: `低压预警 ${warnBar.toFixed(1)} bar`,
            position: 'insideEndTop',
            color: p.red,
            fontSize: 11,
          },
          data: [{ yAxis: warnBar }],
        },
      },
      {
        name: '右前 (FR)',
        type: 'line',
        smooth: true,
        symbolSize: 5,
        itemStyle: { color: p.green },
        data: pts.map((d) => d.fr ?? null),
      },
      {
        name: '左后 (RL)',
        type: 'line',
        smooth: true,
        symbolSize: 5,
        itemStyle: { color: p.orange },
        data: pts.map((d) => d.rl ?? null),
      },
      {
        name: '右后 (RR)',
        type: 'line',
        smooth: true,
        symbolSize: 5,
        itemStyle: { color: p.indigo },
        data: pts.map((d) => d.rr ?? null),
      },
    ],
  };

  return mountChart('tpms-history', container, option);
}

// 2. Single Charging Curve Chart (Power & SOC; Voltage/Current shown only when AC telemetry exists)
export function renderChargeCurveChart(container, curve, theme, opts = {}) {
  if (!container || !curve || !curve.length) return null;
  const p = getPalette(theme);
  const hasAc = opts.hasAcTelemetry !== false;
  const labels = curve.map((pt) => (pt.date_local ? pt.date_local.slice(11, 16) : ''));

  const yAxis = hasAc
    ? [
        {
          type: 'value',
          name: '功率 (kW)',
          nameTextStyle: { color: p.subtext, fontSize: 11 },
          axisLabel: { color: p.subtext, fontSize: 11 },
          splitLine: { lineStyle: { color: p.grid } },
        },
        {
          type: 'value',
          name: 'SOC (%)',
          min: 0,
          max: 100,
          nameTextStyle: { color: p.subtext, fontSize: 11 },
          axisLabel: { color: p.subtext, fontSize: 11, formatter: '{value}%' },
          splitLine: { show: false },
        },
        {
          type: 'value',
          name: '电流 (A)',
          position: 'left',
          offset: 48,
          nameTextStyle: { color: p.subtext, fontSize: 10 },
          axisLabel: { color: p.subtext, fontSize: 10 },
          splitLine: { show: false },
        },
        {
          type: 'value',
          name: '电压 (V)',
          position: 'right',
          offset: 48,
          nameTextStyle: { color: p.subtext, fontSize: 10 },
          axisLabel: { color: p.subtext, fontSize: 10 },
          splitLine: { show: false },
        },
      ]
    : [
        {
          type: 'value',
          name: '功率 (kW)',
          nameTextStyle: { color: p.subtext, fontSize: 11 },
          axisLabel: { color: p.subtext, fontSize: 11 },
          splitLine: { lineStyle: { color: p.grid } },
        },
        {
          type: 'value',
          name: 'SOC (%)',
          min: 0,
          max: 100,
          nameTextStyle: { color: p.subtext, fontSize: 11 },
          axisLabel: { color: p.subtext, fontSize: 11, formatter: '{value}%' },
          splitLine: { show: false },
        },
      ];

  const series = [
    {
      name: '功率 (kW)',
      type: 'line',
      yAxisIndex: 0,
      smooth: true,
      showSymbol: false,
      itemStyle: { color: p.green },
      areaStyle: { color: p.green, opacity: 0.14 },
      data: curve.map((pt) => pt.charger_power ?? null),
    },
    {
      name: 'SOC (%)',
      type: 'line',
      yAxisIndex: 1,
      smooth: true,
      showSymbol: false,
      itemStyle: { color: p.blue },
      data: curve.map((pt) => pt.battery_level ?? null),
    },
  ];

  if (hasAc) {
    series.push(
      {
        name: '电流 (A)',
        type: 'line',
        yAxisIndex: 2,
        smooth: true,
        showSymbol: false,
        itemStyle: { color: p.orange },
        data: curve.map((pt) => pt.charger_actual_current ?? null),
      },
      {
        name: '电压 (V)',
        type: 'line',
        yAxisIndex: 3,
        smooth: true,
        showSymbol: false,
        lineStyle: { type: 'dashed' },
        itemStyle: { color: p.indigo },
        data: curve.map((pt) => pt.charger_voltage ?? null),
      }
    );
  }

  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
    },
    legend: { top: 0, textStyle: { color: p.subtext, fontSize: 12 } },
    grid: { left: hasAc ? 92 : 48, right: hasAc ? 92 : 52, top: 42, bottom: 30 },
    xAxis: {
      type: 'category',
      data: labels,
      axisLabel: { color: p.subtext, fontSize: 11 },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis,
    series,
  };

  return mountChart('charge-detail', container, option);
}

// 3. Monthly Charging & Cost Trend
function fmtChartNum(val, decimals = 1) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '--';
  return Number(val).toLocaleString('en-US', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

export function renderMonthlyChargeChart(container, monthly, currencySymbol, theme) {
  if (!container || !monthly || !monthly.length) return null;
  const p = getPalette(theme);
  const sym = currencySymbol || '¥';
  const isDark = theme === 'dark';
  const fastColor = isDark ? '#818cf8' : '#6366f1';
  const slowColor = isDark ? '#38bdf8' : '#0ea5e9';
  const isCrowded = monthly.length > 14;
  const shortLabels = monthly.map((m) => String(m.month || '').replace(/^\d{2}(\d{2}-\d{2})$/, '$1'));

  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: (params) => {
        if (!Array.isArray(params) || !params.length) return '';
        const idx = params[0].dataIndex;
        const row = monthly[idx] || {};
        const header = `<div style="font-weight:700;margin-bottom:4px;">${row.month || params[0].name}</div>`;
        const lines = params.map((item) => {
          const isMoney = String(item.seriesName || '').includes('费') || String(item.seriesName || '').includes('油车');
          const valStr = isMoney ? `${sym}${fmtChartNum(item.value, 2)}` : `${fmtChartNum(item.value, 1)} kWh`;
          return `<div style="display:flex;justify-content:space-between;gap:14px;"><span>${item.marker}${item.seriesName}</span><strong>${valStr}</strong></div>`;
        });
        const totalEnergy = Number(row.slow_energy_kwh || 0) + Number(row.fast_energy_kwh || 0);
        const save = Number(row.ice_cost_estimate || 0) - Number(row.cost || 0);
        lines.push(`<div style="margin-top:4px;padding-top:4px;border-top:1px solid ${p.tooltipBorder};display:flex;justify-content:space-between;gap:14px;font-size:11.5px;opacity:0.88;"><span>月充合计 (${row.charge_count || 0}次)</span><strong>${fmtChartNum(totalEnergy, 1)} kWh</strong></div>`);
        lines.push(`<div style="display:flex;justify-content:space-between;gap:14px;font-size:11.5px;opacity:0.88;"><span>较油车节省</span><strong style="color:${save >= 0 ? p.green : p.red};">${save >= 0 ? '' : '-'}${sym}${fmtChartNum(Math.abs(save), 2)}</strong></div>`);
        return header + lines.join('');
      },
    },
    legend: { top: 4, textStyle: { color: p.subtext, fontSize: 12 } },
    grid: { left: 58, right: 58, top: 62, bottom: isCrowded ? 42 : 28 },
    xAxis: {
      type: 'category',
      data: shortLabels,
      axisLabel: {
        color: p.subtext,
        fontSize: 11,
        interval: isCrowded ? 'auto' : 0,
        rotate: isCrowded ? 28 : 0,
      },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis: [
      {
        type: 'value',
        name: '电量 (kWh)',
        nameGap: 14,
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { lineStyle: { color: p.grid } },
      },
      {
        type: 'value',
        name: `费用 (${sym})`,
        nameGap: 14,
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '慢充 (kWh)',
        type: 'bar',
        stack: 'energy',
        barMaxWidth: 26,
        itemStyle: { color: slowColor, borderRadius: [0, 0, 4, 4] },
        data: monthly.map((m) => m.slow_energy_kwh ?? 0),
      },
      {
        name: '快充 (kWh)',
        type: 'bar',
        stack: 'energy',
        barMaxWidth: 26,
        itemStyle: { color: fastColor, borderRadius: [4, 4, 0, 0] },
        data: monthly.map((m) => m.fast_energy_kwh ?? 0),
      },
      {
        name: `电费 (${sym})`,
        type: 'line',
        yAxisIndex: 1,
        smooth: true,
        itemStyle: { color: p.green },
        data: monthly.map((m) => m.cost ?? 0),
      },
      {
        name: `油车估算 (${sym})`,
        type: 'line',
        yAxisIndex: 1,
        smooth: true,
        lineStyle: { type: 'dashed' },
        itemStyle: { color: p.red },
        data: monthly.map((m) => m.ice_cost_estimate ?? 0),
      },
    ],
  };
  return mountChart('monthly-charge', container, option);
}

// 4. Fast vs Slow Donut
export function renderFastSlowPieChart(container, fastVsSlow, theme) {
  if (!container || !fastVsSlow) return null;
  const p = getPalette(theme);
  const totalCount =
    fastVsSlow.total_count != null
      ? Number(fastVsSlow.total_count)
      : Number(fastVsSlow.fast_count || 0) + Number(fastVsSlow.slow_count || 0);
  const effPct = fastVsSlow.weighted_efficiency_pct;
  const effSub = effPct != null ? `综合效率 ${Number(effPct).toFixed(1)}%` : '暂无效率数据';
  const option = {
    backgroundColor: 'transparent',
    title: {
      text: `${totalCount} 次`,
      subtext: effSub,
      left: 'center',
      top: '36.5%',
      itemGap: 4,
      textStyle: {
        color: p.text,
        fontSize: 21,
        fontWeight: 700,
        fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
      },
      subtextStyle: {
        color: p.subtext,
        fontSize: 11,
      },
    },
    tooltip: {
      trigger: 'item',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: '{b}: {c} kWh ({d}%)',
    },
    legend: { bottom: 0, textStyle: { color: p.subtext, fontSize: 12 } },
    series: [
      {
        type: 'pie',
        radius: ['54%', '76%'],
        center: ['50%', '44%'],
        avoidLabelOverlap: true,
        itemStyle: { borderRadius: 6, borderWidth: 2, borderColor: 'transparent' },
        label: { show: false },
        data: [
          {
            value: fastVsSlow.slow_energy_kwh || 0,
            name: `慢充 (${fastVsSlow.slow_count || 0}次)`,
            itemStyle: { color: p.blue },
          },
          {
            value: fastVsSlow.fast_energy_kwh || 0,
            name: `快充 (${fastVsSlow.fast_count || 0}次)`,
            itemStyle: { color: p.orange },
          },
        ],
      },
    ],
  };
  return mountChart('fast-slow-pie', container, option);
}

// 5. LFP Battery Health Trend (Valid vs Cold Outliers + Moving Average)
export function renderBatteryHealthChart(container, data, theme) {
  if (!container || !data || !data.samples || !data.samples.length) return null;
  const p = getPalette(theme);
  const maWin = Number(data.ma_window || 5);
  const maSeriesName = `${maWin}次移动平均`;

  const validPts = data.samples
    .filter((s) => !s.is_cold_outlier)
    .map((s) => [s.date_local || s.date, s.estimated_full_range_km, s.outside_temp_avg, s.end_battery_level]);

  const coldPts = data.samples
    .filter((s) => s.is_cold_outlier)
    .map((s) => [s.date_local || s.date, s.estimated_full_range_km, s.outside_temp_avg, s.end_battery_level]);

  const maPts = (data.moving_average || []).map((m) => [m.date_local || m.date, m.moving_avg_range_km]);
  const otaMarkers = Array.isArray(data.ota_markers) ? data.ota_markers : [];
  const otaColor = theme === 'dark' ? 'rgba(148, 163, 184, 0.55)' : 'rgba(100, 116, 139, 0.52)';
  const otaLabelBg = theme === 'dark' ? 'rgba(15, 23, 42, 0.88)' : 'rgba(255, 255, 255, 0.92)';

  const parseSampleMs = (ts) => {
    if (!ts) return NaN;
    const s = String(ts).trim();
    const iso = /(Z|[+-]\d{2}:?\d{2})$/i.test(s) ? s : `${s.replace(' ', 'T')}Z`;
    return Date.parse(iso);
  };
  const sampleMsList = data.samples.map((s) => parseSampleMs(s.date)).filter((t) => !Number.isNaN(t));
  const minSampleMs = sampleMsList.length ? Math.min(...sampleMsList) : NaN;
  const maxSampleMs = sampleMsList.length ? Math.max(...sampleMsList) : NaN;
  const timeSpanMs = (!Number.isNaN(minSampleMs) && !Number.isNaN(maxSampleMs)) ? Math.max(1, maxSampleMs - minSampleMs) : 0;

  // Skip edge OTA markers within 7 days of the very first sample so labels never clip against the Y-axis
  const visibleOtaMarkers = otaMarkers.filter((m) => {
    if (Number.isNaN(minSampleMs)) return true;
    const t = parseSampleMs(m.date);
    if (Number.isNaN(t)) return false;
    return t >= minSampleMs + 7 * 86400 * 1000;
  });

  const otaMarkLineData = visibleOtaMarkers.map((m, idx) => {
    const t = parseSampleMs(m.date);
    const relPos = (timeSpanMs > 0 && !Number.isNaN(t)) ? (t - minSampleMs) / timeSpanMs : 0.5;
    const labelAlign = relPos < 0.14 ? 'left' : (relPos > 0.84 ? 'right' : 'center');
    return {
      xAxis: m.date_local || m.date,
      name: m.version || '',
      label: {
        show: !isMobileChart(),
        formatter: m.version || '',
        position: idx % 2 === 0 ? 'insideEndTop' : 'insideMiddleTop',
        distance: idx % 2 === 0 ? 4 : 18,
        align: labelAlign,
        rotate: 0,
        fontSize: 9.5,
        color: p.subtext,
        backgroundColor: otaLabelBg,
        borderRadius: 3,
        padding: [1, 3],
      },
      lineStyle: {
        color: otaColor,
        type: 'dashed',
        width: 1,
      },
    };
  });

  // Compute shared clean bounds so left and right mirrored Y axes match strictly
  const allRangeVals = [
    ...data.samples.map((s) => Number(s.estimated_full_range_km)),
    ...(data.moving_average || []).map((m) => Number(m.moving_avg_range_km)),
  ].filter((v) => !Number.isNaN(v) && v > 0);
  const rawMin = allRangeVals.length ? Math.min(...allRangeVals) : 395;
  const rawMax = allRangeVals.length ? Math.max(...allRangeVals) : 425;
  const span = Math.max(5, rawMax - rawMin);
  const yInterval = span <= 35 ? 5 : 10;
  const yMin = Math.floor((rawMin - 1) / yInterval) * yInterval;
  const yMax = Math.ceil((rawMax + 1) / yInterval) * yInterval;

  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'item',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: (params) => {
        if (params.componentType === 'markLine') {
          const vDate = String(params.data?.xAxis || '').slice(0, 10);
          return `OTA 固件升级：<b>${params.name}</b><br/>升级日期：${vDate}`;
        }
        const v = params.value || [];
        if (params.seriesName === maSeriesName) {
          return `${params.seriesName}<br/>日期：${v[0]}<br/>平滑满充续航：<b>${v[1]} km</b>`;
        }
        const tStr = v[2] != null ? `${v[2]}°C` : '未知';
        return `${params.seriesName}<br/>日期：${v[0]}<br/>推算满充续航：<b>${v[1]} km</b><br/>充电终止 SOC：${v[3]}% · 气温：${tStr}`;
      },
    },
    legend: { top: 0, textStyle: { color: p.subtext, fontSize: 12 } },
    grid: { left: 56, right: 56, top: otaMarkLineData.length ? 52 : 38, bottom: 32 },
    xAxis: {
      type: 'time',
      axisLabel: { color: p.subtext, fontSize: 11 },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis: [
      {
        type: 'value',
        position: 'left',
        name: '满充表显 (km)',
        min: yMin,
        max: yMax,
        interval: yInterval,
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { lineStyle: { color: p.grid } },
      },
      {
        type: 'value',
        position: 'right',
        name: 'km',
        min: yMin,
        max: yMax,
        interval: yInterval,
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '有效样本 (≥0°C)',
        type: 'scatter',
        symbolSize: 8,
        itemStyle: { color: p.green, opacity: 0.78 },
        data: validPts,
      },
      {
        name: '低温噪点 (<0°C 已过滤)',
        type: 'scatter',
        symbol: 'diamond',
        symbolSize: 8,
        itemStyle: { color: p.cyan, opacity: 0.5 },
        data: coldPts,
      },
      {
        name: maSeriesName,
        type: 'line',
        smooth: true,
        showSymbol: false,
        lineStyle: { width: 3, color: p.blue },
        itemStyle: { color: p.blue },
        data: maPts,
        markLine: otaMarkLineData.length
          ? {
              symbol: ['none', 'none'],
              silent: false,
              animation: false,
              data: otaMarkLineData,
            }
          : undefined,
      },
    ],
  };

  return mountChart('battery-health', container, option);
}

// 5a. Battery Displayed SOC vs Usable SOC Comparison Chart (Cold Lock)
export function renderSocComparisonChart(container, data, theme) {
  const pts = data?.points || [];
  if (!container || !pts.length) return null;
  const p = getPalette(theme);

  const parsePointMs = (pt) => {
    const raw = pt?.ts;
    if (raw) {
      const s = String(raw).trim();
      const iso = /(Z|[+-]\d{2}:?\d{2})$/i.test(s) ? s : `${s.replace(' ', 'T')}Z`;
      const ms = Date.parse(iso);
      if (!Number.isNaN(ms)) return ms;
    }
    const loc = pt?.ts_local ? Date.parse(String(pt.ts_local).replace(' ', 'T')) : NaN;
    return Number.isNaN(loc) ? null : loc;
  };

  const validPts = pts
    .map((pt) => ({ ...pt, _ms: parsePointMs(pt) }))
    .filter((pt) => pt._ms != null)
    .sort((a, b) => a._ms - b._ms);
  if (!validPts.length) return null;

  const maxLockDiff = validPts.reduce((mx, pt) => {
    const d = pt.lock_diff != null ? Number(pt.lock_diff) : 0;
    return d > mx ? d : mx;
  }, 0);
  const lockAxisMax = Math.max(6, Math.ceil(maxLockDiff / 2) * 2);

  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: (params) => {
        const idx = params?.[0]?.dataIndex;
        const pt = idx != null ? validPts[idx] : null;
        if (!pt) return '';
        const diff = pt.lock_diff != null
          ? Number(pt.lock_diff)
          : (pt.battery_level != null && pt.usable_battery_level != null ? Number(pt.battery_level) - Number(pt.usable_battery_level) : 0);
        const tempStr = pt.outside_temp != null ? `${Number(pt.outside_temp).toFixed(1)}°C` : '--';
        return `<b>${String(pt.ts_local || '').slice(0, 16)}</b><br/>表显电量：<b>${pt.battery_level ?? '--'}%</b><br/>实际可用：<b>${pt.usable_battery_level ?? '--'}%</b><br/>低温锁电差值：<b style="color:${diff > 0 ? p.cyan : p.green}">${diff > 0 ? `-${diff.toFixed(1)}%` : '0%'}</b><br/>车外温度：${tempStr}`;
      },
    },
    legend: { top: 0, textStyle: { color: p.subtext, fontSize: 12 } },
    grid: { left: 48, right: 48, top: 38, bottom: 32 },
    xAxis: {
      type: 'time',
      axisLabel: {
        color: p.subtext,
        fontSize: 11,
        hideOverlap: true,
        interval: 'auto',
        margin: 10,
        formatter: (val) => {
          const d = new Date(val);
          const mm = String(d.getMonth() + 1).padStart(2, '0');
          const dd = String(d.getDate()).padStart(2, '0');
          return `${mm}-${dd}`;
        },
      },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis: [
      {
        type: 'value',
        name: 'SOC (%)',
        min: 0,
        max: 100,
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { lineStyle: { color: p.grid } },
      },
      {
        type: 'value',
        name: '锁电差 (%)',
        min: 0,
        max: lockAxisMax,
        minInterval: 2,
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '表显电量 (%)',
        type: 'line',
        smooth: false,
        showSymbol: false,
        lineStyle: { width: 2.2, color: p.blue },
        itemStyle: { color: p.blue },
        data: validPts.map((pt) => [pt._ms, pt.battery_level ?? null]),
      },
      {
        name: '实际可用电量 (%)',
        type: 'line',
        smooth: false,
        showSymbol: false,
        lineStyle: { width: 2.2, color: p.green },
        itemStyle: { color: p.green },
        data: validPts.map((pt) => [pt._ms, pt.usable_battery_level ?? null]),
      },
      {
        name: '低温锁电差 (%)',
        type: 'bar',
        yAxisIndex: 1,
        barMaxWidth: 8,
        itemStyle: { color: SEMANTIC_COLORS.cold_lock, opacity: 0.65, borderRadius: [3, 3, 0, 0] },
        data: validPts.map((pt) => [pt._ms, pt.lock_diff != null && pt.lock_diff > 0 ? pt.lock_diff : 0]),
      },
    ],
  };

  return mountChart('soc-comparison', container, option);
}

// 5b. Speed vs Efficiency Chart (Instant-sampling 6 speed buckets vs energy consumption)
export function renderSpeedEfficiencyChart(container, data, theme, energyUnit = 'kwh100') {
  const buckets = data?.buckets || [];
  if (!container || !buckets.length) return null;
  const p = getPalette(theme);
  const isKwh100 = energyUnit !== 'wh';
  const unitName = isKwh100 ? '度/百公里' : 'Wh/km';
  const convVal = (wh) => (wh == null ? null : (isKwh100 ? Number(wh) / 10 : Number(wh)));
  const fmtTipVal = (wh) => (wh == null ? '无样本' : (isKwh100 ? `${(Number(wh) / 10).toFixed(1)} 度/百公里` : `${Number(wh).toFixed(1)} Wh/km`));

  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: (params) => {
        const idx = params?.[0]?.dataIndex;
        const b = idx != null ? buckets[idx] : null;
        if (!b) return '';
        const wh = fmtTipVal(b.avg_wh_per_km);
        const rangeStr =
          b.min_wh_per_km != null && b.max_wh_per_km != null
            ? (isKwh100
                ? `${(Number(b.min_wh_per_km) / 10).toFixed(1)} ~ ${(Number(b.max_wh_per_km) / 10).toFixed(1)} 度/百公里`
                : `${Number(b.min_wh_per_km).toFixed(0)} ~ ${Number(b.max_wh_per_km).toFixed(0)} Wh/km`)
            : '--';
        const pwr = b.avg_power_kw != null ? `${Number(b.avg_power_kw).toFixed(1)} kW` : '--';
        const spd = b.avg_speed_kmh != null ? `${Number(b.avg_speed_kmh).toFixed(1)} km/h` : '--';
        const regenEnergy = b.regen_energy_ratio_pct != null
          ? `${Number(b.regen_energy_ratio_pct).toFixed(1)}%`
          : '--';
        const regenTime = (b.regen_time_ratio_pct ?? b.regen_ratio_pct) != null
          ? `${Number(b.regen_time_ratio_pct ?? b.regen_ratio_pct).toFixed(1)}%`
          : '--';
        const sampleMode = b.sampled === false ? '全量扫描' : '抽样统计';
        const lowWarn = b.low_sample
          ? `<br/><span style="color:${p.orange};font-weight:600;">⚠ 样本偏少（仅覆盖 ${b.drive_count || 0} 次行程），仅供参考</span>`
          : '';
        return (
          `速度区间：<b>${b.label || `${b.bucket} km/h`}</b>（${sampleMode}）<br/>` +
          `平均电耗：<b>${wh}</b><br/>` +
          `电耗波动：${rangeStr}<br/>` +
          `均速 / 均功率：${spd} · ${pwr}<br/>` +
          `回收节能率（电量）：<b>${regenEnergy}</b><br/>` +
          `回收时长占比（状态）：<b>${regenTime}</b><br/>` +
          `采样点数：${Number(b.sample_count || 0).toLocaleString()} 点（覆盖 ${b.drive_count || 0} 次行程）` +
          lowWarn
        );
      },
    },
    legend: { top: 0, textStyle: { color: p.subtext, fontSize: 12 } },
    grid: { left: 56, right: 56, top: 42, bottom: 34 },
    xAxis: {
      type: 'category',
      data: buckets.map((b) => `${b.bucket}`),
      name: 'km/h',
      nameLocation: 'end',
      nameGap: 10,
      nameTextStyle: { color: p.subtext, fontSize: 11, align: 'left' },
      axisLabel: { color: p.subtext, fontSize: 12 },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis: {
      type: 'value',
      name: `平均电耗 (${unitName})`,
      nameTextStyle: { color: p.subtext, fontSize: 11 },
      axisLabel: { color: p.subtext, fontSize: 11 },
      splitLine: { lineStyle: { color: p.grid } },
    },
    series: [
      {
        name: `平均电耗 (${unitName})`,
        type: 'bar',
        barMaxWidth: 38,
        label: {
          show: true,
          position: 'top',
          distance: 5,
          fontSize: 11,
          fontWeight: 600,
          color: p.text,
          formatter: (params) => {
            const b = buckets[params.dataIndex];
            if (!b || b.avg_wh_per_km == null) return '';
            const num = isKwh100
              ? (Number(b.avg_wh_per_km) / 10).toFixed(1)
              : String(Math.round(Number(b.avg_wh_per_km)));
            return b.low_sample ? `${num}*` : `${num}`;
          },
        },
        itemStyle: {
          borderRadius: [6, 6, 0, 0],
          color: (params) => {
            const i = params.dataIndex;
            if (i >= 4) return p.red;
            if (i >= 3) return p.orange;
            return p.blue;
          },
        },
        data: buckets.map((b) => ({
          value: convVal(b.avg_wh_per_km) ?? 0,
          itemStyle: b.low_sample ? { opacity: 0.45, borderType: 'dashed', borderWidth: 1, borderColor: p.subtext } : { opacity: 0.92 },
        })),
      },
      {
        name: '电耗趋势',
        type: 'line',
        smooth: true,
        symbolSize: 7,
        lineStyle: { width: 2.5, color: p.green },
        itemStyle: { color: p.green },
        data: buckets.map((b) => convVal(b.avg_wh_per_km)),
      },
    ],
  };

  return mountChart('speed-efficiency', container, option);
}

// 5c. Charge Start/End SOC Distribution — Dual Independent Sub-Charts
export function renderChargeSocDualCharts(startContainer, endContainer, data, theme) {
  const bins = data?.bins || [];
  if (!bins.length) return { start: null, end: null };
  const p = getPalette(theme);
  const isDark = theme === 'dark';
  const total = Number(data?.total_charges || 0);
  const startBarColor = isDark ? '#38bdf8' : '#0ea5e9';
  const endNormalColor = isDark ? 'rgba(52, 211, 153, 0.42)' : 'rgba(16, 185, 129, 0.42)';
  const endFullColor = isDark ? '#34d399' : '#10b981';

  const calcNiceAxis = (maxVal) => {
    const raw = Math.max(4, Number(maxVal || 0) * 1.15);
    const steps = [1, 2, 5, 10, 20, 25, 40, 50, 100, 200];
    const step = steps.find((st) => Math.ceil(raw / st) <= 6) || 50;
    const top = Math.ceil(raw / step) * step;
    return { max: Math.max(step * 2, top), interval: step };
  };

  const makeOption = (seriesName, values, colorFn) => {
    const peak = Math.max(0, ...values);
    const nice = calcNiceAxis(peak);
    return {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: (params) => {
        const item = Array.isArray(params) ? params[0] : params;
        if (!item) return '';
        const cnt = Number(item.value || 0);
        const pct = total > 0 ? ((cnt / total) * 100).toFixed(1) : '0.0';
        return `<div style="font-weight:700;margin-bottom:2px;">${item.name}</div><div>${item.marker}${seriesName}：<strong>${cnt} 次</strong>（${pct}%）</div>`;
      },
    },
    grid: { left: 38, right: 12, top: 28, bottom: 38 },
    xAxis: {
      type: 'category',
      data: bins.map((b) => b.range),
      axisLabel: { color: p.subtext, fontSize: 10.5, interval: 0, rotate: 24 },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis: {
      type: 'value',
      min: 0,
      max: nice.max,
      interval: nice.interval,
      minInterval: 1,
      axisLabel: { color: p.subtext, fontSize: 10.5 },
      splitLine: { lineStyle: { color: p.grid } },
    },
    series: [
      {
        name: seriesName,
        type: 'bar',
        barMaxWidth: 24,
        label: {
          show: true,
          position: 'top',
          color: p.subtext,
          fontSize: 10.5,
          fontWeight: 600,
          formatter: (param) => (Number(param.value) > 0 ? String(param.value) : ''),
        },
        data: values.map((v, i) => ({
          value: v,
          itemStyle: { color: colorFn(v, i), borderRadius: [4, 4, 0, 0] },
        })),
      },
    ],
  };
  };

  const startChart = startContainer
    ? mountChart(
        'charge-soc-start',
        startContainer,
        makeOption(
          '开始充电 SOC',
          bins.map((b) => Number(b.start_count ?? 0)),
          () => startBarColor
        )
      )
    : null;
  const endChart = endContainer
    ? mountChart(
        'charge-soc-end',
        endContainer,
        makeOption(
          '结束充电 SOC',
          bins.map((b) => Number(b.end_count ?? 0)),
          (_v, idx) => (idx === bins.length - 1 ? endFullColor : endNormalColor)
        )
      )
    : null;
  return { start: startChart, end: endChart };
}

export function renderChargeSocDistributionChart(container, data, theme) {
  const bins = data?.bins || [];
  if (!container || !bins.length) return null;
  const p = getPalette(theme);

  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
    },
    legend: { top: 0, textStyle: { color: p.subtext, fontSize: 12 } },
    grid: { left: 46, right: 20, top: 38, bottom: 34 },
    xAxis: {
      type: 'category',
      data: bins.map((b) => b.range),
      axisLabel: { color: p.subtext, fontSize: 11, interval: 0, rotate: 20 },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis: {
      type: 'value',
      name: '充电次数',
      minInterval: 1,
      nameTextStyle: { color: p.subtext, fontSize: 11 },
      axisLabel: { color: p.subtext, fontSize: 11 },
      splitLine: { lineStyle: { color: p.grid } },
    },
    series: [
      {
        name: '开始充电 SOC',
        type: 'bar',
        barMaxWidth: 18,
        itemStyle: { color: p.orange, borderRadius: [4, 4, 0, 0] },
        data: bins.map((b) => b.start_count ?? 0),
      },
      {
        name: '结束充电 SOC',
        type: 'bar',
        barMaxWidth: 18,
        itemStyle: { color: p.green, borderRadius: [4, 4, 0, 0] },
        data: bins.map((b) => b.end_count ?? 0),
      },
    ],
  };

  return mountChart('charge-soc-distribution', container, option);
}

// 6. All-Season Temperature Buckets Chart (6-step cold-to-warm spectrum)
export function getSpeedBucketColor(idx, theme) {
  const p = getPalette(theme);
  if (idx >= 4) return p.red;
  if (idx >= 3) return p.orange;
  return p.blue;
}

export function getTempBucketLabelForTemp(temp) {
  if (temp === null || temp === undefined || Number.isNaN(Number(temp))) return null;
  const t = Number(temp);
  if (t < -10) return '<-10°C';
  if (t < 0) return '-10~0°C';
  if (t < 10) return '0~10°C';
  if (t < 20) return '10~20°C';
  if (t < 30) return '20~30°C';
  return '>30°C';
}

export function getTempBucketColor(bucketLabel) {
  const map = {
    '<-10°C': getTempColor(-15),  // 严寒 #06b6d4
    '-10~0°C': getTempColor(-5),  // 严寒 #06b6d4
    '0~10°C': getTempColor(5),    // 寒冷 #38bdf8
    '10~20°C': getTempColor(15),  // 舒适 #10b981
    '20~30°C': getTempColor(28),  // 偏暖 #f59e0b
    '>30°C': getTempColor(35),    // 高温 #ef4444
  };
  return map[bucketLabel] || SEMANTIC_COLORS.offline;
}

// 6b. Rolling 12-Month Efficiency Trend (Bar: monthly consumption, Line: monthly avg ambient temp)
export function renderMonthlyEfficiencyChart(container, data, theme, energyUnit = 'kwh100') {
  const rows = data?.months || [];
  if (!container || !rows.length) return null;
  const p = getPalette(theme);
  const isKwh100 = energyUnit !== 'wh';
  const unitName = isKwh100 ? '度/百公里' : 'Wh/km';
  const convVal = (wh) => (wh == null ? null : (isKwh100 ? Number((Number(wh) / 10).toFixed(1)) : Number(wh)));
  const fmtTipVal = (wh) => (wh == null ? '暂无' : (isKwh100 ? `${(Number(wh) / 10).toFixed(1)} 度/百公里` : `${Number(wh).toFixed(1)} Wh/km`));
  const barVals = rows.map((m) => convVal(m.avg_wh_per_km)).filter((v) => v != null && v > 0);
  const rawMax = barVals.length ? Math.max(...barVals) : (isKwh100 ? 25 : 250);
  const yStep = isKwh100 ? 5 : 50;
  const yMax = Math.max(yStep * 4, Math.ceil((rawMax + yStep * 0.5) / yStep) * yStep);

  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: (params) => {
        const idx = params?.[0]?.dataIndex;
        const m = idx != null ? rows[idx] : null;
        if (!m) return '';
        const tStr = m.avg_outside_temp != null ? `${Number(m.avg_outside_temp).toFixed(1)} °C` : '--';
        const achStr = m.range_achievement_pct != null ? `${Number(m.range_achievement_pct).toFixed(1)}%` : '--';
        return (
          `<b>${m.month}</b><br/>` +
          `月均电耗：<b>${fmtTipVal(m.avg_wh_per_km)}</b><br/>` +
          `月均气温：<b>${tStr}</b><br/>` +
          `续航达成率：${achStr}<br/>` +
          `行程 / 里程：${m.drive_count || 0} 次 · ${Number(m.total_distance_km || 0).toFixed(1)} km`
        );
      },
    },
    legend: { top: 0, textStyle: { color: p.subtext, fontSize: 12 } },
    grid: { left: 56, right: 50, top: 42, bottom: 32 },
    xAxis: {
      type: 'category',
      data: rows.map((m) => String(m.month || '').slice(2)),
      axisLabel: { color: p.subtext, fontSize: 11 },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis: [
      {
        type: 'value',
        name: `月均电耗 (${unitName})`,
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        min: 0,
        max: yMax,
        interval: yStep,
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { lineStyle: { color: p.grid } },
      },
      {
        type: 'value',
        name: '均温 (°C)',
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11, formatter: '{value}°' },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: `月均电耗 (${unitName})`,
        type: 'bar',
        barMaxWidth: 28,
        label: {
          show: true,
          position: 'top',
          distance: 4,
          fontSize: 10.5,
          fontWeight: 600,
          color: p.text,
          formatter: (params) => {
            const m = rows[params.dataIndex];
            if (!m || m.avg_wh_per_km == null) return '';
            return isKwh100
              ? (Number(m.avg_wh_per_km) / 10).toFixed(1)
              : String(Math.round(Number(m.avg_wh_per_km)));
          },
        },
        itemStyle: {
          borderRadius: [5, 5, 0, 0],
        },
        data: rows.map((m) => ({
          value: convVal(m.avg_wh_per_km) ?? 0,
          itemStyle: {
            color: m.avg_outside_temp != null
              ? getTempBucketColor(getTempBucketLabelForTemp(m.avg_outside_temp), theme)
              : (theme === 'dark' ? '#475569' : '#CBD5E1'),
            opacity: m.drive_count > 0 ? 0.92 : 0.25,
          },
        })),
      },
      {
        name: '月均气温 (°C)',
        type: 'line',
        yAxisIndex: 1,
        smooth: true,
        symbolSize: 6,
        lineStyle: { width: 2.5, color: p.green },
        itemStyle: { color: p.green },
        data: rows.map((m) => m.avg_outside_temp ?? null),
      },
    ],
  };

  return mountChart('monthly-efficiency', container, option);
}

export function renderTempEfficiencyChart(container, buckets, theme, energyUnit = 'kwh100') {
  if (!container || !buckets || !buckets.length) return null;
  const p = getPalette(theme);
  const isKwh100 = energyUnit !== 'wh';
  const unitName = isKwh100 ? '度/百公里' : 'Wh/km';
  const convVal = (wh) => (wh == null ? 0 : (isKwh100 ? Number((Number(wh) / 10).toFixed(1)) : Number(wh)));

  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: (params) => {
        const idx = params?.[0]?.dataIndex;
        const b = idx != null ? buckets[idx] : null;
        if (!b) return '';
        const effStr = b.avg_wh_per_km != null
          ? (isKwh100 ? `${(Number(b.avg_wh_per_km) / 10).toFixed(1)} 度/百公里` : `${Number(b.avg_wh_per_km).toFixed(1)} Wh/km`)
          : '--';
        const achStr = b.range_achievement_pct != null ? `${Number(b.range_achievement_pct).toFixed(1)}%` : '--';
        return (
          `<b>${b.bucket}</b><br/>` +
          `平均电耗：<b>${effStr}</b><br/>` +
          `续航达成率：<b>${achStr}</b><br/>` +
          `行程 / 里程：${b.drive_count || 0} 次 · ${Number(b.total_distance_km || 0).toFixed(1)} km`
        );
      },
    },
    legend: { top: 0, textStyle: { color: p.subtext, fontSize: 12 } },
    grid: { left: 56, right: 52, top: 38, bottom: 30 },
    xAxis: {
      type: 'category',
      data: buckets.map((b) => b.bucket),
      axisLabel: { color: p.subtext, fontSize: 12 },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis: [
      {
        type: 'value',
        name: `平均电耗 (${unitName})`,
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { lineStyle: { color: p.grid } },
      },
      {
        type: 'value',
        name: '续航达成率 (%)',
        max: 120,
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: `平均电耗 (${unitName})`,
        type: 'bar',
        barMaxWidth: 34,
        itemStyle: {
          borderRadius: [6, 6, 0, 0],
          color: (params) => getTempBucketColor(buckets[params.dataIndex]?.bucket, theme),
        },
        data: buckets.map((b) => convVal(b.avg_wh_per_km)),
      },
      {
        name: '续航达成率 (%)',
        type: 'line',
        yAxisIndex: 1,
        smooth: true,
        symbolSize: 8,
        lineStyle: { width: 3, color: p.green },
        itemStyle: { color: p.green },
        data: buckets.map((b) => b.range_achievement_pct ?? null),
      },
    ],
  };

  return mountChart('temp-efficiency', container, option);
}

// 7. Parked Drain Category Breakdown
export function renderDrainCategoryChart(container, byCategory, theme) {
  if (!container || !byCategory) return null;
  const p = getPalette(theme);
  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'item',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: '{b}: {c} 次 ({d}%)',
    },
    legend: { bottom: 0, textStyle: { color: p.subtext, fontSize: 12 } },
    series: [
      {
        type: 'pie',
        radius: ['48%', '72%'],
        center: ['50%', '43%'],
        itemStyle: { borderRadius: 6, borderWidth: 2, borderColor: 'transparent' },
        label: { show: false },
        data: [
          { value: byCategory.asleep || 0, name: '休眠', itemStyle: { color: p.green } },
          { value: byCategory.online || 0, name: '在线 / 哨兵', itemStyle: { color: p.orange } },
          { value: byCategory.cold_soak || 0, name: '低温静置', itemStyle: { color: p.cyan } },
          { value: byCategory.climate || 0, name: '空调预热', itemStyle: { color: p.red } },
        ],
      },
    ],
  };
  return mountChart('drain-category', container, option);
}

// 7b. Annual Report 1-12 Month Breakdown Bar + Efficiency Line Chart
export function renderMonthlySummaryChart(container, monthlyBreakdown, currencySymbol, theme) {
  const rows = monthlyBreakdown || [];
  if (!container || !rows.length) return null;
  const p = getPalette(theme);
  const sym = currencySymbol || '¥';

  const option = {
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      backgroundColor: p.tooltipBg,
      borderColor: p.tooltipBorder,
      textStyle: { color: p.text, fontSize: 12 },
      formatter: (params) => {
        const idx = params?.[0]?.dataIndex;
        const m = idx != null ? rows[idx] : null;
        if (!m) return '';
        const effKwh100 = m.avg_wh_per_km != null ? `${(Number(m.avg_wh_per_km) / 10).toFixed(1)} 度/百公里` : '--';
        const temp = m.avg_outside_temp != null ? `${Number(m.avg_outside_temp).toFixed(1)}°C` : '--';
        return (
          `<b>${m.month}</b><br/>` +
          `行驶里程：<b>${fmtChartNum(m.distance_km || 0, 1)} km</b>（${m.drive_count || 0} 次行程）<br/>` +
          `平均电耗：<b>${effKwh100}</b><br/>` +
          `充电量 / 电费：${fmtChartNum(m.energy_added_kwh || 0, 1)} 度 · ${sym}${fmtChartNum(m.charge_cost || 0, 1)}<br/>` +
          `月均气温：${temp}`
        );
      },
    },
    legend: { top: 0, textStyle: { color: p.subtext, fontSize: 12 } },
    grid: { left: 52, right: 52, top: 38, bottom: 28 },
    xAxis: {
      type: 'category',
      data: rows.map((m) => `${Number(String(m.month || '').slice(-2)) || m.month}月`),
      axisLabel: { color: p.subtext, fontSize: 11.5 },
      axisLine: { lineStyle: { color: p.grid } },
    },
    yAxis: [
      {
        type: 'value',
        name: '里程 (km)',
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { lineStyle: { color: p.grid } },
      },
      {
        type: 'value',
        name: '电耗 (度/百公里)',
        nameTextStyle: { color: p.subtext, fontSize: 11 },
        axisLabel: { color: p.subtext, fontSize: 11 },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '行驶里程 (km)',
        type: 'bar',
        barMaxWidth: 28,
        itemStyle: { color: p.blue, borderRadius: [5, 5, 0, 0] },
        data: rows.map((m) => Number(m.distance_km || 0)),
      },
      {
        name: '平均电耗 (度/百公里)',
        type: 'line',
        yAxisIndex: 1,
        smooth: true,
        symbolSize: 7,
        lineStyle: { width: 2.5, color: p.orange },
        itemStyle: { color: p.orange },
        data: rows.map((m) => (m.avg_wh_per_km != null ? Number((Number(m.avg_wh_per_km) / 10).toFixed(1)) : null)),
      },
    ],
  };

  return mountChart('report-monthly-breakdown', container, option);
}

// 8. Pure Canvas High-DPI Report Card Exporter (No external screenshot library)
export function exportReportCardPng(report, carInfo) {
  const W = 1200;
  const H = 1600;
  const canvas = document.createElement('canvas');
  canvas.width = W;
  canvas.height = H;
  const ctx = canvas.getContext('2d');

  // Deep obsidian background gradient
  const bg = ctx.createLinearGradient(0, 0, W, H);
  bg.addColorStop(0, '#0b101d');
  bg.addColorStop(0.55, '#111827');
  bg.addColorStop(1, '#0f172a');
  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, W, H);

  const drawGlow = (x, y, r, color) => {
    const g = ctx.createRadialGradient(x, y, 0, x, y, r);
    g.addColorStop(0, color);
    g.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = g;
    ctx.beginPath();
    ctx.arc(x, y, r, 0, Math.PI * 2);
    ctx.fill();
  };
  drawGlow(1050, 140, 460, 'rgba(56, 189, 248, 0.14)');
  drawGlow(180, 1340, 420, 'rgba(16, 185, 129, 0.12)');

  const roundRect = (x, y, w, h, r, fill, stroke) => {
    ctx.beginPath();
    ctx.roundRect(x, y, w, h, r);
    if (fill) {
      ctx.fillStyle = fill;
      ctx.fill();
    }
    if (stroke) {
      ctx.strokeStyle = stroke;
      ctx.lineWidth = 1.5;
      ctx.stroke();
    }
  };

  const sym = report.currency_symbol || '¥';
  const carName = carInfo?.name || '我的特斯拉';
  const modelRaw = String(carInfo?.model || '').trim().toUpperCase();
  const modelName = modelRaw ? (modelRaw.startsWith('MODEL') ? modelRaw : `Model ${modelRaw}`) : 'Model Y';
  const eyebrow = report.period_type === 'month' ? 'TESLA PULSE · MONTHLY WRAPPED' : 'TESLA PULSE · ANNUAL WRAPPED';
  const periodLabel = report.period_type === 'month'
    ? `${report.year} 年 ${Number(report.month)} 月用车报告`
    : `${report.year || report.period} 年度用车报告`;

  const rDist = Number(report.total_distance_km || 0);
  const rCost = Number(report.total_charge_cost || 0);
  const rAdded = Number(report.total_energy_added_kwh || 0);
  const rIce = Number(report.ice_cost_estimate || 0);
  const rSave = Number(report.savings_vs_ice || 0);
  const rCostPerKm = rDist > 0 && rCost > 0 ? rCost / rDist : null;
  const rSaveRate = rIce > 0 && rSave > 0 ? Math.round((rSave / rIce) * 100) : null;
  const rAvgPrice = rAdded > 0 && rCost > 0 ? rCost / rAdded : null;
  const rEarthLaps = rDist > 0 ? rDist / 40075 : null;
  const rDriveHours = Math.round(Number(report.drive_duration_min || 0) / 60);
  const rCo2Tons = rDist > 0 ? (rDist * 0.085 * 2.31) / 1000 : null;
  const rAch = report.range_achievement_pct != null ? Number(report.range_achievement_pct) : null;
  const rAvgCons = report.avg_consumption_kwh_per_100km != null
    ? Number(report.avg_consumption_kwh_per_100km)
    : (report.avg_wh_per_km != null ? Number(report.avg_wh_per_km) / 10 : null);
  const achBarPct = rAch != null ? Math.max(0, Math.min(100, rAch)) : 0;
  const useWarmExtreme = Boolean(
    report.coldest_drive &&
    Number(report.coldest_drive.outside_temp_avg) >= 5.0 &&
    report.hottest_drive
  );

  // Header
  ctx.fillStyle = '#94a3b8';
  ctx.font = '600 22px -apple-system, "PingFang SC", sans-serif';
  ctx.fillText(eyebrow, 72, 92);

  ctx.fillStyle = '#cbd5e1';
  ctx.font = '500 26px -apple-system, "PingFang SC", sans-serif';
  ctx.fillText(`${carName} · ${modelName}`, 72, 136);

  ctx.fillStyle = '#ffffff';
  ctx.font = '700 56px -apple-system, "PingFang SC", sans-serif';
  ctx.fillText(periodLabel, 72, 206);

  // Header right pills (Cost/km & CO2)
  let pillX = 1128;
  const drawPill = (label, value, color) => {
    ctx.font = '500 20px -apple-system, "PingFang SC", sans-serif';
    const lw = ctx.measureText(label).width;
    ctx.font = '700 24px -apple-system, "PingFang SC", sans-serif';
    const vw = ctx.measureText(value).width;
    const pw = Math.max(lw, vw) + 48;
    pillX -= pw;
    roundRect(pillX, 118, pw, 84, 18, 'rgba(255,255,255,0.06)', 'rgba(255,255,255,0.12)');
    ctx.fillStyle = '#94a3b8';
    ctx.font = '500 18px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(label, pillX + 24, 150);
    ctx.fillStyle = color;
    ctx.font = '700 26px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(value, pillX + 24, 186);
    pillX -= 16;
  };
  if (rCo2Tons != null && rCo2Tons >= 0.01) drawPill('减碳约', `${rCo2Tons.toFixed(2)} 吨`, '#34d399');
  if (rCostPerKm != null) drawPill('每公里电费', `${sym}${rCostPerKm.toFixed(2)}`, '#f8fafc');

  // Asymmetric Bento Grid (5fr left Hero Distance : 7fr right 2x2)
  const bY = 264;
  const bH = 446;
  const leftW = 430;
  roundRect(72, bY, leftW, bH, 28, 'rgba(255,255,255,0.06)', 'rgba(255,255,255,0.12)');
  ctx.fillStyle = '#94a3b8';
  ctx.font = '500 24px -apple-system, "PingFang SC", sans-serif';
  ctx.fillText('总行驶里程', 108, bY + 62);
  ctx.fillStyle = '#f8fafc';
  ctx.font = '700 68px -apple-system, "PingFang SC", sans-serif';
  ctx.fillText(rDist.toLocaleString(undefined, { maximumFractionDigits: 1 }), 108, bY + 158);
  ctx.fillStyle = '#94a3b8';
  ctx.font = '600 28px -apple-system, "PingFang SC", sans-serif';
  ctx.fillText('km', 108, bY + 206);
  ctx.fillStyle = 'rgba(255,255,255,0.12)';
  ctx.fillRect(108, bY + 248, leftW - 72, 1.5);
  ctx.fillStyle = '#cbd5e1';
  ctx.font = '500 22px -apple-system, "PingFang SC", sans-serif';
  ctx.fillText(`累计 ${Number(report.drive_count || 0).toLocaleString()} 趟行程`, 108, bY + 298);
  ctx.fillText(`共驾驶 ${rDriveHours.toLocaleString()} 小时`, 108, bY + 336);
  if (rEarthLaps != null && rEarthLaps >= 0.01) {
    roundRect(108, bY + 364, 240, 48, 999, 'rgba(56, 189, 248, 0.14)', 'rgba(56, 189, 248, 0.3)');
    ctx.fillStyle = '#7dd3fc';
    ctx.font = '600 21px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(`≈ 绕地球 ${rEarthLaps.toFixed(2)} 圈`, 132, bY + 396);
  }

  // Right 2x2 Frosted Tiles
  const rStartX = 526;
  const tW = 290;
  const tH = 212;
  const gap = 22;
  const tiles = [
    {
      label: '比油车节省',
      val: `${sym}${Math.round(rSave).toLocaleString()}`,
      color: '#34d399',
      sub: `${rSaveRate != null ? `省 ${rSaveRate}% · ` : ''}油费 ${sym}${Math.round(rIce).toLocaleString()}`,
    },
    {
      label: report.period_type === 'month' ? '当月总电费' : '年度总电费',
      val: `${sym}${Math.round(rCost).toLocaleString()}`,
      color: '#f8fafc',
      sub: rCostPerKm != null ? `折合 ${sym}${rCostPerKm.toFixed(2)} / km` : '暂无单价',
    },
    {
      label: '累计充入电量',
      val: `${rAdded.toLocaleString(undefined, { maximumFractionDigits: 1 })} 度`,
      color: '#f8fafc',
      sub: `共 ${report.charge_count || 0} 次${rAvgPrice != null ? ` · ${sym}${rAvgPrice.toFixed(2)}/度` : ''}`,
    },
    {
      label: rAch != null ? '里程达成率' : '平均电耗',
      val: rAch != null ? `${rAch.toFixed(1)}%` : (rAvgCons != null ? `${rAvgCons.toFixed(1)} 度` : '--'),
      color: rAch != null ? (rAch >= 85 ? '#34d399' : rAch >= 70 ? '#38bdf8' : '#fbbf24') : '#f8fafc',
      sub: rAch != null
        ? (rAvgCons != null ? `平均电耗 ${rAvgCons.toFixed(1)} 度/百公里` : '实跑 / 表显消耗')
        : '每百公里综合电耗',
      bar: rAch != null,
    },
  ];
  tiles.forEach((t, i) => {
    const col = i % 2;
    const row = Math.floor(i / 2);
    const tx = rStartX + col * (tW + gap);
    const ty = bY + row * (tH + gap);
    roundRect(tx, ty, tW, tH, 24, 'rgba(255,255,255,0.05)', 'rgba(255,255,255,0.11)');
    ctx.fillStyle = '#94a3b8';
    ctx.font = '500 21px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(t.label, tx + 26, ty + 48);
    ctx.fillStyle = t.color;
    ctx.font = '700 40px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(t.val, tx + 26, ty + 114);
    if (t.bar) {
      const bx = tx + 26;
      const by = ty + 136;
      const bw = tW - 52;
      roundRect(bx, by, bw, 8, 4, 'rgba(255,255,255,0.14)', null);
      const fillW = Math.max(0, Math.min(bw, (achBarPct / 100) * bw));
      const bgGrad = ctx.createLinearGradient(bx, by, bx + bw, by);
      bgGrad.addColorStop(0, '#38bdf8');
      bgGrad.addColorStop(1, '#34d399');
      if (fillW > 1) roundRect(bx, by, fillW, 8, 4, bgGrad, null);
      ctx.fillStyle = '#94a3b8';
      ctx.font = '400 18px -apple-system, "PingFang SC", sans-serif';
      ctx.fillText(t.sub, tx + 26, ty + 178);
    } else {
      ctx.fillStyle = '#94a3b8';
      ctx.font = '400 18px -apple-system, "PingFang SC", sans-serif';
      ctx.fillText(t.sub, tx + 26, ty + 168);
    }
  });

  // Highlights Section
  ctx.fillStyle = '#f8fafc';
  ctx.font = '700 32px -apple-system, "PingFang SC", sans-serif';
  ctx.fillText('年度高光时刻', 72, 796);

  const highlights = [
    {
      title: '最远单次行程',
      value: report.longest_drive ? `${report.longest_drive.distance_km} km` : '暂无记录',
      detail: report.longest_drive
        ? `${report.longest_drive.start_address || '起点'} → ${report.longest_drive.end_address || '终点'}`
        : '--',
    },
    {
      title: useWarmExtreme ? '最热出发记录' : '最冷出发记录',
      value: useWarmExtreme
        ? `${report.hottest_drive.outside_temp_avg} °C`
        : (report.coldest_drive ? `${report.coldest_drive.outside_temp_avg} °C` : '暂无记录'),
      detail: useWarmExtreme
        ? `${(report.hottest_drive.start_date_local || '').slice(0, 10)} · 行驶 ${report.hottest_drive.distance_km} km`
        : (report.coldest_drive
          ? `${(report.coldest_drive.start_date_local || '').slice(0, 10)} · 行驶 ${report.coldest_drive.distance_km} km`
          : '--'),
    },
    {
      title: '最高时速记录',
      value: report.max_speed_drive ? `${report.max_speed_drive.speed_max} km/h` : '暂无记录',
      detail: report.max_speed_drive
        ? `${(report.max_speed_drive.start_date_local || '').slice(0, 10)} · ${report.max_speed_drive.end_address || ''}`
        : '--',
    },
    {
      title: '最常到访地点',
      value: report.most_visited_place ? `${report.most_visited_place.visit_count} 次` : '暂无记录',
      detail: report.most_visited_place ? report.most_visited_place.name || report.most_visited_place.display_name : '--',
    },
  ];

  highlights.forEach((h, idx) => {
    const y = 834 + idx * 148;
    roundRect(72, y, 1056, 124, 22, 'rgba(255,255,255,0.05)', 'rgba(255,255,255,0.1)');
    ctx.fillStyle = '#94a3b8';
    ctx.font = '500 24px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(h.title, 106, y + 48);
    ctx.fillStyle = '#f8fafc';
    ctx.font = '700 34px -apple-system, "PingFang SC", sans-serif';
    const valMetrics = ctx.measureText(h.value);
    ctx.fillText(h.value, 1094 - valMetrics.width, y + 52);
    ctx.fillStyle = '#cbd5e1';
    ctx.font = '400 22px -apple-system, "PingFang SC", sans-serif';
    const truncated = h.detail.length > 44 ? `${h.detail.slice(0, 43)}…` : h.detail;
    ctx.fillText(truncated, 106, y + 94);
  });

  // Footer
  ctx.fillStyle = '#64748b';
  ctx.font = '400 22px -apple-system, "PingFang SC", sans-serif';
  ctx.fillText(`Generated by Tesla Pulse · ${new Date().toLocaleDateString('zh-CN')}`, 72, 1528);

  const link = document.createElement('a');
  link.download = `tesla-pulse-report-${report.period}.png`;
  link.href = canvas.toDataURL('image/png');
  link.click();
}
