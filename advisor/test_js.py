"""홈 화면 대화 창 JS(static/js/advisor.js) 브라우저 테스트.

실제 홈 화면 HTML(테스트 DB로 그린 것)에 advisor.js를 넣고, fetch를 가짜로 바꾼 뒤 헤드리스 Chrome/Edge에서 동작을 확인한다.
서버·LLM·외부 네트워크를 쓰지 않는다(외부 CSS·스크립트 태그는 뺀다). 브라우저가 없으면 건너뛴다.
확인: 식물 상담소가 예전처럼 동작(화분 바꾸기·질문·추천 질문 바로 보내기·지우기) + 식물과 대화(카드로 화분 바꾸기,
추천 말은 입력칸에만, 답한 쪽 이름, 첫 인사, 남은 횟수) + 접힌 창 펼치기 + 답을 HTML로 해석하지 않음.
"""

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.test import override_settings, tag

from .test_talk import TALK_ON
from .tests import ChatTestCase

BROWSERS = [
    shutil.which("chrome"),
    shutil.which("google-chrome"),
    shutil.which("chromium"),
    shutil.which("msedge"),
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
]
BROWSER = next((b for b in BROWSERS if b and os.path.exists(b)), None)

STUBS = """
window.App = window.App || {};
window.App.csrfToken = function () { return "test-csrf"; };
window.__calls = [];
window.confirm = function () { return true; };
function pkFrom(url) { return Number(url.match(/plants\\/(\\d+)\\//)[1]); }
window.fetch = function (url, opts) {
  opts = opts || {};
  window.__calls.push({ url: url, method: opts.method || "GET", body: opts.body || null,
                        csrf: (opts.headers || {})["X-CSRFToken"] || null });
  var data;
  if (/\\/chat\\/history\\/$/.test(url)) {
    data = { plant: pkFrom(url), enabled: true, note: "", remaining: null, suggestions: ["왜 이런 상태예요?"],
             messages: [{ role: "user", content: "예전 질문", at: "1/1 10:00", is_error: false },
                        { role: "assistant", content: "예전 답", at: "1/1 10:01", is_error: false }] };
  } else if (/\\/talk\\/history\\/$/.test(url)) {
    data = { plant: pkFrom(url), enabled: true, note: "", remaining: 30, greeting: "바뀐 인사",
             suggestions: ["오늘 기분 어때?", "목말라?", "뭐 하고 있었어?"], messages: [] };
  } else if (/\\/clear\\/$/.test(url)) {
    data = { cleared: 2 };
  } else if (/\\/chat\\/$/.test(url)) {
    var q = JSON.parse(opts.body).question;
    data = { plant: pkFrom(url), remaining: null, question: { role: "user", content: q, at: "1/2 09:00" },
             answer: { role: "assistant", content: "상담 답", at: "1/2 09:00", is_error: false } };
  } else if (/\\/talk\\/$/.test(url)) {
    var t = JSON.parse(opts.body).question;
    data = { plant: pkFrom(url), remaining: 29, question: { role: "user", content: t, at: "1/2 09:01" },
             answer: { role: "assistant", content: "헤헤 반가워요~ <b>굵게</b>", at: "1/2 09:01", is_error: false } };
  } else {
    data = {};
  }
  return Promise.resolve({ ok: true, json: function () { return Promise.resolve(data); } });
};
"""

