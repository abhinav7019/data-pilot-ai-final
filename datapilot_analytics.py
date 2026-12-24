"""
datapilot_analytics.py - business analytics that the BI workspace calls (pure pandas/numpy, no Streamlit)
=========================================================================================================
period_table      month / quarter / year table with previous-period, same-period-last-year and year-to-date columns
trend_analysis    moving average, fitted trend line and a plain statement of whether the trend is real
abc_analysis      A / B / C classification of categories by their share of a total
cohort_analysis   customers grouped by first-purchase period, tracked over the following periods
customer_retention  active / new / retained / returning / churned customers per period
funnel_*          conversion through ordered stages (by a stage column or by one column per stage)
evaluate_measures custom measures: aggregate (with filters), ratio, expression, percent of total

Rules every function follows: it works on the rows it is given, never invents a number, returns `warnings`
(plain-language strings) when the data is too thin to trust, and never changes its input.
"""
import json
import re

import numpy as np
import pandas as pd
from scipy import stats

import datapilot_tools as tools

GRANULARITY = {"Day": "D", "Week": "W", "Month": "M", "Quarter": "Q", "Year": "Y"}
RESAMPLE = {"Day": "D", "Week": "W", "Month": "MS", "Quarter": "QS", "Year": "YS"}
AGGS = ("sum", "mean", "median", "min", "max", "count", "nunique")
MIN_TREND_PERIODS = 6


def _as_dates(s):
    return pd.to_datetime(s, errors="coerce")


def _agg_series(g, agg):
    return g.agg(agg)


def _period_label(start, gran):
    if gran == "Day":
        return start.dt.strftime("%d %b %Y")
    if gran == "Week":
        return "Wk of " + start.dt.strftime("%d %b %Y")
    if gran == "Month":
        return start.dt.strftime("%b %Y")
    if gran == "Quarter":
        return start.dt.year.astype(str) + " Q" + start.dt.quarter.astype(str)
    return start.dt.year.astype(str)


def _resampled(df, date_col, val, agg, gran):
    """Value per period with every period in the range present (gaps filled 0 for sum/count, interpolated otherwise)."""
    d = df.assign(__d=_as_dates(df[date_col])).dropna(subset=["__d", val])
    if d.empty:
        return pd.Series(dtype=float)
    s = d.set_index("__d")[val].sort_index().resample(RESAMPLE[gran]).agg(agg)
    return s.fillna(0) if agg in ("sum", "count", "nunique") else s.interpolate().ffill().bfill()


# ----------------------------------------------------------------------
# period comparison (the single implementation; app.py calls this)
# ----------------------------------------------------------------------
def period_table(df, date_col, val, agg, gran):
    """Month / Quarter / Year table: previous period, change %, same period last year, YoY %, year to date."""
    rule = {"Month": "MS", "Quarter": "QS", "Year": "YS"}[gran]
    s = df.dropna(subset=[date_col, val]).set_index(date_col)[val].sort_index().resample(rule).agg(agg)
    s = s.fillna(0) if agg in ("sum", "count") else s.interpolate().ffill().bfill()
    lag = {"Month": 12, "Quarter": 4, "Year": 1}[gran]
    t = pd.DataFrame({"Start": s.index, "Value": s.values})
    t["Period"] = (t["Start"].dt.strftime("%b %Y") if gran == "Month" else
                   t["Start"].dt.year.astype(str) + " Q" + t["Start"].dt.quarter.astype(str) if gran == "Quarter"
                   else t["Start"].dt.year.astype(str))
    t["Previous period"] = t["Value"].shift(1)
    t["Change %"] = (t["Value"] - t["Previous period"]) / t["Previous period"].abs().replace(0, np.nan)
    t["Same period last year"] = t["Value"].shift(lag)
    t["YoY %"] = (t["Value"] - t["Same period last year"]) / t["Same period last year"].abs().replace(0, np.nan)
    if agg in ("sum", "count"):
        t["Year to date"] = t.groupby(t["Start"].dt.year)["Value"].cumsum()
    return t.drop(columns="Start")


