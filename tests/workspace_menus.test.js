const test = require("node:test");
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { runInNewContext } = require("node:vm");

const source = readFileSync(join(__dirname, "../app/static/js/notes-workspace.js"), "utf8");
const entry = "  window.notesWorkspaceInit =";
assert.ok(source.includes(entry), "Workspace test exposure point must exist");

function harness({ active = false } = {}) {
  // Only the DOM surface exercised below; no browser layout, bubbling, or app startup.
  let document;
  class Element {
    constructor(tagName = "div") {
      Object.assign(this, {
        tagName,
        children: [],
        attrs: {},
        dataset: {},
        style: {},
        events: {},
        hidden: false,
        disabled: false,
        isConnected: true,
        value: "",
        rect: { left: 0, top: 0, right: 150, bottom: 100, width: 150, height: 100 },
      });
    }
    get value() {
      return this._value || "";
    }
    set value(value) {
      this._value = this.tagName === "select" && !this.children.some((option) => option.value === value) ? "" : value;
    }
    add(option) {
      this.append(option);
      if (this.children.length === 1) this.value = option.value;
    }
    reset() {
      this.resetCount = (this.resetCount || 0) + 1;
    }
    append(...nodes) {
      for (const node of nodes) {
        node.parentNode = this;
        this.children.push(node);
      }
    }
    replaceChildren(...nodes) {
      this.children.forEach((node) => {
        node.isConnected = false;
      });
      this.children = [];
      this.append(...nodes);
    }
    setAttribute(name, value) {
      this.attrs[name] = String(value);
    }
    getAttribute(name) {
      return this.attrs[name];
    }
    addEventListener(type, handler, options = {}) {
      (this.events[type] ||= []).push({ handler, once: options.once });
    }
    removeEventListener(type, handler) {
      this.events[type] = (this.events[type] || []).filter((item) => item.handler !== handler);
    }
    async fire(type, values = {}) {
      const event = {
        target: this,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() {
          this.defaultPrevented = true;
        },
        stopPropagation() {
          this.propagationStopped = true;
        },
        ...values,
      };
      for (const { handler, once } of [...(this.events[type] || [])]) {
        if (once) this.removeEventListener(type, handler);
        await handler(event);
      }
      return event;
    }
    focus() {
      document.activeElement = this;
    }
    contains(node) {
      return this === node || this.children.some((child) => child.contains(node));
    }
    getBoundingClientRect() {
      return this.rect;
    }
    getClientRects() {
      return this.hidden ? [] : [this.rect];
    }
    matches(selector) {
      if (selector.startsWith("#")) return this.id === selector.slice(1);
      if (selector === '[role="menuitem"]') return this.attrs.role === "menuitem";
      if (selector === "[data-menu-target]") return this.dataset.menuTarget !== undefined;
      if (selector === '[type="submit"]') return this.type === "submit";
      if (selector === "dialog[open]") return this.tagName === "dialog" && this.open;
      if (["dialog", "label"].includes(selector)) return this.tagName === selector;
      if (/^\[data-[\w-]+\]$/.test(selector)) {
        const key = selector.slice(6, -1).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
        return this.dataset[key] !== undefined;
      }
      throw new Error(`Unsupported test selector: ${selector}`);
    }
    querySelectorAll(selector) {
      return this.children.flatMap((child) => [...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)]);
    }
    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null;
    }
    closest(selector) {
      assert.equal(selector, "label");
      return this.parentNode;
    }
    cloneNode() {
      return new Element(this.tagName);
    }
    showModal() {
      this.open = true;
    }
    close(value = "") {
      this.returnValue = value;
      this.open = false;
      void this.fire("close");
    }
    get firstElementChild() {
      return this.children[0];
    }
    get lastElementChild() {
      return this.children.at(-1);
    }
  }
  document = new Element();
  document.body = new Element("body");
  document.activeElement = document.body;
  document.documentElement = { clientWidth: 640, clientHeight: 480 };
  document.readyState = "loading";
  document.createElement = (tag) => new Element(tag);
  document.createTextNode = (text) => Object.assign(new Element("text"), { textContent: text });
  const ids = {};
  document.getElementById = (id) => ids[id] || null;
  const root = new Element();
  root.classList = { toggle() {} };
  document.body.append(root);
  for (const id of [
    "libraryActionMenu",
    "librarySearch",
    "libraryList",
    "dashboardNotes",
    "noteCount",
    "dashboardNewFolder",
    "newFolder",
    "userInitial",
    "userName",
    "workspaceDashboard",
    "workspaceBody",
    "createDialog",
    "createForm",
    "createFolder",
    "createType",
    "createName",
    "createError",
    "createSubmit",
    "createHint",
    "createYoutube",
    "createPdf",
    "createLanguage",
    "youtubeFields",
    "pdfFields",
    "sourceLanguageField",
    "generationMode",
    "pdfGeneration",
    "workspaceNotice",
    "manageNoteName",
    "manageNoteFolder",
    "noteDialogTitle",
    "noteManageError",
    "noteDialog",
    "noteManageForm",
    "folderDialogTitle",
    "folderName",
    "folderError",
    "folderDialog",
    "folderForm",
    "workspaceConfirm",
    "workspaceConfirmTitle",
    "workspaceConfirmText",
    "workspaceConfirmYes",
    "workspaceConfirmCancel",
  ]) {
    ids[id] = new Element(/Dialog$|^workspaceConfirm$/.test(id) ? "dialog" : "div");
    if (["createFolder", "manageNoteFolder"].includes(id)) ids[id].tagName = "select";
    ids[id].id = id;
    root.append(ids[id]);
  }
  for (const id of ["manageNoteName", "manageNoteFolder"]) {
    const label = new Element("label");
    root.children = root.children.filter((node) => node !== ids[id]);
    label.append(ids[id]);
    root.append(label);
  }
  for (const id of ["noteManageForm", "folderForm"]) {
    const button = new Element("button");
    button.type = "submit";
    ids[id].append(button);
  }
  ids.libraryActionMenu.hidden = true;
  for (const name of ["menu", "move", "rename", "delete", "close", "youtube", "pdf", "manual", "folder", "plus", "chevron-down", "chevron-right"]) {
    const template = new Element("template");
    template.content = new Element();
    template.content.append(new Element("svg"));
    ids[`workspaceIconTemplate-${name}`] = template;
  }
  const window = new Element();
  const navigations = [];
  const location = { search: "", assign: (url) => navigations.push(url) };
  // Expose the closure-local class in memory, without changing production source.
  runInNewContext(source.replace(entry, `  window.TestWorkspace = Workspace;\n${entry}`), {
    window,
    document,
    matchMedia: () => Object.assign(new Element(), { matches: false }),
    localStorage: { getItem: () => null },
    location,
    URLSearchParams,
    ResizeObserver: class {
      observe() {}
    },
    MutationObserver: class {
      observe() {}
    },
    Option: function (text, value) {
      return Object.assign(new Element("option"), { textContent: text, value });
    },
    FormData: class {
      constructor(form) {
        this.fields = form ? { project_id: ids.createFolder.value, source_type: ids.createType.value } : {};
      }
      set(key, value) {
        this.fields[key] = value;
      }
      get(key) {
        return this.fields[key];
      }
    },
  });
  const folder = { id: "f1", name: "Folder" };
  const note = { id: "n1", name: "Note", type: "manual", project_id: folder.id };
  const other = { id: "n2", name: "Other note", type: "pdf", project_id: "f2" };
  const data = { user: { name: "Test user" }, note: active ? { ...note } : null, folders: [folder], notes: [note, other] };
  const workspace = new window.TestWorkspace(root, data);
  // Menu/form tests isolate rendering and transport, not the methods under test.
  workspace.renderLibrary = () => {};
  workspace.renderDashboard = () => {};
  const requests = [];
  workspace.request = async (path, options) => {
    requests.push({ path, ...JSON.parse(JSON.stringify(options)) });
    return options.body || {};
  };
  workspace.renderFolderSelects();
  workspace.bindActionMenu();
  function trigger(kind = "note", target = note) {
    const button = workspace.actionMenuTrigger(kind, target);
    root.append(button);
    return button;
  }
  const menu = ids.libraryActionMenu;
  const action = (name) => {
    const button = menu.children.find((item) => item.children[1].textContent === name);
    assert.ok(button, `Menu must contain ${name}`);
    return button;
  };
  async function choose(button, name) {
    await button.fire("click");
    return action(name).fire("click");
  }
  return { workspace, data, folder, note, other, ids, menu, document, root, requests, navigations, location, trigger, action, choose };
}

