"""
datapilot_fullreport.py - the content of the "complete BI report" (no Streamlit, no file formats)
=================================================================================================
build_report() decides WHAT goes into the report and returns a Report: a list of Sections made of paragraphs, bullets,
tables and chart specs. datapilot_reportfiles.py turns the same Report into HTML, PDF, PowerPoint and Excel, so the four
files cannot disagree with each other.

Rules this module follows:
* Numbers come from computed results. Analyst-tool results are recomputed a second way (ai.verify); a result that fails
  its own check is left out and listed under "not included".
* Facts, hypotheses and recommendations are kept in separate sections. A hypothesis is a possible explanation to check,
  never presented as established.
* A section the data cannot support (no date column, too few periods, ...) is skipped with the reason, not faked.
* Sample mode and filters are stated in the report.
"""
from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd

import datapilot_advice as advice
import datapilot_ai as ai
import datapilot_analytics as an
import datapilot_data as dd
import datapilot_quality as dq

VERSION = "DataPilot AI 3.0"
DEFAULT_OPTIONS = dict(advanced=True, insights=True, quality=True, dashboard=True, appendix=False)
SUMMARY_ORDER = ("total", "trend", "change", "group", "retention", "rate", "outliers", "relationship", "quality")


@dataclass
class Chart:
    kind: str                       # bar | hbar | line | bar_line
    title: str
    categories: list
    series: dict                    # name -> list of numbers (same length as categories)
    y_title: str = ""


@dataclass
class Section:
    key: str
    title: str
    paragraphs: list = field(default_factory=list)
    bullets: list = field(default_factory=list)
    tables: list = field(default_factory=list)       # [(caption, DataFrame)]
    charts: list = field(default_factory=list)
    tag: str = ""                                    # facts | hypotheses | recommendations | ""


@dataclass
class Report:
    title: str
    generated: str
    scope: str
    sections: list = field(default_factory=list)
    skipped: list = field(default_factory=list)      # [(what, why)]
    meta: dict = field(default_factory=dict)

    def section(self, key):
        return next((s for s in self.sections if s.key == key), None)


# ----------------------------------------------------------------------
def _num(v):
    return ai.fmt(v)


def _run(ds, tool, args, skipped, label):
    """Run an approved tool, verify it a second way, and return it only if everything passed."""
    try:
        r = ai.run_tool(ds, tool, args)
    except Exception as exc:                                  # AIError, SqlError ...
        skipped.append((label, str(exc)[:200]))
        return None
    if r.error:
        skipped.append((label, r.error))
        return None
    ai.verify(ds, r)
    if any(not ok for ok, _ in r.checks):
        skipped.append((label, "a calculation did not pass its own second-method check, so it was left out"))
        return None
    return r


def _table(df, cols=None, rename=None, rows=15):
    t = df if cols is None else df[cols]
    t = t.head(rows).copy()
    return t.rename(columns=rename or {}).reset_index(drop=True)


def _group_chart(r, by, title, kind="hbar"):
    d = r.df.head(10)
    return Chart(kind, title, [str(x) for x in d[by]], {"Value": [float(x) for x in d["result"]]})


def report_dimension(ds, avoid=()):
    """The category column with the most different values (3 to 50): more detail than the column with the fewest."""
    sm = ds.summary().set_index("column")
    cands = [(int(sm.loc[x, "distinct (≈)"]), -i, x) for i, x in enumerate(ds.text) if x not in avoid and 3 <= sm.loc[x, "distinct (≈)"] <= 50]
    return max(cands)[2] if cands else None            # most values; on a tie, the column that comes first in the file


class _Ctx:
    """What the builders share."""

    def __init__(self, ds, df, measure, dimension, date, customer, sample_note):
        self.ds, self.df = ds, df
        self.m, self.dim, self.dt, self.cust = measure, dimension, date, customer
        self.how = "sum" if measure else "count"
        self.mlabel = ai.measure_label(ds, measure, self.how)
        self.facts, self.results, self.skipped = [], [], []          # facts: [(kind, text)]
        self.sample_note = sample_note