# ----------------------------------------------------------------------
# trend analysis
# ----------------------------------------------------------------------
def trend_analysis(df, date_col, val, agg="sum", gran="Month", window=3):
    """Series with moving average and fitted line, plus honest statistics about the trend."""
    warnings = []
    s = _resampled(df, date_col, val, agg, gran)
    if len(s) < 2:
        return dict(table=pd.DataFrame(), stats={}, warnings=["Fewer than 2 periods of data, so there is no trend to show."])
    window = max(2, int(window))
    t = pd.DataFrame({"Start": s.index, "Value": s.values})
    t["Period"] = _period_label(t["Start"], gran)
    t["Moving average"] = t["Value"].rolling(window, min_periods=window).mean()
    t["Change %"] = (t["Value"] - t["Value"].shift(1)) / t["Value"].shift(1).abs().replace(0, np.nan)
    if agg in ("sum", "count"):
        t["Running total"] = t["Value"].cumsum()
        total = t["Value"].sum()
        t["Cumulative %"] = t["Running total"] / total if total else np.nan
    x = np.arange(len(t), dtype=float)
    out = dict(periods=len(t), window=window)
    if t["Value"].nunique() > 1 and len(t) >= 3:
        lr = stats.linregress(x, t["Value"].to_numpy(dtype=float))
        t["Trend line"] = lr.intercept + lr.slope * x
        out.update(slope=float(lr.slope), r_squared=float(lr.rvalue ** 2), p_value=float(lr.pvalue))
        if len(t) < MIN_TREND_PERIODS:
            direction = "too few periods to say"
            warnings.append(f"Only {len(t)} periods: at least {MIN_TREND_PERIODS} are needed before a trend is reliable.")
        elif lr.pvalue < 0.05:
            direction = "rising" if lr.slope > 0 else "falling"
        else:
            direction = "no clear trend"
        out["direction"] = direction
    else:
        out["direction"] = "flat" if t["Value"].nunique() <= 1 else "too few periods to say"
        if len(t) < 3:
            warnings.append("Fewer than 3 periods, so no fitted trend is shown.")
    first, last = float(t["Value"].iloc[0]), float(t["Value"].iloc[-1])
    out.update(first=first, last=last, change_pct=(last - first) / abs(first) if first else None,
               best_period=str(t.loc[t["Value"].idxmax(), "Period"]), best_value=float(t["Value"].max()),
               worst_period=str(t.loc[t["Value"].idxmin(), "Period"]), worst_value=float(t["Value"].min()),
               volatility=float(t["Value"].std() / abs(t["Value"].mean())) if t["Value"].mean() else None)
    # is the last period complete? (the data may stop part-way through it)
    dates = _as_dates(df[date_col]).dropna()
    if len(dates) and gran in ("Month", "Quarter", "Year", "Week"):
        end = t["Start"].iloc[-1] + pd.tseries.frequencies.to_offset(RESAMPLE[gran])
        if dates.max() < end - pd.Timedelta(days=1):
            out["last_period_incomplete"] = True
            warnings.append(f"The last period ({t['Period'].iloc[-1]}) may be incomplete: the data ends on "
                            f"{dates.max():%d %b %Y}. Its low value may only mean it is not finished.")
    out["kind"] = "descriptive trend with a significance test (linear fit); not a forecast"
    return dict(table=t.drop(columns="Start"), stats=out, warnings=warnings)


def make_forecast(values, periods, season=0):
    """Straight-line trend (+ optional seasonal pattern) with an approximate 95% range."""
    y = np.asarray(values, dtype=float)
    n = len(y)
    x = np.arange(n)
    slope, icpt = np.polyfit(x, y, 1)
    fitted = icpt + slope * x
    pat = None
    if season and n >= 2 * season:
        resid = y - fitted
        pat = np.array([resid[i::season].mean() for i in range(season)])
        pat = pat - pat.mean()
        fitted = fitted + pat[x % season]
    sd = float(np.std(y - fitted, ddof=2 if n > 2 else 0))
    xf = np.arange(n, n + periods)
    pred = icpt + slope * xf + (pat[xf % season] if pat is not None else 0)
    band = 1.96 * sd * np.sqrt(1 + (xf - n + 1) / n)          # range widens further ahead
    return dict(slope=float(slope), fitted=fitted, pred=pred, lower=pred - band, upper=pred + band,
                seasonal=pat is not None)


