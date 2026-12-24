"""
datapilot_reportfiles.py - turn a datapilot_fullreport.Report into HTML, Excel, PDF and PowerPoint files
=======================================================================================================
Every renderer reads the same Report, so the four files carry the same findings. No renderer calculates anything.
Charts: interactive Plotly in HTML, native charts in Excel and PowerPoint (editable), drawn with reportlab in the PDF
(no headless browser is needed anywhere).

Excel safety: text that starts with = + - @ is always stored as TEXT (harden_sheet / put_cell / safe_row), so a value in
someone's data can never run as a formula when the workbook is opened.
"""
import html as _html
import io
import re
import zipfile

import numpy as np
import pandas as pd

PALETTE = ["#00b4d8", "#2ecc71", "#f1c40f", "#e74c3c", "#9b59b6", "#e67e22"]
TAG_NOTE = {"facts": "Calculated from the data", "hypotheses": "Not proven: possible explanations to check",
            "recommendations": "Suggested actions, backed by the findings"}
MAX_EXCEL_ROWS = 200_000
_FORMULA_START = ("=", "+", "-", "@")


def _clean(v):
    """Make a table cell safe for any writer."""
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating,)):
        return None if np.isnan(v) else float(v)
    if isinstance(v, (pd.Timestamp,)):
        return v.to_pydatetime()
    if isinstance(v, (list, dict, tuple, set)):
        return str(v)
    return v


def _cell_text(v):
    v = _clean(v)
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:,.2f}" if abs(v) < 1e6 else f"{v:,.0f}"
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


# ----------------------------------------------------------------------
# Excel safety helpers (also used by the older exports)
# ----------------------------------------------------------------------
def put_cell(ws, row, col, value):
    """Write a value; text from user data is always stored as TEXT, never as a formula."""
    c = ws.cell(row, col)
    v = _clean(value)
    c.value = v
    if isinstance(v, str) and v[:1] in _FORMULA_START:
        c.data_type = "s"
        c.quotePrefix = True
    return c


def harden_sheet(ws):
    """After pandas has written a sheet: make every text cell that starts with = + - @ plain text, not a formula."""
    for row in ws.iter_rows():
        for cell in row:
            v = cell.value
            if isinstance(v, str) and v[:1] in _FORMULA_START and cell.data_type != "s":
                cell.data_type = "s"
                cell.quotePrefix = True


def safe_row(ws, row):
    """For openpyxl write-only sheets: a row whose text cells can never be formulas."""
    from openpyxl.cell import WriteOnlyCell
    out = []
    for v in row:
        if isinstance(v, str) and v[:1] in _FORMULA_START:
            c = WriteOnlyCell(ws, value=v)
            c.data_type = "s"
            out.append(c)
        else:
            out.append(v)
    return out


def _slug(text, used):
    base = re.sub(r"[\\/*?:\[\]]", "", text)[:28].strip() or "Sheet"
    name, k = base, 2
    while name in used:
        name, k = f"{base[:25]} {k}", k + 1
    used.add(name)
    return name


# ----------------------------------------------------------------------
# HTML (interactive Plotly, opens offline)
# ----------------------------------------------------------------------
def _figure(chart, dark):
    import plotly.graph_objects as go
    fig = go.Figure()
    names = list(chart.series)
    if chart.kind == "hbar":
        v = chart.series[names[0]]
        fig.add_bar(x=v[::-1], y=chart.categories[::-1], orientation="h", name=names[0], marker_color=PALETTE[0])
    elif chart.kind == "bar":
        for i, n in enumerate(names):
            fig.add_bar(x=chart.categories, y=chart.series[n], name=n, marker_color=PALETTE[i % 6])
    elif chart.kind == "line":
        for i, n in enumerate(names):
            fig.add_scatter(x=chart.categories, y=chart.series[n], name=n, mode="lines+markers", connectgaps=False,
                            line=dict(color=PALETTE[i % 6], dash="dash" if n.lower().startswith("forecast") else "solid"))
    else:                                                       # bar_line
        fig.add_bar(x=chart.categories, y=chart.series[names[0]], name=names[0], marker_color=PALETTE[0], opacity=.75)
        for i, n in enumerate(names[1:], 1):
            second = n.strip().endswith("%")
            fig.add_scatter(x=chart.categories, y=chart.series[n], name=n, mode="lines+markers", yaxis="y2" if second else "y",
                            line=dict(color=PALETTE[i % 6]))
        if any(n.strip().endswith("%") for n in names[1:]):
            fig.update_layout(yaxis2=dict(overlaying="y", side="right", range=[0, 105], title="%"))
    fig.update_layout(title=chart.title, height=380, margin=dict(l=20, r=20, t=50, b=20), template="plotly_dark" if dark else "plotly_white",
                      legend=dict(orientation="h", y=-0.2), yaxis_title=chart.y_title or None)
    return fig


