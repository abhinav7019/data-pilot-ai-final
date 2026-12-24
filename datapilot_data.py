"""
datapilot_data.py - large-dataset engine for DataPilot AI (up to 20 lakh = 2,000,000 rows)
==========================================================================================
No Streamlit code in here, so it can be tested and benchmarked on its own.

How a file becomes a dataset
    1. The upload is validated (type, size) and streamed in chunks (CSV with PyArrow, Excel with
       openpyxl read-only mode, JSON Lines / SQLite with pandas chunks) into a *raw* Parquet file
       in which every column is text. Nothing is guessed yet, so a bad value in row 1,900,000
       can never break the load, and the whole file is never held in RAM.
    2. DuckDB then cleans and types the data on the FULL file, spilling to disk if needed:
       trims text, turns blank cells into NULL, drops empty rows / columns, picks BIGINT / DOUBLE /
       TIMESTAMP / VARCHAR per column, removes exact duplicate rows and writes the final Parquet.
    3. The Streamlit app loads that Parquet into pandas only when the estimated memory fits the
       configured budget; otherwise it works on a clearly labelled random sample while SQL, KPIs,
       the data table and exports still use every row.

The original uploaded file is never modified (the app stores it separately).

Limits (environment variables, all optional):
    DATAPILOT_MAX_ROWS        default 2000000   rows per dataset
    DATAPILOT_MAX_FILE_MB     default 1024      size of an uploaded file
    DATAPILOT_MAX_MEMORY_MB   default 800       estimated size of the in-memory pandas frame
    DATAPILOT_FULL_LOAD_ROWS  default 200000    up to this many rows the whole dataset is used by the charts/toolkit
                                                (above it they use a labelled sample; SQL, AI, KPIs, tables and
                                                exports always use all rows). Raise it on a strong computer.
    DATAPILOT_SAMPLE_ROWS     default 100000    rows in the labelled sample used when data is too big
    DATAPILOT_DUCKDB_MEMORY_MB default 1024     DuckDB memory limit (it spills to disk beyond this)
"""

import codecs
import csv
import json
import os
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

import warnings

import duckdb
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

warnings.filterwarnings("ignore", message="Arrow output on a DB-API result")

SUPPORTED_EXTS = ("csv", "tsv", "txt", "xlsx", "xlsm", "json", "jsonl", "ndjson",
                  "db", "sqlite", "sqlite3", "parquet", "duckdb", "ddb")
EXCEL_MAX_ROWS = 1_048_575            # data rows an .xlsx sheet can hold (format limit)
JSON_WHOLE_FILE_MAX_MB = 300          # a single JSON document is parsed in memory
CHUNK_ROWS = 100_000

_PANDAS_NA = ["", "#N/A", "#N/A N/A", "#NA", "-1.#IND", "-1.#QNAN", "-NaN", "-nan", "1.#IND", "1.#QNAN",
              "<NA>", "N/A", "NA", "NULL", "NaN", "None", "n/a", "nan", "null"]

# (strptime format, label). The first format that parses >= 90 % of a column wins; ties go to the
# earlier format, so an ambiguous 03/04/2025 is read month-first (as pandas does).
FMT_NUM_RE = r"^[\s(]*[-+]?\s*(?:₹|Rs\.?|INR|USD|\$|€|£)?\s*[-+]?\d[\d,]*(?:\.\d+)?\s*%?[\s)]*$"
FMT_MARK_RE = r"[,%₹$€£()]|^\s*(?:Rs|INR|USD)"

DATE_FORMATS = ["%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M",
                "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M:%S.%f", "%Y/%m/%d", "%m/%d/%Y", "%d/%m/%Y",
                "%m/%d/%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%d/%m/%Y %H:%M",
                "%m-%d-%Y", "%d-%m-%Y", "%d.%m.%Y", "%b %d, %Y", "%d %b %Y", "%d-%b-%Y", "%B %d, %Y",
                "%d %B %Y", "%Y%m%d"]


class DataError(ValueError):
    """A problem with the user's file or a resource limit. The message is safe to show."""


# ----------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------
def _env_int(name, default):
    try:
        v = int(str(os.environ.get(name, "")).replace("_", "").replace(",", "").strip() or default)
        return v if v > 0 else default
    except ValueError:
        return default


def limits():
    """Current limits (re-read from the environment every call so they can be changed at run time)."""
    return dict(max_rows=_env_int("DATAPILOT_MAX_ROWS", 2_000_000),
                max_file_mb=_env_int("DATAPILOT_MAX_FILE_MB", 1024),
                max_memory_mb=_env_int("DATAPILOT_MAX_MEMORY_MB", 800),
                sample_rows=_env_int("DATAPILOT_SAMPLE_ROWS", 100_000),
                full_load_rows=_env_int("DATAPILOT_FULL_LOAD_ROWS", 200_000),
                duckdb_memory_mb=_env_int("DATAPILOT_DUCKDB_MEMORY_MB", 1024))


def qi(name):
    """Quote a column name for SQL."""
    return '"' + str(name).replace('"', '""') + '"'


def file_ext(name):
    return str(name).lower().rsplit(".", 1)[-1] if "." in str(name) else ""


def human_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024


def connect(memory_mb=None, temp_dir=None, threads=None):
    """A private in-memory DuckDB connection that spills to disk instead of failing on big data."""
    lim = limits()
    cfg = {"memory_limit": f"{int(memory_mb or lim['duckdb_memory_mb'])}MB",
           "threads": int(threads or max(1, min(4, os.cpu_count() or 1))),
           "preserve_insertion_order": True}
    if temp_dir:
        Path(temp_dir).mkdir(parents=True, exist_ok=True)
        cfg["temp_directory"] = str(temp_dir)
    return duckdb.connect(":memory:", config=cfg)


# ----------------------------------------------------------------------
# Result object
# ----------------------------------------------------------------------
@dataclass
class IngestResult:
    parquet_path: str
    raw_rows: int = 0               # data rows read from the file
    n_rows: int = 0                 # rows in the cleaned dataset
    n_cols: int = 0
    file_bytes: int = 0
    parquet_bytes: int = 0
    seconds: float = 0.0
    est_memory_mb: float = 0.0      # estimated size of the whole dataset as a pandas frame
    source_format: str = ""
    skipped_rows: int = 0           # malformed rows that could not be read
    dtypes: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)


