"""
benchmark.py - measure DataPilot's large-data engine on 10k ... 2,000,000 rows.

    python benchmark.py                      # all sizes
    python benchmark.py 10000 1000000        # chosen sizes
Writes benchmark_results.md next to this file. Each size runs in a fresh subprocess so the peak
memory figure (resident set size, MB) belongs to that run alone. The test CSV is generated with DuckDB
outside the measured steps: 12 columns, random numbers and random 65-character text, so it compresses poorly
(closer to real data than patterned test data).
"""
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SIZES = [10_000, 100_000, 500_000, 1_000_000, 2_000_000]
HERE = Path(__file__).resolve().parent


def gen(n, csv):
    import duckdb
    con = duckdb.connect()
    con.execute("SELECT setseed(0.42)")
    con.execute(f"""COPY (SELECT i AS "Order ID",
        strftime(DATE '2022-01-01' + CAST(i % 1000 AS INTEGER), '%Y-%m-%d') AS "Order Date",
        'CUST' || CAST(floor(random() * 200000) AS INTEGER) AS "Customer",
        (['North','South','East','West'])[1 + i % 4] AS "Region",
        (['Laptop','Phone','Tablet','Watch','Camera','Speaker'])[1 + i % 6] AS "Product",
        (['A','B','C'])[1 + i % 3] AS "Category",
        1 + i % 9 AS "Quantity",
        round(5 + random() * 995, 2) AS "Price",
        round((1 + i % 9) * (5 + random() * 995), 2) AS "Revenue",
        round(random() * 50, 2) AS "Discount",
        md5(CAST(i AS VARCHAR)) || ' ' || md5(CAST(i + 7 AS VARCHAR)) AS "Notes",
        CASE WHEN i % 17 = 0 THEN NULL ELSE 'ok' END AS "Status"
        FROM range({n}) t(i)) TO '{csv}' (HEADER, DELIMITER ',')""")
    con.close()


def worker(n):
    import datapilot_data as dd
    import datapilot_sql as sq
    tmp = Path(tempfile.mkdtemp(prefix="dp_bench_"))
    csv = tmp / "bench.csv"
    subprocess.run([sys.executable, __file__, "--gen", str(n), str(csv)], check=True)   # separate process: not measured
    out = {"rows": n, "csv_mb": round(csv.stat().st_size / 1048576, 1)}
    r0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024

    def rss():
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 0)
    t = time.time()
    res = dd.ingest(csv, "bench.csv", tmp / "out" / "d.parquet")
    out.update(ingest_s=round(time.time() - t, 1), ingest_peak_mb=rss(), parquet_mb=round(res.parquet_bytes / 1048576, 1),
               rows_out=res.n_rows, est_frame_mb=round(res.est_memory_mb), mode=dd.choose_mode(res.n_rows, res.est_memory_mb))
    ds = dd.ParquetDataset(res.parquet_path)
    t = time.time(); ds.page(0, 100, order_by="Revenue", descending=True); out["page_sorted_s"] = round(time.time() - t, 2)
    t = time.time(); ds.page(0, 100, search="CUST4999"); out["page_search_s"] = round(time.time() - t, 2)
    t = time.time(); ds.summary(); out["profile_s"] = round(time.time() - t, 2)
    t = time.time(); sq.run(res.parquet_path, 'SELECT "Region", sum("Revenue") r FROM data GROUP BY 1 ORDER BY 2 DESC'); out["sql_groupby_s"] = round(time.time() - t, 2)
    t = time.time(); sq.run(res.parquet_path, 'SELECT "Customer", count(*) c FROM data GROUP BY 1 ORDER BY c DESC LIMIT 10'); out["sql_groupby_high_card_s"] = round(time.time() - t, 2)
    t = time.time(); df = dd.load_frame(res.parquet_path); out["load_full_s"] = round(time.time() - t, 1); out["load_full_peak_mb"] = rss()
    out["frame_mb"] = round(df.memory_usage(deep=True).sum() / 1048576)
    del df
    t = time.time(); s = dd.load_frame(res.parquet_path, sample_rows=200_000); out["load_sample_s"] = round(time.time() - t, 1); out["sample_rows"] = len(s)
    t = time.time(); ds.export(tmp / "x.csv", "csv"); out["export_csv_s"] = round(time.time() - t, 1)
    print("RESULT" + json.dumps(out))


def main(sizes):
    rows = []
    for n in sizes:
        print(f"... {n:,} rows", flush=True)
        p = subprocess.run([sys.executable, __file__, "--worker", str(n)], capture_output=True, text=True, cwd=HERE)
        line = [l for l in p.stdout.splitlines() if l.startswith("RESULT")]
        if p.returncode or not line:
            rows.append({"rows": n, "error": (p.stderr or p.stdout)[-400:]})
            print("   FAILED", rows[-1]["error"][-200:])
        else:
            rows.append(json.loads(line[0][6:]))
            print("  ", rows[-1])
    md = ["# DataPilot AI benchmark", "",
          f"Machine: {os.cpu_count()} CPU(s); results are wall-clock seconds and peak resident memory (MB).", "",
          "| rows | CSV MB | ingest s | ingest peak MB | Parquet MB | frame est. MB | mode | full load s | full load peak MB | "
          "page(sorted) s | profile s | SQL group-by s | SQL 50k-group s | CSV export s | errors |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        if "error" in r:
            md.append(f"| {r['rows']:,} | | | | | | | | | | | | | | {r['error'][-120:]!r} |")
        else:
            md.append(f"| {r['rows']:,} | {r['csv_mb']} | {r['ingest_s']} | {r['ingest_peak_mb']:.0f} | {r['parquet_mb']} | "
                      f"{r['est_frame_mb']} | {r['mode']} | {r['load_full_s']} | {r['load_full_peak_mb']:.0f} | "
                      f"{r['page_sorted_s']} | {r['profile_s']} | {r['sql_groupby_s']} | {r['sql_groupby_high_card_s']} | "
                      f"{r['export_csv_s']} | none |")
    (HERE / "benchmark_results.md").write_text("\n".join(md) + "\n")
    print("\n".join(md))


if __name__ == "__main__":
    if len(sys.argv) > 3 and sys.argv[1] == "--gen":
        gen(int(sys.argv[2]), sys.argv[3])
    elif len(sys.argv) > 2 and sys.argv[1] == "--worker":
        sys.path.insert(0, str(HERE))
        worker(int(sys.argv[2]))
    else:
        main([int(a.replace(",", "")) for a in sys.argv[1:]] or SIZES)