def to_html(rep, dark=False):
    esc = _html.escape
    first = [True]
    toc = "".join(f'<li><a href="#s-{esc(s.key)}">{esc(s.title)}</a></li>' for s in rep.sections)
    parts = []
    for s in rep.sections:
        tagcls = f" tag-{s.tag}" if s.tag else ""
        parts.append(f'<section id="s-{esc(s.key)}" class="sec{tagcls}"><h2>{esc(s.title)}</h2>')
        if s.tag:
            parts.append(f'<p class="badge">{esc(TAG_NOTE[s.tag])}</p>')
        for p in s.paragraphs:
            parts.append(f"<p>{esc(p)}</p>")
        if s.bullets:
            parts.append("<ul>" + "".join(f"<li>{esc(b.strip())}</li>" for b in s.bullets) + "</ul>")
        for ch in s.charts:
            parts.append(_figure(ch, dark).to_html(full_html=False, include_plotlyjs=True if first[0] else False,
                                                   config={"displaylogo": False}))
            first[0] = False
        for cap, t in s.tables:
            parts.append(f"<h3>{esc(cap)}</h3>" + "<div class='tw'>" + t.head(200).to_html(index=False, escape=True, border=0, na_rep="",
                                                                                          float_format=lambda x: f"{x:,.2f}") + "</div>")
        parts.append("</section>")
    if rep.skipped:
        parts.append('<section class="sec"><h2>Not included</h2><p>These parts were left out because the data could not support them:</p><ul>'
                     + "".join(f"<li><b>{esc(a)}</b>: {esc(b)}</li>" for a, b in rep.skipped) + "</ul></section>")
    css = ("""
:root{--bg:#ffffff;--fg:#1f2937;--mut:#6b7280;--card:#f8fafc;--line:#e5e7eb;--acc:#0077b6}
body.dark{--bg:#0f172a;--fg:#e2e8f0;--mut:#94a3b8;--card:#1e293b;--line:#334155;--acc:#38bdf8}
body{font-family:Segoe UI,Arial,sans-serif;background:var(--bg);color:var(--fg);margin:0;line-height:1.5}
header{padding:28px 6vw;background:linear-gradient(135deg,#023e8a,#0096c7);color:#fff}
header h1{margin:0 0 4px;font-size:28px}header p{margin:2px 0;opacity:.9}
main{display:grid;grid-template-columns:230px 1fr;gap:28px;padding:20px 6vw}
nav{position:sticky;top:12px;align-self:start;font-size:13px}nav ol{padding-left:18px}nav a{color:var(--acc);text-decoration:none}
.sec{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:6px 22px 16px;margin-bottom:18px}
.sec h2{border-bottom:2px solid var(--line);padding-bottom:6px}h3{margin:18px 0 6px;font-size:15px;color:var(--mut)}
.badge{display:inline-block;font-size:12px;padding:2px 10px;border-radius:99px;border:1px solid var(--line);color:var(--mut)}
.tag-facts{border-left:5px solid #0096c7}.tag-hypotheses{border-left:5px solid #f1c40f}.tag-recommendations{border-left:5px solid #2ecc71}
.tw{overflow-x:auto}table{border-collapse:collapse;font-size:13px;width:100%}
th{background:var(--line);text-align:left}th,td{padding:5px 10px;border-bottom:1px solid var(--line);vertical-align:top}
footer{padding:16px 6vw;color:var(--mut);font-size:12px}
@media (max-width:900px){main{grid-template-columns:1fr}nav{position:static}}
@media print{nav{display:none}main{display:block}.sec{break-inside:avoid;border:0}}""")
    doc = (f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
           f"<title>{esc(rep.title)}</title><style>{css}</style></head><body class=\"{'dark' if dark else ''}\">"
           f"<header><h1>{esc(rep.title)}</h1><p>Generated {esc(rep.generated)}</p><p>{esc(rep.scope)}</p></header>"
           f"<main><nav><b>Contents</b><ol>{toc}</ol></nav><div>{''.join(parts)}</div></main>"
           f"<footer>{esc(rep.meta.get('version', ''))} · every number in this report was calculated from the data.</footer></body></html>")
    return doc.encode("utf-8")


