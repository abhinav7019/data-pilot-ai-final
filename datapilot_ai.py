"""
datapilot_ai.py - a tool-using data analyst for DataPilot AI
============================================================
Workflow (matches the product spec):
    1 understand the question   2 inspect the schema   3 pick the relevant columns   4 write a plan
    5 choose approved tools     6 execute on the real data (DuckDB)   7 verify   8 explain   9 suggest charts

The language model never touches the data and never writes Python. It only *plans*: it chooses from a
fixed list of tools and fills in column names, and every column name is checked against the real schema.
All numbers come from the tools. The explanation is then checked: numbers that are not in the computed
results are flagged.

Privacy: with an online model nothing leaves the computer unless the person agreed (see `Consent`):
    schema   -> column names and types (never values) are sent so the model can plan
    results  -> the small result tables the tools computed are sent so the model can explain them
Sample rows are never sent. A local model (Ollama) needs no consent.

No Streamlit code in here. `llm` is any function llm(system, user) -> str.
"""

import json
import math
import re
from dataclasses import dataclass, field

import pandas as pd

import datapilot_data as dd
import datapilot_sql as sq

MAX_STEPS = 5
RESULT_ROWS_FOR_EXPLAIN = 20


class AIError(ValueError):
    """A plan or tool problem that can be explained to the person."""


@dataclass
class Consent:
    online: bool = False         # is the chosen model an online service?
    schema: bool = False         # may column names / types be sent?
    results: bool = False        # may the computed result tables be sent?


@dataclass
class ToolResult:
    tool: str
    title: str
    df: pd.DataFrame
    summary: str
    args: dict = field(default_factory=dict)
    sql: str = ""
    chart: dict = None            # {"kind": "bar"|"line"|"table", "x": col, "y": col}
    checks: list = field(default_factory=list)   # [(ok, message)]
    error: str = ""
    method: str = ""              # how the number was produced, in plain words


@dataclass
class Answer:
    question: str
    plan_source: str = "rules"            # "model" or "rules"
    reasoning: str = ""
    results: list = field(default_factory=list)
    explanation: str = ""
    explanation_source: str = "template"
    warnings: list = field(default_factory=list)
    sent_online: list = field(default_factory=list)
    recommendations: list = field(default_factory=list)   # evidence-backed suggestions (datapilot_advice)


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def fmt(x):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "n/a"
    if isinstance(x, (int,)) and not isinstance(x, bool):
        return f"{x:,}"
    try:
        x = float(x)
    except (TypeError, ValueError):
        return str(x)
    if abs(x) >= 1000:
        return f"{x:,.0f}"
    if abs(x) >= 100:
        return f"{x:,.1f}"
    return f"{x:,.2f}".rstrip("0").rstrip(".") if x != int(x) else f"{int(x):,}"


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip()


def resolve_col(ds, name, kinds=None, required=True):
    """Match a column name from the model/person to a real column (exact, case-insensitive, or close)."""
    if name is None or str(name).strip() in ("", "*", "null", "None"):
        if required:
            raise AIError("A column name is missing.")
        return None
    pool = [c for c in ds.columns if not kinds or ds.kinds[c] in kinds]
    name = str(name)
    if name in pool:
        return name
    low = {c.lower(): c for c in pool}
    if name.lower() in low:
        return low[name.lower()]
    nn = {_norm(c): c for c in pool}
    if _norm(name) in nn:
        return nn[_norm(name)]
    import difflib
    close = difflib.get_close_matches(_norm(name), list(nn), n=1, cutoff=0.8)
    if close:
        return nn[close[0]]
    want = f" ({'/'.join(kinds)} column)" if kinds else ""
    raise AIError(f"There is no column called '{name}'{want}. Columns: " + ", ".join(pool[:25]))


def derived_parts(ds, value):
    """('Revenue', 'Cost') when `value` is a derived measure written 'Revenue - Cost' (two numeric columns), else None."""
    if not value or value in ds.columns:
        return None
    s = str(value)
    for m in re.finditer(r"\s[-\u2212]\s", s):
        a, b = s[:m.start()].strip(), s[m.end():].strip()
        if a in ds.columns and b in ds.columns and ds.kinds.get(a) == "number" and ds.kinds.get(b) == "number" and a != b:
            return a, b
    return None


def resolve_measure(ds, v, required=True):
    """A numeric column, or a difference of two numeric columns ('Revenue - Cost'): a derived measure."""
    if v is None or str(v).strip() in ("", "*", "null", "None"):
        if required:
            raise AIError("A column name is missing.")
        return None
    try:
        return resolve_col(ds, v, ("number",))
    except AIError as first:
        s = str(v)
        for m in re.finditer(r"\s[-\u2212]\s", s):
            try:
                a = resolve_col(ds, s[:m.start()], ("number",))
                b = resolve_col(ds, s[m.end():], ("number",))
            except AIError:
                continue
            if a != b:
                return f"{a} - {b}"
        raise first


def measure_label(ds, value, how="sum"):
    parts = derived_parts(ds, value)
    if parts:
        return f"{parts[0]} minus {parts[1]}"
    return f"{how} of {value}" if value else "number of rows"


def _expr(ds, value, how, cond=None):
    """SQL aggregate for a column, or for a derived measure (only 'sum': total of one minus total of the other).
    `cond` adds an aggregate FILTER (WHERE ...)."""
    f = f" FILTER (WHERE {cond})" if cond else ""
    parts = derived_parts(ds, value)
    if parts:
        if str(how).lower() != "sum":
            raise AIError(f"A derived measure ('{value}') can only be summed, not '{how}'.")
        a, b = (dd.qi(x) for x in parts)
        return f"(sum({a}){f} - sum({b}){f})"
    if cond:
        a = _agg(how)
        if value is None:
            return f"count(*){f}"
        c = dd.qi(value)
        return (f"count(DISTINCT {c}){f}" if a == "count_distinct" else f"{a}({c}){f}")
    return _agg_expr(value, how)


def _total(ds, value, how):
    parts = derived_parts(ds, value)
    if parts:
        return (ds.aggregate(parts[0], "sum") or 0) - (ds.aggregate(parts[1], "sum") or 0)
    return ds.aggregate(value, how)


def _agg(how):
    how = str(how or "sum").lower()
    if how not in dd.AGGS:
        raise AIError(f"Unsupported calculation '{how}'. Use: sum, mean, median, count, min, max, distinct.")
    return "count_distinct" if how == "distinct" else dd.AGGS[how]


def _agg_expr(value, how):
    a = _agg(how)
    if value is None:
        return "count(*)"
    c = dd.qi(value)
    return f"count(DISTINCT {c})" if a == "count_distinct" else f"{a}({c})"


def _int(v, lo, hi, default):
    try:
        v = int(float(v))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _rounded(df, n=4):
    """Round numeric columns only (dates and text are left alone)."""
    out = df.copy()
    num = out.select_dtypes("number").columns
    out[num] = out[num].round(n)
    return out


def _run(ds, sql, limit=1000):
    return sq.run(ds.source, sql, limit=limit, timeout=30).df


# ----------------------------------------------------------------------
# Approved tools. Each returns a ToolResult. Arguments arrive already validated by `validate_args`.
# ----------------------------------------------------------------------
def tool_overview(ds):
    s = ds.summary()
    n_cols = len(s)
    empty = int((s["empty"] > 0).sum())
    worst = s.sort_values("empty %", ascending=False).head(1)
    txt = (f"The data has {ds.n_rows:,} rows and {n_cols} columns ({len(ds.numeric)} numeric, {len(ds.dates)} date, "
           f"{len(ds.text)} text). {empty} column(s) contain empty cells")
    if empty and float(worst["empty %"].iloc[0]) > 0:
        txt += f"; the emptiest is '{worst['column'].iloc[0]}' ({worst['empty %'].iloc[0]}% empty)"
    cols = ["column", "type", "empty %", "distinct (≈)"] + [c for c in ("min", "max", "mean", "sum", "first date", "last date") if c in s.columns]
    return ToolResult("overview", "Dataset overview", s[cols], txt + ".", {}, "", {"kind": "table"})


def tool_aggregate(ds, value=None, how="sum"):
    expr = _expr(ds, value, how)
    sql = f"SELECT {expr} AS result FROM data"
    df = _run(ds, sql)
    label = measure_label(ds, value, how)
    return ToolResult("aggregate", f"Total: {label}", df, f"The {label} over all {ds.n_rows:,} rows is {fmt(df['result'].iloc[0])}.",
                      {"value": value, "how": how}, sql, {"kind": "table"})


