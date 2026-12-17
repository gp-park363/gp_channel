// 결재 양식 편집기. 값은 서버가 다시 검사한다. 문구는 textContent로만 넣는다.
(function () {
  const form = document.getElementById("edoc-editor");
  if (!form) return;
  const { attachPeopleSearch, personText, iconButton, spacer } = window.baroPeople;
  const data = JSON.parse(document.getElementById("edoc-data").textContent);
  const { limits, definition } = data;
  const part = (name) => form.querySelector(`[data-part="${name}"]`);
  // 화면에서는 사람을 이름까지 들고 있다가 보낼 때 번호로 바꾼다.
  const toRows = (ids) => (ids || []).map((id) => data.people[id]).filter(Boolean);
  definition.references = toRows(definition.references);
  definition.steps.forEach((step) => { step.people = toRows(step.people); });
  // 계산 열이 셈할 열은 화면에서는 열 자체를 들고 있다가 보낼 때 순번으로 바꾼다.
  // 그래야 새로 더한 열도 바로 고르고, 열의 순서를 바꿔도 이어진다.
  definition.fields.filter((field) => field.kind === "table").forEach((field) => (field.columns || []).forEach((column) => {
    if (column.kind !== "formula") return;
    ["left", "right"].forEach((name) => { column[name] = field.columns.find((one) => one.key === column[name]) || null; });
  }));
  let dirty = false;

  function make(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    Object.assign(node, props);
    node.append(...children);
    return node;
  }

  function changed() { dirty = true; }

  function textInput(target, name, label, props = {}) {
    const input = make("input", { value: target[name] == null ? "" : target[name], ...props });
    input.setAttribute("aria-label", label);
    if (!input.placeholder) input.placeholder = label;
    input.addEventListener("input", () => { target[name] = input.value; changed(); });
    return input;
  }

  function choice(target, name, label, options, after) {
    const rows = Array.isArray(options) ? options : Object.entries(options);
    const select = make("select", {}, ...rows.map(([value, text]) => make("option", { value, textContent: text })));
    select.value = target[name] == null ? "" : target[name];
    select.setAttribute("aria-label", label);
    select.addEventListener("change", () => {
      target[name] = select.value;
      changed();
      if (after) after();
    });
    return select;
  }

  function departmentChoice(target, label) {
    const select = choice(target, "department_id", label,
      [["", "부서를 고르세요"], ...data.departments.map((row) => [String(row.id), row.name + (row.hasHead ? "" : " (부서장 없음)")])]);
    select.addEventListener("change", () => { target.department_id = select.value ? Number(select.value) : null; });
    return select;
  }

  function check(target, name, label, after) {
    const box = make("input", { type: "checkbox", checked: Boolean(target[name]) });
    box.addEventListener("change", () => { target[name] = box.checked; changed(); if (after) after(); });
    return make("label", { className: "check" }, box, label);
  }

  function labeled(text, node) {
    return make("label", {}, make("span", { textContent: text }), node);
  }

  function lines(target, name, label) {
    const area = make("textarea", { rows: 3, value: (target[name] || []).join("\n"), placeholder: "선택지를 한 줄에 하나씩", className: "wide" });
    area.setAttribute("aria-label", label);
    area.addEventListener("input", () => { target[name] = area.value.split("\n").map((one) => one.trim()).filter(Boolean); changed(); });
    return area;
  }

  function move(rows, index, other) {
    [rows[index], rows[other]] = [rows[other], rows[index]];
    changed();
    draw();
  }

  function remove(rows, index) {
    rows.splice(index, 1);
    changed();
    draw();
  }

  function buttons(rows, index, label) {
    return [
      iconButton("▲", `${label} 위로`, index === 0, () => move(rows, index, index - 1)),
      iconButton("▼", `${label} 아래로`, index === rows.length - 1, () => move(rows, index, index + 1)),
      iconButton("빼기", `${label} 빼기`, false, () => remove(rows, index)),
    ];
  }

  function redraw() { changed(); draw(); }

  function peopleBox(target, name, label, max) {
    target[name] = target[name] || [];
    const rows = make("ul", { className: "line-steps" });
    const input = make("input", { type: "search", autocomplete: "off", placeholder: "이름, 이메일, 소속으로 추가" });
    input.setAttribute("aria-label", `${label} 사람 추가`);
    const search = make("div", { className: "line-search" }, input);
    function drawPeople() {
      rows.replaceChildren(...target[name].map((person, index) => make("li", {}, ...personText(person), spacer(),
        iconButton("빼기", `${person.name} 빼기`, false, () => { target[name].splice(index, 1); changed(); drawPeople(); }))));
    }
    attachPeopleSearch(search, form.dataset.people, () => target[name], (person) => {
      if (max === 1) target[name] = [person];
      else if (target[name].length < max) target[name].push(person);
      changed();
      drawPeople();
    });
    drawPeople();
    return make("div", { className: "people-picker" }, rows, search);
  }

  function numberSettings(target) {
    return [
      textInput(target, "unit", "단위", { maxLength: 20 }),
      textInput(target, "min", "최소", { inputMode: "decimal" }),
      textInput(target, "max", "최대", { inputMode: "decimal" }),
      textInput(target, "decimals", "소수 자릿수", { type: "number", min: 0, max: 6 }),
    ];
  }

  // 계산 열이 셈할 수 있는 열: 숫자·금액 열과 자기보다 앞의 계산 열
  function operand(rows, column, name, label, allowConstant) {
    const at = rows.indexOf(column);
    const usable = rows.filter((one, index) => one !== column
      && (one.kind === "number" || one.kind === "money" || (one.kind === "formula" && index < at)));
    const select = make("select", {}, make("option", { value: "", textContent: allowConstant ? "고정 수" : "열을 고르세요" }),
      ...usable.map((one) => make("option", { value: String(rows.indexOf(one)), textContent: one.label || `${rows.indexOf(one) + 1}번째 열` })));
    select.value = usable.includes(column[name]) ? String(rows.indexOf(column[name])) : "";
    select.setAttribute("aria-label", label);
    select.addEventListener("change", () => { column[name] = select.value ? rows[Number(select.value)] : null; redraw(); });
    return select;
  }

  function formulaSettings(rows, column) {
    column.op = column.op || "*";
    column.result = column.result || "number";
    const parts = [
      operand(rows, column, "left", "계산할 첫 열", false),
      choice(column, "op", "셈", data.formulaOps),
      operand(rows, column, "right", "계산할 둘째 열", true),
    ];
    if (!column.right) parts.push(textInput(column, "constant", "고정 수", { inputMode: "decimal" }));
    parts.push(choice(column, "result", "결과 종류", data.formulaResults, redraw));
    if (column.result === "number") {
      parts.push(textInput(column, "unit", "단위", { maxLength: 20 }),
        textInput(column, "decimals", "소수 자릿수", { type: "number", min: 0, max: 6 }));
    }
    return [make("div", { className: "row wrap" }, ...parts),
      make("p", { className: "muted", textContent: "기안자는 입력하지 않고, 같은 행의 값으로 자동 계산됩니다. 금액은 원 단위로 반올림합니다." })];
  }

  function columnRow(rows, column, index) {
    const row = make("li", { className: "flow-item" }, make("div", { className: "flow-item-head" },
      textInput(column, "label", "열 이름", { maxLength: 50 }),
      choice(column, "kind", "열 종류", data.columnKinds, redraw),
      ...(column.kind === "formula" ? [] : [check(column, "required", "필수")]),
      ...buttons(rows, index, column.label || "열")));
    const more = make("div", { className: "flow-item-more" });
    if (column.kind === "select") more.append(lines(column, "options", "선택지"));
    if (column.kind === "number") more.append(...numberSettings(column));
    if (column.kind === "formula") more.append(...formulaSettings(rows, column));
    if (more.children.length) row.append(more);
    return row;
  }

  function fieldRow(field, index) {
    const rows = definition.fields;
    const row = make("li", { className: "flow-item" }, make("div", { className: "flow-item-head" },
      textInput(field, "label", "항목 이름", { maxLength: 50 }),
      choice(field, "kind", "항목 종류", data.fieldKinds, redraw),
      check(field, "required", "필수"),
      ...buttons(rows, index, field.label || "항목")));
    const more = make("div", { className: "flow-item-more" }, textInput(field, "help", "도움말 (선택)", { maxLength: 200, className: "wide" }));
    row.append(more);
    if (field.kind === "select" || field.kind === "multiselect") more.append(lines(field, "options", "선택지"));
    else if (field.kind === "number") more.append(...numberSettings(field));
    else if (field.kind === "person") {
      field.scope = field.scope || "all";
      more.append(choice(field, "scope", "고를 수 있는 사람", data.personScopes, redraw), check(field, "multiple", "여러 명 허용"));
      if (field.scope === "listed") more.append(departmentChoice(field, "사용자를 고를 부서"));
    } else if (field.kind === "markdown") {
      const area = make("textarea", { rows: 2, value: field.template || "", placeholder: "기본 형식 (선택)", className: "wide" });
      area.setAttribute("aria-label", "기본 형식");
      area.addEventListener("input", () => { field.template = area.value; changed(); });
      more.append(area);
    } else if (field.kind === "table") {
      field.columns = field.columns || [];
      const add = make("button", { type: "button", className: "link", textContent: "+ 열 추가" });
      add.disabled = field.columns.length >= limits.columns;
      add.addEventListener("click", () => { field.columns.push({ kind: "text", label: "", required: false }); redraw(); });
      row.append(make("ul", { className: "flow-items edoc-columns" }, ...field.columns.map((one, at) => columnRow(field.columns, one, at))),
        make("div", { className: "row wrap" }, add, check(field, "subtotal", "첫 열이 같은 행끼리 부분합 보이기")));
    }
    return row;
  }

  function stepRow(step, index) {
    const rows = definition.steps;
    const row = make("li", { className: "flow-step" }, make("div", { className: "flow-step-head" },
      make("b", { textContent: String(index + 1) }),
      make("span", { className: "tag blue", textContent: data.stepKinds[step.kind] }),
      textInput(step, "label", "단계 이름", { maxLength: 50 }),
      ...buttons(rows, index, step.label || "단계")));
    const controls = make("div", { className: "row wrap" }, choice(step, "assign", "사람을 정하는 방법", data.assignKinds, redraw));
    row.append(controls);
    if (step.assign === "dept_head") controls.append(departmentChoice(step, "부서"));
    if (step.assign === "pick") {
      step.scope = step.scope || "all";
      controls.append(choice(step, "scope", "고를 수 있는 사람", data.pickScopes, redraw), check(step, "optional", "비워도 됨"));
    }
    if (step.assign === "user") row.append(peopleBox(step, "people", step.label, step.kind === "approve" ? 1 : limits.people));
    if (step.assign === "pick" && step.scope === "list") row.append(peopleBox(step, "people", step.label, limits.people));
    return row;
  }

  // 고른 소속의 번호를 target[name]에 담는 체크 목록
  function departmentChecks(target, name) {
    return data.departments.map((row) => {
      const box = make("input", { type: "checkbox", checked: target[name].includes(row.id) });
      box.addEventListener("change", () => {
        target[name] = target[name].filter((one) => one !== row.id);
        if (box.checked) target[name].push(row.id);
        changed();
      });
      return make("label", { className: "check" }, box, row.name);
    });
  }

  // 연계 결재: 다음 양식과 넘겨줄 항목. 종류가 같은 항목끼리만 잇는다.
  function drawNext(area, handoff) {
    handoff.mapping = handoff.mapping || [];
    const select = make("select", {}, make("option", { value: "", textContent: "양식을 고르세요" }),
      ...data.nextForms.map((one) => make("option", { value: one.id, textContent: one.name })));
    select.value = handoff.next_form_id || "";
    select.addEventListener("change", () => {
      handoff.next_form_id = select.value ? Number(select.value) : null;
      const picked = data.nextForms.find((one) => one.id === handoff.next_form_id);
      // 이름과 종류가 같은 항목은 미리 이어 둔다.
      handoff.mapping = !picked ? [] : picked.fields.flatMap((to) => {
        const from = mine().find((one) => one.label === to.label && one.kind === to.kind);
        return from ? [{ from: from.key, to: to.key }] : [];
      });
      changed();
      drawHandoff();
    });
    area.append(labeled("다음 양식", select));
    const target = data.nextForms.find((one) => one.id === handoff.next_form_id);
    if (!target) return;
    area.append(make("span", { className: "field-label", textContent: "넘겨줄 항목" }),
      make("p", { className: "muted", textContent: "다음 문서의 항목을 이 양식의 값으로 채웁니다. 기안할 때 고칠 수 있습니다. 새로 더한 항목은 초안을 저장한 뒤에 고를 수 있습니다." }));
    target.fields.filter((to) => !data.unmappedKinds.includes(to.kind)).forEach((to) => {
      const pair = handoff.mapping.find((one) => one.to === to.key);
      const same = mine().filter((one) => one.kind === to.kind);
      const from = make("select", {}, make("option", { value: "", textContent: "비워 둠" }),
        ...same.map((one) => make("option", { value: one.key, textContent: one.label })));
      from.value = pair && same.some((one) => one.key === pair.from) ? pair.from : "";
      from.addEventListener("change", () => {
        handoff.mapping = handoff.mapping.filter((one) => one.to !== to.key);
        if (from.value) handoff.mapping.push({ from: from.value, to: to.key });
        changed();
      });
      area.append(labeled(`${to.label} (${data.fieldKinds[to.kind]}) ←`, from));
    });
  }

  // 저장되어 번호가 있는 항목만 이을 수 있다. 종류를 바꾼 항목은 저장하면 번호가 바뀐다.
  const savedKinds = Object.fromEntries(definition.fields.map((one) => [one.key, one.kind]));
  function mine() {
    return definition.fields.filter((one) => one.key && savedKinds[one.key] === one.kind);
  }

  function drawHandoff() {
    const area = part("handoff");
    const kind = make("select", {}, make("option", { value: "", textContent: "전달 없음(부서 내부 결재)" }),
      make("option", { value: "receive", textContent: "수신 처리(다른 부서가 접수해 처리)" }),
      make("option", { value: "next", textContent: "연계 결재(다른 부서가 다음 문서를 기안)" }));
    kind.value = definition.handoff ? definition.handoff.kind : "";
    kind.addEventListener("change", () => {
      const before = definition.handoff || { assign: "fixed", departments: [], pick_person: false };
      definition.handoff = kind.value ? { ...before, kind: kind.value, mapping: before.mapping || [] } : null;
      changed();
      drawHandoff();
    });
    area.replaceChildren(labeled("전달 방식", kind));
    const handoff = definition.handoff;
    if (!handoff) return;
    area.append(labeled("접수 부서", choice(handoff, "assign", "접수 부서를 정하는 방법", data.handoffAssigns, () => { handoff.departments = []; drawHandoff(); })));
    if (handoff.assign === "fixed") {
      const target = { department_id: handoff.departments[0] };
      const select = departmentChoice(target, "접수 부서");
      select.addEventListener("change", () => { handoff.departments = select.value ? [Number(select.value)] : []; });
      area.append(select);
    } else {
      area.append(make("details", { open: handoff.departments.length > 0 },
        make("summary", { textContent: "고를 수 있는 부서 (고르지 않으면 전체)" }), ...departmentChecks(handoff, "departments")));
    }
    area.append(check(handoff, "pick_person", "기안자가 접수자를 고를 수 있음"));
    if (handoff.kind === "next") drawNext(area, handoff);
  }

  function drawBasic() {
    const departments = make("details", {}, make("summary", { textContent: "기안할 수 있는 소속" }));
    const names = data.departments.filter((row) => definition.departments.includes(row.id)).map((row) => row.name);
    departments.append(make("p", { className: "muted", textContent: "고르지 않으면 모두 기안합니다. 고른 소속의 하위 소속도 기안할 수 있습니다." }),
      ...departmentChecks(definition, "departments"));
    departments.open = names.length > 0;
    part("basic").replaceChildren(
      labeled("이름", textInput(definition, "name", "양식 이름", { maxLength: 100 })),
      labeled("설명", textInput(definition, "description", "양식을 고를 때 보이는 설명 (선택)", { maxLength: 200 })),
      labeled("문서번호 머리글", textInput(definition, "code", "예: PR", { maxLength: 10 })),
      labeled("보존 연한(년)", textInput(definition, "retention_years", "보존 연한", { type: "number", min: 1, max: 100 })),
      labeled("열람 범위", choice(definition, "visibility", "열람 범위", data.visibilities)),
      departments);
  }

  function drawGuide() {
    const guide = make("textarea", { value: definition.guide || "", rows: 6, maxLength: limits.guide });
    guide.placeholder = "작성할 때 주의할 점이나 준비할 서류를 적어 주세요. 예:\n- 사용 예정일 3일 전까지 올려 주세요.\n- **진단서**가 필요한 경우 첨부해 주세요.";
    guide.addEventListener("input", () => { definition.guide = guide.value; changed(); });
    part("guide").replaceChildren(
      labeled("제목 도움말", textInput(definition, "title_help", "제목 아래에 보입니다 (선택). 예: 연차 신청 (12/14~12/15)", { maxLength: 200 })),
      labeled("작성 시 주의사항 (선택, 마크다운 사용 가능)", guide));
  }

  function draw() {
    part("fields").replaceChildren(...definition.fields.map(fieldRow));
    part("steps").replaceChildren(...definition.steps.map(stepRow));
    part("line-options").replaceChildren(
      check(definition, "allow_extra", "기안자가 결재자·합의자를 더할 수 있음"),
      check(definition, "self_complete", "기안자 본인 완료 (결재 단계 없이 상신하면 바로 승인)"),
      make("span", { className: "field-label", textContent: "항상 참조할 사람 (선택)" }),
      peopleBox(definition, "references", "참조자", limits.people));
    form.querySelector('[data-add="field"]').disabled = definition.fields.length >= limits.fields;
    form.querySelectorAll('[data-add="approve"], [data-add="agree"]').forEach((button) => { button.disabled = definition.steps.length >= limits.steps; });
  }

  form.querySelector('[data-add="field"]').addEventListener("click", () => {
    definition.fields.push({ kind: "text", label: "", required: false, help: "" });
    redraw();
    part("fields").lastElementChild.querySelector("input").focus();
  });
  ["approve", "agree"].forEach((kind) => {
    form.querySelector(`[data-add="${kind}"]`).addEventListener("click", () => {
      definition.steps.push({ kind, assign: "pick", label: data.stepKinds[kind], scope: "all", people: [], optional: false });
      redraw();
    });
  });

  // 저장과 발행은 편집 내용을 한 덩어리로 보낸다.
  document.body.addEventListener("htmx:configRequest", (event) => {
    if (!form.contains(event.detail.elt) || !/\/(draft|publish)$/.test(event.detail.path)) return;
    const ids = (rows) => (rows || []).map((person) => person.id);
    const index = (columns, one) => (columns.includes(one) ? columns.indexOf(one) : null);
    const fields = definition.fields.map((field) => (field.kind !== "table" ? field : {
      ...field,
      columns: (field.columns || []).map(({ left, right, ...one }) => (one.kind !== "formula" ? one
        : { ...one, left: index(field.columns, left), right: index(field.columns, right) })),
    }));
    const payload = JSON.stringify({
      ...definition,
      fields,
      references: ids(definition.references),
      steps: definition.steps.map((step) => ({ ...step, people: ids(step.people) })),
    });
    if (event.detail.parameters.set) event.detail.parameters.set("data", payload);
    else event.detail.parameters.data = payload;
  });
  // 저장에 성공하면 화면을 새로 고친다. 그 전에 떠날지 묻지 않게 한다.
  document.body.addEventListener("htmx:beforeOnLoad", (event) => {
    if (form.contains(event.detail.elt) && event.detail.xhr.status < 400) dirty = false;
  });
  form.addEventListener("submit", (event) => event.preventDefault());
  window.addEventListener("beforeunload", (event) => { if (dirty) event.preventDefault(); });
  drawBasic();
  drawGuide();
  drawHandoff();
  draw();
})();
