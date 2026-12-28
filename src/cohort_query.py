"""
The cohort definition: filter set -> parameterised SQL.

No Streamlit in here, on purpose. Screen 3 renders it and Screen 5 will export
from it; because both call the same builder, the SQL recorded in an export
manifest is by construction the SQL that defined the cohort on screen.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import dictionary as dd

AGE_LABEL = "age at onset (±1 y)"   # birth_year is year-only; never imply more

CATEGORY_FILTERS = [            # (dictionary field, session key, SQL param)
    ("site", "cohort_sites", "sites"),
    ("sex", "cohort_sexes", "sexes"),
    ("onset_site", "cohort_onset_sites", "onset_sites"),
]
CATEGORIES = {f.name: list(f.categories) for f in dd.PATIENT_FIELDS if f.categories}

# Measures a patient can be required to have at least one value of. Read from
# the dictionary; identifiers are only ever interpolated from this list, never
# from user text, which is why it is safe to put them into SQL.
VISIT_MEASURES = [f.name for f in dd.VISIT_FIELDS
                  if f.dtype in ("integer", "number") and not f.required
                  and f.source != "derived"]
LAB_MEASURES = list(dd.UNIT_CONVERSIONS)


@dataclass(frozen=True)
class CohortFilters:
    """None means "not restricted" and adds no SQL. For the category filters an
    empty tuple is different: the user selected nothing, so nobody matches."""
    sites: tuple | None = None
    sexes: tuple | None = None
    onset_sites: tuple | None = None
    age_at_onset: tuple | None = None      # (lo, hi) years, inclusive
    delay_months: tuple | None = None      # (lo, hi) months, inclusive
    min_visits: int = 0
    measures: tuple = ()


@dataclass(frozen=True)
class Step:
    """One WHERE clause. Steps are applied in list order; attrition reads them."""
    label: str
    clause: str
    params: dict
    missing: str | None = None    # SQL true when the patient lacks the field


def steps(f: CohortFilters) -> list[Step]:
    out = []
    for field, _key, param in CATEGORY_FILTERS:
        chosen = getattr(f, param)
        if chosen is not None:
            out.append(Step(f"{field} in {', '.join(chosen) or '(none selected)'}",
                            f"list_contains(${param}, p.{field})",
                            {param: list(chosen)}, f"p.{field} IS NULL"))
    if f.age_at_onset:
        lo, hi = f.age_at_onset
        out.append(Step(f"{AGE_LABEL} {lo}–{hi}",
                        "p.age_at_onset BETWEEN $age_min AND $age_max",
                        {"age_min": lo, "age_max": hi}, "p.age_at_onset IS NULL"))
    if f.delay_months:
        lo, hi = f.delay_months
        out.append(Step(f"diagnostic delay {lo}–{hi} months",
                        f"p.diagnostic_delay_days / {dd.DAYS_PER_MONTH} "
                        "BETWEEN $delay_min_months AND $delay_max_months",
                        {"delay_min_months": lo, "delay_max_months": hi},
                        "p.diagnostic_delay_days IS NULL"))
    if f.min_visits:
        out.append(Step(f"at least {f.min_visits} usable visits",
                        "coalesce(v.n_visits, 0) >= $min_visits",
                        {"min_visits": f.min_visits}))
    for m in f.measures:
        alias = "l" if m in LAB_MEASURES else "v"
        out.append(Step(f"has {m}", f"coalesce({alias}.n_{m}, 0) > 0", {}))
    return out


# The one definition of a usable visit, shared by every screen that counts or
# plots visits. It reads the pipeline's flag rather than re-testing
# months_from_onset < 0, so no screen can disagree with Data quality.
USABLE_VISIT_SQL = """\
    SELECT v.*
    FROM fact_visit v
    WHERE NOT EXISTS (SELECT 1 FROM data_issues i
                      WHERE i.rule_class = 'visit_before_onset'
                        AND i.record_id = v.visit_id)"""


def pre_onset_excluded(q, patient_ids) -> int:
    """How many flagged pre-onset visits belong to these patients — always shown."""
    flagged = q("SELECT patient_id FROM data_issues WHERE rule_class = 'visit_before_onset'")
    return int(flagged.patient_id.isin(list(patient_ids)).sum())


def cohort_sql(f: CohortFilters, upto: int | None = None) -> tuple[str, dict]:
    """The cohort query, with only the first `upto` steps applied (attrition uses this)."""
    active = steps(f)[:upto]
    visit_cols = "".join(f",\n           count({m}) AS n_{m}"
                         for m in f.measures if m in VISIT_MEASURES)
    labs = [m for m in f.measures if m in LAB_MEASURES]

    sql = f"""\
