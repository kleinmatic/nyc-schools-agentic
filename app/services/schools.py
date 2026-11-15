"""School data-access functions. Transport-agnostic: take primitives, return
Pydantic models. These are the operations every surface (HTML, JSON, MCP,
A2A, ACP) shares.
"""
import re
from typing import Optional

from .. import config  # noqa: F401

import pandas as pd
from rapidfuzz import fuzz

from .. import data
from .models import (
    BudgetCategory,
    BudgetSummary,
    CccrRow,
    ChronicAbsenteeismRow,
    ClassSizeRow,
    CoLocatedSchool,
    DemographicsYear,
    EssaStatus,
    ExamRow,
    ExpenditureYear,
    GraduationRow,
    HsDirectoryInfo,
    HsProgram,
    LocationInfo,
    NysedReport,
    OutOfCertYear,
    PeerExtreme,
    PeerRank,
    PtrInfo,
    RegentsRow,
    SchoolDetail,
    SchoolSummary,
    ShsatYear,
    SnapshotInfo,
    MsAdmissionInfo,
    MsProgramInfo,
    StaffingInfo,
    SubgroupStatus,
    SwdCccrOutcome,
    SwdChronicOutcome,
    SwdCohortContext,
    SwdEssaOutcome,
    SwdGradOutcome,
    SwdOutcomes,
    TeacherQualityYear,
)

_SWD_SUBGROUP = "Students with Disabilities"
_GRAD_COHORT_ORDER = {"4-Year": 0, "5-Year": 1, "6-Year": 2}

DBN_RE = re.compile(r"^\d{0,2}[MXKQR]\d{1,4}$", re.IGNORECASE)
# Cap free-text search input before the rapidfuzz scan over ~1,800 school
# names (fuzzy CPU scales with query length). Real names/DBNs are «128
# chars; anything longer is a DoS-shaped input, so treat it as no match.
MAX_QUERY_LEN = 128
_BUDGET_RE = re.compile(r"[^0-9.\-]")
_CLEAN_NAME_RE = re.compile(r"[^a-z0-9 ]")
_WHITESPACE_RE = re.compile(r"\s+")
_LEADING_ZEROS_RE = re.compile(r"\b0+(\d)")


def _clean_name(name: str) -> str:
    """Normalize a school name for matching: lowercase, strip non-alphanumerics,
    collapse whitespace. Mirrors the column upstream nycschools writes into
    `school-demographics.csv` so we can do O(1) exact-match lookups."""
    if not name:
        return ""
    s = _CLEAN_NAME_RE.sub("", name.lower())
    return _WHITESPACE_RE.sub(" ", s).strip()


# Most NYC schools are known by a level prefix plus a number, and people
# type that number far more reliably than anything else about the school.
# Two things follow:
#
#   1. The prefix is written every possible way — "P.S. 30", "PS 030",
#      "ps30" — and the level prefixes are colloquially INTERCHANGEABLE.
#      A parent says "MS 123" for a school the DOE calls J.H.S. 123;
#      I.S. and M.S. are used for each other constantly. Treating the
#      prefix as literal text to fuzzy-match gets this wrong: pure
#      rapidfuzz on "IS 123" scored I.S. 232 and I.S. 237 above the
#      actual J.H.S. 123, which fell out of the results entirely.
#   2. The NUMBER is the high-signal token and fuzzy matching dilutes it —
#      "33" partial-matches 333, 336 and 430 about as well as it matches
#      33. So an exact number match earns a large explicit boost, ahead
#      of the fuzzy score, and the prefix contributes a smaller one.
#
# Prefix is a boost and never a filter: plenty of schools carry two
# prefixes ("P.S./I.S. 187"), and a school's DOE prefix often disagrees
# with the grades it actually serves.
_PREFIX_CLASSES = {
    "ps": "elementary",
    "is": "middle",
    "ms": "middle",
    "jhs": "middle",
    "hs": "high",
}
# "ps30" with no space — clean_name leaves the prefix glued to the number.
_GLUED_PREFIX_RE = re.compile(r"\b(ps|is|ms|jhs|hs)(\d)")
# A level prefix anywhere in a raw school name, tolerating the periods and
# slashes the DOE writes ("P.S./I.S. 187", "The Christa McAuliffe
# School\I.S. 187"). Guarded on both sides so ordinary words don't match.
_NAME_PREFIX_RE = re.compile(r"(?<![a-z])(p\.?s|i\.?s|m\.?s|j\.?h\.?s|h\.?s)(?![a-z])", re.I)
# The school's own number: the first standalone number in its name.
_NAME_NUMBER_RE = re.compile(r"\b(\d{1,4})\b")
# A query that leads with an optional prefix and a number: "321",
# "ps 321", "is 123 bronx". Trailing words are ignored here — they still
# feed the fuzzy score.
_QUERY_NUMBER_RE = re.compile(r"^(?:(ps|is|ms|jhs|hs)\s+)?(\d{1,4})\b")

# The DOE writes a few names long-hand: "Public School 9 The Sarah Smith
# Garnet School" (13K009), "Middle School 322". Rewritten to the short
# prefix, in names AND queries, only when a number follows — "Stuyvesant
# High School" is left alone.
_LONG_PREFIXES = {
    "public": "ps",
    "elementary": "ps",
    "intermediate": "is",
    "middle": "ms",
    "junior high": "jhs",
    "high": "hs",
}
_LONG_PREFIX_RE = re.compile(
    r"\b(public|elementary|intermediate|middle|junior high|high) school (?=\d)"
)
# A borough at the END of a numbered query ("PS 9 Brooklyn", "ps 33 in the
# bronx"). Only the end, and only on numbered queries: "Bronx Science",
# "Brooklyn Tech" and "P.S. 195 Manhattan Beach" carry a borough word as
# part of the name.
_BOROUGH_WORDS = {
    "manhattan": "Manhattan",
    "brooklyn": "Brooklyn",
    "bklyn": "Brooklyn",
    "bronx": "Bronx",
    "queens": "Queens",
    "staten island": "Staten Island",
}
_TRAILING_BOROUGH_RE = re.compile(
    r"^(.*?\d.*?)(?:\s+in)?(?:\s+the)?\s+(" + "|".join(_BOROUGH_WORDS) + r")$"
)
_DIGITS_RE = re.compile(r"\d+")

NUMBER_MATCH_BOOST = 25.0
PREFIX_CLASS_BOOST = 8.0
# Smaller than NUMBER_MATCH_BOOST on purpose: the same number in another
# borough still outranks a different number in the named borough.
BOROUGH_MATCH_BOOST = 15.0


def _search_normalize(name: str) -> str:
    """Normalize a school name for fuzzy SEARCH (slightly more aggressive
    than `_clean_name`). On top of clean_name's lowercase + punctuation
    strip — so 'P.S. 321' becomes 'ps 321' — it splits a prefix glued to
    its number ('ps30' → 'ps 30') and strips leading zeros from any
    number, so 'PS 039 Henry Bristow' matches a user typing 'PS 39'.
    Both are common when users half-remember the school number.

    Order matters: the glue split has to run before the zero strip, since
    'ps030' has no word boundary in front of the zeros."""
    if not name:
        return ""
    s = _LONG_PREFIX_RE.sub(lambda m: _LONG_PREFIXES[m.group(1)] + " ", _clean_name(name))
    s = _GLUED_PREFIX_RE.sub(r"\1 \2", s)
    return _LEADING_ZEROS_RE.sub(r"\1", s)


def _name_prefix_classes(raw_name: str) -> set[str]:
    """Level classes a school name claims. Read off the RAW name, before
    clean_name strips the punctuation that separates a double prefix —
    'P.S./I.S. 187' becomes 'psis 187' once cleaned, which is neither."""
    return {
        _PREFIX_CLASSES[m.group(1).replace(".", "").lower()]
        for m in _NAME_PREFIX_RE.finditer(raw_name or "")
        if m.group(1).replace(".", "").lower() in _PREFIX_CLASSES
    }


def _name_number(search_name: str) -> Optional[str]:
    m = _NAME_NUMBER_RE.search(search_name or "")
    return m.group(1) if m else None


def _dbn_number(dbn: str) -> Optional[str]:
    """The school number the DBN carries ('01M364' → '364'). 256 district
    schools have no digit in their name ('Earth School'), but people still
    say 'PS 364'. Charters (district 84) are left out: their DBN numbers
    are registry numbers that nobody uses as a name."""
    dbn = dbn or ""
    if len(dbn) < 4 or dbn.startswith("84"):
        return None
    m = _DIGITS_RE.fullmatch(dbn[3:])
    return m.group(0).lstrip("0") or "0" if m else None


