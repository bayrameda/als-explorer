"""
Screen 3 · Cohort — define a cohort by filters; see who is in it and how it was built.

The definition (filters -> SQL) lives in cohort_query.py; this module only
renders it, so nothing here can change what the cohort is.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

import dictionary as dd
from cohort_query import (AGE_LABEL, attrition, CATEGORIES, CATEGORY_FILTERS, LAB_MEASURES,
                          VISIT_MEASURES, CohortFilters, bounds, cohort_sql,
                          filters_from_state, pre_onset_excluded, sql_for_display,
                          steps)
from governance import Policy


# ----------------------------------------------------------------- filters

def _filter_widgets(limits: dict) -> None:
    cols = st.columns(3)
    for col, (field, key, _param) in zip(cols, CATEGORY_FILTERS):
        col.multiselect(field.replace("_", " "), CATEGORIES[field],
                        default=CATEGORIES[field], key=key)
    c1, c2, c3, c4 = st.columns([1, 1, 1, 1.4])
    c1.slider(AGE_LABEL, *limits["age"], value=limits["age"], key="cohort_age")
    c2.slider("diagnostic delay (months)", *limits["delay"], value=limits["delay"],
              key="cohort_delay")
    c3.slider("minimum usable visits", 0, limits["max_visits"], 0, key="cohort_min_visits",
              help="Visits flagged as before symptom onset do not count.")
    c4.multiselect("required measures present", VISIT_MEASURES + LAB_MEASURES,
                   key="cohort_measures",
                   help="At least one non-missing value for the patient.")


# ----------------------------------------------------------------- screen

def render(q, policy: Policy, pseudonym_key: bytes) -> None:
    st.subheader("Define the cohort")
    limits = bounds(q)
    _filter_widgets(limits)
    filters = filters_from_state(st.session_state, limits)
    sql, params = cohort_sql(filters)
    members = q(sql, params)

    _tiles(q, members, policy)
    _attrition(q, filters, policy)

    n = len(members)
    if n == 0:
        st.info("No patients match this filter set.")
    elif policy.must_suppress(n):
        # A table of 3 rows says "3" however carefully the tile hides it, and a
        # composition table's shares do the same.
        st.info(f"Fewer than {dd.MIN_CELL_SIZE} patients match. Composition and "
                "patient-level rows are withheld for the Researcher role, because "
                "they would reveal the count.")
    else:
        _composition(members, policy)
        st.subheader("Members")
        _members_table(members, policy, pseudonym_key)

    with st.expander("The SQL for the current filter set"):
        st.code(sql_for_display(sql, params), language="sql")
        if policy.pseudonymise_ids:
            st.caption("For the Researcher role, patient_id is replaced by a session "
                       "pseudonym after the query runs; the SQL is unchanged.")


def _tiles(q, members: pd.DataFrame, policy: Policy) -> None:
    n = len(members)
    n_flagged = pre_onset_excluded(q, members.patient_id)

    t1, t2, t3, t4, t5 = st.columns(5)
    t1.metric("Patients", policy.show_count(n))
    t2.metric("Usable visits", policy.show_count(int(members.n_visits.sum())))
    t2.caption(f"{policy.show_count(n_flagged)} pre-onset visits excluded")
    hide = policy.must_suppress(n) or n == 0
    t3.metric(f"Median {AGE_LABEL}", "—" if hide else f"{members.age_at_onset.median():.0f}")
    t4.metric("Median diagnostic delay",
              "—" if hide else
              f"{members.diagnostic_delay_days.median() / dd.DAYS_PER_MONTH:.1f} mo")
    t5.metric("Median follow-up",
              "—" if hide else f"{members.follow_up_months.median():.1f} mo")


def _attrition(q, filters: CohortFilters, policy: Policy) -> None:
    active = steps(filters)
    if not active:
        return
    st.subheader("How the cohort was reached")
    rows = attrition(q, filters)
    table = policy.suppress(pd.DataFrame(rows), ["patients remaining", "removed"])
    table["of which: value missing"] = [
        "" if r["of which: value missing"] is None else policy.show_count(r["of which: value missing"])
        for r in rows]
    st.dataframe(table, use_container_width=True, hide_index=True)
    st.caption("Filters are applied in the order shown (site, sex, onset site, age, delay, "
               "visits, measures). The patients removed at each step depend on that order; "
               "the final cohort does not. \"Value missing\" is blank where the filter is "
               "itself about presence or count, since there every removal is by definition.")


def _composition(members: pd.DataFrame, policy: Policy) -> None:
    st.subheader("Composition")
    n = len(members)
    age_lo = (members.age_at_onset // 10 * 10)
    dims = {
        "site": (members.site, CATEGORIES["site"]),
        "sex": (members.sex, CATEGORIES["sex"]),
        "onset site": (members.onset_site, CATEGORIES["onset_site"]),
        AGE_LABEL: (age_lo.map(lambda a: f"{a:.0f}–{a + 9:.0f}", na_action="ignore"), None),
        "usable visits": (pd.cut(members.n_visits, [-1, 0, 2, 4, 6, 8, 1000],
                                 labels=["0", "1–2", "3–4", "5–6", "7–8", "9+"]).astype(str),
                          ["0", "1–2", "3–4", "5–6", "7–8", "9+"]),
    }
    cols = st.columns(len(dims))
    for col, (name, (values, order)) in zip(cols, dims.items()):
        counts = values.fillna("(missing)").value_counts()
        # Dictionary categories are listed even at zero, so an empty group is
        # visibly empty rather than silently absent.
        index = (order or sorted(counts.index)) + \
            [v for v in counts.index if order and v not in order]
        t = counts.reindex(index, fill_value=0).rename_axis(name).reset_index(name="n")
        # A share next to a known N gives the count back, so it is blanked too.
        t["share"] = (100 * t.n / n).where(~t.n.map(policy.must_suppress))
        col.dataframe(policy.suppress(t, ["n"]), use_container_width=True, hide_index=True,
                      column_config={"share": st.column_config.ProgressColumn(
                          "share", format="%.0f%%", min_value=0, max_value=100)})


def _members_table(members: pd.DataFrame, policy: Policy, key: bytes) -> None:
    shown = members.assign(
        patient_id=members.patient_id.map(lambda p: policy.display_id(p, key)),
        diagnostic_delay_days=(members.diagnostic_delay_days / dd.DAYS_PER_MONTH).round(1),
        follow_up_months=members.follow_up_months.round(1),
    ).rename(columns={"patient_id": "pseudonym" if policy.pseudonymise_ids else "patient_id",
                      "age_at_onset": AGE_LABEL,
                      "diagnostic_delay_days": "diagnostic delay (months)",
                      "follow_up_months": "follow-up (months)",
                      "n_visits": "usable visits"})
    if policy.pseudonymise_ids:
        # Sorting by source ID would leak its order (and with it, recruitment order).
        shown = shown.sort_values(shown.columns[0])
    st.dataframe(shown, use_container_width=True, hide_index=True)
