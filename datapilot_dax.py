"""
datapilot_dax.py - DAX and Power Query (M) helpers
==================================================
Everything here is STATIC analysis done in Python. DataPilot has no connection to Power BI, so nothing
in this file can say that a measure "runs" or "is valid in Power BI": the checks find typing mistakes,
unknown functions, unknown columns and unbalanced brackets, which are the usual causes of errors, and the
messages say so. Always paste into Power BI Desktop for the final test.
"""

import re
from dataclasses import dataclass

NOTE = ("Static check by DataPilot (brackets, names, known functions). It cannot run DAX, so Power BI Desktop is the "
        "final test.")

DAX_FUNCTIONS = {f.upper() for f in """
SUM SUMX AVERAGE AVERAGEX MIN MINX MAX MAXX COUNT COUNTA COUNTAX COUNTX COUNTROWS COUNTBLANK DISTINCTCOUNT DISTINCTCOUNTNOBLANK
CALCULATE CALCULATETABLE FILTER ALL ALLEXCEPT ALLSELECTED ALLNOBLANKROW KEEPFILTERS REMOVEFILTERS VALUES DISTINCT SELECTEDVALUE
RELATED RELATEDTABLE USERELATIONSHIP CROSSFILTER TREATAS
IF IFERROR SWITCH AND OR NOT TRUE FALSE ISBLANK ISERROR ISFILTERED ISINSCOPE ISCROSSFILTERED COALESCE IN
DIVIDE ABS ROUND ROUNDUP ROUNDDOWN INT TRUNC MOD POWER SQRT LN LOG EXP FLOOR CEILING SIGN CURRENCY FIXED
FORMAT CONCATENATE CONCATENATEX LEFT RIGHT MID LEN UPPER LOWER TRIM SUBSTITUTE REPLACE SEARCH FIND VALUE REPT UNICHAR
DATE TIME TODAY NOW YEAR MONTH DAY HOUR MINUTE SECOND WEEKDAY WEEKNUM EOMONTH EDATE DATEDIFF DATEVALUE CALENDAR CALENDARAUTO
TOTALYTD TOTALQTD TOTALMTD DATESYTD DATESQTD DATESMTD SAMEPERIODLASTYEAR DATEADD PARALLELPERIOD PREVIOUSDAY PREVIOUSMONTH
PREVIOUSQUARTER PREVIOUSYEAR NEXTDAY NEXTMONTH NEXTQUARTER NEXTYEAR DATESBETWEEN DATESINPERIOD STARTOFMONTH ENDOFMONTH STARTOFYEAR
ENDOFYEAR STARTOFQUARTER ENDOFQUARTER FIRSTDATE LASTDATE OPENINGBALANCEMONTH CLOSINGBALANCEMONTH
TOPN RANKX RANK ORDERBY PARTITIONBY WINDOW OFFSET INDEX SUMMARIZE SUMMARIZECOLUMNS ADDCOLUMNS SELECTCOLUMNS GROUPBY UNION INTERSECT
EXCEPT CROSSJOIN NATURALINNERJOIN GENERATE GENERATESERIES ROW DATATABLE TOPNSKIP
MEDIAN PERCENTILEX.INC PERCENTILE.INC STDEV.S STDEV.P STDEVX.S VAR.S VAR.P PRODUCT PRODUCTX GEOMEAN XIRR XNPV
EARLIER EARLIEST LOOKUPVALUE HASONEVALUE HASONEFILTER USERNAME USERPRINCIPALNAME CONTAINS CONTAINSSTRING CONTAINSROW
FIRSTNONBLANK LASTNONBLANK RUNNINGSUM
""".split()}

DAX_KEYWORDS = {"VAR", "RETURN", "EVALUATE", "DEFINE", "MEASURE", "ORDER", "BY", "ASC", "DESC", "START", "AT", "COLUMN", "TABLE",
                "NOT", "IN", "TRUE", "FALSE", "BLANK"}

M_FUNCTION_PREFIXES = ("Table.", "List.", "Text.", "Number.", "Date.", "DateTime.", "Time.", "Duration.", "Record.", "Csv.", "Excel.",
                       "File.", "Json.", "Web.", "Binary.", "Value.", "Logical.", "Currency.", "Int64.", "Percentage.", "Splitter.",
                       "Combiner.", "Replacer.", "Comparer.", "Lines.", "Folder.", "Sql.", "Odbc.", "Expression.", "Uri.", "Function.",
                       "DateTimeZone.", "Decimal.", "Single.", "Double.", "Character.", "Occurrence.", "Order.", "Table.")


