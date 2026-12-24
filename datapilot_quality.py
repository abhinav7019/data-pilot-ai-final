"""
datapilot_quality.py - data profiling, the data quality score, cleaning advice and reports
==========================================================================================
Pure pandas/numpy logic (no Streamlit), so every number can be tested. The cleaning *steps* themselves live in
datapilot_tools.apply_step; this module finds the problems, recommends steps (as step dicts that apply_step
understands), previews their effect and writes the downloadable report.

DATA QUALITY SCORE (0-100) - the exact, reproducible formula
------------------------------------------------------------
score = 0.35*Completeness + 0.15*Uniqueness + 0.20*Validity + 0.15*Consistency + 0.15*Outlier health

  Completeness   = 100 * (1 - empty cells / all cells)
  Uniqueness     = 100 * (1 - duplicate rows / rows)                       (a duplicate = a repeat of an earlier row)
  Validity       = 100 * (1 - flagged columns / columns)
                   flagged = numbers stored as text, dates stored as text, mixed date formats, mixed value types,
                   yes/no stored as text, or a column holding one value only
  Consistency    = 100 * (1 - inconsistent text columns / text columns)
                   inconsistent = the same value written in more than one way (Delhi / delhi / DELHI) or padded with
                   spaces. 100 when there are no text columns.
  Outlier health = 100 * (1 - min(1, mean outlier share / 10%))            (outlier = IQR rule, k = 1.5, over numeric
                   columns with at least 8 values; a 10% mean outlier share scores 0)

The score is rounded to a whole number. Grades: 90+ Excellent, 75+ Good, 55+ Fair, otherwise Needs work.
It describes the DATA THAT IS ON SCREEN (in sample mode: the sample) - it is not a statement about the real world.
"""
import html
import io
import json
import re
from datetime import datetime

import numpy as np
import pandas as pd

import datapilot_tools as tools

WEIGHTS = {"Completeness": 35, "Uniqueness": 15, "Validity": 20, "Consistency": 15, "Outlier health": 15}
OUTLIER_ZERO_AT = 0.10
MIN_OUTLIER_VALUES = 8
PATTERN_SAMPLE = 20_000
DATE_FORMATS = ["%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%m-%d-%Y", "%Y/%m/%d", "%d.%m.%Y", "%d-%b-%Y",
                "%d %b %Y", "%b %d, %Y", "%d %B %Y", "%B %d, %Y", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M",
                "%Y-%m-%dT%H:%M:%S"]
FORMULA_TEXT = ("score = 35% Completeness + 15% Uniqueness + 20% Validity + 15% Consistency + 15% Outlier health. "
                "Completeness = share of cells that are filled. Uniqueness = share of rows that are not repeats. "
                "Validity = share of columns without a type problem (numbers or dates stored as text, mixed formats, "
                "yes/no as text, a single repeated value). Consistency = share of text columns whose values are written "
                "one way only. Outlier health falls from 100 to 0 as the average outlier share (IQR rule) of the "
                "numeric columns rises from 0% to 10%.")


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
def column_kind(s):
    if pd.api.types.is_bool_dtype(s):
        return "boolean"
    if pd.api.types.is_numeric_dtype(s):
        return "numeric"
    if pd.api.types.is_datetime64_any_dtype(s):
        return "date"
    return "text"


def grade_for(score):
    return "Excellent" if score >= 90 else "Good" if score >= 75 else "Fair" if score >= 55 else "Needs work"


def _num_cols(df):
    return [c for c in df.columns if column_kind(df[c]) == "numeric"]


def _text_cols(df):
    return [c for c in df.columns if column_kind(df[c]) == "text"]


def _strings(s, n=PATTERN_SAMPLE):
    """Non-empty values of a text column as strings (a fixed sample when the column is long)."""
    t = s.dropna()
    if len(t) > n:
        t = t.sample(n, random_state=0)
    t = t.astype(str)
    return t[t.str.strip() != ""]


def _duplicates(df):
    try:
        return int(df.duplicated().sum())
    except TypeError:                                   # unhashable cells (lists / dicts)
        return int(df.astype(str).duplicated().sum())


def _norm_key(v):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", str(v))).strip().casefold()