# ----------------------------------------------------------------------
# Name / value helpers
# ----------------------------------------------------------------------
def clean_names(names):
    out, seen = [], set()
    for i, n in enumerate(names):
        n = ("" if n is None else str(n)).strip()
        if not n:
            n = f"column_{i + 1}"
        base, k = n, 2
        while n.lower() in seen:
            n, k = f"{base}_{k}", k + 1
        seen.add(n.lower())
        out.append(n)
    return out


def _cell_str(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if hasattr(v, "isoformat"):
        try:
            return v.isoformat(sep=" ")
        except TypeError:
            return v.isoformat()
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, (bytes, bytearray)):
        return None
    return str(v)


class _Sink:
    """Writes text-only Parquet in chunks and enforces the row limit while streaming."""

    def __init__(self, path, names, max_rows, progress=None, total_hint=0, label="Reading"):
        self.names = list(names)
        self.schema = pa.schema([(n, pa.string()) for n in self.names])
        self.writer = pq.ParquetWriter(str(path), self.schema, compression="zstd")
        self.rows, self.max_rows, self.progress = 0, max_rows, progress
        self.total_hint, self.label = max(total_hint, 1), label
        self.closed = False

    def _check(self, n):
        if self.rows + n > self.max_rows:
            self.close()
            raise DataError(f"This data has more than {self.max_rows:,} rows, which is the maximum "
                            f"({self.max_rows:,}). Split the file, or raise DATAPILOT_MAX_ROWS if your "
                            "computer has enough memory and disk.")

    def add_table(self, table):
        self._check(table.num_rows)
        if table.schema != self.schema:
            table = table.select(self.names).cast(self.schema)
        self.writer.write_table(table)
        self._tick(table.num_rows)

    def add_columns(self, cols):
        """cols: list of python lists (one per column) of str/None."""
        n = len(cols[0]) if cols else 0
        self._check(n)
        self.writer.write_table(pa.table([pa.array(c, type=pa.string()) for c in cols], schema=self.schema))
        self._tick(n)

    def add_frame(self, df):
        df = df.reindex(columns=self.names)
        self._check(len(df))
        t = pa.Table.from_pandas(df.astype("string"), schema=self.schema, preserve_index=False)
        self.writer.write_table(t)
        self._tick(len(df))

    def _tick(self, n):
        self.rows += n
        if self.progress:
            self.progress(min(0.55, 0.05 + 0.5 * self.rows / self.total_hint),
                          f"{self.label}: {self.rows:,} rows")

    def close(self):
        if not self.closed:
            self.closed = True
            self.writer.close()


# ----------------------------------------------------------------------
# Readers (each streams chunks into a _Sink)
# ----------------------------------------------------------------------
def header_index(rows):
    """Row number of the real header when a report title / blank rows sit above the table (0 when there are none)."""
    counts = [sum(1 for v in r if v is not None and str(v).strip() != "") for r in rows]
    mx = max(counts, default=0)
    if mx < 3:
        return 0
    for i, c in enumerate(counts):
        if c > 0.34 * mx:
            return i
    return 0


def count_lines(path, block=16 << 20):
    n = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(block)
            if not b:
                return n
            n += b.count(b"\n")


def detect_encoding(path):
    with open(path, "rb") as f:
        raw = f.read(1 << 16)
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return "utf-16"
    try:
        codecs.getincrementaldecoder("utf-8")().decode(raw, final=False)
        return "utf-8"
    except UnicodeDecodeError:
        return "latin-1"


def detect_delimiter(path, enc, ext=""):
    if ext == "tsv":
        return "\t"
    with open(path, "rb") as f:
        raw = f.read(1 << 16)
    text = raw.decode("utf-8-sig" if enc == "utf-8" else enc, errors="ignore")
    lines = [ln for ln in text.splitlines()[:12] if ln.strip()]
    best, score = ",", 0
    for d in (",", ";", "\t", "|"):
        counts = [ln.count(d) for ln in lines]
        if counts and min(counts) > 0:
            s = min(counts) * 10 + (5 if len(set(counts)) == 1 else 0)
            if s > score:
                best, score = d, s
    return best


def _read_csv(path, ext, sink_factory, progress, lim):
    enc = detect_encoding(path)
    delim = detect_delimiter(path, enc, ext)
    with open(path, "r", encoding="utf-8-sig" if enc == "utf-8" else enc, newline="", errors="replace") as f:
        import itertools
        head_rows = list(itertools.islice(csv.reader(f, delimiter=delim), 25))
    if not head_rows:
        raise DataError("The file is empty.")
    hi = header_index(head_rows)
    names = clean_names(head_rows[hi])
    est = max(count_lines(path) - 1 - hi, 1)
    if est > lim["max_rows"] * 1.5 + 10:                       # clearly over: refuse before reading
        raise DataError(f"This file has about {est:,} lines, more than the {lim['max_rows']:,}-row "
                        "maximum. Split the file or raise DATAPILOT_MAX_ROWS.")
    skipped = [0]

    def bad_row(_row):
        skipped[0] += 1
        return "skip"
    ro = pacsv.ReadOptions(block_size=16 << 20, column_names=names, skip_rows=1 + hi,
                           encoding="utf8" if enc == "utf-8" else enc)
    po = pacsv.ParseOptions(delimiter=delim, newlines_in_values=True, invalid_row_handler=bad_row)
    co = pacsv.ConvertOptions(column_types={n: pa.string() for n in names}, strings_can_be_null=True,
                              null_values=_PANDAS_NA)
    sink = sink_factory(names, est)
    reader = None
    try:
        reader = pacsv.open_csv(str(path), read_options=ro, parse_options=po, convert_options=co)
        for batch in reader:
            sink.add_table(pa.Table.from_batches([batch]))
    except pa.ArrowInvalid as exc:
        sink.close()
        raise DataError(f"The CSV file looks damaged or is not a valid CSV: {exc}")
    finally:
        sink.close()
        if reader is not None:
            reader.close()                                  # release the file (Windows cannot delete open files)
    notes = [f"Detected delimiter {delim!r} and {enc} text."] if delim != "," or enc != "utf-8" else []
    if hi:
        notes.append(f"Skipped {hi} title row(s) above the column headings.")
    return sink.rows, skipped[0], notes