test("folder selects contain only real folders, require a choice, and clear removed selections", () => {
  const h = harness();
  for (const id of ["createFolder", "manageNoteFolder"]) {
    const select = h.ids[id];
    assert.equal(select.required, true);
    assert.deepEqual(
      select.children.map((option) => [option.textContent, option.value]),
      [["Folder", "f1"]],
    );
    assert.equal(select.value, "", "Rendering must not auto-select a folder");
    select.value = "f1";
  }
  h.workspace.renderFolderSelects();
  assert.equal(h.ids.createFolder.value, "f1");
  h.data.folders = [];
  h.workspace.renderFolderSelects();
  for (const id of ["createFolder", "manageNoteFolder"]) {
    assert.equal(h.ids[id].children.length, 0);
    assert.equal(h.ids[id].value, "");
  }
});

test("openCreate rejects missing or invalid folders without choosing or creating a folder", () => {
  const h = harness();
  h.workspace.toggleDrawer = () => assert.fail("Invalid creation must not open the workflow");
  for (const folderId of [undefined, "", null, "missing"]) {
    h.workspace.openCreate("manual", folderId);
    assert.equal(h.ids.createDialog.open, undefined);
    assert.equal(h.ids.createForm.resetCount, undefined);
    assert.match(h.ids.workspaceNotice.children[0].textContent, /Create a folder.*plus button/i);
    assert.equal(h.data.folders.length, 1);
  }
  h.data.folders = [];
  h.workspace.openCreate("manual", "f1");
  assert.equal(h.data.folders.length, 0);
  assert.equal(h.requests.length, 0);
});

