"""Back up and restore everything DataPilot stores.

    python backup.py backup [--out backups]              # database + files, one .zip with a checksum list
    python backup.py restore backups/datapilot_YYYYMMDD_HHMMSS.zip [--force]
    python backup.py verify  backups/datapilot_YYYYMMDD_HHMMSS.zip

SQLite: uses SQLite's online backup API, so it is safe while the app is running.
MySQL : runs `mysqldump` (must be installed) with --single-transaction; restore uses the `mysql` client.
Files : datapilot_storage/ is included when DATAPILOT_STORAGE=disk.
Restore replaces the current data, so it refuses to run unless the target is empty or you pass --force.
Keep copies of the zip somewhere other than the server. The zip contains password hashes: protect it.
"""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

import datapilot_db as db


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(8 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _mysql_args():
    return ["-h", os.environ.get("MYSQL_HOST", "localhost"), "-P", str(os.environ.get("MYSQL_PORT", 3306)),
            "-u", os.environ.get("MYSQL_USER", "datapilot")]


def backup(out_dir):
    db.configure()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    zpath = out_dir / f"datapilot_{stamp}.zip"
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        manifest = {"created": stamp, "backend": "mysql" if db.is_mysql() else "sqlite", "files": {}}
        if db.is_mysql():
            dump = tmp / "database.sql"
            env = dict(os.environ, MYSQL_PWD=os.environ.get("MYSQL_PASSWORD", ""))
            with open(dump, "wb") as f:
                r = subprocess.run(["mysqldump", *_mysql_args(), "--single-transaction", "--routines",
                                    os.environ.get("MYSQL_DATABASE", "datapilot")], stdout=f, stderr=subprocess.PIPE, env=env)
            if r.returncode:
                sys.exit("mysqldump failed: " + r.stderr.decode(errors="replace")[:300])
        else:
            dump = tmp / "datapilot.db"
            src = sqlite3.connect(str(db.CFG["db_path"]))
            dst = sqlite3.connect(dump)
            src.backup(dst)
            dst.close()
            src.close()
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(dump, dump.name)
            manifest["files"][dump.name] = _sha(dump)
            if db.CFG["storage_backend"] == "disk" and Path(db.CFG["storage"]).exists():
                root = Path(db.CFG["storage"])
                for p in sorted(root.rglob("*")):
                    if p.is_file() and not p.name.startswith(".tmp_"):
                        rel = "storage/" + p.relative_to(root).as_posix()
                        z.write(p, rel)
                        manifest["files"][rel] = _sha(p)
            z.writestr("manifest.json", json.dumps(manifest, indent=1))
    print(f"Backup written: {zpath} ({zpath.stat().st_size / 1048576:.1f} MB, {len(manifest['files'])} files)")
    return zpath


def verify(zpath):
    ok = True
    with zipfile.ZipFile(zpath) as z:
        manifest = json.loads(z.read("manifest.json"))
        for name, digest in manifest["files"].items():
            h = hashlib.sha256()
            with z.open(name) as f:
                for b in iter(lambda: f.read(8 << 20), b""):
                    h.update(b)
            if h.hexdigest() != digest:
                print("DAMAGED:", name)
                ok = False
    print("Backup verified: every file matches its checksum." if ok else "The backup is damaged.")
    return ok


def restore(zpath, force=False):
    if not verify(zpath):
        sys.exit("Refusing to restore a damaged backup.")
    db.configure()
    with zipfile.ZipFile(zpath) as z, tempfile.TemporaryDirectory() as tmp:
        manifest = json.loads(z.read("manifest.json"))
        if manifest["backend"] != ("mysql" if db.is_mysql() else "sqlite"):
            sys.exit(f"This backup is from {manifest['backend']}, but the current setting is "
                     f"{'mysql' if db.is_mysql() else 'sqlite'}.")
        db.init_db()
        if db.user_count() and not force:
            sys.exit("The target already has users. Use --force to replace the current data.")
        z.extractall(tmp)
        tmp = Path(tmp)
        if db.is_mysql():
            env = dict(os.environ, MYSQL_PWD=os.environ.get("MYSQL_PASSWORD", ""))
            with open(tmp / "database.sql", "rb") as f:
                r = subprocess.run(["mysql", *_mysql_args(), os.environ.get("MYSQL_DATABASE", "datapilot")], stdin=f,
                                   stderr=subprocess.PIPE, env=env)
            if r.returncode:
                sys.exit("mysql restore failed: " + r.stderr.decode(errors="replace")[:300])
        else:
            target = Path(str(db.CFG["db_path"]))
            if target.exists():
                shutil.copy2(target, target.with_suffix(".before_restore"))
            shutil.copy2(tmp / "datapilot.db", target)
        if (tmp / "storage").exists():
            root = Path(db.CFG["storage"])
            root.mkdir(parents=True, exist_ok=True)
            shutil.copytree(tmp / "storage", root, dirs_exist_ok=True)
    print("Restore finished. Start the app and check you can sign in.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["backup", "restore", "verify"])
    ap.add_argument("zip", nargs="?")
    ap.add_argument("--out", default="backups")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    if a.cmd == "backup":
        backup(a.out)
    elif not a.zip:
        sys.exit("Give the path of the backup .zip.")
    elif a.cmd == "verify":
        sys.exit(0 if verify(a.zip) else 1)
    else:
        restore(a.zip, a.force)
