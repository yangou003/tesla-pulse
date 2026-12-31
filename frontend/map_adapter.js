/**
 * Tesla Pulse — Unified Map Adapter
 * Supports:
 *   1. AMap JS API 2.0 (amap) — injects window._AMapSecurityConfig before loading; uses GCJ-02
 *   2. Mapbox GL JS (mapbox)  — uses pure WGS-84
 *   3. Leaflet / OSM (leaflet) — zero-key out-of-the-box fallback using pure WGS-84
 */

const PI = Math.PI;
const A_AXIS = 6378245.0;
const EE = 0.00669342162296594323;

function outOfChina(lat, lng) {
  return !(lng >= 72.004 && lng <= 137.8347 && lat >= 0.8293 && lat <= 55.8271);
}

function transformLat(x, y) {
  let ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * Math.sqrt(Math.abs(x));
  ret += ((20.0 * Math.sin(6.0 * x * PI) + 20.0 * Math.sin(2.0 * x * PI)) * 2.0) / 3.0;
  ret += ((20.0 * Math.sin(y * PI) + 40.0 * Math.sin((y / 3.0) * PI)) * 2.0) / 3.0;
  ret += ((160.0 * Math.sin((y / 12.0) * PI) + 320.0 * Math.sin((y * PI) / 30.0)) * 2.0) / 3.0;
  return ret;
}

function transformLng(x, y) {
  let ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * Math.sqrt(Math.abs(x));
  ret += ((20.0 * Math.sin(6.0 * x * PI) + 20.0 * Math.sin(2.0 * x * PI)) * 2.0) / 3.0;
  ret += ((20.0 * Math.sin(x * PI) + 40.0 * Math.sin((x / 3.0) * PI)) * 2.0) / 3.0;
  ret += ((150.0 * Math.sin((x / 12.0) * PI) + 300.0 * Math.sin((x / 30.0) * PI)) * 2.0) / 3.0;
  return ret;
}

export function wgs84ToGcj02(lat, lng) {
  if (lat == null || lng == null || outOfChina(lat, lng)) {
    return [lat, lng];
  }
  let dLat = transformLat(lng - 105.0, lat - 35.0);
  let dLng = transformLng(lng - 105.0, lat - 35.0);
  const radLat = (lat / 180.0) * PI;
  let magic = Math.sin(radLat);
  magic = 1.0 - EE * magic * magic;
  const sqrtMagic = Math.sqrt(magic);
  dLat = (dLat * 180.0) / (((A_AXIS * (1.0 - EE)) / (magic * sqrtMagic)) * PI);
  dLng = (dLng * 180.0) / ((A_AXIS / sqrtMagic) * Math.cos(radLat) * PI);
  return [lat + dLat, lng + dLng];
}

export function gcj02ToWgs84(lat, lng) {
  if (lat == null || lng == null || outOfChina(lat, lng)) {
    return [lat, lng];
  }
  let wLat = lat;
  let wLng = lng;
  for (let i = 0; i < 6; i += 1) {
    const [eLat, eLng] = wgs84ToGcj02(wLat, wLng);
    const dLat = eLat - lat;
    const dLng = eLng - lng;
    wLat -= dLat;
    wLng -= dLng;
    if (Math.abs(dLat) < 1e-10 && Math.abs(dLng) < 1e-10) break;
  }
  return [wLat, wLng];
}

function getPointCoord(item, provider) {
  if (!item) return null;
  if (provider === 'amap') {
    if (item.gcj_latitude != null && item.gcj_longitude != null) {
      return [Number(item.gcj_latitude), Number(item.gcj_longitude)];
    }
    if (item.latitude != null && item.longitude != null) {
      return wgs84ToGcj02(Number(item.latitude), Number(item.longitude));
    }
    return null;
  }
  if (item.latitude != null && item.longitude != null) {
    return [Number(item.latitude), Number(item.longitude)];
  }
  return null;
}

function circleGeoJson(lng, lat, radiusMeters, steps = 48) {
  const coords = [];
  const earthR = 6371000;
  const latRad = (lat * PI) / 180;
  for (let i = 0; i <= steps; i += 1) {
    const angle = (i / steps) * 2 * PI;
    const dLat = ((radiusMeters * Math.cos(angle)) / earthR) * (180 / PI);
    const dLng = ((radiusMeters * Math.sin(angle)) / (earthR * Math.max(0.1, Math.cos(latRad)))) * (180 / PI);
    coords.push([lng + dLng, lat + dLat]);
  }
  return {
    type: 'Feature',
    geometry: { type: 'Polygon', coordinates: [coords] },
    properties: {},
  };
}

// 256-entry translucent heatmap LUT: smooth transparent -> blue -> cyan -> green -> yellow -> orange -> red
let _heatmapLut = null;
function getHeatmapLut() {
  if (_heatmapLut) return _heatmapLut;
  const c = document.createElement('canvas');
  c.width = 256;
  c.height = 1;
  const gctx = c.getContext('2d');
  const grad = gctx.createLinearGradient(0, 0, 256, 0);
  grad.addColorStop(0.0, 'rgba(37, 99, 235, 0.0)');
  grad.addColorStop(0.10, 'rgba(56, 189, 248, 0.28)');
  grad.addColorStop(0.26, 'rgba(6, 182, 212, 0.56)');
  grad.addColorStop(0.46, 'rgba(16, 185, 129, 0.74)');
  grad.addColorStop(0.68, 'rgba(250, 204, 21, 0.88)');
  grad.addColorStop(0.85, 'rgba(249, 115, 22, 0.95)');
  grad.addColorStop(1.0, 'rgba(239, 68, 68, 1.0)');
  gctx.fillStyle = grad;
  gctx.fillRect(0, 0, 256, 1);
  _heatmapLut = gctx.getImageData(0, 0, 256, 1).data;
  return _heatmapLut;
}

