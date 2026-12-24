"""Copy an existing SQLite datapilot.db into an EMPTY MySQL / MariaDB database (ids and passwords are kept).

    set DATAPILOT_DB=mysql            (PowerShell:  $env:DATAPILOT_DB = "mysql")
    set MYSQL_HOST=... MYSQL_USER=... MYSQL_PASSWORD=... MYSQL_DATABASE=datapilot
    python migrate_sqlite_to_mysql.py --sqlite datapilot.db [--storage datapilot_storage]

The SQLite file is only read. With DATAPILOT_STORAGE=disk keep using the same datapilot_storage/ folder; with
DATAPILOT_STORAGE=db the files are copied into MySQL (give --storage).
"""
import argparse
import sys

import datapilot_db as db


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sqlite", required=True, help="path of the old datapilot.db")
    p.add_argument("--storage", default=None, help="old datapilot_storage folder (only for DATAPILOT_STORAGE=db)")
    a = p.parse_args(argv)
    db.configure()
    if not db.is_mysql():
        sys.exit("Set DATAPILOT_DB=mysql and the MYSQL_* variables first.")
    db.init_db()
    db.migrate_sqlite_to_mysql(a.sqlite, a.storage)
    print("Done. Schema version:", db.schema_version())
    return 0


if __name__ == "__main__":
    sys.exit(main())