MIN_FORECAST_PERIODS = 12


# ----------------------------------------------------------------------
# ABC analysis
# ----------------------------------------------------------------------
def abc_analysis(df, cat, val=None, agg="sum", a_cut=0.80, b_cut=0.95):
    """Class A = the leading categories that make up the first `a_cut` of the total, B = up to `b_cut`, C = the rest.

    A category belongs to the class in which its running share STARTS, so the item that crosses a cut-off is kept in
    the better class. Zero and negative totals cannot be shared out and are listed as 'n/a'."""
    if not (0 < a_cut < b_cut <= 1):
        raise ValueError("The A cut-off must be above 0 and below the B cut-off, which must not exceed 100%.")
    if agg not in AGGS:
        raise ValueError(f"Unknown aggregation: {agg}")
    d = df.dropna(subset=[cat])
    if val is None:
        g = d.groupby(cat).size().astype(float)
    else:
        g = _agg_series(d.groupby(cat)[val], agg).astype(float)
    g = g.dropna()
    warnings = []
    pos = g[g > 0].sort_values(ascending=False)
    bad = g[g <= 0]
    if len(bad):
        warnings.append(f"{len(bad)} categor{'y has' if len(bad) == 1 else 'ies have'} a zero or negative total and "
                        "cannot be classified (shown as n/a).")
    if len(pos) < 3:
        warnings.append("Fewer than 3 categories have a positive total, so the classes are not meaningful.")
    total = float(pos.sum())
    t = pd.DataFrame({"Category": pos.index.astype(str), "Value": pos.values})
    if total:
        t["Share"] = t["Value"] / total
        t["Cumulative share"] = t["Share"].cumsum()
        before = t["Cumulative share"] - t["Share"]
        t["Class"] = np.where(before < a_cut - 1e-12, "A", np.where(before < b_cut - 1e-12, "B", "C"))
    else:
        t["Share"], t["Cumulative share"], t["Class"] = np.nan, np.nan, "n/a"
    t.insert(0, "Rank", range(1, len(t) + 1))
    if len(bad):
        t = pd.concat([t, pd.DataFrame({"Rank": np.nan, "Category": bad.index.astype(str), "Value": bad.values,
                                        "Share": np.nan, "Cumulative share": np.nan, "Class": "n/a"})],
                      ignore_index=True)
    summ = []
    n_items = max(1, len(pos))
    for c in ("A", "B", "C"):
        sub = t[t["Class"] == c]
        summ.append(dict(Class=c, Categories=len(sub), **{"% of categories": len(sub) / n_items},
                         Value=float(sub["Value"].sum()), **{"% of value": float(sub["Value"].sum()) / total if total else np.nan}))
    return dict(table=t, summary=pd.DataFrame(summ), warnings=warnings, total=total,
                cuts=(a_cut, b_cut))


# ----------------------------------------------------------------------
# cohorts and retention
# ----------------------------------------------------------------------
def _periods(df, customer, date_col, gran):
    d = df[[customer, date_col]].copy()
    d[date_col] = _as_dates(d[date_col])
    d = d.dropna()
    freq = GRANULARITY[gran]
    p = d[date_col].dt.to_period(freq)
    return d.assign(__p=pd.PeriodIndex(p).asi8), freq