def _level_classes(school_level: str) -> set[str]:
    """Level classes from the grades a school serves ('K-8' → elementary
    and middle). Used only for a school whose name has no level prefix."""
    lv = (school_level or "").strip().lower()
    if lv in ("elementary", "middle", "high"):
        return {lv}
    m = re.fullmatch(r"(k|\d+)-(\d+)", lv)
    if not m:
        return set()
    lo = 0 if m.group(1) == "k" else int(m.group(1))
    hi = int(m.group(2))
    out = set()
    if lo <= 5:
        out.add("elementary")
    if lo <= 8 and hi >= 6:
        out.add("middle")
    if hi >= 9:
        out.add("high")
    return out


def _fuzzy_search(df: pd.DataFrame, qry: str, limit: int) -> pd.DataFrame:
    """Score every school against the query, return the best matches.

    Scoring:
      - Primary: rapidfuzz.partial_ratio — finds the best alignment of
        the query within the school name. Handles partial-name queries
        ("LaGuardia" → full name match) AND extra-word queries
        ("art and design high school" → "Art and Design High School")
        without the over-permissiveness of partial_token_set_ratio
        (which scores 100 for any token overlap, including "and").
      - Boost +10 for exact clean_name match.
      - Boost +5 for exact short_name match (e.g. "PS 321" → 15K321).
      - Numbered queries ("ps 9", "is 123 bronx"): a floor of 100 plus
        NUMBER_MATCH_BOOST for the same school number, PREFIX_CLASS_BOOST
        for the same level, BOROUGH_MATCH_BOOST for a trailing borough.
      - Secondary tie-breaker: full-string fuzz.ratio against the
        school name. Penalizes length difference, so for queries with
        many partial-100 matches ("Stuyvesant" — Stuyvesant HS,
        Bedford Stuyvesant Charter, etc.) the school whose name is
        closest in length to the query ranks first.

    We deliberately do NOT short-circuit on exact match: when the user
    types "Fiorello LaGuardia", PS 205's clean_name happens to be exactly
    "fiorello laguardia", but they probably also want LaGuardia HS in
    the results. Both schools end up in the list; user picks.
    """
    if df.empty:
        return df

    q_clean = _clean_name(qry)
    q_search = _search_normalize(qry)
    df = df.copy()

    # "PS 9 Brooklyn": take the borough off the text that is fuzzy-matched
    # (else it matches every "P.S. NNN Brooklyn" name) and use it as a
    # borough signal below.
    q_boro = None
    trailing = _TRAILING_BOROUGH_RE.match(q_search)
    if trailing and _QUERY_NUMBER_RE.match(q_search) and "boro" in df.columns:
        q_search = trailing.group(1).strip()
        q_boro = _BOROUGH_WORDS[trailing.group(2)]

    # Match against the search-normalized name — strips "P.S." → "ps" and
    # leading zeros from any number — so "PS 321" finds "P.S. 321 William
    # Penn" and "PS 39" finds "P.S. 039 Henry Bristow."
    df["_search_name"] = df["school_name"].fillna("").apply(_search_normalize)

    # max(partial_ratio, token_set_ratio):
    # - partial_ratio handles substring/abbreviation queries
    #   ("Stuyvesant" → "Stuyvesant High School").
    # - token_set_ratio handles non-contiguous-token queries where the
    #   target inserts words between the query's tokens
    #   ("Bronx Science" → "The Bronx High School of Science").
    # Either alone misses cases the other catches.
    df["_match"] = df["_search_name"].apply(
        lambda sn: max(
            float(fuzz.partial_ratio(q_search, sn)),
            float(fuzz.token_set_ratio(q_search, sn)),
        )
    )

    if q_clean and "clean_name" in df.columns:
        df.loc[df["clean_name"].fillna("") == q_clean, "_match"] += 10

    if "short_name" in df.columns:
        df.loc[
            df["short_name"].fillna("").apply(_search_normalize) == q_search,
            "_match",
        ] += 5

    # Numbered-school boosts. Applied BEFORE the >= 80 cutoff on purpose:
    # the whole problem is that the right school scores below the noise on
    # fuzzy alone ("IS 123" vs "J.H.S. 123"), so the boost has to be able
    # to carry it over the threshold, not just reorder what survived.
    numbered = _QUERY_NUMBER_RE.match(q_search)
    if numbered:
        q_prefix_class = _PREFIX_CLASSES.get(numbered.group(1) or "")
        q_number = numbered.group(2)
        # The number in the name, or the number in the DBN — the second
        # one finds schools with no digit in their name.
        same_number = (df["_search_name"].apply(_name_number) == q_number) | (
            df["dbn"].apply(_dbn_number) == q_number
        )
        # A number match is a floor of 100 as well as a boost: "Earth
        # School" has no fuzzy likeness to "ps 364" at all.
        df.loc[same_number, "_match"] = (
            df.loc[same_number, "_match"].clip(lower=100.0) + NUMBER_MATCH_BOOST
        )
        if q_prefix_class:
            # The prefix in the name ("public school 9" is "ps 9" once
            # normalized), else the grades the school serves.
            def _classes(row) -> set[str]:
                found = _name_prefix_classes(row["school_name"] or "") | _name_prefix_classes(
                    row["_search_name"]
                )
                return found or _level_classes(row.get("school_level") or "")

            same_class = df.apply(lambda r: q_prefix_class in _classes(r), axis=1)
            df.loc[same_number & same_class, "_match"] += PREFIX_CLASS_BOOST
        if q_boro:
            df.loc[df["boro"] == q_boro, "_match"] += BOROUGH_MATCH_BOOST

    df = df[df["_match"] >= 80]
    if df.empty:
        return df

    df["_tiebreak"] = df["school_name"].fillna("").apply(
        lambda sn: float(fuzz.ratio(qry, sn))
    )
    return df.sort_values(["_match", "_tiebreak"], ascending=[False, False]).head(limit)


def _opt_int(v) -> Optional[int]:
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _opt_float(v) -> Optional[float]:
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _opt_str(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, float):
        try:
            if pd.isna(v):
                return None
        except (TypeError, ValueError):
            pass
    s = str(v).strip()
    if s.lower() in ("nan", "none", "<na>"):
        return None
    return s or None


def _parse_budget(v) -> Optional[float]:
    """Galaxy budgets ship as '$ 187,530'-style strings. Normalize to float.
    TODO: this currency parsing logically belongs upstream in nycschools."""
    s = _opt_str(v)
    if s is None:
        return None
    cleaned = _BUDGET_RE.sub("", s)
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


def _opt_pct(v) -> Optional[float]:
    """NYSED stores percentages in 0–100 units; the rest of the app treats
    fractions in 0–1. Convert by dividing by 100."""
    f = _opt_float(v)
    return f / 100 if f is not None else None


def _to_summary(row) -> SchoolSummary:
    district = _opt_int(row.get("district"))
    return SchoolSummary(
        dbn=row["dbn"],
        school_name=row["school_name"],
        short_name=_opt_str(row.get("short_name")),
        district=district,
        boro=_opt_str(row.get("boro")),
        school_level=_opt_str(row.get("school_level")),
        total_enrollment=_opt_int(row.get("total_enrollment")),
        zip=_opt_str(row.get("zip")),
        is_d75=district == 75,
    )


def search_schools(query: str, limit: int = 10) -> list[SchoolSummary]:
    """Find schools by name, short name, or partial DBN.

    Latest academic year only — one row per school.
    """
    q = (query or "").strip()
    if not q or len(q) > MAX_QUERY_LEN:
        return []

    df = data.get_store().demographics
    latest = df[df["ay"] == df["ay"].max()]

    if DBN_RE.match(q):
        results = latest[latest["dbn"].str.contains(q, case=False, na=False)].head(limit)
    else:
        results = _fuzzy_search(latest, q, limit)

    return [_to_summary(row) for _, row in results.iterrows()]


# ----- per-section helpers -----

def _demographics_for(dbn: str) -> list[DemographicsYear]:
    df = data.get_store().demographics
    rows = df[df["dbn"] == dbn].sort_values("ay")
    return [
        DemographicsYear(
            ay=_opt_int(row["ay"]) or 0,
            total_enrollment=_opt_int(row.get("total_enrollment")),
            poverty_pct=_opt_float(row.get("poverty_pct")),
            eni=_opt_float(row.get("eni")),
            ell_pct=_opt_float(row.get("ell_pct")),
            swd_pct=_opt_float(row.get("swd_pct")),
            asian_pct=_opt_float(row.get("asian_pct")),
            black_pct=_opt_float(row.get("black_pct")),
            hispanic_pct=_opt_float(row.get("hispanic_pct")),
            white_pct=_opt_float(row.get("white_pct")),
        )
        for _, row in rows.iterrows()
    ]