# ----------------------------------------------------------------------
# sections
# ----------------------------------------------------------------------
def _scope_section(c, filters, period_text):
    s = Section("scope", "Reporting period and scope")
    s.paragraphs.append(period_text)
    s.bullets.append(f"Data: {c.ds.n_rows:,} rows and {len(c.ds.columns)} columns"
                     + (f" ({len(c.df):,} rows were used for the row-level analyses)" if len(c.df) != c.ds.n_rows else "") + ".")
    s.bullets.append("Filters applied: " + ("; ".join(filters) if filters else "none (all data)") + ".")
    if c.sample_note:
        s.bullets.append(c.sample_note)
    return s


def _kpi_section(c, bi):
    s = Section("kpis", "KPI overview")
    rows = []
    total = _run(c.ds, "aggregate", {"value": c.m, "how": c.how}, c.skipped, "Overall total")
    if total is not None:
        c.results.append(total)
        val = float(total.df.iloc[0, 0])
        rows.append(dict(KPI=f"Total ({c.mlabel})", Value=_num(val), Comparison=""))
        c.facts.append(("total", f"The overall {c.mlabel} is {_num(val)}."))
    rows.append(dict(KPI="Rows analysed", Value=f"{c.ds.n_rows:,}", Comparison=""))
    if c.dim:
        n = int(c.ds.summary().set_index("column").loc[c.dim, "distinct (≈)"])
        rows.append(dict(KPI=f"Different '{c.dim}' values", Value=f"{n:,}", Comparison=""))
    if bi and bi.get("kpis"):
        rows = [dict(KPI=k["label"], Value=str(k["value"]), Comparison=str(k.get("delta") or "")) for k in bi["kpis"]] + rows
        s.paragraphs.append("The first KPIs are the cards on your Power BI dashboard as filtered at the moment of the export.")
    kt = pd.DataFrame(rows)
    if not (kt["Comparison"] != "").any():
        kt = kt.drop(columns="Comparison")
    s.tables.append(("Key numbers", kt))
    return s


def _group_section(c):
    s = Section("groups", f"Performance by {c.dim}")
    r = _run(c.ds, "compare", {"by": c.dim, "value": c.m, "how": c.how}, c.skipped, f"Performance by {c.dim}")
    if r is None:
        return None
    c.results.append(r)
    s.paragraphs.append(r.summary)
    s.tables.append((f"{c.mlabel.capitalize()} by {c.dim}", _table(r.df, [c.dim, "result", "share %"],
                                                                {"result": "Value", "share %": "Share %"})))
    s.charts.append(_group_chart(r, c.dim, f"{c.mlabel.capitalize()} by {c.dim}"))
    c.facts.append(("group", r.summary))
    low = (_run(c.ds, "top_n", {"by": c.dim, "value": c.m, "how": c.how, "n": 5, "descending": False}, c.skipped,
                f"Lowest performers by {c.dim}") if len(r.df) > 8 else None)
    if low is not None:
        c.results.append(low)
        s.tables.append((f"Lowest 5 by {c.dim}", _table(low.df, [c.dim, "result"], {"result": "Value"})))
    return s


def _abc_section(c):
    g = c.ds.group_by(c.dim, c.m, "sum" if c.m else "count", top=5000)
    r = an.abc_analysis(g.rename(columns={"result": "v"}), c.dim, "v", "sum")
    s = Section("abc", f"ABC classification of {c.dim}")
    if len(r["table"][r["table"]["Class"] != "n/a"]) < 5:
        c.skipped.append(("ABC classification", f"only {len(g)} different '{c.dim}' values; at least 5 are needed for classes to mean anything"))
        return None
    summ = r["summary"]
    if r["total"]:
        a = summ.set_index("Class").loc["A"]
        s.paragraphs.append(f"{int(a['Categories'])} of {len(r['table'][r['table']['Class'] != 'n/a'])} {c.dim} values (class A) make up "
                            f"{a['% of value']:.0%} of the total. Class A is the leading group that reaches 80%, B the next 15%, C the rest.")
        c.facts.append(("abc", f"{int(a['Categories'])} {c.dim} values make up {a['% of value']:.0%} of the {c.mlabel} (class A)."))
    for w in r["warnings"]:
        s.bullets.append(w)
    t = summ.copy()
    t["% of categories"] = (t["% of categories"] * 100).round(1)
    t["% of value"] = (t["% of value"] * 100).round(1)
    t["Value"] = t["Value"].round(2)
    s.tables.append(("Classes", t))
    top = r["table"][r["table"]["Class"] != "n/a"].head(15)
    s.charts.append(Chart("bar_line", f"Pareto of {c.dim}", [str(x) for x in top["Category"]],
                          {"Value": [float(x) for x in top["Value"]], "Cumulative %": [float(x) * 100 for x in top["Cumulative share"]]}))
    return s


