"""
datapilot_sources.py - bring data in from an external MySQL database (read-only)
================================================================================
Separate from datapilot_db.py on purpose: that module is the application's OWN database. This one only reads a
database the administrator points it at, and only with a single SELECT.

Safety, in layers:
  1. The text is parsed (sqlglot, MySQL dialect): exactly one statement, and it must be a SELECT (a WITH ... SELECT or
     UNION is fine). Anything that writes, locks, exports to a file or sleeps is refused.
  2. The session is made READ ONLY and given a maximum run time on the server.
  3. The query is wrapped as  SELECT * FROM (<query>) AS dp_src LIMIT n+1  so the row count is always capped.
  4. Optional allow-list of hosts: DATAPILOT_MYSQL_SOURCE_HOSTS=host1,host2.
The password is used for the connection only; it is never written to disk, a saved project or the audit log.
(The app shows this source to the administrator only.)
"""
import os
import re
import time
from dataclasses import dataclass

import pandas as pd

try:
    import sqlglot
    from sqlglot import exp
except Exception:                                       # pragma: no cover - sqlglot is in requirements.txt
    sqlglot = exp = None

MAX_ROWS = 500_000
TIMEOUT_MS = 30_000
FORBIDDEN_FUNCS = {"SLEEP", "BENCHMARK", "LOAD_FILE", "GET_LOCK", "RELEASE_LOCK", "SYS_EXEC", "SYS_EVAL"}


class SourceError(ValueError):
    """A problem whose message is safe to show to the user. `hint` says what to try next (may be empty)."""

    def __init__(self, message, hint=""):
        super().__init__(message)
        self.hint = hint


_HINTS = [
    (r"1146|doesn't exist", "That table does not exist in this database. Check the spelling against the schema list, and that "
                            "you picked the right database."),
    (r"1054|unknown column", "A column name is not right. Compare it with the columns in the schema list."),
    (r"1064|syntax", "MySQL could not read the SQL. Look at the words just before the place it points to: a missing comma, "
                     "quote or bracket is the usual cause."),
    (r"1045|access denied for user", "The user name or password was refused. Check both; this account may also not be allowed "
                                      "from this computer."),
    (r"1044|1142|1143|denied to user|command denied", "This account is not allowed to read that table. Ask the database owner for "
                                                       "SELECT permission, or use another table."),
    (r"1049|unknown database", "That database name does not exist on the server."),
    (r"2003|2002|2005|can't connect|connection refused|timed out|name or service", "The server could not be reached. Check the host "
                                                                                    "and port, and that the server is running and allows connections."),
    (r"3024|1317|maximum statement execution time|interrupted", "The query ran longer than the allowed time. Filter with WHERE, "
                                                                 "select fewer columns, or add LIMIT."),
    (r"1052|ambiguous", "A column name exists in more than one table. Write it as table.column."),
    (r"1055|only_full_group_by", "With GROUP BY, every selected column must either be grouped or wrapped in a function such as "
                                  "SUM or MAX."),
]


def explain_mysql_error(exc):
    """Plain-language help for a MySQL error message (empty string when there is nothing useful to add)."""
    text = " ".join(str(a) for a in getattr(exc, "args", (exc,))) or str(exc)
    for pattern, hint in _HINTS:
        if re.search(pattern, text, re.I):
            return hint
    return ""


def format_select(sql):
    """Pretty-print a MySQL query. Returns the original text when it cannot be parsed."""
    try:
        out = sqlglot.transpile(sql, read="mysql", write="mysql", pretty=True)
        return ";\n".join(out) if out else sql
    except Exception:
        return sql


def validate_select(sql):
    """Return the cleaned SELECT text or raise SourceError."""
    text = (sql or "").strip().rstrip(";").strip()
    if not text:
        raise SourceError("Type a SELECT query.")
    if sqlglot is None:
        raise SourceError("The sqlglot package is needed to check queries (pip install sqlglot).")
    try:
        stmts = [s for s in sqlglot.parse(text, read="mysql") if s is not None]
    except Exception as exc:
        raise SourceError(f"The query could not be understood: {str(exc)[:200]}")
    if len(stmts) != 1:
        raise SourceError("Only one statement is allowed.")
    tree = stmts[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Subquery)):
        raise SourceError("Only SELECT queries are allowed.")
    bad = (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Command, exp.Merge,
           exp.Into, exp.Lock, exp.Set, exp.Use, exp.Grant, exp.TruncateTable)
    for node in tree.walk():
        node = node[0] if isinstance(node, tuple) else node
        if isinstance(node, bad):
            raise SourceError("That query writes, locks or exports data. Only plain SELECT queries are allowed.")
        if isinstance(node, (exp.Anonymous, exp.Func)):
            name = (node.name or node.sql_name() or "").upper()
            if name in FORBIDDEN_FUNCS:
                raise SourceError(f"The function {name}() is not allowed.")
    if re.search(r"\binto\s+(outfile|dumpfile)\b", text, re.I):
        raise SourceError("Exporting to a file is not allowed.")
    return text


