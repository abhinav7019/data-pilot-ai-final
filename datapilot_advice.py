"""
datapilot_advice.py - evidence-backed suggestions and a plain-language reading of a dashboard
=============================================================================================
No language model is needed here and none can add numbers: every figure in a suggestion is copied from a result that
the approved tools computed (and verified), and the tests check that with the same "unsupported number" audit used on
model explanations.

A recommendation is a dict:
    title, problem, evidence (list of sentences with real numbers), action, priority (High / Medium / Low),
    caveat (what the evidence does NOT show), source (the tool it came from)

Priority rules (documented, so they can be challenged):
    drivers      one group explains >= 50% of the change: High; >= 25%: Medium; otherwise Low
    compare      one group holds >= 60% of the total: High; >= 50%: Medium
    trend        the last 4+ periods all fell: High; exactly 3: Medium
    rate         the top group's rate is >= 1.5 x the overall rate and it has >= 10 events: High; above overall: Medium
    inactive     half or more of all entities inactive: High; any: Medium
    outliers     any: Medium            correlate  |r| >= 0.7: Low
"""
import re

import pandas as pd

import datapilot_ai as ai

ORDER = {"High": 0, "Medium": 1, "Low": 2}
MAX_RECOMMENDATIONS = 5


def _rec(source, title, problem, evidence, action, priority, caveat, hypothesis=""):
    """`hypothesis` is a possible explanation to CHECK; the data does not prove it. Facts, hypotheses and actions are
    kept apart so a report can show them separately."""
    return dict(source=source, title=title, problem=problem, evidence=evidence, action=action, priority=priority,
                caveat=caveat, hypothesis=hypothesis)


def _from_drivers(ds, r):
    a = r.args
    prev_t, cur_t = a["totals"]
    total = cur_t - prev_t
    df = r.df
    lead = df[~df[a["by"]].astype(str).str.startswith("All other")]
    if not total or lead.empty:
        return []
    row = lead.iloc[0]
    g = row[a["by"]]
    share = row["share of movement %"]
    pl, cl = ai._period_label(a["periods"][0], a["grain"]), ai._period_label(a["periods"][1], a["grain"])
    measure = ai.measure_label(ds, a.get("value"), "sum" if a.get("value") else "count")
    pct = row["change %"]
    pr = "High" if abs(share) >= 50 else "Medium" if abs(share) >= 25 else "Low"
    ev = [f"{g}: {ai.fmt(row['change'])} between {pl} and {cl}" + (f" ({pct:+.1f}%)" if pd.notna(pct) else ""),
          f"That is {share:.1f}% of all the movement between groups (overall change {ai.fmt(total)})"]
    unequal = " The two periods do not cover the same number of days, so part of the change may come from that." \
        if a.get("comparable") is False else ""
    if total < 0:
        return [_rec("drivers", f"Start with {g}", f"{measure.capitalize()} fell between {pl} and {cl}.", ev,
                     f"Find out what changed for {g} in {cl}: fewer orders, fewer customers, lower prices or stock problems. "
                     "Split it further (by product, customer or channel) to find the cause.", pr,
                     f"This shows where the fall happened, not why. Confirm the cause with the people who run {g}." + unequal,
                     f"Possible explanations to check (the data does not show which, if any, applies): fewer orders, fewer customers, "
                     f"lower prices, or stock or supply problems for {g}.")]
    return [_rec("drivers", f"Learn from {g}", f"{measure.capitalize()} rose between {pl} and {cl}.", ev,
                 f"Find out what worked for {g} in {cl} and whether it can be repeated in the other groups.", pr,
                 "This shows where the rise happened, not why. One good period is not a trend." + unequal,
                 f"Possible explanations to check: a promotion, a new customer or a price change for {g}.")]


def _from_compare(ds, r):
    df = r.df
    if "share %" not in df.columns or len(df) < 3 or r.args.get("how") != "sum":
        return []
    top = df.iloc[0]
    share = top["share %"]
    if share < 50:
        return []
    by = r.args["by"]
    measure = ai.measure_label(ds, r.args.get("value"), "sum")
    return [_rec("compare", f"Reduce dependence on {top[by]}", f"{top[by]} holds {share}% of the total {measure}.",
                 [f"{top[by]}: {ai.fmt(top['result'])} ({share}% of the total)"],
                 "Protect this group (service, stock, key contacts) and grow the next-largest groups so that losing one "
                 "cannot hurt as much.", "High" if share >= 60 else "Medium",
                 "A large share is a risk to watch, not necessarily a problem. It depends on whether the data covers the whole business.",
                 "One possible reason is reliance on a few big customers or products; the data shows the share, not the reason.")]