def _snapshot_for(dbn: str) -> Optional[SnapshotInfo]:
    df = data.get_store().snapshots
    rows = df[df["dbn"] == dbn]
    if rows.empty:
        return None
    # Latest snapshot year per school. The scrape/build row order isn't
    # guaranteed newest-first (threaded scrape completes out of order, and the
    # SQLite table is physically ascending by ay), so select the max ay
    # explicitly — mirroring _attendance_for — rather than trusting iloc[0].
    r = rows.sort_values("ay").iloc[-1] if "ay" in rows.columns else rows.iloc[0]
    return SnapshotInfo(
        ay=_opt_int(r.get("ay")),
        address=_opt_str(r.get("address")),
        city_state_zip=_opt_str(r.get("city_state_zip")),
        principal_name=_opt_str(r.get("principal_name")),
        principal_phone=_opt_str(r.get("principal_phone_number")),
        principal_years=_opt_float(r.get("principal_years")),
        attendance_rate=_opt_float(r.get("attendance_rate")),
        student_chronic_absent=_opt_str(r.get("student_chronic_absent")),
        teacher_3yr_exp_pct=_opt_float(r.get("teacher_3yr_exp_pct")),
        quality_review_year=_opt_int(r.get("quality_review_year")),
        quality_review_url=_opt_str(r.get("quality_review_url")),
        es_admissions=_opt_str(r.get("all_es_admissionsmethods")),
        ms_admissions=_opt_str(r.get("all_ms_admissionsmethods")),
        co_located=_opt_str(r.get("co_located")),
        co_located_n=_opt_int(r.get("colocated_n")),
        website=_opt_str(r.get("website_es")) or _opt_str(r.get("website_ms")),
        grades_text=_opt_str(r.get("grades_text")),
        dates_of_review=_opt_str(r.get("dates_of_review")),
    )


def _location_for(dbn: str) -> Optional[LocationInfo]:
    df = data.get_store().locations
    rows = df[df["dbn"] == dbn]
    if rows.empty:
        return None
    r = rows.iloc[0]
    return LocationInfo(
        latitude=_opt_float(r.get("latitude")),
        longitude=_opt_float(r.get("longitude")),
        nta_name=_opt_str(r.get("nta_name")),
        council_district=_opt_int(r.get("council_district")),
        community_district=_opt_int(r.get("community_district")),
        census_tract=_opt_float(r.get("census_tract")),
        open_year=_opt_int(r.get("open_year")),
        grades_text=_opt_str(r.get("grades_final_text")) or _opt_str(r.get("grades_text")),
        status=_opt_str(r.get("status_descriptions")),
        location_category=_opt_str(r.get("location_category_description")),
        managed_by=_opt_str(r.get("managed_by_name")),
    )


def _exam_rows_for(dbn: str, df) -> list[ExamRow]:
    # All-Students filtering already happened at build time (build_db.py).
    rows = df[df["dbn"] == dbn]
    out: list[ExamRow] = []
    for _, r in rows.iterrows():
        out.append(
            ExamRow(
                ay=_opt_int(r.get("ay")) or 0,
                grade=str(r.get("grade", "")),
                number_tested=_opt_int(r.get("number_tested")),
                mean_scale_score=_opt_float(r.get("mean_scale_score")),
                pct_level_1=_opt_float(r.get("level_1_pct")),
                pct_level_2=_opt_float(r.get("level_2_pct")),
                pct_level_3=_opt_float(r.get("level_3_pct")),
                pct_level_4=_opt_float(r.get("level_4_pct")),
                pct_proficient=_opt_float(r.get("level_3_4_pct")),
            )
        )

    def sort_key(x: ExamRow):
        grade_key = -1 if x.grade == "All Grades" else _opt_int(x.grade) or 99
        return (-x.ay, grade_key)

    out.sort(key=sort_key)
    return out


def _pct_0_100_to_fraction(v: Optional[float]) -> Optional[float]:
    """The InfoHub Regents export carries percentages on a 0-100 scale,
    unlike every other pct column in the store (0-1 fractions). Convert
    at the service boundary so the site-wide contract ('percentages are
    0..1 fractions') holds for RegentsRow consumers too."""
    return v / 100.0 if v is not None else None


def _regents_for(dbn: str) -> list[RegentsRow]:
    df = data.get_store().regents
    # All-Students filtering already happened at build time (build_db.py).
    rows = df[df["dbn"] == dbn]
    out: list[RegentsRow] = []
    for _, r in rows.iterrows():
        out.append(
            RegentsRow(
                ay=_opt_int(r.get("ay")) or 0,
                regents_exam=str(r.get("regents_exam", "")),
                number_tested=_opt_int(r.get("number_tested")),
                mean_score=_opt_float(r.get("mean_score")),
                pct_below_65=_pct_0_100_to_fraction(_opt_float(r.get("below_65_pct"))),
                pct_above_64=_pct_0_100_to_fraction(_opt_float(r.get("above_64_pct"))),
                pct_above_79=_pct_0_100_to_fraction(_opt_float(r.get("above_79_pct"))),
                pct_college_ready=_pct_0_100_to_fraction(_opt_float(r.get("college_ready_pct"))),
            )
        )
    out.sort(key=lambda x: (-x.ay, x.regents_exam))
    return out


def _class_size_for(dbn: str) -> tuple[list[ClassSizeRow], Optional[int]]:
    df = data.get_store().class_size
    rows = df[df["dbn"] == dbn]
    if rows.empty:
        return [], None
    latest_year = _opt_int(rows["ay"].max())
    rows = rows[rows["ay"] == rows["ay"].max()]
    out = [
        ClassSizeRow(
            grade=str(r.get("grade", "")),
            program_type=_opt_str(r.get("program_type")),
            subject=_opt_str(r.get("subject")),
            students_n=_opt_int(r.get("students_n")),
            classes_n=_opt_int(r.get("classes_n")),
            avg_class_size=_opt_float(r.get("avg_class_size")),
            min_class_size=_opt_int(r.get("min_class_size")),
            max_class_size=_opt_int(r.get("max_class_size")),
        )
        for _, r in rows.iterrows()
    ]
    return out, latest_year


def _ptr_for(dbn: str) -> Optional[PtrInfo]:
    df = data.get_store().ptr
    rows = df[df["dbn"] == dbn]
    if rows.empty:
        return None
    latest = rows.sort_values("ay").iloc[-1]
    return PtrInfo(ay=_opt_int(latest.get("ay")) or 0, ratio=_opt_float(latest.get("ptr")))


def _shsat_for(dbn: str) -> list[ShsatYear]:
    df = data.get_store().shsat
    rows = df[df["dbn"] == dbn].sort_values("ay", ascending=False)
    return [
        ShsatYear(
            ay=_opt_int(r.get("ay")) or 0,
            applicants_n=_opt_int(r.get("hs_applicants_n")),
            testers_n=_opt_int(r.get("testers_n")),
            offers_n=_opt_int(r.get("offers_n")),
            offers_pct=_opt_float(r.get("offers_pct")),
        )
        for _, r in rows.iterrows()
    ]


def _budget_for(dbn: str) -> Optional[BudgetSummary]:
    df = data.get_store().budgets
    rows = df[df["dbn"] == dbn].copy()
    if rows.empty:
        return None
    rows["budget_num"] = rows["budget"].apply(_parse_budget)
    rows = rows.dropna(subset=["budget_num"])
    if rows.empty:
        return None
    latest_ay = _opt_int(rows["ay"].max()) or 0
    rows = rows[rows["ay"] == rows["ay"].max()]

    grouped = (
        rows.groupby("category", dropna=False)
        .agg(total=("budget_num", "sum"), positions=("positions", "sum"))
        .reset_index()
        .sort_values("total", ascending=False)
    )

    by_category = [
        BudgetCategory(
            category=_opt_str(r["category"]) or "(uncategorized)",
            total=float(r["total"]),
            positions=_opt_float(r.get("positions")),
        )
        for _, r in grouped.iterrows()
    ]

    return BudgetSummary(
        ay=latest_ay,
        total=float(rows["budget_num"].sum()),
        total_positions=_opt_float(rows["positions"].sum() if "positions" in rows.columns else None),
        by_category=by_category,
    )


