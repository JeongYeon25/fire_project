"""식물 상담소 사진 붙이기 JS(static/js/advisor.js) 브라우저 테스트. fetch는 가짜, 서버·LLM·네트워크 없음. 브라우저가 없으면 건너뛴다.
확인: 사진 고르기·미리보기·빼기, 5MB 넘는 사진 안내, 사진만 보내기(multipart, CSRF 헤더, Content-Type은 브라우저가),
서버 기록으로 말풍선 바꾸기(사진은 서버 주소), 남은 사진 질문, 기록의 사진, 지우기 확인 창의 사진 장수, 식물과 대화 창은 그대로."""

import json
import re
from pathlib import Path

from django.conf import settings
from django.test import override_settings, tag

from .test_counsel_photo import PHOTO_ON
from . import test_js
from .test_talk import TALK_ON

STUBS = """
window.App = window.App || {};
window.App.csrfToken = function () { return "test-csrf"; };
window.__calls = [];
window.__confirms = [];
window.confirm = function (text) { window.__confirms.push(text); return true; };
function pkFrom(url) { return Number(url.match(/plants\\/(\\d+)\\//)[1]); }
window.fetch = function (url, opts) {
  opts = opts || {};
  var isForm = opts.body instanceof FormData;
  var call = { url: url, method: opts.method || "GET", form: isForm,
               csrf: (opts.headers || {})["X-CSRFToken"] || null,
               contentType: (opts.headers || {})["Content-Type"] || null };
  if (isForm) {
    call.question = opts.body.get("question");
    var f = opts.body.get("photo");
    call.photoName = f && f.name;
  } else if (opts.body) {
    call.question = JSON.parse(opts.body).question;
  }
  window.__calls.push(call);
  var data;
  if (/\\/chat\\/history\\/$/.test(url)) {
    data = { plant: pkFrom(url), enabled: true, note: "", remaining: 30, photo_remaining: 5, photo_count: 1,
             suggestions: ["왜 이런 상태예요?"],
             messages: [{ role: "user", content: "예전 사진 질문", at: "1/1 10:00", is_error: false, photo: "/photos/55/file/" },
                        { role: "assistant", content: "예전 답", at: "1/1 10:01", is_error: false }] };
  } else if (/\\/clear\\/$/.test(url)) {
    data = { cleared: 4, photos: 2 };
  } else if (/\\/chat\\/$/.test(url)) {
    data = { plant: pkFrom(url), remaining: 30, photo_remaining: 3, photo_count: 2,
             question: { role: "user", content: isForm && !call.question ? "이 사진을 보고 지금 상태를 알려 주세요." : call.question,
                         at: "1/2 09:00", photo: isForm ? "/photos/77/file/" : undefined },
             answer: { role: "assistant", content: "사진에서는 잎이 처져 보여요.", at: "1/2 09:00", is_error: false } };
  } else {
    data = { plant: pkFrom(url), enabled: true, messages: [], suggestions: [], remaining: 30, greeting: "안녕" };
  }
  return Promise.resolve({ ok: true, json: function () { return Promise.resolve(data); } });
};
"""

