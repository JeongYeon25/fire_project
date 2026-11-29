/* 홈 화면 대화 창: 식물 상담소(관리 조언)와 식물과 대화(식물 말투 놀이). 같은 코드로 [data-chat] 창마다 따로 동작한다.
   - 화분을 고르면 그 화분의 대화를 불러온다(GET data-history-url). 화분 선택 radio는 창의 data-radios 선택자로 찾는다
     (상담소: 창 안의 화분 줄 / 식물과 대화: '오늘의 요약' 카드).
   - 질문은 보낼 때의 화분에 묶는다. 답이 왔을 때 다른 화분을 보고 있으면 화면에 붙이지 않는다
     (서버에는 그 화분 대화로 저장돼 있어서, 돌아가면 기록에 보인다).
   - 마지막으로 고른 화분은 이 브라우저에만 기억한다(localStorage, DB 변경 없음). 주소의 ?ask= / ?talk=가 있으면 그게 먼저다.
   - 추천 칩: 상담소는 누르면 바로 보내고, data-suggest-fill 창(식물과 대화)은 입력칸에만 채운다(AI 호출 없음). 대화가 비었을 때만 보인다.
   - 답한 쪽 이름: 고른 radio의 data-speaker(식물 이름), 없으면 "AI".
   - 답변은 HTML로 해석하지 않는다 — 모든 글은 textContent로만 넣는다(HTML 문자열 삽입 금지).
   - 접힌 창(details.win-fold): 주소 끝이 그 창 id이거나 data-open-fold 링크를 누르면 펼친다.
   - 사진(상담소만, [data-chat-photo-input]): 질문 하나에 1장. 고르면 미리보기(이 브라우저 안 주소), 보낼 때만 multipart로 보낸다.
     사진만 보내도 된다(서버가 기본 질문을 붙임). 기록의 사진은 서버의 사진 주소(주인만)로 <img>를 만든다. */