// Smooth bell-curve radial kernel (Float32Array) — eliminates hard rings & checkerboard dots on zoom-in
const _heatmapKernelCache = new Map();
function getHeatmapKernel(radius) {
  const r = Math.max(4, Math.min(96, Math.round(radius)));
  let entry = _heatmapKernelCache.get(r);
  if (entry) return entry;
  const size = r * 2 + 1;
  const data = new Float32Array(size * size);
  for (let dy = -r; dy <= r; dy += 1) {
    const rowOff = (dy + r) * size;
    for (let dx = -r; dx <= r; dx += 1) {
      const dist = Math.hypot(dx, dy) / r;
      if (dist >= 1.0) continue;
      // Smooth bell-curve stops: 0.0->1.0, 0.25->0.72, 0.55->0.28, 0.80->0.08, 1.0->0
      let v;
      if (dist <= 0.25) {
        v = 1.0 + (0.72 - 1.0) * (dist / 0.25);
      } else if (dist <= 0.55) {
        v = 0.72 + (0.28 - 0.72) * ((dist - 0.25) / 0.30);
      } else if (dist <= 0.80) {
        v = 0.28 + (0.08 - 0.28) * ((dist - 0.55) / 0.25);
      } else {
        const t = (dist - 0.80) / 0.20;
        v = 0.08 * (1.0 - t) * (1.0 - t);
      }
      data[rowOff + (dx + r)] = v;
    }
  }
  if (_heatmapKernelCache.size > 36) {
    _heatmapKernelCache.clear();
  }
  entry = { r, size, data };
  _heatmapKernelCache.set(r, entry);
  return entry;
}

function getHeatmapRadiusForZoom(zoom) {
  // Base CSS logical pixels — city-wide view (zoom <= 11) stays crisp at 8..10px
  if (zoom <= 9) return 7;
  if (zoom <= 10) return Math.round(7 + (zoom - 9) * 1.5);   // 7..9px
  if (zoom <= 11) return Math.round(8.5 + (zoom - 10) * 1.5); // 9..10px
  if (zoom <= 12) return Math.round(10 + (zoom - 11) * 3);    // 10..13px
  if (zoom <= 13) return Math.round(13 + (zoom - 12) * 3);    // 13..16px
  if (zoom <= 14) return Math.round(16 + (zoom - 13) * 3);    // 16..19px
  return 20;
}

// Dynamic SDK loaders
const sdkPromises = {};

function loadCssOnce(id, href) {
  if (document.getElementById(id)) return;
  const link = document.createElement('link');
  link.id = id;
  link.rel = 'stylesheet';
  link.href = href;
  document.head.appendChild(link);
}

function loadScriptOnce(id, src) {
  if (sdkPromises[id]) return sdkPromises[id];
  sdkPromises[id] = new Promise((resolve, reject) => {
    const existing = document.getElementById(id);
    if (existing) {
      resolve();
      return;
    }
    const s = document.createElement('script');
    s.id = id;
    s.src = src;
    s.async = true;
    s.onload = () => resolve();
    s.onerror = () => {
      delete sdkPromises[id];
      reject(new Error(`Failed to load script: ${src}`));
    };
    document.head.appendChild(s);
  });
  return sdkPromises[id];
}

async function ensureAmapSdk(amapKey, securityJsCode) {
  if (window.AMap) return window.AMap;
  // Strictly inject securityJsCode BEFORE loading AMap JS API 2.0
  window._AMapSecurityConfig = {
    securityJsCode: securityJsCode || '',
  };
  const url = `https://webapi.amap.com/maps?v=2.0&key=${encodeURIComponent(amapKey)}`;
  await loadScriptOnce('sdk-amap-2', url);
  if (!window.AMap) throw new Error('AMap SDK did not initialize');
  return window.AMap;
}

async function ensureMapboxSdk(token) {
  if (window.mapboxgl) {
    window.mapboxgl.accessToken = token;
    return window.mapboxgl;
  }
  loadCssOnce('sdk-mapbox-css', 'https://api.mapbox.com/mapbox-gl-js/v3.3.0/mapbox-gl.css');
  await loadScriptOnce('sdk-mapbox-js', 'https://api.mapbox.com/mapbox-gl-js/v3.3.0/mapbox-gl.js');
  if (!window.mapboxgl) throw new Error('Mapbox GL JS did not initialize');
  window.mapboxgl.accessToken = token;
  return window.mapboxgl;
}

async function ensureLeafletSdk() {
  if (window.L) return window.L;
  loadCssOnce('sdk-leaflet-css', 'https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css');
  await loadScriptOnce('sdk-leaflet-js', 'https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js');
  if (!window.L) throw new Error('Leaflet did not initialize');
  return window.L;
}

export class MapAdapter {
  constructor(mapConfig = {}, theme = 'light') {
    this.config = {
      map_provider: mapConfig.map_provider || 'amap',
      amap_key: mapConfig.amap_key || '',
      amap_security_code: mapConfig.amap_security_code || '',
      mapbox_token: mapConfig.mapbox_token || '',
    };
    this.theme = theme || 'light';
    this.activeInstances = new Set();
  }

  updateConfig(mapConfig = {}) {
    this.config = {
      map_provider: mapConfig.map_provider || 'amap',
      amap_key: mapConfig.amap_key || '',
      amap_security_code: mapConfig.amap_security_code || '',
      mapbox_token: mapConfig.mapbox_token || '',
    };
  }

  setTheme(theme) {
    this.theme = theme;
    for (const inst of this.activeInstances) {
      inst.setTheme(theme);
    }
  }

  resizeAll() {
    for (const inst of this.activeInstances) {
      try {
        inst.resize();
      } catch (_) {
        // ignore
      }
    }
  }