def _hs_programs(row) -> list[HsProgram]:
    """Reshape the wide HS-directory row's program{N} / interest{N} / etc.
    columns into a list of HsProgram models."""
    out: list[HsProgram] = []
    for i in range(1, 13):
        name = _opt_str(row.get(f"program{i}"))
        if not name:
            continue
        requirements = []
        for j in range(1, 8):
            req = _opt_str(row.get(f"requirement_{j}_{i}"))
            if req:
                requirements.append(req)
        out.append(
            HsProgram(
                code=_opt_str(row.get(f"code{i}")),
                name=name,
                interest=_opt_str(row.get(f"interest{i}")),
                description=_opt_str(row.get(f"prgdesc{i}")),
                method=_opt_str(row.get(f"method{i}")),
                eligibility=_opt_str(row.get(f"eligibility{i}")),
                seats_9th=_opt_int(row.get(f"seats9ge{i}")),
                applicants_9th=_opt_int(row.get(f"grade9geapplicants{i}")),
                applicants_per_seat_9th=_opt_float(row.get(f"grade9geapplicantsperseat{i}")),
                requirements=requirements,
                admissions_priority=_opt_str(
                    row.get(f"admissionspriority1{i}") or row.get(f"admissionspriority2{i}")
                ),
            )
        )
    return out


def _hs_directory_for(dbn: str) -> Optional[HsDirectoryInfo]:
    df = data.get_store().hs_directory
    rows = df[df["dbn"] == dbn]
    if rows.empty:
        return None
    r = rows.iloc[0]

    address = _opt_str(r.get("primary_address_line_1"))
    city = _opt_str(r.get("city"))
    postcode = _opt_str(r.get("postcode"))
    full_address = ", ".join(filter(None, [address, f"{city} NY {postcode}".strip() if city or postcode else None]))

    opps = [_opt_str(r.get(f"academicopportunities{i}")) for i in range(1, 7)]
    opps = [o for o in opps if o]

    div_in_adm = r.get("diversity_in_admissions")
    if pd.isna(div_in_adm) or div_in_adm is None:
        div_bool = None
    else:
        try:
            div_bool = bool(float(div_in_adm))
        except (TypeError, ValueError):
            div_bool = None

    return HsDirectoryInfo(
        ay=_opt_int(r.get("ay")) or 2021,
        overview=_opt_str(r.get("overview_paragraph")),
        total_students=_opt_int(r.get("total_students")),
        attendance_rate=_opt_float(r.get("attendance_rate")),
        graduation_rate=_opt_float(r.get("graduation_rate")),
        college_career_rate=_opt_float(r.get("college_career_rate")),
        pct_students_safe=_opt_float(r.get("pct_stu_safe")),
        pct_students_enough_variety=_opt_float(r.get("pct_stu_enough_variety")),
        school_accessibility=_opt_str(r.get("school_accessibility")),
        neighborhood=_opt_str(r.get("neighborhood")),
        address=full_address or None,
        phone=_opt_str(r.get("phone_number")),
        fax=_opt_str(r.get("fax_number")),
        email=_opt_str(r.get("school_email")),
        website=_opt_str(r.get("website")),
        sqr_website=_opt_str(r.get("sqr_website")),
        recruitment_website=_opt_str(r.get("recruitment_website")),
        subway=_opt_str(r.get("subway")),
        bus=_opt_str(r.get("bus")),
        start_time=_opt_str(r.get("start_time")),
        end_time=_opt_str(r.get("end_time")),
        advanced_placement_courses=_opt_str(r.get("advancedplacement_courses")),
        language_classes=_opt_str(r.get("language_classes")),
        psal_sports_boys=_opt_str(r.get("psal_sports_boys")),
        psal_sports_girls=_opt_str(r.get("psal_sports_girls")),
        psal_sports_coed=_opt_str(r.get("psal_sports_coed")),
        diploma_endorsements=_opt_str(r.get("diplomaendorsements")),
        diversity_in_admissions=div_bool,
        diversity_details=_opt_str(r.get("diadetails")),
        school_10th_seats=_opt_str(r.get("school_10th_seats")),
        ell_programs=_opt_str(r.get("ell_programs")),
        school_sports=_opt_str(r.get("school_sports")),
        online_ap_courses=_opt_str(r.get("online_ap_courses")),
        online_language_courses=_opt_str(r.get("online_language_courses")),
        summer_session=_opt_str(r.get("summer_session")),
        extracurricular_activities=_opt_str(r.get("extracurricular_activities")),
        addtl_info=_opt_str(r.get("addtl_info1")),
        grades_served=_opt_str(r.get("finalgrades")) or _opt_str(r.get("gradespan")),
        campus_name=_opt_str(r.get("campus_name")),
        building_code=_opt_str(r.get("building_code")),
        academic_opportunities=opps,
        programs=_hs_programs(r),
    )


# ----- NYSED helpers (joined on BEDS code) -----

def _beds_for(dbn: str) -> Optional[str]:
    """Resolve the 12-digit BEDS code from our demographics table for a DBN.
    NYSED's ENTITY_CD is the same code stored as a 12-char string."""
    df = data.get_store().demographics
    rows = df[df["dbn"] == dbn]
    if rows.empty:
        return None
    beds = rows.iloc[-1].get("beds")
    if beds is None or pd.isna(beds):
        return None
    try:
        return f"{int(beds):012d}"
    except (TypeError, ValueError):
        s = str(beds).strip()
        return s if s else None


def _essa_status_for(beds: str) -> list[EssaStatus]:
    df = data.get_store().nysed_essa_status
    rows = df[df["ENTITY_CD"] == beds].sort_values("YEAR")
    return [
        EssaStatus(
            **_nysed_years(r.get("YEAR"), "designation"),
            overall_status=_opt_str(r.get("OVERALL_STATUS")) or "Unknown",
        )
        for _, r in rows.iterrows()
        if _opt_str(r.get("OVERALL_STATUS"))
    ]


def _essa_subgroup_for(beds: str) -> list[SubgroupStatus]:
    df = data.get_store().nysed_essa_subgroup
    rows = df[df["ENTITY_CD"] == beds].sort_values(["YEAR", "SUBGROUP_NAME"])
    return [
        SubgroupStatus(
            **_nysed_years(r.get("YEAR"), "designation"),
            school_type=_opt_str(r.get("SCHOOL_TYPE")),
            subgroup=_opt_str(r.get("SUBGROUP_NAME")) or "Unknown",
            overall_status=_opt_str(r.get("OVERALL_STATUS")) or "Unknown",
        )
        for _, r in rows.iterrows()
    ]


def _chronic_for(beds: str) -> list[ChronicAbsenteeismRow]:
    df = data.get_store().nysed_chronic
    rows = df[df["ENTITY_CD"] == beds].sort_values(["YEAR", "LEVEL", "SUBGROUP_NAME"])
    return [
        ChronicAbsenteeismRow(
            **_nysed_years(r.get("YEAR")),
            level=_opt_str(r.get("LEVEL")),
            subgroup=_opt_str(r.get("SUBGROUP_NAME")) or "Unknown",
            enrollment=_opt_int(r.get("ENROLLMENT")),
            absent_count=_opt_int(r.get("ABSENT_COUNT")),
            absent_rate=_opt_pct(r.get("ABSENT_RATE")),
        )
        for _, r in rows.iterrows()
        if _opt_str(r.get("SUBGROUP_NAME"))
    ]


def _expenditures_for(beds: str) -> list[ExpenditureYear]:
    df = data.get_store().nysed_expenditures
    rows = df[df["ENTITY_CD"] == beds].sort_values("YEAR")
    return [
        ExpenditureYear(
            **_nysed_years(r.get("YEAR")),
            pupil_count=_opt_int(r.get("PUPIL_COUNT_TOT")),
            federal_total=_opt_float(r.get("FEDERAL_EXP")),
            state_local_total=_opt_float(r.get("STATE_LOCAL_EXP")),
            combined_total=_opt_float(r.get("FED_STATE_LOCAL_EXP")),
            per_pupil_federal=_opt_float(r.get("PER_FEDERAL_EXP")),
            per_pupil_state_local=_opt_float(r.get("PER_STATE_LOCAL_EXP")),
            per_pupil_combined=_opt_float(r.get("PER_FED_STATE_LOCAL_EXP")),
        )
        for _, r in rows.iterrows()
    ]


