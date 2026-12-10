"""Side-by-side comparison of a handful of named schools.

`compare_schools(["Stuyvesant", "13K430", ...])` resolves each input to a
school (exact DBN first, then the same fuzzy name search `search_schools`
uses) and returns one row per school with the headline metrics that fit
the grade bands present, the school year each value describes, and the
caveats that apply. It powers the MCP Apps comparison view; the values
come from `analytics._compute_metric`, so they are identical to every
other surface.
"""

import re
from typing import Optional

import pandas as pd

from .. import data
from .analytics import _beds_to_str, _compute_metric
from .models import ComparedSchool, ComparisonMetric, SchoolComparison
from .schools import _ay_label, _nysed_years, search_schools

SITE_URL = "https://nycschools.datatribune.io"

MIN_SCHOOLS = 2
MAX_SCHOOLS = 6

_FULL_DBN_RE = re.compile(r"^\d{2}[MXKQR]\d{3}$", re.IGNORECASE)

# Levels that sit grade-3-8 state tests / sit Regents and graduate a cohort.
# Unknown levels (K-12, K-6, ...) are classified by these two sets and then
# columns where every school is N/A are dropped, so a stray level cannot
# leave a column of N/A.
_HS_LEVELS = {"high", "6-12", "K-12"}
_NON_EXAM_LEVELS = {"high"}

# Column order. Each entry: id, header, format, description.
_METRICS: dict[str, tuple[str, str, str]] = {
    "total_enrollment": (
        "Enrollment", "count",
        "Students enrolled (NYC DOE demographics export).",
    ),
    "eni": (
        "Economic Need", "pct",
        "Economic Need Index, the DOE poverty composite (0–100%).",
    ),
    "chronic_absent_rate": (
        "Chronic Absenteeism", "pct",
        "Share of students absent 10% or more of the school year (NYSED report card, All Students).",
    ),
    "ela_pct_proficient": (
        "ELA Proficient", "pct",
        "Share of students at Level 3–4 on the NYS grades 3–8 ELA test, all grades.",
    ),
    "math_pct_proficient": (
        "Math Proficient", "pct",
        "Share of students at Level 3–4 on the NYS grades 3–8 math test, all grades.",
    ),
    "regents_pct_above_64": (
        "Regents Passing", "pct",
        "Mean share of Regents test-takers scoring 65 or higher, across all exams.",
    ),
    "graduation_rate_4yr": (
        "4-Year Graduation", "pct",
        "4-year cohort graduation rate (NYSED report card, All Students).",
    ),
    "swd_pct": (
        "Students With Disabilities", "pct",
        "Share of students with an IEP (NYC DOE demographics export).",
    ),
    "ell_pct": (
        "English Learners", "pct",
        "Share of students who are English language learners (NYC DOE demographics export).",
    ),
}

# Values read straight from the school's latest demographics row.
_DEMOGRAPHIC_METRICS = ("total_enrollment", "swd_pct", "ell_pct")

SOURCE = (
    "Sources: NYC DOE demographics export; NYS grades 3–8 ELA and math "
    "tests; NYS Regents results; NYSED School Report Card (chronic "
    "absenteeism, graduation). Compiled by NYC Schools Agentic "
    f"({SITE_URL}/sources)."
)


def _latest(df: pd.DataFrame, col: str) -> Optional[pd.Series]:
    rows = df.dropna(subset=[col])
    if rows.empty:
        return None
    return rows.sort_values("ay").iloc[-1]


def _metric_year(name: str, dbn: str, beds: Optional[str], store) -> Optional[str]:
    """The school year a metric value describes. Mirrors the row each
    `analytics._*_for` helper picks, so the label belongs to the value."""
    if name in _DEMOGRAPHIC_METRICS or name == "eni":
        row = _latest(store.demographics[store.demographics["dbn"] == dbn], name)
        return _ay_label(int(row["ay"])) if row is not None else None
    if name in ("ela_pct_proficient", "math_pct_proficient"):
        df = store.ela if name == "ela_pct_proficient" else store.math
        rows = df[(df["dbn"] == dbn) & (df["grade"] == "All Grades")]
        row = _latest(rows, "level_3_4_pct")
        return _ay_label(int(row["ay"])) if row is not None else None
    if name == "regents_pct_above_64":
        rows = store.regents[store.regents["dbn"] == dbn]
        return _ay_label(int(rows["ay"].max())) if not rows.empty else None
    if not beds:
        return None
    if name == "chronic_absent_rate":
        df = store.nysed_chronic
        rows = df[(df["ENTITY_CD"] == beds) & (df["SUBGROUP_NAME"] == "All Students")]
        kind = "school_year"
    elif name == "graduation_rate_4yr":
        df = store.nysed_hs_grad
        rows = df[(df["ENTITY_CD"] == beds) & (df["COHORT"] == "4-Year")
                  & (df["SUBGROUP_NAME"] == "All Students")]
        kind = "graduation"
    else:
        return None
    if rows.empty:
        return None
    return _nysed_years(rows["YEAR"].max(), kind)["school_year"]


def _metric_value(name: str, dbn: str, beds: Optional[str], latest_dem) -> Optional[float]:
    if name in _DEMOGRAPHIC_METRICS:
        if latest_dem is None or pd.isna(latest_dem.get(name)):
            return None
        return float(latest_dem[name])
    return _compute_metric(name, dbn, beds, data.get_store())