  resolveEffectiveProvider() {
    const pref = (this.config.map_provider || 'amap').toLowerCase();
    if (pref === 'amap' && this.config.amap_key) return 'amap';
    if (pref === 'mapbox' && this.config.mapbox_token) return 'mapbox';
    if (pref === 'leaflet') return 'leaflet';
    if (this.config.amap_key) return 'amap';
    if (this.config.mapbox_token) return 'mapbox';
    return 'leaflet';
  }

  async createMap(container, options = {}) {
    if (!container) return null;
    container.innerHTML = '';

    let provider = this.resolveEffectiveProvider();
    let lastError = null;
    try {
      if (provider === 'amap') {
        await ensureAmapSdk(this.config.amap_key, this.config.amap_security_code);
      } else if (provider === 'mapbox') {
        await ensureMapboxSdk(this.config.mapbox_token);
      } else {
        await ensureLeafletSdk();
      }
    } catch (err) {
      lastError = err;
      console.warn(`[MapAdapter] ${provider} failed, falling back to Leaflet:`, err);
      provider = 'leaflet';
      try {
        await ensureLeafletSdk();
      } catch (fallbackErr) {
        lastError = fallbackErr;
        const msg = String(fallbackErr?.message || err?.message || '地图 SDK 加载失败');
        container.innerHTML = `<div class="empty-state"><strong>地图加载失败</strong>${msg.replace(/[<>]/g, '')}（请检查网络或「采集与设置」中的地图密钥配置）</div>`;
        return null;
      }
    }

    const center = options.center || [39.9042, 116.4074]; // Default WGS-84
    const zoom = options.zoom ?? 12;
    let inst;
    try {
      inst = new UnifiedMapInstance(container, provider, this.theme, center, zoom);
    } catch (initErr) {
      console.error(`[MapAdapter] ${provider} init failed:`, initErr);
      if (provider !== 'leaflet') {
        try {
          await ensureLeafletSdk();
          inst = new UnifiedMapInstance(container, 'leaflet', this.theme, center, zoom);
        } catch (fallbackInitErr) {
          const msg = String(fallbackInitErr?.message || initErr?.message || lastError?.message || '地图初始化失败');
          container.innerHTML = `<div class="empty-state"><strong>地图初始化失败</strong>${msg.replace(/[<>]/g, '')}</div>`;
          return null;
        }
      } else {
        const msg = String(initErr?.message || '地图初始化失败');
        container.innerHTML = `<div class="empty-state"><strong>地图初始化失败</strong>${msg.replace(/[<>]/g, '')}</div>`;
        return null;
      }
    }

    this.activeInstances.add(inst);
    const origDestroy = inst.destroy.bind(inst);
    inst.destroy = () => {
      this.activeInstances.delete(inst);
      origDestroy();
    };
    // Ensure proper WebGL / tile viewport sizing inside modals and newly revealed tabs
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(() => inst.resize());
    }
    setTimeout(() => inst.resize(), 180);
    return inst;
  }
}

class UnifiedMapInstance {
  constructor(container, provider, theme, centerWgs, zoom) {
    this.container = container;
    this.provider = provider;
    this.theme = theme;
    this.overlays = [];
    this.playbackMarker = null;
    this.clickHandler = null;
    this.tileLayer = null;

    if (provider === 'amap') {
      const [cLat, cLng] = wgs84ToGcj02(centerWgs[0], centerWgs[1]);
      this.map = new window.AMap.Map(container, {
        zoom,
        center: [cLng, cLat],
        mapStyle: theme === 'dark' ? 'amap://styles/dark' : 'amap://styles/whitesmoke',
        viewMode: '2D',
      });
    } else if (provider === 'mapbox') {
      this.map = new window.mapboxgl.Map({
        container,
        style: theme === 'dark' ? 'mapbox://styles/mapbox/dark-v11' : 'mapbox://styles/mapbox/light-v11',
        center: [centerWgs[1], centerWgs[0]],
        zoom,
      });
      this._mapboxReady = new Promise((res) => {
        if (this.map.isStyleLoaded()) res();
        else this.map.once('load', res);
      });
    } else {
      this.map = window.L.map(container, { zoomControl: true, attributionControl: false }).setView(
        [centerWgs[0], centerWgs[1]],
        zoom
      );
      this._applyLeafletTiles(theme);
    }
  }

  _applyLeafletTiles(theme) {
    if (this.tileLayer) {
      this.map.removeLayer(this.tileLayer);
    }
    this.tileLayer = window.L.tileLayer(
      'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
      {
        maxZoom: 19,
        attribution: '&copy; OpenStreetMap contributors',
      }
    ).addTo(this.map);
  }

  setTheme(theme) {
    this.theme = theme;
    if (!this.map) return;
    if (this.provider === 'amap') {
      this.map.setMapStyle(theme === 'dark' ? 'amap://styles/dark' : 'amap://styles/whitesmoke');
      if (this._heatmapRedraw) {
        try {
          this._heatmapRedraw();
        } catch (_) {
          // ignore
        }
      }
    } else if (this.provider === 'mapbox') {
      this.map.setStyle(theme === 'dark' ? 'mapbox://styles/mapbox/dark-v11' : 'mapbox://styles/mapbox/light-v11');
    } else {
      this._applyLeafletTiles(theme);
    }
  }

  _cleanupHeatmapListeners() {
    if (this._heatmapResizeHandler) {
      window.removeEventListener('resize', this._heatmapResizeHandler);
      this._heatmapResizeHandler = null;
    }
    if (this._heatmapDprCleanup) {
      try {
        this._heatmapDprCleanup();
      } catch (_) {
        // ignore
      }
      this._heatmapDprCleanup = null;
    }
    this._heatmapRedraw = null;
  }