# ----------------------------------------------------------------------
# Excel
# ----------------------------------------------------------------------
def _xl_chart(ws, chart, anchor_row, col=1):
    """Write the chart's data to the sheet and add a native, editable Excel chart that reads from it."""
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.styles import Font
    names = list(chart.series)
    put_cell(ws, anchor_row, col, chart.title).font = Font(bold=True)
    hdr = anchor_row + 1
    put_cell(ws, hdr, col, "Category")
    for j, n in enumerate(names, 1):
        put_cell(ws, hdr, col + j, n)
    for i, cat in enumerate(chart.categories, 1):
        put_cell(ws, hdr + i, col, str(cat))
        for j, n in enumerate(names, 1):
            v = _clean(chart.series[n][i - 1])
            cell = put_cell(ws, hdr + i, col + j, round(v, 2) if isinstance(v, float) else v)
            if isinstance(v, float):
                cell.number_format = "#,##0.00"
    last = hdr + len(chart.categories)
    cats = Reference(ws, min_col=col, min_row=hdr + 1, max_row=last)
    if chart.kind == "line":
        ch = LineChart()
        ch.add_data(Reference(ws, min_col=col + 1, max_col=col + len(names), min_row=hdr, max_row=last), titles_from_data=True)
    elif chart.kind == "bar_line" and len(names) > 1:
        ch = BarChart()
        ch.type = "col"
        ch.add_data(Reference(ws, min_col=col + 1, min_row=hdr, max_row=last), titles_from_data=True)
        ln = LineChart()
        ln.add_data(Reference(ws, min_col=col + 2, max_col=col + len(names), min_row=hdr, max_row=last), titles_from_data=True)
        if any(n.strip().endswith("%") for n in names[1:]):
            ln.y_axis.axId = 200                       # percentages on their own right-hand axis
            ln.y_axis.crosses = "max"
        ch.set_categories(cats)
        ch += ln
    else:
        ch = BarChart()
        ch.type = "bar" if chart.kind == "hbar" else "col"
        ch.add_data(Reference(ws, min_col=col + 1, max_col=col + len(names), min_row=hdr, max_row=last), titles_from_data=True)
    if chart.kind != "bar_line" or len(names) < 2:
        ch.set_categories(cats)
    ch.title, ch.height, ch.width = chart.title, 8.5, 17
    ws.add_chart(ch, ws.cell(hdr, col + len(names) + 2).coordinate)
    return max(last + 2, hdr + 19)


