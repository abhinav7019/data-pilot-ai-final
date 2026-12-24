# DataPilot AI benchmark

Machine: 1 CPU(s); results are wall-clock seconds and peak resident memory (MB).

| rows | CSV MB | ingest s | ingest peak MB | Parquet MB | frame est. MB | mode | full load s | full load peak MB | page(sorted) s | profile s | SQL group-by s | SQL 50k-group s | CSV export s | errors |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 10,000 | 1.3 | 0.2 | 204 | 0.4 | 2 | full | 0.0 | 205 | 0.03 | 0.04 | 0.04 | 0.02 | 0.0 | none |
| 100,000 | 12.6 | 1.1 | 301 | 3.4 | 16 | full | 0.1 | 301 | 0.05 | 0.08 | 0.04 | 0.03 | 0.2 | none |
| 500,000 | 63.7 | 5.1 | 581 | 16.8 | 81 | sample | 0.4 | 581 | 0.17 | 0.25 | 0.05 | 0.09 | 0.6 | none |
| 1,000,000 | 127.4 | 9.2 | 633 | 33.6 | 163 | sample | 0.7 | 729 | 0.22 | 0.54 | 0.06 | 0.17 | 1.2 | none |
| 2,000,000 | 255.9 | 19.3 | 1259 | 67.1 | 326 | sample | 1.3 | 1259 | 0.42 | 0.85 | 0.07 | 0.25 | 2.1 | none |