  clearOverlays() {
    this._cleanupHeatmapListeners();
    if (!this.map) return;
    if (this.provider === 'amap') {
      this.overlays.forEach((o) => {
        try {
          if (o && typeof o.setMap === 'function') o.setMap(null);
          else this.map.remove(o);
        } catch (_) {
          // ignore
        }
      });
      this.overlays = [];
      if (this.playbackMarker) {
        try {
          this.map.remove(this.playbackMarker);
        } catch (_) {
          // ignore
        }
        this.playbackMarker = null;
      }
    } else if (this.provider === 'mapbox') {
      this.overlays.forEach((o) => {
        try {
          if (o.type === 'marker') o.obj.remove();
          if (o.type === 'layer' && this.map.getLayer(o.id)) this.map.removeLayer(o.id);
          if (o.type === 'source' && this.map.getSource(o.id)) this.map.removeSource(o.id);
        } catch (_) {
          // ignore
        }
      });
      this.overlays = [];
      if (this.playbackMarker) {
        this.playbackMarker.remove();
        this.playbackMarker = null;
      }
    } else {
      this.overlays.forEach((o) => {
        try {
          this.map.removeLayer(o);
        } catch (_) {
          // ignore
        }
      });
      this.overlays = [];
      if (this.playbackMarker) {
        this.map.removeLayer(this.playbackMarker);
        this.playbackMarker = null;
      }
    }
  }

  setMarker(item, label = '') {
    const coord = getPointCoord(item, this.provider);
    if (!coord) return;
    const [lat, lng] = coord;
    this.clearOverlays();

    if (this.provider === 'amap') {
      const marker = new window.AMap.Marker({
        position: [lng, lat],
        title: label,
      });
      this.map.add(marker);
      this.map.setZoomAndCenter(14, [lng, lat]);
      this.overlays.push(marker);
    } else if (this.provider === 'mapbox') {
      const marker = new window.mapboxgl.Marker({ color: '#007aff' }).setLngLat([lng, lat]).addTo(this.map);
      this.map.jumpTo({ center: [lng, lat], zoom: 14 });
      this.overlays.push({ type: 'marker', obj: marker });
    } else {
      const marker = window.L.circleMarker([lat, lng], {
        radius: 8,
        color: '#ffffff',
        weight: 2.5,
        fillColor: '#007aff',
        fillOpacity: 1,
      }).addTo(this.map);
      if (label) marker.bindTooltip(label);
      this.map.setView([lat, lng], 14);
      this.overlays.push(marker);
    }
  }

  async renderTrack(points) {
    this.clearOverlays();
    const coords = (points || [])
      .map((p) => getPointCoord(p, this.provider))
      .filter((c) => c && !Number.isNaN(c[0]) && !Number.isNaN(c[1]));
    if (!coords.length) return;

    const first = coords[0];
    const last = coords[coords.length - 1];

    if (this.provider === 'amap') {
      const path = coords.map(([la, ln]) => [ln, la]);
      const poly = new window.AMap.Polyline({
        path,
        strokeColor: '#007aff',
        strokeWeight: 5,
        strokeOpacity: 0.9,
        lineJoin: 'round',
        lineCap: 'round',
      });
      const startM = new window.AMap.CircleMarker({
        center: [first[1], first[0]],
        radius: 7,
        strokeColor: '#fff',
        strokeWeight: 2,
        fillColor: '#34c759',
        fillOpacity: 1,
      });
      const endM = new window.AMap.CircleMarker({
        center: [last[1], last[0]],
        radius: 7,
        strokeColor: '#fff',
        strokeWeight: 2,
        fillColor: '#ff3b30',
        fillOpacity: 1,
      });
      this.map.add([poly, startM, endM]);
      this.overlays.push(poly, startM, endM);
      this.map.setFitView([poly, startM, endM], false, [36, 36, 36, 36]);
    } else if (this.provider === 'mapbox') {
      await this._mapboxReady;
      const lineCoords = coords.map(([la, ln]) => [ln, la]);
      this.map.addSource('tp-track-src', {
        type: 'geojson',
        data: {
          type: 'Feature',
          geometry: { type: 'LineString', coordinates: lineCoords },
        },
      });
      this.map.addLayer({
        id: 'tp-track-layer',
        type: 'line',
        source: 'tp-track-src',
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: { 'line-color': '#007aff', 'line-width': 4.5, 'line-opacity': 0.9 },
      });
      const startM = new window.mapboxgl.Marker({ color: '#34c759' }).setLngLat(lineCoords[0]).addTo(this.map);
      const endM = new window.mapboxgl.Marker({ color: '#ff3b30' })
        .setLngLat(lineCoords[lineCoords.length - 1])
        .addTo(this.map);
      this.overlays.push(
        { type: 'layer', id: 'tp-track-layer' },
        { type: 'source', id: 'tp-track-src' },
        { type: 'marker', obj: startM },
        { type: 'marker', obj: endM }
      );
      const bounds = lineCoords.reduce(
        (b, c) => b.extend(c),
        new window.mapboxgl.LngLatBounds(lineCoords[0], lineCoords[0])
      );
      this.map.fitBounds(bounds, { padding: 40, duration: 300 });
    } else {
      const poly = window.L.polyline(coords, {
        color: '#007aff',
        weight: 4.5,
        opacity: 0.9,
      }).addTo(this.map);
      const startM = window.L.circleMarker(first, {
        radius: 7,
        color: '#fff',
        weight: 2,
        fillColor: '#34c759',
        fillOpacity: 1,
      })
        .bindTooltip('起点')
        .addTo(this.map);
      const endM = window.L.circleMarker(last, {
        radius: 7,
        color: '#fff',
        weight: 2,
        fillColor: '#ff3b30',
        fillOpacity: 1,
      })
        .bindTooltip('终点')
        .addTo(this.map);
      this.overlays.push(poly, startM, endM);
      this.map.fitBounds(poly.getBounds(), { padding: [30, 30] });
    }
  }

