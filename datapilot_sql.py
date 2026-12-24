"""
datapilot_sql.py - read-only SQL workspace for DataPilot AI
===========================================================
Runs user (or AI) written SQL against the dataset as a table called `data`.

Safety, in layers (none of it relies on text matching alone):
  1. DuckDB's own parser splits the text; exactly ONE statement, and it must be a SELECT / WITH query.
  2. Every query runs on a brand-new private in-memory DuckDB connection. The persistent application
     database is never reachable from it.
  3. After `data` is defined the connection is locked: external file/network access is switched off
     (only the dataset's own Parquet file is whitelisted), extensions cannot be installed and the
     configuration can no longer be changed.
  4. A timer interrupts queries that run too long; memory, threads and temp-disk are capped; the
     number of rows returned is capped. Nothing can be written.
"""

import difflib
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import duckdb
import pandas as pd

import datapilot_data as dd

MAX_SQL_CHARS = 20_000
DEFAULT_TIMEOUT_S = 15
DEFAULT_ROW_LIMIT = 1000
HARD_ROW_LIMIT = 100_000


class SqlError(ValueError):
    """A SQL problem the user can fix. `hint` is a plain-language explanation."""

    def __init__(self, message, hint=""):
        super().__init__(message)
        self.hint = hint


@dataclass
class SqlResult:
    df: pd.DataFrame
    rows: int
    truncated: bool
    elapsed_ms: int
    sql: str


# ----------------------------------------------------------------------
def validate(sql):
    """Return the cleaned single SELECT statement or raise SqlError."""
    sql = (sql or "").strip()
    if not sql:
        raise SqlError("The query is empty.", "Type a SELECT query, for example: SELECT * FROM data LIMIT 10")
    if len(sql) > MAX_SQL_CHARS:
        raise SqlError(f"The query is longer than {MAX_SQL_CHARS:,} characters.")
    try:
        stmts = duckdb.extract_statements(sql)
    except duckdb.Error as exc:
        raise SqlError(str(exc).split("\n")[0], explain_error(exc))
    if len(stmts) == 0:
        raise SqlError("The query is empty (only comments?).")
    if len(stmts) > 1:
        raise SqlError("Only one statement can be run at a time.",
                       "Remove the extra statements, or combine them with a CTE (WITH ... SELECT ...).")
    if stmts[0].type != duckdb.StatementType.SELECT:
        raise SqlError("Only read-only SELECT queries are allowed.",
                       "This workspace cannot change data (no INSERT, UPDATE, DELETE, DROP, CREATE, COPY, "
                       "ATTACH, PRAGMA or SET). Use SELECT or WITH ... SELECT.")
    return sql.rstrip().rstrip(";").rstrip()


def _sandbox(source, memory_mb, tmp):
    con = duckdb.connect(":memory:", config={
        "memory_limit": f"{int(memory_mb)}MB", "threads": 2, "temp_directory": str(tmp),
        "max_temp_directory_size": "2GB", "autoload_known_extensions": False,
        "autoinstall_known_extensions": False})
    allowed = []
    if isinstance(source, (str, Path)):
        path = str(Path(source).resolve())
        if not Path(path).exists():
            raise SqlError("The dataset file is missing.")
        con.execute(f"CREATE VIEW data AS SELECT * FROM read_parquet({dd._lit(path)})")
        allowed = [path]
    else:
        con.register("_dp_frame", source)
        con.execute("CREATE VIEW data AS SELECT * FROM _dp_frame")
    if allowed:
        con.execute("SET allowed_paths=[" + ", ".join(dd._lit(p) for p in allowed) + "]")
    con.execute("SET enable_external_access=false")
    con.execute("SET lock_configuration=true")
    return con


def run(source, sql, limit=DEFAULT_ROW_LIMIT, timeout=DEFAULT_TIMEOUT_S, memory_mb=None):
    """Run one read-only query. `source` is a Parquet path (full dataset) or a pandas DataFrame."""
    sql = validate(sql)
    limit = max(1, min(int(limit), HARD_ROW_LIMIT))
    memory_mb = memory_mb or min(dd.limits()["duckdb_memory_mb"], 1024)
    with tempfile.TemporaryDirectory(prefix="dp_sql_") as tmp:
        con = _sandbox(source, memory_mb, tmp)
        timer = threading.Timer(float(timeout), con.interrupt)
        t0 = time.time()
        timer.start()
        try:
            tbl = con.execute(f"SELECT * FROM (\n{sql}\n) AS _q LIMIT {limit + 1}").to_arrow_table()
        except duckdb.InterruptException:
            raise SqlError(f"The query was stopped after {timeout} seconds.",
                           "Make it lighter: filter with WHERE, select fewer columns, or add LIMIT.")
        except duckdb.OutOfMemoryException as exc:
            raise SqlError("The query needs more memory than allowed.", explain_error(exc))
        except duckdb.Error as exc:
            raise SqlError(str(exc).split("\n")[0], explain_error(exc, _columns(source)))
        finally:
            timer.cancel()
            try:
                con.close()
            except Exception:
                pass
        elapsed = int((time.time() - t0) * 1000)
    truncated = tbl.num_rows > limit
    df = tbl.slice(0, limit).to_pandas()
    for c in df.columns:                                   # SUM() of integers arrives as Decimal: make it a number
        if df[c].dtype == object and len(df) and isinstance(next((v for v in df[c] if v is not None), None), Decimal):
            df[c] = pd.to_numeric(df[c].map(lambda v: None if v is None else float(v)))
    return SqlResult(df=df, rows=len(df), truncated=truncated, elapsed_ms=elapsed, sql=sql)


