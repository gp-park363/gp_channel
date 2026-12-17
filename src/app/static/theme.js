// 화면 테마. <head>에서 defer 없이 불러 첫 그림부터 맞는 색으로 그린다.
// 고른 값은 이 기기의 브라우저에 기억한다. 값이 없으면 기기(OS) 설정을 따른다.
(() => {
  const KEY = "baro.theme";
  const CHOICES = ["system", "light", "dark"];
  const media = window.matchMedia("(prefers-color-scheme: dark)");

  function choice() {
    try {
      const saved = localStorage.getItem(KEY);
      return CHOICES.includes(saved) ? saved : "system";
    } catch {
      return "system";
    }
  }

  function apply() {
    const picked = choice();
    const dark = picked === "dark" || (picked === "system" && media.matches);
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    document.querySelectorAll("[data-theme-toggle]").forEach((button) => {
      const label = dark ? "밝은 화면으로 바꾸기" : "어두운 화면으로 바꾸기";
      button.setAttribute("aria-label", label);
      button.title = label;
    });
    document.querySelectorAll("[data-theme-choice]").forEach((button) => {
      const on = button.dataset.themeChoice === picked;
      button.classList.toggle("mine", on);
      button.setAttribute("aria-pressed", String(on));
    });
  }

  function set(value) {
    try {
      if (value === "system") localStorage.removeItem(KEY);
      else localStorage.setItem(KEY, value);
    } catch {
      // 저장하지 못하면 이번 화면에서만 바꾼다.
    }
    apply();
  }

  apply();
  media.addEventListener("change", apply);
  // 다른 탭이나 업무 화면(iframe)에서 바꾸면 여기도 따라간다.
  window.addEventListener("storage", (event) => { if (event.key === KEY || event.key === null) apply(); });
  document.addEventListener("DOMContentLoaded", apply);
  document.addEventListener("htmx:load", apply);
  document.addEventListener("click", (event) => {
    const toggle = event.target.closest && event.target.closest("[data-theme-toggle]");
    // 오른쪽 위 단추는 지금 보이는 것과 반대 모드로 바꾼다.
    if (toggle) set(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
    const button = event.target.closest && event.target.closest("[data-theme-choice]");
    if (button) set(button.dataset.themeChoice);
  });
})();