def check_host(host):
    allowed = [h.strip().lower() for h in (os.environ.get("DATAPILOT_MYSQL_SOURCE_HOSTS") or "").split(",") if h.strip()]
    if allowed and (host or "").strip().lower() not in allowed:
        raise SourceError("That host is not on this server's allow-list (DATAPILOT_MYSQL_SOURCE_HOSTS).")


def _connect(host, port, user, password, database):
    import pymysql
    return pymysql.connect(host=host, port=int(port), user=user, password=password, database=database,
                           connect_timeout=10, read_timeout=60, write_timeout=10, charset="utf8mb4",
                           autocommit=True)


def _open(host, port, user, password, database, connector):
    host, database, user = (host or "").strip(), (database or "").strip(), (user or "").strip()
    if not (host and database and user):
        raise SourceError("Host, database and user are required.")
    check_host(host)
    try:
        return (connector or _connect)(host, port, user, password, database)
    except SourceError:
        raise
    except Exception as exc:
        raise SourceError(f"Could not connect: {type(exc).__name__}: {str(exc)[:200]}", explain_mysql_error(exc))


def read_mysql(host, port, user, password, database, sql, limit=100_000, connector=None, timeout_s=None):
    """Run one validated SELECT and return (DataFrame, truncated). `connector` lets tests inject a fake connection."""
    host, database, user = (host or "").strip(), (database or "").strip(), (user or "").strip()
    if not (host and database and user):
        raise SourceError("Host, database and user are required.")
    check_host(host)
    text = validate_select(sql)
    limit = max(1, min(int(limit), MAX_ROWS))
    timeout_ms = int(max(1, min(float(timeout_s or TIMEOUT_MS / 1000), 120)) * 1000)
    con = _open(host, port, user, password, database, connector)
    try:
        cur = con.cursor()
        for stmt in ("SET SESSION TRANSACTION READ ONLY", f"SET SESSION MAX_EXECUTION_TIME = {timeout_ms}"):
            try:
                cur.execute(stmt)
            except Exception:
                pass                                    # older servers: the SELECT-only check above still applies
        try:
            cur.execute(f"SELECT * FROM ({text}) AS dp_src LIMIT {limit + 1}")
            rows = cur.fetchall()
            names = [d[0] for d in cur.description]
        except Exception as exc:
            raise SourceError(f"The query failed: {str(exc)[:300]}", explain_mysql_error(exc))
    finally:
        try:
            con.close()
        except Exception:
            pass
    truncated = len(rows) > limit
    df = pd.DataFrame(list(rows[:limit]), columns=names)
    return df, truncated


@dataclass
class MySqlResult:
    df: pd.DataFrame
    truncated: bool
    elapsed_ms: int
    sql: str

    @property
    def rows(self):
        return len(self.df)


def run_mysql_query(host, port, user, password, database, sql, limit=10_000, timeout_s=30, connector=None):
    """read_mysql plus timing, for the SQL Studio."""
    t0 = time.time()
    df, truncated = read_mysql(host, port, user, password, database, sql, limit, connector, timeout_s)
    return MySqlResult(df=df, truncated=truncated, elapsed_ms=int((time.time() - t0) * 1000), sql=validate_select(sql))


SCHEMA_SQL = ("SELECT table_name, column_name, column_type, is_nullable FROM information_schema.columns "
              "WHERE table_schema = %s ORDER BY table_name, ordinal_position LIMIT 5000")


def mysql_schema(host, port, user, password, database, connector=None):
    """Tables and columns of the database, read with one fixed query (nothing the user typed is run)."""
    con = _open(host, port, user, password, database, connector)
    try:
        cur = con.cursor()
        try:
            cur.execute(SCHEMA_SQL, (database.strip(),))
            rows = cur.fetchall()
        except Exception as exc:
            raise SourceError(f"The table list could not be read: {str(exc)[:300]}", explain_mysql_error(exc))
    finally:
        try:
            con.close()
        except Exception:
            pass
    df = pd.DataFrame(list(rows), columns=["Table", "Column", "Type", "Nullable"])
    return df