def _teacher_quality_for(beds: str) -> list[TeacherQualityYear]:
    df = data.get_store().nysed_inexp_teachers
    rows = df[df["ENTITY_CD"] == beds].sort_values("YEAR")
    return [
        TeacherQualityYear(
            **_nysed_years(r.get("YEAR")),
            num_teachers=_opt_int(r.get("NUM_TEACH")),
            num_inexp_teachers=_opt_int(r.get("NUM_TEACH_INEXP")),
            pct_inexp_teachers=_opt_pct(r.get("PER_TEACH_INEXP")),
            num_principals=_opt_int(r.get("NUM_PRINC")),
            num_inexp_principals=_opt_int(r.get("NUM_PRINC_INEXP")),
            pct_inexp_principals=_opt_pct(r.get("PER_PRINC_INEXP")),
        )
        for _, r in rows.iterrows()
    ]


def _out_of_cert_for(beds: str) -> list[OutOfCertYear]:
    df = data.get_store().nysed_out_of_cert
    rows = df[df["ENTITY_CD"] == beds].sort_values("YEAR")
    return [
        OutOfCertYear(
            **_nysed_years(r.get("YEAR")),
            num_teachers=_opt_int(r.get("NUM_TEACH_OC")),
            num_out_of_cert=_opt_int(r.get("NUM_OUT_CERT")),
            pct_out_of_cert=_opt_pct(r.get("PER_OUT_CERT")),
        )
        for _, r in rows.iterrows()
    ]


def _hs_grad_for(beds: str) -> list[GraduationRow]:
    df = data.get_store().nysed_hs_grad
    rows = df[df["ENTITY_CD"] == beds].sort_values(["YEAR", "SUBGROUP_NAME", "COHORT"])
    return [
        GraduationRow(
            **_grad_years(r.get("YEAR"), _opt_str(r.get("COHORT"))),
            subgroup=_opt_str(r.get("SUBGROUP_NAME")) or "Unknown",
            cohort=_opt_str(r.get("COHORT")) or "Unknown",
            cohort_count=_opt_int(r.get("COHORT_COUNT")),
            grad_count=_opt_int(r.get("GRAD_COUNT")),
            grad_rate=_opt_pct(r.get("GRAD_RATE")),
        )
        for _, r in rows.iterrows()
    ]


def _hs_cccr_for(beds: str) -> list[CccrRow]:
    df = data.get_store().nysed_hs_cccr
    rows = df[df["ENTITY_CD"] == beds].sort_values(["YEAR", "SUBGROUP_NAME"])
    return [
        CccrRow(
            **_nysed_years(r.get("YEAR")),
            subgroup=_opt_str(r.get("SUBGROUP_NAME")) or "Unknown",
            cohort_size=_opt_int(r.get("COHORT")),
            index_score=_opt_float(r.get("INDEX")),
            level=_opt_int(r.get("LEVEL")),
        )
        for _, r in rows.iterrows()
    ]


def _nysed_for(dbn: str) -> Optional[NysedReport]:
    beds = _beds_for(dbn)
    if not beds:
        return None
    report = NysedReport(
        essa_status=_essa_status_for(beds),
        essa_status_by_subgroup=_essa_subgroup_for(beds),
        chronic_absenteeism=_chronic_for(beds),
        expenditures=_expenditures_for(beds),
        teacher_quality=_teacher_quality_for(beds),
        out_of_cert=_out_of_cert_for(beds),
        hs_graduation=_hs_grad_for(beds),
        hs_cccr=_hs_cccr_for(beds),
    )
    # If every section is empty, signal "no NYSED data" by returning None.
    if not any((
        report.essa_status, report.essa_status_by_subgroup, report.chronic_absenteeism,
        report.expenditures, report.teacher_quality, report.out_of_cert,
        report.hs_graduation, report.hs_cccr,
    )):
        return None
    return report


# ----- peer comparison -----

def _school_level_for(dbn: str) -> Optional[str]:
    """Latest known school_level for this DBN, or None if missing."""
    df = data.get_store().demographics
    latest = df[df["ay"] == df["ay"].max()]
    rows = latest[latest["dbn"] == dbn]
    if rows.empty:
        return None
    sl = rows.iloc[0].get("school_level")
    if sl is None or pd.isna(sl):
        return None
    return str(sl)


def _nysed_level_for(school_level: str) -> Optional[str]:
    """Map our school_level to NYSED's EM/HS distinction.

    NYSED tables split into Elementary/Middle ("EM") vs High School ("HS")
    indicators. Schools spanning both (K-12) get None — skip ranking.
    """
    sl = (school_level or "").lower()
    if any(k in sl for k in ("elementary", "middle", "k-8")):
        return "EM"
    if "high" in sl or "secondary" in sl:
        return "HS"
    return None


def _rank_in_cohort(
    cohort: pd.DataFrame,
    key_col: str,
    key_val,
    value_col: str,
    ascending: bool = False,
) -> Optional[tuple[int, int, float, "pd.Series", "pd.Series"]]:
    """Find the row where `cohort[key_col] == key_val`, then rank it within
    `cohort` by `value_col`. Returns (rank, total, value, top_row, bottom_row).

    By default sorts descending — rank #1 = highest value, top_row = highest,
    bottom_row = lowest.
    """
    matches = cohort[cohort[key_col] == key_val]
    if matches.empty:
        return None
    val = matches.iloc[0].get(value_col)
    if val is None or pd.isna(val):
        return None
    cohort = cohort.dropna(subset=[value_col])
    if len(cohort) < 2:
        return None
    sorted_ = cohort.sort_values(value_col, ascending=ascending).reset_index(drop=True)
    idx = sorted_.index[sorted_[key_col] == key_val].tolist()
    if not idx:
        return None
    return idx[0] + 1, len(sorted_), float(val), sorted_.iloc[0], sorted_.iloc[-1]


def _ay_label(ay: int) -> str:
    return f"{ay}-{(ay + 1) % 100:02d}"


def _nysed_years(year, kind: str = "school_year") -> dict:
    """Year fields for a NYSED row. NYSED's YEAR is the report-card release
    year (2025 = the 2024-25 card); every other year in this app is the
    fall-year `ay`. What the card's YEAR describes differs by table (SRC
    ReadMe, April 2026):
      school_year  — chronic absenteeism, expenditures, teacher experience,
                     out-of-cert, CCCR: "School Year (2025 for 2024-25)".
                     ay = YEAR - 1.
      designation  — ESSA accountability status: computed FROM the card's
                     results and applied the NEXT school year (the 2025-26
                     determinations of Feb 2026 match our YEAR-2025 rows).
                     ay = YEAR.
      graduation   — cohorts "as of June 30th of the year prior to the
                     reporting year", graduates counted through August 31
                     of that year. A YEAR-2025 row finished SY 2023-24.
                     ay = YEAR - 2.
    """
    y = _opt_int(year) or 0
    offset = {"school_year": -1, "designation": 0, "graduation": -2}[kind]
    ay = y + offset
    return {"ay": ay, "school_year": _ay_label(ay), "report_year": y}


_GRAD_COHORT_LENGTH = {"4-Year": 4, "5-Year": 5, "6-Year": 6}


def _grad_years(year, cohort: Optional[str]) -> dict:
    """Graduation year fields plus the entering cohort ("2020" for the
    4-Year cohort on the 2025 card) and NYSED's as-of date."""
    out = _nysed_years(year, "graduation")
    length = _GRAD_COHORT_LENGTH.get(cohort or "")
    out["cohort_entry_year"] = out["report_year"] - 1 - length if length else None
    out["outcome_as_of"] = f"August {out['report_year'] - 1}"
    return out


def _nysed_school_year(year) -> Optional[str]:
    """'2024-25' for a chronic-absenteeism / school-year table YEAR."""
    y = _opt_int(year)
    return _nysed_years(y, "school_year")["school_year"] if y else None


def _dbn_for_beds(beds: str) -> str:
    """DBN for a 12-digit BEDS code; empty when demographics has no match."""
    df = data.get_store().demographics
    latest = df[df["ay"] == df["ay"].max()]
    try:
        rows = latest[latest["beds"] == int(beds)]
    except (TypeError, ValueError):
        return ""
    return str(rows.iloc[0]["dbn"]) if not rows.empty else ""


def _extreme_from_row(row, name_col: str, dbn_col: str, format_value) -> PeerExtreme:
    key = str(row.get(dbn_col, ""))
    return PeerExtreme(
        school_name=str(row.get(name_col, "")),
        # NYSED cohorts are keyed by BEDS code; the field must hold a DBN.
        dbn=_dbn_for_beds(key) if dbn_col == "ENTITY_CD" else key,
        value_display=format_value(row),
    )


