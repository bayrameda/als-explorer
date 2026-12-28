"""
Screen 4 · Trajectories — how the current Screen 3 cohort changes over disease time.

The cohort is rebuilt from the same filter state and the same SQL builder as
Screen 3, so the patients plotted here are exactly the patients counted there.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import dictionary as dd
from cohort_query import (USABLE_VISIT_SQL, bounds, cohort_sql, filters_from_state,
                          pre_onset_excluded)
from governance import Policy

VISIT_MEASURES = {"ALSFRS-R total": "alsfrs_total",
                  "FVC % predicted": "fvc_percent_predicted"}
ONSET_COLOURS = {"limb": "#2a78d6", "bulbar": "#eb6834", "respiratory": "#1baf7a"}
BIN_MONTHS = 3      # width of the bins the median line is computed over

WHY_ONSET = (
    "**Why months from onset.** ALS is a progressive disease, so the question is "
    "*how far into the disease* a measurement was taken. Patients reach the clinic "
    "at very different points: diagnostic delay alone varies by years. On calendar "
    "time, a patient recruited in 2019 and one recruited in 2022 sit at different "
    "x-positions for reasons that have nothing to do with their disease. On visit "
    "number, a third visit can be 6 months or 3 years in. Aligning on time since "
    "symptom onset puts everyone on the same disease clock, so lines and slopes "
    "can be compared."
)


def _trajectory_sql(cohort: str, measure: str, is_lab: bool) -> str:
    # `measure` is only ever a key of VISIT_MEASURES or dd.UNIT_CONVERSIONS, never user text.
    if is_lab:
        return f"""\
WITH cohort AS (
{cohort}
)
SELECT c.patient_id, c.onset_site,
       date_diff('day', p.onset_date, l.collection_date) / {dd.DAYS_PER_MONTH} AS months,
       l.value
FROM fact_lab l
JOIN cohort c USING (patient_id)
JOIN dim_patient p USING (patient_id)
WHERE l.analyte = '{measure}' AND l.value IS NOT NULL
ORDER BY c.patient_id, months"""
    return f"""\
