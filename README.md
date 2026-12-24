# DataPilot ai link      https://data-pilot-ai-final-ppza98fhgd2meqnfw76cjr.streamlit.app/

Streamlit analytics platform: upload data, clean it, explore it, query it with SQL, ask an AI analyst, build
dashboards and export reports. Multi-user (accounts, private projects), SQLite or MySQL, datasets up to
**20 lakh (2,000,000) rows**.

This README covers what changed in the large-data upgrade. `DEPLOY.md` still describes the accounts, look, toolkit and hosting
sections of the previous version; read both.

---------------------------------------------------------------------------------------------------------

## 1. Quick start

### VS Code + Windows PowerShell

1. Install Python 3.11 or 3.12 from python.org (tick **Add python.exe to PATH**) and VS Code with the *Python* extension.
2. Open the project folder in VS Code (*File > Open Folder*), then open a terminal (*Terminal > New Terminal*, PowerShell).
3. Create and activate a virtual environment, install, run:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # if blocked:  Set-ExecutionPolicy -Scope Process Bypass
python -m pip install -r requirements.txt
python -m streamlit run app.py --server.address localhost
```
4. In VS Code press *Ctrl+Shift+P > Python: Select Interpreter* and pick `.venv`.
5. The first account you create becomes the administrator (and takes over any old no-login data, see `DEPLOY.md`).

Set options for the current PowerShell window (values are in `.env.example`):

```powershell
$env:DATAPILOT_MAX_ROWS = "2000000"
$env:DATAPILOT_FULL_LOAD_ROWS = "500000"      # stronger computer: let charts use more rows
$env:ANTHROPIC_API_KEY = "sk-..."             # optional, for the online AI
```

### Ollama (optional, local AI)
Install Ollama, run `ollama pull llama3.2:3b`. Pick **Ollama** in the *Ask AI* tab. Nothing leaves your computer.
The **Built-in analyst** option needs no model at all.

---------------------------------------------------------------------------------------------------------

## 2. MySQL setup

SQLite is the default and needs nothing. For several users on a server use MySQL 8 or MariaDB 10.5+:

```sql
CREATE DATABASE datapilot CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'datapilot'@'%' IDENTIFIED BY 'a-long-random-password';
GRANT ALL PRIVILEGES ON datapilot.* TO 'datapilot'@'%';
```
```powershell
$env:DATAPILOT_DB = "mysql"; $env:MYSQL_HOST = "127.0.0.1"; $env:MYSQL_USER = "datapilot"
$env:MYSQL_PASSWORD = "..."; $env:MYSQL_DATABASE = "datapilot"
python -m streamlit run app.py
```
Tables and **schema migrations** (`schema_migrations`, currently version 4) are applied automatically at start.
Move an existing SQLite database: `python migrate_sqlite_to_mysql.py --sqlite datapilot.db`.

**Where data lives.** MySQL holds users, projects, *metadata* about datasets (rows, columns, size, SHA-256), saved SQL/DAX/M,
query history, saved dashboards, chat, reports and the audit log. The dataset bytes themselves are Parquet files in
`datapilot_storage/` (`DATAPILOT_STORAGE=disk`, put it on a persistent volume). `DATAPILOT_STORAGE=db` keeps files inside the database
and is limited to `DATAPILOT_DB_FILE_MAX_MB` (64) per file: a larger dataset is refused with a message telling you to use disk.

---------------------------------------------------------------------------------------------------------

## 3. How large datasets work

```
upload ──► streamed to a temp file ──► chunked read (PyArrow / openpyxl / pandas chunks) ──► text-only Parquet
        ──► DuckDB on ALL rows: trim, blanks→NULL, drop empty rows/columns, detect types, remove duplicates
        ──► cleaned, typed Parquet (zstd)  ──►  saved with the project; the ORIGINAL file is kept unchanged