def _month_series(c, r):
    """Monthly series from a verified trend result, without an unfinished latest month."""
    ser = r.df[["period", "result"]].copy()
    ser["period"] = pd.to_datetime(ser["period"])
    mx = pd.Timestamp(ai._run(c.ds, f"SELECT max({dd.qi(c.dt)}) AS m FROM data").iloc[0]["m"])
    last = ser["period"].iloc[-1]
    length = ((last + pd.DateOffset(months=1)) - last).days
    incomplete = ((mx - last).days + 1) / length < ai.PARTIAL_BELOW
    return (ser.iloc[:-1] if incomplete and len(ser) > 3 else ser), incomplete, mx


def _trend_section(c):
    r = _run(c.ds, "trend", {"date": c.dt, "value": c.m, "how": c.how, "grain": "month"}, c.skipped, "Trend over time")
    if r is None:
        return None, None
    c.results.append(r)
    use, incomplete, mx = _month_series(c, r)
    s = Section("trend", "Trend over time")
    s.paragraphs.append(r.summary)
    c.facts.append(("trend", r.summary))
    tr = an.trend_analysis(pd.DataFrame({"d": use["period"], "v": use["result"]}), "d", "v", "sum", "Month", 3)
    st = tr["stats"]
    if st:
        s.paragraphs.append(f"Straight-line fit over {st['periods']} months: the trend is '{st['direction']}'"
                            + (f" (R-squared {st['r_squared']:.2f}, p-value {st['p_value']:.3f})." if "p_value" in st else ".")
                            + " This describes the past; it is not a forecast.")
        if st.get("direction") in ("rising", "falling"):
            c.facts.append(("trend", f"{c.mlabel.capitalize()} shows a statistically {st['direction']} trend over {st['periods']} months."))
    if incomplete:
        s.bullets.append(f"The latest month ({_period_name(r.df['period'].iloc[-1])}) is incomplete (the data ends on {mx:%d %b %Y}), "
                         "so it is left out of the fit and the forecast.")
    for w in tr["warnings"]:
        if "incomplete" not in w:
            s.bullets.append(w)
    t = tr["table"]
    if len(t):
        mt = _table(t, ["Period", "Value", "Moving average", "Change %"], None, 24)
        mt["Change %"] = (mt["Change %"] * 100).round(1)
        s.tables.append(("Monthly values", mt.round(2)))
        s.charts.append(Chart("bar_line", f"{c.mlabel.capitalize()} by month", [str(x) for x in t["Period"]],
                              {"Value": [float(x) for x in t["Value"]],
                               "3-month moving average": [None if pd.isna(x) else float(x) for x in t["Moving average"]]}))
    return s, use


def _period_name(v):
    return pd.Timestamp(v).strftime("%b %Y")


def _forecast_section(c, use):
    s = Section("forecast", "Forecast")
    n = len(use)
    if n < an.MIN_FORECAST_PERIODS:
        c.skipped.append(("Forecast", f"only {n} complete months of history; at least {an.MIN_FORECAST_PERIODS} are needed"))
        return None
    season = 12 if n >= 24 else 0
    fc = an.make_forecast(use["result"].to_numpy(dtype=float), 3, season)
    start = use["period"].iloc[-1] + pd.DateOffset(months=1)
    months = [(start + pd.DateOffset(months=i)).strftime("%b %Y") for i in range(3)]
    s.paragraphs.append(f"A straight-line trend{' plus the repeating yearly pattern' if fc['seasonal'] else ''} fitted to {n} complete months, "
                        "projected 3 months ahead. The range is a rough 95% band. This is a statistical estimate, not a promise: "
                        "it assumes the past pattern continues.")
    t = pd.DataFrame({"Month": months, "Forecast": fc["pred"].round(2), "Low": fc["lower"].round(2), "High": fc["upper"].round(2)})
    s.tables.append(("Next 3 months", t))
    s.charts.append(Chart("line", "History and forecast", [x.strftime("%b %Y") for x in use["period"].tail(12)] + months,
                          {"History": [float(x) for x in use["result"].tail(12)] + [None] * 3,
                           "Forecast": [None] * 12 + [float(x) for x in fc["pred"]]}))
    return s


