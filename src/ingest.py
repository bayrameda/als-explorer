"""
Ingestion and harmonisation.

Raw CSVs -> DuckDB raw layer (everything as text, nothing lost)
          -> harmonised layer (typed, canonical units, one row per fact)
          -> data_issues  (every judgement the pipeline made, with a reason)

The rule the whole thing is built on: NOTHING IS SILENTLY FIXED OR DROPPED.
Every coercion, conversion, de-duplication and rejection writes a row to
data_issues saying what happened, to which record, and why. The quality screen
is then just a view over that table, and a researcher can always ask
"what did you do to my data?" and get an answer per row.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import duckdb

from dictionary import (ANALYTE_RANGES, DAYS_PER_MONTH, SEX_MAP, UNIT_CONVERSIONS,
                        VISIT_FIELDS)

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
DB = ROOT / "data" / "cohort.duckdb"

# months_from_onset is excluded from range-nulling: a negative value is a finding
# (handled by the visit_before_onset rule), and nulling it would destroy how far
# before onset the visit falls. Analysis screens exclude flagged visits themselves.
VISIT_RANGES = {f.name: (f.valid_min, f.valid_max) for f in VISIT_FIELDS
                if f.valid_min is not None and f.name != "months_from_onset"}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()[:16]


def build(db_path: Path = DB, raw_dir: Path = RAW) -> dict:
    """(Re)build the harmonised database. Returns a provenance record."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    con = duckdb.connect(str(db_path))

    con.execute("""
        CREATE TABLE data_issues (
            table_name   TEXT,
            record_id    TEXT,
            patient_id   TEXT,
            field        TEXT,
            rule         TEXT,     -- human-readable, may carry parameters (ranges, analyte)
            rule_class   TEXT,     -- stable key the UI groups on; never parsed out of `rule`
            severity     TEXT,     -- error | warning | info
            action       TEXT,     -- rejected | nulled | converted | deduplicated | flagged
            detail       TEXT
        )
    """)

    # ---------- raw layer: read as text, so nothing is lost or silently coerced ----------
    for name in ("patients", "visits", "labs"):
        con.execute(f"""
            CREATE TABLE raw_{name} AS
            SELECT * FROM read_csv_auto('{raw_dir / (name + ".csv")}',
                                        header=true, all_varchar=true)
        """)

    # ---------- shared helpers as SQL macros ----------
    # Dates arrive ISO from two sites and day-first from the third. try_strptime
    # returns NULL rather than throwing, so a bad date becomes a recorded issue
    # instead of a crashed pipeline.
    con.execute("""
        CREATE MACRO parse_date(s) AS
            COALESCE(try_strptime(trim(s), '%Y-%m-%d'),
                     try_strptime(trim(s), '%d/%m/%Y'))::DATE
    """)
    con.execute("CREATE MACRO norm_text(s) AS upper(trim(s))")

    # ---------- dim_patient ----------
    con.execute(f"""
        CREATE TABLE dim_patient AS
        SELECT
            trim(patient_id)                                   AS patient_id,
            norm_text(site)                                    AS site,
            CASE lower(trim(sex)) {_sex_case_sql()} ELSE NULL END AS sex,
            try_cast(birth_year AS INTEGER)                    AS birth_year,
            parse_date(onset_date)                             AS onset_date,
            lower(trim(onset_site))                            AS onset_site,
            parse_date(diagnosis_date)                         AS diagnosis_date,
            CASE WHEN trim(riluzole) = '' THEN NULL ELSE upper(trim(riluzole)) END AS riluzole,
            date_diff('day', parse_date(onset_date), parse_date(diagnosis_date))
                                                               AS diagnostic_delay_days,
            year(parse_date(onset_date)) - try_cast(birth_year AS INTEGER)
                                                               AS age_at_onset
        FROM raw_patients
    """)

    _log(con, "dim_patient", "unmappable_code", """
        SELECT 'dim_patient', p.patient_id, p.patient_id, 'sex', 'unmappable sex coding',
               'warning', 'nulled', 'raw value: ' || r.sex
        FROM dim_patient p JOIN raw_patients r USING (patient_id)
        WHERE p.sex IS NULL AND trim(r.sex) <> ''
    """)
    _log(con, "dim_patient", "string_normalised", """
        SELECT 'dim_patient', patient_id, patient_id, 'site', 'site string normalised',
               'info', 'converted', 'raw value: ''' || r.site || ''''
        FROM raw_patients r WHERE r.site <> upper(trim(r.site))
    """)
    _log(con, "dim_patient", "diagnosis_before_onset", """
        SELECT 'dim_patient', patient_id, patient_id, 'diagnostic_delay_days',
               'diagnosis precedes onset', 'error', 'flagged',
               'delay = ' || diagnostic_delay_days || ' days'
        FROM dim_patient WHERE diagnostic_delay_days < 0
    """)

    # ---------- fact_visit ----------
    # de-duplicate first: same patient, same date, same total = a re-entry.
    con.execute("""
        CREATE TABLE stg_visit AS
        SELECT *, row_number() OVER (
                    PARTITION BY trim(patient_id), parse_date(visit_date), trim(alsfrs_total)
                    ORDER BY visit_id) AS dup_rank
        FROM raw_visits
    """)
    _log(con, "fact_visit", "duplicate_visit", """
        SELECT 'fact_visit', visit_id, trim(patient_id), NULL,
               'duplicate visit (same patient, date and ALSFRS-R total)',
               'warning', 'deduplicated', 'kept the first visit_id for this key'
        FROM stg_visit WHERE dup_rank > 1
    """)

    con.execute(f"""
        CREATE TABLE fact_visit AS
        SELECT
            v.visit_id,
            trim(v.patient_id)                        AS patient_id,
            parse_date(v.visit_date)                  AS visit_date,
            date_diff('day', p.onset_date, parse_date(v.visit_date)) / {DAYS_PER_MONTH}
                                                      AS months_from_onset,
            try_cast(v.alsfrs_bulbar AS INTEGER)           AS alsfrs_bulbar,
            try_cast(v.alsfrs_fine_gross_motor AS INTEGER) AS alsfrs_fine_gross_motor,
            try_cast(v.alsfrs_respiratory AS INTEGER)      AS alsfrs_respiratory,
            try_cast(v.alsfrs_total AS INTEGER)            AS alsfrs_total,
            try_cast(v.fvc_percent_predicted AS DOUBLE)    AS fvc_percent_predicted,
            try_cast(v.weight_kg AS DOUBLE)                AS weight_kg
        FROM stg_visit v
        LEFT JOIN dim_patient p ON p.patient_id = trim(v.patient_id)
        WHERE v.dup_rank = 1
    """)

    # A negative months_from_onset is a real finding (bad onset or visit date),
    # so it is flagged and the value is kept — see VISIT_RANGES.
    _log(con, "fact_visit", "visit_before_onset", """
        SELECT 'fact_visit', visit_id, patient_id, 'visit_date',
               'visit precedes symptom onset', 'error', 'flagged',
               'months_from_onset = ' || round(months_from_onset, 1)
        FROM fact_visit WHERE months_from_onset < 0
    """)

    # range rules, driven by the dictionary rather than hand-written per field
    for fname, (lo, hi) in VISIT_RANGES.items():
        _log(con, "fact_visit", "out_of_range", f"""
            SELECT 'fact_visit', visit_id, patient_id, '{fname}',
                   'value outside plausible range [{lo}, {hi}]', 'error', 'nulled',
                   'raw value: ' || {fname}
            FROM fact_visit
            WHERE {fname} IS NOT NULL AND ({fname} < {lo} OR {fname} > {hi})
        """)
        con.execute(f"""
            UPDATE fact_visit SET {fname} = NULL
            WHERE {fname} IS NOT NULL AND ({fname} < {lo} OR {fname} > {hi})
        """)

    _log(con, "fact_visit", "subscore_mismatch", """
        SELECT 'fact_visit', visit_id, patient_id, 'alsfrs_total',
               'subscores do not sum to recorded total', 'warning', 'flagged',
               'sum = ' || (alsfrs_bulbar + alsfrs_fine_gross_motor + alsfrs_respiratory)
                        || ', recorded = ' || alsfrs_total
        FROM fact_visit
        WHERE alsfrs_total IS NOT NULL
          AND alsfrs_bulbar + alsfrs_fine_gross_motor + alsfrs_respiratory <> alsfrs_total
    """)
    _log(con, "fact_visit", "required_missing", """
        SELECT 'fact_visit', visit_id, patient_id, 'fvc_percent_predicted',
               'required measure missing', 'warning', 'flagged', 'no FVC recorded at this visit'
        FROM fact_visit WHERE fvc_percent_predicted IS NULL
    """)

    # ---------- fact_lab ----------
    con.execute(f"""
        CREATE TABLE fact_lab AS
        SELECT
            trim(patient_id)            AS patient_id,
            parse_date(collection_date) AS collection_date,
            lower(trim(analyte))        AS analyte,
            try_cast(value AS DOUBLE) * CASE {_unit_case_sql()} ELSE NULL END AS value,
            CASE {_canonical_unit_sql()} ELSE NULL END AS unit,
            trim(unit)                  AS source_unit,
            try_cast(value AS DOUBLE)   AS source_value,
            norm_text(site)             AS site
        FROM raw_labs
    """)
    _log(con, "fact_lab", "unit_converted", """
        SELECT 'fact_lab', patient_id || '|' || collection_date || '|' || analyte,
               patient_id, 'value', 'unit converted to canonical unit', 'info', 'converted',
               source_value || ' ' || source_unit || ' -> ' || round(value, 2) || ' ' || unit
        FROM fact_lab WHERE source_unit <> unit
    """)
    for analyte, (lo, hi) in ANALYTE_RANGES.items():
        _log(con, "fact_lab", "out_of_range", f"""
            SELECT 'fact_lab', patient_id || '|' || collection_date || '|' || analyte,
                   patient_id, 'value',
                   'value outside plausible range for {analyte} [{lo}, {hi}]',
                   'error', 'nulled', 'converted value: ' || round(value, 2)
            FROM fact_lab
            WHERE analyte = '{analyte}' AND value IS NOT NULL AND (value < {lo} OR value > {hi})
        """)
        con.execute(f"""
            UPDATE fact_lab SET value = NULL
            WHERE analyte = '{analyte}' AND value IS NOT NULL AND (value < {lo} OR value > {hi})
        """)

    # ---------- completeness: patients with no follow-up at all ----------
    _log(con, "dim_patient", "no_follow_up", """
        SELECT 'dim_patient', p.patient_id, p.patient_id, NULL,
               'patient has no visits', 'warning', 'flagged',
               'recruited at ' || p.site || ' but no follow-up recorded'
        FROM dim_patient p
        LEFT JOIN fact_visit v ON v.patient_id = p.patient_id
        WHERE v.patient_id IS NULL
    """)

    prov = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_files": {f.name: {"sha256_16": _sha256(f), "bytes": f.stat().st_size}
                         for f in sorted(raw_dir.glob("*.csv"))},
        "row_counts": {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                       for t in ("dim_patient", "fact_visit", "fact_lab", "data_issues")},
    }
    con.execute("CREATE TABLE build_provenance (payload TEXT)")
    con.execute("INSERT INTO build_provenance VALUES (?)", [json.dumps(prov, indent=2)])
    con.close()
    return prov