# ----------------------------------------------------------------------
# problem finders
# ----------------------------------------------------------------------
def _date_candidates(t):
    """Best date format for a sample of strings: (format, parse rate, ambiguous?) or (None, 0, False)."""
    if len(t) == 0 or not t.str.contains(r"[-/.,: ]", regex=True).mean() > .9:
        return None, 0.0, False
    rates = {}
    for fmt in DATE_FORMATS:
        rates[fmt] = float(pd.to_datetime(t, format=fmt, errors="coerce").notna().mean())
    best = max(rates, key=rates.get)
    ambiguous = False
    if rates[best] >= .9 and best in ("%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%m-%d-%Y"):
        sep = best[2]
        other = f"%m{sep}%d{sep}%Y" if best.startswith("%d") else f"%d{sep}%m{sep}%Y"
        if abs(rates.get(other, 0) - rates[best]) < 1e-9:
            ambiguous = True                              # e.g. 03/04/2025 could be read either way
    return best, rates[best], ambiguous


def format_issues(df, dayfirst=True):
    """Problems with how values are written. Each row carries a ready-to-apply `step` (or None)."""
    rows = []
    for c in df.columns:
        s = df[c]
        kind = column_kind(s)
        n_nonnull = int(s.notna().sum())
        if n_nonnull and s.nunique(dropna=True) <= 1 and len(df) > 1:
            rows.append(dict(Column=c, Issue="Constant column", Rows=n_nonnull,
                             Detail="Every value is the same, so the column carries no information.",
                             step=dict(op="drop_columns", cols=[c])))
        if kind != "text":
            continue
        t = _strings(s)
        if len(t) == 0:
            continue
        kinds = {type(v).__name__ for v in s.dropna().head(PATTERN_SAMPLE)}
        if len(kinds & {"int", "float", "int64", "float64"}) and "str" in kinds:
            rows.append(dict(Column=c, Issue="Mixed value types", Rows=len(t),
                             Detail="The column mixes numbers and text.",
                             step=dict(op="astype", col=c, to="text")))
            continue
        padded = int((t != t.str.strip()).sum())
        if padded:
            rows.append(dict(Column=c, Issue="Extra spaces", Rows=padded,
                             Detail=f"{padded:,} value(s) start or end with spaces.",
                             step=dict(op="text", col=c, how="trim")))
        low = t.str.strip().str.lower()
        if low.nunique() <= 4 and len(low) >= 2 and set(low.unique()) <= (tools.BOOL_TRUE | tools.BOOL_FALSE) \
                and low.nunique() == 2 and not set(low.unique()) <= {"0", "1"}:
            rows.append(dict(Column=c, Issue="Yes/No stored as text", Rows=len(t),
                             Detail="Values look like yes/no or true/false.",
                             step=dict(op="to_bool", col=c)))
            continue
        # numbers stored as text (ids with leading zeros are left alone)
        if not t.str.match(r"^0\d").any():
            dec = tools.guess_decimal(t)
            parsed = tools.parse_number_series(t, dec)
            if parsed.notna().mean() > .9 and not t.str.match(r"^\d{4}-\d{2}-\d{2}").any():
                bad = int(parsed.isna().sum())
                rows.append(dict(Column=c, Issue="Numbers stored as text", Rows=len(t),
                                 Detail=f"Decimal mark '{dec}'. {bad:,} value(s) cannot be read as numbers.",
                                 step=dict(op="parse_number", col=c, decimal=dec)))
                continue
        fmt, rate, ambiguous = _date_candidates(t.str.strip())
        if fmt and rate >= .9:
            detail = f"Format {fmt}; {rate:.0%} of values match."
            if ambiguous:
                detail += " Day and month could be swapped, check before converting."
                fmt = "%d/%m/%Y" if dayfirst and fmt in ("%m/%d/%Y",) else fmt
            rows.append(dict(Column=c, Issue="Dates stored as text", Rows=len(t), Detail=detail,
                             step=dict(op="parse_date", col=c, fmt=fmt)))
        elif fmt:
            covered = pd.Series(False, index=t.index)
            tt = t.str.strip()
            for f in DATE_FORMATS:
                covered |= pd.to_datetime(tt, format=f, errors="coerce").notna()
            if covered.mean() >= .9:
                rows.append(dict(Column=c, Issue="Mixed date formats", Rows=len(t),
                                 Detail=f"Several date formats are mixed; {covered.mean():.0%} are readable dates.",
                                 step=dict(op="parse_date", col=c, fmt="mixed", dayfirst=dayfirst)))
    return pd.DataFrame(rows, columns=["Column", "Issue", "Rows", "Detail", "step"])