@dataclass
class Issue:
    level: str          # "error" | "warning" | "info"
    message: str


# ----------------------------------------------------------------------
# Tokeniser (shared by the formatter and the checks)
# ----------------------------------------------------------------------
_TOKEN = re.compile(r"""
    (?P<comment>//[^\n]*|--[^\n]*|/\*.*?\*/)
  | (?P<string>"(?:[^"]|"")*")
  | (?P<tablename>'(?:[^']|'')*')
  | (?P<bracket>\[[^\]\n]*\])
  | (?P<number>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<ident>[A-Za-z_][A-Za-z_0-9.]*)
  | (?P<op><=|>=|<>|==|&&|\|\||[-+*/^&=<>,()\{\}:])
  | (?P<space>\s+)
  | (?P<other>.)
""", re.X | re.S)


def tokenize(text):
    out = []
    for m in _TOKEN.finditer(text or ""):
        out.append((m.lastgroup, m.group()))
    return out


# ----------------------------------------------------------------------
# Formatting
# ----------------------------------------------------------------------
def format_dax(text, width=70, indent="    "):
    """Re-lay out DAX. Only whitespace changes: strings, names and comments are kept exactly."""
    toks, gap = [], False
    for k, v in tokenize(text):
        if k == "space":
            gap = True
            continue
        toks.append((k, v, gap))
        gap = False
    if not toks:
        return (text or "").strip()
    # find matching parentheses so a call is only split when it is long and contains another call
    stack, match = [], {}
    for i, (k, v, _) in enumerate(toks):
        if k == "op" and v == "(":
            stack.append(i)
        elif k == "op" and v == ")" and stack:
            match[stack.pop()] = i

    def flat(i, j):
        s = ""
        for k, v, w in toks[i:j + 1]:
            s = _join(s, k, v, w)
        return s

    def render(i, j, depth):
        """Render tokens i..j (inclusive) starting at nesting depth."""
        out, pos = "", i
        while pos <= j:
            k, v, w = toks[pos]
            if k == "op" and v == "(" and pos in match and match[pos] <= j:
                end = match[pos]
                inner = flat(pos + 1, end - 1)
                has_call = any(t[0] == "op" and t[1] == "(" for t in toks[pos + 1:end])
                if has_call and len(inner) > width // 2 or len(inner) > width:
                    pad = indent * (depth + 1)
                    parts, start, d = [], pos + 1, 0
                    for q in range(pos + 1, end):
                        kk, vv, _ = toks[q]
                        if kk == "op" and vv in "({":
                            d += 1
                        elif kk == "op" and vv in ")}":
                            d -= 1
                        elif kk == "op" and vv == "," and d == 0:
                            parts.append((start, q - 1))
                            start = q + 1
                    parts.append((start, end - 1))
                    body = (",\n").join(pad + render(a, b, depth + 1) for a, b in parts if a <= b)
                    out += "(\n" + body + "\n" + indent * depth + ")"
                else:
                    out += "(" + render(pos + 1, end - 1, depth) + ")"
                pos = end + 1
                continue
            out = _join(out, k, v, w)
            pos += 1
        return out

    # statement breaks: VAR / RETURN / EVALUATE / DEFINE / ORDER BY start new lines
    text_out, line, i = [], "", 0
    segs, cur = [], []
    for idx, (k, v, _) in enumerate(toks):
        if k == "ident" and v.upper() in ("VAR", "RETURN", "EVALUATE", "DEFINE") and cur:
            segs.append(cur)
            cur = []
        cur.append(idx)
        if k == "comment":
            segs.append(cur)
            cur = []
    if cur:
        segs.append(cur)
    lines = []
    for seg in segs:
        a, b = seg[0], seg[-1]
        lines.append(render(a, b, 0))
    return "\n".join(l.rstrip() for l in lines if l.strip())


