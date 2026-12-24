"""
datapilot_bi.py - logic behind the Power BI style dashboard upgrades (no Streamlit code, so it is testable)
===========================================================================================================
    date_preset        relative date ranges ("Last 30 days", "Year to date" ...) measured from the data's latest date
    points_to_filter   a click on a chart -> a cross-filter for the other charts
    apply_filters      apply several cross-filters to a frame
    drill_*            hierarchy drill-down (Region > Product > Customer) with a breadcrumb path
    kpi_status         target tracking (on target / close / behind)
    sparkline_svg      tiny trend line drawn inside a KPI card
    recommend_tiles    a sensible first dashboard for any data set
"""

from datetime import date, timedelta
from html import escape

import numpy as np
import pandas as pd

PRESETS = ["All time", "Last 7 days", "Last 30 days", "Last 90 days", "Last 12 months", "This month",
           "Last month", "Quarter to date", "Year to date", "Last year"]

# chart types where clicking a bar / slice means "this category"
CLICK_KEY = {"Column": "x", "Stacked column": "x", "100% stacked column": "x", "Bar (horizontal)": "y", "Funnel": "y",
             "Pie": "label", "Donut": "label", "Treemap": "label", "Sunburst": "label"}


def _d(x):
    return x.date() if hasattr(x, "date") else x