def inconsistent_values(df, max_unique=5000):
    """Text values written in more than one way (case, spaces, punctuation). Spelling mistakes are NOT detected."""
    rows = []
    for c in _text_cols(df):
        s = df[c].dropna()
        if s.empty:
            continue
        counts = s.astype(str).value_counts()
        if len(counts) > max_unique:
            continue
        groups = {}
        for val, k in counts.items():
            key = _norm_key(val)
            if key:
                groups.setdefault(key, []).append((val, int(k)))
        for key, items in groups.items():
            if len(items) < 2:
                continue
            items.sort(key=lambda x: (-x[1], x[0]))
            clean = [v for v, _ in items if v == v.strip()]
            canon = clean[0] if clean else items[0][0].strip()       # never pick a padded spelling as the standard
            rows.append(dict(Column=c, Canonical=canon,
                             Variants=" | ".join(repr(v) if v != v.strip() else v for v, _ in items if v != canon),
                             Rows=sum(k for v, k in items if v != canon),
                             mapping={v: canon for v, _ in items if v != canon}))
    return pd.DataFrame(rows, columns=["Column", "Canonical", "Variants", "Rows", "mapping"])


def missing_analysis(df, max_patterns=8):
    n = len(df)
    miss = df.isna().sum()
    cols = pd.DataFrame({"Column": df.columns, "Missing": miss.values,
                         "Missing %": (miss.values / n * 100).round(2) if n else 0.0})
    cols = cols[cols["Missing"] > 0].sort_values("Missing", ascending=False).reset_index(drop=True)
    any_missing = df.isna().any(axis=1)
    patterns = pd.DataFrame(columns=["Columns empty together", "Rows"])
    miss_cols = list(cols["Column"])[:12]
    if miss_cols:
        mask = df[miss_cols].isna()
        mask = mask[mask.any(axis=1)]
        if len(mask):
            key = mask.apply(lambda r: " + ".join(c for c in miss_cols if r[c]), axis=1)
            vc = key.value_counts().head(max_patterns)
            patterns = pd.DataFrame({"Columns empty together": vc.index, "Rows": vc.values})
    return dict(columns=cols, rows_with_missing=int(any_missing.sum()),
                rows_complete_pct=round(100 * (1 - any_missing.mean()), 2) if n else 0.0, patterns=patterns)


def missing_recommendations(df):
    """One recommended step per column that has empty cells, with the reason."""
    n = len(df)
    out = []
    for c in df.columns:
        k = int(df[c].isna().sum())
        if not k:
            continue
        pct = k / n * 100
        s = df[c]
        kind = column_kind(s)
        if pct >= 60:
            rec, step, why = ("Drop the column", dict(op="drop_columns", cols=[c]),
                              f"{pct:.0f}% is empty, too little remains to fill reliably.")
        elif kind == "numeric":
            sk = float(s.skew()) if s.notna().sum() > 2 else 0.0
            how = "median" if abs(sk) > 1 else "mean"
            rec, step, why = (f"Fill with the {'median' if how == 'median' else 'average'}",
                              dict(op="fillna", col=c, how=how),
                              f"Numeric column; skew {sk:.2f} so the {how} is the safer centre.")
        elif kind == "date":
            rec, step, why = ("Remove those rows", dict(op="dropna", cols=[c]),
                              "A date cannot be invented; removing keeps the timeline honest.")
        elif kind == "boolean":
            rec, step, why = ("Fill with the most common value", dict(op="fillna", col=c, how="mode"),
                              "True/False column.")
        else:
            top = s.value_counts(normalize=True)
            if len(top) and top.iloc[0] >= .5:
                rec, step, why = ("Fill with the most common value", dict(op="fillna", col=c, how="mode"),
                                  f"'{top.index[0]}' makes up {top.iloc[0]:.0%} of the filled cells.")
            else:
                rec, step, why = ("Fill with 'Unknown'", dict(op="fillna", col=c, how="value", value="Unknown"),
                                  "No value dominates, so a label is more honest than a guess.")
        out.append(dict(Column=c, Missing=k, Percent=round(pct, 2), Recommendation=rec, Why=why, step=step))
    return pd.DataFrame(out, columns=["Column", "Missing", "Percent", "Recommendation", "Why", "step"])


def outlier_report(df, method="iqr", k=1.5):
    rows = []
    for c in _num_cols(df):
        s = pd.to_numeric(df[c], errors="coerce")
        if s.notna().sum() < MIN_OUTLIER_VALUES:
            continue
        lo, hi = tools.outlier_bounds(s, method, k)
        mask = (s < lo) | (s > hi)
        rows.append(dict(Column=c, Outliers=int(mask.sum()), Percent=round(float(mask.mean()) * 100, 2),
                         Low=lo, High=hi, Min=float(s.min()), Max=float(s.max())))
    return pd.DataFrame(rows, columns=["Column", "Outliers", "Percent", "Low", "High", "Min", "Max"])