def _peer_rank_eni(dbn: str) -> Optional[PeerRank]:
    """ENI rank vs same-school-level peers. ENI is NYC DOE's preferred
    equity proxy (used for Fair Student Funding) — see README "ENI vs
    poverty" for why it beats raw poverty_pct as a ranking signal."""
    school_level = _school_level_for(dbn)
    if school_level is None:
        return None
    df = data.get_store().demographics
    latest = df[df["ay"] == df["ay"].max()]
    cohort = latest[latest["school_level"] == school_level]
    info = _rank_in_cohort(cohort, "dbn", dbn, "eni", ascending=False)
    if info is None:
        return None
    rank, total, value, top, bottom = info
    fmt = lambda r: f"{r['eni']:.2f}"
    return PeerRank(
        metric_label="Economic Need Index",
        value_display=f"{value:.2f}",
        caption="0–1 scale; 1 = highest need",
        rank=rank,
        total=total,
        cohort_label=f"{school_level} schools",
        extreme_high=_extreme_from_row(top, "school_name", "dbn", fmt),
        extreme_low=_extreme_from_row(bottom, "school_name", "dbn", fmt),
    )


def _peer_rank_exam_proficient(
    dbn: str, exam_df: pd.DataFrame, metric_label: str
) -> Optional[PeerRank]:
    """Latest-year 'All Grades' rollup of level_3_4_pct, ranked against
    same-school-level peers. Returns None for high schools (3-8 state
    tests don't apply) or schools without exam data."""
    school_level = _school_level_for(dbn)
    if school_level is None or "high" in school_level.lower():
        return None
    store = data.get_store()
    demo_latest = store.demographics[
        store.demographics["ay"] == store.demographics["ay"].max()
    ]
    same_level = demo_latest[demo_latest["school_level"] == school_level][
        ["dbn", "school_name"]
    ]
    latest_year = exam_df["ay"].max()
    cohort = exam_df[
        (exam_df["ay"] == latest_year) & (exam_df["grade"] == "All Grades")
    ].merge(same_level, on="dbn", how="inner")
    info = _rank_in_cohort(cohort, "dbn", dbn, "level_3_4_pct", ascending=False)
    if info is None:
        return None
    rank, total, value, top, bottom = info
    fmt = lambda r: f"{float(r['level_3_4_pct']) * 100:.1f}%"
    return PeerRank(
        metric_label=metric_label,
        value_display=f"{value * 100:.1f}%",
        caption="scored proficient (L3 + L4)",
        rank=rank,
        total=total,
        cohort_label=f"{school_level} schools",
        extreme_high=_extreme_from_row(top, "school_name", "dbn", fmt),
        extreme_low=_extreme_from_row(bottom, "school_name", "dbn", fmt),
    )


def _peer_rank_ela_proficient(dbn: str) -> Optional[PeerRank]:
    return _peer_rank_exam_proficient(dbn, data.get_store().ela, "ELA proficient")


def _peer_rank_math_proficient(dbn: str) -> Optional[PeerRank]:
    return _peer_rank_exam_proficient(dbn, data.get_store().math, "Math proficient")


def _peer_rank_ptr(dbn: str) -> Optional[PeerRank]:
    school_level = _school_level_for(dbn)
    if school_level is None:
        return None
    store = data.get_store()
    same_level_dbns = set(
        store.demographics[
            (store.demographics["ay"] == store.demographics["ay"].max())
            & (store.demographics["school_level"] == school_level)
        ]["dbn"]
    )
    ptr = store.ptr
    latest_year = ptr["ay"].max()
    cohort = ptr[(ptr["ay"] == latest_year) & (ptr["dbn"].isin(same_level_dbns))]
    info = _rank_in_cohort(cohort, "dbn", dbn, "ptr", ascending=False)
    if info is None:
        return None
    rank, total, value, top, bottom = info
    fmt = lambda r: f"{r['ptr']:.1f}"
    return PeerRank(
        metric_label="Pupil:teacher ratio",
        value_display=f"{value:.1f}",
        caption="students per teacher",
        rank=rank,
        total=total,
        cohort_label=f"{school_level} schools",
        extreme_high=_extreme_from_row(top, "school_name", "dbn", fmt),
        extreme_low=_extreme_from_row(bottom, "school_name", "dbn", fmt),
    )


def _peer_rank_chronic(dbn: str) -> Optional[PeerRank]:
    """Chronic-absenteeism rank, All Students subgroup, latest year, against
    same-school-level NYSED-level peers."""
    school_level = _school_level_for(dbn)
    if school_level is None:
        return None
    nysed_level = _nysed_level_for(school_level)
    if nysed_level is None:
        return None
    beds = _beds_for(dbn)
    if beds is None:
        return None

    store = data.get_store()
    same_level = store.demographics[
        (store.demographics["ay"] == store.demographics["ay"].max())
        & (store.demographics["school_level"] == school_level)
    ]
    same_level_beds = {
        f"{int(b):012d}" for b in same_level["beds"].dropna()
    }

    chronic = store.nysed_chronic
    latest_year = chronic["YEAR"].max()
    cohort = chronic[
        (chronic["YEAR"] == latest_year)
        & (chronic["LEVEL"] == nysed_level)
        & (chronic["SUBGROUP_NAME"] == "All Students")
        & (chronic["ENTITY_CD"].isin(same_level_beds))
    ]
    info = _rank_in_cohort(cohort, "ENTITY_CD", beds, "ABSENT_RATE", ascending=False)
    if info is None:
        return None
    rank, total, value, top, bottom = info
    fmt = lambda r: f"{float(r['ABSENT_RATE']):.1f}%"
    return PeerRank(
        metric_label="Chronic absenteeism",
        value_display=f"{value:.1f}%",
        caption="absent ≥10% of enrolled days",
        rank=rank,
        total=total,
        cohort_label=f"{school_level} schools",
        school_year=_nysed_school_year(latest_year),
        extreme_high=_extreme_from_row(top, "ENTITY_NAME", "ENTITY_CD", fmt),
        extreme_low=_extreme_from_row(bottom, "ENTITY_NAME", "ENTITY_CD", fmt),
    )


def _peer_ranks_for(dbn: str) -> dict[str, PeerRank]:
    """Build the peer_ranks dict. Each metric we add becomes one key."""
    out: dict[str, PeerRank] = {}
    for key, fn in [
        ("eni", _peer_rank_eni),
        ("ela_proficient", _peer_rank_ela_proficient),
        ("math_proficient", _peer_rank_math_proficient),
        ("ptr", _peer_rank_ptr),
        ("chronic_absent", _peer_rank_chronic),
    ]:
        rank = fn(dbn)
        if rank:
            out[key] = rank
    return out


def _staffing_for(dbn: str) -> Optional[StaffingInfo]:
    """Latest-year Guidance Counselor + Social Worker FTE counts plus
    DOE-computed pupil ratios."""
    df = data.get_store().staffing
    rows = df[df["dbn"].str.upper() == dbn.upper()]
    if rows.empty:
        return None
    latest = rows.sort_values("ay").iloc[-1]
    return StaffingInfo(
        ay=int(latest["ay"]),
        total_gc=_opt_float(latest.get("total_gc")),
        total_sw=_opt_float(latest.get("total_sw")),
        total_gc_sw=_opt_float(latest.get("total_gc_sw")),
        full_time_gc=_opt_float(latest.get("full_time_gc")),
        full_time_sw=_opt_float(latest.get("full_time_sw")),
        part_time_gc=_opt_float(latest.get("part_time_gc")),
        part_time_sw=_opt_float(latest.get("part_time_sw")),
        enrollment=_opt_int(latest.get("enrollment")),
        ratio_gc_sw=_opt_float(latest.get("ratio_gc_sw")),
        ratio_gc_only=_opt_float(latest.get("ratio_gc_only")),
        ratio_sw_only=_opt_float(latest.get("ratio_sw_only")),
        school_psychologist_mandated=_opt_str(latest.get("school_psychologist_mandated")),
        cbo_partner_mental_health=_opt_str(latest.get("cbo_partner_mental_health")),
    )


def _co_located_for(dbn: str) -> list[CoLocatedSchool]:
    """Schools sharing a building with `dbn`. NYC DOE's Co-Location Reports
    list each school's building IDs (e.g. PS 372 occupies K113 + K834).
    Schools with any overlapping building ID are co-located. Excludes the
    focal school itself."""
    df = data.get_store().co_locations
    if df.empty:
        return []
    self_row = df[df["dbn"].str.upper() == dbn.upper()]
    if self_row.empty:
        return []
    self_buildings = {
        b.strip() for b in (self_row.iloc[0]["building_ids"] or "").split(",") if b.strip()
    }
    if not self_buildings:
        return []
    out: list[CoLocatedSchool] = []
    for _, r in df.iterrows():
        if r["dbn"].upper() == dbn.upper():
            continue
        peer_buildings = {
            b.strip() for b in (r["building_ids"] or "").split(",") if b.strip()
        }
        shared = sorted(self_buildings & peer_buildings)
        if shared:
            out.append(CoLocatedSchool(
                dbn=r["dbn"], school_name=r["school_name"],
                building_ids=shared,
            ))
    out.sort(key=lambda s: s.school_name)
    return out