def cohort_analysis(df, customer, date_col, gran="Month", value=None, max_cohorts=24, max_periods=12):
    """Customers grouped by the period of their first activity. Cells for periods that have not happened yet are
    left empty (NaN), never shown as 0% retention."""
    warnings = []
    if gran not in ("Week", "Month", "Quarter"):
        raise ValueError("Cohorts work on Week, Month or Quarter.")
    d, freq = _periods(df, customer, date_col, gran)
    if d.empty:
        return dict(counts=pd.DataFrame(), retention=pd.DataFrame(), sizes=pd.Series(dtype=int), average=pd.Series(dtype=float),
                    revenue=None, warnings=["No rows have both a customer and a valid date."])
    d = d.assign(__v=df.loc[d.index, value].to_numpy() if value else 1.0)
    first = d.groupby(customer)["__p"].transform("min")
    d["__c"], d["__i"] = first, d["__p"] - first
    last = int(d["__p"].max())
    cohorts = sorted(d["__c"].unique())
    if len(cohorts) > max_cohorts:
        warnings.append(f"Showing the most recent {max_cohorts} of {len(cohorts)} cohorts.")
        cohorts = cohorts[-max_cohorts:]
    d = d[d["__c"].isin(cohorts)]
    counts = d.groupby(["__c", "__i"])[customer].nunique().unstack(fill_value=0).reindex(cohorts)
    width = min(int(counts.columns.max()) + 1, max_periods)
    counts = counts.reindex(columns=range(width), fill_value=0)
    observed = pd.DataFrame({i: [(c + i) <= last for c in cohorts] for i in range(width)}, index=counts.index)
    counts = counts.where(observed)                                    # not yet happened -> NaN
    sizes = counts[0].astype(int)
    retention = counts.div(sizes, axis=0)
    seen_sizes = pd.DataFrame({i: sizes.where(observed[i]) for i in range(width)})
    average = counts.sum() / seen_sizes.sum()
    labels = [str(pd.Period(ordinal=int(c), freq=freq)) for c in cohorts]
    for fr in (counts, retention, observed):
        fr.index = labels
    sizes.index = labels
    rev = None
    if value:
        rev = d.groupby(["__c", "__i"])["__v"].sum().unstack(fill_value=0).reindex(cohorts).reindex(columns=range(width), fill_value=0)
        rev = rev.where(observed.to_numpy())
        rev.index = labels
    counts.columns = retention.columns = [f"{gran} {i}" for i in range(width)]
    average.index = counts.columns
    if rev is not None:
        rev.columns = counts.columns
    n_cust = int(sizes.sum())
    if n_cust < 30:
        warnings.append(f"Only {n_cust} customers in these cohorts, so the percentages swing widely.")
    if len(cohorts) < 3:
        warnings.append("Fewer than 3 cohorts, so there is little to compare.")
    once = int((d.groupby(customer).size() == 1).sum())
    if once and once == d[customer].nunique():
        warnings.append("Every customer appears only once, so there is no repeat behaviour to measure.")
    return dict(counts=counts, retention=retention, sizes=sizes, average=average, revenue=rev, warnings=warnings,
                customers=n_cust)


def customer_retention(df, customer, date_col, gran="Month"):
    """Per period: Active = New + Retained + Returning, and previous Active = Retained + Churned."""
    d, freq = _periods(df, customer, date_col, gran)
    if d.empty:
        return dict(table=pd.DataFrame(), warnings=["No rows have both a customer and a valid date."])
    pairs = d[[customer, "__p"]].drop_duplicates()
    first = pairs.groupby(customer)["__p"].transform("min")
    pairs = pairs.assign(__new=pairs["__p"] == first)
    prev = pairs[[customer, "__p"]].assign(__p=lambda x: x["__p"] + 1).assign(__had=True)
    pairs = pairs.merge(prev, on=[customer, "__p"], how="left")
    pairs["__had"] = pairs["__had"].fillna(False).astype(bool)
    allp = range(int(pairs["__p"].min()), int(pairs["__p"].max()) + 1)
    g = pairs.groupby("__p")
    active = g.size().reindex(allp, fill_value=0)
    new = g["__new"].sum().reindex(allp, fill_value=0)
    retained = pairs[pairs["__had"] & ~pairs["__new"]].groupby("__p").size().reindex(allp, fill_value=0)
    returning = active - new - retained
    prev_active = active.shift(1)
    churned = (prev_active - retained).where(prev_active.notna())
    t = pd.DataFrame({"Period": [str(pd.Period(ordinal=int(p), freq=freq)) for p in allp], "Active": active.values,
                      "New": new.values, "Retained": retained.values, "Returning": returning.values,
                      "Churned": churned.values})
    t.loc[0, ["Retained", "Returning"]] = [np.nan, np.nan]
    prev_a = t["Active"].shift(1)
    t["Retention rate"] = np.where(prev_a > 0, t["Retained"] / prev_a, np.nan)
    t["Churn rate"] = np.where(prev_a > 0, t["Churned"] / prev_a, np.nan)
    warnings = []
    if len(t) < 3:
        warnings.append("Fewer than 3 periods, so rates are based on very little history.")
    if t["Active"].iloc[-1] < t["Active"].iloc[:-1].mean() * 0.5 and len(t) > 3:
        warnings.append("The last period has far fewer active customers than usual; it may be incomplete.")
    return dict(table=t, warnings=warnings)