test("folder plus opens creation in that folder for every source type", async () => {
  const h = harness();
  h.workspace.toggleDrawer = () => {};
  Object.getPrototypeOf(h.workspace).renderLibrary.call(h.workspace);
  const folderSection = h.ids.libraryList.firstElementChild;
  const plus = folderSection.children[0].children[1];
  assert.equal(plus.getAttribute("aria-label"), "Create note in Folder");
  await plus.fire("click");
  assert.equal(h.ids.createDialog.open, true);
  assert.equal(h.ids.createFolder.value, "f1");
  assert.equal(h.ids.createType.value, "youtube");
  for (const type of ["youtube", "pdf", "manual"]) {
    h.ids.createDialog.close();
    h.workspace.openCreate(type, "f1");
    assert.equal(h.ids.createType.value, type);
    assert.equal(h.ids.createFolder.value, "f1");
    assert.equal(h.document.activeElement, h.ids.createName);
  }
});

test("dashboard and sidebar folder buttons open the folder form; old create cards are inert", async () => {
  const h = harness();
  const oldCard = h.document.createElement("button");
  oldCard.dataset.create = "manual";
  h.root.append(oldCard);
  const on = h.workspace.on.bind(h.workspace);
  h.workspace.on = (target, ...args) => {
    if (target) on(target, ...args);
  };
  h.workspace.bindResize = () => {};
  h.workspace.bindUI();
  for (const id of ["dashboardNewFolder", "newFolder"]) {
    await h.ids[id].fire("click");
    assert.equal(h.ids.folderDialog.open, true);
    assert.equal(h.ids.folderDialogTitle.textContent, "New folder");
    h.ids.folderDialog.close();
  }
  await oldCard.fire("click");
  assert.equal(h.ids.createDialog.open, undefined);
});