  highlightTrackPoint(point) {
    const coord = getPointCoord(point, this.provider);
    if (!coord || !this.map) return;
    const [lat, lng] = coord;

    if (this.provider === 'amap') {
      if (!this.playbackMarker) {
        this.playbackMarker = new window.AMap.CircleMarker({
          center: [lng, lat],
          radius: 9,
          strokeColor: '#ffffff',
          strokeWeight: 3,
          fillColor: '#ff9500',
          fillOpacity: 1,
          zIndex: 120,
        });
        this.map.add(this.playbackMarker);
      } else {
        this.playbackMarker.setCenter([lng, lat]);
      }
    } else if (this.provider === 'mapbox') {
      if (!this.playbackMarker) {
        this.playbackMarker = new window.mapboxgl.Marker({ color: '#ff9500' }).setLngLat([lng, lat]).addTo(this.map);
      } else {
        this.playbackMarker.setLngLat([lng, lat]);
      }
    } else {
      if (!this.playbackMarker) {
        this.playbackMarker = window.L.circleMarker([lat, lng], {
          radius: 9,
          color: '#ffffff',
          weight: 3,
          fillColor: '#ff9500',
          fillOpacity: 1,
        }).addTo(this.map);
      } else {
        this.playbackMarker.setLatLng([lat, lng]);
      }
    }
  }

  async renderTrackNetwork(tracks, options = {}) {
    this.clearOverlays();
    const list = Array.isArray(tracks) ? tracks : [];
    if (!list.length) return;
    const isGcj = options.coordSystem === 'gcj02';
    const color = options.color || '#3b82f6';
    const opacity = options.opacity != null ? Number(options.opacity) : 0.42;
    const weight = options.weight != null ? Number(options.weight) : 2.2;
    const boundsObj = options.bounds || null;

    if (this.provider === 'amap') {
      const lines = [];
      for (const t of list) {
        const raw = Array.isArray(t.p) ? t.p : [];
        if (raw.length < 2) continue;
        const path = raw.map(([la, ln]) => {
          if (isGcj) return [ln, la];
          const [gLa, gLn] = wgs84ToGcj02(la, ln);
          return [gLn, gLa];
        });
        lines.push(new window.AMap.Polyline({
          path,
          strokeColor: color,
          strokeWeight: weight,
          strokeOpacity: opacity,
          lineJoin: 'round',
          lineCap: 'round',
          bubble: true,
        }));
      }
      if (!lines.length) return;
      this.map.add(lines);
      lines.forEach((l) => this.overlays.push(l));
      if (boundsObj && boundsObj.min_lat != null && boundsObj.max_lat != null) {
        const sw = [boundsObj.min_lng, boundsObj.min_lat];
        const ne = [boundsObj.max_lng, boundsObj.max_lat];
        if (!isGcj) {
          const [sLa, sLn] = wgs84ToGcj02(sw[1], sw[0]);
          const [nLa, nLn] = wgs84ToGcj02(ne[1], ne[0]);
          this.map.setBounds(new window.AMap.Bounds([sLn, sLa], [nLn, nLa]));
        } else {
          this.map.setBounds(new window.AMap.Bounds(sw, ne));
        }
      } else {
        this.map.setFitView(lines, false, [36, 36, 36, 36]);
      }
    } else if (this.provider === 'mapbox') {
      await this._mapboxReady;
      const lineCoordsList = [];
      for (const t of list) {
        const raw = Array.isArray(t.p) ? t.p : [];
        if (raw.length < 2) continue;
        const seg = raw.map(([la, ln]) => {
          if (isGcj) {
            const [wLa, wLn] = gcj02ToWgs84(la, ln);
            return [wLn, wLa];
          }
          return [ln, la];
        });
        lineCoordsList.push(seg);
      }
      if (!lineCoordsList.length) return;
      this.map.addSource('tp-tracknet-src', {
        type: 'geojson',
        data: {
          type: 'Feature',
          geometry: { type: 'MultiLineString', coordinates: lineCoordsList },
        },
      });
      this.map.addLayer({
        id: 'tp-tracknet-layer',
        type: 'line',
        source: 'tp-tracknet-src',
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: { 'line-color': color, 'line-width': weight, 'line-opacity': opacity },
      });
      this.overlays.push(
        { type: 'layer', id: 'tp-tracknet-layer' },
        { type: 'source', id: 'tp-tracknet-src' }
      );
      const b = new window.mapboxgl.LngLatBounds(lineCoordsList[0][0], lineCoordsList[0][0]);
      for (const seg of lineCoordsList) {
        for (const c of seg) b.extend(c);
      }
      this.map.fitBounds(b, { padding: 36, duration: 250 });
    } else {
      const polyGroup = [];
      for (const t of list) {
        const raw = Array.isArray(t.p) ? t.p : [];
        if (raw.length < 2) continue;
        const seg = raw.map(([la, ln]) => (isGcj ? gcj02ToWgs84(la, ln) : [la, ln]));
        const poly = window.L.polyline(seg, {
          color,
          weight,
          opacity,
          interactive: false,
        }).addTo(this.map);
        this.overlays.push(poly);
        polyGroup.push(poly);
      }
      if (polyGroup.length) {
        const fg = window.L.featureGroup(polyGroup);
        this.map.fitBounds(fg.getBounds(), { padding: [28, 28] });
      }
    }
  }

