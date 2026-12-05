"""Template integration checks for the notes shell and SVG icon contract."""

from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader, select_autoescape

TEMPLATES = Path(__file__).resolve().parents[1] / "app" / "templates"


class WorkspaceMarkup(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.ids = {}
        self.templates = {}
        self.template_id = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            assert attrs["id"] not in self.ids, f"Duplicate ID: {attrs['id']}"
            self.ids[attrs["id"]] = (tag, attrs)
        if tag == "template":
            self.template_id = attrs.get("id")
        if tag == "svg" and self.template_id:
            self.templates[self.template_id] = attrs

    def handle_endtag(self, tag):
        if tag == "template":
            self.template_id = None


def render_workspace():
    env = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=select_autoescape(["html"]),
    )
    return env.get_template("notes_workspace.html").render(
        page="dashboard",
        csrf_token="test-token",
        request=SimpleNamespace(state=SimpleNamespace(csrf_token="test-token")),
        workspace_data={"user": {"name": "Test"}, "notes": [], "folders": []},
        url_for=lambda name, path: f"/static{path}",
    )


def test_workspace_uses_ytnotes_shell_and_favicon_logo():
    html = render_workspace()
    markup = WorkspaceMarkup(html)
    assert "<title>Ytnotes · Study workspace</title>" in html
    assert 'class="nw-logo" src="/static/favicon.svg"' in html
    assert 'id="sidebar"' not in html
    assert 'href="/projects"' not in html
    assert "workspaceSidebar" in markup.ids
    assert "sidebarCollapse" in markup.ids
    assert 'aria-label="New note"' not in html
    assert "data-create=" not in html
    assert markup.ids["dashboardNewFolder"][0] == "button"
    assert "required" in markup.ids["createFolder"][1]
    assert not any(glyph in html for glyph in "☰×＋▶▤✎✧↗▱▸▾⋯")


def test_sidebar_toggle_contains_logo_and_expand_icon():
    html = render_workspace()
    markup = WorkspaceMarkup(html)
    tag, attrs = markup.ids["sidebarCollapse"]
    assert tag == "button" and attrs["type"] == "button"
    assert "nw-sidebar-toggle" in attrs["class"].split()
    assert attrs["aria-controls"] == "workspaceSidebar"
    assert attrs["aria-expanded"] == "true"
    button = html.split('id="sidebarCollapse"', 1)[1].split("</button>", 1)[0]
    assert 'class="nw-logo nw-sidebar-toggle-logo"' in button
    assert 'src="/static/favicon.svg"' in button
    assert 'alt=""' in button
    assert "<svg" in button and 'aria-hidden="true"' in button


def test_action_menu_and_svg_templates_match_javascript_contract():
    markup = WorkspaceMarkup(render_workspace())
    tag, attrs = markup.ids["libraryActionMenu"]
    assert tag == "div" and attrs["role"] == "menu" and "hidden" in attrs
    assert not {"manageGenerate", "manageDelete", "folderDelete"} & markup.ids.keys()
    for name in (
        "menu",
        "plus",
        "chevron-right",
        "chevron-down",
        "folder",
        "youtube",
        "pdf",
        "manual",
        "rename",
        "move",
        "delete",
        "close",
        "external-link",
    ):
        icon = markup.templates[f"workspaceIconTemplate-{name}"]
        assert icon["viewbox"] == "0 0 24 24"
        assert icon["stroke-width"] == "1.75"
        assert icon["aria-hidden"] == "true"
    assert markup.ids["workspaceConfirmCancel"][0] == "button"
    assert markup.ids["workspaceConfirmYes"][0] == "button"


def test_workspace_has_shared_account_popover():
    html = render_workspace()
    markup = WorkspaceMarkup(html)
    trigger = markup.ids["sidebarAccountTrigger"][1]
    assert trigger["popovertarget"] == "sidebarAccountMenu"
    assert trigger["aria-expanded"] == "false"
    assert markup.ids["sidebarAccountMenu"][1]["popover"] == "auto"
    assert 'href="/account#subscription-heading"' in html
    assert 'href="/#faq"' in html
    assert "/static/js/sidebar-account.js" in html


def test_shared_account_menu_authentication_and_plan():
    env = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=select_autoescape(["html"]),
    )
    template = env.get_template("partials/sidebar_account.html")
    signed_in = template.render(
        user={"name": "Test", "email": "test@example.com"},
        current_plan="studio",
        csrf_token="test-token",
    )
    assert "<small>Studio</small>" in signed_in
    assert "test@example.com" in signed_in
    assert 'action="/logout"' in signed_in
    assert 'name="csrf_token" value="test-token"' in signed_in
    assert 'action="/auth"' not in signed_in
    signed_out = template.render(
        workspace_data={"user": {"name": "", "email": ""}},
        csrf_token="test-token",
    )
    assert 'action="/auth"' in signed_out
    assert "<span>Sign in</span>" in signed_out
    assert 'action="/logout"' not in signed_out