def excel_sheets(path):
    from openpyxl import load_workbook
    try:
        wb = load_workbook(str(path), read_only=True, data_only=True)
    except Exception as exc:
        raise DataError(f"This Excel file could not be opened (damaged, password-protected or not .xlsx): {exc}")
    try:
        return list(wb.sheetnames)
    finally:
        wb.close()


def _read_excel(path, sheet, sink_factory, progress, lim):
    from openpyxl import load_workbook
    try:
        wb = load_workbook(str(path), read_only=True, data_only=True)
    except Exception as exc:
        raise DataError(f"This Excel file could not be opened (damaged, password-protected or not .xlsx): {exc}")
    try:
        ws = wb[sheet] if sheet and sheet in wb.sheetnames else wb.worksheets[0]
        try:
            ws.reset_dimensions()
        except Exception:
            pass
        import itertools
        it = ws.iter_rows(values_only=True)
        first = list(itertools.islice(it, 25))
        if not first:
            raise DataError("The sheet is empty.")
        hi = header_index(first)
        names = clean_names(first[hi])
        it = itertools.chain(first[hi + 1:], it)
        width = len(names)
        sink = sink_factory(names, 0)
        buf = [[] for _ in range(width)]
        count = 0
        try:
            for row in it:
                if row is None or all(v is None for v in row):
                    continue
                row = (tuple(row) + (None,) * width)[:width]
                for j in range(width):
                    buf[j].append(_cell_str(row[j]))
                count += 1
                if count % 50_000 == 0:
                    sink.add_columns(buf)
                    buf = [[] for _ in range(width)]
            if buf and buf[0]:
                sink.add_columns(buf)
        finally:
            sink.close()
        notes = [f"Excel sheet '{ws.title}' read in streaming mode."]
        if hi:
            notes.append(f"Skipped {hi} title row(s) above the column headings.")
        if sink.rows >= EXCEL_MAX_ROWS:
            notes.append(f"An Excel sheet holds at most {EXCEL_MAX_ROWS:,} data rows; if you expected more, "
                         "save the data as CSV, which has no such limit.")
        return sink.rows, 0, notes
    finally:
        wb.close()