def to_xlsx(rep, df=None, include_data=False):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    used = set()
    head_fill = PatternFill("solid", fgColor="0077B6")
    tag_fill = {"facts": "DDEFF7", "hypotheses": "FFF4CC", "recommendations": "DFF5E6"}

    def put_section(ws, s):
        r = 1
        put_cell(ws, r, 1, s.title).font = Font(bold=True, size=15)
        r += 1
        if s.tag:
            c = put_cell(ws, r, 1, TAG_NOTE[s.tag])
            c.fill = PatternFill("solid", fgColor=tag_fill[s.tag])
            c.font = Font(italic=True)
            r += 1
        for p in s.paragraphs:
            put_cell(ws, r, 1, p).alignment = Alignment(wrap_text=True, vertical="top")
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=8)
            ws.row_dimensions[r].height = max(15, 15 * (len(p) // 110 + 1))
            r += 1
        for b in s.bullets:
            put_cell(ws, r, 1, "• " + b.strip()).alignment = Alignment(wrap_text=True, vertical="top")
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=8)
            ws.row_dimensions[r].height = max(15, 15 * (len(b) // 110 + 1))
            r += 1
        r += 1
        for cap, t in s.tables:
            put_cell(ws, r, 1, cap).font = Font(bold=True)
            r += 1
            for j, col in enumerate(t.columns, 1):
                c = put_cell(ws, r, j, str(col))
                c.font, c.fill = Font(bold=True, color="FFFFFF"), head_fill
            for row in t.itertuples(index=False):
                r += 1
                for j, v in enumerate(row, 1):
                    c = put_cell(ws, r, j, v)
                    if isinstance(c.value, float):
                        c.number_format = "#,##0.00"
                    elif isinstance(c.value, str):
                        c.alignment = Alignment(wrap_text=True, vertical="top")
            r += 2
        for ch in s.charts:
            r = _xl_chart(ws, ch, r)
        for j in range(1, 9):
            ws.column_dimensions[ws.cell(1, j).column_letter].width = 22 if j > 1 else 30

    first = True
    for s in rep.sections:
        ws = wb.active if first else wb.create_sheet()
        first = False
        ws.title = _slug(s.title, used)
        put_section(ws, s)
    if rep.skipped:
        ws = wb.create_sheet(_slug("Not included", used))
        put_cell(ws, 1, 1, "Not included").font = Font(bold=True, size=15)
        for i, (a, b) in enumerate(rep.skipped, 3):
            put_cell(ws, i, 1, a).font = Font(bold=True)
            put_cell(ws, i, 2, b)
        ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 38, 90
    if include_data and df is not None:
        ws = wb.create_sheet(_slug("Data", used))
        d = df.head(MAX_EXCEL_ROWS)
        for j, col in enumerate(d.columns, 1):
            c = put_cell(ws, 1, j, str(col))
            c.font, c.fill = Font(bold=True, color="FFFFFF"), head_fill
        for i, row in enumerate(d.itertuples(index=False), 2):
            for j, v in enumerate(row, 1):
                put_cell(ws, i, j, v)
        ws.freeze_panes = "A2"
        if len(df) > MAX_EXCEL_ROWS:
            put_cell(ws, len(d) + 3, 1, f"Only the first {MAX_EXCEL_ROWS:,} of {len(df):,} rows are shown.")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ----------------------------------------------------------------------
# PDF (reportlab; charts drawn directly)
# ----------------------------------------------------------------------
def _pdf_text(s):
    s = str(s).replace("₹", "Rs. ").replace("€", "EUR ").replace("£", "GBP ").replace("·", "-").replace("•", "-")
    s = s.replace("–", "-").replace("—", "-").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("≈", "~")
    s = s.replace("²", "2").replace("×", "x").replace("→", "->").replace("…", "...")
    return s.encode("latin-1", "ignore").decode("latin-1")


def _tick(v):
    if v == 0:
        return "0"
    a = abs(v)
    return f"{v / 1e6:,.1f}M" if a >= 1e6 else f"{v / 1e3:,.0f}k" if a >= 1e4 else f"{v:,.0f}" if a >= 100 else f"{v:,.1f}"


def _draw_chart(chart, width, height):
    from reportlab.graphics.shapes import Drawing, Line, PolyLine, Rect, String
    from reportlab.lib import colors
    d = Drawing(width, height)
    names = list(chart.series)
    d.add(String(8, height - 14, _pdf_text(chart.title), fontSize=10, fontName="Helvetica-Bold"))
    _S = lambda *a, **k: String(*a, **dict(fontName="Helvetica", **k))      # noqa: E731
    left, bottom, top, right = (150 if chart.kind == "hbar" else 46), 40, 26, 40
    pw, ph = width - left - right, height - bottom - top
    cats = [_pdf_text(c) for c in chart.categories]
    n = max(1, len(cats))
    col = lambda i: colors.HexColor(PALETTE[i % 6])      # noqa: E731

    def vals(name):
        return [0 if v is None or (isinstance(v, float) and np.isnan(v)) else v for v in chart.series[name]]
    if chart.kind == "hbar":
        v = vals(names[0])
        lo, hi = min(0, min(v)), max(0, max(v)) or 1
        span = (hi - lo) or 1
        bh = ph / n
        zero_x = left + (0 - lo) / span * pw
        for i, (c, x) in enumerate(zip(cats, v)):
            y = bottom + ph - (i + 1) * bh
            x0, x1 = sorted((zero_x, left + (x - lo) / span * pw))
            d.add(Rect(x0, y + bh * .15, max(x1 - x0, .5), bh * .7, fillColor=col(0) if x >= 0 else colors.HexColor("#e74c3c"), strokeColor=None))
            d.add(_S(left - 4, y + bh * .3, c[:26], fontSize=7, textAnchor="end"))
            d.add(_S(x1 + 3 if x >= 0 else x0 - 3, y + bh * .3, _cell_text(x), fontSize=7, textAnchor="start" if x >= 0 else "end"))
        d.add(Line(zero_x, bottom, zero_x, bottom + ph, strokeColor=colors.grey))
        return d
    second = [m for m in names[1:] if m.strip().endswith("%")]
    main_names = [names[0]] if chart.kind == "bar_line" else names
    allv = [x for m in main_names for x in vals(m)]
    lo, hi = min(0, min(allv)), max(allv) or 1
    span = (hi - lo) or 1
    ypos = lambda x: bottom + (x - lo) / span * ph       # noqa: E731
    step = pw / n
    d.add(Line(left, bottom, left + pw, bottom, strokeColor=colors.grey))
    d.add(Line(left, bottom, left, bottom + ph, strokeColor=colors.grey))
    for k in range(5):
        yv = lo + span * k / 4
        d.add(_S(left - 4, ypos(yv) - 3, _tick(yv), fontSize=6.5, textAnchor="end"))
        d.add(Line(left, ypos(yv), left + pw, ypos(yv), strokeColor=colors.HexColor("#e5e7eb"), strokeWidth=.4))
    every = max(1, n // 10)
    for i, c in enumerate(cats):
        if i % every == 0:
            d.add(_S(left + step * (i + .5), bottom - 11, c[:10], fontSize=6.5, textAnchor="middle"))
    if chart.kind in ("bar", "bar_line"):
        k = len(main_names)
        bw = step * .72 / k
        for j, m in enumerate(main_names):
            for i, x in enumerate(vals(m)):
                x0 = left + step * i + step * .14 + j * bw
                d.add(Rect(x0, ypos(0), bw, ypos(x) - ypos(0), fillColor=col(j), strokeColor=None))
    line_names = names if chart.kind == "line" else [m for m in names[1:] if m not in second] if chart.kind == "bar_line" else []
    for j, m in enumerate(line_names):
        pts = []
        colour = col(j + (1 if chart.kind == "bar_line" else 0))
        for i, x in enumerate(chart.series[m]):
            if x is None or (isinstance(x, float) and np.isnan(x)):
                if len(pts) >= 4:
                    d.add(PolyLine(pts, strokeColor=colour, strokeWidth=1.6))
                pts = []
                continue
            pts += [left + step * (i + .5), ypos(x)]
        if len(pts) >= 4:
            d.add(PolyLine(pts, strokeColor=colour, strokeWidth=1.6, strokeDashArray=[4, 2] if m.lower().startswith("forecast") else None))
    for m in second:                                         # percentage line on its own 0-100 scale, right-hand axis
        pts = []
        for i, x in enumerate(chart.series[m]):
            if x is not None:
                pts += [left + step * (i + .5), bottom + min(max(x, 0), 100) / 100 * ph]
        if len(pts) >= 4:
            d.add(PolyLine(pts, strokeColor=col(2), strokeWidth=1.6))
        d.add(_S(left + pw + 4, bottom + ph - 4, "100%", fontSize=6.5))
        d.add(_S(left + pw + 4, bottom - 3, "0%", fontSize=6.5))
    lx = left
    for j, m in enumerate(names):
        d.add(Rect(lx, 6, 8, 8, fillColor=col(j), strokeColor=None))
        d.add(_S(lx + 11, 7, _pdf_text(m)[:30], fontSize=7))
        lx += 20 + 5 * min(len(m), 30)
    return d


def to_pdf(rep):
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    base = getSampleStyleSheet()
    S = dict(title=ParagraphStyle("t", parent=base["Title"], fontSize=24, textColor=colors.HexColor("#023e8a"), alignment=TA_LEFT, spaceAfter=6),
             h1=ParagraphStyle("h1", parent=base["Heading1"], fontSize=15, textColor=colors.HexColor("#023e8a"), spaceBefore=12, spaceAfter=6),
             h2=ParagraphStyle("h2", parent=base["Heading3"], fontSize=10, textColor=colors.HexColor("#555555"), spaceBefore=8, spaceAfter=3),
             body=ParagraphStyle("b", parent=base["BodyText"], fontSize=9.5, leading=13, spaceAfter=4),
             bullet=ParagraphStyle("bl", parent=base["BodyText"], fontSize=9.5, leading=13, leftIndent=12, bulletIndent=2, spaceAfter=2),
             cell=ParagraphStyle("c", parent=base["BodyText"], fontSize=7.5, leading=9.5),
             head=ParagraphStyle("hd", parent=base["BodyText"], fontSize=7.5, leading=9.5, textColor=colors.white, fontName="Helvetica-Bold"),
             small=ParagraphStyle("s", parent=base["BodyText"], fontSize=8, textColor=colors.HexColor("#666666")))
    W = A4[0] - 30 * mm
    esc = lambda s: _html.escape(_pdf_text(s))             # noqa: E731
    story = [Spacer(1, 40 * mm), Paragraph(esc(rep.title), S["title"]), Paragraph(f"Generated {esc(rep.generated)}", S["body"]),
             Paragraph(esc(rep.scope), S["small"]), Spacer(1, 8 * mm),
             Paragraph("Contents", S["h2"]), Paragraph("<br/>".join(f"{i}. {esc(s.title)}" for i, s in enumerate(rep.sections, 1)), S["body"]),
             PageBreak()]
    tag_col = {"facts": "#0096c7", "hypotheses": "#d4a017", "recommendations": "#2ecc71"}
    for s in rep.sections:
        story.append(Paragraph(esc(s.title), S["h1"]))
        if s.tag:
            story.append(Paragraph(f'<font color="{tag_col[s.tag]}"><b>{esc(TAG_NOTE[s.tag])}</b></font>', S["small"]))
        for p in s.paragraphs:
            story.append(Paragraph(esc(p), S["body"]))
        for b in s.bullets:
            story.append(Paragraph(esc(b.strip()), S["bullet"], bulletText="-"))
        for ch in s.charts:
            story.append(KeepTogether([Spacer(1, 3), _draw_chart(ch, W, 175)]))
        for cap, t in s.tables:
            t = t.head(15)
            cols = list(t.columns)[:8]
            data = [[Paragraph(esc(c), S["head"]) for c in cols]] + [[Paragraph(esc(_cell_text(v)[:220]), S["cell"]) for v in row]
                                                                    for row in t[cols].itertuples(index=False)]
            long_text = [i for i, c in enumerate(cols) if t[c].astype(str).str.len().mean() > 40]
            widths = [W * (2.2 if i in long_text else 1.0) for i in range(len(cols))]
            widths = [w / sum(widths) * W for w in widths]
            tb = Table(data, colWidths=widths, repeatRows=1)
            tb.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0077B6")), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f6fa")]),
                                    ("GRID", (0, 0), (-1, -1), .25, colors.HexColor("#d0d7de")),
                                    ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3)]))
            story += [Paragraph(esc(cap), S["h2"]), tb, Spacer(1, 4)]
    if rep.skipped:
        story.append(Paragraph("Not included", S["h1"]))
        story.append(Paragraph("These parts were left out because the data could not support them.", S["body"]))
        for a, b in rep.skipped:
            story.append(Paragraph(f"<b>{esc(a)}</b>: {esc(b)}", S["bullet"], bulletText="-"))

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.HexColor("#777777"))
        canvas.drawString(15 * mm, 9 * mm, _pdf_text(rep.title)[:90])
        canvas.drawRightString(A4[0] - 15 * mm, 9 * mm, f"Page {doc.page}")
        canvas.restoreState()
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=15 * mm, bottomMargin=16 * mm,
                      title=_pdf_text(rep.title), author="DataPilot AI").build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


