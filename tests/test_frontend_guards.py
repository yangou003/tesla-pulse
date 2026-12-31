from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"


class TestFrontendRegressionGuards(unittest.TestCase):
    def test_no_stale_in7d_references(self) -> None:
        for f in (FRONTEND / "app.js", FRONTEND / "charts.js", FRONTEND / "map_adapter.js", FRONTEND / "sw.js"):
            text = f.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"\bin7d\b", f"Stale variable 'in7d' found in {f.name}")
            self.assertNotRegex(text, r"\bin_7d\b", f"Stale variable 'in_7d' found in {f.name}")

    def test_no_visible_query_version_prefix_in_ui_text(self) -> None:
        app_js = (FRONTEND / "app.js").read_text(encoding="utf-8")
        # Allow ?v= strictly in ES module import paths & serviceWorker.register URL
        allowed_lines = []
        bad_lines = []
        for idx, line in enumerate(app_js.splitlines(), start=1):
            if "?v=" in line:
                if "import " in line or "from '" in line or "serviceWorker.register" in line:
                    allowed_lines.append(idx)
                else:
                    bad_lines.append((idx, line.strip()))
        self.assertEqual(bad_lines, [], f"Visible UI '?v=' found in app.js: {bad_lines}")

    def test_semantic_colors_and_temp_palette_present(self) -> None:
        charts_js = (FRONTEND / "charts.js").read_text(encoding="utf-8")
        app_js = (FRONTEND / "app.js").read_text(encoding="utf-8")
        styles_css = (FRONTEND / "styles.css").read_text(encoding="utf-8")

        for token in (
            "offline: '#64748b'",
            "asleep: '#94a3b8'",
            "driving: '#3b82f6'",
            "charging: '#10b981'",
            "online: '#eab308'",
            "sentry: '#8b5cf6'",
            "preheat: '#f97316'",
            "app_wake: '#84cc16'",
            "battery_heating: '#f97316'",
            "cold_lock: '#06b6d4'",
            "alert: '#ef4444'",
        ):
            self.assertIn(token, charts_js)
        self.assertIn("export function getTempColor(", charts_js)
        self.assertIn("SEMANTIC_COLORS", app_js)
        self.assertIn("getTempColor(", app_js)
        self.assertIn("--sem-asleep: #94a3b8;", styles_css)
        self.assertIn("--sem-preheat: #f97316;", styles_css)
        self.assertIn("--sem-online: #eab308;", styles_css)
        self.assertIn("colorScheme", app_js)
        self.assertIn("document.body.setAttribute('data-theme'", app_js)
        self.assertIn("--sem-charging: #10b981;", styles_css)
        self.assertIn("-moz-appearance: none;", styles_css)
        self.assertNotIn("color-mix(", styles_css)
        self.assertNotIn("light-dark(", styles_css)
        self.assertNotIn("ota-ext-link", app_js)

    def test_no_misnamed_showtoast_and_audit_buttons_wired(self) -> None:
        for f in (FRONTEND / "app.js", FRONTEND / "charts.js", FRONTEND / "map_adapter.js", FRONTEND / "sw.js"):
            text = f.read_text(encoding="utf-8")
            self.assertNotRegex(
                text,
                r"\bshowToast\s*\(",
                f"Undefined function 'showToast()' found in {f.name}; use 'toast()' instead",
            )
        app_js = (FRONTEND / "app.js").read_text(encoding="utf-8")
        # apiFetch must auto-set Content-Type: application/json for string bodies (JSON.stringify)
        self.assertIn("typeof options.body === 'string'", app_js)
        self.assertIn("headers.set('Content-Type', 'application/json')", app_js)
        self.assertIn("Array.isArray(data.detail)", app_js)
        # All drive-audit action buttons must be both rendered and bound
        for token in (
            "drive-audit-merge-btn",
            "drive-audit-dismiss-btn",
            "drive-audit-restore-btn",
            "btn-confirm-drive-merge",
            "/api/drives/merge",
            "/api/drives/audit/dismiss",
            "fmtDurationHuman(",
        ):
            self.assertGreaterEqual(
                app_js.count(token),
                2 if token.startswith(("drive-audit-", "btn-confirm-", "fmtDurationHuman(")) else 1,
                f"Expected audit UI token '{token}' to be both rendered and bound in app.js",
            )

    def test_safari_map_no_isolation_and_error_fallback_guards(self) -> None:
        styles_css = (FRONTEND / "styles.css").read_text(encoding="utf-8")
        map_adapter = (FRONTEND / "map_adapter.js").read_text(encoding="utf-8")
        # Never apply isolation: isolate on .map-box (clips AMap 2.0 WebGL canvas in macOS Safari)
        self.assertNotIn("isolation: isolate", styles_css)
        # Mobile bottom nav must remain above map panes/controls
        self.assertIn(".map-box .leaflet-pane", styles_css)
        self.assertIn(".map-box .amap-controls", styles_css)
        # MapAdapter must render explicit error fallback & trigger resize after creation
        self.assertIn("地图加载失败", map_adapter)
        self.assertIn("地图初始化失败", map_adapter)
        self.assertIn("inst.resize()", map_adapter)


if __name__ == "__main__":
    unittest.main()
