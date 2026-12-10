"""compare_schools service + the MCP Apps view that renders it."""
import json
import re

import pytest
from fastmcp import Client

from app.mcp_server import mcp
from app.mcp_server.server import COMPARE_VIEW_URI, ON_SCREEN_NOTE
from app.services.analytics import _beds_to_str, _compute_metric
from app.services.compare import compare_schools
from app import data

DEMO = ["Stuyvesant", "Brooklyn Tech", "Bronx Science", "Fort Hamilton High School"]


# ---------- service ----------

def test_demo_schools_resolve_by_name_in_input_order():
    r = compare_schools(DEMO)
    assert [s.dbn for s in r.schools] == ["02M475", "13K430", "10X445", "20K490"]
    assert all(s.matched_by == "name" for s in r.schools)
    assert r.unmatched == []


def test_demo_schools_have_every_hs_column_filled():
    """The workshop demo must not show an N/A cell."""
    r = compare_schools(DEMO)
    ids = [m.id for m in r.metrics]
    assert ids == [
        "total_enrollment", "eni", "chronic_absent_rate",
        "regents_pct_above_64", "graduation_rate_4yr", "swd_pct", "ell_pct",
    ]
    for s in r.schools:
        assert all(s.values[m] is not None for m in ids), s.dbn
        assert all(re.fullmatch(r"\d{4}-\d{2}", s.years[m]) for m in ids), s.dbn


def test_values_match_the_shared_metric_computation():
    store = data.get_store()
    r = compare_schools(["02M475", "15K321"])
    for s in r.schools:
        dem = store.demographics
        beds = _beds_to_str(dem[dem["dbn"] == s.dbn].sort_values("ay").iloc[-1]["beds"])
        for m in ("eni", "chronic_absent_rate"):
            assert s.values[m] == _compute_metric(m, s.dbn, beds, store)


def test_exact_dbn_beats_fuzzy_search():
    r = compare_schools(["02m475", "15K321"])
    assert [(s.dbn, s.matched_by) for s in r.schools] == [("02M475", "dbn"), ("15K321", "dbn")]


def test_elementary_only_comparison_has_no_hs_columns():
    r = compare_schools(["15K321", "15K039"])
    ids = {m.id for m in r.metrics}
    assert {"ela_pct_proficient", "math_pct_proficient"} <= ids
    assert not ids & {"regents_pct_above_64", "graduation_rate_4yr"}


def test_mixed_levels_show_both_column_sets_with_na_note():
    r = compare_schools(["15K321", "02M475"])
    ids = {m.id for m in r.metrics}
    assert {"ela_pct_proficient", "graduation_rate_4yr"} <= ids
    stuy = next(s for s in r.schools if s.dbn == "02M475")
    assert stuy.values["ela_pct_proficient"] is None
    assert stuy.years["ela_pct_proficient"] is None
    assert any(n.startswith("N/A means") for n in r.notes)


def test_unmatched_and_duplicate_inputs():
    r = compare_schools(["15K051", "MS 51", "zzqx nonexistent qqq"])
    assert [s.dbn for s in r.schools] == ["15K051"]
    assert r.unmatched == ["zzqx nonexistent qqq"]


@pytest.mark.parametrize("n", [0, 1, 7])
def test_rejects_wrong_school_count(n):
    with pytest.raises(ValueError, match="2-6 schools"):
        compare_schools(["15K321"] * n)


def test_links_point_at_public_school_pages():
    r = compare_schools(["02M475", "13K430"])
    assert r.schools[0].page_url == "https://nycschools.datatribune.io/school/02M475"


def test_notes_use_neutral_language():
    r = compare_schools(DEMO + ["15K321"])
    text = " ".join(r.notes + [m.description for m in r.metrics]).lower()
    for word in ("best", "worst", "better", "worse"):
        assert not re.search(rf"\b{word}\b", text)


# ---------- MCP Apps wiring ----------

@pytest.fixture
async def mcp_client():
    async with Client(mcp) as c:
        yield c


async def test_server_advertises_the_ui_extension(mcp_client):
    caps = mcp_client.initialize_result.capabilities.model_dump(exclude_none=True)
    assert "io.modelcontextprotocol/ui" in caps.get("extensions", {})


async def test_compare_tool_links_to_ui_resource(mcp_client):
    tool = next(t for t in await mcp_client.list_tools() if t.name == "compare_schools")
    assert tool.meta["ui"]["resourceUri"] == COMPARE_VIEW_URI
    schema = tool.inputSchema["properties"]["schools"]
    assert (schema["minItems"], schema["maxItems"]) == (2, 6)