test("type-only URLs cannot open standalone creation", () => {
  for (const type of ["youtube", "pdf", "manual"]) {
    const h = harness();
    h.location.search = `?type=${type}`;
    h.workspace.bindUI = () => {};
    h.workspace.syncSidebar = () => {};
    h.workspace.init();
    assert.equal(h.ids.createDialog.open, undefined);
    assert.match(h.ids.workspaceNotice.children[0].textContent, /Create a folder.*plus button/i);
    assert.equal(h.requests.length, 0);
  }
});

test("creation submit rejects empty, invalid, and deleted folders before sending any request", async () => {
  const h = harness();
  for (const folderId of ["", "missing", "f1"]) {
    h.ids.createFolder.value = folderId;
    if (folderId === "f1") h.data.folders = [];
    await h.workspace.createNote();
    assert.equal(h.requests.length, 0);
    assert.equal(h.ids.createError.hidden, false);
    assert.match(h.ids.createError.textContent, /Choose an existing folder/);
    assert.equal(h.workspace.dialogBusy.has("createDialog"), false);
  }
});

test("valid creation posts the explicitly chosen folder and navigates", async () => {
  const h = harness();
  h.ids.createFolder.value = "f1";
  h.ids.createType.value = "manual";
  h.workspace.request = async (path, options) => {
    assert.equal(path, "/notes");
    assert.equal(options.method, "POST");
    assert.equal(options.body.get("project_id"), "f1");
    return { redirect: "/notes/created" };
  };
  h.workspace.navigate = async (url) => h.navigations.push(url);
  await h.workspace.createNote();
  assert.deepEqual(h.navigations, ["/notes/created"]);
  assert.equal(h.ids.createSubmit.disabled, false);
});

test("moving cannot target Unfiled or a deleted folder, but unfiled notes can move into a folder", async () => {
  const h = harness();
  h.note.project_id = null;
  h.workspace.openNoteMenu(h.note, "move");
  for (const folderId of ["", "missing"]) {
    h.ids.manageNoteFolder.value = folderId;
    await h.workspace.saveNoteMenu();
    assert.equal(h.requests.length, 0);
    assert.match(h.ids.noteManageError.textContent, /Choose an existing folder/);
  }
  h.ids.manageNoteFolder.value = "f1";
  h.data.folders = [];
  await h.workspace.saveNoteMenu();
  assert.equal(h.requests.length, 0);
  h.data.folders.push(h.folder);
  await h.workspace.saveNoteMenu();
  assert.deepEqual(h.requests, [{ path: "/notes/n1/folder", method: "PATCH", body: { project_id: "f1" } }]);
});

test("the library only renders user-created folders, with no default folder", () => {
  const h = harness();
  Object.getPrototypeOf(h.workspace).renderLibrary.call(h.workspace);
  assert.equal(h.ids.libraryList.children.length, 1);
  assert.equal(h.ids.libraryList.firstElementChild.className, "nw-folder");
  h.data.folders = [];
  h.data.notes = [];
  Object.getPrototypeOf(h.workspace).renderLibrary.call(h.workspace);
  assert.equal(h.ids.libraryList.children.length, 1);
  assert.equal(h.ids.libraryList.firstElementChild.textContent, "Create a folder to add notes.");
});