def outlier_rows(df, col, method="iqr", k=1.5, limit=200):
    s = pd.to_numeric(df[col], errors="coerce")
    lo, hi = tools.outlier_bounds(s, method, k)
    return df[(s < lo) | (s > hi)].head(limit)


def validate_columns(df, rules):
    """rules: dicts like {col, rule: not_null|unique|positive|range|allowed|regex, min, max, values, pattern}."""
    out = []
    for r in rules:
        c, rule = r["col"], r["rule"]
        if c not in df.columns:
            out.append(dict(Column=c, Rule=rule, Violations=None, Examples="column not found"))
            continue
        s = df[c]
        if rule == "not_null":
            bad = s.isna()
        elif rule == "unique":
            bad = s.duplicated(keep=False) & s.notna()
        elif rule == "positive":
            bad = pd.to_numeric(s, errors="coerce") <= 0
        elif rule == "range":
            x = pd.to_numeric(s, errors="coerce")
            lo, hi = r.get("min"), r.get("max")
            bad = pd.Series(False, index=s.index)
            if lo is not None:
                bad |= x < float(lo)
            if hi is not None:
                bad |= x > float(hi)
        elif rule == "allowed":
            allowed = {str(v).strip() for v in r.get("values", [])}
            bad = s.notna() & ~s.astype(str).str.strip().isin(allowed)
        elif rule == "regex":
            bad = s.notna() & ~s.astype(str).str.fullmatch(r.get("pattern", ".*"), na=False)
        else:
            raise ValueError(f"Unknown rule: {rule}")
        bad = bad.fillna(False)
        ex = ", ".join(map(str, s[bad].head(5).tolist()))
        label = rule if rule not in ("range", "allowed", "regex") else \
            f"{rule} {r.get('min', '')}-{r.get('max', '')}" if rule == "range" else f"{rule}"
        out.append(dict(Column=c, Rule=label, Violations=int(bad.sum()), Examples=ex))
    return pd.DataFrame(out, columns=["Column", "Rule", "Violations", "Examples"])


# ----------------------------------------------------------------------
# the score
# ----------------------------------------------------------------------
def data_quality_score(df, fmt=None, incons=None):
    """The documented 0-100 score and how it was made. fmt / incons can be passed in to avoid recomputing."""
    n, m = df.shape
    if n == 0 or m == 0:
        return dict(score=0, grade="n/a", components=[], formula=FORMULA_TEXT, empty=True)
    fmt = format_issues(df) if fmt is None else fmt
    incons = inconsistent_values(df) if incons is None else incons
    missing = int(df.isna().sum().sum())
    dups = _duplicates(df)
    flagged = set(fmt.loc[~fmt["Issue"].isin(["Extra spaces"]), "Column"]) if len(fmt) else set()
    texts = _text_cols(df)
    bad_text = set(incons["Column"]) if len(incons) else set()
    if len(fmt):
        bad_text |= set(fmt.loc[fmt["Issue"] == "Extra spaces", "Column"])
    bad_text &= set(texts)
    orep = outlier_report(df)
    mean_out = float(orep["Percent"].mean()) / 100 if len(orep) else 0.0
    parts = [
        ("Completeness", 100 * (1 - missing / (n * m)), f"{missing:,} of {n * m:,} cells are empty."),
        ("Uniqueness", 100 * (1 - dups / n), f"{dups:,} of {n:,} rows repeat an earlier row."),
        ("Validity", 100 * (1 - len(flagged) / m), f"{len(flagged)} of {m} columns have a type problem."),
        ("Consistency", 100 * (1 - len(bad_text) / len(texts)) if texts else 100.0,
         f"{len(bad_text)} of {len(texts)} text columns are written inconsistently." if texts
         else "No text columns."),
        ("Outlier health", 100 * (1 - min(1.0, mean_out / OUTLIER_ZERO_AT)),
         f"Mean outlier share {mean_out:.2%} across {len(orep)} numeric column(s)."),
    ]
    comps = [dict(Component=name, Weight=WEIGHTS[name], Subscore=round(v, 2),
                  Points=round(v * WEIGHTS[name] / 100, 2), Detail=d) for name, v, d in parts]
    score = int(max(0, min(100, round(sum(p["Points"] for p in comps)))))
    return dict(score=score, grade=grade_for(score), components=comps, formula=FORMULA_TEXT, empty=False)