# ----------------------------------------------------------------------
# PowerPoint
# ----------------------------------------------------------------------
def _clip(text, n):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def to_pptx(rep, dark=True):
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.dml.color import RGBColor
    from pptx.enum.chart import XL_CHART_TYPE as CT, XL_LEGEND_POSITION
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.util import Inches, Pt
    BG, FG, MUT, CARD = ((15, 23, 42), (226, 232, 240), (148, 163, 184), (30, 41, 59)) if dark else ((255, 255, 255), (31, 41, 55), (107, 114, 128), (241, 245, 249))
    rgb = lambda t: RGBColor(*t)                       # noqa: E731
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
    blank = prs.slide_layouts[6]

    def new(title, sub=None):
        sl = prs.slides.add_slide(blank)
        sl.background.fill.solid()
        sl.background.fill.fore_color.rgb = rgb(BG)
        bar = sl.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, Inches(0.18), prs.slide_height)
        bar.fill.solid()
        bar.fill.fore_color.rgb = RGBColor(0, 150, 199)
        bar.line.fill.background()
        box = sl.shapes.add_textbox(Inches(0.5), Inches(0.3), Inches(12.3), Inches(0.9))
        tf = box.text_frame
        tf.word_wrap = True
        p = tf.paragraphs[0]
        p.text = _clip(title, 80)
        p.font.size, p.font.bold, p.font.color.rgb = Pt(28), True, rgb(FG)
        if sub:
            q = tf.add_paragraph()
            q.text = _clip(sub, 140)
            q.font.size, q.font.color.rgb = Pt(13), rgb(MUT)
        return sl

    def text(sl, items, x, y, w, h, size=15, bullet=True, color=None):
        box = sl.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
        tf = box.text_frame
        tf.word_wrap = True
        for i, it in enumerate(items):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.text = ("• " if bullet else "") + _clip(it, 230)
            p.font.size, p.font.color.rgb = Pt(size), rgb(color or FG)
            p.space_after = Pt(6)
        return box

    def table(sl, t, x, y, w, rows=8, size=11, widths=None):
        t = t.head(rows)
        cols = list(t.columns)[:6]
        shape = sl.shapes.add_table(len(t) + 1, len(cols), Inches(x), Inches(y), Inches(w), Inches(0.4 * (len(t) + 1)))
        tb = shape.table
        for j, c in enumerate(cols):
            cell = tb.cell(0, j)
            cell.text = _clip(c, 28)
            cell.text_frame.paragraphs[0].font.size = Pt(size)
            cell.text_frame.paragraphs[0].font.bold = True
        for i, row in enumerate(t[cols].itertuples(index=False), 1):
            for j, v in enumerate(row):
                cell = tb.cell(i, j)
                cell.text = _clip(_cell_text(v), 60 if len(cols) <= 4 else 36)
                cell.text_frame.paragraphs[0].font.size = Pt(size)
        if widths:
            for j, wd in enumerate(widths[:len(cols)]):
                tb.columns[j].width = Inches(wd)

    def chart(sl, ch, x, y, w, h):
        cd = CategoryChartData()
        cd.categories = [_clip(c, 18) for c in ch.categories]
        names = list(ch.series)
        if ch.kind == "bar_line" and any(n.strip().endswith("%") for n in names[1:]):
            names = names[:1]                                  # a % series cannot share the axis; it is in the text
        for n in names:
            cd.add_series(n, [None if (v is None or (isinstance(v, float) and np.isnan(v))) else float(v) for v in ch.series[n]])
        kind = {"hbar": CT.BAR_CLUSTERED, "bar": CT.COLUMN_CLUSTERED, "line": CT.LINE_MARKERS,
                "bar_line": CT.LINE_MARKERS if len(names) > 1 else CT.COLUMN_CLUSTERED}[ch.kind]
        gf = sl.shapes.add_chart(kind, Inches(x), Inches(y), Inches(w), Inches(h), cd)
        c = gf.chart
        c.has_legend = len(names) > 1
        if c.has_legend:
            c.legend.position, c.legend.include_in_layout = XL_LEGEND_POSITION.BOTTOM, False
            c.legend.font.color.rgb, c.legend.font.size = rgb(FG), Pt(11)
        c.font.color.rgb, c.font.size = rgb(FG), Pt(11)
        for i, s_ in enumerate(c.plots[0].series):
            col = RGBColor.from_string(PALETTE[i % 6].lstrip("#").upper())
            if kind == CT.LINE_MARKERS:
                s_.format.line.color.rgb = col
            else:
                s_.format.fill.solid()
                s_.format.fill.fore_color.rgb = col

    s = new(rep.title, rep.scope)
    text(s, [f"Generated {rep.generated}", rep.meta.get("version", "")], 0.5, 5.6, 12, 1, 13, False, MUT)

    summary = rep.section("summary")
    sl = new("Executive summary")
    text(sl, summary.bullets[:6], 0.5, 1.4, 12.3, 4.2, 17)
    text(sl, summary.paragraphs[-1:], 0.5, 5.8, 12.3, 1.2, 15, False, MUT)

    kp = rep.section("kpis")
    if kp and kp.tables:
        sl = new("KPI overview")
        kt = kp.tables[0][1]
        for i, row in enumerate(kt.head(6).itertuples(index=False)):
            x, y = 0.5 + (i % 3) * 4.1, 1.5 + (i // 3) * 2.6
            card = sl.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(x), Inches(y), Inches(3.9), Inches(2.3))
            card.fill.solid()
            card.fill.fore_color.rgb = rgb(CARD)
            card.line.color.rgb = RGBColor(0, 150, 199)
            text(sl, [_clip(row[0], 34)], x + .15, y + .15, 3.6, .6, 13, False, MUT)
            text(sl, [_clip(row[1], 16)], x + .15, y + .75, 3.6, .9, 30, False)
            if len(row) > 2 and row[2]:
                text(sl, [_clip(row[2], 40)], x + .15, y + 1.6, 3.6, .5, 12, False, MUT)

    for sec in rep.sections:
        if sec.key in ("summary", "kpis", "scope", "method", "facts", "hypotheses", "recommendations", "quality") or not (sec.charts or sec.tables):
            continue
        for ch in sec.charts:
            sl = new(ch.title, sec.title if sec.title != ch.title else None)
            chart(sl, ch, 0.5, 1.5, 7.6, 5.3)
            side = [p for p in sec.paragraphs[:1]] + [b for b in sec.bullets[:2]]
            note = [n for n in ch.series if n.strip().endswith("%")]
            if note:
                side.append(f"The line '{note[0]}' is the running share of the total.")
            text(sl, side or ["See the table in the workbook for the numbers."], 8.4, 1.5, 4.5, 5.3, 13, False)
        if not sec.charts:
            sl = new(sec.title)
            text(sl, sec.paragraphs[:1], 0.5, 1.3, 12.3, 1.1, 13, False, MUT)
            table(sl, sec.tables[0][1], 0.5, 2.6, 12.3, 8, 11)

    q = rep.section("quality")
    if q:
        sl = new("Data quality")
        text(sl, [q.paragraphs[0].split(" score = ")[0]], 0.5, 1.3, 12.3, .8, 22, False)
        table(sl, q.tables[0][1][["Component", "Weight", "Subscore", "Points"]], 0.5, 2.4, 7, 6, 12)
        if len(q.tables) > 1:
            text(sl, ["Main issues:"] + [f"{r.Column}: {r.Problem}"[:90] for r in q.tables[1][1].head(4).itertuples()], 8, 2.4, 5, 4, 12, False, MUT)

    facts, hyp, rec = rep.section("facts"), rep.section("hypotheses"), rep.section("recommendations")
    if facts:
        sl = new("Explanation of findings", TAG_NOTE["facts"])
        text(sl, facts.bullets[:8], 0.5, 1.5, 12.3, 5.5, 14)
    if hyp:
        sl = new("Hypotheses to check", "Not proven: the data does not show whether these are true")
        text(sl, hyp.bullets[:6] or hyp.paragraphs[-1:], 0.5, 1.5, 12.3, 5.5, 14)
    if rec:
        full = rep.meta.get("recommendations") or []
        if not full:
            sl = new("Business recommendations", TAG_NOTE["recommendations"])
            text(sl, rec.paragraphs, 0.5, 1.5, 12.3, 3, 15, False)
        pcol = {"High": (231, 76, 60), "Medium": (243, 156, 18), "Low": (46, 204, 113)}
        for n0 in range(0, len(full), 2):
            sl = new("Business recommendations" + (f" ({n0 // 2 + 1}/{(len(full) + 1) // 2})" if len(full) > 2 else ""),
                     TAG_NOTE["recommendations"])
            for k, rc in enumerate(full[n0:n0 + 2]):
                y = 1.45 + k * 2.85
                card = sl.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(0.5), Inches(y), Inches(12.3), Inches(2.7))
                card.fill.solid()
                card.fill.fore_color.rgb = rgb(CARD)
                card.line.color.rgb = RGBColor(*pcol[rc["priority"]])
                box = sl.shapes.add_textbox(Inches(0.7), Inches(y + .08), Inches(11.9), Inches(2.55))
                tf = box.text_frame
                tf.word_wrap = True
                lines = [(f"{rc['priority'].upper()} PRIORITY: {rc['title']}", 17, True, pcol[rc["priority"]]),
                         ("Evidence: " + " | ".join(rc["evidence"]), 12.5, False, FG),
                         ("Action: " + rc["action"], 12.5, False, FG),
                         ("Keep in mind: " + rc["caveat"], 11.5, False, MUT)]
                for i, (txt, size, bold, colr) in enumerate(lines):
                    p_ = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
                    p_.text = _clip(txt, 330)
                    p_.font.size, p_.font.bold, p_.font.color.rgb = Pt(size), bold, rgb(colr)
                    p_.space_after = Pt(4)

    m = rep.section("method")
    sl = new("Methodology and limitations")
    text(sl, m.bullets[:7], 0.5, 1.4, 12.3, 5.6, 13)

    sl = new("Final conclusion")
    concl = list(summary.bullets[:2])
    concl += [p for p in summary.paragraphs if p.startswith("What needs attention") or p.startswith("Nothing")]
    top = rep.meta.get("recommendations") or []
    if top:
        concl.append("Suggested next step: " + top[0]["action"])
    text(sl, concl, 0.5, 1.5, 12.3, 5, 17)
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def to_zip(files):
    """files: {name: bytes}"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()
