/**
 * Tesla Pulse — Main Frontend Application (ES6 Modular, Zero-Build)
 */

import { MapAdapter } from '/static/map_adapter.js?v=20270102d';
import {
  SEMANTIC_COLORS,
  disposeChart,
  exportReportCardPng,
  getSpeedBucketColor,
  getTempBucketColor,
  getTempBucketLabelForTemp,
  getTempColor,
  renderBatteryHealthChart,
  renderChargeCurveChart,
  renderChargeSocDualCharts,
  renderDrainCategoryChart,
  renderDriveChart,
  renderMonthlyChargeChart,
  renderMonthlyEfficiencyChart,
  renderMonthlySummaryChart,
  renderSocComparisonChart,
  renderSpeedEfficiencyChart,
  renderTempEfficiencyChart,
  renderTpmsHistoryChart,
  resizeAllCharts,
} from '/static/charts.js?v=20270102d';

// ---------------------------------------------------------------------------
// State & Utilities
// ---------------------------------------------------------------------------

const STATE = {
  authenticated: false,
  username: '',
  currentView: 'overview',
  themeMode: ['auto', 'light', 'dark'].includes(localStorage.getItem('tp_theme'))
    ? localStorage.getItem('tp_theme')
    : 'auto',
  theme: 'light',
  sidebarCollapsed: localStorage.getItem('tesla_pulse_sidebar_collapsed') === '1',
  overview: null,
  overviewKpiTab: 'month',
  tpmsDays: 90,
  drivesSection: 'records',
  drivesTab: 'list',
  driveAuditDays: 30,
  driveAuditOpen: false,
  driveAuditShowDismissed: false,
  userRole: 'viewer',
  drivesHideShort: true,
  drivesPage: 1,
  lastDrivesRes: null,
  lastCyclesRes: null,
  lastFootprintPlaces: null,
  footprintMapMode: 'heatmap',
  footprintTrackDays: 90,
  lastFootprintTracks: null,
  footprintCache: { heatmap: null, places: null, tracksByDays: {} },
  chargesHideInvalid: true,
  chargesPage: 1,
  chargesChartMonths: 12,
  stationsExpanded: false,
  lastChargeStats: null,
  lastChargeStations: null,
  lastChargeSocDist: null,
  auditHours: 24,
  auditTimelineTableOpen: false,
  auditTimelineSelectedIdx: null,
  auditTimeline7dWindow: null,
  auditTimeline30dWindow: null,
  auditTimelineLinkedFilterOnly: true,
  auditLinkedDrainKey: null,
  auditLinkedParkRange: null,
  pendingHighlightChargeId: null,
  settingsPushHistoryOpen: false,
  backupSnapshotsOpen: false,
  drainExpandedSubKeys: new Set(),
  accessHours: 24,
  accessFilterMode: 'all',
  drainDays: 30,
  drainVisibleLimit: 50,
  drainCauseFilter: null,
  diagChecklistOpen: null,
  lastParkedDrain: null,
  lastAuditDiagnostics: null,
  lastAuditTimeline: null,
  lastAuditTimeline24h: null,
  lastAuditTimeline7d: null,
  lastAuditTimeline30d: null,
  briefingTimelineHours: 168,
  lastAuditAccessStats: null,
  batteryMaWindow: 5,
  batteryIncludeCold: false,
  energyUnit: localStorage.getItem('tp_energy_unit') === 'wh' ? 'wh' : 'kwh100',
  lastBatteryHealth: null,
  lastTempEff: null,
  lastMonthlyEff: null,
  lastSpeedEff: null,
  lastSocComp: null,
  regenSavingsDays: 365,
  lastRegenSavings: null,
  lastRegenSavings365: null,
  regenSavingsLoading: false,
  regenSavingsError: null,
  lastRegenBreakdowns: null,
  regenBreakdownsLoading: false,
  regenBreakdownsError: null,
  monthlyEffTableOpen: false,
  drivesTimelineHideParks: true,
  footprintDistrictsOpen: false,
  socComparisonDays: 7,
  geofences: [],
  reportData: null,
  reportUpdates: null,
  busyLocks: {
    recalc: false,
    importData: false,
    backup: false,
  },
  maps: {
    overview: null,
    footprint: null,
    modal: null,
  },
  playbackTimer: null,
};

const mapAdapter = new MapAdapter({}, STATE.theme);

const CORE_TABLE_META = {
  cars: { label: '车辆 / cars', desc: '车辆基础信息、型号、电池类型与能耗效率参数（VIN 脱敏导出）' },
  drives: { label: '行程 / drives', desc: '每段完整驾驶行程的起止时间、里程、能耗与温度汇总' },
  charging_processes: { label: '充电记录 / charging_processes', desc: '每次充电的起止电量、充入/消耗电量与费用明细' },
  charges: { label: '充电曲线点 / charges', desc: '充电过程中的功率、电流、电压与温度采样点' },
  positions: { label: '轨迹点 / positions', desc: '行驶与驻车时的经纬度、速度、功率与胎压明细点' },
  states: { label: '车辆状态 / states', desc: '车辆在线、休眠、离线、行驶、充电与更新状态切换记录' },
  updates: { label: '系统升级 / updates', desc: 'OTA 固件版本升级历史与安装耗时' },
  addresses: { label: '地址缓存 / addresses', desc: '逆地理编码解析后的本地地址缓存（减少外部调用）' },
  geofences: { label: '地理围栏 / geofences', desc: '自定义常用地点及分时电价计费规则' },
  heatmap_cells: { label: '热力图网格 / heatmap_cells', desc: '预聚合足迹网格，用于毫秒级渲染全量热力图' },
  daily_metrics: { label: '每日汇总 / daily_metrics', desc: '按天预聚合的里程、能耗、电费与温度统计' },
  collector_access_stats: { label: '采集自证统计 / collector_access_stats', desc: '按分钟统计本程序对 Tesla API 的调用，便于排查后台查看提示' },
  wake_audit_events: { label: '唤醒审计 / wake_audit_events', desc: '休眠阻塞原因、入睡耗时与疑似外部唤醒审计记录' },
  car_settings: { label: '采集策略 / car_settings', desc: '防唤醒静默时间、流式开关等车辆采集配置' },
};

const EXPORTABLE_TABLES = [
  { id: 'drives', label: '行程 / drives' },
  { id: 'charging_processes', label: '充电记录 / charging_processes' },
  { id: 'charges', label: '充电曲线点 / charges' },
  { id: 'positions', label: '轨迹点 / positions' },
  { id: 'states', label: '车辆状态 / states' },
  { id: 'updates', label: '系统升级 / updates' },
  { id: 'geofences', label: '地理围栏 / geofences' },
  { id: 'addresses', label: '地址缓存 / addresses' },
  { id: 'daily_metrics', label: '每日汇总 / daily_metrics' },
  { id: 'heatmap_cells', label: '热力图网格 / heatmap_cells' },
  { id: 'cars', label: '车辆 / cars（VIN 已脱敏）' },
  { id: 'car_settings', label: '采集策略 / car_settings' },
];

function escapeHtml(val) {
  if (val === null || val === undefined) return '';
  return String(val)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtNum(val, decimals = 1, fallback = '--') {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return fallback;
  return Number(val).toFixed(decimals);
}

function fmtSep(val, decimals = 1, fallback = '--') {
  if (val === null || val === undefined || val === '' || Number.isNaN(Number(val))) return fallback;
  return Number(val).toLocaleString('en-US', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

function fmtMoney(val, sym = '¥', decimals = 2, fallback = '--') {
  if (val === null || val === undefined || val === '' || Number.isNaN(Number(val))) return fallback;
  return `${sym}${fmtSep(val, decimals, fallback)}`;
}

function fmtDuration(mins) {
  if (mins === null || mins === undefined || Number.isNaN(Number(mins))) return '--';
  const m = Math.max(0, Math.round(Number(mins)));
  if (m < 60) return `${m} 分钟`;
  const h = Math.floor(m / 60);
  const rem = m % 60;
  return rem > 0 ? `${h} 小时 ${rem} 分` : `${h} 小时`;
}

function fmtBytes(bytes) {
  const b = Number(bytes || 0);
  if (!b) return '0 B';
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(2)} MB`;
  return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function fmtBeijingTime(ts) {
  if (!ts) return '';
  const raw = String(ts).trim();
  if (!raw) return '';
  let iso = raw;
  if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}/.test(raw)) {
    iso = `${raw.replace(' ', 'T').slice(0, 19)}Z`;
  } else if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$/.test(raw)) {
    iso = `${raw}Z`;
  }
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return raw;
  try {
    const parts = new Intl.DateTimeFormat('zh-CN', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    }).formatToParts(d);
    const map = {};
    for (const p of parts) map[p.type] = p.value;
    const hh = map.hour === '24' ? '00' : map.hour;
    return `${map.year}-${map.month}-${map.day} ${hh}:${map.minute}:${map.second}`;
  } catch {
    const bj = new Date(d.getTime() + 8 * 3600 * 1000);
    return bj.toISOString().slice(0, 19).replace('T', ' ');
  }
}

function fmtSecondsDuration(sec) {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return '';
  const total = Math.max(0, Math.round(Number(sec)));
  const d = Math.floor(total / 86400);
  const h = Math.floor((total % 86400) / 3600);
  const m = Math.floor((total % 3600) / 60);
  if (d > 0) return `${d} 天 ${h} 小时`;
  if (h > 0) return `${h} 小时 ${m} 分`;
  if (m > 0) return `${m} 分钟`;
  return `${total} 秒`;
}

function stateLabelText(state) {
  const map = {
    asleep: '休眠（低功耗待命）',
    driving: '行驶中',
    charging: '充电中',
    online: '在线待命',
    offline: '离线（深睡/断网）',
    suspended: '等待休眠',
    suspending: '静默防唤醒',
    updating: 'OTA 升级中',
    auth_failed: 'Token 已失效',
    paused: '已暂停',
  };
  return map[String(state || '').toLowerCase()] || (state || '未知');
}

function updateSidebarStatusDot(collector) {
  const dot = document.getElementById('sidebar-status-dot');
  if (!dot || !collector) return;
  const st = String(collector.state || '').toLowerCase();
  dot.classList.remove('green', 'blue', 'gray', 'red');
  if (st === 'online' || st === 'driving') dot.classList.add('green');
  else if (st === 'charging') dot.classList.add('blue');
  else if (st === 'auth_failed' || st === 'updating') dot.classList.add('red');
  else dot.classList.add('gray');
  const dur = collector.state_duration_seconds != null ? ` · 已持续 ${fmtSecondsDuration(collector.state_duration_seconds)}` : '';
  dot.title = `${stateLabelText(st)}${dur}`;
}

function stateBadge(state) {
  const map = {
    asleep: { label: '休眠（低功耗待命）', cls: 'badge-asleep' },
    driving: { label: '行驶中', cls: 'badge-blue' },
    charging: { label: '充电中', cls: 'badge-orange' },
    online: { label: '在线待命', cls: 'badge-indigo' },
    offline: { label: '离线（深睡/断网）', cls: 'badge-neutral' },
    suspended: { label: '等待休眠', cls: 'badge-cyan' },
    suspending: { label: '静默防唤醒', cls: 'badge-cyan' },
    updating: { label: 'OTA 升级中', cls: 'badge-red' },
    auth_failed: { label: 'Token 已失效', cls: 'badge-red' },
    paused: { label: '已暂停', cls: 'badge-neutral' },
  };
  const info = map[String(state || '').toLowerCase()] || { label: state || '未知', cls: 'badge-neutral' };
  return `<span class="badge ${info.cls}"><span class="status-dot"></span>${escapeHtml(info.label)}</span>`;
}

function tipIcon(text) {
  return `<button type="button" class="tp-tip" data-tip="${escapeHtml(text)}" aria-label="说明"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M9.5 9.2a2.5 2.5 0 0 1 4.9.8c0 1.6-2.4 2-2.4 3.5"/><circle cx="12" cy="17" r="0.7" fill="currentColor"/></svg></button>`;
}

function renderAuditLogsHtml(items, foldHeartbeats = false, showRaw = false) {
  const list = Array.isArray(items) ? items : [];
  if (!list.length) return '<div class="empty-state" style="padding:16px;">当前筛选下暂无日志</div>';

  const levelZhMap = { INFO: '信息', WARN: '警告', WARNING: '警告', ERROR: '异常', DEBUG: '调试' };
  const stateZhMap = {
    online: '在线',
    driving: '行驶中',
    charging: '充电中',
    asleep: '休眠',
    offline: '离线',
    suspending: '待休眠',
    updating: '升级中',
    suspended: '已暂停',
    paused: '已暂停',
    idle: '空闲',
    auth_failed: '认证失效',
    unknown: '未知',
  };
  const stateBadgeClsMap = {
    online: 'badge-indigo',
    driving: 'badge-blue',
    charging: 'badge-orange',
    asleep: 'badge-asleep',
    offline: 'badge-neutral',
    suspending: 'badge-cyan',
    suspended: 'badge-neutral',
    paused: 'badge-neutral',
    updating: 'badge-red',
    auth_failed: 'badge-red',
    idle: 'badge-neutral',
  };

  const renderSingle = (l) => {
    const rawLvl = String(l.level || 'INFO').toUpperCase();
    const rawSt = String(l.state || '').toLowerCase();
    const lvlText = showRaw ? rawLvl : (l.display_level || levelZhMap[rawLvl] || rawLvl);
    const stText = showRaw
      ? (l.state || '')
      : (l.display_state || stateZhMap[rawSt] || l.state || '未知');
    const stCls = stateBadgeClsMap[rawSt] || 'badge-neutral';
    const msgText = showRaw
      ? (l.raw_message || l.message || '')
      : (l.display_message || l.message || '');
    return `
    <div class="log-row">
      <div class="log-row-meta">
        <span class="log-ts">${escapeHtml(fmtBeijingTime(l.ts || ''))}</span>
        <span class="log-lvl ${escapeHtml(rawLvl)}">${escapeHtml(lvlText)}</span>
        <span class="badge ${stCls} log-state-badge" style="padding:1px 7px;font-size:11px;">${escapeHtml(stText)}</span>
      </div>
      <span class="log-row-msg">${escapeHtml(msgText)}</span>
    </div>`;
  };

  if (!foldHeartbeats) {
    return list.map(renderSingle).join('');
  }

  const isFoldable = (l) =>
    l.event_type === 'api_request' &&
    l.level === 'INFO' &&
    (l.state === 'offline' || l.state === 'asleep') &&
    String(l.message || '').includes('HTTP 200');

  const blocks = [];
  let i = 0;
  while (i < list.length) {
    if (!isFoldable(list[i])) {
      blocks.push(renderSingle(list[i]));
      i += 1;
      continue;
    }
    let j = i;
    while (j < list.length && isFoldable(list[j]) && list[j].state === list[i].state) {
      j += 1;
    }
    const run = list.slice(i, j);
    if (run.length <= 2) {
      blocks.push(run.map(renderSingle).join(''));
    } else {
      const newestTime = fmtBeijingTime(run[0].ts || '').slice(11, 16);
      const oldestTime = fmtBeijingTime(run[run.length - 1].ts || '').slice(11, 16);
      const msVals = run.map((r) => Number(r.meta?.elapsed_ms)).filter((v) => !Number.isNaN(v) && v > 0);
      const avgMs = msVals.length ? ` · 均 ${Math.round(msVals.reduce((a, b) => a + b, 0) / msVals.length)}ms` : '';
      const gid = `log-fold-${i}-${run.length}`;
      const stLabel = run[0].state === 'asleep' ? '休眠' : '离线';
      blocks.push(`
        <div class="log-fold-group">
          <button type="button" class="log-fold-summary" data-fold-target="${gid}">
            <span>${escapeHtml(oldestTime)}–${escapeHtml(newestTime)} 连续${stLabel}轻检正常 × <strong>${run.length}</strong> 次${avgMs}</span>
            <span style="font-size:11px;opacity:0.75;">点击展开 ▾</span>
          </button>
          <div id="${gid}" class="log-fold-details hidden">
            ${run.map(renderSingle).join('')}
          </div>
        </div>
      `);
    }
    i = j;
  }
  return blocks.join('');
}

function toast(message, type = 'info', duration = 3400) {
  const container = document.getElementById('toast-container');
  if (!container) return;
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => {
    el.style.opacity = '0';
    el.style.transition = 'opacity 0.25s ease';
    setTimeout(() => el.remove(), 260);
  }, duration);
}

// ---------------------------------------------------------------------------
// API Fetch Wrapper (Auto 401 -> Login View)
// ---------------------------------------------------------------------------

async function apiFetch(url, options = {}) {
  const headers = new Headers(options.headers || {});
  if (typeof options.body === 'string' && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  const fetchOpts = {
    credentials: 'same-origin',
    ...options,
    headers,
  };
  const resp = await fetch(url, fetchOpts);
  if (resp.status === 401) {
    handleUnauthorized();
    const err = new Error('登录已失效，请重新登录');
    err.status = 401;
    throw err;
  }
  const contentType = resp.headers.get('content-type') || '';
  const data = contentType.includes('application/json') ? await resp.json() : await resp.text();
  if (!resp.ok) {
    let detail = '';
    if (typeof data === 'object' && data !== null) {
      if (Array.isArray(data.detail)) {
        detail = data.detail
          .map((d) => (d && typeof d === 'object' ? d.msg || JSON.stringify(d) : String(d)))
          .filter(Boolean)
          .join('；');
      } else {
        detail = data.detail || data.message || '';
      }
    } else {
      detail = String(data || '');
    }
    const err = new Error(detail || `请求失败 (${resp.status})`);
    err.status = resp.status;
    throw err;
  }
  return data;
}

function handleUnauthorized() {
  STATE.authenticated = false;
  closeModal();
  closeMobileMoreSheet();
  document.getElementById('app-shell').classList.add('hidden');
  document.getElementById('login-view').classList.remove('hidden');
  const pwdInput = document.getElementById('login-password');
  if (pwdInput) pwdInput.value = '';
}

// ---------------------------------------------------------------------------
// Theme & Sidebar Management
// ---------------------------------------------------------------------------

const SUN_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/></svg>';
const MOON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3 7 7 0 0 0 21 12.8z"/></svg>';
const AUTO_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M8.6 16L12 7.8 15.4 16"/><line x1="9.7" y1="13.5" x2="14.3" y2="13.5"/></svg>';
const THEME_MEDIA_QUERY = typeof window !== 'undefined' && window.matchMedia
  ? window.matchMedia('(prefers-color-scheme: dark)')
  : null;

function resolveTheme(mode) {
  if (mode === 'dark') return 'dark';
  if (mode === 'light') return 'light';
  return THEME_MEDIA_QUERY && THEME_MEDIA_QUERY.matches ? 'dark' : 'light';
}

function nextThemeMode(cur) {
  if (cur === 'auto') return 'light';
  if (cur === 'light') return 'dark';
  return 'auto';
}

function triggerLayoutResize() {
  resizeAllCharts();
  if (typeof mapAdapter.resizeAll === 'function') {
    mapAdapter.resizeAll();
  }
}

function applySidebarCollapsed(collapsed) {
  STATE.sidebarCollapsed = Boolean(collapsed);
  localStorage.setItem('tesla_pulse_sidebar_collapsed', STATE.sidebarCollapsed ? '1' : '0');
  const shell = document.getElementById('app-shell');
  if (shell) shell.classList.toggle('sidebar-collapsed', STATE.sidebarCollapsed);
  const btn = document.getElementById('sidebar-collapse-btn');
  if (btn) {
    const tip = STATE.sidebarCollapsed ? '展开侧边栏' : '收起侧边栏';
    btn.title = tip;
    btn.setAttribute('aria-label', tip);
  }
  setTimeout(triggerLayoutResize, 260);
}

function applyTheme(mode, opts = {}) {
  const validMode = mode === 'dark' || mode === 'light' || mode === 'auto' ? mode : 'auto';
  const prevEffective = STATE.theme;
  STATE.themeMode = validMode;
  STATE.theme = resolveTheme(validMode) === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', STATE.theme);
  document.documentElement.style.colorScheme = STATE.theme;
  if (document.body) {
    document.body.setAttribute('data-theme', STATE.theme);
    document.body.style.colorScheme = STATE.theme;
  }
  if (!opts.fromSystem) {
    localStorage.setItem('tp_theme', validMode);
  }

  document.querySelectorAll('#theme-segmented .theme-seg-btn, #mobile-theme-segmented .theme-seg-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.themeMode === validMode);
  });

  // Sync mobile browser / iOS PWA status bar color with current effective theme
  const themeColor = STATE.theme === 'dark' ? '#0f1012' : '#f5f6f8';
  let metaTheme = document.querySelector('meta[name="theme-color"]:not([media])');
  if (!metaTheme) {
    metaTheme = document.createElement('meta');
    metaTheme.setAttribute('name', 'theme-color');
    document.head.appendChild(metaTheme);
  }
  metaTheme.setAttribute('content', themeColor);
  document.querySelectorAll('meta[name="theme-color"]').forEach((m) => {
    if (!m.hasAttribute('media')) m.setAttribute('content', themeColor);
  });

  const effectiveLabel = STATE.theme === 'dark' ? '暗色' : '浅色';
  const cycleTip = validMode === 'auto'
    ? `外观：自动跟随系统（当前${effectiveLabel}）· 点击切换`
    : (validMode === 'light' ? '外观：浅色模式 · 点击切换' : '外观：暗色模式 · 点击切换');
  const iconSvg = validMode === 'auto' ? AUTO_SVG : (validMode === 'dark' ? MOON_SVG : SUN_SVG);

  const iconEl = document.getElementById('theme-toggle-icon');
  const cycleBtn = document.getElementById('theme-cycle-btn');
  const mobileBtn = document.getElementById('mobile-theme-btn');
  if (iconEl) iconEl.innerHTML = iconSvg;
  if (cycleBtn) {
    cycleBtn.title = cycleTip;
    cycleBtn.setAttribute('aria-label', cycleTip);
  }
  if (mobileBtn) {
    mobileBtn.innerHTML = iconSvg;
    mobileBtn.title = cycleTip;
    mobileBtn.setAttribute('aria-label', cycleTip);
  }

  mapAdapter.setTheme(STATE.theme);
  if (STATE.authenticated && (prevEffective !== STATE.theme || !opts.fromSystem)) {
    if (STATE.currentView === 'charging') loadChargingView(true);
    if (STATE.currentView === 'battery') loadBatteryView();
    if (STATE.currentView === 'footprint') loadFootprintView(true);
    if (STATE.currentView === 'reports' && STATE.reportData?.monthly_breakdown?.length) {
      const el = document.getElementById('reports-monthly-chart');
      if (el) renderMonthlySummaryChart(el, STATE.reportData.monthly_breakdown, STATE.reportData.currency_symbol || '¥', STATE.theme);
    }
  }
}

// ---------------------------------------------------------------------------
// Modal Helpers
// ---------------------------------------------------------------------------

function openModal(title, subtitle, bodyHtml) {
  stopPlayback();
  destroyMapInstance('modal');
  disposeChart('drive-detail');
  disposeChart('charge-detail');
  disposeChart('tpms-history');
  const box = document.getElementById('modal-box');
  if (box) box.classList.remove('modal-ota', 'modal-briefing', 'modal-charge-detail', 'modal-guide');
  document.getElementById('modal-title').textContent = title || '详情';
  document.getElementById('modal-subtitle').textContent = subtitle || '';
  document.getElementById('modal-body').innerHTML = bodyHtml;
  document.getElementById('modal-backdrop').classList.remove('hidden');
}

function closeModal() {
  stopPlayback();
  destroyMapInstance('modal');
  disposeChart('drive-detail');
  disposeChart('charge-detail');
  disposeChart('tpms-history');
  const box = document.getElementById('modal-box');
  if (box) box.classList.remove('modal-ota', 'modal-briefing', 'modal-charge-detail', 'modal-guide');
  document.getElementById('modal-backdrop').classList.add('hidden');
  document.getElementById('modal-body').innerHTML = '';
}

function destroyMapInstance(slot) {
  if (STATE.maps[slot]) {
    STATE.maps[slot].destroy();
    STATE.maps[slot] = null;
  }
}

function stopPlayback() {
  if (STATE.playbackTimer) {
    clearInterval(STATE.playbackTimer);
    STATE.playbackTimer = null;
  }
}

// ---------------------------------------------------------------------------
// View Navigation
// ---------------------------------------------------------------------------

function switchView(viewName) {
  STATE.currentView = viewName;
  document.querySelectorAll('.view-section').forEach((sec) => {
    sec.classList.toggle('active', sec.id === `view-${viewName}`);
  });
  document.querySelectorAll('[data-view]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.view === viewName);
  });
  const moreBtn = document.getElementById('mobile-more-btn');
  if (moreBtn) {
    moreBtn.classList.toggle('active', ['battery', 'reports', 'settings'].includes(viewName));
  }
  closeMobileMoreSheet();

  if (viewName === 'overview') loadOverviewView();
  else if (viewName === 'drives') loadDrivesView();
  else if (viewName === 'charging') loadChargingView();
  else if (viewName === 'battery') loadBatteryView();
  else if (viewName === 'footprint') loadFootprintView();
  else if (viewName === 'reports') loadReportsView();
  else if (viewName === 'settings') loadSettingsView();

  setTimeout(triggerLayoutResize, 80);
}

// ---------------------------------------------------------------------------
// 1. Overview View
// ---------------------------------------------------------------------------

async function loadOverviewView() {
  const container = document.getElementById('overview-content');
  try {
    const data = await apiFetch('/api/overview');
    STATE.overview = data;
    const car = data.car || {};
    const st = data.latest_status || {};
    const sym = data.currency_symbol || '¥';

    const modelRaw = String(car.model || '').trim().toUpperCase();
    const modelName = modelRaw ? (modelRaw.startsWith('MODEL') ? modelRaw : `Model ${modelRaw}`) : 'Model Y';
    const trimCode = String(car.marketing_name || '').trim().toUpperCase();
    const trimLabelMap = { SR: '标准续航', 'SR+': '标准续航升级版', LR: '长续航', P: '高性能版' };
    const trimLabel = trimLabelMap[trimCode] || (car.marketing_name ? String(car.marketing_name).trim() : '');
    const fullModelBadge = trimLabel ? `${modelName} ${trimLabel}` : modelName;

    const subEl = document.getElementById('sidebar-car-sub');
    if (subEl) subEl.textContent = `${car.name || '我的特斯拉'} · ${modelName}`;
    apiFetch('/api/collector/status').then(updateSidebarStatusDot).catch(() => {});

    const updEl = document.getElementById('overview-updated-at');
    if (updEl) {
      updEl.textContent = st.date_local
        ? `最新遥测时间：${st.date_local} (${data.timezone || 'Asia/Shanghai'})`
        : '尚无遥测记录，可在「采集与设置」中导入 TeslaMate 历史数据';
    }

    const soc = st.battery_level != null ? Math.max(0, Math.min(100, Number(st.battery_level))) : null;
    const usableSocRaw = st.usable_battery_level != null ? Math.max(0, Math.min(100, Number(st.usable_battery_level))) : soc;
    const coldLockSocPct = (soc != null && usableSocRaw != null && soc > usableSocRaw)
      ? Math.max(0, soc - usableSocRaw)
      : 0;
    const barFillPct = usableSocRaw != null ? usableSocRaw : (soc != null ? soc : 0);
    const barColor = soc == null
      ? 'var(--text-tertiary)'
      : soc <= 20
        ? 'var(--accent-red)'
        : soc <= 40
          ? 'var(--accent-orange)'
          : 'var(--sem-charging)';

    const isWinterCold = st.outside_temp != null && Number(st.outside_temp) < 0;
    const tpms = st.tpms || {};
    const tpmsVals = [tpms.fl, tpms.fr, tpms.rl, tpms.rr].filter((v) => v != null && !Number.isNaN(Number(v))).map(Number);
    let tpmsStatusHtml = '';
    if (tpmsVals.length >= 2) {
      const minP = Math.min(...tpmsVals);
      const maxP = Math.max(...tpmsVals);
      const diffP = maxP - minP;
      const isCrit = minP < 2.1 || diffP >= 0.3;
      const isWarn = !isCrit && (minP < 2.3 || diffP >= 0.2);
      const cls = isCrit ? 'is-crit' : isWarn ? 'is-warn' : 'is-ok';
      const txt = isCrit
        ? `胎压告警 · 差 ${fmtNum(diffP, 2)} bar`
        : isWarn
          ? `轻度偏低/差 · ${fmtNum(diffP, 2)} bar`
          : `四轮正常 · 差 ${fmtNum(diffP, 2)} bar`;
      tpmsStatusHtml = `<span class="tpms-health-chip ${cls}">${escapeHtml(txt)}</span>`;
    }

    const estRatioPct = (st.rated_battery_range_km != null && st.est_battery_range_km != null && Number(st.rated_battery_range_km) > 0)
      ? Math.round((Number(st.est_battery_range_km) / Number(st.rated_battery_range_km)) * 100)
      : null;
    const estBadge = st.est_range_source === 'estimated' && st.est_battery_range_km != null
      ? `<span class="est-badge" title="基于近期行程实测电耗动态推算">${estRatioPct != null ? `折算 ${estRatioPct}%` : '估算'}</span>`
      : '';
    const addrDisplay = st.address_short || st.address_name || '暂无定位';
    const addrTitle = st.address_name || '';

    const metaParts = [fullModelBadge, `${car.battery_type || 'LFP'} 电池`];
    if (car.firmware_version) metaParts.push(car.firmware_version);
    const metaLineText = metaParts.join(' · ');

    const status24Meta = {
      offline: { label: '离线/深睡', color: SEMANTIC_COLORS.offline },
      asleep: { label: '休眠', color: SEMANTIC_COLORS.asleep },
      online: { label: '在线', color: SEMANTIC_COLORS.online },
      driving: { label: '行驶', color: SEMANTIC_COLORS.driving },
      charging: { label: '充电', color: SEMANTIC_COLORS.charging },
    };
    const status24List = Array.isArray(data.status_24h) ? data.status_24h : [];
    const status24HasData = status24List.some((x) => Number(x.pct || 0) > 0);
    const rest24Pct = status24HasData
      ? status24List
          .filter((x) => x.state === 'offline' || x.state === 'asleep')
          .reduce((a, b) => a + Number(b.pct || 0), 0)
      : null;
    const status24BarHtml = status24HasData
      ? `
        <div class="status-24h-section cockpit-status-24h">
          <div class="status-24h-head">
            <span>近 24 小时状态占比</span>
            <span>离线 + 休眠 ${fmtNum(rest24Pct, 1)}%</span>
          </div>
          <div class="status-24h-bar">
            ${status24List
              .filter((x) => Number(x.pct || 0) > 0)
              .map((x) => {
                const m = status24Meta[x.state] || { label: x.state, color: '#737780' };
                return `<div class="status-24h-seg" style="width:${Number(x.pct).toFixed(2)}%;background:${m.color};" title="${escapeHtml(m.label)}：${fmtNum(x.hours, 1)} 小时 (${fmtNum(x.pct, 1)}%)"></div>`;
              })
              .join('')}
          </div>
          <div class="status-24h-legend">
            ${status24List
              .filter((x) => Number(x.pct || 0) > 0)
              .map((x) => {
                const m = status24Meta[x.state] || { label: x.state, color: '#737780' };
                return `<span class="status-24h-legend-item"><span class="status-24h-dot" style="background:${m.color};"></span>${escapeHtml(m.label)} <strong>${fmtNum(x.pct, 1)}%</strong></span>`;
              })
              .join('')}
          </div>
        </div>
      `
      : '';

    // Compute 4-cell cockpit summary data (v20261229g)
    const todayDistKm = Number(data.today_distance_km || 0);
    const monthDistKm = Number(data.month_distance_km ?? data.kpi?.month?.distance_km ?? 0);
    const odoSubText = todayDistKm > 0
      ? `今日 +${fmtSep(todayDistKm, 1)} km`
      : monthDistKm > 0
        ? `本月 +${fmtSep(monthDistKm, 1)} km`
        : '累计表显行驶';

    const tempFbTs = (st.outside_temp_is_fallback && st.outside_temp_updated_at_local)
      ? st.outside_temp_updated_at_local
      : ((st.inside_temp_is_fallback && st.inside_temp_updated_at_local) ? st.inside_temp_updated_at_local : null);
    const outTempStr = st.outside_temp != null ? `${fmtNum(st.outside_temp, 1)}°` : '--';
    const inTempStr = st.inside_temp != null ? `${fmtNum(st.inside_temp, 1)}°` : '--';
    const outTempStyle = st.outside_temp != null ? `color:${getTempColor(st.outside_temp)};` : '';
    const inTempStyle = st.inside_temp != null ? `color:${getTempColor(st.inside_temp)};` : '';
    let tempSubText = '空调已关闭';
    let tempSubCls = '';
    if (st.battery_heater_on) {
      tempSubText = st.is_climate_on ? '空调 · 电池预热中' : '预热中';
      tempSubCls = 'is-climate';
    } else if (st.is_climate_on) {
      tempSubText = isWinterCold ? '空调运行中 · 零下低温' : '空调运行中';
      tempSubCls = 'is-climate';
    } else if (isWinterCold) {
      tempSubText = '空调已关闭 · 零下低温';
    } else if (st.outside_temp != null && Number(st.outside_temp) >= 32) {
      tempSubText = '空调已关闭 · 高温环境';
    }

    const cycDistKm = Number(data.current_cycle_distance_km || 0);
    const cycDaysFull = data.days_since_last_full_charge;
    const cycDaysAny = data.days_since_last_charge;
    const cycKwh100 = data.current_cycle_kwh_per_100km;
    let cycSubParts = [];
    if (cycDaysFull != null) {
      cycSubParts.push(cycDaysFull === 0 ? '今日已满充' : `距满充 ${cycDaysFull} 天`);
    } else if (cycDaysAny != null) {
      cycSubParts.push(cycDaysAny === 0 ? '今日已充电' : `距充电 ${cycDaysAny} 天`);
    }
    if (cycKwh100 != null) {
      cycSubParts.push(`均耗 ${fmtNum(cycKwh100, 1)}`);
    }
    const cycSubText = cycSubParts.length ? cycSubParts.join(' · ') : '暂无充电周期';

    const curStateKey = String(st.state || '').toLowerCase();
    const fmtCompactDur = (mins) => {
      const m = Math.max(0, Math.round(Number(mins || 0)));
      if (m < 60) return `${m} 分钟`;
      const h = Math.floor(m / 60);
      const rm = m % 60;
      return rm > 0 ? `${h}h ${rm}m` : `${h}h`;
    };
    let dynTitle = '驻车监测';
    let dynValHtml = '--';
    let dynSubText = '等待状态同步';
    let dynSubCls = '';
    if (curStateKey === 'charging') {
      dynTitle = '正在充电';
      const pKw = data.charger_power_kw;
      dynValHtml = pKw != null ? `${fmtNum(pKw, pKw >= 10 ? 0 : 1)}<small>kW</small>` : '--';
      const added = data.charge_energy_added_kwh;
      const ttf = data.time_to_full_charge_min;
      const parts = [];
      if (added != null) parts.push(`已充 ${fmtNum(added, 1)} 度`);
      if (ttf != null && ttf > 0) parts.push(`预计 ${fmtCompactDur(ttf)}`);
      else if (data.charge_limit_soc != null) parts.push(`目标 ${data.charge_limit_soc}%`);
      dynSubText = parts.length ? parts.join(' · ') : '充电进行中';
      dynSubCls = 'is-ok';
    } else if (curStateKey === 'driving') {
      dynTitle = '正在行驶';
      const spd = data.speed_kmh;
      dynValHtml = spd != null ? `${fmtNum(spd, 0)}<small>km/h</small>` : '--';
      const dKm = data.active_drive_distance_km;
      const dMin = data.active_drive_duration_min;
      const parts = [];
      if (dKm != null) parts.push(`本程 ${fmtNum(dKm, 1)} km`);
      if (dMin != null) parts.push(`${dMin} 分钟`);
      dynSubText = parts.length ? parts.join(' · ') : '行程记录中';
    } else if (data.parked_duration_min != null) {
      dynTitle = '驻车监测';
      const pm = Math.max(0, Math.round(Number(data.parked_duration_min)));
      if (pm < 60) {
        dynValHtml = `${pm}<small>分钟</small>`;
      } else {
        const ph = Math.floor(pm / 60);
        const prm = pm % 60;
        dynValHtml = prm > 0 ? `已停 ${ph}h ${prm}m` : `已停 ${ph}h`;
      }
      const delta = data.parked_soc_delta_pct;
      const coldLock = Boolean(data.parked_cold_lock);
      const coldPct = Number(data.parked_cold_lock_pct || 0);
      if (delta == null) {
        dynSubText = coldLock && coldPct > 0 ? `❄ 低温暂扣 ${coldPct}%` : '期间电量稳定';
        dynSubCls = coldLock ? 'is-cold' : 'is-ok';
      } else if (delta === 0) {
        dynSubText = coldLock && coldPct > 0 ? `期间掉电 0% · ❄暂扣${coldPct}%` : '期间掉电 0%';
        dynSubCls = coldLock ? 'is-cold' : 'is-ok';
      } else if (delta < 0) {
        const drop = Math.abs(delta);
        dynSubText = coldLock && coldPct > 0 ? `期间掉电 ${drop}% · ❄暂扣${coldPct}%` : `期间掉电 ${drop}%`;
        dynSubCls = drop >= 2 ? 'is-warn' : '';
      } else {
        dynSubText = `回温回弹 +${delta}%`;
        dynSubCls = 'is-ok';
      }
    }

    container.innerHTML = `
      <div class="hero-grid cockpit-bento-grid">
        <div class="card cockpit-card">
          <div class="cockpit-top">
            <div class="cockpit-identity">
              <h3 class="cockpit-car-name">${escapeHtml(car.name || '我的特斯拉')}</h3>
              <div class="cockpit-meta-line">${escapeHtml(metaLineText)}</div>
            </div>
            <div class="cockpit-state-wrap">${stateBadge(st.state)}</div>
          </div>

          <div class="cockpit-energy-zone">
            <div class="cockpit-energy-head">
              <div class="cockpit-soc-cluster">
                <span class="cockpit-soc-num">${soc != null ? soc : '--'}</span>
                <span class="cockpit-soc-unit">%</span>
                ${coldLockSocPct > 0 ? `<span class="cockpit-coldlock-tag" title="车机低温锁电暂扣差值（表显 ${soc}% − 可用 ${usableSocRaw}%）">❄ 暂扣 ${fmtNum(coldLockSocPct, 0)}%</span>` : ''}
              </div>
              <div class="cockpit-range-cluster">
                <div class="cockpit-range-primary">
                  <span class="cockpit-range-lbl">表显</span>
                  <strong class="cockpit-range-val">${st.rated_battery_range_km != null ? fmtNum(st.rated_battery_range_km, 0) : '--'} <small>km</small></strong>
                </div>
                <div class="cockpit-range-est">
                  <span>估算 ${st.est_battery_range_km != null ? `${fmtNum(st.est_battery_range_km, 0)} km` : '--'}</span>
                  ${estBadge}
                  ${tipIcon('表显续航按国标/EPA额定工况计算；估算续航结合最近 10 次有效行驶的实测电耗动态推算，冬季更接近实际能跑公里数。')}
                </div>
              </div>
            </div>
            <div class="cockpit-battery-track" role="progressbar" aria-valuenow="${soc != null ? soc : 0}" aria-valuemin="0" aria-valuemax="100" aria-label="当前电池电量">
              <div class="cockpit-battery-fill" style="width:${barFillPct.toFixed(1)}%;background:${barColor};"></div>
              ${coldLockSocPct > 0 ? `<div class="cockpit-battery-coldlock" style="width:${coldLockSocPct.toFixed(1)}%;" title="低温锁电暂扣 ${fmtNum(coldLockSocPct, 0)}%"></div>` : ''}
            </div>
          </div>

          <div class="cockpit-telemetry-band">
            <div class="cockpit-tel-cell">
              <div class="cockpit-tel-head"><span>总里程</span></div>
              <div class="cockpit-tel-val">${st.odometer_km != null ? `${Number(st.odometer_km).toLocaleString()}` : '--'}<small>km</small></div>
              <div class="cockpit-tel-sub">${escapeHtml(odoSubText)}</div>
            </div>
            <div class="cockpit-tel-cell">
              <div class="cockpit-tel-head">
                <span>车内外温度</span>
                ${tempFbTs ? `<span class="cockpit-tel-fb">更新于 ${escapeHtml(tempFbTs.slice(11, 16))}</span>` : ''}
              </div>
              <div class="cockpit-tel-val cockpit-dual-temp">
                <span class="cockpit-dual-temp-item"><span class="cockpit-dual-temp-lbl">外</span><span style="${outTempStyle}">${escapeHtml(outTempStr)}</span></span>
                <span class="cockpit-dual-temp-sep">/</span>
                <span class="cockpit-dual-temp-item"><span class="cockpit-dual-temp-lbl">内</span><span style="${inTempStyle}">${escapeHtml(inTempStr)}</span></span>
              </div>
              <div class="cockpit-tel-sub ${tempSubCls}">${escapeHtml(tempSubText)}</div>
            </div>
            <div class="cockpit-tel-cell">
              <div class="cockpit-tel-head"><span>本箱电实跑</span></div>
              <div class="cockpit-tel-val">${fmtSep(cycDistKm, 1)}<small>km</small></div>
              <div class="cockpit-tel-sub">${escapeHtml(cycSubText)}</div>
            </div>
            <div class="cockpit-tel-cell">
              <div class="cockpit-tel-head"><span>${escapeHtml(dynTitle)}</span></div>
              <div class="cockpit-tel-val">${dynValHtml}</div>
              <div class="cockpit-tel-sub ${dynSubCls}">${escapeHtml(dynSubText)}</div>
            </div>
          </div>

          ${status24BarHtml}

          ${isWinterCold ? `
            <div class="winter-alert cockpit-winter-alert">
              ❄ 冬季低温提示：车外 ${fmtNum(st.outside_temp, 1)} °C，LFP 电池在零下环境可能出现可用表显折损，建议出行前定时预热电池。
            </div>
          ` : ''}
        </div>

        <div class="card loc-tpms-card">
          <div class="overview-card-head">
            <div class="overview-card-head-row">
              <h3 class="card-title">当前位置与四轮胎压${st.tpms_is_fallback && st.tpms_updated_at_local ? `<span class="overview-fb-note">更新于 ${escapeHtml(st.tpms_updated_at_local.slice(11, 16))}</span>` : ''}</h3>
              <div class="tpms-head-actions">
                ${tpmsStatusHtml}
                <button type="button" class="tpms-open-link" data-tpms-open="1" title="查看四轮胎压历史趋势与慢漏气诊断">历史趋势 ↗</button>
              </div>
            </div>
            <span class="card-subtitle" title="${escapeHtml(addrTitle)}">${escapeHtml(addrDisplay)}</span>
          </div>
          <div id="overview-map" class="map-box loc-map-stretch"></div>
          <div class="tpms-grid cockpit-tpms-grid">
            <div class="tpms-wheel clickable" data-tpms-open="1" title="点击查看四轮胎压历史趋势与压差诊断"><span>左前</span><strong>${tpms.fl != null ? `${fmtNum(tpms.fl, 2)} bar` : '--'}</strong></div>
            <div class="tpms-wheel clickable" data-tpms-open="1" title="点击查看四轮胎压历史趋势与压差诊断"><span>右前</span><strong>${tpms.fr != null ? `${fmtNum(tpms.fr, 2)} bar` : '--'}</strong></div>
            <div class="tpms-wheel clickable" data-tpms-open="1" title="点击查看四轮胎压历史趋势与压差诊断"><span>左后</span><strong>${tpms.rl != null ? `${fmtNum(tpms.rl, 2)} bar` : '--'}</strong></div>
            <div class="tpms-wheel clickable" data-tpms-open="1" title="点击查看四轮胎压历史趋势与压差诊断"><span>右后</span><strong>${tpms.rr != null ? `${fmtNum(tpms.rr, 2)} bar` : '--'}</strong></div>
          </div>
        </div>
      </div>

      <section class="overview-kpi-section">
        <div class="overview-kpi-head overview-kpi-standalone-head">
          <div class="overview-kpi-title-wrap">
            <h3 class="overview-kpi-title">用车核心指标</h3>
            <span class="overview-kpi-period" id="overview-kpi-period-label"></span>
          </div>
          <div class="segmented" id="overview-kpi-tabs">
            <button type="button" data-kpi="month" class="${STATE.overviewKpiTab === 'month' ? 'active' : ''}">本月</button>
            <button type="button" data-kpi="year" class="${STATE.overviewKpiTab === 'year' ? 'active' : ''}">本年</button>
            <button type="button" data-kpi="total" class="${STATE.overviewKpiTab === 'total' ? 'active' : ''}">累计</button>
          </div>
        </div>
        <div id="overview-kpi-grid" class="overview-kpi-bento"></div>
      </section>
    `;

    renderOverviewKpiGrid(data, STATE.overviewKpiTab, sym);

    document.getElementById('overview-kpi-tabs').addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-kpi]');
      if (!btn) return;
      STATE.overviewKpiTab = btn.dataset.kpi;
      document.querySelectorAll('#overview-kpi-tabs button').forEach((b) => b.classList.toggle('active', b === btn));
      renderOverviewKpiGrid(data, STATE.overviewKpiTab, sym);
    });

    container.querySelectorAll('[data-tpms-open]').forEach((el) => {
      el.addEventListener('click', () => openTpmsHistoryModal());
    });

    destroyMapInstance('overview');
    const mapEl = document.getElementById('overview-map');
    if (st.latitude != null && st.longitude != null) {
      const m = await mapAdapter.createMap(mapEl, { center: [st.latitude, st.longitude], zoom: 14 });
      if (m) {
        m.setMarker(st, addrDisplay || car.name || '当前位置');
        STATE.maps.overview = m;
      }
    } else {
      mapEl.innerHTML = '<div class="empty-state"><strong>暂无位置坐标</strong>导入历史数据或开启采集后显示车辆位置</div>';
    }
  } catch (err) {
    if (err.status !== 401) {
      container.innerHTML = `<div class="card empty-state"><strong>加载总览失败</strong>${escapeHtml(err.message)}</div>`;
    }
  }
}

async function openTpmsHistoryModal(days = null) {
  const reqDays = days === 30 || days === 90 ? days : (STATE.tpmsDays || 90);
  STATE.tpmsDays = reqDays;
  openModal('四轮胎压历史与健康诊断', `近 ${reqDays} 天按行程末帧追踪 · 低压 < 2.3 bar / 压差 ≥ 0.2 bar 预警`, '<div class="empty-state"><span class="spinner-inline"></span> 正在加载胎压历史数据...</div>');
  try {
    const res = await apiFetch(`/api/tpms/history?days=${reqDays}`);
    const pts = Array.isArray(res.points) ? res.points : [];
    const recent = Array.isArray(res.recent_drives) ? res.recent_drives : [];
    const diag = res.diagnostics || {};
    const cur = res.current || res.latest_drive || {};
    const warnBar = Number(res.low_warning_bar ?? 2.3);
    const diffBar = Number(res.diff_warning_bar ?? 0.2);

    const statusCls = diag.status === 'alert' ? 'is-alert' : (diag.status === 'warn' ? 'is-warn' : 'is-ok');
    const statusIcon = diag.status === 'alert' ? '⚠ ' : (diag.status === 'warn' ? '△ ' : '✓ ');
    const curValHtml = (k, lbl) => {
      const v = cur[k];
      if (v == null) return `<span>${lbl} <strong>--</strong></span>`;
      const isLow = Number(v) < warnBar;
      return `<span>${lbl} <strong class="${isLow ? 'tpms-cell-low' : ''}">${fmtNum(v, 2)}</strong></span>`;
    };
    const barCellCls = (v, isDiffWarn) => {
      if (v != null && Number(v) < warnBar) return ' class="tpms-cell-low"';
      if (isDiffWarn) return ' class="tpms-cell-diff"';
      return '';
    };

    const diagHtml = `
      <div class="tpms-diag-banner ${statusCls}">
        <div class="tpms-diag-title">${statusIcon}${escapeHtml(diag.summary || '胎压状态正常')}</div>
        <div class="tpms-diag-pills">
          ${curValHtml('fl', '左前')}
          ${curValHtml('fr', '右前')}
          ${curValHtml('rl', '左后')}
          ${curValHtml('rr', '右后')}
          <span>前差 <strong>${diag.front_diff != null ? `${fmtNum(diag.front_diff, 2)} bar` : '--'}</strong></span>
          <span>后差 <strong>${diag.rear_diff != null ? `${fmtNum(diag.rear_diff, 2)} bar` : '--'}</strong></span>
          <span>最大压差 <strong class="${diag.overall_diff != null && Number(diag.overall_diff) >= diffBar ? 'tpms-cell-diff' : ''}">${diag.overall_diff != null ? `${fmtNum(diag.overall_diff, 2)} bar` : '--'}</strong></span>
          ${cur.updated_at_local ? `<span>最近采样 <strong>${escapeHtml(cur.updated_at_local.slice(5, 16))}</strong></span>` : ''}
        </div>
      </div>
    `;

    const toolbarHtml = `
      <div class="tpms-modal-toolbar">
        <span class="card-subtitle">共 <strong>${pts.length}</strong> 趟行程含有效胎压 · 点击任意行程可原地查看轨迹</span>
        <div class="segmented" id="tpms-days-toggle">
          <button type="button" data-days="30" class="${reqDays === 30 ? 'active' : ''}">近 30 天</button>
          <button type="button" data-days="90" class="${reqDays === 90 ? 'active' : ''}">近 90 天</button>
        </div>
      </div>
    `;

    const tableRows = recent.map((r) => `
      <tr class="tpms-recent-row" data-tpms-drive-id="${r.drive_id}" title="点击原地查看该趟行程详情">
        <td class="audit-tl-mono">${escapeHtml((r.time_local || '').slice(5, 16))}</td>
        <td>${escapeHtml(r.end_address_short || '--')}</td>
        <td${barCellCls(r.fl, false)}>${r.fl != null ? fmtNum(r.fl, 2) : '--'}</td>
        <td${barCellCls(r.fr, false)}>${r.fr != null ? fmtNum(r.fr, 2) : '--'}</td>
        <td${barCellCls(r.rl, false)}>${r.rl != null ? fmtNum(r.rl, 2) : '--'}</td>
        <td${barCellCls(r.rr, false)}>${r.rr != null ? fmtNum(r.rr, 2) : '--'}</td>
        <td${r.is_diff_warn ? ' class="tpms-cell-diff"' : ''}>${r.max_diff != null ? `${fmtNum(r.max_diff, 2)} bar` : '--'}</td>
        <td style="${r.outside_temp_avg != null ? `color:${getTempColor(r.outside_temp_avg)};font-weight:600;` : ''}">${r.outside_temp_avg != null ? `${fmtNum(r.outside_temp_avg, 1)}°C` : '--'}</td>
      </tr>
    `).join('');

    const mobileCards = recent.map((r) => {
      const mCell = (lbl, val) => {
        const isLow = val != null && Number(val) < warnBar;
        return `<div class="tpms-mcell"><span class="tpms-mcell-lbl">${lbl}</span><strong class="tpms-mcell-val${isLow ? ' tpms-cell-low' : ''}">${val != null ? fmtNum(val, 2) : '--'}</strong><span class="tpms-mcell-unit">bar</span></div>`;
      };
      const tempPart = r.outside_temp_avg != null
        ? `<span style="color:${getTempColor(r.outside_temp_avg)};font-weight:700;">${fmtNum(r.outside_temp_avg, 1)}°C</span>`
        : '';
      return `
      <div class="tpms-mcard" data-tpms-drive-id="${r.drive_id}">
        <div class="tpms-mcard-head">
          <span class="tpms-mcard-title">${escapeHtml((r.time_local || '').slice(5, 16))} · ${escapeHtml(r.end_address_short || '--')}</span>
          <span class="tpms-mcard-meta">${tempPart}<span class="${r.is_diff_warn ? 'tpms-cell-diff' : ''}">最大压差 ${r.max_diff != null ? `${fmtNum(r.max_diff, 2)} bar` : '--'}</span></span>
        </div>
        <div class="tpms-mcard-grid">
          ${mCell('左前', r.fl)}
          ${mCell('右前', r.fr)}
          ${mCell('左后', r.rl)}
          ${mCell('右后', r.rr)}
        </div>
      </div>`;
    }).join('');

    const bodyHtml = pts.length
      ? `
        ${diagHtml}
        ${toolbarHtml}
        <div id="tpms-history-chart" class="chart-box md"></div>
        <div style="margin-top:14px;">
          <div class="card-subtitle" style="margin-bottom:8px;font-weight:600;color:var(--text-primary);">最近行程胎压明细（展示最新 ${recent.length} 趟）</div>
          <div class="table-wrap tpms-desktop-table">
            <table class="data-table">
              <thead><tr><th>时间</th><th>终点</th><th>FL</th><th>FR</th><th>RL</th><th>RR</th><th>最大压差</th><th>气温</th></tr></thead>
              <tbody>${tableRows}</tbody>
            </table>
          </div>
          <div class="tpms-mobile-cards">${mobileCards}</div>
        </div>
      `
      : `${diagHtml}${toolbarHtml}<div class="empty-state">近 ${reqDays} 天暂无含有效胎压的行驶记录</div>`;

    openModal(
      '四轮胎压历史与健康诊断',
      `近 ${reqDays} 天按行程末帧追踪 · 低压 < ${warnBar.toFixed(1)} bar / 压差 ≥ ${diffBar.toFixed(1)} bar 预警`,
      bodyHtml
    );

    const chartEl = document.getElementById('tpms-history-chart');
    if (chartEl) {
      const tpmsChart = renderTpmsHistoryChart(chartEl, res, STATE.theme);
      setTimeout(() => {
        try { tpmsChart?.resize?.(); } catch (_) {}
      }, 80);
    }

    document.getElementById('tpms-days-toggle')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-days]');
      if (!btn) return;
      openTpmsHistoryModal(Number(btn.dataset.days));
    });
    document.getElementById('modal-body')?.querySelectorAll('[data-tpms-drive-id]').forEach((el) => {
      el.addEventListener('click', () => {
        const did = Number(el.dataset.tpmsDriveId);
        if (did) openDriveDetailModal(did, { showLocateBtn: true });
      });
    });
  } catch (err) {
    if (err.status !== 401) {
      openModal('胎压历史加载失败', '', `<div class="empty-state">${escapeHtml(err.message)}</div>`);
    }
  }
}

function renderOverviewKpiGrid(data, tab, sym) {
  const block = (data.kpi && data.kpi[tab]) || {};
  const periodMap = { month: `· ${block.period || '本月'}`, year: `· ${block.period || '本年'}`, total: '· 全历史累计' };
  const labelEl = document.getElementById('overview-kpi-period-label');
  if (labelEl) labelEl.textContent = periodMap[tab] || '';

  const grid = document.getElementById('overview-kpi-grid');
  if (!grid) return;

  const dist = Number(block.distance_km || 0);
  const cost = Number(block.charge_cost || 0);
  const iceCost = Number(block.ice_cost_estimate || 0);
  const savings = Number(block.savings_vs_ice || 0);
  const costPerKm = dist > 0 && cost > 0 ? cost / dist : null;
  const savePct = iceCost > 0 && savings > 0 ? Math.round((savings / iceCost) * 100) : null;

  grid.innerHTML = `
    <div class="kpi-card overview-bento-kpi">
      <div class="kpi-label">行驶里程</div>
      <div class="kpi-value">${fmtSep(block.distance_km, 1)} <small>km</small></div>
      <div class="kpi-sub">${fmtSep(block.drive_count || 0, 0)} 次行程 · ${fmtDuration(block.drive_duration_min)}</div>
    </div>
    <div class="kpi-card overview-bento-kpi">
      <div class="kpi-label">充电电费</div>
      <div class="kpi-value">${escapeHtml(sym)}${fmtSep(block.charge_cost, 2)}</div>
      <div class="kpi-sub">${costPerKm != null ? `折合 ${escapeHtml(sym)}${fmtNum(costPerKm, 2)} / km · ` : ''}${fmtSep(block.charge_count || 0, 0)} 次 · ${fmtSep(block.energy_added_kwh, 1)} 度</div>
    </div>
    <div class="kpi-card overview-bento-kpi">
      <div class="kpi-label"><span>对比油车节省</span>${savePct != null ? `<span class="kpi-save-pill">省 ${savePct}%</span>` : ''}</div>
      <div class="kpi-value" style="color:var(--sem-charging);">${escapeHtml(sym)}${fmtSep(block.savings_vs_ice, 2)}</div>
      <div class="kpi-sub">同程油费估算 ${escapeHtml(sym)}${fmtSep(block.ice_cost_estimate, 2)}</div>
    </div>
    <div class="kpi-card overview-bento-kpi">
      <div class="kpi-label">平均电耗${tipIcon('每行驶 100 公里消耗的电量，15.4 度/百公里 等同于 154 Wh/km，数值越低越省电。')}</div>
      <div class="kpi-value">${block.avg_wh_per_km != null ? `${fmtNum(Number(block.avg_wh_per_km) / 10, 1)} <small>度/百公里</small>` : '--'}</div>
      <div class="kpi-sub">基于表显续航与整车效率核算</div>
    </div>
  `;
}

// ---------------------------------------------------------------------------
// 2. Drives View & Detail Modal
// ---------------------------------------------------------------------------

function renderMiniRouteSvg(pts, driveId) {
  if (!Array.isArray(pts) || pts.length < 2) {
    return `
      <span class="drive-route-thumb is-empty" title="无轨迹坐标点 · 点击查看详情">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M12 21s-6-5.2-6-10a6 6 0 1 1 12 0c0 4.8-6 10-6 10z" />
          <circle cx="12" cy="11" r="2.2" />
        </svg>
      </span>`;
  }
  const gradId = `drg-${driveId}`;
  const coords = pts.map((p) => `${Number(p[0]).toFixed(1)},${Number(p[1]).toFixed(1)}`).join(' ');
  const s = pts[0];
  const e = pts[pts.length - 1];
  return `
    <span class="drive-route-thumb" title="点击查看完整高德地图轨迹">
      <svg viewBox="0 0 100 100" preserveAspectRatio="xMidYMid meet" aria-hidden="true">
        <defs>
          <linearGradient id="${gradId}" x1="0%" y1="0%" x2="100%" y2="100%">
            <stop offset="0%" stop-color="#38bdf8" />
            <stop offset="100%" stop-color="#2563eb" />
          </linearGradient>
        </defs>
        <polyline points="${coords}" fill="none" stroke="url(#${gradId})" stroke-width="7.5" stroke-linecap="round" stroke-linejoin="round" />
        <circle cx="${Number(s[0]).toFixed(1)}" cy="${Number(s[1]).toFixed(1)}" r="7.5" fill="#16a34a" stroke="var(--bg-surface)" stroke-width="2.6" />
        <circle cx="${Number(e[0]).toFixed(1)}" cy="${Number(e[1]).toFixed(1)}" r="7.5" fill="#e82127" stroke="var(--bg-surface)" stroke-width="2.6" />
      </svg>
    </span>`;
}

function renderEffBadgeHtml(pct, decimals = 0) {
  if (pct == null || Number.isNaN(Number(pct))) return '--';
  const v = Number(pct);
  const cls = v >= 95 ? 'is-great' : (v >= 70 ? 'is-good' : (v >= 50 ? 'is-warn' : 'is-low'));
  return `<span class="drive-eff-badge ${cls}">${fmtNum(v, decimals)}%</span>`;
}

function renderDriveConsHtml(whPerKm) {
  if (whPerKm == null || Number.isNaN(Number(whPerKm))) return '--';
  const val = Number(whPerKm) / 10;
  const cls = val < 16.0 ? 'is-eco' : (val >= 25.0 ? 'is-high' : '');
  return `<span class="drive-cons-val ${cls}">${fmtNum(val, 1)} <small>度/百公里</small></span>`;
}

const _DRIVE_BADGE_SVGS = {
  snowflake: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="12" y1="2" x2="12" y2="22"/><line x1="2" y1="12" x2="22" y2="12"/><line x1="4.93" y1="4.93" x2="19.07" y2="19.07"/><line x1="19.07" y1="4.93" x2="4.93" y2="19.07"/><polyline points="10 4 12 6 14 4"/><polyline points="10 20 12 18 14 20"/><polyline points="4 10 6 12 4 14"/><polyline points="20 10 18 12 20 14"/></svg>',
  fan: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="2.2"/><path d="M12 9.8C12 6.5 14.2 4 16.5 4.8c1.4.5 1.8 2.2 1 3.7-.7 1.3-2.5 2-3.7 2.1"/><path d="M14.2 12c3.3 0 5.8 2.2 5 4.5-.5 1.4-2.2 1.8-3.7 1-1.3-.7-2-2.5-2.1-3.7"/><path d="M12 14.2c0 3.3-2.2 5.8-4.5 5-1.4-.5-1.8-2.2-1-3.7.7-1.3 2.5-2 3.7-2.1"/><path d="M9.8 12C6.5 12 4 9.8 4.8 7.5c.5-1.4 2.2-1.8 3.7-1 1.3.7 2 2.5 2.1 3.7"/></svg>',
  heat: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 19c-1.5-2 1.5-4 0-6s1.5-4 0-6"/><path d="M12 19c-1.5-2 1.5-4 0-6s1.5-4 0-6"/><path d="M17 19c-1.5-2 1.5-4 0-6s1.5-4 0-6"/></svg>',
};

function renderDriveStatusBadgesHtml(item, opts = {}) {
  if (!item) return '';
  const hasColdLock = Boolean(item.has_cold_lock ?? (Number(item.cold_lock_pct || 0) > 0));
  const releasedPct = Number(item.cold_lock_released_pct || 0);
  const lockPct = Number(item.cold_lock_pct || 0);
  const hasClimate = Boolean(item.has_climate ?? item.has_climate_on ?? (Number(item.climate_on_ratio_pct || 0) > 0));
  const hasBatteryHeat = Boolean(
    item.has_battery_heating ?? item.has_battery_heater ?? (Number(item.battery_heater_ratio_pct || 0) > 0)
  );
  const parts = [];
  if (hasColdLock) {
    const label = releasedPct > 0 ? `锁电释放 +${releasedPct}%` : '低温锁电';
    const tip = lockPct > 0
      ? `车机蓝雪花状态：电池低温锁电（表显高于可用电量 ${lockPct}%）${releasedPct > 0 ? `，本趟随行车升温已释放 +${releasedPct}%` : '，随行车升温逐步释放'}`
      : '车机蓝雪花状态：电池低温锁电（表显高于可用电量），随行车升温逐步释放';
    parts.push(`<span class="drive-status-badge is-cold-lock" title="${escapeHtml(tip)}">${_DRIVE_BADGE_SVGS.snowflake}<span>${escapeHtml(label)}</span></span>`);
  }
  if (hasClimate) {
    const climRatio = item.climate_on_ratio_pct != null ? `（开启占比 ${fmtNum(item.climate_on_ratio_pct, 0)}%）` : '';
    parts.push(`<span class="drive-status-badge is-climate" title="行程中开启车厢空调${escapeHtml(climRatio)}">${_DRIVE_BADGE_SVGS.fan}<span>空调</span></span>`);
  }
  if (hasBatteryHeat) {
    const heatRatio = item.battery_heater_ratio_pct != null ? `（开启占比 ${fmtNum(item.battery_heater_ratio_pct, 0)}%）` : '';
    parts.push(`<span class="drive-status-badge is-battery-heat" title="行程中开启电池加热/超充预热${escapeHtml(heatRatio)}">${_DRIVE_BADGE_SVGS.heat}<span>电池加热</span></span>`);
  }
  if (!parts.length) return '';
  const extraCls = opts.inline ? ' is-inline' : opts.modal ? ' is-modal' : '';
  return `<div class="drive-badge-row${extraCls}">${parts.join('')}</div>`;
}

function renderDriveTempHtml(temp, badgesHtml = '') {
  const tempLine = (temp == null || Number.isNaN(Number(temp)))
    ? '<span>--</span>'
    : `<span class="drive-temp-val" style="color:${getTempColor(temp)};">${fmtNum(Number(temp), 1)} °C</span>`;
  if (!badgesHtml) return tempLine;
  return `<div class="drive-temp-stack">${tempLine}${badgesHtml}</div>`;
}

function renderDualEndpointHtml(startShort, startFull, endShort, endFull) {
  return `
    <div class="drive-endpoints">
      <div class="drive-ep-row" title="${escapeHtml(startFull || startShort)}">
        <span class="drive-ep-dot is-start"></span>
        <span class="drive-ep-text">${escapeHtml(startShort)}</span>
      </div>
      <div class="drive-ep-row" title="${escapeHtml(endFull || endShort)}">
        <span class="drive-ep-dot is-end"></span>
        <span class="drive-ep-text">${escapeHtml(endShort)}</span>
      </div>
    </div>`;
}

function getLocalDateKey(offsetDays = 0) {
  const dt = new Date(Date.now() + offsetDays * 86400000);
  const y = dt.getFullYear();
  const m = String(dt.getMonth() + 1).padStart(2, '0');
  const d = String(dt.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

// ---------------------------------------------------------------------------
// Drive Odometer Audit (行程里程审计)
// ---------------------------------------------------------------------------

const _AUDIT_RANGES = [
  { days: 30, label: '近 30 天' },
  { days: 90, label: '近 90 天' },
  { days: 365, label: '近 1 年' },
  { days: 0, label: '全部' },
];

function fmtDurationHuman(seconds) {
  if (seconds == null || !Number.isFinite(Number(seconds))) return '--';
  const total = Math.max(0, Math.round(Number(seconds)));
  if (total < 60) return `${total} 秒`;
  if (total < 3600) {
    const mins = Math.floor(total / 60);
    const secs = total % 60;
    return secs === 0 ? `${mins} 分钟` : `${mins} 分 ${secs} 秒`;
  }
  const totalMins = Math.floor(total / 60);
  if (totalMins < 1440) {
    const hrs = Math.floor(totalMins / 60);
    const mins = totalMins % 60;
    return mins === 0 ? `${hrs} 小时` : `${hrs} 小时 ${mins} 分钟`;
  }
  const days = Math.floor(totalMins / 1440);
  const remMins = totalMins % 1440;
  const hrs = Math.floor(remMins / 60);
  const mins = remMins % 60;
  const parts = [`${days} 天`];
  if (hrs > 0) parts.push(`${hrs} 小时`);
  if (mins > 0) parts.push(`${mins} 分钟`);
  return parts.join(' ');
}

function renderDriveAuditBadgeHtml(item, opts = {}) {
  if (!item) return '';
  if (!item.audit_flagged) {
    if (opts.modal && item.audit_dismissed) {
      return '<div class="drive-badge-row is-modal"><span class="drive-status-badge is-odo-audit-dismissed" title="该里程差异已标记为已知并归档">里程差异已归档</span></div>';
    }
    return '';
  }
  const det = item.audit_detail || {};
  const parts = [];
  const tips = [];
  const fmtKm = (v) => (v == null ? '--' : fmtNum(v, 2));
  if (item.has_gap_before) {
    parts.push(`前序漏计 +${fmtNum(item.gap_before_km, 2)} km`);
    const gapHint = det.gap_seconds != null ? `（间隔 ${fmtDurationHuman(det.gap_seconds)}）` : '';
    tips.push(`上一程终点表显 ${fmtKm(det.prev_end_km)} km → 本程起点表显 ${fmtKm(det.start_km)} km${gapHint}`);
  }
  if (item.has_odo_diff) {
    const diff = Number(item.odo_diff_km || 0);
    parts.push(diff >= 0 ? `表显多增 +${fmtNum(diff, 2)} km` : `记录偏多 ${fmtNum(diff, 2)} km`);
    tips.push(`本程起止表显 ${fmtKm(det.start_km)} → ${fmtKm(det.end_km)} km（增量 ${fmtKm(det.odo_delta_km)} km），行程记录 ${fmtKm(det.recorded_km)} km`);
  }
  if (!parts.length) return '';
  const extraCls = opts.modal ? ' is-modal' : '';
  return `<div class="drive-badge-row${extraCls}">${parts
    .map((p) => `<span class="drive-status-badge is-odo-audit" title="${escapeHtml(tips.join('；'))}">${escapeHtml(p)}</span>`)
    .join('')}</div>`;
}

function _buildAuditIssueRowHtml(it, { isAdmin, isDismissed }) {
  const lines = [];
  if (it.has_odo_diff) {
    const diff = Number(it.odo_diff_km || 0);
    lines.push(`记录 ${fmtNum(it.recorded_km, 1)} km / 表显增量 +${fmtNum(it.odo_delta_km, 1)} km / 缺口 ${diff >= 0 ? '+' : ''}${fmtNum(diff, 1)} km`);
  }
  if (it.has_gap_before) {
    const gapSecStr = it.gap_seconds != null ? ` · 间隔 ${fmtDurationHuman(it.gap_seconds)}` : '';
    lines.push(`前序漏计 +${fmtNum(it.gap_before_km, 2)} km（上一程终点 ${fmtNum(it.prev_end_km, 1)} → 本程起点 ${fmtNum(it.start_km, 1)}${gapSecStr}）`);
  }
  const tags = (it.causes || []).map((c) => `<span class="drive-audit-tag${isDismissed ? ' is-muted' : ''}">${escapeHtml(c)}</span>`).join('');
  const btns = [];
  if (isAdmin) {
    if (!isDismissed && it.can_merge && it.prev_drive_id) {
      btns.push(
        `<button type="button" class="btn btn-primary btn-xs drive-audit-merge-btn" data-prev-id="${it.prev_drive_id}" data-next-id="${it.drive_id}">合并两段行程</button>`
      );
    }
    if (!isDismissed) {
      btns.push(
        `<button type="button" class="btn btn-ghost btn-xs drive-audit-dismiss-btn" data-issue-key="${escapeHtml(it.issue_key || '')}" data-issue-type="${escapeHtml(it.issue_type || 'gap_before')}" data-drive-id="${it.drive_id}" data-prev-id="${it.prev_drive_id ?? ''}">已知/归档</button>`
      );
    } else {
      btns.push(
        `<button type="button" class="btn btn-ghost btn-xs drive-audit-restore-btn" data-issue-key="${escapeHtml(it.issue_key || '')}">恢复</button>`
      );
    }
  }
  btns.push(`<button type="button" class="btn btn-ghost btn-xs drive-audit-view-btn" data-view-drive-id="${it.drive_id}">查看 ↗</button>`);
  return `<tr class="${isDismissed ? 'drive-audit-row-dismissed' : ''}">
    <td class="drive-audit-time">${escapeHtml((it.start_date_local || '').slice(5, 16))}</td>
    <td>${lines.map((l) => `<div>${escapeHtml(l)}</div>`).join('')}</td>
    <td>${tags}${isDismissed ? '<span class="drive-audit-tag is-archived">已归档</span>' : ''}</td>
    <td class="drive-audit-actions-cell"><div class="drive-audit-actions">${btns.join('')}</div></td>
  </tr>`;
}

function renderDriveAuditBar(res) {
  const s = res.summary || {};
  const days = Number(res.days ?? STATE.driveAuditDays);
  const rangeLabel = (_AUDIT_RANGES.find((r) => r.days === days) || _AUDIT_RANGES[0]).label;
  const isAdmin = STATE.userRole === 'admin';
  const seg = `<div class="segmented drive-audit-seg" role="tablist" aria-label="里程审计时间范围">${_AUDIT_RANGES.map(
    (r) => `<button type="button" data-audit-days="${r.days}" class="${r.days === days ? 'active' : ''}">${r.label}</button>`
  ).join('')}</div>`;
  const isWarn = s.status === 'warn';
  const dismissedCount = Number(s.dismissed_count || 0);
  const dismissedIssues = res.dismissed_issues || [];
  const tailObj = res.tail && res.tail.flagged ? res.tail : null;
  const tailActive = tailObj && !tailObj.dismissed ? tailObj : null;
  const tailDismissed = tailObj && tailObj.dismissed ? tailObj : null;

  const buildDismissedSectionHtml = () => {
    if (dismissedCount <= 0) return '';
    const dRows = dismissedIssues.map((it) => _buildAuditIssueRowHtml(it, { isAdmin, isDismissed: true })).join('');
    const dTail = tailDismissed
      ? `<div class="drive-audit-tail is-dismissed">
          <span>[已归档] 末段未记录里程 <strong>+${fmtNum(tailDismissed.tail_unrecorded_km, 2)} km</strong>（最新表显 ${fmtNum(tailDismissed.latest_odometer_km, 1)} km，最后一程终点 ${fmtNum(tailDismissed.last_end_km, 1)} km）</span>
          ${isAdmin ? `<button type="button" class="btn btn-ghost btn-xs drive-audit-restore-btn" data-issue-key="${escapeHtml(tailDismissed.issue_key || '')}">恢复</button>` : ''}
        </div>`
      : '';
    return `<div class="drive-audit-dismissed-section">
      ${dTail}
      ${dRows ? `<div class="table-wrap"><table class="data-table drive-audit-table"><thead><tr><th>发生时间</th><th>已归档里程口径</th><th>归因</th><th>操作</th></tr></thead><tbody>${dRows}</tbody></table></div>` : ''}
    </div>`;
  };

  if (!isWarn) {
    const showArch = Boolean(STATE.driveAuditShowDismissed && dismissedCount > 0);
    const archNote = dismissedCount > 0 ? ` · 已归档 ${fmtSep(dismissedCount, 0)} 项` : ' · 0 处漏计缺口';
    const archBtn =
      dismissedCount > 0
        ? `<button type="button" class="btn btn-ghost btn-sm drive-audit-toggle" id="drive-audit-dismissed-toggle">${showArch ? '收起已归档 ▴' : `已归档 (${fmtSep(dismissedCount, 0)}) ▾`}</button>`
        : '';
    return `<div class="drive-audit-bar is-ok">
      <div class="drive-audit-head">
        <span class="drive-audit-dot"></span>
        <span class="drive-audit-text">${rangeLabel}里程审计正常${archNote}</span>
        ${archBtn}
        ${seg}
      </div>
      ${showArch ? `<div class="drive-audit-body">${buildDismissedSectionHtml()}</div>` : ''}
    </div>`;
  }

  const open = Boolean(STATE.driveAuditOpen);
  const items = res.active_issues || res.items || [];
  const rowsHtml = items.map((it) => _buildAuditIssueRowHtml(it, { isAdmin, isDismissed: false })).join('');
  const tailHtml = tailActive
    ? `<div class="drive-audit-tail">
        <span>最新行程之后存在未记录里程 <strong>+${fmtNum(tailActive.tail_unrecorded_km, 2)} km</strong>（最新表显 ${fmtNum(tailActive.latest_odometer_km, 1)} km，最后一程终点 ${fmtNum(tailActive.last_end_km, 1)} km）</span>
        ${isAdmin ? `<button type="button" class="btn btn-ghost btn-xs drive-audit-dismiss-btn" data-issue-key="${escapeHtml(tailActive.issue_key || '')}" data-issue-type="tail" data-drive-id="${tailActive.last_drive_id}" data-prev-id="">已知/归档</button>` : ''}
      </div>`
    : '';
  const dismissedToggleHtml =
    dismissedCount > 0
      ? `<label class="drive-audit-arch-check"><input type="checkbox" id="drive-audit-show-dismissed" ${STATE.driveAuditShowDismissed ? 'checked' : ''} /><span>显示已归档项 (${fmtSep(dismissedCount, 0)})</span></label>`
      : '';
  return `<div class="drive-audit-bar is-warn${open ? ' is-open' : ''}">
    <div class="drive-audit-head">
      <span class="drive-audit-dot"></span>
      <span class="drive-audit-text">${rangeLabel}里程审计：<strong>${fmtSep(s.anomaly_count || 0, 0)} 处异常</strong> · 累计漏计 <strong>${fmtNum(s.total_missing_km, 1)} km</strong>${dismissedCount > 0 ? ` <span class="drive-audit-arch-pill">已归档 ${fmtSep(dismissedCount, 0)}</span>` : ''}${tipIcon('行程前漏计 = 本程起点表显 − 上一程终点表显；单程偏差 = (终点表显 − 起点表显) − 本程记录里程；末段尾差 = 最新表显 − 最后一程终点。阈值 0.2 km，仅基于行程表只读核算。')}</span>
      <button type="button" class="btn btn-ghost btn-sm drive-audit-toggle" id="drive-audit-toggle">${open ? '收起明细 ▴' : '展开明细 ▾'}</button>
      ${seg}
    </div>
    <div class="drive-audit-body${open ? '' : ' hidden'}">
      ${tailHtml}
      ${rowsHtml ? `<div class="table-wrap"><table class="data-table drive-audit-table"><thead><tr><th>发生时间</th><th>里程口径</th><th>自动归因</th><th>操作</th></tr></thead><tbody>${rowsHtml}</tbody></table></div>` : ''}
      ${dismissedToggleHtml}
      ${STATE.driveAuditShowDismissed ? buildDismissedSectionHtml() : ''}
    </div>
  </div>`;
}

function openDriveMergeConfirmModal(item) {
  const prevKm = item.prev_recorded_km != null ? fmtNum(item.prev_recorded_km, 2) : '--';
  const nextKm = item.recorded_km != null ? fmtNum(item.recorded_km, 2) : '--';
  const gapKm = item.gap_before_km != null ? fmtNum(item.gap_before_km, 2) : '0.00';
  const mergedKm = item.estimated_merged_km != null ? fmtNum(item.estimated_merged_km, 2) : '--';
  const gapSec = item.gap_seconds != null ? fmtDurationHuman(item.gap_seconds) : '--';
  const prevSpan = `${escapeHtml((item.prev_start_date_local || '').slice(5, 16))} → ${escapeHtml((item.prev_end_date_local || '').slice(11, 16))}`;
  const nextSpan = `${escapeHtml((item.start_date_local || '').slice(5, 16))} → ${escapeHtml((item.end_date_local || '').slice(11, 16))}`;

  const html = `<div class="drive-merge-preview">
    <div class="drive-merge-grid">
      <div class="drive-merge-card">
        <div class="drive-merge-label">前段行程 #${item.prev_drive_id}</div>
        <div class="drive-merge-val">${prevKm} km</div>
        <div class="drive-merge-sub">${prevSpan}</div>
      </div>
      <div class="drive-merge-card">
        <div class="drive-merge-label">后段行程 #${item.drive_id}</div>
        <div class="drive-merge-val">${nextKm} km</div>
        <div class="drive-merge-sub">${nextSpan}</div>
      </div>
      <div class="drive-merge-card is-highlight">
        <div class="drive-merge-label">合并后总里程</div>
        <div class="drive-merge-val">${mergedKm} km</div>
        <div class="drive-merge-sub">间隔 ${escapeHtml(gapSec)} · 吃回盲区 +${gapKm} km</div>
      </div>
    </div>
    <p class="drive-merge-note">安全确认：合并将在单个原子事务内完成——后段轨迹点将归入前段并移除重复切分记录，同时按首尾表显重算里程与能耗汇总，不破坏休眠时间轴。此操作不可撤销。</p>
    <div class="drive-merge-footer">
      <button type="button" class="btn btn-ghost" id="btn-cancel-drive-merge">取消</button>
      <button type="button" class="btn btn-primary" id="btn-confirm-drive-merge">确认合并两段行程</button>
    </div>
  </div>`;

  openModal('合并相邻误切行程', `前段 #${item.prev_drive_id} + 后段 #${item.drive_id}`, html);
  document.getElementById('btn-cancel-drive-merge')?.addEventListener('click', closeModal);
  const confirmBtn = document.getElementById('btn-confirm-drive-merge');
  confirmBtn?.addEventListener('click', async () => {
    if (confirmBtn.disabled) return;
    confirmBtn.disabled = true;
    confirmBtn.textContent = '正在合并...';
    try {
      const resp = await apiFetch('/api/drives/merge', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          prev_drive_id: Number(item.prev_drive_id),
          next_drive_id: Number(item.drive_id),
        }),
      });
      closeModal();
      const r = resp?.result || {};
      toast(
        `已合并行程 #${r.merged_drive_id}，合并后 ${fmtNum(r.merged_distance_km, 2)} km（吃回盲区 +${fmtNum(r.recovered_gap_km, 2)} km）`,
        'success',
        4600
      );
      await Promise.all([loadDriveAuditBar(), loadDrivesView(STATE.drivesPage)]);
    } catch (err) {
      confirmBtn.disabled = false;
      confirmBtn.textContent = '确认合并两段行程';
      toast(`合并失败：${err.message || '未知错误'}`, 'error', 4600);
    }
  });
}

async function loadDriveAuditBar() {
  const host = document.getElementById('drives-audit-bar');
  if (!host) return;
  try {
    const res = await apiFetch(`/api/drives/audit?days=${STATE.driveAuditDays}`);
    host.innerHTML = renderDriveAuditBar(res);
    loadDriveAuditBarBind(host, res);
  } catch (err) {
    host.innerHTML = '';
  }
}

function loadDriveAuditBarBind(host, res) {
  const allItems = [...(res.active_issues || res.items || []), ...(res.dismissed_issues || [])];

  host.querySelectorAll('button[data-audit-days]').forEach((b) =>
    b.addEventListener('click', () => {
      STATE.driveAuditDays = Number(b.dataset.auditDays);
      loadDriveAuditBar();
    })
  );
  host.querySelector('#drive-audit-toggle')?.addEventListener('click', () => {
    STATE.driveAuditOpen = !STATE.driveAuditOpen;
    host.innerHTML = renderDriveAuditBar(res);
    loadDriveAuditBarBind(host, res);
  });
  host.querySelector('#drive-audit-dismissed-toggle')?.addEventListener('click', () => {
    STATE.driveAuditShowDismissed = !STATE.driveAuditShowDismissed;
    host.innerHTML = renderDriveAuditBar(res);
    loadDriveAuditBarBind(host, res);
  });
  host.querySelector('#drive-audit-show-dismissed')?.addEventListener('change', (e) => {
    STATE.driveAuditShowDismissed = Boolean(e.target.checked);
    host.innerHTML = renderDriveAuditBar(res);
    loadDriveAuditBarBind(host, res);
  });
  host.querySelectorAll('.drive-audit-view-btn').forEach((btn) =>
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      openDriveDetailModal(Number(btn.dataset.viewDriveId));
    })
  );
  host.querySelectorAll('.drive-audit-merge-btn').forEach((btn) =>
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const prevId = Number(btn.dataset.prevId);
      const nextId = Number(btn.dataset.nextId);
      const match = allItems.find((it) => Number(it.prev_drive_id) === prevId && Number(it.drive_id) === nextId);
      if (match) openDriveMergeConfirmModal(match);
    })
  );
  host.querySelectorAll('.drive-audit-dismiss-btn').forEach((btn) =>
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      if (btn.disabled) return;
      const issueKey = btn.dataset.issueKey;
      if (!issueKey) {
        toast('归档失败：缺少异常标识键', 'error');
        return;
      }
      const origText = btn.textContent;
      btn.disabled = true;
      btn.textContent = '归档中...';
      try {
        await apiFetch('/api/drives/audit/dismiss', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            issue_key: issueKey,
            issue_type: btn.dataset.issueType || 'gap_before',
            drive_id: btn.dataset.driveId ? Number(btn.dataset.driveId) : null,
            prev_drive_id: btn.dataset.prevId ? Number(btn.dataset.prevId) : null,
          }),
        });
        toast('已标记为已知并归档', 'success');
        await Promise.all([loadDriveAuditBar(), loadDrivesView(STATE.drivesPage)]);
      } catch (err) {
        btn.disabled = false;
        btn.textContent = origText;
        toast(`归档失败：${err.message || '未知错误'}`, 'error', 4600);
      }
    })
  );
  host.querySelectorAll('.drive-audit-restore-btn').forEach((btn) =>
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      if (btn.disabled) return;
      const issueKey = btn.dataset.issueKey;
      if (!issueKey) {
        toast('恢复失败：缺少异常标识键', 'error');
        return;
      }
      const origText = btn.textContent;
      btn.disabled = true;
      btn.textContent = '恢复中...';
      try {
        await apiFetch(`/api/drives/audit/dismiss?issue_key=${encodeURIComponent(issueKey)}`, {
          method: 'DELETE',
        });
        toast('已恢复该异常提示', 'success');
        await Promise.all([loadDriveAuditBar(), loadDrivesView(STATE.drivesPage)]);
      } catch (err) {
        btn.disabled = false;
        btn.textContent = origText;
        toast(`恢复失败：${err.message || '未知错误'}`, 'error', 4600);
      }
    })
  );
}

function navigateToDriveAudit() {
  STATE.driveAuditOpen = true;
  STATE.drivesTab = 'list';
  STATE.drivesSection = 'records';
  document.querySelectorAll('#drives-mode-tabs button').forEach((b) =>
    b.classList.toggle('active', b.dataset.drivesTab === 'list')
  );
  switchView('drives');
  setTimeout(() => document.getElementById('drives-audit-bar')?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 350);
}

async function loadDrivesView(page = STATE.drivesPage) {
  const recPane = document.getElementById('drives-records-pane');
  const fpPane = document.getElementById('drives-footprint-pane');
  const isFp = STATE.drivesTab === 'footprint';
  if (recPane) recPane.classList.toggle('hidden', isFp);
  if (fpPane) fpPane.classList.toggle('hidden', !isFp);

  if (isFp) {
    await loadDrivesFootprintPane();
    return;
  }

  const filterCard = document.getElementById('drives-filter-card');
  if (filterCard) filterCard.classList.toggle('hidden', STATE.drivesTab !== 'list');
  const auditBar = document.getElementById('drives-audit-bar');
  if (auditBar) auditBar.classList.toggle('hidden', STATE.drivesTab !== 'list');

  if (STATE.drivesTab === 'timeline') {
    await loadTimelineView();
    return;
  }
  if (STATE.drivesTab === 'cycles') {
    await loadCyclesView();
    return;
  }

  STATE.drivesPage = page;
  loadDriveAuditBar();
  const container = document.getElementById('drives-list-container');
  const params = new URLSearchParams({
    page: String(page),
    page_size: '25',
    hide_short: STATE.drivesHideShort ? 'true' : 'false',
  });
  const kw = document.getElementById('drives-keyword')?.value?.trim();
  const sDate = document.getElementById('drives-start-date')?.value;
  const eDate = document.getElementById('drives-end-date')?.value;
  const minDist = document.getElementById('drives-min-dist')?.value;
  if (kw) params.set('keyword', kw);
  if (sDate) params.set('start_date', sDate);
  if (eDate) params.set('end_date', eDate);
  if (minDist) params.set('min_distance', minDist);

  try {
    const res = await apiFetch(`/api/drives?${params.toString()}`);
    STATE.lastDrivesRes = res;
    const hiddenHint = document.getElementById('drives-hidden-hint');
    if (hiddenHint) {
      hiddenHint.textContent = res.hidden_short_count > 0 ? `已隐藏 ${res.hidden_short_count} 条极短挪车` : '';
    }
    const sum = res.summary || {
      total_drives: res.total || 0,
      total_distance_km: 0,
      total_energy_kwh: 0,
      avg_consumption_kwh_per_100km: null,
      avg_efficiency_pct: null,
    };
    const items = res.items || [];
    const kpiHtml = `
      <div class="drives-kpi-grid">
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">行程总数</div>
          <div class="kpi-value">${fmtSep(sum.total_drives || 0, 0)} <small>趟</small></div>
          <div class="kpi-sub">${res.hidden_short_count > 0 ? `已过滤 ${fmtSep(res.hidden_short_count, 0)} 条极短挪车` : '当前筛选条件匹配'}</div>
        </div>
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">累计里程</div>
          <div class="kpi-value">${fmtSep(sum.total_distance_km || 0, 1)} <small>km</small></div>
          <div class="kpi-sub">单页展示 ${items.length} 条 · 第 ${res.page || 1} 页</div>
        </div>
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">累计耗电</div>
          <div class="kpi-value">${fmtSep(sum.total_energy_kwh || 0, 1)} <small>度</small></div>
          <div class="kpi-sub">按表显续航变化与整车效率核算</div>
        </div>
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">综合电耗${tipIcon('当前筛选行程的里程加权平均百公里电耗（度/百公里）。')}</div>
          <div class="kpi-value">${sum.avg_consumption_kwh_per_100km != null ? `${fmtNum(sum.avg_consumption_kwh_per_100km, 1)} <small>度/百公里</small>` : '--'}</div>
          <div class="kpi-sub">综合达成率 ${sum.avg_efficiency_pct != null ? `${fmtNum(sum.avg_efficiency_pct, 1)}%` : '--'}</div>
        </div>
      </div>
    `;

    if (!items.length) {
      container.innerHTML = `${kpiHtml}<div class="card empty-state"><strong>暂无符合条件的行程记录</strong>尝试清空筛选条件，或在「采集与设置」中导入历史数据。</div>`;
      return;
    }

    const rowsHtml = items
      .map((d) => {
        const startShort = d.start_address_short || d.start_address || '未知起点';
        const endShort = d.end_address_short || d.end_address || '未知终点';
        const socStr = d.start_battery_level != null || d.end_battery_level != null
          ? `${d.start_battery_level ?? '--'}% → ${d.end_battery_level ?? '--'}%`
          : '--';
        const energySub = d.energy_used_kwh != null ? `-${fmtNum(d.energy_used_kwh, 2)} 度` : '';
        const badgesHtml = renderDriveStatusBadgesHtml(d) + renderDriveAuditBadgeHtml(d);
        return `
      <tr class="clickable drive-list-row" data-drive-id="${d.id}">
        <td class="drive-thumb-cell">${renderMiniRouteSvg(d.route_points, d.id)}</td>
        <td class="drive-time-cell">
          <strong>${escapeHtml((d.start_date_local || '').slice(0, 16))}</strong>
          <div class="card-subtitle">${fmtDuration(d.duration_min)}</div>
        </td>
        <td class="drive-ep-cell">${renderDualEndpointHtml(startShort, d.start_address, endShort, d.end_address)}</td>
        <td class="drive-dist-cell"><strong>${fmtNum(d.distance_km, 2)}</strong> <small class="muted-unit">km</small></td>
        <td class="drive-soc-cell">
          <div>${escapeHtml(socStr)}</div>
          ${energySub ? `<div class="card-subtitle">${escapeHtml(energySub)}</div>` : ''}
        </td>
        <td class="drive-cons-cell">${renderDriveConsHtml(d.avg_wh_per_km)}</td>
        <td class="drive-eff-cell">${renderEffBadgeHtml(d.range_efficiency_pct, 0)}</td>
        <td class="drive-temp-cell">${renderDriveTempHtml(d.outside_temp_avg, badgesHtml)}</td>
        <td class="drive-speed-cell" style="white-space:nowrap;">${d.speed_max != null ? `${d.speed_max} <small class="muted-unit">km/h</small>` : '--'}</td>
      </tr>`;
      })
      .join('');

    container.innerHTML = `
      ${kpiHtml}
      <div class="card">
        <div class="table-wrap">
          <table class="data-table drives-refined-table">
            <thead>
              <tr>
                <th style="width:92px;">路线</th>
                <th>出发时间</th>
                <th>起止地点</th>
                <th>里程</th>
                <th>SOC / 耗电</th>
                <th><span class="battery-inline-label">平均电耗${tipIcon('每行驶 100 公里消耗的电量，15.4 度/百公里 等同于 154 Wh/km；<16.0 绿、≥25.0 橙提醒。')}</span></th>
                <th><span class="battery-inline-label">续航达成率${tipIcon('实际行驶里程 ÷ 表显消耗续航 × 100%；≥95% 绿、70–94% 浅蓝、50–69% 暖橙、<50% 柔和红。')}</span></th>
                <th>平均气温</th>
                <th>极速</th>
              </tr>
            </thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
        <div class="pagination">
          <span>共 ${fmtSep(res.total || 0, 0)} 条行程 · 第 ${res.page} / ${res.pages} 页</span>
          <div class="pagination-btns">
            <button class="btn btn-secondary btn-sm" id="drives-prev-btn" ${res.page <= 1 ? 'disabled' : ''}>上一页</button>
            <button class="btn btn-secondary btn-sm" id="drives-next-btn" ${res.page >= res.pages ? 'disabled' : ''}>下一页</button>
          </div>
        </div>
      </div>
    `;

    container.querySelectorAll('tr[data-drive-id]').forEach((tr) => {
      tr.addEventListener('click', () => openDriveDetailModal(Number(tr.dataset.driveId)));
    });
    document.getElementById('drives-prev-btn')?.addEventListener('click', () => loadDrivesView(res.page - 1));
    document.getElementById('drives-next-btn')?.addEventListener('click', () => loadDrivesView(res.page + 1));
  } catch (err) {
    if (err.status !== 401) {
      container.innerHTML = `<div class="card empty-state"><strong>加载行程列表失败</strong>${escapeHtml(err.message)}</div>`;
    }
  }
}

async function loadTimelineView() {
  const container = document.getElementById('drives-list-container');
  container.innerHTML = '<div class="card empty-state"><span class="spinner-inline"></span> 正在加载用车时间流...</div>';
  try {
    const params = new URLSearchParams({
      limit: '100',
      offset: '0',
      hide_short: STATE.drivesHideShort ? 'true' : 'false',
      hide_invalid: STATE.chargesHideInvalid ? 'true' : 'false',
    });
    const res = await apiFetch(`/api/timeline?${params.toString()}`);
    const allItems = res.items || [];
    const hideParks = Boolean(STATE.drivesTimelineHideParks);
    const hiddenParkCount = hideParks ? allItems.filter((it) => it.type === 'park').length : 0;
    const items = hideParks ? allItems.filter((it) => it.type !== 'park') : allItems;
    if (!items.length && !allItems.length) {
      container.innerHTML = '<div class="card empty-state"><strong>暂无时间流事件</strong></div>';
      return;
    }

    const todayKey = getLocalDateKey(0);
    const yestKey = getLocalDateKey(-1);
    const groups = [];
    const groupMap = new Map();
    let totalDrives = 0;
    let totalCharges = 0;
    let totalParks = 0;
    let totalDistKm = 0;
    let totalDriveEnKwh = 0;
    let totalChargeEnKwh = 0;

    for (const it of items) {
      const dk = (it.start_date_local || '').slice(0, 10) || '未知日期';
      let g = groupMap.get(dk);
      if (!g) {
        g = {
          dateKey: dk,
          items: [],
          drives: 0,
          charges: 0,
          parks: 0,
          distKm: 0,
          driveEnKwh: 0,
          chargeEnKwh: 0,
        };
        groupMap.set(dk, g);
        groups.push(g);
      }
      g.items.push(it);
      if (it.type === 'drive') {
        g.drives += 1;
        totalDrives += 1;
        const dVal = Number(it.distance_km || 0);
        const eVal = Number(it.energy_kwh || 0);
        g.distKm += dVal;
        totalDistKm += dVal;
        if (it.energy_kwh != null && eVal > 0) {
          g.driveEnKwh += eVal;
          totalDriveEnKwh += eVal;
        }
      } else if (it.type === 'charge') {
        g.charges += 1;
        totalCharges += 1;
        const cVal = Number(it.energy_kwh || 0);
        if (it.energy_kwh != null && cVal > 0) {
          g.chargeEnKwh += cVal;
          totalChargeEnKwh += cVal;
        }
      } else if (it.type === 'park') {
        g.parks += 1;
        totalParks += 1;
      }
    }

    const validDateKeys = groups.map((g) => g.dateKey).filter((k) => /^\d{4}-\d{2}-\d{2}$/.test(k)).sort();
    const coverDays = validDateKeys.length;
    const coverSpan = coverDays > 1
      ? `${validDateKeys[0].slice(5)} ~ ${validDateKeys[coverDays - 1].slice(5)}`
      : (coverDays === 1 ? validDateKeys[0] : '--');
    const avgDriveKm = totalDrives > 0 ? totalDistKm / totalDrives : null;

    const tlKpiHtml = `
      <div class="drives-kpi-grid">
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">时间线事件</div>
          <div class="kpi-value">${fmtSep(items.length, 0)} <small>条</small></div>
          <div class="kpi-sub">${fmtSep(totalDrives, 0)} 趟行程 · ${fmtSep(totalCharges, 0)} 次充电${!hideParks && totalParks > 0 ? ` · ${fmtSep(totalParks, 0)} 段驻车` : ''}</div>
        </div>
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">区间行驶里程</div>
          <div class="kpi-value">${fmtSep(totalDistKm, 1)} <small>km</small></div>
          <div class="kpi-sub">${avgDriveKm != null ? `单趟均距 ${fmtNum(avgDriveKm, 1)} km` : '当前区间无行驶'}</div>
        </div>
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">净耗电 / 补能</div>
          <div class="kpi-value">${fmtSep(totalDriveEnKwh, 1)} <small>度</small></div>
          <div class="kpi-sub" style="color:var(--accent-green);">期间充入 +${fmtSep(totalChargeEnKwh, 1)} 度</div>
        </div>
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">覆盖日期</div>
          <div class="kpi-value">${fmtSep(coverDays, 0)} <small>天</small></div>
          <div class="kpi-sub">${escapeHtml(coverSpan)}</div>
        </div>
      </div>
    `;

    const typeMeta = {
      drive: { label: '行程', cls: 'badge-blue', cardCls: 'is-drive' },
      charge: { label: '充电', cls: 'badge-green', cardCls: 'is-charge' },
      park: { label: '驻车', cls: 'badge-neutral', cardCls: 'is-park' },
    };

    const groupsHtml = groups
      .map((g) => {
        const dayTag = g.dateKey === todayKey ? ' · 今天' : (g.dateKey === yestKey ? ' · 昨天' : '');
        const dayParts = [];
        if (g.drives > 0) dayParts.push(`${g.drives} 趟 ${fmtNum(g.distKm, 2)} km`);
        if (g.driveEnKwh > 0) dayParts.push(`耗电 ${fmtNum(g.driveEnKwh, 2)} 度`);
        if (g.charges > 0) dayParts.push(`充电 +${fmtNum(g.chargeEnKwh, 2)} 度`);
        if (!g.drives && !g.charges && g.parks > 0) dayParts.push(`${g.parks} 段驻车`);
        else if (g.parks > 0) dayParts.push(`${g.parks} 段驻车`);

        const entriesHtml = g.items
          .map((it) => {
            const m = typeMeta[it.type] || { label: it.type || '事件', cls: 'badge-neutral', cardCls: 'is-park' };
            const clickable = (it.type === 'drive' || it.type === 'charge') && it.ref_id != null;
            const startHm = (it.start_date_local || '').slice(11, 16);
            const endHm = it.end_date_local ? (it.end_date_local || '').slice(11, 16) : '';
            const timeRange = endHm ? `${startHm} ~ ${endHm}` : startHm;
            const socStr = it.start_soc != null || it.end_soc != null ? `SOC ${it.start_soc ?? '--'}% → ${it.end_soc ?? '--'}%` : '';
            const isCharge = it.type === 'charge';
            const isDrive = it.type === 'drive';
            const badgesHtml = isDrive ? renderDriveStatusBadgesHtml(it, { inline: true }) : '';
            const tempHtml = it.outside_temp != null
              ? `<span class="drive-temp-val${Number(it.outside_temp) < 0 ? ' is-freezing' : ''}">${fmtNum(it.outside_temp, 1)} °C</span>`
              : '';

            let locHtml = `<strong class="tl-loc-text">${escapeHtml(it.label || m.label)}</strong>`;
            if (isDrive && it.start_address_short && it.end_address_short) {
              locHtml = `<span class="tl-drive-route"><span class="tl-ep-dot is-start"></span><span>${escapeHtml(it.start_address_short)}</span><span class="tl-ep-arrow">→</span><span class="tl-ep-dot is-end"></span><span>${escapeHtml(it.end_address_short)}</span></span>${badgesHtml}`;
            } else if (isCharge) {
              locHtml = `<strong class="tl-charge-title">${escapeHtml(String(it.label || '充电').replace(/^充电\s*·\s*/, '') || '充电站')}</strong>`;
            }

            let resultHtml = '';
            if (isCharge && it.energy_kwh != null) {
              resultHtml = `<div class="tl-right-charge">+${fmtNum(it.energy_kwh, 2)} 度</div><div class="card-subtitle">充入电量</div>`;
            } else if (isDrive) {
              const distTxt = it.distance_km != null ? `<div class="tl-right-dist">${fmtNum(it.distance_km, 2)} <small>km</small></div>` : '';
              const enTxt = it.energy_kwh != null ? `<div class="card-subtitle">-${fmtNum(it.energy_kwh, 2)} 度</div>` : '';
              resultHtml = `${distTxt}${enTxt}`;
            } else {
              resultHtml = `<div class="card-subtitle">${fmtDuration(it.duration_min)}</div>`;
            }

            return `
              <div class="tl-grid-card ${m.cardCls}${clickable ? ' clickable' : ''}" ${clickable ? `data-tl-type="${escapeHtml(it.type)}" data-tl-id="${it.ref_id}"` : ''}>
                <div class="tl-col-time">
                  <div class="tl-col-time-top">
                    <span class="badge ${m.cls}">${escapeHtml(m.label)}</span>
                    <span class="tl-axis-time">${escapeHtml(timeRange)}</span>
                  </div>
                  <div class="card-subtitle">${fmtDuration(it.duration_min)}</div>
                </div>
                <div class="tl-col-loc">${locHtml}</div>
                <div class="tl-col-meta">
                  ${socStr ? `<div class="tl-meta-soc">${escapeHtml(socStr)}</div>` : '<div class="tl-meta-soc muted">--</div>'}
                  <div class="tl-meta-temp">${tempHtml || '<span class="card-subtitle">--</span>'}</div>
                </div>
                <div class="tl-col-result">${resultHtml}</div>
              </div>
            `;
          })
          .join('');

        return `
          <section class="tl-day-group">
            <div class="tl-day-header">
              <div class="tl-day-title">${escapeHtml(g.dateKey)}<span class="tl-day-tag">${escapeHtml(dayTag)}</span></div>
              <div class="tl-day-summary">${escapeHtml(dayParts.join(' · ') || `${g.items.length} 条`)}</div>
            </div>
            <div class="tl-day-list">${entriesHtml}</div>
          </section>
        `;
      })
      .join('');

    container.innerHTML = `
      ${tlKpiHtml}
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">统一时间线（展示 ${items.length} 条${hiddenParkCount > 0 ? ` · 已隐藏 ${hiddenParkCount} 条驻车` : ''}）</h3>
            <span class="card-subtitle">按自然日分组串联行程与充电，点击卡片可直达详情；需要看停放掉电可前往「休眠与掉电」页</span>
          </div>
          <div class="segmented" id="timeline-park-filter">
            <button type="button" data-hide-parks="1" class="${hideParks ? 'active' : ''}">仅行程与充电</button>
            <button type="button" data-hide-parks="0" class="${!hideParks ? 'active' : ''}">全部含驻车</button>
          </div>
        </div>
        <div class="tl-axis-wrap">${groupsHtml || '<div class="empty-state">当前过滤下暂无事件</div>'}</div>
      </div>
    `;

    document.getElementById('timeline-park-filter')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-hide-parks]');
      if (!btn) return;
      STATE.drivesTimelineHideParks = btn.dataset.hideParks === '1';
      loadTimelineView();
    });

    container.querySelectorAll('[data-tl-type][data-tl-id]').forEach((el) => {
      el.addEventListener('click', () => {
        const id = Number(el.dataset.tlId);
        if (el.dataset.tlType === 'drive') openDriveDetailModal(id);
        else if (el.dataset.tlType === 'charge') openChargeDetailModal(id);
      });
    });
  } catch (err) {
    if (err.status !== 401) {
      container.innerHTML = `<div class="card empty-state"><strong>加载时间流失败</strong>${escapeHtml(err.message)}</div>`;
    }
  }
}

async function loadCyclesView() {
  const container = document.getElementById('drives-list-container');
  container.innerHTML = '<div class="card empty-state"><span class="spinner-inline"></span> 正在统计充放周期...</div>';
  try {
    const res = await apiFetch('/api/drives/cycles?limit=60');
    STATE.lastCyclesRes = res;
    const items = res.items || [];
    const sum = res.summary || {
      total_cycles: res.total_cycles || items.length,
      max_distance_km: 0,
      max_distance_period: null,
      avg_distance_km: 0,
      weighted_efficiency_pct: null,
    };

    if (!items.length) {
      container.innerHTML = '<div class="card empty-state"><strong>暂无完整充放周期</strong>需至少两次有效充电之间的行程记录。</div>';
      return;
    }

    const kpiHtml = `
      <div class="drives-kpi-grid">
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">有效充放周期${tipIcon('相邻两次有效充电之间计为 1 个周期；已自动剔除原地二次插枪（行驶 ≤ 0.1 km 且 0 次行程）的伪周期。')}</div>
          <div class="kpi-value">${fmtSep(sum.total_cycles || 0, 0)} <small>个</small></div>
          <div class="kpi-sub">${res.skipped_pseudo_cycles > 0 ? `已过滤 ${fmtSep(res.skipped_pseudo_cycles, 0)} 次原地二次插枪` : '按相邻两次有效充电切分'}</div>
        </div>
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">单箱最长实跑${tipIcon('历史所有充放周期中，单次充电后累计实际行驶里程最长的一箱电。')}</div>
          <div class="kpi-value" style="color:var(--accent-green);">${fmtSep(sum.max_distance_km || 0, 1)} <small>km</small></div>
          <div class="kpi-sub">${sum.max_distance_period ? `发生于 ${escapeHtml(sum.max_distance_period)}` : '全量有效周期极值'}</div>
        </div>
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">综合续航达成率${tipIcon('全量有效充放周期的里程加权达成率：总实跑里程 ÷ 总消耗表显续航 × 100%。')}</div>
          <div class="kpi-value">${sum.weighted_efficiency_pct != null ? `${fmtNum(sum.weighted_efficiency_pct, 1)} <small>%</small>` : '--'}</div>
          <div class="kpi-sub">跨周期里程加权计算</div>
        </div>
        <div class="kpi-card drives-kpi-card">
          <div class="kpi-label">单箱均跑里程${tipIcon('全量有效充放周期的平均每箱实跑里程（总实跑里程 ÷ 周期数），受日常随用随充习惯影响。')}</div>
          <div class="kpi-value">${fmtSep(sum.avg_distance_km || 0, 1)} <small>km</small></div>
          <div class="kpi-sub">总实跑 ${fmtSep(sum.total_distance_km || 0, 1)} km</div>
        </div>
      </div>
    `;

    const rows = items
      .map((c) => {
        const sSoc = c.start_soc != null ? Math.max(0, Math.min(100, Number(c.start_soc))) : null;
        const eSoc = c.end_soc != null ? Math.max(0, Math.min(100, Number(c.end_soc))) : null;
        let socBarHtml = '';
        if (sSoc != null && eSoc != null) {
          const left = Math.min(sSoc, eSoc);
          const span = Math.abs(sSoc - eSoc);
          const width = Math.max(2, span);
          const isDeepOrLow = span >= 60 || eSoc <= 15;
          const levelCls = isDeepOrLow ? 'is-deep' : (span >= 30 ? 'is-medium' : 'is-shallow');
          const levelLabel = isDeepOrLow ? (span >= 60 ? '深度放电' : '低电量') : (span >= 30 ? '中度消耗' : '浅度消耗');
          const usedTxt = c.soc_used != null ? `${fmtNum(c.soc_used, 0)}%` : `${fmtNum(span, 0)}%`;
          socBarHtml = `
            <div class="cycle-soc-bar" title="本周期从 ${sSoc}% 用至 ${eSoc}%（消耗 ${usedTxt}，${levelLabel}）">
              <span class="cycle-soc-fill ${levelCls}" style="left:${left.toFixed(1)}%;width:${width.toFixed(1)}%;"></span>
            </div>`;
        }
        return `
      <tr class="cycle-card-row">
        <td class="cycle-id-cell"><span class="cycle-id-badge">#${c.cycle_index}</span></td>
        <td class="cycle-time-cell">
          <div><strong>${escapeHtml((c.start_date_local || '').slice(0, 16))}</strong></div>
          <div class="card-subtitle">~ ${escapeHtml((c.end_date_local || '').slice(0, 16))}</div>
        </td>
        <td class="cycle-soc-cell">
          <div class="cycle-soc-top"><strong>${c.start_soc ?? '--'}% → ${c.end_soc ?? '--'}%</strong><span class="card-subtitle">-${c.soc_used != null ? `${fmtNum(c.soc_used, 0)}%` : '--'}</span></div>
          ${socBarHtml}
        </td>
        <td class="cycle-dist-cell">
          <strong>${fmtNum(c.distance_km, 1)}</strong> <small class="muted-unit">km</small>
          <div class="card-subtitle">${c.drive_count || 0} 次行程${c.total_duration_min ? ` · ${fmtDuration(c.total_duration_min)}` : ''}</div>
        </td>
        <td class="cycle-energy-cell">${c.energy_used_kwh != null ? `${fmtNum(c.energy_used_kwh, 2)} 度` : '--'}</td>
        <td class="cycle-cons-cell">${renderDriveConsHtml(c.wh_per_km)}</td>
        <td class="cycle-temp-cell" style="white-space:nowrap;">${renderDriveTempHtml(c.avg_outside_temp)}</td>
        <td class="cycle-eff-cell">${renderEffBadgeHtml(c.range_achievement_pct, 1)}</td>
      </tr>`;
      })
      .join('');

    const skippedHint = res.skipped_pseudo_cycles > 0 ? `（已自动过滤 ${res.skipped_pseudo_cycles} 次原地二次插枪）` : '';
    container.innerHTML = `
      ${kpiHtml}
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">一箱电实跑（最近 ${items.length} 个 / 共 ${res.total_cycles || items.length} 个）</h3>
            <span class="card-subtitle">按相邻两次有效充电切分，汇总单箱电实跑里程、气温与真实续航达成率${skippedHint}</span>
          </div>
        </div>
        <div class="table-wrap">
          <table class="data-table cycles-refined-table">
            <thead>
              <tr>
                <th>周期</th>
                <th>起止时间</th>
                <th><span class="battery-inline-label">SOC 消耗${tipIcon('下方灰槽代表 0%（左）至 100%（右）整块电池，彩条位置即本周期实际耗电区间；条长代表耗电幅度，颜色分级：绿 = 浅度消耗、蓝 = 中度消耗、橙 = 深度放电或低电量。')}</span></th>
                <th>实跑里程 / 时长</th>
                <th>消耗电量</th>
                <th><span class="battery-inline-label">平均电耗${tipIcon('每行驶 100 公里消耗的电量，15.4 度/百公里 等同于 154 Wh/km；<16.0 绿、≥25.0 橙提醒。')}</span></th>
                <th>平均气温</th>
                <th><span class="battery-inline-label">续航达成率${tipIcon('实际行驶里程 ÷ 表显消耗续航 × 100%；≥95% 绿、70–94% 浅蓝、50–69% 暖橙、<50% 柔和红。')}</span></th>
              </tr>
            </thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </div>
    `;
  } catch (err) {
    if (err.status !== 401) {
      container.innerHTML = `<div class="card empty-state"><strong>加载充放周期失败</strong>${escapeHtml(err.message)}</div>`;
    }
  }
}

async function openDriveDetailModal(driveId, opts = {}) {
  const showLocateBtn = Boolean(opts && opts.showLocateBtn);
  openModal('行程详情加载中...', '', '<div class="empty-state"><span class="spinner-inline"></span> 正在加载轨迹与能耗曲线...</div>');
  try {
    const res = await apiFetch(`/api/drives/${driveId}?max_points=600`);
    const d = res.drive || {};
    const s = res.summary || {};
    const pts = res.points || [];

    const title = `${d.start_address_short || d.start_address || '起点'} → ${d.end_address_short || d.end_address || '终点'}`;
    const sub = `${d.start_date_local || ''} ~ ${(d.end_date_local || '').slice(11, 19)} · ${fmtNum(d.distance_km, 2)} km · ${fmtDuration(d.duration_min)}`;
    const ascentM = s.ascent_m ?? d.ascent_m;
    const descentM = s.descent_m ?? d.descent_m;
    const elevText =
      ascentM != null || descentM != null
        ? `↑ ${ascentM != null ? fmtNum(ascentM, 0) : '--'} m / ↓ ${descentM != null ? fmtNum(descentM, 0) : '--'} m`
        : '--';

    const detailBadgesHtml = renderDriveStatusBadgesHtml(s, { modal: true }) + renderDriveAuditBadgeHtml(d, { modal: true });
    const locateFooterHtml = showLocateBtn
      ? `<div class="modal-inplace-footer">
           <span class="modal-inplace-hint">关闭弹窗将停留在当前页面与滚动位置</span>
           <button type="button" id="modal-locate-drive-btn" class="btn btn-secondary btn-sm">在列表页中定位 ↗</button>
         </div>`
      : '';

    openModal(
      title,
      sub,
      `
      ${detailBadgesHtml}
      <div class="grid-5" style="margin-bottom:14px;">
        <div class="mini-stat"><div class="mini-stat-label">平均电耗 / 达成率</div><div class="mini-stat-value">${s.avg_wh_per_km != null ? `${fmtNum(Number(s.avg_wh_per_km) / 10, 1)} 度/百公里` : '--'} · ${s.range_efficiency_pct != null ? `${fmtNum(s.range_efficiency_pct, 0)}%` : '--'}</div></div>
        <div class="mini-stat"><div class="mini-stat-label">电量变化</div><div class="mini-stat-value">${s.start_battery_level ?? '--'}% → ${s.end_battery_level ?? '--'}%</div></div>
        <div class="mini-stat"><div class="mini-stat-label">极速 / 均速</div><div class="mini-stat-value">${d.speed_max ?? '--'} / ${s.avg_speed_kmh ?? '--'} km/h</div></div>
        <div class="mini-stat"><div class="mini-stat-label">累计爬升 / 下降</div><div class="mini-stat-value">${elevText}</div></div>
        <div class="mini-stat"><div class="mini-stat-label">气温 / 空调占比</div><div class="mini-stat-value">${d.outside_temp_avg != null ? `${fmtNum(d.outside_temp_avg, 1)}°C` : '--'} · ${s.climate_on_ratio_pct ?? 0}%</div></div>
      </div>
      <div id="drive-detail-map" class="map-box md"></div>
      ${pts.length > 1 ? `
        <div class="playback-bar">
          <button type="button" id="playback-toggle-btn" class="btn btn-primary btn-sm">▶ 回放</button>
          <input type="range" id="playback-slider" min="0" max="${pts.length - 1}" value="0" />
          <span id="playback-info" class="playback-info">0 / ${pts.length}</span>
        </div>
      ` : ''}
      <div style="margin-top:16px;">
        <div id="drive-detail-chart" class="chart-box"></div>
      </div>
      ${locateFooterHtml}
      `
    );

    if (showLocateBtn) {
      document.getElementById('modal-locate-drive-btn')?.addEventListener('click', () => {
        closeModal();
        STATE.drivesTab = 'list';
        STATE.drivesSection = 'records';
        document.querySelectorAll('#drives-mode-tabs button').forEach((b) => {
          b.classList.toggle('active', b.dataset.drivesTab === 'list');
        });
        switchView('drives');
      });
    }

    const mapEl = document.getElementById('drive-detail-map');
    let mapInst = null;
    if (pts.length) {
      mapInst = await mapAdapter.createMap(mapEl, { center: [pts[0].latitude || 39.9042, pts[0].longitude || 116.4074], zoom: 13 });
      if (mapInst) {
        await mapInst.renderTrack(pts);
        STATE.maps.modal = mapInst;
      }
    } else {
      mapEl.innerHTML = '<div class="empty-state"><strong>该行程无轨迹坐标点</strong></div>';
    }

    const chartEl = document.getElementById('drive-detail-chart');
    if (pts.length) {
      renderDriveChart(chartEl, pts, STATE.theme, (pt, idx) => {
        if (mapInst) mapInst.highlightTrackPoint(pt);
        updatePlaybackInfo(pts, idx);
      });
    } else {
      chartEl.innerHTML = '<div class="empty-state">暂无遥测采样点</div>';
    }

    // Playback controller
    if (pts.length > 1) {
      let curIdx = 0;
      const btn = document.getElementById('playback-toggle-btn');
      const slider = document.getElementById('playback-slider');

      const seek = (idx) => {
        curIdx = Math.max(0, Math.min(pts.length - 1, idx));
        slider.value = String(curIdx);
        if (mapInst) mapInst.highlightTrackPoint(pts[curIdx]);
        updatePlaybackInfo(pts, curIdx);
      };
      seek(0);

      slider.addEventListener('input', () => {
        stopPlayback();
        btn.textContent = '▶ 回放';
        seek(Number(slider.value));
      });

      btn.addEventListener('click', () => {
        if (STATE.playbackTimer) {
          stopPlayback();
          btn.textContent = '▶ 回放';
          return;
        }
        if (curIdx >= pts.length - 1) curIdx = 0;
        btn.textContent = '⏸ 暂停';
        const step = Math.max(1, Math.floor(pts.length / 180));
        STATE.playbackTimer = setInterval(() => {
          curIdx += step;
          if (curIdx >= pts.length) {
            seek(pts.length - 1);
            stopPlayback();
            btn.textContent = '▶ 回放';
          } else {
            seek(curIdx);
          }
        }, 70);
      });
    }
  } catch (err) {
    if (err.status !== 401) {
      openModal('加载失败', '', `<div class="empty-state">${escapeHtml(err.message)}</div>`);
    }
  }
}

function updatePlaybackInfo(pts, idx) {
  const infoEl = document.getElementById('playback-info');
  if (!infoEl || !pts[idx]) return;
  const pt = pts[idx];
  const t = pt.date_local ? pt.date_local.slice(11, 19) : '';
  infoEl.textContent = `${t} · ${pt.speed ?? 0} km/h · ${pt.battery_level ?? '--'}%`;
}

// ---------------------------------------------------------------------------
// 3. Charging & Geofences View
// ---------------------------------------------------------------------------

function haversineMeters(lat1, lng1, lat2, lng2) {
  const toRad = (d) => (d * Math.PI) / 180;
  const R = 6371000;
  const dLat = toRad(lat2 - lat1);
  const dLng = toRad(lng2 - lng1);
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLng / 2) ** 2;
  return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

function findCoveringGeofence(station, geofences) {
  if (!station) return null;
  if (station.geofence_id != null) {
    const byId = (geofences || []).find((g) => Number(g.id) === Number(station.geofence_id));
    if (byId) return byId;
    return { id: station.geofence_id, name: station.name };
  }
  if (station.latitude == null || station.longitude == null) return null;
  for (const g of geofences || []) {
    if (g.latitude == null || g.longitude == null) continue;
    const dist = haversineMeters(
      Number(station.latitude),
      Number(station.longitude),
      Number(g.latitude),
      Number(g.longitude)
    );
    const radius = Math.max(Number(g.radius || 80), 120);
    if (dist <= radius) return g;
  }
  return null;
}

async function navigateToGasSettings() {
  switchView('settings');
  for (let i = 0; i < 20; i += 1) {
    const el = document.getElementById('set-gas-price');
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
      el.focus({ preventScroll: true });
      return;
    }
    await new Promise((r) => setTimeout(r, 120));
  }
}

async function navigateToBatteryCalibration() {
  switchView('settings');
  for (let i = 0; i < 20; i += 1) {
    const el = document.getElementById('set-new-car-kwh');
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
      el.focus({ preventScroll: true });
      return;
    }
    await new Promise((r) => setTimeout(r, 120));
  }
}

function formatChargeMonthRangeText(stats) {
  const mr = stats?.month_range;
  if (!mr || !mr.start || !mr.end) return '暂无月份数据';
  if (mr.start === mr.end) return `${mr.start}（1 个月）`;
  return `${mr.start} ~ ${mr.end}（${mr.count} 个月）`;
}

async function loadChargingView(onlyCharts = false) {
  try {
    const months = STATE.chargesChartMonths === 60 ? 60 : 12;
    const [stats, gfRes, socDist, stationsRes] = await Promise.all([
      apiFetch(`/api/charges/stats?months=${months}`),
      apiFetch('/api/geofences'),
      apiFetch('/api/analytics/charge-soc-distribution').catch(() => null),
      onlyCharts ? Promise.resolve(STATE.lastChargeStations) : apiFetch('/api/charges/stations').catch(() => null),
    ]);
    STATE.geofences = gfRes.items || [];
    STATE.lastChargeStats = stats;
    STATE.lastChargeSocDist = socDist;
    if (stationsRes) STATE.lastChargeStations = stationsRes;

    const briefBtn = document.getElementById('generate-charge-briefing-btn');
    if (briefBtn) briefBtn.disabled = !stats;

    const ev = stats.ev_vs_ice || {};
    const sum = stats.summary || {};
    const fvs = stats.fast_vs_slow || {};
    const sym = ev.currency_symbol || '¥';

    const addedKwh = Number(sum.total_energy_added_kwh ?? ev.total_energy_added_kwh ?? ev.total_energy_kwh ?? 0);
    const usedKwh = Number(sum.total_energy_used_kwh ?? ev.total_energy_used_kwh ?? 0);
    const lossKwh = Number(sum.total_loss_kwh ?? ev.total_loss_kwh ?? 0);
    const lossRatio = Number(sum.loss_ratio_pct ?? ev.loss_ratio_pct ?? 0);
    const effBarPct = usedKwh > 0.01 ? Math.min(100, Math.max(0, (addedKwh / usedKwh) * 100)) : 100;
    const lossBarPct = Math.max(0, 100 - effBarPct);
    const lossCost = Number(sum.loss_cost_cny ?? ev.loss_cost_cny ?? 0);
    const wEff = sum.weighted_efficiency_pct ?? ev.weighted_efficiency_pct;
    const billedUnit = sum.avg_billed_unit_cost ?? ev.avg_billed_unit_cost;
    const addedUnit = sum.avg_added_unit_cost ?? ev.avg_added_unit_cost;
    const invFiltered = Number(sum.invalid_sessions_filtered ?? stats.invalid_sessions_filtered ?? 0);
    const fastCount = Number(fvs.fast_count || 0);
    const slowCount = Number(fvs.slow_count || 0);
    const totalCount = Number(sum.total_charge_count ?? fvs.total_count ?? (fastCount + slowCount));
    const fastCountPct = totalCount > 0 ? (fastCount / totalCount) * 100 : 0;
    const slowCountPct = totalCount > 0 ? (slowCount / totalCount) * 100 : 0;
    const fastEnergyPct = Number(fvs.fast_ratio_pct ?? 0);
    const slowEnergyPct = Number(fvs.slow_ratio_pct ?? 0);
    const fastBarPct = totalCount > 0 ? (slowCount > 0 ? Math.min(97, Math.max(3, fastCountPct)) : 100) : 0;
    const slowBarPct = slowCount > 0 ? Math.max(0, 100 - fastBarPct) : 0;
    const avgAddedPerCharge = totalCount > 0 ? addedKwh / totalCount : null;
    const avgCostPerCharge = totalCount > 0 ? Number(ev.ev_cost || 0) / totalCount : null;

    const energyTip = `主值为充入电池的净电量（${fmtSep(addedKwh, 2)} kWh）；桩端实际计量计费电量为 ${fmtSep(usedKwh, 2)} kWh。两者差额即为累计充电损耗 ${fmtSep(lossKwh, 2)} kWh（损耗率 ${fmtNum(lossRatio, 1)}%，按实测均价约 ${fmtMoney(lossCost, sym, 2)}），主要来自桩端转换与冬季电池加热/车内空调。`;
    const costTip = `账单按桩端计费电量结算：桩端均价 ${billedUnit != null ? `${fmtMoney(billedUnit, sym, 2)}/度` : '--'}；折合每充入 1 度可用电池电量的真实成本为 ${addedUnit != null ? `${fmtMoney(addedUnit, sym, 2)}/度` : '--'}（含 ${fmtNum(lossRatio, 1)}% 损耗电费，约 ${fmtMoney(lossCost, sym, 2)}）。`;
    const iceTip = `按全量历史行驶里程（${fmtSep(ev.total_distance_km, 1)} km）× 对比油车百公里油耗（${ev.gas_consumption_l_per_100km} L/100km）× 油价（${fmtMoney(ev.gas_price_per_liter, sym, 2)}/L）折算。`;
    const saveTip = `计算公式：同里程油车估算（${fmtMoney(ev.ice_cost, sym, 2)}） − 累计电费（${fmtMoney(ev.ev_cost, sym, 2)}）。已自动剔除 ${invFiltered} 次 0 kWh 无效插枪，与全页各表 0 误差平账。`;
    const fullTip = '磷酸铁锂 (LFP) 电池电压平台平坦，BMS 需要定期充至 95%~100% 完成电芯均衡与续航里程校准；长期维持在 50% 以上属健康习惯。';

    const rangeText = formatChargeMonthRangeText(stats);
    const scopeHint = months === 12
      ? `显示区间：${rangeText} · 顶部 KPI 为全量历史总账`
      : `显示区间：${rangeText}（全量历史）`;

    disposeChart('fast-slow-pie');
    disposeChart('charge-soc-distribution');

    const statsContainer = document.getElementById('charging-stats-container');
    statsContainer.innerHTML = `
      <div class="grid-4" style="margin-bottom:18px;">
        <div class="kpi-card">
          <div class="kpi-label battery-kpi-label"><span>累计充电量 ${tipIcon(energyTip)}</span></div>
          <div class="kpi-value">${fmtSep(addedKwh, 1)} <small style="font-size:14px;">kWh</small></div>
          <div class="kpi-sub">桩端计费 ${fmtSep(usedKwh, 1)} kWh · 综合效率 ${wEff != null ? `${fmtNum(wEff, 1)}%` : '--'}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label battery-kpi-label"><span>累计电费 ${tipIcon(costTip)}</span></div>
          <div class="kpi-value">${escapeHtml(fmtMoney(ev.ev_cost, sym, 2))}</div>
          <div class="kpi-sub">约 ${escapeHtml(fmtMoney(ev.ev_cost_per_km, sym, 2))}/km · 桩端均价 ${billedUnit != null ? `${escapeHtml(fmtMoney(billedUnit, sym, 2))}/度` : '--'}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label battery-kpi-label"><span>同里程油车估算 ${tipIcon(iceTip)}</span></div>
          <div class="kpi-value">${escapeHtml(fmtMoney(ev.ice_cost, sym, 2))}</div>
          <div class="kpi-sub">${ev.gas_consumption_l_per_100km} L/100km · ${escapeHtml(sym)}${ev.gas_price_per_liter}/L<button type="button" class="charge-link-btn" id="jump-to-gas-settings-btn">去设置调整 ↗</button></div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label battery-kpi-label"><span>累计省下油费 ${tipIcon(saveTip)}</span></div>
          <div class="kpi-value" style="color:var(--accent-green);">${escapeHtml(fmtMoney(ev.savings, sym, 2))}</div>
          <div class="kpi-sub">节省比例 ${fmtNum(ev.savings_pct, 1)}%</div>
        </div>
      </div>
      <div class="charge-top-grid">
        <div class="card">
          <div class="card-header charge-monthly-header">
            <div>
              <h3 class="card-title">月度充电量与油电花费趋势</h3>
              <span class="card-subtitle" id="monthly-charge-subtitle">${escapeHtml(scopeHint)}</span>
            </div>
            <div class="segmented" id="charge-monthly-toggle">
              <button type="button" data-months="12" class="${months === 12 ? 'active' : ''}">近 12 个月</button>
              <button type="button" data-months="60" class="${months === 60 ? 'active' : ''}">全部</button>
            </div>
          </div>
          <div id="monthly-charge-chart" class="chart-box"></div>
        </div>
        <div class="card charge-struct-card">
          <div class="card-header" style="margin-bottom:12px;">
            <div>
              <h3 class="card-title">充电结构与损耗概览</h3>
              <span class="card-subtitle">全量 ${totalCount} 次有效补能拆解</span>
            </div>
          </div>
          <div class="charge-struct-body">
            <div class="charge-struct-block">
              <div class="charge-struct-label"><span>快充 vs 慢充</span><span style="font-size:11.5px;color:var(--text-secondary);">按次数比例</span></div>
              <div class="charge-struct-bar" role="img" aria-label="快慢充次数占比条">
                <div class="charge-struct-seg is-fast" style="width:${fastBarPct.toFixed(1)}%;"></div>
                ${slowCount > 0 ? `<div class="charge-struct-seg is-slow" style="width:${slowBarPct.toFixed(1)}%;"></div>` : ''}
              </div>
              <div class="charge-struct-legend">
                <div class="charge-struct-legend-row">
                  <span class="charge-struct-legend-name"><span class="charge-struct-dot is-fast"></span>快充 ${fastCount} 次</span>
                  <span>${fmtNum(fastCountPct, 1)}% 次数 · ${fmtNum(fastEnergyPct, 1)}% 电量</span>
                </div>
                <div class="charge-struct-legend-row">
                  <span class="charge-struct-legend-name"><span class="charge-struct-dot is-slow"></span>慢充 ${slowCount} 次</span>
                  <span>${fmtNum(slowCountPct, 1)}% 次数 · ${fmtNum(slowEnergyPct, 1)}% 电量</span>
                </div>
              </div>
            </div>

            <div class="charge-struct-block">
              <div class="charge-struct-label"><span>桩端电量去向</span><span style="font-size:11.5px;color:var(--text-secondary);">共 ${fmtSep(usedKwh, 1)} kWh</span></div>
              <div class="charge-struct-bar" role="img" aria-label="桩端电量去向拆解条">
                <div class="charge-struct-seg is-added" style="width:${effBarPct.toFixed(1)}%;"></div>
                ${lossKwh > 0 ? `<div class="charge-struct-seg is-loss" style="width:${Math.max(2, lossBarPct).toFixed(1)}%;"></div>` : ''}
              </div>
              <div class="charge-struct-legend">
                <div class="charge-struct-legend-row">
                  <span class="charge-struct-legend-name"><span class="charge-struct-dot is-added"></span>入电池净量</span>
                  <span>${fmtSep(addedKwh, 1)} kWh (${wEff != null ? `${fmtNum(wEff, 1)}%` : '--'})</span>
                </div>
                <div class="charge-struct-legend-row">
                  <span class="charge-struct-legend-name"><span class="charge-struct-dot is-loss"></span>充电损耗</span>
                  <span>${fmtSep(lossKwh, 1)} kWh (${fmtNum(lossRatio, 1)}% · 约 ${escapeHtml(fmtMoney(lossCost, sym, 1))})</span>
                </div>
              </div>
            </div>

            <div class="charge-avg-grid">
              <div class="charge-avg-box">
                <div class="charge-avg-label">单次均充</div>
                <div class="charge-avg-val">${avgAddedPerCharge != null ? `${fmtSep(avgAddedPerCharge, 1)} <small style="font-size:11.5px;font-weight:500;">kWh</small>` : '--'}</div>
              </div>
              <div class="charge-avg-box">
                <div class="charge-avg-label">单次均费</div>
                <div class="charge-avg-val">${avgCostPerCharge != null ? escapeHtml(fmtMoney(avgCostPerCharge, sym, 2)) : '--'}</div>
              </div>
            </div>
            ${invFiltered > 0 ? `<div class="charge-struct-foot">已自动剔除 ${invFiltered} 次 0 kWh 无效插枪</div>` : ''}
          </div>
        </div>
      </div>
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">充电起止电量 (SOC) 分布</h3>
            <span class="card-subtitle">共统计 ${socDist?.total_charges || 0} 次有效充电${(socDist?.invalid_sessions_filtered || 0) > 0 ? `（已剔除 ${socDist.invalid_sessions_filtered} 次无效插枪）` : ''}，起止独立纵轴互不压缩</span>
          </div>
          <div class="charge-soc-stat-grid">
            <div class="charge-soc-pill is-cyan">
              <span class="charge-soc-pill-label">平均起始 SOC</span>
              <strong class="charge-soc-pill-val">${socDist?.avg_start_soc != null ? `${fmtNum(socDist.avg_start_soc, 1)}%` : '--'}</strong>
            </div>
            <div class="charge-soc-pill is-green">
              <span class="charge-soc-pill-label">平均结束 SOC</span>
              <strong class="charge-soc-pill-val">${socDist?.avg_end_soc != null ? `${fmtNum(socDist.avg_end_soc, 1)}%` : '--'}</strong>
            </div>
            <div class="charge-soc-pill is-indigo">
              <span class="charge-soc-pill-label">满充比例 ≥95% ${tipIcon(fullTip)}</span>
              <strong class="charge-soc-pill-val">${socDist?.full_charge_ratio_pct != null ? `${fmtNum(socDist.full_charge_ratio_pct, 1)}%` : '--'}</strong>
            </div>
          </div>
        </div>
        <div class="charge-soc-dual-grid">
          <div class="charge-soc-pane">
            <div class="charge-soc-pane-head">
              <h4 class="charge-soc-pane-title">插枪时剩余电量（开始 SOC 分布）</h4>
              <span class="charge-soc-pane-sub">看平时剩多少电去充（${socDist?.total_charges || 0} 次总计）</span>
            </div>
            <div id="charge-soc-start-chart" class="charge-soc-chart-box"></div>
          </div>
          <div class="charge-soc-pane">
            <div class="charge-soc-pane-head">
              <h4 class="charge-soc-pane-title">拔枪时结束电量（结束 SOC 分布）</h4>
              <span class="charge-soc-pane-sub">看每次充到多少拔枪（LFP 满充习惯检验）</span>
            </div>
            <div id="charge-soc-end-chart" class="charge-soc-chart-box"></div>
          </div>
        </div>
      </div>
    `;

    document.getElementById('jump-to-gas-settings-btn')?.addEventListener('click', navigateToGasSettings);
    document.getElementById('charge-monthly-toggle')?.addEventListener('click', async (e) => {
      const btn = e.target.closest('button[data-months]');
      if (!btn) return;
      const m = Number(btn.dataset.months) === 60 ? 60 : 12;
      if (m === STATE.chargesChartMonths) return;
      STATE.chargesChartMonths = m;
      document.querySelectorAll('#charge-monthly-toggle button').forEach((b) => b.classList.toggle('active', b === btn));
      try {
        const nextStats = await apiFetch(`/api/charges/stats?months=${m}`);
        STATE.lastChargeStats = nextStats;
        const subEl = document.getElementById('monthly-charge-subtitle');
        if (subEl) {
          const nextRange = formatChargeMonthRangeText(nextStats);
          subEl.textContent = m === 12
            ? `显示区间：${nextRange} · 顶部 KPI 为全量历史总账`
            : `显示区间：${nextRange}（全量历史）`;
        }
        const chartEl = document.getElementById('monthly-charge-chart');
        if (chartEl && nextStats.monthly?.length) {
          renderMonthlyChargeChart(chartEl, nextStats.monthly, sym, STATE.theme);
        }
      } catch (err) {
        if (err.status !== 401) toast(`切换月度趋势失败：${err.message}`, 'error');
      }
    });

    if (stats.monthly && stats.monthly.length) {
      renderMonthlyChargeChart(document.getElementById('monthly-charge-chart'), stats.monthly, sym, STATE.theme);
    } else {
      document.getElementById('monthly-charge-chart').innerHTML = '<div class="empty-state">暂无月度充电统计数据</div>';
    }
    if (socDist && socDist.total_charges > 0) {
      renderChargeSocDualCharts(
        document.getElementById('charge-soc-start-chart'),
        document.getElementById('charge-soc-end-chart'),
        socDist,
        STATE.theme
      );
    } else {
      disposeChart('charge-soc-start');
      disposeChart('charge-soc-end');
      const sEl = document.getElementById('charge-soc-start-chart');
      const eEl = document.getElementById('charge-soc-end-chart');
      if (sEl) sEl.innerHTML = '<div class="empty-state">暂无开始 SOC 数据</div>';
      if (eEl) eEl.innerHTML = '<div class="empty-state">暂无结束 SOC 数据</div>';
    }

    if (!onlyCharts) {
      renderFastChargeStationsCard(stationsRes, sym);
      renderGeofencesCard(STATE.geofences, sym);
      populateChargeGeofenceFilter(STATE.geofences);
      await loadChargesList(1);
    }
  } catch (err) {
    if (err.status !== 401) {
      document.getElementById('charging-stats-container').innerHTML = `<div class="card empty-state"><strong>加载充电统计失败</strong>${escapeHtml(err.message)}</div>`;
    }
  }
}

function formatStationDisplayName(s) {
  return s?.geofence_name || s?.address_short || s?.name || '未知站点';
}

function formatStationBriefName(s) {
  const base = formatStationDisplayName(s);
  const addrs = Array.isArray(s?.address_names) ? s.address_names.filter((a) => a && a !== base) : [];
  if (s?.geofence_name && addrs.length) {
    const label = addrs.length > 2 ? `${addrs.slice(0, 2).join('、')}等` : addrs.join('、');
    return `${base}（${label}）`;
  }
  return base;
}

function renderFastChargeStationsCard(stationsRes, sym = '¥') {
  const container = document.getElementById('fast-charge-stations-container');
  if (!container) return;
  const stations = stationsRes?.stations || [];
  if (!stations.length) {
    container.innerHTML = '';
    return;
  }

  const TOP_N = 10;
  const hasMore = stations.length > TOP_N;
  const expanded = Boolean(STATE.stationsExpanded);
  const visible = expanded || !hasMore ? stations : stations.slice(0, TOP_N);
  const remaining = stations.length - TOP_N;

  const effColTip = '按财务级电量加权计算：该站累计充入净电量 ÷ 累计桩端计费电量 × 100%。低功率短补电或低温电池加热底噪会拉低单站效率，不代表电桩一定虚标。';
  const sumObj = stationsRes?.summary || {};
  const grandCount = sumObj.total_charges ?? stations.reduce((a, s) => a + Number(s.count || 0), 0);
  const grandAdded = sumObj.total_energy_added_kwh ?? stations.reduce((a, s) => a + Number(s.total_energy_added_kwh || 0), 0);
  const grandEff = sumObj.weighted_efficiency_pct;
  const grandCost = sumObj.total_cost ?? stations.reduce((a, s) => a + Number(s.total_cost || 0), 0);

  const rows = visible
    .map((s, idx) => {
      const covered = findCoveringGeofence(s, STATE.geofences);
      const isLowEff = Number(s.count || 0) >= 5 && s.avg_efficiency_pct != null && Number(s.avg_efficiency_pct) < 85;
      const effHtml = s.avg_efficiency_pct != null
        ? (isLowEff
            ? `<span class="charge-eff-warn" title="低功率短充或低温热管理底噪偏高">${fmtNum(s.avg_efficiency_pct, 1)}%</span><span class="charge-eff-low-tag">偏低</span>`
            : `${fmtNum(s.avg_efficiency_pct, 1)}%`)
        : '--';
      const hasCoords = s.latitude != null && s.longitude != null;
      const actionHtml = covered
        ? '<span class="charge-geofence-covered">已建围栏</span>'
        : `<button type="button" class="btn btn-secondary btn-sm" data-station-to-gf="${idx}" ${hasCoords ? '' : 'disabled title="该站点暂无坐标"'}>设为围栏</button>`;
      const mainName = formatStationDisplayName(s);
      const addrList = Array.isArray(s.address_names) ? s.address_names.filter((a) => a && a !== mainName) : [];
      const addrSubHtml = s.geofence_name && addrList.length
        ? `<span class="charge-addr-sub" title="地址：${escapeHtml(addrList.join(' · '))}">地址：${escapeHtml(addrList.join(' · '))}</span>`
        : '';
      return `
    <tr>
      <td class="st-name-cell" title="${escapeHtml(mainName)}${addrList.length ? `（${escapeHtml(addrList.join(' · '))}）` : ''}">
        <strong>${escapeHtml(mainName)}</strong>
        <div class="card-subtitle">${s.is_fast_station ? '<span class="badge badge-charge-fast">快充站</span>' : '<span class="badge badge-charge-slow">慢充点</span>'}${addrSubHtml}</div>
      </td>
      <td class="st-count-cell"><strong>${s.count || 0} 次</strong></td>
      <td class="st-power-cell">
        <strong>${s.avg_power_kw != null ? `${fmtNum(s.avg_power_kw, 1)} kW` : '--'}</strong>
        <div class="card-subtitle">峰值 ${s.max_power_kw != null ? `${fmtNum(s.max_power_kw, 1)} kW` : '--'}</div>
      </td>
      <td class="st-eff-cell">${effHtml}</td>
      <td class="st-temp-cell">${s.avg_outside_temp != null ? `${fmtNum(s.avg_outside_temp, 1)} °C` : '--'}</td>
      <td class="st-energy-cell">${fmtSep(s.total_energy_added_kwh, 1)} kWh</td>
      <td class="st-cost-cell">${escapeHtml(fmtMoney(s.total_cost, sym, 2))}</td>
      <td class="st-op-cell">${actionHtml}</td>
    </tr>`;
    })
    .join('');

  const toggleHtml = hasMore
    ? `<div class="charge-stations-toggle-bar">
         <button type="button" id="toggle-stations-expand-btn" class="charge-stations-toggle-btn">
           ${expanded ? `收起至 Top ${TOP_N} ▲` : `展开其余 ${remaining} 个偶发充电站（共 ${stations.length} 站） ▾`}
         </button>
       </div>`
    : '';

  container.innerHTML = `
    <div class="card">
      <div class="card-header">
        <div>
          <h3 class="card-title">常去充电站功率与效率榜 (${stations.length})</h3>
          <span class="card-subtitle">默认展示 Top ${TOP_N} 高频站点，效率按电量加权计算（橙色提示高频站加权效率 &lt;85%），底部始终为全站平账合计</span>
        </div>
      </div>
      <div class="table-wrap">
        <table class="data-table stations-refined-table">
          <thead>
            <tr>
              <th>充电站点</th>
              <th>次数</th>
              <th>均功 / 峰值</th>
              <th><span class="battery-inline-label">平均效率 ${tipIcon(effColTip)}</span></th>
              <th>平均气温</th>
              <th>累计充入</th>
              <th>累计花费</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
          <tfoot>
            <tr class="charge-tfoot-row">
              <td><strong>合计（全 ${stations.length} 站）</strong></td>
              <td><strong>${grandCount} 次</strong></td>
              <td>--</td>
              <td><strong>${grandEff != null ? `${fmtNum(grandEff, 1)}%` : '--'}</strong></td>
              <td>--</td>
              <td><strong>${fmtSep(grandAdded, 1)} kWh</strong></td>
              <td><strong>${escapeHtml(fmtMoney(grandCost, sym, 2))}</strong></td>
              <td style="color:var(--text-secondary);font-size:11.5px;">✓ 与顶部一致</td>
            </tr>
          </tfoot>
        </table>
      </div>
      ${toggleHtml}
    </div>
  `;

  document.getElementById('toggle-stations-expand-btn')?.addEventListener('click', () => {
    STATE.stationsExpanded = !STATE.stationsExpanded;
    renderFastChargeStationsCard(stationsRes, sym);
  });

  container.querySelectorAll('[data-station-to-gf]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const s = visible[Number(btn.dataset.stationToGf)];
      if (!s || s.latitude == null || s.longitude == null) return;
      openGeofenceEditorModal({
        name: s.geofence_name || s.address_short || s.name || '',
        latitude: Number(s.latitude),
        longitude: Number(s.longitude),
        radius: 100,
      });
    });
  });
}

function populateChargeGeofenceFilter(geofences) {
  const sel = document.getElementById('charges-geofence-filter');
  if (!sel) return;
  const cur = sel.value;
  sel.innerHTML = '<option value="">全部围栏</option>' + geofences.map((g) => `<option value="${g.id}">${escapeHtml(g.name)}</option>`).join('');
  sel.value = cur;
}

function renderGeofencesCard(geofences, sym) {
  const container = document.getElementById('geofences-section-container');
  const gfTip = '三大用途：① 把同一充电站杂乱路名合并为自定义站名；② 配置固定单价或峰谷分时电价（TOU）自动精准计费；③ 支持一键追溯重算历史电费，且绝不覆盖手工改价（🔒）记录。';
  if (!geofences.length) {
    container.innerHTML = `
      <div class="card">
        <div class="card-header"><h3 class="card-title"><span class="battery-inline-label">地理围栏与分时电价 ${tipIcon(gfTip)}</span></h3></div>
        <div class="empty-state"><strong>尚未创建地理围栏</strong>可直接在上方常去站点击「设为围栏」一键预填坐标，或点击右上角「+ 新增地理围栏」配置固定或分时电价。</div>
      </div>
    `;
    return;
  }

  const rows = geofences
    .map((g) => {
      const modeBadge = g.tariff_mode === 'tou' ? '<span class="badge badge-indigo">分时 TOU</span>' : '<span class="badge badge-blue">固定单价</span>';
      const priceDesc =
        g.tariff_mode === 'tou'
          ? `${(g.tou_config?.periods || []).length} 个时段 · 默认 ${sym}${fmtNum(g.cost_per_unit ?? 0.52, 2)}`
          : `${sym}${fmtNum(g.cost_per_unit ?? 0, 3)} / kWh`;
      const mCnt = Number(g.matched_charge_count || 0);
      const matchHtml = mCnt === 0
        ? '<span class="charge-gf-zero" title="未命中任何有效充电记录，请检查围栏中心坐标或适当增大半径后点击「分批重算历史电费」">0 次</span>'
        : `<strong>${mCnt} 次</strong>`;
      const feeVal = Number(g.session_fee || 0);
      const inlineFeeHtml = feeVal > 0 ? `<span class="gf-fee-inline"> + ${sym}${fmtNum(feeVal, 2)}/次</span>` : '';
      return `
        <tr>
          <td class="gf-name-cell"><strong>${escapeHtml(g.name)}</strong></td>
          <td class="gf-coord-cell">${fmtNum(g.latitude, 5)}, ${fmtNum(g.longitude, 5)}</td>
          <td class="gf-radius-cell">${Math.round(Number(g.radius || 50))} m</td>
          <td class="gf-match-cell">${matchHtml}</td>
          <td class="gf-price-cell">${modeBadge} ${escapeHtml(priceDesc)}${inlineFeeHtml}</td>
          <td class="gf-fee-cell">${sym}${fmtNum(feeVal, 2)}</td>
          <td class="gf-op-cell">
            <button class="btn btn-ghost btn-sm" data-gf-edit="${g.id}">编辑</button>
            <button class="btn btn-danger btn-sm" data-gf-del="${g.id}">删除</button>
          </td>
        </tr>
      `;
    })
    .join('');

  container.innerHTML = `
    <div class="card">
      <div class="card-header">
        <h3 class="card-title"><span class="battery-inline-label">地理围栏与电价规则 (${geofences.length}) ${tipIcon(gfTip)}</span></h3>
        <span class="card-subtitle">修改围栏或分时电价后，可点击「分批重算历史电费」安全更新历史账单</span>
      </div>
      <div class="table-wrap">
        <table class="data-table geofences-refined-table">
          <thead>
            <tr>
              <th>名称</th>
              <th>WGS-84 坐标</th>
              <th>半径</th>
              <th>已匹配次数</th>
              <th>电价模式</th>
              <th>单次服务费</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    </div>
  `;

  container.querySelectorAll('[data-gf-edit]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const gf = geofences.find((x) => x.id === Number(btn.dataset.gfEdit));
      if (gf) openGeofenceEditorModal(gf);
    });
  });
  container.querySelectorAll('[data-gf-del]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const id = Number(btn.dataset.gfDel);
      if (!window.confirm('确定删除该地理围栏吗？已关联的历史记录围栏引用将被清空。')) return;
      try {
        await apiFetch(`/api/geofences/${id}`, { method: 'DELETE' });
        toast('已删除地理围栏', 'success');
        loadChargingView();
      } catch (err) {
        toast(`删除失败：${err.message}`, 'error');
      }
    });
  });
}

async function openGeofenceEditorModal(existing = null) {
  const isEdit = Boolean(existing && existing.id != null);
  const defaultLat = existing?.latitude ?? STATE.overview?.latest_status?.latitude ?? 39.9042;
  const defaultLng = existing?.longitude ?? STATE.overview?.latest_status?.longitude ?? 116.4074;
  const defaultRadius = existing?.radius ?? 80;
  const mode = existing?.tariff_mode === 'tou' ? 'tou' : 'flat';
  const touPeriods = existing?.tou_config?.periods || [
    { start: '22:00', end: '06:00', rate: 0.35 },
    { start: '06:00', end: '22:00', rate: 0.62 },
  ];

  openModal(
    isEdit ? `编辑地理围栏：${existing.name}` : '新增地理围栏',
    '在下方地图上点击即可直接选点（高德地图自动将 GCJ-02 还原为纯 WGS-84 存库）',
    `
    <div id="geofence-editor-map" class="map-box md" style="margin-bottom:16px;"></div>
    <form id="geofence-form">
      <div class="form-row">
        <div class="form-group">
          <label for="gf-name">围栏名称</label>
          <input id="gf-name" type="text" required placeholder="例如：家充地库 / 公司 / 商场超充" value="${escapeHtml(existing?.name || '')}" />
        </div>
        <div class="form-group">
          <label for="gf-radius">覆盖半径 (米)：<strong id="gf-radius-val">${Math.round(defaultRadius)}</strong> m</label>
          <input id="gf-radius" type="range" min="20" max="1000" step="10" value="${Math.round(defaultRadius)}" />
        </div>
      </div>
      <div class="form-row-3">
        <div class="form-group">
          <label for="gf-lat">纬度 (WGS-84)</label>
          <input id="gf-lat" type="number" step="0.000001" required value="${Number(defaultLat).toFixed(6)}" />
        </div>
        <div class="form-group">
          <label for="gf-lng">经度 (WGS-84)</label>
          <input id="gf-lng" type="number" step="0.000001" required value="${Number(defaultLng).toFixed(6)}" />
        </div>
        <div class="form-group">
          <label for="gf-session-fee">单次固定服务费</label>
          <input id="gf-session-fee" type="number" step="0.01" min="0" value="${Number(existing?.session_fee || 0)}" />
        </div>
      </div>
      <div class="form-row">
        <div class="form-group">
          <label for="gf-tariff-mode">电价模式</label>
          <select id="gf-tariff-mode">
            <option value="flat" ${mode === 'flat' ? 'selected' : ''}>固定电价 (flat)</option>
            <option value="tou" ${mode === 'tou' ? 'selected' : ''}>分时电价 (tou · 峰谷平)</option>
          </select>
        </div>
        <div class="form-group">
          <label for="gf-cost-unit">默认 / 固定单价 (元/kWh)</label>
          <input id="gf-cost-unit" type="number" step="0.001" min="0" value="${existing?.cost_per_unit ?? 0.52}" />
        </div>
      </div>

      <div id="tou-editor-block" class="form-group ${mode === 'tou' ? '' : 'hidden'}">
        <div class="card-header" style="margin-bottom:8px;">
          <label style="margin:0;">分时电价时段（支持跨午夜，如 22:00 ~ 06:00）</label>
          <button type="button" id="tou-add-slot-btn" class="btn btn-secondary btn-sm">+ 添加时段</button>
        </div>
        <div id="tou-slots-list"></div>
      </div>

      <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:16px;">
        <button type="button" id="gf-cancel-btn" class="btn btn-ghost">取消</button>
        <button type="submit" id="gf-save-btn" class="btn btn-primary">保存围栏</button>
      </div>
    </form>
    `
  );

  const slotsList = document.getElementById('tou-slots-list');
  const addSlotRow = (slot = { start: '00:00', end: '08:00', rate: 0.4 }) => {
    const row = document.createElement('div');
    row.className = 'tou-slot-row';
    row.innerHTML = `
      <input type="time" class="tou-start" value="${escapeHtml(slot.start || '00:00')}" required />
      <input type="time" class="tou-end" value="${escapeHtml(slot.end || '08:00')}" required />
      <input type="number" class="tou-rate" step="0.001" min="0" placeholder="元/kWh" value="${Number(slot.rate ?? 0.5)}" required />
      <button type="button" class="btn btn-danger btn-sm tou-del-btn">删</button>
    `;
    row.querySelector('.tou-del-btn').addEventListener('click', () => row.remove());
    slotsList.appendChild(row);
  };
  touPeriods.forEach(addSlotRow);

  document.getElementById('tou-add-slot-btn').addEventListener('click', () => addSlotRow());
  document.getElementById('gf-tariff-mode').addEventListener('change', (e) => {
    document.getElementById('tou-editor-block').classList.toggle('hidden', e.target.value !== 'tou');
  });
  document.getElementById('gf-cancel-btn').addEventListener('click', closeModal);

  const latInput = document.getElementById('gf-lat');
  const lngInput = document.getElementById('gf-lng');
  const radInput = document.getElementById('gf-radius');
  const radVal = document.getElementById('gf-radius-val');

  const mapEl = document.getElementById('geofence-editor-map');
  const mapInst = await mapAdapter.createMap(mapEl, { center: [defaultLat, defaultLng], zoom: 15 });
  STATE.maps.modal = mapInst;

  const refreshPreview = () => {
    if (!mapInst) return;
    mapInst.renderGeofences(STATE.geofences, {
      activeCenter: [Number(latInput.value), Number(lngInput.value)],
      activeRadius: Number(radInput.value),
      onPickCoord: (wLat, wLng) => {
        latInput.value = wLat.toFixed(6);
        lngInput.value = wLng.toFixed(6);
        refreshPreview();
      },
    });
  };
  refreshPreview();

  radInput.addEventListener('input', () => {
    radVal.textContent = radInput.value;
    refreshPreview();
  });
  latInput.addEventListener('change', refreshPreview);
  lngInput.addEventListener('change', refreshPreview);

  document.getElementById('geofence-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const saveBtn = document.getElementById('gf-save-btn');
    saveBtn.disabled = true;
    try {
      const tariffMode = document.getElementById('gf-tariff-mode').value;
      const costUnit = Number(document.getElementById('gf-cost-unit').value);
      let touConfig = null;
      if (tariffMode === 'tou') {
        const periods = Array.from(slotsList.querySelectorAll('.tou-slot-row')).map((r) => ({
          start: r.querySelector('.tou-start').value,
          end: r.querySelector('.tou-end').value,
          rate: Number(r.querySelector('.tou-rate').value),
        }));
        touConfig = { periods, default_rate: costUnit };
      }

      const payload = {
        name: document.getElementById('gf-name').value.trim(),
        latitude: Number(latInput.value),
        longitude: Number(lngInput.value),
        radius: Number(radInput.value),
        cost_per_unit: costUnit,
        session_fee: Number(document.getElementById('gf-session-fee').value || 0),
        billing_type: 'per_kwh',
        tariff_mode: tariffMode,
        tou_config_json: touConfig,
      };

      if (isEdit) {
        await apiFetch(`/api/geofences/${existing.id}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        toast('地理围栏已更新', 'success');
      } else {
        await apiFetch('/api/geofences', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        toast('地理围栏已创建', 'success');
      }
      closeModal();
      if (window.confirm('围栏已保存，是否立即重算历史电费以同步站名与匹配次数？')) {
        await triggerRecalculateGeofences();
      } else {
        loadChargingView();
      }
    } catch (err) {
      toast(`保存失败：${err.message}`, 'error');
    } finally {
      saveBtn.disabled = false;
    }
  });
}

async function triggerRecalculateGeofences() {
  if (STATE.busyLocks.recalc) return;
  const btn = document.getElementById('recalc-geofences-btn');
  STATE.busyLocks.recalc = true;
  const origHtml = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner-inline"></span> 自动重算中...';
  toast('正在以小事务自动分批重算全部历史围栏与电费（不阻塞采集）...', 'info', 4000);
  try {
    let totalChargesProcessed = 0;
    let totalChargesUpdated = 0;
    let totalSkippedLocked = 0;
    let totalDrivesProcessed = 0;
    let totalDrivesUpdated = 0;
    let totalBatches = 0;

    for (let round = 0; round < 40; round += 1) {
      const res = await apiFetch('/api/geofences/recalculate?batch_size=50', { method: 'POST' });
      totalChargesProcessed = Math.max(totalChargesProcessed, Number(res.charges_processed || 0));
      totalChargesUpdated += Number(res.charges_updated || 0);
      totalSkippedLocked = Math.max(totalSkippedLocked, Number(res.charges_skipped_locked || 0));
      totalDrivesProcessed = Math.max(totalDrivesProcessed, Number(res.drives_processed || 0));
      totalDrivesUpdated += Number(res.drives_updated || 0);
      totalBatches += Number(res.batches || 0);
      if (Number(res.remaining || 0) <= 0) break;
    }

    const skipPart = totalSkippedLocked > 0 ? `，跳过手工改价 ${totalSkippedLocked} 条` : '';
    toast(
      `重算完成：扫描 ${totalChargesProcessed} 次充电（更新 ${totalChargesUpdated} 次${skipPart}）、${totalDrivesProcessed} 次行程（更新 ${totalDrivesUpdated} 次），共 ${totalBatches} 批提交`,
      'success',
      5500
    );
    await loadChargingView();
  } catch (err) {
    toast(`重算失败：${err.message}`, 'error');
  } finally {
    STATE.busyLocks.recalc = false;
    btn.disabled = false;
    btn.innerHTML = origHtml;
  }
}

async function loadChargesList(page = STATE.chargesPage) {
  STATE.chargesPage = page;
  const container = document.getElementById('charges-list-container');
  const params = new URLSearchParams({
    page: String(page),
    page_size: '25',
    hide_invalid: STATE.chargesHideInvalid ? 'true' : 'false',
  });
  const fastVal = document.getElementById('charges-type-filter')?.value;
  const gfVal = document.getElementById('charges-geofence-filter')?.value;
  if (fastVal === 'true' || fastVal === 'false') params.set('fast_only', fastVal);
  if (gfVal) params.set('geofence_id', gfVal);

  try {
    const res = await apiFetch(`/api/charges?${params.toString()}`);
    const hiddenHint = document.getElementById('charges-hidden-hint');
    if (hiddenHint) {
      hiddenHint.textContent = res.hidden_invalid_count > 0 ? `已隐藏 ${res.hidden_invalid_count} 条无效插枪` : '';
    }
    const items = res.items || [];
    const sym = STATE.overview?.currency_symbol || '¥';
    if (!items.length) {
      container.innerHTML = '<div class="card empty-state"><strong>暂无符合条件的充电记录</strong></div>';
      return;
    }

    const itemsMap = new Map(items.map((item) => [Number(item.id), item]));

    const rows = items
      .map((c) => {
        const locked = Boolean(c.cost_locked);
        const lockBadge = locked ? '<span class="badge badge-orange" title="手动改价已锁定，围栏重算不会覆盖">🔒</span>' : '';
        const noteHtml = c.cost_note ? `<div class="cost-note-text" title="${escapeHtml(c.cost_note)}">${escapeHtml(c.cost_note)}</div>` : '';
        const mainLoc = c.geofence_name || c.address_short || c.location_name || '未知地点';
        const rawAddr = c.address_short_raw || c.address_name || '';
        const rawAddrSubHtml = c.geofence_name && rawAddr && rawAddr !== c.geofence_name
          ? `<span class="charge-addr-sub" title="${escapeHtml(c.address_name || rawAddr)}">${escapeHtml(rawAddr)}</span>`
          : '';
        const rateSub = c.charge_rate_kmh != null ? `${fmtNum(c.charge_rate_kmh, 0)} km/h` : '';
        const distSub = c.distance_since_last_charge_km != null ? `距上次行 ${fmtSep(c.distance_since_last_charge_km, 0)} km` : '';
        const srcMap = { manual: '已改价', geofence: '围栏', default: '默认' };
        const srcLabel = srcMap[c.cost_source] || (locked ? '已改价' : (c.geofence_id != null ? '围栏' : '默认'));
        const billedUnit = c.billed_unit_cost != null ? c.billed_unit_cost : c.unit_cost;
        const unitSub = c.cost != null && billedUnit != null ? `${fmtMoney(billedUnit, sym, 2)}/度 · ${srcLabel}` : '';
        const effVal = c.efficiency_pct != null ? Number(c.efficiency_pct) : null;
        const effCls = effVal == null ? '' : (effVal >= 90 ? 'charge-eff-good' : (effVal >= 80 ? 'charge-eff-mid' : 'charge-eff-low'));
        const tempStr = c.outside_temp_avg != null ? `${fmtNum(c.outside_temp_avg, 1)}°C` : '';
        const effTopHtml = effVal != null
          ? `<span class="${effCls}">${fmtNum(effVal, 1)}%</span>${tempStr ? ` <span style="color:var(--text-secondary);font-size:11.5px;">· ${tempStr}</span>` : ''}`
          : (tempStr || '--');
        const usedNum = c.charge_energy_used != null ? Number(c.charge_energy_used) : null;
        const lossNum = c.energy_loss_kwh != null ? Number(c.energy_loss_kwh) : null;
        const lossCostNum = c.energy_loss_cost_cny != null ? Number(c.energy_loss_cost_cny) : null;
        const lossSubHtml = usedNum != null && usedNum > 0.01 && lossNum != null
          ? `<div class="charge-loss-sub" title="${lossCostNum != null ? `其他消耗约合电费 ${escapeHtml(fmtMoney(lossCostNum, sym, 2))}` : '桩端耗电与实际入电池差额'}">桩耗 ${fmtNum(usedNum, 1)} · 损 ${fmtNum(lossNum, 1)} 度</div>`
          : '';
        return `
      <tr class="clickable charge-card-row" data-charge-id="${c.id}">
        <td class="charge-time-cell">
          <strong>${escapeHtml((c.start_date_local || '').slice(0, 16))}</strong>
          <div class="card-subtitle">${fmtDuration(c.duration_min)}</div>
        </td>
        <td class="charge-loc-cell">
          <div title="${escapeHtml(c.location_name || '')}"><strong>${escapeHtml(mainLoc)}</strong></div>
          <div class="card-subtitle">${c.is_fast_charge ? '<span class="badge badge-charge-fast">直流快充</span>' : '<span class="badge badge-charge-slow">交流慢充</span>'}${rawAddrSubHtml}</div>
        </td>
        <td class="charge-added-cell">
          <strong>+${fmtSep(c.charge_energy_added, 2)} kWh</strong>
          ${distSub ? `<div class="card-subtitle">${escapeHtml(distSub)}</div>` : ''}
        </td>
        <td class="charge-soc-cell">${c.start_battery_level ?? '--'}% → ${c.end_battery_level ?? '--'}%</td>
        <td class="charge-power-cell">
          <div>${c.max_power_kw != null ? `${fmtNum(c.max_power_kw, 1)} kW` : '--'}</div>
          ${rateSub ? `<div class="card-subtitle">${escapeHtml(rateSub)}</div>` : ''}
        </td>
        <td class="charge-eff-cell">
          <div>${effTopHtml}</div>
          ${lossSubHtml}
        </td>
        <td class="charge-cost-cell">
          <div class="cost-cell">
            <div class="cost-main-row">
              <strong>${c.cost != null ? escapeHtml(fmtMoney(c.cost, sym, 2)) : '--'}</strong>
              ${lockBadge}
            </div>
            ${unitSub ? `<div class="charge-cost-sub">${escapeHtml(unitSub)}</div>` : ''}
            ${noteHtml}
          </div>
        </td>
        <td class="charge-op-cell">
          <div class="cost-actions">
            <button type="button" class="btn btn-ghost btn-sm" data-cost-edit="${c.id}">改价</button>
            ${locked ? `<button type="button" class="btn btn-secondary btn-sm" data-cost-unlock="${c.id}">解锁</button>` : ''}
          </div>
        </td>
      </tr>`;
      })
      .join('');

    container.innerHTML = `
      <div class="card">
        <div class="card-header"><h3 class="card-title">充电历史记录 (${res.total})</h3><span class="card-subtitle">点击任意行查看充电曲线；点击「改价」可手动锁定实付电费，防止围栏重算覆盖</span></div>
        <div class="table-wrap">
          <table class="data-table charges-refined-table">
            <thead>
              <tr>
                <th>开始时间</th>
                <th>地点与类型</th>
                <th><span class="battery-inline-label">充入 / 距上次充电 ${tipIcon('上方为本次入电池净电量；下方为上次有效充电结束至本次插枪之间累计行驶里程')}</span></th>
                <th>SOC 变化</th>
                <th>峰值 / 速率</th>
                <th><span class="battery-inline-label">效率 / 加热与损耗 ${tipIcon('效率 = 入电池净量 ÷ 桩端耗电量。差额包含冬天电池加热、车内开空调/座椅加热/娱乐用电及充电转换损耗，特斯拉接口不单独分表拆分')}</span></th>
                <th>电费</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
        <div class="pagination">
          <span>共 ${res.total} 条充电记录 · 第 ${res.page} / ${res.pages} 页</span>
          <div class="pagination-btns">
            <button class="btn btn-secondary btn-sm" id="charges-prev-btn" ${res.page <= 1 ? 'disabled' : ''}>上一页</button>
            <button class="btn btn-secondary btn-sm" id="charges-next-btn" ${res.page >= res.pages ? 'disabled' : ''}>下一页</button>
          </div>
        </div>
      </div>
    `;

    container.querySelectorAll('tr[data-charge-id]').forEach((tr) => {
      tr.addEventListener('click', () => openChargeDetailModal(Number(tr.dataset.chargeId)));
    });
    container.querySelectorAll('[data-cost-edit]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const item = itemsMap.get(Number(btn.dataset.costEdit));
        if (item) openChargeCostModal(item, sym);
      });
    });
    container.querySelectorAll('[data-cost-unlock]').forEach((btn) => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        await unlockChargeCost(Number(btn.dataset.costUnlock));
      });
    });
    document.getElementById('charges-prev-btn')?.addEventListener('click', () => loadChargesList(res.page - 1));
    document.getElementById('charges-next-btn')?.addEventListener('click', () => loadChargesList(res.page + 1));

    if (STATE.pendingHighlightChargeId != null) {
      const targetId = Number(STATE.pendingHighlightChargeId);
      const targetRow = container.querySelector(`tr[data-charge-id="${targetId}"]`);
      if (targetRow) {
        STATE.pendingHighlightChargeId = null;
        targetRow.classList.remove('drain-row-flash');
        void targetRow.offsetWidth;
        targetRow.classList.add('drain-row-flash');
        targetRow.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
    }
  } catch (err) {
    if (err.status !== 401) {
      container.innerHTML = `<div class="card empty-state"><strong>加载充电记录失败</strong>${escapeHtml(err.message)}</div>`;
    }
  }
}

function openChargeCostModal(charge, sym = '¥') {
  const title = '手动修改单次充电费用';
  const sub = `${charge.start_date_local ? charge.start_date_local.slice(0, 16) : ''} · ${charge.location_name || '未知地点'} · +${fmtNum(charge.charge_energy_added, 2)} kWh`;
  openModal(
    title,
    sub,
    `
    <form id="charge-cost-form" style="max-width:460px;">
      <div class="form-group">
        <label for="cc-cost">实付电费 (${escapeHtml(sym)})</label>
        <input id="cc-cost" type="number" step="0.01" min="0" required value="${charge.cost != null ? Number(charge.cost).toFixed(2) : ''}" placeholder="例如：28.50（免费充电填 0）" />
        <div class="form-hint">保存后将自动加锁（🔒），后续执行「分批重算历史电费」不会覆盖此记录。</div>
      </div>
      <div class="form-group">
        <label for="cc-note">备注（可选）</label>
        <input id="cc-note" type="text" maxlength="120" value="${escapeHtml(charge.cost_note || '')}" placeholder="例如：第三方快充实付 / 免费目的地充 / 含停车费" />
      </div>
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:18px;flex-wrap:wrap;">
        <div>
          ${charge.cost_locked ? '<button type="button" id="cc-unlock-btn" class="btn btn-secondary btn-sm">解锁并恢复围栏自动计费</button>' : ''}
        </div>
        <div style="display:flex;gap:8px;">
          <button type="button" id="cc-cancel-btn" class="btn btn-ghost">取消</button>
          <button type="submit" id="cc-save-btn" class="btn btn-primary">保存并锁定</button>
        </div>
      </div>
    </form>
    `
  );

  document.getElementById('cc-cancel-btn')?.addEventListener('click', closeModal);
  document.getElementById('cc-unlock-btn')?.addEventListener('click', async () => {
    closeModal();
    await unlockChargeCost(charge.id);
  });

  document.getElementById('charge-cost-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const rawCost = document.getElementById('cc-cost').value;
    const costNum = Number(rawCost);
    if (rawCost === '' || Number.isNaN(costNum) || costNum < 0) {
      toast('请输入有效的非负电费金额', 'warning');
      return;
    }
    const noteVal = document.getElementById('cc-note').value.trim();
    const btn = document.getElementById('cc-save-btn');
    btn.disabled = true;
    try {
      await apiFetch(`/api/charges/${charge.id}/cost`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ cost: costNum, cost_note: noteVal || null, unlock: false }),
      });
      toast('已保存实付电费并锁定，统计数据已同步刷新', 'success');
      closeModal();
      await Promise.all([loadChargingView(true), loadChargesList(STATE.chargesPage)]);
    } catch (err) {
      toast(`保存电费失败：${err.message}`, 'error');
      btn.disabled = false;
    }
  });
}

async function unlockChargeCost(chargeId) {
  try {
    await apiFetch(`/api/charges/${chargeId}/cost`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ unlock: true }),
    });
    toast('已解锁并恢复围栏自动计费', 'success');
    await Promise.all([loadChargingView(true), loadChargesList(STATE.chargesPage)]);
  } catch (err) {
    toast(`解锁失败：${err.message}`, 'error');
  }
}

async function openChargeDetailModal(chargeId, opts = {}) {
  const showLocateBtn = Boolean(opts && opts.showLocateBtn);
  openModal('充电曲线加载中...', '', '<div class="empty-state"><span class="spinner-inline"></span> 正在加载充电能耗对账与曲线...</div>');
  const boxEl = document.getElementById('modal-box');
  if (boxEl) boxEl.classList.add('modal-charge-detail');
  try {
    const res = await apiFetch(`/api/charges/${chargeId}?max_points=500`);
    const c = res.charge || {};
    const s = res.summary || {};
    const sym = STATE.overview?.currency_symbol || '¥';

    const titleText = c.geofence_name || c.location_name || '充电详情';
    const timeRangeText = `${c.start_date_local ? c.start_date_local.slice(0, 16) : ''} ~ ${c.end_date_local ? c.end_date_local.slice(11, 16) : ''} · ${fmtDuration(c.duration_min)}`;
    const typeBadge = c.is_fast_charge
      ? '<span class="badge badge-charge-fast">直流快充</span>'
      : '<span class="badge badge-charge-slow">交流慢充</span>';
    const rawAddr = c.address_name || c.address_short_raw || '';
    const addrMeta = c.geofence_name && rawAddr && rawAddr !== c.geofence_name
      ? `<span>原地址：${escapeHtml(rawAddr)}</span>`
      : '';
    const heaterActive = c.battery_heater_active === true;
    const isColdTemp = c.outside_temp_avg != null && Number(c.outside_temp_avg) < 10;
    const heaterLabel = isColdTemp ? '含电池加热' : '含电池温控';
    const heaterMin = c.battery_heater_minutes != null ? Math.round(Number(c.battery_heater_minutes)) : 0;
    const heaterPill = heaterActive
      ? `<span class="charge-heater-pill ${isColdTemp ? 'is-cold' : ''}">${heaterLabel}${heaterMin > 0 ? ` · 约 ${heaterMin} 分钟` : ''}</span>`
      : '';

    const srcMap = { manual: '手工改价', geofence: '围栏', default: '默认' };
    const srcLabel = srcMap[c.cost_source] || (c.cost_locked ? '手工改价' : (c.geofence_id != null ? '围栏' : '默认'));
    const added = Number(c.charge_energy_added || 0);
    const hasUsed = c.charge_energy_used != null && Number(c.charge_energy_used) > 0.01;
    const used = hasUsed ? Number(c.charge_energy_used) : null;
    const loss = hasUsed && c.energy_loss_kwh != null ? Number(c.energy_loss_kwh) : null;
    const effPct = c.efficiency_pct ?? s.charging_efficiency_pct;
    const lossRatio = c.loss_ratio_pct ?? s.loss_ratio_pct;
    const addedBarPct = effPct != null ? Math.min(100, Math.max(0, Number(effPct))) : 100;
    const lossBarPct = lossRatio != null ? Math.min(100, Math.max(0, Number(lossRatio))) : Math.max(0, 100 - addedBarPct);
    const isHighLoss = lossRatio != null && Number(lossRatio) >= 15;

    const reconHtml = hasUsed
      ? `
      <div class="charge-recon-card">
        <div class="charge-recon-head">
          <span>能量与电费去向对账</span>
          <span style="font-size:11.5px;color:var(--text-secondary);font-weight:500;">${escapeHtml(srcLabel)}${c.cost_locked ? ' 🔒' : ''}${c.cost_note ? ` · ${escapeHtml(c.cost_note)}` : ''}</span>
        </div>
        <div class="charge-struct-bar" role="img" aria-label="入电池与其他消耗比例条">
          <div class="charge-struct-seg is-added" style="width:${addedBarPct.toFixed(1)}%;"></div>
          ${loss != null && loss > 0 ? `<div class="charge-struct-seg is-loss" style="width:${Math.max(2, lossBarPct).toFixed(1)}%;"></div>` : ''}
        </div>
        <div class="charge-recon-grid">
          <div class="charge-recon-item">
            <div class="charge-recon-item-label">① 桩端总耗电（账单计费）</div>
            <div class="charge-recon-item-val">${fmtSep(used, 2)} <small style="font-size:12px;font-weight:500;">kWh</small></div>
            <div class="charge-recon-item-sub">100% · 实付 ${c.cost != null ? escapeHtml(fmtMoney(c.cost, sym, 2)) : '--'}${c.billed_unit_cost != null ? ` · ${escapeHtml(fmtMoney(c.billed_unit_cost, sym, 2))}/度 ${escapeHtml(srcLabel)}` : ''}</div>
          </div>
          <div class="charge-recon-item">
            <div class="charge-recon-item-label">② 实际入电池（净充入）</div>
            <div class="charge-recon-item-val is-green">${fmtSep(added, 2)} <small style="font-size:12px;font-weight:500;">kWh</small></div>
            <div class="charge-recon-item-sub">效率 ${effPct != null ? `${fmtNum(effPct, 1)}%` : '--'}${c.added_cost_cny != null ? ` · 折合 ${escapeHtml(fmtMoney(c.added_cost_cny, sym, 2))}` : ''}</div>
          </div>
          <div class="charge-recon-item">
            <div class="charge-recon-item-label">③ 其他消耗（加热/空调/娱乐/线损）</div>
            <div class="charge-recon-item-val ${isHighLoss ? 'is-orange' : ''}">${loss != null ? `${fmtSep(loss, 2)}` : '--'} <small style="font-size:12px;font-weight:500;">kWh</small></div>
            <div class="charge-recon-item-sub">占比 ${lossRatio != null ? `${fmtNum(lossRatio, 1)}%` : '--'}${c.energy_loss_cost_cny != null ? ` · 约 ${escapeHtml(fmtMoney(c.energy_loss_cost_cny, sym, 2))}` : ''}</div>
          </div>
        </div>
        <div class="charge-recon-note">注：特斯拉接口不单独分表计量加热/空调/娱乐与线损，统一体现为「桩端耗电 − 实际入电池」差额</div>
      </div>`
      : `
      <div class="charge-recon-card">
        <div class="charge-recon-head"><span>能量与电费去向对账</span></div>
        <div style="font-size:13px;color:var(--text-secondary);">桩端计费电量缺失（仅记录入电池 <strong>+${fmtSep(added, 2)} kWh</strong>${c.cost != null ? ` · 实付 ${escapeHtml(fmtMoney(c.cost, sym, 2))}` : ''}），不计算虚假 0 损耗。</div>
      </div>`;

    const socDelta = c.start_battery_level != null && c.end_battery_level != null
      ? Number(c.end_battery_level) - Number(c.start_battery_level)
      : null;
    const distPart = c.distance_since_last_charge_km != null ? `距上次行 ${fmtSep(c.distance_since_last_charge_km, 0)} km` : '';
    const socSub = [socDelta != null ? `+${socDelta}%` : '', distPart].filter(Boolean).join(' · ');

    const envSub = c.inside_temp_avg != null
      ? `车内 ${fmtNum(c.inside_temp_avg, 1)}°C`
      : (heaterActive ? `${heaterLabel}开启` : '环境均温');

    const hasAc = Boolean(c.has_ac_telemetry ?? s.has_ac_telemetry);
    const fourthCard = hasAc
      ? `<div class="mini-stat">
           <div class="mini-stat-label">最高电压 / 电流</div>
           <div class="mini-stat-value">${s.max_voltage_v ?? '--'} V / ${s.max_current_a ?? '--'} A</div>
           <div class="charge-param-sub">交流车载充电机读数</div>
         </div>`
      : `<div class="mini-stat">
           <div class="mini-stat-label">实际度电成本</div>
           <div class="mini-stat-value" style="${isHighLoss ? 'color:var(--accent-orange);' : ''}">${c.added_unit_cost != null ? `入电池 ${escapeHtml(fmtMoney(c.added_unit_cost, sym, 2))}/度` : '--'}</div>
           <div class="charge-param-sub">桩端单价 ${c.billed_unit_cost != null ? `${escapeHtml(fmtMoney(c.billed_unit_cost, sym, 2))}/度` : '--'}</div>
         </div>`;

    openModal(
      titleText,
      timeRangeText,
      `
      <div class="charge-detail-meta-strip">
        ${typeBadge}
        ${heaterPill}
        ${addrMeta}
      </div>
      ${reconHtml}
      <div class="charge-param-grid">
        <div class="mini-stat">
          <div class="mini-stat-label">SOC 变化</div>
          <div class="mini-stat-value">${c.start_battery_level ?? '--'}% → ${c.end_battery_level ?? '--'}%</div>
          ${socSub ? `<div class="charge-param-sub">${escapeHtml(socSub)}</div>` : ''}
        </div>
        <div class="mini-stat">
          <div class="mini-stat-label">峰值 / 平均功率</div>
          <div class="mini-stat-value">${fmtNum(s.max_power_kw, 1)} / ${fmtNum(s.avg_power_kw, 1)} kW</div>
          ${c.charge_rate_kmh != null ? `<div class="charge-param-sub">平均速率 ${fmtNum(c.charge_rate_kmh, 0)} km/h</div>` : ''}
        </div>
        <div class="mini-stat">
          <div class="mini-stat-label">环境与热管理</div>
          <div class="mini-stat-value">${c.outside_temp_avg != null ? `车外 ${fmtNum(c.outside_temp_avg, 1)}°C` : '--'}</div>
          <div class="charge-param-sub">${escapeHtml(envSub)}</div>
        </div>
        ${fourthCard}
      </div>
      <div id="charge-detail-chart" class="chart-box"></div>
      ${!hasAc ? '<div class="charge-curve-note">直流快充绕过车载交流充电机，特斯拉 API 不提供直流实时电压与电流</div>' : ''}
      ${showLocateBtn ? `<div class="modal-inplace-footer"><span class="modal-inplace-hint">关闭弹窗将停留在当前页面与滚动位置</span><button type="button" id="modal-locate-charge-btn" class="btn btn-secondary btn-sm">在列表页中定位 ↗</button></div>` : ''}
      `
    );
    const liveBox = document.getElementById('modal-box');
    if (liveBox) liveBox.classList.add('modal-charge-detail');
    if (showLocateBtn) {
      document.getElementById('modal-locate-charge-btn')?.addEventListener('click', () => {
        closeModal();
        STATE.pendingHighlightChargeId = Number(chargeId);
        switchView('charging');
      });
    }

    const chartEl = document.getElementById('charge-detail-chart');
    if (res.curve && res.curve.length) {
      renderChargeCurveChart(chartEl, res.curve, STATE.theme, { hasAcTelemetry: hasAc });
    } else {
      chartEl.innerHTML = '<div class="empty-state">该次充电无详细采样点</div>';
    }
  } catch (err) {
    if (err.status !== 401) {
      openModal('加载失败', '', `<div class="empty-state">${escapeHtml(err.message)}</div>`);
    }
  }
}

function buildChargeBriefingData() {
  const stats = STATE.lastChargeStats || {};
  const ev = stats.ev_vs_ice || {};
  const sum = stats.summary || {};
  const fvs = stats.fast_vs_slow || {};
  const socDist = STATE.lastChargeSocDist || {};
  const stations = STATE.lastChargeStations?.stations || [];
  const geofences = STATE.geofences || [];
  const sym = ev.currency_symbol || '¥';

  const totalCount = sum.total_charge_count ?? fvs.total_count ?? ((fvs.fast_count || 0) + (fvs.slow_count || 0));
  const invFiltered = sum.invalid_sessions_filtered ?? stats.invalid_sessions_filtered ?? 0;
  const manualLocked = sum.manual_locked_count ?? ev.manual_locked_count ?? 0;
  const addedKwh = sum.total_energy_added_kwh ?? ev.total_energy_added_kwh ?? ev.total_energy_kwh ?? 0;
  const usedKwh = sum.total_energy_used_kwh ?? ev.total_energy_used_kwh ?? 0;
  const lossKwh = sum.total_loss_kwh ?? ev.total_loss_kwh ?? 0;
  const lossRatio = sum.loss_ratio_pct ?? ev.loss_ratio_pct ?? 0;
  const lossCost = sum.loss_cost_cny ?? ev.loss_cost_cny ?? 0;
  const wEff = sum.weighted_efficiency_pct ?? ev.weighted_efficiency_pct;
  const billedUnit = sum.avg_billed_unit_cost ?? ev.avg_billed_unit_cost;
  const addedUnit = sum.avg_added_unit_cost ?? ev.avg_added_unit_cost;

  const fastCount = Number(fvs.fast_count || 0);
  const slowCount = Number(fvs.slow_count || 0);
  const fastCountPct = totalCount > 0 ? (fastCount / totalCount) * 100 : 0;
  const slowCountPct = totalCount > 0 ? (slowCount / totalCount) * 100 : 0;
  const fastRatio = fvs.fast_ratio_pct ?? 0;
  const slowRatio = fvs.slow_ratio_pct ?? 0;
  const fullRatio = socDist.full_charge_ratio_pct;

  const freqStations = stations.filter((s) => Number(s.count || 0) >= 5 && s.avg_efficiency_pct != null);
  const lowEffStations = freqStations.filter((s) => Number(s.avg_efficiency_pct) < 85);
  const topStation = stations[0] || null;
  const bestFreq = freqStations.length
    ? [...freqStations].sort((a, b) => Number(b.avg_efficiency_pct) - Number(a.avg_efficiency_pct))[0]
    : null;
  const worstFreq = freqStations.length
    ? [...freqStations].sort((a, b) => Number(a.avg_efficiency_pct) - Number(b.avg_efficiency_pct))[0]
    : null;

  const alerts = [];
  if (geofences.length === 0 && manualLocked === 0) {
    alerts.push({
      level: 'info',
      tag: '计价优化',
      text: `尚未配置地理围栏，当前全按默认价 ${fmtMoney(billedUnit ?? 0.8, sym, 2)}/度估算；可在常去站一键设为围栏启用真实峰谷电价。`,
    });
  }
  if (lowEffStations.length) {
    const names = lowEffStations.map((s) => `${formatStationBriefName(s)}（${fmtNum(s.avg_efficiency_pct, 1)}%）`).join('、');
    alerts.push({
      level: 'warn',
      tag: '低效站点',
      text: `高频低效站：${names} — 短补电/低温底噪偏高，尽量合并大电量充减少损耗。`,
    });
  }
  if (fullRatio != null && Number(fullRatio) < 50) {
    alerts.push({
      level: 'warn',
      tag: '满充校准',
      text: `当前 LFP 满充比例（≥95%）仅 ${fmtNum(fullRatio, 1)}%，建议每周至少 1 次 100% 满充以维持 BMS 电量校准精度。`,
    });
  }

  const hasWarn = alerts.some((a) => a.level === 'warn');
  const verdict = `累计净省 ${fmtMoney(ev.savings, sym, 2)}（较油车省 ${fmtNum(ev.savings_pct, 1)}%），${totalCount} 次有效充电综合效率 ${wEff != null ? `${fmtNum(wEff, 1)}%` : '--'}${fullRatio != null && Number(fullRatio) >= 50 ? '，满充习惯优秀。' : '，需留意满充频率。'}`;
  const keyRefText = `每公里真实电费 ${fmtMoney(ev.ev_cost_per_km, sym, 2)}/km · 总充电损耗 ${fmtSep(lossKwh, 1)} 度 / ${fmtMoney(lossCost, sym, 1)}`;

  return {
    generatedAt: fmtBeijingTime(new Date().toISOString()),
    sym,
    ev,
    totalCount,
    invFiltered,
    manualLocked,
    addedKwh,
    usedKwh,
    lossKwh,
    lossRatio,
    lossCost,
    wEff,
    billedUnit,
    addedUnit,
    fastCount,
    slowCount,
    fastCountPct,
    slowCountPct,
    fastRatio,
    slowRatio,
    avgStartSoc: socDist.avg_start_soc,
    avgEndSoc: socDist.avg_end_soc,
    fullCount: socDist.full_charge_count,
    fullRatio,
    stationTotal: stations.length,
    geofenceCount: geofences.length,
    topStation,
    bestFreq,
    worstFreq,
    alerts,
    hasWarn,
    verdict,
    keyRefText,
  };
}

function formatChargeBriefingMarkdown(b) {
  const s = b.sym;
  const lines = [];
  lines.push('# Tesla Pulse · 充电与账单诊断简报');
  lines.push('');
  lines.push(`- **生成时间**：${b.generatedAt}`);
  lines.push(`- **累计省下油费**：**${fmtMoney(b.ev.savings, s, 2)}**（节省比例 ${fmtNum(b.ev.savings_pct, 1)}%）`);
  lines.push(`- **综合充电效率**：${b.wEff != null ? `${fmtNum(b.wEff, 1)}%` : '--'}（有效 ${b.totalCount} 次）`);
  lines.push(`- **综合评估**：${b.verdict}`);
  lines.push('');
  lines.push('## 优化建议与参考提示');
  if (b.alerts.length) {
    b.alerts.forEach((a) => lines.push(`- **[${a.tag}]** ${a.text}`));
  } else {
    lines.push('- ✅ 当前计价配置、站点效率与 LFP 满充习惯均处于健康状态');
  }
  lines.push(`- 关键参考：${b.keyRefText}`);
  lines.push('');
  lines.push('## 1. 电量与损耗总账');
  lines.push(`- 入电池净量：${fmtSep(b.addedKwh, 2)} kWh`);
  lines.push(`- 桩端计费量：${fmtSep(b.usedKwh, 2)} kWh`);
  lines.push(`- 总损耗电量 / 损耗率：${fmtSep(b.lossKwh, 2)} kWh / ${fmtNum(b.lossRatio, 1)}%（约 ${fmtMoney(b.lossCost, s, 2)}）`);
  lines.push(`- 电量加权综合效率：${b.wEff != null ? `${fmtNum(b.wEff, 1)}%` : '--'}`);
  lines.push(`- 已自动过滤无效插枪：${b.invFiltered} 次`);
  lines.push('');
  lines.push('## 2. 费用与油电经济账');
  lines.push(`- 累计电费：${fmtMoney(b.ev.ev_cost, s, 2)}`);
  lines.push(`- 桩端均价 / 入电池折算成本：${b.billedUnit != null ? `${fmtMoney(b.billedUnit, s, 2)}/度` : '--'} / ${b.addedUnit != null ? `${fmtMoney(b.addedUnit, s, 2)}/度` : '--'}`);
  lines.push(`- 每公里电费：${fmtMoney(b.ev.ev_cost_per_km, s, 2)}/km`);
  lines.push(`- 同里程油车估算：${fmtMoney(b.ev.ice_cost, s, 2)}（${b.ev.gas_consumption_l_per_100km} L/100km · ${s}${b.ev.gas_price_per_liter}/L）`);
  lines.push(`- 累计净省油费：${fmtMoney(b.ev.savings, s, 2)}`);
  lines.push('');
  lines.push('## 3. 补能习惯与 LFP 满充');
  lines.push(`- 快充 / 慢充次数：${b.fastCount} 次（${fmtNum(b.fastCountPct, 1)}%） / ${b.slowCount} 次（${fmtNum(b.slowCountPct, 1)}%）`);
  lines.push(`- 电量占比：快充 ${fmtNum(b.fastRatio, 1)}% · 慢充 ${fmtNum(b.slowRatio, 1)}%`);
  lines.push(`- 平均起始 / 结束 SOC：${b.avgStartSoc != null ? `${fmtNum(b.avgStartSoc, 1)}%` : '--'} → ${b.avgEndSoc != null ? `${fmtNum(b.avgEndSoc, 1)}%` : '--'}`);
  lines.push(`- 满充比例（≥95%）：${b.fullRatio != null ? `${fmtNum(b.fullRatio, 1)}%` : '--'}（${b.fullCount ?? 0}/${b.totalCount} 次）`);
  lines.push('');
  lines.push('## 4. 常去站点效率洞察');
  if (b.topStation) {
    lines.push(`- 最常去站点：${formatStationBriefName(b.topStation)}（${b.topStation.count} 次 · ${b.topStation.avg_efficiency_pct != null ? `${fmtNum(b.topStation.avg_efficiency_pct, 1)}%` : '--'}）`);
  }
  if (b.bestFreq && b.worstFreq) {
    lines.push(`- 高频站最高 / 最低效率：${formatStationBriefName(b.bestFreq)} ${fmtNum(b.bestFreq.avg_efficiency_pct, 1)}% vs ${formatStationBriefName(b.worstFreq)} ${fmtNum(b.worstFreq.avg_efficiency_pct, 1)}%`);
  }
  lines.push(`- 已建地理围栏 / 手工改价：${b.geofenceCount} 个 / ${b.manualLocked} 条`);
  return lines.join('\n');
}

function openChargeBriefingModal() {
  if (!STATE.lastChargeStats) {
    toast('请先等待充电统计数据加载完成', 'warning');
    return;
  }
  const b = buildChargeBriefingData();
  const s = b.sym;
  const mdText = formatChargeBriefingMarkdown(b);

  const alertBoxCls = b.alerts.length ? (b.hasWarn ? 'is-warn' : 'is-season') : 'is-clear';
  const alertBadgeCls = b.alerts.length ? (b.hasWarn ? 'badge-orange' : 'badge-blue') : 'badge-green';
  const alertTitle = b.alerts.length
    ? `优化建议与参考提示（${b.alerts.length} 项）`
    : '账单计价与站点效率状态良好';
  const alertItemsHtml = b.alerts.length
    ? b.alerts.map((a) => `<li><span class="briefing-note-tag lvl-${a.level}">${escapeHtml(a.tag)}</span>${escapeHtml(a.text)}</li>`).join('')
    : '<li>地理围栏、站点效率与 LFP 满充比例均表现健康。</li>';

  const fullEval = b.fullRatio != null
    ? (Number(b.fullRatio) >= 70 ? '优秀' : (Number(b.fullRatio) >= 50 ? '良好' : '偏低'))
    : '--';

  const html = `
    <div class="briefing-hero is-healthy">
      <div class="briefing-hero-score">
        <span class="briefing-score-num" style="color:var(--accent-green);">${escapeHtml(fmtMoney(b.ev.savings, s, 0))}</span>
      </div>
      <div class="briefing-hero-main">
        <div class="briefing-hero-badges">
          <span class="badge badge-green">节省比例 ${fmtNum(b.ev.savings_pct, 1)}%</span>
          <span class="badge badge-neutral">综合效率 ${b.wEff != null ? `${fmtNum(b.wEff, 1)}%` : '--'}</span>
          <span class="badge badge-neutral">有效 ${b.totalCount} 次</span>
        </div>
        <p class="briefing-hero-verdict">${escapeHtml(b.verdict)}</p>
      </div>
    </div>

    <div class="briefing-alert-box ${alertBoxCls}">
      <div class="briefing-alert-head">
        <span>${escapeHtml(alertTitle)}</span>
        <span class="badge ${alertBadgeCls}">${b.alerts.length ? `${b.alerts.length} 项` : '健康'}</span>
      </div>
      <ul class="briefing-list">${alertItemsHtml}</ul>
      <div class="briefing-peak-note"><strong>关键参考</strong>：${escapeHtml(b.keyRefText)}</div>
    </div>

    <div class="briefing-grid">
      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">1. 电量与损耗总账</h4>
          <span class="briefing-module-sub">全量 ${b.totalCount} 次</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">入电池净量</span><span class="briefing-kv-v">${fmtSep(b.addedKwh, 1)} kWh</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">桩端计费量</span><span class="briefing-kv-v">${fmtSep(b.usedKwh, 1)} kWh</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">充电损耗 / 损耗率</span><span class="briefing-kv-v" style="color:var(--accent-orange);">${fmtSep(b.lossKwh, 1)} 度 (${fmtNum(b.lossRatio, 1)}%)</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">损耗电费 / 综合效率</span><span class="briefing-kv-v">约 ${escapeHtml(fmtMoney(b.lossCost, s, 1))} · ${b.wEff != null ? `${fmtNum(b.wEff, 1)}%` : '--'}</span></div>
          <div class="briefing-kv-sub">已自动过滤 ${b.invFiltered} 次 0 kWh 无效插枪，全页 0 误差平账</div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">2. 费用与油电经济账</h4>
          <span class="briefing-module-sub">${escapeHtml(fmtMoney(b.ev.ev_cost_per_km, s, 2))}/km</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">累计电费</span><span class="briefing-kv-v">${escapeHtml(fmtMoney(b.ev.ev_cost, s, 2))}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">桩端均价 / 入电池成本</span><span class="briefing-kv-v">${b.billedUnit != null ? escapeHtml(fmtMoney(b.billedUnit, s, 2)) : '--'} / ${b.addedUnit != null ? escapeHtml(fmtMoney(b.addedUnit, s, 2)) : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">同里程油车估算</span><span class="briefing-kv-v">${escapeHtml(fmtMoney(b.ev.ice_cost, s, 2))}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">累计净省油费</span><span class="briefing-kv-v" style="color:var(--accent-green);">${escapeHtml(fmtMoney(b.ev.savings, s, 2))} (${fmtNum(b.ev.savings_pct, 1)}%)</span></div>
          <div class="briefing-kv-sub">油车基准：${b.ev.gas_consumption_l_per_100km} L/100km · ${escapeHtml(s)}${b.ev.gas_price_per_liter}/L</div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">3. 补能习惯与 LFP 满充</h4>
          <span class="briefing-module-sub">${b.totalCount} 次有效</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">快充 / 慢充次数</span><span class="briefing-kv-v">${b.fastCount} 次 (${fmtNum(b.fastCountPct, 1)}%) / ${b.slowCount} 次 (${fmtNum(b.slowCountPct, 1)}%)</span></div>
          <div class="briefing-kv-sub" style="margin-top:-2px;">电量占比：快充 ${fmtNum(b.fastRatio, 1)}% · 慢充 ${fmtNum(b.slowRatio, 1)}%</div>
          <div class="briefing-kv"><span class="briefing-kv-k">平均起止 SOC</span><span class="briefing-kv-v">${b.avgStartSoc != null ? `${fmtNum(b.avgStartSoc, 1)}%` : '--'} → ${b.avgEndSoc != null ? `${fmtNum(b.avgEndSoc, 1)}%` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">满充比例 (≥95%)</span><span class="briefing-kv-v" style="color:${Number(b.fullRatio || 0) >= 50 ? 'var(--accent-green)' : 'var(--accent-orange)'};">${b.fullRatio != null ? `${fmtNum(b.fullRatio, 1)}%` : '--'} (${b.fullCount ?? 0}/${b.totalCount})</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">LFP 校准评价</span><span class="briefing-kv-v">${escapeHtml(fullEval)}</span></div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">4. 常去站点效率洞察</h4>
          <span class="briefing-module-sub">共 ${b.stationTotal} 站</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">最常去站点</span><span class="briefing-kv-v">${b.topStation ? `${escapeHtml(formatStationBriefName(b.topStation))} (${b.topStation.count}次)` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">高频最高效率</span><span class="briefing-kv-v" style="color:var(--accent-green);">${b.bestFreq ? `${escapeHtml(formatStationBriefName(b.bestFreq))} ${fmtNum(b.bestFreq.avg_efficiency_pct, 1)}%` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">高频最低效率</span><span class="briefing-kv-v" style="color:${b.worstFreq && Number(b.worstFreq.avg_efficiency_pct) < 85 ? 'var(--accent-orange)' : 'var(--text-primary)'};">${b.worstFreq ? `${escapeHtml(formatStationBriefName(b.worstFreq))} ${fmtNum(b.worstFreq.avg_efficiency_pct, 1)}%` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">围栏 / 手工改价</span><span class="briefing-kv-v">${b.geofenceCount} 个围栏 / ${b.manualLocked} 条改价</span></div>
        </div>
      </section>
    </div>

    <div class="briefing-footer">
      <span class="briefing-footer-hint">纯前端基于当前页面已加载数据实时生成，零额外 API 请求</span>
      <div class="briefing-footer-actions">
        <button type="button" id="charge-briefing-copy-md-btn" class="btn btn-primary btn-sm">一键复制 Markdown 简报</button>
        <button type="button" id="charge-briefing-close-btn" class="btn btn-secondary btn-sm">关闭</button>
      </div>
    </div>
  `;

  openModal('充电与账单诊断简报', `有效 ${b.totalCount} 次 · 综合效率 ${b.wEff != null ? `${fmtNum(b.wEff, 1)}%` : '--'}`, html);
  const box = document.getElementById('modal-box');
  if (box) box.classList.add('modal-briefing');

  document.getElementById('charge-briefing-close-btn')?.addEventListener('click', closeModal);
  document.getElementById('charge-briefing-copy-md-btn')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    try {
      await copyTextWithFallback(mdText);
      btn.textContent = '✓ 已复制 Markdown';
      toast('已复制 Markdown 诊断简报到剪贴板', 'success');
      setTimeout(() => {
        if (document.body.contains(btn)) btn.textContent = '一键复制 Markdown 简报';
      }, 2200);
    } catch (err) {
      toast(`复制失败：${err.message}`, 'error');
    }
  });
}

// ---------------------------------------------------------------------------
// 4. Battery Health & Winter Efficiency View
// ---------------------------------------------------------------------------

function energyUnitLabel(unit = STATE.energyUnit) {
  return unit === 'wh' ? 'Wh/km' : '度/百公里';
}

function fmtEnergyConsumption(whPerKm, unit = STATE.energyUnit, decimals = 1) {
  if (whPerKm === null || whPerKm === undefined || Number.isNaN(Number(whPerKm))) return '--';
  const val = unit === 'wh' ? Number(whPerKm) : Number(whPerKm) / 10.0;
  return `${val.toFixed(decimals)} ${energyUnitLabel(unit)}`;
}

async function refreshSocComparisonChart(days) {
  STATE.socComparisonDays = days === 30 ? 30 : 7;
  const el = document.getElementById('soc-comparison-chart');
  if (!el) return;
  try {
    const data = await apiFetch(`/api/battery/soc-comparison?days=${STATE.socComparisonDays}`);
    STATE.lastSocComp = data;
    if (data && (data.points || []).length) {
      renderSocComparisonChart(el, data, STATE.theme);
    } else {
      el.innerHTML = '<div class="empty-state">当前时间窗口内暂无电量采样点</div>';
    }
  } catch (err) {
    if (err.status !== 401) {
      el.innerHTML = `<div class="empty-state">加载电量对比失败：${escapeHtml(err.message)}</div>`;
    }
  }
}

function renderBatteryViewContent() {
  const container = document.getElementById('battery-content');
  const health = STATE.lastBatteryHealth;
  const tempEff = STATE.lastTempEff;
  const monthlyEff = STATE.lastMonthlyEff;
  const speedEff = STATE.lastSpeedEff;
  const socComp = STATE.lastSocComp;
  if (!container || !health || !tempEff) return;

  const maWin = STATE.batteryMaWindow === 10 ? 10 : 5;
  const includeCold = Boolean(STATE.batteryIncludeCold);
  const unit = STATE.energyUnit === 'wh' ? 'wh' : 'kwh100';
  const unitName = energyUnitLabel(unit);

  const isCalibrated = health.calibration_mode === 'usable_kwh';
  const calibBadge = isCalibrated
    ? '<span class="badge badge-green">已校准基准</span>'
    : '<span class="badge badge-neutral">估算基准</span>';
  const effectiveMa = health.ma_window || maWin;
  const isIncludeCold = Boolean(health.include_cold ?? includeCold);
  const effectiveSamplesCount = health.effective_samples_count ?? (isIncludeCold ? health.total_samples : health.valid_samples_count) ?? 0;

  const buckets = tempEff.buckets || [];
  const bucketRows = buckets
    .map((b) => {
      const dotColor = getTempBucketColor(b.bucket, STATE.theme);
      return `
      <tr>
        <td><span class="temp-bucket-cell"><span class="temp-bucket-dot" style="background:${dotColor};"></span><strong>${escapeHtml(b.bucket)}</strong></span></td>
        <td>${b.drive_count || 0} 次</td>
        <td>${fmtNum(b.total_distance_km, 1)} km</td>
        <td><strong>${b.avg_wh_per_km != null ? escapeHtml(fmtEnergyConsumption(b.avg_wh_per_km, unit, 1)) : '--'}</strong></td>
        <td>${b.range_achievement_pct != null ? `${fmtNum(b.range_achievement_pct, 1)}%` : '--'}</td>
        <td>${b.avg_temp_diff_c != null ? `${fmtNum(b.avg_temp_diff_c, 1)} °C` : '--'}</td>
      </tr>`;
    })
    .join('');

  const effCoef = health.efficiency_kwh_per_km != null ? Number(health.efficiency_kwh_per_km) : 0.13825;
  const effCoefStr = effCoef.toFixed(5).replace(/0+$/, '');
  const example435Kwh = (435 * effCoef).toFixed(1);
  const tempSum = tempEff.summary || {};
  const totalTempDrives = tempSum.total_drives ?? tempEff.total_drives_analyzed ?? buckets.reduce((a, b) => a + Number(b.drive_count || 0), 0);
  const totalTempDist = tempSum.total_distance_km ?? buckets.reduce((a, b) => a + Number(b.total_distance_km || 0), 0);
  const fallbackWeighted = (field) => {
    let num = 0;
    let den = 0;
    buckets.forEach((b) => {
      const d = Number(b.total_distance_km || 0);
      if (b[field] != null && d > 0) {
        num += Number(b[field]) * d;
        den += d;
      }
    });
    return den > 0 ? num / den : null;
  };
  const wAvgWh = tempSum.weighted_avg_wh_per_km ?? fallbackWeighted('avg_wh_per_km');
  const wAvgAch = tempSum.weighted_range_achievement_pct ?? fallbackWeighted('range_achievement_pct');
  const wAvgDiff = tempSum.weighted_avg_temp_diff_c ?? fallbackWeighted('avg_temp_diff_c');
  const hasLowSampleSpeed = (speedEff?.buckets || []).some((b) => b.low_sample && (b.sample_count || 0) > 0);
  const speedUniqDrives = speedEff?.unique_drive_count ?? speedEff?.total_drives_analyzed ?? 0;
  const speedStep = Number(speedEff?.sampling_step || 1);
  const speedSubText = speedEff?.total_samples
    ? `读图：柱顶为 ${unitName}；低中速抽样（1/${speedStep}）、≥100 km/h 全量扫描${hasLowSampleSpeed ? '，带 * 为样本偏少仅供参考' : ''}（共 ${Number(speedEff.total_samples).toLocaleString()} 点 / 覆盖 ${speedUniqDrives} 次去重行程）`
    : `读图：柱顶为 ${unitName}，展示各速度区间平均电耗（共分析 ${speedUniqDrives} 次行程）`;

  const tipRegenEnergy = '回收节能率（电量口径）= 负功率回收电量 ÷ 正功率驱动输出电量 × 100%，即每耗 100 度驱动电收回多少度（平路物理上限约 40–45%）。';
  const tipRegenTime = '回收时长占比（驾驶状态口径）= 负功率采样帧数 ÷ 总采样帧数 × 100%，反映松电门滑行减速与单踏板节奏。';
  const tipSampleMode = `抽样 1/${speedStep}：低中速（20–100 km/h）样本数百万条，等距抽样兼顾极速响应与零统计偏差；全量扫描：≥100 km/h 高速样本稀疏，1 条不漏全扫防止单点减速拉偏均值。`;
  const speedBuckets = Array.isArray(speedEff?.buckets) ? speedEff.buckets : [];
  const validSpeedWhs = speedBuckets.filter((b) => Number(b.sample_count || 0) > 0 && b.avg_wh_per_km != null).map((b) => Number(b.avg_wh_per_km));
  const minSpeedWh = validSpeedWhs.length ? Math.min(...validSpeedWhs) : null;
  const maxSpeedWh = validSpeedWhs.length ? Math.max(...validSpeedWhs) : null;
  const speedRowsHtml = speedBuckets
    .map((b, idx) => {
      const dotColor = getSpeedBucketColor(idx, STATE.theme);
      const isLow = Boolean(b.low_sample && b.sample_count > 0);
      const sampleModeText = b.sampled ? `抽样 1/${speedStep}` : '全量扫描';
      const star = isLow ? ' <span title="样本偏少，仅供参考">*</span>' : '';
      const regenEnergyPct = b.regen_energy_ratio_pct != null && b.sample_count > 0 ? `${fmtNum(b.regen_energy_ratio_pct, 1)}%` : '--';
      const regenTimePct = (b.regen_time_ratio_pct ?? b.regen_ratio_pct) != null && b.sample_count > 0 ? `${fmtNum(b.regen_time_ratio_pct ?? b.regen_ratio_pct, 1)}%` : '--';
      return `
      <tr class="${isLow ? 'battery-low-sample-row' : ''}">
        <td><span class="temp-bucket-cell"><span class="temp-bucket-dot" style="background:${dotColor};"></span><strong>${escapeHtml(b.bucket)} km/h${star}</strong></span></td>
        <td><span class="badge ${b.sampled ? 'badge-neutral' : 'badge-blue'}">${escapeHtml(sampleModeText)}</span></td>
        <td style="font-family:var(--font-mono);">${Number(b.sample_count || 0).toLocaleString()}</td>
        <td>${b.drive_count || 0} 次</td>
        <td style="font-family:var(--font-mono);">${b.avg_speed_kmh != null ? `${fmtNum(b.avg_speed_kmh, 1)} km/h` : '--'}</td>
        <td><strong>${b.avg_wh_per_km != null ? escapeHtml(fmtEnergyConsumption(b.avg_wh_per_km, unit, 1)) : '--'}</strong></td>
        <td style="font-family:var(--font-mono);"><strong>${regenEnergyPct}</strong></td>
        <td style="font-family:var(--font-mono);color:var(--text-secondary);">${regenTimePct}</td>
      </tr>`;
    })
    .join('');
  const speedSpanStr = (minSpeedWh != null && maxSpeedWh != null)
    ? (unit === 'wh'
        ? `${minSpeedWh.toFixed(1)} ~ ${maxSpeedWh.toFixed(1)} Wh/km`
        : `${(minSpeedWh / 10).toFixed(1)} ~ ${(maxSpeedWh / 10).toFixed(1)} 度/百公里`)
    : '--';
  const speedTableHtml = speedBuckets.some((b) => (b.sample_count || 0) > 0)
    ? `
      <div class="table-wrap" style="margin-top:14px;">
        <table class="data-table battery-speed-table">
          <thead>
            <tr>
              <th>速度区间</th>
              <th><span class="battery-inline-label">采样方式${tipIcon(tipSampleMode)}</span></th>
              <th>采样点数</th>
              <th>覆盖行程</th>
              <th>平均车速</th>
              <th>平均电耗</th>
              <th><span class="battery-inline-label">回收节能率${tipIcon(tipRegenEnergy)}</span></th>
              <th><span class="battery-inline-label">回收时长占比${tipIcon(tipRegenTime)}</span></th>
            </tr>
          </thead>
          <tbody>${speedRowsHtml}</tbody>
          <tfoot>
            <tr class="battery-tfoot-row">
              <td><strong>合计 / 跨度</strong></td>
              <td><span style="font-size:11.5px;color:var(--text-secondary);">混合口径</span></td>
              <td style="font-family:var(--font-mono);"><strong>${Number(speedEff?.total_samples || 0).toLocaleString()}</strong></td>
              <td><strong>${speedUniqDrives} 次（去重）</strong></td>
              <td style="color:var(--text-secondary);">--</td>
              <td><strong>${escapeHtml(speedSpanStr)}</strong></td>
              <td style="color:var(--text-secondary);">--</td>
              <td style="color:var(--text-secondary);">--</td>
            </tr>
          </tfoot>
        </table>
      </div>
    `
    : '';

  const mRows = Array.isArray(monthlyEff?.months) ? monthlyEff.months : [];
  const mSum = monthlyEff?.summary || {};
  const mOpen = Boolean(STATE.monthlyEffTableOpen);
  const monthlyDetailsHtml = mRows.length
    ? `
      <div class="audit-tl-details-wrap" style="margin-top:12px;">
        <button type="button" class="audit-tl-toggle-btn${mOpen ? ' open' : ''}" id="monthly-eff-toggle" aria-expanded="${mOpen ? 'true' : 'false'}" aria-controls="monthly-eff-panel">
          <span class="audit-tl-toggle-left">
            <span class="audit-tl-chevron" aria-hidden="true">▸</span>
            <span class="audit-tl-toggle-text" id="monthly-eff-toggle-text">${mOpen ? '收起' : '展开'}近 ${mRows.length} 个月电耗明细</span>
          </span>
          <span class="audit-tl-toggle-hint">共 ${mSum.total_drives || 0} 次行程 · ${fmtNum(mSum.total_distance_km, 0)} km</span>
        </button>
        <div class="audit-tl-panel${mOpen ? ' open' : ''}" id="monthly-eff-panel">
          <div class="audit-tl-panel-inner">
            <div class="table-wrap" id="monthly-eff-table-wrap" style="margin-top:10px;">
              ${buildMonthlyTableInnerHtml(mRows, mSum, unit, STATE.lastRegenBreakdowns, STATE.regenBreakdownsLoading)}
            </div>
          </div>
        </div>
      </div>
    `
    : '';

  const tipMa = '移动平均（MA）将最近 5 次或 10 次满充数据取均值，平滑单次气温或 BMS 估算抖动，更清晰地观察电池长期衰减趋势。';
  const tipColdToggle = '默认「过滤 <0°C」会剔除零下低温样本以减少冬季波动；切至「全温区」可将 <0°C 样本一并纳入移动平均线、可用容量与健康度统计（仍保留浅蓝菱形标记），避免冬季 12–1 月蓝线断档。';
  const tipEnergyUnit = '1 度 = 1 kWh = 1000 Wh，Wh/km ÷ 10 = 度/百公里，可直接类比油车百公里油耗（如 153.3 Wh/km = 15.3 度/百公里）。';
  const tipCalib = `换算方法：提车 100% 满充表显 km × 车辆额定能耗系数 ${effCoefStr}。例如国产 60 度 LFP 新车 435 km 对应约 ${example435Kwh} kWh（未校准时暂以建库早期满充作估算基准）。`;
  const tipHealth = '按「当前可用容量 ÷ 新车基准容量」计算电池健康度（SOH）。未设置校准基准时，暂以建库早期前 5 次有效满充最大值作为参考。';
  const tipCap = isIncludeCold
    ? '当前处于「全温区」模式：取最近 3 次满充（≥95%，含 <0°C）推算续航均值 × 额定能耗系数得出。'
    : '当前处于「过滤 <0°C」模式：取最近 3 次常温（≥0°C）满充（≥95%）推算续航均值 × 额定能耗系数得出，已与「休眠与掉电」页容量口径完全统一。';
  const tipValid = isIncludeCold
    ? '当前处于「全温区」模式：所有终止 SOC ≥95% 的充电记录（含 <0°C 低温样本）均参与趋势与移动平均计算。'
    : '仅筛选终止 SOC ≥95% 且车外气温 ≥0°C 的充电记录参与长期趋势与移动平均计算，避免低电量外推与极寒波动误差。';
  const tipCold = isIncludeCold
    ? '车外平均气温 <0°C 的样本数；当前「全温区」模式下已将其纳入趋势线统计，图上仍以浅蓝菱形区分。'
    : '车外平均气温 <0°C 时 LFP 电池电压与可用电量受低温影响波动较大，已自动标为浅蓝菱形并从均值曲线中排除。';
  const tipCycles = '按「历史累计充入总电量 ÷ 当前实车可用容量」折算等效完整充放电次数，非实际插枪次数（例如两次 30%→80% 约等于 1 次等效循环）。新车基准容量仅用于计算电池健康度。';
  const tipUnrec = '车辆总表显里程增量减去数据库已记录行程里程之和，通常来自采集启用前的行驶、离线/地库短挪车或服务站移动。';
  const tipTempDiff = '车内平均温度减去车外平均温度：正值表示冬季制热升温（如 +25°C），负值表示夏季空调制冷降温（如 -8°C）。';

  const tempTfootHtml = buckets.some((b) => b.drive_count > 0)
    ? `
      <tfoot>
        <tr class="battery-tfoot-row">
          <td><strong>合计 / 里程加权</strong></td>
          <td><strong>${totalTempDrives} 次</strong></td>
          <td><strong>${fmtNum(totalTempDist, 1)} km</strong></td>
          <td><strong>${wAvgWh != null ? escapeHtml(fmtEnergyConsumption(wAvgWh, unit, 1)) : '--'}</strong></td>
          <td><strong>${wAvgAch != null ? `${fmtNum(wAvgAch, 1)}%` : '--'}</strong></td>
          <td><strong>${wAvgDiff != null ? `${fmtNum(wAvgDiff, 1)} °C` : '--'}</strong></td>
        </tr>
      </tfoot>
    `
    : '';

  container.innerHTML = `
    <div class="card" style="padding:14px 18px;">
      <div class="battery-toolbar">
        <div class="battery-toolbar-controls">
          <div class="battery-ctrl-item">
            <span class="battery-inline-label">MA 窗口${tipIcon(tipMa)}</span>
            <div class="segmented" id="battery-ma-toggle">
              <button type="button" data-ma="5" class="${effectiveMa === 5 ? 'active' : ''}">5 次平滑</button>
              <button type="button" data-ma="10" class="${effectiveMa === 10 ? 'active' : ''}">10 次平滑</button>
            </div>
          </div>
          <div class="battery-ctrl-item">
            <span class="battery-inline-label">低温样本${tipIcon(tipColdToggle)}</span>
            <div class="segmented" id="battery-cold-toggle">
              <button type="button" data-include-cold="true" class="${isIncludeCold ? 'active' : ''}">全温区</button>
              <button type="button" data-include-cold="false" class="${!isIncludeCold ? 'active' : ''}">过滤 &lt;0°C</button>
            </div>
          </div>
          <div class="battery-ctrl-item">
            <span class="battery-inline-label">电耗单位${tipIcon(tipEnergyUnit)}</span>
            <div class="segmented" id="battery-unit-toggle">
              <button type="button" data-unit="kwh100" class="${unit === 'kwh100' ? 'active' : ''}">度/百公里</button>
              <button type="button" data-unit="wh" class="${unit === 'wh' ? 'active' : ''}">Wh/km</button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div class="battery-kpi-grid" style="margin-bottom:18px;">
      <div class="kpi-card">
        <div class="kpi-label battery-kpi-label"><span>电池健康度 (${escapeHtml(health.battery_type || 'LFP')})${tipIcon(tipHealth)}</span> ${calibBadge}</div>
        <div class="kpi-value" style="color:var(--accent-green);">${health.health_pct != null ? `${fmtNum(health.health_pct, 2)}%` : '--'}</div>
        <div class="kpi-sub">估算衰减率 ${health.degradation_pct != null ? `${fmtNum(health.degradation_pct, 2)}%` : '--'}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label battery-kpi-label"><span>当前可用容量 / 新车基准${tipIcon(tipCap)}</span></div>
        <div class="kpi-value">${health.current_usable_kwh != null ? `${fmtNum(health.current_usable_kwh, 2)} <small style="font-size:14px;">kWh</small>` : '--'}</div>
        <div class="kpi-sub">新车基准 ${health.new_car_usable_kwh != null ? `${fmtNum(health.new_car_usable_kwh, 2)} kWh` : '未校准'}<button type="button" class="charge-link-btn" id="jump-to-battery-calib-btn">去设置校准 ↗</button> · 满充表显 ${health.current_estimated_range_km != null ? `${fmtNum(health.current_estimated_range_km, 1)} km` : '--'}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label battery-kpi-label"><span>${isIncludeCold ? '有效满充样本（全温区）' : `有效满充样本 (≥${health.soc_threshold_used || 95}%)`}${tipIcon(tipValid)}</span></div>
        <div class="kpi-value">${effectiveSamplesCount} <small style="font-size:14px;">次</small></div>
        <div class="kpi-sub">总计 ${health.total_samples || 0} 次高电量样本 · 早期基准 ${health.reference_new_range_km != null ? `${fmtNum(health.reference_new_range_km, 1)} km` : '--'}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label battery-kpi-label"><span>${isIncludeCold ? '含低温样本（已纳入）' : '自动过滤低温噪点'}${tipIcon(tipCold)}</span></div>
        <div class="kpi-value" style="color:var(--accent-cyan);">${health.cold_outliers_count || 0} <small style="font-size:14px;">次</small></div>
        <div class="kpi-sub">${isIncludeCold ? `已将 <${health.cold_filter_threshold_c ?? 0}°C 样本纳入 MA 趋势` : `过滤 <${health.cold_filter_threshold_c ?? 0}°C 极寒偏差`}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label battery-kpi-label"><span>等效满充满放循环${tipIcon(tipCycles)}</span></div>
        <div class="kpi-value">${health.equivalent_cycles != null ? `${fmtNum(health.equivalent_cycles, 1)} <small style="font-size:14px;">次</small>` : '--'}</div>
        <div class="kpi-sub">按累计充入电量 ÷ 可用容量折算（非插枪次数）</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label battery-kpi-label"><span>未记录里程${tipIcon(tipUnrec)}</span></div>
        <div class="kpi-value">${health.unrecorded_distance_km != null ? `${fmtNum(health.unrecorded_distance_km, 1)} <small style="font-size:14px;">km</small>` : '--'}</div>
        <div class="kpi-sub">总表显里程与已记录行程里程差值 <button type="button" class="drive-audit-link" id="jump-to-drive-audit-btn">查看审计明细 ↗</button></div>
      </div>
    </div>

    <!-- 1. Battery Health Trend -->
    <div class="card">
      <div class="card-header">
        <div>
          <h3 class="card-title">LFP 满充表显续航长期健康趋势</h3>
          <span class="card-subtitle">${isIncludeCold ? `读图：当前为全温区模式，浅蓝菱形（<0°C 低温样本）已纳入蓝线（${effectiveMa} 次移动平均）避免冬季断档；虚线竖线为关键 OTA 节点` : `读图：重点看绿点与蓝线（${effectiveMa} 次移动平均），浅蓝菱形为零下噪点已自动过滤；虚线竖线为关键 OTA 版本节点`}</span>
        </div>
      </div>
      <div id="battery-health-chart" class="chart-box lg"></div>
    </div>

    <!-- 2. All-Season Temperature Efficiency -->
    <div class="card">
      <div class="card-header">
        <div>
          <h3 class="card-title">全温区能耗与续航达成率（实测）</h3>
          <span class="card-subtitle">读图：柱状越高电耗越费电，折线越高续航越扎实 · 共分析 ${tempEff.total_drives_analyzed || 0} 次有效行程（&gt;0.5 km）</span>
        </div>
      </div>
      <div id="temp-efficiency-chart" class="chart-box"></div>
      <div class="table-wrap" id="temp-eff-table-wrap" style="margin-top:16px;">
        ${buildTempTableInnerHtml(buckets, tempSum, tempEff, unit, STATE.lastRegenBreakdowns, STATE.regenBreakdownsLoading)}
      </div>
    </div>

    <!-- 3. Rolling 12-Month Efficiency Trend -->
    <div class="card">
      <div class="card-header">
        <div>
          <h3 class="card-title">近 12 个月平均电耗趋势</h3>
          <span class="card-subtitle">读图：柱体按月均气温呈四季冷暖渐变（高柱费电），绿线为月均气温，直观对比寒暑电耗周期</span>
        </div>
      </div>
      <div id="monthly-efficiency-chart" class="chart-box"></div>
      ${monthlyDetailsHtml}
    </div>

    <!-- 4. Speed vs Efficiency -->
    <div class="card">
      <div class="card-header">
        <div>
          <h3 class="card-title">速度区间与电耗关系</h3>
          <span class="card-subtitle">${escapeHtml(speedSubText)}</span>
        </div>
      </div>
      <div id="speed-efficiency-chart" class="chart-box"></div>
      ${speedTableHtml}
    </div>

    <!-- 4b. Regenerative Braking Savings -->
    <div class="card" id="regen-savings-card">
      <div class="card-header">
        <div>
          <h3 class="card-title">动能回收节能统计</h3>
          <span class="card-subtitle">按单踏板实时负功率逐帧积分，量化能量回收为你省下的电量、里程与电费</span>
        </div>
        <div class="segmented" id="regen-days-toggle">
          <button type="button" data-days="30" class="${STATE.regenSavingsDays === 30 ? 'active' : ''}">近 30 天</button>
          <button type="button" data-days="90" class="${STATE.regenSavingsDays === 90 ? 'active' : ''}">近 90 天</button>
          <button type="button" data-days="365" class="${STATE.regenSavingsDays === 365 ? 'active' : ''}">近 1 年</button>
          <button type="button" data-days="0" class="${STATE.regenSavingsDays === 0 ? 'active' : ''}">全部</button>
        </div>
      </div>
      <div id="regen-savings-body">${buildRegenSavingsBodyHtml(STATE.lastRegenSavings, unit, STATE.regenSavingsLoading, STATE.regenSavingsError)}</div>
    </div>

    <!-- 5. Cold Lock SOC Comparison -->
    <div class="card">
      <div class="card-header">
        <div>
          <h3 class="card-title">表显电量 vs 实际可用电量（低温锁电观察）</h3>
          <span class="card-subtitle">读图：横轴为真实时间（休眠段按实际时长拉开），蓝绿线缝隙与底部青柱高度即为低温锁电暂扣比例</span>
        </div>
        <div class="segmented" id="soc-comp-days-toggle">
          <button type="button" data-days="7" class="${STATE.socComparisonDays === 7 ? 'active' : ''}">近 7 天</button>
          <button type="button" data-days="30" class="${STATE.socComparisonDays === 30 ? 'active' : ''}">近 30 天</button>
        </div>
      </div>
      <div id="soc-comparison-chart" class="chart-box"></div>
    </div>
  `;

  document.getElementById('battery-ma-toggle')?.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-ma]');
    if (!btn) return;
    const nextWin = Number(btn.dataset.ma) === 10 ? 10 : 5;
    if (nextWin === STATE.batteryMaWindow) return;
    STATE.batteryMaWindow = nextWin;
    loadBatteryView();
  });

  document.getElementById('battery-cold-toggle')?.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-include-cold]');
    if (!btn) return;
    const nextInclude = btn.dataset.includeCold === 'true';
    if (nextInclude === Boolean(STATE.batteryIncludeCold)) return;
    STATE.batteryIncludeCold = nextInclude;
    loadBatteryView();
  });

  document.getElementById('battery-unit-toggle')?.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-unit]');
    if (!btn) return;
    const nextUnit = btn.dataset.unit === 'wh' ? 'wh' : 'kwh100';
    if (nextUnit === STATE.energyUnit) return;
    STATE.energyUnit = nextUnit;
    localStorage.setItem('tp_energy_unit', nextUnit);
    renderBatteryViewContent();
  });

  document.getElementById('monthly-eff-toggle')?.addEventListener('click', () => {
    const btn = document.getElementById('monthly-eff-toggle');
    const panel = document.getElementById('monthly-eff-panel');
    const txt = document.getElementById('monthly-eff-toggle-text');
    if (!btn || !panel) return;
    const nextOpen = !btn.classList.contains('open');
    STATE.monthlyEffTableOpen = nextOpen;
    btn.classList.toggle('open', nextOpen);
    btn.setAttribute('aria-expanded', nextOpen ? 'true' : 'false');
    panel.classList.toggle('open', nextOpen);
    if (txt) {
      txt.textContent = `${nextOpen ? '收起' : '展开'}近 ${mRows.length || 12} 个月电耗明细`;
    }
  });

  document.getElementById('regen-days-toggle')?.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-days]');
    if (!btn) return;
    const d = Number(btn.dataset.days);
    if (![0, 30, 90, 365].includes(d)) return;
    if (d === STATE.regenSavingsDays && STATE.lastRegenSavings && !STATE.regenSavingsError) return;
    document.querySelectorAll('#regen-days-toggle button').forEach((b) => b.classList.toggle('active', b === btn));
    refreshRegenSavingsCard(d);
  });

  document.getElementById('soc-comp-days-toggle')?.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-days]');
    if (!btn) return;
    const d = Number(btn.dataset.days) === 30 ? 30 : 7;
    document.querySelectorAll('#soc-comp-days-toggle button').forEach((b) => b.classList.toggle('active', b === btn));
    refreshSocComparisonChart(d);
  });

  document.getElementById('jump-to-battery-calib-btn')?.addEventListener('click', navigateToBatteryCalibration);
  document.getElementById('jump-to-drive-audit-btn')?.addEventListener('click', navigateToDriveAudit);

  if (health.samples && health.samples.length) {
    renderBatteryHealthChart(document.getElementById('battery-health-chart'), health, STATE.theme);
  } else {
    document.getElementById('battery-health-chart').innerHTML = '<div class="empty-state">暂无满充样本数据</div>';
  }
  if (buckets.some((b) => b.drive_count > 0)) {
    renderTempEfficiencyChart(document.getElementById('temp-efficiency-chart'), buckets, STATE.theme, unit);
  } else {
    document.getElementById('temp-efficiency-chart').innerHTML = '<div class="empty-state">暂无分温区能耗数据</div>';
  }
  if (mRows.some((m) => m.drive_count > 0)) {
    renderMonthlyEfficiencyChart(document.getElementById('monthly-efficiency-chart'), monthlyEff, STATE.theme, unit);
  } else {
    document.getElementById('monthly-efficiency-chart').innerHTML = '<div class="empty-state">暂无近 12 个月电耗数据</div>';
  }
  if (speedEff && (speedEff.buckets || []).some((b) => (b.sample_count || b.drive_count || 0) > 0)) {
    renderSpeedEfficiencyChart(document.getElementById('speed-efficiency-chart'), speedEff, STATE.theme, unit);
  } else {
    document.getElementById('speed-efficiency-chart').innerHTML = '<div class="empty-state">暂无速度区间电耗数据</div>';
  }
  if (socComp && (socComp.points || []).length) {
    renderSocComparisonChart(document.getElementById('soc-comparison-chart'), socComp, STATE.theme);
  } else {
    document.getElementById('soc-comparison-chart').innerHTML = '<div class="empty-state">暂无表显与可用电量对比数据</div>';
  }
}

function regenDaysLabel(days) {
  if (days === 30) return '近 30 天';
  if (days === 90) return '近 90 天';
  if (days === 0) return '全部';
  return '近 1 年';
}

function fmtRegenPer100(data, unit) {
  if (!data || data.regen_kwh_per_100km == null) return '--';
  const kwh100 = Number(data.regen_kwh_per_100km);
  if (unit === 'wh') {
    return `${Math.round(kwh100 * 10)} Wh/km`;
  }
  return `${fmtNum(kwh100, 1)} 度/百公里`;
}

function renderAvgRegenCell(rec, distanceKm, unit, isLoading) {
  if (!rec && isLoading) return '<span class="regen-tbl-loading">计算中…</span>';
  if (!rec || !rec.drive_count) return '--';
  const totalKwh = Number(rec.regen_kwh || 0);
  const dist = Number(distanceKm || 0);
  const mainStr = dist > 0.1
    ? (unit === 'wh'
        ? `${fmtNum((totalKwh * 1000) / dist, 1)} Wh/km`
        : `${fmtNum((totalKwh * 100) / dist, 1)} 度/百公里`)
    : '--';
  return `<span class="regen-tbl-cell"><strong style="font-family:var(--font-mono);color:var(--accent-green);">${mainStr}</strong><span class="regen-tbl-sub">累计 ${fmtNum(totalKwh, 1)} 度</span></span>`;
}

function renderRegenRatioDualCell(rec, isLoading) {
  if (!rec && isLoading) return '<span class="regen-tbl-loading">计算中…</span>';
  if (!rec || (rec.regen_ratio_pct == null && rec.regen_time_ratio_pct == null)) return '--';
  const eStr = rec.regen_ratio_pct != null ? `${fmtNum(rec.regen_ratio_pct, 1)}%` : '--';
  const tStr = rec.regen_time_ratio_pct != null ? `回收时长 ${fmtNum(rec.regen_time_ratio_pct, 1)}%` : '';
  return `<span class="regen-tbl-cell"><strong style="font-family:var(--font-mono);">${eStr}</strong>${tStr ? `<span class="regen-tbl-sub">${tStr}</span>` : ''}</span>`;
}

function buildTempTableInnerHtml(buckets, tempSum, tempEff, unit, breakdowns, isLoading) {
  const tipAch = '大白话：表显掉 100 公里续航，实际能跑出多少公里（实际里程 ÷ 表显消耗续航）。100% 为 1:1 跑满；>100% 代表反向虚标更省电（如春秋 109%）；<100% 代表续航打折（如极寒 45% 约打 4.5 折）。';
  const tipTempDiff = '车内平均温度减去车外平均温度：正值表示冬季制热升温（如 +25°C），负值表示夏季空调制冷降温（如 -8°C）。';
  const tipAvgRegen = '平均每百公里通过单踏板回收的电量（累计回收电量 ÷ 累计里程 × 100），可直接与左侧「平均电耗」横向对比；下方浅灰字为该区间累计回收总度数。';
  const tipRegenCol = '主行：回收节能率（每耗 100 度驱动电收回多少度，电量口径）；副行：回收时长占比（总行驶时间中处于松电门反向充电的时间比例，驾驶状态口径）。';
  const byBucket = {};
  (breakdowns?.by_temp_bucket || []).forEach((r) => { byBucket[r.bucket] = r; });

  const totalTempDrives = tempSum?.total_drives ?? tempEff?.total_drives_analyzed ?? buckets.reduce((a, b) => a + Number(b.drive_count || 0), 0);
  const totalTempDist = tempSum?.total_distance_km ?? buckets.reduce((a, b) => a + Number(b.total_distance_km || 0), 0);
  const fallbackWeighted = (field) => {
    let num = 0; let den = 0;
    buckets.forEach((b) => {
      const d = Number(b.total_distance_km || 0);
      if (b[field] != null && d > 0) { num += Number(b[field]) * d; den += d; }
    });
    return den > 0 ? num / den : null;
  };
  const wAvgWh = tempSum?.weighted_avg_wh_per_km ?? fallbackWeighted('avg_wh_per_km');
  const wAvgAch = tempSum?.weighted_range_achievement_pct ?? fallbackWeighted('range_achievement_pct');
  const wAvgDiff = tempSum?.weighted_avg_temp_diff_c ?? fallbackWeighted('avg_temp_diff_c');
  const tRegenSum = breakdowns?.temp_summary || null;

  const rowsHtml = buckets
    .map((b) => {
      const dotColor = getTempBucketColor(b.bucket, STATE.theme);
      const rRec = byBucket[b.bucket] || null;
      return `
      <tr>
        <td><span class="temp-bucket-cell"><span class="temp-bucket-dot" style="background:${dotColor};"></span><strong>${escapeHtml(b.bucket)}</strong></span></td>
        <td>${b.drive_count || 0} 次</td>
        <td>${fmtNum(b.total_distance_km, 1)} km</td>
        <td><strong>${b.avg_wh_per_km != null ? escapeHtml(fmtEnergyConsumption(b.avg_wh_per_km, unit, 1)) : '--'}</strong></td>
        <td>${b.range_achievement_pct != null ? `${fmtNum(b.range_achievement_pct, 1)}%` : '--'}</td>
        <td>${b.avg_temp_diff_c != null ? `${fmtNum(b.avg_temp_diff_c, 1)} °C` : '--'}</td>
        <td>${renderAvgRegenCell(rRec, b.total_distance_km, unit, isLoading)}</td>
        <td>${renderRegenRatioDualCell(rRec, isLoading)}</td>
      </tr>`;
    })
    .join('');

  const tfootHtml = buckets.some((b) => b.drive_count > 0)
    ? `
      <tfoot>
        <tr class="battery-tfoot-row">
          <td><strong>合计 / 里程加权</strong></td>
          <td><strong>${totalTempDrives} 次</strong></td>
          <td><strong>${fmtNum(totalTempDist, 1)} km</strong></td>
          <td><strong>${wAvgWh != null ? escapeHtml(fmtEnergyConsumption(wAvgWh, unit, 1)) : '--'}</strong></td>
          <td><strong>${wAvgAch != null ? `${fmtNum(wAvgAch, 1)}%` : '--'}</strong></td>
          <td><strong>${wAvgDiff != null ? `${fmtNum(wAvgDiff, 1)} °C` : '--'}</strong></td>
          <td>${renderAvgRegenCell(tRegenSum, totalTempDist, unit, isLoading)}</td>
          <td>${renderRegenRatioDualCell(tRegenSum, isLoading)}</td>
        </tr>
      </tfoot>
    `
    : '';

  return `
    <table class="data-table temp-eff-table">
      <thead>
        <tr>
          <th>气温区间</th>
          <th>行程次数</th>
          <th>累计里程</th>
          <th>平均电耗</th>
          <th><span class="battery-inline-label">续航达成率${tipIcon(tipAch)}</span></th>
          <th><span class="battery-inline-label">车内外平均温差${tipIcon(tipTempDiff)}</span></th>
          <th><span class="battery-inline-label">平均回收${tipIcon(tipAvgRegen)}</span></th>
          <th><span class="battery-inline-label">回收节能率${tipIcon(tipRegenCol)}</span></th>
        </tr>
      </thead>
      <tbody>${rowsHtml}</tbody>
      ${tfootHtml}
    </table>
  `;
}

function buildMonthlyTableInnerHtml(mRows, mSum, unit, breakdowns, isLoading) {
  const tipAch = '大白话：表显掉 100 公里续航，实际能跑出多少公里（实际里程 ÷ 表显消耗续航）。100% 为 1:1 跑满；>100% 代表反向虚标更省电（如春秋 109%）；<100% 代表续航打折（如极寒 45% 约打 4.5 折）。';
  const tipAvgRegen = '平均每百公里通过单踏板回收的电量（累计回收电量 ÷ 累计里程 × 100），可直接与左侧「平均电耗」横向对比；下方浅灰字为该月累计回收总度数。';
  const tipRegenCol = '主行：回收节能率（每耗 100 度驱动电收回多少度，电量口径）；副行：回收时长占比（总行驶时间中处于松电门反向充电的时间比例，驾驶状态口径）。';
  const byMonth = {};
  (breakdowns?.by_month || []).forEach((r) => { byMonth[r.month] = r; });
  const mRegenSum = breakdowns?.monthly_summary || null;

  const rowsHtml = mRows
    .map((m) => {
      const mColor = m.avg_outside_temp != null
        ? getTempBucketColor(getTempBucketLabelForTemp(m.avg_outside_temp), STATE.theme)
        : (STATE.theme === 'dark' ? '#475569' : '#CBD5E1');
      const rRec = m.drive_count > 0 ? (byMonth[m.month] || null) : { drive_count: 0, regen_ratio_pct: null, regen_time_ratio_pct: null };
      return `
      <tr>
        <td><span class="temp-bucket-cell"><span class="temp-bucket-dot" style="background:${mColor};"></span><strong>${escapeHtml(m.month)}</strong></span></td>
        <td>${m.drive_count || 0} 次</td>
        <td style="font-family:var(--font-mono);">${fmtNum(m.total_distance_km, 1)} km</td>
        <td style="font-family:var(--font-mono);">${m.avg_outside_temp != null ? `${fmtNum(m.avg_outside_temp, 1)} °C` : '--'}</td>
        <td><strong>${m.avg_wh_per_km != null ? escapeHtml(fmtEnergyConsumption(m.avg_wh_per_km, unit, 1)) : '--'}</strong></td>
        <td>${m.range_achievement_pct != null ? `${fmtNum(m.range_achievement_pct, 1)}%` : '--'}</td>
        <td>${m.drive_count > 0 ? renderAvgRegenCell(rRec, m.total_distance_km, unit, isLoading) : '--'}</td>
        <td>${m.drive_count > 0 ? renderRegenRatioDualCell(rRec, isLoading) : '--'}</td>
      </tr>`;
    })
    .join('');

  return `
    <table class="data-table battery-monthly-table">
      <thead>
        <tr>
          <th>月份</th>
          <th>行程次数</th>
          <th>累计里程</th>
          <th>月均气温</th>
          <th>平均电耗</th>
          <th><span class="battery-inline-label">续航达成率${tipIcon(tipAch)}</span></th>
          <th><span class="battery-inline-label">平均回收${tipIcon(tipAvgRegen)}</span></th>
          <th><span class="battery-inline-label">回收节能率${tipIcon(tipRegenCol)}</span></th>
        </tr>
      </thead>
      <tbody>${rowsHtml}</tbody>
      <tfoot>
        <tr class="battery-tfoot-row">
          <td><strong>12 个月合计 / 加权</strong></td>
          <td><strong>${mSum.total_drives || 0} 次</strong></td>
          <td style="font-family:var(--font-mono);"><strong>${fmtNum(mSum.total_distance_km, 1)} km</strong></td>
          <td style="font-family:var(--font-mono);"><strong>${mSum.weighted_avg_outside_temp != null ? `${fmtNum(mSum.weighted_avg_outside_temp, 1)} °C` : '--'}</strong></td>
          <td><strong>${mSum.weighted_avg_wh_per_km != null ? escapeHtml(fmtEnergyConsumption(mSum.weighted_avg_wh_per_km, unit, 1)) : '--'}</strong></td>
          <td><strong>${mSum.weighted_range_achievement_pct != null ? `${fmtNum(mSum.weighted_range_achievement_pct, 1)}%` : '--'}</strong></td>
          <td>${renderAvgRegenCell(mRegenSum, mSum.total_distance_km, unit, isLoading)}</td>
          <td>${renderRegenRatioDualCell(mRegenSum, isLoading)}</td>
        </tr>
      </tfoot>
    </table>
  `;
}

function buildRegenSavingsBodyHtml(data, unit, isLoading, errMsg) {
  if (isLoading && !data) {
    return '<div class="regen-loading-state">正在按逐帧功率积分计算动能回收节能数据，首次冷查询约需 3~6 秒…</div>';
  }
  if (errMsg && !data) {
    return `<div class="regen-loading-state" style="color:var(--accent-red);">加载动能回收统计失败：${escapeHtml(errMsg)}</div>`;
  }
  if (!data || !data.step_count) {
    return '<div class="empty-state">当前时间窗暂无有效功率积分样本</div>';
  }

  const tipRegenKwh = '对有效行程内 power < 0 kW（松电门减速/下坡）采样帧按时间间隔积分（钳制 0 < dt ≤ 15s 防断联放大）得到的累计回充电量；「箱满电」按当前实车可用容量折算（不受新车基准校准覆盖）。';
  const tipRegenRatio = '回收节能率（电量口径）= 累计回收电量 ÷ 累计驱动输出电量 × 100%，即每耗 100 度驱动电收回多少度（非每百公里回收度数；平路物理上限约 40–45%）。';
  const tipRegenTime = '回收时长占比（驾驶状态口径）= 单踏板负功率回收时长 ÷ 总有效行驶时长 × 100%，反映松电门预判滑行与路况特征，区别于电量口径的「回收节能率」。';
  const tipRegenKm = '按同期有效行程的实测综合电耗（里程加权）折算的等效多跑里程；若同期无有效续航差值行程则回退车辆额定能耗系数。';
  const tipRegenCost = '优先采用历史 charging_processes 实测充电均价（总费用 ÷ 总消耗电量，剔除 0 元或空值记录）；若无有效电费单价则回退参考价 ¥0.55/度。';

  const effText = data.avg_wh_per_km != null ? fmtEnergyConsumption(data.avg_wh_per_km, unit, 1) : '--';
  const effSrcLabel = data.efficiency_source === 'rated' ? '额定系数' : '同期实测电耗';
  const priceText = data.price_source === 'actual'
    ? `按实测均价 ¥${fmtNum(data.avg_unit_price, 2)}/度`
    : `按参考价 ¥${fmtNum(data.avg_unit_price, 2)}/度`;
  const per100Text = fmtRegenPer100(data, unit);
  const totalTimePct = data.regen_time_ratio_pct != null ? fmtNum(data.regen_time_ratio_pct, 1) : '--';

  const cc = data.climate_comparison || {};
  const zones = Array.isArray(cc.zones) ? cc.zones : [];
  const baseHasData = Boolean(cc.baseline_has_data);
  const zoneMeta = {
    cold: { dot: '#2563EB', reason: '低温限回收' },
    cool: { dot: '#38BDF8', reason: '轻度受限' },
    comfort: { dot: '#10B981', reason: '理想工作温区' },
    hot: { dot: '#EF4444', reason: '空调制冷抵消' },
  };

  const zonesHtml = zones
    .map((z) => {
      const m = zoneMeta[z.key] || { dot: '#64748B', reason: '' };
      const isBase = Boolean(z.is_baseline);
      const hasData = Boolean(z.has_data && z.regen_ratio_pct != null);
      const topRight = isBase
        ? '<span class="regen-zone-base-badge">基准 100%</span>'
        : `<span class="regen-zone-range">${escapeHtml(z.temp_range)}</span>`;
      const pctStr = hasData ? `${fmtNum(z.regen_ratio_pct, 1)}%` : '--';
      const subStr = hasData
        ? `每耗 100 度收回 <strong>${fmtNum(z.regen_ratio_pct, 1)}</strong> 度${z.regen_time_ratio_pct != null ? ` · 回收时长占比 <strong>${fmtNum(z.regen_time_ratio_pct, 1)}%</strong>` : ''}`
        : '本时间窗无有效样本';

      let footHtml = '';
      if (!hasData) {
        footHtml = '<span class="regen-zone-reason">样本不足（需 ≥5 步且输出 ≥0.5 度）</span>';
      } else if (isBase) {
        footHtml = `<span class="regen-zone-pill is-base">${escapeHtml(z.temp_range)} 对比锚点</span><span class="regen-zone-reason">${escapeHtml(m.reason)}</span>`;
      } else if (!baseHasData) {
        footHtml = `<span class="regen-zone-pill">本窗无常温基准</span><span class="regen-zone-reason">${escapeHtml(m.reason)}</span>`;
      } else if (z.boost_pct != null && Number(z.boost_pct) > 0.05) {
        footHtml = `<span class="regen-zone-pill is-${z.key}">较常温提升 +${Math.round(Number(z.boost_pct))}% · ${z.delta_pp > 0 ? '+' : ''}${fmtNum(z.delta_pp, 1)} pp</span><span class="regen-zone-reason">${escapeHtml(m.reason)}</span>`;
      } else {
        footHtml = `<span class="regen-zone-pill is-${z.key}">较常温打折 ${Math.round(Number(z.discount_pct || 0))}% · 保留 ${Math.round(Number(z.retention_pct || 0))}%</span><span class="regen-zone-reason">${escapeHtml(m.reason)}（${fmtNum(z.delta_pp, 1)} pp）</span>`;
      }

      return `
        <div class="regen-zone-card is-${z.key}${hasData ? '' : ' is-empty'}">
          <div class="regen-zone-top">
            <span class="regen-cmp-label"><span class="regen-climate-dot" style="background:${m.dot};"></span>${escapeHtml(z.label)}</span>
            ${topRight}
          </div>
          <div class="regen-cmp-metric">
            <span class="regen-cmp-pct">${pctStr}</span>
            <span class="regen-cmp-tag">回收节能率</span>
          </div>
          <div class="regen-cmp-sub">${subStr}</div>
          <div class="regen-zone-foot">${footHtml}</div>
        </div>
      `;
    })
    .join('');

  const sampleNote = data.is_sampled
    ? `等距步长 1/${data.sampling_step} 采样（${Number(data.step_count || 0).toLocaleString()} 个有效步长 · ${data.drive_count || 0} 次行程）`
    : `全量逐帧积分（${Number(data.step_count || 0).toLocaleString()} 个有效步长 · ${data.drive_count || 0} 次行程）`;
  const cacheNote = data.cache_hit ? `缓存命中 ${fmtNum(data.query_ms, 1)} ms` : `冷计算 ${fmtNum(data.query_ms, 0)} ms`;
  const loadingOverlay = isLoading ? ' style="opacity:0.55;pointer-events:none;transition:opacity 0.15s;"' : '';

  return `
    <div${loadingOverlay}>
      <div class="regen-kpi-grid">
        <div class="regen-kpi-tile is-primary">
          <div class="kpi-label battery-kpi-label"><span>累计回收电量${tipIcon(tipRegenKwh)}</span></div>
          <div class="regen-kpi-val is-green">${fmtNum(data.regen_kwh, 1)} <small>度</small></div>
          <div class="regen-kpi-sub">相当于充满 <strong>${fmtNum(data.equivalent_full_charges, 1)}</strong> 箱满电 (${fmtNum(data.usable_capacity_kwh, 2)} kWh/箱)${per100Text !== '--' ? ` · 约 ${escapeHtml(per100Text)}` : ''}</div>
        </div>
        <div class="regen-kpi-tile">
          <div class="kpi-label battery-kpi-label"><span>回收节能率${tipIcon(tipRegenRatio)}</span></div>
          <div class="regen-kpi-val">${fmtNum(data.regen_ratio_pct, 1)}<small>%</small></div>
          <div class="regen-kpi-sub">每耗 100 度驱动电收回 <strong>${fmtNum(data.regen_ratio_pct, 1)}</strong> 度</div>
        </div>
        <div class="regen-kpi-tile">
          <div class="kpi-label battery-kpi-label"><span>回收时长占比${tipIcon(tipRegenTime)}</span></div>
          <div class="regen-kpi-val">${totalTimePct}<small>%</small></div>
          <div class="regen-kpi-sub">行驶中 <strong>${totalTimePct}%</strong> 时间处于松电门回收</div>
        </div>
        <div class="regen-kpi-tile">
          <div class="kpi-label battery-kpi-label"><span>等效多跑里程${tipIcon(tipRegenKm)}</span></div>
          <div class="regen-kpi-val">${Math.round(Number(data.equivalent_km || 0)).toLocaleString()} <small>km</small></div>
          <div class="regen-kpi-sub">按${effSrcLabel} <strong>${escapeHtml(effText)}</strong> 折算</div>
        </div>
        <div class="regen-kpi-tile">
          <div class="kpi-label battery-kpi-label"><span>估算节省电费${tipIcon(tipRegenCost)}</span></div>
          <div class="regen-kpi-val">¥ ${fmtNum(data.saved_cost_cny, 1)}</div>
          <div class="regen-kpi-sub">${escapeHtml(priceText)}</div>
        </div>
      </div>

      ${zonesHtml ? `
      <div class="regen-compare-wrap">
        <div class="regen-compare-head">
          <span class="regen-climate-title">全温区回收能力对比（以 10~30°C 舒适常温为基准）</span>
          <span class="regen-compare-note">无缝覆盖全温区 · 无进度条直白对照</span>
        </div>
        <div class="regen-zones-grid">${zonesHtml}</div>
      </div>
      ` : ''}

      <div class="regen-meta-foot">
        <span>口径：左端点逐帧积分 · 防断联钳制 dt ≤ ${data.dt_cap_seconds || 15}s · 温度空值回退行程均温 · ${escapeHtml(sampleNote)}</span>
        <span style="font-family:var(--font-mono);">${escapeHtml(cacheNote)}</span>
      </div>
    </div>
  `;
}

function updateBatteryBreakdownTables() {
  const unit = STATE.energyUnit === 'wh' ? 'wh' : 'kwh100';
  const tempWrap = document.getElementById('temp-eff-table-wrap');
  if (tempWrap && STATE.lastTempEff) {
    tempWrap.innerHTML = buildTempTableInnerHtml(
      STATE.lastTempEff.buckets || [],
      STATE.lastTempEff.summary || {},
      STATE.lastTempEff,
      unit,
      STATE.lastRegenBreakdowns,
      STATE.regenBreakdownsLoading
    );
  }
  const monthlyWrap = document.getElementById('monthly-eff-table-wrap');
  if (monthlyWrap && STATE.lastMonthlyEff) {
    monthlyWrap.innerHTML = buildMonthlyTableInnerHtml(
      STATE.lastMonthlyEff.months || [],
      STATE.lastMonthlyEff.summary || {},
      unit,
      STATE.lastRegenBreakdowns,
      STATE.regenBreakdownsLoading
    );
  }
}

async function refreshRegenBreakdowns() {
  STATE.regenBreakdownsLoading = true;
  STATE.regenBreakdownsError = null;
  updateBatteryBreakdownTables();
  try {
    const res = await apiFetch('/api/battery/regen-breakdowns?months=12');
    STATE.lastRegenBreakdowns = res;
    STATE.regenBreakdownsLoading = false;
    STATE.regenBreakdownsError = null;
    updateBatteryBreakdownTables();
  } catch (err) {
    STATE.regenBreakdownsLoading = false;
    STATE.regenBreakdownsError = err.message;
    updateBatteryBreakdownTables();
  }
}

async function refreshRegenSavingsCard(days) {
  STATE.regenSavingsDays = days;
  STATE.regenSavingsLoading = true;
  STATE.regenSavingsError = null;
  const unit = STATE.energyUnit === 'wh' ? 'wh' : 'kwh100';
  const bodyEl = document.getElementById('regen-savings-body');
  if (bodyEl) {
    bodyEl.innerHTML = buildRegenSavingsBodyHtml(STATE.lastRegenSavings, unit, true, null);
  }
  try {
    const res = await apiFetch(`/api/battery/regen-savings?days=${days}`);
    if (STATE.regenSavingsDays !== days) return;
    STATE.lastRegenSavings = res;
    if (days === 365) STATE.lastRegenSavings365 = res;
    STATE.regenSavingsLoading = false;
    STATE.regenSavingsError = null;
    const liveBody = document.getElementById('regen-savings-body');
    if (liveBody) {
      liveBody.innerHTML = buildRegenSavingsBodyHtml(res, STATE.energyUnit === 'wh' ? 'wh' : 'kwh100', false, null);
    }
  } catch (err) {
    if (STATE.regenSavingsDays !== days) return;
    STATE.regenSavingsLoading = false;
    STATE.regenSavingsError = err.message;
    const liveBody = document.getElementById('regen-savings-body');
    if (liveBody) {
      liveBody.innerHTML = buildRegenSavingsBodyHtml(null, STATE.energyUnit === 'wh' ? 'wh' : 'kwh100', false, err.message);
    }
  }
}

async function loadBatteryView() {
  const container = document.getElementById('battery-content');
  const maWin = STATE.batteryMaWindow === 10 ? 10 : 5;
  const includeCold = Boolean(STATE.batteryIncludeCold);
  const regenDays = [0, 30, 90, 365].includes(STATE.regenSavingsDays) ? STATE.regenSavingsDays : 365;
  try {
    const [health, tempEff, monthlyEff, speedEff, socComp] = await Promise.all([
      apiFetch(`/api/battery/health?ma_window=${maWin}&include_cold=${includeCold ? 'true' : 'false'}`),
      apiFetch('/api/efficiency/temperature'),
      apiFetch('/api/battery/monthly-efficiency?months=12').catch(() => null),
      apiFetch('/api/analytics/speed-efficiency').catch(() => null),
      apiFetch(`/api/battery/soc-comparison?days=${STATE.socComparisonDays}`).catch(() => null),
    ]);
    STATE.lastBatteryHealth = health;
    STATE.lastTempEff = tempEff;
    STATE.lastMonthlyEff = monthlyEff;
    STATE.lastSpeedEff = speedEff;
    STATE.lastSocComp = socComp;
    const batBriefBtn = document.getElementById('generate-battery-briefing-btn');
    if (batBriefBtn) batBriefBtn.disabled = !(health || tempEff);
    renderBatteryViewContent();
    // Fetch regen savings & table breakdowns asynchronously so cold SQL scans never block the 5 main charts
    refreshRegenSavingsCard(regenDays);
    refreshRegenBreakdowns();
  } catch (err) {
    if (err.status !== 401) {
      container.innerHTML = `<div class="card empty-state"><strong>加载电池与能耗分析失败</strong>${escapeHtml(err.message)}</div>`;
    }
  }
}

function buildBatteryBriefingData() {
  const health = STATE.lastBatteryHealth || {};
  const tempEff = STATE.lastTempEff || {};
  const monthlyEff = STATE.lastMonthlyEff || {};
  const speedEff = STATE.lastSpeedEff || {};
  const socComp = STATE.lastSocComp || {};
  const unit = STATE.energyUnit === 'wh' ? 'wh' : 'kwh100';
  const unitName = energyUnitLabel(unit);
  const generatedAt = fmtBeijingTime(new Date().toISOString());

  const isCalibrated = health.calibration_mode === 'usable_kwh';
  const isIncludeCold = Boolean(health.include_cold ?? STATE.batteryIncludeCold);
  const healthPct = health.health_pct != null ? Number(health.health_pct) : null;
  const degPct = health.degradation_pct != null ? Number(health.degradation_pct) : null;
  const curKwh = health.current_usable_kwh != null ? Number(health.current_usable_kwh) : null;
  const newKwh = health.new_car_usable_kwh != null ? Number(health.new_car_usable_kwh) : null;
  const effCoef = health.efficiency_kwh_per_km != null ? Number(health.efficiency_kwh_per_km) : 0.13825;
  const eqCycles = health.equivalent_cycles != null ? Number(health.equivalent_cycles) : null;
  const unrecKm = health.unrecorded_distance_km != null ? Number(health.unrecorded_distance_km) : null;
  const effSamples = health.effective_samples_count ?? (isIncludeCold ? health.total_samples : health.valid_samples_count) ?? 0;

  // Temperature efficiency analysis
  const tBuckets = Array.isArray(tempEff.buckets) ? tempEff.buckets : [];
  const tSum = tempEff.summary || {};
  const totalDrives = tSum.total_drives ?? tempEff.total_drives_analyzed ?? tBuckets.reduce((a, b) => a + Number(b.drive_count || 0), 0);
  const totalDist = tSum.total_distance_km ?? tBuckets.reduce((a, b) => a + Number(b.total_distance_km || 0), 0);
  const wAvgWh = tSum.weighted_avg_wh_per_km ?? null;
  const wAvgAch = tSum.weighted_range_achievement_pct ?? null;

  const validTBuckets = tBuckets.filter((b) => Number(b.drive_count || 0) > 0 && b.avg_wh_per_km != null);
  const bestTemp = validTBuckets.length
    ? validTBuckets.reduce((best, b) => (Number(b.avg_wh_per_km) < Number(best.avg_wh_per_km) ? b : best), validTBuckets[0])
    : null;
  const extremeCold = tBuckets.find((b) => b.bucket === '<-10°C' && Number(b.drive_count || 0) > 0) || null;

  // Speed economy analysis
  const sBuckets = Array.isArray(speedEff.buckets) ? speedEff.buckets : [];
  const validSBuckets = sBuckets.filter((b) => Number(b.sample_count || 0) > 0 && b.avg_wh_per_km != null);
  const reliableSBuckets = validSBuckets.filter((b) => !b.low_sample);
  const goldenSpeed = (reliableSBuckets.length ? reliableSBuckets : validSBuckets)
    .reduce((best, b) => (!best || Number(b.avg_wh_per_km) < Number(best.avg_wh_per_km) ? b : best), null);
  const hwy100 = sBuckets.find((b) => b.bucket === '100-120' && Number(b.sample_count || 0) > 0) || null;
  const lowSampleLabels = sBuckets.filter((b) => b.low_sample && Number(b.sample_count || 0) > 0).map((b) => `${b.bucket} km/h`);
  const speedDeltaPct = (goldenSpeed && hwy100 && Number(goldenSpeed.avg_wh_per_km) > 0)
    ? ((Number(hwy100.avg_wh_per_km) - Number(goldenSpeed.avg_wh_per_km)) / Number(goldenSpeed.avg_wh_per_km)) * 100
    : null;

  // Cold lock SOC analysis
  const socPts = Array.isArray(socComp.points) ? socComp.points : [];
  const lockVals = socPts
    .map((p) => (p.lock_diff != null ? Math.max(0, Number(p.lock_diff)) : null))
    .filter((v) => v !== null);
  const maxLock = lockVals.length ? Math.max(...lockVals) : 0;
  const avgLock = lockVals.length ? lockVals.reduce((a, b) => a + b, 0) / lockVals.length : 0;
  const lockedCount = lockVals.filter((v) => v > 0.1).length;
  const lockedRatioPct = lockVals.length ? (lockedCount / lockVals.length) * 100 : 0;
  const socDaysLabel = `近 ${socComp.days || STATE.socComparisonDays} 天`;

  // Alerts (decouple battery health status from mild seasonal travel tips)
  const alerts = [];
  if (degPct != null && degPct > 10) {
    alerts.push({
      level: 'high',
      tag: '衰减',
      text: `当前估算衰减率达 ${fmtNum(degPct, 2)}%（>10%），建议完成一次 100% 满充校准并持续观察常温样本。`,
    });
  }
  if (!isCalibrated) {
    alerts.push({
      level: 'info',
      tag: '基准',
      text: `当前为「未校准估算基准」（暂以建库早期满充 ${health.reference_new_range_km != null ? `${fmtNum(health.reference_new_range_km, 1)} km` : '--'} 估算）；建议按提车 100% 表显 km × ${effCoef.toFixed(5).replace(/0+$/, '')} 填入校准值。`,
    });
  }
  if (extremeCold && extremeCold.range_achievement_pct != null && Number(extremeCold.range_achievement_pct) < 50) {
    alerts.push({
      level: 'season',
      tag: '出行参考',
      text: `<-10°C 极寒温区续航达成率为 ${fmtNum(extremeCold.range_achievement_pct, 1)}%（低于 50%），冬季长途出行请按实测折扣预留余量。`,
    });
  }
  if (maxLock >= 3) {
    alerts.push({
      level: 'season',
      tag: '出行参考',
      text: `${socDaysLabel}最大低温锁电差达 ${fmtNum(maxLock, 1)}%，低温低电量出发前请留意可用 SOC 余量与回温释放。`,
    });
  }

  const hasHigh = alerts.some((a) => a.level === 'high');
  const hasWarn = alerts.some((a) => a.level === 'warn');
  const hasSeasonOnly = !hasHigh && !hasWarn && alerts.length > 0;
  // Keep top banner and health % green whenever battery itself is healthy (deg <= 10%)
  const statusInfo = hasHigh
    ? { label: '需重点核查', badgeCls: 'badge-red', heroCls: 'is-attention', color: 'var(--accent-red)' }
    : { label: '电池健康良好', badgeCls: 'badge-green', heroCls: 'is-healthy', color: 'var(--accent-green)' };

  const verdict = hasHigh
    ? '检测到电池估算衰减偏高，建议完成 100% 满充校准并复核近期常温样本。'
    : `电池健康状态良好（${healthPct != null ? `${fmtNum(healthPct, 2)}%` : '--'}），${alerts.length ? `另有 ${alerts.length} 条校准/季节出行参考。` : '全季电耗与续航表现稳健。'}`;

  const extremeColdDeltaPct = (bestTemp && extremeCold && Number(bestTemp.avg_wh_per_km) > 0 && extremeCold.avg_wh_per_km != null)
    ? ((Number(extremeCold.avg_wh_per_km) - Number(bestTemp.avg_wh_per_km)) / Number(bestTemp.avg_wh_per_km)) * 100
    : null;
  const mSum = monthlyEff?.summary || {};
  const bestMonth = mSum.best_month || null;
  const worstMonth = mSum.worst_month || null;

  const keyRefParts = [];
  if (wAvgWh != null) keyRefParts.push(`全年综合电耗 ${fmtEnergyConsumption(wAvgWh, unit, 1)}`);
  if (goldenSpeed) keyRefParts.push(`黄金省电车速 ${goldenSpeed.bucket} km/h（${fmtEnergyConsumption(goldenSpeed.avg_wh_per_km, unit, 1)}）`);
  const keyRefText = keyRefParts.join(' · ');

  return {
    generatedAt,
    unit,
    unitName,
    isCalibrated,
    isIncludeCold,
    healthPct,
    degPct,
    curKwh,
    newKwh,
    refRangeKm: health.reference_new_range_km,
    curRangeKm: health.current_estimated_range_km,
    effSamples,
    totalSamples: health.total_samples || 0,
    coldOutliers: health.cold_outliers_count || 0,
    eqCycles,
    unrecKm,
    totalDrives,
    totalDist,
    wAvgWh,
    wAvgAch,
    bestTemp,
    extremeCold,
    extremeColdDeltaPct,
    bestMonth,
    worstMonth,
    goldenSpeed,
    hwy100,
    speedDeltaPct,
    lowSampleLabels,
    regenBrief: STATE.lastRegenSavings365 || STATE.lastRegenSavings || null,
    socDaysLabel,
    socHasData: lockVals.length > 0,
    maxLock,
    avgLock,
    lockedRatioPct,
    alerts,
    hasHigh,
    hasSeasonOnly,
    statusInfo,
    verdict,
    keyRefText,
  };
}

function formatBatteryBriefingMarkdown(b) {
  const lines = [];
  const u = b.unit;
  lines.push('# Tesla Pulse · 电池健康与全季能耗简报');
  lines.push('');
  lines.push(`- **生成时间**：${b.generatedAt}`);
  lines.push(`- **电池健康度**：**${b.healthPct != null ? `${fmtNum(b.healthPct, 2)}%` : '--'}**（${b.isCalibrated ? '已校准基准' : '估算基准'}）`);
  lines.push(`- **电耗单位**：${b.unitName}`);
  lines.push(`- **综合评估**：${b.verdict}`);
  lines.push('');
  lines.push('## 关注提示');
  if (b.alerts.length) {
    b.alerts.forEach((a) => lines.push(`- **[${a.tag}]** ${a.text}`));
  } else {
    lines.push('- ✅ 当前无异常衰减或极寒高风险告警');
  }
  if (b.keyRefText) {
    lines.push(`- 关键参考：${b.keyRefText}`);
  }
  lines.push('');
  lines.push('## 1. 电池健康与寿命基线');
  lines.push(`- 健康度 / 衰减率：${b.healthPct != null ? `${fmtNum(b.healthPct, 2)}%` : '--'} / ${b.degPct != null ? `${fmtNum(b.degPct, 2)}%` : '--'}`);
  lines.push(`- 当前可用 / 新车基准：${b.curKwh != null ? `${fmtNum(b.curKwh, 2)} kWh` : '--'} / ${b.newKwh != null ? `${fmtNum(b.newKwh, 2)} kWh` : '未校准'}`);
  lines.push(`- 有效满充样本：${b.effSamples} 次（${b.isIncludeCold ? '全温区含 <0°C' : '已过滤 <0°C'}，总计 ${b.totalSamples} 次）`);
  lines.push(`- 等效满充满放循环：${b.eqCycles != null ? `${fmtNum(b.eqCycles, 1)} 次` : '--'}（非插枪次数）`);
  lines.push(`- 未记录里程：${b.unrecKm != null ? `${fmtNum(b.unrecKm, 1)} km` : '--'}`);
  lines.push('');
  lines.push('## 2. 全温区能耗与续航达成率');
  lines.push(`- 全年总行程 / 里程：${b.totalDrives} 次 / ${fmtNum(b.totalDist, 1)} km`);
  lines.push(`- 里程加权平均电耗：${b.wAvgWh != null ? fmtEnergyConsumption(b.wAvgWh, u, 1) : '--'}（综合达成率 ${b.wAvgAch != null ? `${fmtNum(b.wAvgAch, 1)}%` : '--'}）`);
  if (b.bestTemp) {
    lines.push(`- 最省电温区（${b.bestTemp.bucket}）：${fmtEnergyConsumption(b.bestTemp.avg_wh_per_km, u, 1)}（达成率 ${fmtNum(b.bestTemp.range_achievement_pct, 1)}%）`);
  }
  if (b.extremeCold) {
    lines.push(`- 极寒温区（<-10°C）：${fmtEnergyConsumption(b.extremeCold.avg_wh_per_km, u, 1)}（达成率 ${fmtNum(b.extremeCold.range_achievement_pct, 1)}%${b.extremeColdDeltaPct != null ? `，较舒适温区增耗 +${fmtNum(b.extremeColdDeltaPct, 0)}%` : ''}）`);
  }
  if (b.bestMonth && b.worstMonth) {
    lines.push(`- 近 12 月峰谷：最低 ${b.bestMonth.month.slice(5)} 月 ${fmtEnergyConsumption(b.bestMonth.avg_wh_per_km, u, 1)} · 最高 ${b.worstMonth.month.slice(5)} 月 ${fmtEnergyConsumption(b.worstMonth.avg_wh_per_km, u, 1)}`);
  }
  lines.push('');
  lines.push('## 3. 速度经济性洞察');
  if (b.goldenSpeed) {
    lines.push(`- 黄金巡航区间：${b.goldenSpeed.bucket} km/h（${fmtEnergyConsumption(b.goldenSpeed.avg_wh_per_km, u, 1)}）`);
  }
  if (b.hwy100) {
    lines.push(`- 高速巡航（100–120 km/h）：${fmtEnergyConsumption(b.hwy100.avg_wh_per_km, u, 1)}${b.speedDeltaPct != null ? `（较黄金区间 +${fmtNum(b.speedDeltaPct, 1)}%）` : ''}`);
  }
  if (b.lowSampleLabels.length) {
    lines.push(`- 样本偏少提醒：${b.lowSampleLabels.join('、')} 仅供参考`);
  }
  if (b.regenBrief && b.regenBrief.step_count > 0) {
    const rb = b.regenBrief;
    const per100 = rb.regen_kwh_per_100km != null ? ` · 百公里回收 ${fmtRegenPer100(rb, u)}` : '';
    const timePart = rb.regen_time_ratio_pct != null ? ` · 回收时长占比 ${fmtNum(rb.regen_time_ratio_pct, 1)}%` : '';
    lines.push(`- 动能回收节能（${regenDaysLabel(rb.days)}）：回收 ${fmtNum(rb.regen_kwh, 1)} 度（约 ${fmtNum(rb.equivalent_full_charges, 1)} 箱）· 节能率 ${fmtNum(rb.regen_ratio_pct, 1)}%${timePart}${per100} · 约省 ¥${Math.round(Number(rb.saved_cost_cny || 0))}`);
  }
  lines.push('');
  lines.push(`## 4. 低温锁电与校准建议（${b.socDaysLabel}）`);
  if (b.socHasData) {
    lines.push(`- 最大 / 平均锁电差：${fmtNum(b.maxLock, 1)}% / ${fmtNum(b.avgLock, 1)}%`);
    lines.push(`- 出现锁电时段占比：${fmtNum(b.lockedRatioPct, 1)}%`);
  } else {
    lines.push('- 暂无锁电对比样本');
  }
  lines.push('- 养护建议：LFP 建议每周 1 次 100% 满充均衡，冬季低温预留锁电余量。');
  return lines.join('\n');
}

function openBatteryBriefingModal() {
  const b = buildBatteryBriefingData();
  const mdText = formatBatteryBriefingMarkdown(b);
  const u = b.unit;

  const alertBoxCls = b.alerts.length ? (b.hasHigh ? 'is-high' : (b.hasSeasonOnly ? 'is-season' : 'is-warn')) : 'is-clear';
  const alertBadgeCls = b.alerts.length ? (b.hasHigh ? 'badge-red' : (b.hasSeasonOnly ? 'badge-blue' : 'badge-orange')) : 'badge-green';
  const alertTitle = b.alerts.length
    ? (b.hasHigh ? `高度关注事项（${b.alerts.length} 项需优先排查）` : (b.hasSeasonOnly ? `出行参考与校准提示（${b.alerts.length} 项）` : `关注提示（${b.alerts.length} 项待留意）`))
    : '当前无异常衰减或极寒高风险';
  const alertItemsHtml = b.alerts.length
    ? b.alerts.map((a) => `<li><span class="briefing-note-tag lvl-${a.level}">${escapeHtml(a.tag)}</span>${escapeHtml(a.text)}</li>`).join('')
    : '<li>电池健康度、全温区电耗与近期低温锁电指标均在正常范围。</li>';
  const keyRefHtml = b.keyRefText
    ? `<div class="briefing-peak-note"><strong>关键参考</strong>：${escapeHtml(b.keyRefText)}</div>`
    : '';

  const maxCompareWh = Math.max(
    1,
    Number(b.bestTemp?.avg_wh_per_km || 0),
    Number(b.extremeCold?.avg_wh_per_km || 0),
    Number(b.wAvgWh || 0)
  );
  const compareItemsHtml = [
    b.bestTemp ? { label: `舒适最省电（${b.bestTemp.bucket}）`, wh: b.bestTemp.avg_wh_per_km, ach: b.bestTemp.range_achievement_pct, color: getTempBucketColor(b.bestTemp.bucket, STATE.theme) } : null,
    b.extremeCold ? { label: '极寒实测（<-10°C）', wh: b.extremeCold.avg_wh_per_km, ach: b.extremeCold.range_achievement_pct, color: getTempBucketColor('<-10°C', STATE.theme) } : null,
  ]
    .filter(Boolean)
    .map(
      (it) => `
      <div class="briefing-compare-item">
        <div class="briefing-compare-top">
          <span class="briefing-kv-k">${escapeHtml(it.label)}</span>
          <span class="briefing-kv-v">${escapeHtml(fmtEnergyConsumption(it.wh, u, 1))} · 达成 ${it.ach != null ? `${fmtNum(it.ach, 1)}%` : '--'}</span>
        </div>
        <div class="briefing-compare-track">
          <div class="briefing-compare-fill" style="width:${Math.min(100, Math.max(8, (Number(it.wh) / maxCompareWh) * 100)).toFixed(1)}%;background:${it.color};"></div>
        </div>
      </div>`
    )
    .join('');
  const compareMetaHtml = b.extremeColdDeltaPct != null
    ? `<div class="briefing-compare-meta"><span>条长按电耗比例绘制</span><span>极寒增耗 <strong>+${fmtNum(b.extremeColdDeltaPct, 0)}%</strong></span></div>`
    : '';
  const peakMonthHtml = (b.bestMonth && b.worstMonth)
    ? `<div class="briefing-kv" style="margin-top:3px;"><span class="briefing-kv-k">近 12 月峰谷</span><span class="briefing-kv-v">${parseInt(b.bestMonth.month.slice(5), 10)}月 ${fmtNum(u === 'wh' ? b.bestMonth.avg_wh_per_km : b.bestMonth.avg_wh_per_km / 10, 1)} · ${parseInt(b.worstMonth.month.slice(5), 10)}月 ${fmtNum(u === 'wh' ? b.worstMonth.avg_wh_per_km : b.worstMonth.avg_wh_per_km / 10, 1)}</span></div>`
    : '';

  const html = `
    <div class="briefing-hero ${b.statusInfo.heroCls}">
      <div class="briefing-hero-score">
        <span class="briefing-score-num" style="color:${b.statusInfo.color};">${b.healthPct != null ? fmtNum(b.healthPct, 2) : '--'}</span>
        <span class="briefing-score-denom">%</span>
      </div>
      <div class="briefing-hero-main">
        <div class="briefing-hero-badges">
          <span class="badge ${b.isCalibrated ? 'badge-green' : 'badge-neutral'}">${b.isCalibrated ? '已校准基准' : '估算基准'}</span>
          <span class="badge badge-neutral">可用 ${b.curKwh != null ? `${fmtNum(b.curKwh, 2)} kWh` : '--'}</span>
          <span class="badge badge-neutral">等效 ${b.eqCycles != null ? `${fmtNum(b.eqCycles, 1)} 次循环` : '--'}</span>
        </div>
        <p class="briefing-hero-verdict">${escapeHtml(b.verdict)}</p>
      </div>
    </div>

    <div class="briefing-alert-box ${alertBoxCls}">
      <div class="briefing-alert-head">
        <span>${escapeHtml(alertTitle)}</span>
        <span class="badge ${alertBadgeCls}">${b.alerts.length ? `${b.alerts.length} 项` : '健康'}</span>
      </div>
      <ul class="briefing-list">${alertItemsHtml}</ul>
      ${keyRefHtml}
    </div>

    <div class="briefing-grid">
      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">1. 电池健康与寿命基线</h4>
          <span class="briefing-module-sub">${b.isIncludeCold ? '全温区' : '过滤 <0°C'}</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">健康度 / 衰减率</span><span class="briefing-kv-v">${b.healthPct != null ? `${fmtNum(b.healthPct, 2)}%` : '--'} / ${b.degPct != null ? `${fmtNum(b.degPct, 2)}%` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">当前可用 / 新车基准</span><span class="briefing-kv-v">${b.curKwh != null ? `${fmtNum(b.curKwh, 2)}` : '--'} / ${b.newKwh != null ? `${fmtNum(b.newKwh, 2)} kWh` : '未校准'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">有效满充样本</span><span class="briefing-kv-v">${b.effSamples} / ${b.totalSamples} 次</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">等效循环 / 未记录里程</span><span class="briefing-kv-v">${b.eqCycles != null ? `${fmtNum(b.eqCycles, 1)} 次` : '--'} / ${b.unrecKm != null ? `${fmtNum(b.unrecKm, 1)} km` : '--'}</span></div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">2. 全温区能耗与续航达成率</h4>
          <span class="briefing-module-sub">${b.totalDrives} 次 · ${fmtNum(b.totalDist, 0)} km</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">里程加权平均电耗</span><span class="briefing-kv-v">${b.wAvgWh != null ? escapeHtml(fmtEnergyConsumption(b.wAvgWh, u, 1)) : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">综合续航达成率</span><span class="briefing-kv-v">${b.wAvgAch != null ? `${fmtNum(b.wAvgAch, 1)}%` : '--'}</span></div>
          ${compareItemsHtml ? `<div class="briefing-compare-rows">${compareItemsHtml}${compareMetaHtml}</div>` : ''}
          ${peakMonthHtml}
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">3. 速度经济性洞察</h4>
          <span class="briefing-module-sub">单位：${escapeHtml(b.unitName)}</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">黄金省电巡航区间</span><span class="briefing-kv-v">${b.goldenSpeed ? `${escapeHtml(b.goldenSpeed.bucket)} km/h` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">黄金区间电耗</span><span class="briefing-kv-v">${b.goldenSpeed ? escapeHtml(fmtEnergyConsumption(b.goldenSpeed.avg_wh_per_km, u, 1)) : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">高速巡航 (100–120)</span><span class="briefing-kv-v">${b.hwy100 ? escapeHtml(fmtEnergyConsumption(b.hwy100.avg_wh_per_km, u, 1)) : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">高低速能耗增幅</span><span class="briefing-kv-v">${b.speedDeltaPct != null ? `+${fmtNum(b.speedDeltaPct, 1)}%` : '--'}</span></div>
          ${b.regenBrief && b.regenBrief.step_count > 0 ? `<div class="briefing-kv"><span class="briefing-kv-k">动能回收（${escapeHtml(regenDaysLabel(b.regenBrief.days))}）</span><span class="briefing-kv-v" style="color:var(--accent-green);">${fmtNum(b.regenBrief.regen_kwh, 1)} 度 · 节能率 ${fmtNum(b.regenBrief.regen_ratio_pct, 1)}% · 省 ¥${Math.round(Number(b.regenBrief.saved_cost_cny || 0))}</span></div><div class="briefing-kv-sub">等效 ${fmtNum(b.regenBrief.equivalent_full_charges, 1)} 箱满电${b.regenBrief.regen_time_ratio_pct != null ? ` · 回收时长占比 ${fmtNum(b.regenBrief.regen_time_ratio_pct, 1)}%` : ''}${b.regenBrief.regen_kwh_per_100km != null ? ` · 百公里回收 ${escapeHtml(fmtRegenPer100(b.regenBrief, u))}` : ''}</div>` : ''}
          ${b.lowSampleLabels.length ? `<div class="briefing-kv-sub">注：${escapeHtml(b.lowSampleLabels.join('、'))} 样本偏少，仅供参考</div>` : ''}
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">4. 低温锁电与校准建议</h4>
          <span class="briefing-module-sub">${escapeHtml(b.socDaysLabel)}</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">最大 / 平均锁电差</span><span class="briefing-kv-v" style="color:var(--accent-cyan);">${b.socHasData ? `${fmtNum(b.maxLock, 1)}% / ${fmtNum(b.avgLock, 1)}%` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">出现锁电时段占比</span><span class="briefing-kv-v">${b.socHasData ? `${fmtNum(b.lockedRatioPct, 1)}%` : '--'}</span></div>
          <div class="briefing-kv-sub" style="margin-top:4px;line-height:1.45;">LFP 建议每周 1 次 100% 满充均衡，冬季低温预留锁电余量。</div>
        </div>
      </section>
    </div>

    <div class="briefing-footer">
      <span class="briefing-footer-hint">纯前端基于当前页面已加载数据实时生成，零额外 API 请求</span>
      <div class="briefing-footer-actions">
        <button type="button" id="battery-briefing-copy-md-btn" class="btn btn-primary btn-sm">一键复制 Markdown 简报</button>
        <button type="button" id="battery-briefing-close-btn" class="btn btn-secondary btn-sm">关闭</button>
      </div>
    </div>
  `;

  openModal('电池健康与全季能耗简报', `健康度 ${b.healthPct != null ? `${fmtNum(b.healthPct, 2)}%` : '--'} · ${b.unitName}`, html);
  const box = document.getElementById('modal-box');
  if (box) box.classList.add('modal-briefing');

  document.getElementById('battery-briefing-close-btn')?.addEventListener('click', closeModal);
  document.getElementById('battery-briefing-copy-md-btn')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    try {
      await copyTextWithFallback(mdText);
      btn.textContent = '✓ 已复制 Markdown';
      toast('已复制 Markdown 诊断简报到剪贴板', 'success');
      setTimeout(() => {
        if (document.body.contains(btn)) btn.textContent = '一键复制 Markdown 简报';
      }, 2200);
    } catch (err) {
      toast(`复制失败：${err.message}`, 'error');
    }
  });
}

// ---------------------------------------------------------------------------
// 5. Footprint & Parked Drain View
// ---------------------------------------------------------------------------

function getAuditCategoryMeta() {
  return {
    offline: { label: '离线/深睡', hint: '国内新版 Model Y 锁车静默或停在地库/商超弱信号处时，车机通常会直接进入 offline（离线/深睡）而非 asleep，两者同属正常低功耗省电态，短停买菜也可能出现。', color: SEMANTIC_COLORS.offline, priority: 1 },
    asleep: { label: '休眠中', hint: '车机休眠但 4G 低功耗待命（月光浅灰蓝）。国内新版 Model Y 锁车静默或停在地库/商超弱信号处时通常会直接进入 offline，两者同属正常低功耗省电态，短停买菜也可能出现。', color: SEMANTIC_COLORS.asleep, priority: 1 },
    driving: { label: '驾驶中', hint: '车辆处于行驶状态，正在记录速度、功率与轨迹。', color: SEMANTIC_COLORS.driving, priority: 3 },
    charging: { label: '充电中', hint: '车辆正在交流慢充或直流快充，补充电池电量。', color: SEMANTIC_COLORS.charging, priority: 3 },
    sentry_mode: { label: '哨兵模式', hint: '开启哨兵监控导致的合法在线态（优先识别车机实测 sentry_mode 字段，历史数据对齐掉电归因功率推算），不视作异常未休眠，也不计入异常外部唤醒。', color: SEMANTIC_COLORS.sentry, priority: 2 },
    online: { label: '在线待机', hint: '车辆已唤醒且处于非哨兵停车待机状态（含采集器退让待睡阶段、预热前等待或远程查看）。', color: SEMANTIC_COLORS.online, priority: 2 },
    ota_update: { label: 'OTA 系统更新', hint: '包含固件安装过程及升级开始前 5 分钟～完成后 30 分钟内的重启待睡窗口，属正常系统更新，不标红不扣分。', color: SEMANTIC_COLORS.ota_update, priority: 3 },
    short_move: { label: '短时用车/挪车', hint: '检测到微小里程位移、短行程或车辆解锁/车门/车内有人等物理交互，属正常用车，不计入异常外部唤醒。', color: SEMANTIC_COLORS.short_move, priority: 3 },
    preheat_prep: { label: '远程预热/出行准备', hint: '包含空调/电池预热、车内有人或随后发车前的正常准备唤醒，属中性出行准备，不标红不扣分。', color: SEMANTIC_COLORS.preheat, priority: 3 },
    app_or_external_wake: { label: 'App/偶发唤醒（无掉电）', hint: '偶发（24h 内 ≤2 次）、短时（≤15 分钟）、白天非 00:00–06:00 且无掉电的短暂上线，属正常提醒，不标红不扣分（青柠黄绿，与哨兵紫彻底区分）。', color: SEMANTIC_COLORS.app_wake, priority: 3 },
    external_wake: { label: '异常外部唤醒', hint: '判定门槛：深夜 00:00–06:00 唤醒、24h 内高频 >2 次、清醒超过 15 分钟未睡，或伴随真实掉电（≥1%）。', color: SEMANTIC_COLORS.alert, priority: 5 },
  };
}

const DRAIN_CAUSE_CONFIG = [
  {
    key: 'climate_precond',
    label: '远程预热/出行准备',
    color: SEMANTIC_COLORS.preheat,
    hint: '包含远程开空调暖风/制冷、出发前电池预热、宠物模式与露营模式等主动控温耗电（不计入异常诊断扣分）。',
  },
  {
    key: 'sleep_baseline',
    label: '正常休眠底噪',
    color: SEMANTIC_COLORS.charging,
    hint: '车辆正常休眠/离线期间维持 BMS、4G 与防盗监听的基础微弱耗电，一般 0.1–0.5%/天 属正常范围。',
  },
  {
    key: 'awake_external',
    label: '在线待机',
    color: SEMANTIC_COLORS.online,
    hint: '未进入休眠且非哨兵/空调原因导致的在线待机耗电，常见于外部唤醒、保持附件电源开启、召唤待机、OTA 下载安装或地库弱 Wi-Fi 反复重连。',
  },
  {
    key: 'sentry_mode',
    label: '哨兵模式',
    color: SEMANTIC_COLORS.sentry,
    hint: '开启哨兵时车机摄像头与算力持续运行，通常每小时额外耗电约 0.5–1%（约 200–350W）。历史数据按 170–380W 在线功耗回推，新数据按车机真实字段精准识别（诊断打分豁免主动哨兵）。',
  },
  {
    key: 'cabin_overheat',
    label: '座舱过热保护',
    color: SEMANTIC_COLORS.overheat,
    hint: '夏季暴晒停放时，车机为防止车内温度过高自动启动通风/制冷产生的耗电。',
  },
  {
    key: 'cold_lock',
    label: '低温锁电暂扣',
    color: SEMANTIC_COLORS.cold_lock,
    isColdLock: true,
    hint: '零下低温导致的 BMS 临时冻结可用电量（非真实耗电），不计入上方 100% 真实耗电堆叠条，回温或充电后会逐步释放归还。',
  },
];

const DRAIN_CAUSE_BY_KEY = Object.fromEntries(DRAIN_CAUSE_CONFIG.map((c) => [c.key, c]));

function fmtTimelineTimePair(iv) {
  const sMs = Date.parse(iv.start || '');
  const eMs = Date.parse(iv.end || '');
  const durSec = (!Number.isNaN(sMs) && !Number.isNaN(eMs))
    ? Math.max(0, (eMs - sMs) / 1000)
    : Number(iv.duration_min || 0) * 60;
  const needSec = durSec < 120;
  const sLoc = String(iv.start_local || '');
  const eLoc = String(iv.end_local || '');
  const sDate = sLoc.slice(5, 10);
  const eDate = eLoc.slice(5, 10);
  const sTime = needSec ? sLoc.slice(11, 19) : sLoc.slice(11, 16);
  const eTime = needSec ? eLoc.slice(11, 19) : eLoc.slice(11, 16);
  if (!sLoc || !eLoc) return '--';
  if (sDate && eDate && sDate === eDate) {
    return `${sDate} ${sTime} → ${eTime}`;
  }
  return `${sDate} ${sTime} → ${eDate} ${eTime}`;
}

function fmtTimelineDuration(iv) {
  const sMs = Date.parse(iv.start || '');
  const eMs = Date.parse(iv.end || '');
  if (!Number.isNaN(sMs) && !Number.isNaN(eMs)) {
    const sec = Math.max(0, Math.round((eMs - sMs) / 1000));
    if (sec < 60) return `${Math.max(1, sec)} 秒`;
    if (sec < 120) {
      const rem = sec % 60;
      return rem > 0 ? `1 分 ${rem} 秒` : '1 分钟';
    }
  }
  return fmtDuration(iv.duration_min);
}

function fmtTimelineSocCell(startVal, endVal, deltaVal, highlightDiff = false, isPureColdLock = false) {
  const diffCls = highlightDiff ? ' audit-tl-soc-diff' : '';
  if (startVal != null && endVal != null) {
    const d = deltaVal != null ? Number(deltaVal) : (Number(endVal) - Number(startVal));
    const dSign = d > 0 ? '+' : '';
    if (isPureColdLock && d < 0) {
      return `<span class="audit-tl-mono${diffCls}">${startVal}% → ${endVal}% <span class="audit-tl-cold-lock-chip" title="表显电量未掉，低温暂时锁住可用电量，回温后释放">暂扣 ${dSign}${d}%</span></span>`;
    }
    const dCls = d < 0 ? 'audit-tl-delta-neg' : (d > 0 ? 'audit-tl-delta-pos' : 'audit-tl-delta-zero');
    return `<span class="audit-tl-mono${diffCls}">${startVal}% → ${endVal}% <span class="${dCls}">(${dSign}${d}%)</span></span>`;
  }
  if (deltaVal != null) {
    const d = Number(deltaVal);
    const dSign = d > 0 ? '+' : '';
    if (isPureColdLock && d < 0) {
      return `<span class="audit-tl-mono audit-tl-cold-lock-chip">暂扣 ${dSign}${d}%</span>`;
    }
    const dCls = d < 0 ? 'audit-tl-delta-neg' : (d > 0 ? 'audit-tl-delta-pos' : 'audit-tl-delta-zero');
    return `<span class="audit-tl-mono ${dCls}">${dSign}${d}%</span>`;
  }
  return '<span class="audit-tl-muted">--</span>';
}

function fmtTimelineRangeDeltaCell(iv, isPureColdLock = false) {
  const d = iv.range_delta;
  if (d === null || d === undefined || Number.isNaN(Number(d))) {
    return '<span class="audit-tl-muted">--</span>';
  }
  const num = Number(d);
  const absNum = Math.abs(num);
  const text = num > 0 ? `+${fmtNum(num, 1)} km` : (num < 0 ? `-${fmtNum(absNum, 1)} km` : '0.0 km');
  const cls = (isPureColdLock && num < -0.05)
    ? 'audit-tl-delta-cold-lock'
    : (num < -0.05 ? 'audit-tl-delta-neg' : (num > 0.05 ? 'audit-tl-delta-pos' : 'audit-tl-delta-zero'));
  const titleAttr = (iv.start_rated_range_km != null && iv.end_rated_range_km != null)
    ? ` title="表显续航 ${fmtNum(iv.start_rated_range_km, 2)} → ${fmtNum(iv.end_rated_range_km, 2)} km${isPureColdLock && num < -0.05 ? '（低温锁电影响，回温后恢复）' : ''}"`
    : '';
  return `<span class="audit-tl-mono ${cls}"${titleAttr}>${escapeHtml(text)}</span>`;
}

function parseUtcTimestampMs(ts) {
  if (!ts) return NaN;
  const s = String(ts).trim();
  if (!s) return NaN;
  if (/(Z|[+-]\d{2}:?\d{2})$/i.test(s)) {
    return Date.parse(s);
  }
  const iso = s.includes('T') ? `${s}Z` : `${s.replace(' ', 'T')}Z`;
  return Date.parse(iso);
}

function parseNaiveLocalMs(ts) {
  if (!ts) return NaN;
  const m = String(ts).trim().match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?/);
  if (!m) return NaN;
  const frac = m[7] ? Number(`0.${m[7]}`) * 1000 : 0;
  return Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]), Number(m[4]), Number(m[5]), Number(m[6]), Math.round(frac));
}

function getDrainEventKey(ev) {
  if (!ev) return '';
  return `${ev.start_date || ''}|${ev.end_date || ''}|${ev.segment_type || ''}|${ev.breakdown_cause || ''}`;
}

function getDrainEventBounds(ev) {
  if (!ev) return null;
  const startMs = parseUtcTimestampMs(ev.start_date);
  const endMs = parseUtcTimestampMs(ev.end_date);
  if (Number.isNaN(startMs) || Number.isNaN(endMs) || endMs <= startMs) return null;
  let prefixStartMs = null;
  let prefixEndMs = null;
  const origRaw = ev.orig_start_date || ev.original_start_date;
  if (origRaw) {
    const origMs = parseUtcTimestampMs(origRaw);
    if (!Number.isNaN(origMs) && origMs < startMs - 2000) {
      prefixStartMs = origMs;
      prefixEndMs = startMs;
    }
  } else if (ev.filtered_idle_hours != null && Number(ev.filtered_idle_hours) > 0 && ev.parent_start_local && ev.start_date_local) {
    const localRef = parseNaiveLocalMs(ev.start_date_local);
    const parentLocal = parseNaiveLocalMs(ev.parent_start_local);
    if (!Number.isNaN(localRef) && !Number.isNaN(parentLocal)) {
      const tzOffsetMs = localRef - startMs;
      const origMs = parentLocal - tzOffsetMs;
      if (origMs < startMs - 2000) {
        prefixStartMs = origMs;
        prefixEndMs = startMs;
      }
    }
  }
  return { startMs, endMs, prefixStartMs, prefixEndMs };
}

function getTimeline7dWindow(timeline) {
  if (STATE.auditTimeline7dWindow && !Number.isNaN(STATE.auditTimeline7dWindow.startMs) && !Number.isNaN(STATE.auditTimeline7dWindow.endMs)) {
    return STATE.auditTimeline7dWindow;
  }
  const endMs = parseUtcTimestampMs(timeline?.window_end) || Date.now();
  return { startMs: endMs - 168 * 3600 * 1000, endMs };
}

function getTimeline30dWindow(timeline) {
  if (STATE.auditTimeline30dWindow && !Number.isNaN(STATE.auditTimeline30dWindow.startMs) && !Number.isNaN(STATE.auditTimeline30dWindow.endMs)) {
    return STATE.auditTimeline30dWindow;
  }
  const endMs = parseUtcTimestampMs(timeline?.window_end) || Date.now();
  return { startMs: endMs - 720 * 3600 * 1000, endMs };
}

function isDrainEventIn30dWindow(ev, timeline) {
  const b = getDrainEventBounds(ev);
  if (!b) return false;
  const w30 = getTimeline30dWindow(timeline);
  return b.endMs > w30.startMs - 2000 && b.startMs < w30.endMs + 2000;
}

function isDrainEventIn7dWindow(ev, timeline) {
  const b = getDrainEventBounds(ev);
  if (!b) return false;
  const w7 = getTimeline7dWindow(timeline);
  return b.endMs > w7.startMs - 2000 && b.startMs < w7.endMs + 2000;
}

function isDrainEventInTimelineWindow(ev, timeline) {
  const b = getDrainEventBounds(ev);
  if (!b || !timeline) return false;
  const wS = parseUtcTimestampMs(timeline.window_start);
  const wE = parseUtcTimestampMs(timeline.window_end);
  if (Number.isNaN(wS) || Number.isNaN(wE)) return false;
  return b.startMs >= wS - 2000 && b.endMs > wS - 2000 && b.startMs < wE + 2000;
}

function matchDrainEventToTimeline(ev, intervals, tolMs = 2000) {
  const mainIndices = [];
  const prefixIndices = [];
  const b = getDrainEventBounds(ev);
  if (!b || !Array.isArray(intervals) || !intervals.length) {
    return { mainIndices, prefixIndices };
  }
  const mainSet = new Set();
  intervals.forEach((iv, idx) => {
    if (!iv || iv.category === 'driving' || iv.category === 'charging') return;
    const ivS = parseUtcTimestampMs(iv.start);
    const ivE = parseUtcTimestampMs(iv.end);
    if (Number.isNaN(ivS) || Number.isNaN(ivE) || ivE <= ivS) return;
    const overlap = Math.min(ivE, b.endMs) - Math.max(ivS, b.startMs);
    const minReq = (ivE - ivS <= tolMs || b.endMs - b.startMs <= tolMs) ? 0 : tolMs;
    if (overlap > minReq) {
      mainIndices.push(idx);
      mainSet.add(idx);
    }
  });
  // Fallback for ultra-short boundary jitter if no main segment matched
  if (!mainIndices.length) {
    intervals.forEach((iv, idx) => {
      if (!iv || iv.category === 'driving' || iv.category === 'charging') return;
      const ivS = parseUtcTimestampMs(iv.start);
      const ivE = parseUtcTimestampMs(iv.end);
      if (Number.isNaN(ivS) || Number.isNaN(ivE) || ivE <= ivS) return;
      const overlap = Math.min(ivE, b.endMs) - Math.max(ivS, b.startMs);
      if (overlap >= -tolMs) {
        mainIndices.push(idx);
        mainSet.add(idx);
      }
    });
  }
  if (b.prefixStartMs != null && b.prefixEndMs != null) {
    intervals.forEach((iv, idx) => {
      if (mainSet.has(idx)) return;
      if (!iv || iv.category === 'driving' || iv.category === 'charging') return;
      const ivS = parseUtcTimestampMs(iv.start);
      const ivE = parseUtcTimestampMs(iv.end);
      if (Number.isNaN(ivS) || Number.isNaN(ivE) || ivE <= ivS) return;
      const overlap = Math.min(ivE, b.prefixEndMs) - Math.max(ivS, b.prefixStartMs);
      const minReq = (ivE - ivS <= tolMs || b.prefixEndMs - b.prefixStartMs <= tolMs) ? 0 : tolMs;
      if (overlap > minReq) {
        prefixIndices.push(idx);
      }
    });
  }
  return { mainIndices, prefixIndices };
}

function findDrainEventForInterval(iv, events, tolMs = 2000) {
  if (!iv || iv.category === 'driving' || iv.category === 'charging' || !Array.isArray(events) || !events.length) {
    return null;
  }
  const ivS = parseUtcTimestampMs(iv.start);
  const ivE = parseUtcTimestampMs(iv.end);
  if (Number.isNaN(ivS) || Number.isNaN(ivE) || ivE <= ivS) return null;

  let bestMain = null;
  let bestPrefix = null;
  events.forEach((ev) => {
    const b = getDrainEventBounds(ev);
    if (!b) return;
    const mainOverlap = Math.min(ivE, b.endMs) - Math.max(ivS, b.startMs);
    const mainReq = (ivE - ivS <= tolMs || b.endMs - b.startMs <= tolMs) ? 0 : tolMs;
    if (mainOverlap > mainReq) {
      if (!bestMain || mainOverlap > bestMain.overlapMs) {
        bestMain = { event: ev, key: getDrainEventKey(ev), role: 'main', overlapMs: mainOverlap };
      }
      return;
    }
    if (b.prefixStartMs != null && b.prefixEndMs != null) {
      const pOverlap = Math.min(ivE, b.prefixEndMs) - Math.max(ivS, b.prefixStartMs);
      const pReq = (ivE - ivS <= tolMs || b.prefixEndMs - b.prefixStartMs <= tolMs) ? 0 : tolMs;
      if (pOverlap > pReq) {
        if (!bestPrefix || pOverlap > bestPrefix.overlapMs) {
          bestPrefix = { event: ev, key: getDrainEventKey(ev), role: 'prefix', overlapMs: pOverlap };
        }
      }
    }
  });
  return bestMain || bestPrefix;
}

function findDrainEventByKey(key) {
  if (!key) return null;
  const events = Array.isArray(STATE.lastParkedDrain?.events) ? STATE.lastParkedDrain.events : [];
  return events.find((ev) => getDrainEventKey(ev) === key) || null;
}

function fmtDrainMagnitudeShort(ev) {
  if (!ev) return '';
  if (ev.breakdown_cause === 'cold_lock' && Number(ev.cold_lock_pct || 0) > 0) {
    return `暂扣 ${ev.cold_lock_pct}%`;
  }
  const dp = Math.max(0, Number(ev.drain_pct || 0));
  if (dp > 0) {
    const kwh = ev.approx_kwh != null ? ` · ${fmtNum(ev.approx_kwh, 2)}度` : '';
    return `-${dp}%${kwh}`;
  }
  if (ev.drain_km != null && Number(ev.drain_km) > 0) {
    return `-${fmtNum(ev.drain_km, 1)} km`;
  }
  return '0%';
}

function filterDrainEventsByCause(events, causeKey) {
  if (!Array.isArray(events)) return [];
  if (!causeKey) return events;
  if (causeKey === 'cold_lock') {
    return events.filter((ev) => ev.breakdown_cause === 'cold_lock' || Number(ev.cold_lock_pct || 0) > 0);
  }
  return events.filter((ev) => (ev.breakdown_cause || 'sleep_baseline') === causeKey);
}

function renderAuditTimelineContent(bodyEl, timeline) {
  if (!bodyEl) return;
  if (!timeline) {
    bodyEl.innerHTML = '<div class="empty-state">暂无状态与唤醒时间轴数据</div>';
    return;
  }
  const meta = getAuditCategoryMeta(STATE.theme);
  const intervals = Array.isArray(timeline.intervals) ? timeline.intervals : [];
  const summary = timeline.summary || {};
  const byCat = summary.by_category || {};
  const allDrainEvents = Array.isArray(STATE.lastParkedDrain?.events) ? STATE.lastParkedDrain.events : [];

  if (STATE.auditTimelineSelectedIdx != null && STATE.auditTimelineSelectedIdx >= intervals.length) {
    STATE.auditTimelineSelectedIdx = null;
  }

  // Compute linked drain event or park-thaw release match if active
  let linkedEvent = null;
  let linkedParkRange = null;
  let linkedMatch = { mainIndices: [], prefixIndices: [] };
  if (STATE.auditLinkedDrainKey) {
    linkedEvent = findDrainEventByKey(STATE.auditLinkedDrainKey);
    if (linkedEvent) {
      linkedMatch = matchDrainEventToTimeline(linkedEvent, intervals);
    } else {
      STATE.auditLinkedDrainKey = null;
    }
  } else if (STATE.auditLinkedParkRange) {
    linkedParkRange = STATE.auditLinkedParkRange;
    const prS = Number(linkedParkRange.startMs);
    const prE = Number(linkedParkRange.endMs);
    if (!Number.isNaN(prS) && !Number.isNaN(prE) && prE > prS) {
      intervals.forEach((iv, idx) => {
        if (!iv || iv.category === 'driving' || iv.category === 'charging') return;
        const ivS = parseUtcTimestampMs(iv.start);
        const ivE = parseUtcTimestampMs(iv.end);
        if (Number.isNaN(ivS) || Number.isNaN(ivE) || ivE <= ivS) return;
        const ov = Math.min(ivE, prE) - Math.max(ivS, prS);
        if (ov > 2000) linkedMatch.mainIndices.push(idx);
      });
    }
  }
  const mainMatchSet = new Set(linkedMatch.mainIndices);
  const prefixMatchSet = new Set(linkedMatch.prefixIndices);
  const hasGroupHighlight = Boolean((linkedEvent || linkedParkRange) && (mainMatchSet.size > 0 || prefixMatchSet.size > 0));

  const winStartMs = parseUtcTimestampMs(timeline.window_start);
  const winEndMs = parseUtcTimestampMs(timeline.window_end);
  const spanMs = Math.max(1, (Number.isNaN(winEndMs) ? Date.now() : winEndMs) - (Number.isNaN(winStartMs) ? Date.now() - 86400000 : winStartMs));

  const sorted = intervals
    .map((iv, idx) => ({ ...iv, _idx: idx }))
    .sort((a, b) => (meta[a.category]?.priority || 0) - (meta[b.category]?.priority || 0));

  const segBoundsByIdx = {};
  const rectsHtml = sorted
    .map((iv) => {
      const sMs = parseUtcTimestampMs(iv.start);
      const eMs = parseUtcTimestampMs(iv.end);
      if (Number.isNaN(sMs) || Number.isNaN(eMs)) return '';
      const x0 = Math.max(0, Math.min(1000, ((sMs - winStartMs) / spanMs) * 1000));
      const x1 = Math.max(x0, Math.min(1000, ((eMs - winStartMs) / spanMs) * 1000));
      const minW = iv.category === 'external_wake' ? 5 : (iv.category === 'preheat_prep' ? 4 : 2.5);
      const w = Math.max(minW, x1 - x0);
      const x = Math.min(1000 - w, x0);
      segBoundsByIdx[iv._idx] = { x, x1: x + w };
      const fill = meta[iv.category]?.color || '#8e8e93';
      const y = iv.category === 'external_wake' ? 2 : (iv.category === 'preheat_prep' ? 4 : 6);
      const h = iv.category === 'external_wake' ? 40 : (iv.category === 'preheat_prep' ? 36 : 32);
      const activeCls = STATE.auditTimelineSelectedIdx === iv._idx ? ' active' : '';
      let linkCls = '';
      if (hasGroupHighlight) {
        if (mainMatchSet.has(iv._idx)) linkCls = ' linked-main';
        else if (prefixMatchSet.has(iv._idx)) linkCls = ' linked-prefix';
        else linkCls = ' dimmed';
      }
      return `<rect class="audit-seg${activeCls}${linkCls}" data-iv-idx="${iv._idx}" x="${x.toFixed(2)}" y="${y}" width="${w.toFixed(2)}" height="${h}" rx="2" fill="${fill}" />`;
    })
    .join('');

  // Top indicator bands when a drain event is group-highlighted
  let linkBandsHtml = '';
  if (hasGroupHighlight) {
    const computeBand = (indices, cls) => {
      let minX = Infinity;
      let maxX = -Infinity;
      indices.forEach((idx) => {
        const sb = segBoundsByIdx[idx];
        if (!sb) return;
        if (sb.x < minX) minX = sb.x;
        if (sb.x1 > maxX) maxX = sb.x1;
      });
      if (!Number.isFinite(minX) || !Number.isFinite(maxX)) return '';
      const bw = Math.max(4, maxX - minX);
      return `<rect class="${cls}" x="${minX.toFixed(2)}" y="0.5" width="${bw.toFixed(2)}" height="3.5" rx="1.5" />`;
    };
    linkBandsHtml = computeBand(linkedMatch.prefixIndices, 'audit-link-band-prefix')
      + computeBand(linkedMatch.mainIndices, 'audit-link-band-main');
  }

  const axisStart = timeline.window_start ? new Date(timeline.window_start).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '';
  const axisMid = !Number.isNaN(winStartMs) ? new Date(winStartMs + spanMs / 2).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '';
  const axisEnd = timeline.window_end ? new Date(timeline.window_end).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : '现在';

  const catOrder = ['offline', 'asleep', 'driving', 'charging', 'sentry_mode', 'online', 'ota_update', 'short_move', 'preheat_prep', 'app_or_external_wake', 'external_wake'];
  const legendHtml = catOrder
    .map((key) => {
      const m = meta[key];
      const item = byCat[key];
      const isWakeOverlay = key === 'external_wake' || key === 'app_or_external_wake' || key === 'preheat_prep' || key === 'short_move';
      const isZero = isWakeOverlay ? !(item && item.count) : !(item && Number(item.minutes || 0) > 0);
      const ratioStr = isWakeOverlay
        ? (item && item.count ? `${item.count} 次 (${fmtDuration(item.minutes)})` : '0 次')
        : (item ? `${fmtNum(item.ratio_pct, 1)}% (${fmtDuration(item.minutes)})` : '0%');
      return `<span class="audit-legend-item ${isZero ? 'audit-legend-zero' : ''}"><span class="audit-swatch" style="background:${m.color};"></span>${escapeHtml(m.label)}：<strong>${escapeHtml(ratioStr)}</strong>${tipIcon(m.hint || m.label)}</span>`;
    })
    .join('');

  // Build reverse-chronological detail rows (optionally filtered to linked segments only)
  const linkedTotalCount = mainMatchSet.size + prefixMatchSet.size;
  const isLinkedFilterActive = Boolean(hasGroupHighlight && STATE.auditTimelineLinkedFilterOnly && linkedTotalCount > 0);
  const detailSource = intervals
    .map((iv, idx) => ({ iv, idx }))
    .reverse()
    .filter(({ idx }) => !isLinkedFilterActive || mainMatchSet.has(idx) || prefixMatchSet.has(idx));

  const detailRowsHtml = detailSource
    .map(({ iv, idx }) => {
      const catColor = meta[iv.category]?.color || '#8e8e93';
      const catLabel = iv.label || meta[iv.category]?.label || iv.category;
      const isExt = iv.category === 'external_wake';
      const isPrep = iv.category === 'preheat_prep';
      const bDeltaRaw = iv.battery_delta != null
        ? Number(iv.battery_delta)
        : (iv.start_battery_level != null && iv.end_battery_level != null ? Number(iv.end_battery_level) - Number(iv.start_battery_level) : null);
      const uDeltaRaw = iv.usable_delta != null
        ? Number(iv.usable_delta)
        : (iv.start_usable_battery_level != null && iv.end_usable_battery_level != null ? Number(iv.end_usable_battery_level) - Number(iv.start_usable_battery_level) : null);
      const isPureColdLock = iv.category !== 'driving' && iv.category !== 'charging'
        && bDeltaRaw !== null && bDeltaRaw === 0
        && uDeltaRaw !== null && uDeltaRaw < 0;
      const hasSocDiff = isPureColdLock || (
        iv.start_battery_level != null && iv.start_usable_battery_level != null && iv.start_battery_level !== iv.start_usable_battery_level
      ) || (
        iv.end_battery_level != null && iv.end_usable_battery_level != null && iv.end_battery_level !== iv.end_usable_battery_level
      );
      const rawDetailTrim = String(iv.detail || '').trim();
      let reasonHtml;
      if (isPureColdLock && /^状态:\s*(offline|asleep)$/i.test(rawDetailTrim)) {
        reasonHtml = `${escapeHtml(rawDetailTrim)} · <span class="audit-tl-cold-lock-note">低温锁电暂扣（表显未掉，回温释放）</span>`;
      } else if (rawDetailTrim) {
        reasonHtml = escapeHtml(rawDetailTrim);
      } else {
        reasonHtml = '<span class="audit-tl-muted">--</span>';
      }
      const activeCls = STATE.auditTimelineSelectedIdx === idx ? ' active' : '';
      const extCls = isExt ? ' is-external-row' : (isPrep ? ' is-preheat-row' : (isPureColdLock ? ' is-cold-lock-row' : ''));
      let linkCls = '';
      let linkTag = '';
      if (hasGroupHighlight) {
        if (mainMatchSet.has(idx)) {
          linkCls = ' linked-main';
          linkTag = linkedParkRange
            ? '<span class="audit-tl-link-badge is-thaw">回温区间</span>'
            : '<span class="audit-tl-link-badge is-main">主区间</span>';
        } else if (prefixMatchSet.has(idx)) {
          linkCls = ' linked-prefix';
          linkTag = '<span class="audit-tl-link-badge is-prefix">前置静置</span>';
        }
      }
      const tlParkMeta = (iv.category !== 'driving' && (iv.park_location || iv.prev_drive_id))
        ? `<div class="park-meta-row">
            ${iv.park_location ? `<span class="park-loc-chip" title="${escapeHtml(iv.park_location_full || iv.park_location)}">📍 ${escapeHtml(iv.park_location)}</span>` : ''}
            ${iv.prev_drive_id ? `<button type="button" class="park-drv-link-btn js-park-drive-link" data-drive-id="${iv.prev_drive_id}" title="查看入场行程：${escapeHtml(iv.prev_drive_label || '')}">来源行程 ↗</button>` : ''}
          </div>`
        : '';
      return `
        <tr class="audit-tl-row${activeCls}${extCls}${linkCls}" data-iv-idx="${idx}" tabindex="0">
          <td class="audit-tl-col-time audit-tl-mono">${escapeHtml(fmtTimelineTimePair(iv))}${linkTag}</td>
          <td class="audit-tl-col-state">
            <span class="audit-tl-state-pill">
              <span class="audit-swatch" style="background:${catColor};"></span>
              <span>${escapeHtml(catLabel)}</span>
            </span>
          </td>
          <td class="audit-tl-col-dur audit-tl-mono">${escapeHtml(fmtTimelineDuration(iv))}</td>
          <td class="audit-tl-col-soc">${fmtTimelineSocCell(iv.start_battery_level, iv.end_battery_level, iv.battery_delta, false, false)}</td>
          <td class="audit-tl-col-soc">${fmtTimelineSocCell(iv.start_usable_battery_level, iv.end_usable_battery_level, iv.usable_delta, hasSocDiff, isPureColdLock)}</td>
          <td class="audit-tl-col-range">${fmtTimelineRangeDeltaCell(iv, isPureColdLock)}</td>
          <td class="audit-tl-col-reason">${reasonHtml}${tlParkMeta}</td>
        </tr>
      `;
    })
    .join('');

  const isOpen = Boolean(STATE.auditTimelineTableOpen);
  const detailsSectionHtml = intervals.length ? `
    <div class="audit-tl-details-wrap">
      <button type="button" class="audit-tl-toggle-btn${isOpen ? ' open' : ''}" id="audit-tl-table-toggle" aria-expanded="${isOpen ? 'true' : 'false'}" aria-controls="audit-tl-table-panel">
        <span class="audit-tl-toggle-left">
          <span class="audit-tl-chevron" aria-hidden="true">▸</span>
          <span class="audit-tl-toggle-text">${isOpen ? '收起状态时间轴明细' : '展开状态时间轴明细'}（${isLinkedFilterActive ? `当前显示关联 ${detailSource.length} 段 / 共 ${intervals.length} 段` : `共 ${intervals.length} 段`}）</span>
        </span>
        <span class="audit-tl-toggle-hint">${isOpen ? (isLinkedFilterActive ? '已聚焦关联区间 · 完整展开不截断' : '按时间倒序 · 点击行联动上方色条') : '点击展开逐段核对'}</span>
      </button>
      <div class="audit-tl-panel${isOpen ? ' open' : ''}" id="audit-tl-table-panel">
        <div class="audit-tl-panel-inner">
          <div class="audit-tl-table-wrap${isLinkedFilterActive ? ' is-linked-expanded' : ''}">
            <table class="data-table audit-tl-table">
              <thead>
                <tr>
                  <th>起止时间</th>
                  <th>状态</th>
                  <th>持续时长</th>
                  <th>表显 SOC</th>
                  <th>可用 SOC</th>
                  <th>表显续航变化</th>
                  <th>原因 / 备注</th>
                </tr>
              </thead>
              <tbody>${detailRowsHtml}</tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  ` : '';

  bodyEl.innerHTML = `
    <div class="audit-timeline-bar">
      ${intervals.length ? `
        <svg class="audit-timeline-svg" viewBox="0 0 1000 44" preserveAspectRatio="none" role="img" aria-label="车辆状态与唤醒时间轴">
          ${rectsHtml}
          ${linkBandsHtml}
        </svg>
        <div class="audit-timeline-axis">
          <span>${escapeHtml(axisStart)}</span>
          <span>${escapeHtml(axisMid)}</span>
          <span>${escapeHtml(axisEnd)}</span>
        </div>
      ` : '<div class="empty-state" style="padding:18px;">当前时间窗口内暂无状态或唤醒记录</div>'}
    </div>
    <div id="audit-timeline-tooltip" class="audit-tooltip-bar">
      <span style="color:var(--text-secondary);">将鼠标悬停或点击上方时间轴色块，可查看起止时间、时长、电量变化与原因明细</span>
    </div>
    <div class="audit-legend">
      ${legendHtml}
    </div>
    ${detailsSectionHtml}
  `;

  const tipEl = bodyEl.querySelector('#audit-timeline-tooltip');
  const toggleBtn = bodyEl.querySelector('#audit-tl-table-toggle');
  const panelEl = bodyEl.querySelector('#audit-tl-table-panel');
  const toggleTextEl = bodyEl.querySelector('.audit-tl-toggle-text');
  const toggleHintEl = bodyEl.querySelector('.audit-tl-toggle-hint');

  const bindLinkedSummaryActions = () => {
    tipEl?.querySelector('#audit-tl-clear-link-btn')?.addEventListener('click', () => {
      STATE.auditLinkedDrainKey = null;
      STATE.auditLinkedParkRange = null;
      STATE.auditTimelineLinkedFilterOnly = true;
      document.querySelectorAll('.drain-row-selected').forEach((el) => el.classList.remove('drain-row-selected'));
      renderAuditTimelineContent(bodyEl, timeline);
    });
    tipEl?.querySelector('#audit-tl-return-drain-btn')?.addEventListener('click', () => {
      if (linkedEvent) {
        jumpToDrainEventRow(getDrainEventKey(linkedEvent));
      }
    });
    tipEl?.querySelectorAll('[data-link-view-mode]').forEach((btn) => {
      btn.addEventListener('click', () => {
        STATE.auditTimelineLinkedFilterOnly = btn.dataset.linkViewMode === 'linked';
        renderAuditTimelineContent(bodyEl, timeline);
      });
    });
  };

  const renderLinkedDrainSummary = () => {
    if ((!linkedEvent && !linkedParkRange) || !tipEl) return;
    tipEl.classList.remove('external-highlight');
    tipEl.classList.add('linked-highlight');
    const viewToggleHtml = linkedTotalCount > 0 ? `
      <div class="audit-link-view-toggle" role="group" aria-label="时间轴明细筛选">
        <button type="button" data-link-view-mode="linked" class="audit-link-toggle-btn${STATE.auditTimelineLinkedFilterOnly ? ' active' : ''}">仅看关联区间 (${linkedTotalCount}段)</button>
        <button type="button" data-link-view-mode="all" class="audit-link-toggle-btn${!STATE.auditTimelineLinkedFilterOnly ? ' active' : ''}">查看全部 (${intervals.length}段)</button>
      </div>
    ` : '';
    if (!linkedEvent && linkedParkRange) {
      const matchInfo = mainMatchSet.size > 0
        ? `匹配区间 ${mainMatchSet.size} 段`
        : '当前时间轴窗口内无重叠分段';
      tipEl.innerHTML = `
        <div class="audit-tip-main">
          <span class="audit-link-pill-label" style="background:rgba(6,182,212,0.16);color:#0891B2;">低温回温追踪</span>
          <span><strong>${escapeHtml(linkedParkRange.label || '停放/预热回温')}</strong></span>
          <span class="audit-tl-muted">（${escapeHtml(matchInfo)}）</span>
        </div>
        <div class="audit-tip-actions">
          ${viewToggleHtml}
          <button type="button" id="audit-tl-clear-link-btn" class="audit-link-action-btn is-subtle">清除联动</button>
        </div>
      `;
      bindLinkedSummaryActions();
      return;
    }
    const causeCfg = DRAIN_CAUSE_BY_KEY[linkedEvent.breakdown_cause] || { label: linkedEvent.breakdown_label || linkedEvent.breakdown_cause, color: '#64748B' };
    const startStr = (linkedEvent.start_date_local || '').slice(5, 16);
    const endStr = (linkedEvent.end_date_local || '').slice(5, 16);
    const magStr = fmtDrainMagnitudeShort(linkedEvent);
    const prefixNote = prefixMatchSet.size > 0 ? ` + 前置静置 ${prefixMatchSet.size} 段` : '';
    const matchInfo = mainMatchSet.size > 0 || prefixMatchSet.size > 0
      ? `匹配主区间 ${mainMatchSet.size} 段${prefixNote}`
      : '当前时间轴窗口内无重叠分段';
    tipEl.innerHTML = `
      <div class="audit-tip-main">
        <span class="audit-link-pill-label">当前对照掉电</span>
        <span class="badge" style="background:${causeCfg.color}20;color:${causeCfg.color};border:1px solid ${causeCfg.color}40;">${escapeHtml(causeCfg.label)}</span>
        <span><strong>${escapeHtml(startStr)} → ${escapeHtml(endStr)}</strong></span>
        <span>幅度：<strong>${escapeHtml(magStr)}</strong></span>
        <span class="audit-tl-muted">（${escapeHtml(matchInfo)}）</span>
      </div>
      <div class="audit-tip-actions">
        ${viewToggleHtml}
        <button type="button" id="audit-tl-return-drain-btn" class="audit-link-action-btn">↩ 返回该条明细</button>
        <button type="button" id="audit-tl-clear-link-btn" class="audit-link-action-btn is-subtle">清除联动</button>
      </div>
    `;
    bindLinkedSummaryActions();
  };

  const showDetail = (idx, opts = {}) => {
    const iv = intervals[idx];
    if (!iv || !tipEl) return;
    if (opts.select !== false) {
      STATE.auditTimelineSelectedIdx = idx;
    }
    bodyEl.querySelectorAll('.audit-seg.active').forEach((el) => el.classList.remove('active'));
    const segEl = bodyEl.querySelector(`.audit-seg[data-iv-idx="${idx}"]`);
    if (segEl) segEl.classList.add('active');

    bodyEl.querySelectorAll('.audit-tl-row.active').forEach((el) => el.classList.remove('active'));
    const rowEl = bodyEl.querySelector(`.audit-tl-row[data-iv-idx="${idx}"]`);
    if (rowEl) {
      rowEl.classList.add('active');
      if (opts.scrollRow && STATE.auditTimelineTableOpen) {
        rowEl.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      }
    }

    const isExt = iv.category === 'external_wake';
    tipEl.classList.toggle('external-highlight', isExt);
    tipEl.classList.remove('linked-highlight');
    const socParts = [];
    if (iv.start_battery_level != null && iv.end_battery_level != null) {
      const dStr = iv.battery_delta != null ? `（${iv.battery_delta > 0 ? '+' : ''}${iv.battery_delta}%）` : '';
      socParts.push(`表显 ${iv.start_battery_level}%→${iv.end_battery_level}%${dStr}`);
    } else if (iv.battery_delta != null) {
      socParts.push(`表显 ${iv.battery_delta > 0 ? '+' : ''}${iv.battery_delta}%`);
    }
    if (iv.start_usable_battery_level != null && iv.end_usable_battery_level != null) {
      const uStr = iv.usable_delta != null ? `（${iv.usable_delta > 0 ? '+' : ''}${iv.usable_delta}%）` : '';
      socParts.push(`可用 ${iv.start_usable_battery_level}%→${iv.end_usable_battery_level}%${uStr}`);
    } else if (iv.usable_delta != null) {
      socParts.push(`可用 ${iv.usable_delta > 0 ? '+' : ''}${iv.usable_delta}%`);
    }
    const socStr = socParts.length ? socParts.join(' / ') : '无变化';
    const rangePart = iv.range_delta != null
      ? `<span>续航变化：<strong>${escapeHtml(iv.range_delta > 0 ? `+${fmtNum(iv.range_delta, 1)}` : fmtNum(iv.range_delta, 1))} km</strong></span>`
      : '';
    const catColor = meta[iv.category]?.color || '#8e8e93';

    // Reverse lookup: find linked drain event for this timeline segment (skip driving/charging)
    const drainHit = findDrainEventForInterval(iv, allDrainEvents);
    let capsuleHtml = '';
    if (drainHit) {
      const dEv = drainHit.event;
      const dCfg = DRAIN_CAUSE_BY_KEY[dEv.breakdown_cause] || { label: dEv.breakdown_label || dEv.breakdown_cause, color: '#64748B' };
      const dMag = fmtDrainMagnitudeShort(dEv);
      const capText = drainHit.role === 'prefix'
        ? `属前置静置 · 关联掉电：${dCfg.label} ${dMag} ↗`
        : `关联掉电：${dCfg.label} ${dMag} ↗ 定位`;
      capsuleHtml = `
        <div class="audit-tip-actions">
          <button type="button" class="audit-drain-capsule${drainHit.role === 'prefix' ? ' is-prefix' : ''}" data-jump-drain-key="${escapeHtml(drainHit.key)}" style="--capsule-color:${dCfg.color};">
            ${escapeHtml(capText)}
          </button>
        </div>
      `;
    }

    const tipParkPart = iv.category !== 'driving' && iv.park_location
      ? `<span class="park-loc-chip" title="${escapeHtml(iv.park_location_full || iv.park_location)}">📍 ${escapeHtml(iv.park_location)}</span>`
      : '';
    const tipPrevDrvBtn = iv.category !== 'driving' && iv.prev_drive_id
      ? `<button type="button" class="park-drv-link-btn js-park-drive-link" data-drive-id="${iv.prev_drive_id}" title="${escapeHtml(iv.prev_drive_label || '')}">来源行程 ↗</button>`
      : '';

    tipEl.innerHTML = `
      <div class="audit-tip-main">
        <span class="badge" style="background:${catColor}22;color:${catColor};">${escapeHtml(iv.label || meta[iv.category]?.label || iv.category)}</span>
        <span><strong>${escapeHtml(fmtTimelineTimePair(iv))}</strong>（${escapeHtml(fmtTimelineDuration(iv))}）</span>
        <span>SOC 变化：<strong>${escapeHtml(socStr)}</strong></span>
        ${rangePart}
        ${tipParkPart}
        ${iv.detail ? `<span>原因：${escapeHtml(iv.detail)}</span>` : ''}
      </div>
      ${(capsuleHtml || tipPrevDrvBtn) ? `<div class="audit-tip-actions">${tipPrevDrvBtn}${capsuleHtml ? capsuleHtml.replace(/<\/?div[^>]*>/g, '') : ''}</div>` : ''}
    `;

    tipEl.querySelector('[data-jump-drain-key]')?.addEventListener('click', (e) => {
      const key = e.currentTarget.dataset.jumpDrainKey;
      if (key) jumpToDrainEventRow(key);
    });
    tipEl.querySelectorAll('.js-park-drive-link[data-drive-id]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const did = Number(btn.dataset.driveId);
        if (did) jumpToColdLockRelease('drive', did, '', '', '');
      });
    });
  };

  if (STATE.auditTimelineSelectedIdx != null && intervals[STATE.auditTimelineSelectedIdx]) {
    showDetail(STATE.auditTimelineSelectedIdx, { select: false, scrollRow: false });
  } else if (linkedEvent) {
    renderLinkedDrainSummary();
  }

  bodyEl.querySelectorAll('.audit-seg[data-iv-idx]').forEach((seg) => {
    const idx = Number(seg.dataset.ivIdx);
    seg.addEventListener('mouseenter', () => showDetail(idx, { select: false, scrollRow: false }));
    seg.addEventListener('mouseleave', () => {
      if (STATE.auditTimelineSelectedIdx != null && intervals[STATE.auditTimelineSelectedIdx]) {
        showDetail(STATE.auditTimelineSelectedIdx, { select: false, scrollRow: false });
      } else if (linkedEvent) {
        renderLinkedDrainSummary();
      }
    });
    seg.addEventListener('click', () => {
      STATE.auditLinkedDrainKey = null;
      document.querySelectorAll('.audit-seg.linked-main, .audit-seg.linked-prefix, .audit-seg.dimmed').forEach((el) => {
        el.classList.remove('linked-main', 'linked-prefix', 'dimmed');
      });
      bodyEl.querySelectorAll('.audit-link-band-main, .audit-link-band-prefix, .audit-tl-link-badge').forEach((el) => el.remove());
      bodyEl.querySelectorAll('.audit-tl-row.linked-main, .audit-tl-row.linked-prefix').forEach((el) => {
        el.classList.remove('linked-main', 'linked-prefix');
      });
      linkedEvent = null;
      document.querySelectorAll('.drain-row-selected').forEach((el) => el.classList.remove('drain-row-selected'));
      showDetail(idx, { select: true, scrollRow: false });
    });
  });

  bodyEl.querySelectorAll('.audit-tl-row[data-iv-idx]').forEach((row) => {
    const idx = Number(row.dataset.ivIdx);
    const onActivateRow = () => {
      STATE.auditLinkedDrainKey = null;
      document.querySelectorAll('.audit-seg.linked-main, .audit-seg.linked-prefix, .audit-seg.dimmed').forEach((el) => {
        el.classList.remove('linked-main', 'linked-prefix', 'dimmed');
      });
      bodyEl.querySelectorAll('.audit-link-band-main, .audit-link-band-prefix, .audit-tl-link-badge').forEach((el) => el.remove());
      bodyEl.querySelectorAll('.audit-tl-row.linked-main, .audit-tl-row.linked-prefix').forEach((el) => {
        el.classList.remove('linked-main', 'linked-prefix');
      });
      linkedEvent = null;
      document.querySelectorAll('.drain-row-selected').forEach((el) => el.classList.remove('drain-row-selected'));
      showDetail(idx, { select: true, scrollRow: false });
    };
    row.addEventListener('click', onActivateRow);
    row.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        onActivateRow();
      }
    });
  });

  if (toggleBtn && panelEl) {
    toggleBtn.addEventListener('click', () => {
      const nextOpen = !STATE.auditTimelineTableOpen;
      STATE.auditTimelineTableOpen = nextOpen;
      toggleBtn.classList.toggle('open', nextOpen);
      toggleBtn.setAttribute('aria-expanded', nextOpen ? 'true' : 'false');
      panelEl.classList.toggle('open', nextOpen);
      if (toggleTextEl) {
        toggleTextEl.textContent = `${nextOpen ? '收起状态时间轴明细' : '展开状态时间轴明细'}（共 ${intervals.length} 段）`;
      }
      if (toggleHintEl) {
        toggleHintEl.textContent = nextOpen ? '按时间倒序 · 点击行联动上方色条' : '点击展开逐段核对';
      }
      if (nextOpen) {
        const targetRow = STATE.auditTimelineSelectedIdx != null
          ? bodyEl.querySelector(`.audit-tl-row[data-iv-idx="${STATE.auditTimelineSelectedIdx}"]`)
          : (bodyEl.querySelector('.audit-tl-row.linked-main') || bodyEl.querySelector('.audit-tl-row.linked-prefix'));
        if (targetRow) {
          setTimeout(() => targetRow.scrollIntoView({ block: 'nearest', behavior: 'smooth' }), 180);
        }
      }
    });
  }
}

function renderDrainBreakdownCard(drain) {
  const bd = drain?.breakdown || drain?.summary?.breakdown || {};
  const sum = drain?.summary || {};
  const activeDays = drain?.days ?? STATE.drainDays;
  const causes = DRAIN_CAUSE_CONFIG;

  const capKwh = Number(sum.usable_capacity_kwh || 56.38);
  const realSocPct = Number(sum.real_drain_pct ?? sum.total_drain_pct ?? 0);
  const realKwh = Number((realSocPct / 100.0) * capKwh);
  const coldLockPct = Number(sum.cold_lock_total_pct ?? 0);
  const coldLockReleasedPct = Number(sum.cold_lock_released_pct ?? 0);
  const coldLockPendingPct = Math.max(0, Number(sum.cold_lock_pending_pct ?? (coldLockPct - coldLockReleasedPct)));
  const coldLockKwh = Number((coldLockPct / 100.0) * capKwh);
  const coldLockMixedCount = Number(sum.cold_lock_mixed_count ?? 0);

  // Build 100% horizontal stacked bar from the 5 REAL drain causes only
  const realCauses = causes.filter((c) => !c.isColdLock);
  const stackedSegments = realCauses
    .map((c) => {
      const item = bd[c.key] || {};
      const share = Math.max(0, Number(item.share_pct || 0));
      const kwh = Number(item.approx_kwh || 0);
      return { ...c, label: item.label || c.label, share, kwh };
    })
    .filter((s) => s.share > 0);
  const shareTotal = stackedSegments.reduce((acc, s) => acc + s.share, 0);

  const stackedHtml = stackedSegments.length
    ? `
      <div class="drain-stacked-wrap">
        <div class="drain-stacked-bar" role="img" aria-label="真实停放耗电 100% 构成条">
          ${stackedSegments
            .map(
              (s) =>
                `<div class="drain-stacked-seg" data-seg-label="${escapeHtml(s.label)}" data-seg-kwh="${fmtNum(s.kwh, 1)}" data-seg-share="${fmtNum(s.share, 1)}" style="width:${s.share.toFixed(1)}%;background:${s.color};" title="${escapeHtml(s.label)}：${fmtNum(s.kwh, 1)} kWh（度），占 ${fmtNum(s.share, 1)}%"></div>`
            )
            .join('')}
        </div>
        <div class="drain-stacked-meta">
          <span id="drain-stacked-tip" class="drain-stacked-tip">真实耗电构成（共 ${fmtNum(shareTotal, 1)}% · 悬停或点击色段查看详情）</span>
          <span>不含虚线框「低温锁电暂扣（非真实损耗）」</span>
        </div>
      </div>
    `
    : '';

  const cardsHtml = causes
    .map((c) => {
      const item = bd[c.key] || {};
      const pct = Number(item.total_drain_pct || 0);
      const km = Number(item.total_drain_km || 0);
      const kwh = Number(item.approx_kwh || 0);
      const avgPct = Number(item.avg_drain_pct_per_event || 0);
      const count = Number(item.event_count || 0);
      const share = Math.max(0, Math.min(100, Number(item.share_pct || 0)));
      if (c.isColdLock) {
        const displayLockPct = coldLockPct;
        const displayLockKwh = coldLockKwh;
        const lockTotalCount = count + coldLockMixedCount;
        const isClickable = lockTotalCount > 0;
        const isFiltered = STATE.drainCauseFilter === c.key;
        const mixedNote = coldLockMixedCount > 0 ? `（另有 ${coldLockMixedCount} 次与真实耗电并存）` : '';
        const traceSummaryNote = displayLockPct > 0
          ? ` · 累计暂扣 ${fmtNum(displayLockPct, 0)}% / 已确认回温释放 ${fmtNum(coldLockReleasedPct, 0)}%${coldLockPendingPct > 0 ? `（待释放 ${fmtNum(coldLockPendingPct, 0)}%）` : '（全部已还回）'}`
          : '';
        return `
        <div class="drain-cause-card cold-lock${isClickable ? ' is-clickable' : ''}${isFiltered ? ' is-filtered' : ''}"${isClickable ? ` data-cause-filter="${escapeHtml(c.key)}" role="button" tabindex="0" aria-pressed="${isFiltered ? 'true' : 'false'}" title="点击筛选低温锁电暂扣记录（含并存预热行）"` : ''} style="--cause-color:${c.color};">
          <div class="drain-cause-top">
            <span class="drain-cause-title">${escapeHtml(item.label || c.label)}${tipIcon(c.hint)}</span>
            <span class="badge" style="background:${c.color}22;color:${c.color};border:1px solid ${c.color}44;">非真实损耗</span>
          </div>
          <div class="drain-cause-val" style="color:${c.color};">暂扣 ${fmtNum(displayLockPct, 1)}% SOC</div>
          <div class="drain-cause-meta">约 ${fmtNum(displayLockKwh, 1)} kWh（度） · 纯暂扣 ${count} 次${escapeHtml(mixedNote)}${escapeHtml(traceSummaryNote)}${isFiltered ? ' · 已筛选' : ''}</div>
        </div>
        `;
      }
      const isClickable = count > 0;
      const isFiltered = STATE.drainCauseFilter === c.key;
      const valHtml = kwh > 0
        ? `${fmtNum(kwh, 1)} <span class="drain-cause-unit">kWh（度）</span>`
        : `0.0 <span class="drain-cause-unit">kWh（度）</span>`;
      const metaParts = [`${count} 条`];
      if (pct > 0) metaParts.push(`累计 -${fmtNum(pct, 1)}% SOC（均 -${fmtNum(avgPct, 2)}%/条）`);
      if (km > 0) metaParts.push(`表显续航减少 ${fmtNum(km, 1)} km`);
      if (isFiltered) metaParts.push('已筛选');
      return `
        <div class="drain-cause-card${isClickable ? ' is-clickable' : ''}${isFiltered ? ' is-filtered' : ''}"${isClickable ? ` data-cause-filter="${escapeHtml(c.key)}" role="button" tabindex="0" aria-pressed="${isFiltered ? 'true' : 'false'}" title="点击筛选该归因明细"` : ''} style="--cause-color:${c.color};">
          <div class="drain-cause-top">
            <span class="drain-cause-title">${escapeHtml(item.label || c.label)}${tipIcon(c.hint)}</span>
            <span class="badge" style="background:${c.color}20;color:${c.color};border:1px solid ${c.color}40;">占停放耗电 ${fmtNum(share, 1)}%</span>
          </div>
          <div class="drain-cause-val" style="color:${c.color};">${valHtml}</div>
          <div class="drain-cause-meta">${metaParts.join(' · ')}</div>
        </div>
      `;
    })
    .join('');

  const windowLabel = sum.window_label || `共 ${sum.total_events || 0} 条分段`;
  const dayOptions = [
    { val: 30, label: '近 30 天' },
    { val: 90, label: '近 90 天' },
    { val: 365, label: '近 1 年' },
    { val: 0, label: '全部' },
  ];

  return `
    <div class="card">
      <div class="drain-bd-card-header">
        <div class="drain-header-top">
          <h3 class="card-title">停放掉电细粒度归因（6 大来源）</h3>
          <div class="segmented drain-days-toggle" id="drain-days-toggle" role="group" aria-label="停放掉电时间窗口">
            ${dayOptions
              .map(
                (o) =>
                  `<button type="button" data-days="${o.val}" class="${Number(activeDays) === o.val ? 'active' : ''}">${o.label}</button>`
              )
              .join('')}
          </div>
        </div>
        <div class="drain-header-sub">
          <span class="card-subtitle">统计窗口：${escapeHtml(windowLabel)}（按可用容量 ${fmtNum(capKwh, 1)} kWh（度）折算，静置与预热已独立拆账）</span>
          <div class="drain-summary-strip">
            <span class="badge drain-total-pill" style="background:#F59E0B20;color:#F59E0B;border:1px solid #F59E0B40;">停放总耗电 ${fmtNum(realKwh, 1)} kWh（度）（累计 -${fmtNum(realSocPct, 0)}% SOC）</span>
            <span class="badge drain-total-pill" style="background:#06B6D420;color:#06B6D4;border:1px solid #06B6D440;">低温暂扣 ${fmtNum(coldLockKwh, 1)} kWh（度）（累计暂扣 ${fmtNum(coldLockPct, 0)}% / 已还回 ${fmtNum(coldLockReleasedPct, 0)}%）</span>
          </div>
        </div>
      </div>
      ${stackedHtml}
      <div class="drain-breakdown-grid">${cardsHtml}</div>
    </div>
  `;
}

function renderParkedDrainTableCard(drain) {
  const drainSum = drain?.summary || {};
  const capKwh = Number(drainSum.usable_capacity_kwh || 56.38);
  const allEvents = Array.isArray(drain?.events) ? drain.events : [];
  const activeFilter = STATE.drainCauseFilter;
  const filteredEvents = filterDrainEventsByCause(allEvents, activeFilter);
  const autoExpandLimit = filteredEvents.length <= 100 ? filteredEvents.length : 50;
  const visibleLimit = STATE.drainVisibleLimit != null ? Math.max(50, Number(STATE.drainVisibleLimit)) : autoExpandLimit;
  const shownEvents = filteredEvents.slice(0, visibleLimit);
  const remaining = Math.max(0, filteredEvents.length - shownEvents.length);
  const timelineRef = STATE.lastAuditTimeline;

  const fmtDrainDur = (ev) => {
    const h = Number(ev.duration_hours || 0);
    if (h >= 1) return `${fmtNum(h, 1)} 小时`;
    return `${Math.max(1, Number(ev.duration_min || Math.round(h * 60)))} 分钟`;
  };

  // Client-side live reconciliation sums across currently filtered (or all) events
  let sumRealPct = 0;
  let sumRealKwh = 0;
  let sumRealKm = 0;
  let sumLockPct = 0;
  let sumLockKwh = 0;
  filteredEvents.forEach((ev) => {
    const lockP = Number(ev.cold_lock_pct || 0);
    const dk = Number(ev.drain_km || 0);
    if (ev.is_real_loss) {
      const dp = Math.max(0, Number(ev.drain_pct || 0));
      sumRealPct += dp;
      sumRealKwh += ev.approx_kwh != null ? Number(ev.approx_kwh) : (dp / 100.0) * capKwh;
    }
    if (dk > 0) sumRealKm += dk;
    if (lockP > 0) {
      sumLockPct += lockP;
      sumLockKwh += (ev.breakdown_cause === 'cold_lock' && ev.approx_kwh != null)
        ? Number(ev.approx_kwh)
        : (lockP / 100.0) * capKwh;
    }
  });
  const cardRealPct = Number(drainSum.real_drain_pct ?? drainSum.total_drain_pct ?? 0);
  const cardLockPct = Number(drainSum.cold_lock_total_pct ?? 0);
  const cardRealKwh = (cardRealPct / 100.0) * capKwh;
  const isReconciled = !activeFilter && Math.abs(sumRealPct - cardRealPct) < 1e-6 && Math.abs(sumLockPct - cardLockPct) < 1e-6;
  const displayNote = remaining === 0
    ? (activeFilter ? `已筛选展示全部 ${filteredEvents.length} 条` : '已全部展示')
    : `当前展示 ${shownEvents.length} / ${activeFilter ? '筛选' : '总计'} ${filteredEvents.length} 条`;

  const filterCfg = activeFilter ? (DRAIN_CAUSE_BY_KEY[activeFilter] || { label: activeFilter, color: '#3B82F6' }) : null;
  const filterPillHtml = filterCfg
    ? `<button type="button" id="drain-filter-clear-btn" class="drain-filter-pill" style="--pill-color:${filterCfg.color};" title="点击清除归因筛选">已筛选：${escapeHtml(filterCfg.label)} <span aria-hidden="true">×</span></button>`
    : '';

  const drainRows = shownEvents
    .map((ev) => {
      const causeKey = ev.breakdown_cause || 'sleep_baseline';
      const cfg = DRAIN_CAUSE_BY_KEY[causeKey] || { label: ev.breakdown_label || causeKey, color: '#64748B' };
      const coldLockTag = (causeKey !== 'cold_lock' && ev.cold_lock_pct > 0)
        ? ` <span class="badge drain-lock-sub-badge">含低温暂扣 ${fmtNum(ev.cold_lock_pct, 0)}%</span>`
        : '';
      const climateSubBadges = (causeKey === 'climate_precond' && Array.isArray(ev.climate_sub_badges) && ev.climate_sub_badges.length)
        ? ev.climate_sub_badges
            .map((b) => ` <span class="climate-sub-badge">${escapeHtml(b.label || b.key)}</span>`)
            .join('')
        : '';
      const inferredTag = ev.sentry_inferred
        ? '<span class="badge drain-comp-badge drain-inferred-badge" title="历史库缺少 sentry_mode 原始字段，按 170–380W 在线功耗特征回推">历史功率推算</span>'
        : '';
      const segBadge = ev.segment_type === 'preheat'
        ? '<span class="drain-seg-tag">预热段</span>'
        : (ev.segment_type === 'idle' ? '<span class="drain-seg-tag">静置段</span>' : '');

      const filteredWakeCnt = Number(ev.filtered_neutral_wake_count || 0);
      const wakeSuffix = filteredWakeCnt > 0 ? '，含偶发唤醒 0 掉电' : '';
      let splitSubline = '';
      if (ev.filtered_idle_hours != null && Number(ev.filtered_idle_hours) > 0 && ev.parent_start_local) {
        const totalFiltH = Number(ev.filtered_idle_hours);
        const onlH = Number(ev.filtered_online_hours || 0);
        const offH = Number(ev.filtered_deep_sleep_hours || 0);
        const aslH = Number(ev.filtered_asleep_hours || 0);
        const slpH = ev.filtered_sleep_hours != null ? Number(ev.filtered_sleep_hours) : (offH + aslH);
        const showComposite = onlH > 0 && slpH > 0 && (onlH >= (10 / 60) || (totalFiltH > 0 && (onlH / totalFiltH) >= 0.10));
        if (showComposite) {
          const slpWord = offH >= aslH ? '深睡' : '休眠';
          splitSubline = `<div class="phase-split-subline">原 ${escapeHtml((ev.parent_start_local || '').slice(5, 16))} 停放（前置待机 ${fmtNum(onlH, 1)}h + ${slpWord} ${fmtNum(slpH, 1)}h 零掉电已过滤${wakeSuffix}）</div>`;
        } else {
          const fTypeLabel = ev.filtered_idle_type === 'deep_sleep'
            ? '前置深睡'
            : (ev.filtered_idle_type === 'sleep' ? '前置休眠' : '前置静置');
          splitSubline = `<div class="phase-split-subline">原 ${escapeHtml((ev.parent_start_local || '').slice(5, 16))} 停放（${fTypeLabel} ${fmtNum(totalFiltH, 1)}h 零掉电已过滤${wakeSuffix}）</div>`;
        }
      } else if (ev.is_split_child && ev.parent_start_local) {
        splitSubline = `<div class="phase-split-subline">拆分自 ${escapeHtml((ev.parent_start_local || '').slice(5, 16))} 停放</div>`;
      }

      const offPct = ev.offline_ratio_pct != null ? ev.offline_ratio_pct : 0;
      const aslPct = ev.asleep_ratio_pct != null ? ev.asleep_ratio_pct : 0;
      const onlPct = ev.online_ratio_pct != null ? ev.online_ratio_pct : 0;
      const sleepPct = ev.sleep_ratio_pct != null ? ev.sleep_ratio_pct : (offPct + aslPct);

      const kmDisplay = ev.drain_km != null
        ? (ev.drain_km > 0 ? `-${fmtNum(ev.drain_km, 1)} km` : (ev.drain_km < 0 ? `+${fmtNum(Math.abs(ev.drain_km), 1)} km` : '0.0 km'))
        : '--';
      const reboundNote = ev.soc_rebound_pct > 0 ? `（回温 +${ev.soc_rebound_pct}%）` : '';
      const socRangePart = (ev.start_battery_level != null && ev.end_battery_level != null)
        ? `｜SOC ${ev.start_battery_level}% → ${ev.end_battery_level}%${reboundNote}`
        : '';

      const isColdLockRow = causeKey === 'cold_lock' && ev.cold_lock_pct > 0;
      let drainMainHtml;
      let drainSubHtml;
      if (isColdLockRow) {
        const lockKwh = ev.approx_kwh != null ? Number(ev.approx_kwh) : (Number(ev.cold_lock_pct) / 100.0) * capKwh;
        drainMainHtml = `<strong>暂扣 ${ev.cold_lock_pct}% · 约 ${fmtNum(lockKwh, 2)} 度</strong>`;
        const usablePart = (ev.start_usable_battery_level != null && ev.end_usable_battery_level != null)
          ? `可用 SOC ${ev.start_usable_battery_level}% → ${ev.end_usable_battery_level}%`
          : '可用 SOC 暂扣';
        const dispSocPart = (ev.start_battery_level != null && ev.end_battery_level != null)
          ? `｜表显 ${ev.start_battery_level}% → ${ev.end_battery_level}%`
          : '';
        drainSubHtml = `${usablePart}｜表显续航 ${kmDisplay}${dispSocPart}`;
      } else {
        const dp = ev.drain_pct != null ? Math.max(0, Number(ev.drain_pct)) : 0;
        const kwhVal = ev.approx_kwh != null ? Number(ev.approx_kwh) : (dp / 100.0) * capKwh;
        drainMainHtml = dp > 0
          ? `<strong>-${dp}% · 约 ${fmtNum(kwhVal, 2)} 度</strong>`
          : `<strong>0% · 0.00 度</strong>`;
        drainSubHtml = `表显续航 ${kmDisplay}${socRangePart}`;
      }

      const isRangeOnlyMinorDrain = !isColdLockRow && !ev.is_short_recalc
        && (ev.drain_pct == null || Number(ev.drain_pct) === 0)
        && ev.drain_km != null && Number(ev.drain_km) >= 1.0;

      let rateHtml;
      if (isColdLockRow) {
        rateHtml = `<div>含低温暂扣</div><div class="card-subtitle">非真实消耗，回温后释放</div>`;
      } else if (ev.is_short_recalc) {
        rateHtml = `<div class="short-recalc-label">含冷车唤醒重算${tipIcon('短时预热（< 5 分钟）或计算功率超过 12 kW 时，往往叠加冷车唤醒 BMS 电量重算，不按平均功率折算，避免失真。')}</div><div class="card-subtitle">短时波动不折算功率</div>`;
      } else if (isRangeOnlyMinorDrain) {
        const wattsStr = ev.avg_drain_watts != null ? `${fmtNum(ev.avg_drain_watts, 0)} W` : '--';
        const refKwh = ev.range_approx_kwh != null ? Number(ev.range_approx_kwh) : null;
        const refKwhStr = refKwh != null ? `约 ${fmtNum(refKwh, 2)} 度 ` : '';
        rateHtml = `<div>0.00 %/h</div><div class="card-subtitle">续航微降折算 · ${escapeHtml(refKwhStr)}(${escapeHtml(wattsStr)})${tipIcon('整数 SOC 未跳字，但表显续航有小幅下降。该折算值仅作参考，不计入表尾真实耗电总度电。')}</div>`;
      } else {
        const wattsStr = ev.avg_drain_watts != null ? `${fmtNum(ev.avg_drain_watts, 0)} W` : '--';
        rateHtml = `<div>${ev.drain_pct_per_hour != null ? `${fmtNum(ev.drain_pct_per_hour, 2)} %/h` : '--'}</div><div class="card-subtitle">平均 ${escapeHtml(wattsStr)}</div>`;
      }

      // Cold-lock thaw/release closed-loop trace chips (for pure & mixed cold lock rows)
      const lockTrace = ev.cold_lock_pct > 0 ? ev.cold_lock_trace : null;
      if (lockTrace) {
        const traceChips = [];
        const relEvents = Array.isArray(lockTrace.events) ? lockTrace.events : [];
        relEvents.forEach((rel) => {
          const rType = escapeHtml(rel.type || 'park');
          const rId = rel.ref_id != null ? String(rel.ref_id) : '';
          const rStart = escapeHtml(rel.start_time || '');
          const rEnd = escapeHtml(rel.end_time || '');
          const rLabel = escapeHtml(rel.label || '后续活动');
          const rPct = Number(rel.released_pct || 0);
          const jumpTitle = rel.type === 'drive'
            ? '点击跳转至该趟行程详情'
            : (rel.type === 'charge' ? '点击跳转至该次充电详情' : '点击定位上方时间轴对应停放/预热区间');
          traceChips.push(
            `<button type="button" class="cold-lock-trace-chip is-released" data-lock-jump-type="${rType}" data-lock-jump-id="${escapeHtml(rId)}" data-lock-jump-start="${rStart}" data-lock-jump-end="${rEnd}" data-lock-jump-label="${rLabel}" title="${jumpTitle}">✓ 已于 ${rLabel}还回 +${rPct}% ↗</button>`
          );
        });
        const lTotal = Number(lockTrace.locked_pct || ev.cold_lock_pct || 0);
        const lRel = Number(lockTrace.released_pct || 0);
        if (lockTrace.status === 'pending' || (lRel === 0 && lTotal > 0)) {
          traceChips.push(`<span class="cold-lock-trace-chip is-pending">⏳ 待回温释放（已还回 0% / 共 ${lTotal}%）</span>`);
        } else if (lockTrace.status === 'partial' && lRel < lTotal) {
          traceChips.push(`<span class="cold-lock-trace-chip is-partial">⏳ 待回温释放（已还回 ${lRel}% / 共 ${lTotal}%）</span>`);
        }
        if (traceChips.length) {
          rateHtml += `<div class="cold-lock-trace-list">${traceChips.join('')}</div>`;
        }
      }

      const evKey = getDrainEventKey(ev);
      const in30d = isDrainEventIn30dWindow(ev, timelineRef);
      const isSelected = STATE.auditLinkedDrainKey === evKey;
      const rowCls = [
        in30d ? 'drain-row-linkable' : 'drain-row-out-of-range',
        isSelected ? 'drain-row-selected' : '',
      ].filter(Boolean).join(' ');
      const tlChip = in30d
        ? '<span class="drain-tl-chip" title="点击定位到上方休眠/唤醒状态时间轴">时间轴 ↗</span>'
        : '';
      const rowTitleAttr = in30d ? '' : ' title="该记录早于近 30 天时间轴覆盖范围"';

      // Cross-day date range formatting (same day -> HH:MM -> HH:MM; cross day -> MM-DD HH:MM -> MM-DD HH:MM; cross year -> YYYY-MM-DD HH:MM)
      const sLoc = String(ev.start_date_local || '');
      const eLoc = String(ev.end_date_local || '');
      const sDate = sLoc.slice(0, 10);
      const eDate = eLoc.slice(0, 10);
      let timeRangeStr;
      if (sDate && eDate && sDate === eDate) {
        timeRangeStr = `${sLoc.slice(11, 16)} → ${eLoc.slice(11, 16)}`;
      } else if (sDate && eDate && sLoc.slice(0, 4) === eLoc.slice(0, 4)) {
        timeRangeStr = `${sLoc.slice(5, 16)} → ${eLoc.slice(5, 16)}`;
      } else {
        timeRangeStr = `${sLoc.slice(0, 16)} → ${eLoc.slice(0, 16)}`;
      }

      // Secondary composition badges (unified palette)
      const compBadges = Array.isArray(ev.composition_badges) ? ev.composition_badges : [];
      const secondaryPieces = [
        inferredTag,
        climateSubBadges.trim(),
        coldLockTag.trim(),
        ...compBadges.map((cb) => `<span class="badge drain-comp-badge" style="background:${cb.color}1A;color:${cb.color};border:1px solid ${cb.color}38;">${escapeHtml(cb.label)}</span>`),
      ].filter(Boolean);
      const compBadgesHtml = secondaryPieces.length
        ? `<div class="drain-comp-badges-row">${secondaryPieces.join('')}</div>`
        : '';

      // In-place expandable sub-segments (when >= 2 sub-segments or filtered prefix exists)
      const subSegs = Array.isArray(ev.sub_segments) ? ev.sub_segments : [];
      const hasSubPanel = subSegs.length >= 2 || (ev.filtered_idle_hours != null && Number(ev.filtered_idle_hours) > 0 && subSegs.length > 0);
      const isSubOpen = hasSubPanel && STATE.drainExpandedSubKeys instanceof Set && STATE.drainExpandedSubKeys.has(evKey);
      const compToggleBtn = hasSubPanel
        ? `<button type="button" class="drain-comp-toggle${isSubOpen ? ' open' : ''}" data-comp-toggle="${escapeHtml(evKey)}" aria-expanded="${isSubOpen ? 'true' : 'false'}" title="原地展开该次停放内部子分段构成">构成 (${subSegs.length}段) <span class="drain-comp-chevron" aria-hidden="true">▾</span></button>`
        : '';

      const parkLinksBar = (ev.prev_drive || ev.next_drive)
        ? `<div class="drain-sub-links">
            ${ev.prev_drive ? `<button type="button" class="park-drv-link-btn js-park-drive-link" data-drive-id="${ev.prev_drive.id}">入场行程 ↗ (${escapeHtml(ev.prev_drive.end_address || '')} · ${fmtNum(ev.prev_drive.distance_km, 1)} km)</button>` : ''}
            ${ev.next_drive ? `<button type="button" class="park-drv-link-btn js-park-drive-link" data-drive-id="${ev.next_drive.id}">离场行程 ↗ (${fmtNum(ev.next_drive.distance_km, 1)} km)</button>` : ''}
          </div>`
        : '';

      const subRowHtml = (hasSubPanel && isSubOpen) ? `
        <tr class="drain-sub-row" data-sub-for="${escapeHtml(evKey)}">
          <td colspan="6" class="drain-sub-cell">
            <div class="drain-sub-panel">
              <div class="drain-sub-panel-head">
                <span>停放内部构成明细（共 ${subSegs.length} 段，按时间正序）</span>
                <span class="audit-tl-muted">虚线为前置零掉电已过滤段 · 高亮条为真实耗电段</span>
              </div>
              ${parkLinksBar}
              <div class="drain-sub-list">
                ${subSegs.map((ss) => {
                  const ssStart = String(ss.start_local || '');
                  const ssEnd = String(ss.end_local || '');
                  const ssSameDay = ssStart.slice(0, 10) === ssEnd.slice(0, 10);
                  const ssPair = ssSameDay ? `${ssStart.slice(5, 16)} → ${ssEnd.slice(11, 16)}` : `${ssStart.slice(5, 16)} → ${ssEnd.slice(5, 16)}`;
                  const ssDur = fmtTimelineDuration({ start: '', end: '', duration_min: ss.duration_min });
                  const ssSocStr = (ss.start_battery_level != null && ss.end_battery_level != null)
                    ? (ss.battery_delta != null && ss.battery_delta !== 0
                        ? `SOC ${ss.start_battery_level}%→${ss.end_battery_level}% (${ss.battery_delta > 0 ? '+' : ''}${ss.battery_delta}%)`
                        : `SOC ${ss.start_battery_level}%→${ss.end_battery_level}% (0%)`)
                    : '--';
                  const ssRangeNum = ss.range_delta != null ? Number(ss.range_delta) : null;
                  const ssRangeStr = (ssRangeNum != null && Math.abs(ssRangeNum) >= 0.05)
                    ? `${ssRangeNum > 0 ? '+' : ''}${fmtNum(ssRangeNum, 1)} km`
                    : '0.0 km';
                  const ssCls = ss.category === 'app_or_external_wake'
                    ? ' is-app-wake'
                    : (ss.is_filtered ? ' is-filtered' : (ss.is_drain_source ? ' is-drain-source' : ''));
                  const ssColor = ss.category === 'app_or_external_wake'
                    ? 'var(--sem-app-wake)'
                    : (ss.category === 'preheat_prep'
                        ? 'var(--sem-preheat)'
                        : (ss.category === 'online' ? 'var(--sem-online)' : escapeHtml(ss.color || '#64748B')));
                  return `
                    <div class="drain-sub-item${ssCls}" style="--sub-color:${ssColor};">
                      <span class="drain-sub-time audit-tl-mono">${escapeHtml(ssPair)}</span>
                      <span class="drain-sub-state"><span class="audit-swatch" style="background:${ssColor};"></span>${escapeHtml(ss.label || ss.category)}</span>
                      <span class="drain-sub-dur audit-tl-mono">${escapeHtml(ssDur)}</span>
                      <span class="drain-sub-soc audit-tl-mono">${escapeHtml(ssSocStr)} · ${escapeHtml(ssRangeStr)}</span>
                      <span class="drain-sub-detail">${escapeHtml(ss.detail || (ss.is_filtered ? '零掉电已过滤' : ''))}</span>
                    </div>
                  `;
                }).join('')}
              </div>
            </div>
          </td>
        </tr>
      ` : '';

      const parkMetaHtml = (ev.park_location || ev.prev_drive)
        ? `<div class="park-meta-row">
            ${ev.park_location ? `<span class="park-loc-chip" title="${escapeHtml(ev.park_location_full || ev.park_location)}">📍 ${escapeHtml(ev.park_location)}</span>` : ''}
            ${ev.prev_drive ? `<button type="button" class="park-drv-link-btn js-park-drive-link" data-drive-id="${ev.prev_drive.id}" title="点击查看入场行程（${escapeHtml(ev.prev_drive.end_time_local || '')} · ${fmtNum(ev.prev_drive.distance_km, 1)} km）">来源行程 ↗</button>` : ''}
          </div>`
        : '';

      return `
        <tr class="${rowCls}" data-drain-key="${escapeHtml(evKey)}"${rowTitleAttr}${in30d ? ' tabindex="0"' : ''}>
          <td class="drain-col-time">
            <div class="drain-time-top"><strong class="drain-time-main">${escapeHtml((ev.start_date_local || '').slice(0, 16))}</strong>${segBadge}${tlChip}${compToggleBtn}</div>
            <div class="card-subtitle">${escapeHtml(timeRangeStr)} · ${fmtDrainDur(ev)}</div>
            ${parkMetaHtml}
            ${splitSubline}
          </td>
          <td class="drain-col-cause"><div class="drain-cause-stack"><span class="badge drain-cause-badge" style="background:${cfg.color}20;color:${cfg.color};border:1px solid ${cfg.color}40;">${escapeHtml(cfg.label)}</span>${compBadgesHtml}</div></td>
          <td class="drain-col-amount">
            <div class="drain-amount-main">${drainMainHtml}</div>
            <div class="card-subtitle">${escapeHtml(drainSubHtml)}</div>
          </td>
          <td class="drain-col-rate">${rateHtml}</td>
          <td class="drain-col-temp" style="${ev.avg_outside_temp != null ? `color:${getTempColor(ev.avg_outside_temp)};font-weight:600;` : ''}">${ev.avg_outside_temp != null ? `${fmtNum(ev.avg_outside_temp, 1)} °C` : '--'}</td>
          <td class="drain-col-sleep">
            <div>综合休眠 <strong>${fmtNum(sleepPct, 0)}%</strong></div>
            <div class="card-subtitle drain-ratio-line"><span class="drain-ratio-part">离线 ${fmtNum(offPct, 0)}%</span><span class="drain-ratio-sep"> / </span><span class="drain-ratio-part">休眠 ${fmtNum(aslPct, 0)}%</span><span class="drain-ratio-sep"> / </span><span class="drain-ratio-part">在线 ${fmtNum(onlPct, 0)}%</span></div>
          </td>
        </tr>
        ${subRowHtml}
      `;
    })
    .join('');

  const drainMobileCards = shownEvents
    .map((ev) => {
      const causeKey = ev.breakdown_cause || 'sleep_baseline';
      const cfg = DRAIN_CAUSE_BY_KEY[causeKey] || { label: ev.breakdown_label || causeKey, color: '#64748B' };
      const coldLockTag = (causeKey !== 'cold_lock' && ev.cold_lock_pct > 0)
        ? `<span class="badge drain-lock-sub-badge">含低温暂扣 ${fmtNum(ev.cold_lock_pct, 0)}%</span>`
        : '';
      const climateSubBadges = (causeKey === 'climate_precond' && Array.isArray(ev.climate_sub_badges) && ev.climate_sub_badges.length)
        ? ev.climate_sub_badges.map((b) => `<span class="climate-sub-badge">${escapeHtml(b.label || b.key)}</span>`).join('')
        : '';
      const inferredTag = ev.sentry_inferred ? '<span class="badge drain-comp-badge drain-inferred-badge">历史功率推算</span>' : '';
      const segBadge = ev.segment_type === 'preheat'
        ? '<span class="drain-seg-tag">预热段</span>'
        : (ev.segment_type === 'idle' ? '<span class="drain-seg-tag">静置段</span>' : '');
      const compBadges = Array.isArray(ev.composition_badges) ? ev.composition_badges : [];
      const compBadgesHtml = compBadges
        .map((cb) => `<span class="badge drain-comp-badge" style="background:${cb.color}1A;color:${cb.color};border:1px solid ${cb.color}38;">${escapeHtml(cb.label)}</span>`)
        .join('');
      const secondaryTagsHtml = [segBadge, inferredTag, climateSubBadges, coldLockTag, compBadgesHtml].filter(Boolean).join('');

      const sLoc = String(ev.start_date_local || '');
      const eLoc = String(ev.end_date_local || '');
      const sDate = sLoc.slice(0, 10);
      const eDate = eLoc.slice(0, 10);
      const timeRangeStr = (sDate && eDate && sDate === eDate)
        ? `${sLoc.slice(11, 16)} → ${eLoc.slice(11, 16)}`
        : `${sLoc.slice(5, 16)} → ${eLoc.slice(5, 16)}`;

      const evKey = getDrainEventKey(ev);
      const in30d = isDrainEventIn30dWindow(ev, timelineRef);
      const isSelected = STATE.auditLinkedDrainKey === evKey;
      const cardCls = [
        'drain-m-card',
        in30d ? 'drain-row-linkable' : 'drain-row-out-of-range',
        isSelected ? 'drain-row-selected' : '',
      ].filter(Boolean).join(' ');

      const subSegs = Array.isArray(ev.sub_segments) ? ev.sub_segments : [];
      const hasSubPanel = subSegs.length >= 2 || (ev.filtered_idle_hours != null && Number(ev.filtered_idle_hours) > 0 && subSegs.length > 0);
      const isSubOpen = hasSubPanel && STATE.drainExpandedSubKeys instanceof Set && STATE.drainExpandedSubKeys.has(evKey);
      const compToggleBtn = hasSubPanel
        ? `<button type="button" class="drain-comp-toggle${isSubOpen ? ' open' : ''}" data-comp-toggle="${escapeHtml(evKey)}" aria-expanded="${isSubOpen ? 'true' : 'false'}">构成 (${subSegs.length}段) <span class="drain-comp-chevron" aria-hidden="true">▾</span></button>`
        : '';
      const tlChip = in30d ? '<span class="drain-tl-chip">时间轴 ↗</span>' : '';

      const filteredWakeCnt = Number(ev.filtered_neutral_wake_count || 0);
      const wakeSuffix = filteredWakeCnt > 0 ? '，含偶发唤醒 0 掉电' : '';
      let splitSubline = '';
      if (ev.filtered_idle_hours != null && Number(ev.filtered_idle_hours) > 0 && ev.parent_start_local) {
        const totalFiltH = Number(ev.filtered_idle_hours);
        const onlH = Number(ev.filtered_online_hours || 0);
        const offH = Number(ev.filtered_deep_sleep_hours || 0);
        const aslH = Number(ev.filtered_asleep_hours || 0);
        const slpH = ev.filtered_sleep_hours != null ? Number(ev.filtered_sleep_hours) : (offH + aslH);
        if (onlH > 0 && slpH > 0 && (onlH >= (10 / 60) || (onlH / totalFiltH) >= 0.10)) {
          splitSubline = `<div class="drain-m-note">原 ${escapeHtml((ev.parent_start_local || '').slice(5, 16))} 停放（前置待机 ${fmtNum(onlH, 1)}h + ${offH >= aslH ? '深睡' : '休眠'} ${fmtNum(slpH, 1)}h 零掉电已过滤${wakeSuffix}）</div>`;
        } else {
          const fTypeLabel = ev.filtered_idle_type === 'deep_sleep' ? '前置深睡' : (ev.filtered_idle_type === 'sleep' ? '前置休眠' : '前置静置');
          splitSubline = `<div class="drain-m-note">原 ${escapeHtml((ev.parent_start_local || '').slice(5, 16))} 停放（${fTypeLabel} ${fmtNum(totalFiltH, 1)}h 零掉电已过滤${wakeSuffix}）</div>`;
        }
      } else if (ev.is_split_child && ev.parent_start_local) {
        splitSubline = `<div class="drain-m-note">拆分自 ${escapeHtml((ev.parent_start_local || '').slice(5, 16))} 停放</div>`;
      }

      const offPct = ev.offline_ratio_pct != null ? ev.offline_ratio_pct : 0;
      const aslPct = ev.asleep_ratio_pct != null ? ev.asleep_ratio_pct : 0;
      const onlPct = ev.online_ratio_pct != null ? ev.online_ratio_pct : 0;
      const sleepPct = ev.sleep_ratio_pct != null ? ev.sleep_ratio_pct : (offPct + aslPct);
      const kmDisplay = ev.drain_km != null
        ? (ev.drain_km > 0 ? `-${fmtNum(ev.drain_km, 1)} km` : (ev.drain_km < 0 ? `+${fmtNum(Math.abs(ev.drain_km), 1)} km` : '0.0 km'))
        : '--';
      const isColdLockRow = causeKey === 'cold_lock' && ev.cold_lock_pct > 0;
      const dp = ev.drain_pct != null ? Math.max(0, Number(ev.drain_pct)) : 0;
      const kwhVal = ev.approx_kwh != null ? Number(ev.approx_kwh) : (dp / 100.0) * capKwh;
      const amountTxt = isColdLockRow
        ? `暂扣 ${ev.cold_lock_pct}% · 约 ${fmtNum(ev.approx_kwh ?? (ev.cold_lock_pct / 100) * capKwh, 2)} 度`
        : (dp > 0 ? `-${dp}% · 约 ${fmtNum(kwhVal, 2)} 度` : '0% · 0.00 度');
      const rateTxt = isColdLockRow
        ? '非真实消耗'
        : (ev.is_short_recalc ? '含冷车唤醒重算' : (ev.avg_drain_watts != null ? `${fmtNum(ev.drain_pct_per_hour, 2)}%/h · ${fmtNum(ev.avg_drain_watts, 0)}W` : '--'));

      const subPanelHtml = (hasSubPanel && isSubOpen) ? `
        <div class="drain-m-subpanel">
          ${(ev.prev_drive || ev.next_drive) ? `<div class="drain-sub-links">
            ${ev.prev_drive ? `<button type="button" class="park-drv-link-btn js-park-drive-link" data-drive-id="${ev.prev_drive.id}">入场行程 ↗</button>` : ''}
            ${ev.next_drive ? `<button type="button" class="park-drv-link-btn js-park-drive-link" data-drive-id="${ev.next_drive.id}">离场行程 ↗</button>` : ''}
          </div>` : ''}
          ${subSegs.map((ss) => {
            const ssStart = String(ss.start_local || '');
            const ssEnd = String(ss.end_local || '');
            const ssPair = ssStart.slice(0, 10) === ssEnd.slice(0, 10) ? `${ssStart.slice(5, 16)} → ${ssEnd.slice(11, 16)}` : `${ssStart.slice(5, 16)} → ${ssEnd.slice(5, 16)}`;
            const ssDur = fmtTimelineDuration({ start: '', end: '', duration_min: ss.duration_min });
            const ssCls = ss.category === 'app_or_external_wake' ? ' is-app-wake' : (ss.is_filtered ? ' is-filtered' : (ss.is_drain_source ? ' is-drain-source' : ''));
            const ssColor = ss.category === 'app_or_external_wake'
                    ? 'var(--sem-app-wake)'
                    : (ss.category === 'preheat_prep'
                        ? 'var(--sem-preheat)'
                        : (ss.category === 'online' ? 'var(--sem-online)' : escapeHtml(ss.color || '#64748B')));
            return `<div class="drain-sub-item${ssCls}" style="--sub-color:${ssColor};">
              <span class="drain-sub-time audit-tl-mono">${escapeHtml(ssPair)}</span>
              <span class="drain-sub-state"><span class="audit-swatch" style="background:${ssColor};"></span>${escapeHtml(ss.label || ss.category)}</span>
              <span class="drain-sub-dur audit-tl-mono">${escapeHtml(ssDur)}</span>
              <span class="drain-sub-detail">${escapeHtml(ss.detail || (ss.is_filtered ? '零掉电已过滤' : ''))}</span>
            </div>`;
          }).join('')}
        </div>` : '';

      const lockTrace = ev.cold_lock_pct > 0 ? ev.cold_lock_trace : null;
      const traceChipsHtml = (lockTrace && Array.isArray(lockTrace.events) && lockTrace.events.length)
        ? `<div class="cold-lock-trace-list" style="margin-top:4px;">${lockTrace.events.map((rel) => `<button type="button" class="cold-lock-trace-chip is-released" data-lock-jump-type="${escapeHtml(rel.type || 'park')}" data-lock-jump-id="${escapeHtml(rel.ref_id != null ? String(rel.ref_id) : '')}" data-lock-jump-start="${escapeHtml(rel.start_time || '')}" data-lock-jump-end="${escapeHtml(rel.end_time || '')}" data-lock-jump-label="${escapeHtml(rel.label || '')}">✓ 已于 ${escapeHtml(rel.label || '后续')}还回 +${Number(rel.released_pct || 0)}% ↗</button>`).join('')}</div>`
        : '';

      return `
        <div class="${cardCls}" data-drain-key="${escapeHtml(evKey)}"${in30d ? ' tabindex="0"' : ''}>
          <div class="drain-m-layer1">
            <div class="drain-m-time">
              <strong>${escapeHtml(sLoc.slice(0, 16))}</strong>
              <span class="card-subtitle">${escapeHtml(timeRangeStr)} · ${fmtDrainDur(ev)}</span>
            </div>
            <span class="badge drain-cause-badge" style="background:${cfg.color}20;color:${cfg.color};border:1px solid ${cfg.color}40;flex-shrink:0;">${escapeHtml(cfg.label)}</span>
          </div>
          ${secondaryTagsHtml ? `<div class="drain-m-layer2">${secondaryTagsHtml}</div>` : ''}
          <div class="drain-m-layer3">
            ${ev.park_location ? `<span class="park-loc-chip">📍 ${escapeHtml(ev.park_location)}</span>` : ''}
            ${ev.prev_drive ? `<button type="button" class="park-drv-link-btn js-park-drive-link" data-drive-id="${ev.prev_drive.id}">来源行程 ↗</button>` : ''}
            ${tlChip}
            ${compToggleBtn}
          </div>
          ${splitSubline}
          <div class="drain-m-metrics">
            <div>
              <strong>${escapeHtml(amountTxt)}</strong>
              <div class="card-subtitle">续航 ${escapeHtml(kmDisplay)}</div>
            </div>
            <div style="text-align:right;">
              <div>${escapeHtml(rateTxt)}</div>
              <div class="card-subtitle">${ev.avg_outside_temp != null ? `<span style="color:${getTempColor(ev.avg_outside_temp)};font-weight:600;">${fmtNum(ev.avg_outside_temp, 1)}°C</span> · ` : ''}休眠 ${fmtNum(sleepPct, 0)}%</div>
            </div>
          </div>
          ${traceChipsHtml}
          ${subPanelHtml}
        </div>
      `;
    })
    .join('');

  const reconcileBadge = activeFilter
    ? `<span class="drain-filter-foot-note">已按「${escapeHtml(filterCfg?.label || activeFilter)}」动态汇总</span>`
    : (isReconciled
      ? '<span class="drain-reconcile-ok">✓ 与上方 6 卡片 100% 一致</span>'
      : `<span class="drain-reconcile-warn">存在差异（表 -${sumRealPct}% / 卡 -${cardRealPct}%）</span>`);

  return `
    <div class="card">
      <div class="card-header">
        <div>
          <div class="drain-table-title-row">
            <h3 class="card-title">近期停放掉电事件明细</h3>
            ${filterPillHtml}
          </div>
          <span class="card-subtitle">${escapeHtml(drainSum.window_label || '')} · 累计真实掉电 -${cardRealPct}% SOC / 约 ${fmtNum(cardRealKwh, 1)} kWh（度） / 表显续航 -${fmtNum(drainSum.total_drain_km, 1)} km（${escapeHtml(displayNote)}）</span>
        </div>
      </div>
      ${drainRows ? `
        <div class="table-wrap drain-desktop-table-wrap">
          <table class="data-table drain-events-table">
            <thead>
              <tr>
                <th>停放时段</th>
                <th>归因分类</th>
                <th>掉电幅度</th>
                <th>掉电速率 / 功率</th>
                <th>环境气温</th>
                <th>综合休眠占比${tipIcon('综合休眠 = 离线深睡 + 低功耗休眠（越接近 100% 越省电）；三项（离线/休眠/在线）之和恒为 100%。')}</th>
              </tr>
            </thead>
            <tbody>${drainRows}</tbody>
            <tfoot>
              <tr class="drain-tfoot-row">
                <td colspan="6">
                  ${activeFilter ? '当前筛选' : '全量'} <strong>${filteredEvents.length}</strong> 条明细合计：真实耗电 <strong>-${sumRealPct}%</strong>（约 <strong>${fmtNum(sumRealKwh, 2)}</strong> 度）｜表显续航 <strong>-${fmtNum(sumRealKm, 1)} km</strong>｜低温暂扣 <strong>${sumLockPct}%</strong>（约 <strong>${fmtNum(sumLockKwh, 2)}</strong> 度）｜${reconcileBadge}
                </td>
              </tr>
            </tfoot>
          </table>
        </div>
        <div class="drain-mobile-list">
          ${drainMobileCards}
          <div class="drain-m-foot">
            ${activeFilter ? '当前筛选' : '全量'} <strong>${filteredEvents.length}</strong> 条合计：真实耗电 <strong>-${sumRealPct}%</strong>（约 <strong>${fmtNum(sumRealKwh, 2)}</strong> 度）｜低温暂扣 <strong>${sumLockPct}%</strong>｜${reconcileBadge}
          </div>
        </div>
        ${remaining > 0 ? `
          <div class="drain-load-more-wrap">
            <span class="drain-load-more-meta">当前展示 ${shownEvents.length} / ${activeFilter ? '筛选' : '总计'} ${filteredEvents.length} 条</span>
            <button type="button" id="drain-load-more-btn" class="btn btn-secondary btn-sm">展开更多（剩余 ${remaining} 条）</button>
          </div>
        ` : ''}
      ` : '<div class="empty-state">当前筛选条件下暂无停放掉电记录</div>'}
    </div>
  `;
}

function rerenderDrainSections() {
  const bdWrap = document.getElementById('drain-breakdown-section');
  const tblWrap = document.getElementById('drain-table-section');
  if (bdWrap && STATE.lastParkedDrain) {
    bdWrap.innerHTML = renderDrainBreakdownCard(STATE.lastParkedDrain);
    bindDrainDynamicEvents(bdWrap);
  }
  if (tblWrap && STATE.lastParkedDrain) {
    tblWrap.innerHTML = renderParkedDrainTableCard(STATE.lastParkedDrain);
    bindDrainDynamicEvents(tblWrap);
  }
}

async function focusDrainEventOnTimeline(evKey) {
  const ev = findDrainEventByKey(evKey);
  if (!ev) return;
  if (!isDrainEventIn30dWindow(ev, STATE.lastAuditTimeline)) return;

  STATE.auditLinkedDrainKey = evKey;
  STATE.auditLinkedParkRange = null;
  STATE.auditTimelineSelectedIdx = null;
  STATE.auditTimelineLinkedFilterOnly = true;
  STATE.auditTimelineTableOpen = true;

  // Update selected state in drain table
  document.querySelectorAll('.drain-row-selected').forEach((el) => el.classList.remove('drain-row-selected'));
  document.querySelectorAll('.drain-row-linkable[data-drain-key]').forEach((row) => {
    if (row.dataset.drainKey === evKey) row.classList.add('drain-row-selected');
  });

  // Auto-switch 24h -> 7d -> 30d depending on where the event falls
  const inCur = isDrainEventInTimelineWindow(ev, STATE.lastAuditTimeline);
  const targetHours = inCur
    ? STATE.auditHours
    : (isDrainEventIn7dWindow(ev, STATE.lastAuditTimeline) ? 168 : 720);
  if (targetHours !== STATE.auditHours) {
    document.querySelectorAll('#audit-timeline-toggle button').forEach((b) => {
      b.classList.toggle('active', Number(b.dataset.hours) === targetHours);
    });
    await refreshAuditTimelineCard(targetHours, { preserveLink: true });
  } else if (STATE.lastAuditTimeline) {
    renderAuditTimelineContent(document.getElementById('audit-timeline-body'), STATE.lastAuditTimeline);
  }

  // Smooth scroll to timeline card
  const tlCard = document.getElementById('audit-timeline-card');
  if (tlCard) {
    tlCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  // If timeline detail table is open, scroll first matched row inside table wrap only
  if (STATE.auditTimelineTableOpen) {
    const tblWrap = document.querySelector('#audit-timeline-body .audit-tl-table-wrap');
    const firstMatch = document.querySelector('#audit-timeline-body .audit-tl-row.linked-main')
      || document.querySelector('#audit-timeline-body .audit-tl-row.linked-prefix');
    if (tblWrap && firstMatch) {
      setTimeout(() => {
        const offsetTop = firstMatch.offsetTop - tblWrap.clientHeight / 2 + firstMatch.offsetHeight / 2;
        tblWrap.scrollTo({ top: Math.max(0, offsetTop), behavior: 'smooth' });
      }, 220);
    }
  }
}

function jumpToDrainEventRow(evKey) {
  const ev = findDrainEventByKey(evKey);
  if (!ev) return;

  // Clear cause filter if it would hide this row
  const needsFilterReset = STATE.drainCauseFilter && !filterDrainEventsByCause([ev], STATE.drainCauseFilter).length;
  if (needsFilterReset) {
    STATE.drainCauseFilter = null;
  }

  // Ensure row is visible (expand load-more limit if needed)
  const targetList = filterDrainEventsByCause(STATE.lastParkedDrain?.events || [], STATE.drainCauseFilter);
  const idxInList = targetList.findIndex((item) => getDrainEventKey(item) === evKey);
  const currentLimit = STATE.drainVisibleLimit != null
    ? Number(STATE.drainVisibleLimit)
    : (targetList.length <= 100 ? targetList.length : 50);
  const needsExpand = idxInList >= currentLimit;
  if (needsExpand) {
    STATE.drainVisibleLimit = Math.max(currentLimit, Math.ceil((idxInList + 1) / 50) * 50);
  }

  STATE.auditLinkedDrainKey = evKey;
  if (needsFilterReset || needsExpand) {
    rerenderDrainSections();
  }

  // Highlight and flash the matching row
  const allRows = Array.from(document.querySelectorAll('#drain-table-section tr[data-drain-key]'));
  const targetRow = allRows.find((r) => r.dataset.drainKey === evKey);
  if (!targetRow) return;
  document.querySelectorAll('.drain-row-selected').forEach((el) => el.classList.remove('drain-row-selected'));
  targetRow.classList.add('drain-row-selected');
  targetRow.classList.remove('drain-row-flash');
  void targetRow.offsetWidth;
  targetRow.classList.add('drain-row-flash');
  targetRow.scrollIntoView({ behavior: 'smooth', block: 'center' });
}

async function jumpToColdLockRelease(relType, refId, startTime, endTime, label) {
  if (relType === 'drive' && refId) {
    // Open drive detail modal IN-PLACE without switching away from Sleep & Drain view
    openDriveDetailModal(Number(refId), { showLocateBtn: STATE.currentView !== 'drives' });
    return;
  }
  if (relType === 'charge' && refId) {
    // Open charge detail modal IN-PLACE without switching away from Sleep & Drain view
    openChargeDetailModal(Number(refId), { showLocateBtn: STATE.currentView !== 'charging' });
    return;
  }
  if (relType === 'park') {
    const startMs = parseUtcTimestampMs(startTime);
    const endMs = parseUtcTimestampMs(endTime);
    if (Number.isNaN(startMs) || Number.isNaN(endMs)) {
      toast('缺少停放回温时间戳，无法定位时间轴', 'info');
      return;
    }
    const w30 = getTimeline30dWindow(STATE.lastAuditTimeline);
    if (endMs <= w30.startMs - 2000 || startMs >= w30.endMs + 2000) {
      toast('该回温停放段早于近 30 天时间轴覆盖范围', 'info');
      return;
    }
    STATE.auditLinkedDrainKey = null;
    STATE.auditLinkedParkRange = { startMs, endMs, label: label || '停放/预热回温' };
    STATE.auditTimelineSelectedIdx = null;
    STATE.auditTimelineLinkedFilterOnly = true;
    STATE.auditTimelineTableOpen = true;
    document.querySelectorAll('.drain-row-selected').forEach((el) => el.classList.remove('drain-row-selected'));

    const curWs = parseUtcTimestampMs(STATE.lastAuditTimeline?.window_start);
    const curWe = parseUtcTimestampMs(STATE.lastAuditTimeline?.window_end);
    const fitsCur = STATE.lastAuditTimeline && endMs > curWs - 2000 && startMs < curWe + 2000;
    const w7 = getTimeline7dWindow(STATE.lastAuditTimeline);
    const fits7d = endMs > w7.startMs - 2000 && startMs < w7.endMs + 2000;
    const targetHours = fitsCur ? STATE.auditHours : (fits7d ? 168 : 720);
    if (targetHours !== STATE.auditHours) {
      document.querySelectorAll('#audit-timeline-toggle button').forEach((b) => {
        b.classList.toggle('active', Number(b.dataset.hours) === targetHours);
      });
      await refreshAuditTimelineCard(targetHours, { preserveLink: true });
    } else if (STATE.lastAuditTimeline) {
      renderAuditTimelineContent(document.getElementById('audit-timeline-body'), STATE.lastAuditTimeline);
    }
    const tlCard = document.getElementById('audit-timeline-card');
    if (tlCard) {
      tlCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  }
}

function bindDrainDynamicEvents(rootEl) {
  if (!rootEl) return;
  const stackedTipEl = rootEl.querySelector('#drain-stacked-tip');
  rootEl.querySelectorAll('.drain-stacked-seg').forEach((seg) => {
    const updateSegTip = () => {
      if (!stackedTipEl) return;
      rootEl.querySelectorAll('.drain-stacked-seg.active').forEach((el) => el.classList.remove('active'));
      seg.classList.add('active');
      stackedTipEl.innerHTML = `<strong>${escapeHtml(seg.dataset.segLabel || '')}</strong>：${escapeHtml(seg.dataset.segKwh || '0')} kWh（度），占真实停放耗电 <strong>${escapeHtml(seg.dataset.segShare || '0')}%</strong>`;
    };
    seg.addEventListener('mouseenter', updateSegTip);
    seg.addEventListener('click', updateSegTip);
  });

  rootEl.querySelectorAll('.drain-cause-card.is-clickable[data-cause-filter]').forEach((card) => {
    const toggleFilter = () => {
      const key = card.dataset.causeFilter;
      if (!key) return;
      STATE.drainCauseFilter = STATE.drainCauseFilter === key ? null : key;
      STATE.drainVisibleLimit = null;
      rerenderDrainSections();
    };
    card.addEventListener('click', (e) => {
      if (e.target.closest('.tip-icon, .info-tip')) return;
      toggleFilter();
    });
    card.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        toggleFilter();
      }
    });
  });

  rootEl.querySelector('#drain-filter-clear-btn')?.addEventListener('click', () => {
    STATE.drainCauseFilter = null;
    STATE.drainVisibleLimit = null;
    rerenderDrainSections();
  });

  rootEl.querySelector('#drain-days-toggle')?.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-days]');
    if (!btn) return;
    const d = Number(btn.dataset.days);
    if (!Number.isNaN(d) && d !== STATE.drainDays) {
      refreshParkedDrainSection(d);
    }
  });

  rootEl.querySelector('#drain-load-more-btn')?.addEventListener('click', () => {
    STATE.drainVisibleLimit = Number(STATE.drainVisibleLimit || 50) + 50;
    const wrap = document.getElementById('drain-table-section');
    if (wrap && STATE.lastParkedDrain) {
      wrap.innerHTML = renderParkedDrainTableCard(STATE.lastParkedDrain);
      bindDrainDynamicEvents(wrap);
    }
  });

  rootEl.querySelectorAll('.drain-comp-toggle[data-comp-toggle]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const key = btn.dataset.compToggle;
      if (!key) return;
      if (!(STATE.drainExpandedSubKeys instanceof Set)) {
        STATE.drainExpandedSubKeys = new Set();
      }
      if (STATE.drainExpandedSubKeys.has(key)) {
        STATE.drainExpandedSubKeys.delete(key);
      } else {
        STATE.drainExpandedSubKeys.add(key);
      }
      rerenderDrainSections();
    });
  });

  rootEl.querySelectorAll('.js-park-drive-link[data-drive-id]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const did = Number(btn.dataset.driveId);
      if (did) jumpToColdLockRelease('drive', did, '', '', '');
    });
  });

  rootEl.querySelectorAll('.cold-lock-trace-chip[data-lock-jump-type]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const relType = btn.dataset.lockJumpType || '';
      const refId = btn.dataset.lockJumpId ? Number(btn.dataset.lockJumpId) : null;
      const startTime = btn.dataset.lockJumpStart || '';
      const endTime = btn.dataset.lockJumpEnd || '';
      const label = btn.dataset.lockJumpLabel || '';
      jumpToColdLockRelease(relType, refId, startTime, endTime, label);
    });
  });

  rootEl.querySelectorAll('.drain-row-linkable[data-drain-key]').forEach((row) => {
    const onPick = (e) => {
      if (e.target.closest('.tip-icon, .info-tip, button, a')) return;
      const key = row.dataset.drainKey;
      if (key) focusDrainEventOnTimeline(key);
    };
    row.addEventListener('click', onPick);
    row.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        onPick(e);
      }
    });
  });
}

async function refreshParkedDrainSection(days) {
  STATE.drainDays = days;
  STATE.drainVisibleLimit = null;
  STATE.drainCauseFilter = null;
  STATE.auditLinkedDrainKey = null;
  STATE.auditTimelineSelectedIdx = null;
  const bdWrap = document.getElementById('drain-breakdown-section');
  if (bdWrap) {
    bdWrap.querySelectorAll('#drain-days-toggle button').forEach((b) => {
      b.classList.toggle('active', Number(b.dataset.days) === days);
    });
  }
  try {
    const drain = await apiFetch(`/api/drain/parked?days=${days}&limit=0`);
    STATE.lastParkedDrain = drain;
    rerenderDrainSections();
    if (STATE.lastAuditTimeline) {
      renderAuditTimelineContent(document.getElementById('audit-timeline-body'), STATE.lastAuditTimeline);
    }
  } catch (err) {
    if (err.status !== 401) {
      toast(`切换时间窗口失败：${err.message}`, 'error');
    }
  }
}

function fmtDiagCheckMetric(chk) {
  const key = chk.key;
  const val = chk.value;
  const th = chk.threshold;
  if (key === 'sleep_timeout') {
    return {
      valText: `${val ?? '--'} 次`,
      thText: `< ${th ?? 1} 次`,
    };
  }
  if (key === 'low_sleep_ratio') {
    return {
      valText: val != null ? `${fmtNum(val, 1)}%` : '--',
      thText: `≥ ${fmtNum(th ?? 70, 0)}%`,
    };
  }
  if (key === 'external_wake') {
    return {
      valText: `${val ?? '--'} 次`,
      thText: `< ${th ?? 1} 次`,
    };
  }
  if (key === 'high_daily_drain') {
    return {
      valText: val != null ? `${fmtNum(val, 2)}%/天` : '--',
      thText: `≤ ${fmtNum(th ?? 1.5, 1)}%/天`,
    };
  }
  return {
    valText: String(val ?? '--'),
    thText: String(th ?? '--'),
  };
}

function renderDiagnosticsCard(diag) {
  if (!diag) {
    return '<div class="card"><div class="card-header"><h3 class="card-title">掉电陷阱自动诊断</h3></div><div class="empty-state">暂无近 7 天诊断数据</div></div>';
  }
  const statusMap = {
    healthy: { label: '休眠健康', cls: 'badge-green', color: 'var(--accent-green)' },
    warning: { label: '需关注', cls: 'badge-orange', color: 'var(--accent-orange)' },
    attention: { label: '存在掉电陷阱', cls: 'badge-red', color: 'var(--accent-red)' },
  };
  const st = statusMap[diag.status] || statusMap.warning;
  const checkStatusMap = {
    pass: { label: '通过', cls: 'badge-green' },
    warn: { label: '偏高/警告', cls: 'badge-orange' },
    fail: { label: '异常', cls: 'badge-red' },
  };

  const checksHtml = (diag.checks || [])
    .map((chk) => {
      const cs = checkStatusMap[chk.status] || { label: chk.status || '--', cls: 'badge-neutral' };
      const { valText, thText } = fmtDiagCheckMetric(chk);
      const compactMsg = String(chk.message || '')
        .replace(/（已剔除主动[^）]*）/g, '')
        .trim();
      return `
        <div class="diag-check-card status-${escapeHtml(chk.status || 'pass')}">
          <div class="diag-check-head">
            <strong class="diag-check-title">${escapeHtml(chk.title || chk.key)}</strong>
            <span class="badge ${cs.cls}">${escapeHtml(cs.label)}</span>
          </div>
          <div class="diag-check-metric">实测：<strong>${escapeHtml(valText)}</strong> <span class="diag-check-th">/ 阈值 ${escapeHtml(thText)}</span></div>
          <div class="diag-check-msg">${escapeHtml(compactMsg)}</div>
        </div>
      `;
    })
    .join('');

  const checklist = Array.isArray(diag.vehicle_checklist) ? diag.vehicle_checklist : [];
  const checklistHtml = checklist
    .map((item) => {
      const isAccessoryV2 = item.key === 'keep_accessory_power';
      const v2Badge = isAccessoryV2
        ? ' <span class="diag-v2-badge" title="新采集数据已自动记录该开关状态；历史无该字段的记录请按以下路径手动核对">V2 已接入采集</span>'
        : '';
      return `
      <div class="diag-checklist-item">
        <div class="diag-checklist-title">${escapeHtml(item.title || '')}${v2Badge}</div>
        <div class="diag-check-msg">${escapeHtml(item.description || '')}</div>
        ${item.check_path ? `<div class="diag-check-path">${escapeHtml(item.check_path)}</div>` : ''}
      </div>`;
    })
    .join('');

  const baseScore = diag.base_score ?? 100;
  const scoreVal = Number(diag.score ?? 100);
  const breakdownItems = Array.isArray(diag.score_breakdown) ? diag.score_breakdown : [];
  const formulaHtml = breakdownItems.length
    ? `<span>基础分 <strong>${baseScore}</strong></span>${breakdownItems
        .map((it) => `<span>｜</span><span>${escapeHtml(it.label)} <span class="diag-score-deduct">-${it.points} 分</span></span>`)
        .join('')}<span>＝</span><strong>${diag.score ?? '--'} 分</strong>`
    : `<span>基础分 <strong>${baseScore}</strong></span><span>｜</span><span style="color:var(--accent-green);font-weight:600;">无异常扣分项</span><span>＝</span><strong>${scoreVal} 分</strong>`;

  const exemptParts = [];
  if (diag.metrics?.precond_drain_pct > 0) exemptParts.push(`预热 ${fmtNum(diag.metrics.precond_drain_pct, 1)}%`);
  if (diag.metrics?.sentry_drain_pct > 0) exemptParts.push(`哨兵 ${fmtNum(diag.metrics.sentry_drain_pct, 1)}%`);
  const exemptNote = exemptParts.length ? `（已剔除${exemptParts.join('与')}）` : '';

  const isChecklistOpen = STATE.diagChecklistOpen != null
    ? Boolean(STATE.diagChecklistOpen)
    : scoreVal < 100;

  return `
    <div class="card diag-card-compact">
      <div class="card-header">
        <div>
          <h3 class="card-title">掉电陷阱自动诊断与车机排查清单</h3>
          <span class="card-subtitle">基于近 ${diag.days || 7} 天休眠与唤醒审计日志自动评估</span>
        </div>
        <span class="badge ${st.cls}">${escapeHtml(st.label)}</span>
      </div>
      <div class="diag-score-banner">
        <div style="display:flex;align-items:baseline;gap:8px;">
          <span class="diag-score-num" style="color:${st.color};">${diag.score ?? '--'}</span>
          <span style="color:var(--text-secondary);font-size:12.5px;">/ 100 分</span>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:6px 14px;font-size:12.5px;color:var(--text-secondary);">
          <span>休眠/离线占比：<strong>${diag.metrics?.sleep_ratio_pct != null ? `${fmtNum(diag.metrics.sleep_ratio_pct, 1)}%` : '--'}</strong></span>
          <span>异常外部唤醒：<strong>${diag.metrics?.severe_external_wake_count ?? diag.metrics?.external_wake_count ?? 0} 次</strong></span>
          <span>休眠超时：<strong>${diag.metrics?.sleep_timeout_count ?? 0} 次</strong></span>
          <span>非预期日均掉电：<strong>${diag.metrics?.avg_daily_drain_pct != null ? `${fmtNum(diag.metrics.avg_daily_drain_pct, 2)}%` : '--'}</strong>${escapeHtml(exemptNote)}</span>
        </div>
      </div>
      <div class="diag-score-formula">${formulaHtml}</div>
      <div class="diag-checks-grid">${checksHtml}</div>
      ${checklist.length ? `
        <div class="audit-tl-details-wrap diag-checklist-wrap">
          <button type="button" class="audit-tl-toggle-btn${isChecklistOpen ? ' open' : ''}" id="diag-checklist-toggle" aria-expanded="${isChecklistOpen ? 'true' : 'false'}" aria-controls="diag-checklist-panel">
            <span class="audit-tl-toggle-left">
              <span class="audit-tl-chevron" aria-hidden="true">▸</span>
              <span class="audit-tl-toggle-text" id="diag-checklist-toggle-text">${isChecklistOpen ? '收起' : '展开'}车机端排查指引（${checklist.length} 项）</span>
            </span>
            <span class="audit-tl-toggle-hint">车机端排查指引（Tesla API 补充核对）</span>
          </button>
          <div class="audit-tl-panel${isChecklistOpen ? ' open' : ''}" id="diag-checklist-panel">
            <div class="audit-tl-panel-inner">
              <div class="diag-checklist-inner">
                <div class="diag-checklist">${checklistHtml}</div>
              </div>
            </div>
          </div>
        </div>
      ` : ''}
    </div>
  `;
}

function renderAccessStatsContent(bodyEl, access) {
  if (!bodyEl) return;
  if (!access) {
    bodyEl.innerHTML = '<div class="empty-state">暂无采集器访问自证记录</div>';
    return;
  }
  const typeLabelMap = {
    vehicles_light: '轻量状态查询（不唤醒）',
    vehicle_data_full: '全量遥测拉取',
    stream_start: '开启实时流',
    stream_stop: '停止实时流',
    token_refresh: '刷新 OAuth Token',
    wake_up: '主动唤醒指令',
  };
  const buckets = Array.isArray(access.buckets) ? access.buckets : [];
  const rowsHtml = buckets
    .slice(0, 60)
    .map(
      (b) => `
      <tr>
        <td style="font-family:var(--font-mono);white-space:nowrap;">${escapeHtml(b.minute_bucket_local || b.minute_bucket || '--')}</td>
        <td><span class="badge ${b.request_type === 'wake_up' ? 'badge-red' : b.request_type === 'vehicle_data_full' ? 'badge-blue' : b.request_type === 'vehicles_light' ? 'badge-green' : 'badge-neutral'}">${escapeHtml(typeLabelMap[b.request_type] || b.request_type)}</span></td>
        <td><strong>${b.count || 0} 次</strong></td>
        <td style="color:var(--text-secondary);">${escapeHtml(b.friendly_note || b.note || '--')}</td>
      </tr>`
    )
    .join('');

  const activeWake = Number(access.active_wake_requests || 0);
  bodyEl.innerHTML = `
    <div class="access-kpi-grid">
      <div class="mini-stat"><div class="mini-stat-label">主动唤醒</div><div class="mini-stat-value" style="color:${activeWake > 0 ? 'var(--accent-red)' : 'var(--accent-green)'};">${activeWake} 次</div></div>
      <div class="mini-stat"><div class="mini-stat-label">总请求数</div><div class="mini-stat-value">${Number(access.total_requests || 0).toLocaleString()}</div></div>
      <div class="mini-stat"><div class="mini-stat-label">轻量查状态</div><div class="mini-stat-value" style="color:var(--accent-green);">${Number(access.light_check_requests || 0).toLocaleString()}</div></div>
      <div class="mini-stat"><div class="mini-stat-label">全量拉取</div><div class="mini-stat-value" style="color:var(--accent-blue);">${Number(access.full_data_requests || 0).toLocaleString()}</div><div class="card-subtitle" style="font-size:10.5px;margin-top:2px;">仅车已在线时顺带采集</div></div>
      <div class="mini-stat"><div class="mini-stat-label">流式会话</div><div class="mini-stat-value">${Number(access.stream_sessions || 0).toLocaleString()}</div></div>
      <div class="mini-stat"><div class="mini-stat-label">最近一次访问</div><div class="mini-stat-value" style="font-size:13px;">${escapeHtml(access.last_access_local ? access.last_access_local.slice(5, 19) : '无记录')}</div></div>
    </div>
    ${rowsHtml ? `
      <div class="access-buckets-wrap">
        <table class="data-table">
          <thead><tr><th>分钟桶（本地时间）</th><th>请求类型</th><th>次数</th><th>说明</th></tr></thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
    ` : '<div class="empty-state" style="padding:18px;">当前窗口内本采集器零访问（若车机提示有人查看数据，可排除本系统）</div>'}
  `;
}

async function refreshAuditTimelineCard(hours, opts = {}) {
  const hNum = Number(hours);
  STATE.auditHours = hNum === 720 ? 720 : (hNum === 168 ? 168 : 24);
  STATE.auditTimelineSelectedIdx = null;
  if (!opts.preserveLink) {
    STATE.auditLinkedDrainKey = null;
    STATE.auditLinkedParkRange = null;
    document.querySelectorAll('.drain-row-selected').forEach((el) => el.classList.remove('drain-row-selected'));
  }
  const bodyEl = document.getElementById('audit-timeline-body');
  if (!bodyEl) return;
  try {
    const timeline = await apiFetch(`/api/audit/timeline?hours=${STATE.auditHours}`);
    STATE.lastAuditTimeline = timeline;
    if (STATE.auditHours === 720) {
      STATE.lastAuditTimeline30d = timeline;
    } else if (STATE.auditHours === 168) {
      STATE.lastAuditTimeline7d = timeline;
    } else {
      STATE.lastAuditTimeline24h = timeline;
    }
    if (timeline?.window_end) {
      const endMs = parseUtcTimestampMs(timeline.window_end);
      if (STATE.auditHours === 720 && timeline?.window_start) {
        STATE.auditTimeline30dWindow = { startMs: parseUtcTimestampMs(timeline.window_start), endMs };
      } else if (STATE.auditHours === 168 && timeline?.window_start) {
        STATE.auditTimeline7dWindow = { startMs: parseUtcTimestampMs(timeline.window_start), endMs };
      }
      if (!Number.isNaN(endMs) && !STATE.auditTimeline30dWindow) {
        STATE.auditTimeline30dWindow = { startMs: endMs - 720 * 3600 * 1000, endMs };
      }
      if (!Number.isNaN(endMs) && !STATE.auditTimeline7dWindow) {
        STATE.auditTimeline7dWindow = { startMs: endMs - 168 * 3600 * 1000, endMs };
      }
    }
    renderAuditTimelineContent(bodyEl, timeline);
  } catch (err) {
    if (err.status !== 401) {
      bodyEl.innerHTML = `<div class="empty-state">加载时间轴失败：${escapeHtml(err.message)}</div>`;
    }
  }
}

async function refreshAccessStatsCard(hours = STATE.accessHours, filterMode = STATE.accessFilterMode) {
  STATE.accessHours = hours === 168 ? 168 : 24;
  STATE.accessFilterMode = filterMode === 'non_light' ? 'non_light' : 'all';
  const bodyEl = document.getElementById('access-stats-body');
  if (!bodyEl) return;
  try {
    const access = await apiFetch(
      `/api/audit/access-stats?hours=${STATE.accessHours}&filter_mode=${encodeURIComponent(STATE.accessFilterMode)}`
    );
    STATE.lastAuditAccessStats = access;
    renderAccessStatsContent(bodyEl, access);
  } catch (err) {
    if (err.status !== 401) {
      bodyEl.innerHTML = `<div class="empty-state">加载访问日志失败：${escapeHtml(err.message)}</div>`;
    }
  }
}

async function copyTextWithFallback(text) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function' && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', 'readonly');
  ta.style.position = 'fixed';
  ta.style.left = '-9999px';
  ta.style.top = '-9999px';
  document.body.appendChild(ta);
  ta.select();
  const ok = document.execCommand('copy');
  ta.remove();
  if (!ok) {
    throw new Error('浏览器拒绝剪贴板写入');
  }
}

function renderBriefingDonutSvg(tlItems, combinedSleepPct) {
  const size = 116;
  const cx = size / 2;
  const cy = size / 2;
  const r = 46;
  const strokeW = 14;
  const circ = 2 * Math.PI * r;
  const trackColor = STATE.theme === 'dark' ? 'rgba(255,255,255,0.08)' : 'rgba(15,23,42,0.08)';

  const totalPct = tlItems.reduce((acc, it) => acc + Math.max(0, Number(it.ratioPct || 0)), 0);
  const scale = totalPct > 0 ? 100 / totalPct : 0;
  let offset = 0;
  const arcs = tlItems
    .filter((it) => Number(it.ratioPct || 0) > 0)
    .map((it) => {
      const pct = Math.max(0, Number(it.ratioPct || 0)) * scale;
      const segLen = Math.max(1.2, (pct / 100) * circ);
      const svgSeg = `<circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${it.color}" stroke-width="${strokeW}" stroke-dasharray="${segLen.toFixed(2)} ${(circ - segLen).toFixed(2)}" stroke-dashoffset="${(-offset).toFixed(2)}" transform="rotate(-90 ${cx} ${cy})" />`;
      offset += (pct / 100) * circ;
      return svgSeg;
    })
    .join('');

  const centerVal = combinedSleepPct != null ? `${fmtNum(combinedSleepPct, 1)}%` : '--';
  return `
    <div class="briefing-donut-wrap">
      <svg class="briefing-donut-svg" viewBox="0 0 ${size} ${size}" role="img" aria-label="车辆状态时长占比环形图">
        <circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${trackColor}" stroke-width="${strokeW}" />
        ${arcs}
      </svg>
      <div class="briefing-donut-center">
        <span class="briefing-donut-center-label">综合休眠</span>
        <span class="briefing-donut-center-val">${escapeHtml(centerVal)}</span>
      </div>
    </div>
  `;
}

function buildSleepBriefingData(overrideTlHours = null) {
  const diag = STATE.lastAuditDiagnostics || null;
  const wantHours = overrideTlHours === 24 ? 24 : 168;
  const tl = wantHours === 24
    ? (STATE.lastAuditTimeline24h || (Number(STATE.lastAuditTimeline?.hours) === 24 ? STATE.lastAuditTimeline : null))
    : (STATE.lastAuditTimeline7d || (Number(STATE.lastAuditTimeline?.hours) === 168 ? STATE.lastAuditTimeline : null));
  const tlIs7d = wantHours === 168;
  const drain = STATE.lastParkedDrain || null;
  const access = STATE.lastAuditAccessStats || null;

  const dayLabelMap = { 30: '近 30 天', 90: '近 90 天', 365: '近 1 年', 0: '全部历史' };
  const windowLabel = drain?.summary?.window_label || dayLabelMap[Number(STATE.drainDays)] || `近 ${STATE.drainDays} 天`;
  const generatedAt = fmtBeijingTime(new Date().toISOString());

  const scoreVal = diag?.score != null ? Number(diag.score) : null;
  const statusMap = {
    healthy: { label: '休眠健康', badgeCls: 'badge-green', heroCls: 'is-healthy', color: 'var(--accent-green)' },
    warning: { label: '需关注', badgeCls: 'badge-orange', heroCls: 'is-warning', color: 'var(--accent-orange)' },
    attention: { label: '存在掉电陷阱', badgeCls: 'badge-red', heroCls: 'is-attention', color: 'var(--accent-red)' },
  };
  const stKey = diag?.status || (scoreVal != null && scoreVal < 80 ? 'attention' : scoreVal != null && scoreVal < 100 ? 'warning' : 'healthy');
  const statusInfo = statusMap[stKey] || statusMap.healthy;

  const metrics = diag?.metrics || {};
  const extWakeCount = Number(metrics.severe_external_wake_count ?? metrics.external_wake_count ?? 0);
  const sleepTimeoutCount = Number(metrics.sleep_timeout_count ?? 0);
  const avgDailyDrain = metrics.avg_daily_drain_pct != null ? Number(metrics.avg_daily_drain_pct) : null;
  const sleepRatio = metrics.sleep_ratio_pct != null ? Number(metrics.sleep_ratio_pct) : null;
  const activeWakeCount = Number(access?.active_wake_requests || 0);

  const dSum = drain?.summary || {};
  const capKwh = Number(dSum.usable_capacity_kwh || 56.41);
  const realSocPct = Number(dSum.real_drain_pct ?? dSum.total_drain_pct ?? 0);
  const realKwh = (realSocPct / 100.0) * capKwh;
  const coldLockPct = Number(dSum.cold_lock_total_pct ?? 0);
  const coldLockKwh = (coldLockPct / 100.0) * capKwh;
  const coldLockMixed = Number(dSum.cold_lock_mixed_count ?? 0);
  const bd = drain?.breakdown || dSum.breakdown || {};
  const coldLockPureCnt = Number(bd.cold_lock?.event_count || 0);
  const awakeItem = bd.awake_external || {};
  const sentryItem = bd.sentry_mode || {};
  const climateItem = bd.climate_precond || {};

  // All 5 real drain sources (for stacked bar & top 3 list)
  const realCausesAll = DRAIN_CAUSE_CONFIG
    .filter((c) => !c.isColdLock)
    .map((c) => {
      const it = bd[c.key] || {};
      return {
        key: c.key,
        label: it.label || c.label,
        color: c.color,
        count: Number(it.event_count || 0),
        pct: Number(it.total_drain_pct || 0),
        kwh: Number(it.approx_kwh || 0),
        share: Math.max(0, Number(it.share_pct || 0)),
      };
    });
  const realCausesRanked = realCausesAll
    .filter((c) => c.pct > 0 || c.count > 0)
    .sort((a, b) => b.pct - a.pct || b.share - a.share || b.count - a.count)
    .slice(0, 3);
  const stackedSegments = realCausesAll.filter((c) => c.share > 0);

  // Largest single real drain event in current window
  const allEvents = Array.isArray(drain?.events) ? drain.events : [];
  let maxRealEv = null;
  allEvents.forEach((ev) => {
    if (!ev?.is_real_loss) return;
    const dp = Number(ev.drain_pct || 0);
    if (dp <= 0) return;
    if (!maxRealEv || dp > Number(maxRealEv.drain_pct || 0) || (dp === Number(maxRealEv.drain_pct || 0) && Number(ev.approx_kwh || 0) > Number(maxRealEv.approx_kwh || 0))) {
      maxRealEv = ev;
    }
  });
  const fmtEvShort = (ev) => {
    if (!ev) return '--';
    const s = String(ev.start_date_local || '').slice(5, 16);
    const e = String(ev.end_date_local || '').slice(5, 16);
    const rangeStr = s && e && s.slice(0, 5) === e.slice(0, 5) ? `${s} → ${e.slice(6)}` : `${s} → ${e}`;
    const label = ev.breakdown_label || DRAIN_CAUSE_BY_KEY[ev.breakdown_cause]?.label || '停放掉电';
    const kwh = ev.approx_kwh != null ? Number(ev.approx_kwh) : (Number(ev.drain_pct || 0) / 100.0) * capKwh;
    const temp = ev.outside_temp_avg != null ? `，${fmtNum(ev.outside_temp_avg, 1)}°C` : '';
    return `${rangeStr}（${label}，-${ev.drain_pct}% / 约 ${fmtNum(kwh, 2)} 度${temp}）`;
  };

  // Attention alerts (high / warn)
  const alerts = [];
  if (activeWakeCount > 0) {
    alerts.push({ level: 'high', tag: '高危', text: `采集器近期发生 ${activeWakeCount} 次主动唤醒请求，请核查采集状态机日志。` });
  }
  if (extWakeCount > 0) {
    alerts.push({ level: 'high', tag: '高危', text: `近 ${diag?.days || 7} 天检测到 ${extWakeCount} 次异常外部唤醒，建议检查第三方 App、手机钥匙或后台插件。` });
  }
  if (sleepTimeoutCount > 0) {
    alerts.push({ level: 'high', tag: '高危', text: `近 ${diag?.days || 7} 天发生 ${sleepTimeoutCount} 次休眠超时阻塞，车辆曾长时间无法入睡。` });
  }
  if (avgDailyDrain != null && avgDailyDrain > 1.5) {
    alerts.push({ level: 'high', tag: '超标', text: `非预期日均停放掉电 ${fmtNum(avgDailyDrain, 2)}%/天，超过 1.5%/天健康阈值。` });
  }
  if (scoreVal != null && scoreVal < 100) {
    const deducts = Array.isArray(diag?.score_breakdown) ? diag.score_breakdown : [];
    const reasonStr = deducts.length
      ? deducts.map((d) => `${d.label} -${d.points} 分`).join('；')
      : `当前综合评分 ${scoreVal} 分`;
    alerts.push({ level: 'warn', tag: '扣分', text: `诊断总分未满（${scoreVal}/100）：${reasonStr}。` });
  }
  if (Number(awakeItem.event_count || 0) > 0 || Number(awakeItem.total_drain_pct || 0) > 0) {
    alerts.push({
      level: 'warn',
      tag: '待机',
      text: `${windowLabel}存在 ${Number(awakeItem.event_count || 0)} 次在线待机掉电（累计 -${fmtNum(awakeItem.total_drain_pct || 0, 1)}% SOC / 约 ${fmtNum(awakeItem.approx_kwh || 0, 1)} 度）。`,
    });
  }
  if (Number(sentryItem.share_pct || 0) > 20) {
    alerts.push({
      level: 'warn',
      tag: '哨兵',
      text: `哨兵模式占停放真实耗电 ${fmtNum(sentryItem.share_pct, 1)}%（超过 20%），累计 -${fmtNum(sentryItem.total_drain_pct || 0, 1)}% SOC / 约 ${fmtNum(sentryItem.approx_kwh || 0, 1)} 度。`,
    });
  }

  const hasHigh = alerts.some((a) => a.level === 'high');
  const observations = [];
  if (maxRealEv) {
    observations.push({
      level: 'info',
      tag: '峰值',
      text: `近窗单次最大真实掉电：${fmtEvShort(maxRealEv)}`,
    });
  }
  if (coldLockPct > 0 || coldLockPureCnt + coldLockMixed > 0) {
    observations.push({
      level: 'info',
      tag: '锁电',
      text: `低温锁电暂扣累计 ${fmtNum(coldLockPct, 0)}% SOC（约 ${fmtNum(coldLockKwh, 1)} 度，纯暂扣 ${coldLockPureCnt} 次${coldLockMixed > 0 ? ` + 并存 ${coldLockMixed} 次` : ''}），属非真实损耗。`,
    });
  }
  if (Number(climateItem.share_pct || 0) > 0) {
    observations.push({
      level: 'info',
      tag: '预热',
      text: `主动远程预热/出行准备占真实停放耗电 ${fmtNum(climateItem.share_pct, 1)}%（-${fmtNum(climateItem.total_drain_pct || 0, 1)}% SOC / 约 ${fmtNum(climateItem.approx_kwh || 0, 1)} 度），不计入异常扣分。`,
    });
  }

  let verdict = '休眠与防唤醒表现健康，当前统计窗内未发现高危掉电异常。';
  if (hasHigh || stKey === 'attention') {
    verdict = '检测到需要优先排查的异常唤醒、休眠阻塞或高掉电风险，请按上方关注项逐条核对。';
  } else if (alerts.length > 0) {
    const warnTags = [...new Set(alerts.map((a) => a.tag))].join('、');
    verdict = scoreVal === 100
      ? `综合评分 100 分且无异常扣分；当前窗口存在 ${alerts.length} 项常规提醒（${warnTags}），可按需复核。`
      : `基础休眠表现正常，当前存在 ${alerts.length} 项需留意事项（${warnTags}），建议结合明细复核。`;
  } else if (stKey === 'warning') {
    verdict = '基础休眠表现尚可，建议结合下方明细持续观察停放耗电变化。';
  }

  // Timeline 5 mutually-exclusive duration states + 2 wake overlay counts
  const tlMeta = getAuditCategoryMeta(STATE.theme);
  const byCat = tl?.summary?.by_category || {};
  const durOrder = ['offline', 'asleep', 'driving', 'charging', 'sentry_mode', 'online'];
  const tlDurItems = durOrder.map((key) => {
    const m = tlMeta[key];
    const it = byCat[key];
    const mins = Number(it?.minutes || 0);
    const ratioPct = Number(it?.ratio_pct || 0);
    const isZero = mins <= 0 && ratioPct <= 0;
    const valStr = `${fmtNum(ratioPct, 1)}% (${fmtDuration(mins)})`;
    return { key, label: m.label, color: m.color, ratioPct, mins, valStr, isZero };
  });
  const combinedSleepPct = tl
    ? Number(byCat.offline?.ratio_pct || 0) + Number(byCat.asleep?.ratio_pct || 0)
    : null;
  const tlPreheatPrepCount = Number(byCat.preheat_prep?.count || 0);
  const tlNormalWakeCount = Number(byCat.app_or_external_wake?.count || 0);
  const tlExtWakeCount = Number(byCat.external_wake?.count || 0);

  const catOrder = ['offline', 'asleep', 'driving', 'charging', 'sentry_mode', 'online', 'ota_update', 'short_move', 'preheat_prep', 'app_or_external_wake', 'external_wake'];
  const tlItems = catOrder.map((key) => {
    const m = tlMeta[key];
    const it = byCat[key];
    const isWake = key === 'external_wake' || key === 'app_or_external_wake' || key === 'preheat_prep' || key === 'short_move';
    const isZero = isWake ? !(it && it.count) : !(it && Number(it.minutes || 0) > 0);
    const valStr = isWake
      ? (it && it.count ? `${it.count} 次 (${fmtDuration(it.minutes)})` : '0 次')
      : (it ? `${fmtNum(it.ratio_pct, 1)}% (${fmtDuration(it.minutes)})` : '0.0%');
    return { key, label: m.label, color: m.color, valStr, isZero };
  });

  const accessWinLabel = Number(access?.hours || STATE.accessHours) === 168 ? '近 7 天' : '近 24 小时';
  const exemptParts = [];
  if (metrics.precond_drain_pct > 0) exemptParts.push(`预热 ${fmtNum(metrics.precond_drain_pct, 1)}%`);
  if (metrics.sentry_drain_pct > 0) exemptParts.push(`哨兵 ${fmtNum(metrics.sentry_drain_pct, 1)}%`);
  const exemptNote = exemptParts.length ? `已剔除${exemptParts.join('与')}` : '';

  return {
    generatedAt,
    windowLabel,
    diagDays: diag?.days || 7,
    scoreVal,
    statusInfo,
    verdict,
    alerts,
    hasHigh,
    observations,
    sleepRatio,
    extWakeCount,
    sleepTimeoutCount,
    avgDailyDrain,
    exemptNote,
    tlAvailable: Boolean(tl),
    tlIs7d,
    tlHours: wantHours,
    tlWinLabel: tlIs7d ? '近 7 天' : '近 24 小时',
    tlItems,
    tlDurItems,
    combinedSleepPct,
    tlPreheatPrepCount,
    tlNormalWakeCount,
    tlExtWakeCount,
    capKwh,
    realSocPct,
    realKwh,
    coldLockPct,
    coldLockKwh,
    coldLockPureCnt,
    coldLockMixed,
    totalEvents: Number(dSum.total_events || allEvents.length || 0),
    realCausesRanked,
    stackedSegments,
    maxRealEvText: maxRealEv ? fmtEvShort(maxRealEv) : '',
    accessAvailable: Boolean(access),
    accessWinLabel,
    activeWakeCount,
    totalReq: Number(access?.total_requests || 0),
    lightReq: Number(access?.light_check_requests || 0),
    fullReq: Number(access?.full_data_requests || 0),
    lastAccessLocal: access?.last_access_local || '无记录',
  };
}

function formatSleepBriefingMarkdown(b) {
  const lines = [];
  const scoreStr = b.scoreVal != null ? `${b.scoreVal} / 100` : '--';
  lines.push('# Tesla Pulse · 休眠与掉电诊断简报');
  lines.push('');
  lines.push(`- **生成时间**：${b.generatedAt}`);
  lines.push(`- **统计窗口**：${b.windowLabel}（诊断评估近 ${b.diagDays} 天 / 时间轴 ${b.tlWinLabel}）`);
  lines.push(`- **综合评分**：**${scoreStr}**（${b.statusInfo.label}）`);
  lines.push(`- **定性结论**：${b.verdict}`);
  lines.push('');
  lines.push('## 高度关注事项');
  if (b.alerts.length) {
    b.alerts.forEach((a) => lines.push(`- **[${a.tag}]** ${a.text}`));
  } else {
    lines.push('- ✅ 当前无高危掉电异常');
  }
  if (b.observations.length) {
    lines.push('');
    lines.push('**常规观察提示：**');
    b.observations.slice(0, 3).forEach((o) => lines.push(`- [${o.tag}] ${o.text}`));
  }
  lines.push('');
  lines.push('## 1. 健康诊断与入睡表现');
  lines.push(`- 综合评分：${scoreStr}`);
  lines.push(`- 休眠/离线占比：${b.sleepRatio != null ? `${fmtNum(b.sleepRatio, 1)}%` : '--'}`);
  lines.push(`- 异常外部唤醒：${b.extWakeCount} 次`);
  lines.push(`- 休眠超时：${b.sleepTimeoutCount} 次`);
  lines.push(`- 非预期日均掉电：${b.avgDailyDrain != null ? `${fmtNum(b.avgDailyDrain, 2)}%/天` : '--'}${b.exemptNote ? `（${b.exemptNote}）` : ''}`);
  lines.push('');
  lines.push(`## 2. 近期状态时间轴概览（${b.tlWinLabel}）`);
  if (b.tlAvailable) {
    lines.push(`- 综合休眠占比：${b.combinedSleepPct != null ? `${fmtNum(b.combinedSleepPct, 1)}%` : '--'}`);
    b.tlDurItems.forEach((it) => lines.push(`- ${it.label}：${it.valStr}`));
    const prepMd = b.tlPreheatPrepCount > 0 ? `远程预热/出行准备：${b.tlPreheatPrepCount} 次 · ` : '';
    lines.push(`- ${prepMd}App/偶发唤醒（无掉电）：${b.tlNormalWakeCount} 次 · 异常外部唤醒：${b.tlExtWakeCount} 次`);
  } else {
    lines.push('- 暂无已加载时间轴数据');
  }
  lines.push('');
  lines.push(`## 3. 停放掉电 6 大归因拆解（${b.windowLabel} · ${b.totalEvents} 条）`);
  lines.push(`- 累计真实耗电：-${fmtNum(b.realSocPct, 0)}% SOC / 约 ${fmtNum(b.realKwh, 1)} kWh`);
  if (b.realCausesRanked.length) {
    lines.push(`- 前 ${b.realCausesRanked.length} 大真实来源：` + b.realCausesRanked.map((c) => `${c.label} ${fmtNum(c.share, 1)}%（-${fmtNum(c.pct, 0)}% / ${fmtNum(c.kwh, 1)} 度）`).join('；'));
  }
  lines.push(`- 低温锁电暂扣（非真实损耗）：${fmtNum(b.coldLockPct, 0)}% SOC / 约 ${fmtNum(b.coldLockKwh, 1)} kWh（纯暂扣 ${b.coldLockPureCnt} 次${b.coldLockMixed > 0 ? ` + 并存 ${b.coldLockMixed} 次` : ''}）`);
  if (b.maxRealEvText) {
    lines.push(`- 峰值参考（单次最大真实掉电）：${b.maxRealEvText}`);
  }
  lines.push('');
  lines.push(`## 4. 采集器防唤醒自证（${b.accessWinLabel}）`);
  if (b.accessAvailable) {
    lines.push(`- 主动唤醒请求：${b.activeWakeCount} 次`);
    lines.push(`- 请求统计：总计 ${b.totalReq.toLocaleString()} 次（轻量查状态 ${b.lightReq.toLocaleString()} 次 / 全量拉取 ${b.fullReq.toLocaleString()} 次）`);
    lines.push(`- 最近一次访问：${b.lastAccessLocal}`);
  } else {
    lines.push('- 暂无已加载采集器访问自证记录');
  }
  return lines.join('\n');
}

function renderSleepBriefingModalInner(tlHours) {
  const b = buildSleepBriefingData(tlHours);
  const mdText = formatSleepBriefingMarkdown(b);

  const alertBoxCls = b.alerts.length ? (b.hasHigh ? 'is-high' : 'is-warn') : 'is-clear';
  const alertTitle = b.alerts.length
    ? (b.hasHigh ? `高度关注事项（${b.alerts.length} 项需优先排查）` : `关注提示（${b.alerts.length} 项待留意）`)
    : '当前无高危掉电异常';

  const alertListItems = b.alerts.length
    ? b.alerts.map((a) => `<li><span class="briefing-note-tag lvl-${a.level}">${escapeHtml(a.tag)}</span>${escapeHtml(a.text)}</li>`).join('')
    : (b.observations.filter((o) => o.tag !== '峰值').slice(0, 2).length
        ? b.observations.filter((o) => o.tag !== '峰值').slice(0, 2).map((o) => `<li><span class="briefing-note-tag lvl-info">${escapeHtml(o.tag)}</span>${escapeHtml(o.text)}</li>`).join('')
        : '<li>各项休眠、防唤醒与日均掉电指标均处于健康区间。</li>');

  const peakNoteHtml = b.maxRealEvText
    ? `<div class="briefing-peak-note"><strong>峰值参考</strong>（单次最大真实掉电）：${escapeHtml(b.maxRealEvText)}</div>`
    : '';

  const stackedBarHtml = b.stackedSegments.length
    ? `<div class="briefing-stacked-bar" role="img" aria-label="真实停放耗电 5 色占比条">${b.stackedSegments
        .map(
          (s) =>
            `<span class="briefing-stacked-seg" style="width:${s.share.toFixed(1)}%;background:${s.color};" title="${escapeHtml(s.label)}：${fmtNum(s.share, 1)}%（-${fmtNum(s.pct, 0)}% / ${fmtNum(s.kwh, 1)} 度）"></span>`
        )
        .join('')}</div>`
    : '';

  const topCausesHtml = b.realCausesRanked.length
    ? b.realCausesRanked
        .map(
          (c) => `
          <div class="briefing-kv">
            <span class="briefing-kv-k"><span class="audit-swatch" style="background:${c.color};margin-right:5px;vertical-align:middle;"></span>${escapeHtml(c.label)}</span>
            <span class="briefing-kv-v">${fmtNum(c.share, 1)}%（-${fmtNum(c.pct, 0)}% / ${fmtNum(c.kwh, 1)} 度）</span>
          </div>`
        )
        .join('')
    : '<div class="briefing-kv"><span class="briefing-kv-k">真实耗电来源</span><span class="briefing-kv-v text-normal">当前窗口无真实掉电</span></div>';

  const tlBodyHtml = b.tlAvailable
    ? `
      <div class="briefing-donut-layout">
        ${renderBriefingDonutSvg(b.tlDurItems, b.combinedSleepPct)}
        <div class="briefing-donut-legend">
          ${b.tlDurItems
            .map(
              (it) => `
              <div class="briefing-donut-row${it.isZero ? ' is-zero' : ''}">
                <span class="briefing-donut-row-label"><span class="audit-swatch" style="background:${it.color};"></span><span>${escapeHtml(it.label)}</span></span>
                <span class="briefing-donut-row-val">${escapeHtml(it.valStr)}</span>
              </div>`
            )
            .join('')}
        </div>
      </div>
      <div class="briefing-wake-strip">
        ${b.tlPreheatPrepCount > 0 ? `<span>远程预热/出行准备 <strong>${b.tlPreheatPrepCount}</strong> 次</span><span>·</span>` : ''}
        <span>App/偶发唤醒（无掉电）<strong>${b.tlNormalWakeCount}</strong> 次</span>
        <span>·</span>
        <span>异常外部唤醒 <strong style="color:${b.tlExtWakeCount > 0 ? 'var(--accent-red)' : 'inherit'};">${b.tlExtWakeCount}</strong> 次</span>
      </div>
    `
    : '<div style="font-size:12px;color:var(--text-secondary);padding:20px 0;text-align:center;">正在读取时间轴数据...</div>';

  const html = `
    <div class="briefing-hero ${b.statusInfo.heroCls}">
      <div class="briefing-hero-score">
        <span class="briefing-score-num" style="color:${b.statusInfo.color};">${b.scoreVal != null ? b.scoreVal : '--'}</span>
        <span class="briefing-score-denom">/ 100</span>
      </div>
      <div class="briefing-hero-main">
        <div class="briefing-hero-badges">
          <span class="badge ${b.statusInfo.badgeCls}">${escapeHtml(b.statusInfo.label)}</span>
          <span class="badge badge-neutral">窗口：${escapeHtml(b.windowLabel)}</span>
          <span class="badge badge-neutral">生成于 ${escapeHtml(b.generatedAt.slice(5, 16))}</span>
        </div>
        <p class="briefing-hero-verdict">${escapeHtml(b.verdict)}</p>
      </div>
    </div>

    <div class="briefing-alert-box ${alertBoxCls}">
      <div class="briefing-alert-head">
        <span>${escapeHtml(alertTitle)}</span>
        <span class="badge ${b.alerts.length ? (b.hasHigh ? 'badge-red' : 'badge-orange') : 'badge-green'}">${b.alerts.length ? `${b.alerts.length} 项` : '健康'}</span>
      </div>
      <ul class="briefing-list">${alertListItems}</ul>
      ${peakNoteHtml}
    </div>

    <div class="briefing-grid">
      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">1. 健康诊断与入睡表现</h4>
          <span class="briefing-module-sub">近 ${b.diagDays} 天</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">综合评分</span><span class="briefing-kv-v">${b.scoreVal != null ? `${b.scoreVal} 分` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">休眠 / 离线占比</span><span class="briefing-kv-v">${b.sleepRatio != null ? `${fmtNum(b.sleepRatio, 1)}%` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">异常外部唤醒 / 超时</span><span class="briefing-kv-v">${b.extWakeCount} 次 / ${b.sleepTimeoutCount} 次</span></div>
          <div class="briefing-kv">
            <span class="briefing-kv-k">非预期日均掉电${b.exemptNote ? `<div class="briefing-kv-sub">(${escapeHtml(b.exemptNote)})</div>` : ''}</span>
            <span class="briefing-kv-v">${b.avgDailyDrain != null ? `${fmtNum(b.avgDailyDrain, 2)}%/天` : '--'}</span>
          </div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">2. 近期状态时间轴概览</h4>
          <div class="briefing-mini-toggle" id="briefing-tl-toggle" role="group" aria-label="简报时间轴窗口">
            <button type="button" data-hours="168" class="${tlHours === 168 ? 'active' : ''}">7天</button>
            <button type="button" data-hours="24" class="${tlHours === 24 ? 'active' : ''}">24h</button>
          </div>
        </div>
        ${tlBodyHtml}
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">3. 停放掉电 6 大归因拆解</h4>
          <span class="briefing-module-sub">${escapeHtml(b.windowLabel)} · ${b.totalEvents} 条</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">累计真实耗电</span><span class="briefing-kv-v">-${fmtNum(b.realSocPct, 0)}% / ${fmtNum(b.realKwh, 1)} 度</span></div>
          ${stackedBarHtml}
          ${topCausesHtml}
          <div class="briefing-kv"><span class="briefing-kv-k">低温锁电暂扣</span><span class="briefing-kv-v" style="color:#06B6D4;">${fmtNum(b.coldLockPct, 0)}%（${b.coldLockPureCnt}${b.coldLockMixed > 0 ? `+${b.coldLockMixed}` : ''} 次）</span></div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">4. 采集器防唤醒自证</h4>
          <span class="briefing-module-sub">${escapeHtml(b.accessWinLabel)}</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">主动唤醒次数</span><span class="briefing-kv-v" style="color:${b.activeWakeCount > 0 ? 'var(--accent-red)' : 'var(--accent-green)'};">${b.activeWakeCount} 次</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">轻量查状态 / 全量拉取</span><span class="briefing-kv-v">${b.lightReq.toLocaleString()} / ${b.fullReq.toLocaleString()}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">总请求次数</span><span class="briefing-kv-v">${b.totalReq.toLocaleString()} 次</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">最近轻检 / 访问</span><span class="briefing-kv-v">${escapeHtml(b.lastAccessLocal !== '无记录' ? b.lastAccessLocal.slice(5, 19) : '无记录')}</span></div>
        </div>
      </section>
    </div>

    <div class="briefing-footer">
      <span class="briefing-footer-hint">基于本地只读快照生成，零额外 Tesla API 调用</span>
      <div class="briefing-footer-actions">
        <button type="button" id="briefing-copy-md-btn" class="btn btn-primary btn-sm">一键复制 Markdown 简报</button>
        <button type="button" id="briefing-close-btn" class="btn btn-secondary btn-sm">关闭</button>
      </div>
    </div>
  `;
  return { html, mdText, b };
}

function bindBriefingModalEvents(mdText) {
  document.getElementById('briefing-close-btn')?.addEventListener('click', closeModal);
  document.getElementById('briefing-copy-md-btn')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    try {
      await copyTextWithFallback(mdText);
      btn.textContent = '✓ 已复制 Markdown';
      toast('已复制 Markdown 诊断简报到剪贴板', 'success');
      setTimeout(() => {
        if (document.body.contains(btn)) btn.textContent = '一键复制 Markdown 简报';
      }, 2200);
    } catch (err) {
      toast(`复制失败：${err.message}`, 'error');
    }
  });
  document.getElementById('briefing-tl-toggle')?.addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-hours]');
    if (!btn) return;
    const h = Number(btn.dataset.hours) === 24 ? 24 : 168;
    STATE.briefingTimelineHours = h;
    if (h === 168 && !STATE.lastAuditTimeline7d) {
      try {
        const tl = await apiFetch('/api/audit/timeline?hours=168');
        STATE.lastAuditTimeline7d = tl;
      } catch (_) {}
    } else if (h === 24 && !STATE.lastAuditTimeline24h) {
      try {
        const tl = await apiFetch('/api/audit/timeline?hours=24');
        STATE.lastAuditTimeline24h = tl;
      } catch (_) {}
    }
    const body = document.getElementById('modal-body');
    const box = document.getElementById('modal-box');
    if (body && box && box.classList.contains('modal-briefing')) {
      const next = renderSleepBriefingModalInner(h);
      body.innerHTML = next.html;
      bindBriefingModalEvents(next.mdText);
    }
  });
}

async function openSleepBriefingModal() {
  STATE.briefingTimelineHours = 168;
  const initial = renderSleepBriefingModalInner(168);
  openModal('休眠与掉电诊断简报', `${initial.b.windowLabel} · 评分 ${initial.b.scoreVal != null ? `${initial.b.scoreVal} 分` : '--'}`, initial.html);
  const box = document.getElementById('modal-box');
  if (box) box.classList.add('modal-briefing');
  bindBriefingModalEvents(initial.mdText);

  if (!STATE.lastAuditTimeline7d) {
    try {
      const tl7 = await apiFetch('/api/audit/timeline?hours=168');
      STATE.lastAuditTimeline7d = tl7;
      if (tl7?.window_start && tl7?.window_end) {
        STATE.auditTimeline7dWindow = {
          startMs: parseUtcTimestampMs(tl7.window_start),
          endMs: parseUtcTimestampMs(tl7.window_end),
        };
      }
      const body = document.getElementById('modal-body');
      const liveBox = document.getElementById('modal-box');
      if (body && liveBox && liveBox.classList.contains('modal-briefing') && STATE.briefingTimelineHours === 168) {
        const updated = renderSleepBriefingModalInner(168);
        body.innerHTML = updated.html;
        bindBriefingModalEvents(updated.mdText);
      }
    } catch (_) {}
  }
}

async function loadDrivesFootprintPane() {
  const pane = document.getElementById('drives-footprint-pane');
  if (!pane) return;
  const mapMode = STATE.footprintMapMode === 'tracks' ? 'tracks' : 'heatmap';
  const trackDays = [30, 90, 365, 0].includes(STATE.footprintTrackDays) ? STATE.footprintTrackDays : 90;
  const fpCache = STATE.footprintCache || (STATE.footprintCache = { heatmap: null, places: null, tracksByDays: {} });
  const needHeatmap = !fpCache.heatmap;
  const needPlaces = !fpCache.places;
  const needTracks = !fpCache.tracksByDays[trackDays];
  if (needHeatmap || needPlaces || needTracks) {
    pane.innerHTML = '<div class="card empty-state">正在加载足迹地图与统计...</div>';
  }
  try {
    const normalizeHeatmap = (hm) => {
      if (!hm || !hm.compact || !Array.isArray(hm.cells)) return hm;
      const expanded = hm.cells.map((row) => (Array.isArray(row) ? {
        latitude: row[0],
        longitude: row[1],
        gcj_latitude: row[2],
        gcj_longitude: row[3],
        point_count: row[4],
        drive_count: row[5],
        weight: row[6],
      } : row));
      return { ...hm, compact: false, cells: expanded };
    };
    const [heatmap, places, tracksRes] = await Promise.all([
      needHeatmap
        ? apiFetch('/api/footprint/heatmap?max_cells=12000&compact=1').then((r) => {
            const norm = normalizeHeatmap(r);
            fpCache.heatmap = norm;
            return norm;
          })
        : Promise.resolve(fpCache.heatmap),
      needPlaces
        ? apiFetch('/api/footprint/places?limit=15').then((r) => {
            fpCache.places = r;
            return r;
          })
        : Promise.resolve(fpCache.places),
      needTracks
        ? apiFetch(`/api/footprint/tracks?days=${trackDays}&max_points=5000`).then((r) => {
            if (r) fpCache.tracksByDays[trackDays] = r;
            return r;
          }).catch(() => null)
        : Promise.resolve(fpCache.tracksByDays[trackDays]),
    ]);
    STATE.lastFootprintPlaces = places;
    STATE.lastFootprintTracks = tracksRes;

    const scopeLabel = places.window_label || '全量历史';
    const unitLabel = places.unit || '趟';
    const ts = (tracksRes && tracksRes.summary) || {};
    const tSym = ts.currency_symbol || STATE.overview?.currency_symbol || '¥';
    const winLabel = (tracksRes && tracksRes.window_label) || (trackDays === 0 ? '全部' : `近 ${trackDays} 天`);

    const summaryBarHtml = tracksRes ? `
      <div class="fp-summary-bar" id="fp-track-summary-bar">
        <div class="fp-summary-item">
          <div class="fp-summary-label">${escapeHtml(winLabel)} · 总行驶里程</div>
          <div class="fp-summary-val">${fmtSep(ts.total_distance_km || 0, 1)} <small class="fp-summary-unit">km</small></div>
          <div class="fp-summary-sub">${fmtSep(ts.drive_count || 0, 0)} 趟行程</div>
        </div>
        <div class="fp-summary-item">
          <div class="fp-summary-label">总充入电量（入电池）</div>
          <div class="fp-summary-val">${fmtSep(ts.total_energy_added_kwh || 0, 1)} <small class="fp-summary-unit">kWh</small></div>
          <div class="fp-summary-sub">${fmtSep(ts.charge_count || 0, 0)} 次有效充电</div>
        </div>
        <div class="fp-summary-item">
          <div class="fp-summary-label">总桩端耗电量</div>
          <div class="fp-summary-val">${fmtSep(ts.total_energy_used_kwh || 0, 1)} <small class="fp-summary-unit">kWh</small></div>
          <div class="fp-summary-sub">计费端总消耗</div>
        </div>
        <div class="fp-summary-item">
          <div class="fp-summary-label">综合充电效率</div>
          <div class="fp-summary-val" style="color:var(--sem-charging);">${ts.charging_efficiency_pct != null ? `${fmtNum(ts.charging_efficiency_pct, 1)}%` : '--'}</div>
          <div class="fp-summary-sub">电量加权 (入/耗)</div>
        </div>
        <div class="fp-summary-item">
          <div class="fp-summary-label">真实充电总费用</div>
          <div class="fp-summary-val">${escapeHtml(fmtMoney(ts.total_charge_cost || 0, tSym, 2))}</div>
          <div class="fp-summary-sub">已接入围栏与手工改价账单</div>
        </div>
      </div>
    ` : '';

    const topPlacesRows = (places.top_places || [])
      .map(
        (p, i) => `
      <tr>
        <td><strong>#${i + 1}</strong></td>
        <td title="${escapeHtml(p.display_name || p.name || '')}">${escapeHtml(p.address_short || p.name || p.display_name || '未知')}</td>
        <td>${escapeHtml(p.district || p.county || p.city || p.state || '--')}</td>
        <td><strong>${fmtSep(p.visit_count, 0)} ${escapeHtml(unitLabel)}</strong></td>
        <td class="fp-recent-col">${escapeHtml((p.last_visit_local || '').slice(0, 10))}</td>
      </tr>`
      )
      .join('');

    const districts = Array.isArray(places.district_summary?.districts) ? places.district_summary.districts : [];
    const maxDistCount = Math.max(1, ...districts.map((d) => Number(d.count || 0)));
    const distOpen = Boolean(STATE.footprintDistrictsOpen);
    const hasMoreDists = districts.length > 10;
    const renderDistRow = (dist) => `
        <div class="dest-bar-row">
          <div class="dest-bar-top">
            <span class="dest-bar-name">${escapeHtml(dist.name)}</span>
            <span class="dest-bar-val">${fmtSep(dist.count, 0)} ${escapeHtml(unitLabel)}（${dist.address_count || 0} 处）</span>
          </div>
          <div class="dest-bar-track"><div class="dest-bar-fill" style="width:${Math.max(4, (Number(dist.count || 0) / maxDistCount) * 100).toFixed(1)}%;"></div></div>
        </div>`;
    const visibleDists = hasMoreDists && !distOpen ? districts.slice(0, 10) : districts;
    const districtBarsHtml = visibleDists.map(renderDistRow).join('');
    const distToggleHtml = hasMoreDists
      ? `<button type="button" id="fp-dist-toggle-btn" class="fp-dist-toggle-btn">${distOpen ? '收起至 Top 10 ▴' : `展开全部 ${districts.length} 个行政区 ▾`}</button>`
      : '';

    const mapTitleDesktop = mapMode === 'tracks' ? '行驶轨迹线网（路网抽稀）' : '全量行驶足迹热力图';
    const mapTitleMobile = mapMode === 'tracks' ? '轨迹线网' : '足迹热力';
    const mapSubtitle = mapMode === 'tracks' && tracksRes
      ? `${escapeHtml(winLabel)} · 绘制 ${fmtSep(tracksRes.rendered_tracks || 0, 0)} 趟轨迹（${fmtSep(tracksRes.total_points || 0, 0)} 点）`
      : `${escapeHtml(scopeLabel)} · 网格 ${fmtSep(heatmap.returned_cells || 0, 0)} 个 · 到达 ${fmtSep(places.total_trips || 0, 0)} ${escapeHtml(unitLabel)}`;

    pane.innerHTML = `
      <div class="card">
        <div class="fp-map-header">
          <div class="fp-map-top-row">
            <h3 class="card-title fp-title-desktop">${mapTitleDesktop}</h3>
            <h3 class="card-title fp-title-mobile">${mapTitleMobile}</h3>
            <div class="fp-map-controls-desktop">
              <div class="segmented" id="fp-map-mode-toggle">
                <button type="button" data-mode="heatmap" class="${mapMode === 'heatmap' ? 'active' : ''}">热力图</button>
                <button type="button" data-mode="tracks" class="${mapMode === 'tracks' ? 'active' : ''}">轨迹线网</button>
              </div>
            </div>
          </div>
          <span class="card-subtitle fp-map-sub">${mapSubtitle}</span>
          <div class="fp-map-days-wrap">
            <div class="segmented fp-days-seg" id="fp-track-days-toggle" title="切换汇总账单与轨迹线网时间窗口">
              <button type="button" data-days="30" class="${trackDays === 30 ? 'active' : ''}">近30天</button>
              <button type="button" data-days="90" class="${trackDays === 90 ? 'active' : ''}">近90天</button>
              <button type="button" data-days="365" class="${trackDays === 365 ? 'active' : ''}">近1年</button>
              <button type="button" data-days="0" class="${trackDays === 0 ? 'active' : ''}">全部</button>
            </div>
          </div>
        </div>
        <div id="footprint-heatmap-box" class="map-box lg"></div>
        ${summaryBarHtml}
      </div>

      <div class="grid-2" style="align-items:start;">
        <div class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">足迹行政区分布</h3>
              <span class="card-subtitle">${escapeHtml(scopeLabel)} · 共 ${districts.length} 个区县 / ${fmtSep(places.total_trips || 0, 0)} ${escapeHtml(unitLabel)}</span>
            </div>
          </div>
          ${districtBarsHtml ? `<div class="dest-bar-list" id="fp-dist-list">${districtBarsHtml}</div>${distToggleHtml}` : '<div class="empty-state">暂无行政区统计</div>'}
        </div>

        <div class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">常去地点排行榜 (Top 15)</h3>
              <span class="card-subtitle">${escapeHtml(scopeLabel)} · 同名同区地址已自动合并</span>
            </div>
          </div>
          ${topPlacesRows ? `
            <div class="table-wrap">
              <table class="data-table">
                <thead><tr><th>排名</th><th>地点</th><th>区县 / 城市</th><th>到达趟数</th><th class="fp-recent-col">最近到访</th></tr></thead>
                <tbody>${topPlacesRows}</tbody>
              </table>
            </div>
          ` : '<div class="empty-state">暂无常去地点记录</div>'}
        </div>
      </div>
    `;

    document.getElementById('fp-map-mode-toggle')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-mode]');
      if (!btn || btn.dataset.mode === STATE.footprintMapMode) return;
      STATE.footprintMapMode = btn.dataset.mode;
      loadDrivesFootprintPane();
    });
    document.getElementById('fp-track-days-toggle')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-days]');
      if (!btn) return;
      const d = Number(btn.dataset.days);
      if (d === STATE.footprintTrackDays) return;
      STATE.footprintTrackDays = d;
      loadDrivesFootprintPane();
    });

    document.getElementById('fp-dist-toggle-btn')?.addEventListener('click', (e) => {
      STATE.footprintDistrictsOpen = !STATE.footprintDistrictsOpen;
      const open = STATE.footprintDistrictsOpen;
      const listEl = document.getElementById('fp-dist-list');
      if (listEl) {
        listEl.innerHTML = (open ? districts : districts.slice(0, 10)).map(renderDistRow).join('');
      }
      e.currentTarget.textContent = open ? '收起至 Top 10 ▴' : `展开全部 ${districts.length} 个行政区 ▾`;
    });

    // Protect AMap / Leaflet against blank screen inside newly revealed tab container
    destroyMapInstance('footprint');
    const mapEl = document.getElementById('footprint-heatmap-box');
    const hasTracks = mapMode === 'tracks' && tracksRes && Array.isArray(tracksRes.tracks) && tracksRes.tracks.length > 0;
    const hasCells = mapMode !== 'tracks' && heatmap.cells && heatmap.cells.length > 0;
    if (mapEl && (hasTracks || hasCells)) {
      const initCenter = hasTracks && tracksRes.tracks[0].p?.length
        ? [tracksRes.tracks[0].p[0][0], tracksRes.tracks[0].p[0][1]]
        : [heatmap.cells[0].latitude, heatmap.cells[0].longitude];
      const m = await mapAdapter.createMap(mapEl, { center: initCenter, zoom: 11 });
      if (m) {
        if (hasTracks) {
          await m.renderTrackNetwork(tracksRes.tracks, {
            coordSystem: tracksRes.coord_system || 'gcj02',
            bounds: tracksRes.bounds,
            color: SEMANTIC_COLORS.driving,
            opacity: 0.45,
            weight: 2.2,
          });
        } else {
          await m.renderHeatmap(heatmap.cells, { gridStepM: heatmap.grid_step_m });
        }
        STATE.maps.footprint = m;
        requestAnimationFrame(() => {
          try { m.resize?.(); } catch (_) {}
          try { m.map?.resize?.(); } catch (_) {}
          try { m.map?.invalidateSize?.(); } catch (_) {}
        });
        setTimeout(() => {
          try { m.resize?.(); } catch (_) {}
          try { m.map?.resize?.(); } catch (_) {}
          try { m.map?.invalidateSize?.(); } catch (_) {}
        }, 160);
      }
    } else if (mapEl) {
      mapEl.innerHTML = mapMode === 'tracks'
        ? '<div class="empty-state"><strong>该时间窗暂无有效轨迹线网</strong>可尝试切换「近 90 天」或「全部」</div>'
        : '<div class="empty-state"><strong>暂无足迹热力网格</strong>导入历史轨迹后自动生成毫秒级热力图</div>';
    }
  } catch (err) {
    if (err.status !== 401) {
      pane.innerHTML = `<div class="card empty-state"><strong>加载足迹与热力图失败</strong>${escapeHtml(err.message)}</div>`;
    }
  }
}

async function loadFootprintView(onlyCharts = false) {
  const container = document.getElementById('footprint-content');
  try {
    if (onlyCharts) {
      if (STATE.lastAuditTimeline) {
        renderAuditTimelineContent(document.getElementById('audit-timeline-body'), STATE.lastAuditTimeline);
      }
      return;
    }

    const [drain, timeline, diagnostics, accessStats] = await Promise.all([
      apiFetch(`/api/drain/parked?days=${STATE.drainDays}&limit=0`),
      apiFetch(`/api/audit/timeline?hours=${STATE.auditHours}`).catch(() => null),
      apiFetch('/api/audit/diagnostics?days=7').catch(() => null),
      apiFetch(`/api/audit/access-stats?hours=${STATE.accessHours}&filter_mode=${encodeURIComponent(STATE.accessFilterMode)}`).catch(() => null),
    ]);
    STATE.lastAuditTimeline = timeline;
    if (timeline) {
      if (STATE.auditHours === 720) {
        STATE.lastAuditTimeline30d = timeline;
      } else if (STATE.auditHours === 168) {
        STATE.lastAuditTimeline7d = timeline;
      } else {
        STATE.lastAuditTimeline24h = timeline;
      }
    }
    STATE.lastAuditDiagnostics = diagnostics;
    STATE.lastAuditAccessStats = accessStats;
    STATE.lastParkedDrain = drain;
    STATE.drainVisibleLimit = null;
    const briefingBtn = document.getElementById('generate-briefing-btn');
    if (briefingBtn) briefingBtn.disabled = !(drain || diagnostics || timeline || accessStats);
    if (timeline?.window_end) {
      const endMs = parseUtcTimestampMs(timeline.window_end);
      if (STATE.auditHours === 720 && timeline?.window_start) {
        STATE.auditTimeline30dWindow = { startMs: parseUtcTimestampMs(timeline.window_start), endMs };
      } else if (STATE.auditHours === 168 && timeline?.window_start) {
        STATE.auditTimeline7dWindow = { startMs: parseUtcTimestampMs(timeline.window_start), endMs };
      }
      if (!Number.isNaN(endMs)) {
        if (!STATE.auditTimeline30dWindow) STATE.auditTimeline30dWindow = { startMs: endMs - 720 * 3600 * 1000, endMs };
        if (!STATE.auditTimeline7dWindow) STATE.auditTimeline7dWindow = { startMs: endMs - 168 * 3600 * 1000, endMs };
      }
    }

    const activeWakeCount = Number(accessStats?.active_wake_requests || 0);
    const accessWinLabel = STATE.accessHours === 168 ? '近 7 天' : '近 24 小时';
    const accessLastStr = accessStats?.last_access_local ? accessStats.last_access_local.slice(5, 19) : '无记录';
    const accessHasAlert = activeWakeCount > 0;

    container.innerHTML = `
      <!-- 1. Conclusion: Drain Trap Auto-Diagnostics & Score -->
      ${renderDiagnosticsCard(diagnostics)}

      <!-- 2. Timeline: 24h / 7d / 30d State & Wake Timeline -->
      <div class="card" id="audit-timeline-card">
        <div class="card-header">
          <div>
            <h3 class="card-title">休眠 / 唤醒状态时间轴</h3>
            <span class="card-subtitle">红色高亮标注异常外部唤醒，偶发短时无掉电唤醒不扣分 · 点击下方 30 天内掉电明细可反向成组定位</span>
          </div>
          <div class="segmented" id="audit-timeline-toggle">
            <button type="button" data-hours="24" class="${STATE.auditHours === 24 ? 'active' : ''}">24h</button>
            <button type="button" data-hours="168" class="${STATE.auditHours === 168 ? 'active' : ''}">7天</button>
            <button type="button" data-hours="720" class="${STATE.auditHours === 720 ? 'active' : ''}">30天</button>
          </div>
        </div>
        <div id="audit-timeline-body"></div>
      </div>

      <!-- 3. Attribution: Fine-Grained Parked Drain Breakdown (single card, synced time window) -->
      <div id="drain-breakdown-section">${renderDrainBreakdownCard(drain)}</div>

      <!-- 4. Evidence: Recent Parked Drain Events (split rows, 100% reconciled) -->
      <div id="drain-table-section">${renderParkedDrainTableCard(drain)}</div>

      <!-- 5. Self-Proof Log (collapsed by default unless active wake alert) -->
      <details class="card audit-access-details"${accessHasAlert ? ' open' : ''}>
        <summary>
          <div>
            <h3 class="card-title" style="display:inline;">采集器访问自证日志</h3>
            <span class="card-subtitle" style="margin-left:8px;">${escapeHtml(accessWinLabel)} ${activeWakeCount} 次主动唤醒 · 最近访问 ${escapeHtml(accessLastStr)} · 展开日志</span>
          </div>
          <span class="badge ${accessHasAlert ? 'badge-red' : 'badge-green'}">${accessHasAlert ? `异常：${activeWakeCount} 次唤醒` : '0 次主动唤醒'}</span>
        </summary>
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:12px;">
          <div class="segmented" id="access-stats-filter">
            <button type="button" data-filter="all" class="${STATE.accessFilterMode === 'all' ? 'active' : ''}">全部</button>
            <button type="button" data-filter="non_light" class="${STATE.accessFilterMode === 'non_light' ? 'active' : ''}">仅全量与异常</button>
          </div>
          <div class="segmented" id="access-stats-toggle">
            <button type="button" data-hours="24" class="${STATE.accessHours === 24 ? 'active' : ''}">24h</button>
            <button type="button" data-hours="168" class="${STATE.accessHours === 168 ? 'active' : ''}">7天</button>
          </div>
        </div>
        <div id="access-stats-body"></div>
      </details>
    `;

    renderAuditTimelineContent(document.getElementById('audit-timeline-body'), timeline);
    renderAccessStatsContent(document.getElementById('access-stats-body'), accessStats);

    bindDrainDynamicEvents(document.getElementById('drain-breakdown-section'));
    bindDrainDynamicEvents(document.getElementById('drain-table-section'));

    const diagChecklistBtn = document.getElementById('diag-checklist-toggle');
    const diagChecklistPanel = document.getElementById('diag-checklist-panel');
    const diagChecklistText = document.getElementById('diag-checklist-toggle-text');
    if (diagChecklistBtn && diagChecklistPanel) {
      diagChecklistBtn.addEventListener('click', () => {
        const currentOpen = diagChecklistBtn.classList.contains('open');
        const nextOpen = !currentOpen;
        STATE.diagChecklistOpen = nextOpen;
        diagChecklistBtn.classList.toggle('open', nextOpen);
        diagChecklistBtn.setAttribute('aria-expanded', nextOpen ? 'true' : 'false');
        diagChecklistPanel.classList.toggle('open', nextOpen);
        const itemCount = Array.isArray(diagnostics?.vehicle_checklist) ? diagnostics.vehicle_checklist.length : 4;
        if (diagChecklistText) {
          diagChecklistText.textContent = `${nextOpen ? '收起' : '展开'}车机端排查指引（${itemCount} 项）`;
        }
      });
    }

    document.getElementById('audit-timeline-toggle')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-hours]');
      if (!btn) return;
      const rawH = Number(btn.dataset.hours);
      const h = rawH === 720 ? 720 : (rawH === 168 ? 168 : 24);
      document.querySelectorAll('#audit-timeline-toggle button').forEach((b) => b.classList.toggle('active', b === btn));
      refreshAuditTimelineCard(h);
    });

    document.getElementById('access-stats-toggle')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-hours]');
      if (!btn) return;
      const h = Number(btn.dataset.hours) === 168 ? 168 : 24;
      document.querySelectorAll('#access-stats-toggle button').forEach((b) => b.classList.toggle('active', b === btn));
      refreshAccessStatsCard(h, STATE.accessFilterMode);
    });

    document.getElementById('access-stats-filter')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-filter]');
      if (!btn) return;
      const fm = btn.dataset.filter === 'non_light' ? 'non_light' : 'all';
      document.querySelectorAll('#access-stats-filter button').forEach((b) => b.classList.toggle('active', b === btn));
      refreshAccessStatsCard(STATE.accessHours, fm);
    });
  } catch (err) {
    if (err.status !== 401) {
      container.innerHTML = `<div class="card empty-state"><strong>加载休眠与掉电分析失败</strong>${escapeHtml(err.message)}</div>`;
    }
  }
}

// ---------------------------------------------------------------------------
// 6. Reports & OTA View
// ---------------------------------------------------------------------------

function initReportYearSelect() {
  const sel = document.getElementById('report-year-select');
  if (!sel || sel.options.length > 0) return;
  const nowYear = new Date().getFullYear();
  for (let y = nowYear; y >= 2022; y -= 1) {
    const opt = document.createElement('option');
    opt.value = String(y);
    opt.textContent = `${y} 年`;
    sel.appendChild(opt);
  }
}

async function loadReportsView() {
  initReportYearSelect();
  const container = document.getElementById('reports-content');
  const yearVal = document.getElementById('report-year-select')?.value;
  const monthVal = document.getElementById('report-month-select')?.value;

  const params = new URLSearchParams();
  if (yearVal) params.set('year', yearVal);
  if (monthVal) params.set('month', monthVal);

  try {
    const [report, updates] = await Promise.all([
      apiFetch(`/api/reports/summary?${params.toString()}`),
      apiFetch('/api/updates'),
    ]);
    STATE.reportData = report;
    STATE.reportUpdates = updates;
    const briefBtn = document.getElementById('generate-report-briefing-btn');
    if (briefBtn) briefBtn.disabled = false;

    const yearSel = document.getElementById('report-year-select');
    if (yearSel && report.year && ![...yearSel.options].some((o) => o.value === String(report.year))) {
      const opt = document.createElement('option');
      opt.value = String(report.year);
      opt.textContent = `${report.year} 年`;
      yearSel.prepend(opt);
      yearSel.value = String(report.year);
    }

    const sym = report.currency_symbol || '¥';
    const periodTitle = report.period_type === 'month'
      ? `${report.year} 年 ${Number(report.month)} 月用车报告`
      : `${report.year || report.period} 年度用车报告`;
    const sleepRate = report.sleep_rate_pct ?? report.sleep_ratio_pct;
    const sleepDetailFull = (report.asleep_pct != null || report.offline_pct != null)
      ? `休眠 ${fmtNum(report.asleep_pct, 1)}% (${fmtSep(report.asleep_hours, 0)}h) · 深睡 ${fmtNum(report.offline_pct, 1)}% (${fmtSep(report.offline_hours, 0)}h)`
      : '';
    const monthlyBreakdown = Array.isArray(report.monthly_breakdown) ? report.monthly_breakdown : [];

    const otaTableRows = (updates.items || [])
      .map((u) => {
        const ver = u.version || '未知版本';
        const durText = u.duration_min != null && Number(u.duration_min) > 0
          ? fmtDuration(u.duration_min)
          : '未记录';
        const gapText = u.gap_from_prev_label || '--';
        const rangeText = u.avg_full_rated_range_km != null ? `${fmtNum(u.avg_full_rated_range_km, 1)} km` : '--';
        const tempVal = u.avg_outside_temp;
        const tempHtml = tempVal != null
          ? `<span style="color:${getTempColor(tempVal)};font-weight:600;">${fmtNum(tempVal, 1)} °C</span>`
          : '--';
        return `
      <tr>
        <td><div class="ota-ver-cell"><button type="button" class="ota-ver-link" data-ota-ver="${escapeHtml(ver)}" data-ota-prev-ver="${escapeHtml(u.prev_version || '')}" title="点击查看离线图文发行说明与个人备注">${escapeHtml(ver)}</button></div></td>
        <td class="audit-tl-mono">${escapeHtml((u.start_date_local || '--').slice(0, 16))}</td>
        <td>${escapeHtml(durText)}</td>
        <td>${escapeHtml(gapText)}</td>
        <td>${u.charge_count ? `${u.charge_count} 次` : '0 次'}</td>
        <td><strong>${escapeHtml(rangeText)}</strong></td>
        <td>${tempHtml}</td>
      </tr>`;
      })
      .join('');
    const otaMobileCards = (updates.items || [])
      .map((u) => {
        const ver = u.version || '未知版本';
        const durText = u.duration_min != null && Number(u.duration_min) > 0 ? fmtDuration(u.duration_min) : '未记录';
        const gapText = u.gap_from_prev_label ? `隔${u.gap_from_prev_label.replace(/\s+/g, '')}` : '--';
        const rangeText = u.avg_full_rated_range_km != null ? `${fmtNum(u.avg_full_rated_range_km, 1)} km` : '--';
        const tempVal = u.avg_outside_temp;
        const tempHtml = tempVal != null
          ? `<span style="color:${getTempColor(tempVal)};font-weight:700;">${fmtNum(tempVal, 1)} °C</span>`
          : '--';
        return `
      <div class="ota-mcard" data-ota-ver="${escapeHtml(ver)}" data-ota-prev-ver="${escapeHtml(u.prev_version || '')}" role="button" tabindex="0">
        <div class="ota-mcard-head">
          <span class="ota-mcard-ver">${escapeHtml(ver)} ›</span>
          <span class="ota-mcard-date">${escapeHtml((u.start_date_local || '--').slice(0, 16))}</span>
        </div>
        <div class="ota-mcard-grid">
          <div class="ota-mstat"><span class="ota-mstat-lbl">满电均续航</span><span class="ota-mstat-val">${escapeHtml(rangeText)}</span></div>
          <div class="ota-mstat"><span class="ota-mstat-lbl">同期均温</span><span class="ota-mstat-val">${tempHtml}</span></div>
          <div class="ota-mstat"><span class="ota-mstat-lbl">服役充电</span><span class="ota-mstat-val">${u.charge_count ? `${u.charge_count} 次` : '0 次'}</span></div>
          <div class="ota-mstat"><span class="ota-mstat-lbl">耗时 / 间隔</span><span class="ota-mstat-val">${escapeHtml(`${durText} · ${gapText}`)}</span></div>
        </div>
      </div>`;
      })
      .join('');
    const timelineHtml = otaTableRows
      ? `<div class="table-wrap ota-desktop-table-wrap"><table class="data-table ota-health-table"><thead><tr><th>固件版本</th><th>安装时间</th><th>升级耗时</th><th>距上次间隔</th><th>服役充电</th><th>满电均续航</th><th>同期均温 ${tipIcon('按该版本服役期内的行程/充电车外均温统计，防止把冬季低温自然缩水误判为固件锁续航。')}</th></tr></thead><tbody>${otaTableRows}</tbody></table></div><div class="ota-mobile-cards">${otaMobileCards}</div>`
      : '';

    const fmtReportRoute = (d) => {
      if (!d) return '暂无记录';
      const s = d.start_address_short || d.start_address || '';
      const e = d.end_address_short || d.end_address || '';
      if (s && e) return `${s} → ${e}`;
      return s || e || (d.start_date_local || '').slice(0, 10);
    };
    const mkReportDriveAttr = (d) => (d && d.drive_id ? ` data-report-drive-id="${d.drive_id}" tabindex="0" role="button"` : '');
    const mkReportDriveHint = (d) => (d && d.drive_id ? '<span class="report-drive-hint">查看行程 ↗</span>' : '');

    const topPlace = report.top_place || report.most_visited_place || null;
    const topPlaceHasCoords = Boolean(
      topPlace && topPlace.latitude != null && topPlace.longitude != null &&
      !Number.isNaN(Number(topPlace.latitude)) && !Number.isNaN(Number(topPlace.longitude))
    );
    const chartTitle = report.period_type === 'month'
      ? `${report.year} 年 ${report.month} 月度行驶里程与平均电耗汇总`
      : `${report.year} 年度行驶里程与平均电耗汇总`;
    const chartSubtitle = report.period_type === 'month'
      ? `展示 ${report.year} 年 1–12 月走势对照，方便查看 ${report.month} 月在全年中的里程、电耗与电费位置`
      : `展示 ${report.year} 年 1–12 月行驶里程、充入电量、平均电耗（度/百公里）与月度电费`;

    const asleepPctVal = Math.max(0, Math.min(100, Number(report.asleep_pct || 0)));
    const offlinePctVal = Math.max(0, Math.min(100 - asleepPctVal, Number(report.offline_pct || 0)));
    const rDist = Number(report.total_distance_km || 0);
    const rCost = Number(report.total_charge_cost || 0);
    const rAdded = Number(report.total_energy_added_kwh || 0);
    const rIce = Number(report.ice_cost_estimate || 0);
    const rSave = Number(report.savings_vs_ice || 0);
    const rCostPerKm = rDist > 0 && rCost > 0 ? rCost / rDist : null;
    const rSaveRate = rIce > 0 && rSave > 0 ? Math.round((rSave / rIce) * 100) : null;
    const rAvgPrice = rAdded > 0 && rCost > 0 ? rCost / rAdded : null;
    const rEarthLaps = rDist > 0 ? rDist / 40075 : null;
    const rDriveHours = Number(report.drive_duration_min || 0) / 60;
    // Estimate CO2 reduction vs ICE (8.5L/100km × 2.31 kg CO2/L)
    const rCo2Tons = rDist > 0 ? (rDist * 0.085 * 2.31) / 1000 : null;
    const carModelRaw = String(STATE.overview?.car?.model || '').trim().toUpperCase();
    const carModelShort = carModelRaw ? (carModelRaw.startsWith('MODEL') ? carModelRaw : `Model ${carModelRaw}`) : 'Model Y';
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
    const extremeDrive = useWarmExtreme ? report.hottest_drive : report.coldest_drive;
    const wrappedEyebrow = report.period_type === 'month' ? 'TESLA PULSE · MONTHLY WRAPPED' : 'TESLA PULSE · ANNUAL WRAPPED';
    const wrappedTitle = report.period_type === 'month'
      ? `${report.year} 年 ${Number(report.month)} 月用车报告`
      : `${report.year || report.period} 年度用车报告`;

    const icoRoute = '<svg class="report-hl-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="6" cy="19" r="2"/><circle cx="18" cy="5" r="2"/><path d="M8 19h8.5a3.5 3.5 0 0 0 0-7h-9a3.5 3.5 0 0 1 0-7H16"/></svg>';
    const icoCold = '<svg class="report-hl-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="12" y1="2" x2="12" y2="22"/><line x1="2" y1="12" x2="22" y2="12"/><path d="m20 16-4-4 4-4"/><path d="m4 8 4 4-4 4"/><path d="m16 4-4 4-4-4"/><path d="m8 20 4-4 4 4"/></svg>';
    const icoSun = '<svg class="report-hl-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><line x1="12" y1="2" x2="12" y2="4"/><line x1="12" y1="20" x2="12" y2="22"/><line x1="4.93" y1="4.93" x2="6.34" y2="6.34"/><line x1="17.66" y1="17.66" x2="19.07" y2="19.07"/><line x1="2" y1="12" x2="4" y2="12"/><line x1="20" y1="12" x2="22" y2="12"/><line x1="4.93" y1="19.07" x2="6.34" y2="17.66"/><line x1="17.66" y1="6.34" x2="19.07" y2="4.93"/></svg>';
    const icoSpeed = '<svg class="report-hl-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m12 14 4-4"/><path d="M3.34 19a10 10 0 1 1 17.32 0"/></svg>';
    const icoPin = '<svg class="report-hl-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/></svg>';

    container.innerHTML = `
      <div class="wrapped-poster">
        <div class="wrapped-glow" aria-hidden="true"></div>
        <div class="wrapped-head">
          <div class="wrapped-head-left">
            <div class="wrapped-eyebrow">${wrappedEyebrow}</div>
            <div class="wrapped-car-line">${escapeHtml(STATE.overview?.car?.name || '我的特斯拉')} · ${escapeHtml(carModelShort)}</div>
            <h3 class="wrapped-title">${escapeHtml(wrappedTitle)}</h3>
          </div>
          <div class="wrapped-badges">
            ${rCostPerKm != null ? `<div class="wrapped-pill"><span>每公里电费</span><strong>${escapeHtml(sym)}${fmtNum(rCostPerKm, 2)}</strong></div>` : ''}
            ${rCo2Tons != null && rCo2Tons >= 0.01 ? `<div class="wrapped-pill is-eco" title="按同程油车 8.5L/100km × 2.31kg CO₂/L 估算环保贡献"><span>减碳约</span><strong>${fmtNum(rCo2Tons, 2)} 吨</strong></div>` : ''}
          </div>
        </div>

        <div class="wrapped-bento">
          <div class="wrapped-hero-dist">
            <div class="wrapped-cell-lbl">总行驶里程</div>
            <div class="wrapped-big-num">${fmtSep(rDist, 1)} <small>km</small></div>
            <div class="wrapped-dist-divider"></div>
            <div class="wrapped-dist-meta">
              <span>累计 <strong>${fmtSep(report.drive_count || 0, 0)}</strong> 趟行程</span>
              <span>共驾驶 <strong>${fmtSep(rDriveHours, 0)}</strong> 小时</span>
            </div>
            ${rEarthLaps != null && rEarthLaps >= 0.01 ? `<div class="wrapped-earth-chip">≈ 绕地球 <strong>${fmtNum(rEarthLaps, 2)}</strong> 圈</div>` : ''}
          </div>

          <div class="wrapped-quad">
            <div class="wrapped-tile">
              <div class="wrapped-cell-lbl">比油车节省</div>
              <div class="wrapped-tile-val is-green">${escapeHtml(sym)}${fmtSep(rSave, 0)}</div>
              <div class="wrapped-tile-sub">${rSaveRate != null ? `省 ${rSaveRate}% · ` : ''}油费 ${escapeHtml(sym)}${fmtSep(rIce, 0)}</div>
            </div>
            <div class="wrapped-tile">
              <div class="wrapped-cell-lbl">${report.period_type === 'month' ? '当月总电费' : '年度总电费'}</div>
              <div class="wrapped-tile-val">${escapeHtml(sym)}${fmtSep(rCost, 0)}</div>
              <div class="wrapped-tile-sub">${rCostPerKm != null ? `折合 ${escapeHtml(sym)}${fmtNum(rCostPerKm, 2)} / km` : '暂无里程单价'}</div>
            </div>
            <div class="wrapped-tile">
              <div class="wrapped-cell-lbl">累计充入电量</div>
              <div class="wrapped-tile-val">${fmtSep(rAdded, 1)} <small>度</small></div>
              <div class="wrapped-tile-sub">共 ${fmtSep(report.charge_count || 0, 0)} 次${rAvgPrice != null ? ` · ${escapeHtml(sym)}${fmtNum(rAvgPrice, 2)}/度` : ''}</div>
            </div>
            <div class="wrapped-tile">
              <div class="wrapped-cell-lbl">${rAch != null ? '里程达成率' : '平均电耗'}</div>
              <div class="wrapped-tile-val${rAch != null ? (rAch >= 85 ? ' is-green' : rAch >= 70 ? ' is-cyan' : ' is-amber') : ''}">${rAch != null ? `${fmtNum(rAch, 1)}%` : (rAvgCons != null ? `${fmtNum(rAvgCons, 1)} <small>度/百km</small>` : '--')}</div>
              ${rAch != null ? `
                <div class="report-ach-bar" aria-hidden="true">
                  <span class="report-ach-bar-fill" style="width:${achBarPct.toFixed(1)}%;"></span>
                </div>
                <div class="wrapped-tile-sub">${rAvgCons != null ? `平均电耗 ${fmtNum(rAvgCons, 1)} 度/百公里` : '实跑 ÷ 表显消耗'}</div>
              ` : '<div class="wrapped-tile-sub">每百公里综合电耗</div>'}
            </div>
          </div>
        </div>
      </div>

      <div class="report-highlights-grid" style="margin-bottom:18px;">
        <div class="kpi-card report-drive-card${report.longest_drive?.drive_id ? ' clickable' : ''}"${mkReportDriveAttr(report.longest_drive)}>
          <div class="kpi-label"><span class="report-hl-title">${icoRoute}最远单次行程</span>${mkReportDriveHint(report.longest_drive)}</div>
          <div class="kpi-value">${report.longest_drive ? `${fmtSep(report.longest_drive.distance_km, 1)} km` : '--'}</div>
          <div class="kpi-sub">${escapeHtml(fmtReportRoute(report.longest_drive))}</div>
        </div>
        <div class="kpi-card report-drive-card${extremeDrive?.drive_id ? ' clickable' : ''}"${mkReportDriveAttr(extremeDrive)}>
          <div class="kpi-label"><span class="report-hl-title">${useWarmExtreme ? `${icoSun}最热出发记录` : `${icoCold}最冷出发记录`}</span>${mkReportDriveHint(extremeDrive)}</div>
          <div class="kpi-value" style="color:${useWarmExtreme ? '#f97316' : '#38bdf8'};">${extremeDrive ? `${fmtNum(extremeDrive.outside_temp_avg, 1)} °C` : '--'}</div>
          <div class="kpi-sub">${extremeDrive ? escapeHtml(`${(extremeDrive.start_date_local || '').slice(0, 10)} · ${fmtReportRoute(extremeDrive)}`) : '暂无记录'}</div>
        </div>
        <div class="kpi-card report-drive-card${report.max_speed_drive?.drive_id ? ' clickable' : ''}"${mkReportDriveAttr(report.max_speed_drive)}>
          <div class="kpi-label"><span class="report-hl-title">${icoSpeed}最高时速</span>${mkReportDriveHint(report.max_speed_drive)}</div>
          <div class="kpi-value">${report.max_speed_drive ? `${report.max_speed_drive.speed_max} km/h` : '--'}</div>
          <div class="kpi-sub">${report.max_speed_drive ? escapeHtml(`${(report.max_speed_drive.start_date_local || '').slice(0, 10)} · ${fmtReportRoute(report.max_speed_drive)}`) : '暂无记录'}</div>
        </div>
        <div class="kpi-card report-drive-card${topPlaceHasCoords ? ' clickable' : ''}"${topPlaceHasCoords ? ' id="report-top-place-card" tabindex="0" role="button"' : ''}>
          <div class="kpi-label"><span class="report-hl-title">${icoPin}最常到访地点</span>${topPlaceHasCoords ? '<span class="report-drive-hint">查看地点 ↗</span>' : ''}</div>
          <div class="kpi-value">${topPlace ? `${fmtSep(topPlace.visit_count, 0)} 次` : '--'}</div>
          <div class="kpi-sub" title="${escapeHtml(topPlace?.full_address || topPlace?.display_name || '')}">${topPlace ? escapeHtml(topPlace.address_short || topPlace.name || topPlace.display_name) : '暂无记录'}</div>
        </div>
      </div>

      ${monthlyBreakdown.length ? `
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">${escapeHtml(chartTitle)}</h3>
            <span class="card-subtitle">${escapeHtml(chartSubtitle)}</span>
          </div>
        </div>
        <div id="reports-monthly-chart" class="chart-box"></div>
      </div>
      ` : ''}

      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">OTA 固件升级与续航/气温体检 (${updates.total_updates || 0})</h3>
            <span class="card-subtitle">点击任意版本号查看离线图文发行说明与个人备注</span>
          </div>
        </div>
        <div class="ota-kpi-grid">
          <div class="mini-stat">
            <div class="mini-stat-label">当前固件版本</div>
            <div class="mini-stat-value">${escapeHtml(updates.current_version || '--')}</div>
          </div>
          <div class="mini-stat">
            <div class="mini-stat-label">累计更新次数</div>
            <div class="mini-stat-value">${fmtSep(updates.total_updates || 0, 0)} 次</div>
          </div>
          <div class="mini-stat">
            <div class="mini-stat-label">中位更新间隔</div>
            <div class="mini-stat-value">${escapeHtml(updates.median_interval_label || '--')}</div>
            ${updates.avg_interval_label ? `<div class="charge-param-sub">平均间隔 ${escapeHtml(updates.avg_interval_label)}</div>` : ''}
          </div>
        </div>
        ${timelineHtml ? timelineHtml : '<div class="empty-state">暂无 OTA 升级记录</div>'}
      </div>
    `;

    if (monthlyBreakdown.length) {
      const monthlyEl = document.getElementById('reports-monthly-chart');
      if (monthlyEl) renderMonthlySummaryChart(monthlyEl, monthlyBreakdown, sym, STATE.theme);
    }

    container.querySelectorAll('[data-ota-ver]').forEach((btn) => {
      btn.addEventListener('click', () => openOtaNotesModal(btn.dataset.otaVer, false, btn.dataset.otaPrevVer || null));
    });
    container.querySelectorAll('[data-report-drive-id]').forEach((card) => {
      const go = () => openDriveDetailModal(Number(card.dataset.reportDriveId));
      card.addEventListener('click', go);
      card.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          go();
        }
      });
    });
    if (topPlaceHasCoords) {
      const tpCard = document.getElementById('report-top-place-card');
      const openTp = () => openReportPlaceMapModal(topPlace, report.period);
      tpCard?.addEventListener('click', openTp);
      tpCard?.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          openTp();
        }
      });
    }
  } catch (err) {
    if (err.status !== 401) {
      container.innerHTML = `<div class="card empty-state"><strong>加载年报与 OTA 失败</strong>${escapeHtml(err.message)}</div>`;
    }
  }
}

async function openReportPlaceMapModal(place, periodLabel) {
  const title = place?.address_short || place?.name || '常去地点';
  const fullAddr = place?.full_address || place?.display_name || title;
  const lastVisit = place?.last_visit_date ? String(place.last_visit_date).slice(0, 16) : '--';
  openModal(
    title,
    `${periodLabel || ''} · 最常到访地点定位`,
    `
      <div class="grid-3" style="margin-bottom:14px;">
        <div class="mini-stat"><div class="mini-stat-label">本周期到访次数</div><div class="mini-stat-value">${fmtSep(place?.visit_count || 0, 0)} 次</div></div>
        <div class="mini-stat"><div class="mini-stat-label">最近到访时间</div><div class="mini-stat-value">${escapeHtml(lastVisit)}</div></div>
        <div class="mini-stat"><div class="mini-stat-label">坐标 (WGS-84)</div><div class="mini-stat-value" style="font-family:var(--font-mono);font-size:12px;">${fmtNum(place?.latitude, 5)}, ${fmtNum(place?.longitude, 5)}</div></div>
      </div>
      <div class="report-place-addr">${escapeHtml(fullAddr)}</div>
      <div id="report-place-map" class="map-box md"></div>
    `
  );
  const mapEl = document.getElementById('report-place-map');
  if (!mapEl) return;
  const m = await mapAdapter.createMap(mapEl, {
    center: [Number(place.latitude), Number(place.longitude)],
    zoom: 15,
  });
  if (m) {
    m.setMarker({ latitude: Number(place.latitude), longitude: Number(place.longitude) }, title);
    STATE.maps.modal = m;
  } else {
    mapEl.innerHTML = '<div class="empty-state"><strong>地图引擎未配置</strong>请在「采集与设置」中配置高德或 Mapbox 密钥。</div>';
  }
}

function formatReportBriefingMarkdown(b) {
  const s = b.sym;
  const lines = [
    `# Tesla Pulse 用车报告（${b.periodLabel}）`,
    `> 车辆：${b.carName} ｜ 生成时间：${new Date().toLocaleString('zh-CN', { hour12: false })}`,
    '',
    `## 总览`,
    `- **综合评估**：${b.verdict}`,
    `- **总行驶里程**：${fmtSep(b.distKm, 1)} km（${fmtSep(b.driveCount, 0)} 趟 / ${fmtDuration(b.driveMin)}）`,
    `- **比油车净省**：${s}${fmtSep(b.savings, 2)}（电费 ${s}${fmtSep(b.chargeCost, 2)} vs 同里程油车估算 ${s}${fmtSep(b.iceCost, 2)}）`,
    '',
    `## 1. 出行与里程总账`,
    `- 总行驶里程 / 行程次数：${fmtSep(b.distKm, 1)} km / ${fmtSep(b.driveCount, 0)} 趟`,
    `- 累计驾驶时长：${fmtDuration(b.driveMin)}`,
    `- 最常到访地点：${b.topPlaceText}`,
    '',
    `## 2. 能耗与油电经济账`,
    `- 累计耗电 / 充入电量：${fmtSep(b.energyConsumed, 1)} 度 / ${fmtSep(b.energyAdded, 1)} 度（${fmtSep(b.chargeCount, 0)} 次）`,
    `- 平均百公里电耗：${b.avgKwh100 != null ? `${fmtNum(b.avgKwh100, 1)} 度/百公里` : '--'}`,
    `- 累计电费 / 同里程油车：${s}${fmtSep(b.chargeCost, 2)} / ${s}${fmtSep(b.iceCost, 2)}`,
    `- 累计节省油费：${s}${fmtSep(b.savings, 2)}`,
    '',
    `## 3. ${b.periodType === 'month' ? '当月' : '全年'}之最亮点`,
    `- 最远单次行程：${b.longestText}`,
    `- 最冷出发记录：${b.coldestText}`,
    `- 最高时速：${b.fastestText}`,
    `- 补能结构：快充 ${b.fastCnt} 次（${fmtNum(b.fastRatio, 1)}%） / 慢充 ${b.slowCnt} 次（${fmtNum(b.slowRatio, 1)}%）`,
    '',
    `## 4. 休眠健康与 OTA 演进`,
    `- 综合休眠率：${b.sleepRate != null ? `${fmtNum(b.sleepRate, 1)}%` : '--'}（休眠 ${fmtNum(b.asleepPct, 1)}% · 离线/深睡 ${fmtNum(b.offlinePct, 1)}%）`,
    `- 周期内最新固件：${b.latestFw || '--'}`,
    `- 累计 OTA 升级记录：${b.totalUpdates} 次（当前版本 ${b.currentFw || '--'}）`,
  ];
  return lines.join('\n');
}

function formatDrivesBriefingMarkdown(b) {
  const lines = [
    `# Tesla Pulse 行程与足迹简报`,
    `> 车辆：${b.carName} ｜ 生成时间：${new Date().toLocaleString('zh-CN', { hour12: false })}`,
    '',
    `## 总览`,
    `- **综合评估**：${b.verdict}`,
    `- **总行程 / 累计里程**：${fmtSep(b.totalDrives, 0)} 趟 / ${fmtSep(b.totalDistKm, 1)} km`,
    `- **综合电耗 / 达成率**：${b.avgCons != null ? `${fmtNum(b.avgCons, 1)} 度/百公里` : '--'} / ${b.avgEff != null ? `${fmtNum(b.avgEff, 1)}%` : '--'}`,
    '',
    `## 1. 行程总账（当前筛选）`,
    `- 行程总数：${fmtSep(b.totalDrives, 0)} 趟`,
    `- 累计里程 / 累计耗电：${fmtSep(b.totalDistKm, 1)} km / ${fmtSep(b.totalEnergyKwh, 1)} 度`,
    `- 综合电耗 / 综合达成率：${b.avgCons != null ? `${fmtNum(b.avgCons, 1)} 度/百公里` : '--'} / ${b.avgEff != null ? `${fmtNum(b.avgEff, 1)}%` : '--'}`,
    '',
    `## 2. 一箱电实跑表现`,
    `- 有效充放周期：${fmtSep(b.cycTotal, 0)} 个`,
    `- 单箱最长实跑：${fmtSep(b.cycMaxKm, 1)} km${b.cycMaxPeriod ? `（${b.cycMaxPeriod}）` : ''}`,
    `- 单箱均跑里程：${fmtSep(b.cycAvgKm, 1)} km`,
    `- 综合续航达成率：${b.cycEff != null ? `${fmtNum(b.cycEff, 1)}%` : '--'}`,
    '',
    `## 3. 足迹与常去地点`,
    `- 累计到达趟数：${fmtSep(b.fpTrips, 0)} ${b.fpUnit}`,
    `- 到访地点数 / 覆盖行政区：${fmtSep(b.fpAddrCount, 0)} 处 / ${fmtSep(b.fpDistCount, 0)} 个`,
    `- Top 3 常去地点：${b.top3Text}`,
    '',
    `## 4. 驾驶与温控特征（当前页 ${b.pageCnt} 条）`,
    `- 空调 / 加热(❄)占比：${b.snowRatioText}`,
    `- 平均气温区间：${b.tempRangeText}`,
    `- 最高极速：${b.maxSpeedText}`,
    `- 能耗观察：${b.obsText}`,
  ];
  return lines.join('\n');
}

async function openDrivesBriefingModal() {
  const missingTasks = [];
  if (!STATE.lastDrivesRes) {
    missingTasks.push(apiFetch('/api/drives?page=1&page_size=25&hide_short=true').then((r) => { STATE.lastDrivesRes = r; }).catch(() => null));
  }
  if (!STATE.lastCyclesRes) {
    missingTasks.push(apiFetch('/api/drives/cycles?limit=60').then((r) => { STATE.lastCyclesRes = r; }).catch(() => null));
  }
  if (!STATE.lastFootprintPlaces) {
    missingTasks.push(apiFetch('/api/footprint/places?limit=15').then((r) => { STATE.lastFootprintPlaces = r; }).catch(() => null));
  }
  if (missingTasks.length) {
    openModal('行程简报生成中...', '', '<div class="empty-state"><span class="spinner-inline"></span> 正在汇总行程、充放周期与足迹数据...</div>');
    await Promise.all(missingTasks);
  }

  const dr = STATE.lastDrivesRes || {};
  const ds = dr.summary || {};
  const dItems = dr.items || [];
  const cy = STATE.lastCyclesRes || {};
  const cs = cy.summary || {};
  const fp = STATE.lastFootprintPlaces || {};
  const fpUnit = fp.unit || '趟';
  const topPlaces = Array.isArray(fp.top_places) ? fp.top_places.slice(0, 3) : [];
  const top3Text = topPlaces.length
    ? topPlaces.map((p, i) => `${i + 1}. ${p.address_short || p.name || '未知'} (${fmtSep(p.visit_count, 0)}${fpUnit})`).join(' · ')
    : '--';

  const pageCnt = dItems.length;
  const snowCnt = dItems.filter((x) => x.has_cold_lock ?? x.show_snowflake).length;
  const temps = dItems.map((x) => x.outside_temp_avg).filter((v) => v != null && !Number.isNaN(Number(v))).map(Number);
  const speeds = dItems.map((x) => x.speed_max).filter((v) => v != null && !Number.isNaN(Number(v))).map(Number);
  const tempRangeText = temps.length ? `${fmtNum(Math.min(...temps), 1)} ~ ${fmtNum(Math.max(...temps), 1)} °C` : '--';
  const maxSpeedText = speeds.length ? `${Math.max(...speeds)} km/h` : '--';
  const snowRatio = pageCnt > 0 ? (snowCnt / pageCnt) * 100 : 0;
  const snowRatioText = pageCnt > 0 ? `${snowCnt} / ${pageCnt} 条 (${fmtNum(snowRatio, 1)}%)` : '--';
  const highConsCnt = dItems.filter((x) => x.avg_wh_per_km != null && Number(x.avg_wh_per_km) / 10 >= 25.0).length;
  const obsText = highConsCnt > 0
    ? `当前页有 ${highConsCnt} 趟高电耗 (≥25.0 度/百公里)，多与短途冷启/制热相关`
    : '当前页未见明显 ≥25.0 度/百公里高电耗异常行程';

  const b = {
    carName: STATE.overview?.car?.name || '我的特斯拉',
    totalDrives: Number(ds.total_drives ?? dr.total ?? 0),
    totalDistKm: Number(ds.total_distance_km || 0),
    totalEnergyKwh: Number(ds.total_energy_kwh || 0),
    avgCons: ds.avg_consumption_kwh_per_100km != null ? Number(ds.avg_consumption_kwh_per_100km) : null,
    avgEff: ds.avg_efficiency_pct != null ? Number(ds.avg_efficiency_pct) : null,
    cycTotal: Number(cs.total_cycles ?? cy.total_cycles ?? 0),
    cycMaxKm: Number(cs.max_distance_km || 0),
    cycMaxPeriod: cs.max_distance_period || null,
    cycAvgKm: Number(cs.avg_distance_km || 0),
    cycEff: cs.weighted_efficiency_pct != null ? Number(cs.weighted_efficiency_pct) : null,
    fpTrips: Number(fp.total_trips || 0),
    fpUnit,
    fpAddrCount: Number(fp.district_summary?.total_addresses || 0),
    fpDistCount: Array.isArray(fp.district_summary?.districts) ? fp.district_summary.districts.length : 0,
    top3Text,
    pageCnt,
    snowRatioText,
    tempRangeText,
    maxSpeedText,
    obsText,
    verdict: `累计 ${fmtSep(ds.total_drives ?? dr.total ?? 0, 0)} 趟行程共 ${fmtSep(ds.total_distance_km || 0, 1)} km，综合电耗 ${ds.avg_consumption_kwh_per_100km != null ? `${fmtNum(ds.avg_consumption_kwh_per_100km, 1)} 度/百公里` : '--'}，单箱最长实跑 ${fmtSep(cs.max_distance_km || 0, 1)} km。`,
  };
  const mdText = formatDrivesBriefingMarkdown(b);

  const html = `
    <div class="briefing-hero is-healthy">
      <div class="briefing-hero-score">
        <span class="briefing-score-num" style="color:var(--accent-blue);">${fmtSep(b.totalDistKm, 0)}<small style="font-size:13px;font-weight:600;margin-left:3px;">km</small></span>
      </div>
      <div class="briefing-hero-main">
        <div class="briefing-hero-badges">
          <span class="badge badge-blue">${fmtSep(b.totalDrives, 0)} 趟行程</span>
          <span class="badge badge-green">${b.avgCons != null ? `${fmtNum(b.avgCons, 1)} 度/百公里` : '--'}</span>
          <span class="badge badge-neutral">达成率 ${b.avgEff != null ? `${fmtNum(b.avgEff, 1)}%` : '--'}</span>
        </div>
        <p class="briefing-hero-verdict">${escapeHtml(b.verdict)}</p>
      </div>
    </div>

    <div class="briefing-grid">
      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">1. 行程总账（当前筛选）</h4>
          <span class="briefing-module-sub">${fmtSep(b.totalDrives, 0)} 趟</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">累计里程</span><span class="briefing-kv-v">${fmtSep(b.totalDistKm, 1)} km</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">累计耗电</span><span class="briefing-kv-v">${fmtSep(b.totalEnergyKwh, 1)} 度</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">综合电耗</span><span class="briefing-kv-v">${b.avgCons != null ? `${fmtNum(b.avgCons, 1)} 度/百公里` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">综合续航达成率</span><span class="briefing-kv-v">${b.avgEff != null ? `${fmtNum(b.avgEff, 1)}%` : '--'}</span></div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">2. 一箱电实跑表现</h4>
          <span class="briefing-module-sub">${fmtSep(b.cycTotal, 0)} 周期</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">有效充放周期</span><span class="briefing-kv-v">${fmtSep(b.cycTotal, 0)} 个</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">单箱最长实跑</span><span class="briefing-kv-v" style="color:var(--accent-green);">${fmtSep(b.cycMaxKm, 1)} km${b.cycMaxPeriod ? ` (${escapeHtml(b.cycMaxPeriod)})` : ''}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">单箱均跑里程</span><span class="briefing-kv-v">${fmtSep(b.cycAvgKm, 1)} km</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">综合续航达成率</span><span class="briefing-kv-v">${b.cycEff != null ? `${fmtNum(b.cycEff, 1)}%` : '--'}</span></div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">3. 足迹与常去地点</h4>
          <span class="briefing-module-sub">${fmtSep(b.fpDistCount, 0)} 个区县</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">累计到达趟数</span><span class="briefing-kv-v">${fmtSep(b.fpTrips, 0)} ${escapeHtml(b.fpUnit)}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">到访地点总数</span><span class="briefing-kv-v">${fmtSep(b.fpAddrCount, 0)} 处</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">覆盖行政区</span><span class="briefing-kv-v">${fmtSep(b.fpDistCount, 0)} 个</span></div>
          <div class="briefing-kv-sub" style="margin-top:4px;line-height:1.45;">Top 3：${escapeHtml(b.top3Text)}</div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">4. 驾驶与温控特征</h4>
          <span class="briefing-module-sub">当前页 ${b.pageCnt} 条</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">空调 / 加热(❄)占比</span><span class="briefing-kv-v">${escapeHtml(b.snowRatioText)}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">平均气温区间</span><span class="briefing-kv-v">${escapeHtml(b.tempRangeText)}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">最高极速</span><span class="briefing-kv-v">${escapeHtml(b.maxSpeedText)}</span></div>
          <div class="briefing-kv-sub" style="margin-top:4px;line-height:1.45;">${escapeHtml(b.obsText)}</div>
        </div>
      </section>
    </div>

    <div class="briefing-footer">
      <span class="briefing-footer-hint">纯前端汇总已加载行程、充放周期与足迹数据，零额外 Tesla API 请求</span>
      <div class="briefing-footer-actions">
        <button type="button" id="drives-briefing-copy-md-btn" class="btn btn-primary btn-sm">一键复制 Markdown 简报</button>
        <button type="button" id="drives-briefing-close-btn" class="btn btn-secondary btn-sm">关闭</button>
      </div>
    </div>
  `;

  openModal('行程与足迹简报', `${b.carName} · 全量 ${fmtSep(b.totalDrives, 0)} 趟`, html);
  const box = document.getElementById('modal-box');
  if (box) box.classList.add('modal-briefing');

  document.getElementById('drives-briefing-close-btn')?.addEventListener('click', closeModal);
  document.getElementById('drives-briefing-copy-md-btn')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    try {
      await copyTextWithFallback(mdText);
      btn.textContent = '✓ 已复制 Markdown';
      toast('已复制 Markdown 行程简报到剪贴板', 'success');
      setTimeout(() => {
        if (document.body.contains(btn)) btn.textContent = '一键复制 Markdown 简报';
      }, 2200);
    } catch (err) {
      toast(`复制失败：${err.message}`, 'error');
    }
  });
}

const GUIDE_SVG_SETUP_FLOW = `
<svg viewBox="0 0 680 124" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="3步启用 Tesla Pulse 流程图">
  <defs>
    <marker id="gp-arr-1" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
      <path d="M 0 1.5 L 8 5 L 0 8.5 z" fill="var(--text-tertiary)"/>
    </marker>
  </defs>
  <rect x="8" y="14" width="194" height="96" rx="12" fill="var(--bg-surface)" stroke="#e82127" stroke-opacity="0.45" stroke-width="1.5"/>
  <circle cx="34" cy="40" r="13" fill="#e82127" fill-opacity="0.14"/>
  <text x="34" y="45" text-anchor="middle" font-size="12" font-weight="700" fill="#e82127">1</text>
  <text x="56" y="44" font-size="13" font-weight="700" fill="var(--text-primary)">Tesla 账号授权</text>
  <text x="24" y="69" font-size="11" fill="var(--text-secondary)">本地获取 Refresh Token</text>
  <text x="24" y="88" font-size="11" fill="var(--text-tertiary)">自动无感刷新 Access Token</text>

  <line x1="208" y1="62" x2="236" y2="62" stroke="var(--text-tertiary)" stroke-width="1.6" marker-end="url(#gp-arr-1)"/>

  <rect x="243" y="14" width="194" height="96" rx="12" fill="var(--bg-surface)" stroke="#3b82f6" stroke-opacity="0.45" stroke-width="1.5"/>
  <circle cx="269" cy="40" r="13" fill="#3b82f6" fill-opacity="0.14"/>
  <text x="269" y="45" text-anchor="middle" font-size="12" font-weight="700" fill="#3b82f6">2</text>
  <text x="291" y="44" font-size="13" font-weight="700" fill="var(--text-primary)">高德地图 Key</text>
  <text x="259" y="69" font-size="11" fill="var(--text-secondary)">Web端 (JS API) + 安全密钥</text>
  <text x="259" y="88" font-size="11" fill="var(--text-tertiary)">轨迹纠偏 · 中文地名解析</text>

  <line x1="443" y1="62" x2="471" y2="62" stroke="var(--text-tertiary)" stroke-width="1.6" marker-end="url(#gp-arr-1)"/>

  <rect x="478" y="14" width="194" height="96" rx="12" fill="var(--bg-surface)" stroke="#10b981" stroke-opacity="0.45" stroke-width="1.5"/>
  <circle cx="504" cy="40" r="13" fill="#10b981" fill-opacity="0.14"/>
  <text x="504" y="45" text-anchor="middle" font-size="12" font-weight="700" fill="#10b981">3</text>
  <text x="526" y="44" font-size="13" font-weight="700" fill="var(--text-primary)">安装 PWA 与推送</text>
  <text x="494" y="69" font-size="11" fill="var(--text-secondary)">添加到主屏幕独立运行</text>
  <text x="494" y="88" font-size="11" fill="var(--text-tertiary)">开启锁屏实时通知提醒</text>
</svg>`;

const GUIDE_SVG_IOS_PWA = `
<svg viewBox="0 0 680 130" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="iOS Safari 添加到主屏幕 3 步流程">
  <defs>
    <marker id="gp-arr-2" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
      <path d="M 0 1.5 L 8 5 L 0 8.5 z" fill="var(--text-tertiary)"/>
    </marker>
  </defs>
  <rect x="10" y="12" width="192" height="106" rx="12" fill="var(--bg-surface)" stroke="var(--border-subtle)" stroke-width="1.5"/>
  <rect x="86" y="28" width="40" height="40" rx="10" fill="#3b82f6" fill-opacity="0.14"/>
  <path d="M106 38v16M99 45l7-7 7 7M96 54v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6" fill="none" stroke="#3b82f6" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
  <text x="106" y="87" text-anchor="middle" font-size="12.5" font-weight="700" fill="var(--text-primary)">1. 点 Safari 分享按钮</text>
  <text x="106" y="105" text-anchor="middle" font-size="10.8" fill="var(--text-tertiary)">屏幕底部中央向上箭头</text>

  <line x1="210" y1="65" x2="236" y2="65" stroke="var(--text-tertiary)" stroke-width="1.6" marker-end="url(#gp-arr-2)"/>

  <rect x="244" y="12" width="192" height="106" rx="12" fill="var(--bg-surface)" stroke="var(--border-subtle)" stroke-width="1.5"/>
  <rect x="320" y="28" width="40" height="40" rx="10" fill="#10b981" fill-opacity="0.14"/>
  <rect x="330" y="38" width="20" height="20" rx="4" fill="none" stroke="#10b981" stroke-width="2"/>
  <path d="M340 43v10M335 48h10" stroke="#10b981" stroke-width="2" stroke-linecap="round"/>
  <text x="340" y="87" text-anchor="middle" font-size="12.5" font-weight="700" fill="var(--text-primary)">2. 添加到主屏幕</text>
  <text x="340" y="105" text-anchor="middle" font-size="10.8" fill="var(--text-tertiary)">上滑菜单 → 点击「添加」</text>

  <line x1="444" y1="65" x2="470" y2="65" stroke="var(--text-tertiary)" stroke-width="1.6" marker-end="url(#gp-arr-2)"/>

  <rect x="478" y="12" width="192" height="106" rx="12" fill="var(--bg-surface)" stroke="var(--border-subtle)" stroke-width="1.5"/>
  <rect x="554" y="28" width="40" height="40" rx="10" fill="#111318" stroke="var(--border-subtle)" stroke-width="1"/>
  <path d="M565 40h18M574 40v18" stroke="#e82127" stroke-width="3" stroke-linecap="round"/>
  <text x="574" y="87" text-anchor="middle" font-size="12.5" font-weight="700" fill="var(--text-primary)">3. 从桌面图标打开</text>
  <text x="574" y="105" text-anchor="middle" font-size="10.8" fill="var(--text-tertiary)">全屏沉浸 + 支持锁屏推送</text>
</svg>`;

const GUIDE_SVG_ZERO_LOSS_STRIP = `
<svg viewBox="0 0 680 148" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="前置零掉电静置剥离原理示意图">
  <text x="16" y="22" font-size="12" font-weight="700" fill="var(--text-secondary)">剥离前（整段停放合并看，易误伤休眠底噪）</text>
  <rect x="16" y="32" width="530" height="28" rx="6" fill="#64748b" fill-opacity="0.22" stroke="#64748b" stroke-opacity="0.45"/>
  <text x="281" y="50" text-anchor="middle" font-size="11.5" fill="var(--text-primary)">深睡 / 离线 26.5 小时（含偶发短唤醒 0 掉电） · SOC 51% → 51%</text>
  <rect x="548" y="32" width="116" height="28" rx="6" fill="#f97316" fill-opacity="0.24" stroke="#f97316"/>
  <text x="606" y="50" text-anchor="middle" font-size="11" font-weight="600" fill="#f97316">预热 6m (-2%)</text>

  <path d="M340 66v14M334 74l6 6 6-6" fill="none" stroke="var(--text-tertiary)" stroke-width="1.6" stroke-linecap="round"/>

  <text x="16" y="96" font-size="12" font-weight="700" fill="var(--text-secondary)">剥离后（精准归因真实耗电尾段）</text>
  <rect x="16" y="106" width="530" height="28" rx="6" fill="transparent" stroke="#10b981" stroke-dasharray="5 4" stroke-width="1.4"/>
  <text x="281" y="124" text-anchor="middle" font-size="11" fill="#10b981">已过滤前置零掉电静置 26.5h（不计入真实耗电）</text>
  <rect x="548" y="106" width="116" height="28" rx="6" fill="#f97316" fill-opacity="0.24" stroke="#f97316" stroke-width="1.6"/>
  <text x="606" y="124" text-anchor="middle" font-size="11" font-weight="700" fill="#f97316">远程预热 -2%</text>
</svg>`;

const GUIDE_SVG_COLD_LOCK_FIFO = `
<svg viewBox="0 0 680 128" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="低温锁电 FIFO 回温释放闭环追踪示意图">
  <defs>
    <marker id="gp-arr-3" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
      <path d="M 0 1.5 L 8 5 L 0 8.5 z" fill="#06b6d4"/>
    </marker>
  </defs>
  <rect x="12" y="18" width="194" height="84" rx="11" fill="#06b6d4" fill-opacity="0.12" stroke="#06b6d4" stroke-width="1.5" stroke-dasharray="5 3"/>
  <text x="109" y="42" text-anchor="middle" font-size="12.5" font-weight="700" fill="#06b6d4">停放冻结：暂扣 2%</text>
  <text x="109" y="64" text-anchor="middle" font-size="11" fill="var(--text-primary)">表显 58% · 可用 56%</text>
  <text x="109" y="83" text-anchor="middle" font-size="10.5" fill="var(--text-tertiary)">非真实损耗（等待回温）</text>

  <line x1="212" y1="60" x2="238" y2="60" stroke="#06b6d4" stroke-width="1.8" marker-end="url(#gp-arr-3)"/>

  <rect x="245" y="18" width="190" height="84" rx="11" fill="var(--bg-surface)" stroke="#10b981" stroke-width="1.5"/>
  <text x="340" y="42" text-anchor="middle" font-size="12.5" font-weight="700" fill="#10b981">后续行程：还回 +1%</text>
  <text x="340" y="64" text-anchor="middle" font-size="11" fill="var(--text-primary)">行车电芯升温释放额度</text>
  <text x="340" y="83" text-anchor="middle" font-size="10.5" fill="var(--text-tertiary)">点击徽章 → 行程详情弹窗</text>

  <line x1="441" y1="60" x2="467" y2="60" stroke="#06b6d4" stroke-width="1.8" marker-end="url(#gp-arr-3)"/>

  <rect x="474" y="18" width="194" height="84" rx="11" fill="var(--bg-surface)" stroke="#14b8a6" stroke-width="1.5"/>
  <text x="571" y="42" text-anchor="middle" font-size="12.5" font-weight="700" fill="#14b8a6">后续充电：还回 +1%</text>
  <text x="571" y="64" text-anchor="middle" font-size="11" fill="var(--text-primary)">FIFO 核销完毕 (2% / 2%)</text>
  <text x="571" y="83" text-anchor="middle" font-size="10.5" fill="var(--text-tertiary)">点击徽章 → 充电记录高亮</text>

  <text x="340" y="120" text-anchor="middle" font-size="11" fill="var(--text-tertiary)">若某笔暂扣尚未释放完毕，界面显示「待回温释放」，系统会随新数据自动向后闭环核销</text>
</svg>`;

const GUIDE_SECTIONS = [
  {
    id: 'setup',
    title: '① 首次配置与 API 接入',
    short: '① 首次配置与 API',
    badge: '新手必读',
    html: `
      <p>初次部署 <strong>Tesla Pulse</strong> 后，只需完成以下 3 步，即可开启零唤醒采集、高清国内轨迹地图与手机锁屏推送通知。</p>
      <div class="guide-diagram-card">
        ${GUIDE_SVG_SETUP_FLOW}
        <div class="guide-diagram-caption">3 步完成私有车辆数据中心初始化 · 全程本地加密存储</div>
      </div>

      <h4>1. Tesla 账号授权（Refresh Token）</h4>
      <ul>
        <li><strong>获取方式</strong>：推荐使用开源本地工具（如 <strong>Tesla Auth</strong> / iOS 端 <em>Auth app for Tesla</em>）登录你的特斯拉账号，获取以 <code>CN-</code> 或 <code>NA-</code> 开头的 <strong>Refresh Token</strong>（切勿将账号密码或 Token 交给来源不明的在线网站）。</li>
        <li><strong>填写位置</strong>：点击右上角（或左侧栏）<strong>⚙️ 采集与设置 → 凭证、密钥与账号安全 → Tesla 账号授权</strong>，在独立加密弹窗中粘贴 Token 并选择区域（中国区 / 国际区）。</li>
        <li><strong>自动无感续期</strong>：系统会使用 Fernet 对称加密保存 Token，后台自动在过期前 5 分钟无感刷新 <code>Access Token</code>。若未来在官网修改密码导致 Token 失效，设置页会弹出醒目红标提示，重新粘贴即可无缝恢复。</li>
      </ul>

      <h4>2. 高德地图 API 配置（国内精准纠偏与地名解析）</h4>
      <ol>
        <li>登录<strong>高德开放平台</strong>（<code>lbs.amap.com</code>）注册开发者账号，进入「控制台 → 应用管理 → 我的应用」创建新应用。</li>
        <li>点击「添加 Key」，<strong>服务平台务必勾选 <code>Web端 (JS API)</code></strong>（选错平台会导致地图白屏报错）。</li>
        <li>创建成功后，同时复制 <strong><code>Key</code></strong> 与 <strong><code>安全密钥 (securityJsCode)</code></strong>。</li>
        <li>在「采集与设置 → <strong>高德地图底图（JS Key &amp; 安全密钥）</strong>」弹窗中分别填入并保存。如需后台新增地点自动反查中文街道名，可再额外申请一个 <strong>Web 服务</strong> Key 填入「高德逆地理编码」。</li>
      </ol>
      <div class="guide-callout is-info">
        <div class="guide-callout-row">
          <span><strong>未配置时的降级表现：</strong>若暂未填高德 Key，地图会自动降级为免费的 Leaflet / OSM 底图（坐标正常显示，但国内街道细节与中文地名解析不如高德精准）。</span>
          <button type="button" class="guide-cta-btn" data-guide-goto="settings">前往采集与设置 →</button>
        </div>
      </div>

      <h4>3. 基础参数与隐私安全保障</h4>
      <div class="guide-callout is-green">
        <strong>100% 本地私有化隐私承诺：</strong>所有 Tesla Token、高德/Mapbox API Key、VAPID 推送密钥与千万级行车轨迹仅存储在你自己的 NAS（SQLite + <code>data/push_config.json</code>），密钥全部经 <strong>Fernet 加密</strong>且文件权限严格锁定 <code>0600</code>，绝不上传任何第三方云端。同时建议顺手在「地图引擎与全局基准」中设置你的常用电价、对比油价与新车可用容量基准。
      </div>
    `,
    md: `## ① 首次配置与 API 接入\n1. **Tesla 授权**：用本地开源工具 Tesla Auth 获取 Refresh Token，在「采集与设置 → 凭证、密钥与账号安全」填入；后台自动无感续期 Access Token。\n2. **高德地图 Key**：在高德开放平台创建应用 → 添加 Key 务必勾选 **Web端 (JS API)** → 同时复制 **Key** 与 **安全密钥 (securityJsCode)**；未配置时自动降级 Leaflet/OSM。\n3. **隐私保障**：全部密钥经 Fernet 加密存本地 NAS，零第三方云端上传。`,
  },
  {
    id: 'pwa',
    title: '② 手机 App 安装与界面导览',
    short: '② 手机 App 与导览',
    html: `
      <p><strong>Tesla Pulse</strong> 原生封装为独立 PWA 应用。通过 HTTPS 外网地址（如 Lucky 反代域名）添加到手机主屏幕后，可获得无浏览器地址栏的全屏体验，并支持 <strong>iOS 16.4+ 锁屏原生推送通知</strong>。</p>
      <div class="guide-diagram-card">
        ${GUIDE_SVG_IOS_PWA}
        <div class="guide-diagram-caption">iOS Safari 务必先「添加到主屏幕」，从桌面图标打开后才可开启锁屏 Web Push</div>
      </div>
      <div class="guide-grid-2">
        <div class="guide-mini-card">
          <h5>顶部 3 枚快捷图标（手机端）</h5>
          <p><strong>书本图标</strong>：打开本使用说明手册；<strong>A / 太阳 / 月亮</strong>：循环切换「自动跟随系统 / 浅色 / 暗色」；<strong>齿轮图标</strong>：直达「采集与设置」与推送管理。</p>
        </div>
        <div class="guide-mini-card">
          <h5>底部 6 大核心导航栏</h5>
          <p><strong>总览</strong>（实时车况）、<strong>行程</strong>（列表/周期/足迹）、<strong>充电</strong>（账单/围栏）、<strong>电池</strong>（健康/能耗）、<strong>休眠</strong>（诊断/掉电）、<strong>年报</strong>（月报/OTA）。</p>
        </div>
      </div>
      <div class="guide-callout is-amber">
        <strong>开启与排查实时推送：</strong>在桌面独立 PWA 打开「采集与设置 → 手机实时推送通知」，点击 <strong>开启本机推送</strong>（支持 3 组 8 开关自定义与夜间勿扰时段），再点「发送测试推送」或「<strong>5秒后测试</strong>」（点完立即锁屏即可实测锁屏弹窗）。已绑定设备列表支持标识 <strong>当前本机</strong>、短指纹、备注命名、单台测试与二次确认删除。若显示已发送但未弹窗，请确认 <strong>iOS 设置 → 通知 → Tesla Pulse</strong> 已勾选横幅与声音，且划掉 PWA 后台重开加载最新 Service Worker；若发送失败，折叠记录与设备状态会直接显示上游网关原因。
      </div>
    `,
    md: `## ② 手机 App 安装与界面导览\n- iOS 安装：Safari 底部「分享」→「添加到主屏幕」→ 从桌面 Tesla Pulse 图标打开即可全屏运行并开启 Web Push 锁屏通知。\n- 顶部 3 图标：使用手册 / 主题（自动·浅色·暗色）/ 采集与设置。\n- 底部 6 导航：总览 / 行程 / 充电 / 电池 / 休眠 / 年报。`,
  },
  {
    id: 'overview',
    title: '③ 车辆总览（首页驾驶舱）',
    short: '③ 车辆总览',
    html: `
      <p>打开应用首先看到的是新版 <strong>Tesla 驾驶舱 Bento 首页</strong>，一眼掌握爱车当下电量、位置、胎压与近期省钱账单：</p>
      <ul>
        <li><strong>超大电量数字 + 横向宽电量条</strong>：翡翠绿部分代表可用电量；冬天如果出现一截 <strong>冰青色半透明斜纹段</strong>（附 <code>❄ 暂扣 X%</code> 微标），说明车机因低温暂时冻结了部分可用额度，<strong>并非电池坏掉</strong>，回温或满充后会自动还回。</li>
        <li><strong>表显续航 vs 估算续航</strong>：<code>表显</code> 是按国标/EPA 标准算的理论值；<code>估算</code> 结合你最近 10 次真实开车的电耗动态推算，旁附 <code>折算 XX%</code> 微标，冬天更贴近实际能跑的公里数。</li>
        <li><strong>4 格核心驾驶舱模块</strong>：PC 端单行 4 等宽、手机端整齐 <code>2×2</code>，彻底去除与下方 24h 状态条重复的静置率，依次展示 <strong>① 总里程</strong>（副行自动显示 <code>今日 +XX.X km</code> 或 <code>本月 +XXX.X km</code>）、<strong>② 车内外温度</strong>（双温紧挨排版 <code>外 -2.5° / 内 5.5°</code>，副行显示空调/预热状态，残帧自动标注 <code>更新于 HH:MM</code>）、<strong>③ 本箱电实跑</strong>（与「行程 → 一箱电实跑」同口径，展示上次充电至今里程、距上次满充/充电天数与均耗 <code>度/百公里</code>）、<strong>④ 驻车/动态监测</strong>（停车时展示 <code>已停 Xh Xm</code> 与期间掉电/低温暂扣；充电时切为实时功率 <code>kW</code> 与已充/预计剩余；行驶时切为车速与本程里程耗时）。</li>
        <li><strong>近 24 小时状态占比</strong>：直观展示离线/深睡与休眠合计占比及各状态分布，越高越省电。</li>
        <li><strong>当前位置与四轮胎压</strong>：右上角自动给出 <strong>胎压健康微标</strong>（正常显示 <code>四轮正常 · 差 X.XX bar</code>；低压 <code>&lt; 2.3 bar</code> 或压差 <code>≥ 0.2 bar</code> 会亮琥珀/红告警）。点击 <strong>历史趋势 ↗</strong> 或任意轮胎可查看近 30/90 天四轮折线图。</li>
        <li><strong>用车核心指标（本月 / 本年 / 累计）</strong>：4 张独立指标卡直观呈现行驶里程、充电电费（附 <strong><code>折合 ¥X.XX / km</code></strong>）、对比油车节省（附 <strong><code>省 XX%</code></strong> 微标）与平均电耗。</li>
      </ul>
    `,
    md: `## ③ 车辆总览（首页驾驶舱）\n- 新版 Tesla 驾驶舱 Bento：超大 SOC + 宽电量条（低温锁电显示冰青斜纹段）、表显 vs 估算续航（折算率）。\n- 4 格核心模块（去重复静置率）：总里程（含今日/本月增量）/ 车内外双温（含空调与预热）/ 本箱电实跑（距满充天数与均耗）/ 驻车·充电·行驶动态监测（残帧自动回溯标注更新时刻）。\n- 下方保留近 24 小时状态占比条（离线 + 休眠比例）。\n- 右卡新增四轮胎压健康微标（差 < 0.2 bar 且最低 ≥ 2.3 bar 正常）与 30/90 天趋势弹窗。\n- 底部独立 4 列 KPI 支持月/年/累计切换，派生每公里电费与省钱比例。`,
  },
  {
    id: 'drives',
    title: '④ 行程与足迹地图',
    short: '④ 行程与足迹',
    badge: '徽章已拆分',
    html: `
      <p>「行程」页集成了 <strong>行程列表、一箱电实跑、统一时间线、足迹与热力</strong> 四大子视图。顶部还提供 <strong><code>生成行程简报</code></strong> 一键汇总当前周期亮点。为彻底杜绝歧义，系统将原本混用的雪花标识<strong>严格拆分为 3 类独立语义徽章</strong>：</p>
      <div class="guide-badge-demo-grid">
        <div class="guide-badge-demo-card">
          <div><span class="drive-status-badge is-cold-lock">${_DRIVE_BADGE_SVGS.snowflake}<span>低温锁电</span></span></div>
          <p><strong>车机蓝雪花（冰青色）</strong>：仅当 <code>表显电量 &gt; 可用电量</code> 时显示；若本趟升温还回了额度，显示为 <code>锁电释放 +X%</code>。</p>
        </div>
        <div class="guide-badge-demo-card">
          <div><span class="drive-status-badge is-climate">${_DRIVE_BADGE_SVGS.fan}<span>空调</span></span></div>
          <p><strong>车厢空调（天蓝色风扇）</strong>：仅当行程中存在空调开启记录（<code>is_climate_on</code>）时显示，严禁使用雪花图标混淆。</p>
        </div>
        <div class="guide-badge-demo-card">
          <div><span class="drive-status-badge is-battery-heat">${_DRIVE_BADGE_SVGS.heat}<span>电池加热</span></span></div>
          <p><strong>电池主动加热（暖橙色波形）</strong>：仅当存在电池加热或超充预热标记时显示，独立于低温锁电。</p>
        </div>
      </div>
      <ul>
        <li><strong>筛选栏与行程详情</strong>：支持按起止地点/围栏关键词、最小里程（km）、中文起止日期选择器筛选，默认勾选 <code>隐藏极短挪车</code> 过滤地库挪车干扰；点击任意行程即可打开高德/OSM 轨迹地图、回放滑块与速度/功率/海拔/电量联动曲线。</li>
        <li><strong>行程里程审计与闭环处置</strong>：行程页顶部的摘要条会自动核对「表显里程」与「行程记录里程」。绿色表示无未处理异常；出现橙色提示时点击「展开明细」，可看到每一处 <code>前序漏计</code>、<code>表显多增</code> 与末段尾差及自动归因。管理员可对历史导入或已知差异点击「已知/归档」消警（不篡改原数据，随时可展开已归档项恢复），对间隔 ≤ 10 分钟且中间无充电的严格相邻误切行程提供带多重安全锁的「合并两段行程」，原子吃回弱网盲区里程。</li>
        <li><strong>一箱电实跑</strong>：按两次有效充电自动切分，过滤原地二次插枪伪周期，用 <code>绿/蓝/橙</code> 电池区间条直观呈现每箱电消耗深度。</li>
        <li><strong>统一时间线</strong>：把行程、充电与关键事件按时间轴串成清晰日记，方便回看一整天去了哪里。</li>
        <li><strong>足迹与热力（秒开提速）</strong>：默认展示 DPR 零漂移自绘热力图；右上角一键切换 <strong>轨迹线网</strong>（电光蓝 <code>#3b82f6</code> 路网抽稀）与时间窗（<code>近30天 / 近90天 / 近1年 / 全部</code>）。后端已开启 <strong>GZip 压缩 + 紧凑数组 + 智能缓存</strong>，切回页签秒开；下方放大显示 5 张核心汇总卡（总里程、充入/耗用电量、综合充电效率与真实总电费）及行政区/常去地点榜。</li>
      </ul>
    `,
    md: `## ④ 行程与足迹地图\n- 严格拆分 3 类徽章：低温锁电（冰青雪花）、空调（天蓝风扇）、电池加热（暖橙波形）。\n- 行程列表支持地点/里程/中文起止日期筛选与「隐藏极短挪车」，顶栏可生成行程简报。\n- 行程页顶部「里程审计」摘要条：自动发现行程前漏计、单程表显偏差与末段尾差（阈值 0.2 km），可展开明细并跳转对应行程；行程列表/详情对异常行程显示橙色警示徽章。\n- 足迹地图支持热力图/轨迹线网秒开切换（GZip+紧凑数组+缓存）与放大 5 项汇总指标卡。`,
  },
  {
    id: 'charging',
    title: '⑤ 充电与账单管理',
    short: '⑤ 充电与账单',
    html: `
      <p>充电账单严格区分「桩端计费」与「入电池净量」，帮你把每一分钱算明白，顶栏还支持 <strong><code>生成诊断简报</code></strong>：</p>
      <div class="guide-grid-2">
        <div class="guide-mini-card">
          <h5>三笔透明电量账</h5>
          <p><strong>桩端耗电</strong>（充电桩电表扣费度数） = <strong>入电池净量</strong>（真正充进动力电池） + <strong>其他消耗/损耗</strong>（线损、电池加热、热泵空调与车机娱乐）。</p>
        </div>
        <div class="guide-mini-card">
          <h5>充电效率与实际成本</h5>
          <p><code>充电效率 = 入电池净量 ÷ 桩端耗电</code>（常温约 88%–95%，严寒约 70%–85%）；实际入电池度电成本 = <code>电费 ÷ 入电池净量</code>。</p>
        </div>
      </div>
      <ul>
        <li><strong>趋势图与常去充电站榜</strong>：直观查看近 12 个月或全量充电量与油电花费对比；榜单自动统计常去快充/慢充站的功率、充电效率与度电成本。</li>
        <li><strong>地理围栏与峰谷电价</strong>：点击 <strong><code>+ 新增地理围栏</code></strong> 划定家充或常去电站并设置峰谷平电价后，点 <strong><code>分批重算历史电费</code></strong> 即可回溯匹配全部历史账单。</li>
        <li><strong>筛选栏与手工改价锁定</strong>：支持按快充/慢充筛选并默认隐藏无效插枪；点击任意账单修正实付金额后自动标为「已改价锁定」，后续重算不会覆盖手工金额。直流快充详情自动隐藏占位 <code>2V / 0A</code> 死线。</li>
      </ul>
    `,
    md: `## ⑤ 充电与账单管理\n- 桩端耗电 = 入电池净量 + 损耗；支持生成诊断简报、月度油电趋势与常去充电站效率榜。\n- 支持地理围栏峰谷分时电价、分批重算历史电费、筛选无效插枪与手工改价锁定。`,
  },
  {
    id: 'battery',
    title: '⑥ 电池健康与 LFP 特性',
    short: '⑥ 电池健康与 LFP',
    html: `
      <ul>
        <li><strong>LFP 满充表显趋势</strong>：追踪 <code>≥95%</code> 满充样本的表显续航与移动平均线（MA5 / MA10），叠加 OTA 固件版本竖线，顶部支持一键切换 <strong><code>全温区 | 过滤 &lt;0°C</code></strong> 自动排除严寒噪点，右上角可点 <strong><code>生成诊断简报</code></strong>。</li>
        <li><strong>可用容量推算与新车校准</strong>：未手动校准时以建库早期满充估算；如需精确对比新车，可在设置页填写校准值（公式：<code>提车 100% 满充表显 km × 0.13825</code>，国产 60 度 LFP 新车 435 km 约对应 <code>60.1 kWh</code>）。</li>
        <li><strong>低温锁电观察图表</strong>：单独记录表显 SOC 与可用 SOC 差值变化，帮你一眼看懂冬天“锁了多少度电、什么时候还回来”。</li>
        <li><strong>速度区间、全温区能耗与动能回收</strong>：支持 <code>度/百公里</code>（<code>Wh/km ÷ 10</code>）与 <code>Wh/km</code> 一键全页切换；提供速度区间电耗明细表及 <strong>全温区 4 档动能回收对比</strong>，清晰区分 <strong>回收节能率</strong>（电量口径）与 <strong>回收时长占比</strong>（驾驶状态口径）。</li>
      </ul>
    `,
    md: `## ⑥ 电池健康与 LFP 特性\n- LFP 满充趋势支持全温区/过滤 <0°C 与新车校准（提车满充 km × 0.13825）。\n- 内置低温锁电观察图表、速度区间电耗明细表与全温区 4 档动能回收对比。`,
  },
  {
    id: 'sleep',
    title: '⑦ 休眠与掉电（硬核专题）',
    short: '⑦ 休眠与掉电',
    badge: '重点配图',
    html: `
      <p>本页顶部的 <strong>休眠健康评分卡</strong> 与 <strong><code>生成诊断简报</code></strong> 会先给你明确结论（正常省电还是有疑似偷电）；下方采用<strong>上下全量统一的 8 色语义色板</strong>：</p>
      <div class="guide-palette-grid">
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#8b5cf6;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">哨兵模式</div><div class="guide-swatch-desc">合法监控耗电 · 紫罗兰</div></div></div>
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#84cc16;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">App/偶发唤醒</div><div class="guide-swatch-desc">无掉电短唤醒 · 青柠黄绿</div></div></div>
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#eab308;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">在线待机</div><div class="guide-swatch-desc">车机未休眠 · 金黄</div></div></div>
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#f97316;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">远程预热</div><div class="guide-swatch-desc">出行准备 · 暖橘橙</div></div></div>
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#94a3b8;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">休眠中</div><div class="guide-swatch-desc">低功耗待命 · 月光浅灰蓝</div></div></div>
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#64748b;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">离线/深睡</div><div class="guide-swatch-desc">最省电常态 · 蓝灰</div></div></div>
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#06b6d4;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">低温锁电</div><div class="guide-swatch-desc">冻结暂扣 · 冰青</div></div></div>
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#ef4444;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">异常唤醒</div><div class="guide-swatch-desc">疑似偷电 · 警示红</div></div></div>
      </div>

      <h4>原理图 1：前置零掉电静置剥离</h4>
      <div class="guide-diagram-card">
        ${GUIDE_SVG_ZERO_LOSS_STRIP}
        <div class="guide-diagram-caption">当一整晚深睡 0% 掉电且仅临出发预热耗电时，自动剥离前置静置段，精准归因尾段预热</div>
      </div>

      <h4>原理图 2：低温锁电 FIFO 回温闭环追踪</h4>
      <div class="guide-diagram-card">
        ${GUIDE_SVG_COLD_LOCK_FIFO}
        <div class="guide-diagram-caption">每笔暂扣额度按先入先出（FIFO）向后自动核销，点击「已于 ... 还回 +X% ↗」一键跳查源行程或充电</div>
      </div>

      <ul>
        <li><strong><code>构成 (N段) ▾</code> 原地展开</strong>：在长停放明细行点击该徽章，不离开表格就能看清每一小段深睡 / 待机 / 唤醒 / 预热的时间与掉电。</li>
        <li><strong>停放溯源原地弹窗</strong>：点击 <strong>来源行程 ↗ / 入场行程 ↗ / 离场行程 ↗ / 行程还回 ↗ / 充电还回 ↗</strong> 均在当前页原地弹出详情窗，关闭后保留原滚动位置。</li>
        <li><strong><code>时间轴 ↗</code> 双向联动聚焦（24h / 7天 / 30天）</strong>：点击 30 天内的任意明细行，自动定位上方 SVG 时间轴并默认开启「仅看关联区间」。</li>
      </ul>
      <h4>全站统一温度梯度色板</h4>
      <div class="guide-palette-grid">
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#06b6d4;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">&lt; 0°C 严寒</div><div class="guide-swatch-desc">#06b6d4</div></div></div>
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#38bdf8;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">0~10°C 寒冷</div><div class="guide-swatch-desc">#38bdf8</div></div></div>
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#10b981;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">10~25°C 舒适</div><div class="guide-swatch-desc">#10b981</div></div></div>
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#f59e0b;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">25~32°C 偏暖</div><div class="guide-swatch-desc">#f59e0b</div></div></div>
        <div class="guide-swatch-card"><span class="guide-swatch-dot" style="background:#ef4444;"></span><div class="guide-swatch-info"><div class="guide-swatch-name">&gt; 32°C 高温</div><div class="guide-swatch-desc">#ef4444</div></div></div>
      </div>
    `,
    md: `## ⑦ 休眠与掉电\n- 含健康评分卡、诊断简报与 8 色统一语义色板。\n- 前置零掉电静置剥离 + 低温锁电 FIFO 回温闭环追踪 + 构成(N段)原地展开 + 24h/7d/30d 时间轴联动。`,
  },
  {
    id: 'reports',
    title: '⑧ 年报、月报与 OTA',
    short: '⑧ 年报与 OTA',
    html: `
      <ul>
        <li><strong>Tesla Wrapped 暗色海报</strong>：全年报告显示 <code>YYYY 年度用车报告</code>，月报规范显示 <code>YYYY 年 M 月用车报告</code>。海报顶栏展示 <strong>每公里电费</strong> 与 <strong>减碳估算</strong>（按同程油车 8.5L/100km × 2.31kg CO₂/L 估算）；左侧突出 <strong>总行驶里程</strong> 与趣味 <strong>绕地球圈数</strong>，右侧 2×2 毛玻璃四格呈现 <strong>比油车节省、总电费、累计充入电量与里程达成率</strong>（含渐变进度条与平均电耗）。</li>
        <li><strong>冬冷 / 夏热智能极值卡</strong>：4 张年度之最卡片支持一键直达行程详情或定位地图；当期最低出发气温 <code>&lt; 5°C</code> 时自动显示 <strong>最冷出发记录</strong>（冰蓝雪花），<code>≥ 5°C</code> 的温暖月份自动切换为 <strong>最热出发记录</strong>（暖橙烈日）。</li>
        <li><strong>一键分享</strong>：点击顶栏按钮即可导出同款新版 Wrapped <strong>高清分享图 PNG</strong> 或 Markdown 用车报告。</li>
        <li><strong>OTA 固件历史与单行弹窗</strong>：表格统计更新间隔、充电次数、满电均续航与同期车外均温（防止把冬天低温自然缩水误判为固件锁续航）。点击任意版本号打开离线图文发行说明，顶部操作栏已压缩为简洁单行（左 <code>图文 | 纯文</code>，右 <code>原文 ↗</code> + <code>重新同步</code>），配图离线归档至 <code>/data/ota_images/</code>。</li>
      </ul>
    `,
    md: `## ⑧ 年报、月报与 OTA\n- Wrapped 暗色海报：YYYY 年 M 月/年度报告、每公里电费、减碳估算、绕地球圈数、里程达成率与冬冷/夏热极值自动切换。\n- 支持导出同款高清分享图 PNG 与 Markdown 报告。\n- OTA 说明支持离线图文归档与单行工具条（图文/纯文、原文、重新同步）。`,
  },
  {
    id: 'webpush',
    title: '⑨ 手机实时推送通知',
    short: '⑨ 实时推送通知',
    badge: '手把手',
    html: `
      <p>开启后，即使划掉浏览器，iPhone / 桌面端也能在锁屏直接收到 <strong>Tesla Pulse</strong> 图标的实时弹窗提醒，比如「车辆异常掉电」「充电完成」或「连续报错」。</p>

      <h4>第一步：必须先满足的前提条件（避免白折腾）</h4>
      <div class="guide-callout is-amber">
        <strong>① 必须用 HTTPS 域名打开：</strong>局域网纯 <code>http://192.168.x.x</code> 下浏览器安全策略会直接禁止开启推送，请使用配好证书的外网 HTTPS 域名。<br/>
        <strong>② iPhone / iPad 必做：</strong>普通 Safari 网页标签页不支持推送！务必点底部「分享」→ <strong>「添加到主屏幕」</strong> → <strong>从桌面新图标打开</strong>，再进入「采集与设置」开启本机推送。
      </div>

      <h4>第二步：开启绑定与管理多台设备</h4>
      <ul>
        <li><strong>开启本机推送</strong>：在弹窗提示时点击「允许」。绑定信息单独存在 <code>data/push_config.json</code>（权限锁定 <code>0600</code>），<strong>不碰主数据库、也不额外唤醒爱车</strong>。</li>
        <li><strong>发送测试推送 &amp; 5秒后测试</strong>：「发送测试推送」会立刻发出提醒；如果你想验证锁屏效果，就点 <strong><code>5秒后测试</code></strong>，趁 5 秒倒计时把手机锁屏或切回桌面即可亲眼看到弹窗！</li>
        <li><strong>已绑定设备列表</strong>：系统会自动按屏幕尺寸与分辨率推断苹果机型世代特征（如 <code>iPhone (12/13 Pro Max / 14 Plus) · PWA</code>），当前正在操作的这台会高亮标出 <strong><code>当前本机</code></strong> 徽章。每行都可以：
          <ul>
            <li>点 <strong><code>备注</code></strong> 改成你自己的名字（如“主力 iPhone”），自动特征永远不会覆盖你的备注；</li>
            <li>点 <strong><code>测试此设备</code></strong> 单独给这一台发通知，确认哪台还活着用着；</li>
            <li>点 <strong><code>删除</code></strong>（带二次确认）清理以前重装 PWA 留下的旧绑定，避免重复收信。</li>
          </ul>
        </li>
      </ul>

      <h4>第三步：3 大告警组与防打扰怎么选？</h4>
      <div class="guide-grid-2">
        <div class="guide-mini-card">
          <h5>异常告警组（建议全开）</h5>
          <p><strong>采集器连续报错 / Token 失效</strong>（30 分钟冷却）、<strong>驻车异常掉电</strong>（≥2% 非哨兵/非预热）、<strong>异常外部唤醒</strong>。出问题第一时间知道。</p>
        </div>
        <div class="guide-mini-card">
          <h5>车辆状态组（含防误报延迟）</h5>
          <p><strong>上线唤醒提醒</strong> 默认设 <strong><code>60 秒观察延迟</code></strong>——如果这 60 秒内马上开车或又睡回去，就会自动取消不吵你。<strong>进入休眠确认</strong> 默认关，爱看安心报平安的可打开。</p>
        </div>
        <div class="guide-mini-card">
          <h5>充电与行程组（按需开关）</h5>
          <p><strong>充电开始 / 结束</strong> 适合外充怕超时占位的车主；<strong>行程结束简报</strong> 默认关，喜欢每趟看小结的可打开。</p>
        </div>
        <div class="guide-mini-card">
          <h5>夜间静默勿扰（默认 23:00–07:00）</h5>
          <p>半夜睡觉不想被普通通知吵醒就打开勿扰，同时保留 <strong>「允许异常告警组穿透勿扰」</strong>，遇到真异常照样能叫醒你。</p>
        </div>
      </div>

      <h4>第四步：收不到推送弹窗？4 步小白自检清单</h4>
      <div class="guide-step-list">
        <div class="guide-step-card"><span class="guide-step-num">1</span><div>打开 iPhone <strong>设置 → 通知 → Tesla Pulse</strong>，确认「允许通知」已打开，并且同时勾选了 <strong>锁定屏幕 / 通知中心 / 横幅 / 声音</strong>。</div></div>
        <div class="guide-step-card"><span class="guide-step-num">2</span><div>检查手机右上角是否开着 <strong>专注模式 / 勿扰模式</strong> 或静音开关（可能会把横幅藏进通知中心）。</div></div>
        <div class="guide-step-card"><span class="guide-step-num">3</span><div>在本页「已绑定设备列表」核对是不是绑了多条同名旧设备，只保留带 <strong><code>当前本机</code></strong> 的那台，删掉旧记录后再点一次测试。</div></div>
        <div class="guide-step-card"><span class="guide-step-num">4</span><div>从屏幕底部上滑<strong>彻底划掉桌面 PWA 后台</strong>，再重新点桌面图标打开一次，让最新版推送服务（Service Worker）生效。</div></div>
      </div>
    `,
    md: `## ⑨ 手机实时推送通知（Web Push）\n- 前提：必须 HTTPS 打开；iPhone/iPad 必须从 Safari「添加到主屏幕」后以桌面 PWA 打开。\n- 操作：开启本机推送、5秒后测试（方便锁屏验弹窗）；设备列表支持「当前本机」、机型特征推断、改备注、单台测试与删除。\n- 3 大告警组：异常告警（默认穿透勿扰）、车辆状态（60s 防误报观察延迟）、充电与行程；支持夜间勿扰。\n- 收不到？查 iOS 通知权限、专注模式、清理旧设备绑定、划掉 PWA 后台重开。`,
  },
  {
    id: 'datacenter',
    title: '⑩ SQLite 数据中心',
    short: '⑩ SQLite 数据中心',
    badge: '本地保险柜',
    html: `
      <div class="guide-callout is-green">
        <strong>一句话定心丸：</strong>这里就是你爱车全部历史数据的<strong>本地数据保险柜</strong>。平时软件会全自动维护；这里的<strong>查看统计、安全热备份和导出表格全部都是安全只读操作，不会删数据，也绝不会唤醒爱车造成掉电</strong>。
      </div>

      <h4>1. 库体体检与「安全热备份」</h4>
      <ul>
        <li><strong>一眼看懂体检指标</strong>：顶部展示 <strong>库体积</strong>（MB）、<strong>总行数</strong>、原始遥测归档压缩情况以及 <strong>13 张核心表</strong>（点击「展开全部 13 张核心表」可看每张表的行数）。</li>
        <li><strong>避坑科普：为什么不能直接去 NAS 文件夹拷 <code>.db</code>？</strong><br/>运行中的数据库采用 WAL 高速写入模式，你如果直接在群晖/NAS 文件管理器里硬拷贝 <code>tesla_pulse.db</code>，刚好赶上写数据的一瞬间很容易拷出一份<strong>损坏打不开的残缺文件</strong>。</li>
        <li><strong>正确姿势</strong>：点击 <strong><code>安全热备份（SQLite Online Backup API）</code></strong>！它会在<strong>不停机、不影响采集、不唤醒爱车</strong>的情况下生成一份完整一致的快照，自动保存在 <strong><code>data/backups/tesla_pulse_YYYYMMDD_HHMMSS.db</code></strong>。</li>
      </ul>

      <h4>2. 每日自动安全热备份计划（与 NAS 三层错峰配合）</h4>
      <div class="guide-backup-flow">
        <div class="guide-backup-stage">
          <div class="guide-backup-time">01:30 · 应用热备</div>
          <div>本系统自动分页拷贝、校验 <code>PRAGMA quick_check</code> 原子落盘为 <code>auto_tesla_pulse_*.db</code>，并自动轮换清理超期旧自动副本。</div>
        </div>
        <div class="guide-backup-stage">
          <div class="guide-backup-time">02:00 · NAS 冷备</div>
          <div>群晖/NAS 定时任务只需把 <code>data/backups/</code> 里已校验完好的静态快照同步走，零锁库风险。</div>
        </div>
        <div class="guide-backup-stage">
          <div class="guide-backup-time">04:00 · 异机灾备</div>
          <div>Hyper Backup 异机/云端加密留存，实现单机故障、误删或磁盘损坏全场景无忧恢复。</div>
        </div>
      </div>
      <ul>
        <li><strong>默认安全策略</strong>：启用 <strong>每天 <code>01:30</code></strong>（北京时间）自动执行，保留最近 <strong><code>2 份</code></strong> 自动快照；也可按需切换为 <strong>每周</strong> 并选择星期几，保留份数支持 <code>1～7 份</code>。</li>
        <li><strong>4 重工程保护</strong>：① 500 页分批拷贝并短暂让锁，绝不卡住采集器或唤醒爱车；② 先写 <code>.tmp_*</code> 临时文件并通过 <code>PRAGMA quick_check</code> 严格校验为 <code>ok</code> 后再原子改名；③ 互斥锁防止手动与自动热备撞车；④ 磁盘剩余空间低于 <code>主库体积 × 1.5 + 500MB</code> 时自动中止并发推送告警。</li>
        <li><strong>绝不误删手动留底</strong>：自动轮换清理<strong>仅匹配 <code>auto_tesla_pulse_*.db</code></strong>，你手动创建的 <code>tesla_pulse_*.db</code> 与升级前快照永远不会被自动删除；也可以在下方「历史快照管理」里按需手动清理。</li>
      </ul>

      <h4>3. 导入 TeslaMate 备份（.sql.gz / .sql）</h4>
      <div class="guide-callout is-info">
        <strong>全新用户直接跳过！</strong>此功能仅供以前用过 <strong>TeslaMate</strong> 的老车主搬家导入历史数据使用。导入前强烈建议先点一次「安全热备份」留底。
      </div>
      <ul>
        <li><strong>方式一（网页上传备份文件）</strong>：适合几十 MB 以内的小文件，点选文件直接传。</li>
        <li><strong>方式二（填容器内/宿主机本地路径）</strong>：适合几百 MB ～ 几 GB 的大文件，提前把备份放进 NAS 挂载目录，再填入如 <code>/data/teslamate_latest.sql.gz</code>，稳定又不会网页断传。</li>
        <li><strong>智能去重勾选（推荐默认开启）</strong>：会自动跳过完全静止不动的连续重复坐标点，大幅缩小数据库体积且<strong>零有效信息损失</strong>。</li>
      </ul>

      <h4>4. 白名单数据表流式导出</h4>
      <ul>
        <li><strong>什么时候用？</strong>年底想用 Excel 算总账、或自己留一份表格档案时用。小白首选 <strong><code>CSV（表格 / Excel 兼容）</code></strong>，下载后 Excel / WPS 直接双击就能打开；程序员处理数据选 <code>JSON</code>。</li>
        <li><strong>隐私安全保护（白名单 + VIN 脱敏）</strong>：系统只会开放 12 张业务数据表（<code>cars</code>、<code>car_settings</code>、<code>addresses</code>、<code>geofences</code>、<code>drives</code>、<code>charging_processes</code>、<code>charges</code>、<code>positions</code>、<code>states</code>、<code>updates</code>、<code>daily_metrics</code>、<code>heatmap_cells</code>），<strong>自动屏蔽账号密码和密钥表，且车架号（VIN）自动打码</strong>，放心分享。</li>
        <li><strong>流式导出不卡死</strong>：哪怕是几百万行的轨迹大表，也会边读边传（流式输出），绝不会撑爆 NAS 内存。</li>
      </ul>
    `,
    md: `## ⑩ SQLite 数据中心（本地保险柜）\n- 查看、备份、导出均为安全只读操作，不会删数据、不会唤醒爱车。\n- 三层错峰自动备份：01:30 应用自动安全热备（500 页让锁 + PRAGMA quick_check + 原子落盘 + 磁盘余量守卫 + 互斥锁）→ 02:00 NAS 冷备同步 → 04:00 异机 Hyper Backup。\n- 默认每天 01:30 执行、保留最近 2 份（可切每周，可选 1~7 份）；自动清理仅删 auto_tesla_pulse_*.db，绝不误删手动快照。\n- 手动热备份：切勿直接硬拷贝运行中 .db，应点「安全热备份」生成完整快照至 data/backups/tesla_pulse_YYYYMMDD_HHMMSS.db。\n- 导入 TeslaMate 备份：全新用户跳过；小文件用网页上传，大文件填 /data/... 本地路径，默认勾选智能去重。\n- 白名单流式导出：12 张业务表（屏蔽密钥表、VIN 脱敏），小白首选 CSV（Excel/WPS 直接打开）。`,
  },
  {
    id: 'faq',
    title: '⑪ 术语词典与安心问答',
    short: '⑪ 词典与安心问答',
    html: `
      <h4>小白大白话术语词典</h4>
      <div class="guide-glossary-grid">
        <div class="guide-glossary-item"><div class="guide-glossary-term">SOC</div><div class="guide-glossary-desc">就是“剩余电量百分比”（State of Charge），跟手机右上角的电量一个意思。</div></div>
        <div class="guide-glossary-item"><div class="guide-glossary-term">LFP 磷酸铁锂</div><div class="guide-glossary-desc">标准续航车型用的电池，平时可放心充到 100%，寿命长、安全耐造，只是冬天比夏天怕冷一点。</div></div>
        <div class="guide-glossary-item"><div class="guide-glossary-term">表显续航 vs 估算续航</div><div class="guide-glossary-desc"><code>表显</code>是按国家标准算的理想值；<code>估算</code>是按你最近 10 趟真实开车的耗电算的实在值，冬天参考估算更准。</div></div>
        <div class="guide-glossary-item"><div class="guide-glossary-term">低温锁电</div><div class="guide-glossary-desc">天气太冷时车机保护性把一小截电量“暂时冻起来不给用”（显示为冰青斜纹/雪花），暖和后自动还回，没真丢电。</div></div>
        <div class="guide-glossary-item"><div class="guide-glossary-term">胎压压差</div><div class="guide-glossary-desc">四个轮子里气压最高和最低那一条的差值。正常应该 <code>&lt; 0.2 bar</code>，差大了可能某条轮胎慢漏气或晒太阳不均。</div></div>
        <div class="guide-glossary-item"><div class="guide-glossary-term">里程达成率</div><div class="guide-glossary-desc">你实际开了多少公里 ÷ 电量条掉了多少公里。100% 是 1:1 不打折，冬天开暖气通常在 50%～75%。</div></div>
        <div class="guide-glossary-item"><div class="guide-glossary-term">PWA</div><div class="guide-glossary-desc">把网页“添加到主屏幕”变成像 App 一样全屏运行的形态，不占手机多少存储，还支持 iPhone 锁屏通知。</div></div>
        <div class="guide-glossary-item"><div class="guide-glossary-term">OTA</div><div class="guide-glossary-desc">特斯拉给车机和辅助驾驶推送的“空中系统升级”，就像手机升级 iOS 一样。</div></div>
      </div>

      <h4>新手高频安心问答（FAQ）</h4>
      <div class="guide-faq-list">
        <div class="guide-faq-item">
          <h4>Q1：我天天频繁打开这个网页看数据，会不会把车吵醒掉电？</h4>
          <p><strong>完全不会！</strong>你看的所有页面、图表、地图、年报读的都是你 NAS 自己硬盘里的历史记录，根本不会去联系特斯拉的车辆接口。</p>
        </div>
        <div class="guide-faq-item">
          <h4>Q2：点「安全热备份」「导出 CSV」「重新同步 OTA」哪个会唤醒车？</h4>
          <p><strong>一个都不会！</strong>备份和导出纯属本地硬盘操作；重新同步 OTA 只访问发行说明网站。采集器在车辆休眠/离线期间也只发官方不唤醒的轻检接口（每 60 秒一次），主动唤醒保持 <strong>0 次</strong>。</p>
        </div>
        <div class="guide-faq-item">
          <h4>Q3：为什么冬天首页的绿色电量条右边多出一截冰青色斜纹？</h4>
          <p>那是 <strong>低温锁电暂扣段</strong>（表显 SOC − 可用 SOC）。比如表显 58%、可用 56%，多出的 2% 就是被冷空气暂时“冻结”的额度，开车热起来或者回温充电时会自动还回来。</p>
        </div>
        <div class="guide-faq-item">
          <h4>Q4：为什么停车后页面多显示 <code>offline（离线/深睡）</code> 而不是 <code>asleep</code>？</h4>
          <p>国内新版车型锁车静默或停在地库弱信号区时，特斯拉中国服务端通常直接返回 <code>offline</code>，它与 <code>asleep</code> 同属最省电的休眠常态，并不是断线故障。</p>
        </div>
        <div class="guide-faq-item">
          <h4>Q5：换了新手机或重装了桌面 PWA，收不到推送怎么办？</h4>
          <p>先从新手机的桌面 PWA 打开「采集与设置 → 手机实时推送通知」，确认点过「开启本机推送」并检查 iOS 系统通知权限，然后把设备列表里没有 <code>当前本机</code> 徽章的旧绑定删掉即可。</p>
        </div>
        <div class="guide-faq-item">
          <h4>Q6：发版更新后页面看着还是旧样式，或者排版挤成一团怎么办？</h4>
          <p>虽然系统已启用防缓存更新策略，若浏览器仍滞留旧样式：Mac Chrome/Edge 按 <code>⌘ + Shift + R</code>；Windows 按 <code>Ctrl + F5</code>；iPhone PWA 上滑划掉后台卡片重开一次即可秒恢复最新界面。</p>
        </div>
      </div>
    `,
    md: `## ⑪ 术语词典与安心问答\n- 词典：SOC、LFP 磷酸铁锂、表显 vs 估算续航、低温锁电、胎压压差、里程达成率、PWA、OTA。\n- 安心问答：看网页/备份/导出/同步 OTA 均零唤醒车辆；冬季青色斜纹是低温暂扣非真掉电；offline 同属深睡省电常态。`,
  },
  {
    id: 'changelog',
    title: '⑫ 版本演进与关于',
    short: '⑫ 版本与关于',
    badge: 'v20270102d',
    html: `
      <div class="guide-about-card">
        <div class="guide-about-top">
          <div class="guide-about-logo" aria-hidden="true">
            <svg viewBox="0 0 24 24">
              <path fill="currentColor" d="M12 5.362l2.475-3.026s4.245.09 8.471 2.054c-1.082 1.636-3.231 2.438-3.231 2.438-.146-1.439-1.154-1.79-4.354-1.79L12 24 8.619 5.034c-3.18 0-4.188.354-4.335 1.792 0 0-2.146-.795-3.229-2.43C5.28 2.431 9.525 2.34 9.525 2.34L12 5.362l-.004.002H12v-.002zm0-3.899c3.415-.03 7.326.528 11.328 2.28.535-.968.672-1.395.672-1.395C19.625.612 15.528.015 12 0 8.472.015 4.375.61 0 2.349c0 0 .195.525.672 1.396C4.674 1.989 8.585 1.435 12 1.46v.003z"/>
            </svg>
          </div>
          <div>
            <div class="guide-about-brand-line">
              <span class="guide-about-brand">Tesla Pulse</span>
              <span class="guide-cl-ver">v20270102d</span>
            </div>
            <div class="guide-about-sub">由 Ou × Gemini × Antigravity 合力完成</div>
          </div>
        </div>
        <div class="guide-about-roles">
          <span class="guide-role-pill"><strong>Ou</strong>· 产品规划与实车验收</span>
          <span class="guide-role-pill"><strong>Gemini</strong>· 架构设计与体验把关</span>
          <span class="guide-role-pill"><strong>Antigravity</strong>· 全栈实现与持续交付</span>
        </div>
      </div>

      <h4>版本演进时间轴</h4>
      <div class="guide-changelog-tl">
        <div class="guide-cl-item is-latest">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20270102d</span><span class="guide-cl-date">2027-01-02</span><span class="guide-cl-cat is-ux">日志全中文化 + 原文切换</span></div>
          <div class="guide-cl-title">「实时采集审计日志」全量中文化（覆盖历史全部记录）</div>
          <p class="guide-cl-desc">新增后端纯函数翻译层 <code>log_i18n</code>，将历史与未来全部采集审计日志的级别（信息/警告/异常/调试）、状态标签（统一全站语义色）及正文（状态切换、轻检心跳、详情超时、Streaming、OTA、DNS 抖动等）全面转为简洁自然中文，去除冗余纯数字车辆 ID 适配手机竖屏，并在标题栏保留轻量「原文」切换开关方便深度排错。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20270102c</span><span class="guide-cl-date">2027-01-02</span><span class="guide-cl-cat is-perf">设置秒开 + 采集/休眠/OTA 精修</span></div>
          <div class="guide-cl-title">「采集与设置」非阻塞秒开 + 轻检转在线立即拉首帧 + OTA 跨版展开 + 休眠审计免误报</div>
          <p class="guide-cl-desc">① 消除 <code>/api/system/db-stats</code> 对千万行 <code>positions</code>/<code>charges</code> 的全表 <code>COUNT(*)</code> 扫描并改造设置页为非阻塞异步水合；② 轻检确认车辆由 <code>asleep/offline</code> 转为 <code>online</code> 后立即拉取首帧 <code>vehicle_data</code>（消除 15 秒盲等，遇 408 缓存滞后直接回退 60 秒防唤醒），瞬时 DNS 抖动单次降级 <code>WARNING</code>；③ OTA 发行说明关联上一安装版本 <code>prev_version</code> 精确展开跨版本区间；④ 休眠审计新增「OTA 系统更新」（更新前 5m～完成后 30m）与「短时用车/挪车」（微位移/短行程/解锁/车门/车内有人）豁免分类，避免误标红条异常外部唤醒。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261231e</span><span class="guide-cl-date">2026-12-31</span><span class="guide-cl-cat is-fix">地图修复 + 足迹秒开</span></div>
          <div class="guide-cl-title">修复 Safari 全站地图空白 + 足迹轨迹预计算提速 + 审计时长人性化</div>
          <p class="guide-cl-desc">① 移除 <code>.map-box</code> 上的 <code>isolation: isolate</code>（改用移动端精准子层 z-index 控权），彻底解决 macOS Safari 下高德 WebGL 地图画布裁剪空白问题，同时保留手机端底栏不被地图遮挡，并补齐 SDK 失败清晰提示与自动 resize；② 新增轻量级预计算轨迹表 <code>drive_track_summaries</code>（复用后台低内存流式单遍回填 + 实时增量更新）与水位缓存，消除「足迹与热力」450 趟 N+1 轨迹回表慢查询；③ 行程审计明细、归档项、详情提示与合并弹窗的间隔时长统一升级为秒/分/小时/天人性化展示。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261231d</span><span class="guide-cl-date">2026-12-31</span><span class="guide-cl-cat is-fix">稳定性与交互修复</span></div>
          <div class="guide-cl-title">流式低内存回填加固 + 归档/合并按钮修复</div>
          <p class="guide-cl-desc">① <code>drive_energy_stats</code> 后台回填升级为 <code>fetchmany</code> 严格分块流式处理，限定单连接 8 MB 页缓存并增加单批异常退避隔离，保障 1 GB 容器长期稳定运行；② 修复 <code>apiFetch</code> 未为 JSON 请求体自动附带 <code>Content-Type: application/json</code> 引发的 422 校验失败以及提示函数名错写导致的静默失败，补齐归档/恢复/合并按钮的加载态与清晰中文 Toast 反馈。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261231c</span><span class="guide-cl-date">2026-12-31</span><span class="guide-cl-cat is-perf">提速 + 处置闭环</span></div>
          <div class="guide-cl-title">电池页预计算汇总提速 + 行程审计消警与安全合并闭环</div>
          <p class="guide-cl-desc">① 新增轻量级增量预计算表 drive_energy_stats（后台低锁分批回填 + 行程结束/合并/导入实时增量更新）与电池页水位单飞缓存，彻底消灭速度电耗、动能回收在大表上的多秒冷扫描，新行程结束或跨日不再击穿缓存；② 补齐「行程里程审计」完整处置闭环：管理员可将历史或已知异常标记「已知/归档」消警并随时恢复，对间隔 ≤ 10 分钟且中间无充电的严格相邻误切行程支持带多重安全锁的一键原子合并，自动吃回弱网盲区里程并同步刷新统计。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261231b</span><span class="guide-cl-date">2026-12-31</span><span class="guide-cl-cat is-fix">故障修复 + 新功能</span></div>
          <div class="guide-cl-title">行驶中断连 180 秒宽限续接 + 行程里程审计</div>
          <p class="guide-cl-desc">① 行驶中遇到单次 HTTP 408 / 网络超时不再立刻切断行程：先用不唤醒的轻检接口核实，轻检为 online 时保持行程并短间隔重试，为 offline（隧道/地库）时只做轻检探测，180 秒内恢复则无缝续接，超时才按最后一帧安全收尾，轻检 asleep 立即结束；停放/怠速的休眠退避逻辑保持不变。② 新增「行程里程审计」：自动发现行程前漏计缺口、单程表显偏差与末段未建程尾差并给出通俗归因，行程页顶部可展开明细，行程列表与详情带警示徽章，电池页「未记录里程」卡可一键直达；行程结束时实时自检，缺口 ≥ 0.5 km 写入审计日志并可在推送中附带提示。全程只读 drives 表，不扫描千万行 positions。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261231a</span><span class="guide-cl-date">2026-12-31</span><span class="guide-cl-cat is-perf">性能优化</span></div>
          <div class="guide-cl-title">电池与休眠页零表结构深度提速（并发单飞锁 + 增量持久化缓存）</div>
          <p class="guide-cl-desc">不新增任何数据库索引、不改动表结构，全面消除千万行 positions 表的慢查询与重复计算：① 为「休眠与掉电」共享缓存引入并发单飞锁（Singleflight），首屏并发请求只计算 1 次，结合二分检索与批量主键预取彻底消灭 N+1 查询；② 「状态时间轴」预载充电采样点并合并三字段锚点查询，彻底移除千次临时 B-Tree 排序；③ 「动能回收」升级为按行程增量聚合的原子持久化缓存，驻车帧不再击穿缓存，冷重启秒级直出；④ 「速度电耗」合并扫描并引入含自然日与数据库指纹的原子磁盘缓存；⑤ 「低温锁电对比」过滤无 usable 字段的 Streaming 残帧，消除最高 21.9% 的帧错配伪差值并提速 4 倍。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261230a</span><span class="guide-cl-date">2026-12-30</span><span class="guide-cl-cat is-fix">核心修复</span></div>
          <div class="guide-cl-title">根治充电态首页全表扫描卡顿 + 实时刷新充电电量与剩余时间</div>
          <p class="guide-cl-desc">修复车辆充电期间 /api/overview 无界回扫千万行 positions 表导致的 18 秒级阻塞：改为走 idx_raw_archives_car_date 索引读取当前充电会话的剩余充满时间与目标电量，并同步合并 charges 最新采样帧（逐字段判空防覆盖）实时刷新首页 SOC、表显续航与时间戳；同时为温度/胎压/GPS 回退查询补齐 30 天有界窗口，叠加手机端地图隔离层叠上下文修复与免 Key OpenStreetMap 兜底底图。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261229g</span><span class="guide-cl-date">2026-12-29</span><span class="guide-cl-cat is-feat">体验升级</span></div>
          <div class="guide-cl-title">首页 4 格核心驾驶舱重构 + 行程筛选栏彻底去冲突重写</div>
          <p class="guide-cl-desc">首页接口只读扩展今日/本月增量、本箱电实跑（与「一箱电实跑」同口径）及驻车/充电/行驶动态监测；前端移除重复的 24h 静置率卡片，重排为「总里程 / 车内外双温 / 本箱电实跑 / 驻车或动态监测」；彻底剥离旧版 .filter-bar flex:1 1 145px 污染并用单一权威 CSS Grid 重写行程筛选栏（≥1520px 单行、768~1519px 工整 2 行、&lt;768px 紧凑 3 行），锁死 38px 高度彻底根治撑高与穿模重叠。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261229f</span><span class="guide-cl-date">2026-12-29</span><span class="guide-cl-cat is-ui">界面精修</span></div>
          <div class="guide-cl-title">修复自动备份下拉框箭头平铺与行程筛选栏四端响应式错位</div>
          <p class="guide-cl-desc">将自动热备下拉框 background 简写修正为 background-color 并显式锁定单箭头居中不平铺、暗色时间框补充 color-scheme: dark 与手机端宽度微调；同时顺带修正年报手机端 select 右内边距；重构行程页筛选栏四端断点（≥1200px 单行紧凑工具条、768~1199px 整齐 2 行网格、600~767px 与 &lt;600px 等宽日期紧凑 3 行），并清理旧版 !important 冲突与暗色日期图标协调。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261229e</span><span class="guide-cl-date">2026-12-29</span><span class="guide-cl-cat is-feat">安全容灾</span></div>
          <div class="guide-cl-title">SQLite 每日自动安全热备份 + 早期快照自动轮换清理 + 历史快照管理</div>
          <p class="guide-cl-desc">新增独立 backup_config.json（0600 权限）默认每天 01:30（北京时间）执行 500 页让锁热备、PRAGMA quick_check 完整性校验、原子落盘与磁盘余量守卫（低于主库×1.5+500MB 自动中止并推告警），并配进程互斥锁防手动/自动撞车；自动轮换仅清理 auto_tesla_pulse_*.db 保留最近 1~7 份（默认 2 份），严禁误删手动快照；数据中心新增计划配置卡与可折叠历史快照管理（支持二次确认删除），并同步更新手册第 ⑩ 章三层错峰备份说明。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261229d</span><span class="guide-cl-date">2026-12-29</span><span class="guide-cl-cat is-feat">手册重构</span></div>
          <div class="guide-cl-title">零基础 12 章完全体使用手册（补全推送/数据中心/FAQ）+ 中文日期筛选框</div>
          <p class="guide-cl-desc">对照全站源码彻底更新 ③~⑧ 章并新增 ⑨「手机实时推送通知（手把手）」、⑩「SQLite 数据中心（本地保险柜）」与 ⑪「术语词典与安心问答（6 大 FAQ）」；同时修复行程筛选栏原生 date 输入框在 Windows Edge/Chrome 简体中文下显示 yyyy/mm/日 的瑕疵，统一为中文「开始日期 / 结束日期」占位并保留日历图标与原生选择器。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261229c</span><span class="guide-cl-date">2026-12-29</span><span class="guide-cl-cat is-ui">精细打磨</span></div>
          <div class="guide-cl-title">月报标题去冗余、里程达成率+冬夏极值动态切换、OTA 单行栏与机型特征识别</div>
          <p class="guide-cl-desc">月报标题规范为「YYYY 年 M 月用车报告」；Wrapped 海报第 4 格替换为「里程达成率」（内置渐变进度条+平均电耗，同步 PNG）；极端出发记录按气温自动切换「最冷出发记录（&lt;5°C）」与「最热出发记录（≥5°C）」；手机竖屏顶栏双徽章通栏对齐且四格副注防折行；OTA 说明弹窗来源并入副标题、操作栏压缩为单行；推送设备新增硬件屏幕族特征自动推断区分多台 iPhone PWA。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261229b</span><span class="guide-cl-date">2026-12-29</span><span class="guide-cl-cat is-ui">旗舰重构</span></div>
          <div class="guide-cl-title">Tesla 驾驶舱首页 Bento + Wrapped 年度海报 + SW 防缓存错位根治</div>
          <p class="guide-cl-desc">Service Worker 绑定版本缓存并在激活时清理旧缓存，index.html 补齐 no-store/no-cache 彻底消除新旧 CSS 混用；首页重构为 Tesla 驾驶舱 Bento（超大 SOC + 宽电量条 + 低温暂扣斜纹段 + 4 格遥测数据带 + 胎压差微标 + 通透独立 KPI 卡）；年报升级为深邃曜石 Wrapped 暗色不对称海报（5:7 里程焦点 + 2×2 毛玻璃核心格 + 每公里电费/减碳/绕地球圈数，同步高清 PNG 分享图）。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261229a</span><span class="guide-cl-date">2026-12-29</span><span class="guide-cl-cat is-ui">架构升级</span></div>
          <div class="guide-cl-title">多端容器级响应式重构、桌面年报/首页重设计、足迹秒开与推送设备管理</div>
          <p class="guide-cl-desc">主内容区引入 CSS @container 容器查询（彻底统一 iPhone/iPad 横竖屏与桌面端电池/年报/首页/足迹列数）；桌面端年度总结头图右置综合休眠率+双色比例条（同步导出高清 PNG），首页主卡固定「左圆环+右2×2网格」消除跳行抖动；足迹接口新增 GZip 压缩、紧凑数组格式与智能内存/磁盘缓存并放大 5 张汇总卡字号；推送设置升级为已绑定设备管理列表，支持当前本机标识、备注命名、单台测试与二次确认删除。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228v</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-fix">iPad/iPhone 精修</span></div>
          <div class="guide-cl-title">修复 iPad 图标塌陷与横屏年报断点断层 + iPhone 首页胶囊防裁切</div>
          <p class="guide-cl-desc">统一为顶部快捷按钮、侧边栏折叠按钮清零默认 padding 并强制锁定 SVG 18×18 最小尺寸与 flex-shrink:0，根治 iPadOS Safari 图标塌陷与消失；年度总结核心指标网格默认改 2×2 等高（仅 ≥1280px 切 4 列横排），消除 769px~1160px 横屏退化为 1 列 4 行断层；iPhone 首页主卡顶栏限制左侧 min-width:0 与右侧状态胶囊 max-width:68% 防右侧裁切。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228u</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-ui">移动端重绘</span></div>
          <div class="guide-cl-title">重设计年报年度总结四格+休眠横条 &amp; 首页主卡「上环右双行+下双温」</div>
          <p class="guide-cl-desc">年报上方 2×2 四格纯净化等高展示（彻底移出总电费内休眠率文字），底部新增通栏高对比「综合休眠率」横条完整展示浅/深睡时长不截断；手机端首页车辆主卡告别 3 列硬挤，重排为「左圆环 + 右宽双卡（总里程/续航）+ 底部双温通栏」，彻底根治估算微标溢出边界。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228t</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-ui">移动端 &amp; 图表</span></div>
          <div class="guide-cl-title">行程/首页/年报手机端精修 + 低温锁电图表冰青对齐</div>
          <p class="guide-cl-desc">行程顶部 4 子页签等宽对齐，足迹地图改「标题+模式同行、时间窗4等分」；首页收紧车型徽章、锁死总里程与续航单位不折行、胎压与核心指标顶栏左右对齐；年报总电费卡片去折行并等高紧凑、极值卡副注最多 2 行截断；电池低温锁电图表 X 轴改短日期 MM-DD 防重叠，底部柱体统一为冰青色 #06b6d4。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228s</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-fix">Safari 兼容</span></div>
          <div class="guide-cl-title">根治 Safari 主题切换与暗色徽章 Bug + 全站下拉框统一精修</div>
          <p class="guide-cl-desc">彻底清除全站 10 处 color-mix() 与重复 :root/[data-theme="dark"] 块，移除根元素导致 WebKit 重绘卡死的 background-color/color 过渡，同步写入 html 与 body 的具体 data-theme 与 colorScheme，显式锁定双主题背景/卡片/.badge-asleep 静态色值；全站 select 统一样式与单箭头（消除 macOS Safari 矮灰条与双箭头）。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228r</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-ui">兼容 &amp; 移动端</span></div>
          <div class="guide-cl-title">Safari 徽章兼容、暖色板去重与 4 处手机端卡片精修</div>
          <p class="guide-cl-desc">同步设置 color-scheme 与显式 -webkit-text-fill-color 根治 Safari 下暗色休眠/中性徽章暗字压暗底；远程预热改暖橘橙 #f97316（与电池加热统一），在线待机提亮为金黄 #eab308；手机端围栏卡消除孤立 ¥0.00、胎压弹窗显式高度 220px 并重构中文四轮网格卡、OTA 体检改「上1下2」KPI 与原生卡片、OTA 说明弹窗工具栏两行两端对齐。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228q</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-ui">视觉 &amp; 对比度</span></div>
          <div class="guide-cl-title">暖珊瑚预热色板、徽章等高统一、移除 RN 外链与双主题对比度精修</div>
          <p class="guide-cl-desc">「远程预热/出行准备」改暖珊瑚色 #fb7185 彻底与冰青低温锁电冷暖区分；移除 OTA 表冗余 RN ↗ 外链；统一休眠归因全部主/次级徽章为 22px 固定高度与圆角规范（含历史功率推算）；全面提升暗/浅双主题与选中高亮行下可用 SOC、暂扣及休眠徽章对比度；强化左侧主题切换器激活态辨识度。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228p</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-fix">移动端 &amp; 推送</span></div>
          <div class="guide-cl-title">手机端全站 6 大布局精修 + iOS Web Push 弹窗加固</div>
          <p class="guide-cl-desc">排查并移除 sw.js 中 iOS WebKit 不稳定字段 renotify、改为绝对图标 URL 与三层容错解析兜底防静默撤销订阅，并新增「5秒后测试」锁屏测推送；手机端全站顶栏统一「左标题+右按钮」同行对齐，设置日志 2×2 筛选+两行结构+紧凑延迟下拉，充电 SOC 三栏等宽迷你 KPI+通栏筛选，休眠掉电重构 4 层纵向流式卡片杜绝重叠，年报控制区改为 2×2 对称网格。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228o</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-feat">体验 &amp; 功能</span></div>
          <div class="guide-cl-title">休眠原地弹窗/色板去紫重 &amp; 胎压/OTA/轨迹线网三大升级</div>
          <p class="guide-cl-desc">休眠页关联行程/充电改原地弹窗不强切页签（底部可选「在列表页中定位 ↗」）；展开子段正名「App/偶发唤醒」并区分零掉电/主耗电，修复跨天文字重叠；偶发唤醒色板由靛蓝改为青柠黄绿 #84cc16 与哨兵紫彻底去重。总览新增 30/90 天按行程胎压历史与低压/压差预警弹窗；年报 OTA 升级中位更新间隔与续航/气温体检表；足迹地图新增「轨迹线网」路网抽稀叠加与 5 项真实电费汇总条。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228n</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-fix">综合修复</span></div>
          <div class="guide-cl-title">修复时间轴变量报错/胎压回溯/APNs 400、停放溯源与全站色板统一</div>
          <p class="guide-cl-desc">根治休眠页旧变量引用报错；首页胎压/温度 Streaming 残帧自动回溯并标更新时刻；修复 py_vapid.from_raw() 双重解码导致的 Apple Web Push HTTP 400 并透出失败原因；全站统一 SEMANTIC_COLORS 与温度色板；休眠双区补齐停放地点与来源行程联查；前台版本文案统一去掉查询参数前缀。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228m</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-feat">体验 &amp; 联动</span></div>
          <div class="guide-cl-title">手机电池筛选对齐、休眠月光浅灰蓝 &amp; 30天时间轴联动</div>
          <p class="guide-cl-desc">手机端「MA 窗口/低温样本/电耗单位」纵向对齐；「休眠中 (asleep)」统一调整为 #94a3b8 月光浅灰蓝避免与充电撞色；时间轴新增 30天（720h）切换并打通跨 7~30 天掉电明细反向定位。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228l</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-ui">文档 &amp; 关于</span></div>
          <div class="guide-cl-title">版本演进与关于 + 共创署名</div>
          <p class="guide-cl-desc">手册新增第 ⑨ 章「版本演进与关于」及共创名片卡，左侧目录底栏与「采集与设置」页底部增加署名落款与一键直达链接。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228k</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-feat">语义 &amp; 手册</span></div>
          <div class="guide-cl-title">行程三标严格分离与图文产品手册重构</div>
          <p class="guide-cl-desc">拆分冰青「低温锁电 / 锁电释放 +X%」、天蓝风扇「空调」、暖橙波形「电池加热」；产品手册升级为 8 章自适应亮/暗色 Inline SVG 图文手册。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228j</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-feat">推送系统</span></div>
          <div class="guide-cl-title">PWA 原生 Web Push 实时通知（RFC 8291 + VAPID）</div>
          <p class="guide-cl-desc">新增独立后台推送引擎与 3 组 8 独立开关面板（异常告警/车辆状态/充电行程），支持 60s 唤醒防误报延迟、夜间勿扰穿透与 iOS 锁屏弹窗。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228i</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-feat">闭环追踪</span></div>
          <div class="guide-cl-title">低温锁电 FIFO 回温闭环追踪与一键联查</div>
          <p class="guide-cl-desc">自动向后追踪每笔低温暂扣在行程/充电/停放中的释放明细并支持一键跳转，时间轴纯低温锁电统一冰青色视觉标记。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228h</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-fix">归因精修</span></div>
          <div class="guide-cl-title">前置零掉电静置剥离、子段展开与联动聚焦</div>
          <p class="guide-cl-desc">尾段预热兜底识别、收紧在线待机门槛，明细表新增「构成 (N段) ▾」原地展开，上方时间轴联动聚焦防截断。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228g</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-ui">色板统一</span></div>
          <div class="guide-cl-title">休眠页上下区域命名/配色全量统一 + 哨兵拆分</div>
          <p class="guide-cl-desc">上方时间轴正式拆分「哨兵模式」（占比严格守恒），全页统一 7 色语义字典。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261228a~f</span><span class="guide-cl-date">2026-12-28</span><span class="guide-cl-cat is-ui">PWA &amp; 移动端</span></div>
          <div class="guide-cl-title">DPR 零漂移热力图、PWA 封装与手机端原生精装</div>
          <p class="guide-cl-desc">重绘 AMap.CustomLayer 浮点密度热力图；封装白底红 T 图标与 Network-First SW；根治手机登录遮挡、宽表卡片化、6 键直达底栏与 ECharts 窄屏防重叠。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261227r~z</span><span class="guide-cl-date">2026-12-27</span><span class="guide-cl-cat is-feat">全站精装</span></div>
          <div class="guide-cl-title">充电平账、设置重构、行程精装与三段式主题</div>
          <p class="guide-cl-desc">充电三笔账与围栏重算；修复时间轴幽灵 +52% 与预热豁免；设置页 3 大功能区重构；行程缩略图/一箱电/四栏时间线与自动·浅·暗三段式主题。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">v20261227b~q</span><span class="guide-cl-date">2026-12-27</span><span class="guide-cl-cat is-feat">分析内核</span></div>
          <div class="guide-cl-title">V2 宽采严算、电池全季能耗与休眠双向联动</div>
          <p class="guide-cl-desc">positions 扩至 67 列并上线脱敏差异压缩归档；Streaming 残帧回退与方案 A 平账；LFP 全温区能耗、近 12 月电耗与 4 档动能回收对比。</p>
        </div>
        <div class="guide-cl-item">
          <span class="guide-cl-dot"></span>
          <div class="guide-cl-head"><span class="guide-cl-ver">Stage 1–2</span><span class="guide-cl-date">2026-12-25~26</span><span class="guide-cl-cat is-feat">建站上线</span></div>
          <div class="guide-cl-title">单容器 SQLite (WAL) 建站与零唤醒正式接管</div>
          <p class="guide-cl-desc">完成 1.5 年千万级 TeslaMate 历史无损迁入、RBAC 多账号与 Fernet 密钥保护、官方中文 OTA 离线图文库及自研零唤醒采集器正式上线。</p>
        </div>
      </div>
    `,
    md: `## ⑫ 版本演进与关于\n**Tesla Pulse**（\`v20270102d\`）· **由 Ou × Gemini × Antigravity 合力完成**\n- **Ou**：产品规划与实车验收\n- **Gemini**：架构设计与体验把关\n- **Antigravity**：全栈实现与持续交付\n\n### 关键里程碑\n- \`v20270102d\`：实时采集审计日志全面中文化（覆盖历史全部旧日志与未来新日志），级别/状态/原因自然通顺可读并去除冗余车辆 ID 适配手机竖屏，标题栏保留一键切换英文「原文」开关供深度排错。\n- \`v20270102c\`：设置页消除千万级表扫描并改为非阻塞异步水合；轻检转 online 立即拉取首帧 vehicle_data（消除 15 秒盲等且遇 408 缓存滞后直接回退 60 秒防唤醒）；采集器瞬时 DNS 抖动降级 WARNING；OTA 发行说明按 prev_version 展开跨版本区间；休眠审计新增 OTA 系统更新与短时用车/挪车豁免分类，消除误标红条异常外部唤醒。\n- \`v20261231e\`：移除 .map-box isolation: isolate 根治 Safari 高德 WebGL 地图空白（同时保留手机端底栏防遮挡）并补齐失败可见提示；新增 drive_track_summaries 预计算抽稀轨迹表与水位缓存消除足迹页慢查询；行程审计间隔时长升级为秒/分/小时/天人性化显示。\n- \`v20261231d\`：drive_energy_stats 后台回填升级为 fetchmany 严格流式分块与 8 MB 缓存上限并隔离单批异常；修复 apiFetch 缺失 Content-Type: application/json 导致的 422 报错与归档/恢复/合并按钮提示静默吞错问题，补齐加载态与中文错误提示。\n- \`v20261231c\`：电池健康与全季能耗页新增增量预计算汇总表 drive_energy_stats（后台低锁分批回填 + 实时增量更新）与水位单飞缓存，彻底消灭速度电耗/动能回收冷扫描；行程里程审计补齐「已知/归档」消警恢复与带安全锁的相邻误切行程一键原子合并。\n- \`v20261231b\`：行驶中单次 HTTP 408/网络超时不再切断行程（180 秒宽限：轻检 online 保持并短间隔重试，offline 仅轻检探测，asleep 立即结束，超时按最后有效帧收尾）；新增行程里程审计（行程前漏计、单程表显偏差、末段尾差，含通俗归因、行程页摘要条与明细、列表/详情徽章、电池页未记录里程一键直达、行程结束实时自检与推送提示）。\n- \`v20261231a\`：电池与休眠页零表结构深度提速：引入并发单飞锁（Singleflight）共享掉电缓存、二分查找与批量主键预取、时间轴充电点预载、动能回收按行程增量原子持久化缓存、速度电耗含自然日与库指纹原子缓存，以及低温锁电对比过滤 Streaming 残帧消除最高 21.9% 帧错配伪差值。\n- \`v20261230a\`：根治充电态 /api/overview 无界回扫千万行 positions 表导致的卡顿，改为索引读取当前充电会话剩余充满时间与目标电量并实时合并 charges 最新 SOC/续航；为温度/胎压/GPS 回退补齐 30 天有界窗口；修复手机端地图压盖底栏与免 Key OpenStreetMap 兜底底图。\n- \`v20261229g\`：首页 4 格核心驾驶舱重构（总里程含今日/本月增量、车内外双温合并、本箱电实跑、驻车/充电/行驶动态监测，移除重复 24h 静置率）；行程筛选栏移除 .filter-bar 冲突并改单一 CSS Grid 重写（≥1520px 单行、768~1519px 2 行、<768px 3 行，锁死 38px 根治撑高穿模）。\n- \`v20261229f\`：修复自动热备下拉框 SVG 箭头平铺重复与暗色时间框配色、年报手机端下拉右距；重构行程筛选栏四端响应式布局（≥1200px 单行、768~1199px 2 行、<768px 等宽日期 3 行）。\n- \`v20261229e\`：SQLite 每日自动安全热备份（默认每天 01:30 赶在 02:00 NAS 冷备与 04:00 异机备份前完成）、PRAGMA quick_check + 原子落盘 + 互斥锁 + 磁盘守卫、仅轮换清理 auto_tesla_pulse_*.db（默认保留 2 份，绝不误删手动快照），及历史快照管理界面。\n- \`v20261229d\`：零基础 12 章完全体使用手册（新增手机实时推送通知手把手、SQLite 数据中心、术语词典与 6 大安心 FAQ，全面更新总览/行程/充电/电池/休眠/年报）；修复原生 date 框在 Windows Edge/Chrome 简体中文下 yyyy/mm/日 瑕疵。\n- \`v20261229c\`：月报标题改「YYYY 年 M 月用车报告」；年报第 4 格换「里程达成率」+ 平均电耗；极值出发记录冬冷/夏热自动切换；手机竖屏顶栏双徽章通栏对齐与副注单行；OTA 弹窗工具栏压缩单行；推送设备新增机型世代特征推断。\n- \`v20261229b\`：SW 版本缓存与 HTML no-cache 根治错位；首页重构为 Tesla 驾驶舱 Bento（宽电量条+低温暂扣斜纹+4 格遥测带+胎压差微标+独立 KPI 卡）；年报升级为 Tesla Wrapped 暗色不对称海报（5:7 里程焦点+2×2 毛玻璃+减碳/绕地球圈数+同步 PNG 分享图）。\n- \`v20261229a\`：多端容器级响应式重构（@container 统一 iPhone/iPad/桌面列数）、桌面端年报头图右置综合休眠率+双色比例条与 PNG 同步、首页主卡固定左圆环+右 2×2 网格；足迹 GZip+紧凑数组+智能缓存秒开并放大 5 指标卡字号；推送已绑定设备列表支持当前本机标识、备注、单台测试与删除。\n- \`v20261228v\`：修复 iPad Safari 顶部与侧边栏 SVG 图标塌陷/消失、iPad 横屏年报断点断层及 iPhone 首页状态胶囊防裁切。\n- \`v20261228u\`：年报年度总结重设计为纯数字等高 2×2 四格 + 底部通栏高对比「综合休眠率」横条（零截断）；手机端首页车辆主卡重排为「左圆环 + 右宽双卡 + 下双温通栏」彻底消灭溢出。\n- \`v20261228t\`：行程 4 子页签与足迹控制区等宽省高、首页总里程/续航不折行与顶栏左右对齐、年报 2×2 总电费卡片等高均衡、低温锁电图表 X 轴 MM-DD 去重叠并统一冰青柱体 \`#06b6d4\`。\n- \`v20261228s\`：清除全站 10 处 color-mix() 与重复主题块，移除根元素重绘过渡卡死风险，html/body 同步具体 data-theme 与 colorScheme，全站 select 统一外观与单箭头兼容 Safari/Chrome。\n- \`v20261228r\`：Safari color-scheme 与徽章显式文字填充防暗字压暗底；远程预热改暖橘橙 \`#f97316\`、在线待机改金黄 \`#eab308\`；手机端围栏卡去孤立 ¥0.00、胎压弹窗中文四轮网格与显式 220px 图高、OTA 卡片化及说明弹窗两行工具栏对齐。\n- \`v20261228q\`：远程预热改暖珊瑚色 \`#fb7185\` 消除与低温锁电撞色；移除 OTA 冗余 RN ↗ 按钮；统一休眠主/次级徽章固定尺寸 22px；全面修复双主题下可用 SOC、休眠徽章与主题切换器激活态对比度。\n- \`v20261228p\`：iOS Web Push sw.js 加固（移除 renotify、绝对图标 URL、容错兜底）与「5秒后测试」锁屏工具；手机端全站顶栏、日志、充电 SOC/筛选、休眠 4 层流式卡片及年报 2×2 控制区全面精修。\n- \`v20261228o\`：休眠原地弹窗不强切页签、展开子段正名「App/偶发唤醒」并改为青柠黄绿 \`#84cc16\` 彻底去紫重、修复跨天重叠；新增总览胎压 30/90 天历史与压差预警弹窗、年报 OTA 续航/气温体检表及足迹轨迹线网与 5 项真实电费汇总条。\n- \`v20261228n\`：修复旧变量引用报错、首页胎压/温度回溯、APNs Web Push HTTP 400、停放地点/来源行程联查与全站色板统一，前台版本号统一去掉查询参数前缀。\n- \`v20261228m\`：手机电池筛选纵向对齐、休眠月光浅灰蓝 \`#94a3b8\`、时间轴新增 30天切换与联动。\n- \`v20261228l\`：新增版本演进与关于章节、共创署名及设置页底栏跳转。\n- \`v20261228k\`：行程三标严格分离（低温锁电/空调/电池加热）与 8 章图文产品手册。\n- \`v20261228j\`：PWA 原生 Web Push 实时通知（3 组 8 开关 + 唤醒延迟 + 夜间勿扰）。\n- \`v20261228i\`：低温锁电 FIFO 回温闭环追踪与一键跳转。\n- \`v20261228g~h\`：休眠页全量色板统一、哨兵拆分、前置零掉电剥离与子段展开。\n- \`v20261228a~f\`：DPR 零漂移热力图、PWA 封装与手机端原生精装。\n- \`v20261227b~z\`：V2 宽采严算、充电平账、电池全季能耗、行程精装与三段式主题。\n- \`Stage 1–2\`：单容器 SQLite (WAL) 建站、千万级历史迁入与零唤醒采集器上线。`,
  },
];

function formatGuideMarkdown() {
  return [
    '# Tesla Pulse 使用说明手册',
    '> 版本：v20270102d ｜ 由 Ou × Gemini × Antigravity 合力完成',
    '',
    ...GUIDE_SECTIONS.map((s) => `${s.md}\n`),
  ].join('\n');
}

function openUserGuideModal(initialSectionId = null) {
  const validSecId = typeof initialSectionId === 'string' && initialSectionId ? initialSectionId : null;
  const targetKey = validSecId ? `guide-sec-${validSecId}` : `guide-sec-${GUIDE_SECTIONS[0].id}`;
  const tocHtml = GUIDE_SECTIONS.map(
    (s) => `<button type="button" class="guide-toc-item${`guide-sec-${s.id}` === targetKey ? ' active' : ''}" data-guide-target="guide-sec-${s.id}">${escapeHtml(s.short)}</button>`
  ).join('');
  const bodyHtml = GUIDE_SECTIONS.map(
    (s) => `
      <section id="guide-sec-${s.id}" class="guide-section" data-guide-section="guide-sec-${s.id}">
        <div class="guide-sec-head">
          <h3 class="guide-sec-title">${escapeHtml(s.title)}</h3>
          ${s.badge ? `<span class="guide-sec-badge">${escapeHtml(s.badge)}</span>` : ''}
        </div>
        ${s.html}
      </section>
    `
  ).join('');

  const html = `
    <div class="guide-layout">
      <nav class="guide-toc" id="guide-toc" aria-label="手册目录">
        <div class="guide-toc-list">${tocHtml}</div>
        <div class="guide-toc-credit">Ou · Gemini · Antigravity 合力完成</div>
      </nav>
      <div class="guide-content" id="guide-content">${bodyHtml}</div>
    </div>
    <div class="guide-footer">
      <span class="briefing-footer-hint">所有示意图自适应亮/暗色主题 · 口径与 v20270102d 同步</span>
      <div class="briefing-footer-actions">
        <button type="button" id="guide-copy-md-btn" class="btn btn-primary btn-sm">一键复制 Markdown 手册</button>
        <button type="button" id="guide-close-btn" class="btn btn-secondary btn-sm">关闭</button>
      </div>
    </div>
  `;

  openModal('Tesla Pulse 产品使用手册', '版本 v20270102d · 零基础车主完整图文指南', html);
  const box = document.getElementById('modal-box');
  if (box) box.classList.add('modal-guide');

  const contentEl = document.getElementById('guide-content');
  const tocBtns = Array.from(document.querySelectorAll('#guide-toc .guide-toc-item'));
  const setActiveToc = (targetId) => {
    tocBtns.forEach((b) => b.classList.toggle('active', b.dataset.guideTarget === targetId));
  };
  if (validSecId && contentEl) {
    requestAnimationFrame(() => {
      const targetEl = document.getElementById(targetKey);
      if (targetEl) {
        contentEl.scrollTo({ top: Math.max(0, targetEl.offsetTop - 16), behavior: 'auto' });
        setActiveToc(targetKey);
        const activeBtn = tocBtns.find((b) => b.dataset.guideTarget === targetKey);
        if (activeBtn && window.innerWidth <= 768) {
          activeBtn.scrollIntoView({ behavior: 'auto', inline: 'center', block: 'nearest' });
        }
      }
    });
  }
  tocBtns.forEach((btn) => {
    btn.addEventListener('click', () => {
      const targetId = btn.dataset.guideTarget;
      const targetEl = document.getElementById(targetId);
      setActiveToc(targetId);
      if (targetEl && contentEl) {
        contentEl.scrollTo({ top: targetEl.offsetTop - 16, behavior: 'smooth' });
      }
      if (window.innerWidth <= 768) {
        btn.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
      }
    });
  });

  if (contentEl) {
    contentEl.querySelectorAll('[data-guide-goto]').forEach((cta) => {
      cta.addEventListener('click', () => {
        const dest = cta.dataset.guideGoto;
        closeModal();
        if (dest) switchView(dest);
      });
    });

    const sections = Array.from(contentEl.querySelectorAll('.guide-section'));
    contentEl.addEventListener('scroll', () => {
      const curTop = contentEl.scrollTop + 48;
      let activeId = sections[0]?.id;
      for (const sec of sections) {
        if (sec.offsetTop <= curTop) activeId = sec.id;
      }
      if (activeId) setActiveToc(activeId);
    });
  }

  document.getElementById('guide-close-btn')?.addEventListener('click', closeModal);
  document.getElementById('guide-copy-md-btn')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    try {
      await copyTextWithFallback(formatGuideMarkdown());
      btn.textContent = '✓ 已复制 Markdown';
      toast('已复制 Markdown 使用手册到剪贴板', 'success');
      setTimeout(() => {
        if (document.body.contains(btn)) btn.textContent = '一键复制 Markdown 手册';
      }, 2200);
    } catch (err) {
      toast(`复制失败：${err.message}`, 'error');
    }
  });
}

function openReportBriefingModal() {
  const r = STATE.reportData;
  if (!r) {
    toast('请先等待年报数据加载完成', 'warning');
    return;
  }
  const u = STATE.reportUpdates || {};
  const sym = r.currency_symbol || '¥';
  const periodType = r.period_type === 'month' ? 'month' : 'year';
  const periodLabel = periodType === 'month' ? `${r.year} 年 ${r.month} 月度` : `${r.year} 年度`;
  const carName = STATE.overview?.car?.name || '我的特斯拉';
  const avgKwh100 = r.avg_wh_per_km != null ? Number(r.avg_wh_per_km) / 10 : null;
  const topPlace = r.top_place || r.most_visited_place || null;
  const sleepRate = r.sleep_rate_pct ?? r.sleep_ratio_pct;
  const fmtRouteShort = (d) => {
    if (!d) return '--';
    const s = d.start_address_short || d.start_address || '';
    const e = d.end_address_short || d.end_address || '';
    return s && e ? `${s} → ${e}` : (s || e || (d.start_date_local || '').slice(0, 10));
  };
  const b = {
    sym,
    periodType,
    periodLabel,
    carName,
    distKm: Number(r.total_distance_km || 0),
    driveCount: Number(r.drive_count || 0),
    driveMin: Number(r.drive_duration_min || 0),
    energyConsumed: Number(r.total_energy_consumed_kwh || 0),
    avgKwh100,
    energyAdded: Number(r.total_energy_added_kwh || 0),
    chargeCount: Number(r.charge_count || 0),
    chargeCost: Number(r.total_charge_cost || 0),
    iceCost: Number(r.ice_cost_estimate || 0),
    savings: Number(r.savings_vs_ice || 0),
    fastCnt: Number(r.fast_charge_count || 0),
    slowCnt: Number(r.slow_charge_count || 0),
    fastRatio: (Number(r.fast_charge_count || 0) + Number(r.slow_charge_count || 0)) > 0
      ? (Number(r.fast_charge_count || 0) / (Number(r.fast_charge_count || 0) + Number(r.slow_charge_count || 0))) * 100
      : 0,
    slowRatio: (Number(r.fast_charge_count || 0) + Number(r.slow_charge_count || 0)) > 0
      ? (Number(r.slow_charge_count || 0) / (Number(r.fast_charge_count || 0) + Number(r.slow_charge_count || 0))) * 100
      : 0,
    sleepRate,
    asleepPct: r.asleep_pct,
    offlinePct: r.offline_pct,
    asleepHours: r.asleep_hours,
    offlineHours: r.offline_hours,
    latestFw: r.latest_firmware_version || '--',
    currentFw: u.current_version || '--',
    totalUpdates: Number(u.total_updates || 0),
    topPlaceText: topPlace ? `${topPlace.address_short || topPlace.name || topPlace.display_name}（${fmtSep(topPlace.visit_count, 0)} 次）` : '--',
    longestText: r.longest_drive ? `${fmtSep(r.longest_drive.distance_km, 1)} km（${fmtRouteShort(r.longest_drive)}）` : '--',
    coldestText: r.coldest_drive ? `${fmtNum(r.coldest_drive.outside_temp_avg, 1)} °C（${(r.coldest_drive.start_date_local || '').slice(0, 10)}）` : '--',
    fastestText: r.max_speed_drive ? `${r.max_speed_drive.speed_max} km/h（${(r.max_speed_drive.start_date_local || '').slice(0, 10)}）` : '--',
    verdict: `${periodLabel}累计行驶 ${fmtSep(r.total_distance_km || 0, 1)} km，较同里程油车省下 ${sym}${fmtSep(r.savings_vs_ice || 0, 0)}${sleepRate != null ? `，综合休眠率达 ${fmtNum(sleepRate, 1)}%` : ''}。`,
  };
  const mdText = formatReportBriefingMarkdown(b);

  const html = `
    <div class="briefing-hero is-healthy">
      <div class="briefing-hero-score">
        <span class="briefing-score-num" style="color:var(--accent-blue);">${fmtSep(b.distKm, 0)}<small style="font-size:13px;font-weight:600;margin-left:3px;">km</small></span>
      </div>
      <div class="briefing-hero-main">
        <div class="briefing-hero-badges">
          <span class="badge badge-blue">${escapeHtml(b.periodLabel)}</span>
          <span class="badge badge-green">净省 ${escapeHtml(sym)}${fmtSep(b.savings, 0)}</span>
          ${b.sleepRate != null ? `<span class="badge badge-neutral">休眠率 ${fmtNum(b.sleepRate, 1)}%</span>` : ''}
        </div>
        <p class="briefing-hero-verdict">${escapeHtml(b.verdict)}</p>
      </div>
    </div>

    <div class="briefing-grid">
      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">1. 出行与里程总账</h4>
          <span class="briefing-module-sub">${fmtSep(b.driveCount, 0)} 趟行程</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">总行驶里程</span><span class="briefing-kv-v">${fmtSep(b.distKm, 1)} km</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">累计驾驶时长</span><span class="briefing-kv-v">${fmtDuration(b.driveMin)}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">单趟均距</span><span class="briefing-kv-v">${b.driveCount > 0 ? `${fmtNum(b.distKm / b.driveCount, 1)} km` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">最常到访地点</span><span class="briefing-kv-v" style="max-width:60%;text-align:right;">${escapeHtml(b.topPlaceText)}</span></div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">2. 能耗与油电经济账</h4>
          <span class="briefing-module-sub">${fmtSep(b.chargeCount, 0)} 次充电</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">行驶总耗电 / 充入电量</span><span class="briefing-kv-v">${fmtSep(b.energyConsumed, 1)} / ${fmtSep(b.energyAdded, 1)} 度</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">平均百公里电耗</span><span class="briefing-kv-v">${b.avgKwh100 != null ? `${fmtNum(b.avgKwh100, 1)} 度/百公里` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">累计电费 / 同里程油车</span><span class="briefing-kv-v">${escapeHtml(sym)}${fmtSep(b.chargeCost, 2)} / ${escapeHtml(sym)}${fmtSep(b.iceCost, 2)}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">累计净省油费</span><span class="briefing-kv-v" style="color:var(--accent-green);">${escapeHtml(sym)}${fmtSep(b.savings, 2)}</span></div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">3. ${b.periodType === 'month' ? '当月' : '全年'}之最亮点</h4>
          <span class="briefing-module-sub">极值与补能</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">最远单次行程</span><span class="briefing-kv-v" style="max-width:64%;text-align:right;">${escapeHtml(b.longestText)}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">最冷出发记录</span><span class="briefing-kv-v" style="color:var(--accent-cyan);">${escapeHtml(b.coldestText)}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">最高时速</span><span class="briefing-kv-v">${escapeHtml(b.fastestText)}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">快充 / 慢充</span><span class="briefing-kv-v">${b.fastCnt} 次 (${fmtNum(b.fastRatio, 1)}%) / ${b.slowCnt} 次 (${fmtNum(b.slowRatio, 1)}%)</span></div>
        </div>
      </section>

      <section class="briefing-module">
        <div class="briefing-module-head">
          <h4 class="briefing-module-title">4. 休眠健康与 OTA 演进</h4>
          <span class="briefing-module-sub">累计 ${b.totalUpdates} 版</span>
        </div>
        <div class="briefing-kv-list">
          <div class="briefing-kv"><span class="briefing-kv-k">综合休眠率</span><span class="briefing-kv-v" style="color:var(--accent-green);">${b.sleepRate != null ? `${fmtNum(b.sleepRate, 1)}%` : '--'}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">休眠 / 离线深睡占比</span><span class="briefing-kv-v">${fmtNum(b.asleepPct, 1)}% / ${fmtNum(b.offlinePct, 1)}%</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">周期内最新固件</span><span class="briefing-kv-v">${escapeHtml(b.latestFw)}</span></div>
          <div class="briefing-kv"><span class="briefing-kv-k">当前运行版本</span><span class="briefing-kv-v">${escapeHtml(b.currentFw)}</span></div>
          <div class="briefing-kv-sub">休眠 ${fmtSep(b.asleepHours, 0)} h · 离线/深睡 ${fmtSep(b.offlineHours, 0)} h</div>
        </div>
      </section>
    </div>

    <div class="briefing-footer">
      <span class="briefing-footer-hint">纯前端基于当前已加载报告与 OTA 数据实时生成，零额外 API 请求</span>
      <div class="briefing-footer-actions">
        <button type="button" id="report-briefing-copy-md-btn" class="btn btn-primary btn-sm">一键复制 Markdown 报告</button>
        <button type="button" id="report-briefing-close-btn" class="btn btn-secondary btn-sm">关闭</button>
      </div>
    </div>
  `;

  openModal('用车报告简报', `${b.periodLabel} · ${b.carName}`, html);
  const box = document.getElementById('modal-box');
  if (box) box.classList.add('modal-briefing');

  document.getElementById('report-briefing-close-btn')?.addEventListener('click', closeModal);
  document.getElementById('report-briefing-copy-md-btn')?.addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    try {
      await copyTextWithFallback(mdText);
      btn.textContent = '✓ 已复制 Markdown';
      toast('已复制 Markdown 用车报告到剪贴板', 'success');
      setTimeout(() => {
        if (document.body.contains(btn)) btn.textContent = '一键复制 Markdown 报告';
      }, 2200);
    } catch (err) {
      toast(`复制失败：${err.message}`, 'error');
    }
  });
}

function formatOtaDescriptionHtml(rawDesc) {
  const lines = String(rawDesc || '').split(/\r?\n/);
  const blocks = [];
  let listItems = [];
  const flushList = () => {
    if (listItems.length) {
      blocks.push(`<ul class="ota-feature-list">${listItems.map((li) => `<li>${escapeHtml(li)}</li>`).join('')}</ul>`);
      listItems = [];
    }
  };
  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (!line) {
      flushList();
      continue;
    }
    const m = line.match(/^(?:[-•*·]|\d+[.)])\s+(.+)$/);
    if (m) {
      listItems.push(m[1].trim());
    } else {
      flushList();
      blocks.push(`<p>${escapeHtml(line)}</p>`);
    }
  }
  flushList();
  return blocks.join('');
}

function openOtaImageLightbox(src) {
  if (!src) return;
  const overlay = document.createElement('div');
  overlay.className = 'ota-img-lightbox';
  const img = document.createElement('img');
  img.src = src;
  img.alt = '发行说明配图放大';
  overlay.appendChild(img);
  overlay.addEventListener('click', () => overlay.remove());
  document.body.appendChild(overlay);
}

function isOtaMaintenanceTitle(title) {
  const t = String(title || '').trim();
  if (!t) return false;
  return /^(?:安全改进|改善安保|小修小补|安全修复|常规修复|错误修复|minor\s*fixes|security\s*improvements|stability\s*improvements|bug\s*fixes)$/i.test(t);
}

const OTA_MAINT_SHIELD_SVG =
  '<svg class="ota-maint-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l7 3v5c0 5-3.5 8.5-7 10-3.5-1.5-7-5-7-10V6l7-3z"/><path d="M9.5 12l1.8 1.8 3.4-3.6"/></svg>';

async function openOtaNotesModal(version, refresh = false, prevVersion = null) {
  openModal(
    `OTA ${version} 发行说明`,
    refresh ? '正在同步发行说明与本地归档配图...' : '正在加载发行说明与个人备注...',
    '<div class="empty-state"><span class="spinner-inline"></span> 请稍候...</div>'
  );
  document.getElementById('modal-box')?.classList.add('modal-ota');
  const controller = new AbortController();
  const timeoutTimer = setTimeout(() => controller.abort(), 15000);
  try {
    const qs = new URLSearchParams();
    if (refresh) qs.set('refresh', '1');
    if (STATE.carId) qs.set('car_id', String(STATE.carId));
    if (prevVersion) qs.set('prev_version', String(prevVersion));
    const qsStr = qs.toString();
    const url = `/api/ota/${encodeURIComponent(version)}/notes${qsStr ? `?${qsStr}` : ''}`;
    const res = await apiFetch(url, { signal: controller.signal });
    clearTimeout(timeoutTimer);
    const highlights = Array.isArray(res.highlights) ? res.highlights : [];
    const curVer = String(res.version || version).trim();
    const effPrevVer = String(res.prev_version || prevVersion || '').trim();
    const isDark = STATE.theme === 'dark';
    const textOnly = localStorage.getItem('tesla_pulse_ota_text_only') === '1';

    const renderGroups = (list) => {
      const groups = [];
      const groupMap = new Map();
      for (const h of list) {
        const gKey = String(h.included_in || curVer || '更新说明').trim();
        if (!groupMap.has(gKey)) {
          const g = { version: gKey, items: [] };
          groupMap.set(gKey, g);
          groups.push(g);
        }
        groupMap.get(gKey).items.push(h);
      }
      return groups
        .map(
          (g) => `
          <section class="ota-ver-group">
            <h4 class="ota-ver-heading">${escapeHtml(g.version)}</h4>
            ${g.items
              .map((h) => {
                const imgUrl = isDark
                  ? h.dark_image_url || h.image_url || h.light_image_url || ''
                  : h.light_image_url || h.image_url || h.dark_image_url || '';
                const isMaint = isOtaMaintenanceTitle(h.title);
                const blockClasses = ['ota-feature-block'];
                if (imgUrl) blockClasses.push('ota-item-has-img');
                if (isMaint) blockClasses.push('ota-item-maintenance');
                const imgHtml = imgUrl
                  ? `<div class="ota-feature-img-wrap" data-lightbox-src="${escapeHtml(imgUrl)}"><img src="${escapeHtml(imgUrl)}" alt="${escapeHtml(h.title || '')}" decoding="async" /></div>`
                  : '';
                const bodyHtml = formatOtaDescriptionHtml(h.description || '');
                const iconHtml = isMaint ? OTA_MAINT_SHIELD_SVG : '';
                return `
              <article class="${blockClasses.join(' ')}">
                <h5 class="ota-feature-title">${iconHtml}${escapeHtml(h.title || '更新项')}</h5>
                ${imgHtml}
                <div class="ota-feature-body">${bodyHtml}</div>
              </article>`;
              })
              .join('')}
          </section>`
        )
        .join('');
    };

    const primaryItems = highlights.filter((h) => !h.is_earlier_bundle);
    const earlierItems = highlights.filter((h) => h.is_earlier_bundle);

    const primaryHtml = primaryItems.length ? renderGroups(primaryItems) : (earlierItems.length ? '' : '');
    const earlierHtml = earlierItems.length
      ? `<details class="ota-earlier-details"><summary>同时包含的早期官方说明（${earlierItems.length} 项 · 点击展开）</summary>${renderGroups(earlierItems)}</details>`
      : '';

    const streamHtml = highlights.length
      ? `<div class="ota-stream${textOnly ? ' ota-text-only' : ''}" id="ota-stream-root">${primaryHtml}${earlierHtml}</div>`
      : '<div class="empty-state" style="padding:18px;">暂未获取到该版本的中文更新内容，可点击「重新同步」或稍后再试。</div>';

    const srcText = res.source === 'tesla_official' ? '特斯拉官方发行说明' : 'Tessie 中文归档';
    const subParts = [effPrevVer ? `由 ${effPrevVer} 升级至 ${curVer}` : `版本 ${curVer}`];
    if (res.release_date) subParts.push(`发布于 ${res.release_date}`);
    if (res.fetched_at) subParts.push(`归档于 ${fmtBeijingTime(res.fetched_at).slice(0, 10)}`);
    subParts.push(srcText);

    const extLinkHtml = (res.source_url && res.source !== 'tesla_official')
      ? `<a href="${escapeHtml(res.source_url)}" target="_blank" rel="noopener noreferrer" class="btn btn-secondary btn-sm ota-tb-btn" title="查看 Tessie 原文" aria-label="查看 Tessie 原文">原文 ↗</a>`
      : '';

    const fbBanner = res.fallback_note
      ? `<div class="ota-fallback-banner">${escapeHtml(res.fallback_note)}</div>`
      : '';

    openModal(
      res.title || `${curVer} 发行说明`,
      subParts.join(' · '),
      `
      <div class="ota-modal-toolbar ota-toolbar-single">
        <div class="ota-seg-control" id="ota-view-mode-seg" role="group" aria-label="阅读模式">
          <button type="button" class="ota-seg-btn${textOnly ? '' : ' active'}" data-ota-mode="rich" aria-pressed="${textOnly ? 'false' : 'true'}">图文</button>
          <button type="button" class="ota-seg-btn${textOnly ? ' active' : ''}" data-ota-mode="text" aria-pressed="${textOnly ? 'true' : 'false'}">纯文</button>
        </div>
        <div class="ota-modal-tb-right">
          ${extLinkHtml}
          <button type="button" id="ota-refresh-btn" class="btn btn-secondary btn-sm ota-tb-btn">重新同步</button>
        </div>
      </div>
      ${fbBanner}
      ${res.error && !highlights.length ? `<div class="form-error" style="margin-bottom:12px;">${escapeHtml(res.error)}</div>` : ''}
      ${streamHtml}
      <form id="ota-custom-note-form" style="margin-top:16px;padding-top:14px;border-top:1px solid var(--border-subtle);">
        <div class="form-group">
          <label for="ota-custom-note-input">个人升级备注（本地保存）</label>
          <textarea id="ota-custom-note-input" rows="3" placeholder="记录本次升级后的续航表现、智驾体验或车机变化...">${escapeHtml(res.custom_note || '')}</textarea>
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px;">
          <button type="button" id="ota-modal-close-btn" class="btn btn-ghost btn-sm">关闭</button>
          <button type="submit" id="ota-save-note-btn" class="btn btn-primary btn-sm">保存备注</button>
        </div>
      </form>
      `
    );
    document.getElementById('modal-box')?.classList.add('modal-ota');

    // Auto-detect ultra-wide banner images (aspect ratio >= 2.0) and cleanly remove broken images
    document.querySelectorAll('#modal-body .ota-feature-img-wrap img').forEach((img) => {
      const handleBroken = () => {
        const wrap = img.closest('.ota-feature-img-wrap');
        const block = img.closest('.ota-feature-block');
        if (wrap) wrap.remove();
        if (block) {
          block.classList.remove('ota-item-has-img', 'ota-item-banner');
          block.classList.add('ota-item-no-img');
        }
      };
      const handleLoaded = () => {
        if (img.naturalWidth <= 0 || img.naturalHeight <= 0) {
          handleBroken();
          return;
        }
        const wrap = img.closest('.ota-feature-img-wrap');
        if (wrap) wrap.classList.add('ota-img-loaded');
        const ratio = img.naturalWidth / img.naturalHeight;
        const block = img.closest('.ota-feature-block');
        if (block && ratio >= 2.0 && !block.classList.contains('ota-item-maintenance')) {
          block.classList.add('ota-item-banner');
        }
      };
      img.addEventListener('error', handleBroken, { once: true });
      if (img.complete) {
        if (img.naturalWidth > 0) handleLoaded();
        else handleBroken();
      } else {
        img.addEventListener('load', handleLoaded, { once: true });
      }
    });

    document.querySelectorAll('#ota-view-mode-seg [data-ota-mode]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const nextTextOnly = btn.dataset.otaMode === 'text';
        localStorage.setItem('tesla_pulse_ota_text_only', nextTextOnly ? '1' : '0');
        const root = document.getElementById('ota-stream-root');
        if (root) root.classList.toggle('ota-text-only', nextTextOnly);
        document.querySelectorAll('#ota-view-mode-seg [data-ota-mode]').forEach((b) => {
          const active = (b.dataset.otaMode === 'text') === nextTextOnly;
          b.classList.toggle('active', active);
          b.setAttribute('aria-pressed', active ? 'true' : 'false');
        });
      });
    });

    document.querySelectorAll('#modal-body [data-lightbox-src]').forEach((el) => {
      el.addEventListener('click', () => openOtaImageLightbox(el.getAttribute('data-lightbox-src')));
    });

    document.getElementById('ota-modal-close-btn')?.addEventListener('click', closeModal);
    document.getElementById('ota-refresh-btn')?.addEventListener('click', () => openOtaNotesModal(version, true, effPrevVer || null));
    document.getElementById('ota-custom-note-form')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const btn = document.getElementById('ota-save-note-btn');
      btn.disabled = true;
      try {
        const note = document.getElementById('ota-custom-note-input').value.trim();
        await apiFetch(`/api/ota/${encodeURIComponent(version)}/notes`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ custom_note: note }),
        });
        toast(`已保存 ${version} 升级备注`, 'success');
      } catch (err) {
        toast(`保存备注失败：${err.message}`, 'error');
      } finally {
        btn.disabled = false;
      }
    });
  } catch (err) {
    clearTimeout(timeoutTimer);
    if (err.status !== 401) {
      const isTimeout = err.name === 'AbortError';
      const errMsg = isTimeout ? '请求超时（超过 15 秒），上游站点响应缓慢。' : err.message;
      const tessieUrl = `https://zh.stats.tessie.com/versions/${encodeURIComponent(version)}`;
      openModal(
        `OTA ${version} 加载失败`,
        '',
        `
        <div class="empty-state" style="padding:20px;">
          <p style="margin:0 0 14px;color:var(--text-primary);">${escapeHtml(errMsg)}</p>
          <div style="display:flex;justify-content:center;gap:10px;flex-wrap:wrap;">
            <button type="button" id="ota-retry-btn" class="btn btn-primary btn-sm">重试</button>
            <a href="${escapeHtml(tessieUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-secondary btn-sm">查看 Tessie 原文 ↗</a>
          </div>
        </div>
        `
      );
      document.getElementById('modal-box')?.classList.add('modal-ota');
      document.getElementById('ota-retry-btn')?.addEventListener('click', () => openOtaNotesModal(version, refresh, prevVersion));
    }
  }
}

// ---------------------------------------------------------------------------
// 7. Collector & Settings View
// ---------------------------------------------------------------------------

function _urlBase64ToUint8Array(base64String) {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
  const rawData = window.atob(base64);
  const out = new Uint8Array(rawData.length);
  for (let i = 0; i < rawData.length; i += 1) out[i] = rawData.charCodeAt(i);
  return out;
}

function detectDeviceHint() {
  const ua = navigator.userAgent || '';
  const isStandalone = Boolean(window.matchMedia?.('(display-mode: standalone)').matches || window.navigator.standalone === true);
  const w = Math.min(Number(window.screen?.width || 0), Number(window.screen?.height || 0));
  const h = Math.max(Number(window.screen?.width || 0), Number(window.screen?.height || 0));
  const dpr = Math.round(Number(window.devicePixelRatio || 1));
  const modeTag = isStandalone ? 'PWA' : '浏览器';

  if (/iPhone/i.test(ua)) {
    const key = `${w}x${h}@${dpr}`;
    const iphoneMap = {
      '440x956@3': '16 Pro Max',
      '402x874@3': '16 Pro',
      '430x932@3': '14/15/16 Pro Max',
      '393x852@3': '14 Pro/15/16',
      '428x926@3': '12/13 Pro Max / 14 Plus',
      '390x844@3': '12/13/14',
      '375x812@3': 'X/XS/11 Pro/mini',
      '414x896@3': 'XS Max/11 Pro Max',
      '414x896@2': 'XR/11',
      '375x667@2': 'SE/7/8',
    };
    const model = iphoneMap[key];
    return model ? `iPhone (${model}) · ${modeTag}` : `iPhone (${w}×${h}) · ${modeTag}`;
  }
  const isIpad = /iPad/i.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  if (isIpad) {
    return `iPad (${w}×${h}) · ${modeTag}`;
  }
  if (/Android/i.test(ua)) return `Android · ${modeTag}`;
  if (/Macintosh|Mac OS/i.test(ua)) return `Mac · ${/Safari/i.test(ua) && !/Chrome/i.test(ua) ? 'Safari' : '浏览器'}`;
  if (/Windows/i.test(ua)) return 'Windows 浏览器';
  return `Web 设备 · ${modeTag}`;
}

function _detectPushEnv() {
  const ua = navigator.userAgent || '';
  const isIos = /iPhone|iPad|iPod/i.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  const isStandalone = Boolean(window.matchMedia?.('(display-mode: standalone)').matches || window.navigator.standalone === true);
  const supported = Boolean('Notification' in window && 'serviceWorker' in navigator && 'PushManager' in window);
  const permission = 'Notification' in window ? Notification.permission : 'unsupported';
  let deviceLabel = 'Web 设备';
  if (/iPhone/i.test(ua)) deviceLabel = isStandalone ? 'iPhone PWA' : 'iPhone Safari';
  else if (/iPad/i.test(ua)) deviceLabel = isStandalone ? 'iPad PWA' : 'iPad Safari';
  else if (/Android/i.test(ua)) deviceLabel = isStandalone ? 'Android PWA' : 'Android 浏览器';
  else if (/Macintosh|Mac OS/i.test(ua)) deviceLabel = 'Mac 浏览器';
  else if (/Windows/i.test(ua)) deviceLabel = 'Windows 浏览器';
  const deviceHint = detectDeviceHint();
  return { isIos, isStandalone, supported, permission, deviceLabel, deviceHint };
}

function _pushStatusBadgeClass(status) {
  if (status === 'sent') return 'badge-green';
  if (status === 'partial') return 'badge-amber';
  if (status === 'failed') return 'badge-red';
  if (status === 'dnd_skipped' || status === 'delay_cancelled' || status === 'cooldown') return 'badge-blue';
  return 'badge-neutral';
}

function renderPushSettingsCardHtml(pushCfg, isAdmin, localSubscribed) {
  if (!pushCfg) {
    return `
      <div class="card push-card">
        <div class="card-header">
          <div>
            <h3 class="card-title">手机实时推送通知</h3>
            <span class="card-subtitle">暂未获取到推送服务配置</span>
          </div>
        </div>
      </div>
    `;
  }
  const env = _detectPushEnv();
  const rules = pushCfg.rules || {};
  const subs = Array.isArray(pushCfg.subscriptions) ? pushCfg.subscriptions : [];
  const subCount = Number(pushCfg.subscription_count ?? subs.length);
  const history = Array.isArray(pushCfg.history) ? pushCfg.history : [];
  const histOpen = Boolean(STATE.settingsPushHistoryOpen);
  const disabledAttr = isAdmin ? '' : 'disabled';

  let bannerHtml = '';
  if (env.isIos && !env.isStandalone) {
    bannerHtml = `
      <div class="push-env-banner is-ios-guide">
        <span>📱</span>
        <div>
          <strong>iOS 开启原生推送指引：</strong>当前为 Safari 网页模式。请点击底部分享按钮 → <strong>「添加到主屏幕」</strong>，再从桌面 <strong>Tesla Pulse</strong> 图标打开本页即可一键开启锁屏推送通知。
        </div>
      </div>
    `;
  } else if (!env.supported) {
    bannerHtml = `
      <div class="push-env-banner is-warn">
        <span>⚠️</span>
        <div>当前浏览器环境不支持 Web Push（需 HTTPS 访问及现代 Chrome / Safari 16.4+ / iOS 独立主屏幕 PWA）。仍可在此查看并调整全局推送规则。</div>
      </div>
    `;
  } else if (env.permission === 'denied') {
    bannerHtml = `
      <div class="push-env-banner is-warn">
        <span>🔕</span>
        <div>当前设备已拒绝通知权限，请在系统「设置 → 通知 / 浏览器权限」中允许 <strong>Tesla Pulse</strong> 发送通知后再重试。</div>
      </div>
    `;
  }

  const formatPushSubStatus = (st) => {
    if (st === 'ok') return '<span class="push-device-status-ok">送达正常</span>';
    if (!st || st === 'pending') return '<span>待首次发送</span>';
    return `<span class="push-device-status-err">${escapeHtml(st)}</span>`;
  };
  const deviceListHtml = subs.length > 0
    ? `<div class="push-device-list">
        <div class="push-device-list-head">已绑定推送设备（${fmtSep(subs.length, 0)} 台）</div>
        ${subs.map((s) => {
          const sid = s.sub_id || s.id || '';
          const autoName = s.device_hint || s.device_label || 'Web 设备';
          const displayName = s.alias ? `${s.alias}` : autoName;
          const subLabel = s.alias && autoName && s.alias !== autoName ? `（${autoName}）` : '';
          const lastTime = s.last_push_at || s.last_success_at || '';
          return `
            <div class="push-device-row${s.is_current ? ' is-current' : ''}">
              <div class="push-device-main">
                <div class="push-device-title-line">
                  <span>${escapeHtml(displayName)}${escapeHtml(subLabel)}</span>
                  ${s.is_current ? '<span class="badge badge-green">当前本机</span>' : ''}
                  <span class="push-device-fp">#${escapeHtml(sid)}${s.endpoint_tail ? ` · ${escapeHtml(s.endpoint_tail)}` : ''}</span>
                </div>
                <div class="push-device-meta">
                  <span>绑定：${escapeHtml((s.created_at || '--').slice(0, 16))}</span>
                  ${lastTime ? `<span>最近：${escapeHtml(lastTime.slice(0, 16))}</span>` : ''}
                  <span>状态：${formatPushSubStatus(s.last_status)}</span>
                </div>
              </div>
              <div class="push-device-actions">
                <button type="button" class="btn btn-secondary btn-sm push-dev-test-btn" data-sub-id="${escapeHtml(sid)}">测试此设备</button>
                <button type="button" class="btn btn-secondary btn-sm push-dev-alias-btn" data-sub-id="${escapeHtml(sid)}" data-sub-alias="${escapeHtml(s.alias || '')}">备注</button>
                <button type="button" class="btn btn-secondary btn-sm push-dev-del-btn" data-sub-id="${escapeHtml(sid)}" data-sub-name="${escapeHtml(displayName)}">删除</button>
              </div>
            </div>
          `;
        }).join('')}
      </div>`
    : '<div class="push-device-list"><div style="font-size:12px;color:var(--text-tertiary);">暂无已绑定设备</div></div>';

  const makeSwitch = (id, key, checked) => `
    <label class="push-switch" aria-label="${escapeHtml(key)}">
      <input id="${id}" type="checkbox" data-push-rule="${escapeHtml(key)}" ${checked ? 'checked' : ''} ${disabledAttr} />
      <span class="push-switch-slider"></span>
    </label>
  `;

  const wakeDelay = Number(rules.wake_delay_sec ?? 60);
  const histRowsHtml = history.length > 0
    ? history.map((h) => `
      <div class="push-history-row">
        <div class="push-history-main">
          <div class="push-history-top">
            <span class="push-history-title">${escapeHtml(h.title || h.rule_label || '通知')}</span>
            <span class="push-history-rule">[${escapeHtml(h.rule_label || h.rule_key || '')}]</span>
          </div>
          ${h.body ? `<div class="push-history-body">${escapeHtml(h.body)}</div>` : ''}
        </div>
        <div class="push-history-side">
          <span class="badge ${_pushStatusBadgeClass(h.status)}">${escapeHtml(h.status_label || h.status || '')}</span>
          <span class="push-history-ts">${escapeHtml(h.ts || '')}</span>
          ${h.detail ? `<span class="push-history-detail">${escapeHtml(h.detail)}</span>` : ''}
        </div>
      </div>
    `).join('')
    : '<div style="font-size:12px;color:var(--text-tertiary);padding:8px 2px;">暂无推送记录</div>';

  return `
    <div class="card push-card" id="push-settings-card">
      <div class="card-header">
        <div>
          <h3 class="card-title">手机实时推送通知（Web Push）</h3>
          <span class="card-subtitle">走标准 RFC 8291 + VAPID 协议 · 独立保存于 data/push_config.json · 零主库改动与零状态机干扰</span>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span class="badge ${subCount > 0 ? 'badge-green' : 'badge-neutral'}">已绑定 ${fmtSep(subCount, 0)} 台设备</span>
          ${!pushCfg.library_ready ? '<span class="badge badge-red">后端缺少 pywebpush</span>' : ''}
        </div>
      </div>

      ${bannerHtml}

      <div class="push-action-bar">
        <div class="push-action-status">
          <div class="push-action-status-line">
            <span>本机订阅状态：</span>
            <span class="badge ${localSubscribed ? 'badge-green' : 'badge-neutral'}" id="push-local-status-badge">${localSubscribed ? '已开启推送' : '未开启'}</span>
            <span style="font-size:12px;font-weight:400;color:var(--text-tertiary);">(${escapeHtml(env.deviceLabel)})</span>
          </div>
        </div>
        <div class="push-action-btns">
          ${localSubscribed
            ? `<button type="button" id="push-unsub-btn" class="btn btn-secondary btn-sm">关闭本机推送</button>`
            : `<button type="button" id="push-sub-btn" class="btn btn-primary btn-sm" ${!env.supported || (env.isIos && !env.isStandalone) ? 'disabled' : ''}>开启本机推送</button>`
          }
          <button type="button" id="push-test-btn" class="btn btn-secondary btn-sm" ${subCount === 0 ? 'disabled' : ''}>发送测试推送</button>
          <button type="button" id="push-test-delay-btn" class="btn btn-secondary btn-sm" ${subCount === 0 ? 'disabled' : ''} title="点击后倒计时 5 秒再发送，方便立即锁屏实测">5秒后测试</button>
        </div>
      </div>
      ${deviceListHtml}
      <div class="push-ios-hint">若显示已发送但未弹窗，请确认 iOS 设置 → 通知 → Tesla Pulse 已勾选横幅与声音，并划掉后台重开 PWA 加载最新推送服务。</div>

      <form id="push-rules-form">
        <div class="push-rule-groups">
          <!-- Group 1: Anomaly Alerts -->
          <div class="push-rule-group">
            <div class="push-rule-group-title">
              <span>异常告警组</span>
              <span class="push-rule-group-tag">默认可穿透勿扰</span>
            </div>
            <div class="push-rule-item">
              <div class="push-rule-info">
                <div class="push-rule-title">采集器连续报错 / Token 失效</div>
                <div class="push-rule-desc">连续 3 次非 408 异常或 Token 刷新失败告警（同类 30 分钟冷却）</div>
              </div>
              ${makeSwitch('push-r-collector-error', 'collector_error', rules.collector_error !== false)}
            </div>
            <div class="push-rule-item">
              <div class="push-rule-info">
                <div class="push-rule-title">驻车异常掉电告警</div>
                <div class="push-rule-desc">非哨兵/非预热驻车期间检测到异常表显掉电（≥2%）告警</div>
              </div>
              ${makeSwitch('push-r-abnormal-drain', 'abnormal_drain', rules.abnormal_drain !== false)}
            </div>
            <div class="push-rule-item">
              <div class="push-rule-info">
                <div class="push-rule-title">异常外部唤醒告警</div>
                <div class="push-rule-desc">休眠/静默期检测到非驾驶、非充电、车内无人上线告警</div>
              </div>
              ${makeSwitch('push-r-abnormal-wake', 'abnormal_wake', rules.abnormal_wake !== false)}
            </div>
          </div>

          <!-- Group 2: Vehicle States -->
          <div class="push-rule-group">
            <div class="push-rule-group-title">
              <span>车辆状态组</span>
              <span class="push-rule-group-tag">含防误报延迟</span>
            </div>
            <div class="push-rule-item">
              <div class="push-rule-info">
                <div class="push-rule-title">离线/休眠 → 在线唤醒提醒</div>
                <div class="push-rule-desc">延迟窗内若转行驶/充电或回睡则自动取消推送</div>
                <div class="push-wake-delay-row">
                  <label for="push-wake-delay-select">观察延迟：</label>
                  <select id="push-wake-delay-select" ${disabledAttr}>
                    <option value="0" ${wakeDelay === 0 ? 'selected' : ''}>0 秒（立即）</option>
                    <option value="30" ${wakeDelay === 30 ? 'selected' : ''}>30 秒</option>
                    <option value="60" ${wakeDelay === 60 ? 'selected' : ''}>60 秒（推荐）</option>
                    <option value="120" ${wakeDelay === 120 ? 'selected' : ''}>120 秒</option>
                  </select>
                </div>
              </div>
              ${makeSwitch('push-r-wake-from-sleep', 'wake_from_sleep', rules.wake_from_sleep !== false)}
            </div>
            <div class="push-rule-item">
              <div class="push-rule-info">
                <div class="push-rule-title">进入休眠/离线确认</div>
                <div class="push-rule-desc">车辆确认进入低功耗休眠或离线深睡状态时通知</div>
              </div>
              ${makeSwitch('push-r-sleep-entered', 'sleep_entered', Boolean(rules.sleep_entered))}
            </div>
          </div>

          <!-- Group 3: Charge & Drive -->
          <div class="push-rule-group">
            <div class="push-rule-group-title">
              <span>充电与行程组</span>
              <span class="push-rule-group-tag">日常用车简报</span>
            </div>
            <div class="push-rule-item">
              <div class="push-rule-info">
                <div class="push-rule-title">开始充电通知</div>
                <div class="push-rule-desc">插枪开始充电时提醒当前 SOC 与功率</div>
              </div>
              ${makeSwitch('push-r-charge-started', 'charge_started', rules.charge_started !== false)}
            </div>
            <div class="push-rule-item">
              <div class="push-rule-info">
                <div class="push-rule-title">充电结束/充满通知</div>
                <div class="push-rule-desc">结束时推送当前 SOC、充入度数与估算费用</div>
              </div>
              ${makeSwitch('push-r-charge-finished', 'charge_finished', rules.charge_finished !== false)}
            </div>
            <div class="push-rule-item">
              <div class="push-rule-info">
                <div class="push-rule-title">单次行程结束简报</div>
                <div class="push-rule-desc">每次行程结束时推送里程、耗电与达成率</div>
              </div>
              ${makeSwitch('push-r-drive-finished', 'drive_finished', Boolean(rules.drive_finished))}
            </div>
          </div>
        </div>

        <div class="push-dnd-bar">
          <div class="push-dnd-controls">
            <label class="push-dnd-check" for="push-dnd-enabled">
              <input id="push-dnd-enabled" type="checkbox" ${rules.dnd_enabled !== false ? 'checked' : ''} ${disabledAttr} />
              <span>夜间静默勿扰（北京时间）</span>
            </label>
            <div class="push-dnd-time-group">
              <input id="push-dnd-start" type="time" value="${escapeHtml(rules.dnd_start || '23:00')}" ${disabledAttr} />
              <span>至</span>
              <input id="push-dnd-end" type="time" value="${escapeHtml(rules.dnd_end || '07:00')}" ${disabledAttr} />
            </div>
            <label class="push-dnd-check" for="push-dnd-allow-alerts">
              <input id="push-dnd-allow-alerts" type="checkbox" ${rules.dnd_allow_alerts !== false ? 'checked' : ''} ${disabledAttr} />
              <span>允许异常告警组穿透勿扰</span>
            </label>
          </div>
          ${isAdmin
            ? '<button type="submit" id="push-save-rules-btn" class="btn btn-primary btn-sm">保存推送规则</button>'
            : '<span class="badge badge-neutral">仅管理员可修改规则</span>'
          }
        </div>
      </form>

      <div class="push-history-wrap">
        <button type="button" id="push-history-toggle" class="push-history-toggle" aria-expanded="${histOpen ? 'true' : 'false'}">
          <span>最近推送记录（共 ${fmtSep(history.length, 0)} 条，最多保留 20 条）</span>
          <span id="push-history-toggle-label">${histOpen ? '收起 ▴' : '展开查看 ▾'}</span>
        </button>
        <div id="push-history-list" class="push-history-list ${histOpen ? '' : 'hidden'}">
          ${histRowsHtml}
        </div>
      </div>
    </div>
  `;
}

async function _getCurrentPushSubscription() {
  try {
    if (!('serviceWorker' in navigator) || !('PushManager' in window)) return null;
    const reg = await navigator.serviceWorker.getRegistration('/');
    if (!reg || !reg.pushManager) return null;
    return await reg.pushManager.getSubscription();
  } catch (_) {
    return null;
  }
}

function bindPushSettingsCardEvents(pushCfg, isAdmin) {
  if (!pushCfg) return;
  const subBtn = document.getElementById('push-sub-btn');
  if (subBtn) {
    subBtn.addEventListener('click', () => {
      // CRITICAL for iOS Safari/PWA: invoke Notification.requestPermission() synchronously inside click gesture!
      let permPromise;
      try {
        permPromise = Promise.resolve(Notification.requestPermission());
      } catch (err) {
        toast(`无法请求通知权限：${err.message}`, 'error');
        return;
      }
      subBtn.disabled = true;
      subBtn.textContent = '正在开启...';
      permPromise
        .then(async (perm) => {
          if (perm !== 'granted') {
            throw new Error(perm === 'denied' ? '通知权限被拒绝，请在系统设置中允许' : '未授予通知权限');
          }
          const reg = await navigator.serviceWorker.ready;
          let sub = await reg.pushManager.getSubscription();
          if (!sub) {
            sub = await reg.pushManager.subscribe({
              userVisibleOnly: true,
              applicationServerKey: _urlBase64ToUint8Array(pushCfg.public_key),
            });
          }
          const subJson = sub.toJSON();
          const env = _detectPushEnv();
          await apiFetch('/api/push/subscribe', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              endpoint: subJson.endpoint,
              keys: subJson.keys,
              device_label: env.deviceLabel,
              device_hint: env.deviceHint,
            }),
          });
          toast('本机推送已开启！可点击「发送测试推送」验证锁屏提醒', 'success', 4500);
          loadSettingsView();
        })
        .catch((err) => {
          toast(`开启推送失败：${err.message}`, 'error', 5000);
          subBtn.disabled = false;
          subBtn.textContent = '开启本机推送';
        });
    });
  }

  const unsubBtn = document.getElementById('push-unsub-btn');
  if (unsubBtn) {
    unsubBtn.addEventListener('click', async () => {
      unsubBtn.disabled = true;
      unsubBtn.textContent = '正在关闭...';
      try {
        const sub = await _getCurrentPushSubscription();
        if (sub) {
          const ep = sub.endpoint;
          try { await sub.unsubscribe(); } catch (_) {}
          await apiFetch('/api/push/unsubscribe', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ endpoint: ep }),
          });
        }
        toast('已关闭本机推送通知', 'success');
        loadSettingsView();
      } catch (err) {
        toast(`关闭推送失败：${err.message}`, 'error');
        unsubBtn.disabled = false;
        unsubBtn.textContent = '关闭本机推送';
      }
    });
  }

  const testBtn = document.getElementById('push-test-btn');
  const sendTestPushNow = async (btnEl) => {
    const targetBtn = btnEl || testBtn;
    const orig = targetBtn ? targetBtn.textContent : '发送测试推送';
    if (targetBtn) {
      targetBtn.disabled = true;
      targetBtn.textContent = '正在发送...';
    }
    try {
      const res = await apiFetch('/api/push/test', { method: 'POST' });
      if (res.status === 'sent') {
        toast(`测试推送已送达（成功 ${res.sent_count} 台）`, 'success', 4000);
      } else if (res.status === 'partial') {
        toast(`部分送达：成功 ${res.sent_count} / 失败 ${res.failed_count}`, 'warning', 4500);
      } else if (res.status === 'no_subscribers') {
        toast('当前无已绑定推送设备，请先开启本机推送', 'warning', 4000);
      } else {
        toast(`测试推送未送达：${res.history_item?.detail || res.status_label || '失败'}`, 'error', 5000);
      }
      loadSettingsView();
    } catch (err) {
      toast(`测试推送异常：${err.message}`, 'error', 4500);
      if (targetBtn) {
        targetBtn.disabled = false;
        targetBtn.textContent = orig;
      }
    }
  };
  if (testBtn) {
    testBtn.addEventListener('click', () => sendTestPushNow(testBtn));
  }
  const delayTestBtn = document.getElementById('push-test-delay-btn');
  if (delayTestBtn) {
    delayTestBtn.addEventListener('click', () => {
      delayTestBtn.disabled = true;
      if (testBtn) testBtn.disabled = true;
      let remain = 5;
      delayTestBtn.textContent = `${remain}s 后发送...`;
      toast('将在 5 秒后发送测试推送，请立即锁屏测试提醒！', 'info', 4500);
      const timer = setInterval(() => {
        remain -= 1;
        if (remain > 0) {
          if (document.body.contains(delayTestBtn)) {
            delayTestBtn.textContent = `${remain}s 后发送...`;
          }
        } else {
          clearInterval(timer);
          sendTestPushNow(delayTestBtn);
        }
      }, 1000);
    });
  }

  const rulesForm = document.getElementById('push-rules-form');
  if (rulesForm && isAdmin) {
    rulesForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const saveBtn = document.getElementById('push-save-rules-btn');
      if (saveBtn) {
        saveBtn.disabled = true;
        saveBtn.textContent = '保存中...';
      }
      try {
        const payload = {
          wake_delay_sec: Number(document.getElementById('push-wake-delay-select')?.value ?? 60),
          dnd_enabled: Boolean(document.getElementById('push-dnd-enabled')?.checked),
          dnd_start: document.getElementById('push-dnd-start')?.value || '23:00',
          dnd_end: document.getElementById('push-dnd-end')?.value || '07:00',
          dnd_allow_alerts: Boolean(document.getElementById('push-dnd-allow-alerts')?.checked),
        };
        rulesForm.querySelectorAll('input[data-push-rule]').forEach((el) => {
          payload[el.dataset.pushRule] = Boolean(el.checked);
        });
        await apiFetch('/api/push/rules', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        toast('推送规则已保存并即时生效', 'success');
      } catch (err) {
        toast(`保存规则失败：${err.message}`, 'error');
      } finally {
        if (saveBtn) {
          saveBtn.disabled = false;
          saveBtn.textContent = '保存推送规则';
        }
      }
    });
  }

  const histToggle = document.getElementById('push-history-toggle');
  const histList = document.getElementById('push-history-list');
  const histLabel = document.getElementById('push-history-toggle-label');
  if (histToggle && histList) {
    histToggle.addEventListener('click', () => {
      STATE.settingsPushHistoryOpen = !STATE.settingsPushHistoryOpen;
      const open = STATE.settingsPushHistoryOpen;
      histToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      histList.classList.toggle('hidden', !open);
      if (histLabel) histLabel.textContent = open ? '收起 ▴' : '展开查看 ▾';
    });
  }

  document.querySelectorAll('.push-dev-test-btn').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const sid = btn.dataset.subId;
      if (!sid) return;
      btn.disabled = true;
      const orig = btn.textContent;
      btn.textContent = '发送中...';
      try {
        const res = await apiFetch(`/api/push/subscriptions/${encodeURIComponent(sid)}/test`, { method: 'POST' });
        if (res.status === 'sent') {
          toast(`设备 #${sid} 测试推送已送达`, 'success', 3500);
        } else {
          toast(`设备 #${sid} 未送达：${res.history_item?.detail || res.status_label || '失败'}`, 'error', 4500);
        }
        loadSettingsView();
      } catch (err) {
        toast(`单机测试失败：${err.message}`, 'error', 4500);
        btn.disabled = false;
        btn.textContent = orig;
      }
    });
  });

  document.querySelectorAll('.push-dev-alias-btn').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const sid = btn.dataset.subId;
      if (!sid) return;
      const curAlias = btn.dataset.subAlias || '';
      const next = window.prompt(`为设备 #${sid} 设置备注名（留空清除）：`, curAlias);
      if (next === null) return;
      try {
        const localSub = await _getCurrentPushSubscription();
        const headers = { 'Content-Type': 'application/json' };
        if (localSub && localSub.endpoint) headers['X-Push-Endpoint'] = localSub.endpoint;
        await apiFetch(`/api/push/subscriptions/${encodeURIComponent(sid)}`, {
          method: 'PATCH',
          headers,
          body: JSON.stringify({ alias: next.trim() }),
        });
        toast('设备备注已更新', 'success');
        loadSettingsView();
      } catch (err) {
        toast(`更新备注失败：${err.message}`, 'error');
      }
    });
  });

  document.querySelectorAll('.push-dev-del-btn').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const sid = btn.dataset.subId;
      const name = btn.dataset.subName || sid;
      if (!sid) return;
      if (!window.confirm(`确认删除推送设备「${name}」（#${sid}）？删除后该设备将不再收到实时通知。`)) return;
      btn.disabled = true;
      try {
        const localSub = await _getCurrentPushSubscription();
        const headers = {};
        if (localSub && localSub.endpoint) headers['X-Push-Endpoint'] = localSub.endpoint;
        await apiFetch(`/api/push/subscriptions/${encodeURIComponent(sid)}`, {
          method: 'DELETE',
          headers,
        });
        toast(`已删除设备 #${sid}`, 'success');
        loadSettingsView();
      } catch (err) {
        toast(`删除设备失败：${err.message}`, 'error');
        btn.disabled = false;
      }
    });
  });
}

function renderAutoBackupSectionHtml(backupInfo, isAdmin) {
  if (!backupInfo || !backupInfo.config) return '';
  const cfg = backupInfo.config || {};
  const snaps = Array.isArray(backupInfo.snapshots) ? backupInfo.snapshots : [];
  const enabled = Boolean(cfg.enabled);
  const freq = cfg.frequency === 'weekly' ? 'weekly' : 'daily';
  const weekday = Number.isInteger(cfg.weekday) ? cfg.weekday : 6;
  const timeVal = /^\d{2}:\d{2}$/.test(String(cfg.time || '')) ? String(cfg.time) : '01:30';
  const keepCount = Math.max(1, Math.min(7, Number(cfg.keep_count) || 2));
  const autoCount = snaps.filter((s) => s.kind === 'auto').length;
  const manualCount = snaps.length - autoCount;
  const totalSnapMb = snaps.reduce((acc, s) => acc + (Number(s.size_mb) || 0), 0);
  const totalSnapLabel = totalSnapMb >= 1024 ? `${fmtSep(totalSnapMb / 1024, 2)} GB` : `${fmtSep(totalSnapMb, 1)} MB`;
  const snapsOpen = Boolean(STATE.backupSnapshotsOpen);
  const disAttr = isAdmin ? '' : 'disabled';

  const weekdays = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
  const wdOpts = weekdays
    .map((lbl, idx) => `<option value="${idx}"${idx === weekday ? ' selected' : ''}>${lbl}</option>`)
    .join('');
  const keepOpts = [1, 2, 3, 4, 5, 6, 7]
    .map((n) => `<option value="${n}"${n === keepCount ? ' selected' : ''}>${n} 份</option>`)
    .join('');

  let lastHtml = '<span>上次自动：尚未执行</span>';
  if (cfg.last_status === 'ok' && cfg.last_run_at) {
    lastHtml = `<span class="backup-sched-status-ok">✓ 上次自动：成功</span><span>${escapeHtml(cfg.last_run_at)}${cfg.last_size_mb != null ? ` · ${fmtSep(cfg.last_size_mb, 1)} MB` : ''}</span>`;
  } else if (cfg.last_status === 'failed' && cfg.last_run_at) {
    lastHtml = `<span class="backup-sched-status-err">✕ 上次自动失败（${escapeHtml(cfg.last_run_at)}）：${escapeHtml(cfg.last_error || '未知错误')}</span>`;
  }

  const nextHtml = enabled
    ? `<span>下次预计：<strong>${escapeHtml(cfg.next_run_at || '计算中')}</strong>（北京时间）</span>`
    : '<span>下次预计：<strong>已停用</strong></span>';

  const spaceBadge = backupInfo.disk_free_gb != null
    ? `<span class="badge ${backupInfo.space_ok === false ? 'badge-red' : 'badge-green'}">可用 ${fmtSep(backupInfo.disk_free_gb, 1)} GB${backupInfo.required_gb != null ? ` / 需 ≥ ${fmtSep(backupInfo.required_gb, 2)} GB` : ''}</span>`
    : '';

  const snapRowsHtml = snaps.length
    ? snaps
        .map((s) => {
          const isAuto = s.kind === 'auto';
          const sizeTxt = Number(s.size_mb) >= 1024 ? `${fmtSep(Number(s.size_mb) / 1024, 2)} GB` : `${fmtSep(s.size_mb, 1)} MB`;
          return `
            <div class="backup-snap-row">
              <div class="backup-snap-main">
                <div class="backup-snap-top">
                  <span class="badge ${isAuto ? 'badge-blue' : 'badge-neutral'}">${isAuto ? '自动' : '手动'}</span>
                  <span class="backup-snap-name" title="${escapeHtml(s.filename)}">${escapeHtml(s.filename)}</span>
                </div>
                <div class="backup-snap-meta">${escapeHtml(s.created_at || s.mtime || '')} · ${sizeTxt}</div>
              </div>
              ${isAdmin ? `<button type="button" class="btn btn-danger btn-sm backup-snap-del-btn" data-snap-file="${escapeHtml(s.filename)}">删除</button>` : ''}
            </div>
          `;
        })
        .join('')
    : '<div class="backup-snap-empty">data/backups/ 暂无快照文件</div>';

  return `
    <div class="backup-sched-card">
      <div class="backup-sched-head">
        <div class="backup-sched-title">
          <span>自动安全热备份计划</span>
          <span class="badge ${enabled ? 'badge-green' : 'badge-neutral'}">${enabled ? '已启用' : '已停用'}</span>
          ${backupInfo.is_running ? '<span class="badge badge-blue">备份执行中...</span>' : ''}
        </div>
        <div class="backup-sched-meta">
          ${spaceBadge}
        </div>
      </div>
      <div class="backup-sched-bar">
        <label class="backup-sched-toggle" for="backup-auto-enabled">
          <input id="backup-auto-enabled" type="checkbox" ${enabled ? 'checked' : ''} ${disAttr} />
          <span>启用自动热备</span>
        </label>
        <label class="backup-sched-field" for="backup-auto-freq">
          <span>频率</span>
          <select id="backup-auto-freq" ${disAttr}>
            <option value="daily"${freq === 'daily' ? ' selected' : ''}>每天</option>
            <option value="weekly"${freq === 'weekly' ? ' selected' : ''}>每周</option>
          </select>
        </label>
        <label class="backup-sched-field${freq === 'weekly' ? '' : ' hidden'}" id="backup-auto-weekday-wrap" for="backup-auto-weekday">
          <span>执行日</span>
          <select id="backup-auto-weekday" ${disAttr}>${wdOpts}</select>
        </label>
        <label class="backup-sched-field" for="backup-auto-time">
          <span>时间</span>
          <input id="backup-auto-time" type="time" value="${escapeHtml(timeVal)}" ${disAttr} />
        </label>
        <label class="backup-sched-field" for="backup-auto-keep">
          <span>保留</span>
          <select id="backup-auto-keep" ${disAttr}>${keepOpts}</select>
        </label>
        <button type="button" id="save-backup-config-btn" class="btn btn-primary btn-sm backup-sched-save-btn" ${disAttr}>保存计划</button>
      </div>
      <div class="backup-sched-status">
        <div class="backup-sched-status-items">${lastHtml}</div>
        <div>${nextHtml}</div>
      </div>
      <div class="backup-sched-tip">每天凌晨自动留存健康快照并清理旧自动副本，不误删手动快照，绝不唤醒爱车（建议赶在 02:00 NAS 冷备与 04:00 异机备份前完成）。</div>
    </div>

    <div class="db-stats-panel backup-snap-panel">
      <button type="button" id="backup-snaps-toggle" class="db-core-toggle-bar${snapsOpen ? ' open' : ''}" aria-expanded="${snapsOpen ? 'true' : 'false'}" aria-controls="backup-snaps-panel">
        <span class="db-core-summary">
          <span class="db-core-chip">历史快照管理 <strong>${snaps.length} 份</strong></span>
          <span class="db-core-dot">·</span>
          <span class="db-core-chip">自动 <strong>${autoCount}</strong> / 手动 <strong>${manualCount}</strong></span>
          <span class="db-core-dot">·</span>
          <span class="db-core-chip">共 <strong>${totalSnapLabel}</strong></span>
        </span>
        <span class="db-core-toggle-label">${snapsOpen ? '收起 ▴' : '展开管理 ▾'}</span>
      </button>
      <div id="backup-snaps-panel" class="db-tbl-panel${snapsOpen ? ' open' : ''}">
        <div class="db-tbl-panel-inner">
          <div class="backup-snap-list">${snapRowsHtml}</div>
        </div>
      </div>
    </div>
  `;
}

async function loadSettingsView() {
  const container = document.getElementById('settings-content');
  const renderSeq = (STATE.settingsRenderSeq || 0) + 1;
  STATE.settingsRenderSeq = renderSeq;
  try {
    const logCat = STATE.logCategory || 'key';
    // Phase 1: Fast core paint — only await lightweight control/config/account endpoints
    const [collector, settings, accountsRes] = await Promise.all([
      apiFetch('/api/collector/status'),
      apiFetch('/api/settings'),
      apiFetch('/api/auth/accounts').catch(() => null),
    ]);
    if (renderSeq !== STATE.settingsRenderSeq) return;
    updateSidebarStatusDot(collector);
    const currentRole = accountsRes?.current_user?.role || 'admin';
    STATE.currentRole = currentRole;
    const isAdmin = currentRole === 'admin';

    const isEnabled = Boolean(collector.enabled);
    const statusText = isEnabled ? '运行中（实时采集）' : '已暂停';
    const stateDurText = collector.state_duration_seconds != null ? `已持续 ${fmtSecondsDuration(collector.state_duration_seconds)}` : '';
    const todayReq = Number(collector.today_requests_count ?? collector.requests_count ?? 0);
    const tokenStatusLabel = collector.token_invalid ? '已失效' : collector.has_token ? '有效' : '未配置';
    const tokenStatusCls = collector.token_invalid ? 'is-danger' : collector.has_token ? 'is-ok' : 'is-muted';
    const avgMsSub = collector.avg_response_ms != null ? ` · 均耗时 ${fmtSep(collector.avg_response_ms, 0)} ms` : '';
    const splitCoreMeta = (tblName) => {
      const m = CORE_TABLE_META[tblName];
      if (!m) return { zh: tblName, en: tblName, desc: tblName };
      const parts = String(m.label || tblName).split('/').map((s) => s.trim());
      return {
        zh: parts[0] || tblName,
        en: parts[1] || tblName,
        desc: m.desc || tblName,
      };
    };

    const exportOptions = EXPORTABLE_TABLES.map((t) => `<option value="${t.id}">${escapeHtml(t.label)}</option>`).join('');

    container.innerHTML = `
      <!-- Zone 1: Live Collector Engine & Audit Logs (Full Width) -->
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">实时采集引擎（防唤醒休眠状态机）</h3>
            <span class="card-subtitle">全自动变频采集 · 停稳后自动静默防唤醒，休眠期仅低频轻检不耗电</span>
          </div>
          <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
            <span class="badge ${isEnabled ? 'badge-green' : 'badge-neutral'}">${escapeHtml(statusText)}</span>
            <button type="button" id="collector-toggle-btn" class="btn ${isEnabled ? 'btn-danger' : 'btn-primary'} btn-sm">
              ${isEnabled ? '暂停采集' : '开启实时采集'}
            </button>
          </div>
        </div>

        <div class="grid-4" style="margin-bottom:16px;">
          <div class="mini-stat">
            <div class="mini-stat-label">状态机 ${tipIcon('离线=深睡或地库断网；休眠=4G低功耗待命；在线=车机醒着；行车/充电=高频采集。离线与休眠均为正常省电状态！')}</div>
            <div class="mini-stat-value">${stateBadge(collector.state)}</div>
            ${stateDurText ? `<div class="mini-stat-sub">${escapeHtml(stateDurText)}</div>` : ''}
          </div>
          <div class="mini-stat">
            <div class="mini-stat-label">静默等待剩余 ${tipIcon('停稳锁车后，采集器主动闭嘴暂停查车况的让睡倒计时；行驶、充电或已入睡时为 0s。')}</div>
            <div class="mini-stat-value" style="font-variant-numeric:tabular-nums;">${fmtSep(collector.suspend_remaining_seconds || 0, 0)} s</div>
          </div>
          <div class="mini-stat">
            <div class="mini-stat-label">内存缓冲队列 ${tipIcon('行驶中每秒轨迹先暂存内存再批量写入硬盘，减少 NAS 磁盘写入；停车或离线时为 0 条。')}</div>
            <div class="mini-stat-value" style="font-variant-numeric:tabular-nums;">${fmtSep(collector.buffer_size || 0, 0)} 条</div>
          </div>
          <div class="mini-stat">
            <div class="mini-stat-label">Token / 今日请求 ${tipIcon('按北京时间自然日统计今日请求数与近期平均响应耗时。正常休眠轻检约 1 分钟 1 次且绝不唤醒车辆。')}</div>
            <div class="mini-stat-value settings-token-val ${tokenStatusCls}">${escapeHtml(tokenStatusLabel)} · ${fmtSep(todayReq, 0)} 次</div>
            <div class="mini-stat-sub">今日请求${avgMsSub}</div>
          </div>
        </div>
        ${collector.token_invalid ? `<div class="form-error">认证失效：${escapeHtml(collector.auth_error || 'Token 已失效，请点击下方「凭证、密钥与账号安全」重新授权')}</div>` : ''}
        ${collector.last_error && !collector.token_invalid ? `<div class="form-error">最近异常：${escapeHtml(collector.last_error)}</div>` : ''}

        <div class="card-header audit-log-header" style="margin-bottom:8px;">
          <strong class="audit-log-title">实时采集审计日志<span class="audit-log-sub">（北京时间 · 自动滚动清理防膨胀）</span></strong>
          <div class="audit-log-actions">
            <button type="button" id="toggle-raw-logs-btn" class="btn btn-ghost btn-sm audit-log-raw-btn ${STATE.showRawLogs ? 'active' : ''}" aria-pressed="${STATE.showRawLogs ? 'true' : 'false'}" title="切换显示英文原始日志">原文</button>
            <button type="button" id="refresh-logs-btn" class="btn btn-ghost btn-sm" style="flex-shrink:0;white-space:nowrap;">刷新日志</button>
          </div>
        </div>
        <div class="log-filter-pills" id="log-filter-pills">
          <button type="button" class="log-pill ${logCat === 'key' ? 'active' : ''}" data-log-cat="key">关键与异常 <span class="log-pill-cnt" data-log-cnt="key">--</span></button>
          <button type="button" class="log-pill ${logCat === 'all' ? 'active' : ''}" data-log-cat="all">全部 <span class="log-pill-cnt" data-log-cnt="all">--</span></button>
          <button type="button" class="log-pill ${logCat === 'errors' ? 'active' : ''}" data-log-cat="errors">仅异常 <span class="log-pill-cnt" data-log-cnt="errors">--</span></button>
          <button type="button" class="log-pill ${logCat === 'heartbeat' ? 'active' : ''}" data-log-cat="heartbeat">轻检心跳 <span class="log-pill-cnt" data-log-cnt="heartbeat">--</span></button>
        </div>
        <div id="collector-logs-box" class="log-box"><div class="empty-state" style="padding:16px;"><span class="spinner-inline"></span> 正在加载采集审计日志...</div></div>
      </div>

      <!-- Zone 2: 1:1 Two-Column Config & Security -->
      <div class="settings-two-col">
        <!-- Left: Map Engine & Cost/Battery Parameters -->
        <div class="card settings-card-fill">
          <div class="card-header">
            <div>
              <h3 class="card-title">地图引擎与全局基准</h3>
              <span class="card-subtitle">仅保存普通运行参数，绝不触碰或覆盖已加密密钥</span>
            </div>
          </div>
          <form id="app-settings-form" class="settings-form-fill">
            <div class="form-group">
              <label for="set-map-provider">首选地图引擎</label>
              <select id="set-map-provider">
                <option value="amap" ${settings.map_provider === 'amap' ? 'selected' : ''}>高德地图 JS API 2.0（GCJ-02）</option>
                <option value="mapbox" ${settings.map_provider === 'mapbox' ? 'selected' : ''}>Mapbox GL JS（WGS-84）</option>
                <option value="leaflet" ${settings.map_provider === 'leaflet' ? 'selected' : ''}>Leaflet / OSM 免费兜底（WGS-84）</option>
              </select>
            </div>
            <label class="settings-inline-check" for="set-osm-nominatim">
              <input id="set-osm-nominatim" type="checkbox" style="width:auto;" ${settings.osm_nominatim_enabled ? 'checked' : ''} />
              <span>启用 OSM Nominatim 作为逆地理兜底（新增地点自动缓存）</span>
            </label>

            <div class="settings-param-grid">
              <div class="form-group">
                <label for="set-elec-rate">默认电价 (元/kWh)</label>
                <input id="set-elec-rate" type="number" step="0.01" min="0" value="${settings.default_electricity_rate ?? 0.52}" />
              </div>
              <div class="form-group">
                <label for="set-gas-price">对比油价 (元/升)</label>
                <input id="set-gas-price" type="number" step="0.05" min="0" value="${settings.gas_price_per_liter ?? 7.8}" />
              </div>
              <div class="form-group">
                <label for="set-gas-l100">油车油耗 (L/100km)</label>
                <input id="set-gas-l100" type="number" step="0.1" min="0" value="${settings.gas_consumption_l_per_100km ?? 8.5}" />
              </div>
              <div class="form-group">
                <label for="set-new-car-kwh" class="settings-label-tip">
                  <span>新车容量校准 (kWh)</span>
                  ${tipIcon('范围 30~150 kWh。填写新车 100% 满充表显 km × 额定能耗系数（如 435 km × 0.13825 ≈ 60.1 kWh），留空则使用自动估算基准。')}
                </label>
                <input id="set-new-car-kwh" type="number" step="0.1" min="30" max="150" value="${settings.new_car_usable_kwh != null ? fmtNum(settings.new_car_usable_kwh, 2) : ''}" placeholder="如 60.1（留空自动估算）" />
              </div>
            </div>

            <div class="settings-form-footer">
              <button type="submit" id="save-settings-btn" class="btn btn-primary">保存系统设置</button>
            </div>
          </form>
        </div>

        <!-- Right: Credentials, Keys & Account Security (Merged Read-Only Card) -->
        <div class="card settings-card-fill">
          <div class="card-header">
            <div>
              <h3 class="card-title">凭证、密钥与账号安全（只读保护）</h3>
              <span class="card-subtitle">主页面不常驻输入框，点击右侧按钮在独立弹窗中安全修改</span>
            </div>
            <span class="badge badge-blue">Fernet + PBKDF2 加密</span>
          </div>

          <div class="settings-sec-group-title">第三方接口凭证</div>
          <div class="secret-status-list">
            <div class="settings-secret-row">
              <div class="settings-secret-main">
                <div class="settings-secret-title">Tesla 账号授权（Refresh Token）</div>
                <div class="settings-secret-meta">
                  ${
                    collector.token_invalid
                      ? '<span class="badge badge-red">已失效 · 需重授</span>'
                      : collector.has_token
                      ? `<span class="badge badge-green">已配置 · 有效</span><span>${collector.region === 'global' ? '国际区' : '中国区'}</span>`
                      : '<span class="badge badge-neutral">未配置</span>'
                  }
                </div>
              </div>
              <button type="button" id="btn-cfg-tesla-token" class="btn btn-secondary btn-sm">${collector.has_token ? '更换 / 清除' : '配置'}</button>
            </div>

            <div class="settings-secret-row">
              <div class="settings-secret-main">
                <div class="settings-secret-title">高德地图底图（JS Key &amp; 安全密钥）</div>
                <div class="settings-secret-meta">
                  ${
                    settings.has_amap_key && settings.has_amap_security_code
                      ? '<span class="badge badge-green">已配置</span><span>Key 与安全密钥均就绪</span>'
                      : settings.has_amap_key
                      ? '<span class="badge badge-amber">缺安全密钥</span>'
                      : '<span class="badge badge-neutral">未配置（OSM 兜底）</span>'
                  }
                </div>
              </div>
              <button type="button" id="btn-cfg-amap-js" class="btn btn-secondary btn-sm">${settings.has_amap_key || settings.has_amap_security_code ? '修改 / 清除' : '配置'}</button>
            </div>

            <div class="settings-secret-row">
              <div class="settings-secret-main">
                <div class="settings-secret-title">高德逆地理编码（Web 服务 Geo Key）</div>
                <div class="settings-secret-meta">
                  ${
                    !settings.has_amap_web_key
                      ? '<span class="badge badge-neutral">未配置</span>'
                      : settings.amap_web_key_status === 'error'
                      ? `<span class="badge badge-red">调用异常</span><span>${escapeHtml(settings.amap_web_key_last_error || '')}</span>`
                      : '<span class="badge badge-green">已配置 · 正常</span>'
                  }
                </div>
              </div>
              <button type="button" id="btn-cfg-amap-web" class="btn btn-secondary btn-sm">${settings.has_amap_web_key ? '修改 / 清除' : '配置'}</button>
            </div>

            <div class="settings-secret-row is-last">
              <div class="settings-secret-main">
                <div class="settings-secret-title">Mapbox Access Token（可选）</div>
                <div class="settings-secret-meta">
                  ${
                    settings.has_mapbox_token
                      ? '<span class="badge badge-green">已配置</span>'
                      : '<span class="badge badge-neutral">未配置</span>'
                  }
                </div>
              </div>
              <button type="button" id="btn-cfg-mapbox" class="btn btn-secondary btn-sm">${settings.has_mapbox_token ? '修改 / 清除' : '配置'}</button>
            </div>
          </div>

          <div class="settings-sec-divider"></div>

          <div class="settings-sec-group-title">账号与权限</div>
          <div class="secret-status-list">
            <div class="settings-secret-row">
              <div class="settings-secret-main">
                <div class="settings-secret-title">当前登录账号</div>
                <div class="settings-secret-meta">
                  <strong>${escapeHtml(accountsRes?.current_user?.username || STATE.username || 'admin')}</strong>
                  <span class="badge ${isAdmin ? 'badge-green' : 'badge-neutral'}">${isAdmin ? '管理员' : '只读成员'}</span>
                </div>
              </div>
              <button type="button" id="btn-open-change-password" class="btn btn-secondary btn-sm">修改密码</button>
            </div>

            <div class="settings-secret-row is-last">
              <div class="settings-secret-main">
                <div class="settings-secret-title">系统账号概览</div>
                <div class="settings-secret-meta">
                  <span>共 <strong>${fmtSep(accountsRes?.total_count ?? 1, 0)}</strong> 个 / 启用 <strong>${fmtSep(accountsRes?.active_count ?? 1, 0)}</strong> 个</span>
                </div>
              </div>
              ${isAdmin ? '<button type="button" id="btn-open-manage-accounts" class="btn btn-primary btn-sm">管理 / 添加账号</button>' : '<span class="badge badge-neutral">仅管理员可管理</span>'}
            </div>

            <div class="settings-secret-row mobile-settings-logout-row is-last">
              <div class="settings-secret-main">
                <div class="settings-secret-title">退出当前会话</div>
                <div class="settings-secret-meta">
                  <span>当前登录：<strong>${escapeHtml(accountsRes?.current_user?.username || STATE.username || 'admin')}</strong></span>
                </div>
              </div>
              <button type="button" id="mobile-settings-logout-btn" class="btn btn-danger btn-sm">退出登录</button>
            </div>
          </div>
        </div>
      </div>

      <!-- Zone 2.5: Web Push Notification System (Async Non-Blocking Hydration) -->
      <div id="settings-push-slot">
        <div class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">手机实时推送通知（PWA Web Push）</h3>
              <span class="card-subtitle">正在读取推送配置与已订阅设备...</span>
            </div>
          </div>
          <div class="empty-state" style="padding:14px;"><span class="spinner-inline"></span> 加载中...</div>
        </div>
      </div>

      <!-- Zone 3: SQLite Data Center (Full Width) -->
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">SQLite 数据中心</h3>
            <span class="card-subtitle">支持 TeslaMate 历史备份无损导入、白名单表流式导出及 SQLite Online Backup API 安全热备份</span>
          </div>
        </div>

        <div class="db-overview-bar">
          <div class="db-overview-main" id="settings-db-overview-main">
            <div class="db-overview-line"><span class="spinner-inline"></span> 正在统计数据库体积与表行数...</div>
            <div class="db-overview-sub">最近备份：查询中...</div>
          </div>
          <button type="button" id="safe-hot-backup-btn" class="btn btn-primary btn-sm db-backup-btn">安全热备份（SQLite Online Backup API）</button>
        </div>
        <div id="backup-result-banner" class="hidden" style="margin-bottom:14px;"></div>

        <div id="settings-backup-slot">
          <div class="empty-state" style="padding:12px;"><span class="spinner-inline"></span> 正在加载自动备份计划与快照列表...</div>
        </div>

        <div id="settings-db-tables-slot"></div>

        <div class="settings-io-grid">
          <div class="settings-io-card">
            <h4 class="settings-io-title">导入 TeslaMate 备份 (.sql.gz / .sql)</h4>
            <form id="data-import-form" class="settings-io-form">
              <div class="form-group">
                <label for="import-file">方式一：上传备份文件</label>
                <input id="import-file" type="file" accept=".gz,.sql" />
              </div>
              <div class="form-group">
                <label for="import-path">方式二：容器内/宿主机本地路径（推荐大文件）</label>
                <input id="import-path" type="text" placeholder="例如：/data/teslamate_latest.sql.gz" />
              </div>
              <label class="settings-inline-check" for="import-thin" style="margin-bottom:12px;">
                <input id="import-thin" type="checkbox" checked style="width:auto;" />
                <span>智能去重完全静止的连续重复点（大幅减体积且零信息损失）</span>
              </label>
              <div class="settings-io-footer">
                <button type="submit" id="import-submit-btn" class="btn btn-secondary btn-sm">开始分批导入</button>
              </div>
            </form>
          </div>

          <div class="settings-io-card">
            <h4 class="settings-io-title">白名单数据表流式导出</h4>
            <div class="settings-io-form">
              <div class="form-group">
                <label for="export-table-select">选择导出表（已自动过滤敏感密钥表，VIN 脱敏）</label>
                <select id="export-table-select">${exportOptions}</select>
              </div>
              <div class="form-group">
                <label for="export-format-select">导出格式</label>
                <select id="export-format-select">
                  <option value="csv">CSV（表格 / Excel 兼容）</option>
                  <option value="json">JSON（程序处理）</option>
                </select>
              </div>
              <div class="settings-io-footer">
                <button type="button" id="export-download-btn" class="btn btn-secondary btn-sm">下载导出文件</button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <footer class="settings-credits-footer">
        <span class="settings-credits-text"><strong>Tesla Pulse</strong> · <code>v20270102d</code> · 由 <strong>Ou × Gemini × Antigravity</strong> 合力完成</span>
        <button type="button" id="settings-open-changelog-btn" class="settings-credits-link">查看版本更新明细 ↗</button>
      </footer>
    `;

    // Bind quick jump to Chapter 9 Changelog in User Guide
    document.getElementById('settings-open-changelog-btn')?.addEventListener('click', () => {
      openUserGuideModal('changelog');
    });

    // Phase 2: Independent Non-Blocking Async Hydrators (isolated error handling per section)
    const hydrateLogs = async (cat = STATE.logCategory || 'key') => {
      const box = document.getElementById('collector-logs-box');
      if (box) {
        box.innerHTML = '<div class="empty-state" style="padding:16px;"><span class="spinner-inline"></span> 正在加载采集审计日志...</div>';
      }
      document.querySelectorAll('#log-filter-pills .log-pill').forEach((p) => {
        p.classList.toggle('active', (p.dataset.logCat || 'key') === cat);
      });
      try {
        const logsRes = await apiFetch(`/api/collector/logs?limit=150&category=${encodeURIComponent(cat)}`);
        if (renderSeq !== STATE.settingsRenderSeq) return;
        const logCounts = logsRes?.counts || { all: 0, key: 0, errors: 0, heartbeat: 0 };
        document.querySelectorAll('#log-filter-pills [data-log-cnt]').forEach((el) => {
          const k = el.dataset.logCnt;
          el.textContent = fmtSep(logCounts[k] ?? 0, 0);
        });
        const foldEnabled = cat === 'all' || cat === 'heartbeat';
        STATE.lastAuditLogItems = logsRes?.items || [];
        STATE.lastAuditFoldEnabled = foldEnabled;
        const logsBox = document.getElementById('collector-logs-box');
        if (logsBox) {
          logsBox.innerHTML = renderAuditLogsHtml(STATE.lastAuditLogItems, foldEnabled, Boolean(STATE.showRawLogs));
          logsBox.querySelectorAll('.log-fold-summary').forEach((btn) => {
            btn.addEventListener('click', () => {
              const target = document.getElementById(btn.dataset.foldTarget);
              if (!target) return;
              target.classList.toggle('hidden');
            });
          });
        }
      } catch (err) {
        if (renderSeq !== STATE.settingsRenderSeq) return;
        const logsBox = document.getElementById('collector-logs-box');
        if (logsBox) {
          logsBox.innerHTML = `<div class="empty-state" style="padding:14px;">加载采集日志失败：${escapeHtml(err.message || '网络异常')} <button type="button" class="btn btn-ghost btn-sm" id="retry-logs-btn" style="margin-left:8px;">重试</button></div>`;
          document.getElementById('retry-logs-btn')?.addEventListener('click', () => hydrateLogs(cat));
        }
      }
    };

    const hydratePush = async () => {
      const slot = document.getElementById('settings-push-slot');
      try {
        const localSub = await _getCurrentPushSubscription();
        const envHint = detectDeviceHint();
        const pushHeaders = {};
        if (localSub && localSub.endpoint) {
          pushHeaders['X-Push-Endpoint'] = localSub.endpoint;
          if (envHint) pushHeaders['X-Device-Hint'] = encodeURIComponent(envHint);
        }
        const pushCfg = await apiFetch('/api/push/config', { headers: pushHeaders });
        if (renderSeq !== STATE.settingsRenderSeq || !slot) return;
        slot.innerHTML = renderPushSettingsCardHtml(
          pushCfg,
          isAdmin,
          Boolean(pushCfg && Array.isArray(pushCfg.subscriptions) && pushCfg.subscriptions.some((s) => s.is_current))
        );
        bindPushSettingsCardEvents(pushCfg, isAdmin);
      } catch (err) {
        if (renderSeq !== STATE.settingsRenderSeq || !slot) return;
        slot.innerHTML = `
          <div class="card">
            <div class="card-header">
              <div>
                <h3 class="card-title">手机实时推送通知（PWA Web Push）</h3>
                <span class="card-subtitle">推送配置加载失败：${escapeHtml(err.message || '接口异常')}</span>
              </div>
              <button type="button" class="btn btn-ghost btn-sm" id="retry-push-btn">重试</button>
            </div>
          </div>`;
        document.getElementById('retry-push-btn')?.addEventListener('click', hydratePush);
      }
    };

    const hydrateDbStats = async () => {
      const ovMain = document.getElementById('settings-db-overview-main');
      const tblSlot = document.getElementById('settings-db-tables-slot');
      try {
        const dbStats = await apiFetch('/api/system/db-stats');
        if (renderSeq !== STATE.settingsRenderSeq) return;
        const dbTablesList = Array.isArray(dbStats?.tables) ? dbStats.tables : [];
        const dbRowByName = {};
        dbTablesList.forEach((t) => { dbRowByName[t.table] = Number(t.row_count ?? 0); });
        const coreSummaryChips = [
          { label: '行程', key: 'drives' },
          { label: '充电', key: 'charging_processes' },
          { label: '轨迹点', key: 'positions' },
          { label: '状态', key: 'states' },
        ]
          .filter((c) => dbRowByName[c.key] != null)
          .map((c) => `<span class="db-core-chip">${c.label} <strong>${fmtSep(dbRowByName[c.key], 0)}</strong></span>`)
          .join('<span class="db-core-dot">·</span>');
        const tablesOpen = Boolean(STATE.settingsDbTablesOpen);
        const dbKvRowsHtml = dbTablesList
          .map((t) => {
            const meta = splitCoreMeta(t.table);
            return `
              <div class="db-kv-row">
                <span class="db-kv-name">
                  <span class="db-kv-zh">${escapeHtml(meta.zh)}</span>
                  <code class="db-kv-en">${escapeHtml(meta.en)}</code>
                  ${tipIcon(meta.desc)}
                </span>
                <strong class="db-kv-val">${fmtSep(t.row_count ?? 0, 0)}</strong>
              </div>`;
          })
          .join('');
        const rawArch = dbStats?.raw_archive_stats || null;
        const rawArchSummaryHtml = rawArch
          ? ` <span class="db-ov-sep">·</span> 原始遥测归档 <strong title="100% 脱敏原始 vehicle_data 差异压缩归档（telemetry_raw_archives）">${fmtSep(rawArch.row_count || 0, 0)}</strong> 条 <span class="db-ov-dim">(${fmtNum(rawArch.compressed_mb, 2)} MB / 压缩率 ${fmtNum(rawArch.compression_ratio_pct, 0)}%)</span>`
          : '';
        if (ovMain) {
          ovMain.innerHTML = `
            <div class="db-overview-line">
              库体积 <strong>${fmtSep(dbStats.db_size_mb, 1)} MB</strong>
              <span class="db-ov-sep">·</span>
              总行数 <strong>${fmtSep(dbStats.total_rows || 0, 0)}</strong>
              ${rawArchSummaryHtml}
            </div>
            <div class="db-overview-sub">
              ${
                dbStats?.latest_backup
                  ? `最近备份：${escapeHtml(fmtBeijingTime(dbStats.latest_backup.mtime))}（${fmtSep(dbStats.latest_backup.size_mb, 1)} MB）`
                  : '最近备份：暂无热备份记录'
              }
            </div>`;
        }
        if (tblSlot) {
          tblSlot.innerHTML = `
            <div class="db-stats-panel">
              <button type="button" id="db-core-tables-toggle" class="db-core-toggle-bar${tablesOpen ? ' open' : ''}" aria-expanded="${tablesOpen ? 'true' : 'false'}" aria-controls="db-core-tables-panel">
                <span class="db-core-summary">${coreSummaryChips || `共 ${dbTablesList.length} 张核心表`}</span>
                <span class="db-core-toggle-label">${tablesOpen ? '收起 ▴' : `展开全部 ${dbTablesList.length} 张核心表 ▾`}</span>
              </button>
              <div id="db-core-tables-panel" class="db-tbl-panel${tablesOpen ? ' open' : ''}">
                <div class="db-tbl-panel-inner">
                  <div class="db-kv-grid">${dbKvRowsHtml}</div>
                </div>
              </div>
            </div>`;
          const coreToggleBtn = document.getElementById('db-core-tables-toggle');
          const corePanel = document.getElementById('db-core-tables-panel');
          if (coreToggleBtn && corePanel) {
            coreToggleBtn.addEventListener('click', () => {
              STATE.settingsDbTablesOpen = !STATE.settingsDbTablesOpen;
              const open = STATE.settingsDbTablesOpen;
              coreToggleBtn.classList.toggle('open', open);
              coreToggleBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
              corePanel.classList.toggle('open', open);
              const lbl = coreToggleBtn.querySelector('.db-core-toggle-label');
              if (lbl) lbl.textContent = open ? '收起 ▴' : `展开全部 ${dbTablesList.length} 张核心表 ▾`;
            });
          }
        }
      } catch (err) {
        if (renderSeq !== STATE.settingsRenderSeq) return;
        if (ovMain) {
          ovMain.innerHTML = `
            <div class="db-overview-line">数据库统计加载失败：${escapeHtml(err.message || '接口异常')} <button type="button" class="btn btn-ghost btn-sm" id="retry-db-stats-btn" style="margin-left:8px;">重试</button></div>
            <div class="db-overview-sub">其他设置项不受影响</div>`;
          document.getElementById('retry-db-stats-btn')?.addEventListener('click', hydrateDbStats);
        }
      }
    };

    const hydrateBackup = async () => {
      const slot = document.getElementById('settings-backup-slot');
      try {
        const backupInfo = await apiFetch('/api/backup/config');
        if (renderSeq !== STATE.settingsRenderSeq || !slot) return;
        slot.innerHTML = renderAutoBackupSectionHtml(backupInfo, isAdmin);
        const bkFreqEl = document.getElementById('backup-auto-freq');
        const bkWdWrap = document.getElementById('backup-auto-weekday-wrap');
        if (bkFreqEl && bkWdWrap) {
          bkFreqEl.addEventListener('change', () => {
            bkWdWrap.classList.toggle('hidden', bkFreqEl.value !== 'weekly');
          });
        }
        document.getElementById('save-backup-config-btn')?.addEventListener('click', async () => {
          const saveBtn = document.getElementById('save-backup-config-btn');
          const payload = {
            enabled: Boolean(document.getElementById('backup-auto-enabled')?.checked),
            frequency: document.getElementById('backup-auto-freq')?.value || 'daily',
            weekday: Number(document.getElementById('backup-auto-weekday')?.value ?? 6),
            time: document.getElementById('backup-auto-time')?.value || '01:30',
            keep_count: Number(document.getElementById('backup-auto-keep')?.value ?? 2),
          };
          if (saveBtn) {
            saveBtn.disabled = true;
            saveBtn.textContent = '保存中...';
          }
          try {
            await apiFetch('/api/backup/config', {
              method: 'PUT',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify(payload),
            });
            toast('自动安全热备份计划已保存', 'success');
            hydrateBackup();
          } catch (err) {
            toast(`保存计划失败：${err.message}`, 'error');
            if (saveBtn) {
              saveBtn.disabled = false;
              saveBtn.textContent = '保存计划';
            }
          }
        });
        const snapToggleBtn = document.getElementById('backup-snaps-toggle');
        const snapPanel = document.getElementById('backup-snaps-panel');
        if (snapToggleBtn && snapPanel) {
          snapToggleBtn.addEventListener('click', () => {
            STATE.backupSnapshotsOpen = !STATE.backupSnapshotsOpen;
            const open = STATE.backupSnapshotsOpen;
            snapToggleBtn.classList.toggle('open', open);
            snapToggleBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
            snapPanel.classList.toggle('open', open);
            const lbl = snapToggleBtn.querySelector('.db-core-toggle-label');
            if (lbl) lbl.textContent = open ? '收起 ▴' : '展开管理 ▾';
          });
        }
        slot.querySelectorAll('.backup-snap-del-btn').forEach((btn) => {
          btn.addEventListener('click', async () => {
            const fname = btn.dataset.snapFile;
            if (!fname) return;
            if (!window.confirm(`确认永久删除历史快照「${fname}」？此操作不可撤销。`)) return;
            btn.disabled = true;
            try {
              await apiFetch(`/api/backup/files/${encodeURIComponent(fname)}`, { method: 'DELETE' });
              toast(`已删除快照：${fname}`, 'success');
              hydrateBackup();
              hydrateDbStats();
            } catch (err) {
              toast(`删除快照失败：${err.message}`, 'error');
              btn.disabled = false;
            }
          });
        });
      } catch (err) {
        if (renderSeq !== STATE.settingsRenderSeq || !slot) return;
        slot.innerHTML = `<div class="empty-state" style="padding:12px;">自动备份计划加载失败：${escapeHtml(err.message || '接口异常')} <button type="button" class="btn btn-ghost btn-sm" id="retry-backup-btn" style="margin-left:8px;">重试</button></div>`;
        document.getElementById('retry-backup-btn')?.addEventListener('click', hydrateBackup);
      }
    };

    // Kick off all 4 independent hydrators without blocking first paint
    hydrateLogs(logCat);
    hydratePush();
    hydrateDbStats();
    hydrateBackup();

    // Bind Change Own Password Modal
    document.getElementById('mobile-settings-logout-btn')?.addEventListener('click', logout);
    document.getElementById('btn-open-change-password').addEventListener('click', () => {
      openModal(
        '修改当前账号 / 密码',
        '修改后所有旧会话（包括当前浏览器）将立即失效，需使用新凭据重新登录。',
        `
          <form id="modal-change-password-form">
            <div class="form-group">
              <label for="mpw-current">当前密码</label>
              <input id="mpw-current" type="password" autocomplete="current-password" required placeholder="输入当前登录密码以验证身份" />
            </div>
            <div class="form-group">
              <label for="mpw-username">用户名</label>
              <input id="mpw-username" type="text" autocomplete="username" required minlength="2" maxlength="64" value="${escapeHtml(accountsRes?.current_user?.username || STATE.username || '')}" />
            </div>
            <div class="form-row">
              <div class="form-group">
                <label for="mpw-new">新密码</label>
                <input id="mpw-new" type="password" autocomplete="new-password" required minlength="6" placeholder="至少 6 位" />
              </div>
              <div class="form-group">
                <label for="mpw-confirm">确认新密码</label>
                <input id="mpw-confirm" type="password" autocomplete="new-password" required minlength="6" placeholder="再次输入新密码" />
              </div>
            </div>
            <div id="mpw-error" class="form-error hidden"></div>
            <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:16px;">
              <button type="button" class="btn btn-ghost btn-sm" id="mpw-cancel-btn">取消</button>
              <button type="submit" id="mpw-submit-btn" class="btn btn-primary btn-sm">保存新账号密码</button>
            </div>
          </form>
        `
      );
      document.getElementById('mpw-cancel-btn').addEventListener('click', closeModal);
      document.getElementById('modal-change-password-form').addEventListener('submit', async (e) => {
        e.preventDefault();
        const errBox = document.getElementById('mpw-error');
        errBox.classList.add('hidden');
        const current_password = document.getElementById('mpw-current').value;
        const new_username = document.getElementById('mpw-username').value.trim();
        const new_password = document.getElementById('mpw-new').value;
        const confirm_password = document.getElementById('mpw-confirm').value;
        if (new_username.length < 2) {
          errBox.textContent = '用户名至少需要 2 个字符';
          errBox.classList.remove('hidden');
          return;
        }
        if (new_password.length < 6) {
          errBox.textContent = '新密码至少需要 6 位';
          errBox.classList.remove('hidden');
          return;
        }
        if (new_password !== confirm_password) {
          errBox.textContent = '两次输入的新密码不一致';
          errBox.classList.remove('hidden');
          return;
        }
        const btn = document.getElementById('mpw-submit-btn');
        btn.disabled = true;
        btn.textContent = '正在更新...';
        try {
          const res = await apiFetch('/api/auth/password', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ current_password, new_username, new_password, confirm_password }),
          });
          closeModal();
          toast(res.message || '账号与密码已更新，请重新登录', 'success', 4500);
          setTimeout(() => {
            handleUnauthorized();
            const uInput = document.getElementById('login-username');
            if (uInput) uInput.value = new_username;
          }, 600);
        } catch (err) {
          errBox.textContent = err.message || '修改失败';
          errBox.classList.remove('hidden');
          btn.disabled = false;
          btn.textContent = '保存新账号密码';
        }
      });
    });

    // Bind Manage / Add Accounts Modal (Admin only)
    const manageBtn = document.getElementById('btn-open-manage-accounts');
    if (manageBtn) {
      const openManageAccountsModal = async () => {
        const data = await apiFetch('/api/auth/accounts');
        const selfId = data.current_user?.id;
        const rowsHtml = (data.accounts || [])
          .map((a) => {
            const isSelf = a.id === selfId;
            return `
              <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 0;border-bottom:1px solid var(--border);flex-wrap:wrap;">
                <div>
                  <div style="font-weight:600;font-size:13.5px;">
                    ${escapeHtml(a.username)}
                    ${isSelf ? '<span class="badge badge-blue" style="margin-left:4px;">当前</span>' : ''}
                    <span class="badge ${a.role === 'admin' ? 'badge-green' : 'badge-neutral'}" style="margin-left:4px;">${a.role === 'admin' ? '管理员' : '只读'}</span>
                    ${a.is_active ? '' : '<span class="badge badge-red" style="margin-left:4px;">已禁用</span>'}
                  </div>
                  <div style="font-size:11.5px;color:var(--text-secondary);margin-top:2px;">
                    上次登录：${a.last_login_at ? escapeHtml(fmtBeijingTime(a.last_login_at)) : '从未'}
                  </div>
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap;">
                  <button type="button" class="btn btn-ghost btn-sm js-acct-resetpw" data-id="${a.id}" data-name="${escapeHtml(a.username)}">重置密码</button>
                  ${!isSelf ? `<button type="button" class="btn btn-secondary btn-sm js-acct-toggle" data-id="${a.id}" data-active="${a.is_active ? '1' : '0'}" data-name="${escapeHtml(a.username)}">${a.is_active ? '禁用' : '启用'}</button>` : ''}
                  ${!isSelf ? `<button type="button" class="btn btn-danger btn-sm js-acct-delete" data-id="${a.id}" data-name="${escapeHtml(a.username)}">删除</button>` : ''}
                </div>
              </div>
            `;
          })
          .join('');

        openModal(
          '账号管理（管理员）',
          '新增家庭只读成员（viewer）仅可查看看板与报表，无法修改采集、密钥或系统设置。',
          `
            <div style="margin-bottom:16px;">${rowsHtml}</div>
            <div style="background:var(--bg-surface-2);padding:14px;border-radius:12px;">
              <h4 style="margin:0 0 10px;font-size:14px;">+ 新增账号</h4>
              <form id="modal-add-account-form">
                <div class="form-row-3">
                  <div class="form-group">
                    <label for="add-acct-user">用户名</label>
                    <input id="add-acct-user" type="text" required minlength="2" maxlength="64" placeholder="如：family" />
                  </div>
                  <div class="form-group">
                    <label for="add-acct-pw">初始密码</label>
                    <input id="add-acct-pw" type="password" required minlength="6" placeholder="至少 6 位" />
                  </div>
                  <div class="form-group">
                    <label for="add-acct-role">角色</label>
                    <select id="add-acct-role">
                      <option value="viewer">只读成员 (viewer)</option>
                      <option value="admin">管理员 (admin)</option>
                    </select>
                  </div>
                </div>
                <div id="add-acct-err" class="form-error hidden"></div>
                <div style="display:flex;justify-content:flex-end;gap:8px;">
                  <button type="button" class="btn btn-ghost btn-sm" id="acct-close-btn">关闭</button>
                  <button type="submit" class="btn btn-primary btn-sm">创建账号</button>
                </div>
              </form>
            </div>
          `
        );
        document.getElementById('acct-close-btn').addEventListener('click', closeModal);
        document.getElementById('modal-add-account-form').addEventListener('submit', async (e) => {
          e.preventDefault();
          const errBox = document.getElementById('add-acct-err');
          errBox.classList.add('hidden');
          try {
            await apiFetch('/api/auth/accounts', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                username: document.getElementById('add-acct-user').value.trim(),
                password: document.getElementById('add-acct-pw').value,
                role: document.getElementById('add-acct-role').value,
              }),
            });
            toast('账号创建成功', 'success');
            await openManageAccountsModal();
            loadSettingsView();
          } catch (err) {
            errBox.textContent = err.message || '创建失败';
            errBox.classList.remove('hidden');
          }
        });
        document.querySelectorAll('.js-acct-resetpw').forEach((btn) => {
          btn.addEventListener('click', async () => {
            const id = Number(btn.dataset.id);
            const name = btn.dataset.name;
            const npw = window.prompt(`请输入「${name}」的新密码（至少 6 位）：`);
            if (!npw) return;
            if (npw.length < 6) {
              toast('新密码至少需要 6 位', 'warning');
              return;
            }
            try {
              await apiFetch(`/api/auth/accounts/${id}`, {
                method: 'PATCH',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ password: npw }),
              });
              toast(`已重置「${name}」的密码`, 'success');
            } catch (err) {
              toast(`重置失败：${err.message}`, 'error');
            }
          });
        });
        document.querySelectorAll('.js-acct-toggle').forEach((btn) => {
          btn.addEventListener('click', async () => {
            const id = Number(btn.dataset.id);
            const name = btn.dataset.name;
            const nextActive = btn.dataset.active !== '1';
            if (!nextActive && !window.confirm(`确认禁用账号「${name}」吗？禁用后该账号无法登录。`)) return;
            try {
              await apiFetch(`/api/auth/accounts/${id}`, {
                method: 'PATCH',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ is_active: nextActive }),
              });
              toast(nextActive ? `已启用「${name}」` : `已禁用「${name}」`, 'success');
              await openManageAccountsModal();
              loadSettingsView();
            } catch (err) {
              toast(`操作失败：${err.message}`, 'error');
            }
          });
        });
        document.querySelectorAll('.js-acct-delete').forEach((btn) => {
          btn.addEventListener('click', async () => {
            const id = Number(btn.dataset.id);
            const name = btn.dataset.name;
            if (!window.confirm(`⚠️ 确认永久删除账号「${name}」吗？此操作不可撤销。`)) return;
            try {
              await apiFetch(`/api/auth/accounts/${id}`, { method: 'DELETE' });
              toast(`已删除账号「${name}」`, 'success');
              await openManageAccountsModal();
              loadSettingsView();
            } catch (err) {
              toast(`删除失败：${err.message}`, 'error');
            }
          });
        });
      };
      manageBtn.addEventListener('click', () => {
        openManageAccountsModal().catch((err) => toast(`加载账号列表失败：${err.message}`, 'error'));
      });
    }

    // Bind Collector Toggle (Constraint 2: require token + explicit confirmation)
    document.getElementById('collector-toggle-btn').addEventListener('click', async () => {
      if (!isEnabled) {
        if (!collector.has_token) {
          toast('请先在下方配置并保存 Tesla Refresh Token 后再开启实时采集', 'warning', 4500);
          return;
        }
        const ok = window.confirm('确定要开启实时采集吗？开启后将按防唤醒状态机定期轮询 Tesla API。');
        if (!ok) return;
      }
      try {
        await apiFetch('/api/collector/toggle', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: !isEnabled }),
        });
        toast(!isEnabled ? '已开启实时采集' : '已暂停实时采集（离线模式）', 'success');
        loadSettingsView();
      } catch (err) {
        toast(`切换采集状态失败：${err.message}`, 'error');
      }
    });

    // Bind Secret Modal Triggers (Read-only protection + anti-mistouch)
    document.getElementById('btn-cfg-tesla-token').addEventListener('click', () => {
      openModal(
        '配置 / 更换 Tesla Refresh Token',
        '提交新 Token 前会先向 Tesla OAuth 服务器验真；验真失败将保留当前正常运行中的旧 Token 原封不动。',
        `
          <form id="modal-tesla-token-form">
            <div class="form-group">
              <label for="modal-tesla-region">账号区域</label>
              <select id="modal-tesla-region">
                <option value="cn" ${(collector.region || 'cn') === 'cn' ? 'selected' : ''}>中国区 (auth.tesla.cn)</option>
                <option value="global" ${collector.region === 'global' ? 'selected' : ''}>国际区 (auth.tesla.com)</option>
              </select>
            </div>
            <div class="form-group">
              <label for="modal-tesla-token-input">新的 Refresh Token</label>
              <input id="modal-tesla-token-input" type="password" placeholder="粘贴完整 Refresh Token（提交前自动验真）" autocomplete="off" />
            </div>
            <div id="modal-secret-error" class="form-error hidden"></div>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:16px;">
              ${collector.has_token ? '<button type="button" id="modal-clear-tesla-token" class="btn btn-danger btn-sm">清除当前密钥</button>' : '<span></span>'}
              <div style="display:flex;gap:8px;">
                <button type="button" class="btn btn-ghost btn-sm" id="modal-cancel-btn">取消</button>
                <button type="submit" id="modal-save-secret-btn" class="btn btn-primary btn-sm" disabled>验真并保存</button>
              </div>
            </div>
          </form>
        `
      );
      const input = document.getElementById('modal-tesla-token-input');
      const saveBtn = document.getElementById('modal-save-secret-btn');
      const errBox = document.getElementById('modal-secret-error');
      document.getElementById('modal-cancel-btn').addEventListener('click', closeModal);
      input.addEventListener('input', () => {
        saveBtn.disabled = input.value.trim().length === 0;
        errBox.classList.add('hidden');
      });
      document.getElementById('modal-tesla-token-form').addEventListener('submit', async (e) => {
        e.preventDefault();
        const tok = input.value.trim();
        if (!tok) return;
        saveBtn.disabled = true;
        saveBtn.textContent = '正在验真...';
        errBox.classList.add('hidden');
        try {
          await apiFetch('/api/collector/token', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              refresh_token: tok,
              region: document.getElementById('modal-tesla-region').value,
            }),
          });
          closeModal();
          toast('Tesla Token 验真通过并已加密更新', 'success');
          loadSettingsView();
        } catch (err) {
          errBox.textContent = err.message || '验真失败，已保留原 Token';
          errBox.classList.remove('hidden');
          saveBtn.disabled = false;
          saveBtn.textContent = '验真并保存';
        }
      });
      const clearBtn = document.getElementById('modal-clear-tesla-token');
      if (clearBtn) {
        clearBtn.addEventListener('click', async () => {
          if (!window.confirm('⚠️ 确认要清除当前的 Tesla Refresh Token 吗？\n清除后实时采集将立即暂停，需重新授权才能恢复。')) return;
          try {
            await apiFetch('/api/collector/token', { method: 'DELETE' });
            closeModal();
            toast('已清除 Tesla Token 并暂停采集', 'success');
            loadSettingsView();
          } catch (err) {
            errBox.textContent = `清除失败：${err.message}`;
            errBox.classList.remove('hidden');
          }
        });
      }
    });

    document.getElementById('btn-cfg-amap-js').addEventListener('click', () => {
      openModal(
        '配置高德地图底图密钥',
        'JS API Key 与安全密钥 securityJsCode 至少填写一项才可保存；留空字段不会覆盖现有值。',
        `
          <form id="modal-amap-js-form">
            <div class="form-group">
              <label for="modal-amap-key">高德 JS API Key ${settings.has_amap_key ? '<span class="badge badge-green">已配置</span>' : ''}</label>
              <input id="modal-amap-key" type="password" placeholder="输入新的 JS API Key（不填则保持不变）" autocomplete="off" />
            </div>
            <div class="form-group">
              <label for="modal-amap-sec">高德安全密钥 securityJsCode ${settings.has_amap_security_code ? '<span class="badge badge-green">已配置</span>' : ''}</label>
              <input id="modal-amap-sec" type="password" placeholder="输入新的 securityJsCode（不填则保持不变）" autocomplete="off" />
            </div>
            <div id="modal-secret-error" class="form-error hidden"></div>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:16px;flex-wrap:wrap;">
              <div style="display:flex;gap:6px;">
                ${settings.has_amap_key ? '<button type="button" id="modal-clear-amap-key" class="btn btn-danger btn-sm">清除 JS Key</button>' : ''}
                ${settings.has_amap_security_code ? '<button type="button" id="modal-clear-amap-sec" class="btn btn-danger btn-sm">清除安全密钥</button>' : ''}
              </div>
              <div style="display:flex;gap:8px;">
                <button type="button" class="btn btn-ghost btn-sm" id="modal-cancel-btn">取消</button>
                <button type="submit" id="modal-save-secret-btn" class="btn btn-primary btn-sm" disabled>保存</button>
              </div>
            </div>
          </form>
        `
      );
      const kInput = document.getElementById('modal-amap-key');
      const sInput = document.getElementById('modal-amap-sec');
      const saveBtn = document.getElementById('modal-save-secret-btn');
      const errBox = document.getElementById('modal-secret-error');
      const syncDisabled = () => {
        saveBtn.disabled = kInput.value.trim().length === 0 && sInput.value.trim().length === 0;
        errBox.classList.add('hidden');
      };
      kInput.addEventListener('input', syncDisabled);
      sInput.addEventListener('input', syncDisabled);
      document.getElementById('modal-cancel-btn').addEventListener('click', closeModal);
      document.getElementById('modal-amap-js-form').addEventListener('submit', async (e) => {
        e.preventDefault();
        const body = {};
        if (kInput.value.trim()) body.amap_key = kInput.value.trim();
        if (sInput.value.trim()) body.amap_security_code = sInput.value.trim();
        if (!Object.keys(body).length) return;
        try {
          await apiFetch('/api/settings', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          });
          await refreshMapConfig();
          closeModal();
          toast('高德底图密钥已安全保存', 'success');
          loadSettingsView();
        } catch (err) {
          errBox.textContent = err.message || '保存失败';
          errBox.classList.remove('hidden');
        }
      });
      const bindClear = (btnId, keyName, label) => {
        const b = document.getElementById(btnId);
        if (!b) return;
        b.addEventListener('click', async () => {
          if (!window.confirm(`⚠️ 确认清除「${label}」吗？清除后地图可能自动回退到 OSM。`)) return;
          try {
            await apiFetch(`/api/settings/secret/${keyName}`, { method: 'DELETE' });
            await refreshMapConfig();
            closeModal();
            toast(`已清除 ${label}`, 'success');
            loadSettingsView();
          } catch (err) {
            errBox.textContent = `清除失败：${err.message}`;
            errBox.classList.remove('hidden');
          }
        });
      };
      bindClear('modal-clear-amap-key', 'amap_key', '高德 JS API Key');
      bindClear('modal-clear-amap-sec', 'amap_security_code', '高德安全密钥');
    });

    const openSingleSecretModal = (title, subtitle, keyName, label, hasKey, placeholder) => {
      openModal(
        title,
        subtitle,
        `
          <form id="modal-single-secret-form">
            <div class="form-group">
              <label for="modal-single-secret-input">${escapeHtml(label)}</label>
              <input id="modal-single-secret-input" type="password" placeholder="${escapeHtml(placeholder)}" autocomplete="off" />
            </div>
            <div id="modal-secret-error" class="form-error hidden"></div>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:16px;">
              ${hasKey ? '<button type="button" id="modal-clear-single-secret" class="btn btn-danger btn-sm">清除当前密钥</button>' : '<span></span>'}
              <div style="display:flex;gap:8px;">
                <button type="button" class="btn btn-ghost btn-sm" id="modal-cancel-btn">取消</button>
                <button type="submit" id="modal-save-secret-btn" class="btn btn-primary btn-sm" disabled>保存</button>
              </div>
            </div>
          </form>
        `
      );
      const input = document.getElementById('modal-single-secret-input');
      const saveBtn = document.getElementById('modal-save-secret-btn');
      const errBox = document.getElementById('modal-secret-error');
      document.getElementById('modal-cancel-btn').addEventListener('click', closeModal);
      input.addEventListener('input', () => {
        saveBtn.disabled = input.value.trim().length === 0;
        errBox.classList.add('hidden');
      });
      document.getElementById('modal-single-secret-form').addEventListener('submit', async (e) => {
        e.preventDefault();
        const val = input.value.trim();
        if (!val) return;
        try {
          await apiFetch('/api/settings', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ [keyName]: val }),
          });
          await refreshMapConfig();
          closeModal();
          toast(`${label} 已安全保存`, 'success');
          loadSettingsView();
        } catch (err) {
          errBox.textContent = err.message || '保存失败';
          errBox.classList.remove('hidden');
        }
      });
      const clearBtn = document.getElementById('modal-clear-single-secret');
      if (clearBtn) {
        clearBtn.addEventListener('click', async () => {
          if (!window.confirm(`⚠️ 确认清除「${label}」吗？`)) return;
          try {
            await apiFetch(`/api/settings/secret/${keyName}`, { method: 'DELETE' });
            await refreshMapConfig();
            closeModal();
            toast(`已清除 ${label}`, 'success');
            loadSettingsView();
          } catch (err) {
            errBox.textContent = `清除失败：${err.message}`;
            errBox.classList.remove('hidden');
          }
        });
      }
    };

    document.getElementById('btn-cfg-amap-web').addEventListener('click', () => {
      openSingleSecretModal(
        '配置高德逆地理编码密钥',
        '用于新行程地址解析（与前端地图 JS Key 独立）。',
        'amap_web_key',
        '高德 Web 服务 Geo Key',
        Boolean(settings.has_amap_web_key),
        '输入高德 Web 服务 Key'
      );
    });

    document.getElementById('btn-cfg-mapbox').addEventListener('click', () => {
      openSingleSecretModal(
        '配置 Mapbox Access Token',
        '仅在使用 Mapbox GL JS 地图引擎时需要。',
        'mapbox_token',
        'Mapbox Access Token',
        Boolean(settings.has_mapbox_token),
        'pk.eyJ...'
      );
    });

    // Bind Refresh Logs & Log Category Pills (lightweight in-place hydration)
    document.getElementById('refresh-logs-btn').addEventListener('click', () => hydrateLogs(STATE.logCategory || 'key'));
    const rawLogsBtn = document.getElementById('toggle-raw-logs-btn');
    if (rawLogsBtn) {
      rawLogsBtn.addEventListener('click', () => {
        STATE.showRawLogs = !STATE.showRawLogs;
        rawLogsBtn.classList.toggle('active', Boolean(STATE.showRawLogs));
        rawLogsBtn.setAttribute('aria-pressed', STATE.showRawLogs ? 'true' : 'false');
        const logsBox = document.getElementById('collector-logs-box');
        if (logsBox && Array.isArray(STATE.lastAuditLogItems)) {
          logsBox.innerHTML = renderAuditLogsHtml(
            STATE.lastAuditLogItems,
            Boolean(STATE.lastAuditFoldEnabled),
            Boolean(STATE.showRawLogs),
          );
          logsBox.querySelectorAll('.log-fold-summary').forEach((btn) => {
            btn.addEventListener('click', () => {
              const target = document.getElementById(btn.dataset.foldTarget);
              if (!target) return;
              target.classList.toggle('hidden');
            });
          });
        }
      });
    }
    document.querySelectorAll('#log-filter-pills .log-pill').forEach((pill) => {
      pill.addEventListener('click', () => {
        STATE.logCategory = pill.dataset.logCat || 'key';
        hydrateLogs(STATE.logCategory);
      });
    });

    // Bind System & Map Settings Form (STRICTLY decoupled from secrets)
    document.getElementById('app-settings-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const rawKwh = document.getElementById('set-new-car-kwh').value.trim();
      const kwhVal = rawKwh === '' ? null : Number(rawKwh);
      if (kwhVal !== null && (Number.isNaN(kwhVal) || kwhVal < 30 || kwhVal > 150)) {
        toast('新车可用容量需在 30 ~ 150 kWh 之间', 'warning');
        return;
      }
      const payload = {
        map_provider: document.getElementById('set-map-provider').value,
        osm_nominatim_enabled: document.getElementById('set-osm-nominatim').checked,
        default_electricity_rate: Number(document.getElementById('set-elec-rate').value),
        gas_price_per_liter: Number(document.getElementById('set-gas-price').value),
        gas_consumption_l_per_100km: Number(document.getElementById('set-gas-l100').value),
        new_car_usable_kwh: kwhVal,
      };

      try {
        await apiFetch('/api/settings', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        await refreshMapConfig();
        toast('系统与地图设置已保存并生效（未触碰任何密钥）', 'success');
        loadSettingsView();
      } catch (err) {
        toast(`保存设置失败：${err.message}`, 'error');
      }
    });

    // Bind Data Import (Constraint 1: lock button during import)
    document.getElementById('data-import-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      if (STATE.busyLocks.importData) return;
      const fileInput = document.getElementById('import-file');
      const pathVal = document.getElementById('import-path').value.trim();
      const thinVal = document.getElementById('import-thin').checked;
      const file = fileInput.files && fileInput.files[0];
      if (!file && !pathVal) {
        toast('请选择备份文件或输入本地路径', 'warning');
        return;
      }

      const btn = document.getElementById('import-submit-btn');
      STATE.busyLocks.importData = true;
      btn.disabled = true;
      btn.innerHTML = '<span class="spinner-inline"></span> 分批导入中，请勿重复点击...';
      toast('正在后台流式导入并重建预聚合表，请稍候...', 'info', 5000);

      try {
        let res;
        if (file) {
          const fd = new FormData();
          fd.append('file', file);
          fd.append('thin_stationary', thinVal ? 'true' : 'false');
          res = await apiFetch('/api/data/import', { method: 'POST', body: fd });
        } else {
          res = await apiFetch('/api/data/import', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ dump_path: pathVal, thin_stationary: thinVal }),
          });
        }
        toast(`导入成功！总计处理 ${res.total_rows_imported ?? res.rows_imported ?? '完成'} 行`, 'success', 5500);
      } catch (err) {
        toast(`导入失败：${err.message}`, 'error', 5500);
      } finally {
        STATE.busyLocks.importData = false;
        btn.disabled = false;
        btn.textContent = '开始分批导入';
      }
    });

    // Bind Whitelist Export
    document.getElementById('export-download-btn').addEventListener('click', () => {
      const tbl = document.getElementById('export-table-select').value;
      const fmt = document.getElementById('export-format-select').value;
      window.location.href = `/api/data/export/${encodeURIComponent(tbl)}?format=${encodeURIComponent(fmt)}`;
    });

    // Bind Safe Hot Backup (Constraint 4: SQLite Online Backup API)
    document.getElementById('safe-hot-backup-btn').addEventListener('click', async () => {
      if (STATE.busyLocks.backup) return;
      const btn = document.getElementById('safe-hot-backup-btn');
      STATE.busyLocks.backup = true;
      const orig = btn.textContent;
      btn.disabled = true;
      btn.innerHTML = '<span class="spinner-inline"></span> 正在执行 Online Backup...';
      try {
        const res = await apiFetch('/api/data/backup', { method: 'POST' });
        const sizeBytes = res.size_bytes ?? res.bytes ?? 0;
        toast(`热备份完成：${res.filename}（${fmtBytes(sizeBytes)}）`, 'success', 4500);
        const banner = document.getElementById('backup-result-banner');
        if (banner) {
          banner.className = 'winter-alert';
          banner.style.background = 'var(--accent-green-soft)';
          banner.style.color = 'var(--accent-green)';
          banner.innerHTML = `✓ SQLite Online Backup API 热备份成功：<strong>${escapeHtml(res.filename || 'backup.db')}</strong>（大小 ${fmtBytes(sizeBytes)}）`;
        }
        hydrateDbStats();
        hydrateBackup();
      } catch (err) {
        toast(`热备份失败：${err.message}`, 'error');
      } finally {
        STATE.busyLocks.backup = false;
        btn.disabled = false;
        btn.textContent = orig;
      }
    });
  } catch (err) {
    if (err.status !== 401) {
      container.innerHTML = `<div class="card empty-state"><strong>加载采集与设置失败</strong>${escapeHtml(err.message)}</div>`;
    }
  }
}

async function refreshMapConfig() {
  try {
    const cfg = await apiFetch('/api/settings/map');
    mapAdapter.updateConfig(cfg);
  } catch (_) {
    // Fallback to Leaflet silently
  }
}

// ---------------------------------------------------------------------------
// Auth & Bootstrap
// ---------------------------------------------------------------------------

async function enterApp(username, role) {
  STATE.authenticated = true;
  STATE.username = username || 'admin';
  STATE.userRole = role || 'viewer';
  const uEl = document.getElementById('current-username');
  if (uEl) uEl.textContent = STATE.username;
  const muEl = document.getElementById('mobile-current-username');
  if (muEl) muEl.textContent = STATE.username;
  document.getElementById('login-view').classList.add('hidden');
  document.getElementById('app-shell').classList.remove('hidden');
  await refreshMapConfig();
  const validViews = new Set(['overview', 'drives', 'charging', 'battery', 'footprint', 'reports', 'settings']);
  let initialView = STATE.currentView || 'overview';
  try {
    const qpView = new URLSearchParams(window.location.search).get('view');
    if (qpView && validViews.has(qpView)) initialView = qpView;
  } catch (_) {}
  switchView(initialView);
}

async function logout() {
  try {
    await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
  } catch (_) {
    // ignore
  }
  handleUnauthorized();
  toast('已安全退出登录', 'info');
}

function bindGlobalEvents() {
  // Login form
  document.getElementById('login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errEl = document.getElementById('login-error');
    const submitBtn = document.getElementById('login-submit');
    errEl.classList.add('hidden');
    submitBtn.disabled = true;
    try {
      const res = await fetch('/api/auth/login', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          username: document.getElementById('login-username').value.trim(),
          password: document.getElementById('login-password').value,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || '用户名或密码错误');
      }
      await enterApp(data.username, data.role);
    } catch (err) {
      errEl.textContent = err.message || '登录失败';
      errEl.classList.remove('hidden');
    } finally {
      submitBtn.disabled = false;
    }
  });

  // Nav switching (desktop + mobile)
  document.querySelectorAll('[data-view]').forEach((btn) => {
    btn.addEventListener('click', () => switchView(btn.dataset.view));
  });

  // Mobile "More" bottom sheet
  document.getElementById('mobile-more-btn')?.addEventListener('click', () => openMobileMoreSheet());
  document.getElementById('mobile-more-backdrop')?.addEventListener('click', () => closeMobileMoreSheet());
  document.querySelectorAll('[data-more-view]').forEach((btn) => {
    btn.addEventListener('click', () => {
      closeMobileMoreSheet();
      switchView(btn.dataset.moreView);
    });
  });

  // Sidebar collapse/expand
  document.getElementById('sidebar-collapse-btn')?.addEventListener('click', () => {
    applySidebarCollapsed(!STATE.sidebarCollapsed);
  });
  document.getElementById('sidebar')?.addEventListener('transitionend', (e) => {
    if (e.propertyName === 'width') triggerLayoutResize();
  });

  // Theme (3-way: auto / light / dark), User Guide & Logout
  document.getElementById('theme-segmented')?.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-theme-mode]');
    if (!btn) return;
    applyTheme(btn.dataset.themeMode);
  });
  document.getElementById('mobile-theme-segmented')?.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-theme-mode]');
    if (!btn) return;
    applyTheme(btn.dataset.themeMode);
  });
  document.getElementById('theme-cycle-btn')?.addEventListener('click', () => applyTheme(nextThemeMode(STATE.themeMode)));
  document.getElementById('mobile-theme-btn')?.addEventListener('click', () => {
    const next = nextThemeMode(STATE.themeMode);
    applyTheme(next);
    const labelMap = { auto: '外观：自动跟随系统', light: '外观：浅色模式', dark: '外观：暗色模式' };
    toast(labelMap[next] || '已切换外观主题', 'info');
  });
  if (THEME_MEDIA_QUERY) {
    const onSystemThemeChange = () => {
      if (STATE.themeMode === 'auto') applyTheme('auto', { fromSystem: true });
    };
    if (THEME_MEDIA_QUERY.addEventListener) THEME_MEDIA_QUERY.addEventListener('change', onSystemThemeChange);
    else if (THEME_MEDIA_QUERY.addListener) THEME_MEDIA_QUERY.addListener(onSystemThemeChange);
  }
  document.getElementById('open-guide-btn')?.addEventListener('click', () => openUserGuideModal());
  document.getElementById('mobile-guide-btn')?.addEventListener('click', () => {
    closeMobileMoreSheet();
    openUserGuideModal();
  });
  document.getElementById('logout-btn')?.addEventListener('click', logout);
  document.getElementById('mobile-logout-btn')?.addEventListener('click', logout);
  document.getElementById('mobile-sheet-logout-btn')?.addEventListener('click', () => {
    closeMobileMoreSheet();
    logout();
  });

  // Overview refresh
  document.getElementById('overview-refresh-btn')?.addEventListener('click', () => loadOverviewView());

  // Drives unified 4-tab switcher: [ 行程列表 | 一箱电实跑 | 统一时间线 | 足迹与热力 ]
  document.getElementById('drives-mode-tabs')?.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-drives-tab]');
    if (!btn) return;
    STATE.drivesTab = btn.dataset.drivesTab || 'list';
    STATE.drivesSection = STATE.drivesTab === 'footprint' ? 'footprint' : 'records';
    document.querySelectorAll('#drives-mode-tabs button').forEach((b) => b.classList.toggle('active', b === btn));
    loadDrivesView(1);
  });
  document.getElementById('drives-hide-short')?.addEventListener('change', (e) => {
    STATE.drivesHideShort = Boolean(e.target.checked);
    loadDrivesView(1);
  });
  document.getElementById('drives-filter-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    loadDrivesView(1);
  });
  document.querySelectorAll('.tp-date-input').forEach((inp) => {
    inp.addEventListener('focus', () => {
      if (inp.type !== 'date') {
        inp.type = 'date';
      }
      if (typeof inp.showPicker === 'function') {
        try { inp.showPicker(); } catch (_) {}
      }
    });
    inp.addEventListener('blur', () => {
      if (!inp.value) {
        inp.type = 'text';
      }
    });
  });

  document.getElementById('drives-reset-btn')?.addEventListener('click', () => {
    document.getElementById('drives-keyword').value = '';
    const sd = document.getElementById('drives-start-date');
    const ed = document.getElementById('drives-end-date');
    if (sd) { sd.value = ''; sd.type = 'text'; }
    if (ed) { ed.value = ''; ed.type = 'text'; }
    document.getElementById('drives-min-dist').value = '';
    const hs = document.getElementById('drives-hide-short');
    if (hs) hs.checked = true;
    STATE.drivesHideShort = true;
    loadDrivesView(1);
  });

  // Charging & Geofence buttons
  document.getElementById('open-geofence-create-btn')?.addEventListener('click', () => openGeofenceEditorModal(null));
  document.getElementById('recalc-geofences-btn')?.addEventListener('click', triggerRecalculateGeofences);
  document.getElementById('charges-filter-btn')?.addEventListener('click', () => loadChargesList(1));
  document.getElementById('charges-hide-invalid')?.addEventListener('change', (e) => {
    STATE.chargesHideInvalid = Boolean(e.target.checked);
    loadChargesList(1);
  });

  // Reports selectors & PNG export
  document.getElementById('report-year-select')?.addEventListener('change', () => loadReportsView());
  document.getElementById('report-month-select')?.addEventListener('change', () => loadReportsView());
  document.getElementById('export-report-png-btn')?.addEventListener('click', () => {
    if (!STATE.reportData) {
      toast('请先等待年报数据加载完成', 'warning');
      return;
    }
    exportReportCardPng(STATE.reportData, STATE.overview?.car);
    toast('已生成高清 PNG 分享图并开始下载', 'success');
  });

  // Diagnostic briefing modals
  document.getElementById('generate-briefing-btn')?.addEventListener('click', openSleepBriefingModal);
  document.getElementById('generate-battery-briefing-btn')?.addEventListener('click', openBatteryBriefingModal);
  document.getElementById('generate-charge-briefing-btn')?.addEventListener('click', openChargeBriefingModal);
  document.getElementById('generate-drives-briefing-btn')?.addEventListener('click', openDrivesBriefingModal);
  document.getElementById('generate-report-briefing-btn')?.addEventListener('click', openReportBriefingModal);

  // Modal close
  document.getElementById('modal-close-btn')?.addEventListener('click', closeModal);
  document.getElementById('modal-backdrop')?.addEventListener('click', (e) => {
    if (e.target.id === 'modal-backdrop') closeModal();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeModal();
  });

  // Global body-level fixed Tooltip portal (immune to overflow-x: auto clipping inside tables)
  let globalTipEl = null;
  let pinnedTipAnchor = null;
  const ensureGlobalTip = () => {
    if (!globalTipEl) {
      globalTipEl = document.createElement('div');
      globalTipEl.id = 'global-tp-popover';
      globalTipEl.className = 'tp-tip-popover';
      globalTipEl.setAttribute('role', 'tooltip');
      document.body.appendChild(globalTipEl);
    }
    return globalTipEl;
  };
  const showGlobalTip = (anchor) => {
    const text = anchor?.dataset?.tip;
    if (!text) return;
    const pop = ensureGlobalTip();
    pop.textContent = text;
    pop.classList.add('visible');
    pop.style.left = '-9999px';
    pop.style.top = '-9999px';
    const rect = anchor.getBoundingClientRect();
    const popW = pop.offsetWidth || 248;
    const popH = pop.offsetHeight || 60;
    const margin = 10;
    let top = rect.top - popH - 8;
    if (top < margin) {
      top = rect.bottom + 8;
    }
    if (top + popH > window.innerHeight - margin) {
      top = Math.max(margin, window.innerHeight - popH - margin);
    }
    let left = rect.left + rect.width / 2 - popW / 2;
    left = Math.max(margin, Math.min(left, window.innerWidth - popW - margin));
    pop.style.left = `${Math.round(left)}px`;
    pop.style.top = `${Math.round(top)}px`;
  };
  const hideGlobalTip = (forceClearPin = false) => {
    if (forceClearPin && pinnedTipAnchor) {
      pinnedTipAnchor.classList.remove('open');
      pinnedTipAnchor = null;
    }
    if (globalTipEl) globalTipEl.classList.remove('visible');
  };

  document.addEventListener('mouseover', (e) => {
    const tip = e.target.closest('.tp-tip');
    if (tip) showGlobalTip(tip);
  });
  document.addEventListener('mouseout', (e) => {
    const tip = e.target.closest('.tp-tip');
    if (tip && (!e.relatedTarget || !tip.contains(e.relatedTarget))) {
      if (pinnedTipAnchor !== tip) {
        if (pinnedTipAnchor) showGlobalTip(pinnedTipAnchor);
        else hideGlobalTip(false);
      }
    }
  });
  document.addEventListener('focusin', (e) => {
    const tip = e.target.closest('.tp-tip');
    if (tip) showGlobalTip(tip);
  });
  document.addEventListener('focusout', (e) => {
    const tip = e.target.closest('.tp-tip');
    if (tip && pinnedTipAnchor !== tip) hideGlobalTip(false);
  });
  document.addEventListener('click', (e) => {
    const tip = e.target.closest('.tp-tip');
    if (tip) {
      e.stopPropagation();
      if (pinnedTipAnchor === tip) {
        hideGlobalTip(true);
      } else {
        if (pinnedTipAnchor) pinnedTipAnchor.classList.remove('open');
        pinnedTipAnchor = tip;
        tip.classList.add('open');
        showGlobalTip(tip);
      }
      return;
    }
    hideGlobalTip(true);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') hideGlobalTip(true);
  });
  window.addEventListener('scroll', () => hideGlobalTip(true), { capture: true, passive: true });
  window.addEventListener('resize', () => hideGlobalTip(true), { passive: true });

  // Window resize / orientationchange -> charts + maps
  window.addEventListener('resize', triggerLayoutResize);
  window.addEventListener('orientationchange', () => setTimeout(triggerLayoutResize, 180));
}

function openMobileMoreSheet() {
  document.getElementById('mobile-more-backdrop')?.classList.remove('hidden');
  document.getElementById('mobile-more-sheet')?.classList.remove('hidden');
  document.getElementById('mobile-more-btn')?.setAttribute('aria-expanded', 'true');
}

function closeMobileMoreSheet() {
  document.getElementById('mobile-more-backdrop')?.classList.add('hidden');
  document.getElementById('mobile-more-sheet')?.classList.add('hidden');
  document.getElementById('mobile-more-btn')?.setAttribute('aria-expanded', 'false');
}

async function bootstrap() {
  applyTheme(STATE.themeMode);
  applySidebarCollapsed(STATE.sidebarCollapsed);
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js?v=20261231b', { scope: '/' }).catch(() => {});
    navigator.serviceWorker.addEventListener('message', (event) => {
      const msg = event.data;
      if (!msg || msg.type !== 'NAVIGATE_VIEW' || !msg.url) return;
      try {
        const u = new URL(msg.url, window.location.origin);
        const v = u.searchParams.get('view');
        const validViews = new Set(['overview', 'drives', 'charging', 'battery', 'footprint', 'reports', 'settings']);
        if (v && validViews.has(v) && STATE.authenticated) {
          switchView(v);
        }
      } catch (_) {}
    });
  }
  bindGlobalEvents();
  try {
    const me = await fetch('/api/auth/me', { credentials: 'same-origin' });
    if (me.ok) {
      const data = await me.json();
      await enterApp(data.username, data.role);
      return;
    }
  } catch (_) {
    // fall through to login view
  }
  handleUnauthorized();
}

bootstrap();