def _join(s, kind, val, gap=True):
    if not s:
        return val
    if kind == "op":
        if val in (",",):
            return s + val + " "
        if val in ("(", ")"):
            return s.rstrip() + val if val == ")" or s.endswith(("(",)) is False and _ends_call(s) else s + val
        if val in ("+", "-", "*", "/", "=", "<", ">", "<=", ">=", "<>", "&", "&&", "||", "^", "=="):
            return s.rstrip() + " " + val + " "
        return s + val
    if s.endswith((" ", "\n", "(")):
        return s + val
    if kind in ("ident", "number", "string", "tablename", "bracket"):
        if s.endswith(","):
            return s + " " + val
        if kind == "bracket" and not gap and (s.endswith("'") or s[-1].isalnum()):
            return s + val                                         # Table[Column] and 'My Table'[Column]
        return s + " " + val
    return s + " " + val


def _ends_call(s):
    return bool(re.search(r"[A-Za-z0-9_.]$", s.rstrip()))


# ----------------------------------------------------------------------
# Static checks
# ----------------------------------------------------------------------
def lint_dax(text, table=None, columns=(), measures=(), tables=None):
    """Return a list of Issue. `columns` are the columns of `table`; `measures` are known measure names."""
    issues = []
    src = text or ""
    if not src.strip():
        return [Issue("error", "The DAX is empty.")]
    toks = tokenize(src)
    code = [t for t in toks if t[0] not in ("space", "comment")]
    # a measure definition "Name (with brackets) = expression": the name is not code, so check only what follows the =
    first = code[0][1].upper() if code else ""
    if first not in ("EVALUATE", "DEFINE", "VAR", "RETURN"):
        for idx, (k, v) in enumerate(code):
            if k in ("bracket", "string", "tablename") or (k == "ident" and v.upper() in DAX_FUNCTIONS and idx + 1 < len(code)
                                                           and code[idx + 1][1] == "(" and False):
                break
            if k == "op" and v == "=":
                code = code[idx + 1:]
                break
    # balance
    stack = []
    pairs = {")": "(", "}": "{"}
    for k, v in code:
        if k == "op" and v in "({":
            stack.append(v)
        elif k == "op" and v in ")}":
            if not stack or stack[-1] != pairs[v]:
                issues.append(Issue("error", f"Unmatched '{v}'. Count your brackets: every ( needs a )."))
                break
            stack.pop()
    else:
        if stack:
            issues.append(Issue("error", f"{len(stack)} bracket(s) '{stack[-1]}' are never closed."))
    for k, v in toks:
        if k == "other" and v in "\"'[":
            issues.append(Issue("error", f"A quote or bracket ({v}) is opened but not closed."))
            break
    # functions
    for i, (k, v) in enumerate(code):
        nxt = code[i + 1] if i + 1 < len(code) else None
        if k == "ident" and nxt and nxt[0] == "op" and nxt[1] == "(" and v.upper() not in DAX_KEYWORDS:
            if v.upper() not in DAX_FUNCTIONS:
                import difflib
                close = difflib.get_close_matches(v.upper(), DAX_FUNCTIONS, n=1, cutoff=0.75)
                issues.append(Issue("error", f"Unknown function {v}()." + (f" Did you mean {close[0]}()?" if close else "")))
    # column / measure references
    known_cols = {c.lower() for c in columns}
    known_meas = {m.lower() for m in measures}
    known_tables = {t.lower() for t in (tables or ([table] if table else []))}
    for i, (k, v) in enumerate(code):
        if k != "bracket":
            continue
        name = v[1:-1]
        prev = code[i - 1] if i else None
        tname = None
        if prev and prev[0] == "tablename":
            tname = prev[1][1:-1].replace("''", "'")
        elif prev and prev[0] == "ident" and prev[1].upper() not in DAX_KEYWORDS:
            tname = prev[1]
        if tname is not None:
            if known_tables and tname.lower() not in known_tables:
                issues.append(Issue("error", f"Table '{tname}' was not found. Known table(s): {', '.join(sorted(known_tables))}."))
            elif columns and name.lower() not in known_cols and name.lower() not in known_meas:
                import difflib
                close = difflib.get_close_matches(name.lower(), list(known_cols | known_meas), n=1, cutoff=0.6)
                issues.append(Issue("error", f"Column [{name}] does not exist in {tname}." + (f" Did you mean [{close[0]}]?" if close else "")))
        else:
            if (columns or measures) and name.lower() not in known_meas and name.lower() not in known_cols:
                issues.append(Issue("warning", f"[{name}] is not a known measure or column. If it is a measure defined elsewhere "
                                    "in your model, ignore this."))
    # common mistakes
    up = re.sub(r'"(?:[^"]|"")*"', '""', src).upper()
    if re.search(r"\bSELECT\b|\bFROM\b|\bWHERE\b|\bGROUP BY\b", up):
        issues.append(Issue("error", "This looks like SQL. DAX uses functions such as CALCULATE / FILTER instead of SELECT / WHERE."))
    if re.search(r",\s*\)", src):
        issues.append(Issue("error", "A comma is followed directly by a closing bracket (extra comma or missing argument)."))
    if re.search(r"\bCALCULATE\s*\(\s*\)", up):
        issues.append(Issue("error", "CALCULATE needs an expression as its first argument."))
    if re.search(r"(?<![<>=!])=(?!=)\s*BLANK\(\)", up) and "ISBLANK" not in up:
        issues.append(Issue("info", "Comparing with = BLANK() also matches 0 for numbers. Use ISBLANK() to test for empty."))
    if re.search(r"\bDIVIDE\b", up) is None and re.search(r"[\]\)]\s*/\s*[\[A-Z'(]", src):
        issues.append(Issue("info", "A division with / fails on zero. DIVIDE(a, b) returns blank instead of an error."))
    if re.search(r"\bEVALUATE\b", up) is None and re.match(r"^\s*(TOPN|SUMMARIZE|SUMMARIZECOLUMNS|ADDCOLUMNS|FILTER|VALUES)\s*\(", up):
        issues.append(Issue("info", "A table expression is a query only when it starts with EVALUATE."))
    if not issues:
        issues.append(Issue("info", "No problems found by the static check."))
    issues.append(Issue("info", NOTE))
    return issues