# ----------------------------------------------------------------------
# profiling
# ----------------------------------------------------------------------
def profile(df):
    n, m = df.shape
    kinds = {c: column_kind(df[c]) for c in df.columns}
    dist = pd.Series(kinds).value_counts().rename_axis("Kind").reset_index(name="Columns") if m else \
        pd.DataFrame(columns=["Kind", "Columns"])
    cells = n * m
    miss = int(df.isna().sum().sum())
    overview = dict(rows=n, columns=m, cells=cells, missing_cells=miss,
                    missing_pct=round(miss / cells * 100, 2) if cells else 0.0,
                    duplicate_rows=_duplicates(df) if n else 0,
                    memory_mb=round(float(df.memory_usage(deep=False).sum()) / 1048576, 2))
    rows = []
    for c in df.columns:
        s = df[c]
        k = kinds[c]
        nn = int(s.notna().sum())
        row = {"Column": c, "Kind": k, "Type": str(s.dtype), "Missing": n - nn,
               "Missing %": round((n - nn) / n * 100, 2) if n else 0.0,
               "Unique": int(s.nunique(dropna=True)),
               "Unique %": round(s.nunique(dropna=True) / nn * 100, 2) if nn else 0.0}
        if k == "numeric" and nn:
            x = pd.to_numeric(s, errors="coerce")
            row.update({"Min": float(x.min()), "Max": float(x.max()), "Mean": float(x.mean()),
                        "Median": float(x.median()), "Std": float(x.std()) if nn > 1 else 0.0,
                        "Skew": float(x.skew()) if nn > 2 else 0.0})
        elif k == "date" and nn:
            row.update({"Earliest": str(s.min()), "Latest": str(s.max())})
        if nn and k in ("text", "boolean"):
            vc = s.astype(str).value_counts()
            row.update({"Top value": vc.index[0], "Top %": round(vc.iloc[0] / nn * 100, 2)})
        rows.append(row)
    cols = pd.DataFrame(rows)
    return dict(overview=overview, dtypes=dist, columns=cols)


def describe_numeric(df):
    nums = _num_cols(df)
    if not nums:
        return pd.DataFrame()
    d = df[nums].apply(pd.to_numeric, errors="coerce").describe(percentiles=[.05, .25, .5, .75, .95]).T
    d["skew"] = df[nums].skew(numeric_only=True)
    d["kurtosis"] = df[nums].kurt(numeric_only=True)
    return d.reset_index().rename(columns={"index": "Column"})


def distribution(df, col, bins=20, top=15):
    """Plot-ready data for one column: histogram, top values or a per-month count."""
    s = df[col]
    k = column_kind(s)
    if k == "numeric":
        x = pd.to_numeric(s, errors="coerce").dropna()
        if x.empty:
            return dict(kind=k, table=pd.DataFrame(columns=["Range", "Count"]))
        counts, edges = np.histogram(x, bins=min(bins, max(1, x.nunique())))
        return dict(kind=k, table=pd.DataFrame({"Range": [f"{a:,.4g} to {b:,.4g}" for a, b in zip(edges[:-1], edges[1:])],
                                                "Start": edges[:-1], "End": edges[1:], "Count": counts}))
    if k == "date":
        d = s.dropna()
        per = d.dt.to_period("M").value_counts().sort_index()
        return dict(kind=k, table=pd.DataFrame({"Month": per.index.astype(str), "Count": per.values}))
    vc = s.astype(str).where(s.notna()).value_counts().head(top)
    return dict(kind=k, table=pd.DataFrame({"Value": vc.index, "Count": vc.values}))


def correlation(df, method="pearson", threshold=0.7):
    """Numeric correlation matrix plus the strongest pairs. Correlation does not prove one thing causes another."""
    nums = [c for c in _num_cols(df) if df[c].nunique(dropna=True) > 1]
    if len(nums) < 2:
        return dict(matrix=pd.DataFrame(), pairs=pd.DataFrame(columns=["A", "B", "Correlation", "Strength"]),
                    note="At least two numeric columns that vary are needed.")
    mat = df[nums].apply(pd.to_numeric, errors="coerce").corr(method=method)
    pairs = []
    for i, a in enumerate(nums):
        for b in nums[i + 1:]:
            r = mat.loc[a, b]
            if pd.notna(r) and abs(r) >= threshold:
                pairs.append(dict(A=a, B=b, Correlation=round(float(r), 3),
                                  Strength="very strong" if abs(r) >= .9 else "strong"))
    pairs = pd.DataFrame(pairs, columns=["A", "B", "Correlation", "Strength"])
    if len(pairs):
        pairs = pairs.reindex(pairs["Correlation"].abs().sort_values(ascending=False).index).reset_index(drop=True)
    return dict(matrix=mat, pairs=pairs,
                note="Correlation shows that two columns move together; it does not show that one causes the other.")


