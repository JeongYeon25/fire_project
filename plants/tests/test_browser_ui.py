"""그래프 눈금·높이(static/js/graph.js)와 작물 그림 움직임(CSS) 브라우저 테스트.

헤드리스 Chrome/Edge에서 실제 JS·CSS를 돌려 결과(DOM·계산된 스타일)만 읽는다. 서버·외부 네트워크는 쓰지 않고,
브라우저가 없으면 건너뛴다(advisor/test_js.py와 같은 방식).
"""

import html
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, tag

from advisor.test_js import BROWSER
from advisor.tests import ChatTestCase
from plants.models import Plant

STATIC = Path(settings.BASE_DIR) / "static"


def run_browser(page, size=(1280, 900), flags=()):
    tmp = tempfile.mkdtemp()
    try:
        path = Path(tmp) / "page.html"
        path.write_text(page, encoding="utf-8")
        cmd = [
            BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-background-networking", "--disable-component-update", "--disable-sync",
            f"--user-data-dir={Path(tmp) / 'profile'}", f"--window-size={size[0]},{size[1]}", *flags,
            "--virtual-time-budget=5000", "--dump-dom", path.as_uri(),
        ]
        out = subprocess.run(cmd, capture_output=True, timeout=90).stdout.decode("utf-8", "replace")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    m = re.search(r'<pre id="js-result">(.*?)</pre>', out, re.S)
    if m is None:
        raise AssertionError("브라우저에서 결과를 받지 못했어요.")
    return json.loads(html.unescape(m.group(1)))


def css(name):
    return (STATIC / "css" / name).read_text(encoding="utf-8")


def graph_data(metric, unit, values, thresholds=()):
    times = [f"2026-11-{19 + i // 24:02d}T{i % 24:02d}:00:00+09:00" for i in range(len(values))]
    return {
        "metric": metric, "label": metric, "unit": unit, "digits": 0, "range": "7d", "times": times,
        "series": [{"slot": "A", "label": "A", "color": "#2a78d6", "values": values}],
        "thresholds": [{"value": v, "label": "기준"} for v in thresholds],
        "condition_changed_at": None, "light_unit_changed_at": None, "calibration_changes": [],
    }


GRAPH_PROBE = """
<script>
window.fetch = function () { return Promise.resolve({ ok: true, json: function () { return Promise.resolve(DATA); } }); };
</script>
<script>%(js)s</script>
<script>
PlantGraph.create(document.querySelector("[data-graph]"), { height: 340 }).load({ metric: DATA.metric, range: "7d" }).then(function () {
  var svg = document.querySelector(".graph-svg");
  var ticks = Array.prototype.map.call(svg.querySelectorAll("text.tick-y"), function (t) {
    return { text: t.textContent, y: +t.getAttribute("y") };
  });
  var unit = svg.querySelector("text.graph-unit");
  var pre = document.createElement("pre");
  pre.id = "js-result";
  pre.textContent = JSON.stringify({ ticks: ticks, unit: unit.textContent, unitY: +unit.getAttribute("y"),
                                     height: +svg.getAttribute("height") });
  document.body.appendChild(pre);
});
</script>
"""


