// Small helpers for the one-page dashboard. HTMX does the swapping.
window.AgentOS = {
  // Ids of expanded rows, so a live refresh keeps them expanded.
  openIds() {
    return Array.from(document.querySelectorAll("tbody.item.open"))
      .map((el) => el.dataset.id)
      .join(",");
  },
  // Skip a refresh while the owner is typing or has a form open.
  idle() {
    const el = document.activeElement;
    if (el && ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName)) return false;
    if (document.querySelector("form.dirty")) return false;
    // Do not wipe a text selection the owner is about to copy.
    const sel = window.getSelection && window.getSelection();
    if (sel && !sel.isCollapsed && sel.toString().trim()) return false;
    return true;
  },
  closeAll() {
    document.querySelectorAll("tbody.open [data-close]").forEach((btn) => btn.click());
    document.querySelectorAll("tbody.item.open button.close").forEach((btn) => btn.click());
  },
};

document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") {
    window.AgentOS.closeAll();
  } else if (ev.key === "Enter" && ev.target.matches("tr.summary")) {
    ev.target.click();
  }
});

// Enter in a decision form would submit its first button (Approve) whatever
// option is selected; only explicit button clicks decide.
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && ev.target.closest && ev.target.closest("form.decide")
      && ev.target.tagName !== "TEXTAREA" && ev.target.tagName !== "BUTTON") {
    ev.preventDefault();
  }
});

document.addEventListener("input", (ev) => {
  const form = ev.target.closest("form");
  if (form) form.classList.add("dirty");
});

// A board link inside a row opens Obsidian without also toggling the row.
// (Capture phase, so it runs before htmx's click handler on the row.)
document.addEventListener(
  "click",
  (ev) => {
    if (ev.target.closest && ev.target.closest("a.board")) ev.stopPropagation();
  },
  true,
);
