"""
Screen 2 · Data quality — a view over data_issues, nothing more.

Every number here comes from rows the pipeline wrote at build time. This screen
recomputes no quality rules itself, so it cannot disagree with what ingest.py
actually did.
"""

from __future__ import annotations

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

import dictionary as dd
from governance import Policy

SEVERITY_COLOURS = {"error": "#d03b3b", "warning": "#fab219", "info": "#898781"}
# The two kinds of missing get their own hue everywhere on this screen: blue is
# the site's gap, orange is ours. Mixing them up overstates how incomplete the
# source data is, and hides how much the pipeline itself removed.
SOURCE_BLUE, PIPELINE_ORANGE, PRESENT_GREY = "#2a78d6", "#eb6834", "#e1e0d9"

# Advice per rule class. Kept with the UI, not in the dictionary: the
# dictionary defines what a field is; this is what a person does about a defect.
RULE_GUIDANCE = {
    "out_of_range": "Query the site for the source value. If the source stands, the "
                    "range in the dictionary is wrong — widen it there, not here.",
    "visit_before_onset": "Check the onset date before the visit date: one wrong onset "
                          "date moves every visit for that patient on the analysis clock.",
    "diagnosis_before_onset": "Confirm both dates with the site; usually the onset date "
                              "is the one that was mis-keyed.",
    "duplicate_visit": "Confirm with the site that it is a re-entry, then get the export "
                       "fixed so it stops recurring.",
    "subscore_mismatch": "Ask the site whether the subscores or the total are right. "
                         "Until resolved, analyses of the total carry this uncertainty.",
    "required_missing": "Establish whether the test was not done (often informative — the "
                        "patient could not perform it) or done and not entered.",
    "no_follow_up": "Find out whether the patient withdrew, died or is followed elsewhere — "
                    "each changes how they count in a time-to-event analysis.",
    "unmappable_code": "If the coding is legitimate, add it to SEX_MAP in the dictionary; "
                       "otherwise query the site.",
    "unit_converted": "Nothing per record. Confirm once per site that the reported unit "
                      "is what the analyser actually produces.",
    "string_normalised": "Nothing per record. Ask the site to fix its export template.",
}

ISSUES_BY_SITE_SQL = """\
SELECT i.rule_class,
       i.severity,
       coalesce(p.site, '(unmatched)') AS site,   -- shown, not dropped
       count(*)                        AS n
FROM data_issues i
LEFT JOIN dim_patient p USING (patient_id)
GROUP BY ALL"""

# Fields come from the dictionary, so a new visit measure appears here unasked.
MEASURES = [f.name for f in dd.VISIT_FIELDS if not f.required]
_NULL_FLAGS = (",\n" + " " * 20).join(f"{m} IS NULL AS {m}" for m in MEASURES)
MISSINGNESS_SQL = f"""\
WITH visit AS (
    SELECT *, row_number() OVER (PARTITION BY patient_id ORDER BY visit_date) AS visit_no
    FROM fact_visit
),
cell AS (
    UNPIVOT (SELECT visit_id, visit_no,
                    {_NULL_FLAGS}
             FROM visit)
    ON {", ".join(MEASURES)}
    INTO NAME field VALUE is_null
),
nulled AS (   -- the pipeline's own deletions, as logged at build time
    SELECT DISTINCT record_id AS visit_id, field
    FROM data_issues
    WHERE table_name = 'fact_visit' AND action = 'nulled'
)
SELECT c.field,
       c.visit_no,
       count(*)                                                    AS visits,
       count(*) FILTER (WHERE c.is_null AND n.visit_id IS NULL)    AS missing_at_source,
       count(*) FILTER (WHERE n.visit_id IS NOT NULL)              AS nulled_by_pipeline
FROM cell c
LEFT JOIN nulled n USING (visit_id, field)
GROUP BY ALL
ORDER BY c.field, c.visit_no"""

RECORDS_SQL = """\
SELECT i.severity, i.rule_class, i.table_name, i.record_id, i.patient_id,
       coalesce(p.site, '(unmatched)') AS site,
       i.field, i.action, i.rule, i.detail
FROM data_issues i
LEFT JOIN dim_patient p USING (patient_id)
ORDER BY CASE i.severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,
         i.rule_class, i.patient_id"""