# ---------------------------------------------------------------- helpers

def _log(con, table: str, rule_class: str, select_sql: str) -> None:
    """rule_class is supplied here, where the rule is written, so that grouping
    downstream never depends on the wording of `rule` staying the same."""
    con.execute(f"""
        INSERT INTO data_issues (table_name, record_id, patient_id, field, rule,
                                 severity, action, detail, rule_class)
        SELECT *, ? FROM ({select_sql})
    """, [rule_class])


def _sex_case_sql() -> str:
    """CASE arms generated from the dictionary's SEX_MAP, so the five source
    codings are documented in one place rather than buried in SQL."""
    return " ".join(f"WHEN '{src}' THEN '{canon}'" for src, canon in SEX_MAP.items())


def _unit_case_sql() -> str:
    parts = []
    for analyte, (_canon, convs) in UNIT_CONVERSIONS.items():
        for src, mult in convs.items():
            parts.append(
                f"WHEN lower(trim(analyte)) = '{analyte}' AND trim(unit) = '{src}' THEN {mult}"
            )
    return " ".join(parts)


def _canonical_unit_sql() -> str:
    return " ".join(
        f"WHEN lower(trim(analyte)) = '{a}' THEN '{canon}'"
        for a, (canon, _c) in UNIT_CONVERSIONS.items()
    )


if __name__ == "__main__":
    p = build()
    print(json.dumps(p, indent=2))