def check(source, sql, memory_mb=256):
    """Validate a query without running it: syntax, single SELECT, and that every table/column exists."""
    sql = validate(sql)
    with tempfile.TemporaryDirectory(prefix="dp_sql_") as tmp:
        con = _sandbox(source, memory_mb, tmp)
        try:
            con.execute("EXPLAIN " + sql)
        except duckdb.Error as exc:
            raise SqlError(str(exc).split("\n")[0], explain_error(exc, _columns(source)))
        finally:
            con.close()
    return sql


def explain_plan(source, sql, memory_mb=256):
    """The engine's execution plan for a query (text), without running it. Same checks and sandbox as run()."""
    sql = validate(sql)
    with tempfile.TemporaryDirectory(prefix="dp_sql_") as tmp:
        con = _sandbox(source, memory_mb, tmp)
        try:
            rows = con.execute("EXPLAIN " + sql).fetchall()
        except duckdb.Error as exc:
            raise SqlError(str(exc).split("\n")[0], explain_error(exc, _columns(source)))
        finally:
            con.close()
    return "\n".join(str(r[1]) for r in rows if len(r) > 1 and r[1])


def describe_result(df):
    """One row per result column: type, empty cells, distinct values (and range for numbers)."""
    rows = []
    for c in df.columns:
        s = df[c]
        row = {"Column": str(c), "Type": str(s.dtype), "Empty": int(s.isna().sum()), "Distinct": int(s.nunique(dropna=True))}
        if pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s) and s.notna().any():
            row["Min"], row["Max"] = float(s.min()), float(s.max())
        rows.append(row)
    return pd.DataFrame(rows, columns=["Column", "Type", "Empty", "Distinct", "Min", "Max"])


def to_parquet_bytes(df):
    import io
    out = io.BytesIO()
    df.to_parquet(out, index=False)
    return out.getvalue()


def to_excel_bytes(df):
    import io
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as xw:
        df.to_excel(xw, index=False, sheet_name="Result")
        from datapilot_reportfiles import harden_sheet
        for ws in xw.book.worksheets:
            harden_sheet(ws)                                  # text from the data must never become a formula
    return out.getvalue()


def _columns(source):
    try:
        if isinstance(source, (str, Path)):
            return list(dd.ParquetDataset(source).columns)
        return [str(c) for c in source.columns]
    except Exception:
        return []


# ----------------------------------------------------------------------
# Formatting, explanation, error help
# ----------------------------------------------------------------------
def format_sql(sql):
    """Pretty-print SQL (sqlglot). Returns the original text if it cannot be parsed."""
    try:
        import sqlglot
        out = sqlglot.transpile(sql, read="duckdb", write="duckdb", pretty=True)
        return ";\n".join(out) if out else sql
    except Exception:
        return sql


def explain_query(sql):
    """Plain-English description of a query, built from its parsed structure."""
    try:
        import sqlglot
        from sqlglot import exp
        tree = sqlglot.parse_one(sql, read="duckdb")
    except Exception:
        return "This query could not be parsed, so it cannot be explained yet. Check the syntax first."
    if tree is None:
        return "Empty query."
    out = []
    ctes = list(tree.find_all(exp.CTE))
    if ctes:
        out.append("It first builds temporary result sets: " + ", ".join(f"**{c.alias}**" for c in ctes) + ".")
    sel = tree.find(exp.Select)
    if sel is not None:
        items = [e.alias_or_name or e.sql(dialect="duckdb") for e in sel.expressions][:8]
        out.append("It returns: " + ", ".join(f"`{i}`" for i in items) + (" …" if len(sel.expressions) > 8 else "") + ".")
    tables = sorted({t.name for t in tree.find_all(exp.Table) if t.name and t.name not in {c.alias for c in ctes}})
    if tables:
        out.append("Data comes from: " + ", ".join(f"`{t}`" for t in tables) + ".")
    for j in tree.find_all(exp.Join):
        out.append(f"It joins with `{j.this.sql(dialect='duckdb')}` ({(j.side or j.kind or 'inner').lower()} join).")
    w = tree.find(exp.Where)
    if w is not None:
        out.append(f"It keeps only rows where {w.this.sql(dialect='duckdb')}.")
    g = tree.find(exp.Group)
    if g is not None:
        out.append("It groups rows by " + ", ".join(e.sql(dialect="duckdb") for e in g.expressions) + " and calculates "
                   "a result for each group.")
    h = tree.find(exp.Having)
    if h is not None:
        out.append(f"It then keeps only groups where {h.this.sql(dialect='duckdb')}.")
    if tree.find(exp.Window):
        out.append("It uses a window function (a calculation across related rows, such as a running total or rank).")
    if tree.find(exp.Case):
        out.append("It uses CASE to assign values depending on conditions.")
    o = tree.find(exp.Order)
    if o is not None:
        out.append("It sorts by " + ", ".join(e.sql(dialect="duckdb") for e in o.expressions) + ".")
    lim = tree.find(exp.Limit)
    if lim is not None:
        out.append(f"It returns at most {lim.expression.sql(dialect='duckdb')} rows.")
    return " ".join(out) if out else "A simple query."


