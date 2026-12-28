"""
Screen 5 · Export — an analysis-ready extract that carries its own provenance.

The manifest is the point. An extract without one cannot be reproduced or
defended: nobody can say which build, which filters, which exclusions or which
quality rules produced it. So the CSV and its manifest ship as one zip, and the
manifest records the CSV's own SHA-256, so the pair cannot be silently mismatched.
"""

from __future__ import annotations

import hashlib
import io
import json
import uuid
import zipfile
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import streamlit as st

import dictionary as dd
from cohort_query import (USABLE_VISIT_SQL, attrition, bounds, cohort_sql,
                          filters_from_state, pre_onset_excluded)
from governance import Policy

# Separate from cohort.duckdb on purpose: every build deletes and recreates that
# file, and an audit trail that a rebuild wipes is not an audit trail.
AUDIT_DB = Path(__file__).resolve().parent.parent / "data" / "audit.duckdb"

VISIT_COLUMNS = [f.name for f in dd.VISIT_FIELDS if f.name != "patient_id"]
# Columns that link back to source records; a Researcher's extract omits them.
SOURCE_LINKED = ["visit_id", "visit_date"]


def export_sql(cohort: str) -> str:
    cols = ",\n       ".join(f"u.{c}" for c in VISIT_COLUMNS)
    return f"""\
WITH cohort AS (
{cohort}
),
usable_visit AS (
{USABLE_VISIT_SQL}
)
SELECT c.patient_id, c.site, c.sex, c.onset_site, c.age_at_onset,
       c.diagnostic_delay_days,
       {cols}
FROM cohort c
JOIN usable_visit u USING (patient_id)
ORDER BY c.patient_id, u.months_from_onset"""


def render(q, policy: Policy, pseudonym_key: bytes, role: str) -> None:
    st.subheader("Export the current cohort")
    filters = filters_from_state(st.session_state, bounds(q))
    cohort, params = cohort_sql(filters)
    n = len(q(cohort, params))

    # A release threshold, not display suppression, so it holds for every role:
    # once a file leaves the tool, the viewer's role no longer protects it.
    if n < dd.MIN_CELL_SIZE:
        st.warning(f"Export blocked: the current cohort has fewer than {dd.MIN_CELL_SIZE} "
                   "patients. Widen the filters on the Cohort tab.")
        return

    st.write(f"{n:,} patients, one row per usable visit, plus a provenance manifest, "
             "as one zip. Preparing an export writes an audit row.")
    if st.button("Prepare export"):
        st.session_state.export_bundle = _prepare(q, policy, pseudonym_key, role,
                                                  filters, cohort, params)

    bundle = st.session_state.get("export_bundle")
    if bundle and bundle["cohort_key"] != (cohort, json.dumps(params, default=str)):
        # The filters changed after preparing; never offer a file that no longer
        # matches the screen.
        st.session_state.pop("export_bundle")
        bundle = None
    if bundle:
        m = bundle["manifest"]
        st.download_button("Download extract + manifest (.zip)", bundle["zip"],
                           file_name=f"als_cohort_{m['export_id'][:8]}.zip",
                           mime="application/zip")
        st.caption(f"Export {m['export_id']} recorded in the audit log at "
                   f"{m['exported_at']}.")
        with st.expander("Manifest"):
            st.json(m)


def _prepare(q, policy, key, role, filters, cohort, params) -> dict:
    sql = export_sql(cohort)
    rows = q(sql, params)
    n_patients = q(f"SELECT count(*) n FROM ({cohort})", params).n[0]

    steps_applied = ["visits flagged visit_before_onset excluded (data_issues)"]
    if policy.pseudonymise_ids:
        rows = rows.assign(patient_id=rows.patient_id.map(lambda p: policy.display_id(p, key)))
        rows = rows.drop(columns=SOURCE_LINKED)
        steps_applied += ["patient_id replaced by session pseudonym "
                          "(HMAC-SHA256, key held only in this session, not stored)",
                          f"columns removed as source-linked: {', '.join(SOURCE_LINKED)}"]

    csv = rows.to_csv(index=False).encode()
    prov = json.loads(q("SELECT payload FROM build_provenance").payload[0])
    rules = q("""SELECT rule_class, severity, action, list(DISTINCT rule ORDER BY rule) AS rules,
                        count(*) AS rows_in_build
                 FROM data_issues GROUP BY ALL ORDER BY rule_class""")
    attr = attrition(q, filters)

    manifest = {
        "export_id": uuid.uuid4().hex,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "role": role,
        "files": {"cohort.csv": {"sha256": hashlib.sha256(csv).hexdigest(),
                                 "rows": len(rows), "columns": list(rows.columns),
                                 "grain": "one row per usable visit"}},
        "counts": {"patients_in_cohort": int(n_patients),
                   "patients_in_file": int(rows.patient_id.nunique()),
                   "visits_in_file": len(rows),
                   "pre_onset_visits_excluded": pre_onset_excluded(q, q(cohort, params).patient_id)},
        "query": {"sql": sql, "parameters": params},
        "filters": asdict(filters),
        # Counts in the manifest follow the same suppression as the screen.
        "attrition": [{**r, **{c: (None if r[c] is None else policy.show_count(r[c]))
                               for c in ("patients remaining", "removed",
                                         "of which: value missing")}} for r in attr],
        "post_query_steps": steps_applied,
        "build": {"built_at": prov["built_at"], "source_files": prov["source_files"]},
        "quality_rules_applied": [
            {**r, "rules": list(r["rules"]),
             "rows_in_build": policy.show_count(int(r["rows_in_build"]))}
            for r in rules.to_dict("records")],
    }
    manifest_json = json.dumps(manifest, indent=2, default=str)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("cohort.csv", csv)
        z.writestr("manifest.json", manifest_json)

    _audit(manifest, manifest_json)
    return {"manifest": json.loads(manifest_json), "zip": buf.getvalue(),
            "cohort_key": (cohort, json.dumps(params, default=str))}


def _audit(m: dict, manifest_json: str) -> None:
    # Written when the export is prepared. The download itself happens in the
    # browser, where the app cannot confirm it completed.
    con = duckdb.connect(str(AUDIT_DB))
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS export_audit (
                export_id   TEXT PRIMARY KEY,
                exported_at TIMESTAMPTZ,
                role        TEXT,
                n_patients  INTEGER,
                n_rows      INTEGER,
                csv_sha256  TEXT,
                built_at    TEXT,
                manifest    TEXT
            )""")
        con.execute("INSERT INTO export_audit VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
            m["export_id"], m["exported_at"], m["role"], m["counts"]["patients_in_cohort"],
            m["counts"]["visits_in_file"], m["files"]["cohort.csv"]["sha256"],
            m["build"]["built_at"], manifest_json])
    finally:
        con.close()
