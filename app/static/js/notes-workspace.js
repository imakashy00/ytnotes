/* Workspace-local behavior. Quill and request state deliberately stay outside Alpine. */
(() => {
  "use strict";
  const instances = new WeakMap();
  const EMPTY = { ops: [{ insert: "\n" }] };
  const MAX_FILE = 10 * 1024 * 1024;
  const FORMATS = [
    "font",
    "size",
    "header",
    "bold",
    "italic",
    "underline",
    "strike",
    "code",
    "color",
    "background",
    "script",
    "blockquote",
    "code-block",
    // Quill's syntax module needs its internal token format in the registry.
    // Quill excludes these presentation-only tokens from document Deltas.
    "code-token",
    "list",
    "indent",
    "align",
    "direction",
    "link",
    "image",
    "formula",
  ];
  const copy = (value) => JSON.parse(JSON.stringify(value));
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = String(text);
    return node;
  };
  const storage = {
    get(key, fallback) {
      try {
        return localStorage.getItem(`notes:${key}`) ?? fallback;
      } catch {
        return fallback;
      }
    },
    set(key, value) {
      try {
        localStorage.setItem(`notes:${key}`, String(value));
      } catch {
        /* Preferences are optional. */
      }
    },
  };
  const timestamp = (value) => {
    const seconds = Math.max(0, Math.floor(Number(value) || 0));
    return seconds >= 3600
      ? `${Math.floor(seconds / 3600)}:${String(Math.floor(seconds / 60) % 60).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`
      : `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  };
  const errorText = (detail) => {
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail))
      return detail.map((item) => `${(item.loc || []).filter((part) => part !== "body").join(" · ")}: ${item.msg || "Invalid value"}`).join("\n");
    return detail && typeof detail.message === "string" ? detail.message : "The request could not be completed. Please retry.";
  };

  class Workspace {
    constructor(root, data) {
      this.root = root;
      this.data = data;
      this.note = data.note;
      this.q = null;
      this.previewQ = null;
      this.revision = this.note?.revision ?? 0;
      this.version = 0;
      this.savedVersion = 0;
      this.savedTitle = this.note?.name || "";
      this.saving = null;
      this.applying = false;
      this.conflict = false;
      this.loadFailed = false;
      this.saveError = "";
      this.retryAt = 0;
      this.failCount = 0;
      this.uploads = new Set();
      this.failedUploads = [];
      this.requests = new Set();
      this.listeners = [];
      this.folderExpanded = new Set(data.folders.map((folder) => folder.id));
      this.mobile = matchMedia("(max-width: 900px)");
      this.ratio = Math.max(30, Math.min(75, Number(storage.get("pane-ratio", 55)) || 55));
      this.polling = false;
      this.chatBusy = false;
      this.history = [];
      this.messages = [];
      this.disposed = false;
      this.allowLeave = false;
      this.drawerOpen = false;
      this.dialogBusy = new Set();
      this.menuTrigger = null;
      this.menuActionBusy = false;
    }
    $(id) {
      return this.root.querySelector(`#${id}`);
    }
    on(target, type, handler, options) {
      target.addEventListener(type, handler, options);
      this.listeners.push(() => target.removeEventListener(type, handler, options));
    }
    action(target, type, handler) {
      this.on(target, type, (event) => {
        try {
          Promise.resolve(handler(event)).catch((error) => {
            if (!this.disposed) this.notice(error.message);
          });
        } catch (error) {
          if (!this.disposed) this.notice(error.message);
        }
      });
    }
    text(id, value) {
      this.$(id).textContent = value || "";
    }
    show(id, visible) {
      this.$(id).hidden = !visible;
    }
    notice(message) {
      const node = this.$("workspaceNotice");
      node.replaceChildren(el("span", "", message));
      const close = el("button", "nw-icon");
      close.type = "button";
      close.setAttribute("aria-label", "Dismiss notification");
      close.append(this.svg("close"));
      close.addEventListener("click", () => {
        node.hidden = true;
      });
      node.append(close);
      node.hidden = false;
    }
    async request(path, { method = "GET", body, timeout = 45000 } = {}) {
      const controller = new AbortController();
      this.requests.add(controller);
      const timer = setTimeout(() => controller.abort(), timeout);
      try {
        const headers = { Accept: "application/json", "HX-Request": "true" };
        if (method !== "GET") {
          const token = this.data.csrf_token || document.querySelector('meta[name="csrf-token"]')?.content;
          if (!token) throw new Error("The security token is missing. Export any draft and reload before retrying.");
          headers["X-CSRF-Token"] = token;
        }
        let payload = body;
        if (body !== undefined && !(body instanceof FormData)) {
          headers["Content-Type"] = "application/json";
          payload = JSON.stringify(body);
        }
        const response = await fetch(path, { method, headers, body: payload, credentials: "same-origin", signal: controller.signal, redirect: "follow" });
        const contentType = response.headers.get("Content-Type") || "";
        if (response.redirected || response.status === 401 || (contentType.includes("text/html") && !response.headers.get("HX-Redirect"))) {
          const error = new Error("Your session may have expired. Your draft is still here. Export it before signing in or reloading.");
          error.status = 401;
          throw error;
        }
        const redirect = response.headers.get("HX-Redirect");
        let result = {};
        if (contentType.includes("json")) result = await response.json();
        else if (!redirect && response.status !== 204 && response.ok)
          throw new Error("The server returned an unexpected response. Your local changes have been kept.");
        if (!response.ok) {
          const error = new Error(errorText(result.detail || result.message));
          error.status = response.status;
          throw error;
        }
        if (redirect) {
          const target = new URL(redirect, location.origin);
          if (target.origin !== location.origin) throw new Error("The server returned an unsafe redirect.");
          return { ...result, redirect: target.href };
        }
        return result;
      } catch (error) {
        if (error.name === "AbortError") throw new Error("The request timed out or was interrupted. Check your connection and retry.");
        if (error instanceof TypeError) throw new Error("Could not reach the server. Your local changes are still here.");
        throw error;
      } finally {
        clearTimeout(timer);
        this.requests.delete(controller);
      }
    }
    endpoint(suffix = "") {
      return `/notes/${encodeURIComponent(this.note.id)}${suffix}`;
    }
    init() {
      this.root.classList.toggle("nw-sidebar-collapsed", storage.get("sidebar-collapsed", "false") === "true");
      this.text("userInitial", (this.data.user.name || this.data.user.email || "N").slice(0, 1).toUpperCase());
      this.text("userName", this.data.user.name || this.data.user.email || "Your workspace");
      this.renderLibrary();
      this.bindUI();
      this.syncSidebar();
      if (this.note) {
        this.show("activeWorkspace", true);
        this.show("chatLauncher", true);

        this.root.classList.toggle("nw-no-source", this.note.type === "manual");

        this.text(
          "chatContext",
          this.note.type === "manual"
            ? "Uses your saved note text. Save recent edits before asking."
            : "Answers grounded in the original source, not just the generated summary.",
        );
        this.initEditor();
        this.renderSource();
        this.clampLayout();
        this.saveInterval = setInterval(() => {
          void this.save();
        }, 2000);
        this.pollInterval = setInterval(() => {
          const busy = ["queued", "extracting"].includes(this.note.source_status) || ["queued", "generating"].includes(this.note.generation_status);
          if (!document.hidden && busy) void this.poll();
        }, 3000);
        void this.poll();
      } else {
        this.show("workspaceDashboard", true);
        this.renderDashboard();
      }
      const type = new URLSearchParams(location.search).get("type");
      if (["youtube", "pdf", "manual"].includes(type)) this.openCreate(type);
      if (this.note && new URLSearchParams(location.search).get("generate") === "1") this.openGenerate();
      this.observe = new ResizeObserver(() => this.clampLayout());
      this.observe.observe(this.$("workspaceBody"));
      this.removalObserver = new MutationObserver(() => {
        if (!this.root.isConnected) this.destroy();
      });
      this.removalObserver.observe(document.body, { childList: true, subtree: true });
      this.on(window, "beforeunload", (event) => {
        if (!this.allowLeave && this.unsaved()) {
          event.preventDefault();
          event.returnValue = "";
        }
      });
      this.on(document, "visibilitychange", () => {
        if (document.hidden) void this.save(true);
      });
      this.on(window, "online", () => {
        this.retryAt = 0;
        void this.save(true);
      });
      this.on(window, "offline", () => {
        this.renderSaveState();
      });
      this.on(window, "pagehide", (event) => {
        if (!event.persisted) this.destroy();
      });
      this.on(
        this.root,
        "click",
        (event) => {
          const link = event.target.closest("a[href]");
          if (
            !link ||
            link.target === "_blank" ||
            link.hasAttribute("download") ||
            event.metaKey ||
            event.ctrlKey ||
            event.shiftKey ||
            event.altKey ||
            event.button !== 0
          )
            return;
          const target = new URL(link.href, location.href);
          if (target.origin !== location.origin || (target.hash && target.pathname === location.pathname && target.search === location.search)) return;
          event.preventDefault();
          event.stopPropagation();
          void this.navigate(target.href);
        },
        true,
      );
      this.on(this.root, "keydown", (event) => {
        if (event.key === "Escape" && !this.root.querySelector("dialog[open], :popover-open")) {
          if (this.drawerOpen) this.toggleDrawer(false);
          else if (!this.$("chatPanel").hidden) this.toggleChat(false);
        }
        if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s" && this.note) {
          event.preventDefault();
          void this.save(true);
        }
      });
    }
    kind(type) {
      return { youtube: "YouTube", pdf: "PDF", manual: "Manual note" }[type] || "Note";
    }
    svg(name) {
      const icon = document.getElementById(`workspaceIconTemplate-${name}`)?.content.firstElementChild?.cloneNode(true);
      if (!icon) return el("span");
      icon.setAttribute("aria-hidden", "true");
      icon.setAttribute("focusable", "false");
      return icon;
    }
    icon(type) {
      const node = el("span", `nw-type-icon nw-${type}`);
      node.append(this.svg(["youtube", "pdf", "manual"].includes(type) ? type : "manual"));
      return node;
    }
    actionMenuTrigger(kind, target) {
      const button = el("button", "nw-icon");
      button.type = "button";
      button.dataset.menuKind = kind;
      button.dataset.menuTarget = target.id;
      button.setAttribute("aria-label", `Actions for ${kind} ${target.name}`);
      button.setAttribute("aria-haspopup", "menu");
      button.setAttribute("aria-expanded", "false");
      button.setAttribute("aria-controls", "libraryActionMenu");
      button.append(this.svg("menu"));
      button.addEventListener("click", () => this.openActionMenu(button, kind, target));
      button.addEventListener("keydown", (event) => {
        if (!["ArrowDown", "ArrowUp"].includes(event.key)) return;
        event.preventDefault();
        this.openActionMenu(button, kind, target, event.key === "ArrowUp", false);
      });
      return button;
    }
    restoreLibraryFocus(trigger) {
      const replacement = trigger?.isConnected
        ? trigger
        : [...this.root.querySelectorAll("[data-menu-target]")].find(
            (button) => button.dataset.menuKind === trigger?.dataset.menuKind && button.dataset.menuTarget === trigger?.dataset.menuTarget,
          );
      (replacement || this.$("librarySearch")).focus();
    }
    closeActionMenu(restoreFocus = true) {
      const trigger = this.menuTrigger;
      if (!trigger) return;
      this.menuTrigger = null;
      this.$("libraryActionMenu").hidden = true;
      trigger.setAttribute("aria-expanded", "false");
      if (restoreFocus) this.restoreLibraryFocus(trigger);
    }
    openActionMenu(trigger, kind, target, last = false, toggle = true) {
      if (this.menuActionBusy) return;
      const wasOpen = this.menuTrigger === trigger;
      this.closeActionMenu(false);
      if (wasOpen && toggle) {
        trigger.focus();
        return;
      }
      const menu = this.$("libraryActionMenu");
      const actions = kind === "folder" ? ["rename", "delete"] : ["move", "rename", "delete"];
      menu.replaceChildren();
      menu.setAttribute("aria-label", `Actions for ${kind} ${target.name}`);
      actions.forEach((action) => {
        const button = el("button", action === "delete" ? "nw-action-menu-item nw-danger" : "nw-action-menu-item");
        button.type = "button";
        button.tabIndex = -1;
        button.setAttribute("role", "menuitem");
        button.append(this.svg(action), el("span", "", action[0].toUpperCase() + action.slice(1)));
        button.addEventListener("click", async () => {
          if (this.menuActionBusy) return;
          this.menuActionBusy = true;
          this.closeActionMenu();
          try {
            if (kind === "folder") {
              if (action === "delete") await this.deleteFolder(target);
              else this.openFolder(target);
            } else if (action === "delete") await this.deleteManagedNote(target);
            else this.openNoteMenu(target, action);
          } catch (error) {
            if (!this.disposed) this.notice(error.message);
          } finally {
            this.menuActionBusy = false;
            if (
              !this.disposed &&
              !this.root.querySelector("dialog[open]") &&
              (!document.activeElement || document.activeElement === document.body || document.activeElement === trigger)
            ) {
              this.restoreLibraryFocus(trigger);
            }
          }
        });
        menu.append(button);
      });
      this.menuTrigger = trigger;
      trigger.setAttribute("aria-expanded", "true");
      menu.hidden = false;
      this.positionActionMenu();
      (last ? menu.lastElementChild : menu.firstElementChild)?.focus();
    }
    positionActionMenu() {
      if (!this.menuTrigger) return;
      if (!this.menuTrigger.isConnected || !this.menuTrigger.getClientRects().length) {
        this.closeActionMenu();
        return;
      }
      const menu = this.$("libraryActionMenu");
      const viewport = window.visualViewport;
      const left = (viewport?.offsetLeft || 0) + 8;
      const top = (viewport?.offsetTop || 0) + 8;
      const right = left + (viewport?.width || document.documentElement.clientWidth) - 16;
      const bottom = top + (viewport?.height || document.documentElement.clientHeight) - 16;
      menu.style.position = "fixed";
      menu.style.maxWidth = `${Math.max(0, right - left)}px`;
      menu.style.maxHeight = `${Math.max(0, bottom - top)}px`;
      menu.style.overflowY = "auto";
      const anchor = this.menuTrigger.getBoundingClientRect();
      const rect = menu.getBoundingClientRect();
      const y = anchor.bottom + 4 + rect.height <= bottom ? anchor.bottom + 4 : anchor.top - rect.height - 4;
      menu.style.left = `${Math.max(left, Math.min(anchor.right - rect.width, right - rect.width))}px`;
      menu.style.top = `${Math.max(top, Math.min(y, bottom - rect.height))}px`;
    }
    bindActionMenu() {
      const menu = this.$("libraryActionMenu");
      this.on(menu, "keydown", (event) => {
        const items = [...menu.querySelectorAll('[role="menuitem"]')];
        const index = items.indexOf(document.activeElement);
        if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
          event.preventDefault();
          event.stopPropagation();
          const next =
            event.key === "Home" ? 0 : event.key === "End" ? items.length - 1 : (index + (event.key === "ArrowDown" ? 1 : items.length - 1)) % items.length;
          items[next]?.focus();
        } else if (event.key === "Tab") this.closeActionMenu();
      });
      this.on(
        document,
        "keydown",
        (event) => {
          if (event.key !== "Escape" || !this.menuTrigger) return;
          event.preventDefault();
          event.stopPropagation();
          this.closeActionMenu();
        },
        true,
      );
      const outside = (event) => {
        if (this.menuTrigger && !menu.contains(event.target) && !this.menuTrigger.contains(event.target)) this.closeActionMenu();
      };
      this.on(document, "pointerdown", outside);
      this.on(document, "click", outside);
      this.on(document, "focusin", (event) => {
        if (this.menuTrigger && !menu.contains(event.target) && event.target !== this.menuTrigger) this.closeActionMenu(false);
      });
      this.on(window, "resize", () => this.positionActionMenu());
      this.on(document, "scroll", () => this.positionActionMenu(), true);
      if (window.visualViewport) {
        this.on(window.visualViewport, "resize", () => this.positionActionMenu());
        this.on(window.visualViewport, "scroll", () => this.positionActionMenu());
      }
    }
    noteLink(note) {
      const link = el("a", "nw-note-link");
      link.href = `/notes/${encodeURIComponent(note.id)}`;
      link.title = note.name;
      if (note.id === this.note?.id) link.setAttribute("aria-current", "page");
      link.append(this.icon(note.type), el("span", "nw-note-name", note.name));
      const row = el("div", "nw-note-row");
      const menu = this.actionMenuTrigger("note", note);
      row.append(link, menu);
      return row;
    }
    renderLibrary() {
      this.closeActionMenu(false);
      const list = this.$("libraryList");
      list.replaceChildren();
      const search = this.$("librarySearch").value.trim().toLocaleLowerCase();
      const matching = this.data.notes.filter((note) => note.name.toLocaleLowerCase().includes(search));
      const legacyNotes = matching.filter((note) => !note.project_id);
      if (legacyNotes.length) {
        list.append(el("p", "nw-library-empty", "Move these notes into a folder."));
        legacyNotes.forEach((note) => list.append(this.noteLink(note)));
      }
      for (const folder of this.data.folders) {
        const notes = folder.name.toLocaleLowerCase().includes(search)
          ? this.data.notes.filter((note) => note.project_id === folder.id)
          : matching.filter((note) => note.project_id === folder.id);
        if (search && !notes.length && !folder.name.toLocaleLowerCase().includes(search)) continue;
        const section = el("div", "nw-folder");
        const header = el("div", "nw-folder-heading");
        const toggle = el("button", "nw-folder-toggle");
        toggle.type = "button";
        const expanded = this.folderExpanded.has(folder.id) || !!search;
        toggle.setAttribute("aria-expanded", String(expanded));
        const chevron = el("span");
        chevron.append(this.svg(expanded ? "chevron-down" : "chevron-right"));
        const name = el("span");
        name.append(this.svg("folder"));
        name.append(document.createTextNode(folder.name));
        toggle.append(chevron, name, el("span", "nw-folder-count", notes.length));
        const children = el("div");
        children.hidden = !expanded;
        children.id = `folder-notes-${folder.id}`;
        toggle.setAttribute("aria-controls", children.id);
        toggle.addEventListener("click", () => {
          children.hidden = !children.hidden;
          toggle.setAttribute("aria-expanded", String(!children.hidden));
          chevron.replaceChildren(this.svg(children.hidden ? "chevron-right" : "chevron-down"));
          if (children.hidden) this.folderExpanded.delete(folder.id);
          else this.folderExpanded.add(folder.id);
        });
        header.append(toggle);
        const create = el("button", "nw-icon");
        create.type = "button";
        create.append(this.svg("plus"));
        create.setAttribute("aria-label", `Create note in ${folder.name}`);
        create.addEventListener("click", () => this.openCreate("youtube", folder.id));
        const menu = this.actionMenuTrigger("folder", folder);
        header.append(create, menu);
        notes.forEach((note) => children.append(this.noteLink(note)));
        if (!notes.length) children.append(el("p", "nw-library-empty", "No notes here yet."));
        section.append(header, children);
        list.append(section);
      }
      if (!list.children.length) list.append(el("p", "nw-library-empty", search ? "No matching notes or folders." : "Create a folder to add notes."));
      this.renderFolderSelects();
    }
    renderFolderSelects() {
      for (const id of ["manageNoteFolder", "createFolder"]) {
        const select = this.$(id);
        const value = select.value;
        select.required = true;
        select.replaceChildren();
        this.data.folders.forEach((folder) => select.add(new Option(folder.name, folder.id)));
        select.value = value;
      }
    }
    renderDashboard() {
      this.text("noteCount", `${this.data.notes.length} ${this.data.notes.length === 1 ? "note" : "notes"}`);
      const list = this.$("dashboardNotes");
      list.replaceChildren();
      for (const note of this.data.notes.slice(0, 30)) {
        const link = el("a", "nw-recent-link");
        link.href = `/notes/${encodeURIComponent(note.id)}`;
        const folder = this.data.folders.find((item) => item.id === note.project_id);
        link.append(this.icon(note.type), el("strong", "", note.name), el("small", "", folder?.name || "Choose a folder"));
        list.append(link);
      }
      if (!this.data.notes.length) list.append(el("p", "nw-library-empty", "Create a folder, then use its plus button to add your first note."));
    }
    bindUI() {
      this.bindActionMenu();
      const dashboardNewFolder = this.$("dashboardNewFolder");
      if (dashboardNewFolder) this.on(dashboardNewFolder, "click", () => this.openFolder());
      this.on(this.$("librarySearch"), "input", () => this.renderLibrary());
      this.on(this.$("sidebarToggle"), "click", () => {
        if (this.mobile.matches) this.toggleDrawer(!this.drawerOpen);
        else {
          this.root.classList.toggle("nw-sidebar-collapsed");
          storage.set("sidebar-collapsed", this.root.classList.contains("nw-sidebar-collapsed"));
          this.syncSidebar();
          this.clampLayout();
        }
      });
      this.on(this.$("sidebarCollapse"), "click", () => {
        if (this.mobile.matches) this.toggleDrawer(!this.drawerOpen);
        else this.$("sidebarToggle").click();
      });
      this.on(this.$("drawerClose"), "click", () => this.toggleDrawer(false));
      this.on(this.$("sidebarBackdrop"), "click", () => this.toggleDrawer(false));
      const mediaChange = () => {
        this.toggleDrawer(false);
        this.clampLayout();
      };
      this.on(this.mobile, "change", mediaChange);
      this.on(this.$("workspaceSidebar"), "keydown", (event) => {
        if (!this.drawerOpen || event.key !== "Tab") return;
        const items = [...this.$("workspaceSidebar").querySelectorAll("button, input, a[href]")].filter(
          (node) => node.getClientRects().length && !node.disabled,
        );
        this.trapFocus(event, items);
      });
      this.root.querySelectorAll("dialog").forEach((dialog) => {
        this.on(dialog, "close", () => {
          const target = dialog._returnFocus;
          if (target?.dataset.menuTarget) this.restoreLibraryFocus(target);
          else if (target?.isConnected) target.focus();
          else this.$("sidebarCollapse").focus();
        });
        this.on(dialog, "cancel", (event) => {
          if (this.dialogBusy.has(dialog.id)) event.preventDefault();
        });
        dialog.querySelectorAll("[data-close-dialog]").forEach((button) =>
          this.on(button, "click", () => {
            if (!this.dialogBusy.has(dialog.id)) dialog.close();
          }),
        );
      });
      const tabs = [...this.root.querySelectorAll("[data-create-tab]")];
      const selectType = (tab) => {
        this.$("createType").value = tab.dataset.createTab;
        this.syncCreateType();
      };
      tabs.forEach((tab, index) => {
        this.on(tab, "click", () => selectType(tab));
        this.on(tab, "keydown", (event) => {
          if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
          event.preventDefault();
          const next = event.key === "Home" ? 0 : event.key === "End" ? 2 : (index + (event.key === "ArrowLeft" ? 2 : 1)) % 3;
          selectType(tabs[next]);
          tabs[next].focus();
        });
      });
      this.on(this.$("pdfGeneration"), "change", () => this.syncCreateType());
      this.action(this.$("createForm"), "submit", (event) => {
        event.preventDefault();
        return this.createNote();
      });
      this.on(this.$("newFolder"), "click", () => this.openFolder());
      this.action(this.$("folderForm"), "submit", (event) => {
        event.preventDefault();
        return this.saveFolder();
      });
      this.on(this.$("saveRetry"), "click", () => {
        void this.save(true);
      });
      for (const id of ["errorExport", "conflictExport"]) this.on(this.$(id), "click", () => this.exportDraft());

      this.action(this.$("noteManageForm"), "submit", (event) => {
        event.preventDefault();
        return this.saveNoteMenu();
      });

      this.action(this.$("conflictReload"), "click", async () => {
        if (
          await this.confirm(
            "Reload the latest version?",
            "Your local draft will be discarded. Export it first if you need to compare or merge your work.",
            "Discard local draft & reload",
          )
        ) {
          this.allowLeave = true;
          location.reload();
        }
      });

      this.on(this.$("imageInput"), "change", (event) => {
        const files = [...event.target.files];
        const index = this.imageSelection?.index ?? this.q?.getSelection(true)?.index ?? this.q?.getLength() - 1;
        this.imageSelection = null;
        files.forEach((file) => {
          void this.uploadImage(file, index);
        });
        event.target.value = "";
      });
      this.on(this.$("editorTab"), "click", () => this.setPane("editor"));
      this.on(this.$("sourceTab"), "click", () => this.setPane("source"));
      this.on(this.$("paneTabs"), "keydown", (event) => {
        if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) {
          event.preventDefault();
          this.setPane(event.key === "Home" || event.key === "ArrowLeft" ? "editor" : "source");
          this.$(this.root.dataset.mobilePane === "editor" ? "editorTab" : "sourceTab").focus();
        }
      });
      this.bindResize();
      this.on(this.$("chatLauncher"), "click", () => this.toggleChat(true));
      this.on(this.$("chatClose"), "click", () => this.toggleChat(false));
      this.on(this.$("chatPanel"), "keydown", (event) => {
        if (event.key === "Escape") {
          event.stopPropagation();
          this.toggleChat(false);
        }
      });
      this.action(this.$("chatForm"), "submit", (event) => {
        event.preventDefault();
        return this.sendChat();
      });
      this.on(this.$("chatQuestion"), "keydown", (event) => {
        if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
          event.preventDefault();
          this.$("chatForm").requestSubmit();
        }
      });
      this.action(this.$("chatRetry"), "click", () => this.sendChat(this.lastQuestion));

      this.action(this.$("generateForm"), "submit", (event) => {
        event.preventDefault();
        return this.generate();
      });
      this.on(this.$("generationPreviewOpen"), "click", () => this.openPreview());
      this.action(this.$("applyAppend"), "click", () => this.applyGeneration("append"));
      this.action(this.$("applyReplace"), "click", () => this.applyGeneration("replace"));
      this.action(this.$("sourceRetry"), "click", () => this.sourceAction("retry-source"));
      this.action(this.$("jobCancel"), "click", async () => {
        if (
          await this.confirm(
            "Cancel processing?",
            "This stops active source extraction and generation. Your existing notes will not change.",
            "Stop processing",
          )
        )
          await this.sourceAction("cancel");
      });
      this.on(this.$("statusRefresh"), "click", () => {
        void this.poll(true);
      });
    }
    openDialog(id, focusId) {
      const dialog = this.$(id);
      if (dialog.open) return;
      this.closeActionMenu();
      dialog._returnFocus = document.activeElement;
      dialog.showModal();
      (focusId ? this.$(focusId) : dialog.querySelector("input, select, button"))?.focus();
    }
    confirm(title, message, label = "Continue") {
      return new Promise((resolve) => {
        const dialog = this.$("workspaceConfirm");
        if (dialog.open) {
          resolve(false);
          return;
        }
        this.text("workspaceConfirmTitle", title);
        this.text("workspaceConfirmText", message);
        this.text("workspaceConfirmYes", label);
        const yes = () => dialog.close("yes");
        const no = () => dialog.close("no");
        const close = () => {
          this.$("workspaceConfirmYes").removeEventListener("click", yes);
          this.$("workspaceConfirmCancel").removeEventListener("click", no);
          resolve(dialog.returnValue === "yes");
        };
        dialog.returnValue = "";
        this.$("workspaceConfirmYes").addEventListener("click", yes);
        this.$("workspaceConfirmCancel").addEventListener("click", no);
        dialog.addEventListener("close", close, { once: true });
        this.openDialog("workspaceConfirm", "workspaceConfirmCancel");
      });
    }
    trapFocus(event, items) {
      if (!items.length) return;
      if (event.shiftKey && document.activeElement === items[0]) {
        event.preventDefault();
        items.at(-1).focus();
      } else if (!event.shiftKey && document.activeElement === items.at(-1)) {
        event.preventDefault();
        items[0].focus();
      }
    }
    syncSidebar() {
      const visible = this.mobile.matches ? this.drawerOpen : !this.root.classList.contains("nw-sidebar-collapsed");
      this.$("sidebarToggle").setAttribute("aria-expanded", String(visible));
      this.$("sidebarCollapse").setAttribute("aria-expanded", String(visible));
      this.$("sidebarCollapse").setAttribute("aria-label", visible ? "Collapse sidebar" : "Expand sidebar");
      this.$("sidebarCollapse").title = visible ? "Collapse sidebar" : "Expand sidebar";
    }
    toggleDrawer(open) {
      this.drawerOpen = open && this.mobile.matches;
      this.root.classList.toggle("nw-drawer-open", this.drawerOpen);
      this.show("sidebarBackdrop", this.drawerOpen);
      this.$("workspaceBody").inert = this.drawerOpen;
      this.$("workspaceSidebar").setAttribute("aria-modal", String(this.drawerOpen));
      if (this.drawerOpen) this.$("workspaceSidebar").setAttribute("role", "dialog");
      else {
        this.$("workspaceSidebar").removeAttribute("role");
        this.$("workspaceSidebar").removeAttribute("aria-modal");
      }
      this.syncSidebar();
      if (this.drawerOpen) this.$("drawerClose").focus();
      else if (this.$("workspaceSidebar").contains(document.activeElement)) this.$("sidebarCollapse").focus();
    }
    openCreate(type, folderId = "") {
      if (!folderId || !this.data.folders.some((folder) => folder.id === folderId)) {
        this.notice("Create a folder, then use the plus button beside a folder to add a note.");
        return;
      }
      this.toggleDrawer(false);
      this.$("createForm").reset();
      this.$("createType").value = ["youtube", "pdf", "manual"].includes(type) ? type : "youtube";
      this.$("createFolder").value = folderId;
      this.show("createError", false);
      this.syncCreateType();
      this.openDialog("createDialog", "createName");
    }
    syncCreateType() {
      const type = this.$("createType").value;
      this.show("youtubeFields", type === "youtube");
      this.show("pdfFields", type === "pdf");
      this.show("sourceLanguageField", type === "youtube");
      this.$("generationMode").value = type === "youtube" ? "notes" : type === "pdf" ? this.$("pdfGeneration").value : "none";
      this.root.querySelectorAll("[data-create-tab]").forEach((tab) => {
        const selected = tab.dataset.createTab === type;
        tab.setAttribute("aria-selected", String(selected));
        tab.tabIndex = selected ? 0 : -1;
        if (selected) this.$("createTypePanel").setAttribute("aria-labelledby", tab.id);
      });
      this.text(
        "createHint",
        type === "manual"
          ? "A blank page, ready for your writing."
          : this.$("generationMode").value === "none"
            ? "Import your PDF without AI generation. You can ask questions or generate content later."
            : "Submitting starts AI generation after extraction. Source text is sent to the configured AI provider; provider charges and existing access rules apply. Your writing is never overwritten.",
      );
      this.$("createYoutube").required = type === "youtube";
      this.$("createYoutube").disabled = type !== "youtube";
      this.$("createPdf").required = type === "pdf";
      this.$("createPdf").disabled = type !== "pdf";
      this.$("createLanguage").required = type !== "manual";
    }
    async createNote() {
      if (this.dialogBusy.has("createDialog")) return;
      this.show("createError", false);
      const folderId = this.$("createFolder").value;
      if (!folderId || !this.data.folders.some((folder) => folder.id === folderId)) {
        this.text("createError", "Choose an existing folder. Create a folder, then use its plus button to add a note.");
        this.show("createError", true);
        return;
      }
      if (this.$("createType").value === "pdf" && this.$("createPdf").files[0]?.size > MAX_FILE) {
        this.text("createError", "PDF must be 10 MB or smaller.");
        this.show("createError", true);
        return;
      }
      this.dialogBusy.add("createDialog");
      this.$("createSubmit").disabled = true;
      this.text("createSubmit", "Creating…");
      try {
        const result = await this.request("/notes", { method: "POST", body: new FormData(this.$("createForm")), timeout: 120000 });
        if (!result.redirect) throw new Error("The note was created, but no navigation target was returned. Refresh your library before creating another.");
        await this.navigate(result.redirect);
      } catch (error) {
        this.text("createError", error.message);
        this.show("createError", true);
      } finally {
        this.dialogBusy.delete("createDialog");
        this.$("createSubmit").disabled = false;
        this.text("createSubmit", "Create note");
      }
    }
    openFolder(folder = null) {
      this.editingFolder = folder;
      this.text("folderDialogTitle", folder ? "Rename folder" : "New folder");
      this.$("folderName").value = folder?.name || "";
      this.show("folderError", false);
      this.openDialog("folderDialog", "folderName");
    }
    async saveFolder() {
      if (this.dialogBusy.has("folderDialog")) return;
      this.dialogBusy.add("folderDialog");
      const button = this.$("folderForm").querySelector('[type="submit"]');
      button.disabled = true;
      try {
        const name = this.$("folderName").value.trim();
        if (!name) throw new Error("Enter a folder name.");
        let folder;
        if (this.editingFolder) {
          folder = await this.request(`/notes/folders/${encodeURIComponent(this.editingFolder.id)}`, { method: "PATCH", body: { name } });
          Object.assign(this.editingFolder, folder);
        } else {
          const body = new FormData();
          body.set("name", name);
          folder = await this.request("/notes/folders", { method: "POST", body });
          this.data.folders.push(folder);
          this.folderExpanded.add(folder.id);
        }
        this.renderLibrary();
        if (!this.note) this.renderDashboard();
        this.$("folderDialog").close();
      } catch (error) {
        this.text("folderError", error.message);
        this.show("folderError", true);
      } finally {
        this.dialogBusy.delete("folderDialog");
        button.disabled = false;
      }
    }
    async deleteFolder(folder) {
      if (this.data.notes.some((note) => note.project_id === folder.id)) {
        this.notice("Move or delete the notes in this folder before deleting it.");
        return;
      }
      if (!(await this.confirm("Delete this folder?", `“${folder.name}” will be removed.`, "Delete folder"))) return;
      await this.request(`/notes/folders/${encodeURIComponent(folder.id)}`, { method: "DELETE" });
      this.data.folders = this.data.folders.filter((item) => item.id !== folder.id);

      this.renderLibrary();
      if (!this.note) this.renderDashboard();
    }
    openNoteMenu(note, action = "rename") {
      this.managingNote = note;
      this.noteManageAction = action;
      const moving = action === "move";
      const name = this.$("manageNoteName");
      const folder = this.$("manageNoteFolder");
      this.text("noteDialogTitle", moving ? "Move note" : "Rename note");
      name.value = note.name;
      folder.value = note.project_id || "";
      name.closest("label").hidden = moving;
      name.disabled = moving;
      folder.closest("label").hidden = !moving;
      folder.disabled = !moving;
      this.show("noteManageError", false);
      this.openDialog("noteDialog", moving ? "manageNoteFolder" : "manageNoteName");
    }
    async saveNoteMenu() {
      if (this.dialogBusy.has("noteDialog")) return;
      this.dialogBusy.add("noteDialog");
      const button = this.$("noteManageForm").querySelector('[type="submit"]');
      button.disabled = true;
      try {
        const target = this.managingNote;
        const name = this.$("manageNoteName").value.trim();
        if (this.noteManageAction === "rename" && !name) throw new Error("Enter a note name.");
        const base = `/notes/${encodeURIComponent(target.id)}`;
        if (this.noteManageAction === "rename" && name !== target.name) {
          const result = await this.request(`${base}/title`, { method: "PATCH", body: { name } });
          target.name = result.name;
          if (this.note?.id === target.id) {
            this.note.name = result.name;
            this.savedTitle = result.name;
          }
        }
        const project_id = this.$("manageNoteFolder").value;
        if (this.noteManageAction === "move" && (!project_id || !this.data.folders.some((folder) => folder.id === project_id)))
          throw new Error("Choose an existing folder to move this note into.");
        if (this.noteManageAction === "move" && project_id !== target.project_id) {
          const result = await this.request(`${base}/folder`, { method: "PATCH", body: { project_id } });
          target.project_id = result.project_id;
          if (this.note?.id === target.id) this.note.project_id = result.project_id;
          if (result.project_id) this.folderExpanded.add(result.project_id);
        }
        this.renderLibrary();
        if (!this.note) this.renderDashboard();
        this.$("noteDialog").close();
      } catch (error) {
        this.text("noteManageError", error.message);
        this.show("noteManageError", true);
      } finally {
        this.dialogBusy.delete("noteDialog");
        button.disabled = false;
      }
    }
    async deleteManagedNote(target) {
      if (this.dialogBusy.has("noteDialog")) return;
      if (target.id === this.note?.id) return this.deleteNote();
      if (!(await this.confirm("Permanently delete this note?", `“${target.name}” and its source will be deleted. This cannot be undone.`, "Delete note")))
        return;
      await this.request(`/notes/${encodeURIComponent(target.id)}`, { method: "DELETE" });
      this.data.notes = this.data.notes.filter((note) => note.id !== target.id);
      this.renderLibrary();
      if (!this.note) this.renderDashboard();
    }
    async deleteNote() {
      if (this.uploads.size || this.applying) {
        this.notice("Wait for image uploads or generation insertion to finish before deleting this note.");
        return;
      }
      if (
        !(await this.confirm(
          "Permanently delete this note?",
          `“${this.note.name}” and its associated source and images will be deleted. This cannot be undone.`,
          "Delete note",
        ))
      )
        return;
      if (this.uploads.size || this.applying) {
        this.notice("Wait for the active upload or insertion before deleting this note.");
        return;
      }
      this.deleting = true;
      if (this.saving) await this.saving;
      try {
        await this.request(this.endpoint(), { method: "DELETE" });
        this.allowLeave = true;
        location.assign("/dashboard");
      } finally {
        this.deleting = false;
      }
    }
    validateDelta(delta) {
      if (!delta || !Array.isArray(delta.ops)) throw new Error("The saved document is not a valid Quill document. Export your draft and contact support.");
      for (const op of delta.ops) {
        if (!op || !Object.hasOwn(op, "insert") || Object.keys(op).some((key) => !["insert", "attributes"].includes(key)))
          throw new Error("Only document insert operations are supported.");
        if (typeof op.insert === "string") continue;
        if (!op.insert || typeof op.insert !== "object" || Object.keys(op.insert).length !== 1) throw new Error("Unsupported editor content.");
        if (typeof op.insert.formula === "string") continue;
        if (typeof op.insert.image === "string" && this.validAsset(op.insert.image)) continue;
        throw new Error("Video embeds and unuploaded or remote images are not allowed in notes.");
      }
      return delta;
    }
    validAsset(value) {
      const prefix = `/notes/${this.note.id}/assets/`;
      return typeof value === "string" && value.startsWith(prefix) && /^[0-9a-f-]{36}$/i.test(value.slice(prefix.length));
    }
    initEditor() {
      try {
        if (!window.Quill || !window.hljs || !window.katex)
          throw new Error("Editor assets could not load. Reload when connected. Your saved document has not been changed.");
        const delta = this.validateDelta(this.note.content || EMPTY);
        this.q = new window.Quill(this.$("quillEditor"), {
          theme: "snow",
          placeholder: "Start with a question, a thought, or something worth remembering…",
          formats: FORMATS,
          modules: {
            syntax: { hljs: window.hljs },
            toolbar: {
              container: "#quillToolbar",
              handlers: {
                image: () => {
                  this.imageSelection = this.q.getSelection(true);
                  this.$("imageInput").click();
                },
              },
            },
            history: { delay: 800, maxStack: 100, userOnly: true },
          },
        });
        this.q.setContents(copy(delta), "silent");
        this.q.history.clear();
        this.q.root.setAttribute("aria-label", "Note content");
        this.q.root.setAttribute("aria-multiline", "true");
        this.q.root.setAttribute("role", "textbox");
        this.q.clipboard.addMatcher("VIDEO, IFRAME, OBJECT, EMBED", () => new (window.Quill.import("delta"))());
        this.q.clipboard.addMatcher("IMG", (node, converted) => (this.validAsset(node.getAttribute("src")) ? converted : new (window.Quill.import("delta"))()));
        this.changeHandler = (change, _old, source) => {
          for (const job of this.uploads) job.index = change.transformPosition(job.index, false);
          for (const job of this.failedUploads) job.index = change.transformPosition(job.index, false);
          if (source !== "silent") {
            this.version += 1;
            this.saveError = "";
            this.renderSaveState();
            this.updateWords();
            this.updateApplyButtons();
          }
        };
        this.q.on("text-change", this.changeHandler);
        this.on(this.q.root, "paste", (event) => this.paste(event), true);
        this.on(this.q.root, "drop", (event) => this.drop(event), true);
        this.on(this.q.root, "dragover", (event) => {
          if (event.dataTransfer?.types.includes("Files")) event.preventDefault();
        });
        this.on(this.root, "keydown", (event) => {
          if ((event.ctrlKey || event.metaKey) && event.key === "Enter" && this.q?.hasFocus()) {
            event.preventDefault();
            void this.save(true);
          }
        });
        // Quill replaces native selects with pickers; name their interactive parts too.
        this.$("quillToolbar")
          .querySelectorAll(".ql-picker")
          .forEach((picker) => {
            const select = picker.nextElementSibling;
            const name = select?.getAttribute("aria-label") || "Formatting";
            picker.querySelector(".ql-picker-label")?.setAttribute("aria-label", name);
            picker
              .querySelectorAll(".ql-picker-item")
              .forEach((item) => item.setAttribute("aria-label", item.dataset.label || item.dataset.value || "Default"));
          });
        this.updateWords();
      } catch (error) {
        this.loadFailed = true;
        this.notice(error.message);
        this.text("saveStatus", "Editor unavailable — saved document untouched");
        this.show("saveAlert", true);
        this.$("saveRetry").disabled = true;
      }
    }
    contentDirty() {
      return this.version !== this.savedVersion;
    }
    titleDirty() {
      return false;
    }
    unsaved() {
      return !!(this.note && (this.contentDirty() || this.titleDirty() || this.uploads.size || this.failedUploads.length || this.saving || this.applying));
    }
    updateWords() {
      // Word count is intentionally absent from the uncluttered editor.
    }
    renderSaveState() {
      if (!this.note) return;
      let status = "All changes saved";
      if (this.loadFailed) status = "Editor unavailable — saved document untouched";
      else if (this.conflict) status = "Save conflict — local edits preserved";
      else if (this.applying) status = "Applying generated notes…";
      else if (this.uploads.size) status = `Uploading ${this.uploads.size} ${this.uploads.size === 1 ? "image" : "images"} — not yet saved`;
      else if (this.failedUploads.length) status = "Image upload failed — retry or discard the failed image";
      else if (this.saving) status = "Saving…";
      else if (!navigator.onLine && (this.contentDirty() || this.titleDirty())) status = "Offline — changes are only on this page";
      else if (this.saveError) status = `Not saved: ${this.saveError}`;
      else if (this.contentDirty() || this.titleDirty()) status = "Unsaved changes";
      this.text("saveStatus", status);
      this.show("saveAlert", !!(this.loadFailed || this.saveError || (!navigator.onLine && this.contentDirty())) && !this.conflict);
      this.$("saveRetry").disabled = !!(this.loadFailed || this.conflict || this.saving || this.applying || this.uploads.size);
      this.updateApplyButtons();
    }
    async save(force = false) {
      if (!this.note || this.loadFailed || this.disposed || this.conflict || this.applying || this.deleting || this.uploads.size || this.failedUploads.length)
        return false;
      if (this.saving) return this.saving;
      if (!this.contentDirty() && !this.titleDirty()) return true;
      if (!force && Date.now() < this.retryAt) return false;
      this.saving = this.performSave();
      this.renderSaveState();
      try {
        return await this.saving;
      } finally {
        this.saving = null;
        this.renderSaveState();
      }
    }
    async performSave() {
      try {
        if (this.contentDirty()) {
          const version = this.version;
          const content = copy(this.validateDelta(this.q.getContents()));
          const result = await this.request(this.endpoint(), { method: "PUT", body: { content, revision: this.revision } });
          if (!Number.isInteger(result.revision)) throw new Error("Save confirmation was incomplete. Reload only after exporting your draft.");
          this.revision = result.revision;
          this.savedVersion = version;
        }

        this.failCount = 0;
        this.retryAt = 0;
        this.saveError = "";
        return true;
      } catch (error) {
        if (error.status === 409) this.setConflict();
        this.saveError = error.message;
        this.failCount += 1;
        this.retryAt = Date.now() + Math.min(30000, 2000 * 2 ** Math.min(this.failCount - 1, 4));
        if (error.status === 401) this.notice(error.message);
        return false;
      }
    }
    setConflict() {
      this.conflict = true;
      this.show("conflictBanner", true);
      this.renderSaveState();
    }
    exportDraft() {
      const draft = {
        title: this.note.name,
        note_id: this.note.id,
        revision: this.revision,
        content: this.q && !this.loadFailed ? this.q.getContents() : this.note.content,
        exported_at: new Date().toISOString(),
      };
      const blob = new Blob([JSON.stringify(draft, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const link = el("a");
      link.href = url;
      link.download = `${(draft.title || "note").replace(/[^\p{L}\p{N} _-]/gu, "").slice(0, 70) || "note"}-draft.json`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    async navigate(url) {
      if (this.navigating) return;
      this.navigating = true;
      try {
        if (this.applying) {
          this.notice("Wait for the generated notes to finish applying before navigating.");
          return;
        }
        if (this.unsaved()) {
          await this.save(true);
          // Catch changes made during an in-flight save, not just its original snapshot.
          if (!this.conflict && !this.uploads.size && !this.failedUploads.length && (this.contentDirty() || this.titleDirty())) await this.save(true);
          if (
            this.unsaved() &&
            !(await this.confirm(
              "Leave with unsaved changes?",
              "Some edits or image uploads are not saved. Stay here to retry or export your draft. Leaving will discard anything not saved.",
              "Leave without saving",
            ))
          )
            return;
        }
        this.allowLeave = true;
        location.assign(url);
      } finally {
        this.navigating = false;
      }
    }
    dataImageFile(src) {
      const match = /^data:(image\/(?:png|jpeg|webp|gif));base64,([a-z0-9+/=\s]+)$/i.exec(src);
      if (!match) throw new Error("Only base64 PNG, JPEG, WebP, and GIF clipboard images are supported. Use the image upload button instead.");
      if (match[2].length > MAX_FILE * 1.4) throw new Error("Clipboard image must be 10 MB or smaller.");
      const binary = atob(match[2].replace(/\s/g, ""));
      const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
      return new File([bytes], `pasted-image.${match[1].split("/")[1]}`, { type: match[1] });
    }
    paste(event) {
      const clipboard = event.clipboardData;
      if (!clipboard || !this.q) return;
      const files = [...clipboard.items]
        .filter((item) => item.kind === "file" && item.type.startsWith("image/"))
        .map((item) => item.getAsFile())
        .filter(Boolean);
      const html = clipboard.getData("text/html");
      if (!files.length && !/<(?:img|video|iframe|object|embed)\b/i.test(html)) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      const range = this.q.getSelection(true) || { index: this.q.getLength() - 1, length: 0 };
      const imageFiles = [...files];
      let safeHTML = "";
      if (html) {
        // A detached template never loads remote images. Strip resources before Quill sees HTML.
        const template = document.createElement("template");
        template.innerHTML = html;
        let skippedRemote = false;
        for (const image of template.content.querySelectorAll("img")) {
          const src = image.getAttribute("src") || "";
          if (this.validAsset(src)) continue;
          if (!files.length && src.startsWith("data:")) {
            try {
              imageFiles.push(this.dataImageFile(src));
            } catch (error) {
              this.notice(error.message);
            }
          } else if (!src.startsWith("data:") && !files.length) skippedRemote = true;
          image.remove();
        }
        template.content.querySelectorAll("video,iframe,object,embed,script,style,link,meta,source,audio,svg").forEach((node) => node.remove());
        template.content.querySelectorAll("*").forEach((node) => {
          for (const attr of [...node.attributes])
            if (/^on/i.test(attr.name) || ["srcset", "poster", "background"].includes(attr.name)) node.removeAttribute(attr.name);
        });
        safeHTML = template.innerHTML;
        if (skippedRemote) this.notice("Remote clipboard images were omitted for privacy. Download the image yourself, then use Upload image.");
      }
      const Delta = window.Quill.import("delta");
      const pasted = safeHTML
        ? this.q.clipboard.convert({ html: safeHTML, text: clipboard.getData("text/plain") })
        : new Delta().insert(clipboard.getData("text/plain") || "");
      const change = new Delta().retain(range.index).delete(range.length).concat(pasted);
      this.q.updateContents(change, "user");
      const end = range.index + pasted.length();
      this.q.setSelection(end, 0, "silent");
      imageFiles.forEach((file) => {
        void this.uploadImage(file, end);
      });
    }
    drop(event) {
      const files = [...(event.dataTransfer?.files || [])];
      if (!files.length) {
        if (/<(?:img|video|iframe|object|embed)\b/i.test(event.dataTransfer?.getData("text/html") || "")) {
          event.preventDefault();
          event.stopImmediatePropagation();
          this.notice("Use paste or the image upload button. Remote images and video embeds are not imported.");
        }
        return;
      }
      event.preventDefault();
      event.stopImmediatePropagation();
      const index = this.q.getSelection()?.index ?? this.q.getLength() - 1;
      files.forEach((file) => {
        void this.uploadImage(file, index);
      });
    }
    async uploadImage(file, index, failedJob = null) {
      if (!this.q || this.applying || this.loadFailed || this.deleting) return;
      const job = failedJob || { file, index: Math.max(0, Math.min(index ?? this.q.getLength() - 1, this.q.getLength() - 1)) };
      if (failedJob) this.failedUploads = this.failedUploads.filter((item) => item !== failedJob);
      this.uploads.add(job);
      this.renderUploads();
      try {
        if (!["image/png", "image/jpeg", "image/webp", "image/gif"].includes(file.type))
          throw new Error("Choose a PNG, JPEG, WebP, or GIF image. SVG is not supported.");
        if (!file.size || file.size > MAX_FILE) throw new Error("Image must be between 1 byte and 10 MB.");
        // Do not race an earlier document save with the first reference to this asset.
        if (this.saving) await this.saving;
        const body = new FormData();
        body.set("file", file);
        const result = await this.request(this.endpoint("/images"), { method: "POST", body, timeout: 120000 });
        if (!this.validAsset(result.url)) throw new Error("The upload returned an invalid image URL.");
        if (this.disposed) return;
        const at = Math.max(0, Math.min(job.index, this.q.getLength() - 1));
        this.q.insertEmbed(at, "image", result.url, "user");
        this.q.setSelection(at + 1, 0, "silent");
      } catch (error) {
        if (!this.disposed) {
          job.error = error.message;
          this.failedUploads.push(job);
        }
      } finally {
        this.uploads.delete(job);
        if (!this.disposed) this.renderUploads();
      }
    }
    renderUploads() {
      this.show("uploadStatus", this.uploads.size > 0);
      this.text("uploadStatus", `Uploading ${this.uploads.size} image(s)… Images are inserted only after a successful private upload.`);
      const list = this.$("uploadFailures");
      list.replaceChildren();
      for (const job of this.failedUploads) {
        const row = el("div");
        const retry = el("button", "nw-text-button", "Retry upload");
        retry.type = "button";
        retry.addEventListener("click", () => {
          void this.uploadImage(job.file, job.index, job);
        });
        const discard = el("button", "nw-text-button", "Discard image");
        discard.type = "button";
        discard.addEventListener("click", () => {
          this.failedUploads = this.failedUploads.filter((item) => item !== job);
          this.renderUploads();
        });
        row.append(el("span", "", `${job.file.name}: ${job.error}`), retry, discard);
        list.append(row);
      }
      this.renderSaveState();
    }
    setPane(pane) {
      if (this.root.classList.contains("nw-chat-open")) this.toggleChat(false);
      this.root.dataset.mobilePane = pane;
      for (const name of ["editor", "source"]) {
        this.$(`${name}Tab`).setAttribute("aria-selected", String(name === pane));
        this.$(`${name}Tab`).tabIndex = name === pane ? 0 : -1;
      }
    }
    clampLayout() {
      if (!this.note || (this.note.type === "manual" && !this.root.classList.contains("nw-chat-open")) || this.mobile.matches) return;
      const width = Math.max(1, this.$("workspaceGrid").getBoundingClientRect().width - 9);
      const min = Math.min(50, Math.max(30, (320 / width) * 100));
      const max = Math.max(min, Math.min(75, ((width - 280) / width) * 100));
      this.currentRatio = Math.max(min, Math.min(max, this.ratio));
      this.root.style.setProperty("--nw-ratio", `${this.currentRatio}%`);
      const separator = this.$("workspaceSeparator");
      separator.setAttribute("aria-valuemin", String(Math.ceil(min)));
      separator.setAttribute("aria-valuemax", String(Math.floor(max)));
      separator.setAttribute("aria-valuenow", String(Math.round(this.currentRatio)));
      separator.setAttribute("aria-valuetext", `Editor ${Math.round(this.currentRatio)} percent, source ${100 - Math.round(this.currentRatio)} percent`);
    }
    bindResize() {
      const separator = this.$("workspaceSeparator");
      this.on(separator, "keydown", (event) => {
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        const step = event.shiftKey ? 10 : 2;
        this.ratio =
          event.key === "Home"
            ? Number(separator.getAttribute("aria-valuemin"))
            : event.key === "End"
              ? Number(separator.getAttribute("aria-valuemax"))
              : this.currentRatio + (event.key === "ArrowLeft" ? -step : step);
        this.clampLayout();
        this.ratio = this.currentRatio;
        storage.set("pane-ratio", this.ratio);
      });
      this.on(separator, "pointerdown", (event) => {
        if (event.button !== 0 || this.mobile.matches) return;
        event.preventDefault();
        separator.setPointerCapture(event.pointerId);
        this.resizePointer = event.pointerId;
        this.root.classList.add("nw-resizing");
      });
      this.on(separator, "pointermove", (event) => {
        if (this.resizePointer !== event.pointerId) return;
        const rect = this.$("workspaceGrid").getBoundingClientRect();
        this.ratio = Math.max(30, Math.min(75, ((event.clientX - rect.left) / Math.max(1, rect.width - 9)) * 100));
        this.clampLayout();
      });
      const stop = () => {
        if (this.resizePointer === undefined) return;
        this.resizePointer = undefined;
        this.root.classList.remove("nw-resizing");
        this.ratio = this.currentRatio;
        storage.set("pane-ratio", this.ratio);
      };
      this.on(separator, "pointerup", stop);
      this.on(separator, "pointercancel", stop);
      this.on(separator, "lostpointercapture", stop);
    }
    videoId() {
      const id = this.note.source_meta?.video_id;
      if (typeof id === "string" && /^[a-z0-9_-]{11}$/i.test(id)) return id;
      try {
        const url = new URL(this.note.source_url);
        const candidate = ["youtube.com", "www.youtube.com", "m.youtube.com"].includes(url.hostname)
          ? url.searchParams.get("v")
          : url.hostname === "youtu.be"
            ? url.pathname.slice(1)
            : "";
        return /^[a-z0-9_-]{11}$/i.test(candidate || "") ? candidate : null;
      } catch {
        return null;
      }
    }
    segments() {
      const transcript = this.note.transcript;
      const segments = Array.isArray(transcript) ? transcript : transcript?.segments || transcript?.transcript || [];
      return Array.isArray(segments) ? segments : [];
    }
    renderSource() {
      if (this.note.type === "manual") return;
      const sourceBusy = ["queued", "extracting"].includes(this.note.source_status);
      const generationBusy = ["queued", "generating"].includes(this.note.generation_status);
      const sourceFailed = this.note.source_status === "failed";
      const progress = this.note.progress?.message || "";
      this.text(
        "sourceState",
        sourceFailed
          ? this.note.source_error || "Source extraction failed. Please retry."
          : sourceBusy
            ? progress || "Preparing your source… You can keep writing."
            : "",
      );
      this.show("sourceState", sourceBusy || sourceFailed);
      this.$("sourceState").dataset.failed = String(sourceFailed);
      this.show("sourceRetry", sourceFailed);
      this.show("sourceRetryLanguage", sourceFailed && this.note.type === "youtube");
      if (!this.$("retryLanguage").value) this.$("retryLanguage").value = this.note.source_meta?.language || "en";
      this.show("jobCancel", sourceBusy || generationBusy);

      const meta = this.note.source_meta || {};
      if (sourceFailed && Array.isArray(meta.available_languages)) {
        const codes = meta.available_languages.map((item) => (typeof item === "string" ? item : item.language_code || item.code)).filter(Boolean);
        if (codes.length) this.$("retryLanguage").placeholder = codes.join(", ");
      }
      this.show("statusRefresh", sourceBusy || sourceFailed || generationBusy || this.note.generation_status === "failed");
      const media = this.$("sourceMedia");

      if (this.note.type === "youtube") {
        const id = this.videoId();

        if (id) {
          if (!media.querySelector("iframe")) {
            const iframe = el("iframe", "nw-video-frame");
            iframe.id = "sourceVideo";
            iframe.title = "YouTube source video";
            iframe.src = `https://www.youtube.com/embed/${id}?enablejsapi=1&origin=${encodeURIComponent(location.origin)}&playsinline=1`;
            iframe.allow = "accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; fullscreen";
            iframe.referrerPolicy = "strict-origin-when-cross-origin";
            iframe.allowFullscreen = true;
            media.append(iframe);
          }
        }
        this.show("transcriptHeading", true);
        this.text("transcriptLanguage", `${meta.language || ""}${meta.is_generated ? " · Auto captions" : ""}`);
        const signature = JSON.stringify(this.note.transcript);
        if (signature !== this.transcriptSignature) {
          this.transcriptSignature = signature;
          const list = this.$("transcriptList");
          list.replaceChildren();
          this.segments().forEach((segment) => {
            const start = Number(segment.start ?? segment.start_seconds);
            if (!Number.isFinite(start) || start < 0 || typeof segment.text !== "string") return;
            const row = el("button", "nw-transcript-row");
            row.type = "button";
            row.setAttribute("aria-label", `Seek to ${timestamp(start)}: ${segment.text}`);
            row.append(el("time", "", timestamp(start)), el("span", "", segment.text));
            row.addEventListener("click", () => this.seek(start));
            list.append(row);
          });
          if (!list.children.length)
            list.append(
              el(
                "p",
                "nw-muted",
                sourceBusy
                  ? "The timestamped transcript will appear here when ready."
                  : "No timestamped captions are available. See the extraction message above.",
              ),
            );
        }
      } else {
        const url = this.endpoint("/source");

        this.show("transcriptHeading", false);
        this.show("transcriptList", false);
        if (meta.asset_id && !media.querySelector("iframe")) {
          const iframe = el("iframe", "nw-pdf-frame");
          iframe.title = "Original PDF document";
          iframe.src = url;
          media.append(iframe);
          const fallback = el("a", "nw-text-button", "View PDF in a new tab");
          fallback.append(this.svg("external-link"));
          fallback.href = url;
          fallback.target = "_blank";
          fallback.rel = "noopener noreferrer";
          media.append(fallback);
        }
      }
      const state = this.note.generation_status;

      this.text(
        "generationState",
        state === "failed"
          ? this.note.generation_error || "Generation failed. Open Generate to retry with your preferred settings."
          : state === "ready"
            ? this.note.generation_result?.metadata?.auto_applied
              ? ""
              : "Generated content is ready to review."
            : generationBusy
              ? progress || "Creating a study guide from your source…"
              : state === "canceled"
                ? "Generation canceled. Your existing notes are unchanged. Generate again whenever you are ready."
                : "",
      );
      this.show("generationState", !!this.$("generationState").textContent);
      this.$("generationState").dataset.failed = String(state === "failed");
      this.show("generationPreviewOpen", state === "ready" && !!this.note.generation_result?.delta);
      this.updateApplyButtons();
    }
    seek(seconds) {
      const value = Number(seconds);
      if (this.note.type !== "youtube" || !Number.isFinite(value) || value < 0 || value > 604800) return;
      this.setPane("source");
      const iframe = this.$("sourceMedia").querySelector("iframe");
      if (!iframe) return;
      // enablejsapi commands are addressed only to this validated YouTube iframe origin.
      iframe.contentWindow?.postMessage(JSON.stringify({ event: "command", func: "seekTo", args: [value, true] }), "https://www.youtube.com");
      iframe.contentWindow?.postMessage(JSON.stringify({ event: "command", func: "playVideo", args: [] }), "https://www.youtube.com");
    }
    async poll(manual = false) {
      if (!this.note || this.polling || this.disposed || (this.note.type === "manual" && !manual)) return;
      this.polling = true;
      try {
        const result = await this.request(this.endpoint("/status"), { timeout: 20000 });
        if (this.disposed) return;
        // Only adopt server-generated content when there is no draft or request in flight.
        if (Number.isInteger(result.revision) && result.revision > this.revision && result.generation_result?.metadata?.auto_applied) {
          if (!this.unsaved() && !this.conflict && this.q && !this.loadFailed) {
            const delta = this.validateDelta(result.content);
            this.q.setContents(copy(delta), "silent");
            this.q.history.clear();
            this.note.content = copy(delta);
            this.revision = result.revision;
            this.savedVersion = this.version;
          } else if (this.contentDirty() || this.saving) {
            this.setConflict();
          }
        }
        for (const key of [
          "source_status",
          "source_error",
          "source_meta",
          "transcript",
          "source_url",
          "generation_status",
          "generation_error",
          "generation_result",
          "progress",
        ])
          this.note[key] = result[key];
        this.renderSource();
        this.pollErrorShown = false;
      } catch (error) {
        if (manual || (error.status === 401 && !this.pollErrorShown)) {
          this.notice(error.message);
          this.pollErrorShown = true;
        } else this.text("generationState", "Status refresh interrupted. Your editor is unaffected; use Refresh status to retry.");
      } finally {
        this.polling = false;
      }
    }
    async sourceAction(action) {
      if (this.sourceActionBusy) return;
      this.sourceActionBusy = true;
      this.$("sourceRetry").disabled = true;
      this.$("jobCancel").disabled = true;
      try {
        const body = action === "retry-source" && this.note.type === "youtube" ? { language: this.$("retryLanguage").value.trim() || "en" } : undefined;
        await this.request(this.endpoint(`/${action}`), { method: "POST", body });
        await this.poll(true);
      } finally {
        this.sourceActionBusy = false;
        this.$("sourceRetry").disabled = false;
        this.$("jobCancel").disabled = false;
      }
    }
    accessMessage(target) {
      const container = this.$(target);
      container.replaceChildren();
      if (!this.data.user.has_access) {
        container.append(el("p", "nw-muted", "An active trial or subscription is required for AI features."));
        const link = el("a", "nw-text-button", "View your account & access options");
        link.append(this.svg("external-link"));
        link.href = "/account";
        container.append(link);
      }
    }
    openGenerate() {
      this.show("generateError", false);
      this.accessMessage("generationAccess");
      this.$("generateSubmit").disabled = !this.data.user.has_access || this.note.source_status !== "ready";
      this.openDialog("generateDialog", "outputLanguage");
    }
    async generate() {
      if (this.dialogBusy.has("generateDialog") || !this.data.user.has_access) return;
      this.dialogBusy.add("generateDialog");
      this.$("generateSubmit").disabled = true;
      this.show("generateError", false);
      try {
        const result = await this.request(this.endpoint("/generate"), {
          method: "POST",
          body: {
            output_language: this.$("outputLanguage").value.trim(),
            detail: this.$("generationDetail").value,
            generation_mode: this.$("generationOutput").value,
          },
        });
        this.note.generation_status = result.generation_status;
        this.note.generation_error = null;
        this.note.progress = { message: "Queued for generation" };
        this.renderSource();
        this.$("generateDialog").close();
        if (this.mobile.matches) this.setPane("source");
        await this.poll();
      } catch (error) {
        this.text("generateError", error.message);
        this.show("generateError", true);
      } finally {
        this.dialogBusy.delete("generateDialog");
        this.$("generateSubmit").disabled = !this.data.user.has_access;
      }
    }
    openPreview() {
      const result = this.note.generation_result;
      if (!result?.delta) return;
      try {
        this.validateDelta(result.delta);
      } catch (error) {
        this.notice(`Preview unavailable: ${error.message}`);
        return;
      }
      this.previewSignature = JSON.stringify(result.delta);
      this.show("applyError", false);
      const warnings = result.warnings || result.document?.warnings || [];
      this.text(
        "previewWarnings",
        Array.isArray(warnings) ? warnings.map((item) => (typeof item === "string" ? item : JSON.stringify(item))).join("\n") : String(warnings),
      );
      try {
        if (!this.previewQ && window.Quill)
          this.previewQ = new window.Quill(this.$("generationPreview"), {
            theme: "snow",
            readOnly: true,
            formats: FORMATS,
            modules: { toolbar: false, syntax: { hljs: window.hljs } },
          });
        if (this.previewQ) this.previewQ.setContents(copy(result.delta), "silent");
        else this.text("generationPreview", result.delta.ops.map((op) => (typeof op.insert === "string" ? op.insert : "[formula]")).join(""));
      } catch {
        this.text("generationPreview", result.delta.ops.map((op) => (typeof op.insert === "string" ? op.insert : "[formula]")).join(""));
      }
      this.updateApplyButtons();
      this.openDialog("previewDialog");
    }
    updateApplyButtons() {
      const previewChanged = this.previewSignature !== JSON.stringify(this.note?.generation_result?.delta);
      const blocked =
        !this.q || this.loadFailed || this.conflict || this.unsaved() || this.applying || this.note?.generation_status !== "ready" || previewChanged;
      this.$("applyAppend").disabled = !!blocked;
      this.$("applyReplace").disabled = !!blocked;
      this.text(
        "applyHint",
        previewChanged
          ? "Open or reopen the preview to review the latest generated result before applying it."
          : blocked
            ? "Save all edits and finish or discard pending image uploads before applying a preview. Conflicts must be resolved first."
            : "Append keeps your existing notes. Replace requires confirmation. Both check the saved revision before applying.",
      );
    }
    async applyGeneration(mode) {
      if (this.unsaved() || this.conflict || !this.q || this.applying || this.previewSignature !== JSON.stringify(this.note.generation_result?.delta)) return;
      if (
        mode === "replace" &&
        !(await this.confirm(
          "Replace the saved note?",
          "The generated preview will replace the current note. Export a draft first if you want a separate backup.",
          "Replace with preview",
        ))
      )
        return;
      // Confirmation can stay open while a previous asynchronous operation completes.
      if (
        this.unsaved() ||
        this.conflict ||
        this.note.generation_status !== "ready" ||
        this.previewSignature !== JSON.stringify(this.note.generation_result?.delta)
      )
        return;
      this.applying = true;
      this.dialogBusy.add("previewDialog");
      const snapshot = this.version;
      this.q.enable(false);
      this.renderSaveState();
      this.show("applyError", false);
      try {
        const result = await this.request(this.endpoint("/generation/apply"), { method: "POST", body: { revision: this.revision, mode } });
        this.validateDelta(result.content);
        if (!Number.isInteger(result.revision)) throw new Error("The insertion response did not include a valid saved revision.");
        if (this.version !== snapshot) {
          this.setConflict();
          throw new Error("The note changed during insertion. Local edits were preserved; export and reload to compare.");
        }
        this.q.setContents(copy(result.content), "silent");
        this.q.history.clear();
        this.revision = result.revision;
        this.savedVersion = this.version;
        this.saveError = "";
        this.updateWords();
        this.$("previewDialog").close();
      } catch (error) {
        if (error.status === 409) this.setConflict();
        if (!error.status || error.status >= 500) this.setConflict();
        this.text(
          "applyError",
          `${error.message} Your local editor is preserved. If the response was interrupted, export and reload to check whether insertion reached the server.`,
        );
        this.show("applyError", true);
      } finally {
        this.applying = false;
        this.dialogBusy.delete("previewDialog");
        this.q.enable(true);
        this.renderSaveState();
      }
    }
    toggleChat(open) {
      this.root.classList.toggle("nw-chat-open", open);
      this.clampLayout();
      this.show("chatPanel", open);
      this.show("chatLauncher", !open);
      this.$("chatLauncher").setAttribute("aria-expanded", String(open));
      if (open) {
        if (!this.messages.length) {
          const welcome = this.data.user.has_access
            ? "Ask for an explanation, a comparison, or a quick check of your understanding. I’ll use this note’s source."
            : "An active trial or subscription is required to use the assistant. You can continue editing your notes.";
          this.$("chatMessages").replaceChildren(el("p", "nw-muted", welcome));
          if (!this.data.user.has_access) {
            const link = el("a", "nw-text-button", "View account & access options");
            link.append(this.svg("external-link"));
            link.href = "/account";
            this.$("chatMessages").append(link);
          }
        }
        this.$("chatSend").disabled = !this.data.user.has_access || this.chatBusy;
        this.$("chatQuestion").focus();
      } else this.$("chatLauncher").focus();
    }
    validatedCitation(citation) {
      if (!citation || typeof citation !== "object") return null;
      if (this.note.type === "youtube") {
        const start = Number(citation.start_seconds);
        if (citation.start_seconds === null || citation.start_seconds === undefined || !Number.isFinite(start) || start < 0 || start > 604800) return null;
        const segments = this.segments();
        const end = segments.reduce(
          (max, segment) => Math.max(max, Number(segment.start ?? segment.start_seconds ?? 0) + Number(segment.duration ?? 0) + 10),
          0,
        );
        if (!segments.length || start > end) return null;
        return { label: timestamp(start), activate: () => this.seek(start) };
      }
      if (this.note.type === "pdf") {
        const page = Number(citation.page_number);
        const pages = Number(this.note.source_meta?.page_count || this.note.source_meta?.pages || 100000);
        if (!Number.isInteger(page) || page < 1 || page > pages || page > 100000) return null;
        const url = `${this.endpoint("/source")}#page=${page}`;
        return {
          label: `Page ${page}`,
          activate: () => {
            this.setPane("source");
            const iframe = this.$("sourceMedia").querySelector("iframe");
            if (iframe) iframe.src = url;
          },
        };
      }
      return null;
    }
    renderChat() {
      const list = this.$("chatMessages");
      list.replaceChildren();
      for (const message of this.messages.slice(-24)) {
        const bubble = el("article", "nw-chat-message");
        bubble.dataset.role = message.role;
        bubble.append(el("strong", "", message.role === "user" ? "YOU" : "STUDY ASSISTANT"), el("p", "", message.content));
        const citations = el("div", "nw-chat-citations");
        (message.citations || []).slice(0, 30).forEach((citation) => {
          const target = this.validatedCitation(citation);
          if (!target) return;
          const button = el("button", "", target.label);
          button.type = "button";
          button.setAttribute("aria-label", `Show source at ${target.label}`);
          button.addEventListener("click", () => {
            target.activate();
            if (this.mobile.matches) this.toggleChat(false);
          });
          citations.append(button);
        });
        if (citations.children.length) bubble.append(citations);
        list.append(bubble);
      }
      if (this.chatBusy) list.append(el("p", "nw-muted", "Looking through your source…"));
      list.scrollTop = list.scrollHeight;
    }
    async sendChat(retryQuestion = null) {
      if (this.chatBusy || this.chatStarting || !this.data.user.has_access) return;
      const question = (retryQuestion || this.$("chatQuestion").value).trim();
      if (!question) return;
      this.chatStarting = true;
      if (this.note.type === "manual" && this.unsaved()) {
        await this.save(true);
        if (this.unsaved()) {
          this.text("chatError", "Save your manual note before asking so the assistant can see the latest text.");
          this.show("chatError", true);
          this.chatStarting = false;
          return;
        }
      }
      this.chatBusy = true;
      this.chatStarting = false;
      this.$("chatSend").disabled = true;
      this.show("chatError", false);
      this.show("chatRetry", false);
      this.lastQuestion = question;
      if (!retryQuestion) {
        this.messages.push({ role: "user", content: question });
        this.$("chatQuestion").value = "";
      }
      this.messages = this.messages.slice(-24);
      this.renderChat();
      try {
        const result = await this.request(this.endpoint("/chat"), {
          method: "POST",
          body: { question, history: this.history.slice(-12).map((turn) => ({ role: turn.role, content: turn.content.slice(0, 8000) })) },
          timeout: 190000,
        });
        if (typeof result.answer !== "string") throw new Error("The assistant returned an invalid answer. Please retry.");
        const answer = result.answer.slice(0, 32000);
        this.messages.push({ role: "assistant", content: answer, citations: Array.isArray(result.citations) ? result.citations : [] });
        this.history.push({ role: "user", content: question }, { role: "assistant", content: answer.slice(0, 8000) });
        this.history = this.history.slice(-12);
        this.messages = this.messages.slice(-24);
      } catch (error) {
        this.text("chatError", error.message);
        this.show("chatError", true);
        this.show("chatRetry", true);
      } finally {
        this.chatBusy = false;
        this.$("chatSend").disabled = false;
        this.renderChat();
      }
    }
    destroy() {
      if (this.disposed) return;
      this.disposed = true;
      this.closeActionMenu(false);
      clearInterval(this.saveInterval);
      clearInterval(this.pollInterval);
      this.observe?.disconnect();
      this.removalObserver?.disconnect();
      this.requests.forEach((controller) => controller.abort());
      this.listeners.forEach((remove) => remove());
      this.q?.off("text-change", this.changeHandler);
      this.q?.disable();
      this.previewQ?.disable();
      this.root.classList.remove("nw-resizing");
      this.failedUploads = [];
      this.uploads.clear();
      instances.delete(this.root);
    }
  }

  window.notesWorkspaceInit = (root = document.getElementById("notesWorkspace")) => {
    if (!root) return null;
    if (instances.has(root)) return instances.get(root);
    try {
      const data = JSON.parse(document.getElementById("notesWorkspaceData").textContent);
      const workspace = new Workspace(root, data);
      instances.set(root, workspace);
      workspace.init();
      return workspace;
    } catch (error) {
      instances.get(root)?.destroy();
      const notice = root.querySelector("#workspaceNotice");
      notice.textContent = `The workspace could not initialize: ${error.message}. Your saved notes have not been changed.`;
      notice.hidden = false;
      return null;
    }
  };
  let registered = false;
  const register = () => {
    if (registered || !window.Alpine) return;
    registered = true;
    window.Alpine.data("notesWorkspace", () => ({
      init() {
        window.notesWorkspaceInit(this.$el);
      },
      destroy() {
        instances.get(this.$el)?.destroy();
      },
    }));
  };
  document.addEventListener("alpine:init", register, { once: true });
  register();
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", () => window.notesWorkspaceInit(), { once: true });
  else window.notesWorkspaceInit();
})();
