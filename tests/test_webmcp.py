"""WebMCP declarative-form annotations on /zoned and /search.

Substring-level guard against accidentally dropping the WebMCP attributes
during a template refactor. Does NOT validate the spec — that's what the
Chrome DevTools "agentic browsing" Lighthouse audit is for.
"""
import re

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.mark.parametrize(
    "path, expected_tool",
    [
        # Pages that host toolnames inline in their primary content pick
        # the rest up via the webmcp_exclude re-include of the global
        # partial — every page must expose all three tools.
        ("/zoned", "find-zoned-schools-by-address"),
        ("/zoned", "search-schools-by-name"),
        ("/zoned", "find-schools-in-neighborhood"),
        ("/search", "search-schools-by-name"),
        ("/search", "find-zoned-schools-by-address"),
        ("/search", "find-schools-in-neighborhood"),
        ("/", "search-schools-by-name"),
        ("/", "find-zoned-schools-by-address"),
        ("/", "find-schools-in-neighborhood"),
        # Pages that pick up all toolnames via the base.html global block.
        ("/school/15K321", "search-schools-by-name"),
        ("/school/15K321", "find-zoned-schools-by-address"),
        ("/school/15K321", "find-schools-in-neighborhood"),
        ("/neighborhood/Park-Slope-Gowanus", "search-schools-by-name"),
        ("/neighborhood/Park-Slope-Gowanus", "find-zoned-schools-by-address"),
        ("/neighborhood/Park-Slope-Gowanus", "find-schools-in-neighborhood"),
        ("/sources", "search-schools-by-name"),
        ("/sources", "find-zoned-schools-by-address"),
        ("/sources", "find-schools-in-neighborhood"),
    ],
)
def test_webmcp_toolname_present(client, path, expected_tool):
    r = client.get(path)
    assert r.status_code == 200
    assert f'toolname="{expected_tool}"' in r.text