(function () {
  "use strict";

  var MAX_SHOWN = 10;

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  function request(url, method, payload) {
    var opts = { method: method, credentials: "same-origin", headers: { Accept: "application/json" } };
    if (method === "POST") {
      opts.headers["X-CSRFToken"] = window.App.csrfToken();
      if (typeof FormData !== "undefined" && payload instanceof FormData) {
        opts.body = payload; // 사진 질문: Content-Type(경계 포함)은 브라우저가 정한다
      } else {
        opts.headers["Content-Type"] = "application/json";
        opts.body = JSON.stringify(payload || {});
      }
    }
    return fetch(url, opts).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) { return { ok: res.ok, data: data }; });
    });
  }

  // ── 접힌 창 펼치기 ──
  function openFold(id) {
    if (!id) return;
    var target = document.getElementById(id);
    if (target && target.tagName === "DETAILS" && !target.open) target.open = true;
  }
  openFold(window.location.hash.slice(1));
  window.addEventListener("hashchange", function () { openFold(window.location.hash.slice(1)); });
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest("a[data-open-fold]");
    if (a) openFold((a.getAttribute("href") || "").replace(/^#/, ""));
  });

  function setup(root) {
    var selector = root.getAttribute("data-radios") || 'input[name="counsel-plant"]';
    var radios = Array.prototype.slice.call(document.querySelectorAll(selector));
    if (!radios.length) return;
    var log = root.querySelector("[data-chat-log]");
    var form = root.querySelector("[data-chat-form]");
    var input = root.querySelector("[data-chat-input]");
    var send = root.querySelector("[data-chat-send]");
    var count = root.querySelector("[data-chat-count]");
    var error = root.querySelector("[data-chat-error]");
    var empty = root.querySelector("[data-chat-empty]");
    var tools = root.querySelector("[data-chat-tools]");
    var remaining = root.querySelector("[data-chat-remaining]");
    var note = root.querySelector("[data-chat-note]");
    var suggestBox = root.querySelector("[data-chat-suggestions]");
    var speakerName = root.querySelector("[data-chat-speaker-name]");
    var face = root.querySelector("[data-chat-face]");
    var greetingText = root.querySelector("[data-chat-greeting]");
    var greetingWho = root.querySelector("[data-chat-greeting-who]");
    var storeKey = root.getAttribute("data-store-key");
    var fillOnly = root.hasAttribute("data-suggest-fill");
    var word = root.getAttribute("data-word") || "질문";
    var remainingLabel = root.getAttribute("data-remaining-label") || "오늘 남은 질문";
    var clearConfirm = root.getAttribute("data-clear-confirm") || "이 화분과 나눈 상담소 대화를 모두 지울까요? 지운 대화는 되돌릴 수 없어요.";
    var max = parseInt(input.getAttribute("maxlength"), 10);
    var photoInput = root.querySelector("[data-chat-photo-input]");
    var photoPreview = root.querySelector("[data-chat-photo-preview]");
    var photoImg = root.querySelector("[data-chat-photo-img]");
    var photoRemaining = root.querySelector("[data-chat-photo-remaining]");
    var photoMaxMb = parseInt(root.getAttribute("data-photo-max-mb") || "5", 10);
    var photoCount = parseInt(root.getAttribute("data-photo-count") || "0", 10);
    var previewUrl = null;

    var pending = {};      // 화분 pk → 보내는 중
    var historySeq = 0;    // 늦게 온 이전 기록 응답을 버리기 위한 번호

    function current() {
      var r = radios.filter(function (x) { return x.checked; })[0];
      return r || radios[0];
    }
    function currentPk() { return current().value; }
    function speaker(radio) { return (radio && radio.getAttribute("data-speaker")) || "AI"; }

    function photoLink(url) {
      var a = el("a", "chat-msg__photo");
      a.href = url;
      a.target = "_blank";
      a.rel = "noopener";
      var img = el("img");
      img.src = url;
      img.alt = "질문에 붙인 사진";
      a.appendChild(img);
      return a;
    }

    function bubble(role, text, at, isError, who, photo) {
      var li = el("li", "chat-msg chat-msg--" + role + (isError ? " chat-msg--error" : ""));
      li.appendChild(el("span", "chat-msg__who", (role === "user" ? "나" : who || speaker(current())) + (at ? " · " + at : "")));
      if (photo) li.appendChild(photoLink(photo));
      li.appendChild(el("p", "chat-msg__text", text));
      return li;
    }

    // ── 사진 고르기 ──
    function chosenPhoto() { return photoInput && photoInput.files && photoInput.files[0] ? photoInput.files[0] : null; }
    function clearPhoto() {
      if (!photoInput) return;
      photoInput.value = "";
      if (previewUrl && window.URL && URL.revokeObjectURL) URL.revokeObjectURL(previewUrl);
      previewUrl = null;
      if (photoImg) photoImg.removeAttribute("src");
      if (photoPreview) photoPreview.hidden = true;
    }
    function showPhotoRemaining(n) {
      if (!photoRemaining || n === undefined) return;
      photoRemaining.hidden = n == null;
      if (n != null) photoRemaining.textContent = "오늘 남은 사진 질문 " + n + "회";
    }
    if (photoInput) {
      photoInput.addEventListener("change", function () {
        var file = chosenPhoto();
        error.textContent = "";
        if (!file) { clearPhoto(); return; }
        if (file.size > photoMaxMb * 1024 * 1024) {
          clearPhoto();
          error.textContent = "사진은 " + photoMaxMb + "MB 이하만 올릴 수 있어요.";
          return;
        }
        if (previewUrl && URL.revokeObjectURL) URL.revokeObjectURL(previewUrl);
        previewUrl = window.URL && URL.createObjectURL ? URL.createObjectURL(file) : null;
        if (photoImg && previewUrl) photoImg.src = previewUrl;
        if (photoPreview) photoPreview.hidden = false;
      });
      root.querySelector("[data-chat-photo-remove]").addEventListener("click", function () {
        clearPhoto();
        photoInput.focus();
      });
    }

    function loadingBubble() {
      var li = el("li", "chat-msg chat-msg--assistant chat-msg--loading");
      li.setAttribute("data-chat-loading", "");
      li.appendChild(el("span", "chat-msg__who", speaker(current())));
      var p = el("p", "chat-msg__text chat-dots", "생각하는 중");
      p.appendChild(el("span", "chat-dots__anim", ""));
      li.appendChild(p);
      return li;
    }

    function save(pk) {
      try { window.localStorage.setItem(storeKey, pk); } catch (e) { /* 저장소를 못 쓰면 기억하지 않는다 */ }
    }
    function saved() {
      try { return window.localStorage.getItem(storeKey); } catch (e) { return null; }
    }

    function updateCount() { count.textContent = input.value.length + "/" + max; }
    function updateBusy() {
      var busy = !!pending[currentPk()];
      send.disabled = busy;
      root.querySelectorAll("[data-chat-suggest]").forEach(function (b) { b.disabled = busy; });
    }
    function showRemaining(n) {
      if (!remaining) return;
      remaining.hidden = n == null;
      if (n != null) remaining.textContent = remainingLabel + " " + n + "회";
    }
    function trim() { while (log.children.length > MAX_SHOWN) log.removeChild(log.firstElementChild); }
    function refreshEmpty() {
      var has = log.children.length > 0;
      empty.hidden = has;
      tools.hidden = !has;
      root.querySelectorAll("p[data-talk-diary]").forEach(function (p) { p.hidden = !has; });
      if (fillOnly) suggestBox.hidden = has; // 식물과 대화: 추천 말은 대화가 비었을 때만
    }

    function renderSuggestions(list) {
      while (suggestBox.firstChild) suggestBox.removeChild(suggestBox.firstChild);
      (list || []).forEach(function (q) {
        var b = el("button", "chip", q);
        b.type = "button";
        b.setAttribute("data-chat-suggest", "");
        suggestBox.appendChild(b);
      });
    }

    function showSpeaker(radio) {
      if (speakerName) speakerName.textContent = speaker(radio);
      if (greetingWho) greetingWho.textContent = speaker(radio);
      if (face) {
        // 고른 카드의 그림을 복제해 넣는다(HTML 문자열을 쓰지 않음)
        var label = radio.closest("label");
        var art = label && label.querySelector(".crop-img, svg");
        while (face.firstChild) face.removeChild(face.firstChild);
        if (art) face.appendChild(art.cloneNode(true));
        face.classList.toggle("is-waiting", radio.hasAttribute("data-waiting"));
      }
    }

    function render(data) {
      while (log.firstChild) log.removeChild(log.firstChild);
      (data.messages || []).forEach(function (m) { log.appendChild(bubble(m.role, m.content, m.at, m.is_error, null, m.photo)); });
      if (data.photo_count != null) photoCount = data.photo_count;
      showPhotoRemaining(data.photo_remaining);
      if (pending[String(data.plant)]) log.appendChild(loadingBubble());
      note.textContent = data.note || "";
      note.hidden = !data.note;
      if (greetingText && data.greeting != null) greetingText.textContent = data.greeting; // 식물과 대화 첫 인사(규칙 문장)
      renderSuggestions(data.suggestions);
      showRemaining(data.remaining);
      refreshEmpty();
      updateBusy();
      log.scrollTop = log.scrollHeight;
    }

    function select(radio) {
      radio.checked = true;
      save(radio.value);
      // 대화 일기 버튼(식물과 대화 창)은 지금 고른 화분으로 보낸다
      root.querySelectorAll("[data-chat-plant-field]").forEach(function (f) { f.value = radio.value; });
      showSpeaker(radio);
      error.textContent = "";
      var seq = ++historySeq;
      var pk = radio.value;
      log.setAttribute("aria-busy", "true");
      request(radio.getAttribute("data-history-url"), "GET").then(function (res) {
        if (seq !== historySeq || currentPk() !== pk) return; // 그 사이 다른 화분을 골랐다
        log.removeAttribute("aria-busy");
        if (!res.ok) { error.textContent = "대화를 불러오지 못했어요. 잠시 후 다시 해 주세요."; return; }
        render(res.data);
      }).catch(function () {
        if (seq === historySeq) error.textContent = "대화를 불러오지 못했어요. 잠시 후 다시 해 주세요.";
      });
    }

    radios.forEach(function (r) {
      r.addEventListener("change", function () { if (r.checked) select(r); });
    });

    // 처음 고를 화분: 주소의 ?ask= / ?talk=가 있으면 서버가 고른 것, 없으면 이 브라우저에 기억한 화분(내 화분일 때만)
    if (!root.getAttribute("data-from-url")) {
      var remembered = saved();
      var match = radios.filter(function (r) { return r.value === remembered; })[0];
      if (match && !match.checked) select(match);
    } else {
      save(currentPk());
    }

    input.addEventListener("input", updateCount);
    updateCount();
    refreshEmpty();

    // 모바일: 키보드가 올라와도 입력창이 보이게
    function keepInputVisible() { input.scrollIntoView({ block: "center", behavior: "smooth" }); }
    input.addEventListener("focus", function () { setTimeout(keepInputVisible, 300); });
    if (window.visualViewport) {
      window.visualViewport.addEventListener("resize", function () {
        if (document.activeElement === input) keepInputVisible();
      });
    }

    suggestBox.addEventListener("click", function (e) {
      var b = e.target.closest("[data-chat-suggest]");
      if (!b || b.disabled) return;
      input.value = b.textContent;
      updateCount();
      if (fillOnly) { input.focus(); return; } // 입력칸에만 채운다(보내기는 사용자가)
      if (form.requestSubmit) form.requestSubmit();
      else form.dispatchEvent(new Event("submit", { cancelable: true }));
    });

    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var radio = current();
      var pk = radio.value; // 이 질문은 보낼 때의 화분에 묶는다
      var who = speaker(radio);
      if (pending[pk]) return;
      var text = input.value.trim();
      var file = chosenPhoto();
      error.textContent = "";
      if (!text && !file) { error.textContent = word + "을 적어 주세요."; input.focus(); return; }
      if (text.length > max) { error.textContent = word + "은 " + max + "자까지 적을 수 있어요."; return; }
      var payload = { question: text };
      if (file) {
        payload = new FormData();
        payload.append("question", text);
        payload.append("photo", file);
      }

      var mine = bubble("user", text || "사진을 보냈어요", "", false, null, file ? previewUrl : null);
      var loading = loadingBubble();
      log.appendChild(mine);
      log.appendChild(loading);
      refreshEmpty();
      pending[pk] = true;
      updateBusy();
      log.scrollTop = log.scrollHeight;

      request(radio.getAttribute("data-ask-url"), "POST", payload)
        .then(function (res) {
          var here = currentPk() === pk;
          if (loading.parentNode) loading.parentNode.removeChild(loading);
          if (!res.ok) {
            if (mine.parentNode) mine.parentNode.removeChild(mine);
            if (here) {
              error.textContent = res.data.error || word + "을 보내지 못했어요. 잠시 후 다시 해 주세요.";
              showRemaining(res.data.remaining);
              showPhotoRemaining(res.data.photo_remaining);
              refreshEmpty();
            }
            return;
          }
          showRemaining(res.data.remaining);
          showPhotoRemaining(res.data.photo_remaining);
          if (here && String(res.data.plant) === pk && res.data.photo_count != null) photoCount = res.data.photo_count;
          if (file) clearPhoto(); // 보낸 사진은 서버 기록으로 바뀐다
          if (!here || String(res.data.plant) !== pk) return; // 다른 화분을 보고 있으면 붙이지 않는다
          if (mine.parentNode) {
            // 서버 기록으로 바꿔 그린다(사진만 보냈으면 서버가 붙인 기본 질문, 사진은 서버 주소)
            var q = res.data.question;
            mine.parentNode.replaceChild(bubble("user", q.content, q.at, false, null, q.photo), mine);
          } else {
            // 기다리는 동안 화분을 바꿨다 돌아와 기록을 다시 그렸으면 질문은 이미 기록에 있다
            var stale = log.querySelector("[data-chat-loading]");
            if (stale) log.removeChild(stale);
          }
          var a = res.data.answer;
          log.appendChild(bubble("assistant", a.content, a.at, a.is_error, who));
          input.value = "";
          updateCount();
          trim();
          refreshEmpty();
        })
        .catch(function () {
          if (loading.parentNode) loading.parentNode.removeChild(loading);
          if (mine.parentNode) mine.parentNode.removeChild(mine);
          if (currentPk() === pk) error.textContent = "연결이 끊겼어요. 잠시 후 다시 해 주세요.";
          refreshEmpty();
        })
        .then(function () {
          delete pending[pk];
          if (currentPk() === pk) {
            var stale = log.querySelector("[data-chat-loading]");
            if (stale) log.removeChild(stale);
          }
          updateBusy();
          log.scrollTop = log.scrollHeight;
        });
    });

    root.querySelector("[data-chat-clear]").addEventListener("click", function () {
      var radio = current();
      var pk = radio.value;
      var confirmText = clearConfirm;
      if (photoInput && photoCount > 0) confirmText += " 이 화분의 상담소 사진 " + photoCount + "장도 사진첩에서 함께 지워져요.";
      if (!window.confirm(confirmText)) return;
      request(radio.getAttribute("data-clear-url"), "POST").then(function (res) {
        if (currentPk() !== pk) return;
        if (!res.ok) { error.textContent = "대화를 지우지 못했어요. 잠시 후 다시 해 주세요."; return; }
        while (log.firstChild) log.removeChild(log.firstChild);
        photoCount = 0;
        refreshEmpty();
      });
    });
  }

  document.querySelectorAll("[data-chat]").forEach(setup);
})();