def _opt_str(row, col: str) -> Optional[str]:
    if row is None:
        return None
    v = row.get(col)
    return v if isinstance(v, str) and v else None


def _resolve(query: str, dbns: set[str]) -> tuple[Optional[str], str]:
    q = query.strip()
    if _FULL_DBN_RE.match(q) and q.upper() in dbns:
        return q.upper(), "dbn"
    hits = search_schools(q, limit=1)
    return (hits[0].dbn, "name") if hits else (None, "name")


def compare_schools(schools: list[str]) -> SchoolComparison:
    """Compare 2-6 schools, given as DBNs or names, side by side."""
    queries = [s for s in (schools or []) if s and s.strip()]
    if not MIN_SCHOOLS <= len(queries) <= MAX_SCHOOLS:
        raise ValueError(
            f"compare_schools takes {MIN_SCHOOLS}-{MAX_SCHOOLS} schools "
            f"(DBNs or names); got {len(queries)}."
        )
    store = data.get_store()
    dem = store.demographics
    all_dbns = set(dem["dbn"].unique())
    loc_by_dbn = store.locations.drop_duplicates("dbn").set_index("dbn")

    resolved: list[tuple[str, str, str]] = []  # (query, dbn, matched_by)
    unmatched: list[str] = []
    for q in queries:
        dbn, how = _resolve(q, all_dbns)
        if dbn is None:
            unmatched.append(q)
        elif dbn not in {d for _, d, _ in resolved}:
            resolved.append((q.strip(), dbn, how))

    rows = []
    for q, dbn, how in resolved:
        sdem = dem[dem["dbn"] == dbn].sort_values("ay")
        rows.append((q, dbn, how, sdem.iloc[-1] if not sdem.empty else None))
    levels = {_opt_str(latest, "school_level") for *_, latest in rows}

    wanted = ["total_enrollment", "eni", "chronic_absent_rate"]
    if any(lv not in _NON_EXAM_LEVELS for lv in levels):
        wanted += ["ela_pct_proficient", "math_pct_proficient"]
    if any(lv in _HS_LEVELS for lv in levels):
        wanted += ["regents_pct_above_64", "graduation_rate_4yr"]
    wanted += ["swd_pct", "ell_pct"]

    out: list[ComparedSchool] = []
    for q, dbn, how, latest in rows:
        beds = _beds_to_str(latest["beds"]) if latest is not None else None
        values = {m: _metric_value(m, dbn, beds, latest) for m in wanted}
        years = {
            m: (_metric_year(m, dbn, beds, store) if values[m] is not None else None)
            for m in wanted
        }
        loc = loc_by_dbn.loc[dbn] if dbn in loc_by_dbn.index else None
        nta = loc.get("nta_name") if loc is not None else None
        district = latest.get("district") if latest is not None else None
        out.append(ComparedSchool(
            dbn=dbn,
            school_name=str(latest["school_name"]) if latest is not None else dbn,
            school_level=_opt_str(latest, "school_level"),
            boro=_opt_str(latest, "boro"),
            district=int(district) if district is not None and pd.notna(district) else None,
            neighborhood=nta if isinstance(nta, str) and nta else None,
            query=q,
            matched_by=how,
            values=values,
            years=years,
            page_url=f"{SITE_URL}/school/{dbn}",
        ))

    # Drop columns where no school has a value.
    shown = [m for m in wanted if any(s.values[m] is not None for s in out)]
    for s in out:
        s.values = {m: s.values[m] for m in shown}
        s.years = {m: s.years[m] for m in shown}

    metrics = [
        ComparisonMetric(id=m, label=_METRICS[m][0], format=_METRICS[m][1],
                         description=_METRICS[m][2])
        for m in shown
    ]
    return SchoolComparison(
        schools=out,
        metrics=metrics,
        unmatched=unmatched,
        notes=_notes(out, shown),
        source=SOURCE,
    )


def _notes(schools: list[ComparedSchool], shown: list[str]) -> list[str]:
    notes: list[str] = []
    years = {y for s in schools for y in s.years.values() if y}
    if len(years) > 1:
        notes.append(
            "Each metric uses the latest year the school reported, so years "
            "differ across columns (" + ", ".join(sorted(years)) + "). The "
            "year for each value is shown with it."
        )
    exam_years = {
        int(s.years[m][:4])
        for s in schools for m in ("ela_pct_proficient", "math_pct_proficient")
        if m in s.years and s.years[m]
    }
    if exam_years and min(exam_years) < 2022 <= max(exam_years):
        notes.append(
            "Grades 3–8 test results before 2022-23 used the Common Core "
            "standards and are not comparable with later years."
        )
    if any(v is None for s in schools for v in s.values.values()):
        notes.append(
            "N/A means the metric does not apply at the school's grade band "
            "or the school reported no data."
        )
    if "graduation_rate_4yr" in shown:
        notes.append(
            "Graduation rates are for the cohort that finished in the year "
            "shown (NYSED counts graduates through August of that year)."
        )
    if any(s.matched_by == "name" for s in schools):
        notes.append(
            "Schools given by name were matched by fuzzy search; check each "
            "DBN against the school you meant."
        )
    return notes