def render(q, policy: Policy) -> None:
    by_site = q(ISSUES_BY_SITE_SQL)
    _severity_tiles(by_site, policy)
    _breakdown(by_site, policy)
    _missingness(q(MISSINGNESS_SQL), policy)
    _records(q, policy)

    with st.expander("The SQL behind this screen"):
        sql = ("-- issue counts by rule class and site\n" + ISSUES_BY_SITE_SQL
               + ";\n\n-- missingness per field per visit, split by cause\n" + MISSINGNESS_SQL)
        if policy.record_level:
            sql += ";\n\n-- record-level table\n" + RECORDS_SQL
        st.code(sql, language="sql")


def _severity_tiles(by_site: pd.DataFrame, policy: Policy) -> None:
    st.subheader("Every judgement the pipeline made")
    sev = by_site.groupby("severity").n.sum()
    for col, (name, meaning) in zip(st.columns(3), [
            ("error", "value rejected, or a logical impossibility"),
            ("warning", "kept, but a person should look"),
            ("info", "lossless automatic conversion")]):
        col.metric(name.capitalize(), policy.show_count(int(sev.get(name, 0))), help=meaning)


def _breakdown(by_site: pd.DataFrame, policy: Policy) -> None:
    st.subheader("Where the issues are")
    per_class = (by_site.groupby(["rule_class", "severity"], as_index=False).n.sum()
                 .sort_values("n"))
    # A suppressed bar is drawn with zero length and labelled "<5": its height
    # would give away the number the label is hiding.
    hidden = per_class.n.map(policy.must_suppress)
    fig = px.bar(per_class.assign(n_plot=per_class.n.mask(hidden, 0),
                                  label=per_class.n.map(policy.show_count)),
                 x="n_plot", y="rule_class", color="severity", orientation="h",
                 text="label", color_discrete_map=SEVERITY_COLOURS,
                 labels={"n_plot": "issue rows", "rule_class": ""},
                 hover_data={"n_plot": False, "label": True})
    fig.update_traces(textposition="outside", marker_cornerradius=4, cliponaxis=False)
    fig.update_yaxes(categoryorder="array", categoryarray=per_class.rule_class, automargin=True)
    fig.update_layout(height=340, margin=dict(r=40, t=10),
                      legend=dict(orientation="h", y=1.08, title=None))

    col_a, col_b = st.columns([3, 2])
    col_a.plotly_chart(fig, use_container_width=True)
    with col_b:
        st.caption("Issue rows by rule class and site (joined through patient_id)")
        grid = by_site.pivot_table(index="rule_class", columns="site", values="n",
                                   aggfunc="sum", fill_value=0).reset_index()
        sites = [c for c in grid.columns if c != "rule_class"]
        st.dataframe(policy.suppress(grid, sites), use_container_width=True, hide_index=True)
        if policy.suppress_small_cells:
            st.caption(
                f"<{dd.MIN_CELL_SIZE} values may be recoverable by subtracting the visible "
                "classes from the severity totals. A production version needs complementary "
                "suppression on the margins as well."
            )

    with st.expander("What a data manager would do next, per rule class"):
        notes = per_class.sort_values("n", ascending=False).assign(
            n=lambda d: d.n.map(policy.show_count),
            next_step=lambda d: d.rule_class.map(RULE_GUIDANCE)
                                 .fillna("— no guidance written for this rule class yet"))
        st.dataframe(notes, use_container_width=True, hide_index=True, column_config={
            "n": "issue rows",
            "next_step": st.column_config.TextColumn("what to do next", width="large")})