```

* Row limit **2,000,000** (`DATAPILOT_MAX_ROWS`), enforced while streaming; the file size limit is `DATAPILOT_MAX_FILE_MB` (1024).
  A bigger file gets a clear message and leaves nothing behind. Corrupt, empty, password-protected or unsupported files give messages, never a crash.
* CSV/TSV/TXT (delimiter and encoding detected, quoted line breaks handled, malformed rows counted and reported), Excel (streamed, sheet picker),
  JSON, JSON Lines, SQLite (table picker) and Parquet.
* Types are chosen from **every** row, not a guess from the first rows. Ids with leading zeros or 16+ digits stay text. Decimals are never rounded to integers.
* Progress bar while reading; after loading the app shows rows, columns, file size, estimated memory, and what cleaning did.
* **Two modes**, chosen automatically (`DATAPILOT_FULL_LOAD_ROWS` = 200,000 and `DATAPILOT_MAX_MEMORY_MB` = 800 by default):
  * *Full*: the charts, toolkit, Power BI tab and reports use every row.
  * *Sample*: above those limits they use a reproducible random sample (`DATAPILOT_SAMPLE_ROWS` = 100,000) and a **warning banner says so**.
    Totals in those charts are then smaller than the real totals. Exact answers on **all rows** come from: the *Exact statistics* panel,
    the Insights "exact figures" line, the SQL tab, Ask AI, the paged Data table, and the full-dataset CSV/Parquet/Excel export.
* The Data tab fetches one page at a time (search, sort and filter run in DuckDB on all rows), so millions of rows never reach the browser.
* Saved projects store the full cleaned Parquet. In sample mode, cleaning steps and missing-value choices made on the sample are **not** applied to the saved copy (the app says so).

---------------------------------------------------------------------------------------------------------

## 4. SQL workspace (now the 🗃️ SQL Studio section; see 6e)

Editor with a highlighted view, examples built from your real columns, saved queries, history, **Format**, **Validate** (binds the query
without running it), **Explain** (plain English), AI SQL generation, run time, row cap, CSV/Excel export, chart, and plain-language
error help ("Did you mean ...?").

Security (each layer is tested): DuckDB's own parser must see exactly one `SELECT`/`WITH` statement; every query runs on a **new private in-memory
connection** (the application database is unreachable); then external file/network access is switched off (only your own dataset file is
whitelisted), extensions cannot load and settings are locked; a timer interrupts slow queries; memory, temp-disk and returned rows are capped.
Tested refusals include DROP/DELETE/UPDATE/INSERT/CREATE/COPY/ATTACH/PRAGMA/SET/INSTALL/EXPORT, multiple statements, `read_csv('/etc/passwd')`, `glob`,
`getenv`, `query('...')`, other users' files, runaway joins and memory hogs.

---------------------------------------------------------------------------------------------------------

## 5. AI data analyst (🤖 Ask AI)

The model only **plans**. It chooses from a fixed list of tools (overview, aggregate, top-N, compare, trend/growth, outliers, inactive
customers, describe, correlate, read-only SQL) and fills in column names, which are checked against the real schema (fuzzy matches are
resolved, invented columns and tools are rejected). DuckDB then computes every number on all rows; each result is re-computed a second way
and the check is shown; the explanation is audited and any number that is not in the computed results is flagged. Each result shows its
SQL, a suggested chart, and can be saved or exported as an HTML report. A plan that cannot be used falls back to built-in keyword rules, and
when a concept in the question has no column (for example "profit") the answer says which stand-in it used.

**Privacy.** Local Ollama and the Built-in analyst send nothing. For **Claude (online)** two unticked boxes control what may be sent:
(1) your question and column names/types (never values), (2) the small computed result tables. With neither ticked, nothing is sent and the
built-in analyst does the work. Sample rows are never sent. The tests capture the actual request payload to prove this. The same gate covers AI SQL, AI charts and the AI DAX helper.
API keys come from the environment or the password box and are never stored.

---------------------------------------------------------------------------------------------------------

## 6. DAX and Power Query

New **✍️ Editor & library** tab in the Power BI tab: editable DAX / M editors, a highlighted view with copy button, DAX **Format** (changes whitespace
only, tested), **Check**, **Explain**, error explainer for pasted Power BI messages, a measure library written with your column names
(CALCULATE, FILTER, SUMX, AVERAGEX, RELATED, DISTINCTCOUNT, ALL, ALLEXCEPT, TOTALYTD, SAMEPERIODLASTYEAR, DATEADD, rolling windows ...),
saved measures and queries per user, and cleaning suggestions with M code.
**All checks are static** (brackets, known functions, tables and columns). DataPilot has no connection to Power BI, never says a measure is
validated by it, and shows no M data preview.

---------------------------------------------------------------------------------------------------------

## 6b. Power BI tab: Report view and dashboard builder upgrades

**📋 Report view** (first sub-tab of 📊 Power BI) builds a one-page "Sales Performance Analytics" style dashboard from your data:
banner with title and period, filter row (Year, Month and three dimension dropdowns), four icon KPI cards (Net Sales, Total Profit,
Units Sold, Profit Margin) in **₹ lakh / crore** style (or international K / M / B), monthly Sales vs Profit trend, Top-5 category
and Top-5 product bars with value labels, two donuts with the total in the centre and values in the legend, an automatic **Key Insights**
panel, and a footer with transaction counts, product count, period and methodology. Columns are detected from their names and can be changed in
*Report setup*. If your file has Quantity, Selling Price, Buying Price and Discount % it calculates **Net Sales = Quantity × Selling Price ×
(1 − Discount % ÷ 100)** and **Profit = Net Sales − Quantity × Buying Price**; otherwise it uses your existing sales/profit columns. Four
colour themes, and a one-click **HTML download**.

**Every card is editable** (⚙️ Edit this chart): choose the chart type (horizontal bar, column, donut, pie, line, area, funnel, treemap, table), what to group by (any text column, or the date with a Day / Week / Month / Quarter / Year period), the measure (Net Sales, Profit, Units, Transactions or the total / average of any number column), how many items to show, a custom title, and "also show profit" on trend charts. The four KPI cards can each show a different figure (⚙️ Edit KPI cards), up to four **extra charts** can be added, and all of these choices are saved with the dashboard. The original **🧩 Dashboard builder** stays next to it for free-form charts, 3D charts, slicers and exports. Every number is computed by DuckDB on all rows (also in sample mode) and is checked
against pandas in the tests.

**🧩 Dashboard builder** additions: click a bar or slice to **cross-filter** every other chart and the KPIs; **drill-down explorer**
(Region → Product → ... with breadcrumb, click or pick, up/reset); date **presets** (last 7/30/90 days, 12 months, month/quarter/year to date,
last month/year, counted back from the latest date in the data); number-range and text-search filters; KPI **targets** (green / amber / red),
currency prefix, trend lines and a "latest period vs previous" comparison; **✨ Suggest a dashboard**; 1-3 charts per row and full-width tiles;
**Focus mode** for presenting; a Table visual; per-chart data (CSV) download; saved dashboards remember all of this.

## 6c. Data intelligence (Analyst Toolkit > 🩺 Data quality, 📊 Data profile, 🧼 Clean & transform)

**Data quality score (0-100)** - one formula used everywhere (chips, quality tab, downloadable report):

`score = 35% Completeness + 15% Uniqueness + 20% Validity + 15% Consistency + 15% Outlier health`

| part | how it is calculated |
|---|---|
| Completeness | 100 x (1 - empty cells / all cells) |
| Uniqueness | 100 x (1 - duplicate rows / rows) |
| Validity | 100 x (1 - flagged columns / columns). Flagged: numbers or dates stored as text, mixed date formats, mixed value types, yes/no as text, a column with one value only |
| Consistency | 100 x (1 - inconsistent text columns / text columns). Inconsistent: same value written differently (Delhi / delhi) or padded with spaces |
| Outlier health | 100 x (1 - min(1, mean outlier share / 10%)); IQR rule, k = 1.5, numeric columns with 8+ values |

Grades: 90+ Excellent, 75+ Good, 55+ Fair, otherwise Needs work. The score describes the data on screen (in sample mode, the sample).

What is new:
* **Recommended fixes** table: duplicates, empty cells (with the reason for each suggestion), format problems, inconsistent values, outliers. Pick one to **preview** (rows / empty cells / duplicates / score before and after, plus the cells that would change) before adding it.
* **New cleaning steps**: fix number format (`$1,234.50`, `1.234,50`, `(300)`, `12%`, `Rs. 5,00,000`), fix date format, standardise text values, cap outliers, scale numbers (min-max, z-score, robust), replace text (plain or regex), yes/no to True/False.
* **Undo, redo, clear (and redo after clear)**, a session log, and a saved history (kept in the audit log, so it survives a restart). Recipes can be downloaded and loaded as JSON (only known step types are accepted).
* **Before and after** comparison of the whole recipe, with column-level changes.
* **Data profile**: types, missing %, unique counts, numeric summary (percentiles, skew, kurtosis), per-column distribution, correlation matrix and strongest pairs (with the reminder that correlation is not causation).
* **Column validation rules** (not empty, unique, above 0, range, allowed values, regex).
* **Downloadable quality report** as HTML or Excel (summary, score components, columns, missing values, recommendations, format issues, inconsistent values, outliers, correlation, before vs after, cleaning steps). In sample mode the report says so.
* **New inputs**: DuckDB files (`.duckdb`, `.ddb`; opened read-only with file access switched off) and a **MySQL source** (administrator only; one validated SELECT, read-only session, row cap, optional host allow-list `DATAPILOT_MYSQL_SOURCE_HOSTS`; the password is never saved or logged).
* The original data is never changed: cleaning is a recipe applied on top of it.

## 6d. Advanced BI analytics (🧩 BI Visuals)

Six analyses were added next to the existing Matrix, Pareto, Waterfall, Gauge, Period comparison (MoM / YoY / YTD) and Top/Bottom N. All of them use the rows currently selected by the slicers, and say so when the data is a sample.

| analysis | what it does | how it stays honest |
|---|---|---|
| **Trend and moving average** | value per day/week/month/quarter/year, moving average, running total, cumulative %, fitted line | calls a trend rising or falling only when p < 0.05 **and** there are at least 6 periods; warns when the last period is incomplete; labelled "not a forecast" |
| **ABC analysis** | classes A / B / C by share of a total, with value and category counts per class | an item that crosses a cut-off stays in the better class; zero/negative totals are listed as n/a |
| **Cohort retention** | customers grouped by first-purchase period and followed over later periods | periods that have not happened yet are blank, never shown as 0% |
| **Customer retention** | per period: Active = New + Retained + Returning; Churned; retention and churn rate | the two identities are checked in the tests; gap periods appear with 0 active |
| **Funnel analysis** | conversion through ordered stages, from a stage column or one column per stage | strict mode counts a person only if they also reached every earlier stage; counting rows instead of people is flagged |
| **Custom measures** | build totals/averages/counts (optionally filtered, like DAX CALCULATE), ratios, formulas such as `([Revenue] - [Cost]) / [Revenue] * 100`, percent of total; break down by one or two columns | division by zero is n/a, never infinity; formulas use the same safe evaluator as calculated columns (no code can run); definitions can be saved and loaded as JSON |

Also new: chart types **100% stacked column** and **Stacked area** in the dashboard builder. The month/quarter/year comparison now lives in `datapilot_analytics.py` (one tested implementation).

## 6e. SQL Studio (🗃️ SQL Studio section)

SQL has its own section (the Analyst Toolkit tab now points to it). Everything from before is kept: the locked read-only DuckDB sandbox (table `data`, no files, no network, time limit, row cap), validation, formatting, plain-language explanation and error help, examples, saved queries, history, CSV/Excel export and the AI SQL helper.

New:
* **Query plan** (how the engine would run a query, without running it), **result profile** (types, empty cells, distinct values), **Parquet export**, a columns/types browser, and **history tools** (show only failures, clear the history of one source).
* **Use this result as my dataset**: loads the result as the working data (data source "Last SQL result"). This is the only way SQL output becomes data; no query can write to anything.
* **MySQL in the Studio (administrator only)**: choose "MySQL database", enter the connection, press *Load tables and columns* for a schema browser (one fixed, parameterised query), then run one validated, read-only SELECT. The server session is set READ ONLY with a time limit that follows the "Stop after" setting (max 120 s), results are row-capped (500,000 max), plain-language hints explain common MySQL errors, and every run, failure and schema load is written to the audit log (never the password). Optional host allow-list: `DATAPILOT_MYSQL_SOURCE_HOSTS`.
* Saved queries and history remember where they ran (dataset or MySQL) and the two lists never mix. This needed **database migration 5** (a `source` column on `saved_queries` and `query_history`, default `data`). It runs automatically at start-up, keeps every existing row, and an older app version can still read and write these tables.

Read-only is the default and the only mode: destructive statements are refused in both sources and there is no switch to enable them.

## 6f. AI data analyst upgrades (🤖 Ask AI)

The analyst still works with the built-in rules, Ollama or the Claude API, with the same consent rules. Every number is computed by an approved tool and re-checked a second way; the model (if any) only plans and words the answer.

| you ask | what happens |
|---|---|
| **Why is revenue decreasing? / Which products are responsible for the loss?** | a trend, then the new **drivers** tool: it compares the latest *complete* period with the one before and splits the change across the groups of a column. With no column named, it tries up to 6 category columns and uses the one where the change is most concentrated, and says which it checked. The groups' changes add up exactly to the overall change. It shows *where* the change happened, never *why*. |
| **Which product generates the highest profit?** | with no Profit column but Revenue and Cost, profit is derived as `Revenue - Cost` (total minus total, sum only) and the answer says so. With no cost column it says "this is NOT profit" instead of quietly ranking by revenue. |
| **Which category has the highest return rate?** | the new **rate** tool: share of rows (or of a total, e.g. returned quantity / quantity) where a returns/refund/cancel/defect column marks an event. Groups with fewer than 20 rows are not ranked. If no such column exists it says so. |
| **How can we improve profitability? / Recommend improvements** | group comparison, trend, drivers and unusual values, followed by **Suggested actions**: each has the problem, evidence (numbers copied from the results), an action, a priority and what the evidence does *not* show. Rules and priorities are in `datapilot_advice.py`. |
| **Explain the dashboard** | read from the dashboard's own KPI cards and chart takeaways (open 📊 Power BI first). Nothing is recalculated; a model may reword it only with your consent, and numbers it adds are flagged. |
| an ambiguous question | an optional **Make the question more precise** panel offers the value, grouping column or date to use. Leave it alone and nothing changes. |

Every result also shows **how it was calculated** in plain words.

Two cautions are built in: a period that the data reaches less than 90% of is treated as unfinished and left out; and periods with different numbers of days (Feb vs Jan) or partial coverage carry a warning that part of the change may come from that.

## 6g. Complete BI report (📊 Power BI > "📥 Download the COMPLETE BI report")

One button builds a single report from your data and gives it to you as **PDF, PowerPoint, Excel and an interactive HTML page** (and one ZIP of all four). Open the panel at the top of the Power BI section, choose what to include, press **Build my complete report**.

What is inside (a part is left out, with the reason listed under "Not included", when the data cannot support it):
1. Executive summary (the most important facts first, and what needs attention first)
2. Reporting period, scope, filters and whether a sample was used
3. KPI overview (your dashboard's KPI cards, plus totals)
4. Performance by group, ABC classification (needs 5+ groups), trend with moving average and significance test
5. Forecast (only with 12+ complete months; 3 months ahead with a rough range, clearly labelled as an estimate)
6. What changed most recently and which groups drove it, customer retention and cohorts, rates (returns/refunds), unusual values, relationships between numbers
7. Data quality score and the main issues, dashboard highlights
8. **Findings (calculated facts)**, **Hypotheses to check (not proven)** and **Recommendations** as three separate parts. Recommendations show priority, evidence and what the evidence does not show.
9. Methodology and limitations, generated time, number of second-method checks passed

Good to know:
* Choose "Everything" (ignores the slicers) or "The current view" (as filtered). In sample mode, totals/groups/trends/changes use all rows; customer, correlation and quality analyses use the on-screen sample, and the report says so.
* Every number comes from the data and each analyst result is re-checked a second way; a result that fails its check is left out, not shown.
* The HTML works offline (about 5 MB because the chart library is built in). The PowerPoint has native, editable charts; the Excel has one sheet per section with native charts and an optional Data sheet; the PDF draws its own charts.
* The PowerPoint follows: executive summary, KPI overview, one slide per chart, explanation of findings, hypotheses, recommendations (in full), data quality, methodology, final conclusion.
* **Excel safety:** text in your data that starts with `=`, `+`, `-` or `@` is always written as plain text in every Excel export (report, quality report, SQL results, dataset export), so it can never run as a formula.
* New chart type **Radar** in the dashboard builder (with the earlier 100% stacked column and stacked area).

## 7. Accounts, data ownership, security

Everything in `DEPLOY.md` (PBKDF2 passwords, lock-out, per-user queries) plus: foreign keys everywhere, per-user storage paths with ownership
and traversal checks, SHA-256 verification when a dataset is opened, an **audit log** (logins, failures, lock-outs, saves, deletions, AI use;
no passwords), schema migrations, streaming file storage, and `manage_users.py audit`.

```powershell
python manage_users.py list | unlock USER | make-admin USER | reset-password USER | audit [USER] | schema
python backup.py backup            # SQLite online backup or mysqldump, plus datapilot_storage/, with SHA-256 manifest
python backup.py verify backups\datapilot_....zip
python backup.py restore backups\datapilot_....zip [--force]
```
Schedule `backup.py backup` (Windows Task Scheduler / cron) and copy the zip off the server. It contains password hashes.

---------------------------------------------------------------------------------------------------------

## 8. Tests

```powershell
python -m pytest -q                                      # 270 tests, SQLite
$env:TEST_MYSQL=1; $env:MYSQL_HOST="127.0.0.1"; $env:MYSQL_USER="..."; $env:MYSQL_PASSWORD="..."; $env:MYSQL_DATABASE="empty_test_db"
python -m pytest -q                                      # 264 tests, adds MySQL. The test database must be EMPTY: tests drop every table in it.
```

**Result of the last run in my environment** (Python 3.12, Streamlit 1.67, DuckDB 2.0.1, pandas 3.0.6, MariaDB 10.11): **264 passed**, 0 failed.

| file | tests | covers |
|---|---|---|
| `test_data.py` | 38 | CSV/Excel/JSON/JSONL/SQLite/Parquet ingest, encodings, delimiters, messy data, limits (row and size), corrupt files, exact results vs pandas, paging/search/filter, injection attempts, sampling, export |
| `test_sql.py` | 44 | allowed queries, 18 refused statement types, file/network escapes, timeout, memory cap, row cap, hints |
| `test_ai.py` | 32 | every tool vs pandas, the eight example questions, hostile model plans, consent and exact prompt contents, number audit |
| `test_db.py` | 44 (82 with MySQL) | migrations (including **your real datapilot.db**), Parquet projects, two-user isolation, tamper detection, rollback, cascades, audit log, saved snippets, SQLite→MySQL migration (including your real database) |
| `test_dax.py` | 31 | formatter safety, linter, explanations, library, M checks |
| `test_ops.py` | 5 | backup/verify/restore, tampered backup, admin CLI |
| `test_app_large.py` | 13 | the real app: both load modes, exact SQL, blocked SQL, AI answer vs pandas, **online-AI payload**, row-limit error, save and reopen, paged table, DAX/M editors, dashboards |
| `test_bi.py` + `test_app_bi.py` | 17 + 20 | Power BI logic (presets, cross-filter, drill-down, KPI status, Indian number format, report measures vs pandas) and the real app: report view, filters, drill-down, click cross-filter, saved dashboards |
| `test_flex*.py` | 19 | your original tests, unchanged, all still pass |

Not covered by automated tests: real calls to Claude or Ollama (fakes are used), the Docker files, Streamlit Community Cloud, browsers, and many users at the same moment.

---------------------------------------------------------------------------------------------------------

## 9. Benchmarks

`python benchmark.py` (results also in `benchmark_results.md`). Machine: **1 CPU core, 4 GB RAM**, random numbers and 65-character random text (compresses poorly),
12 columns. Seconds; memory is peak resident size of the process.

| rows | CSV MB | ingest s | ingest peak MB | Parquet MB | est. full frame MB | mode (defaults) | full load s | profile all rows s | SQL group-by s | CSV export s | errors |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 10,000 | 1.3 | 0.2 | 204 | 0.4 | 2 | full | 0.0 | 0.04 | 0.04 | 0.0 | none |
| 100,000 | 12.6 | 1.1 | 301 | 3.4 | 16 | full | 0.1 | 0.08 | 0.04 | 0.2 | none |
| 500,000 | 63.7 | 5.1 | 581 | 16.8 | 81 | sample | 0.4 | 0.25 | 0.05 | 0.6 | none |
| 1,000,000 | 127.4 | 9.2 | 633 | 33.6 | 163 | sample | 0.7 | 0.54 | 0.06 | 1.2 | none |
| 2,000,000 | 255.9 | 19.3 | 1259 | 67.1 | 326 | sample | 1.3 | 0.85 | 0.07 | 2.1 | none |

**Whole application, 2,000,000-row CSV** (through Streamlit's test harness on the same machine): first load (ingest + sample + render everything)
**29 s**, peak memory **1.4 GB**; afterwards one interaction (SQL, AI question, data-table search) takes **8–11 s**. The engine is fast; the latency is
Streamlit re-running every tab on each click. If it feels slow lower `DATAPILOT_SAMPLE_ROWS`, or use a faster CPU. These numbers are from a slow
single-core sandbox; yours will differ.

---------------------------------------------------------------------------------------------------------

## 10. Also fixed after first delivery

Files with a report title above the headings (Excel and CSV), currency / lakh-comma / percent text such as `₹1,23,456.50` and `10%`
(now real numbers), and an option for day-first dates (`03/04/2025` = 3 April).

## 11. Completed

Large-data engine · 20-lakh limit with configurable size/memory limits · progress bar · paged tables · labelled sampling · exact full-data
statistics/SQL/AI/exports · Parquet project storage · original file kept · SQL workspace (history, saved queries, format, validate, explain, AI SQL, export) ·
tool-using AI analyst with verification, consent gate and local/online/built-in engines · DAX and M editors, library and checks · saved dashboards ·
migrations, new tables (datasets, saved queries, history, dashboards, audit log) · backup/restore/admin scripts · Docker/compose/config/.env ·
264 tests · benchmarks · bug fix: the original map crashed when a map column contained empty cells.

## 12. Remaining limitations (please read)

Complete report specific:
* **Drag-and-drop dashboard layout is NOT implemented.** The dashboard builder lets you choose columns, widths and chart settings, but you cannot drag tiles. A reliable drag-and-resize grid needs a browser component that I could not test here, so I did not add a feature that might not work.
* No dashboard screenshot / chart-image export: charts are exported inside the PDF, PowerPoint, Excel and HTML, and chart data as CSV.
* The PDF's charts are simple drawn charts (bars, lines, horizontal bars); the interactive versions are in the HTML.
* The PowerPoint cannot combine bars and a percentage line on one chart, so the ABC slide shows the bars and states the cumulative share in words.
* The forecast is a straight-line trend with an optional yearly pattern, not a machine-learning model; ARIMA and similar belong to the later prediction phase.
* The report is a snapshot: change filters or data and build it again (the panel warns when it is out of date).
* Visual checks of the PDF, PowerPoint and Excel were done by converting them to images with LibreOffice; they were not opened in Microsoft Office.

Phase 4 specific:
* The built-in analyst recognises a fixed set of question shapes (keywords). Unusual wording may fall back to a general overview; an AI model (Ollama / Claude) plans more flexibly, using the same approved tools.
* "Why" questions locate where a change happened; they cannot establish causes. Suggestions are starting points to check, not conclusions.
* Derived profit is total revenue minus total cost for each group (sum only). It ignores row-level pairing, so it differs slightly from a per-row profit if either column has gaps.
* The rate tool decides what counts as an event from a fixed list of words (yes, true, returned, refunded, cancelled...) or a number above 0. Other wordings need a numeric flag column.
* The drivers tool uses calendar periods (month, quarter, ...) and compares only the latest two complete ones.
* "Explain the dashboard" works from the last dashboard built in this session.
* There is no follow-up memory inside a question ("and by region?"); each question is answered on its own.

Phase 3 specific:
* The MySQL path is tested with a fake server and with query-validation tests; it has not been run against a real MySQL server.
* The Studio queries one table, `data` (the active dataset). Joining several saved datasets is not offered yet.
* The editor is a text box with a syntax-highlighted preview, not a code editor with auto-completion.
* The query plan is available for the dataset only (DuckDB), not for MySQL.
* There is no rate limit on queries; the row cap, time limit and audit log are the controls.

Phase 2 specific:
* Custom measures are kept for the session; save them as JSON to reuse them (they are not stored with the project yet).
* The funnel counts who reached each stage; it does not check that the stages happened in time order.
* The trend test is a straight-line fit. Seasonality and forecasting belong to the later statistics/prediction phases.
* Cohort, retention and funnel analyses were timed on 500,000 rows and 60,000 customers (about 2 seconds in total); larger sizes have not been tested.
* The combo (bars + line) view exists inside the ABC, trend and retention visuals, not as a general chart type.
* The measure engine is DAX-like but is not DAX; the DAX tab still produces DAX text only.

Phase 1 specific:
* Inconsistent-value detection finds case, spacing and punctuation variants only. Spelling mistakes (Mumbai / Mumbay) are not detected.
* Date-format detection uses a fixed list of common formats; 03/04/2025 is ambiguous and is flagged for review.
* The score and profile use the data on screen. In sample mode that is the sample, not all rows.
* The MySQL source is covered by tests with a fake connection and by query-validation tests; it has not been run against a real MySQL server.
* Column validation rules are not saved with the project.
* The quality report is HTML and Excel; there is no PDF version yet.
* Cleaning history is saved in the audit log as text; it is not a replayable per-dataset version history (that is a later phase).


* The Report view was built to match a screenshot layout, but I could not open a browser here, so its visual appearance (spacing, colours, fonts) was **not checked by eye**; its numbers and structure are tested. Its download is HTML only (no PNG/PPTX of that view).
* **Not done:** reports (Excel/PDF/PowerPoint/HTML) were **not rewritten**. They work as before; in sample mode they describe the sample, and there are no chunked/streamed report builders (only the full-dataset CSV/Parquet/Excel exports stream). Also unchanged and not re-verified: drill-down, full-screen view, per-chart downloads and layout drag-and-drop.
* **Not done:** cookie sessions (a browser reload still signs you out), background job queue (ingest runs in your session; the progress bar shows it, other tabs wait), S3/object storage (disk or database only), e-mail password reset, invite codes, per-IP rate limiting.
* Streamlit holds a browser upload in server memory; for files over a few hundred MB use the **server import folder** (`DATAPILOT_IMPORT_DIR`).
* Excel files cannot exceed 1,048,575 rows (the format's limit); use CSV for more.
* In sample mode, Toolkit cleaning steps and missing-value choices apply to the sample only.
* The SQL editor is a text box with a highlighted preview, not a code editor with live highlighting (that needs a third-party component).
* DAX/M checks are static; there is no DAX execution and no M preview.
* Each click re-runs every tab; at the largest sizes interactions take several seconds (see section 9).
* Tested with the library versions above. pandas 2.x, older DuckDB (< 1.4) and older Streamlit were not tested.
* Not run here: Docker build, docker-compose, Streamlit Community Cloud, HTTPS proxy. 20 lakh rows is the row limit, not a promise for every file: very wide or text-heavy files need more memory and disk.