test("legacy folderless notes remain accessible and searchable without a virtual folder", () => {
  const h = harness();
  h.note.project_id = null;
  h.data.folders = [];
  Object.getPrototypeOf(h.workspace).renderLibrary.call(h.workspace);
  assert.equal(h.ids.libraryList.firstElementChild.textContent, "Move these notes into a folder.");
  assert.equal(h.ids.libraryList.children[1].firstElementChild.title, "Note");
  assert.equal(h.ids.libraryList.children[1].className, "nw-note-row");
  Object.getPrototypeOf(h.workspace).renderDashboard.call(h.workspace);
  assert.equal(h.ids.dashboardNotes.firstElementChild.lastElementChild.textContent, "Choose a folder");
  h.ids.librarySearch.value = "no match";
  Object.getPrototypeOf(h.workspace).renderLibrary.call(h.workspace);
  assert.equal(h.ids.libraryList.firstElementChild.textContent, "No matching notes or folders.");
});

test("exact note/folder action lists exclude generation and clone accessible SVGs", async () => {
  const h = harness();
  for (const type of ["youtube", "pdf", "manual"]) {
    const button = h.trigger("note", { ...h.note, type });
    assert.equal(button.getAttribute("aria-haspopup"), "menu");
    assert.equal(button.getAttribute("aria-controls"), "libraryActionMenu");
    await button.fire("click");
    assert.equal(button.getAttribute("aria-expanded"), "true");
    assert.deepEqual(
      h.menu.children.map((item) => item.children[1].textContent),
      ["Move", "Rename", "Delete"],
    );
    for (const item of h.menu.children) assert.equal(item.getAttribute("role"), "menuitem");
    const svg = button.firstElementChild;
    assert.equal(svg.tagName, "svg");
    assert.equal(svg.getAttribute("aria-hidden"), "true");
    assert.equal(svg.getAttribute("focusable"), "false");
    assert.notEqual(svg, h.ids["workspaceIconTemplate-menu"].content.firstElementChild);
    h.workspace.closeActionMenu();
    assert.equal(button.getAttribute("aria-expanded"), "false");
  }
  await h.trigger("folder", h.folder).fire("click");
  assert.deepEqual(
    h.menu.children.map((item) => item.children[1].textContent),
    ["Rename", "Delete"],
  );
});

test("keyboard navigation wraps; Escape, Tab, and outside interaction dismiss and restore focus", async () => {
  const h = harness();
  const button = h.trigger();
  await button.fire("keydown", { key: "ArrowDown" });
  assert.equal(h.document.activeElement, h.menu.firstElementChild);
  for (const [key, index] of [
    ["End", 2],
    ["ArrowDown", 0],
    ["ArrowUp", 2],
    ["Home", 0],
  ]) {
    const event = await h.menu.fire("keydown", { key });
    assert.equal(event.defaultPrevented, true);
    assert.equal(h.document.activeElement, h.menu.children[index]);
  }
  const escape = await h.document.fire("keydown", { key: "Escape" });
  assert.equal(escape.defaultPrevented, true);
  assert.equal(escape.propagationStopped, true);
  assert.equal(h.menu.hidden, true);
  assert.equal(h.document.activeElement, button);
  await button.fire("keydown", { key: "ArrowUp" });
  assert.equal(h.document.activeElement, h.menu.lastElementChild);
  const tab = await h.menu.fire("keydown", { key: "Tab" });
  assert.equal(tab.defaultPrevented, false);
  assert.equal(h.menu.hidden, true);
  assert.equal(h.document.activeElement, button);
  for (const type of ["pointerdown", "click"]) {
    await button.fire("click");
    await h.document.fire(type, { target: h.menu.firstElementChild });
    assert.equal(h.menu.hidden, false, "Inside interaction must not dismiss");
    await h.document.fire(type, { target: h.ids.librarySearch });
    assert.equal(h.menu.hidden, true);
    assert.equal(h.document.activeElement, button);
  }
});