def _drivers_section(c):
    r = _run(c.ds, "drivers", {"date": c.dt, "by": "auto", "value": c.m, "grain": "month"}, c.skipped, "What changed")
    if r is None:
        return None
    c.results.append(r)
    s = Section("drivers", "What changed most recently")
    s.paragraphs.append(r.summary)
    by = r.args["by"]
    s.tables.append(("Contribution to the change", _table(r.df, [by, "previous", "current", "change", "share of movement %"],
                                                          {"share of movement %": "Share of movement %"}).round(2)))
    s.charts.append(Chart("hbar", f"Change by {by}", [str(x) for x in r.df[by]], {"Change": [float(x) for x in r.df["change"]]}))
    c.facts.append(("change", r.summary.split(" This shows")[0]))
    return s


def _customer_section(c):
    d = c.df
    if c.cust is None or c.dt not in d.columns or c.cust not in d.columns:
        c.skipped.append(("Customer retention and cohorts", "no customer/ID column was found"))
        return None
    n_cust = d[c.cust].nunique()
    if n_cust < 30:
        c.skipped.append(("Customer retention and cohorts", f"only {n_cust} different {c.cust} values"))
        return None
    ret = an.customer_retention(d, c.cust, c.dt, "Month")
    coh = an.cohort_analysis(d, c.cust, c.dt, "Month")
    if ret["table"].empty or len(ret["table"]) < 3:
        c.skipped.append(("Customer retention and cohorts", "fewer than 3 months of customer activity"))
        return None
    s = Section("customers", "Customer retention and cohorts")
    t = ret["table"]
    rates = t["Retention rate"].dropna()
    if len(rates):
        s.paragraphs.append(f"On average {rates.mean():.0%} of one month's {c.cust} values were active again the next month "
                            f"(lowest {rates.min():.0%}, highest {rates.max():.0%}).")
        c.facts.append(("retention", f"Month-to-month customer retention averaged {rates.mean():.0%}."))
    s.tables.append(("Active customers by month (latest 12)", t.tail(12).round(3)))
    if len(coh["average"]):
        avg = coh["average"].dropna().head(7)
        s.tables.append(("Average share of a cohort still active",
                         pd.DataFrame({"Months after first purchase": [x.split()[-1] for x in avg.index],
                                       "Still active %": (avg.values * 100).round(1)})))
    for w in ret["warnings"] + coh["warnings"]:
        s.bullets.append(w)
    s.charts.append(Chart("bar_line", "Active customers", [str(x) for x in t["Period"].tail(12)],
                          {"Active": [float(x) for x in t["Active"].tail(12)]}))
    return s


def _outlier_section(c):
    if not c.m:
        return None
    r = _run(c.ds, "outliers", {"column": c.m, "method": "iqr", "n": 10}, c.skipped, "Unusual values")
    if r is None:
        return None
    c.results.append(r)
    s = Section("outliers", "Unusual values")
    s.paragraphs.append(r.summary)
    if len(r.df):
        c.facts.append(("outliers", r.summary.split(" Unusual does not")[0]))
        s.tables.append(("Most extreme rows", r.df.head(10).reset_index(drop=True)))
    return s


def _correlation_section(c):
    cor = dq.correlation(c.df)
    if cor["matrix"].empty:
        c.skipped.append(("Relationships between numbers", cor["note"]))
        return None
    s = Section("relationships", "Relationships between numbers")
    if len(cor["pairs"]):
        s.paragraphs.append(f"{len(cor['pairs'])} pair(s) of columns move strongly together.")
        s.tables.append(("Strongest relationships", cor["pairs"].head(8)))
        top = cor["pairs"].iloc[0]
        c.facts.append(("relationship", f"'{top['A']}' and '{top['B']}' are strongly correlated (r = {top['Correlation']})."))
    else:
        s.paragraphs.append("No pair of numeric columns is strongly correlated (|r| below 0.7).")
    s.bullets.append(cor["note"])
    return s