def has_errors(issues):
    return any(i.level == "error" for i in issues)


# ----------------------------------------------------------------------
# Plain-language explanation
# ----------------------------------------------------------------------
_EXPLAIN = {
    "SUM": "adds up all the values of", "SUMX": "calculates an expression row by row and adds the results", "AVERAGE": "takes the average of",
    "AVERAGEX": "calculates an expression row by row and averages the results", "MIN": "finds the smallest value of",
    "MAX": "finds the largest value of", "COUNT": "counts the numbers in", "COUNTA": "counts the non-empty cells in",
    "COUNTROWS": "counts the rows of", "DISTINCTCOUNT": "counts the different values in", "MEDIAN": "finds the middle value of",
    "DIVIDE": "divides safely (blank instead of an error when dividing by zero)",
    "CALCULATE": "calculates something after changing which rows are included", "FILTER": "keeps only the rows that satisfy a condition",
    "ALL": "ignores filters on", "ALLEXCEPT": "ignores all filters except those on the listed columns",
    "ALLSELECTED": "ignores filters inside a visual but keeps the filters the user chose", "REMOVEFILTERS": "clears filters on",
    "RELATED": "looks up a value from the related table", "VALUES": "lists the distinct values currently in filter context",
    "SELECTEDVALUE": "returns the single value the user selected (or a default)", "IF": "chooses between two results",
    "SWITCH": "chooses a result by matching a value", "TOPN": "keeps the top N rows", "RANKX": "ranks rows by an expression",
    "TOTALYTD": "totals from the start of the year to the current date", "TOTALQTD": "totals from the start of the quarter",
    "TOTALMTD": "totals from the start of the month", "SAMEPERIODLASTYEAR": "shifts dates back exactly one year",
    "DATEADD": "shifts dates by a number of days/months/quarters/years", "PARALLELPERIOD": "returns a whole period shifted by an offset",
    "DATESYTD": "returns the dates from the start of the year", "PREVIOUSMONTH": "returns the previous month's dates",
    "FORMAT": "turns a value into formatted text", "SUMMARIZE": "groups a table", "ADDCOLUMNS": "adds calculated columns to a table",
    "VAR": "stores an intermediate result under a name", "RETURN": "gives the final result", "EVALUATE": "returns a table (a query)",
}