  async renderHeatmap(cells, options = {}) {
    this.clearOverlays();
    if (!cells || !cells.length) return;

    if (this.provider === 'amap') {
      const gridStepM = Math.max(60, Number(options?.gridStepM || 100));
      const data = [];
      let maxVal = 1;
      for (const c of cells) {
        // Single WGS-84 -> GCJ-02 conversion upfront; never re-convert on render
        const coord = getPointCoord(c, 'amap');
        if (!coord || Number.isNaN(coord[0]) || Number.isNaN(coord[1])) continue;
        const cnt = Number(c.point_count || 1);
        if (cnt > maxVal) maxVal = cnt;
        data.push({ lng: coord[1], lat: coord[0], count: cnt });
      }
      if (!data.length) return;

      let maxLogWeight = 1;
      for (const d of data) {
        // Pure logarithmic smoothing so frequent hubs don't flatten secondary roads
        d.weight = Math.log1p(Math.max(1, d.count));
        if (d.weight > maxLogWeight) maxLogWeight = d.weight;
      }

      const first = data[0];
      this.map.setZoomAndCenter(11, [first.lng, first.lat]);

      if (typeof window.AMap.CustomLayer === 'function') {
        const map = this.map;
        const container = this.container;
        const canvas = document.createElement('canvas');
        canvas.style.pointerEvents = 'none';
        const ctx = canvas.getContext('2d');

        // Offscreen buffer strictly in CSS logical pixel space (never multiplied by DPR)
        const alphaCanvas = document.createElement('canvas');
        const alphaCtx = alphaCanvas.getContext('2d', { willReadFrequently: true });
        const lut = getHeatmapLut();
        let densityBuf = new Float32Array(1);
        let imgData = null;

        const getLogicalSize = () => {
          const sz = map.getSize ? map.getSize() : null;
          let w = sz && typeof sz.width === 'number' ? sz.width : sz && sz.getWidth ? sz.getWidth() : 0;
          let h = sz && typeof sz.height === 'number' ? sz.height : sz && sz.getHeight ? sz.getHeight() : 0;
          if (!w || !h) {
            w = container ? container.clientWidth : 0;
            h = container ? container.clientHeight : 0;
          }
          return [Math.max(1, Math.round(w)), Math.max(1, Math.round(h))];
        };

        const drawHeatmap = () => {
          if (!ctx || !alphaCtx || !this.map) return;
          const [w, h] = getLogicalSize();
          const dpr = window.devicePixelRatio || 1;
          const pw = Math.round(w * dpr);
          const ph = Math.round(h * dpr);

          if (canvas.width !== pw || canvas.height !== ph) {
            canvas.width = pw;
            canvas.height = ph;
          }
          if (canvas.style.width !== `${w}px`) canvas.style.width = `${w}px`;
          if (canvas.style.height !== `${h}px`) canvas.style.height = `${h}px`;

          if (alphaCanvas.width !== w || alphaCanvas.height !== h || !imgData) {
            alphaCanvas.width = w;
            alphaCanvas.height = h;
            imgData = alphaCtx.createImageData(w, h);
          }

          const totalPx = w * h;
          if (densityBuf.length !== totalPx) {
            densityBuf = new Float32Array(totalPx);
          } else {
            densityBuf.fill(0);
          }

          ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
          ctx.clearRect(0, 0, w, h);

          const zoom = typeof map.getZoom === 'function' ? Number(map.getZoom()) : 11;
          const baseRadius = getHeatmapRadiusForZoom(zoom);
          let radius = baseRadius;
          if (zoom >= 12 && typeof map.getResolution === 'function') {
            const resM = Number(map.getResolution());
            if (resM > 0 && Number.isFinite(resM)) {
              const seamlessR = (gridStepM / resM) * 0.85;
              radius = Math.max(baseRadius, Math.min(96, Math.round(seamlessR)));
            }
          }
          const kernel = getHeatmapKernel(radius);
          const kr = kernel.r;
          const ksize = kernel.size;
          const kdata = kernel.data;
          const pad = kr + 1;

          // Optional geographic viewport culling for fast panning/zooming at large radii
          let bMinLng = -180;
          let bMaxLng = 180;
          let bMinLat = -90;
          let bMaxLat = 90;
          if (typeof map.getBounds === 'function') {
            const bounds = map.getBounds();
            if (bounds && typeof bounds.getSouthWest === 'function' && typeof bounds.getNorthEast === 'function') {
              const sw = bounds.getSouthWest();
              const ne = bounds.getNorthEast();
              const marginLat = 0.008 + radius * 0.00012;
              const marginLng = 0.010 + radius * 0.00016;
              bMinLat = sw.getLat() - marginLat;
              bMaxLat = ne.getLat() + marginLat;
              bMinLng = sw.getLng() - marginLng;
              bMaxLng = ne.getLng() + marginLng;
            }
          }

          let drawn = 0;
          for (let i = 0; i < data.length; i += 1) {
            const d = data[i];
            if (d.lat < bMinLat || d.lat > bMaxLat || d.lng < bMinLng || d.lng > bMaxLng) continue;
            const px = map.lngLatToContainer([d.lng, d.lat]);
            if (!px) continue;
            const cx = Math.round(px.x);
            const cy = Math.round(px.y);
            if (cx < -pad || cx >= w + pad || cy < -pad || cy >= h + pad) continue;

            const wgt = d.weight;
            const y0 = Math.max(0, cy - kr);
            const y1 = Math.min(h - 1, cy + kr);
            const x0 = Math.max(0, cx - kr);
            const x1 = Math.min(w - 1, cx + kr);
            for (let yy = y0; yy <= y1; yy += 1) {
              const dRow = yy * w;
              const kRow = (yy - cy + kr) * ksize + (kr - cx);
              for (let xx = x0; xx <= x1; xx += 1) {
                const kv = kdata[kRow + xx];
                if (kv > 0) densityBuf[dRow + xx] += wgt * kv;
              }
            }
            drawn += 1;
          }

          if (!drawn) return;

          // Dynamic peak from accumulated Float32 density field (never hard-clips at 255)
          let maxD = 0;
          for (let i = 0; i < totalPx; i += 1) {
            const v = densityBuf[i];
            if (v > maxD) maxD = v;
          }
          if (maxD <= 0) return;

          // Smooth anti-overexposure balance when zoomed in with larger seamless radius
          const zoomBoost = radius > 20 ? 1.0 + Math.min(0.35, (radius - 20) / 140) : 1.0;
          const cap = Math.max(maxLogWeight * 1.18, maxD * 0.90 * zoomBoost);
          const invCap = 1.0 / cap;
          const pixels = imgData.data;
          const maxOpacity = this.theme === 'dark' ? 0.66 : 0.63;
          const gamma = radius > 20 ? 0.78 : 0.72;

          for (let i = 0; i < totalPx; i += 1) {
            const v = densityBuf[i];
            const p = i * 4;
            if (v <= 0.001) {
              pixels[p + 3] = 0;
              continue;
            }
            const t = Math.pow(Math.min(1.0, v * invCap), gamma);
            const lutIdx = Math.min(255, Math.max(0, Math.round(t * 255))) * 4;
            pixels[p] = lut[lutIdx];
            pixels[p + 1] = lut[lutIdx + 1];
            pixels[p + 2] = lut[lutIdx + 2];
            pixels[p + 3] = Math.round(lut[lutIdx + 3] * maxOpacity);
          }

          alphaCtx.putImageData(imgData, 0, 0);
          // Draw CSS-sized colorized buffer onto DPR-transformed main canvas (0 drift at any DPR)
          ctx.drawImage(alphaCanvas, 0, 0, w, h);
        };

        const customLayer = new window.AMap.CustomLayer(canvas, {
          zooms: [3, 20],
          zIndex: 120,
          opacity: 1,
          alwaysRender: false,
        });
        customLayer.render = drawHeatmap;
        customLayer.setMap(map);
        this.overlays.push(customLayer);

        this._heatmapRedraw = drawHeatmap;
        this._heatmapResizeHandler = () => {
          try {
            drawHeatmap();
          } catch (_) {
            // ignore
          }
        };
        window.addEventListener('resize', this._heatmapResizeHandler, { passive: true });

        // Re-watch devicePixelRatio changes (moving window between monitors or browser zoom change)
        const watchDpr = () => {
          if (typeof window.matchMedia !== 'function') return;
          const mq = window.matchMedia(`(resolution: ${window.devicePixelRatio || 1}dppx)`);
          const onChange = () => {
            if (this._heatmapDprCleanup) this._heatmapDprCleanup();
            watchDpr();
            if (this._heatmapRedraw) this._heatmapRedraw();
          };
          if (typeof mq.addEventListener === 'function') {
            mq.addEventListener('change', onChange);
            this._heatmapDprCleanup = () => mq.removeEventListener('change', onChange);
          } else if (typeof mq.addListener === 'function') {
            mq.addListener(onChange);
            this._heatmapDprCleanup = () => mq.removeListener(onChange);
          }
        };
        watchDpr();
      } else {
        // Fallback circles on AMap if CustomLayer is unavailable
        data.slice(0, 600).forEach((d) => {
          const m = new window.AMap.CircleMarker({
            center: [d.lng, d.lat],
            radius: Math.max(3, Math.min(12, Math.log1p(d.count) * 2)),
            strokeOpacity: 0,
            fillColor: '#007aff',
            fillOpacity: 0.45,
          });
          this.map.add(m);
          this.overlays.push(m);
        });
      }
    } else if (this.provider === 'mapbox') {
      await this._mapboxReady;
      const features = cells
        .filter((c) => c.latitude != null && c.longitude != null)
        .map((c) => ({
          type: 'Feature',
          geometry: { type: 'Point', coordinates: [Number(c.longitude), Number(c.latitude)] },
          properties: { weight: Number(c.weight || 0.5) },
        }));
      if (!features.length) return;
      this.map.addSource('tp-heat-src', {
        type: 'geojson',
        data: { type: 'FeatureCollection', features },
      });
      this.map.addLayer({
        id: 'tp-heat-layer',
        type: 'heatmap',
        source: 'tp-heat-src',
        paint: {
          'heatmap-weight': ['get', 'weight'],
          'heatmap-intensity': 1.2,
          'heatmap-radius': 18,
          'heatmap-opacity': 0.82,
        },
      });
      this.overlays.push({ type: 'layer', id: 'tp-heat-layer' }, { type: 'source', id: 'tp-heat-src' });
      const first = features[0].geometry.coordinates;
      this.map.jumpTo({ center: first, zoom: 11 });
    } else {
      const renderer = window.L.canvas({ padding: 0.5 });
      const latlngs = [];
      for (const c of cells) {
        if (c.latitude == null || c.longitude == null) continue;
        const w = Math.max(0.15, Math.min(1, Number(c.weight || 0.4)));
        const color = w > 0.75 ? '#ff3b30' : w > 0.45 ? '#ff9500' : '#007aff';
        const marker = window.L.circleMarker([Number(c.latitude), Number(c.longitude)], {
          renderer,
          radius: 4 + w * 8,
          stroke: false,
          fillColor: color,
          fillOpacity: 0.25 + w * 0.5,
        }).addTo(this.map);
        this.overlays.push(marker);
        latlngs.push([Number(c.latitude), Number(c.longitude)]);
      }
      if (latlngs.length) {
        this.map.fitBounds(window.L.latLngBounds(latlngs), { padding: [24, 24], maxZoom: 13 });
      }
    }
  }