WITH usable_visit AS (   -- visits flagged as before onset are excluded (see Data quality)
{USABLE_VISIT_SQL}
),
visit_summary AS (
    SELECT patient_id,
           count(*)               AS n_visits,
           max(months_from_onset) AS follow_up_months{visit_cols}
    FROM usable_visit
    GROUP BY patient_id
)"""
    if labs:
        lab_cols = ",\n           ".join(
            f"count(value) FILTER (WHERE analyte = '{m}') AS n_{m}" for m in labs)
        sql += f""",
lab_summary AS (
    SELECT patient_id,
           {lab_cols}
    FROM fact_lab
    GROUP BY patient_id
)"""
    sql += """
SELECT p.patient_id, p.site, p.sex, p.onset_site, p.age_at_onset,
       p.diagnostic_delay_days,
       coalesce(v.n_visits, 0) AS n_visits,
       v.follow_up_months
FROM dim_patient p
LEFT JOIN visit_summary v USING (patient_id)"""
    if labs:
        sql += "\nLEFT JOIN lab_summary l USING (patient_id)"
    if active:
        sql += "\nWHERE " + "\n  AND ".join(s.clause for s in active)
    sql += "\nORDER BY p.patient_id"
    params = {k: v for s in active for k, v in s.params.items()}
    return sql, params


def attrition(q, f: CohortFilters) -> list[dict]:
    """Patients remaining after each step, in application order. Raw counts:
    callers suppress for the viewer's role (Screen 3 table, Screen 5 manifest)."""
    active = steps(f)
    rows, before = [], None
    for k in range(len(active) + 1):
        sql, params = cohort_sql(f, upto=k)
        remaining = int(q(f"SELECT count(*) n FROM ({sql})", params).n[0])
        row = {"step": k, "filter applied": "all patients" if k == 0 else active[k - 1].label,
               "patients remaining": remaining,
               "removed": 0 if k == 0 else before - remaining, "of which: value missing": None}
        if k and active[k - 1].missing:
            # Missing values are counted among the patients still in play at this
            # step, using the previous step's query, so the figure is exact.
            prev_sql, prev_params = cohort_sql(f, upto=k - 1)
            row["of which: value missing"] = int(q(
                f"SELECT count(*) n FROM ({prev_sql}) p WHERE {active[k - 1].missing}",
                prev_params).n[0])
        rows.append(row)
        before = remaining
    return rows


def sql_for_display(sql: str, params: dict) -> str:
    if not params:
        return sql + ";\n\n-- no parameters: no filter is restricting the cohort"
    lines = "\n".join(f"--   ${k} = {v!r}" for k, v in params.items())
    return f"{sql};\n\n-- parameters (bound by DuckDB, never pasted into the SQL)\n{lines}"


def bounds(q) -> dict:
    b = q("""
        SELECT min(age_at_onset) age_lo, max(age_at_onset) age_hi,
               min(diagnostic_delay_days) delay_lo, max(diagnostic_delay_days) delay_hi
        FROM dim_patient""").iloc[0]
    max_visits = q("SELECT max(n) m FROM (SELECT count(*) n FROM fact_visit "
                   "GROUP BY patient_id)").m[0]
    return {"age": (int(b.age_lo), int(b.age_hi)),
            "delay": (math.floor(b.delay_lo / dd.DAYS_PER_MONTH),
                      math.ceil(b.delay_hi / dd.DAYS_PER_MONTH)),
            "max_visits": int(max_visits)}


def filters_from_state(state, bounds: dict) -> CohortFilters:
    """Build the filter set from Streamlit widget state (any mapping works)."""
    def chosen(key, field):
        picked = tuple(state.get(key, CATEGORIES[field]))
        return None if set(picked) == set(CATEGORIES[field]) else picked

    def narrowed(key, full):
        lo_hi = tuple(state.get(key, full))
        return None if lo_hi == full else lo_hi

    return CohortFilters(
        **{param: chosen(key, field) for field, key, param in CATEGORY_FILTERS},
        age_at_onset=narrowed("cohort_age", bounds["age"]),
        delay_months=narrowed("cohort_delay", bounds["delay"]),
        min_visits=state.get("cohort_min_visits", 0),
        measures=tuple(state.get("cohort_measures", ())),
    )
