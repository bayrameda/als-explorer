# ALS Cohort & Biomarker Explorer

A research-facing front end over a messy, multi-site longitudinal ALS cohort.
The data is **synthetic**, so there is no licence or confidentiality question in
sharing it, but the defects in it are the real ones.

## Run it

Requires Python 3.9+.

```bash
cd als-explorer
python3 -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python scripts/generate_cohort.py     # writes data/raw/*.csv
python src/ingest.py                  # builds data/cohort.duckdb
streamlit run src/app.py              # opens http://localhost:8501
```

The app rebuilds the database itself if `data/cohort.duckdb` is missing, so after
the first `pip install` the only command you actually need is the last one.

Everything runs locally. No network, no API keys, no external services.

## What it does

| Screen | Purpose |
|---|---|
| 1 · Ingest & harmonise | Raw site exports → typed, canonical-unit tables, against an executable data dictionary |
| 2 · Data quality | Every judgement the pipeline made, per record, with a reason |
| 3 · Cohort | Build a cohort by filter; small-cell suppression and pseudonymised IDs |
| 4 · Trajectories | ALSFRS-R / FVC / biomarker trajectories aligned on time from onset |
| 5 · Export | Analysis-ready extract + provenance manifest + audit entry |

## The one design rule

**Nothing is silently fixed or dropped.** Every conversion, coercion,
de-duplication and rejection writes a row to `data_issues` recording the record,
the field, the rule, the severity and the action taken. Screen 2 is a view over
that table. A researcher can always ask "what did you do to my data?" and get a
per-row answer.

## Layout

```
scripts/generate_cohort.py   synthetic cohort generator (the defects are deliberate)
src/dictionary.py            the data dictionary — types, units, ranges, categories
src/ingest.py                raw CSV → DuckDB → harmonised tables + data_issues
src/app.py                   Streamlit UI
data/raw/*.csv               generated input
data/cohort.duckdb           built database (regenerable; safe to delete)
```

## The defects in the synthetic data

| Defect | Scale |
|---|---|
| `sex` coded five ways (M / Male / m / F / Female) | all patients |
| `site` with stray whitespace and mixed case | 7 rows |
| CORK exports dates DD/MM/YYYY, others ISO | 32 patients |
| NfL in pg/mL vs ng/L (same scale, different label) | 142 results |
| creatinine in µmol/L vs mg/dL (88.4× apart) | 161 results |
| FVC missing | 106 visits |
| FVC impossible (999 / 0 / −1) | 13 visits |
| duplicate re-entered visits | 27 rows |
| ALSFRS-R subscores not summing to total | 83 visits |
| visits dated before symptom onset | 5 visits |
| patients with no visits / no labs | 2 / 3 |