def sqlite_tables(path):
    con = _sqlite_ro(path)
    try:
        return [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view') "
                                          "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    except sqlite3.DatabaseError as exc:
        raise DataError(f"This is not a valid SQLite database: {exc}")
    finally:
        con.close()


def _sqlite_ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def _read_sqlite(path, table, sink_factory, progress, lim):
    tables = sqlite_tables(path)
    if not tables:
        raise DataError("No tables were found in this database file.")
    table = table if table in tables else tables[0]
    con = _sqlite_ro(path)
    try:
        total = con.execute(f"SELECT COUNT(*) FROM {qi(table)}").fetchone()[0]
        if total > lim["max_rows"]:
            raise DataError(f"Table '{table}' has {total:,} rows, more than the {lim['max_rows']:,}-row maximum.")
        sink = None
        try:
            for chunk in pd.read_sql_query(f"SELECT * FROM {qi(table)}", con, chunksize=CHUNK_ROWS):
                if sink is None:
                    sink = sink_factory(clean_names(chunk.columns), total)
                chunk.columns = sink.names
                sink.add_frame(chunk)
            if sink is None:
                raise DataError(f"Table '{table}' is empty.")
        finally:
            if sink:
                sink.close()
        return sink.rows, 0, [f"Read table '{table}' from the SQLite file."]
    except sqlite3.DatabaseError as exc:
        raise DataError(f"The SQLite file could not be read: {exc}")
    finally:
        con.close()


def _duck_ro(path):
    """Open a DuckDB file read-only with file/network access switched off (a hostile file cannot read other files)."""
    return duckdb.connect(str(Path(path).resolve()), read_only=True, config={"enable_external_access": False})


def _duck_ident(name):
    return ".".join('"' + part.replace('"', '""') + '"' for part in str(name).split("."))


def duckdb_tables(path):
    """Real tables in a DuckDB file ('main' tables by plain name, others as schema.table). Views are skipped."""
    try:
        con = _duck_ro(path)
    except Exception as exc:
        raise DataError(f"This is not a valid DuckDB database: {str(exc)[:200]}")
    try:
        rows = con.execute("SELECT table_schema, table_name FROM information_schema.tables "
                           "WHERE table_type = 'BASE TABLE' AND table_schema NOT IN ('information_schema', 'pg_catalog') "
                           "ORDER BY 1, 2").fetchall()
        return [t if sch == "main" else f"{sch}.{t}" for sch, t in rows]
    except Exception as exc:
        raise DataError(f"The DuckDB file could not be read: {str(exc)[:200]}")
    finally:
        con.close()


def _read_duckdb(path, table, sink_factory, progress, lim):
    tables = duckdb_tables(path)
    if not tables:
        raise DataError("No tables were found in this DuckDB file.")
    table = table if table in tables else tables[0]
    con = _duck_ro(path)
    try:
        total = con.execute(f"SELECT COUNT(*) FROM {_duck_ident(table)}").fetchone()[0]
        if total > lim["max_rows"]:
            raise DataError(f"Table '{table}' has {total:,} rows, more than the {lim['max_rows']:,}-row maximum.")
        sink = None
        try:
            res = con.execute(f"SELECT * FROM {_duck_ident(table)}")
            reader = (res.to_arrow_reader if hasattr(res, "to_arrow_reader") else res.fetch_record_batch)(CHUNK_ROWS)
            for batch in reader:
                chunk = batch.to_pandas()
                if sink is None:
                    sink = sink_factory(clean_names(chunk.columns), total)
                chunk.columns = sink.names
                sink.add_frame(chunk)
            if sink is None:
                raise DataError(f"Table '{table}' is empty.")
        finally:
            if sink:
                sink.close()
        return sink.rows, 0, [f"Read table '{table}' from the DuckDB file."]
    except duckdb.Error as exc:
        raise DataError(f"The DuckDB file could not be read: {str(exc)[:200]}")
    finally:
        con.close()


def _read_json(path, ext, sink_factory, progress, lim):
    size_mb = Path(path).stat().st_size / 1048576
    lines_mode = ext in ("jsonl", "ndjson")
    if not lines_mode:
        with open(path, "rb") as f:
            head = f.read(4096).lstrip()
        if head[:1] not in (b"[", b"{"):
            raise DataError("This does not look like JSON.")
        if size_mb > JSON_WHOLE_FILE_MAX_MB:
            raise DataError(f"A single JSON document is read into memory, so files over "
                            f"{JSON_WHOLE_FILE_MAX_MB} MB are not supported. Convert it to JSON Lines "
                            "(one object per line) or CSV.")
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except ValueError:
            lines_mode = True                                  # probably one object per line
        else:
            if isinstance(data, dict):
                lists = [v for v in data.values() if isinstance(v, list) and v and isinstance(v[0], dict)]
                data = lists[0] if lists else [data]
            if not isinstance(data, list):
                raise DataError("The JSON must contain a list of records.")
            df = pd.json_normalize(data)
            del data
            if df.empty:
                raise DataError("The JSON file has no records.")
            sink = sink_factory(clean_names(df.columns), len(df))
            df.columns = sink.names
            try:
                for i in range(0, len(df), CHUNK_ROWS):
                    sink.add_frame(df.iloc[i:i + CHUNK_ROWS])
            finally:
                sink.close()
            return sink.rows, 0, []
    sink, skipped_cols = None, set()
    try:
        for chunk in pd.read_json(str(path), lines=True, chunksize=CHUNK_ROWS, encoding="utf-8-sig"):
            chunk = pd.json_normalize(chunk.to_dict("records")) if any(
                chunk[c].map(lambda v: isinstance(v, dict)).any() for c in chunk.columns) else chunk
            if sink is None:
                sink = sink_factory(clean_names(chunk.columns), 0)
                first_cols = list(chunk.columns)
            skipped_cols |= set(map(str, chunk.columns)) - set(map(str, first_cols))
            chunk = chunk.reindex(columns=first_cols)
            chunk.columns = sink.names
            sink.add_frame(chunk)
    except ValueError as exc:
        if sink:
            sink.close()
        raise DataError(f"The JSON Lines file could not be read: {exc}")
    finally:
        if sink:
            sink.close()
    if sink is None:
        raise DataError("The JSON file has no records.")
    notes = [f"{len(skipped_cols)} field(s) that first appear after the first chunk were ignored: "
             f"{', '.join(sorted(skipped_cols)[:5])}"] if skipped_cols else []
    return sink.rows, 0, notes


def _read_parquet(path, sink_factory, progress, lim):
    try:
        pf = pq.ParquetFile(str(path))
        n_in = pf.metadata.num_rows
        names = clean_names(pf.schema_arrow.names)
    except Exception as exc:
        raise DataError(f"This Parquet file could not be read: {exc}")
    try:
        if n_in > lim["max_rows"]:
            raise DataError(f"This file has {n_in:,} rows, more than the {lim['max_rows']:,}-row maximum.")
        sink = sink_factory(names, n_in)
        try:
            for batch in pf.iter_batches(batch_size=CHUNK_ROWS):
                t = pa.Table.from_batches([batch])
                t = t.rename_columns(names)
                sink.add_table(t.cast(pa.schema([(n, pa.string()) for n in names])))
        finally:
            sink.close()
    finally:
        pf.close()
    return sink.rows, 0, []


# ----------------------------------------------------------------------
# Cleaning and typing with DuckDB (on the full data)
# ----------------------------------------------------------------------
def _finalize(raw_path, out_path, names, dedupe, progress, tmp_dir, dayfirst=False):
    """Raw text Parquet -> cleaned, typed Parquet. Returns (n_rows, dtypes, notes)."""
    notes = []
    formats = list(DATE_FORMATS)
    if dayfirst:                                  # 03/04/2025 means 3 April, not March 4
        for a_, b_ in (("%m/%d/%Y", "%d/%m/%Y"), ("%m/%d/%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S"),
                       ("%m/%d/%Y %H:%M", "%d/%m/%Y %H:%M"), ("%m-%d-%Y", "%d-%m-%Y")):
            i_, j_ = formats.index(a_), formats.index(b_)
            formats[i_], formats[j_] = formats[j_], formats[i_]
    con = connect(temp_dir=tmp_dir)
    try:
        src = f"read_parquet({_lit(raw_path)}, file_row_number=true)"
        exprs = ", ".join(f"NULLIF(TRIM({qi(n)}), '') AS {qi(n)}" for n in names)
        con.execute(f"CREATE VIEW clean AS SELECT {exprs}, file_row_number AS _r FROM {src}")
        if progress:
            progress(0.60, "Profiling column types on all rows...")
        # pass 1: counts per column
        parts = []
        for i, n in enumerate(names):
            c = qi(n)
            parts += [f"count({c}) AS n{i}", f"count_if(regexp_matches({c}, '^[+-]?\\d+$') AND TRY_CAST({c} AS BIGINT) IS NOT NULL) AS b{i}",
                      f"count(TRY_CAST({c} AS DOUBLE)) AS d{i}",
                      f"count_if(regexp_matches({c}, '^\\s*\\d{{1,4}}[-/.]\\d{{1,2}}[-/.]\\d{{1,4}}')) AS r{i}",
                      f"count_if(regexp_matches({c}, '^[+-]?\\d{{16,}}$')) AS big{i}",
                      f"count_if(regexp_matches({c}, '^0\\d+$')) AS z{i}",
                      f"count_if(regexp_matches({c}, {_lit(FMT_NUM_RE)})) AS fm{i}",
                      f"count_if(regexp_matches({c}, {_lit(FMT_MARK_RE)})) AS mk{i}"]
        row = con.execute("SELECT " + ", ".join(parts) + " FROM clean").fetchone()
        stats = {}
        for i, n in enumerate(names):
            k = i * 8
            stats[n] = dict(n=row[k], b=row[k + 1], d=row[k + 2], r=row[k + 3], big=row[k + 4], z=row[k + 5],
                            fm=row[k + 6], mk=row[k + 7])
        # pass 2: date formats for candidate columns
        kinds, fmts = {}, {}
        date_cands = []
        for n in names:
            s = stats[n]
            if s["n"] == 0:
                kinds[n] = "drop"
            elif s["n"] and s["b"] == s["n"] and not s["z"]:
                kinds[n] = "BIGINT"
            elif s["n"] and s["d"] == s["n"] and not s["big"] and not s["z"]:
                kinds[n] = "DOUBLE"
            elif s["n"] and s["fm"] == s["n"] and s["mk"] > 0 and not s["z"]:
                kinds[n] = "FMTNUM"                              # 1,23,456.50  /  ₹ 2,500  /  12%  /  (1,200)
            else:
                kinds[n] = "VARCHAR"
                looks = any(k in n.lower() for k in ("date", "time", "month", "day"))
                if looks or s["r"] >= 0.8 * s["n"]:
                    date_cands.append(n)
        if date_cands:
            parts = []
            for i, n in enumerate(date_cands):
                for j, f in enumerate(formats):
                    parts.append(f"count(try_strptime({qi(n)}, {_lit(f)})) AS t{i}_{j}")
            row = con.execute("SELECT " + ", ".join(parts) + " FROM clean").fetchone()
            for i, n in enumerate(date_cands):
                counts = row[i * len(formats):(i + 1) * len(formats)]
                j = int(np.argmax(counts))                      # first maximum wins (ties -> earlier format)
                if counts[j] >= 0.9 * stats[n]["n"]:
                    kinds[n], fmts[n] = "TIMESTAMP", formats[j]
        mixed = [n for n in date_cands if kinds[n] == "VARCHAR"]
        if mixed:                                               # one column written in several date styles
            allf = "[" + ", ".join(_lit(f) for f in formats) + "]"
            row = con.execute("SELECT " + ", ".join(f"count(try_strptime({qi(n)}, {allf})) AS m{i}"
                                                    for i, n in enumerate(mixed)) + " FROM clean").fetchone()
            for i, n in enumerate(mixed):
                if row[i] >= 0.9 * stats[n]["n"]:
                    kinds[n], fmts[n] = "TIMESTAMP", formats
                    notes.append(f"Column '{n}' mixes several date styles; each value was read with the first style that fits.")
        keep = [n for n in names if kinds[n] != "drop"]
        dropped = [n for n in names if kinds[n] == "drop"]
        if not keep:
            raise DataError("Every cell in this file is empty.")
        if dropped:
            notes.append(f"Removed {len(dropped)} fully empty column(s).")

        def expr(n):
            c = qi(n)
            k = kinds[n]
            if k == "BIGINT":
                return f"TRY_CAST({c} AS BIGINT) AS {c}"
            if k == "DOUBLE":
                return f"TRY_CAST({c} AS DOUBLE) AS {c}"
            if k == "FMTNUM":
                return (f"(CASE WHEN regexp_matches({c}, '^\\s*\\(') OR regexp_matches({c}, '^[^0-9]*-') THEN -1 ELSE 1 END) * "
                        f"TRY_CAST(regexp_replace(regexp_replace({c}, '(?i)(rs\\.?|inr|usd)', '', 'g'), '[^0-9.]', '', 'g') AS DOUBLE) AS {c}")
            if k == "TIMESTAMP":
                f = fmts[n]
                arg = ("[" + ", ".join(_lit(x) for x in f) + "]") if isinstance(f, list) else _lit(f)
                return f"try_strptime({c}, {arg}) AS {c}"
            return f"{c}"
        typed_cols = ", ".join(expr(n) for n in keep)
        any_val = " OR ".join(f"{qi(n)} IS NOT NULL" for n in keep)
        con.execute(f"CREATE VIEW typed AS SELECT {typed_cols}, _r FROM clean WHERE {any_val}")
        n_nonempty = con.execute("SELECT count(*) FROM typed").fetchone()[0]
        if progress:
            progress(0.75, "Removing duplicates and writing the cleaned dataset...")
        col_list = ", ".join(qi(n) for n in keep)
        if dedupe:
            final_q = (f"SELECT {col_list} FROM (SELECT {col_list}, min(_r) AS _first FROM typed GROUP BY ALL) "
                       "ORDER BY _first")
        else:
            final_q = f"SELECT {col_list} FROM typed ORDER BY _r"
        con.execute(f"COPY ({final_q}) TO {_lit(out_path)} (FORMAT PARQUET, COMPRESSION ZSTD)")
    except duckdb.OutOfMemoryException:
        raise DataError("Not enough memory to clean this data. Raise DATAPILOT_DUCKDB_MEMORY_MB or close "
                        "other programs.")
    finally:
        con.close()
    n_rows = pq.read_metadata(str(out_path)).num_rows
    fmtn = [n for n in keep if kinds[n] == "FMTNUM"]
    if fmtn:
        notes.append("Currency / comma / percent text turned into numbers (12% becomes 12): " + ", ".join(fmtn[:8]))
    conv = [n for n in keep if kinds[n] not in ("VARCHAR", "FMTNUM")]
    if conv:
        notes.append("Detected types: " + ", ".join(f"{n} → {kinds[n].lower()}" for n in conv[:12])
                     + (" …" if len(conv) > 12 else ""))
    lead = [n for n in names if stats[n]["z"]]
    if lead:
        notes.append("Kept as text (leading zeros / very long digit strings look like IDs): "
                     + ", ".join(lead[:6]))
    return n_rows, n_nonempty, {n: kinds[n] for n in keep}, notes


def _lit(s):
    return "'" + str(s).replace("'", "''") + "'"


# ----------------------------------------------------------------------
# Public: ingest
# ----------------------------------------------------------------------
def ingest(src, filename, out_path, sheet=None, table=None, dedupe=True, progress=None, dayfirst=False):
    """Turn an uploaded file on disk into a cleaned Parquet file at out_path. Returns IngestResult.
    progress(fraction 0..1, message) is called as work proceeds. Raises DataError for anything the
    user can fix (unsupported / empty / corrupt file, row or size limit)."""
    t0 = time.time()
    lim = limits()
    src, out_path = Path(src), Path(out_path)
    ext = file_ext(filename)
    if ext not in SUPPORTED_EXTS:
        raise DataError(f"Files of type '.{ext}' are not supported. Use: " + ", ".join(SUPPORTED_EXTS) + ".")
    if not src.exists():
        raise DataError("The uploaded file could not be found.")
    size = src.stat().st_size
    if size == 0:
        raise DataError("The file is empty.")
    if size > lim["max_file_mb"] * 1048576:
        raise DataError(f"This file is {human_bytes(size)}; the maximum is {lim['max_file_mb']:,} MB "
                        "(DATAPILOT_MAX_FILE_MB).")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(4)
    raw_path = out_path.parent / f".raw_{token}.parquet"
    tmp_dir = out_path.parent / f".duck_{token}"
    final_tmp = out_path.parent / f".final_{token}.parquet"
    if progress:
        progress(0.02, "Checking the file...")

    def factory(names, total):
        return _Sink(raw_path, names, lim["max_rows"], progress, total)
    try:
        if ext in ("csv", "tsv", "txt"):
            raw_rows, skipped, notes = _read_csv(src, ext, factory, progress, lim)
        elif ext in ("xlsx", "xlsm"):
            raw_rows, skipped, notes = _read_excel(src, sheet, factory, progress, lim)
        elif ext in ("json", "jsonl", "ndjson"):
            raw_rows, skipped, notes = _read_json(src, ext, factory, progress, lim)
        elif ext == "parquet":
            raw_rows, skipped, notes = _read_parquet(src, factory, progress, lim)
        elif ext in ("duckdb", "ddb"):
            raw_rows, skipped, notes = _read_duckdb(src, table, factory, progress, lim)
        else:
            raw_rows, skipped, notes = _read_sqlite(src, table, factory, progress, lim)
        if raw_rows == 0:
            raise DataError("The file has a header but no data rows.")
        names = pq.read_schema(str(raw_path)).names
        n_rows, n_nonempty, dtypes, fnotes = _finalize(raw_path, final_tmp, names, dedupe, progress, tmp_dir, dayfirst)
        os.replace(final_tmp, out_path)
    except DataError:
        raise
    except MemoryError:
        raise DataError("The computer ran out of memory while reading this file. Try a smaller file.")
    except Exception as exc:                                    # never crash the app on a bad upload
        raise DataError(f"This file could not be processed ({type(exc).__name__}): {str(exc)[:300]}")
    finally:
        for p in (raw_path, final_tmp):
            try:
                p.unlink()
            except OSError:
                pass
        if tmp_dir.exists():
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)
    notes = list(notes)
    if skipped:
        notes.append(f"{skipped:,} malformed row(s) (wrong number of columns) could not be read and were skipped.")
    if n_nonempty < raw_rows:
        notes.append(f"Removed {raw_rows - n_nonempty:,} fully empty row(s).")
    if dedupe and n_rows < n_nonempty:
        notes.append(f"Removed {n_nonempty - n_rows:,} duplicate row(s) "
                     f"({(n_nonempty - n_rows) / max(n_nonempty, 1):.1%}).")
    notes += fnotes
    res = IngestResult(parquet_path=str(out_path), raw_rows=raw_rows, n_rows=n_rows, n_cols=len(dtypes),
                       file_bytes=size, parquet_bytes=out_path.stat().st_size, source_format=ext,
                       skipped_rows=skipped, dtypes=dtypes, notes=notes)
    res.est_memory_mb = estimate_memory_mb(out_path, n_rows)
    res.seconds = time.time() - t0
    if progress:
        progress(1.0, f"Done: {n_rows:,} rows x {res.n_cols} columns in {res.seconds:,.1f}s")
    return res