async def test_ui_resource_is_listed_with_app_mime_type(mcp_client):
    res = [r for r in await mcp_client.list_resources() if str(r.uri) == COMPARE_VIEW_URI]
    assert len(res) == 1
    assert res[0].mimeType == "text/html;profile=mcp-app"


async def test_ui_resource_reads_as_self_contained_html(mcp_client):
    [content] = await mcp_client.read_resource(COMPARE_VIEW_URI)
    assert content.mimeType == "text/html;profile=mcp-app"
    html = content.text
    assert html.lstrip().lower().startswith("<!doctype html>")
    # Spec handshake and notifications the view depends on.
    for method in ("ui/initialize", "ui/notifications/initialized",
                   "ui/notifications/tool-result", "ui/notifications/size-changed",
                   "ui/open-link"):
        assert method in html
    # Default CSP allows no external origins: no remote scripts, styles or fetches.
    assert not re.search(r"<script[^>]+src=", html)
    assert not re.search(r"<link[^>]+stylesheet", html)
    assert "fetch(" not in html
    assert not re.search(r"@import|@font-face|url\(\s*['\"]?https?:", html)


async def test_ui_resource_carries_data_tribune_branding(mcp_client):
    [content] = await mcp_client.read_resource(COMPARE_VIEW_URI)
    html = content.text
    assert '<symbol id="dt-wordmark"' in html             # Astloch wordmark as an SVG path
    assert html.count('#dt-wordmark') >= 3                # symbol use: masthead, footer, viewBox lookup
    assert 'aria-label="The Data Tribune"' in html
    assert re.search(r"SIL Open\s+Font\s+License", html)  # OFL attribution
    assert "https://nycschools.datatribune.io/" in html
    assert len(html.encode()) < 40_000


@pytest.mark.parametrize("args", [
    {"schools": '["02M475", "13K430"]'},     # JSON array sent as a string
    {"schools": "02M475, 13K430"},           # comma-separated string
    {"dbns": ["02M475", "13K430"]},          # guessed argument name
    {"dbns": '["02M475", "13K430"]'},        # both at once (seen from Claude)
])
async def test_compare_tool_accepts_common_argument_mistakes(mcp_client, args):
    r = await mcp_client.call_tool("compare_schools", args)
    assert [s["dbn"] for s in r.structured_content["schools"]] == ["02M475", "13K430"]


async def test_alias_does_not_change_advertised_schema(mcp_client):
    tool = next(t for t in await mcp_client.list_tools() if t.name == "compare_schools")
    assert set(tool.inputSchema["properties"]) == {"schools"}
    assert tool.inputSchema["required"] == ["schools"]


async def test_compare_tool_returns_structured_content(mcp_client):
    r = await mcp_client.call_tool("compare_schools", {"schools": ["02M475", "13K430"]})
    sc = r.structured_content
    assert [s["dbn"] for s in sc["schools"]] == ["02M475", "13K430"]
    assert sc["metrics"] and sc["source"]


async def test_compare_tool_text_tells_the_model_the_view_is_on_screen(mcp_client):
    """LibreChat and other hosts hand the model only the result's text
    content; structuredContent and _meta go to the App view. Without a
    note in the text, the model repeats the on-screen table as markdown.
    The note is unconditional (the server cannot see the host's
    capabilities on a stateless transport) and the figures stay in the
    text so the model can still answer follow-up questions."""
    r = await mcp_client.call_tool("compare_schools", {"schools": ["02M475", "13K430"]})
    [block] = r.content
    text = block.text
    assert text.startswith(ON_SCREEN_NOTE)
    assert "Do not repeat" in ON_SCREEN_NOTE
    assert "table and chart" in ON_SCREEN_NOTE
    figures = json.loads(text[len(ON_SCREEN_NOTE):])
    assert figures == r.structured_content
    assert [s["dbn"] for s in figures["schools"]] == ["02M475", "13K430"]


async def test_compare_tool_keeps_its_output_schema(mcp_client):
    # Returning a ToolResult drops the inferred schema; the tool declares it.
    tool = next(t for t in await mcp_client.list_tools() if t.name == "compare_schools")
    assert tool.outputSchema is not None
    assert {"schools", "metrics", "unmatched", "notes", "source"} <= set(tool.outputSchema["properties"])


async def test_compare_tool_count_error_reaches_agent(mcp_client):
    from fastmcp.exceptions import ToolError
    with pytest.raises(ToolError):
        await mcp_client.call_tool("compare_schools", {"schools": ["02M475"]})
