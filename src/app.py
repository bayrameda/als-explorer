"""
ALS Cohort & Biomarker Explorer — a research-facing front end over a messy,
multi-site longitudinal cohort.

Run:  streamlit run src/app.py
"""

from __future__ import annotations

import json
import secrets
import threading
from pathlib import Path

import duckdb
import pandas as pd
import streamlit as st

import cohort
import dictionary as dd
import export
import quality
import trajectories
from governance import ROLE_POLICY
from ingest import DB, RAW, build

ROOT = Path(__file__).resolve().parent.parent

st.set_page_config(page_title="ALS Cohort & Biomarker Explorer",
                   page_icon="🧬", layout="wide")


# ----------------------------------------------------------------- data access

# One shared connection, keyed on the database file's mtime and read fresh on
# every rerun, so a rebuild from the terminal is picked up without restarting
# Streamlit. A holder rather than @st.cache_resource keyed on mtime, because the
# stale connection must be closed BEFORE the new one opens: while it is open,
# duckdb.connect() on the same path hands back that instance — the old file.
@st.cache_resource
def _db() -> dict:
    return {"lock": threading.Lock(), "mtime": None, "con": None}


def _close(db: dict) -> None:
    if db["con"] is not None:
        db["con"].close()
    db["con"] = db["mtime"] = None


def connection() -> duckdb.DuckDBPyConnection:
    db = _db()
    with db["lock"]:
        if not DB.exists():
            build()
        mtime = DB.stat().st_mtime
        if db["mtime"] != mtime:
            _close(db)
            db["con"], db["mtime"] = duckdb.connect(str(DB), read_only=True), mtime
        return db["con"]


def rebuild() -> None:
    # DuckDB also refuses a read-write open while this process holds the file
    # read-only, so the connection is closed first, under the same lock.
    db = _db()
    with db["lock"]:
        _close(db)
        build()


def q(sql: str, params: list | None = None) -> pd.DataFrame:
    return st.session_state.con.execute(sql, params or []).df()


# Taken once per rerun, so every query on a page reads the same build.
st.session_state.con = connection()


# ----------------------------------------------------------------- sidebar

prov = json.loads(q("SELECT payload FROM build_provenance").iloc[0, 0])

with st.sidebar:
    st.markdown("### Dataset")
    st.caption("Synthetic cohort — no real patient data.")
    st.metric("Patients", f"{prov['row_counts']['dim_patient']:,}")
    st.metric("Visits", f"{prov['row_counts']['fact_visit']:,}")
    st.metric("Lab results", f"{prov['row_counts']['fact_lab']:,}")

    st.markdown("### Your role")
    role = st.radio(
        "role", list(ROLE_POLICY), label_visibility="collapsed",
        help="Researchers see suppressed counts and pseudonymised IDs. "
             "Data managers see record-level quality detail.",
    )
    st.session_state.role = role
    policy = ROLE_POLICY[role]
    # One key per browser session: pseudonyms agree across screens within a
    # session and cannot be linked across sessions.
    pseudonym_key = st.session_state.setdefault("pseudonym_key", secrets.token_bytes(16))

    st.markdown("### Build")
    st.caption(f"Built {prov['built_at']}")
    for fname, meta in prov["source_files"].items():
        st.caption(f"`{fname}` · sha256 `{meta['sha256_16']}`")
    if st.button("Rebuild from raw", use_container_width=True):
        rebuild()
        st.rerun()


st.title("ALS Cohort & Biomarker Explorer")
st.caption(
    "A researcher needs an analysis-ready, documented, trustworthy extract. "
    "Everything between the raw site exports and that extract is what this tool does."
)

tab_ingest, tab_quality, tab_cohort, tab_traj, tab_export = st.tabs(
    ["1 · Ingest & harmonise", "2 · Data quality", "3 · Cohort",
     "4 · Trajectories", "5 · Export"]
)


# ================================================== 1 · INGEST & HARMONISE