def _rate_section(c):
    flag = ai.flag_column(c.ds, "return")
    if not flag or not c.dim:
        return None
    r = _run(c.ds, "rate", {"by": c.dim, "flag": flag, "denominator": ai.rate_denominator(c.ds, flag), "n": 10}, c.skipped,
             f"'{flag}' rate")
    if r is None or r.df.empty:
        return None
    c.results.append(r)
    s = Section("rate", f"'{flag}' rate by {c.dim}")
    s.paragraphs.append(r.summary)
    c.facts.append(("rate", r.summary))
    s.tables.append(("Rates", _table(r.df).round(2)))
    s.charts.append(Chart("hbar", f"'{flag}' rate by {c.dim} (%)", [str(x) for x in r.df[c.dim]], {"Rate %": [float(x) for x in r.df["rate %"]]}))
    return s


def _quality_section(c, analysis):
    sc = analysis["score"]
    s = Section("quality", "Data quality")
    s.paragraphs.append(f"Data quality score: {sc['score']}/100 ({sc['grade']}). " + sc["formula"])
    if c.sample_note:
        s.bullets.append("Calculated on the rows used for the row-level analyses.")
    s.tables.append(("Score components", pd.DataFrame(sc["components"])[["Component", "Weight", "Subscore", "Points", "Detail"]]))
    rec = dq.all_recommendations(c.df, analysis)
    if len(rec):
        s.tables.append(("Main data issues", rec.drop(columns=["step"]).head(8)))
    c.facts.append(("quality", f"The data quality score is {sc['score']}/100 ({sc['grade']})."))
    return s


def _dashboard_section(bi):
    s = Section("dashboard", "Dashboard highlights")
    for sp in bi.get("specs") or []:
        head = sp.get("headline") or sp.get("ctitle")
        if not head:
            continue
        s.bullets.append(f"{sp.get('ctitle', 'Chart')}: {head}" if sp.get("headline") and sp.get("ctitle") else str(head))
        for b in (sp.get("bullets") or [])[:2]:
            s.bullets.append("   " + str(b))
    return s if s.bullets else None


def _insight_sections(c):
    recs = advice.recommend(c.ds, c.results)
    facts = Section("facts", "Findings (calculated facts)", tag="facts")
    facts.paragraphs.append("Each statement below was calculated from the data and re-checked a second way.")
    facts.bullets = list(dict.fromkeys(t for _, t in c.facts))
    hyp = Section("hypotheses", "Hypotheses to check (not proven)", tag="hypotheses")
    hyp.paragraphs.append("These are possible explanations suggested by the findings. The data does not show whether they are true: "
                          "check them with the people who know the business before acting.")
    hyp.bullets = [f"{r['title']}: {r['hypothesis']}" for r in recs if r.get("hypothesis")]
    if not hyp.bullets:
        hyp.paragraphs.append("No hypotheses were suggested by these results.")
    rec = Section("recommendations", "Recommendations", tag="recommendations")
    if recs:
        rec.paragraphs.append("Each recommendation is backed by numbers from the findings and states what the evidence does not show.")
        rec.tables.append(("Recommended actions, most important first", pd.DataFrame([
            dict(Priority=r["priority"], Suggestion=r["title"], Evidence=" | ".join(r["evidence"]), Action=r["action"],
                 Caution=r["caveat"]) for r in recs])))
    else:
        rec.paragraphs.append("The results do not support a specific recommendation. That is a finding too: nothing stood out as needing action.")
    return facts, hyp, rec, recs


def _brief(kind, text):
    """A shorter wording for the executive summary (the full wording stays in the findings)."""
    if kind == "change":
        text = text.split(" Caution:")[0]
        if "shows where the change happened most clearly. " in text:
            text = text.split("shows where the change happened most clearly. ", 1)[1]
            text = text[0].upper() + text[1:]
    return text


def _exec_summary(c, recs, analysis):
    s = Section("summary", "Executive summary")
    what = f"the {c.mlabel}" + (f", grouped by '{c.dim}'" if c.dim else "")
    s.paragraphs.append(f"This report analyses {c.ds.n_rows:,} rows and focuses on {what}. {c.sample_note}".strip())
    seen = {}
    for kind, text in c.facts:
        seen.setdefault(kind, text)
    s.bullets = [_brief(k, seen[k]) for k in SUMMARY_ORDER if k in seen][:6]
    if recs:
        s.paragraphs.append("What needs attention first: " + "; ".join(f"{r['title']} ({r['priority']} priority)" for r in recs[:3]) + ".")
    else:
        s.paragraphs.append("Nothing in the results stood out as needing urgent action.")
    return s