SCENARIO = """
(function () {
  var results = [];
  var calls = window.__calls;
  function check(name, ok, detail) { results.push({ name: name, ok: !!ok, detail: detail || "" }); }
  function tick() { return new Promise(function (r) { setTimeout(r, 60); }); }
  function last() { return calls[calls.length - 1] || {}; }
  function pick(input, size, name) {
    var dt = new DataTransfer();
    dt.items.add(new File([new Uint8Array(size)], name || "leaf.jpg", { type: "image/jpeg" }));
    input.files = dt.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  async function run() {
    var counsel = document.getElementById("plant-counsel");
    counsel.open = true;
    var talkWin = document.getElementById("plant-talk");
    var photoInput = counsel.querySelector("[data-chat-photo-input]");
    var preview = counsel.querySelector("[data-chat-photo-preview]");
    var err = counsel.querySelector("[data-chat-error]");
    var clog = counsel.querySelector("[data-chat-log]");
    var cin = counsel.querySelector("[data-chat-input]");
    var form = counsel.querySelector("[data-chat-form]");
    check("사진 버튼 있음", !!photoInput && preview.hidden);
    check("식물과 대화 창에는 사진 버튼 없음", !talkWin.querySelector("[data-chat-photo-input]"));

    pick(photoInput, 6 * 1024 * 1024, "big.jpg"); await tick();
    check("5MB 넘는 사진 안내", err.textContent === "사진은 5MB 이하만 올릴 수 있어요." && preview.hidden && photoInput.files.length === 0, err.textContent);

    pick(photoInput, 2048); await tick();
    check("고른 사진 미리보기", !preview.hidden && /^blob:/.test(counsel.querySelector("[data-chat-photo-img]").src) && err.textContent === "");
    counsel.querySelector("[data-chat-photo-remove]").click(); await tick();
    check("빼기", preview.hidden && photoInput.files.length === 0);

    pick(photoInput, 2048, "leaf.jpg"); await tick();
    cin.value = "";
    var n = calls.length;
    form.requestSubmit(); await tick();
    var c = last();
    check("사진만 보내기 = multipart", calls.length === n + 1 && c.form && c.question === "" && c.photoName === "leaf.jpg", JSON.stringify(c));
    check("CSRF 헤더, Content-Type은 브라우저가", c.csrf === "test-csrf" && c.contentType === null, JSON.stringify(c));
    var mine = clog.children[clog.children.length - 2];
    var img = mine && mine.querySelector(".chat-msg__photo img");
    check("질문 말풍선에 서버 사진", !!img && /\\/photos\\/77\\/file\\/$/.test(img.src), img && img.src);
    check("질문 말풍선 글 = 서버 기본 질문", mine.querySelector(".chat-msg__text").textContent === "이 사진을 보고 지금 상태를 알려 주세요.");
    check("답 말풍선", clog.lastElementChild.textContent.indexOf("사진에서는 잎이 처져 보여요.") >= 0 && !clog.lastElementChild.querySelector("img"));
    check("보낸 뒤 사진 비움", preview.hidden && photoInput.files.length === 0);
    check("남은 사진 질문", counsel.querySelector("[data-chat-photo-remaining]").textContent === "오늘 남은 사진 질문 3회");

    cin.value = "물은요?";
    form.requestSubmit(); await tick();
    check("사진 없으면 JSON 그대로", !last().form && last().contentType === "application/json" && last().question === "물은요?");

    var radios = counsel.querySelectorAll(".counsel-plants input");
    radios[1].click(); await tick();
    var hist = clog.firstElementChild.querySelector(".chat-msg__photo img");
    check("기록의 사진", !!hist && /\\/photos\\/55\\/file\\/$/.test(hist.src));
    counsel.querySelector("[data-chat-clear]").click(); await tick();
    var asked = window.__confirms[window.__confirms.length - 1] || "";
    check("지우기 확인 창에 사진 장수", asked.indexOf("상담소 사진 1장도 사진첩에서 함께 지워져요.") >= 0, asked);
    check("지운 뒤 비움", clog.children.length === 0);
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
@override_settings(**TALK_ON, **{k: v for k, v in PHOTO_ON.items() if k != "MEDIA_ROOT"})
class CounselPhotoJsBrowserTests(test_js.AdvisorJsBrowserTests):
    def page(self):
        text = self.client.get("/home/").content.decode()
        text = re.sub(r"<link\b[^>]*>", "", text)
        text = re.sub(r"<script\b[^>]*\bsrc=[^>]*></script>", "", text)
        js = (Path(settings.BASE_DIR) / "static" / "js" / "advisor.js").read_text(encoding="utf-8")
        scripts = f"<script>{STUBS}</script>\n<script>{js}</script>\n<script>{SCENARIO}</script>\n"
        return text.replace("</body>", scripts + "</body>")

    def test_counsel_and_talk_widgets(self):  # 부모 시나리오는 test_js.py에서 돌린다
        self.skipTest("test_js.py에서 확인")

    def test_photo_picker(self):
        if test_js.BROWSER is None:
            self.skipTest("Chrome/Edge가 없어 브라우저 테스트를 건너뛰어요.")
        results = self.run_browser(self.page())
        failed = [r for r in results if not r["ok"]]
        self.assertEqual(failed, [], json.dumps(failed, ensure_ascii=False))
        self.assertGreaterEqual(len(results), 14)