def tool_top_n(ds, by, value=None, how="sum", n=5, descending=True):
    expr = _expr(ds, value, how)
    order = "DESC" if descending else "ASC"
    sql = (f"SELECT {dd.qi(by)} AS {dd.qi(by)}, {expr} AS result, count(*) AS rows\nFROM data\nGROUP BY 1\n"
           f"ORDER BY result {order} NULLS LAST\nLIMIT {n}")
    df = _run(ds, sql)
    measure = measure_label(ds, value, how)
    word = "Top" if descending else "Bottom"
    if df.empty:
        return ToolResult("top_n", f"{word} {n} {by}", df, "No groups were found.", {}, sql)
    lead = df.iloc[0]
    txt = (f"{word} {len(df)} '{by}' values by {measure}. First is {lead[by]} with {fmt(lead['result'])}"
           + (f"; last shown is {df.iloc[-1][by]} with {fmt(df.iloc[-1]['result'])}." if len(df) > 1 else "."))
    return ToolResult("top_n", f"{word} {len(df)} {by} by {measure}", df, txt,
                      dict(by=by, value=value, how=how, n=n, descending=descending), sql,
                      {"kind": "bar", "x": by, "y": "result"})


def tool_compare(ds, by, value=None, how="sum"):
    r = tool_top_n(ds, by, value, how, n=30, descending=True)
    df = r.df
    if how in ("sum", "count") and not df.empty:
        total = _total(ds, value, how)
        if total:
            df = df.assign(**{"share %": (100 * df["result"] / total).round(1)})
    r.df, r.tool, r.title = df, "compare", f"{by} compared by {how if value else 'count'} of {value or 'rows'}"
    if not df.empty and "share %" in df.columns:
        covered = min(100.0, 100 * float(df["result"].sum()) / total) if total else float(df["share %"].sum())
        r.summary += f" The shown groups cover {covered:.1f}% of the total."
    return r


def tool_trend(ds, date, value=None, how="sum", grain="month"):
    if grain not in ("day", "week", "month", "quarter", "year"):
        grain = "month"
    expr = _expr(ds, value, how)
    sql = (f"SELECT date_trunc('{grain}', {dd.qi(date)}) AS period, {expr} AS result, count(*) AS rows\nFROM data\n"
           f"WHERE {dd.qi(date)} IS NOT NULL\nGROUP BY 1\nORDER BY 1")
    df = _run(ds, sql, limit=5000)
    if df.empty:
        return ToolResult("trend", "Trend", df, "There are no dated rows.", {}, sql)
    df["change"] = df["result"].diff()
    df["growth %"] = (df["result"].pct_change() * 100).replace([float("inf"), float("-inf")], pd.NA).round(1)
    hi, lo = df.loc[df["result"].idxmax()], df.loc[df["result"].idxmin()]
    measure = measure_label(ds, value, how)
    txt = (f"By {grain}, {measure} peaked in {_period_label(hi['period'], grain)} at {fmt(hi['result'])} and was lowest in "
           f"{_period_label(lo['period'], grain)} at {fmt(lo['result'])}.")
    if len(df) >= 2 and pd.notna(df["growth %"].iloc[-1]):
        txt += f" The latest {grain} changed by {df['growth %'].iloc[-1]}% versus the one before."
    return ToolResult("trend", f"{measure.capitalize()} by {grain}", df, txt,
                      dict(date=date, value=value, how=how, grain=grain), sql,
                      {"kind": "line", "x": "period", "y": "result"})


def tool_outliers(ds, column, method="iqr", n=20):
    c = dd.qi(column)
    if method == "zscore":
        bounds = (f"SELECT avg({c}) - 3 * stddev_samp({c}) AS lo, avg({c}) + 3 * stddev_samp({c}) AS hi FROM data")
    else:
        method = "iqr"
        bounds = (f"SELECT quantile_cont({c}, 0.25) - 1.5 * (quantile_cont({c}, 0.75) - quantile_cont({c}, 0.25)) AS lo, "
                  f"quantile_cont({c}, 0.75) + 1.5 * (quantile_cont({c}, 0.75) - quantile_cont({c}, 0.25)) AS hi FROM data")
    b = _run(ds, bounds).iloc[0]
    lo, hi = float(b["lo"]), float(b["hi"])
    cnt = int(_run(ds, f"SELECT count(*) AS n FROM data WHERE {c} < {lo!r} OR {c} > {hi!r}")["n"].iloc[0])
    sql = (f"SELECT *\nFROM data\nWHERE {c} < {lo!r} OR {c} > {hi!r}\n"
           f"ORDER BY greatest({lo!r} - {c}, {c} - {hi!r}) DESC\nLIMIT {n}")
    df = _run(ds, sql)
    pct = 100 * cnt / max(ds.n_rows, 1)
    txt = (f"Using the {'3-standard-deviation' if method == 'zscore' else 'IQR (1.5 x)'} rule, normal values of '{column}' "
           f"lie between {fmt(lo)} and {fmt(hi)}. {cnt:,} rows ({pct:.2f}%) fall outside; the {len(df)} most extreme are shown. "
           "Unusual does not mean wrong: check each one.")
    return ToolResult("outliers", f"Unusual values in {column}", df, txt, dict(column=column, method=method, n=n), sql,
                      {"kind": "table"})


def tool_inactive(ds, entity, date, days=90, n=50):
    e, d = dd.qi(entity), dd.qi(date)
    mx = _run(ds, f"SELECT max({d}) AS m FROM data").iloc[0]["m"]
    if pd.isna(mx):
        return ToolResult("inactive", "Inactive", pd.DataFrame(), "There are no dates in that column.", {}, "")
    sql = (f"WITH last AS (\n  SELECT {e} AS {e}, max({d}) AS last_date, count(*) AS rows\n  FROM data WHERE {e} IS NOT NULL GROUP BY 1\n)\n"
           f"SELECT *, date_diff('day', last_date, (SELECT max({d}) FROM data)) AS days_since\nFROM last\n"
           f"WHERE date_diff('day', last_date, (SELECT max({d}) FROM data)) > {days}\nORDER BY last_date\nLIMIT {n}")
    df = _run(ds, sql)
    total = int(_run(ds, f"SELECT count(DISTINCT {e}) AS n FROM data")["n"].iloc[0])
    cnt = int(_run(ds, f"SELECT count(*) AS n FROM (SELECT {e} FROM data WHERE {e} IS NOT NULL GROUP BY 1 "
                       f"HAVING date_diff('day', max({d}), (SELECT max({d}) FROM data)) > {days})")["n"].iloc[0])
    txt = (f"{cnt:,} of {total:,} distinct '{entity}' values have no activity in the {days} days before the latest date in the "
           f"data ({str(mx)[:10]}). The {len(df)} longest inactive are listed. 'Recent' is measured from the data's latest date, "
           "not from today.")
    return ToolResult("inactive", f"{entity} inactive for {days}+ days", df, txt, dict(entity=entity, date=date, days=days, n=n),
                      sql, {"kind": "table"})


def tool_describe(ds, column):
    if ds.kinds[column] == "number":
        s = ds.summary()
        row = s[s["column"] == column].iloc[0]
        df = pd.DataFrame({"statistic": ["rows", "empty", "min", "median", "mean", "max", "std", "sum"],
                           "value": [row["rows"], row["empty"], row["min"], row["median"], row["mean"], row["max"],
                                     row["std"], row["sum"]]})
        txt = (f"'{column}': mean {fmt(row['mean'])}, median {fmt(row['median'])}, range {fmt(row['min'])} to "
               f"{fmt(row['max'])}, {fmt(row['empty'])} empty cells.")
        return ToolResult("describe", f"About {column}", df, txt, {"column": column}, "", {"kind": "table"})
    sql = f"SELECT {dd.qi(column)} AS value, count(*) AS rows FROM data GROUP BY 1 ORDER BY rows DESC NULLS LAST LIMIT 15"
    df = _run(ds, sql)
    d = int(_run(ds, f"SELECT count(DISTINCT {dd.qi(column)}) AS n FROM data")["n"].iloc[0])
    txt = f"'{column}' has {d:,} distinct values. Most common: {df.iloc[0]['value']} ({fmt(df.iloc[0]['rows'])} rows)." if len(df) else "Empty."
    return ToolResult("describe", f"About {column}", df, txt, {"column": column}, sql, {"kind": "bar", "x": "value", "y": "rows"})


def tool_correlate(ds, columns=None):
    cols = [c for c in (columns or ds.numeric)][:8]
    if len(cols) < 2:
        raise AIError("Correlation needs at least two numeric columns.")
    parts = [f"corr({dd.qi(a)}, {dd.qi(b)}) AS c_{i}_{j}" for i, a in enumerate(cols) for j, b in enumerate(cols) if j > i]
    row = _run(ds, "SELECT " + ", ".join(parts) + " FROM data").iloc[0]
    recs = [{"column A": a, "column B": b, "correlation": round(float(row[f"c_{i}_{j}"]), 3)}
            for i, a in enumerate(cols) for j, b in enumerate(cols) if j > i and pd.notna(row[f"c_{i}_{j}"])]
    df = pd.DataFrame(recs).sort_values("correlation", key=lambda s: -s.abs()) if recs else pd.DataFrame()
    if df.empty:
        return ToolResult("correlate", "Correlation", df, "No correlations could be computed.", {}, "")
    top = df.iloc[0]
    txt = (f"The strongest linear relationship is between '{top['column A']}' and '{top['column B']}' "
           f"(correlation {top['correlation']}). Correlation shows that values move together, not that one causes the other.")
    return ToolResult("correlate", "Correlations between numeric columns", df, txt, {"columns": cols}, "", {"kind": "table"})