def explain_dax(text):
    src = text or ""
    if not src.strip():
        return "Nothing to explain yet."
    code = [t for t in tokenize(src) if t[0] not in ("space", "comment")]
    out = []
    m = re.match(r"^\s*(?:MEASURE\s+\S+\s*)?(\[?'?[^=\n]{1,80}'?\]?)\s*=", src)
    if m and "(" not in m.group(1):
        out.append(f"This defines a measure called **{m.group(1).strip()}**.")
    elif re.search(r"\bEVALUATE\b", src, re.I):
        out.append("This is a **query**: it returns a table you can read in DAX query view.")
    seen = []
    for i, (k, v) in enumerate(code):
        if k == "ident" and i + 1 < len(code) and code[i + 1][1] == "(" and v.upper() in _EXPLAIN and v.upper() not in seen:
            seen.append(v.upper())
        if k == "ident" and v.upper() in ("VAR", "RETURN") and v.upper() not in seen:
            seen.append(v.upper())
    for f in seen:
        out.append(f"- `{f}` {_EXPLAIN[f]}.")
    cols = [t[1] for t in code if t[0] == "bracket"][:6]
    if cols:
        out.append("It uses: " + ", ".join(f"`{c}`" for c in dict.fromkeys(cols)) + ".")
    if re.search(r"\b(TOTALYTD|DATESYTD|SAMEPERIODLASTYEAR|DATEADD|PARALLELPERIOD|PREVIOUS(?:MONTH|YEAR|QUARTER))\b", src, re.I):
        out.append("It is a **time-intelligence** measure, so it needs a proper date column or Calendar table marked as the "
                   "date table.")
    if re.search(r"\bCALCULATE\b", src, re.I):
        out.append("Because it uses CALCULATE, the result can differ from what the visual's own filters would give: "
                   "CALCULATE changes the filters first.")
    return "\n".join(out) or "A simple expression."


_DAX_ERRORS = [
    (r"single value for column .* cannot be determined", "A measure or column is being used where one value is expected, but several "
     "rows match. Wrap the column in an aggregation (SUM, MAX, SELECTEDVALUE) or use an iterator such as SUMX."),
    (r"cannot find table|table .* (?:cannot be found|not found)|cannot find name", "The table or column name is wrong or has a different "
     "spelling. Names with spaces need single quotes ('My Table'[Column]). Check capitals and spelling in the Fields pane."),
    (r"circular dependency", "Two calculations depend on each other. Break the loop: make one of them use the base column, not the other "
     "calculation."),
    (r"expression .* refers to multiple columns|multiple columns cannot be converted", "A comparison needs a single value. Use "
     "SELECTEDVALUE(...), MAX(...) or an iterator so the result is one value."),
    (r"operation is not allowed|operator or expression .* is not supported", "The data types of the two sides do not match "
     "(for example text compared with a number). Convert with VALUE() or FORMAT(), or fix the column's data type."),
    (r"table of multiple values was supplied where a single value was expected", "A measure returned a table. Use an aggregation "
     "(SUM, MAX, SELECTEDVALUE) or put the table-returning expression inside an iterator."),
    (r"syntax|unexpected|expecting", "There is a typing mistake near the place Power BI marked: a missing comma, bracket, quote or "
     "operator."),
    (r"calculatetable|filter expression.*not allowed|cannot be used in a filter", "In CALCULATE a filter must be a true/false condition "
     "on one column or a table expression such as FILTER(...)."),
    (r"memory|resources exceeded", "The calculation is too heavy. Reduce the rows it iterates over, avoid nested iterators, and filter "
     "before you calculate."),
    (r"relationship", "The tables are not related (or the relationship is inactive). Create the relationship in Model view or use "
     "USERELATIONSHIP in CALCULATE."),
    (r"date|calendar|time intelligence", "Time-intelligence functions need a continuous date column (no gaps) or a Calendar table marked "
     "as the date table."),
]


def explain_dax_error(message):
    msg = (message or "").strip()
    if not msg:
        return "Paste the error message from Power BI to get an explanation."
    for pat, text in _DAX_ERRORS:
        if re.search(pat, msg, re.I):
            return text
    return ("This error is not one DataPilot recognises. Read the position Power BI shows, check the spelling of every table and "
            "column, and test the measure in pieces.")


# ----------------------------------------------------------------------
# Measure library with the dataset's own column names
# ----------------------------------------------------------------------
def dax_ref(table, col):
    t = table if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", table) else "'" + table.replace("'", "''") + "'"
    return f"{t}[{col}]"