# ----------------------------------------------------------------------
# funnel analysis
# ----------------------------------------------------------------------
def _funnel_table(labels, counts, warnings):
    counts = [int(c) for c in counts]
    t = pd.DataFrame({"Stage": labels, "Count": counts})
    first = counts[0] if counts else 0
    t["% of first stage"] = [c / first if first else np.nan for c in counts]
    t["Conversion from previous"] = [np.nan] + [counts[i] / counts[i - 1] if counts[i - 1] else np.nan
                                                  for i in range(1, len(counts))]
    t["Lost vs previous"] = [np.nan] + [counts[i - 1] - counts[i] for i in range(1, len(counts))]
    if len(counts) > 1 and first:
        worst = int(np.nanargmin(t["Conversion from previous"].to_numpy()[1:])) + 1
        biggest = f"{labels[worst - 1]} to {labels[worst]}"
    else:
        biggest = None
    overall = counts[-1] / first if first and counts else np.nan
    return dict(table=t, overall_conversion=overall, biggest_drop=biggest, warnings=warnings)


def funnel_by_stage_column(df, stage_col, stages, id_col=None, strict=True):
    """Counts per ordered stage. With id_col the unit is distinct ids (people); strict=True means an id counts at a
    stage only if it also reached every earlier stage. Without id_col it counts rows."""
    stages = [str(s) for s in stages]
    if len(stages) < 2:
        raise ValueError("A funnel needs at least two stages.")
    d = df.dropna(subset=[stage_col]).copy()
    d[stage_col] = d[stage_col].astype(str)
    warnings = []
    missing = [s for s in stages if s not in set(d[stage_col])]
    if missing:
        warnings.append("No rows for stage(s): " + ", ".join(missing) + ".")
    if id_col:
        pres = pd.crosstab(d[id_col], d[stage_col]).reindex(columns=stages, fill_value=0) > 0
        arr = pres.to_numpy()
        if strict:
            arr = np.logical_and.accumulate(arr, axis=1)
        counts = arr.sum(axis=0)
        unit = "distinct " + str(id_col)
    else:
        counts = [int((d[stage_col] == s).sum()) for s in stages]
        unit = "rows"
        warnings.append("No id column chosen: this counts rows, not people, and cannot check that the same "
                        "person went through every stage.")
    res = _funnel_table(stages, counts, warnings)
    c = list(res["table"]["Count"])
    if any(c[i] > c[i - 1] for i in range(1, len(c))):
        res["warnings"].append("A later stage has more than the stage before it, so these stages are not a strict "
                               "sequence (or the data is incomplete).")
    res["unit"] = unit
    return res


def funnel_by_columns(df, columns, strict=True):
    """Each column is one stage; a row reaches the stage when the cell is filled (non-empty, not 0, not False)."""
    if len(columns) < 2:
        raise ValueError("A funnel needs at least two stages.")

    def reached(s):
        if pd.api.types.is_bool_dtype(s):
            return s.fillna(False)
        if pd.api.types.is_numeric_dtype(s):
            return s.notna() & (s != 0)
        return s.notna() & (s.astype(str).str.strip() != "")
    arr = np.column_stack([reached(df[c]).to_numpy() for c in columns])
    if strict:
        arr = np.logical_and.accumulate(arr, axis=1)
    res = _funnel_table([str(c) for c in columns], arr.sum(axis=0), [])
    c = list(res["table"]["Count"])
    if not strict and any(c[i] > c[i - 1] for i in range(1, len(c))):
        res["warnings"].append("A later stage has more rows than the stage before it.")
    res["unit"] = "rows"
    return res