def tool_sql(ds, query):
    res = sq.run(ds.source, query, limit=500, timeout=30)
    txt = f"The query returned {res.rows:,} row(s){' (more rows exist; showing the first 500)' if res.truncated else ''}."
    return ToolResult("sql", "Custom SQL", res.df, txt, {"query": query}, res.sql, {"kind": "table"})


# name -> (function, {param: spec}, description for the planner)
# ----------------------------------------------------------------------
# Phase 4 tools: why did it change (drivers) and how often does it happen (rate)
# ----------------------------------------------------------------------
PARTIAL_BELOW = 0.90        # a period is treated as unfinished when the data covers less than this share of its days
_PERIOD_STEP = {"day": pd.DateOffset(days=1), "week": pd.DateOffset(weeks=1), "month": pd.DateOffset(months=1),
                "quarter": pd.DateOffset(months=3), "year": pd.DateOffset(years=1)}


def _period_label(ts, grain):
    ts = pd.Timestamp(ts)
    if grain == "month":
        return ts.strftime("%b %Y")
    if grain == "quarter":
        return f"{ts.year} Q{(ts.month - 1) // 3 + 1}"
    if grain == "year":
        return str(ts.year)
    if grain == "week":
        return "week of " + ts.strftime("%d %b %Y")
    return ts.strftime("%d %b %Y")


def _ts_literal(ts):
    return "TIMESTAMP '" + pd.Timestamp(ts).strftime("%Y-%m-%d %H:%M:%S") + "'"


def _drivers_core(ds, date, by, value=None, grain="month", n=5):
    """Where did the change between two periods come from? Splits the change of a total between the latest complete
    period and the one before it across the groups of `by`. It shows WHERE the change happened, not why."""
    if grain not in ("day", "week", "month", "quarter", "year"):
        grain = "month"
    how = "sum" if value else "count"
    d, b = dd.qi(date), dd.qi(by)
    expr_all = _expr(ds, value, how)
    ser = _run(ds, f"SELECT date_trunc('{grain}', {d}) AS period, {expr_all} AS result\nFROM data\nWHERE {d} IS NOT NULL\n"
                   "GROUP BY 1\nORDER BY 1", limit=5000)
    measure = measure_label(ds, value, how)
    if len(ser) < 2:
        return ToolResult("drivers", f"What changed in {measure}", ser, "There are fewer than two periods of data, so a "
                          "change cannot be compared.", dict(date=date, by=by, value=value, grain=grain, n=n), "")
    ser["period"] = pd.to_datetime(ser["period"])
    mx = pd.Timestamp(_run(ds, f"SELECT max({d}) AS m FROM data").iloc[0]["m"])
    cur = ser["period"].iloc[-1]
    length = (cur + _PERIOD_STEP[grain] - cur).days if hasattr(cur + _PERIOD_STEP[grain] - cur, "days") else 1
    covered = ((mx - cur).days + 1) / max(length, 1)
    partial = grain != "day" and covered < PARTIAL_BELOW             # data reaches less than 90% of the latest period
    if partial and len(ser) >= 3:
        cur = ser["period"].iloc[-2]                       # compare the last two COMPLETE periods
    prev = cur - _PERIOD_STEP[grain]
    prev_days, cur_days = (cur - prev).days, ((cur + _PERIOD_STEP[grain]) - cur).days
    seen_days = min(cur_days, (mx - cur).days + 1) if not partial or len(ser) < 3 else cur_days
    comparable = grain == "day" or (prev_days == cur_days and seen_days >= cur_days)
    lookup = dict(zip(ser["period"], ser["result"]))
    prev_total, cur_total = float(lookup.get(prev, 0) or 0), float(lookup.get(cur, 0) or 0)
    cp, cc = (f"date_trunc('{grain}', {d}) = {_ts_literal(p)}" for p in (prev, cur))
    sql = (f"SELECT {b} AS {b},\n       {_expr(ds, value, how, cp)} AS previous,\n       {_expr(ds, value, how, cc)} AS current\n"
           f"FROM data\nWHERE {d} IS NOT NULL AND ({cp} OR {cc})\nGROUP BY 1")
    g = _run(ds, sql, limit=5000).fillna({"previous": 0, "current": 0})
    g[by] = g[by].where(g[by].notna(), "(empty)")
    g["change"] = g["current"] - g["previous"]
    total_change = cur_total - prev_total
    g = g.sort_values("change", ascending=total_change < 0, kind="stable").reset_index(drop=True)
    top, rest = g.head(n), g.iloc[n:]
    if len(rest):
        other = {by: f"All other ({len(rest)} groups)", "previous": rest["previous"].sum(), "current": rest["current"].sum(),
                 "change": rest["change"].sum()}
        top = pd.concat([top, pd.DataFrame([other])], ignore_index=True)
    top["change %"] = (top["change"] / top["previous"].abs().replace(0, float("nan")) * 100).round(1)
    gross = float(g["change"].abs().sum())
    top["share of movement %"] = (top["change"].abs() / gross * 100).round(1) if gross else float("nan")
    up, down = float(g.loc[g["change"] > 0, "change"].sum()), float(-g.loc[g["change"] < 0, "change"].sum())
    offsetting = bool(up and down and abs(total_change) < 0.5 * max(up, down))
    pl, cl = _period_label(prev, grain), _period_label(cur, grain)
    pct = (total_change / abs(prev_total) * 100) if prev_total else None
    word = "fell" if total_change < 0 else "rose" if total_change > 0 else "did not change"
    txt = f"{measure.capitalize()} {word} from {fmt(prev_total)} in {pl} to {fmt(cur_total)} in {cl}"
    txt += f" ({pct:+.1f}%)." if pct is not None else "."
    lead = top[~top[by].astype(str).str.startswith("All other")].head(3)
    if total_change and len(lead):
        bits = [f"{r[by]} ({fmt(r['change'])})" for _, r in lead.iterrows()]
        txt += f" The groups of '{by}' that moved most in that direction: " + ", ".join(bits) + "."
    if not comparable and grain != "day":
        if seen_days < cur_days:
            txt += (f" Caution: {cl} has data for {seen_days} of its {cur_days} days, so part of the change may only be the "
                    "missing days.")
        if prev_days != cur_days:
            txt += (f" Caution: {pl} has {prev_days} days and {cl} has {cur_days}, so the totals are not perfectly comparable.")
    if offsetting:
        txt += (f" Groups moved in both directions (up {fmt(up)}, down {fmt(down)}), so they partly cancel out in the total; "
                "'share of movement' shows each group's part of all the movement.")
    if partial:
        txt += (f" The latest {grain} ({_period_label(ser['period'].iloc[-1], grain)}) is incomplete (the data reaches less than 90% of it), so it was left out "
                "and the last two complete periods were compared." if len(ser) >= 3 else
                f" Note: the latest {grain} is incomplete (the data reaches less than 90% of it), so this comparison is unfair to it.")
    txt += " This shows where the change happened, not why it happened."
    return ToolResult("drivers", f"What changed in {measure} ({pl} to {cl}) by {by}", top, txt,
                      dict(date=date, by=by, value=value, grain=grain, n=n, periods=[prev.isoformat(), cur.isoformat()],
                           totals=[prev_total, cur_total], partial=bool(partial), offsetting=offsetting,
                           comparable=bool(comparable)), sql,
                      {"kind": "contrib", "x": by, "y": "change"})


AUTO = "auto"
MAX_AUTO_COLUMNS = 6


def _movement_concentration(r):
    """Share of all movement carried by the biggest single group (higher = the change is easier to pin down)."""
    if r.df is None or r.df.empty or "share of movement %" not in r.df.columns:
        return -1.0
    lead = r.df[~r.df.iloc[:, 0].astype(str).str.startswith("All other")]
    return float(lead["share of movement %"].max()) if len(lead) else -1.0


def tool_drivers(ds, date, by=AUTO, value=None, grain="month", n=5):
    """Where did the change come from? With by='auto' several category columns are tried and the one in which the
    change is most concentrated is used; the summary says which columns were checked."""
    if by != AUTO:
        return _drivers_core(ds, date, by, value, grain, n)
    s = ds.summary().set_index("column")
    cands = [c for c in ds.text if 3 <= s.loc[c, "distinct (≈)"] <= 50][:MAX_AUTO_COLUMNS]
    if not cands:
        raise AIError("There is no category column with 3 to 50 different values to split the change by.")
    tried = [_drivers_core(ds, date, c, value, grain, n) for c in cands]
    best = max(tried, key=_movement_concentration)
    if len(cands) > 1:
        best.summary = (f"I checked {len(cands)} columns ({', '.join(cands)}); '{best.args['by']}' shows where the change "
                        "happened most clearly. " + best.summary)
    return best