def measure_library(table, nums, cats, dates):
    """Ready-to-use examples for the functions people need most, written with the real column names."""
    out = []
    n = nums[0] if nums else None
    n2 = nums[1] if len(nums) > 1 else None
    c = cats[0] if cats else None
    d = dates[0] if dates else None
    T = lambda col: dax_ref(table, col)
    if n:
        out.append(("Aggregates", f"Total {n}", f"Total {n} = SUM({T(n)})", "Adds up the column."))
        out.append(("Aggregates", f"Average {n}", f"Average {n} = AVERAGE({T(n)})", "Average of the column."))
        out.append(("Aggregates", "Row count", f"Rows = COUNTROWS({table if table.isidentifier() else repr(table)})", "How many rows are in the current filter."))
    if c:
        out.append(("Aggregates", f"Distinct {c}", f"Distinct {c} = DISTINCTCOUNT({T(c)})", "How many different values."))
    if n and n2:
        out.append(("Iterators", f"{n} x {n2} (row by row)", f"Line total = SUMX({table if table.isidentifier() else repr(table)}, {T(n)} * {T(n2)})",
                    "SUMX multiplies row by row first, then adds. SUM(a) * SUM(b) would give a different (wrong) answer."))
        out.append(("Iterators", f"Average of {n} x {n2}", f"Avg line = AVERAGEX({table if table.isidentifier() else repr(table)}, {T(n)} * {T(n2)})",
                    "AVERAGEX evaluates the expression for each row, then averages."))
        out.append(("Ratios", f"{n} per {n2}", f"{n} per {n2} = DIVIDE(SUM({T(n)}), SUM({T(n2)}))", "DIVIDE avoids errors when the divisor is zero."))
    if n and c:
        out.append(("CALCULATE / FILTER", f"{n} for one {c}",
                    f"{n} for selected {c} = CALCULATE(SUM({T(n)}), {T(c)} = \"value\")", "CALCULATE changes the filter, then sums."))
        out.append(("CALCULATE / FILTER", f"{n} where {n} > average",
                    f"Above average rows = CALCULATE(SUM({T(n)}), FILTER({table if table.isidentifier() else repr(table)}, {T(n)} > AVERAGE({T(n)})))",
                    "FILTER walks the rows and keeps those that satisfy the condition."))
        out.append(("Filters (ALL / ALLEXCEPT)", f"Share of total {n}", f"Share of total = DIVIDE(SUM({T(n)}), CALCULATE(SUM({T(n)}), ALL({table if table.isidentifier() else repr(table)})))",
                    "ALL removes every filter so the denominator is the grand total."))
        out.append(("Filters (ALL / ALLEXCEPT)", f"Share within {c}",
                    f"Share of {c} = DIVIDE(SUM({T(n)}), CALCULATE(SUM({T(n)}), ALLEXCEPT({table if table.isidentifier() else repr(table)}, {T(c)})))",
                    "ALLEXCEPT clears all filters except the one on this column."))
        out.append(("Ranking", f"Rank of {c} by {n}", f"Rank = RANKX(ALL({T(c)}), CALCULATE(SUM({T(n)})), , DESC, Dense)", "1 = the highest total."))
    if n and d:
        out.append(("Time intelligence", f"{n} year to date", f"{n} YTD = TOTALYTD(SUM({T(n)}), {T(d)})", "Running total from 1 January."))
        out.append(("Time intelligence", f"{n} same period last year", f"{n} LY = CALCULATE(SUM({T(n)}), SAMEPERIODLASTYEAR({T(d)}))", "Compare with the same dates a year ago."))
        out.append(("Time intelligence", f"{n} growth vs last year",
                    f"YoY % = VAR Current = SUM({T(n)}) VAR Prior = CALCULATE(SUM({T(n)}), SAMEPERIODLASTYEAR({T(d)})) RETURN DIVIDE(Current - Prior, Prior)",
                    "Percentage change against the same period last year."))
        out.append(("Time intelligence", f"{n} previous month", f"{n} PM = CALCULATE(SUM({T(n)}), DATEADD({T(d)}, -1, MONTH))", "DATEADD shifts the dates by one month."))
        out.append(("Time intelligence", f"{n} rolling 3 months",
                    f"{n} R3M = CALCULATE(SUM({T(n)}), DATESINPERIOD({T(d)}, MAX({T(d)}), -3, MONTH))", "Sum over the last three months ending at the latest date."))
    out.append(("Relationships", "Value from a related table", f"Region name = RELATED('Regions'[Name])",
                "RELATED works in a row context (calculated column or iterator) and follows a many-to-one relationship. Replace the "
                "table and column with your own."))
    return [dict(category=a, name=b, dax=format_dax(x) if False else x, explanation=e) for a, b, x, e in out]