def _missingness(miss: pd.DataFrame, policy: Policy) -> None:
    st.subheader("Missing at source, or removed by us?")
    st.markdown(
        "An empty cell is either :blue[**missing at source**] — the site never recorded "
        "it — or :orange[**nulled by the pipeline**] — a value arrived and a quality rule "
        "removed it. They call for different responses, so they are never added together."
    )
    totals = miss.groupby("field", as_index=False)[
        ["visits", "missing_at_source", "nulled_by_pipeline"]].sum()
    totals["present"] = totals.visits - totals.missing_at_source - totals.nulled_by_pipeline
    bars = go.Figure()
    for colname, label, colour in [("missing_at_source", "missing at source", SOURCE_BLUE),
                                   ("nulled_by_pipeline", "nulled by pipeline", PIPELINE_ORANGE),
                                   ("present", "present", PRESENT_GREY)]:
        bars.add_bar(y=totals.field, x=100 * totals[colname] / totals.visits,
                     name=label, orientation="h", marker_color=colour,
                     customdata=totals[colname].map(policy.show_count),
                     hovertemplate="%{y}: %{customdata} visits<extra>" + label + "</extra>")
    bars.update_layout(barmode="stack", height=300, margin=dict(t=10),
                       xaxis_title="% of visits",
                       legend=dict(orientation="h", y=1.15, traceorder="normal"))
    bars.update_yaxes(automargin=True)
    st.plotly_chart(bars, use_container_width=True)

    heat = make_subplots(rows=1, cols=2, shared_yaxes=True, horizontal_spacing=0.04,
                         subplot_titles=("Missing at source", "Nulled by the pipeline"))
    denom = miss.pivot(index="field", columns="visit_no", values="visits")
    # One scale for both panels, set by the data rather than 0-100, so the two
    # causes are compared like for like and a 15% gap is not washed out.
    zmax = 100 * (miss[["missing_at_source", "nulled_by_pipeline"]].max(axis=1)
                  / miss.visits).max()
    for i, (colname, colour) in enumerate([("missing_at_source", SOURCE_BLUE),
                                           ("nulled_by_pipeline", PIPELINE_ORANGE)], start=1):
        grid = miss.pivot(index="field", columns="visit_no", values=colname)
        shown = ~grid.map(policy.must_suppress)
        heat.add_heatmap(
            z=(100 * grid / denom).where(shown).values, x=grid.columns, y=grid.index,
            text=grid.map(lambda n: policy.show_count(n) if n else "").values,
            customdata=grid.map(policy.show_count).values, texttemplate="%{text}",
            colorscale=[[0, "#fcfcfb"], [1, colour]], zmin=0, zmax=zmax, showscale=False,
            hovertemplate="%{y}, visit %{x}: %{customdata} visits<extra></extra>",
            row=1, col=i)
    heat.update_xaxes(title_text="visit number", dtick=1)
    heat.update_yaxes(automargin=True)
    heat.update_layout(height=360, margin=dict(t=30))
    st.plotly_chart(heat, use_container_width=True)
    st.caption(
        "Cells show visit counts (blank = none); shade is % of visits at that visit number, "
        "on one scale for both panels. Visit number "
        "conflates patients with different follow-up lengths: later columns hold only the "
        "patients who kept attending, who differ systematically from those who did not — "
        "so a column can look complete because the sickest patients have left it."
    )


def _records(q, policy: Policy) -> None:
    st.subheader("Record level")
    if not policy.record_level:
        st.info("Record-level issue detail is available to the Data manager role. "
                "Researchers see the aggregates above, with counts below "
                f"{dd.MIN_CELL_SIZE} shown as <{dd.MIN_CELL_SIZE}.")
        return

    records = q(RECORDS_SQL)
    *filter_cols, search_col = st.columns([1, 1, 1.4, 1, 1, 1])
    picks = {c: w.multiselect(c, sorted(records[c].dropna().unique()))
             for w, c in zip(filter_cols, ["severity", "table_name", "rule_class",
                                           "site", "action"])}
    pid = search_col.text_input("patient_id contains").strip()
    keep = pd.Series(True, index=records.index)
    for c, chosen in picks.items():
        if chosen:
            keep &= records[c].isin(chosen)
    if pid:
        keep &= records.patient_id.str.contains(pid, case=False, na=False)
    st.dataframe(records[keep], use_container_width=True, hide_index=True)
    st.caption(f"{keep.sum():,} of {len(records):,} issue rows")