def _from_trend(ds, r):
    df = r.df
    if "growth %" not in df.columns or len(df) < 4:
        return []
    growth = [g for g in df["growth %"].tolist()]
    k = 0
    for g in reversed(growth):
        if pd.notna(g) and g < 0:
            k += 1
        else:
            break
    if k < 3:
        return []
    last = [f"{g:+.1f}%" for g in growth[-k:]]
    grain = r.args.get("grain", "month")
    return [_rec("trend", f"A {k}-{grain} decline needs attention", f"The value fell {k} {grain}s in a row.",
                 [f"Change versus the {grain} before, latest {k}: " + ", ".join(last)],
                 "Ask 'why did it fall' on this data to see which groups drive it, then check prices, volumes and customer numbers "
                 "for those groups.", "High" if k >= 4 else "Medium",
                 f"Check that the latest {grain} is complete before acting: a part-finished period always looks like a fall.",
                 f"The decline may be seasonal, a real slowdown, or an unfinished latest {grain}; comparing with the same {grain}s "
                 "of last year would help.")]


def _from_inactive(ds, r):
    m = re.match(r"\s*([\d,]+) of ([\d,]+) distinct", r.summary or "")
    if not m:
        return []
    cnt, total = (int(x.replace(",", "")) for x in m.groups())
    if not cnt:
        return []
    ent = r.args.get("entity")
    return [_rec("inactive", f"Win back inactive {ent} values", f"{cnt:,} of {total:,} '{ent}' values have gone quiet.",
                 [r.summary.split(" The ")[0].strip()],
                 "Contact the most valuable inactive ones first with a reason to come back (offer, reminder, call), and find "
                 "out why they stopped.", "High" if total and cnt / total >= 0.5 else "Medium",
                 "'Inactive' is measured from the data's latest date and may include customers who buy rarely by nature.",
                 "Some of these may be one-off or seasonal buyers rather than lost customers.")]


def _from_outliers(ds, r):
    if r.df is None or r.df.empty:
        return []
    return [_rec("outliers", f"Check the unusual values in {r.args.get('column')}", "Some values are far outside the normal range.",
                 [r.summary.split(" Unusual does not")[0].strip()],
                 "Review the most extreme rows for entry mistakes, special deals or fraud before relying on totals, and decide "
                 "whether to keep or exclude them.", "Medium", "Unusual does not mean wrong; a few big orders can be real.",
                 "These may be data-entry mistakes, special deals, or genuine large orders.")]


def _from_rate(ds, r):
    df = r.df
    if df is None or df.empty or "overall" not in r.args:
        return []
    a = r.args
    lead = df.iloc[0]
    overall = a["overall"]
    rate = lead["rate %"]
    events = lead["events"]
    if a.get("descending", True):
        if rate <= overall:
            return []
        high = rate >= 1.5 * overall and events >= 10
        return [_rec("rate", f"Investigate '{a['flag']}' in {lead[a['by']]}", f"{lead[a['by']]} has the highest '{a['flag']}' rate.",
                     [f"{lead[a['by']]}: {rate:.1f}% ({ai.fmt(events)} events)", f"Overall rate: {overall:.1f}%"],
                     f"Look at what is different about {lead[a['by']]} (product quality, description, packaging, supplier, delivery) "
                     "and read the reasons given, if the data has them.", "High" if high else "Medium",
                     f"A high rate can reflect the type of product or small volumes. Groups under {a['min_rows']} rows are excluded.",
                     "Possible reasons to check: product quality, the product description, packaging, the supplier, or delivery problems.")]
    return [_rec("rate", f"Learn from {lead[a['by']]}", f"{lead[a['by']]} has the lowest '{a['flag']}' rate.",
                 [f"{lead[a['by']]}: {rate:.1f}%", f"Overall rate: {overall:.1f}%"],
                 "Find out what this group does differently and whether it can be copied.", "Low",
                 "A low rate can also come from how the group is recorded.",
                 "The group may differ in product mix or customers, not only in practice.")]