# ----------------------------------------------------------------------
# history helpers (pure, so undo/redo is testable)
# ----------------------------------------------------------------------
def history_add(steps, redo, step):
    steps.append(step)
    redo.clear()                                        # a new step ends the redo line


def history_undo(steps, redo):
    if not steps:
        return None
    s = steps.pop()
    redo.append(s)
    return s


def history_redo(steps, redo):
    if not redo:
        return None
    s = redo.pop()
    steps.append(s)
    return s


def steps_to_json(steps):
    return json.dumps({"app": "DataPilot AI", "kind": "cleaning-recipe", "version": 1, "steps": steps},
                      indent=2, default=str)


def steps_from_json(text):
    """Read a recipe file. Only known step types with the right fields are accepted."""
    try:
        data = json.loads(text)
    except Exception:
        raise ValueError("That is not a valid recipe file.")
    steps = data.get("steps") if isinstance(data, dict) else data
    if not isinstance(steps, list):
        raise ValueError("The recipe file has no list of steps.")
    need = {"drop_columns": ["cols"], "rename": ["old", "new"], "fillna": ["col", "how"], "astype": ["col", "to"],
            "text": ["col", "how"], "filter": ["col", "cmp"], "outliers": ["col"], "calc": ["name", "expr"],
            "bin": ["col"], "datepart": ["col", "part"], "parse_number": ["col"], "parse_date": ["col"],
            "to_bool": ["col"], "standardize_values": ["col", "mapping"], "cap_outliers": ["col"],
            "normalize": ["col"], "replace_values": ["col", "find"], "dropna": [], "drop_duplicates": []}
    clean = []
    for i, s in enumerate(steps):
        if not isinstance(s, dict) or s.get("op") not in tools.KNOWN_OPS:
            raise ValueError(f"Step {i + 1} is not a known cleaning step.")
        missing = [k for k in need[s["op"]] if k not in s]
        if missing:
            raise ValueError(f"Step {i + 1} ({s['op']}) is missing: {', '.join(missing)}.")
        clean.append(s)
    return clean


# ----------------------------------------------------------------------
# preview and before / after
# ----------------------------------------------------------------------
def _quick(df, with_score=True):
    d = dict(rows=len(df), cols=len(df.columns), missing=int(df.isna().sum().sum()),
             duplicates=_duplicates(df) if len(df) else 0)
    d["score"] = data_quality_score(df)["score"] if with_score and len(df) <= 300_000 and len(df) else None
    return d


def preview_step(df, step, max_sample=8):
    """Apply one step to a copy and describe what would change, without touching the data."""
    try:
        after, note = tools.apply_step(df, step)
    except Exception as exc:
        return dict(ok=False, error=str(exc))
    b, a = _quick(df), _quick(after)
    sample, sample_title = pd.DataFrame(), ""
    col = step.get("col") or step.get("old")
    removed = df.index.difference(after.index)
    if len(after) < len(df) and len(removed):
        sample, sample_title = df.loc[removed].head(max_sample), "Rows that would be removed (sample)"
    elif col in df.columns and col in after.columns and len(after) == len(df) and after.index.equals(df.index):
        x, y = df[col], after[col]
        same = (x.astype(str) == y.astype(str)) | (x.isna() & y.isna())
        ch = ~same
        if ch.any():
            sample = pd.DataFrame({"Row": x.index[ch][:max_sample], "Before": x[ch].head(max_sample).values,
                                   "After": y[ch].head(max_sample).values})
            sample_title = f"Values that would change in {col} (sample of {int(ch.sum()):,})"
    new = [c for c in after.columns if c not in df.columns]
    if not len(sample) and new:
        sample, sample_title = after[new].head(max_sample), "New column(s), first rows"
    return dict(ok=True, note=note, before=b, after=a, sample=sample, sample_title=sample_title,
                changed_cells=int(len(sample)))