@pytest.mark.parametrize(
    "path",
    ["/", "/zoned", "/search", "/school/15K321", "/neighborhood/Park-Slope-Gowanus", "/sources"],
)
def test_webmcp_form_carries_description_and_autosubmit(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert "tooldescription=" in r.text
    assert "toolautosubmit" in r.text


@pytest.mark.parametrize(
    "path",
    ["/", "/zoned", "/search", "/school/15K321", "/neighborhood/Park-Slope-Gowanus", "/sources"],
)
def test_webmcp_input_has_param_description(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert "toolparamdescription=" in r.text


@pytest.mark.parametrize(
    "path, toolname",
    [
        # Spec compliance: each toolname must appear exactly once per page.
        # Pages with inline forms (/, /zoned) exclude those names from the
        # global-partial re-include; pages without inline forms pick up the
        # single global instance. We match ` toolname="..."` (leading space)
        # to exclude `data-toolname="..."` on the agent-active-pill <button>
        # — that's a JS-side selector hook, not a WebMCP form annotation.
        ("/", "search-schools-by-name"),
        ("/", "find-zoned-schools-by-address"),
        ("/", "find-schools-in-neighborhood"),
        ("/zoned", "find-zoned-schools-by-address"),
        ("/zoned", "search-schools-by-name"),
        ("/zoned", "find-schools-in-neighborhood"),
        ("/school/15K321", "search-schools-by-name"),
        ("/school/15K321", "find-zoned-schools-by-address"),
        ("/school/15K321", "find-schools-in-neighborhood"),
        ("/neighborhood/Park-Slope-Gowanus", "search-schools-by-name"),
        ("/sources", "search-schools-by-name"),
    ],
)
def test_webmcp_toolname_is_unique_per_page(client, path, toolname):
    r = client.get(path)
    assert r.status_code == 200
    needle = f' toolname="{toolname}"'
    assert r.text.count(needle) == 1, (
        f"{path}: expected exactly one form-level toolname={toolname!r}, "
        f"got {r.text.count(needle)}"
    )


# The two imperative-tool descriptions, verbatim from school.html. Pinned
# here so the length caps (Chrome WebMCP security guidance: lean tool
# descriptions) fail loudly if someone fattens them back up.
SCHOOL_TOOL_DESCRIPTION = (
    "Call this first for any question about the school on this page. Always "
    "returns identity and headline stats; pass sections to add blocks. "
    "peer_ranks = citywide rank vs same-level schools; peer_neighborhood = "
    "same-NTA peers; peer_district = same-district peers (null for high "
    "schools); co_located_schools = same building; staffing = "
    "counselor/social-worker FTE; ms_admission = how the school admits — "
    "quote the published priority strings verbatim. Give each stat with its "
    "cohort position."
)
SWD_TOOL_DESCRIPTION = (
    "Returns this school's Students-With-Disabilities (SWD) subgroup "
    "outcomes — graduation, chronic absenteeism, CCCR, ESSA — each with "
    "cohort_context: rank vs the same-level NYC SWD cohort, citywide median, "
    "and extremes. Quote cohort_context.narrative verbatim; it uses neutral "
    "positional language (highest/lowest quartile, above/below the median). "
    "Call this only for special-education questions: IEPs, learning "
    "disabilities, autism, speech delays, or how the school serves students "
    "with disabilities."
)


@pytest.mark.parametrize("dbn", ["15K321", "75K004", "02M475"])
def test_school_page_registers_imperative_current_school_tool(client, dbn):
    """School pages register a WebMCP imperative tool that returns the
    current school's identity + selectable comparison blocks so an
    in-browser agent has page context without DOM access."""
    r = client.get(f"/school/{dbn}")
    assert r.status_code == 200
    # Chrome 150+ API surface, with the pre-150 fallback still present.
    assert "document.modelContext" in r.text
    assert "navigator.modelContext" in r.text
    assert 'registerTool' in r.text
    assert 'name: "get_current_school_details"' in r.text
    # DBN must appear in the embedded JSON context payload.
    assert f'"dbn": "{dbn}"' in r.text
    # All four comparison dimensions must travel in the embedded context
    # (execute() selects from it client-side via `sections`).
    assert '"peer_ranks":' in r.text
    assert '"peer_neighborhood":' in r.text
    assert '"peer_district":' in r.text
    assert '"co_located_schools":' in r.text
    # Composability: the `sections` inputSchema enum must be declared.
    assert (
        'enum: ["peer_ranks", "peer_neighborhood", "peer_district", '
        '"co_located_schools", "staffing", "ms_admission", "all"]'
    ) in r.text


def test_school_page_registers_swd_specific_tool_when_outcomes_exist(client):
    """Second WebMCP tool — only registered when there's SWD data to
    return. Description steers the agent to call it for IEP/special-ed
    questions specifically. PS 321 has SWD data, so it should register
    the tool."""
    r = client.get("/school/15K321")
    assert r.status_code == 200
    assert 'name: "get_school_swd_outcomes"' in r.text
    # Tool description must name the IEP / special-ed trigger conditions
    # so the agent knows when this tool applies.
    assert "IEP" in r.text
    # cohort_context must travel in the SWD tool's payload.
    assert '"cohort_context":' in r.text


def test_school_page_imperative_tool_descriptions_are_lean(client):
    """Chrome WebMCP budgets (secure-tools page): tool description ≤ 500
    chars, parameter description ≤ 150, tool and parameter names ≤ 30.
    Pin the rendered descriptions verbatim and cap their length so drift
    or bloat fails here, not in an agent session."""
    r = client.get("/school/15K321")
    assert r.status_code == 200
    assert SCHOOL_TOOL_DESCRIPTION in r.text
    assert SWD_TOOL_DESCRIPTION in r.text
    assert len(SCHOOL_TOOL_DESCRIPTION) <= 500
    assert len(SWD_TOOL_DESCRIPTION) <= 500
    # Positive-language rule: descriptions say when to call, never "Do NOT".
    assert "Do NOT" not in SCHOOL_TOOL_DESCRIPTION
    assert "Do NOT" not in SWD_TOOL_DESCRIPTION
    script = r.text[r.text.index("const tools = [{"):]
    names = re.findall(r'\bname: "([^"]+)"', script)
    assert names == ["get_current_school_details", "get_school_swd_outcomes"]
    assert all(len(n) <= 30 for n in names)
    for desc in re.findall(r'description: "([^"]*)"', script):
        if desc not in (SCHOOL_TOOL_DESCRIPTION, SWD_TOOL_DESCRIPTION):
            assert len(desc) <= 150, desc


def test_school_page_imperative_tools_follow_current_api(client):
    """Shape of the registration, per the Nov 2026 spec draft and Chrome
    159 behavior: each tool has a title and an outputSchema; execute()
    returns an object (the browser serializes it); a bad section returns
    a readable {error}, because a thrown error is masked from the agent;
    and one AbortController owns every registration."""
    r = client.get("/school/15K321")
    assert r.status_code == 200
    script = r.text[r.text.index("const tools = [{"):]
    script = script[:script.index("</script>")]
    assert script.count("\n    title: ") == 2
    assert script.count("\n    outputSchema: ") == 2
    assert "JSON.stringify" not in script
    assert "return { error: `unknown section:" in script
    assert "mc.registerTool(tool, { signal: registration.signal })" in script
    assert "registration.abort();" in script


def test_tool_events_listen_on_model_context(client):
    """From Chrome 156 toolactivated / toolcancel fire only on
    document.modelContext; a window listener never fires."""
    r = client.get("/sources")
    assert "window.addEventListener('toolactivated'" not in r.text
    assert "window.addEventListener('toolcancel'" not in r.text
    assert "toolEvents.addEventListener('toolactivated'" in r.text
    assert "toolEvents.addEventListener('toolcancel'" in r.text


@pytest.mark.parametrize("path", ["/", "/zoned", "/sources", "/school/15K321"])
def test_declarative_tool_inputs_are_required(client, path):
    """Chrome derives inputSchema.required from the `required` attribute.
    Without it the live schema said required: [] while the manifest said
    the parameter was required."""
    r = client.get(path)
    fields = re.findall(r"<input\b[^>]*toolparamdescription=[^>]*>", r.text, re.S)
    assert len(fields) == 3
    assert all(re.search(r"\brequired\b", f) for f in fields)


def test_school_page_renders_swd_cohort_narrative(client):
    """The 'How This School Compares' section surfaces the pre-computed
    narrative strings — the journalism layer that pairs every SWD number
    with a cohort verdict."""
    r = client.get("/school/15K321")  # PS 321 — strong SWD chronic numbers
    assert r.status_code == 200
    assert "How This School Compares" in r.text
    # narrative string format: "...quartile (lowest/highest) of NYC ... schools
    # — this school: X.X%; cohort median: X.X%; ranked N of M"
    assert "quartile" in r.text
    assert "cohort median:" in r.text


def test_find_legacy_redirects_to_zoned(client):
    r = client.get("/find", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"].startswith("/zoned")


def test_find_legacy_redirect_preserves_address(client):
    r = client.get("/find", params={"address": "180 7th Ave Brooklyn"}, follow_redirects=False)
    assert r.status_code == 301
    assert "address=" in r.headers["location"]
    assert r.headers["location"].startswith("/zoned")


# ----- /llms.txt + /.well-known/webmcp -----
#
# Two emerging-convention discovery endpoints. /llms.txt orients agents to
# the site (llmstxt.org). /.well-known/webmcp declares the in-page WebMCP
# tools for pre-visit discovery (Chrome team future-work, not specced).
# Neither is required; both are additive signals for agent-first sites.

def test_llms_txt_returns_200_with_orientation_block(client):
    r = client.get("/llms.txt")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    text = r.text
    # The MCP endpoint must be discoverable — that's the whole point.
    assert "https://nycschools.datatribune.io/mcp/" in text
    # The launch posture: MCP requires a token, and llms.txt must say so.
    assert "X-Schools-Token" in text
    # Pointer to the WebMCP manifest for the in-page tool surface.
    assert "/.well-known/webmcp" in text
    # H1 + summary blockquote per llms.txt convention.
    assert text.startswith("# NYC Schools")
    assert "\n> " in text


def test_webmcp_manifest_returns_valid_json_with_all_tools(client):
    r = client.get("/.well-known/webmcp")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    manifest = r.json()
    assert manifest["name"] == "nyc-schools"
    tool_names = {t["name"] for t in manifest["tools"]}
    assert tool_names == {
        "search-schools-by-name",
        "find-zoned-schools-by-address",
        "find-schools-in-neighborhood",
    }
    # Each tool carries its endpoint + method so a pre-visit agent knows
    # how to invoke without parsing the HTML form.
    for t in manifest["tools"]:
        assert t["endpoint"].startswith("/")
        assert t["method"] in ("GET", "POST")
        assert t["inputSchema"]["type"] == "object"
        assert t["inputSchema"]["required"]  # at least one required field


def test_webmcp_manifest_strings_match_form_partial(client):
    """Drift guard: every tool name and description in the manifest must
    appear verbatim in the rendered form partial. If the two are
    edited independently, the manifest stops being an honest
    declaration. Catches this in one place rather than discovering
    drift via agent confusion."""
    manifest = client.get("/.well-known/webmcp").json()
    # /school/15K321 picks up the partial via base.html's
    # global_webmcp_forms block — convenient page to inspect.
    page = client.get("/school/15K321").text
    for tool in manifest["tools"]:
        assert f'toolname="{tool["name"]}"' in page, (
            f'manifest declares {tool["name"]!r} but the form partial does not'
        )
        assert tool["description"] in page, (
            f'manifest description for {tool["name"]!r} does not match the form'
        )


# ----- WebMCP origin trial token -----

def test_origin_trial_meta_tag_on_every_page(client):
    """The Chrome WebMCP origin trial (149+) is enabled via an
    `origin-trial` meta tag carrying a token scoped to the canonical
    origin. Without it, only flag-enabled Chromes expose our tools.
    Token expires 2027-03-30 — when this test starts failing after a
    token swap, update the substring."""
    for path in ("/", "/school/15K321", "/sources"):
        page = client.get(path).text
        assert 'http-equiv="origin-trial"' in page, f"{path} missing origin-trial meta"
        # Spot-check it's the WebMCP token (payload tail encodes the feature).
        assert "URqYIF/nYGrU/iJG4J2x3w0" in page, f"{path} has wrong/missing OT token"


# ----- /model-home: the WebMCP tour page -----

def test_model_home_page_renders_with_all_form_tools_once(client):
    """The tour hosts the three form tools inline and turns off the
    site-wide copy, so each toolname appears exactly once."""
    r = client.get("/model-home")
    assert r.status_code == 200
    assert "The WebMCP Model Home" in r.text
    assert "By Scott Klein" in r.text
    for name in (
        "search-schools-by-name",
        "find-zoned-schools-by-address",
        "find-schools-in-neighborhood",
    ):
        assert r.text.count(f' toolname="{name}"') == 1


def test_model_home_function_tools_meet_chrome_budgets(client):
    """Names ≤ 30, tool descriptions ≤ 500, parameter descriptions ≤ 150.
    The clear tool is the site's one consequential tool."""
    r = client.get("/model-home")
    script = r.text[r.text.index("const listTool = {"):]
    script = script[:script.index("</script>")]
    names = re.findall(r"\bname: '([^']+)'", script)
    assert names == [
        "list_shortlisted_schools",
        "add_school_to_shortlist",
        "clear_shortlist",
    ]
    assert all(len(n) <= 30 for n in names)
    descs = re.findall(r"description: (?:'([^']*)'|\"([^\"]*)\")", script)
    assert len(descs) >= 4
    assert all(len(a or b) <= 500 for a, b in descs)
    assert script.count("consequentialHint: true") == 1
    assert script.count("readOnlyHint: true") == 1
    # Neutral-language rule holds for tool copy too.
    for word in ("best", "worst", "better", "worse"):
        assert not re.search(rf"\b{word}\b", script)


def test_model_home_is_linked_from_footer_and_llms_txt(client):
    assert 'href="/model-home"' in client.get("/sources").text
    assert "/model-home" in client.get("/llms.txt").text


def test_side_panel_ships_on_every_page_and_follows_the_browser_tier(client):
    """The side panel's markup ships on every page, hidden by CSS. A head
    script sets a tier class (wm-tier-b: WebMCP only, tools mode;
    wm-tier-c: WebMCP + Prompt API, chat mode) and shows the panel by
    default only when the browser has WebMCP; `?chat=off` / `?chat=on`
    override. The panel declares no WebMCP tools of its own."""
    from pathlib import Path

    for path in ("/", "/school/02M475", "/model-home", "/sources"):
        html = client.get(path).text
        assert 'id="dt-chat"' in html, path
        assert "#dt-chat, #dt-chat-launch { display: none; }" in html, path
        assert "localStorage.setItem('dt-chat', 'off')" in html, path
        assert "hasModel ? 'wm-tier-c' : 'wm-tier-b'" in html, path
        # The trial tag must precede the script that checks for WebMCP.
        assert html.index('http-equiv="origin-trial"') < html.index("hasModel ? 'wm-tier-c'"), path
    partial = (Path(__file__).parent.parent / "app/web/templates/partials/_chat_panel.html").read_text()
    body = partial.split("#}", 1)[1]
    assert "toolname=" not in body.split("<script>")[0]
    assert "registerTool" not in body
    assert "innerHTML" not in body
    assert "Never say best, worst, better or worse." in body
    # Tools mode: its title, its note, and the move from tier C to tier B
    # when the model turns out to be unavailable.
    assert "This Page’s Tools" in body
    assert "To ask questions here, use Chrome with its built-in AI." in body
    assert "root.classList.add('wm-tier-b')" in body


def test_side_panel_shows_a_working_indicator_from_submit_to_first_token():
    """On-device model calls take seconds with nothing on screen: session
    creation before the first note, each constrained prompt, and the time
    to the first streamed token. One animated indicator appears the
    moment the question is sent and stays, with the current step named,
    until the answer starts; it stands still under prefers-reduced-motion."""
    from pathlib import Path

    body = (Path(__file__).parent.parent / "app/web/templates/partials/_chat_panel.html").read_text()
    css, script = body.split("<script>", 1)
    assert ".dt-chat-working::before" in css
    assert "@keyframes dt-spin" in css
    assert "@media (prefers-reduced-motion: reduce)" in css
    # Created in the submit handler, before answer() builds the sessions.
    submit = script[script.index("form.addEventListener('submit'"):]
    assert submit.index("working(") < submit.index("await answer(")
    for step in ("Thinking…", "Choosing a tool…", "Running ${tool.name}…", "Writing the answer…"):
        assert step in script, step
    # Removed when the first token arrives, not before the stream starts.
    stream = script[script.index("for await (const chunk of session.promptStreaming"):]
    assert stream.index("note.remove()") < stream.index("bubble.textContent = turn.text")


def test_homepage_carries_one_webmcp_line_per_browser_tier(client):
    """The homepage sends all three WebMCP lines; the tier class picks one
    with CSS. Line A is the visible default, so readers without JavaScript
    and agents that fetch the HTML get the accurate one. No em dashes."""
    html = client.get("/").text
    line = html[html.index('<p class="wm-line'):]
    line = line[: line.index("</p>")]
    assert "If you use a recent version of Chrome on a computer, you can try" in line
    assert "The panel at the right lists the tools this site gives AI agents" in line
    assert "can run an AI model on this computer" in line
    assert line.count('href="/model-home"') == 3
    assert 'href="?chat=on"' in line
    assert "—" not in line
    for hook in ("wm-line-a", "wm-line-b", "wm-line-c", "wm-wide", "wm-narrow", "wm-turn-on"):
        assert hook in line, hook
    assert ".wm-line-b, .wm-line-c, .wm-turn-on, .wm-narrow { display: none; }" in html
    assert "html.wm-tier-b .wm-line-b, html.wm-tier-c .wm-line-c { display: inline; }" in html


def test_browser_page_renders_and_shares_the_detection_code(client):
    """/browser tells a reader what the browser supports and the probable
    reason when a feature is missing. It must use window.dtBrowser, the
    one copy of the detection code in base.html, and say what a page
    cannot know."""
    r = client.get("/browser")
    assert r.status_code == 200
    html = r.text
    assert "What Your Browser Supports" in html
    assert "By Scott Klein" in html
    assert "const dt = window.dtBrowser;" in html
    assert "window.dtBrowser = {" in html
    # The page script must not ask Chrome about the model by itself.
    page_script = html[html.index("const dt = window.dtBrowser;"):]
    page_script = page_script[: page_script.index("</script>")]
    assert "LanguageModel.availability" not in page_script
    assert "innerHTML" not in page_script
    for text in (
        "chrome://on-device-internals",
        "chrome://flags/#enable-webmcp-testing",
        "window.isSecureContext",
        "Chromium does not include it",
        "probable causes",
    ):
        assert text in html, text
    # Linked from the homepage lines for tiers A and B, and from model home.
    home = client.get("/").text
    assert home.count('href="/browser"') == 2
    assert 'href="/browser"' in client.get("/model-home").text