def _from_correlate(ds, r):
    df = r.df
    if df is None or df.empty or abs(df["correlation"].iloc[0]) < 0.7:
        return []
    t = df.iloc[0]
    return [_rec("correlate", f"'{t['column A']}' and '{t['column B']}' move together", "Two numbers rise and fall together.",
                 [f"Correlation {t['correlation']}"],
                 f"Check whether '{t['column A']}' could be a lever for '{t['column B']}', for example with a small test.", "Low",
                 "Correlation does not show that one causes the other.",
                 "One may influence the other, or both may be driven by a third factor.")]


_RULES = {"drivers": _from_drivers, "compare": _from_compare, "trend": _from_trend, "inactive": _from_inactive,
          "outliers": _from_outliers, "rate": _from_rate, "correlate": _from_correlate}


def recommend(ds, results):
    """Evidence-backed suggestions from verified results (empty list when the results support none)."""
    out = []
    for r in results:
        fn = _RULES.get(r.tool)
        if fn is None or r.error or r.df is None or r.df.empty:
            continue
        if any(not ok for ok, _ in r.checks):               # never advise from a result that failed its own checks
            continue
        try:
            out.extend(fn(ds, r))
        except (KeyError, ValueError, TypeError):
            continue
    out.sort(key=lambda x: ORDER[x["priority"]])
    return out[:MAX_RECOMMENDATIONS]


# ----------------------------------------------------------------------
# Explain the dashboard
# ----------------------------------------------------------------------
def describe_dashboard(bi):
    """A ToolResult with the dashboard's own numbers and takeaways in plain language, or None when it is empty."""
    if not bi or not (bi.get("kpis") or bi.get("specs")):
        return None
    lines = []
    flt = bi.get("filters") or []
    flt = [str(f) for f in (flt if isinstance(flt, (list, tuple)) else [flt])]
    rows, total = bi.get("rows"), bi.get("total")
    scope = f"The dashboard is based on {rows:,} of {total:,} rows" if rows is not None and total else "The dashboard"
    scope += (" with these filters: " + "; ".join(flt) + ".") if flt else " with no filters applied."
    lines.append(scope)
    kp = bi.get("kpis") or []
    for k in kp:
        d = f" ({k['delta']})" if k.get("delta") else ""
        lines.append(f"{k['label']}: {k['value']}{d}.")
    for sp in bi.get("specs") or []:
        head = sp.get("headline") or sp.get("ctitle")
        if head:
            lines.append(f"{sp.get('ctitle', 'Chart')}: {head}." if sp.get("ctitle") and sp.get("headline") else f"{head}.")
        for b in (sp.get("bullets") or [])[:3]:
            lines.append(f"  - {b}")
    if bi.get("missing"):
        lines.append(f"{bi['missing']:,} cells are empty in the data behind the dashboard.")
    df = pd.DataFrame([dict(KPI=k["label"], Value=k["value"], Change=k.get("delta") or "") for k in kp])
    return ai.ToolResult("dashboard", "What this dashboard shows", df, "\n".join(lines), dict(filters=flt), "", {"kind": "table"},
                         method="Read from the dashboard's own KPI cards and charts as currently filtered. Nothing is recalculated.")


def explain_dashboard(bi, llm=None, consent=None):
    """An Answer that explains the dashboard. Uses the model only to reword when allowed; numbers are audited."""
    consent = consent or ai.Consent()
    ans = ai.Answer(question="Explain the dashboard")
    tr = describe_dashboard(bi)
    if tr is None:
        raise ai.AIError("There is no dashboard to explain yet. Build one in the 📊 Power BI tab first.")
    ans.results = [tr]
    ans.plan_source = "rules"
    ans.reasoning = "Reading the KPI cards and charts exactly as they are on screen."
    if tr.args.get("filters"):
        ans.warnings.append("Filters are active, so this explains the filtered view, not all of the data.")
    if llm is not None and (not consent.online or consent.results):
        try:
            text = llm(ai.EXPLAIN_SYSTEM, "Question: Explain this dashboard to a manager.\n\nDashboard facts:\n" + tr.summary)
            ans.explanation, ans.explanation_source = text.strip(), "model"
            if consent.online:
                ans.sent_online.append("the dashboard's numbers and takeaways")
            odd = ai.unsupported_numbers(ans.explanation, [tr])
            if odd:
                ans.warnings.append("These numbers in the explanation do not appear on the dashboard, so check them: "
                                    + ", ".join(sorted(set(odd))[:8]))
        except Exception as exc:
            ans.warnings.append(f"The model could not write the explanation ({str(exc)[:120]}); showing the dashboard's own summary.")
    if not ans.explanation:
        ans.explanation = tr.summary
    return ans