with tab_ingest:
    st.subheader("What arrives from the sites")
    st.write(
        "Three sites export three tables on their own conventions. Nothing is "
        "wrong with any single file — the problem only exists once you try to "
        "put them together."
    )

    raw_tab = st.radio("raw table", ["patients", "visits", "labs"],
                       horizontal=True, label_visibility="collapsed")
    st.dataframe(q(f"SELECT * FROM raw_{raw_tab} LIMIT 8"),
                 use_container_width=True, hide_index=True)

    notes = {
        "patients": "`site` arrives with stray whitespace and mixed case; `sex` is coded "
                    "five different ways; CORK writes dates day-first, the other two ISO.",
        "visits": "Re-entered visits appear twice; some FVC cells are empty and a few are "
                  "impossible (999, 0, -1); some ALSFRS-R subscores do not sum to the total.",
        "labs": "Long format, so analytes can be added without a schema change — but NfL "
                "is reported in pg/mL at two sites and ng/L at the third, and creatinine "
                "in µmol/L at two sites and mg/dL at the third. One label difference is "
                "cosmetic; the other is a factor of 88.4.",
    }
    st.info(notes[raw_tab])

    st.divider()
    st.subheader("What harmonisation does to it")

    c1, c2, c3, c4 = st.columns(4)
    dates = q("SELECT count(*) n FROM raw_patients WHERE onset_date LIKE '%/%'").n[0]
    sexes = q("SELECT count(DISTINCT sex) n FROM raw_patients").n[0]
    conv = q("SELECT count(*) n FROM data_issues WHERE action = 'converted'").n[0]
    dups = q("SELECT count(*) n FROM data_issues WHERE action = 'deduplicated'").n[0]
    c1.metric("Date formats reconciled", f"{dates} rows", help="DD/MM/YYYY → ISO")
    c2.metric("Sex codings collapsed", f"{sexes} → 2")
    c3.metric("Values converted", f"{conv}", help="units and normalised strings")
    c4.metric("Duplicate visits removed", f"{dups}")

    st.markdown(
        "**The rule this pipeline is built on: nothing is silently fixed or dropped.** "
        "Every conversion, coercion, de-duplication and rejection writes a row to "
        "`data_issues` saying what happened, to which record, and why — so a researcher "
        "can always ask *what did you do to my data?* and get an answer per row. "
        "That table is the whole of tab 2."
    )

    with st.expander("The SQL that does the date and unit harmonisation"):
        st.code(
            """-- two date conventions, neither of which may throw
CREATE MACRO parse_date(s) AS
    COALESCE(try_strptime(trim(s), '%Y-%m-%d'),
             try_strptime(trim(s), '%d/%m/%Y'))::DATE;

-- unit conversion is generated from the data dictionary, not hand-written:
--   nfl        : pg/mL = 1.0, ng/L = 1.0     (same scale, different label)
--   creatinine : umol/L = 1.0, mg/dL = 88.4  (genuinely different scale)
SELECT try_cast(value AS DOUBLE) *
       CASE WHEN analyte = 'creatinine' AND unit = 'mg/dL' THEN 88.4
            ...
       END AS value""",
            language="sql",
        )

    st.subheader("Before and after")
    col_a, col_b = st.columns(2)
    with col_a:
        st.caption("Raw: creatinine, as reported")
        st.dataframe(
            q("""SELECT site, unit, count(*) n, round(median(try_cast(value AS DOUBLE)),2) median
                 FROM raw_labs WHERE lower(trim(analyte))='creatinine'
                 GROUP BY 1,2 ORDER BY 1"""),
            use_container_width=True, hide_index=True)
    with col_b:
        st.caption("Harmonised: creatinine, canonical unit")
        st.dataframe(
            q("""SELECT site, unit, count(*) n, round(median(value),2) median
                 FROM fact_lab WHERE analyte='creatinine' AND value IS NOT NULL
                 GROUP BY 1,2 ORDER BY 1"""),
            use_container_width=True, hide_index=True)

    st.divider()
    st.subheader("The data dictionary")
    st.write(
        "Types, canonical units, plausible ranges and provenance for every harmonised "
        "field. It is a Python object that the ingestion rules, the quality checks and "
        "this page are all generated from — so it cannot drift from the pipeline the "
        "way a dictionary kept in a spreadsheet does."
    )
    which = st.selectbox("Table", list(dd.TABLES))
    dict_df = pd.DataFrame(dd.as_rows(which))
    st.dataframe(dict_df, use_container_width=True, hide_index=True)
    st.download_button("Download dictionary (CSV)", dict_df.to_csv(index=False),
                       file_name=f"data_dictionary_{which}.csv", mime="text/csv")


# ================================================== 2 · DATA QUALITY

with tab_quality:
    quality.render(q, policy)


# ================================================== 3 · COHORT

with tab_cohort:
    cohort.render(q, policy, pseudonym_key)


# ================================================== 4 · TRAJECTORIES

with tab_traj:
    trajectories.render(q, policy, pseudonym_key)


# ================================================== 5 · EXPORT

with tab_export:
    export.render(q, policy, pseudonym_key, role)