WITH cohort AS (
{cohort}
),
usable_visit AS (
{USABLE_VISIT_SQL}
)
SELECT c.patient_id, c.onset_site, u.months_from_onset AS months, u.{measure} AS value
FROM usable_visit u
JOIN cohort c USING (patient_id)
WHERE u.{measure} IS NOT NULL
ORDER BY c.patient_id, months"""


def _binned_median(df: pd.DataFrame) -> pd.DataFrame:
    # A bin's median is drawn only when at least MIN_CELL_SIZE patients contribute.
    # Below that it is one or two people's values, which is both noise and, for
    # a Researcher, a disguised individual trajectory. Applies to every role.
    b = df.assign(bin=(df.months // BIN_MONTHS) * BIN_MONTHS + BIN_MONTHS / 2)
    agg = b.groupby("bin").agg(median=("value", "median"), patients=("patient_id", "nunique"))
    return agg[agg.patients >= dd.MIN_CELL_SIZE].reset_index()


def render(q, policy: Policy, pseudonym_key: bytes) -> None:
    st.subheader("Trajectories for the current cohort")
    st.markdown(WHY_ONSET)

    c1, c2 = st.columns([2, 1])
    choice = c1.radio("measure", [*VISIT_MEASURES, "Lab analyte"], horizontal=True,
                      key="traj_measure")
    is_lab = choice == "Lab analyte"
    if is_lab:
        analyte = c2.selectbox("analyte", list(dd.UNIT_CONVERSIONS), key="traj_analyte")
        measure, y_title = analyte, f"{analyte} ({dd.UNIT_CONVERSIONS[analyte][0]})"
    else:
        measure, y_title = VISIT_MEASURES[choice], choice

    sql, params = cohort_sql(filters_from_state(st.session_state, bounds(q)))
    members = q(sql, params)
    n = len(members)
    if n == 0:
        st.info("No patients in the current cohort. Adjust the filters on the Cohort tab.")
        return
    if policy.must_suppress(n):
        st.info(f"The current cohort has fewer than {dd.MIN_CELL_SIZE} patients. Individual "
                "trajectory lines identify people, so the plot is withheld for the "
                "Researcher role.")
        return

    data = q(_trajectory_sql(sql, measure, is_lab), params)
    notes = [f"{policy.show_count(pre_onset_excluded(q, members.patient_id))} visits flagged "
             "as before symptom onset are excluded (see Data quality)."]
    if is_lab:
        # Lab dates are not flagged by the pipeline the way visit dates are, so
        # samples before onset are excluded here, and counted here.
        early = data.months < 0
        notes.append(f"{policy.show_count(int(early.sum()))} {analyte} samples dated before "
                     "symptom onset are excluded.")
        data = data[~early]
    notes.append(f"Plotting {len(data):,} measurements from "
                 f"{policy.show_count(data.patient_id.nunique())} of "
                 f"{policy.show_count(n)} patients; missing values are not drawn.")
    st.caption(" ".join(notes))

    st.plotly_chart(_spaghetti(data, policy, pseudonym_key, y_title), use_container_width=True)
    _by_onset_site(data, policy, y_title)


def _spaghetti(data: pd.DataFrame, policy: Policy, key: bytes, y_title: str) -> go.Figure:
    # One trace with gaps between patients, not one trace per patient: a few
    # hundred traces makes Plotly slow and the legend useless. Plain SVG, not
    # scattergl: at this size WebGL buys nothing, and a meeting-room browser
    # without it would show an error box instead of the plot.
    gap = pd.DataFrame({"patient_id": [None], "months": [np.nan], "value": [np.nan]})
    parts = []
    for _pid, g in data.groupby("patient_id", sort=False):
        parts += [g[["patient_id", "months", "value"]], gap]
    lines = pd.concat(parts, ignore_index=True)
    ids = lines.patient_id.map(lambda p: policy.display_id(p, key) if p else "")

    med = _binned_median(data)
    fig = go.Figure()
    fig.add_scatter(x=lines.months, y=lines.value, mode="lines", name="one patient",
                      line=dict(color="#898781", width=1), opacity=0.35,
                      customdata=ids, connectgaps=False,
                      hovertemplate="%{customdata}<br>%{x:.1f} months: %{y}<extra></extra>")
    fig.add_scatter(x=med.bin, y=med["median"], mode="lines", name="cohort median",
                    line=dict(color="#2a78d6", width=3), customdata=med.patients,
                    hovertemplate="median %{y:.1f} at ~%{x:.0f} months "
                                  "(%{customdata} patients)<extra></extra>")
    fig.update_layout(height=420, margin=dict(t=10), xaxis_title="months from symptom onset",
                      yaxis_title=y_title, legend=dict(orientation="h", y=1.08))
    return fig


def _by_onset_site(data: pd.DataFrame, policy: Policy, y_title: str) -> None:
    st.subheader("By onset site")
    fig, withheld, shown = go.Figure(), [], []
    for site, colour in ONSET_COLOURS.items():
        sub = data[data.onset_site == site]
        k = sub.patient_id.nunique()
        if k == 0:
            continue
        if policy.must_suppress(k):
            withheld.append(site)
            continue
        med = _binned_median(sub)
        shown.append(f"{site} ({k})")
        fig.add_scatter(x=med.bin, y=med["median"], mode="lines+markers",
                        name=f"{site} (n={k})", line=dict(color=colour, width=2),
                        marker=dict(size=8), customdata=med.patients,
                        hovertemplate=f"{site}: median %{{y:.1f}} at ~%{{x:.0f}} months "
                                      "(%{customdata} patients)<extra></extra>")
    if shown:
        fig.update_layout(height=380, margin=dict(t=10), xaxis_title="months from symptom onset",
                          yaxis_title=f"median {y_title}", legend=dict(orientation="h", y=1.1))
        st.plotly_chart(fig, use_container_width=True)
    st.caption(f"Medians over {BIN_MONTHS}-month bins, drawn only where at least "
               f"{dd.MIN_CELL_SIZE} patients contribute; n is patients in the subgroup."
               + (f" Withheld for the Researcher role (fewer than {dd.MIN_CELL_SIZE} "
                  f"patients): {', '.join(withheld)}." if withheld else ""))