EVENT_WORDS = ("yes", "y", "true", "t", "1", "returned", "return", "refunded", "refund", "cancelled", "canceled", "cancel",
               "defective", "failed", "fraud")
RATE_NAME_HINTS = ("return", "refund", "cancel", "defect", "fail", "churn", "fraud")


def _event_cond(ds, flag):
    c = dd.qi(flag)
    if ds.kinds[flag] == "number":
        return f"{c} > 0"
    words = ", ".join("'" + w + "'" for w in EVENT_WORDS)
    return f"lower(trim(CAST({c} AS VARCHAR))) IN ({words})"


def _rate_exprs(ds, flag, denominator):
    if denominator:
        return f"sum({dd.qi(flag)})", f"sum({dd.qi(denominator)})"
    return f"count(*) FILTER (WHERE {_event_cond(ds, flag)})", "count(*)"


def tool_rate(ds, by, flag, denominator=None, min_rows=20, n=10, descending=True):
    """Share of rows (or of a total, when `denominator` is given) where `flag` marks an event such as a return,
    per group. Groups with fewer than `min_rows` rows are left out of the ranking: tiny groups give extreme rates."""
    if denominator and ds.kinds[flag] != "number":
        raise AIError("With a denominator the event column must be numeric (for example 'Returned Quantity').")
    ev, base = _rate_exprs(ds, flag, denominator)
    b = dd.qi(by)
    sql = (f"SELECT {b} AS {b}, {ev} AS events, {base} AS base, count(*) AS rows,\n       100.0 * {ev} / nullif({base}, 0) AS rate\n"
           f"FROM data\nWHERE {b} IS NOT NULL\nGROUP BY 1")
    allg = _run(ds, sql, limit=5000)
    overall = _run(ds, f"SELECT {ev} AS e, {base} AS b FROM data").iloc[0]
    overall_rate = 100.0 * overall["e"] / overall["b"] if overall["b"] else float("nan")
    small = int((allg["rows"] < min_rows).sum())
    g = allg[allg["rows"] >= min_rows].sort_values("rate", ascending=not descending, kind="stable").head(n).reset_index(drop=True)
    if g.empty:
        return ToolResult("rate", f"{flag} rate by {by}", g, f"No '{by}' group has at least {min_rows} rows, so no rate is "
                          "reliable enough to rank.", dict(by=by, flag=flag, denominator=denominator, min_rows=min_rows, n=n,
                                                           descending=descending), sql)
    out = g.rename(columns={"rate": "rate %"})
    out["rate %"] = out["rate %"].round(2)
    lead = out.iloc[0]
    txt = (f"Among '{by}' groups with at least {min_rows} rows, {lead[by]} has the {'highest' if descending else 'lowest'} "
           f"'{flag}' rate: {lead['rate %']:.1f}% (" + (f"{fmt(lead['events'])} of a total of {fmt(lead['base'])}" if denominator
                                                       else f"{fmt(int(lead['events']))} of {fmt(int(lead['rows']))} rows") + f"), against {overall_rate:.1f}% overall.")
    if small:
        txt += f" {small} smaller group(s) with fewer than {min_rows} rows were left out because their rates are not reliable."
    return ToolResult("rate", f"'{flag}' rate by {by}", out, txt,
                      dict(by=by, flag=flag, denominator=denominator, min_rows=min_rows, n=n, descending=descending,
                           overall=float(overall_rate)), sql, {"kind": "bar", "x": by, "y": "rate %"})


TOOLS = {
    "overview": (tool_overview, {}, "Rows, columns, types, empty cells for the whole dataset."),
    "aggregate": (tool_aggregate, {"value": "measure?", "how": "agg"},
                  "One total over all rows (sum/mean/median/count/min/max/distinct of a column; no column = count rows)."),
    "top_n": (tool_top_n, {"by": "col", "value": "measure?", "how": "agg", "n": "int:1:100:5", "descending": "bool:true"},
              "Groups by a column and ranks groups by an aggregate. Use for 'top 5 products', 'most profitable category'."),
    "compare": (tool_compare, {"by": "col", "value": "measure?", "how": "agg"},
                "Compares groups (e.g. sales by city) with each group's share of the total."),
    "trend": (tool_trend, {"date": "datecol", "value": "measure?", "how": "agg", "grain": "choice:day,week,month,quarter,year:month"},
              "Aggregate per time period with period-over-period growth. Use for 'which month', 'monthly growth'."),
    "outliers": (tool_outliers, {"column": "numcol", "method": "choice:iqr,zscore:iqr", "n": "int:1:100:20"},
                 "Unusual values / unusual transactions in a numeric column."),
    "inactive": (tool_inactive, {"entity": "col", "date": "datecol", "days": "int:1:3650:90", "n": "int:1:200:50"},
                 "Entities (customers...) with no activity for N days before the latest date in the data."),
    "describe": (tool_describe, {"column": "col"}, "Statistics for one numeric column or the commonest values of a text column."),
    "correlate": (tool_correlate, {"columns": "numcols?"}, "Pairwise correlation between numeric columns."),
    "drivers": (tool_drivers, {"date": "datecol", "by": "colauto", "value": "measure?", "grain": "choice:day,week,month,quarter,year:month",
                               "n": "int:1:20:5"},
                "WHY-type questions: compares the latest complete period with the one before and splits the change across the "
                "groups of a column (by='auto' tries several columns), so you can see which groups drove a rise or fall."),
    "rate": (tool_rate, {"by": "col", "flag": "col", "denominator": "numcol?", "min_rows": "int:1:100000:20", "n": "int:1:100:10",
                         "descending": "bool:true"},
             "Rate of an event (returns, refunds, cancellations...) per group: share of rows where `flag` marks the event, or "
             "sum(flag)/sum(denominator) when a numeric denominator is given. Ignores groups with too few rows."),
    "sql": (tool_sql, {"query": "sql"},
            "Last resort: ONE read-only DuckDB SELECT over the table `data` for anything the other tools cannot do."),
}


def validate_args(ds, tool, args):
    """Check every argument against the schema; return clean keyword args or raise AIError."""
    if tool not in TOOLS:
        raise AIError(f"'{tool}' is not an approved tool.")
    spec = TOOLS[tool][1]
    args = args if isinstance(args, dict) else {}
    out = {}
    for p, kind in spec.items():
        v = args.get(p)
        opt = kind.endswith("?")
        k = kind.rstrip("?")
        if k == "col":
            out[p] = resolve_col(ds, v)
        elif k == "colauto":
            out[p] = AUTO if str(v or AUTO).lower() == AUTO else resolve_col(ds, v, ("text",))
        elif k == "numcol":
            out[p] = resolve_col(ds, v, ("number",), required=not opt)
        elif k == "measure":
            out[p] = resolve_measure(ds, v, required=not opt)
        elif k == "datecol":
            out[p] = resolve_col(ds, v, ("date",))
        elif k == "numcols":
            out[p] = [resolve_col(ds, c, ("number",)) for c in v] if isinstance(v, list) and v else None
        elif k == "agg":
            how = str(v or "sum").lower()
            _agg(how)
            out[p] = how
        elif k.startswith("int"):
            _, lo, hi, dflt = k.split(":")
            out[p] = _int(v, int(lo), int(hi), int(dflt))
        elif k.startswith("choice"):
            _, opts, dflt = k.split(":")
            out[p] = v if v in opts.split(",") else dflt
        elif k.startswith("bool"):
            out[p] = bool(v) if isinstance(v, bool) else str(v).lower() not in ("false", "0", "no", "asc") if v is not None else k.endswith("true")
        elif k == "sql":
            try:
                out[p] = sq.check(ds.source, str(v or ""))        # parse + bind inside the locked sandbox
            except sq.SqlError as exc:
                raise AIError(f"The SQL was refused: {exc}")
    if tool in ("aggregate", "top_n", "compare", "trend") and out.get("value") is None and out.get("how") not in ("count", None):
        out["how"] = "count"                          # no column given -> count rows
    return out


def run_tool(ds, tool, args):
    clean = validate_args(ds, tool, args)
    fn = TOOLS[tool][0]
    try:
        r = fn(ds, **clean)
        r.method = method_text(r)
        return r
    except sq.SqlError as exc:
        raise AIError(f"{exc} {exc.hint}".strip())


# ----------------------------------------------------------------------
# Verification: recompute with a different code path and compare
# ----------------------------------------------------------------------
def _close(a, b):
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return a == b
    return abs(a - b) <= 1e-6 * max(1.0, abs(a), abs(b))


def _second_aggregate(ds, value, how):
    parts = derived_parts(ds, value)
    if parts:
        return (ds.aggregate(parts[0], "sum") or 0) - (ds.aggregate(parts[1], "sum") or 0)
    return ds.aggregate(value, how)


