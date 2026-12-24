"""Admin tasks for DataPilot AI (run on the server; there is no e-mail password reset).

    python manage_users.py list
    python manage_users.py reset-password USERNAME
    python manage_users.py unlock USERNAME
    python manage_users.py make-admin USERNAME
    python manage_users.py audit [USERNAME] [--limit 50]
    python manage_users.py schema

It uses the same environment variables as the app (DATAPILOT_DB, MYSQL_*, DATAPILOT_HOME ...).
"""
import argparse
import getpass
import sys

import datapilot_db as db


def _user(con, username):
    row = con.execute("SELECT id, username FROM users WHERE username = ?", (username.strip().lower(),)).fetchone()
    if row is None:
        row = con.execute("SELECT id, username FROM users WHERE username = ?", (username.strip(),)).fetchone()
    if row is None:
        sys.exit(f"No user called '{username}'.")
    return row


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["list", "reset-password", "unlock", "make-admin", "audit", "schema"])
    p.add_argument("username", nargs="?")
    p.add_argument("--limit", type=int, default=50)
    a = p.parse_args(argv)
    db.configure()
    db.init_db()
    if a.cmd == "schema":
        print("Database schema version:", db.schema_version())
        return 0
    with db.db() as con:
        if a.cmd == "list":
            rows = con.execute("SELECT id, username, is_admin, created_at, last_login, failed_attempts, locked_until "
                               "FROM users ORDER BY id").fetchall()
            print(f"{'id':>3}  {'username':<20} admin  {'created':<19}  {'last login':<19}  locked until")
            for r in rows:
                print(f"{r['id']:>3}  {r['username']:<20} {'yes' if r['is_admin'] else 'no':<5}  {str(r['created_at']):<19}  "
                      f"{str(r['last_login'] or '-'):<19}  {r['locked_until'] or '-'}")
            return 0
        if a.cmd == "audit":
            uid = _user(con, a.username)["id"] if a.username else None
    if a.cmd == "audit":
        for e in db.list_audit(uid, a.limit):
            print(f"{e['created_at']}  {str(e.get('username') or e['user_id'] or '-'):<16} {e['action']:<16} {e['detail'] or ''}")
        return 0
    if not a.username:
        sys.exit("A username is required for this command.")
    with db.db() as con:
        u = _user(con, a.username)
        if a.cmd == "unlock":
            con.execute("UPDATE users SET failed_attempts = 0, locked_until = NULL WHERE id = ?", (u["id"],))
            db.audit(u["id"], "admin_unlock", "", con=con)
            print(f"Unlocked {u['username']}.")
        elif a.cmd == "make-admin":
            con.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (u["id"],))
            db.audit(u["id"], "admin_granted", "", con=con)
            print(f"{u['username']} is now an administrator.")
        elif a.cmd == "reset-password":
            pw = getpass.getpass("New password: ")
            if pw != getpass.getpass("Repeat it: "):
                sys.exit("The passwords do not match.")
            try:
                db.check_password_rules(pw, u["username"])
            except Exception as exc:
                sys.exit(str(exc))
            con.execute("UPDATE users SET password_hash = ?, failed_attempts = 0, locked_until = NULL WHERE id = ?",
                        (db.hash_password(pw), u["id"]))
            db.audit(u["id"], "admin_password_reset", "", con=con)
            print(f"Password changed for {u['username']}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