# ----------------------------------------------------------------------
# custom measures
# ----------------------------------------------------------------------
FILTER_OPS = ("=", "!=", ">", ">=", "<", "<=", "in", "contains")
MEASURE_TYPES = ("agg", "ratio", "expr", "pct_total")
FORMATS = ("number", "currency", "percent")
_REF = re.compile(r"\[([^\]]+)\]")


def _apply_filters(df, filters):
    d = df
    for f in filters or []:
        c, op, v = f["col"], f["op"], f.get("value")
        if c not in d.columns:
            raise ValueError(f"Filter column '{c}' is not in the data.")
        s = d[c]
        if op in ("=", "!=", "in", "contains"):
            if op == "in":
                vals = {str(x).strip() for x in (v if isinstance(v, (list, tuple)) else str(v).split(","))}
                m = s.astype(str).str.strip().isin(vals)
            elif op == "contains":
                m = s.astype(str).str.contains(str(v), case=False, regex=False, na=False)
            else:
                m = s.astype(str).str.strip() == str(v).strip()
                if pd.api.types.is_numeric_dtype(s):
                    try:
                        m = s == float(v)
                    except (TypeError, ValueError):
                        pass
                m = m if op == "=" else ~m
        elif op in (">", ">=", "<", "<="):
            x = pd.to_numeric(s, errors="coerce")
            try:
                n = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"'{v}' is not a number (filter on {c}).")
            m = {">": x > n, ">=": x >= n, "<": x < n, "<=": x <= n}[op]
        else:
            raise ValueError(f"Unknown filter: {op}")
        d = d[m.fillna(False)]
    return d


def _deps(spec):
    t = spec["type"]
    if t == "ratio":
        return [spec["num"], spec["den"]]
    if t == "expr":
        return _REF.findall(spec["expr"])
    if t == "pct_total":
        return [spec["measure"]]
    return []


def validate_measures(specs, df=None):
    """List of problems (empty list = fine)."""
    errs, names = [], [s.get("name") for s in specs]
    for i, s in enumerate(specs):
        n = s.get("name")
        if not n or not str(n).strip():
            errs.append(f"Measure {i + 1} has no name.")
            continue
        if names.count(n) > 1:
            errs.append(f"The name '{n}' is used more than once.")
        t = s.get("type")
        if t not in MEASURE_TYPES:
            errs.append(f"'{n}': unknown type '{t}'.")
            continue
        if t == "agg":
            if s.get("agg") not in AGGS:
                errs.append(f"'{n}': unknown aggregation '{s.get('agg')}'.")
            if s.get("agg") != "count" or s.get("col"):
                if not s.get("col"):
                    errs.append(f"'{n}': choose a column.")
            if df is not None and s.get("col") and s["col"] not in df.columns:
                errs.append(f"'{n}': column '{s['col']}' is not in the data.")
            if s.get("agg") in ("sum", "mean", "median", "min", "max") and df is not None and s.get("col") in df.columns \
                    and not pd.api.types.is_numeric_dtype(df[s["col"]]):
                errs.append(f"'{n}': {s['agg']} needs a numeric column, '{s['col']}' is not.")
            for f in s.get("filters") or []:
                if f.get("op") not in FILTER_OPS:
                    errs.append(f"'{n}': unknown filter operator '{f.get('op')}'.")
        for dep in _deps(s):
            if dep not in names:
                errs.append(f"'{n}' uses '{dep}', which is not a measure.")
        if t == "expr" and not s.get("expr"):
            errs.append(f"'{n}': type a formula.")
        if s.get("format", "number") not in FORMATS:
            errs.append(f"'{n}': unknown format.")
    if not errs:
        try:
            _order(specs)
        except ValueError as exc:
            errs.append(str(exc))
    return errs


def _order(specs):
    by = {s["name"]: s for s in specs}
    done, out, stack = set(), [], []

    def visit(n):
        if n in done:
            return
        if n in stack:
            raise ValueError("Measures refer to each other in a circle: " + " -> ".join(stack + [n]))
        stack.append(n)
        for dep in _deps(by[n]):
            visit(dep)
        stack.pop()
        done.add(n)
        out.append(by[n])
    for s in specs:
        visit(s["name"])
    return out