def _second_groups(ds, by, value, how, top, descending):
    parts = derived_parts(ds, value)
    if not parts:
        return ds.group_by(by, value, how, top=top, descending=descending)
    a = ds.group_by(by, parts[0], "sum", top=1000).set_index(by)["result"]
    b = ds.group_by(by, parts[1], "sum", top=1000).set_index(by)["result"]
    if len(a) >= 1000 or len(b) >= 1000:
        raise AIError("too many groups to re-derive")
    res = a.sub(b, fill_value=0).rename("result").reset_index()
    res = res.sort_values("result", ascending=not descending, kind="stable").head(top).reset_index(drop=True)
    return res


def _second_series(ds, date, value, how, grain):
    parts = derived_parts(ds, value)
    if not parts:
        return ds.time_series(date, value, how, grain)
    a = ds.time_series(date, parts[0], "sum", grain).set_index("period")["result"]
    b = ds.time_series(date, parts[1], "sum", grain).set_index("period")["result"]
    return a.sub(b, fill_value=0).rename("result").reset_index().sort_values("period").reset_index(drop=True)


def verify(ds, r):
    """Attach checks to a ToolResult. Uses Dataset's own aggregation code (a different path than the SQL tools)."""
    checks = r.checks
    try:
        if r.df is None or r.df.empty:
            return
        if r.tool == "aggregate":
            again = _second_aggregate(ds, r.args.get("value"), r.args.get("how", "sum"))
            checks.append((_close(again, r.df["result"].iloc[0]), "Total recomputed by a second method matches."))
        elif r.tool in ("top_n", "compare"):
            by, value, how = r.args["by"], r.args.get("value"), r.args.get("how", "sum")
            again = _second_groups(ds, by, value, how, len(r.df), r.args.get("descending", True))
            ok = len(again) == len(r.df) and all(_close(x, y) for x, y in zip(again["result"], r.df["result"]))
            checks.append((ok, "Group results recomputed by a second method match."))
            if how == "sum" and value and not derived_parts(ds, value) and ds.group_by(by, value, how, top=2000)["result"].min() >= 0:
                allg = ds.group_by(by, value, "sum", top=1000)
                if len(allg) < 1000:
                    checks.append((_close(allg["result"].sum(), ds.aggregate(value, "sum")),
                                   "All groups add up to the overall total."))
        elif r.tool == "trend":
            again = _second_series(ds, r.args["date"], r.args.get("value"), r.args.get("how", "sum"), r.args.get("grain", "month"))
            n = min(len(again), len(r.df))
            ok = n > 0 and all(_close(x, y) for x, y in zip(again["result"][:n], r.df["result"][:n]))
            checks.append((ok, "Period values recomputed by a second method match."))
        elif r.tool == "drivers":
            a = r.args
            prev_t, cur_t = a["totals"]
            checks.append((_close(r.df["previous"].sum(), prev_t) and _close(r.df["current"].sum(), cur_t),
                           "The groups add up to the totals of both periods."))
            checks.append((_close(r.df["change"].sum(), cur_t - prev_t), "The group changes add up to the overall change."))
            parts = derived_parts(ds, a.get("value"))
            ms = [(parts[0], "sum"), (parts[1], "sum")] if parts else [(a.get("value"), "sum" if a.get("value") else "count")]
            two = []
            for iso in a["periods"]:
                start = pd.Timestamp(iso)
                end = start + _PERIOD_STEP[a["grain"]]
                row = ds.agg(ms, filters=[(a["date"], ">=", start.to_pydatetime()), (a["date"], "<", end.to_pydatetime())])
                two.append(float(row["m0"].iloc[0] or 0) - (float(row["m1"].iloc[0] or 0) if parts else 0))
            checks.append((_close(two[0], prev_t) and _close(two[1], cur_t),
                           "Both period totals recomputed by a second, filtered method match."))
        elif r.tool == "rate":
            a = r.args
            ev, base = _rate_exprs(ds, a["flag"], a.get("denominator"))
            again = ds.agg([("sql", ev), ("sql", base)], by=a["by"]).set_index(a["by"])
            shown = r.df.set_index(a["by"])
            ok = all(k in again.index and _close(again.loc[k, "m0"], shown.loc[k, "events"]) for k in shown.index)
            checks.append((ok, "Event counts per group recomputed by a second query path match."))
            overall = ds.agg([("sql", ev), ("sql", base)])
            checks.append((_close(100.0 * overall["m0"].iloc[0] / overall["m1"].iloc[0], a["overall"]),
                           "The overall rate recomputed by a second query path matches."))
            bad_rates = (shown["rate %"] < 0).any() or ((shown["rate %"] > 100).any() and not a.get("denominator"))
            checks.append((not bad_rates, "Every rate is a valid percentage."))
        if r.tool in ("top_n", "compare", "trend") and r.df["rows"].sum() > ds.n_rows:
            checks.append((False, "Row counts exceed the dataset size."))
    except Exception as exc:                                    # a failed check is information, not a crash
        checks.append((False, f"Verification could not run: {str(exc)[:120]}"))


# ----------------------------------------------------------------------
# Planning: rules (no model needed) and model (JSON plan over approved tools)
# ----------------------------------------------------------------------
_NUMWORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
             "twenty": 20}
_MEASURE_HINTS = ("revenue", "sales", "amount", "profit", "total", "income", "price", "cost", "quantity", "qty", "value")
_ENTITY_HINTS = ("customer", "client", "user", "account", "member", "buyer", "email")


def _stem(w):
    for suf in ("ies", "es", "s"):
        if w.endswith(suf) and len(w) > len(suf) + 2:
            return w[:-len(suf)] + ("y" if suf == "ies" else "")
    return w


def _mentioned(ds, q, kinds):
    """Columns of the given kinds whose words all appear in the question (singular/plural tolerant)."""
    qt = [_stem(w) for w in _norm(q).split()]
    found = []
    for c in ds.columns:
        if ds.kinds[c] not in kinds:
            continue
        words = [_stem(w) for w in _norm(c).split()]
        if words and all(w in qt for w in words):
            found.append((min(qt.index(w) for w in words), c))
    return [c for _, c in sorted(found)]


def default_measure(ds):
    nums = ds.numeric
    for h in _MEASURE_HINTS:
        for c in nums:
            if h in c.lower():
                return c
    return nums[0] if nums else None


def default_dimension(ds, avoid=()):
    txt = [c for c in ds.text if c not in avoid]
    if not txt:
        return None
    # prefer a column with few distinct values (a real category) over an id-like column
    s = ds.summary().set_index("column")
    cand = sorted(txt, key=lambda c: (s.loc[c, "distinct (≈)"] < 3, s.loc[c, "distinct (≈)"] > 200, s.loc[c, "distinct (≈)"]))
    return cand[0]


def business_report_steps(ds):
    m, dim, dt = default_measure(ds), default_dimension(ds), (ds.dates[0] if ds.dates else None)
    steps = [{"tool": "overview", "args": {}}]
    if m:
        steps.append({"tool": "aggregate", "args": {"value": m, "how": "sum"}})
    if dim:
        steps.append({"tool": "top_n", "args": {"by": dim, "value": m, "how": "sum" if m else "count", "n": 5}})
    if dt:
        steps.append({"tool": "trend", "args": {"date": dt, "value": m, "how": "sum" if m else "count", "grain": "month"}})
    if m:
        steps.append({"tool": "outliers", "args": {"column": m, "method": "iqr", "n": 10}})
    return steps[:MAX_STEPS]


# ----------------------------------------------------------------------
# Phase 4: methods in plain words, profit, improvement steps, clarifying questions
# ----------------------------------------------------------------------
def method_text(r):
    a = r.args or {}
    t = r.tool
    how = {"sum": "adds up", "mean": "averages", "median": "takes the median of", "count": "counts", "min": "takes the minimum of",
           "max": "takes the maximum of", "distinct": "counts the different values of"}.get(a.get("how", "sum"), "adds up")
    if t == "drivers":
        return (f"Compares the latest complete {a.get('grain', 'month')} with the one before it. For every '{a.get('by')}' group it "
                "totals the measure in each period and subtracts; the group changes add up to the overall change. "
                "Checked against a second, filtered calculation of the two period totals.")
    if t == "rate":
        d = a.get("denominator")
        return (f"For every '{a.get('by')}' group: events divided by "
                + (f"the total of '{d}'" if d else "the number of rows") + ", times 100. "
                + ("" if d else f"An event is a row where '{a.get('flag')}' says yes / true / returned / a positive number. ")
                + f"Groups with fewer than {a.get('min_rows')} rows are not ranked.")
    if t in ("top_n", "compare"):
        return f"Groups all rows by '{a.get('by')}', {how} the value for each group and ranks the groups. Re-checked by a second method."
    if t == "trend":
        return f"Groups rows by {a.get('grain', 'month')} and {how} the value in each period, then compares each period with the one before."
    if t == "aggregate":
        return f"{how.capitalize()} the value over every row. Re-checked by a second method."
    if t == "outliers":
        return "Flags values far from the typical range (IQR rule: beyond 1.5 times the middle-half spread, or z-score)."
    if t == "inactive":
        return "Finds the last activity date of each entity and lists those not seen for the chosen number of days before the data's latest date."
    if t == "correlate":
        return "Pearson correlation between pairs of numeric columns. Correlation does not show that one thing causes the other."
    if t == "sql":
        return "Runs the read-only SQL shown below in a locked sandbox."
    return ""


