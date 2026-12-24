# What changed, file by file

Original files are in your backup (`backup_original_*` made before any edit). Nothing was deleted from the app's features.

## New files
| file | purpose |
|---|---|
| `datapilot_data.py` | chunked ingest to Parquet, DuckDB cleaning/typing, limits, paged/exact queries, sampling, streaming export |
| `datapilot_sql.py` | read-only SQL sandbox, validation, format/explain, error help |
| `datapilot_ai.py` | tool-using analyst: approved tools, planner, verification, consent, explanation audit, HTML report |
| `datapilot_bi.py` | dashboard logic: presets, cross-filter, drill-down, KPI status, sparklines, recommendations, report measures, Indian number format, HTML export |
| `datapilot_dax.py` | DAX/M formatter, static checks, explainers, measure library, suggestions |
| `benchmark.py`, `benchmark_results.md` | 10k to 2,000,000-row benchmark |
| `manage_users.py`, `backup.py`, `migrate_sqlite_to_mysql.py` | admin, backup/restore, migration CLIs |
| `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `.gitignore`, `.env.example`, `.streamlit/*` | deployment |
| `README.md`, `CHANGES.md`, `pytest.ini`, `tests/` | docs and 226 (264 with MySQL) tests |

## Modified
| file | change |
|---|---|
| `app.py` | new upload/ingest flow, sample-mode banner and exact panels, paged Data tab, lazy downloads, SQL workspace, new Ask AI tab, DAX/M editor tab, saved dashboards, Parquet project save/open; removed the 200,000-row cut and the old whole-file readers and the sample-rows AI function; env-configurable models; **fixed** a crash in the map when a place column had empty cells |
| `datapilot_db.py` | migrations (v1-4); tables `datasets`, `saved_queries` (+kind), `query_history`, `saved_dashboards`, `audit_log`; audit hooks; streaming file storage; Parquet projects; every old function kept |
| `requirements.txt` | + duckdb, pyarrow, sqlglot |
| `DEPLOY.md` | pointer to README, corrected claims |
| `datapilot_tools.py`, `datapilot_flex.py`, `datapilot_fx.py` | unchanged |

# DataPilot AI 2.0 upgrade - progress log

## Done: Phase 1-2 (inspection, backup, baseline) and Phase 9 (single-admin security)
Baseline before any edit: 267 passed, 3 skipped (MySQL variants; no MySQL server available).

| file | change |
|---|---|
| `datapilot_db.py` | `single_admin` config (env `DATAPILOT_SINGLE_ADMIN`, default on); `register_user` refuses new accounts once one exists (check runs in the same transaction as the insert); first account / legacy takeover becomes admin; `change_password` rejects reuse of the old password and is audited; sole admin cannot be deleted in single-admin mode; new helpers `registration_open`, `is_admin`, `require_admin`, `session_expired`; session and idle timeouts. No schema change, no migration needed. |
| `app.py` | login screen shows the sign-up tab only during first-run setup; session absolute + idle expiry; audited logout; account deletion hidden for the sole admin |
| `tests/conftest.py` | older multi-account isolation tests run with `DATAPILOT_SINGLE_ADMIN=0` |
| `tests/test_single_admin.py`, `tests/test_app_admin.py` | 12 new tests |

Existing accounts, passwords, projects and dashboards are untouched; existing non-admin accounts can still log in.

## Not started yet
Phases 3-8, 10 (navigation, Overview, Advanced BI builder, KPI/measure engine, filters/drill-down, report exports, performance), and the full-suite re-run in Phase 11.

## Done: Phase 0 - navigation shell (speed)
- `app.py`: the 13 `st.tabs` blocks became a section selector. Only the selected section runs, so a click in one section no longer rebuilds the other twelve. `DATAPILOT_RENDER_ALL=1` restores the classic all-tabs layout. No section code was removed; only indentation and the wrapper changed.
- Measured on a small 1,500-row test file: first screen builds 13 elements in about 1.3 s (fast) vs 76 elements in about 2.7 s (classic). Larger files and heavy sections (Power BI, BI Visuals) should gain more, but I have not measured that yet.
- Tests: `tests/test_sections.py` opens all 13 sections in fast mode with no errors; the older app tests run in classic mode via `tests/conftest.py`.
- Still to do for speed: the Power BI section still builds both sub-tabs (Report view and Dashboard builder) together; `render()` and `render_visuals()` are not yet split or cached further.
- Full run after this change: 283 passed, 3 skipped (MySQL).

## Done: Phase 1 - Advanced data intelligence
New files: `datapilot_quality.py` (profiling, documented score, problem finders, recommendations, preview, before/after, reports),
`datapilot_sources.py` (read-only MySQL source), `tests/test_quality.py` (36), `tests/test_sources.py` (30), `tests/test_app_quality.py` (8).
Changed: `datapilot_tools.py` (7 new cleaning steps, number/date parsers, `quality_report` now uses the one documented score),
`datapilot_data.py` + `datapilot_db.py` (DuckDB files), `app.py` (quality, profile and cleaning tabs; toolkit sub-sections run one at a time;
MySQL source; redo; history), `README.md`, `.env.example` unchanged, `requirements.txt` unchanged (no new dependency).
Fixed during testing: a name clash (`dq`) that broke the DAX tab, an unfriendly error for invalid regex, and the canonical spelling
being chosen from padded values.
Full run: 357 passed, 3 skipped (MySQL variants that need a real server).

## Done: Phase 2 - BI workspace additions
New: `datapilot_analytics.py` (period comparison, trend, ABC, cohorts, retention, funnels, custom measures),
`tests/test_analytics.py` (31), `tests/test_app_analytics.py` (7).
Changed: `app.py` (six new visuals in BI Visuals, two new chart types, `period_table` now calls the shared function),
`datapilot_bi.py` (click mapping for the new bar type), `README.md`. No new dependency.
Found by testing: `barnorm` is not a `px.bar` argument (the app's safety net had hidden the crash as an error message), fixed in
`make_fig`; the tests now also fail on any error message shown by the app.
Mutation check: four deliberate breakages of the new logic (cohort blanks, ABC rule, strict funnel, trend significance) were each caught.
Full run: 395 passed, 3 skipped (MySQL variants that need a real server).
Already present and untouched: global slicers, cross-filtering, drill-down, KPI cards with targets, Pareto, waterfall, gauge, MoM/YoY/YTD, saved dashboards.

## Done: Phase 3 - SQL Studio
New: `tests/test_sql_studio_db.py` (5), `tests/test_sql_studio.py` (27), `tests/test_app_sql_studio.py` (11).
Changed: `datapilot_db.py` (migration 5: `source` column; source-aware save/list/history; clear and delete history),
`datapilot_sql.py` (explain_plan, describe_result, to_parquet_bytes), `datapilot_sources.py` (error hints, schema browser, timeout,
timing, format), `app.py` (new SQL Studio section, "Last SQL result" data source, shared MySQL form, toolkit pointer),
`tests/test_db.py` (schema version expectation 4 -> 5, intentional), `tests/test_sections.py` (one more section), `README.md`.
No new dependency. Mutation check: leaking the MySQL password into the audit log is caught by the tests.
Full run: 438 passed, 3 skipped (MySQL variants that need a real server).

## Done: Phase 4 - AI data analyst
New: `datapilot_advice.py` (suggestions, dashboard explanation), `tests/test_analyst.py` (30), `tests/test_app_analyst.py` (5).
Changed: `datapilot_ai.py` (derived measures, `drivers` and `rate` tools, planner rules, clarifying questions, overrides, method text,
contribution chart, report sections), `app.py` (Ask AI tab: choices panel, methods, suggested actions, dashboard explanation), `README.md`.
No new dependency, no database change.
Found by testing against known ground truth and fixed: a yes/no column was chosen as the default grouping; "share of change" was
misleading when groups offset each other (now "share of movement"); a month whose data reached the 27th was dropped as incomplete
(now a 90% coverage rule); periods of different length were compared without a caution; the profit note was printed twice.
Mutation check: six deliberate breakages (sort order, minimum group size, partial-period detection, advising after a failed check,
an invented number in a suggestion, a wrong second-method check) were each caught.
Full run: 473 passed, 3 skipped (MySQL variants that need a real server).

## Done: Complete BI report (from the "extreme enterprise BI" request)
New: `datapilot_fullreport.py` (content), `datapilot_reportfiles.py` (HTML / PDF / PowerPoint / Excel / ZIP writers and Excel safety helpers),
`tests/test_fullreport.py` (23), `tests/test_app_report.py` (8).
Changed: `app.py` (report panel in Power BI, Radar chart, make_forecast now calls the tested module), `datapilot_analytics.py` (make_forecast),
`datapilot_advice.py` (a separate `hypothesis` on every suggestion), `datapilot_ai.py` (readable month names, rate counts as whole numbers,
coverage never above 100%), `datapilot_sql.py`, `datapilot_data.py`, `datapilot_quality.py` (formula-safe Excel), `requirements.txt` (pypdf for tests), `README.md`.
Security fix found during this work: the SQL result export, the Download-tab Excel, the dataset export and the quality report wrote
text such as `=1+1` as a live formula; all are now stored as text with the data unchanged.
Found by inspecting real output and fixed: executive summary too long, a "lowest 5" table repeating all groups, "Change %" shown as a fraction,
a meaningless ABC result with 3 groups, ISO dates in the trend sentence, truncated recommendation slides, arbitrary tie in the grouping column.
Mutation check: 6 deliberate breakages of the report logic (failed check not excluded, hypotheses leaking into facts, Excel protection off, unfinished
month in the forecast, long summary wording, truncated slides), all caught (one only after strengthening a test).
Not done: drag-and-drop dashboard layout, screenshot export (see README, limitations).
Full run: 504 passed, 3 skipped (MySQL variants that need a real server).