@tag("browser")
class GraphTicksBrowserTests(SimpleTestCase):
    def setUp(self):
        if BROWSER is None:
            self.skipTest("Chrome/Edge가 없어 브라우저 테스트를 건너뛰어요.")

    def render(self, data, size=(1280, 900)):
        js = (STATIC / "js" / "graph.js").read_text(encoding="utf-8")
        page = (
            "<!doctype html><html><head><meta charset='utf-8'><style>" + css("base.css") + css("components.css") + "</style></head>"
            "<body><div style='width:900px'><div data-graph data-url='/api/graph/'></div></div>"
            f"<script>var DATA = {json.dumps(data)};</script>" + GRAPH_PROBE % {"js": js} + "</body></html>"
        )
        return run_browser(page, size)

    def labels(self, result):
        # 아래(0)부터 위로
        return [t["text"] for t in sorted(result["ticks"], key=lambda t: -t["y"])]

    def test_light_ticks_are_round_numbers_with_commas(self):
        r = self.render(graph_data("light", "lux", [0, 5000, 22010, 300], thresholds=[8000]))
        self.assertEqual(self.labels(r), ["0", "5,000", "10,000", "15,000", "20,000", "25,000"])

    def test_moisture_and_temp_ticks(self):
        self.assertEqual(self.labels(self.render(graph_data("moisture", "%", [30, 60]))), ["0", "20", "40", "60", "80", "100"])
        self.assertEqual(self.labels(self.render(graph_data("temp", "°C", [16.6, 26.8]))), ["15", "20", "25", "30"])

    def test_unit_has_its_own_line_above_top_tick(self):
        r = self.render(graph_data("light", "lux", [0, 22010]))
        self.assertEqual(r["unit"], "lux")
        top = min(t["y"] for t in r["ticks"])
        self.assertLessEqual(r["unitY"], top - 14)  # 11px 글자가 겹치지 않을 만큼

    def test_height_fits_lcd_screen(self):
        self.assertEqual(self.render(graph_data("moisture", "%", [30, 60]), size=(1280, 900))["height"], 220)
        lcd = self.render(graph_data("moisture", "%", [30, 60]), size=(800, 480))["height"]
        self.assertLessEqual(lcd, 202)  # 480 × 0.42
        self.assertGreaterEqual(lcd, 180)


ANIM_PROBE = """
<script>
setTimeout(function () {
  var out = Array.prototype.map.call(document.querySelectorAll(".frame--live"), function (f) {
    var img = f.querySelector(".crop-img");
    var cs = img ? getComputedStyle(img) : null;
    return { cls: f.className, anim: cs ? cs.animationName : "", dur: cs ? cs.animationDuration : "",
             home: !!f.closest(".home-summary") };
  });
  var pre = document.createElement("pre");
  pre.id = "js-result";
  pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
}, 300);
</script>
"""


@tag("browser")
class CropAnimationBrowserTests(ChatTestCase):
    """홈 요약 카드: 건강 → 통통(crop-bob), 목마름 → crop-droop, 센서 연결 전 → 멈춤. LCD는 고른 화분 1개만 5초. 움직임 줄이기면 모두 멈춤."""

    def setUp(self):
        if BROWSER is None:
            self.skipTest("Chrome/Edge가 없어 브라우저 테스트를 건너뛰어요.")
        super().setUp()
        self.reading(moisture=50.0, light=9.0)  # A 토토: 건강
        thirsty = Plant.objects.create(owner=self.user, slot="B", name="토순", crop=self.tomato)
        self.reading(plant=thirsty, moisture=10.0, light=9.0)  # B: 목마름
        Plant.objects.create(owner=self.user, slot="C", name="토리", crop=self.tomato)  # C: 센서 연결 전

    def page(self, url):
        text = self.client.get(url).content.decode()

        def inline(m):
            return "<style>" + css(m.group(1)) + "</style>"

        text = re.sub(r'<link rel="stylesheet" href="/static/css/([a-z]+\.css)[^"]*">', inline, text)
        text = re.sub(r"<link\b[^>]*>", "", text)
        text = re.sub(r"<script\b[^>]*\bsrc=[^>]*></script>", "", text)
        return text.replace("</body>", ANIM_PROBE + "</body>")

    def home_frames(self, result):
        return {re.search(r"frame--(ok|thirsty|dark|sick|nodata)", r["cls"]).group(1): r for r in result if r["home"]}

    def test_web_animates_by_state(self):
        frames = self.home_frames(run_browser(self.page("/home/")))
        self.assertEqual(frames["ok"]["anim"], "crop-bob")
        self.assertEqual(frames["thirsty"]["anim"], "crop-droop")
        self.assertEqual(frames["nodata"]["anim"], "none")

    def test_lcd_animates_only_the_chosen_home_plant_slowly(self):
        result = run_browser(self.page("/home/?lcd=1"), size=(800, 480))
        moving = [r for r in result if r["anim"] != "none"]
        self.assertEqual(len(moving), 1, moving)
        self.assertTrue(moving[0]["home"])
        self.assertEqual(moving[0]["dur"], "5s")

    def test_reduced_motion_stops_everything(self):
        result = run_browser(self.page("/home/"), flags=["--force-prefers-reduced-motion"])
        self.assertTrue(result)
        self.assertTrue(all(r["anim"] == "none" for r in result), result)
