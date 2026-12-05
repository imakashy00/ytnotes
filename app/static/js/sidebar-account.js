(() => {
  "use strict";
  const trigger = document.getElementById("sidebarAccountTrigger");
  const menu = document.getElementById("sidebarAccountMenu");
  if (!trigger || !menu) return;

  function positionMenu() {
    const rect = trigger.getBoundingClientRect();
    const width = Math.min(300, window.innerWidth - 24);
    menu.style.width = `${width}px`;
    menu.style.left = `${Math.max(12, Math.min(rect.left, window.innerWidth - width - 12))}px`;
    menu.style.bottom = `${Math.max(12, window.innerHeight - rect.top + 8)}px`;
    menu.style.maxHeight = `${Math.max(80, rect.top - 20)}px`;
  }
  menu.addEventListener("beforetoggle", (event) => {
    if (event.newState === "open") positionMenu();
  });
  menu.addEventListener("toggle", (event) => {
    trigger.setAttribute("aria-expanded", String(event.newState === "open"));
  });
  window.addEventListener("resize", () => {
    if (menu.matches(":popover-open")) positionMenu();
  });
  menu.addEventListener("click", (event) => {
    if (event.target.closest("a")) menu.hidePopover();
  });
  menu.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.stopPropagation();
      return;
    }
    const items = [...menu.querySelectorAll("a, button")];
    const index = items.indexOf(document.activeElement);
    let next;
    if (event.key === "ArrowDown") next = (index + 1) % items.length;
    else if (event.key === "ArrowUp") next = (index - 1 + items.length) % items.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = items.length - 1;
    else return;
    event.preventDefault();
    items[next]?.focus();
  });
  trigger.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    menu.showPopover();
    const items = [...menu.querySelectorAll("a, button")];
    items[event.key === "ArrowUp" ? items.length - 1 : 0]?.focus();
  });

  const logout = document.getElementById("sidebarLogoutForm");
  logout?.addEventListener("submit", (event) => {
    if (typeof window.openConfirmationDialog !== "function") return;
    event.preventDefault();
    menu.hidePopover();
    window.openConfirmationDialog({
      title: "Sign out?",
      description: "Are you sure you want to sign out of Ytnotes?",
      confirmLabel: "Sign out",
      confirmTone: "neutral",
      onConfirm: () => HTMLFormElement.prototype.submit.call(logout),
    });
  });
})();