# ----- top-level -----

def _swd_grad_for(beds: str) -> list[SwdGradOutcome]:
    df = data.get_store().nysed_hs_grad
    rows = df[(df["ENTITY_CD"] == beds) & (df["SUBGROUP_NAME"] == _SWD_SUBGROUP)]
    if rows.empty:
        return []
    latest_year = int(rows["YEAR"].astype(int).max())
    latest = rows[rows["YEAR"].astype(int) == latest_year]
    out: list[SwdGradOutcome] = []
    for _, r in latest.iterrows():
        cohort = _opt_str(r.get("COHORT")) or "Unknown"
        rate = _opt_pct(r.get("GRAD_RATE"))
        cohort_count = _opt_int(r.get("COHORT_COUNT"))
        out.append(SwdGradOutcome(
            **_grad_years(latest_year, cohort),
            cohort=cohort,
            cohort_count=cohort_count,
            grad_count=_opt_int(r.get("GRAD_COUNT")),
            grad_rate=rate,
            suppressed=rate is None and (cohort_count or 0) > 0,
        ))
    out.sort(key=lambda g: _GRAD_COHORT_ORDER.get(g.cohort, 99))
    return out


def _swd_chronic_for(beds: str) -> Optional[SwdChronicOutcome]:
    df = data.get_store().nysed_chronic
    rows = df[(df["ENTITY_CD"] == beds) & (df["SUBGROUP_NAME"] == _SWD_SUBGROUP)]
    if rows.empty:
        return None
    latest_year = int(rows["YEAR"].astype(int).max())
    r = rows[rows["YEAR"].astype(int) == latest_year].iloc[0]
    enrollment = _opt_int(r.get("ENROLLMENT"))
    rate = _opt_pct(r.get("ABSENT_RATE"))
    return SwdChronicOutcome(
        **_nysed_years(latest_year),
        enrollment=enrollment,
        absent_count=_opt_int(r.get("ABSENT_COUNT")),
        absent_rate=rate,
        suppressed=rate is None and (enrollment or 0) > 0,
    )


def _swd_cccr_for(beds: str) -> Optional[SwdCccrOutcome]:
    df = data.get_store().nysed_hs_cccr
    rows = df[(df["ENTITY_CD"] == beds) & (df["SUBGROUP_NAME"] == _SWD_SUBGROUP)]
    if rows.empty:
        return None
    latest_year = int(rows["YEAR"].astype(int).max())
    r = rows[rows["YEAR"].astype(int) == latest_year].iloc[0]
    return SwdCccrOutcome(
        **_nysed_years(latest_year),
        cohort_size=_opt_int(r.get("COHORT")),
        index_score=_opt_float(r.get("INDEX")),
        level=_opt_int(r.get("LEVEL")),
    )