SCENARIO = """
(function () {
  var results = [];
  var calls = window.__calls;
  function check(name, ok, detail) { results.push({ name: name, ok: !!ok, detail: detail || "" }); }
  function tick() { return new Promise(function (r) { setTimeout(r, 50); }); }
  function last() { return calls[calls.length - 1] || {}; }
  function checkedOf(list) { return Array.prototype.filter.call(list, function (r) { return r.checked; })[0]; }

  async function run() {
    var counsel = document.getElementById("plant-counsel");
    var talkWin = document.getElementById("plant-talk");

    // 접힌 창
    check("상담소는 처음에 접혀 있음", counsel.tagName === "DETAILS" && !counsel.open);
    document.querySelector("a[data-open-fold]").click();
    check("바로가기 링크로 펼침", counsel.open);

    // ── 식물 상담소(예전 동작 그대로) ──
    var cr = counsel.querySelectorAll(".counsel-plants input");
    var clog = counsel.querySelector("[data-chat-log]");
    cr[1].click(); await tick();
    check("상담소 화분 바꾸면 기록 요청", last().url === cr[1].getAttribute("data-history-url") && last().method === "GET", last().url);
    check("상담소 기록 그림(답한 쪽 AI)", clog.children.length === 2 &&
          clog.children[1].querySelector(".chat-msg__who").textContent.indexOf("AI") === 0);
    var cin = counsel.querySelector("[data-chat-input]");
    cin.value = "물은 언제 줘요?";
    counsel.querySelector("[data-chat-form]").requestSubmit(); await tick();
    check("상담소 질문 POST", last().url === cr[1].getAttribute("data-ask-url") && last().method === "POST" &&
          JSON.parse(last().body).question === "물은 언제 줘요?" && last().csrf === "test-csrf", last().url);
    check("상담소 답 말풍선", clog.lastElementChild.textContent.indexOf("상담 답") >= 0 &&
          clog.lastElementChild.querySelector(".chat-msg__who").textContent.indexOf("AI") === 0);
    check("상담소 입력칸 비움", cin.value === "");
    var n = calls.length;
    counsel.querySelector("[data-chat-suggest]").click(); await tick();
    check("상담소 추천 질문은 바로 보냄", calls.length === n + 1 && calls[n].url === cr[1].getAttribute("data-ask-url"));
    counsel.querySelector("[data-chat-clear]").click(); await tick();
    check("상담소 대화 지우기", last().url === cr[1].getAttribute("data-clear-url") && clog.children.length === 0);
    var counselPick = checkedOf(cr).value;

    // ── 식물과 대화 ──
    var tr = document.querySelectorAll(".summary-char__pick input");
    var tlog = talkWin.querySelector("[data-chat-log]");
    var chips = talkWin.querySelector("[data-chat-suggestions]");
    var greet = talkWin.querySelector("[data-chat-empty]");
    var tin = talkWin.querySelector("[data-chat-input]");
    check("첫 인사 보임", !greet.hidden && greet.textContent.indexOf("주인님") >= 0, greet.textContent);
    check("추천 말 3개 보임", !chips.hidden && chips.querySelectorAll("[data-chat-suggest]").length === 3);
    n = calls.length;
    chips.querySelectorAll("[data-chat-suggest]")[1].click(); await tick();
    check("추천 말은 입력칸에만 채움(호출 없음)", tin.value === "목말라?" && calls.length === n, tin.value);
    var talkPick = checkedOf(tr);
    talkWin.querySelector("[data-chat-form]").requestSubmit(); await tick();
    check("고른 화분으로 말 보냄", last().url === talkPick.getAttribute("data-ask-url") && JSON.parse(last().body).question === "목말라?", last().url);
    var bubble = tlog.lastElementChild;
    check("답한 쪽 이름 = 화분 이름", bubble.querySelector(".chat-msg__who").textContent.indexOf(talkPick.getAttribute("data-speaker")) === 0,
          bubble.querySelector(".chat-msg__who").textContent);
    check("답은 글자로만(HTML 해석 안 함)", bubble.querySelector("b") === null && bubble.textContent.indexOf("<b>굵게</b>") >= 0);
    check("대화가 생기면 첫 인사·추천 말 숨김", chips.hidden && greet.hidden);
    check("남은 대화 표시", talkWin.querySelector("[data-chat-remaining]").textContent === "오늘 남은 대화 29회");
    var other = Array.prototype.filter.call(tr, function (r) { return !r.checked; })[0];
    other.closest("label").click(); await tick();
    check("카드를 누르면 대화 화분이 바뀌고 기록 요청", other.checked && last().url === other.getAttribute("data-history-url"), last().url);
    check("대화 상대 이름 바뀜", talkWin.querySelector("[data-chat-speaker-name]").textContent === other.getAttribute("data-speaker"));
    check("첫 인사는 서버 문장으로", greet.textContent.indexOf("바뀐 인사") >= 0 && !greet.hidden && !chips.hidden, greet.textContent);
    check("상담소 화분 선택은 그대로", checkedOf(cr).value === counselPick);
    tin.value = "";
    talkWin.querySelector("[data-chat-form]").requestSubmit(); await tick();
    check("빈 말 안내", talkWin.querySelector("[data-chat-error]").textContent === "말을 적어 주세요.");
  }

  function done() {
    var pre = document.createElement("pre");
    pre.id = "js-result";
    pre.textContent = JSON.stringify(results);
    document.body.appendChild(pre);
  }
  run().catch(function (e) { results.push({ name: "예외", ok: false, detail: String(e && e.stack || e) }); }).then(done);
})();
"""


@tag("browser")
@override_settings(**TALK_ON)
class AdvisorJsBrowserTests(ChatTestCase):
    def setUp(self):
        if BROWSER is None:
            self.skipTest("Chrome/Edge가 없어 브라우저 테스트를 건너뛰어요.")
        super().setUp()
        self.plant.__class__.objects.create(owner=self.user, slot="B", name="토순", crop=self.tomato)
        self.reading()

    def page(self):
        text = self.client.get("/home/").content.decode()
        text = re.sub(r"<link\b[^>]*>", "", text)  # 외부 글꼴·CSS 요청 없음
        text = re.sub(r"<script\b[^>]*\bsrc=[^>]*></script>", "", text)
        js = (Path(settings.BASE_DIR) / "static" / "js" / "advisor.js").read_text(encoding="utf-8")
        scripts = f"<script>{STUBS}</script>\n<script>{js}</script>\n<script>{SCENARIO}</script>\n"
        return text.replace("</body>", scripts + "</body>")

    def run_browser(self, page):
        tmp = tempfile.mkdtemp()
        try:
            path = Path(tmp) / "home.html"
            path.write_text(page, encoding="utf-8")
            cmd = [
                BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                "--disable-extensions", "--disable-background-networking", "--disable-component-update", "--disable-sync",
                f"--user-data-dir={Path(tmp) / 'profile'}", "--virtual-time-budget=15000", "--dump-dom", path.as_uri(),
            ]
            out = subprocess.run(cmd, capture_output=True, timeout=90).stdout.decode("utf-8", "replace")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        m = re.search(r'<pre id="js-result">(.*?)</pre>', out, re.S)
        self.assertIsNotNone(m, "브라우저에서 결과를 받지 못했어요.")
        return json.loads(html.unescape(m.group(1)))

    def test_counsel_and_talk_widgets(self):
        results = self.run_browser(self.page())
        failed = [r for r in results if not r["ok"]]
        self.assertEqual(failed, [], json.dumps(failed, ensure_ascii=False))
        self.assertGreaterEqual(len(results), 20)