  async renderGeofences(geofences, options = {}) {
    this.clearOverlays();
    const { activeCenter, activeRadius, onPickCoord } = options;

    if (onPickCoord && !this.clickHandler) {
      if (this.provider === 'amap') {
        this.clickHandler = (e) => {
          const gcjLng = e.lnglat.getLng();
          const gcjLat = e.lnglat.getLat();
          const [wLat, wLng] = gcj02ToWgs84(gcjLat, gcjLng);
          onPickCoord(Number(wLat.toFixed(6)), Number(wLng.toFixed(6)));
        };
        this.map.on('click', this.clickHandler);
      } else if (this.provider === 'mapbox') {
        this.clickHandler = (e) => {
          onPickCoord(Number(e.lngLat.lat.toFixed(6)), Number(e.lngLat.lng.toFixed(6)));
        };
        this.map.on('click', this.clickHandler);
      } else {
        this.clickHandler = (e) => {
          onPickCoord(Number(e.latlng.lat.toFixed(6)), Number(e.latlng.lng.toFixed(6)));
        };
        this.map.on('click', this.clickHandler);
      }
    }

    const list = [...(geofences || [])];
    if (activeCenter && activeCenter[0] != null && activeCenter[1] != null) {
      list.push({
        id: '__preview__',
        name: '当前选点',
        latitude: Number(activeCenter[0]),
        longitude: Number(activeCenter[1]),
        radius: Number(activeRadius || 50),
        _isPreview: true,
      });
    }

    const boundsCoords = [];

    if (this.provider === 'amap') {
      for (const gf of list) {
        const coord = getPointCoord(gf, 'amap');
        if (!coord) continue;
        const [lat, lng] = coord;
        boundsCoords.push([lng, lat]);
        const circle = new window.AMap.Circle({
          center: [lng, lat],
          radius: Number(gf.radius || 50),
          strokeColor: gf._isPreview ? '#ff9500' : '#007aff',
          strokeWeight: 2,
          fillColor: gf._isPreview ? '#ff9500' : '#007aff',
          fillOpacity: gf._isPreview ? 0.25 : 0.14,
        });
        const marker = new window.AMap.CircleMarker({
          center: [lng, lat],
          radius: 5,
          strokeColor: '#fff',
          strokeWeight: 1.5,
          fillColor: gf._isPreview ? '#ff9500' : '#007aff',
          fillOpacity: 1,
        });
        this.map.add([circle, marker]);
        this.overlays.push(circle, marker);
      }
      if (activeCenter && activeCenter[0] != null && activeCenter[1] != null) {
        const [cLat, cLng] = wgs84ToGcj02(Number(activeCenter[0]), Number(activeCenter[1]));
        this.map.setCenter([cLng, cLat]);
      } else if (boundsCoords.length) {
        this.map.setFitView(this.overlays, false, [40, 40, 40, 40]);
      }
    } else if (this.provider === 'mapbox') {
      await this._mapboxReady;
      const features = [];
      for (const gf of list) {
        if (gf.latitude == null || gf.longitude == null) continue;
        const feat = circleGeoJson(Number(gf.longitude), Number(gf.latitude), Number(gf.radius || 50));
        feat.properties = { preview: gf._isPreview ? 1 : 0 };
        features.push(feat);
      }
      if (features.length) {
        this.map.addSource('tp-gf-src', {
          type: 'geojson',
          data: { type: 'FeatureCollection', features },
        });
        this.map.addLayer({
          id: 'tp-gf-fill',
          type: 'fill',
          source: 'tp-gf-src',
          paint: {
            'fill-color': ['case', ['==', ['get', 'preview'], 1], '#ff9500', '#007aff'],
            'fill-opacity': 0.22,
          },
        });
        this.map.addLayer({
          id: 'tp-gf-line',
          type: 'line',
          source: 'tp-gf-src',
          paint: {
            'line-color': ['case', ['==', ['get', 'preview'], 1], '#ff9500', '#007aff'],
            'line-width': 2,
          },
        });
        this.overlays.push(
          { type: 'layer', id: 'tp-gf-fill' },
          { type: 'layer', id: 'tp-gf-line' },
          { type: 'source', id: 'tp-gf-src' }
        );
      }
      if (activeCenter && activeCenter[0] != null && activeCenter[1] != null) {
        this.map.easeTo({ center: [Number(activeCenter[1]), Number(activeCenter[0])], zoom: 15, duration: 250 });
      }
    } else {
      for (const gf of list) {
        if (gf.latitude == null || gf.longitude == null) continue;
        const lat = Number(gf.latitude);
        const lng = Number(gf.longitude);
        const color = gf._isPreview ? '#ff9500' : '#007aff';
        const circle = window.L.circle([lat, lng], {
          radius: Number(gf.radius || 50),
          color,
          weight: 2,
          fillColor: color,
          fillOpacity: gf._isPreview ? 0.25 : 0.14,
        }).addTo(this.map);
        if (gf.name) circle.bindTooltip(gf.name);
        this.overlays.push(circle);
        boundsCoords.push([lat, lng]);
      }
      if (activeCenter && activeCenter[0] != null && activeCenter[1] != null) {
        this.map.setView([Number(activeCenter[0]), Number(activeCenter[1])], Math.max(this.map.getZoom(), 15));
      } else if (boundsCoords.length) {
        this.map.fitBounds(window.L.latLngBounds(boundsCoords), { padding: [30, 30], maxZoom: 15 });
      }
    }
  }

  resize() {
    if (!this.map) return;
    try {
      if (this.provider === 'amap' && this.map.resize) this.map.resize();
      else if (this.provider === 'mapbox') this.map.resize();
      else if (this.provider === 'leaflet') this.map.invalidateSize();
    } catch (_) {
      // ignore
    }
  }

  destroy() {
    this.clearOverlays();
    if (!this.map) return;
    try {
      if (this.provider === 'amap') this.map.destroy();
      else if (this.provider === 'mapbox') this.map.remove();
      else this.map.remove();
    } catch (_) {
      // ignore
    }
    this.map = null;
  }
}