# ----------------------------------------------------------------------
# Loading into pandas: full or labelled sample
# ----------------------------------------------------------------------
def optimize_dtypes(df):
    """Shrink integer columns (lossless). Floats stay float64 so money totals stay exact."""
    for c in df.columns:
        if pd.api.types.is_integer_dtype(df[c].dtype) and not str(df[c].dtype).startswith(("Int", "UInt")):
            df[c] = pd.to_numeric(df[c], downcast="integer")
    return df


def estimate_memory_mb(parquet_path, n_rows=None, probe_rows=20_000):
    """Estimate the in-memory size of the whole dataset from a small probe."""
    pf = pq.ParquetFile(str(parquet_path))
    try:
        n_rows = n_rows or pf.metadata.num_rows
        try:
            probe = next(pf.iter_batches(batch_size=probe_rows)).to_pandas()
        except StopIteration:
            return 0.0
    finally:
        pf.close()
    optimize_dtypes(probe)
    per_row = probe.memory_usage(deep=True).sum() / max(len(probe), 1)
    return float(per_row * n_rows / 1048576)


def choose_mode(n_rows, est_memory_mb):
    """'full' when the whole frame fits the row and memory budgets, otherwise 'sample'."""
    lim = limits()
    return "full" if (est_memory_mb <= lim["max_memory_mb"] and n_rows <= lim["full_load_rows"]) else "sample"


