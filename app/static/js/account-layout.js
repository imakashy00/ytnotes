(() => {
  "use strict";

  const root = document.getElementById("accountLayout");
  if (!root) return;

  const toggle = document.getElementById("accountSidebarToggle");
  const backdrop = document.getElementById("accountSidebarBackdrop");
  const sidebar = document.getElementById("accountSidebar");
  const body = root.querySelector(".nw-account-body");
  const mobile = window.matchMedia("(max-width: 900px)");
  const storageKey = "notes:sidebar-collapsed";
  let desktopCollapsed = false;

  try {
    desktopCollapsed = localStorage.getItem(storageKey) === "true";
  } catch {
    // The sidebar remains usable when browser storage is unavailable.
  }

  function setCollapsed(collapsed) {
    root.classList.toggle("nw-sidebar-collapsed", collapsed);
    backdrop.hidden = !mobile.matches || collapsed;
    body.inert = mobile.matches && !collapsed;
    toggle.setAttribute("aria-expanded", String(!collapsed));
    toggle.setAttribute("aria-label", collapsed ? "Expand sidebar" : "Collapse sidebar");
    toggle.title = collapsed ? "Expand sidebar" : "Collapse sidebar";
  }

  setCollapsed(mobile.matches || desktopCollapsed);
  toggle.hidden = false;

  toggle.addEventListener("click", () => {
    const collapsed = !root.classList.contains("nw-sidebar-collapsed");
    setCollapsed(collapsed);
    desktopCollapsed = collapsed;
    try {
      localStorage.setItem(storageKey, String(collapsed));
    } catch {
      // Persisting this preference is optional.
    }
  });

  backdrop.addEventListener("click", () => {
    setCollapsed(true);
    toggle.focus();
  });
  mobile.addEventListener("change", () => setCollapsed(mobile.matches || desktopCollapsed));
  window.addEventListener("storage", (event) => {
    if (event.key !== storageKey && event.key !== null) return;
    desktopCollapsed = event.newValue === "true";
    setCollapsed(mobile.matches || desktopCollapsed);
  });
  root.addEventListener("keydown", (event) => {
    if (event.key === "Tab" && mobile.matches && !root.classList.contains("nw-sidebar-collapsed") && !root.querySelector(":popover-open")) {
      const items = [...sidebar.querySelectorAll("a[href], button:not([disabled])")].filter((item) => item.getClientRects().length);
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last?.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first?.focus();
      }
    }
    if (event.key !== "Escape" || root.querySelector(":popover-open") || !mobile.matches || root.classList.contains("nw-sidebar-collapsed")) return;
    setCollapsed(true);
    toggle.focus();
  });
})();