def explain_error(exc, columns=None):
    """Turn a DuckDB error into advice a non-expert can act on."""
    msg = str(exc)
    first = msg.split("\n")[0]
    low = msg.lower()
    cols = columns or []
    if "does not exist" in low or "not found in from clause" in low or "referenced column" in low:
        m = re.search(r'(?:column|table|Table|Referenced column)\s+"?([^"\s,]+)"?', msg)
        bad = m.group(1) if m else ""
        close = difflib.get_close_matches(bad, cols, n=3, cutoff=0.5) if bad and cols else []
        tip = f" Did you mean: {', '.join(close)}?" if close else ""
        tip2 = " Put column names with spaces or capitals in double quotes, e.g. \"Order Date\"." if cols else ""
        return ("A column or table name was not found. The table is called `data`." + tip + tip2).strip()
    if "syntax error" in low or "parser error" in low:
        return ("The SQL has a typing mistake near the place shown in the message. Check commas, brackets, quotes "
                "and keyword order (SELECT ... FROM ... WHERE ... GROUP BY ... ORDER BY ...).")
    if "must appear in the group by" in low or "group by" in low and "binder" in low:
        return ("Every column in SELECT that is not inside an aggregate (SUM, AVG, COUNT ...) must also be listed "
                "in GROUP BY.")
    if "conversion error" in low or "could not convert" in low or "cast" in low:
        return "A value could not be converted to the requested type. Check the column's type, or use TRY_CAST."
    if "out of memory" in low or "memory" in low and "limit" in low:
        return "The query needs more memory than allowed. Filter earlier, select fewer columns, or add LIMIT."
    if "ambiguous" in low:
        return "A column name matches more than one table. Add the table name in front, e.g. data.\"Price\"."
    if "permission" in low or "file system" in low:
        return "Files and the network are blocked in this workspace. Query only the table `data`."
    if "division by zero" in low:
        return "A division by zero happened. Use NULLIF(x, 0) in the divisor."
    return first


# ----------------------------------------------------------------------
def starter_queries(columns, kinds):
    """Example queries built from the dataset's real column names."""
    num = [c for c in columns if kinds.get(c) == "number"]
    txt = [c for c in columns if kinds.get(c) == "text"]
    dat = [c for c in columns if kinds.get(c) == "date"]
    q = {"First 20 rows": "SELECT * FROM data LIMIT 20",
         "Row count": "SELECT count(*) AS rows FROM data"}
    if txt and num:
        q["Top 10 by total"] = (f"SELECT {dd.qi(txt[0])}, sum({dd.qi(num[0])}) AS total\nFROM data\n"
                                f"GROUP BY 1\nORDER BY total DESC\nLIMIT 10")
    if dat and num:
        q["Monthly trend"] = (f"SELECT date_trunc('month', {dd.qi(dat[0])}) AS month, sum({dd.qi(num[0])}) AS total\n"
                              "FROM data\nGROUP BY 1\nORDER BY 1")
        q["Month-over-month growth"] = (
            f"WITH m AS (\n  SELECT date_trunc('month', {dd.qi(dat[0])}) AS month, sum({dd.qi(num[0])}) AS total\n"
            "  FROM data GROUP BY 1\n)\nSELECT month, total,\n"
            "       round(100.0 * (total - lag(total) OVER (ORDER BY month)) / NULLIF(lag(total) OVER (ORDER BY month), 0), 1) AS growth_pct\n"
            "FROM m\nORDER BY month")
    if num:
        q["Outliers (beyond 3 std)"] = (
            f"SELECT *\nFROM data\nWHERE abs({dd.qi(num[0])} - (SELECT avg({dd.qi(num[0])}) FROM data))\n"
            f"      > 3 * (SELECT stddev_samp({dd.qi(num[0])}) FROM data)\nLIMIT 100")
    return q