# ----------------------------------------------------------------------
def build_report(ds, df, name, *, bi=None, filters=None, sample_note="", options=None, measure=None, dimension=None,
                 date=None, now=None):
    """Build the complete report. `ds` is the Dataset used for verified, exact calculations; `df` is the DataFrame used
    for row-level analyses (it can be a sample, which is then stated in the report)."""
    opt = dict(DEFAULT_OPTIONS, **(options or {}))
    m = measure if measure is not None else ai.default_measure(ds)
    dim = dimension or report_dimension(ds, [m] if m else []) or ai.default_dimension(ds, avoid=[m] if m else [])
    dt = date or (ds.dates[0] if ds.dates else None)
    cust = an.guess_customer_column([x for x in ds.columns if x not in ds.dates])
    c = _Ctx(ds, df, m, dim, dt, cust, sample_note)
    now = now or datetime.now()
    rep = Report(title=f"Business report: {name}", generated=now.strftime("%d %b %Y %H:%M"), scope=sample_note or "All rows shown in the app.")
    rep.meta = dict(measure=m, dimension=dim, date=dt, customer=cust, rows=ds.n_rows, version=VERSION)

    period = "No date column was found, so no reporting period is stated."
    if dt:
        lo_hi = ai._run(ds, f"SELECT min({dd.qi(dt)}) AS a, max({dd.qi(dt)}) AS b FROM data").iloc[0]
        if pd.notna(lo_hi["a"]):
            period = f"Reporting period: {pd.Timestamp(lo_hi['a']):%d %b %Y} to {pd.Timestamp(lo_hi['b']):%d %b %Y} (based on '{dt}')."
    body = [_scope_section(c, filters, period), _kpi_section(c, bi if opt["dashboard"] else None)]
    if opt["dashboard"] and bi:
        body.append(_dashboard_section(bi))
    use = None
    if dim:
        body.append(_group_section(c))
    else:
        c.skipped.append(("Performance by group", "no category column was found"))
    if opt["advanced"]:
        if dim:
            try:
                body.append(_abc_section(c))
            except Exception as exc:
                c.skipped.append(("ABC classification", str(exc)[:150]))
        if dt:
            sec, use = _trend_section(c)
            body.append(sec)
            if use is not None:
                body.append(_forecast_section(c, use))
            if dim:
                body.append(_drivers_section(c))
            body.append(_customer_section(c))
        else:
            c.skipped.append(("Trend, forecast, what changed, customers", "no date column was found"))
        body.append(_outlier_section(c))
        body.append(_correlation_section(c))
        body.append(_rate_section(c))
    analysis = None
    if opt["quality"]:
        analysis = dq.full_analysis(df)
        body.append(_quality_section(c, analysis))
    body = [b for b in body if b is not None]
    recs, insight = [], []
    if opt["insights"]:
        facts, hyp, rec, recs = _insight_sections(c)
        insight = [facts, hyp, rec]
    rep.sections = [_exec_summary(c, recs, analysis)] + body + insight
    checks = [ok for r in c.results for ok, _ in r.checks]
    method = Section("method", "Methodology and limitations")
    method.bullets = [
        f"Generated {rep.generated} by {VERSION}. " + (sample_note or "All rows shown in the app were used."),
        f"Calculated results: {len(c.results)}; second-method checks passed: {sum(checks)} of {len(checks)}. Results that failed a check are not included.",
        "Totals, groups, trends and changes are computed with the database engine on the data; nothing is estimated by an AI model.",
        "Trend significance uses a straight-line fit (p < 0.05 and at least 6 periods). The forecast is a straight-line trend with an optional repeating pattern; it is an estimate, not a guarantee.",
        "'What changed' compares the latest complete month with the one before; a month is treated as unfinished when the data reaches less than 90% of it.",
        "Correlation shows that columns move together, not that one causes the other.",
        "Hypotheses are possible explanations to check; they are not findings.",
    ]
    rep.sections.append(method)
    rep.skipped = list(dict.fromkeys(c.skipped))
    rep.meta.update(results=c.results, recommendations=recs, checks_passed=int(sum(checks)), checks_total=len(checks),
                    quality=analysis["score"] if analysis else None)
    return rep
