// 결재 기안 화면: 금액, 표, 결재선. 값은 서버가 다시 검사한다. 문구는 textContent로만 넣는다.
(function () {
  const { attachPeopleSearch, personText, iconButton, spacer } = window.baroPeople;

  function make(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    Object.assign(node, props);
    node.append(...children);
    return node;
  }

  // 기안 화면의 탭(app.js). 빠뜨린 필수 항목이 다른 탭에 있으면 그 탭을 먼저 연다.
  const draft = document.getElementById("edoc-form");
  if (draft) {
    let shown = false;
    draft.addEventListener("invalid", (event) => {
      if (shown) return;
      shown = true;
      setTimeout(() => { shown = false; });
      const panel = event.target.closest("[data-panel]");
      if (panel && panel.hidden) draft.querySelector(`[data-tab="${panel.dataset.panel}"]`).click();
    }, true);
    draft.addEventListener("click", (event) => {
      const go = event.target.closest("[data-goto-tab]");
      if (!go) return;
      const tab = draft.querySelector(`[data-tab="${go.dataset.gotoTab}"]`);
      tab.focus({ preventScroll: true });
      tab.scrollIntoView({ block: "center" });
    });
  }

  // 금액: 숫자만 남기고 천 단위 쉼표를 넣는다.
  function comma(text) {
    const sign = text.trim().startsWith("-") ? "-" : "";
    const digits = text.replace(/\D/g, "");
    return digits ? sign + digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",") : "";
  }

  function setupMoney(input) {
    input.value = comma(input.value);
    input.addEventListener("change", () => { input.value = comma(input.value); });
  }
  document.querySelectorAll("input[data-money]").forEach(setupMoney);

  // 링크: www로 시작하는 주소에는 https://를 붙여 준다.
  function setupLink(input) {
    input.addEventListener("change", () => {
      const text = input.value.trim();
      input.value = /^www\./i.test(text) ? `https://${text}` : text;
    });
  }
  document.querySelectorAll("input[data-link]").forEach(setupLink);

  // 표. 계산 열과 합계는 입력할 때마다 다시 낸다. 저장되는 값은 서버가 다시 계산한다.
  function setupTable(box) {
    const columns = JSON.parse(box.dataset.columns);
    const rows = JSON.parse(box.dataset.rows);
    const hidden = box.querySelector("input[type=hidden]");
    const body = make("tbody");
    const foot = make("tfoot");
    const numeric = (column) => ["number", "money", "formula"].includes(column.kind);
    const entered = columns.filter((column) => column.kind !== "formula");
    let outputs = [];
    if (!rows.length) rows.push({});
    // 좁은 화면은 행을 세로로 펼치므로 칸마다 이름을 붙인다.
    function labeled(column, props, ...children) {
      const node = make("td", props, ...children);
      node.dataset.label = column.label + (column.unit ? ` (${column.unit})` : "") + (column.required && children.length ? " *" : "");
      return node;
    }

    function toNumber(text) {
      const value = String(text == null ? "" : text).replace(/,/g, "").trim();
      return value === "" || Number.isNaN(Number(value)) ? null : Number(value);
    }

    // 소수가 있으면 자릿수 오차가 보이지 않게 반올림한다.
    function shown(column, value) {
      if (value === "" || value == null) return "";
      const text = Number(value).toLocaleString("ko-KR", { maximumFractionDigits: 6 });
      return column.kind === "formula" && column.result === "money" ? `${text}원` : text;
    }

    function compute(row) {
      columns.filter((column) => column.kind === "formula").forEach((column) => {
        const a = column.left ? toNumber(row[column.left]) : null;
        const b = column.right ? toNumber(row[column.right]) : toNumber(column.constant);
        let value = "";
        if (a !== null && b !== null && !(column.op === "/" && b === 0)) {
          const scale = 10 ** (column.result === "money" ? 0 : column.decimals || 0);
          value = String(Math.round({ "*": a * b, "/": a / b, "+": a + b, "-": a - b }[column.op] * scale) / scale);
        }
        row[column.key] = value;
      });
    }

    function sumRow(name, picked, className) {
      const cells = columns.map((column, index) => {
        if (!numeric(column)) return make("td", { textContent: index === 0 ? name : "" });
        const sum = picked.reduce((total, row) => total + (toNumber(row[column.key]) || 0), 0);
        return labeled(column, { className: "num", textContent: shown(column, sum) });
      });
      return make("tr", { className }, ...cells, make("td"));
    }

    // 부분합: 첫 열이 같은 행끼리. 선택 열은 선택지 순서, 아니면 처음 나온 순서, 빈 값은 맨 뒤.
    function groups() {
      const first = columns[0];
      if (box.dataset.subtotal === undefined || !first) return [];
      const found = new Map();
      rows.filter((row) => entered.some((column) => String(row[column.key] || "").trim()))
        .forEach((row) => {
          const name = String(row[first.key] || "").trim();
          if (!found.has(name)) found.set(name, []);
          found.get(name).push(row);
        });
      if (found.size < 2) return [];
      const options = first.options || [];
      const rank = (name) => (options.includes(name) ? options.indexOf(name) : options.length);
      return [...found.keys()]
        .sort((a, b) => (a === "") - (b === "") || rank(a) - rank(b))
        .map((name) => [name || "(빈 값)", found.get(name)]);
    }

    function store() {
      rows.forEach(compute);
      outputs.forEach(([node, row, column]) => { node.textContent = shown(column, row[column.key]); });
      hidden.value = JSON.stringify(rows);
      if (!columns.some(numeric)) return;
      foot.replaceChildren(
        ...groups().map(([name, picked]) => sumRow(`${name} 소계`, picked, "edoc-subtotal")),
        sumRow("합계", rows));
    }

    function cell(row, column, number) {
      if (column.kind === "formula") {
        const node = make("output", { className: "num" });
        node.setAttribute("aria-label", `${number}행 ${column.label}`);
        outputs.push([node, row, column]);
        return labeled(column, { className: "num" }, node);
      }
      let input;
      if (column.kind === "select") {
        input = make("select", {}, make("option", { value: "", textContent: "고르세요" }),
          ...column.options.map((one) => make("option", { value: one, textContent: one })));
      } else {
        input = make("input", { type: { date: "date", link: "url" }[column.kind] || "text", maxLength: column.kind === "link" ? 2000 : 200 });
        if (column.kind === "link") { input.placeholder = "https://"; setupLink(input); }
        if (numeric(column)) { input.inputMode = "decimal"; input.className = "num"; }
      }
      input.value = row[column.key] || "";
      input.setAttribute("aria-label", `${number}행 ${column.label}`);
      if (column.kind === "money") setupMoney(input);
      const save = () => { row[column.key] = input.value; store(); };
      input.addEventListener("input", save);
      input.addEventListener("change", save);
      return labeled(column, {}, input);
    }

    function draw() {
      outputs = [];
      body.replaceChildren(...rows.map((row, index) => make("tr", {},
        ...columns.map((column) => cell(row, column, index + 1)),
        make("td", {}, iconButton("빼기", `${index + 1}행 빼기`, rows.length === 1, () => { rows.splice(index, 1); draw(); })))));
      store();
    }

    const head = columns.map((column) => make("th", { scope: "col", className: numeric(column) ? "num" : "", textContent: column.label + (column.unit ? ` (${column.unit})` : "") },
      ...(column.required ? [make("b", { className: "required", textContent: " 필수" })] : [])));
    box.querySelector(".edoc-table-scroll").append(
      make("table", {}, make("thead", {}, make("tr", {}, ...head, make("th", { textContent: "" }))), body, foot));
    box.querySelector("[data-add-row]").addEventListener("click", () => {
      rows.push({});
      draw();
      body.lastElementChild.querySelector("input, select").focus();
    });
    draw();
  }
  document.querySelectorAll(".edoc-table").forEach(setupTable);

  // 접수 부서를 고르면 기본 접수자와 고를 수 있는 팀원을 보여 준다.
  document.querySelectorAll(".edoc-handoff").forEach((area) => {
    const select = area.querySelector("select");
    const note = area.querySelector("[data-default]");
    const team = area.querySelector("[data-team]");
    const chosen = new Set(JSON.parse(area.dataset.people));
    let serial = 0;
    async function load() {
      serial += 1;
      const current = serial;
      const id = select ? select.value : area.dataset.department;
      note.textContent = "";
      team.hidden = true;
      team.querySelector("div").replaceChildren();
      if (!id) return;
      const response = await fetch(`${area.dataset.url}?department_id=${id}`);
      if (!response.ok || current !== serial) return;
      const data = await response.json();
      note.textContent = data.default.length ? `기본 접수자: ${data.default.join(", ")}` : "이 부서에는 접수자나 부서장이 없습니다.";
      team.querySelector("div").replaceChildren(...data.team.map((one) =>
        make("label", { className: "check" },
          make("input", { type: "checkbox", name: "handoff_people", value: one.id, checked: chosen.has(one.id) }), one.name)));
      team.hidden = !data.team.length;
    }
    if (select) select.addEventListener("change", () => { chosen.clear(); load(); });
    load();
  });

  // 결재선. 양식의 단계는 빼거나 서로 순서를 바꿀 수 없고, 더한 단계만 옮긴다.
  const box = document.querySelector(".edoc-line");
  if (!box) return;
  const list = box.querySelector(".edoc-line-steps");
  const hidden = box.querySelector("input[name=line]");
  const max = Number(box.dataset.max);
  const steps = JSON.parse(box.dataset.steps);
  const kinds = { approve: "결재", agree: "합의" };
  const department = document.querySelector("[data-edoc-department]");

  function store() {
    hidden.value = JSON.stringify(steps.map((step) => {
      const people = step.mode === "fixed" ? [] : step.people.map((one) => one.id);
      return step.key ? { key: step.key, people } : { kind: step.kind, people };
    }));
  }

  function swap(index, other) {
    [steps[index], steps[other]] = [steps[other], steps[index]];
    draw();
  }

  function picker(step) {
    const rows = make("ul", { className: "line-steps" });
    const input = make("input", { type: "search", autocomplete: "off", placeholder: "이름, 이메일, 소속으로 찾기" });
    input.setAttribute("aria-label", `${step.label} ${kinds[step.kind]}자 찾기`);
    const search = make("div", { className: "line-search" }, input);
    function drawPeople() {
      rows.replaceChildren(...step.people.map((person, index) => make("li", {}, ...personText(person), spacer(),
        iconButton("빼기", `${person.name} 빼기`, false, () => { step.people.splice(index, 1); drawPeople(); }))));
      store();
    }
    const url = step.key ? `${box.dataset.stepPeople}?step=${step.key}` : box.dataset.people;
    attachPeopleSearch(search, url, () => step.people, (person) => {
      if (step.kind === "approve") step.people = [person];
      else if (step.people.length < max) step.people.push(person);
      drawPeople();
    });
    drawPeople();
    return [rows, search];
  }

  function stepRow(step, index) {
    const head = make("div", { className: "flow-step-head" },
      make("b", { textContent: String(index + 1) }),
      make("span", { className: "tag blue", textContent: kinds[step.kind] }),
      make("strong", { textContent: step.label }));
    if (step.mode === "pick" && step.optional) head.append(make("small", { className: "muted", textContent: "선택" }));
    if (step.mode === "extra") {
      head.append(spacer(),
        iconButton("▲", `${index + 1}단계 위로`, index === 0, () => swap(index, index - 1)),
        iconButton("▼", `${index + 1}단계 아래로`, index === steps.length - 1, () => swap(index, index + 1)),
        iconButton("빼기", `${index + 1}단계 빼기`, false, () => { steps.splice(index, 1); draw(); }));
    }
    const row = make("li", { className: "flow-step" }, head);
    if (step.mode === "fixed") {
      if (step.people.length) {
        row.append(make("ul", { className: "line-steps" }, ...step.people.map((person) => make("li", {}, ...personText(person)))));
      }
      if (step.note) row.append(make("p", { className: "muted", textContent: step.note }));
      if (step.error) row.append(make("p", { className: "reject-reason", textContent: step.error }));
    } else {
      row.append(...picker(step));
    }
    return row;
  }

  function draw() {
    list.replaceChildren(...steps.map(stepRow));
    store();
  }

  box.querySelectorAll("[data-add-line]").forEach((button) => {
    button.addEventListener("click", () => {
      steps.push({ key: "", kind: button.dataset.addLine, label: "추가", mode: "extra", people: [], note: "", error: "" });
      draw();
      list.lastElementChild.querySelector("input").focus();
    });
  });

  if (department) {
    let serial = 0;
    department.addEventListener("change", async () => {
      serial += 1;
      const current = serial;
      const response = await fetch(`${box.dataset.url}?department_id=${department.value}`);
      if (!response.ok || current !== serial) return;
      (await response.json()).forEach((fresh) => {
        const step = steps.find((one) => one.key === fresh.key);
        if (step && step.mode === "fixed") Object.assign(step, { people: fresh.people, note: fresh.note, error: fresh.error });
      });
      draw();
    });
  }
  draw();
})();