# ----------------------------------------------------------------------
# Power Query (M)
# ----------------------------------------------------------------------
_M_EXPLAIN = {
    "Csv.Document": "Reads a CSV file.", "Excel.Workbook": "Opens an Excel workbook.", "File.Contents": "Points to a file on disk.",
    "Json.Document": "Reads a JSON file.", "Web.Contents": "Downloads from a web address.",
    "Table.PromoteHeaders": "Uses the first row as the column names.", "Table.TransformColumnTypes": "Sets the data type of columns.",
    "Table.SelectRows": "Keeps only the rows that meet a condition.", "Table.RemoveColumns": "Deletes columns.",
    "Table.SelectColumns": "Keeps only the listed columns.", "Table.RenameColumns": "Renames columns.",
    "Table.Distinct": "Removes duplicate rows.", "Table.RemoveRowsWithErrors": "Removes rows that contain errors.",
    "Table.ReplaceValue": "Replaces values (for example nulls).", "Table.Group": "Groups rows and aggregates them.",
    "Table.Sort": "Sorts the rows.", "Table.AddColumn": "Adds a calculated column.", "Table.FillDown": "Fills empty cells from the value above.",
    "Table.Unpivot": "Turns columns into rows.", "Table.UnpivotOtherColumns": "Turns all other columns into rows.",
    "Table.Pivot": "Turns rows into columns.", "Table.SplitColumn": "Splits a column into several.", "Table.Join": "Joins two tables.",
    "Table.NestedJoin": "Joins to another query.", "Table.TransformColumns": "Changes the values in columns.",
    "Table.Skip": "Skips rows at the top.", "Table.FirstN": "Keeps the first N rows.", "Table.RemoveLastN": "Removes the last N rows.",
    "Text.Trim": "Removes spaces at both ends.", "Text.Proper": "Capitalises each word.", "Text.Upper": "Makes text upper case.",
    "Text.Lower": "Makes text lower case.", "Text.Clean": "Removes non-printing characters.", "Number.Round": "Rounds numbers.",
    "Date.From": "Converts to a date.", "Table.Buffer": "Holds the table in memory (can speed up repeated use).",
}

_M_STEP = re.compile(r"^\s*(#\"(?:[^\"]|\"\")*\"|[A-Za-z_][A-Za-z_0-9]*)\s*=\s*", re.S)


def _split_let(text):
    """Return ([(step_name, expr)], result_name) for a let ... in script, or raise ValueError."""
    m = re.match(r"^\s*let\b(.*)\bin\b\s*(#\"(?:[^\"]|\"\")*\"|[A-Za-z_][A-Za-z_0-9]*)\s*$", text or "", re.S | re.I)
    if not m:
        raise ValueError("A Power Query script has the shape: let Step1 = ..., Step2 = ... in Step2")
    body, result = m.group(1), m.group(2)
    steps, depth, cur, instr = [], 0, "", False
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == '"':
            instr = not instr
        if not instr:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif ch == "," and depth == 0:
                steps.append(cur)
                cur = ""
                i += 1
                continue
        cur += ch
        i += 1
    if cur.strip():
        steps.append(cur)
    out = []
    for s in steps:
        mm = _M_STEP.match(s)
        if not mm:
            raise ValueError(f"A step could not be read: {s.strip()[:60]}")
        out.append((mm.group(1), s[mm.end():].strip()))
    return out, result