def load_frame(parquet_path, sample_rows=None, seed=42, columns=None):
    """Read the Parquet into pandas. With sample_rows, a reproducible random sample in file order."""
    con = connect()
    try:
        sel = ", ".join(qi(c) for c in columns) if columns else "*"
        base = f"read_parquet({_lit(parquet_path)})"
        if sample_rows:
            src = f"read_parquet({_lit(parquet_path)}, file_row_number=true)"
            q = (f"SELECT {'* EXCLUDE (_r, file_row_number)' if sel == '*' else sel} FROM (SELECT *, file_row_number AS _r FROM {src} "
                 f"USING SAMPLE reservoir({int(sample_rows)} ROWS) REPEATABLE ({int(seed)})) ORDER BY _r")
        else:
            q = f"SELECT {sel} FROM {base}"
        df = con.execute(q).to_arrow_table().to_pandas()
    finally:
        con.close()
    return optimize_dtypes(df)


# ----------------------------------------------------------------------
# Server-side access to the full dataset
# ----------------------------------------------------------------------
_OPS = {"=": "=", "!=": "<>", ">": ">", ">=": ">=", "<": "<", "<=": "<="}
AGGS = {"sum": "sum", "mean": "avg", "average": "avg", "avg": "avg", "median": "median", "min": "min",
        "max": "max", "count": "count", "distinct": "count_distinct"}


