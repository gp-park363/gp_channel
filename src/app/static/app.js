(function () {
  const toast = document.getElementById("toast");
  let timer;

  function showToast(text) {
    // 팝업이 열려 있으면 그 위에 보이도록 팝업 안으로 옮긴다.
    const host = document.querySelector("dialog[open]:not(.confirm-modal)") || document.body;
    if (toast.parentElement !== host) host.append(toast);
    toast.textContent = text;
    toast.hidden = false;
    clearTimeout(timer);
    timer = setTimeout(() => { toast.hidden = true; }, 4000);
  }

  // 확인 팝업. 브라우저 기본 확인창 대신 앱 화면 안에 띄운다. 확인을 누르면 true다.
  const confirmModal = document.getElementById("confirm-modal");
  let confirmDone = null;

  function askConfirm(text) {
    if (!confirmModal) return Promise.resolve(window.confirm(text));
    if (confirmDone) confirmDone(false);
    const ok = confirmModal.querySelector("button[value=ok]");
    confirmModal.querySelector("#confirm-text").textContent = text;
    // 되돌릴 수 없는 일은 확인 버튼을 빨갛게 보여 준다.
    const danger = /삭제|폐기|회수|되돌릴 수 없|취소할 수 없/.test(text);
    ok.classList.toggle("danger", danger);
    ok.classList.toggle("primary", !danger);
    confirmModal.returnValue = "";
    return new Promise((resolve) => {
      confirmDone = (value) => {
        confirmDone = null;
        resolve(value);
      };
      confirmModal.showModal();
      ok.focus();
    });
  }

  if (confirmModal) {
    // Esc, 바깥 누르기, 취소 버튼은 모두 취소다.
    confirmModal.addEventListener("close", () => {
      if (confirmDone) confirmDone(confirmModal.returnValue === "ok");
    });
    confirmModal.addEventListener("click", (event) => {
      if (event.target === confirmModal) confirmModal.close("cancel");
    });
  }

  // 쓰레드 창(채널 쓰레드, 메일 창)에 쓰던 답글·회신이나 고른 첨부가 있는지
  function threadDraft() {
    const pane = document.getElementById("thread");
    if (!pane) return false;
    // 고치기 칸처럼 원래 내용이 채워진 칸은 바꾼 경우만 쓰던 글로 본다.
    return [...pane.querySelectorAll("textarea")].some((box) => box.value.trim() && box.value !== box.defaultValue)
      || [...pane.querySelectorAll(".file-names")].some((names) => names.textContent.trim());
  }

  // 쓰던 글이 있으면 창을 닫거나 바꾸기 전에 묻는다. 넘어가도 되면 true다.
  function leaveThreadDraft() {
    if (!threadDraft()) return Promise.resolve(true);
    return askConfirm("쓰레드 창에 쓰던 글이 있습니다. 닫으면 쓰던 글이 사라집니다. 그래도 넘어갈까요?");
  }

  // 쓰레드 창을 다른 내용으로 바꾸는 요청(다른 글·메일 열기 등)은 쓰던 글이 있으면 먼저 묻는다.
  document.body.addEventListener("htmx:confirm", (event) => {
    const { verb, target, question } = event.detail;
    if (question || verb !== "get" || !target || target.id !== "thread" || !threadDraft()) return;
    event.preventDefault();
    leaveThreadDraft().then((ok) => {
      if (ok) event.detail.issueRequest(true);
    });
  });

  // 쓰던 글이 있는 채로 다른 화면으로 옮기거나 창을 닫으면 브라우저가 묻는다.
  // 서버가 저장 뒤 다른 화면으로 보내는 응답(HX-Redirect)은 묻지 않는다.
  let redirecting = false;
  document.body.addEventListener("htmx:beforeOnLoad", (event) => {
    if (event.detail.xhr.getResponseHeader("HX-Redirect")) redirecting = true;
  });
  window.addEventListener("beforeunload", (event) => {
    if (!redirecting && threadDraft()) event.preventDefault();
  });

  // hx-confirm 문구가 있는 요청은 팝업에서 확인한 뒤에 보낸다.
  document.body.addEventListener("htmx:confirm", (event) => {
    if (!event.detail.question) return;
    event.preventDefault();
    askConfirm(event.detail.question).then((ok) => {
      if (ok) event.detail.issueRequest(true);
    });
  });

  function errorText(xhr) {
    try {
      const detail = JSON.parse(xhr.responseText).detail;
      return typeof detail === "string" ? detail : "입력값을 확인해 주세요.";
    } catch {
      return "요청을 처리하지 못했습니다.";
    }
  }

  function scrollTimeline() {
    // 대화 타임라인만 맨 아래(최신 글)로 내린다. 할 일 목록·보드·달력, 문서 목록은 위에서 시작한다.
    const box = document.getElementById("timeline-scroll");
    if (box && box.querySelector("#timeline")) box.scrollTop = box.scrollHeight;
  }

  // 브라우저는 호스트마다 연결을 6개만 연다. 탭마다 SSE를 붙들고 있으면 7번째 탭이 멈추므로
  // 보이는 탭만 연결하고, 다시 보이면 놓친 내용을 받아 온다.
  function catchUp(url) {
    const channelId = url.split("/").pop();
    // 문서·결재 보기 화면에는 타임라인과 고정 글이 없고 쓰레드만 있다.
    if (document.getElementById("timeline") && !document.querySelector("#timeline form.card")) {
      htmx.ajax("GET", `/channels/${channelId}/posts`, { target: "#timeline", swap: "innerHTML" });
    }
    const flows = document.getElementById("flow-list");
    if (flows) htmx.ajax("GET", flows.dataset.url, { target: "#flow-box", swap: "innerHTML" });
    if (document.getElementById("pinned")) {
      htmx.ajax("GET", `/channels/${channelId}/pins`, { target: "#pinned", swap: "innerHTML" });
    }
    const list = document.getElementById("thread-list");
    // 쓰레드 맨 위 원글(소통 채널)이나 답글을 고치는 중이면 다시 불러오지 않는다.
    if (list && !document.querySelector("#thread form.card") && !threadDraft()) {
      const postId = list.getAttribute("sse-swap").split("-")[1];
      htmx.ajax("GET", `/posts/${postId}/thread`, { target: "#thread", swap: "innerHTML" });
    }
  }

  class VisibleEventSource {
    constructor(url) {
      this.url = url;
      this.listeners = [];
      this.real = null;
      this.closed = false;
      this.missed = false;
      this.sync = () => this.update();
      document.addEventListener("visibilitychange", this.sync);
      this.update();
    }

    get readyState() {
      if (this.closed) return EventSource.CLOSED;
      return this.real ? this.real.readyState : EventSource.CONNECTING;
    }

    update() {
      const visible = document.visibilityState !== "hidden";
      if (visible && !this.real && !this.closed) {
        this.open();
      } else if (!visible && this.real) {
        this.real.close();
        this.real = null;
        this.missed = true;
      }
    }

    open() {
      const real = new EventSource(this.url, { withCredentials: true });
      this.real = real;
      real.onopen = (event) => {
        if (this.onopen) this.onopen(event);
        if (this.missed) {
          this.missed = false;
          // 개수 연결은 접속하면 서버가 바로 현재 값을 보낸다.
          if (!this.url.endsWith("/me")) catchUp(this.url);
        }
      };
      real.onerror = (event) => {
        // 끊긴 연결은 확장이 새 객체로 다시 만든다. 이 객체가 또 열리지 않게 닫아 둔다.
        if (real.readyState === EventSource.CLOSED) this.close();
        if (this.onerror) this.onerror(event);
      };
      this.listeners.forEach(([name, listener]) => real.addEventListener(name, listener));
    }

    addEventListener(name, listener) {
      this.listeners.push([name, listener]);
      if (this.real) this.real.addEventListener(name, listener);
    }

    removeEventListener(name, listener) {
      this.listeners = this.listeners.filter((item) => item[0] !== name || item[1] !== listener);
      if (this.real) this.real.removeEventListener(name, listener);
    }

    close() {
      this.closed = true;
      document.removeEventListener("visibilitychange", this.sync);
      if (this.real) this.real.close();
      this.real = null;
    }
  }

  htmx.createEventSource = (url) => new VisibleEventSource(url);

  function closeThread() {
    document.getElementById("thread").replaceChildren();
    document.body.classList.remove("thread-open");
    markOpenMail();
    markOpenPost();
  }

  // 소통 채널: 쓰레드 창에 연 글의 줄을 눈에 띄게 한다.
  function markOpenPost() {
    const open = document.querySelector("#thread [data-thread-root]");
    const id = open ? open.dataset.threadRoot : null;
    document.querySelectorAll("#timeline .post-row").forEach((row) => {
      const on = row.id === `post-${id}`;
      row.classList.toggle("is-open", on);
      const link = row.querySelector("[data-post-open]");
      if (link) link.setAttribute("aria-expanded", on ? "true" : "false");
    });
  }

  // 실시간으로 줄이 새로 그려져도 열린 표시를 유지한다.
  document.body.addEventListener("htmx:load", (event) => {
    if (event.target.classList && event.target.classList.contains("post-row")) markOpenPost();
  });

  // 메일 보관함: 쓰레드 창에 연 메일의 줄을 눈에 띄게 한다.
  function markOpenMail() {
    const open = document.querySelector("#thread [data-mail-open]");
    const id = open ? open.dataset.mailOpen : null;
    document.querySelectorAll("#mail-list .mail-row").forEach((row) => {
      const on = row.id === `mail-row-${id}`;
      row.classList.toggle("is-open", on);
      const link = row.querySelector("[data-mail-detail]");
      if (link) link.setAttribute("aria-expanded", on ? "true" : "false");
      if (on) {
        // 열면 읽은 것이 된다. 굵은 표시는 바로 지우고, 메뉴의 개수는 서버가 다시 보내 준다.
        row.classList.remove("unread");
        row.querySelectorAll(".mail-dot").forEach((dot) => dot.remove());
      }
    });
  }

  // 열어 둔 쓰레드의 원글이 지워지면 패널을 닫는다.
  document.body.addEventListener("htmx:sseBeforeMessage", (event) => {
    if (!event.detail.type.startsWith("root-") || event.detail.data.includes("thread-root")) return;
    event.preventDefault();
    closeThread();
  });

  // 다시 연결하는 사이에 같은 글이 두 번 들어오지 않게 한다.
  document.body.addEventListener("htmx:sseBeforeMessage", (event) => {
    const found = /id="((?:post|flow-row)-\d+)"/.exec(event.detail.data);
    const appends = /^(ch|thread)-/.test(event.detail.type);
    if (appends && found && document.getElementById(found[1])) event.preventDefault();
  });

  // 작성 응답이 SSE보다 늦게 오면 같은 글을 또 넣지 않는다.
  document.body.addEventListener("htmx:beforeSwap", (event) => {
    const target = event.detail.target;
    if (event.detail.requestConfig.verb !== "post") return;
    if (!target || !["timeline", "thread-list"].includes(target.id)) return;
    const body = event.detail.serverResponse || "";
    const found = /^\s*<article id="post-(\d+)"/.exec(body);
    if (found && document.getElementById(`post-${found[1]}`)) event.detail.shouldSwap = false;
  });

  document.body.addEventListener("htmx:responseError", (event) => {
    // 놓친 사이 원글이 지워져 쓰레드를 다시 불러오지 못하면 패널을 닫는다.
    const target = event.detail.target;
    if (event.detail.xhr.status === 404 && target && target.id === "thread") closeThread();
    showToast(errorText(event.detail.xhr));
  });
  document.body.addEventListener("htmx:sendError", () => showToast("서버에 연결하지 못했습니다."));
  // 서버가 HX-Trigger로 보낸 안내 문구(예: 메일을 휴지통으로 옮김)
  // 다른 화면으로 옮기는 응답이면 문구가 바로 사라지므로 옮긴 뒤에 보여 준다.
  document.body.addEventListener("baro-toast", (event) => {
    if (redirecting) sessionStorage.setItem("baro-toast", event.detail.value);
    else showToast(event.detail.value);
  });
  const leftToast = sessionStorage.getItem("baro-toast");
  if (leftToast) {
    sessionStorage.removeItem("baro-toast");
    showToast(leftToast);
  }

  document.body.addEventListener("htmx:afterRequest", (event) => {
    const form = event.detail.elt;
    if (event.detail.successful && form.matches && form.matches("form.js-reset")) {
      form.reset();
      form.querySelectorAll("textarea").forEach(fitComposer);
      // 보낸 뒤에는 미리보기를 닫는다.
      if (form.classList.contains("previewing")) setPreview(form, false);
      const names = form.querySelector(".file-names");
      if (names) names.textContent = "";
      scrollTimeline();
    }
  });

  document.body.addEventListener("htmx:afterSwap", (event) => {
    if (!event.detail.target || event.detail.target.id !== "thread") return;
    // 빈 응답(예: 메일을 휴지통으로 옮김)은 창을 닫는다.
    if (!event.detail.target.childElementCount) { closeThread(); return; }
    document.body.classList.add("thread-open");
    markOpenMail();
    markOpenPost();
    // 답글 주소(#post-번호)로 들어오면 쓰레드에서 그 답글을 보여 준다.
    const reply = location.hash.startsWith("#post-") && document.querySelector(`#thread ${location.hash}`);
    if (reply) reply.scrollIntoView({ block: "center" });
  });

  // 문서·결재 보기 화면은 넓은 화면에서 쓰레드를 바로 연다. 좁은 화면은 쓰레드가 본문을 덮으므로
  // 답글 주소로 들어왔을 때만 연다.
  const autoThread = document.querySelector("[data-auto-thread]");
  // 소통 채널의 글 주소로 들어오면(data-auto-thread-always) 좁은 화면에서도 연다.
  if (autoThread && (autoThread.hasAttribute("data-auto-thread-always")
    || window.matchMedia("(min-width: 801px)").matches || location.hash.startsWith("#post-"))) {
    htmx.ajax("GET", autoThread.dataset.autoThread, { target: "#thread", swap: "innerHTML" });
  }

  // 쓰레드 창 너비. 손잡이를 끌거나 화살표 키로 바꾸고, 이 브라우저에 기억한다.
  const WIDTH_KEY = "baro.threadWidth";
  const resizers = document.querySelectorAll(".thread-resizer");

  function clampWidth(width) {
    const max = Math.max(320, Math.min(window.innerWidth - 480, 960));
    return Math.round(Math.min(Math.max(width, 300), max));
  }

  function setThreadWidth(width, save) {
    const value = clampWidth(width);
    document.documentElement.style.setProperty("--thread-width", `${value}px`);
    resizers.forEach((handle) => {
      handle.setAttribute("aria-valuenow", String(value));
      handle.setAttribute("aria-valuemin", "300");
      handle.setAttribute("aria-valuemax", String(clampWidth(Infinity)));
    });
    if (save) {
      try { localStorage.setItem(WIDTH_KEY, String(value)); } catch { /* 저장소를 못 써도 이번 화면에는 적용된다. */ }
    }
    return value;
  }

  function currentWidth() {
    const pane = document.getElementById("thread");
    return pane ? pane.getBoundingClientRect().width : 380;
  }

  try {
    const saved = Number.parseInt(localStorage.getItem(WIDTH_KEY) || "", 10);
    if (saved) setThreadWidth(saved, false);
  } catch { /* 기본 너비를 쓴다. */ }

  resizers.forEach((handle) => {
    handle.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      const pane = document.getElementById("thread");
      const right = pane.getBoundingClientRect().right;
      handle.setPointerCapture(event.pointerId);
      document.body.classList.add("thread-resizing");
      const move = (moveEvent) => setThreadWidth(right - moveEvent.clientX, false);
      const stop = (upEvent) => {
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", stop);
        handle.removeEventListener("pointercancel", stop);
        document.body.classList.remove("thread-resizing");
        setThreadWidth(right - upEvent.clientX, true);
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", stop);
      handle.addEventListener("pointercancel", stop);
    });
    handle.addEventListener("keydown", (event) => {
      const steps = { ArrowLeft: 24, ArrowRight: -24, Home: -10000, End: 10000 };
      if (!(event.key in steps)) return;
      event.preventDefault();
      setThreadWidth(currentWidth() + steps[event.key], true);
    });
    // 두 번 누르면 기본 너비로 돌아간다.
    handle.addEventListener("dblclick", () => setThreadWidth(380, true));
  });

  window.addEventListener("resize", () => {
    const value = getComputedStyle(document.documentElement).getPropertyValue("--thread-width");
    if (value) setThreadWidth(Number.parseInt(value, 10), false);
  });

  // 소통 채널의 고정 글: 목록의 줄로 옮겨 가는 대신 쓰레드 창에 글 전체를 연다.
  document.body.addEventListener("click", (event) => {
    const link = event.target.closest && event.target.closest('#pinned a[href^="#post-"]');
    if (!link || !document.querySelector("#timeline.compact-timeline")) return;
    event.preventDefault();
    const id = link.getAttribute("href").slice("#post-".length);
    const row = document.getElementById(`post-${id}`);
    if (row) row.scrollIntoView({ block: "center" });
    leaveThreadDraft().then((ok) => {
      if (ok) htmx.ajax("GET", `/posts/${id}/thread`, { target: "#thread", swap: "innerHTML" });
    });
  });

  document.body.addEventListener("click", (event) => {
    if (!event.target.matches(".js-close-thread")) return;
    leaveThreadDraft().then((ok) => { if (ok) closeThread(); });
  });

  // 첨부: 파일 고르기, 끌어 놓기, 캡처 붙여넣기, 사진 찍기를 모두 name=files 입력 하나에 모은다.
  // 파일 고르기 창은 고를 때마다 목록을 바꿔 버리므로, 모은 파일은 held에 두고 입력에 다시 싣는다.
  const FILE_INPUT = '.file-button input[name="files"]';
  const held = new WeakMap();

  function fileInputOf(form) {
    return form ? form.querySelector(FILE_INPUT) : null;
  }

  // 끌어 놓거나 붙여 넣은 곳의 첨부 입력. 쓰레드 안이면 답글 입력, 아니면 그 화면의 입력이다.
  function targetInput(node) {
    const element = node instanceof Element ? node : node && node.parentElement;
    if (!element) return null;
    const own = fileInputOf(element.closest("form"));
    if (own) return own;
    const pane = element.closest(".thread-pane, .timeline-pane, main");
    return (pane || document).querySelector(FILE_INPUT);
  }

  function extensionOf(name) {
    const dot = name.lastIndexOf(".");
    return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
  }

  // 캡처·카메라 사진은 이름이 image.png처럼 같아서, 찍은 시각으로 이름을 붙인다.
  function stampedFile(file, prefix, taken) {
    const pad = (n) => String(n).padStart(2, "0");
    const d = new Date();
    const stamp = `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
    const ext = { "image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp" }[file.type]
      || extensionOf(file.name) || "png";
    let name = `${prefix}-${stamp}.${ext}`;
    for (let n = 2; taken.has(name); n += 1) name = `${prefix}-${stamp}-${n}.${ext}`;
    return new File([file], name, { type: file.type, lastModified: file.lastModified });
  }

  function syncFiles(input, files) {
    held.set(input, files);
    const transfer = new DataTransfer();
    files.forEach((file) => transfer.items.add(file));
    input.files = transfer.files;
    renderFiles(input);
  }

  function addFiles(input, incoming, prefix) {
    const maxFiles = Number(input.dataset.maxFiles) || 10;
    const maxMb = Number(input.dataset.maxMb) || 20;
    const allowed = new Set((input.dataset.extensions || "").split(",").filter(Boolean));
    const files = (held.get(input) || []).slice();
    const problems = [];
    for (let file of incoming) {
      if (prefix) file = stampedFile(file, prefix, new Set(files.map((f) => f.name)));
      if (allowed.size && !allowed.has(extensionOf(file.name))) {
        problems.push(`올릴 수 없는 형식입니다: ${file.name}`);
      } else if (file.size > maxMb * 1024 * 1024) {
        problems.push(`파일은 ${maxMb}MB까지 가능합니다: ${file.name}`);
      } else if (files.length >= maxFiles) {
        problems.push(`첨부는 ${maxFiles}개까지 가능합니다.`);
        break;
      } else {
        files.push(file);
      }
    }
    syncFiles(input, files);
    if (problems.length) showToast(problems.join(" "));
  }

  function renderFiles(input) {
    const names = input.closest("form").querySelector(".file-names");
    if (!names) return;
    names.querySelectorAll("img").forEach((img) => URL.revokeObjectURL(img.src));
    names.replaceChildren(...(held.get(input) || []).map((file, index) => {
      const chip = document.createElement("span");
      chip.className = "file-chip";
      if (file.type.startsWith("image/")) {
        const img = document.createElement("img");
        img.alt = "";
        img.src = URL.createObjectURL(file);
        chip.append(img);
      }
      const label = document.createElement("span");
      label.className = "file-chip-name";
      label.textContent = file.name;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "file-remove";
      remove.dataset.index = String(index);
      remove.setAttribute("aria-label", `${file.name} 빼기`);
      remove.textContent = "×";
      chip.append(label, remove);
      return chip;
    }));
  }

  document.body.addEventListener("change", (event) => {
    const input = event.target;
    if (input.matches(FILE_INPUT)) {
      const picked = Array.from(input.files);
      syncFiles(input, held.get(input) || []);
      addFiles(input, picked);
    } else if (input.matches(".file-button input[data-camera]")) {
      const main = fileInputOf(input.form);
      if (main && input.files.length) addFiles(main, Array.from(input.files), "사진");
      input.value = "";
    }
  });

  document.body.addEventListener("click", (event) => {
    const remove = event.target.closest(".file-remove");
    if (!remove) return;
    const input = fileInputOf(remove.closest("form"));
    const files = (held.get(input) || []).slice();
    files.splice(Number(remove.dataset.index), 1);
    syncFiles(input, files);
  });

  // 보낸 뒤 form.reset()이 입력을 비우면 모아 둔 목록도 비운다.
  document.body.addEventListener("reset", (event) => {
    const input = fileInputOf(event.target);
    if (input) setTimeout(() => syncFiles(input, []));
  });

  // 끌어 놓기. 파일을 끌 때만 반응하고, 놓을 곳이 없으면 브라우저가 파일을 열어 화면을 떠나지 않게 막는다.
  let dragTimer;
  function hasFiles(event) {
    return event.dataTransfer && Array.from(event.dataTransfer.types).includes("Files");
  }
  function clearDragging() {
    document.querySelectorAll(".dragging-files").forEach((form) => form.classList.remove("dragging-files"));
  }

  document.addEventListener("dragover", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    const input = targetInput(event.target);
    event.dataTransfer.dropEffect = input ? "copy" : "none";
    clearDragging();
    if (input) input.form.classList.add("dragging-files");
    clearTimeout(dragTimer);
    dragTimer = setTimeout(clearDragging, 150);
  });

  document.addEventListener("drop", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    clearDragging();
    const input = targetInput(event.target);
    if (input && event.dataTransfer.files.length) addFiles(input, Array.from(event.dataTransfer.files));
  });

  // 캡처 붙여넣기. 엑셀·워드에서 복사하면 글과 그림이 함께 오므로, 글이 있으면 글로 붙인다.
  document.addEventListener("paste", (event) => {
    const data = event.clipboardData;
    if (!data || !data.files.length || data.getData("text/plain")) return;
    const input = targetInput(event.target);
    // 검색창처럼 첨부가 없는 입력칸에 붙인 그림은 다른 곳의 첨부로 보내지 않는다.
    const editable = event.target.closest && event.target.closest("input, textarea, [contenteditable]");
    if (!input || (editable && editable.form !== input.form && !input.form.contains(editable))) return;
    event.preventDefault();
    const files = Array.from(data.files);
    const generic = (file) => !file.name || /^image\.\w+$/i.test(file.name);
    addFiles(input, files.filter((file) => !generic(file)));
    addFiles(input, files.filter(generic), "캡처");
  });

  function withQuery(url, query) {
    return `${url}${url.includes("?") ? "&" : "?"}q=${encodeURIComponent(query)}`;
  }

  function csrfHeaders() {
    try {
      return JSON.parse(document.body.getAttribute("hx-headers") || "{}");
    } catch {
      return {};
    }
  }

  // 지금 보고 있는 채널에 새 글이 오면 바로 읽은 것으로 한다. 짧게 모아 한 번만 보낸다.
  let readTimer;
  function readCurrentChannel(channelId) {
    clearTimeout(readTimer);
    readTimer = setTimeout(() => {
      if (document.visibilityState === "hidden") return;
      fetch(`/channels/${channelId}/read`, { method: "POST", headers: csrfHeaders() });
    }, 400);
  }

  function showUnread(data) {
    const current = document.querySelector(".sidebar a[aria-current][data-channel]");
    const currentId = current ? current.dataset.channel : null;
    document.querySelectorAll("[data-unread]").forEach((badge) => {
      const id = badge.dataset.unread;
      if (!(id in data.channels)) return;
      // 보고 있는 채널은 곧 읽음 처리되므로 숫자를 띄우지 않는다.
      const count = id === currentId ? 0 : data.channels[id];
      badge.querySelector(".unread-number").textContent = count > 99 ? "99+" : String(count);
      badge.hidden = count === 0;
      const link = badge.closest("a[data-channel]");
      if (link) link.classList.toggle("has-unread", count > 0);
    });
    // 새 글이 없고 쓰레드에 새 답글만 있는 채널은 점을 보인다. 답글은 쓰레드를 열어야 읽은 것이 되므로
    // 보고 있는 채널에도 띄운다.
    const replies = data.replies || {};
    document.querySelectorAll("[data-replies]").forEach((dot) => {
      const id = dot.dataset.replies;
      if (!(id in replies)) return;
      const posts = id === currentId ? 0 : data.channels[id] || 0;
      dot.hidden = posts > 0 || replies[id] === 0;
    });
    document.querySelectorAll("[data-unread-group]").forEach((dot) => {
      const id = dot.dataset.unreadGroup;
      if (id in data.groups) dot.hidden = data.groups[id] === 0;
    });
    if (currentId && data.channels[currentId] > 0) readCurrentChannel(currentId);
  }

  function showCount(badges, count) {
    badges.forEach((badge) => {
      badge.textContent = count > 99 ? "99+" : String(count);
      badge.hidden = count === 0;
    });
  }

  function setupTodoCount() {
    const badges = document.querySelectorAll(".js-todo-count");
    if (!badges.length) return;
    const source = new VisibleEventSource("/events/me");
    source.addEventListener("counts", (event) => showCount(badges, Number(event.data)));
    // 안 읽은 메일 수(mail_channel.md 9절)
    // 바뀌면(메일을 열어 읽음 등) 메일 화면의 보관함별 숫자도 맞춘다. 처음 값은 기준으로 둔다.
    let mailCount = null;
    source.addEventListener("mail", (event) => {
      showCount(document.querySelectorAll(".js-mail-count"), Number(event.data));
      const changed = mailCount !== null && mailCount !== event.data;
      mailCount = event.data;
      if (changed) refreshMailBoxes();
    });
    // 메일 활동 번호가 바뀌면(새 메일, 새 회신, 발송 취소) 열린 메일 화면만 새로 그린다. 처음 값은 기준으로 둔다.
    let mailActivity = null;
    source.addEventListener("mail-activity", (event) => {
      const changed = mailActivity !== null && mailActivity !== event.data;
      mailActivity = event.data;
      if (changed) refreshMail();
    });
    // 안 읽은 건의 수와 건의 변화 표시(suggest_channel.md). 바뀌면 열린 건의 화면만 새로 그린다.
    source.addEventListener("suggest", (event) => showCount(document.querySelectorAll(".js-suggest-count"), Number(event.data)));
    // 결재할 문서, 안 본 결과와 참조, 새 답글이 있는 문서 수(edoc_channel.md)
    source.addEventListener("edoc", (event) => showCount(document.querySelectorAll(".js-edoc-count"), Number(event.data)));
    // 결재 문서의 변화 표시. 바뀌면 열린 결재 화면과 결재함만 새로 그린다. 처음 값은 기준으로 둔다.
    let edocActivity = null;
    source.addEventListener("edoc-activity", (event) => {
      const changed = edocActivity !== null && edocActivity !== event.data;
      edocActivity = event.data;
      if (changed) refreshEdoc();
    });
    let suggestActivity = null;
    source.addEventListener("suggest-activity", (event) => {
      const changed = suggestActivity !== null && suggestActivity !== event.data;
      suggestActivity = event.data;
      if (changed) refreshSuggest();
    });
    source.addEventListener("unread", (event) => {
      try {
        showUnread(JSON.parse(event.data));
      } catch { /* 형식이 맞지 않으면 다음 신호를 기다린다. */ }
    });
  }

  // F-20: 입력 중인 @단어를 찾아 후보를 보여준다. 후보 문구는 textContent로만 넣는다.
  function setupMentions() {
    let menu = null;
    let field = null;
    let start = 0;
    let serial = 0;
    let waiting;

    function close() {
      if (menu) menu.remove();
      menu = null;
    }

    function choose(button) {
      const caret = field.selectionStart;
      const text = `${button.dataset.insert} `;
      field.setRangeText(text, start, caret, "end");
      fitComposer(field);
      field.focus();
      close();
    }

    function move(step) {
      const items = Array.from(menu.querySelectorAll("button:not(:disabled)"));
      if (!items.length) return;
      const index = items.findIndex((item) => item.classList.contains("on"));
      items.forEach((item) => item.classList.remove("on"));
      items[(index + step + items.length) % items.length].classList.add("on");
    }

    function show(rows) {
      close();
      if (!rows.length) return;
      menu = document.createElement("div");
      menu.className = "mention-menu";
      rows.forEach((row) => {
        const button = document.createElement("button");
        button.type = "button";
        button.disabled = row.disabled;
        button.dataset.insert = row.insert;
        const detail = document.createElement("small");
        detail.textContent = row.disabled ? "읽기 권한 없음" : row.detail;
        button.append(row.label, detail);
        menu.append(button);
      });
      menu.addEventListener("mousedown", (event) => {
        const button = event.target.closest("button");
        event.preventDefault();
        if (button && !button.disabled) choose(button);
      });
      field.parentElement.append(menu);
      move(1);
    }

    async function load(url, query, current) {
      const response = await fetch(withQuery(url, query));
      if (response.ok && current === serial) show(await response.json());
    }

    document.body.addEventListener("input", (event) => {
      if (!event.target.matches("textarea[data-mentions]")) return;
      field = event.target;
      const typed = field.value.slice(0, field.selectionStart);
      const found = /(?:^|[\s(])@([^\s@]*)$/.exec(typed);
      serial += 1;
      clearTimeout(waiting);
      close();
      if (!found) return;
      start = typed.length - found[1].length;
      const current = serial;
      waiting = setTimeout(() => load(field.dataset.mentions, found[1], current), 150);
    });

    document.body.addEventListener("keydown", (event) => {
      if (!menu || event.target !== field) return;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        move(event.key === "ArrowDown" ? 1 : -1);
      } else if ((event.key === "Enter" || event.key === "Tab") && !event.isComposing) {
        const selected = menu.querySelector("button.on");
        if (selected) { event.preventDefault(); choose(selected); }
      } else if (event.key === "Escape") {
        close();
      }
    });

    document.body.addEventListener("focusout", (event) => {
      if (event.target === field) close();
    });
  }

  // 글·답글 입력칸은 쓰는 만큼 늘어나 내용이 가리지 않게 한다. 최대 높이는 CSS(max-height)가 정한다.
  function fitComposer(box) {
    if (!box.matches("form.composer textarea")) return;
    box.style.height = "auto";
    if (box.value) box.style.height = `${box.scrollHeight}px`;
    else box.style.removeProperty("height");
  }

  document.body.addEventListener("input", (event) => {
    if (event.target.matches && event.target.matches("form.composer textarea")) fitComposer(event.target);
  });

  // 글·답글 입력칸에서 Shift+Enter는 [보내기]를 누른 것과 같다. 그냥 Enter는 줄바꿈이다.
  // 한글 조합 중인 Enter와 멘션 후보가 떠 있을 때는 건너뛰고, 보내는 중이면 다시 보내지 않는다.
  document.body.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !event.shiftKey || event.isComposing) return;
    const box = event.target;
    const form = box.matches && box.matches("form.composer textarea") ? box.form : null;
    // 멘션 후보가 떠 있으면 그 목록이 Enter를 받는다.
    if (!form || form.querySelector(".mention-menu")) return;
    event.preventDefault();
    if (event.repeat || form.classList.contains("htmx-request")) return;
    form.requestSubmit(form.querySelector("button.primary:not([type=button])") || undefined);
  });

  // 승인선과 검토자가 함께 쓰는 사람 검색. 후보 문구는 textContent로만 넣는다.
  function personText(row) {
    const name = document.createElement("span");
    name.textContent = row.name;
    const detail = document.createElement("small");
    detail.textContent = [row.department, row.email].filter(Boolean).join(" · ");
    return [name, detail];
  }

  function iconButton(text, label, disabled, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = text;
    button.setAttribute("aria-label", label);
    button.disabled = disabled;
    button.addEventListener("click", action);
    return button;
  }

  function spacer() {
    const item = document.createElement("span");
    item.className = "spacer";
    return item;
  }

  function attachPeopleSearch(search, url, chosen, onPick) {
    const input = search.querySelector("input");
    const people = new WeakMap();
    let menu = null;
    let serial = 0;
    let waiting;

    function close() {
      if (menu) menu.remove();
      menu = null;
    }

    function add(button) {
      onPick(people.get(button));
      input.value = "";
      close();
      input.focus();
    }

    function move(step) {
      const items = Array.from(menu.querySelectorAll("button:not(:disabled)"));
      if (!items.length) return;
      const index = items.findIndex((item) => item.classList.contains("on"));
      items.forEach((item) => item.classList.remove("on"));
      items[(index + step + items.length) % items.length].classList.add("on");
    }

    function show(rows) {
      close();
      if (!rows.length) return;
      menu = document.createElement("div");
      menu.className = "mention-menu";
      rows.forEach((row) => {
        const button = document.createElement("button");
        // @소속은 이메일이 없으므로 번호로 견준다.
        const taken = chosen().some((item) => (row.email ? item.email === row.email : item.id === row.id));
        const [name, detail] = personText(row);
        button.type = "button";
        button.disabled = taken || Boolean(row.blocked);
        if (taken) detail.textContent = "이미 추가됨";
        else if (row.blocked) detail.textContent = row.blocked;
        button.append(name, detail);
        people.set(button, row);
        menu.append(button);
      });
      menu.addEventListener("mousedown", (event) => {
        const button = event.target.closest("button");
        event.preventDefault();
        if (button && !button.disabled) add(button);
      });
      search.append(menu);
      move(1);
    }

    async function find() {
      serial += 1;
      const current = serial;
      const response = await fetch(withQuery(url, input.value.trim()));
      if (response.ok && current === serial) show(await response.json());
    }

    input.addEventListener("input", () => {
      // 이전 검색 결과가 남아 있으면 빠른 Enter가 엉뚱한 사람을 고른다.
      serial += 1;
      close();
      clearTimeout(waiting);
      waiting = setTimeout(find, 150);
    });
    input.addEventListener("focus", find);
    input.addEventListener("blur", () => { serial += 1; close(); });
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.isComposing) {
        // 검색 칸의 Enter가 폼 제출로 이어지면 안 된다.
        event.preventDefault();
        const selected = menu && menu.querySelector("button.on");
        if (selected) add(selected);
      } else if (menu && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
        event.preventDefault();
        move(event.key === "ArrowDown" ? 1 : -1);
      } else if (event.key === "Escape") {
        close();
      }
    });
  }

  // 승인선은 단계 목록으로 편집한다. 저장할 때는 숨은 칸의 이메일 목록을 보낸다.
  function setupLinePicker() {
    const form = document.querySelector(".line-picker");
    if (!form) return;
    const lines = JSON.parse(form.dataset.lines);
    const select = form.elements.department_id;
    const list = form.querySelector(".line-steps");
    const empty = form.querySelector(".line-empty");
    let approvers = [];

    function swap(index, other) {
      [approvers[index], approvers[other]] = [approvers[other], approvers[index]];
      render();
    }

    function render() {
      list.replaceChildren(...approvers.map((row, index) => {
        const item = document.createElement("li");
        const last = index === approvers.length - 1;
        const step = document.createElement("b");
        step.textContent = last ? "최종" : `${index + 1}차`;
        item.append(
          step, ...personText(row), spacer(),
          iconButton("▲", `${row.name} 위로`, index === 0, () => swap(index, index - 1)),
          iconButton("▼", `${row.name} 아래로`, last, () => swap(index, index + 1)),
          iconButton("빼기", `${row.name} 빼기`, false, () => { approvers.splice(index, 1); render(); }),
        );
        return item;
      }));
      empty.hidden = approvers.length > 0;
      form.elements.approvers.value = approvers.map((row) => row.email).join("\n");
    }

    function load() {
      approvers = (lines[select.value] || []).map((row) => ({ ...row }));
      render();
    }

    attachPeopleSearch(form.querySelector(".line-search"), form.dataset.candidates,
      () => approvers, (row) => { approvers.push(row); render(); });
    select.addEventListener("change", load);
    document.querySelectorAll(".js-edit-line").forEach((button) => {
      button.addEventListener("click", () => {
        select.value = button.dataset.department;
        load();
        form.scrollIntoView({ behavior: "smooth", block: "center" });
      });
    });
    load();
  }

  // 결재선·검토자·참조자 편집기. 결재선은 순서가 있고 마지막이 최종 승인자다.
  // 한 사람은 한 역할만 맡으므로 다른 목록에 있는 사람은 검색에서 "이미 추가됨"으로 막는다.
  function setupApprovalPlanner(planner) {
    const form = planner.closest("form");
    const data = JSON.parse(planner.dataset.plan);
    const lists = { line: data.line, reviewers: data.reviewers, references: data.references };
    const names = { line: "line_ids", reviewers: "reviewer_ids", references: "reference_ids" };
    const inputs = planner.querySelector(".planner-inputs");
    const note = planner.querySelector(".planner-note");
    const select = form && form.elements.department_id;
    const everyone = () => [...lists.line, ...lists.reviewers, ...lists.references];

    function stepLabel(index, total) {
      return index === total - 1 ? "최종" : `${index + 1}차`;
    }

    function render(role) {
      const group = planner.querySelector(`[data-role="${role}"]`);
      const rows = lists[role];
      group.querySelector(".line-steps").replaceChildren(...rows.map((row, index) => {
        const item = document.createElement("li");
        const label = document.createElement("b");
        label.textContent = role === "line" ? stepLabel(index, rows.length) : (role === "reviewers" ? "검토" : "참조");
        const remove = () => { rows.splice(index, 1); changed(role); };
        const controls = role === "line"
          ? [
            iconButton("▲", `${row.name} 위로`, index === 0, () => swap(index, index - 1)),
            iconButton("▼", `${row.name} 아래로`, index === rows.length - 1, () => swap(index, index + 1)),
            iconButton("빼기", `${row.name} 빼기`, false, remove),
          ]
          : [iconButton("빼기", `${row.name} 빼기`, false, remove)];
        item.append(label, ...personText(row), spacer(), ...controls);
        return item;
      }));
      const empty = group.querySelector(".line-empty");
      if (empty) empty.hidden = rows.length > 0;
    }

    function sync() {
      inputs.replaceChildren(...Object.entries(lists).flatMap(([role, rows]) => rows.map((row) => {
        const input = document.createElement("input");
        input.type = "hidden";
        input.name = names[role];
        input.value = row.id;
        return input;
      })));
    }

    function changed(role, message = "") {
      render(role);
      sync();
      if (role === "line") note.textContent = message;
    }

    function swap(index, other) {
      const rows = lists.line;
      [rows[index], rows[other]] = [rows[other], rows[index]];
      changed("line");
    }

    async function loadDefault(message) {
      const query = select && select.value ? `?department_id=${encodeURIComponent(select.value)}` : "";
      const response = await fetch(`${planner.dataset.defaultLine}${query}`);
      if (!response.ok) return;
      const rows = await response.json();
      // 기본 결재선의 사람이 검토자·참조자에 있으면 결재선 쪽을 남긴다.
      const ids = new Set(rows.map((row) => row.id));
      lists.reviewers = lists.reviewers.filter((row) => !ids.has(row.id));
      lists.references = lists.references.filter((row) => !ids.has(row.id));
      lists.line = rows;
      ["reviewers", "references"].forEach(render);
      changed("line", message);
    }

    Object.keys(lists).forEach((role) => {
      const group = planner.querySelector(`[data-role="${role}"]`);
      attachPeopleSearch(group.querySelector(".line-search"), planner.dataset.people, everyone,
        (row) => { lists[role].push(row); changed(role); });
      render(role);
    });
    sync();
    planner.querySelector(".js-reset-line").addEventListener("click", () => loadDefault("등록 승인선으로 되돌렸습니다."));
    if (select) select.addEventListener("change", () => loadDefault("기안 소속을 바꿔 그 소속의 등록 승인선으로 다시 채웠습니다."));
  }

  // 워크플로우의 사람 고르기. 고른 순서대로 숨은 칸에 번호를 싣는다. 한 명만 고르는 칸은 새로 고르면 바뀐다.
  function setupPeoplePicker(picker) {
    const list = picker.querySelector(".line-steps");
    const inputs = picker.querySelector(".picker-inputs");
    const max = Number(picker.dataset.max) || 20;
    let people = JSON.parse(picker.dataset.people);

    function render() {
      list.replaceChildren(...people.map((row, index) => {
        const item = document.createElement("li");
        item.append(...personText(row), spacer(),
          iconButton("빼기", `${row.name} 빼기`, false, () => { people.splice(index, 1); render(); }));
        return item;
      }));
      inputs.replaceChildren(...people.map((row) => {
        const input = document.createElement("input");
        input.type = "hidden";
        input.name = picker.dataset.name;
        input.value = row.id;
        return input;
      }));
    }

    attachPeopleSearch(picker.querySelector(".line-search"), picker.dataset.url, () => people, (row) => {
      if (max === 1) people = [row];
      else if (people.length < max) people.push(row);
      else showToast(`${max}명까지 고를 수 있습니다.`);
      render();
    });
    render();
  }

  // 워크플로우 설정 편집기(flow-editor.js)도 같은 사람 검색을 쓴다.
  window.baroPeople = { attachPeopleSearch, personText, iconButton, spacer };

  // 할 일 보드: 카드를 다른 칸에 끌어 놓으면 상태를 바꾼다. 되돌리기는 사유를 묻는다.
  let draggedCard = null;
  document.body.addEventListener("dragstart", (event) => {
    const card = event.target.closest && event.target.closest(".board-card[draggable=true]");
    if (!card) return;
    draggedCard = card;
    card.classList.add("dragging");
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", card.dataset.post);
  });
  document.body.addEventListener("dragend", () => {
    if (draggedCard) draggedCard.classList.remove("dragging");
    document.querySelectorAll(".board-column.drop-here").forEach((column) => column.classList.remove("drop-here"));
    draggedCard = null;
  });
  document.body.addEventListener("dragover", (event) => {
    const column = draggedCard && event.target.closest(".board-column");
    if (!column) return;
    event.preventDefault();
    document.querySelectorAll(".board-column.drop-here").forEach((other) => { if (other !== column) other.classList.remove("drop-here"); });
    column.classList.add("drop-here");
  });
  document.body.addEventListener("drop", (event) => {
    const column = draggedCard && event.target.closest(".board-column");
    if (!column) return;
    event.preventDefault();
    const card = draggedCard;
    const from = card.dataset.status;
    const to = column.dataset.status;
    if (from === to) return;
    let note = "";
    if (from === "review" && to === "doing") {
      note = window.prompt("되돌리는 사유를 입력해 주세요.") || "";
      if (!note.trim()) return;
    }
    const board = column.closest(".task-board");
    htmx.ajax("POST", `/tasks/${card.dataset.post}/move`, {
      source: column,
      target: "#task-box",
      swap: "innerHTML",
      values: { to, from, note, mine: board.dataset.mine },
    });
  });

  // 처음 화면과, htmx로 새로 들어온 조각(할 일 목록에서 펼친 하위 할 일 칸 등)의 사람 고르기를 한 번씩 살린다.
  function setupPickers(root) {
    root.querySelectorAll(".people-picker[data-url]:not([data-ready])").forEach((picker) => {
      picker.dataset.ready = "true";
      setupPeoplePicker(picker);
    });
  }
  document.addEventListener("DOMContentLoaded", () => setupPickers(document));

  // 메일 회신: 입력란 첫머리에 @를 치면 받는 사람 칸으로 옮겨 참여자를 찾는다(mail_channel.md 6절).
  // 고른 사람은 입력란 위의 칩이 되고 본문에는 남지 않는다. 첫머리가 아닌 @는 평문이다.
  document.body.addEventListener("input", (event) => {
    const area = event.target;
    if (!(area instanceof HTMLTextAreaElement) || !area.closest(".mail-reply-form")) return;
    const typed = /^@(\S*)$/.exec(area.value);
    if (!typed) return;
    const search = area.closest("form").querySelector(".people-picker .line-search input");
    if (!search) return;
    area.value = "";
    search.value = typed[1];
    search.focus();
    search.dispatchEvent(new Event("input", { bubbles: true }));
  });
  document.body.addEventListener("htmx:load", (event) => setupPickers(event.target));

  // 화면을 연 뒤 추가 내용이 올라왔으면 서버가 한 번 막는다. 확인한 것으로 바꿔 두면 다시 눌러 진행한다.
  document.body.addEventListener("flow-seen", (event) => {
    document.querySelectorAll("#flow-action input[name=seen]").forEach((input) => { input.value = event.detail.seen; });
  });

  // 폼의 버튼 하나에만 확인을 걸 때. 확인하면 같은 버튼을 다시 눌러 보낸다.
  document.body.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-confirm]");
    if (!button) return;
    if (button.dataset.confirmed) {
      delete button.dataset.confirmed;
      return;
    }
    event.preventDefault();
    askConfirm(button.dataset.confirm).then((ok) => {
      if (!ok) return;
      button.dataset.confirmed = "1";
      button.click();
    });
  });

  // 건 화면의 추가 내용을 누르면 쓰레드의 그 답글로 간다.
  document.body.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-note]");
    if (!link) return;
    const reply = document.querySelector(`#thread #post-${link.dataset.note}`);
    const auto = document.querySelector("[data-auto-thread]");
    if (!reply && !auto) return;
    event.preventDefault();
    history.replaceState(null, "", `#post-${link.dataset.note}`);
    if (reply) reply.scrollIntoView({ block: "center", behavior: "smooth" });
    else htmx.ajax("GET", auto.dataset.autoThread, { target: "#thread", swap: "innerHTML" });
  });

  document.addEventListener("DOMContentLoaded", setupTodoCount);
  document.addEventListener("DOMContentLoaded", setupMentions);
  document.addEventListener("DOMContentLoaded", setupLinePicker);

  // [미리보기] 단추(data-preview-toggle). 누르면 미리보기가 열리고 다시 누르면 닫힌다. 열려 있는 동안
  // 고치는 대로 다시 그린다. 작성 화면 편집기는 입력칸 옆(좁으면 아래)에, 채팅 입력칸은 아래에 연다.
  // 미리보기는 저장할 때와 같은 서버 정제를 거친다.
  function previewScope(element) {
    return element.closest(".editor, form.composer");
  }

  // 편집기의 미리보기 칸은 입력칸과 같은 높이로 두고, 넘치는 내용은 칸 안에서 스크롤한다.
  const previewSize = new ResizeObserver((entries) => {
    entries.forEach(({ target }) => {
      const pane = target.closest(".editor").querySelector("[data-preview-pane]");
      pane.style.height = `${target.offsetHeight}px`;
    });
  });

  function setPreview(scope, open) {
    const field = scope.querySelector("textarea");
    const pane = scope.querySelector("[data-preview-pane]");
    const toggle = scope.querySelector("[data-preview-toggle]");
    scope.classList.toggle("previewing", open);
    pane.hidden = !open;
    toggle.setAttribute("aria-pressed", String(open));
    if (scope.matches(".editor")) {
      if (open) previewSize.observe(field);
      else previewSize.unobserve(field);
    }
    if (open) renderPreview(scope);
    else { clearTimeout(livePreview.get(scope)); pane.replaceChildren(); }
  }

  document.body.addEventListener("click", (event) => {
    const toggle = event.target.closest && event.target.closest("[data-preview-toggle]");
    if (!toggle) return;
    const scope = previewScope(toggle);
    if (!scope) return;
    setPreview(scope, !scope.classList.contains("previewing"));
    scope.querySelector("textarea").focus();
  });

  // 입력이 잠깐 멈출 때 다시 그린다. 서식 버튼도 input 이벤트를 낸다.
  const livePreview = new WeakMap();
  document.body.addEventListener("input", (event) => {
    if (!event.target.matches || !event.target.matches("textarea")) return;
    const scope = previewScope(event.target);
    if (!scope || !scope.classList.contains("previewing")) return;
    clearTimeout(livePreview.get(scope));
    livePreview.set(scope, setTimeout(() => renderPreview(scope, true), 300));
  });

  // 폼 안에서 htmx로 보내면 폼의 다른 칸까지 섞여 가므로 본문만 따로 보낸다.
  const previewSerial = new WeakMap();

  async function renderPreview(scope, live = false) {
    const pane = scope.querySelector("[data-preview-pane]");
    // 늦게 온 응답이 최신 내용을 덮지 않게 한다. 고치는 중에는 이전 결과를 둔 채 바꿔 끼워 깜박이지 않게 한다.
    const current = (previewSerial.get(scope) || 0) + 1;
    previewSerial.set(scope, current);
    if (!live) {
      pane.replaceChildren();
      pane.setAttribute("aria-busy", "true");
    }
    const headers = JSON.parse(document.body.getAttribute("hx-headers") || "{}");
    let response;
    try {
      response = await fetch("/preview", {
        method: "POST",
        headers: { ...headers, "HX-Request": "true" },
        body: new URLSearchParams({ body: scope.querySelector("textarea").value }),
      });
    } catch {
      if (previewSerial.get(scope) === current && !live) showToast("서버에 연결하지 못했습니다.");
      return;
    }
    const html = await response.text();
    if (previewSerial.get(scope) !== current || pane.hidden) return;
    pane.removeAttribute("aria-busy");
    if (!response.ok) { if (!live) showToast(errorText({ responseText: html })); return; }
    // 서버가 마크다운을 정제한 조각이다. 저장할 때와 같은 규칙을 쓴다.
    pane.innerHTML = html;
  }

  // 마크다운 서식 버튼(partials/md_toolbar.html)과 단축키. 입력칸은 그대로 두고 기호만 넣으므로
  // 서버 정제·멘션·붙여넣기는 영향을 받지 않는다. execCommand로 넣어 Ctrl+Z 되돌리기가 이어지게 한다.
  function replaceText(field, start, end, text, selStart, selEnd) {
    field.focus();
    field.setSelectionRange(start, end);
    if (!document.execCommand("insertText", false, text)) {
      field.setRangeText(text, start, end, "end");
      field.dispatchEvent(new Event("input", { bubbles: true }));
    }
    field.setSelectionRange(selStart, selEnd);
  }

  function markerRun(text, from, step, char) {
    let count = 0;
    for (let i = from; i >= 0 && i < text.length && text[i] === char; i += step) count++;
    return count;
  }

  // 기호가 정확히 감싸고 있는지 본다. 기울임(*)은 굵게(**)와 기호가 같아서 홀수 개일 때만 기울임이다.
  function wrapped(before, after, marker) {
    if (before < marker.length || after < marker.length) return false;
    return marker.length > 1 || (before % 2 === 1 && after % 2 === 1);
  }

  function toggleWrap(field, marker, placeholder) {
    const value = field.value;
    let start = field.selectionStart;
    let end = field.selectionEnd;
    // 앞뒤 공백까지 감싸면 마크다운이 강조로 읽지 않는다.
    while (start < end && /\s/.test(value[start])) start++;
    while (end > start && /\s/.test(value[end - 1])) end--;
    const char = marker[0];
    const len = marker.length;
    const inner = value.slice(start, end);
    if (inner.length > 2 * len) {
      const lead = markerRun(inner, 0, 1, char);
      const tail = markerRun(inner, inner.length - 1, -1, char);
      if (lead < inner.length && wrapped(lead, tail, marker)) {
        const text = inner.slice(len, inner.length - len);
        replaceText(field, start, end, text, start, start + text.length);
        return;
      }
    }
    if (wrapped(markerRun(value, start - 1, -1, char), markerRun(value, end, 1, char), marker)) {
      replaceText(field, start - len, end + len, inner, start - len, end - len);
      return;
    }
    const text = inner || placeholder;
    replaceText(field, start, end, marker + text + marker, start + len, start + len + text.length);
  }

  function lineRange(field) {
    const value = field.value;
    const start = value.lastIndexOf("\n", field.selectionStart - 1) + 1;
    let end = field.selectionEnd;
    // 다음 줄 맨 앞까지 고른 경우 그 줄은 빼고 본다.
    if (end > field.selectionStart && value[end - 1] === "\n") end--;
    const next = value.indexOf("\n", end);
    return [start, next === -1 ? value.length : next];
  }

  const LINE_FORMATS = {
    ul: { pattern: /^(\s*)[-*+] /, other: /^(\s*)\d+[.)] /, prefix: () => "- " },
    ol: { pattern: /^(\s*)\d+[.)] /, other: /^(\s*)[-*+] /, prefix: (i) => `${i + 1}. ` },
    quote: { pattern: /^()> ?/, prefix: () => "> " },
    heading: { pattern: /^()#{1,6} /, prefix: () => "## " },
  };

  function toggleLines(field, kind) {
    const format = LINE_FORMATS[kind];
    const [start, end] = lineRange(field);
    const lines = field.value.slice(start, end).split("\n");
    const filled = lines.filter((line) => line.trim());
    const remove = filled.length > 0 && filled.every((line) => format.pattern.test(line));
    let count = 0;
    const text = lines.map((line) => {
      if (remove) return line.replace(format.pattern, "$1");
      if (!line.trim() && lines.length > 1) return line;
      const bare = format.other ? line.replace(format.other, "$1") : line;
      const indent = bare.match(/^\s*/)[0];
      return indent + format.prefix(count++) + bare.slice(indent.length);
    }).join("\n");
    const caret = field.selectionStart === field.selectionEnd;
    replaceText(field, start, end, text, caret ? start + text.length : start, start + text.length);
  }

  // 표·구분선처럼 따로 서야 하는 블록은 앞에 빈 줄을 둔다. 빈 줄 없이 글 밑에 ---를 두면 제목이 된다.
  function insertBlock(field, block, selectFrom, selectLength) {
    const value = field.value;
    const start = field.selectionStart;
    const end = field.selectionEnd;
    const before = value.slice(0, start);
    const lead = !before || before.endsWith("\n\n") ? "" : before.endsWith("\n") ? "\n" : "\n\n";
    const trail = value.slice(end).startsWith("\n") ? "" : "\n";
    const text = lead + block + trail;
    const from = start + lead.length + (selectFrom ?? block.length);
    replaceText(field, start, end, text, from, from + (selectLength || 0));
  }

  function toggleCode(field) {
    const selected = field.value.slice(field.selectionStart, field.selectionEnd);
    if (!selected.includes("\n")) { toggleWrap(field, "`", "코드"); return; }
    const [start, end] = lineRange(field);
    const block = field.value.slice(start, end);
    const fenced = block.match(/^```[^\n]*\n([\s\S]*)\n```$/);
    const text = fenced ? fenced[1] : "```\n" + block + "\n```";
    replaceText(field, start, end, text, start, start + text.length);
  }

  function insertLink(field) {
    const start = field.selectionStart;
    const end = field.selectionEnd;
    const selected = field.value.slice(start, end).trim();
    if (/^https?:\/\/\S+$/.test(selected)) {
      // 주소를 고르고 눌렀으면 보일 글만 적으면 된다.
      replaceText(field, start, end, `[링크](${selected})`, start + 1, start + 3);
      return;
    }
    const label = selected || "링크";
    const text = `[${label}](https://)`;
    const url = start + label.length + 3;
    replaceText(field, start, end, text, url, url + "https://".length);
  }

  function applyFormat(field, kind) {
    if (kind === "bold") toggleWrap(field, "**", "굵은 글");
    else if (kind === "italic") toggleWrap(field, "*", "기울인 글");
    else if (kind === "strike") toggleWrap(field, "~~", "지운 글");
    else if (kind === "code") toggleCode(field);
    else if (kind === "link") insertLink(field);
    else if (kind === "table") insertBlock(field, "| 항목 | 내용 |\n| --- | --- |\n|  |  |", 2, 2);
    else if (kind === "hr") insertBlock(field, "---");
    else if (LINE_FORMATS[kind]) toggleLines(field, kind);
  }

  function formatField(toolbar) {
    const scope = toolbar.closest(".editor, form");
    return scope && scope.querySelector("textarea");
  }

  // 버튼을 눌러도 입력칸이 포커스를 잃지 않게 한다. 모바일에서 자판이 내려갔다 올라오지 않는다.
  document.body.addEventListener("mousedown", (event) => {
    if (event.target.closest && event.target.closest(".md-toolbar button")) event.preventDefault();
  });

  document.body.addEventListener("click", (event) => {
    const button = event.target.closest && event.target.closest(".md-toolbar [data-md]");
    if (!button) return;
    const field = formatField(button.closest(".md-toolbar"));
    if (field && !field.hidden) applyFormat(field, button.dataset.md);
  });

  const FORMAT_KEYS = { b: "bold", i: "italic", k: "link" };
  document.body.addEventListener("keydown", (event) => {
    if (!(event.ctrlKey || event.metaKey) || event.shiftKey || event.altKey || event.isComposing) return;
    const kind = FORMAT_KEYS[event.key.toLowerCase()];
    const field = event.target;
    if (!kind || !field.matches || !field.matches("textarea")) return;
    const scope = field.closest(".editor, form");
    if (!scope || !scope.querySelector(".md-toolbar")) return;
    event.preventDefault();
    applyFormat(field, kind);
  });
  document.body.addEventListener("click", (event) => {
    if (!event.target.matches(".js-add-option")) return;
    const box = event.target.closest(".poll-options");
    const count = box.querySelectorAll("input[name=options]").length;
    if (count >= 20) return;
    const input = document.createElement("input");
    input.name = "options";
    input.maxLength = 200;
    input.placeholder = `선택지 ${count + 1}`;
    input.setAttribute("aria-label", input.placeholder);
    event.target.before(input);
    input.focus();
  });
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll(".approval-planner").forEach(setupApprovalPlanner);
  });
  // 업무 채널. 명령어나 상세 보기는 업무 화면(templates/works)을 팝업 안의 iframe으로 연다.
  // 화면은 postMessage로 닫기(baro:close), 남김(baro:posted), 입력 중(baro:dirty)을 알린다.
  const workModal = document.getElementById("work-modal");
  let workFrame = null;
  let workDirty = false;

  function openWorkFrame(url, size, title) {
    const body = document.getElementById("work-modal-body");
    workFrame = document.createElement("iframe");
    workFrame.className = "work-frame";
    workFrame.src = url;
    workFrame.title = title || "업무 화면";
    body.replaceChildren(workFrame);
    // 크기는 화면 정의(screen.toml)의 px 값이다. 비어 있으면 창에 꽉 채운다.
    const width = Number(size && size.width) || 0;
    const height = Number(size && size.height) || 0;
    workModal.style.setProperty("--work-width", width ? `${width}px` : "100vw");
    workModal.style.setProperty("--work-height", height ? `${height}px` : "100dvh");
    workDirty = false;
    if (!workModal.open) workModal.showModal();
    workFrame.focus();
  }

  function linkSize(link) {
    return { width: link.dataset.workWidth, height: link.dataset.workHeight };
  }

  async function closeWorkModal(force) {
    if (!force && workDirty && !(await askConfirm("입력한 내용이 사라집니다. 닫을까요?"))) return;
    workModal.close();
    document.getElementById("work-modal-body").replaceChildren();
    workFrame = null;
  }

  if (workModal) {
    window.addEventListener("message", (event) => {
      if (!workFrame || event.origin !== location.origin || event.source !== workFrame.contentWindow) return;
      const data = event.data || {};
      if (data.type === "baro:dirty") workDirty = Boolean(data.dirty);
      else if (data.type === "baro:close") closeWorkModal(true);
      else if (data.type === "baro:escape") closeWorkModal(false);
      else if (data.type === "baro:posted") {
        closeWorkModal(true);
        const input = document.querySelector(".work-composer input[name=command]");
        if (input) input.value = "";
        showToast("채널에 남겼습니다.");
        scrollTimeline();
      }
    });
    workModal.addEventListener("cancel", (event) => {
      event.preventDefault();
      closeWorkModal(false);
    });
    workModal.addEventListener("click", (event) => {
      if (event.target === workModal) closeWorkModal(false);
    });
    document.addEventListener("click", (event) => {
      const link = event.target.closest("[data-work-frame]");
      if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
      event.preventDefault();
      openWorkFrame(link.dataset.workFrame, linkSize(link), link.dataset.workTitle);
    });
    // 상세 링크(/posts/번호#detail-글번호)를 직접 열면 상세 화면을 띄운다.
    document.addEventListener("DOMContentLoaded", () => {
      const found = /^#detail-(\d+)$/.exec(location.hash);
      const link = found && document.querySelector(`[data-work-frame="/works/messages/${found[1]}/detail"]`);
      if (link) openWorkFrame(link.dataset.workFrame, linkSize(link), link.dataset.workTitle);
    });
  }

  function setupWorkComposer(form) {
    const input = form.querySelector("input[name=command]");
    const box = form.querySelector(".work-input");
    let commands = null;
    let menu = null;

    function close() {
      if (menu) menu.remove();
      menu = null;
    }

    async function run(name) {
      close();
      if (commands === null) {
        const response = await fetch(form.dataset.commands);
        commands = response.ok ? await response.json() : [];
      }
      const command = commands.find((row) => row.name === name.toLowerCase());
      if (!command) { showToast(`없는 명령어입니다: /${name}`); return; }
      openWorkFrame(command.url, command.size, command.label);
    }

    function move(step) {
      const items = Array.from(menu.querySelectorAll("button"));
      const index = items.findIndex((item) => item.classList.contains("on"));
      items.forEach((item) => item.classList.remove("on"));
      items[(index + step + items.length) % items.length].classList.add("on");
    }

    async function show() {
      const typed = input.value.trim();
      close();
      if (!typed.startsWith("/")) return;
      if (commands === null) {
        const response = await fetch(form.dataset.commands);
        commands = response.ok ? await response.json() : [];
      }
      const word = typed.slice(1).toLowerCase();
      const rows = commands.filter((row) => row.name.startsWith(word) || row.label.includes(word));
      if (input.value.trim() !== typed) return;
      menu = document.createElement("div");
      menu.className = "mention-menu";
      if (!rows.length) {
        const empty = document.createElement("button");
        empty.type = "button";
        empty.disabled = true;
        empty.textContent = commands.length ? "맞는 명령어가 없습니다" : "등록된 명령어가 없습니다";
        menu.append(empty);
      }
      rows.forEach((row) => {
        const button = document.createElement("button");
        const detail = document.createElement("small");
        button.type = "button";
        button.dataset.name = row.name;
        detail.textContent = row.description ? `${row.label} · ${row.description}` : row.label;
        button.append(`/${row.name}`, detail);
        menu.append(button);
      });
      menu.addEventListener("mousedown", (event) => {
        const button = event.target.closest("button[data-name]");
        event.preventDefault();
        if (button) run(button.dataset.name);
      });
      box.append(menu);
      if (rows.length) move(1);
    }

    input.addEventListener("input", show);
    input.addEventListener("focus", show);
    input.addEventListener("blur", close);
    input.addEventListener("keydown", (event) => {
      if (!menu) return;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        if (menu.querySelector("button[data-name]")) move(event.key === "ArrowDown" ? 1 : -1);
      } else if (event.key === "Escape") {
        close();
      } else if ((event.key === "Enter" || event.key === "Tab") && !event.isComposing) {
        const selected = menu.querySelector("button.on");
        if (selected) { event.preventDefault(); run(selected.dataset.name); }
      }
    });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const found = /^\/(\S+)/.exec(input.value.trim());
      if (found) run(found[1]);
      else showToast("명령어를 / 로 시작해 입력해 주세요.");
    });
  }

  // 할 일·일정 상세의 탭. 상태를 바꾸면 상세를 다시 그리므로 보던 탭을 이 창에 기억해 둔다.
  const TAB_KEY = "baro.detailTab.";

  function selectTab(box, name) {
    const tabs = box.querySelectorAll(":scope > .tab-bar [data-tab]");
    if (![...tabs].some((tab) => tab.dataset.tab === name)) name = tabs[0].dataset.tab;
    tabs.forEach((tab) => tab.setAttribute("aria-selected", String(tab.dataset.tab === name)));
    box.querySelectorAll(":scope > [data-panel]").forEach((panel) => { panel.hidden = panel.dataset.panel !== name; });
    return name;
  }

  function setupTabs(root) {
    const boxes = root.matches && root.matches("[data-tabs]") ? [root] : root.querySelectorAll("[data-tabs]");
    boxes.forEach((box) => {
      // 주소로 고른 탭(?tab=)이 기억해 둔 탭보다 앞선다. 한 번만 따른다.
      const initial = box.dataset.tabInitial;
      if (initial) {
        delete box.dataset.tabInitial;
        sessionStorage.setItem(TAB_KEY + box.dataset.tabs, selectTab(box, initial));
        return;
      }
      const saved = sessionStorage.getItem(TAB_KEY + box.dataset.tabs);
      if (saved) selectTab(box, saved);
    });
  }

  // 내용 탭의 완료 요청·되돌리기처럼 의견을 적는 단추는 상태 탭을 연다.
  document.addEventListener("click", (event) => {
    const go = event.target.closest("[data-goto-tab]");
    if (!go) return;
    const box = go.closest("[data-tabs]");
    if (box) sessionStorage.setItem(TAB_KEY + box.dataset.tabs, selectTab(box, go.dataset.gotoTab));
  });

  document.addEventListener("click", (event) => {
    const tab = event.target.closest("[data-tabs] > .tab-bar [data-tab]");
    if (!tab) return;
    const box = tab.closest("[data-tabs]");
    sessionStorage.setItem(TAB_KEY + box.dataset.tabs, selectTab(box, tab.dataset.tab));
  });
  document.addEventListener("DOMContentLoaded", () => setupTabs(document));
  document.body.addEventListener("htmx:load", (event) => setupTabs(event.target));

  // 할 일 채널. 목록에서 고른 항목은 그 행 아래에 상세를 펼치고, 쓰레드는 오른쪽 창에 연다.
  // 올리기와 고치기는 팝업(task-modal)에서 한다. 서버는 채널 화면에서 저장하면 task-saved를 알린다.
  // 문서 채널의 새 문서도 같은 팝업과 알림을 쓴다.
  const taskModal = document.getElementById("task-modal");
  let taskDirty = false;
  const plainClick = (event) => !(event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button);

  function taskRow(id) {
    return document.getElementById(`task-row-${id}`);
  }

  function closeDetails() {
    document.querySelectorAll(".task-detail-slot").forEach((slot) => {
      const row = taskRow(slot.dataset.post);
      if (row) row.classList.remove("is-open");
      slot.remove();
    });
  }

  function loadDetail(id, withThread) {
    return htmx.ajax("GET", `/tasks/${id}/detail`, { target: `#task-detail-${id}`, swap: "innerHTML" }).then(() => {
      const box = document.querySelector(`#task-detail-${id} .task-detail`);
      // 좁은 화면은 쓰레드가 목록을 덮으므로 상세 안의 답글 단추로 연다.
      if (withThread && box && box.dataset.thread && window.matchMedia("(min-width: 801px)").matches) {
        htmx.ajax("GET", box.dataset.thread, { target: "#thread", swap: "innerHTML" });
      }
    });
  }

  // 할 일·소통 쓰레드의 새 답글 표시. 쓰레드를 열면 서버가 읽은 위치를 적고, 열려 있는 동안 새 답글이 오면
  // 그때도 적는다. 지금 열린 쓰레드의 행에는 새 답글 표시를 두지 않는다.
  function openThreadId() {
    const list = document.getElementById("thread-list");
    const name = list ? list.getAttribute("sse-swap") || "" : "";
    return name.startsWith("thread-") ? name.slice(7) : "";
  }

  function clearOpenThreadMark() {
    const id = openThreadId();
    if (!id) return;
    document
      .querySelectorAll(`#task-row-${id} .reply-new, #post-${id} .reply-new`)
      .forEach((badge) => badge.remove());
  }

  document.body.addEventListener("htmx:load", (event) => {
    const element = event.target;
    if (!element || !element.matches) return;
    if (element.parentElement && element.parentElement.id === "thread-list") {
      const id = openThreadId();
      if (id && document.querySelector(`#task-row-${id}, #post-${id}.post-row`)) {
        fetch(`/posts/${id}/read`, { method: "POST", headers: csrfHeaders() });
      }
    }
    clearOpenThreadMark();
  });

  // 할 일 목록의 하위 접기. 하위는 트리 순서로 부모 바로 아래에 이어 나오므로 단계(data-level)만 보고 숨긴다.
  // 접어 둔 할 일은 브라우저에 기억한다. 처음에는 모두 펼친다.
  const COLLAPSED_KEY = "baro.taskCollapsed";

  function collapsedIds() {
    try {
      return new Set(JSON.parse(localStorage.getItem(COLLAPSED_KEY) || "[]").map(String));
    } catch {
      return new Set();
    }
  }

  function saveCollapsed(ids) {
    try {
      // 오래 쌓이지 않게 최근 500개만 둔다.
      localStorage.setItem(COLLAPSED_KEY, JSON.stringify([...ids].slice(-500)));
    } catch {
      // 저장하지 못하면 이번 화면에서만 접힌다.
    }
  }

  // 프로젝트(최상위)는 처음에 접혀 있고 📁를 눌러 편다. 편 프로젝트를 따로 기억한다.
  const OPENED_KEY = "baro.taskOpened";

  function openedIds() {
    try {
      return new Set(JSON.parse(localStorage.getItem(OPENED_KEY) || "[]").map(String));
    } catch {
      return new Set();
    }
  }

  function applyTree() {
    const list = document.querySelector("#task-list.task-tree-list");
    if (!list) return;
    const collapsed = collapsedIds();
    const opened = openedIds();
    const rows = [...list.children];
    let hideBelow = Infinity;
    let previousHidden = false;
    // 펼친 프로젝트의 첫 행과 마지막으로 보이는 행에 표시를 달아 위아래를 띄운다.
    let openGroupLast = null;
    rows.forEach((item) => item.classList.remove("project-first", "project-last"));
    const closeGroup = () => {
      if (openGroupLast) openGroupLast.classList.add("project-last");
      openGroupLast = null;
    };
    rows.forEach((item, index) => {
      if (!item.matches(".task-row")) {
        // 펼친 상세 칸은 바로 위 행을 따른다.
        item.hidden = previousHidden;
        if (openGroupLast && !item.hidden) openGroupLast = item;
        return;
      }
      const level = Number(item.dataset.level || 1);
      if (level === 1) closeGroup();
      if (level <= hideBelow) hideBelow = Infinity;
      item.hidden = level > hideBelow;
      previousHidden = item.hidden;
      const next = rows.slice(index + 1).find((one) => one.matches(".task-row"));
      const hasChildren = Boolean(next && Number(next.dataset.level || 1) > level);
      item.classList.toggle("has-children", hasChildren);
      const id = item.id.replace("task-row-", "");
      const open = level === 1 ? hasChildren && opened.has(id) : !(hasChildren && collapsed.has(id));
      const toggle = item.querySelector("[data-tree-toggle]");
      if (toggle) {
        toggle.setAttribute("aria-expanded", String(open));
        if (level === 1) toggle.setAttribute("aria-label", hasChildren ? (open ? "프로젝트 하위 접기" : "프로젝트 하위 펴기") : "프로젝트");
        else toggle.setAttribute("aria-label", open ? "하위 할 일 접기" : "하위 할 일 펴기");
      }
      if (!item.hidden && !open) hideBelow = level;
      if (level === 1 && open) {
        item.classList.add("project-first");
        openGroupLast = item;
      } else if (openGroupLast && !item.hidden) {
        openGroupLast = item;
      }
    });
    closeGroup();
  }

  function toggleTree(row) {
    const id = row.id.replace("task-row-", "");
    if (Number(row.dataset.level || 1) === 1) {
      if (!row.classList.contains("has-children")) return;
      const ids = openedIds();
      if (ids.has(id)) ids.delete(id);
      else ids.add(id);
      try {
        localStorage.setItem(OPENED_KEY, JSON.stringify([...ids].slice(-500)));
      } catch {
        // 저장하지 못하면 이번 화면에서만 펼친다.
      }
    } else {
      const ids = collapsedIds();
      if (ids.has(id)) ids.delete(id);
      else ids.add(id);
      saveCollapsed(ids);
    }
    applyTree();
  }

  document.addEventListener("DOMContentLoaded", applyTree);
  document.body.addEventListener("htmx:load", () => applyTree());

  // 목록에서 할 일을 고르면 할 일 화면으로 가거나(page, 기본) 행 아래에 펼친다(inline).
  const OPEN_MODE_KEY = "baro.taskOpenMode";

  function openMode() {
    try {
      return localStorage.getItem(OPEN_MODE_KEY) === "inline" ? "inline" : "page";
    } catch {
      return "page";
    }
  }

  function markOpenMode(root) {
    const mode = openMode();
    root.querySelectorAll("[data-open-mode]").forEach((button) => {
      const on = button.dataset.openMode === mode;
      button.classList.toggle("mine", on);
      button.setAttribute("aria-pressed", String(on));
    });
  }

  function setOpenMode(mode) {
    try {
      localStorage.setItem(OPEN_MODE_KEY, mode);
    } catch {
      // 저장하지 못하면 이번 화면에서만 바꾼다.
    }
    markOpenMode(document);
    if (mode === "page") { closeDetails(); closeThread(); }
  }

  document.addEventListener("DOMContentLoaded", () => markOpenMode(document));
  document.body.addEventListener("htmx:load", (event) => {
    if (event.target.querySelectorAll) markOpenMode(event.target);
  });

  function toggleDetail(id) {
    const row = taskRow(id);
    if (!row) return;
    const opened = document.getElementById(`task-detail-${id}`);
    closeDetails();
    if (opened) { closeThread(); return; }
    const slot = document.createElement("li");
    slot.id = `task-detail-${id}`;
    slot.className = "task-detail-slot";
    slot.dataset.post = id;
    slot.innerHTML = '<p class="muted">불러오는 중…</p>';
    row.after(slot);
    row.classList.add("is-open");
    loadDetail(id, true);
  }

  // 실시간으로 바뀐 행에도 펼침 표시를 다시 붙인다.
  document.body.addEventListener("htmx:load", (event) => {
    const row = event.target;
    if (!row.matches || !row.matches(".task-row")) return;
    const next = row.nextElementSibling;
    if (next && next.matches(".task-detail-slot")) row.classList.add("is-open");
  });

  async function closeTaskModal(force) {
    if (!taskModal || !taskModal.open) return;
    if (!force && taskDirty && !(await askConfirm("입력한 내용이 사라집니다. 닫을까요?"))) return;
    taskModal.close();
    document.getElementById("task-modal-body").replaceChildren();
  }

  function openTaskModal(url) {
    const body = document.getElementById("task-modal-body");
    body.replaceChildren();
    taskDirty = false;
    htmx.ajax("GET", url, { target: "#task-modal-body", swap: "innerHTML" }).then(() => {
      if (!body.children.length) return;
      if (!taskModal.open) taskModal.showModal();
      const first = body.querySelector("input[name=title]");
      if (first) first.focus();
    });
  }

  if (taskModal) {
    taskModal.addEventListener("input", () => { taskDirty = true; });
    taskModal.addEventListener("cancel", (event) => {
      event.preventDefault();
      closeTaskModal(false);
    });
  }

  document.addEventListener("click", (event) => {
    if (!plainClick(event)) return;
    const modalLink = event.target.closest("a[data-task-modal]");
    if (modalLink && taskModal) {
      event.preventDefault();
      openTaskModal(modalLink.getAttribute("href"));
      return;
    }
    if (event.target.closest(".js-close-task-modal")) { closeTaskModal(false); return; }
    if (event.target.closest(".js-close-detail")) { closeDetails(); closeThread(); return; }
    const treeToggle = event.target.closest("[data-tree-toggle]");
    if (treeToggle) { toggleTree(treeToggle.closest(".task-row")); return; }
    const mode = event.target.closest("[data-open-mode]");
    if (mode) { setOpenMode(mode.dataset.openMode); return; }
    const item = event.target.closest("#task-box a[data-task-detail]");
    if (item && openMode() === "inline") {
      event.preventDefault();
      toggleDetail(item.dataset.taskDetail);
    }
  });

  document.body.addEventListener("task-saved", (event) => {
    const { id, created } = event.detail;
    closeTaskModal(true);
    if (created) {
      if (openMode() === "page" && document.getElementById("task-list")) {
        location.assign(`/tasks/${id}`);
        return;
      }
      // 새 할 일은 목록을 다시 불러 그 항목을 펼친다.
      const url = new URL(location.href);
      url.searchParams.set("open", id);
      location.assign(url);
      return;
    }
    const slots = document.querySelectorAll(".task-detail-slot");
    if (!slots.length) showToast("저장했습니다.");
    slots.forEach((slot) => loadDetail(slot.dataset.post, false));
  });

  document.addEventListener("DOMContentLoaded", () => {
    const url = new URL(location.href);
    const wanted = url.searchParams.get("open");
    if (!wanted) return;
    url.searchParams.delete("open");
    history.replaceState(history.state, "", url);
    // 문서 채널도 팝업에서 새 문서를 올리면 같은 방법으로 그 문서를 펼친다.
    const doc = document.getElementById(`doc-row-${wanted}`);
    if (doc) {
      toggleDocDetail(wanted);
      doc.scrollIntoView({ block: "center" });
      return;
    }
    const row = taskRow(wanted);
    if (!row || !row.closest("#task-box")) {
      // 일정은 목록에 없고 달력에만 보인다.
      showToast("저장했습니다.");
      return;
    }
    if (row.hidden) {
      // 접힌 프로젝트 아래의 새 할 일이면 그 프로젝트를 펼친다.
      let top = row.previousElementSibling;
      while (top && !(top.matches(".task-row") && top.dataset.level === "1")) top = top.previousElementSibling;
      if (top) {
        const ids = openedIds();
        ids.add(top.id.replace("task-row-", ""));
        try { localStorage.setItem(OPENED_KEY, JSON.stringify([...ids].slice(-500))); } catch { /* 이번 화면만 */ }
      }
      applyTree();
    }
    toggleDetail(wanted);
    row.scrollIntoView({ block: "center" });
  });

  // 문서 채널. 목록에서 고른 문서는 그 행 아래에 내용을 펼치고, 쓰레드는 오른쪽 창에 연다.
  function closeDocDetails() {
    document.querySelectorAll(".doc-detail-slot").forEach((slot) => {
      const row = document.getElementById(`doc-row-${slot.dataset.post}`);
      if (row) row.classList.remove("is-open");
      slot.remove();
    });
  }

  function toggleDocDetail(id) {
    const row = document.getElementById(`doc-row-${id}`);
    if (!row) return;
    const opened = document.getElementById(`doc-detail-${id}`);
    closeDocDetails();
    closeThread();
    if (opened) return;
    const slot = document.createElement("li");
    slot.id = `doc-detail-${id}`;
    slot.className = "doc-detail-slot";
    slot.dataset.post = id;
    slot.innerHTML = '<p class="muted">불러오는 중…</p>';
    row.after(slot);
    row.classList.add("is-open");
    htmx.ajax("GET", `/posts/${id}/detail`, { target: `#doc-detail-${id}`, swap: "innerHTML" }).then(() => {
      // 답글을 볼 수 있는 문서만 쓰레드를 연다. 좁은 화면은 쓰레드가 목록을 덮으므로 답글 단추로 연다.
      const box = slot.querySelector(".task-detail");
      if (slot.isConnected && box && box.dataset.thread && window.matchMedia("(min-width: 801px)").matches) {
        htmx.ajax("GET", box.dataset.thread, { target: "#thread", swap: "innerHTML" });
      }
    });
  }

  document.addEventListener("click", (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return;
    if (event.target.closest(".js-close-doc")) {
      leaveThreadDraft().then((ok) => { if (ok) { closeDocDetails(); closeThread(); } });
      return;
    }
    const item = event.target.closest("#documents a[data-doc-detail]");
    if (!item) return;
    event.preventDefault();
    toggleDocDetail(item.dataset.docDetail);
  });

  // 열린 메일의 회신 목록과 보관함 목록을 다시 불러온다. 회신 입력란과 쓰레드 창은 그대로 둔다.
  async function refreshMail() {
    document.querySelectorAll(".mail-replies-list[data-mail]").forEach((box) => {
      const compact = box.dataset.compact ? "?compact=true" : "";
      htmx.ajax("GET", `/mail/${box.dataset.mail}/replies${compact}`, { target: `#${box.id}`, swap: "innerHTML" });
    });
    const list = document.getElementById("mail-list");
    if (!list) return;
    const response = await fetch(location.href, { headers: { "HX-Request": "true" } });
    if (!response.ok) return;
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    const fresh = page.getElementById("mail-list");
    if (!fresh || !document.body.contains(list)) return;
    list.replaceWith(fresh);
    htmx.process(fresh);
    markOpenMail();
    swapMailBoxes(page);
  }

  // 보관함별 개수: 넓은 화면의 사이드바와 좁은 화면의 탭
  function swapMailBoxes(page) {
    [".mail-tabs", ".mail-boxes"].forEach((selector) => {
      const old = document.querySelector(selector);
      const next = page.querySelector(selector);
      if (old && next) old.replaceWith(next);
    });
  }

  async function refreshMailBoxes() {
    if (!document.querySelector(".mail-boxes")) return;
    const response = await fetch(location.href, { headers: { "HX-Request": "true" } });
    if (response.ok) swapMailBoxes(new DOMParser().parseFromString(await response.text(), "text/html"));
  }

  // 건의: 열린 대화 창, 건의 화면, 목록을 다시 불러온다. 쓰던 글과 펼쳐 둔 칸은 그대로 둔다.
  async function fetchPage(url) {
    const response = await fetch(url, { headers: { "HX-Request": "true" } });
    if (!response.ok) return { status: response.status, page: null };
    return { status: response.status, page: new DOMParser().parseFromString(await response.text(), "text/html") };
  }

  function busy(element) {
    return element.contains(document.activeElement) || element.querySelector("details[open]")
      || [...element.querySelectorAll("input[type=hidden][name=people]")].length > 0;
  }

  function swapIn(old, fresh) {
    if (!old || !fresh) return;
    old.replaceWith(fresh);
    htmx.process(fresh);
  }

  // 오른쪽 대화 창. 쓰던 글은 그대로 두고 목록만 바꾼다.
  async function refreshSideThread(url) {
    const { status, page } = await fetchPage(url);
    const pane = document.getElementById("thread");
    if (status === 404) closeThread();
    else if (page && pane) {
      const hadForm = Boolean(pane.querySelector("form.composer"));
      const hasForm = Boolean(page.querySelector("form.composer"));
      const list = document.getElementById("thread-list");
      if (hadForm !== hasForm) {
        pane.replaceChildren(...page.body.childNodes);
        htmx.process(pane);
      } else if (list && !busy(list)) {
        swapIn(list, page.getElementById("thread-list"));
        swapIn(pane.querySelector(".thread-root"), page.querySelector(".thread-root"));
      }
    }
  }

  // 결재: 결재함, 문서, 처리 칸, 대화. 의견을 쓰는 중이면 처리 칸은 두고 바뀌었다고 알린다.
  async function refreshEdoc() {
    const head = document.querySelector("#thread [data-edoc-thread]");
    if (head) await refreshSideThread(`/edoc/${head.dataset.edocThread}/thread`);
    const list = document.getElementById("edoc-list");
    const view = document.querySelector("[data-edoc-view]");
    const boxes = document.getElementById("edoc-boxes");
    if (!list && !view && !boxes) return;
    const { status, page } = await fetchPage(location.href);
    if (status === 404 && view) { location.href = "/edoc"; return; }
    if (!page) return;
    if (boxes) swapIn(boxes, page.getElementById("edoc-boxes"));
    if (list) {
      swapIn(list, page.getElementById("edoc-list"));
      swapIn(document.getElementById("edoc-tabs"), page.getElementById("edoc-tabs"));
      swapIn(document.getElementById("edoc-filters"), page.getElementById("edoc-filters"));
    }
    if (!view) return;
    const freshView = page.querySelector("[data-edoc-view]");
    if (freshView && freshView.textContent !== view.textContent) swapIn(view, freshView);
    const actions = document.querySelector("[data-edoc-actions]");
    const fresh = page.querySelector("[data-edoc-actions]");
    if (!actions || !fresh || actions.dataset.state === fresh.dataset.state) return;
    const writing = busy(actions) || [...actions.querySelectorAll("textarea")].some((one) => one.value.trim());
    // 접수 부서를 고르는 칸은 edoc.js가 화면을 열 때 준비하므로 바꿔 끼우지 않는다.
    if (writing || actions.querySelector(".edoc-handoff") || fresh.querySelector(".edoc-handoff")) {
      document.querySelector(".edoc-stale").hidden = false;
    } else {
      swapIn(actions, fresh);
    }
  }

  async function refreshSuggest() {
    const head = document.querySelector("#thread [data-suggest-thread]");
    if (head) await refreshSideThread(`/suggest/${head.dataset.suggestThread}/thread`);
    const list = document.getElementById("suggest-list");
    const view = document.querySelector("[data-suggest-view]");
    if (!list && !view) return;
    const { status, page } = await fetchPage(location.href);
    if (status === 404 && view) { location.href = "/suggest"; return; }
    if (!page) return;
    if (list) swapIn(list, page.getElementById("suggest-list"));
    if (view) {
      swapIn(view, page.querySelector("[data-suggest-view]"));
      const manage = document.querySelector(".suggest-manage");
      const fresh = page.querySelector(".suggest-manage");
      if (manage && fresh && !busy(manage)) swapIn(manage, fresh);
    }
  }

  // 메일 보관함. 고른 메일은 채널의 쓰레드처럼 오른쪽 창에 연다. 연 메일을 다시 누르면 닫는다.
  document.addEventListener("click", (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return;
    const item = event.target.closest("#mail-list a[data-mail-detail]");
    if (!item) return;
    event.preventDefault();
    const open = document.querySelector("#thread [data-mail-open]");
    if (open && open.dataset.mailOpen === item.dataset.mailDetail) {
      leaveThreadDraft().then((ok) => { if (ok) closeThread(); });
      return;
    }
    htmx.ajax("GET", `/mail/${item.dataset.mailDetail}/detail`, { target: "#thread", swap: "innerHTML" });
  });

  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll(".work-composer").forEach(setupWorkComposer);
  });
  document.addEventListener("DOMContentLoaded", scrollTimeline);
  scrollTimeline();
})();