def lint_m(text, columns=()):
    issues = []
    if not (text or "").strip():
        return [Issue("error", "The M script is empty.")]
    code = re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)
    try:
        steps, result = _split_let(code)
    except ValueError as exc:
        return [Issue("error", str(exc))]
    names = [n for n, _ in steps]
    dup = {n for n in names if names.count(n) > 1}
    for n in dup:
        issues.append(Issue("error", f"The step name {n} is used more than once."))
    if result not in names:
        issues.append(Issue("error", f"The script ends with 'in {result}' but there is no step called {result}."))
    seen = set()
    for n, expr in steps:
        plain = re.sub(r'"(?:[^"]|"")*"', '""', expr)
        if plain.count("(") != plain.count(")"):
            issues.append(Issue("error", f"Step {n}: brackets do not match."))
        if plain.count("{") != plain.count("}"):
            issues.append(Issue("error", f"Step {n}: curly brackets do not match."))
        for fn in re.findall(r"\b([A-Z][A-Za-z0-9]*\.[A-Z][A-Za-z0-9.]*)\s*\(", plain):
            if not fn.startswith(M_FUNCTION_PREFIXES):
                issues.append(Issue("warning", f"Step {n}: {fn}() is not a function family DataPilot knows. Check the spelling "
                                    "(M is case-sensitive)."))
        for ref in re.findall(r"\b(#\"(?:[^\"]|\"\")*\"|[A-Za-z_][A-Za-z_0-9]*)\b", expr):
            if ref in names and ref != n and names.index(ref) > names.index(n):
                issues.append(Issue("error", f"Step {n} uses {ref}, which is defined later. Steps can only use earlier steps."))
        seen.add(n)
        if columns:
            for col in re.findall(r'"([^"]+)"', expr):
                if re.search(rf'\{{\s*"{re.escape(col)}"|\[{re.escape(col)}\]', expr) and col not in columns and len(col) < 60:
                    pass
    if re.search(r"\bif\b[^\n]*\bthen\b(?![^\n]*\belse\b)", code) and "else" not in code:
        issues.append(Issue("error", "An 'if ... then ...' needs an 'else' in M."))
    if re.search(r"(?<![<>=])==(?!=)", code):
        issues.append(Issue("error", "M compares with a single = (not ==)."))
    if re.search(r"!=", code):
        issues.append(Issue("error", "M uses <> for 'not equal', not !=."))
    if not issues:
        issues.append(Issue("info", "No problems found by the static check."))
    issues.append(Issue("info", "Static check by DataPilot. It cannot run Power Query, so Power BI Desktop is the final test "
                        "and there is no data preview here."))
    return issues


def explain_m(text):
    try:
        steps, result = _split_let(re.sub(r"//[^\n]*|/\*.*?\*/", "", text or "", flags=re.S))
    except ValueError as exc:
        return str(exc)
    out = []
    for i, (n, expr) in enumerate(steps, 1):
        fns = [f for f in re.findall(r"\b([A-Z][A-Za-z]*\.[A-Z][A-Za-z0-9.]*)\s*\(", expr)]
        what = next((_M_EXPLAIN[f] for f in fns if f in _M_EXPLAIN), None)
        if what is None:
            what = f"Uses {', '.join(fns[:2])}." if fns else "Calculates a value."
        out.append(f"{i}. **{n}**: {what}")
    out.append(f"The query returns the result of **{result}**.")
    return "\n".join(out)


def m_suggestions(df):
    """Concrete cleaning steps (with M code) suggested by what is in the data."""
    import pandas as pd
    out = []
    obj = [c for c in df.columns if not pd.api.types.is_numeric_dtype(df[c]) and not pd.api.types.is_datetime64_any_dtype(df[c])]
    if df.duplicated().any():
        out.append(("Remove duplicate rows", f"{int(df.duplicated().sum()):,} duplicate rows found.", "Table.Distinct(PreviousStep)"))
    if obj:
        cols = ", ".join(f'{{"{c}", Text.Trim}}' for c in obj[:6])
        out.append(("Trim spaces in text columns", "Stray spaces break grouping and joins.", f"Table.TransformColumns(PreviousStep, {{{cols}}})"))
    miss = [c for c in df.columns if df[c].isna().mean() > 0]
    num_miss = [c for c in miss if pd.api.types.is_numeric_dtype(df[c])]
    if num_miss:
        out.append(("Replace empty numbers with 0", f"{', '.join(num_miss[:4])} have empty cells.",
                    f'Table.ReplaceValue(PreviousStep, null, 0, Replacer.ReplaceValue, {{{", ".join(chr(34) + c + chr(34) for c in num_miss[:6])}}})'))
    for c in df.columns:
        if pd.api.types.is_datetime64_any_dtype(df[c]):
            out.append((f"Set '{c}' to Date type", "Needed for time intelligence.", f'Table.TransformColumnTypes(PreviousStep, {{{{"{c}", type date}}}})'))
            break
    if len(df.columns) > 25:
        out.append(("Remove columns you do not need", f"The table has {len(df.columns)} columns; fewer columns load faster.",
                    'Table.SelectColumns(PreviousStep, {"Column1", "Column2"})'))
    return out