def compare_frames(before, after):
    """Before / after table, plus column-level changes. Both are plain DataFrames."""
    b, a = _quick(before), _quick(after)
    kinds = lambda d: pd.Series({c: column_kind(d[c]) for c in d.columns}).value_counts()   # noqa: E731
    kb, ka = kinds(before), kinds(after)
    rows = [("Rows", b["rows"], a["rows"]), ("Columns", b["cols"], a["cols"]),
            ("Empty cells", b["missing"], a["missing"]), ("Duplicate rows", b["duplicates"], a["duplicates"]),
            ("Numeric columns", int(kb.get("numeric", 0)), int(ka.get("numeric", 0))),
            ("Text columns", int(kb.get("text", 0)), int(ka.get("text", 0))),
            ("Date columns", int(kb.get("date", 0)), int(ka.get("date", 0))),
            ("Quality score", b["score"], a["score"])]
    table = pd.DataFrame([dict(Metric=m, Before=x, After=y, Change=(y - x) if x is not None and y is not None else None)
                          for m, x, y in rows])
    ch = []
    for c in before.columns:
        if c not in after.columns:
            ch.append(dict(Column=c, Change="removed"))
    for c in after.columns:
        if c not in before.columns:
            ch.append(dict(Column=c, Change="added"))
        elif str(before[c].dtype) != str(after[c].dtype):
            ch.append(dict(Column=c, Change=f"type {before[c].dtype} to {after[c].dtype}"))
        elif int(before[c].isna().sum()) != int(after[c].isna().sum()):
            ch.append(dict(Column=c, Change=f"empty cells {int(before[c].isna().sum()):,} to {int(after[c].isna().sum()):,}"))
    return dict(table=table, columns=pd.DataFrame(ch, columns=["Column", "Change"]))


# ----------------------------------------------------------------------
# the whole analysis in one call, and the downloadable report
# ----------------------------------------------------------------------
def full_analysis(df, dayfirst=True):
    fmt = format_issues(df, dayfirst)
    inc = inconsistent_values(df)
    return dict(profile=profile(df), score=data_quality_score(df, fmt, inc), format=fmt, inconsistent=inc,
                missing=missing_analysis(df), recommendations=missing_recommendations(df),
                outliers=outlier_report(df), correlation=correlation(df), describe=describe_numeric(df))


def all_recommendations(df, analysis=None):
    """One table of recommended fixes (duplicates, empty cells, formats, inconsistent values, outliers)."""
    A = analysis or full_analysis(df)
    rows = []
    dups = A["profile"]["overview"]["duplicate_rows"]
    if dups:
        rows.append(dict(Category="Duplicates", Column="(all columns)", Problem=f"{dups:,} repeated row(s)",
                         Action="Remove duplicate rows", step=dict(op="drop_duplicates")))
    for r in A["recommendations"].itertuples():
        rows.append(dict(Category="Empty cells", Column=r.Column, Problem=f"{r.Missing:,} empty ({r.Percent:.1f}%)",
                         Action=f"{r.Recommendation}. {r.Why}", step=r.step))
    acts = {"Numbers stored as text": "Convert to numbers", "Dates stored as text": "Convert to dates",
            "Mixed date formats": "Convert to dates", "Extra spaces": "Trim the spaces",
            "Yes/No stored as text": "Convert to True/False", "Constant column": "Drop the column",
            "Mixed value types": "Convert to text"}
    for r in A["format"].itertuples():
        rows.append(dict(Category="Format", Column=r.Column, Problem=f"{r.Issue}. {r.Detail}",
                         Action=acts.get(r.Issue, "Fix"), step=r.step))
    for r in A["inconsistent"].itertuples():
        rows.append(dict(Category="Consistency", Column=r.Column,
                         Problem=f"Same value written several ways: {r.Variants}",
                         Action=f"Standardise to '{r.Canonical}'",
                         step=dict(op="standardize_values", col=r.Column, mapping=r.mapping)))
    for r in A["outliers"].itertuples():
        if r.Outliers:
            rows.append(dict(Category="Outliers", Column=r.Column,
                             Problem=f"{r.Outliers:,} value(s) outside {r.Low:,.4g} to {r.High:,.4g} ({r.Percent:.1f}%)",
                             Action="Review them, then cap to the limits (they may be real)",
                             step=dict(op="cap_outliers", col=r.Column, method="iqr", k=1.5)))
    return pd.DataFrame(rows, columns=["Category", "Column", "Problem", "Action", "step"])


def _plain(frame):
    """A copy that is safe to write (no step dicts / mappings, no lists)."""
    f = frame.drop(columns=[c for c in ("step", "mapping") if c in frame.columns]).copy()
    for c in f.columns:
        if f[c].dtype == object:
            f[c] = f[c].map(lambda v: v if isinstance(v, (str, int, float, bool, type(None))) else str(v))
    return f