def date_preset(name, max_date, min_date=None):
    """(first_day, last_day) for a preset, measured back from the latest date in the data (not from today)."""
    hi = _d(max_date)
    lo_data = _d(min_date) if min_date is not None else None
    if name in (None, "All time"):
        return (lo_data or hi - timedelta(days=3650)), hi
    if name.startswith("Last ") and name.endswith(" days"):
        n = int(name.split()[1])
        return hi - timedelta(days=n - 1), hi
    if name == "Last 12 months":
        try:
            return hi.replace(year=hi.year - 1) + timedelta(days=1), hi
        except ValueError:                                           # 29 February
            return hi.replace(year=hi.year - 1, day=28) + timedelta(days=1), hi
    if name == "This month":
        return hi.replace(day=1), hi
    if name == "Last month":
        first = hi.replace(day=1)
        last = first - timedelta(days=1)
        return last.replace(day=1), last
    if name == "Quarter to date":
        q0 = 3 * ((hi.month - 1) // 3) + 1
        return date(hi.year, q0, 1), hi
    if name == "Year to date":
        return date(hi.year, 1, 1), hi
    if name == "Last year":
        return date(hi.year - 1, 1, 1), date(hi.year - 1, 12, 31)
    raise ValueError(f"Unknown preset {name!r}")


def points_to_filter(cfg, points):
    """Clicked chart points -> (column, [values as text]) or None when this chart type has no clear category."""
    key = CLICK_KEY.get(cfg.get("type"))
    if not key or not points:
        return None
    vals = []
    for p in points:
        v = p.get(key)
        if v is None:
            v = p.get("label", p.get("x"))
        if v is not None and str(v) not in vals:
            vals.append(str(v))
    return (cfg["x"], vals) if vals else None


def apply_filters(df, filters):
    """filters: {column: [values]} -> rows where every column matches one of its values."""
    out = df
    for col, vals in (filters or {}).items():
        if col in out.columns and vals:
            out = out[out[col].astype(str).isin([str(v) for v in vals])]
    return out


# ---------------------------------------------------------------- drill-down
def drill_filter(df, levels, path):
    """Rows that belong to the clicked path (path[i] is the chosen value of levels[i])."""
    out = df
    for col, val in zip(levels, path):
        out = out[out[col].astype(str) == str(val)]
    return out


def drill_table(df, levels, path, measure, agg="sum", topn=30):
    """One row per value of the NEXT level below the path, with the measure and the share of the total."""
    if len(path) >= len(levels):
        raise ValueError("Already at the lowest level.")
    sub = drill_filter(df, levels, path)
    col = levels[len(path)]
    if measure is None:
        g = sub.groupby(col).size().rename("Value").reset_index()
    else:
        g = sub.groupby(col)[measure].agg(agg).rename("Value").reset_index()
    g = g.sort_values("Value", ascending=False).head(topn)
    tot = g["Value"].sum()
    if agg in ("sum", "count") or measure is None:
        g["Share %"] = (g["Value"] / tot * 100).round(1) if tot else 0.0
    g[col] = g[col].astype(str)
    return g.reset_index(drop=True)


def breadcrumb(levels, path):
    return " › ".join(["All"] + [str(p) for p in path]) + (f"   (next: {levels[len(path)]})" if len(path) < len(levels) else "")


# ---------------------------------------------------------------- KPI helpers
def kpi_status(value, target, higher_is_better=True):
    """('on' | 'near' | 'off' | 'none', share of target)"""
    if target is None or target == 0 or value is None or pd.isna(value):
        return "none", None
    ratio = float(value) / float(target) if higher_is_better else float(target) / float(value) if value else 0.0
    return ("on" if ratio >= 1 else "near" if ratio >= 0.9 else "off"), ratio


def fmt_short(v, prefix="", suffix=""):
    if v is None or pd.isna(v):
        return "-"
    a = abs(v)
    for lim, suf in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= lim:
            return f"{prefix}{v / lim:,.2f}{suf}{suffix}"
    body = f"{v:,.0f}" if float(v).is_integer() else f"{v:,.2f}"
    return f"{prefix}{body}{suffix}"


def period_series(df, date_col, value_col, agg="sum", max_points=24):
    """Monthly (or daily when the data spans < 60 days) series used for sparklines."""
    d = df.dropna(subset=[date_col])
    if d.empty:
        return []
    span = (d[date_col].max() - d[date_col].min()).days
    rule = "MS" if span >= 60 else "D"
    if value_col is None:
        s = d.set_index(date_col).sort_index().resample(rule).size()
    else:
        s = d.set_index(date_col)[value_col].sort_index().resample(rule).agg(agg)
    s = s.fillna(0) if agg in ("sum", "count") or value_col is None else s.interpolate().ffill().bfill()
    return [float(v) for v in s.values[-max_points:]]


def sparkline_svg(values, color="#00b4d8", w=120, h=30):
    vals = [float(v) for v in values if v is not None and not pd.isna(v)]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    pts = " ".join(f"{i * (w - 4) / (len(vals) - 1) + 2:.1f},{h - 3 - (v - lo) / span * (h - 6):.1f}" for i, v in enumerate(vals))
    return (f'<svg class="spark" viewBox="0 0 {w} {h}" width="{w}" height="{h}" preserveAspectRatio="none">'
            f'<polyline points="{pts}" fill="none" stroke="{escape(color)}" stroke-width="2" '
            'stroke-linejoin="round" stroke-linecap="round"/></svg>')


# ---------------------------------------------------------------- recommended dashboard
def recommend_tiles(df, nums, dates, cats, measure=None, agg="sum", max_tiles=6):
    """A sensible first dashboard: each item uses the same keys as the chart editor (type, x, y, z, col, agg, top, title)."""
    m = measure if measure in nums else (nums[0] if nums else None)
    cols = list(df.columns)
    tiles = []
    first_cat = cats[0] if cats else None
    verb = {"sum": "Total", "mean": "Average", "median": "Median", "count": "Count of", "max": "Highest", "min": "Lowest"}.get(agg, "Total")

    def add(**kw):
        kw.setdefault("agg", agg)
        kw.setdefault("top", 12)
        kw.setdefault("col", None)
        kw.setdefault("z", m or cols[0])
        tiles.append(kw)

    if m and dates:
        add(type="Line", x=dates[0], y=m, title=f"{verb} {m} over time")
    if m and first_cat:
        add(type="Column", x=first_cat, y=m, top=10, title=f"{verb} {m} by {first_cat}")
    if m and len(cats) > 1:
        add(type="Donut", x=cats[1], y=m, title=f"Share of {m} by {cats[1]}")
    if len(nums) >= 2:
        c = df[nums].corr().abs()
        best, pair = -1.0, None
        for i, a in enumerate(nums):
            for b in nums[i + 1:]:
                v = c.loc[a, b]
                if not np.isnan(v) and v > best:
                    best, pair = v, (a, b)
        if pair:
            add(type="Scatter", x=pair[0], y=pair[1], col=first_cat, title=f"{pair[1]} vs {pair[0]}")
    if m and len(cats) > 1:
        add(type="Heatmap", x=cats[0], y=m, col=cats[1], title=f"{verb} {m}: {cats[0]} × {cats[1]}")
    if m:
        add(type="Histogram", x=first_cat or cols[0], y=m, title=f"How {m} is distributed")
    if m and len(cats) > 2:
        add(type="Bar (horizontal)", x=cats[2], y=m, top=8, title=f"Top {cats[2]} by {m}")
    if not tiles and cols:
        add(type="Column", x=cols[0], y=nums[0] if nums else cols[0], title=f"{cols[0]}")
    return tiles[:max_tiles]


# ======================================================================
# Report-style dashboard ("Sales Performance Analytics" layout)
# ======================================================================
def fmt_money(v, prefix="₹", style="indian"):
    """₹3.67L / ₹34.11K (Indian: K, L lakh, Cr crore) or $3.67M (international: K, M, B)."""
    if v is None or pd.isna(v):
        return "-"
    v = float(v)
    a = abs(v)
    steps = ((1e7, "Cr"), (1e5, "L"), (1e3, "K")) if style == "indian" else ((1e9, "B"), (1e6, "M"), (1e3, "K"))
    for lim, suf in steps:
        if a >= lim:
            return f"{'-' if v < 0 else ''}{prefix}{a / lim:,.2f}{suf}"
    return f"{'-' if v < 0 else ''}{prefix}{a:,.0f}" if a >= 100 else f"{'-' if v < 0 else ''}{prefix}{a:,.2f}".rstrip("0").rstrip(".")


def fmt_full(v, prefix="₹"):
    """Exact amount with thousands separators, e.g. ₹185,258."""
    if v is None or pd.isna(v):
        return "-"
    return f"{'-' if v < 0 else ''}{prefix}{abs(float(v)):,.0f}"


ROLE_HINTS = {
    "date": ("date", "day", "time", "month"),
    "sales": ("net sales", "netsales", "sales", "revenue", "amount", "turnover", "total"),
    "profit": ("profit", "margin amount", "gain"),
    "units": ("units", "quantity", "qty", "pieces", "volume"),
    "category": ("category", "segment", "department", "group", "type of product", "class"),
    "product": ("product", "item", "sku", "article", "name"),
    "channel": ("sale type", "channel", "saletype", "source", "mode of sale", "store"),
    "payment": ("payment", "pay mode", "tender"),
    "selling_price": ("selling price", "sell price", "unit price", "price", "mrp", "rate"),
    "buying_price": ("buying price", "cost price", "purchase price", "buy price", "cost", "cogs"),
    "discount": ("discount", "disc"),
}


def guess_roles(columns, kinds, nunique=None):
    """Best guess of which column plays which role. Returns {role: column or None}."""
    nunique = nunique or {}
    used, out = set(), {}

    def pick(role, want=None, exclude=()):
        for hint in ROLE_HINTS[role]:
            for c in columns:
                if c in used or c in exclude or (want and kinds.get(c) != want):
                    continue
                if hint in str(c).lower():
                    used.add(c)
                    return c
        return None
    out["date"] = pick("date", "date")
    out["profit"] = pick("profit", "number")
    out["sales"] = pick("sales", "number")
    out["units"] = pick("units", "number")
    out["buying_price"] = pick("buying_price", "number")
    out["selling_price"] = pick("selling_price", "number")
    out["discount"] = pick("discount", "number")
    out["payment"] = pick("payment", "text")
    out["channel"] = pick("channel", "text")
    out["category"] = pick("category", "text")
    out["product"] = pick("product", "text")
    if out["sales"] is None:
        nums = [c for c in columns if kinds.get(c) == "number" and c not in used]
        out["sales"] = nums[0] if nums else None
    return out


def measure_sql(roles, derive, qi):
    """SQL aggregate expressions for sales / profit / units. `qi` quotes a column name.
    derive=True: Net Sales = qty*price*(1-disc/100); Profit = Net Sales - qty*buying price (like the reference report)."""
    q, p, b, dsc = roles.get("units"), roles.get("selling_price"), roles.get("buying_price"), roles.get("discount")
    out = {"sales": None, "profit": None, "units": None, "method": ""}
    if derive and q and p:
        net = f"{qi(q)} * {qi(p)}" + (f" * (1 - {qi(dsc)} / 100.0)" if dsc else "")
        out["sales"] = f"sum({net})"
        out["method"] = (f"Net Sales = {q} × {p}" + (f" × (1 − {dsc} ÷ 100)" if dsc else ""))
        if b:
            out["profit"] = f"sum({net} - {qi(q)} * {qi(b)})"
            out["method"] += f"; Profit = Net Sales − {q} × {b}"
    else:
        if roles.get("sales"):
            out["sales"] = f"sum({qi(roles['sales'])})"
            out["method"] = f"Sales = total of {roles['sales']}"
        if roles.get("profit"):
            out["profit"] = f"sum({qi(roles['profit'])})"
            out["method"] += f"; Profit = total of {roles['profit']}"
    if q:
        out["units"] = f"sum({qi(q)})"
    return out


def key_insights(cat_table, cat_name, chan_table, chan_name, measure_label, prefix="₹", style="indian", trend=None):
    """Short plain-language findings from the computed tables (all numbers come from the tables)."""
    out = []
    if cat_table is not None and len(cat_table):
        top, tot = cat_table.iloc[0], cat_table["m0"].sum()
        share = f" ({top['m0'] / tot:.1%} of the total)" if tot else ""
        out.append(f"<b>{escape(str(top.iloc[0]))}</b> leads {escape(cat_name.lower())} {escape(measure_label.lower())} with "
                   f"<b>{fmt_full(top['m0'], prefix)}</b>{share} (highest among {len(cat_table)} {escape(cat_name.lower())} values).")
    if chan_table is not None and len(chan_table):
        top, tot = chan_table.iloc[0], chan_table["m0"].sum()
        out.append(f"<b>{escape(str(top.iloc[0]))}</b> is the largest {escape(chan_name.lower())} with "
                   f"<b>{fmt_full(top['m0'], prefix)}</b>" + (f" ({top['m0'] / tot:.1%} of total {escape(measure_label.lower())})." if tot else "."))
    if trend is not None and len(trend) >= 2 and trend["m0"].iloc[-2]:
        a, b = trend["m0"].iloc[-2], trend["m0"].iloc[-1]
        out.append(f"{escape(measure_label)} {'rose' if b >= a else 'fell'} <b>{abs(b - a) / abs(a):.1%}</b> in the latest month "
                   f"compared with the month before.")
    return out


PALETTES = {
    "Corporate blue": dict(bg1="#0a2a6b", bg2="#0b3d91", page="#eaf0fa", kpi1="#0f6e7a", kpi2="#0a8f9b", accent="#00b8d4",
                           shades=["#0d3b9e", "#00b8d4", "#33c9e6", "#7fdcf0", "#b7ecf7"], ins1="#0e6e78", ins2="#12939c"),
    "Emerald": dict(bg1="#064e3b", bg2="#047857", page="#ecfdf5", kpi1="#065f46", kpi2="#10b981", accent="#34d399",
                    shades=["#065f46", "#10b981", "#34d399", "#6ee7b7", "#a7f3d0"], ins1="#047857", ins2="#10b981"),
    "Royal purple": dict(bg1="#2e1065", bg2="#5b21b6", page="#f5f3ff", kpi1="#6d28d9", kpi2="#8b5cf6", accent="#a78bfa",
                         shades=["#4c1d95", "#7c3aed", "#a78bfa", "#c4b5fd", "#ddd6fe"], ins1="#6d28d9", ins2="#8b5cf6"),
    "Sunset": dict(bg1="#7c2d12", bg2="#c2410c", page="#fff7ed", kpi1="#c2410c", kpi2="#f97316", accent="#fb923c",
                   shades=["#9a3412", "#ea580c", "#fb923c", "#fdba74", "#fed7aa"], ins1="#c2410c", ins2="#f97316"),
}


def report_html(title, subtitle, kpis, figs, insights, footer, method, palette="Corporate blue", filters_text=""):
    """Self-contained HTML page of the report view (figs are plotly figures)."""
    p = PALETTES.get(palette, PALETTES["Corporate blue"])
    cards = "".join(f'<div class="k"><div class="kl">{escape(k["label"])}</div><div class="kv">{escape(k["value"])}</div></div>'
                    for k in kpis)
    plots = "".join('<div class="c">' + f.to_html(full_html=False, include_plotlyjs="cdn" if i == 0 else False,
                                                  config={"displaylogo": False, "responsive": True}) + "</div>"
                    for i, f in enumerate(figs))
    ins = "".join(f"<li>{t}</li>" for t in insights)
    css = (f"body{{margin:0;font-family:Segoe UI,system-ui,Arial,sans-serif;background:{p['page']};color:#10213f}}"
           f".w{{max-width:1300px;margin:0 auto;padding:18px}}"
           f".h{{background:linear-gradient(120deg,{p['bg1']},{p['bg2']});color:#fff;border-radius:14px;padding:18px 24px;margin-bottom:14px}}"
           f".h h1{{margin:0;font-size:1.7rem;letter-spacing:.04em}}.h p{{margin:4px 0 0;opacity:.85}}"
           f".ks{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px;margin-bottom:14px}}"
           f".k{{background:linear-gradient(120deg,{p['kpi1']},{p['kpi2']});color:#fff;border-radius:12px;padding:14px 18px}}"
           f".kl{{font-size:.8rem;opacity:.9;letter-spacing:.05em;text-transform:uppercase}}.kv{{font-size:1.9rem;font-weight:800}}"
           f".g{{display:grid;grid-template-columns:repeat(auto-fit,minmax(380px,1fr));gap:14px}}"
           f".c{{background:#fff;border-radius:12px;padding:8px;box-shadow:0 2px 8px #0002;overflow:hidden}}"
           f".i{{background:linear-gradient(130deg,{p['ins1']},{p['ins2']});color:#fff;border-radius:12px;padding:6px 20px}}"
           f".f{{margin-top:14px;background:#fff;border-radius:10px;padding:10px 16px;font-size:.82rem;display:flex;gap:24px;flex-wrap:wrap}}")
    return (f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{escape(title)}</title><style>{css}</style></head><body><div class='w'>"
            f"<div class='h'><h1>{escape(title)}</h1><p>{escape(subtitle)}{(' · ' + escape(filters_text)) if filters_text else ''}</p></div>"
            f"<div class='ks'>{cards}</div><div class='g'>{plots}<div class='i'><h3>Key Insights</h3><ul>{ins}</ul></div></div>"
            f"<div class='f'><span>{escape(footer)}</span><span>{escape(method)}</span></div></div></body></html>")
