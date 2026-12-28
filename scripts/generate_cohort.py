"""
Synthetic ALS cohort generator.

Produces a small multi-site, multi-table longitudinal cohort that LOOKS like a real
registry extract -- including the defects you would actually have to deal with.
Nothing here is real patient data.

Tables
------
patients.csv  one row per patient      (demographics, onset, diagnosis)
visits.csv    one row per clinic visit (ALSFRS-R subscores + total, FVC, weight)
labs.csv      one row per assay result (long format: analyte/value/unit)

Deliberate defects (each one exercises a pipeline rule)
-------------------------------------------------------
D1  site CORK writes dates as DD/MM/YYYY strings; others use ISO.
D2  NfL reported in pg/mL at two sites, ng/L at the third (same magnitude, different label)
      and one site reports creatinine in mg/dL vs umol/L elsewhere (different magnitude).
D3  sex coded inconsistently: M / Male / m / F / Female.
D4  ~14% of FVC values missing; a handful of impossible ones (999, 0).
D5  duplicate visit rows (same patient, same date, re-entered).
D6  a few visits dated BEFORE symptom onset.
D7  ALSFRS-R subscores that do not sum to the recorded total.
D8  two patients with no visits at all; one patient with no labs.
D9  trailing whitespace and mixed case in free-text-ish columns.
"""

import csv
import random
from datetime import date, timedelta
from pathlib import Path

RNG = random.Random(20261022)

OUT = Path(__file__).resolve().parent.parent / "data" / "raw"

SITES = ["DUBLIN", "CORK", "GALWAY"]
ONSET_SITES = ["limb", "bulbar", "limb", "limb", "bulbar", "respiratory"]

N_PATIENTS = 120


def iso(d: date) -> str:
    return d.isoformat()


def site_date(d: date, site: str) -> str:
    """D1: CORK exports day-first strings."""
    return d.strftime("%d/%m/%Y") if site == "CORK" else iso(d)


def make_patients():
    rows = []
    for i in range(1, N_PATIENTS + 1):
        site = RNG.choice(SITES)
        onset = date(2019, 1, 1) + timedelta(days=RNG.randint(0, 1600))
        # diagnostic delay: median ~11 months, long right tail
        dx = onset + timedelta(days=int(RNG.lognormvariate(5.6, 0.6)))
        sex = RNG.choice(["M", "Male", "m"] if RNG.random() < 0.5 else ["F", "Female"])
        rows.append(
            {
                "patient_id": f"P{i:04d}",
                "site": site if RNG.random() > 0.05 else f" {site.title()} ",  # D9
                "sex": sex,  # D3
                "birth_year": RNG.randint(1944, 1986),
                "onset_date": site_date(onset, site),
                "onset_site": RNG.choice(ONSET_SITES),
                "diagnosis_date": site_date(dx, site),
                "riluzole": RNG.choice(["Y", "N", "Y", "Y", ""]),
                "_onset_obj": onset,  # internal, stripped before writing
                "_dx_obj": dx,
                "_site": site,
            }
        )
    return rows