def report_tables(df, name="data", steps=None, before=None, scope_note="", analysis=None):
    """Everything the report shows, as {sheet name: DataFrame}."""
    A = analysis or full_analysis(df)
    sc = A["score"]
    summary = pd.DataFrame([
        ("Dataset", name), ("Generated", datetime.now().strftime("%Y-%m-%d %H:%M")),
        ("Scope", scope_note or "All rows shown in the app."),
        ("Rows", A["profile"]["overview"]["rows"]), ("Columns", A["profile"]["overview"]["columns"]),
        ("Empty cells", A["profile"]["overview"]["missing_cells"]),
        ("Duplicate rows", A["profile"]["overview"]["duplicate_rows"]),
        ("Data quality score (0-100)", sc["score"]), ("Grade", sc["grade"]), ("Formula", sc["formula"])],
        columns=["Item", "Value"])
    sheets = {"Summary": summary,
              "Score components": pd.DataFrame(sc["components"]),
              "Columns": _plain(A["profile"]["columns"]),
              "Missing values": _plain(A["missing"]["columns"]),
              "Recommendations": _plain(A["recommendations"]),
              "Format issues": _plain(A["format"]),
              "Inconsistent values": _plain(A["inconsistent"]),
              "Outliers": _plain(A["outliers"]),
              "Numeric summary": _plain(A["describe"]) if len(A["describe"]) else pd.DataFrame()}
    if len(A["correlation"]["matrix"]):
        sheets["Correlation"] = A["correlation"]["matrix"].round(4).reset_index().rename(columns={"index": "Column"})
    if before is not None:
        cmp_ = compare_frames(before, df)
        sheets["Before vs after"] = cmp_["table"]
        sheets["Column changes"] = cmp_["columns"]
    if steps:
        sheets["Cleaning steps"] = pd.DataFrame({"Step": range(1, len(steps) + 1),
                                                 "Action": [tools.describe_step(s) for s in steps]})
    return sheets


def quality_report_xlsx(df, name="data", steps=None, before=None, scope_note="", analysis=None):
    sheets = report_tables(df, name, steps, before, scope_note, analysis)
    from openpyxl.styles import Font
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        for title, frame in sheets.items():
            frame.to_excel(xw, sheet_name=title[:31], index=False)
            ws = xw.sheets[title[:31]]
            for cell in ws[1]:
                cell.font = Font(bold=True)
            for i, col in enumerate(frame.columns, 1):
                width = max([len(str(col))] + [len(str(v)) for v in frame[col].head(200)]) + 2
                ws.column_dimensions[ws.cell(1, i).column_letter].width = min(60, max(10, width))
            ws.freeze_panes = "A2"
            for row in ws.iter_rows(min_row=2):
                for cell in row:
                    if isinstance(cell.value, str) and cell.value[:1] in ("=", "+", "-", "@"):
                        cell.data_type = "s"                 # text from the data must never run as a formula
                        cell.quotePrefix = True
    return buf.getvalue()


def quality_report_html(df, name="data", steps=None, before=None, scope_note="", analysis=None):
    sheets = report_tables(df, name, steps, before, scope_note, analysis)
    sc = (analysis or full_analysis(df))["score"]
    color = "#1a9850" if sc["score"] >= 75 else "#f39c12" if sc["score"] >= 55 else "#d73027"
    parts = [f"<h1>Data quality report: {html.escape(str(name))}</h1>",
             f"<p class='muted'>Generated {datetime.now():%Y-%m-%d %H:%M}. {html.escape(scope_note)}</p>",
             f"<div class='score' style='border-color:{color}'><b style='color:{color}'>{sc['score']}</b>/100 "
             f"<span>{html.escape(str(sc['grade']))}</span></div>",
             f"<p class='muted'>{html.escape(sc['formula'])}</p>"]
    for title, frame in sheets.items():
        if title == "Summary" or frame is None or frame.empty:
            continue
        parts.append(f"<h2>{html.escape(title)}</h2>" + frame.head(300).to_html(index=False, escape=True, border=0,
                                                                                 na_rep=""))
    css = ("body{font-family:Segoe UI,Arial,sans-serif;margin:32px auto;max-width:1100px;color:#1f2937;padding:0 16px}"
           "h1{margin-bottom:4px}h2{margin-top:28px;border-bottom:2px solid #e5e7eb;padding-bottom:4px}"
           ".muted{color:#6b7280;font-size:13px}.score{display:inline-block;border:3px solid;border-radius:14px;"
           "padding:10px 22px;font-size:26px}.score span{font-size:16px;margin-left:8px;color:#374151}"
           "table{border-collapse:collapse;font-size:13px;display:block;overflow-x:auto}"
           "th{background:#f3f4f6;text-align:left}th,td{padding:5px 10px;border-bottom:1px solid #e5e7eb}")
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>Data quality report</title>"
            f"<style>{css}</style></head><body>{''.join(parts)}</body></html>").encode("utf-8")