def profit_measure(ds):
    """'Revenue - Cost' (a derived measure) when the data has revenue-like and cost-like columns but no profit column."""
    nums = ds.numeric
    rev = next((c for h in ("revenue", "sales", "income", "amount", "total") for c in nums
                if h in c.lower() and not any(x in c.lower() for x in ("cost", "expense", "cogs", "profit"))), None)
    cost = next((c for h in ("cost", "cogs", "expense") for c in nums if h in c.lower() and c != rev), None)
    return f"{rev} - {cost}" if rev and cost else None


_FLAG_WORDS = ("return", "refund", "cancel", "defect", "fail", "churn", "fraud")


def flag_column(ds, q):
    """The column that marks the event the question is about (returns, refunds...), preferring words used in the question."""
    cols = [c for c in ds.columns if any(h in c.lower() for h in _FLAG_WORDS)]
    for h in _FLAG_WORDS:
        if re.search(h, q):
            hit = next((c for c in cols if h in c.lower()), None)
            if hit:
                return hit
    return cols[0] if cols else None


def rate_denominator(ds, flag):
    """For a numeric 'Returned Quantity' style column, the matching total ('Quantity'); otherwise None (count rows)."""
    if ds.kinds.get(flag) != "number":
        return None
    low = flag.lower()
    if re.search(r"qty|quantit|units", low):
        return next((c for c in ds.numeric if c != flag and re.search(r"qty|quantit|units", c.lower())
                     and not any(h in c.lower() for h in _FLAG_WORDS)), None)
    if re.search(r"amount|value|revenue|sales", low):
        return next((c for c in ds.numeric if c != flag and re.search(r"revenue|sales|amount|value", c.lower())
                     and not any(h in c.lower() for h in _FLAG_WORDS)), None)
    return None


def improvement_steps(ds, overrides=None):
    o = overrides or {}
    m = o.get("measure") or default_measure(ds)
    dim = o.get("dimension") or default_dimension(ds, avoid=[m])
    dt = o.get("date") or (ds.dates[0] if ds.dates else None)
    how = "sum" if m else "count"
    steps = []
    if dim:
        steps.append({"tool": "compare", "args": {"by": dim, "value": m, "how": how}})
    if dt:
        steps.append({"tool": "trend", "args": {"date": dt, "value": m, "how": how, "grain": "month"}})
    if dt and dim:
        steps.append({"tool": "drivers", "args": {"date": dt, "by": o.get("dimension") or AUTO, "value": m, "grain": "month"}})
    if m:
        steps.append({"tool": "outliers", "args": {"column": m, "method": "iqr", "n": 10}})
    return (steps or business_report_steps(ds))[:MAX_STEPS]


_REPORT_RE = r"\b(report|overview|summary|summarise|summarize|performance|everything)\b"


def clarify(ds, question):
    """Choices that would change the answer and that the question does not settle. Each item:
    {kind: measure|dimension|date, prompt, options, default}. Empty when the question is clear enough."""
    q = (question or "").lower()
    if not q.strip() or re.search(_REPORT_RE, q):
        return []
    out = []
    nums_m, cats_m, dates_m = (_mentioned(ds, q, ("number",)), _mentioned(ds, q, ("text",)), _mentioned(ds, q, ("date",)))
    count_only = re.search(r"\b(how many|count|number of)\b", q)
    ranking = re.search(r"\b(top|best|worst|highest|lowest|biggest|largest|smallest|compare|rank\w*|perform\w*|total|sum|average|"
                        r"mean|trend|growth|monthly|why|decreas\w*|declin\w*|increas\w*|responsible|by)\b", q)
    profit_ok = bool(re.search(r"\bprofit", q)) and (any("profit" in c.lower() for c in ds.numeric) or profit_measure(ds))
    if ranking and not count_only and not nums_m and not profit_ok:
        words = [h for h in _MEASURE_HINTS if re.search(rf"\b{h}", q)]
        pool = [c for c in ds.numeric if (any(w in c.lower() for w in words) if words else any(h in c.lower() for h in _MEASURE_HINTS))]
        if len(pool) >= 2:
            dflt = default_measure(ds)
            out.append(dict(kind="measure", prompt="Which value should I use?", options=pool[:6],
                            default=dflt if dflt in pool else pool[0]))
    time_words = re.search(r"\b(month|monthly|quarter|year|yearly|week|weekly|daily|day|over time|trend|growth)\b", q)
    if not cats_m and not time_words and re.search(r"\b(which|top|best|worst|highest|lowest|compare|rank\w*|perform\w*|most|least|"
                                                   r"responsible|by)\b", q):
        s = ds.summary().set_index("column")
        pool = [c for c in ds.text if 3 <= s.loc[c, "distinct (≈)"] <= 200]
        if len(pool) >= 2:
            dflt = default_dimension(ds)
            out.append(dict(kind="dimension", prompt="Which column should I group by?", options=pool[:8],
                            default=dflt if dflt in pool else pool[0]))
    if not dates_m and len(ds.dates) >= 2 and re.search(r"\b(month|monthly|quarter|year|week|daily|over time|trend|growth|why|"
                                                         r"decreas\w*|declin\w*|increas\w*)\b", q):
        out.append(dict(kind="date", prompt="Which date should I use?", options=list(ds.dates[:6]), default=ds.dates[0]))
    return out


def _valid_overrides(ds, overrides):
    out = {}
    for k, kinds in (("measure", ("number",)), ("dimension", ("text",)), ("date", ("date",))):
        v = (overrides or {}).get(k)
        if v and v in ds.columns and ds.kinds.get(v) in kinds:
            out[k] = v
    return out