test("menu stays within viewport and restores focus to a replacement trigger", async () => {
  const h = harness();
  const button = h.trigger();
  button.rect = { left: 610, right: 638, top: 440, bottom: 468, width: 28, height: 28 };
  await button.fire("click");
  const x = parseFloat(h.menu.style.left),
    y = parseFloat(h.menu.style.top);
  assert.ok(x >= 8 && x + h.menu.rect.width <= 632);
  assert.ok(y >= 8 && y + h.menu.rect.height <= 472);
  button.isConnected = false;
  h.root.children = h.root.children.filter((node) => node !== button);
  const replacement = h.trigger();
  h.workspace.closeActionMenu();
  assert.equal(h.document.activeElement, replacement);
});

test("Rename and Move hide/disable separate fields and PATCH only their own endpoint", async () => {
  const h = harness({ active: true });
  const button = h.trigger();
  const name = h.ids.manageNoteName,
    folder = h.ids.manageNoteFolder;
  await h.choose(button, "Rename");
  assert.equal(h.ids.noteDialogTitle.textContent, "Rename note");
  assert.equal(name.closest("label").hidden, false);
  assert.equal(name.disabled, false);
  assert.equal(folder.closest("label").hidden, true);
  assert.equal(folder.disabled, true);
  assert.equal(h.document.activeElement, name);
  name.value = " Renamed ";
  folder.value = "must-not-move";
  await h.workspace.saveNoteMenu();
  assert.deepEqual(h.requests, [{ path: "/notes/n1/title", method: "PATCH", body: { name: "Renamed" } }]);
  assert.equal(h.note.name, "Renamed");
  assert.equal(h.workspace.savedTitle, "Renamed");
  assert.equal(h.note.project_id, "f1");
  assert.equal(h.ids.noteDialog.open, false);
  await h.choose(button, "Move");
  assert.equal(h.ids.noteDialogTitle.textContent, "Move note");
  assert.equal(name.closest("label").hidden, true);
  assert.equal(name.disabled, true);
  assert.equal(folder.closest("label").hidden, false);
  assert.equal(folder.disabled, false);
  assert.equal(h.document.activeElement, folder);
  name.value = ""; // An irrelevant required name must not block moving.
  h.data.folders.push({ id: "f2", name: "Destination" });
  h.workspace.renderFolderSelects();
  folder.value = "f2";
  await h.workspace.saveNoteMenu();
  assert.equal(h.requests.length, 2);
  assert.deepEqual(h.requests[1], { path: "/notes/n1/folder", method: "PATCH", body: { project_id: "f2" } });
  assert.equal(h.note.name, "Renamed");
  assert.equal(h.note.project_id, "f2");
  assert.equal(h.workspace.note.project_id, "f2");
});

test("folder Rename reuses its form and PATCHes the folder endpoint", async () => {
  const h = harness();
  await h.choose(h.trigger("folder", h.folder), "Rename");
  assert.equal(h.ids.folderDialogTitle.textContent, "Rename folder");
  assert.equal(h.document.activeElement, h.ids.folderName);
  h.ids.folderName.value = " Renamed folder ";
  await h.workspace.saveFolder();
  assert.deepEqual(h.requests, [{ path: "/notes/folders/f1", method: "PATCH", body: { name: "Renamed folder" } }]);
  assert.equal(h.folder.name, "Renamed folder");
  assert.equal(h.ids.folderDialog.open, false);
});

for (const active of [false, true]) {
  test(`${active ? "active" : "library"} note deletion requires confirmation; cancel keeps the note`, async () => {
    const h = harness({ active });
    const button = h.trigger();
    await button.fire("click");
    let pending = h.action("Delete").fire("click");
    assert.equal(h.ids.workspaceConfirm.open, true);
    assert.equal(h.ids.workspaceConfirmYes.textContent, "Delete note");
    assert.equal(h.requests.length, 0);
    await h.ids.workspaceConfirmCancel.fire("click");
    await pending;
    assert.equal(h.requests.length, 0);
    assert.ok(h.data.notes.includes(h.note));
    await button.fire("click");
    pending = h.action("Delete").fire("click");
    await h.ids.workspaceConfirmYes.fire("click");
    await pending;
    assert.deepEqual(h.requests, [{ path: "/notes/n1", method: "DELETE" }]);
    if (active) {
      assert.deepEqual(h.navigations, ["/dashboard"]);
      assert.equal(h.workspace.allowLeave, true);
    } else {
      assert.deepEqual(h.data.notes, [h.other]);
    }
  });
}