def make_visits(patients):
    rows = []
    no_visits = {p["patient_id"] for p in RNG.sample(patients, 2)}  # D8
    for p in patients:
        if p["patient_id"] in no_visits:
            continue
        site = p["_site"]
        # progression: ALSFRS-R starts 40-48, declines ~0.7-1.3 pts/month
        start = RNG.uniform(38, 48)
        slope = RNG.uniform(-1.4, -0.4)
        fvc0 = RNG.uniform(70, 110)
        weight0 = RNG.uniform(55, 95)
        n_visits = RNG.randint(2, 9)
        visit_date = p["_dx_obj"] + timedelta(days=RNG.randint(5, 90))
        for v in range(n_visits):
            months = (visit_date - p["_dx_obj"]).days / 30.44
            total = max(0, round(start + slope * months + RNG.gauss(0, 1.5)))
            # split total into the three ALSFRS-R domains
            b = max(0, min(12, round(total * 0.25 + RNG.gauss(0, 1))))
            f = max(0, min(24, round(total * 0.5 + RNG.gauss(0, 1))))
            r = max(0, min(12, total - b - f))
            if RNG.random() < 0.07:  # D7 subscores do not reconcile
                f = max(0, f - RNG.randint(2, 4))

            fvc = fvc0 + slope * 2.2 * months + RNG.gauss(0, 4)
            fvc_out = f"{fvc:.1f}"
            if RNG.random() < 0.14:  # D4 missing
                fvc_out = ""
            elif RNG.random() < 0.02:  # D4 impossible
                fvc_out = RNG.choice(["999", "0", "-1"])

            row = {
                "visit_id": f"V{len(rows) + 1:05d}",
                "patient_id": p["patient_id"],
                "visit_date": site_date(visit_date, site),
                "alsfrs_bulbar": b,
                "alsfrs_fine_gross_motor": f,
                "alsfrs_respiratory": r,
                "alsfrs_total": total,
                "fvc_percent_predicted": fvc_out,
                "weight_kg": f"{weight0 - 0.35 * months + RNG.gauss(0, 0.8):.1f}",
            }
            rows.append(row)
            if RNG.random() < 0.03:  # D5 duplicate re-entry
                dup = dict(row)
                dup["visit_id"] = f"V{len(rows) + 1:05d}"
                rows.append(dup)
            visit_date += timedelta(days=RNG.randint(60, 200))

        if RNG.random() < 0.04:  # D6 visit before onset
            bad = p["_onset_obj"] - timedelta(days=RNG.randint(10, 120))
            rows.append(
                {
                    "visit_id": f"V{len(rows) + 1:05d}",
                    "patient_id": p["patient_id"],
                    "visit_date": site_date(bad, site),
                    "alsfrs_bulbar": 12,
                    "alsfrs_fine_gross_motor": 24,
                    "alsfrs_respiratory": 12,
                    "alsfrs_total": 48,
                    "fvc_percent_predicted": f"{RNG.uniform(95, 115):.1f}",
                    "weight_kg": f"{weight0:.1f}",
                }
            )
    return rows


ANALYTES = {
    # analyte: (mean, sd, unit by site)
    "NfL": (85, 35, {"DUBLIN": "pg/mL", "CORK": "ng/L", "GALWAY": "pg/mL"}),  # D2 same scale
    "creatinine": (
        70,
        18,
        {"DUBLIN": "umol/L", "CORK": "umol/L", "GALWAY": "mg/dL"},  # D2 different scale
    ),
    "CK": (220, 120, {s: "U/L" for s in SITES}),
    "albumin": (42, 4, {s: "g/L" for s in SITES}),
}


def make_labs(patients, visits):
    by_patient = {}
    for v in visits:
        by_patient.setdefault(v["patient_id"], []).append(v)
    rows = []
    no_labs = RNG.choice(patients)["patient_id"]  # D8
    for p in patients:
        if p["patient_id"] == no_labs:
            continue
        site = p["_site"]
        for v in by_patient.get(p["patient_id"], []):
            for analyte, (mu, sd, units) in ANALYTES.items():
                if RNG.random() < 0.25:
                    continue
                value = max(0.1, RNG.gauss(mu, sd))
                unit = units[site]
                if analyte == "creatinine" and unit == "mg/dL":
                    value = value / 88.4  # genuinely different scale
                rows.append(
                    {
                        "patient_id": p["patient_id"],
                        "collection_date": v["visit_date"],
                        "analyte": analyte if RNG.random() > 0.05 else analyte.upper(),  # D9
                        "value": f"{value:.3f}" if unit == "mg/dL" else f"{value:.1f}",
                        "unit": unit,
                        "site": site,
                    }
                )
    return rows


def write(path: Path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"{path.name:14s} {len(rows):5d} rows")


def main():
    patients = make_patients()
    visits = make_visits(patients)
    labs = make_labs(patients, visits)

    write(
        OUT / "patients.csv",
        patients,
        ["patient_id", "site", "sex", "birth_year", "onset_date", "onset_site",
         "diagnosis_date", "riluzole"],
    )
    write(
        OUT / "visits.csv",
        visits,
        ["visit_id", "patient_id", "visit_date", "alsfrs_bulbar",
         "alsfrs_fine_gross_motor", "alsfrs_respiratory", "alsfrs_total",
         "fvc_percent_predicted", "weight_kg"],
    )
    write(
        OUT / "labs.csv",
        labs,
        ["patient_id", "collection_date", "analyte", "value", "unit", "site"],
    )
    print(f"\nwritten to {OUT}")


if __name__ == "__main__":
    main()