def _rule_plan(ds, question, overrides=None):
    q = question.lower()
    nums_m, cats_m, dates_m = (_mentioned(ds, q, ("number",)), _mentioned(ds, q, ("text",)), _mentioned(ds, q, ("date",)))
    measure = nums_m[0] if nums_m else default_measure(ds)
    dim = cats_m[0] if cats_m else None
    date = dates_m[0] if dates_m else (ds.dates[0] if ds.dates else None)
    n = 5
    m = re.search(r"\b(?:top|bottom|best|worst|first|last|lowest|highest|smallest|largest)\s+(\d+|" + "|".join(_NUMWORDS) + r")\b", q) or \
        re.search(r"\b(\d+|" + "|".join(_NUMWORDS) + r")\s+(?:best|worst|top|bottom)\b", q)
    if m:
        w = m.group(1)
        n = int(w) if w.isdigit() else _NUMWORDS[w]
    if re.search(r"\bprofit", q) and not any("profit" in c.lower() for c in ds.numeric):
        pm = profit_measure(ds)
        if pm:
            measure = pm
    ov = _valid_overrides(ds, overrides)
    measure, dim, date = ov.get("measure", measure), ov.get("dimension", dim), ov.get("date", date)
    how = "mean" if re.search(r"\b(average|avg|mean)\b", q) else ("count" if re.search(r"\b(how many|count|number of)\b", q) else "sum")
    if how == "sum" and not measure:
        how = "count"
    if derived_parts(ds, measure):
        how = "sum"                                   # a derived measure (Revenue - Cost) can only be summed
    ascending = bool(re.search(r"\b(lowest|least|worst|bottom|smallest|fewest)\b", q))

    grain = ("year" if re.search(r"\b(year|yearly|annual)", q) else "quarter" if re.search(r"\bquarter", q)
             else "week" if re.search(r"\bweek", q) else "day" if re.search(r"\b(day|daily)\b", q) else "month")
    if re.search(_REPORT_RE, q):
        return business_report_steps(ds), "Built the standard business report from the columns that look most important."
    if re.search(r"\b(why|reasons?|causes?|caus(?:ed|ing)|drivers?|responsible|what changed|what happened|behind)\b", q) or \
            re.search(r"\bexplain\b.*\b(drop|decline|decrease|increase|change|fall|rise)", q):
        by = dim or AUTO
        if date and (by == AUTO and default_dimension(ds, avoid=[measure]) or by != AUTO):
            steps = [{"tool": "trend", "args": {"date": date, "value": measure, "how": how if measure else "count", "grain": grain}},
                     {"tool": "drivers", "args": {"date": date, "by": by, "value": measure, "grain": grain}}]
            return steps, (f"Looking at how {measure or 'rows'} moved by {grain}, then which "
                           + (f"'{by}' groups" if by != AUTO else "groups (trying the category columns)") + " drove the latest change.")
        by = dim or default_dimension(ds, avoid=[measure])
        if by:
            return [{"tool": "compare", "args": {"by": by, "value": measure, "how": how}}], \
                   "Explaining a change needs a date column to compare periods; there is none, so I compared the groups instead."
    if re.search(r"\b(return|refund|cancell?ation|defect|failure|churn|fraud)\s*rates?\b|\brate of (returns|refunds|cancell)", q) or \
            re.search(r"\b(highest|lowest|most|least)\b.*\brate\b", q):
        flag = flag_column(ds, q)
        by = dim or default_dimension(ds, avoid=[flag, measure])
        if flag and by:
            den = rate_denominator(ds, flag)
            return [{"tool": "rate", "args": {"by": by, "flag": flag, "denominator": den,
                                                "descending": not ascending, "n": n if m else 10}}], \
                   f"Calculating the '{flag}' rate for each '{by}' group."
        return [{"tool": "overview", "args": {}}], ("I could not find a column that marks returns, refunds or cancellations "
                                                     "(I looked for those words in the column names), so I cannot calculate that rate. "
                                                     "Here is an overview of your columns.")
    if re.search(r"\b(recommend\w*|suggest\w*|improv\w*|what should|advice|advise|opportunit\w*|what can (?:we|i) do|"
                 r"how (?:can|could|do|should) (?:we|i|the company))\b", q):
        return improvement_steps(ds, ov), "Looking at the groups, the trend, what changed most and unusual values to find evidence-based actions."
    if re.search(r"\b(not purchased|haven.?t (?:purchased|bought|ordered)|inactive|churn|lapsed|no (?:recent )?(?:purchase|order)s?|dormant)\b", q):
        ent = next((c for c in cats_m if any(h in c.lower() for h in _ENTITY_HINTS)), None) or \
              next((c for c in ds.columns if ds.kinds[c] == "text" and any(h in c.lower() for h in _ENTITY_HINTS)), None) or dim
        dm = re.search(r"(\d+)\s*(day|week|month)", q)
        days = int(dm.group(1)) * {"day": 1, "week": 7, "month": 30}[dm.group(2)] if dm else 90
        if ent and date:
            return [{"tool": "inactive", "args": {"entity": ent, "date": date, "days": days}}], \
                   f"Looking for '{ent}' values with no activity for {days}+ days."
    if re.search(r"\b(unusual|outlier|anomal|suspicious|strange|abnormal|fraud)\b", q) and measure:
        return [{"tool": "outliers", "args": {"column": measure}}], f"Checking '{measure}' for values far from normal."
    if re.search(r"\b(correlat|relationship|related)\b", q):
        return [{"tool": "correlate", "args": {}}], "Comparing the numeric columns pairwise."
    if re.search(r"\b(growth|trend|over time|monthly|weekly|yearly|daily|quarterly|which (?:month|year|quarter|week|day))\b", q) and date:
        return [{"tool": "trend", "args": {"date": date, "value": measure, "how": how if measure else "count", "grain": grain}}], \
               f"Aggregating {measure or 'rows'} by {grain}."
    if re.search(r"\b(compare|comparison|versus|vs|across)\b", q) and (dim or default_dimension(ds)):
        by = dim or default_dimension(ds)
        return [{"tool": "compare", "args": {"by": by, "value": measure, "how": how}}], f"Comparing {by} groups."
    if re.search(r"\b(top|best|worst|bottom|highest|lowest|most|least|biggest|largest|smallest)\b", q):
        by = dim or default_dimension(ds, avoid=[measure])
        if by:
            return [{"tool": "top_n", "args": {"by": by, "value": measure, "how": how, "n": n, "descending": not ascending}}], \
                   f"Ranking '{by}' by {measure_label(ds, measure, how)}."
    if re.search(r"\b(by)\b", q) and (dim or default_dimension(ds)):
        by = dim or default_dimension(ds)
        return [{"tool": "compare", "args": {"by": by, "value": measure, "how": how}}], f"Comparing {by} groups."
    if re.search(r"\b(total|sum|average|mean|how many|count)\b", q):
        return [{"tool": "aggregate", "args": {"value": measure, "how": how}}], "Calculating one overall number."
    return business_report_steps(ds)[:3], "The question was general, so I started with an overview."


def _substitution_notes(ds, question):
    """Tell the person when a concept in the question has no matching column and a stand-in was used."""
    q = question.lower()
    nums_m, cats_m = _mentioned(ds, q, ("number",)), _mentioned(ds, q, ("text",))
    measure = nums_m[0] if nums_m else default_measure(ds)
    dim = cats_m[0] if cats_m else None
    notes = []
    for word in ("profit", "revenue", "sales", "cost", "price", "quantity", "amount", "income", "salary"):
        if re.search(rf"\b{word}", q) and not any(word in c.lower() for c in ds.numeric):
            if word == "profit":
                pm = profit_measure(ds)
                notes.append(f"There is no 'profit' column, so profit was calculated as {pm} (total of the first column minus total of "
                             "the second)." if pm else
                             f"There is no 'profit' column and no cost column to calculate it from. This is NOT profit: I used '{measure}' instead."
                             if measure else "There is no 'profit' column.")
            else:
                notes.append(f"There is no '{word}' column, so I used '{measure}'." if measure else f"There is no '{word}' column.")
            break
    for word in ("category", "product", "city", "region", "customer", "state", "country", "segment", "brand", "store",
                 "channel", "department", "item", "supplier", "employee"):
        if re.search(rf"\b{word}", q) and not any(word in c.lower() for c in ds.columns):
            notes.append(f"There is no '{word}' column, so I grouped by "
                         f"'{dim or default_dimension(ds, avoid=[measure]) or 'the first column'}' instead.")
            break
    return " ".join(notes)


def rule_plan(ds, question, overrides=None):
    steps, why = _rule_plan(ds, question, overrides)
    note = _substitution_notes(ds, question)
    return steps, (why + " " + note).strip()


def _tool_prompt():
    lines = []
    for name, (_, spec, desc) in TOOLS.items():
        lines.append(f'- {name}({", ".join(spec)}): {desc}')
    return "\n".join(lines)


PLAN_SYSTEM = ("You are the planner of a data analyst. You never see the data. Choose up to {max_steps} tools from the list "
               "to answer the question and reply with ONLY a JSON object: "
               '{{"reasoning": "one short sentence", "steps": [{{"tool": "...", "args": {{...}}}}]}}. '
               "Use only these tools and only the column names listed. Numeric columns are for value/column arguments, "
               "date columns for date arguments. how is one of sum, mean, median, count, min, max, distinct. "
               'A value may also be a difference of two numeric columns written like "Revenue - Cost" '
               "(use it for profit when there is no profit column; only with how=sum).\n\nTools:\n{tools}\n\n"
               "Columns (name and type):\n{schema}")


def model_plan(ds, question, llm):
    system = PLAN_SYSTEM.format(max_steps=MAX_STEPS, tools=_tool_prompt(), schema=dd.schema_text(ds))
    text = llm(system, question)
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise AIError("The model did not return a plan.")
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        raise AIError("The model's plan could not be read.")
    steps = d.get("steps")
    if not isinstance(steps, list) or not steps:
        raise AIError("The model's plan has no steps.")
    steps = steps[:MAX_STEPS]
    for s in steps:                                       # validate everything before running anything
        if not isinstance(s, dict):
            raise AIError("The model's plan is malformed.")
        validate_args(ds, s.get("tool"), s.get("args"))
    return steps, str(d.get("reasoning") or "")[:300]


# ----------------------------------------------------------------------
# Explanation and its audit
# ----------------------------------------------------------------------
def results_text(results, rows=RESULT_ROWS_FOR_EXPLAIN):
    out = []
    for r in results:
        out.append(f"## {r.title}\n{r.summary}")
        if r.df is not None and not r.df.empty and r.tool not in ("sql",) or (r.tool == "sql" and r.df is not None):
            out.append(_rounded(r.df.head(rows)).to_csv(index=False))
    return "\n".join(out)


def template_explanation(results):
    parts = []
    for r in results:
        if r.error:
            parts.append(f"**{r.title}** could not be computed: {r.error}")
        else:
            parts.append(f"**{r.title}.** {r.summary}")
    return "\n\n".join(parts) or "Nothing could be computed for this question."


_NUM_RE = re.compile(r"(?<![\w.])-?\d[\d,]*\.?\d*%?")


def _numbers(text):
    out = []
    for m in _NUM_RE.findall(text or ""):
        t = m.rstrip("%").replace(",", "").rstrip(".")
        try:
            out.append((m, float(t)))
        except ValueError:
            pass
    return out