test("non-empty folders cannot be deleted or leave their notes folderless", async () => {
  const h = harness({ active: true });
  const button = h.trigger("folder", h.folder);
  await button.fire("click");
  await h.action("Delete").fire("click");
  assert.equal(h.requests.length, 0);
  assert.equal(h.ids.workspaceConfirm.open, undefined);
  assert.match(h.ids.workspaceNotice.firstElementChild.textContent, /Move or delete the notes/);
  assert.deepEqual(h.data.folders, [h.folder]);
  assert.equal(h.note.project_id, "f1");
  assert.equal(h.workspace.note.project_id, "f1");
});

test("empty folder deletion can be canceled or confirmed without changing notes", async () => {
  const h = harness();
  h.note.project_id = "f2";
  const button = h.trigger("folder", h.folder);
  await button.fire("click");
  let pending = h.action("Delete").fire("click");
  assert.equal(h.ids.workspaceConfirmYes.textContent, "Delete folder");
  assert.match(h.ids.workspaceConfirmText.textContent, /Folder/);
  await h.ids.workspaceConfirmCancel.fire("click");
  await pending;
  assert.equal(h.requests.length, 0);
  assert.deepEqual(h.data.folders, [h.folder]);
  await button.fire("click");
  pending = h.action("Delete").fire("click");
  await h.ids.workspaceConfirmYes.fire("click");
  await pending;
  assert.deepEqual(h.requests, [{ path: "/notes/folders/f1", method: "DELETE" }]);
  assert.equal(h.data.folders.length, 0);
  assert.deepEqual(h.data.notes, [h.note, h.other]);
  assert.equal(h.note.project_id, "f2");
});

test("a server rejection of folder deletion preserves local folders and notes", async () => {
  const h = harness();
  h.note.project_id = "f2";
  h.workspace.request = async () => {
    throw new Error("Move or delete the notes in this folder before deleting it.");
  };
  const button = h.trigger("folder", h.folder);
  await button.fire("click");
  const pending = h.action("Delete").fire("click");
  await h.ids.workspaceConfirmYes.fire("click");
  await pending;
  assert.deepEqual(h.data.folders, [h.folder]);
  assert.equal(h.note.project_id, "f2");
  assert.match(h.ids.workspaceNotice.firstElementChild.textContent, /Move or delete the notes/);
});

test("delete guard covers confirmation and pending requests and recovers after an error", async () => {
  const h = harness();
  const button = h.trigger();
  await button.fire("click");
  const deleteButton = h.action("Delete");
  let rejectRequest,
    requestCount = 0;
  h.workspace.request = () => {
    requestCount++;
    return new Promise((resolve, reject) => {
      rejectRequest = reject;
    });
  };
  const pending = deleteButton.fire("click");
  assert.equal(h.workspace.menuActionBusy, true);
  await button.fire("click");
  await deleteButton.fire("click");
  assert.equal(h.menu.hidden, true);
  assert.equal(requestCount, 0);
  await h.ids.workspaceConfirmYes.fire("click");
  assert.equal(requestCount, 1);
  await button.fire("click");
  await deleteButton.fire("click");
  assert.equal(h.menu.hidden, true);
  assert.equal(requestCount, 1);
  rejectRequest(new Error("Delete failed"));
  await pending;
  assert.equal(h.workspace.menuActionBusy, false);
  assert.equal(h.ids.workspaceNotice.children[0].textContent, "Delete failed");
  assert.ok(h.data.notes.includes(h.note));
  await button.fire("click");
  assert.equal(h.menu.hidden, false);
});