class Dataset:
    """Exact, server-side queries (DuckDB) over either a Parquet file (the full dataset, never loaded into
    pandas) or a pandas DataFrame (registered without copying). Every method returns small results."""

    def __init__(self, source):
        self.df = None
        if isinstance(source, pd.DataFrame):
            self.df, self.path = source, None
            self.n_rows = len(source)
            self.schema = None
            self.size_bytes = int(source.memory_usage(deep=True).sum())
        else:
            self.path = str(source)
            if not Path(self.path).exists():
                raise DataError("The dataset file is missing.")
            self.n_rows = pq.read_metadata(self.path).num_rows
            self.schema = pq.read_schema(self.path)
            self.size_bytes = Path(self.path).stat().st_size
        if self.df is not None:
            self.columns = [str(c) for c in self.df.columns]
            self.kinds = {str(c): _pandas_kind(t) for c, t in self.df.dtypes.items()}
        else:
            self.columns = list(self.schema.names)
            self.kinds = {f.name: _kind(f.type) for f in self.schema}

    @property
    def source(self):
        """What the SQL workspace should query: the Parquet path (full data) or the DataFrame."""
        return self.df if self.df is not None else self.path

    def _con(self, memory_mb=None):
        """A private DuckDB connection in which the dataset is the view `data_src`."""
        con = connect(memory_mb=memory_mb)
        if self.df is not None:
            con.register("_dp_frame", self.df)
            con.execute("CREATE VIEW data_src AS SELECT * FROM _dp_frame")
        else:
            con.execute(f"CREATE VIEW data_src AS SELECT * FROM read_parquet({_lit(self.path)})")
        return con

    @property
    def numeric(self):
        return [c for c in self.columns if self.kinds[c] == "number"]

    @property
    def dates(self):
        return [c for c in self.columns if self.kinds[c] == "date"]

    @property
    def text(self):
        return [c for c in self.columns if self.kinds[c] == "text"]

    def _src(self):
        return "data_src"

    def _where(self, search=None, filters=None):
        sql, params = [], []
        for col, op, val in (filters or []):
            if col not in self.columns:
                raise DataError(f"Unknown column '{col}'.")
            c = qi(col)
            if op in _OPS:
                sql.append(f"{c} {_OPS[op]} ?")
                params.append(val)
            elif op == "contains":
                sql.append(f"CAST({c} AS VARCHAR) ILIKE ?")
                params.append(f"%{val}%")
            elif op in ("year =", "month ="):
                sql.append(f"{'year' if op[0] == 'y' else 'month'}({c}) = ?")
                params.append(int(val))
            elif op == "is empty":
                sql.append(f"{c} IS NULL")
            elif op == "is not empty":
                sql.append(f"{c} IS NOT NULL")
            else:
                raise DataError(f"Unsupported filter '{op}'.")
        if search:
            cols = self.columns[:30]
            sql.append("(" + " OR ".join(f"CAST({qi(c)} AS VARCHAR) ILIKE ?" for c in cols) + ")")
            params += [f"%{search}%"] * len(cols)
        return (" WHERE " + " AND ".join(sql)) if sql else "", params

    def page(self, offset=0, size=100, order_by=None, descending=False, search=None, filters=None):
        """One page of rows plus the exact number of rows matching. Only `size` rows reach Streamlit."""
        size = max(1, min(int(size), 1000))
        where, params = self._where(search, filters)
        order = ""
        if order_by:
            if order_by not in self.columns:
                raise DataError(f"Unknown column '{order_by}'.")
            order = f" ORDER BY {qi(order_by)} {'DESC' if descending else 'ASC'} NULLS LAST"
        con = self._con(512)
        try:
            total = con.execute(f"SELECT count(*) FROM {self._src()}{where}", params).fetchone()[0]
            df = con.execute(f"SELECT * FROM {self._src()}{where}{order} LIMIT {size} OFFSET {int(offset)}",
                             params).to_arrow_table().to_pandas()
        finally:
            con.close()
        return df, int(total)

    def summary(self):
        """Exact per-column profile on all rows (one scan)."""
        parts = []
        for i, c in enumerate(self.columns):
            q = qi(c)
            parts += [f"count({q}) AS n{i}", f"approx_count_distinct({q}) AS u{i}"]
            if self.kinds[c] == "number":
                parts += [f"min({q}) AS lo{i}", f"max({q}) AS hi{i}", f"avg({q}) AS av{i}",
                          f"stddev_samp({q}) AS sd{i}", f"median({q}) AS md{i}", f"sum({q}) AS sm{i}"]
            elif self.kinds[c] == "date":
                parts += [f"min({q}) AS lo{i}", f"max({q}) AS hi{i}"]
        con = self._con()
        try:
            row = con.execute("SELECT " + ", ".join(parts) + f" FROM {self._src()}").fetchone()
        finally:
            con.close()
        out, k = [], 0
        for c in self.columns:
            n, u = row[k], row[k + 1]
            k += 2
            rec = {"column": c, "type": self.kinds[c], "rows": self.n_rows, "empty": self.n_rows - n,
                   "empty %": round(100 * (self.n_rows - n) / max(self.n_rows, 1), 2), "distinct (≈)": u}
            if self.kinds[c] == "number":
                rec.update({"min": row[k], "max": row[k + 1], "mean": row[k + 2], "std": row[k + 3],
                            "median": row[k + 4], "sum": row[k + 5]})
                k += 6
            elif self.kinds[c] == "date":
                rec.update({"first date": row[k], "last date": row[k + 1]})
                k += 2
            out.append(rec)
        return pd.DataFrame(out)

    def aggregate(self, value, how="sum"):
        how = AGGS.get(how, None)
        if how is None:
            raise DataError("Unsupported aggregation.")
        if value is None or value == "*":
            expr = "count(*)"
        else:
            if value not in self.columns:
                raise DataError(f"Unknown column '{value}'.")
            expr = "count(DISTINCT {c})" if how == "count_distinct" else how + "({c})"
            expr = expr.format(c=qi(value))
        con = self._con(512)
        try:
            return con.execute(f"SELECT {expr} FROM {self._src()}").fetchone()[0]
        finally:
            con.close()

    def group_by(self, by, value=None, how="sum", top=20, descending=True):
        agg = AGGS.get(how)
        if agg is None or by not in self.columns or (value and value not in self.columns):
            raise DataError("Unsupported group-by request.")
        if value is None:
            expr = "count(*)"
        elif agg == "count_distinct":
            expr = f"count(DISTINCT {qi(value)})"
        else:
            expr = f"{agg}({qi(value)})"
        con = self._con(512)
        try:
            return con.execute(f"SELECT {qi(by)} AS {qi(by)}, {expr} AS result, count(*) AS rows FROM {self._src()} "
                               f"GROUP BY 1 ORDER BY result {'DESC' if descending else 'ASC'} NULLS LAST "
                               f"LIMIT {max(1, min(int(top), 1000))}").to_arrow_table().to_pandas()
        finally:
            con.close()

    def time_series(self, date_col, value=None, how="sum", grain="month"):
        if grain not in ("day", "week", "month", "quarter", "year") or date_col not in self.columns:
            raise DataError("Unsupported time-series request.")
        agg = AGGS.get(how)
        if agg is None or (value and value not in self.columns):
            raise DataError("Unsupported time-series request.")
        expr = "count(*)" if value is None else (f"count(DISTINCT {qi(value)})" if agg == "count_distinct"
                                                   else f"{agg}({qi(value)})")
        con = self._con(512)
        try:
            return con.execute(f"SELECT date_trunc('{grain}', {qi(date_col)}) AS period, {expr} AS result, "
                               f"count(*) AS rows FROM {self._src()} WHERE {qi(date_col)} IS NOT NULL "
                               "GROUP BY 1 ORDER BY 1").to_arrow_table().to_pandas()
        finally:
            con.close()

    def agg(self, measures, by=None, grain=None, filters=None, top=None, order="desc"):
        """Several aggregates in one pass, optionally grouped by a column or by a date period, with filters.
        measures: list of (column or None, how) where None counts rows, or ("sql", "sum(...)") for an expression that
        the app built itself from validated column names. Returns a DataFrame: [by], m0, m1, ..., rows."""
        exprs = []
        for i, m in enumerate(measures):
            if m[0] == "sql":
                exprs.append(f"{m[1]} AS m{i}")
                continue
            col, how = m
            a = AGGS.get(how)
            if a is None or (col is not None and col not in self.columns):
                raise DataError("Unsupported calculation.")
            if col is None:
                exprs.append(f"count(*) AS m{i}")
            elif a == "count_distinct":
                exprs.append(f"count(DISTINCT {qi(col)}) AS m{i}")
            else:
                exprs.append(f"{a}({qi(col)}) AS m{i}")
        where, params = self._where(None, filters)
        if by is not None and by not in self.columns:
            raise DataError(f"Unknown column '{by}'.")
        if grain is not None and grain not in ("day", "week", "month", "quarter", "year"):
            raise DataError("Unsupported period.")
        sel = ", ".join(exprs + ["count(*) AS rows"])
        con = self._con(512)
        try:
            if by is None:
                q = f"SELECT {sel} FROM {self._src()}{where}"
            else:
                key = f"date_trunc('{grain}', {qi(by)})" if grain else qi(by)
                nn = f"{qi(by)} IS NOT NULL"
                w2 = (where + f" AND {nn}") if where else f" WHERE {nn}"
                direction = "DESC" if order == "desc" else "ASC"
                ordering = f"ORDER BY 1" if grain else f"ORDER BY m0 {direction} NULLS LAST"
                lim = f" LIMIT {max(1, min(int(top), 5000))}" if top else ""
                q = f"SELECT {key} AS {qi(by)}, {sel} FROM {self._src()}{w2} GROUP BY 1 {ordering}{lim}"
            out = con.execute(q, params).to_arrow_table().to_pandas()
        finally:
            con.close()
        from decimal import Decimal
        for c in out.columns:                                    # SUM of integers arrives as Decimal
            if out[c].dtype == object and len(out) and isinstance(next((v for v in out[c] if v is not None), None), Decimal):
                out[c] = pd.to_numeric(out[c].map(lambda v: None if v is None else float(v)))
        return out

    def export(self, dest, fmt="csv", progress=None):
        """Stream the full dataset to disk. csv / parquet are fully streamed by DuckDB."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        con = self._con()
        try:
            if fmt == "csv":
                con.execute(f"COPY (SELECT * FROM {self._src()}) TO {_lit(dest)} (FORMAT CSV, HEADER)")
            elif fmt == "parquet":
                con.execute(f"COPY (SELECT * FROM {self._src()}) TO {_lit(dest)} (FORMAT PARQUET, COMPRESSION ZSTD)")
            elif fmt == "xlsx":
                self._export_xlsx(con, dest, progress)
            else:
                raise DataError("Unsupported export format.")
        finally:
            con.close()
        return dest

    def _export_xlsx(self, con, dest, progress):
        from openpyxl import Workbook
        from datapilot_reportfiles import safe_row
        wb = Workbook(write_only=True)
        per_sheet = 1_000_000
        ws, rows_in_sheet, sheet_no, done = None, per_sheet, 0, 0
        reader = con.execute(f"SELECT * FROM {self._src()}").to_arrow_reader(50_000)
        for batch in reader:
            for row in zip(*[col.to_pylist() for col in batch.columns]):
                if rows_in_sheet >= per_sheet:
                    sheet_no += 1
                    ws = wb.create_sheet(f"Data {sheet_no}")
                    ws.append(safe_row(ws, self.columns))
                    rows_in_sheet = 0
                ws.append(safe_row(ws, row))
                rows_in_sheet += 1
            done += batch.num_rows
            if progress:
                progress(min(1.0, done / max(self.n_rows, 1)), f"Writing Excel: {done:,} / {self.n_rows:,} rows")
        wb.save(str(dest))



ParquetDataset = Dataset                      # older name


def _pandas_kind(dtype):
    if pd.api.types.is_bool_dtype(dtype):
        return "text"
    if pd.api.types.is_numeric_dtype(dtype):
        return "number"
    if pd.api.types.is_datetime64_any_dtype(dtype):
        return "date"
    return "text"


def _kind(t):
    if pa.types.is_integer(t) or pa.types.is_floating(t) or pa.types.is_decimal(t):
        return "number"
    if pa.types.is_timestamp(t) or pa.types.is_date(t):
        return "date"
    return "text"


def schema_text(ds, with_types=True):
    """A compact description of the columns (names + types only, never values)."""
    return "\n".join(f"- {c} ({ds.kinds[c]})" if with_types else f"- {c}" for c in ds.columns)