def _swd_cohort_narrative(rank: int, total: int, value: float, cohort_median: float, higher_is_better: bool, level_label: str) -> str:
    """Pre-compute a journalism-ready string the agent (and template) can
    surface verbatim. Direction-neutral language: "highest quartile",
    "lowest quartile", "above the median", "below the median" — never
    "best" / "worst" / "better" / "worse". The metric label already
    tells the reader what the number means; the journalist's job is to
    locate it in the distribution, not assign a verdict."""
    # rank #1 = highest value (regardless of metric direction). Quartile
    # labels are positional, not evaluative.
    quartile = min(3, (rank - 1) * 4 // total) if total > 0 else 0
    bucket = [
        "highest quartile",
        "above the median",
        "below the median",
        "lowest quartile",
    ][quartile]
    median_pct = f"{cohort_median * 100:.1f}%"
    value_pct = f"{value * 100:.1f}%"
    return (
        f"{bucket} of {level_label} (citywide SWD subgroup) — this school: "
        f"{value_pct}; cohort median: {median_pct}; ranked {rank} of {total}"
    )


_LEVEL_LABEL_PLURAL = {
    "elementary": "NYC elementary schools",
    "middle": "NYC middle schools",
    "high": "NYC high schools",
    "K-8": "NYC K-8 schools",
    "6-12": "NYC 6-12 schools",
}


def _swd_cohort_rank_chronic(dbn: str) -> Optional[SwdCohortContext]:
    """Rank this school's SWD chronic-absenteeism rate vs same-school-level
    NYC peers, latest NYSED year, SWD subgroup only, suppressed cells
    excluded from the cohort."""
    school_level = _school_level_for(dbn)
    if school_level is None:
        return None
    nysed_level = _nysed_level_for(school_level)
    if nysed_level is None:
        return None
    beds = _beds_for(dbn)
    if beds is None:
        return None
    store = data.get_store()
    same_level = store.demographics[
        (store.demographics["ay"] == store.demographics["ay"].max())
        & (store.demographics["school_level"] == school_level)
    ]
    same_level_beds = {f"{int(b):012d}" for b in same_level["beds"].dropna()}
    chronic = store.nysed_chronic
    latest_year = chronic["YEAR"].max()
    cohort = chronic[
        (chronic["YEAR"] == latest_year)
        & (chronic["LEVEL"] == nysed_level)
        & (chronic["SUBGROUP_NAME"] == _SWD_SUBGROUP)
        & (chronic["ENTITY_CD"].isin(same_level_beds))
        & chronic["ABSENT_RATE"].notna()
    ]
    info = _rank_in_cohort(cohort, "ENTITY_CD", beds, "ABSENT_RATE", ascending=False)
    if info is None:
        return None
    rank, total, value, top, bottom = info
    value_pct = value / 100
    median_pct = float(cohort["ABSENT_RATE"].median()) / 100
    mean_pct = float(cohort["ABSENT_RATE"].mean()) / 100
    fmt = lambda r: f"{float(r['ABSENT_RATE']):.1f}%"
    level_label = _LEVEL_LABEL_PLURAL.get(school_level, f"NYC {school_level} schools")
    return SwdCohortContext(
        metric="swd_chronic_absent_rate",
        metric_label="SWD chronic absenteeism",
        value=value_pct,
        higher_is_better=False,
        cohort_label=f"{level_label} (Students-With-Disabilities subgroup)",
        cohort_size=total,
        rank=rank,
        cohort_median=median_pct,
        cohort_mean=mean_pct,
        narrative=_swd_cohort_narrative(rank, total, value_pct, median_pct,
                                        higher_is_better=False, level_label=level_label),
        extreme_high=_extreme_from_row(top, "ENTITY_NAME", "ENTITY_CD", fmt),
        extreme_low=_extreme_from_row(bottom, "ENTITY_NAME", "ENTITY_CD", fmt),
    )


def _swd_cohort_rank_grad_4yr(dbn: str) -> Optional[SwdCohortContext]:
    """Rank this school's SWD 4-year graduation rate vs same-school-level
    NYC HS peers, latest NYSED year, SWD subgroup, suppressed cells
    excluded. HS / 6-12 only — returns None for other levels."""
    school_level = _school_level_for(dbn)
    if school_level not in ("high", "6-12"):
        return None
    beds = _beds_for(dbn)
    if beds is None:
        return None
    store = data.get_store()
    same_level = store.demographics[
        (store.demographics["ay"] == store.demographics["ay"].max())
        & (store.demographics["school_level"] == school_level)
    ]
    same_level_beds = {f"{int(b):012d}" for b in same_level["beds"].dropna()}
    grad = store.nysed_hs_grad
    latest_year = grad["YEAR"].max()
    cohort = grad[
        (grad["YEAR"] == latest_year)
        & (grad["SUBGROUP_NAME"] == _SWD_SUBGROUP)
        & (grad["COHORT"] == "4-Year")
        & (grad["ENTITY_CD"].isin(same_level_beds))
        & grad["GRAD_RATE"].notna()
    ]
    info = _rank_in_cohort(cohort, "ENTITY_CD", beds, "GRAD_RATE", ascending=False)
    if info is None:
        return None
    rank, total, value, top, bottom = info
    value_pct = value / 100
    median_pct = float(cohort["GRAD_RATE"].median()) / 100
    mean_pct = float(cohort["GRAD_RATE"].mean()) / 100
    fmt = lambda r: f"{float(r['GRAD_RATE']):.1f}%"
    level_label = _LEVEL_LABEL_PLURAL.get(school_level, f"NYC {school_level} schools")
    return SwdCohortContext(
        metric="swd_grad_rate_4yr",
        metric_label="SWD 4-year graduation rate",
        value=value_pct,
        higher_is_better=True,
        cohort_label=f"{level_label} (Students-With-Disabilities subgroup)",
        cohort_size=total,
        rank=rank,
        cohort_median=median_pct,
        cohort_mean=mean_pct,
        narrative=_swd_cohort_narrative(rank, total, value_pct, median_pct,
                                        higher_is_better=True, level_label=level_label),
        extreme_high=_extreme_from_row(top, "ENTITY_NAME", "ENTITY_CD", fmt),
        extreme_low=_extreme_from_row(bottom, "ENTITY_NAME", "ENTITY_CD", fmt),
    )


def _swd_essa_for(beds: str) -> Optional[SwdEssaOutcome]:
    df = data.get_store().nysed_essa_subgroup
    rows = df[(df["ENTITY_CD"] == beds) & (df["SUBGROUP_NAME"] == _SWD_SUBGROUP)]
    if rows.empty:
        return None
    latest_year = int(rows["YEAR"].astype(int).max())
    r = rows[rows["YEAR"].astype(int) == latest_year].iloc[0]
    status = _opt_str(r.get("OVERALL_STATUS"))
    if not status:
        return None
    return SwdEssaOutcome(
        **_nysed_years(latest_year, "designation"),
        school_type=_opt_str(r.get("SCHOOL_TYPE")),
        overall_status=status,
    )


def school_swd_outcomes(dbn: str) -> Optional[SwdOutcomes]:
    """Outcomes specifically for the Students-With-Disabilities subgroup
    at one school. Returns None if the DBN isn't found. Schools without
    NYSED coverage (or with no SWD cohort) return a populated object
    with empty/None outcome fields and an explanatory note."""
    store = data.get_store()
    rows = store.demographics[store.demographics["dbn"] == dbn]
    if rows.empty:
        return None
    latest = rows.sort_values("ay").iloc[-1]
    summary = _to_summary(latest)

    notes: list[str] = []
    if summary.is_d75:
        notes.append(
            "District 75 is NYC's citywide specialized special-education "
            "district. Students are placed by the Committee on Special "
            "Education, not by zoning or choice, and accountability is "
            "reported under different rules — direct comparison to "
            "non-D75 schools should be read with care."
        )
    notes.append(
        "'Students with Disabilities' is every student with an IEP, from a "
        "speech-only accommodation through a 12:1:1 self-contained class. "
        "A single number across that range is coarse."
    )

    beds = _beds_for(dbn)
    graduation: list[SwdGradOutcome] = []
    chronic: Optional[SwdChronicOutcome] = None
    cccr: Optional[SwdCccrOutcome] = None
    essa: Optional[SwdEssaOutcome] = None
    if beds:
        graduation = _swd_grad_for(beds)
        chronic = _swd_chronic_for(beds)
        cccr = _swd_cccr_for(beds)
        essa = _swd_essa_for(beds)

    any_suppressed = (
        any(g.suppressed for g in graduation)
        or (chronic is not None and chronic.suppressed)
    )
    if any_suppressed:
        notes.append(
            "NYSED suppresses cells where the SWD cohort is below the "
            "N-size threshold (~30 students for most metrics). Suppressed "
            "rates are shown as N/A but the cohort size is reported when "
            "available."
        )
    if beds and not (graduation or chronic or cccr or essa):
        notes.append(
            "No NYSED Students-with-Disabilities outcomes are reported "
            "for this school — likely because the SWD cohort is small "
            "enough to be suppressed for every metric, or the school "
            "doesn't report under NYSED's accountability schedule."
        )

    # Cohort comparisons — the journalism layer. Computed only for metrics
    # where this school has a non-suppressed value AND ≥2 peers in the
    # cohort (`_rank_in_cohort` enforces the floor). D75 schools get
    # comparisons too but the placement caveat in `notes` is the reader's
    # warning to read them carefully.
    cohort_context: dict[str, SwdCohortContext] = {}
    chronic_ctx = _swd_cohort_rank_chronic(dbn)
    if chronic_ctx:
        cohort_context[chronic_ctx.metric] = chronic_ctx
    grad_ctx = _swd_cohort_rank_grad_4yr(dbn)
    if grad_ctx:
        cohort_context[grad_ctx.metric] = grad_ctx

    return SwdOutcomes(
        dbn=summary.dbn,
        school_name=summary.school_name,
        is_d75=summary.is_d75,
        swd_enrollment_pct=_opt_float(latest.get("swd_pct")),
        swd_enrollment_ay=_opt_int(latest.get("ay")),
        graduation=graduation,
        chronic_absenteeism=chronic,
        cccr=cccr,
        essa_status=essa,
        cohort_context=cohort_context,
        notes=notes,
    )


def school_staffing(dbn: str) -> Optional[StaffingInfo]:
    """Guidance Counselor + Social Worker FTE breakdown + pupil ratios for
    a single school. Latest year on file. Returns None if no row matches."""
    return _staffing_for(dbn)


def _ms_admission_for(dbn: str) -> Optional[MsAdmissionInfo]:
    """Latest-year MS admission methods + per-program priority cascades
    for a single school. Returns None if the school isn't in the MS
    Directory — which is the right behavior for non-MS schools and for
    D75 placements (D75 schools aren't in the choice directory)."""
    df = data.get_store().ms_directory
    rows = df[df["dbn"].str.upper() == dbn.upper()]
    if rows.empty:
        return None
    latest_ay = int(rows["ay"].max())
    rows = rows[rows["ay"] == latest_ay].sort_values("program_index")
    programs: list[MsProgramInfo] = []
    methods_in_order: list[str] = []
    for _, r in rows.iterrows():
        method = r.get("admission_method")
        if pd.isna(method):
            continue
        method = str(method)
        if method not in methods_in_order:
            methods_in_order.append(method)
        priorities = []
        for p in range(1, 7):
            v = r.get(f"priority{p}")
            if pd.notna(v):
                priorities.append(str(v))
        program_name = r.get("program_name")
        program_code = r.get("program_code")
        programs.append(MsProgramInfo(
            program_index=int(r["program_index"]),
            program_name=str(program_name) if pd.notna(program_name) else None,
            program_code=str(program_code) if pd.notna(program_code) else None,
            admission_method=method,
            priorities=priorities,
        ))
    if not programs:
        return None
    return MsAdmissionInfo(
        ay=latest_ay,
        admission_methods=methods_in_order,
        programs=programs,
    )


def school_ms_admission(dbn: str) -> Optional[MsAdmissionInfo]:
    """One school's MS admission methods + per-program priority cascades
    from the NYC DOE Middle School Directory. Returns None if the
    school isn't in the directory (non-MS schools, D75 schools, etc.).
    Pairs with `schools_in_district(district, level="middle")` which
    returns the same shape across an entire district cohort."""
    return _ms_admission_for(dbn)


def co_located_schools(dbn: str) -> list[CoLocatedSchool]:
    """Schools sharing a building with `dbn`. Empty list if none or if
    the school isn't in the DOE Co-Location Report."""
    return _co_located_for(dbn)


def get_school(dbn: str) -> Optional[SchoolDetail]:
    """Return the full report card for a DBN, or None if not found.

    Pulls from every dataframe we have. Sections that have no data for this
    DBN come back as None / empty list.
    """
    store = data.get_store()
    rows = store.demographics[store.demographics["dbn"] == dbn]
    if rows.empty:
        return None

    latest_row = rows.sort_values("ay").iloc[-1]
    summary = _to_summary(latest_row)

    class_size_rows, class_size_year = _class_size_for(dbn)

    return SchoolDetail(
        summary=summary,
        demographics_by_year=_demographics_for(dbn),
        snapshot=_snapshot_for(dbn),
        location=_location_for(dbn),
        co_located=_co_located_for(dbn),
        staffing=_staffing_for(dbn),
        ela=_exam_rows_for(dbn, store.ela),
        math=_exam_rows_for(dbn, store.math),
        regents=_regents_for(dbn),
        class_size=class_size_rows,
        class_size_year=class_size_year,
        ptr=_ptr_for(dbn),
        shsat=_shsat_for(dbn),
        budget=_budget_for(dbn),
        hs_directory=_hs_directory_for(dbn),
        ms_admission=_ms_admission_for(dbn),
        nysed=_nysed_for(dbn),
        peer_ranks=_peer_ranks_for(dbn),
    )