def unsupported_numbers(text, results):
    """Numbers in the explanation that appear nowhere in the computed results (small counts and years ignored)."""
    pool = set()
    for r in results:
        blob = (r.summary or "") + " " + (_rounded(r.df, 6).to_csv(index=False) if r.df is not None else "")
        for _, v in _numbers(blob):
            pool.add(v)
    bad = []
    for raw, v in _numbers(text):
        if abs(v) <= 10 or (1900 <= v <= 2100 and float(v).is_integer()):
            continue
        direct = any(abs(v - p) <= max(0.5, 0.005 * abs(p)) for p in pool)
        scaled = any(p and (abs(v * 1e6 - p) <= 0.01 * abs(p) or abs(v * 1e3 - p) <= 0.01 * abs(p)) for p in pool)
        if not (direct or scaled):
            bad.append(raw)
    return bad


EXPLAIN_SYSTEM = ("You are a clear, practical data analyst. Explain the computed results below in simple language for a "
                  "business reader. Use ONLY numbers that appear in the results. Do not invent numbers or causes. "
                  "Finish with 2-3 short recommendations and one caution about the data. Be concise.")


# ----------------------------------------------------------------------
# Chart suggestions
# ----------------------------------------------------------------------
def make_figure(r, template="plotly_dark"):
    """A plotly figure for a ToolResult, or None when a table is the better view."""
    import plotly.express as px
    c = r.chart or {}
    if r.df is None or r.df.empty or c.get("kind") not in ("bar", "line", "contrib"):
        return None
    df = r.df
    if c["kind"] == "contrib":
        d = df.assign(direction=["Increase" if v >= 0 else "Decrease" for v in df[c["y"]]])
        fig = px.bar(d.iloc[::-1], x=c["y"], y=c["x"], orientation="h", color="direction", template=template, title=r.title,
                     color_discrete_map={"Increase": "#2ecc71", "Decrease": "#e74c3c"})
    elif c["kind"] == "line":
        fig = px.line(df, x=c["x"], y=c["y"], markers=True, template=template, title=r.title)
    else:
        fig = px.bar(df, x=c["x"], y=c["y"], template=template, title=r.title)
    fig.update_layout(margin=dict(l=10, r=10, t=50, b=10))
    return fig


def recommend_charts(results):
    recs = []
    for r in results:
        k = (r.chart or {}).get("kind")
        if k == "contrib":
            recs.append(f"Bar chart of each group's contribution to the change ('{r.title}'): green rose, red fell.")
        elif k == "bar":
            recs.append(f"Bar chart of '{r.title}'.")
        elif k == "line":
            recs.append(f"Line chart of '{r.title}' to show the pattern over time.")
        elif r.tool == "outliers":
            recs.append("Box plot or scatter plot of the column to see the unusual values in context.")
    return recs


# ----------------------------------------------------------------------
# The whole workflow
# ----------------------------------------------------------------------
def answer(ds, question, llm=None, consent=None, overrides=None):
    """Plan -> run approved tools -> verify -> explain. Never raises for ordinary problems: they are returned
    in `Answer.warnings` / the individual results."""
    consent = consent or Consent()
    ans = Answer(question=question)
    if not (question or "").strip():
        raise AIError("Type a question first.")
    if not ds.columns:
        raise AIError("There is no data loaded.")
    may_plan = llm is not None and (not consent.online or consent.schema)
    steps, reasoning = None, ""
    if may_plan:
        try:
            ov = _valid_overrides(ds, overrides)
            asked = question + ("\n\nThe person chose: " + "; ".join(f"{k} = {v}" for k, v in ov.items()) if ov else "")
            steps, reasoning = model_plan(ds, asked, llm)
            ans.plan_source = "model"
            if consent.online:
                ans.sent_online.append("your question and the column names/types")
        except AIError as exc:
            ans.warnings.append(f"The model's plan was not usable ({exc}). The built-in rules planned this instead.")
        except Exception as exc:
            ans.warnings.append(f"The model could not be reached ({str(exc)[:150]}). The built-in rules planned this instead.")
    elif llm is not None and consent.online:
        ans.warnings.append("Online AI is off for this question because you have not allowed column names to be sent. "
                            "The built-in rules planned it; nothing left your computer.")
    if steps is None:
        steps, reasoning = rule_plan(ds, question, overrides)
        ans.plan_source = "rules"
    ans.reasoning = reasoning
    for s in steps[:MAX_STEPS]:
        try:
            r = run_tool(ds, s.get("tool"), s.get("args"))
            verify(ds, r)
        except AIError as exc:
            r = ToolResult(str(s.get("tool")), str(s.get("tool")), pd.DataFrame(), "", s.get("args") or {}, error=str(exc))
        except Exception as exc:
            r = ToolResult(str(s.get("tool")), str(s.get("tool")), pd.DataFrame(), "", s.get("args") or {},
                           error=f"Unexpected problem: {str(exc)[:150]}")
        ans.results.append(r)
    ok = [r for r in ans.results if not r.error]
    bad_checks = [m for r in ok for good, m in r.checks if not good]
    if bad_checks:
        ans.warnings.append("A verification check failed: " + "; ".join(bad_checks) + " Treat these numbers with care.")
    try:                                                  # evidence-backed suggestions; never allowed to break an answer
        from datapilot_advice import recommend
        ans.recommendations = recommend(ds, ok)
    except Exception:
        ans.recommendations = []
    may_explain = llm is not None and ok and (not consent.online or consent.results)
    if may_explain:
        try:
            text = llm(EXPLAIN_SYSTEM, f"Question: {question}\n\nComputed results:\n{results_text(ok)}")
            ans.explanation, ans.explanation_source = text.strip(), "model"
            if consent.online:
                ans.sent_online.append("the computed result tables")
            odd = unsupported_numbers(ans.explanation, ok)
            if odd:
                ans.warnings.append("These numbers in the explanation do not appear in the computed results, so check them "
                                    "before relying on them: " + ", ".join(sorted(set(odd))[:8]))
        except Exception as exc:
            ans.warnings.append(f"The model could not write the explanation ({str(exc)[:120]}); showing the computed summary.")
    if not ans.explanation:
        ans.explanation = template_explanation(ans.results)
        if llm is not None and consent.online and not consent.results and ok:
            ans.warnings.append("The explanation was written locally because you have not allowed result tables to be sent online.")
    return ans


def report_html(ans, template="plotly_dark"):
    """A self-contained HTML report of an Answer (question, explanation, tables, charts, checks, SQL)."""
    from html import escape
    dark = "dark" in str(template)
    bg, fg = ("#0f172a", "#e5e7eb") if dark else ("#ffffff", "#111827")
    parts = [f"<!doctype html><meta charset='utf-8'><title>DataPilot analysis</title>"
             f"<style>body{{font-family:system-ui,Segoe UI,Arial;background:{bg};color:{fg};max-width:980px;margin:2rem auto;"
             f"padding:0 1rem}}table{{border-collapse:collapse;font-size:.85rem}}td,th{{border:1px solid #6b728055;padding:.25rem .5rem}}"
             f"pre{{background:#00000022;padding:.6rem;overflow:auto}}.warn{{color:#d97706}}.ok{{color:#16a34a}}</style>",
             f"<h1>{escape(ans.question)}</h1>"]
    for w in ans.warnings:
        parts.append(f"<p class='warn'>⚠ {escape(w)}</p>")
    parts.append("".join(f"<p>{escape(p)}</p>" for p in ans.explanation.replace("**", "").split("\n\n")))
    first = True
    for r in ans.results:
        parts.append(f"<h2>{escape(r.title)}</h2>")
        if r.error:
            parts.append(f"<p class='warn'>{escape(r.error)}</p>")
            continue
        parts.append(f"<p>{escape(r.summary)}</p>")
        if r.method:
            parts.append(f"<p><small><b>How this was calculated:</b> {escape(r.method)}</small></p>")
        fig = make_figure(r, template)
        if fig is not None:
            parts.append(fig.to_html(full_html=False, include_plotlyjs="cdn" if first else False))
            first = False
        if r.df is not None and not r.df.empty:
            parts.append(_rounded(r.df.head(50)).to_html(index=False, border=0))
        for ok, msg in r.checks:
            parts.append(f"<div class='{'ok' if ok else 'warn'}'>{'✔' if ok else '⚠'} {escape(msg)}</div>")
        if r.sql:
            parts.append(f"<pre>{escape(r.sql)}</pre>")
    if getattr(ans, "recommendations", None):
        parts.append("<h2>Suggested actions (from the results above)</h2>")
        for rc in ans.recommendations:
            ev = "".join(f"<li>{escape(e)}</li>" for e in rc["evidence"])
            parts.append(f"<h3>{escape(rc['title'])} <small>({escape(rc['priority'])} priority)</small></h3>"
                         f"<p>{escape(rc['problem'])}</p><ul>{ev}</ul><p><b>Action:</b> {escape(rc['action'])}</p>"
                         f"<p><small>{escape(rc['caveat'])}</small></p>")
    parts.append(f"<hr><small>Plan: {escape(ans.plan_source)}. Numbers were computed from the data by approved tools.</small>")
    return "\n".join(parts)