def evaluate_measures(df, specs, by=None):
    """Evaluate measures in dependency order. Returns a DataFrame: one row, or one row per group when `by` is given.
    A filter inside a measure applies to that measure only (like CALCULATE); groups with no matching rows get 0 for
    sum/count/nunique and empty for the others. Division by zero gives an empty cell, never an infinity."""
    errs = validate_measures(specs, df)
    if errs:
        raise ValueError(errs[0])
    keys = [by] if isinstance(by, str) else list(by or [])
    for k in keys:
        if k not in df.columns:
            raise ValueError(f"Group column '{k}' is not in the data.")
    if keys:
        base = df[keys].drop_duplicates().dropna().sort_values(keys).reset_index(drop=True)
        idx = pd.MultiIndex.from_frame(base) if len(keys) > 1 else pd.Index(base[keys[0]])
    else:
        idx = pd.Index([0])
    res = pd.DataFrame(index=idx)

    for s in _order(specs):
        n, t = s["name"], s["type"]
        if t == "agg":
            d = _apply_filters(df, s.get("filters"))
            col, agg = s.get("col"), s["agg"]
            if keys:
                g = d.groupby(keys if len(keys) > 1 else keys[0])
                ser = g.size() if (agg == "count" and not col) else g[col].agg(agg)
                if len(keys) == 1:
                    ser.index.name = keys[0]
                ser = ser.reindex(idx)
            else:
                v = len(d) if (agg == "count" and not col) else d[col].agg(agg)
                ser = pd.Series([v], index=idx)
            if agg in ("sum", "count", "nunique"):
                ser = ser.fillna(0)
            res[n] = pd.to_numeric(ser, errors="coerce").astype(float)
        elif t == "ratio":
            den = res[s["den"]].replace(0, np.nan)
            res[n] = res[s["num"]] / den
            if s.get("as_percent"):
                res[n] = res[n] * 100
        elif t == "expr":
            refs = {}

            def sub(m):
                key = f"m{len(refs)}"
                refs[key] = res[m.group(1)].to_numpy()
                return f"[{key}]"
            expr = _REF.sub(sub, s["expr"])
            frame = pd.DataFrame(refs, index=res.index)
            try:
                out = tools.safe_calc(frame, expr)
            except ValueError as exc:
                raise ValueError(f"'{n}': {exc}")
            res[n] = pd.to_numeric(out, errors="coerce").replace([np.inf, -np.inf], np.nan).astype(float)
        elif t == "pct_total":
            if not keys:
                raise ValueError(f"'{n}': a percent of total needs a grouping column.")
            tot = res[s["measure"]].sum()
            res[n] = res[s["measure"]] / tot * 100 if tot else np.nan
    out = res.reset_index() if keys else res.reset_index(drop=True)
    cols = [s["name"] for s in specs]
    return out[[*keys, *cols]] if keys else out[cols]


def format_measure(v, fmt="number", prefix="₹"):
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return "n/a"
    if fmt == "percent":
        return f"{v:,.1f}%"
    if fmt == "currency":
        return f"{prefix}{v:,.2f}"
    return f"{v:,.2f}" if abs(v) < 1000 and v != int(v) else f"{v:,.0f}"


def measures_to_json(specs):
    return json.dumps({"app": "DataPilot AI", "kind": "measures", "version": 1, "measures": specs}, indent=2, default=str)


def measures_from_json(text):
    try:
        data = json.loads(text)
    except Exception:
        raise ValueError("That is not a valid measures file.")
    items = data.get("measures") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("The file has no list of measures.")
    keep = ("name", "type", "agg", "col", "filters", "num", "den", "expr", "measure", "format", "as_percent")
    clean = [{k: v for k, v in m.items() if k in keep} for m in items if isinstance(m, dict)]
    errs = validate_measures(clean)
    if errs:
        raise ValueError(errs[0])
    return clean


# ----------------------------------------------------------------------
# column guesses for the UI
# ----------------------------------------------------------------------
CUSTOMER_HINTS = ("customer", "client", "user", "buyer", "member", "cust", "account")


def guess_customer_column(columns):
    for h in CUSTOMER_HINTS:
        for c in columns:
            if h in str(c).lower():
                return c
    return None
