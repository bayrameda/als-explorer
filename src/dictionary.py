"""
The data dictionary.

This is the single declarative place where the meaning of every harmonised field
lives: its type, canonical unit, plausible range, and whether it is required.
The ingestion layer, the quality rules and the exported documentation are all
generated from THIS object -- so the dictionary cannot drift from the pipeline.

That is the central design point: in most research
pipelines the dictionary is a spreadsheet that goes stale the day after it is
written, because nothing executes it.
"""

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class Field:
    name: str
    dtype: str                      # text | integer | number | date | category
    description: str
    unit: Optional[str] = None      # canonical unit after harmonisation
    valid_min: Optional[float] = None
    valid_max: Optional[float] = None
    categories: tuple = ()
    required: bool = False
    source: str = ""                # which raw column(s) it comes from


PATIENT_FIELDS = [
    Field("patient_id", "text", "Pseudonymised patient identifier.",
          required=True, source="patients.patient_id"),
    Field("site", "category", "Recruiting centre.",
          categories=("DUBLIN", "CORK", "GALWAY"), required=True, source="patients.site"),
    Field("sex", "category", "Recorded sex. Harmonised to M/F from five source codings.",
          categories=("M", "F"), source="patients.sex"),
    Field("birth_year", "integer", "Year of birth. Year only — no finer granularity is "
          "needed for stratification and it lowers re-identification risk.",
          valid_min=1920, valid_max=2006, source="patients.birth_year"),
    Field("onset_date", "date", "Date of first reported symptom.",
          required=True, source="patients.onset_date"),
    Field("onset_site", "category", "Region of symptom onset.",
          categories=("limb", "bulbar", "respiratory"), source="patients.onset_site"),
    Field("diagnosis_date", "date", "Date of ALS diagnosis.", source="patients.diagnosis_date"),
    Field("diagnostic_delay_days", "integer",
          "Derived: diagnosis_date - onset_date. A quality signal as much as a clinical one.",
          valid_min=0, valid_max=3650, source="derived"),
    Field("age_at_onset", "integer",
          "Derived: year(onset_date) - birth_year. Accurate to ±1 year only, because "
          "birth_year is year-only — never present it as exact.",
          unit="years", source="derived"),
]

VISIT_FIELDS = [
    Field("visit_id", "text", "Visit identifier.", required=True, source="visits.visit_id"),
    Field("patient_id", "text", "Patient the visit belongs to.",
          required=True, source="visits.patient_id"),
    Field("visit_date", "date", "Date of clinic visit.", required=True, source="visits.visit_date"),
    Field("months_from_onset", "number",
          "Derived: months between onset_date and visit_date. The analysis clock — "
          "trajectories are aligned on this, not on calendar time or visit number.",
          unit="months", valid_min=0, valid_max=400, source="derived"),
    Field("alsfrs_bulbar", "integer", "ALSFRS-R bulbar subscore.",
          valid_min=0, valid_max=12, source="visits.alsfrs_bulbar"),
    Field("alsfrs_fine_gross_motor", "integer", "ALSFRS-R fine + gross motor subscore.",
          valid_min=0, valid_max=24, source="visits.alsfrs_fine_gross_motor"),
    Field("alsfrs_respiratory", "integer", "ALSFRS-R respiratory subscore.",
          valid_min=0, valid_max=12, source="visits.alsfrs_respiratory"),
    Field("alsfrs_total", "integer", "ALSFRS-R total (0-48). Should equal the sum of subscores.",
          valid_min=0, valid_max=48, source="visits.alsfrs_total"),
    Field("fvc_percent_predicted", "number", "Forced vital capacity, percent of predicted.",
          unit="%", valid_min=5, valid_max=150, source="visits.fvc_percent_predicted"),
    Field("weight_kg", "number", "Body weight.", unit="kg",
          valid_min=25, valid_max=200, source="visits.weight_kg"),
]

LAB_FIELDS = [
    Field("patient_id", "text", "Patient the result belongs to.", required=True,
          source="labs.patient_id"),
    Field("collection_date", "date", "Sample collection date.", required=True,
          source="labs.collection_date"),
    Field("analyte", "category", "Measured analyte, lower-cased.",
          categories=("nfl", "creatinine", "ck", "albumin"), source="labs.analyte"),
    Field("value", "number", "Result value, converted to the canonical unit.",
          source="labs.value + labs.unit"),
    Field("unit", "text", "Canonical unit for the analyte.", source="derived"),
]

# analyte -> (canonical unit, {source unit: multiplier})
UNIT_CONVERSIONS = {
    "nfl": ("pg/mL", {"pg/mL": 1.0, "ng/L": 1.0}),          # identical scale, different label
    "creatinine": ("umol/L", {"umol/L": 1.0, "mg/dL": 88.4}),  # genuinely different scale
    "ck": ("U/L", {"U/L": 1.0}),
    "albumin": ("g/L", {"g/L": 1.0}),
}

ANALYTE_RANGES = {            # plausible ranges in canonical units
    "nfl": (1.0, 2000.0),
    "creatinine": (10.0, 400.0),
    "ck": (10.0, 5000.0),
    "albumin": (10.0, 60.0),
}

SEX_MAP = {"m": "M", "male": "M", "f": "F", "female": "F"}

TABLES = {
    "dim_patient": PATIENT_FIELDS,
    "fact_visit": VISIT_FIELDS,
    "fact_lab": LAB_FIELDS,
}

# Mean Gregorian month. Converts day differences to the months_from_onset clock;
# declared here so ingest and the UI cannot use different month lengths.
DAYS_PER_MONTH = 30.44

# Minimum cell size before a count is shown. Below this the UI reports "<5".
MIN_CELL_SIZE = 5


def as_rows(table: str):
    """Dictionary rendered as rows, for display and for export alongside data."""
    out = []
    for f in TABLES[table]:
        rng = ""
        if f.valid_min is not None or f.valid_max is not None:
            rng = f"{f.valid_min} – {f.valid_max}"
        elif f.categories:
            rng = ", ".join(f.categories)
        out.append(
            {
                "field": f.name,
                "type": f.dtype,
                "unit": f.unit or "",
                "valid values": rng,
                "required": "yes" if f.required else "",
                "source": f.source,
                "description": f.description,
            }
        )
    return out
