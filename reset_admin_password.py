#!/usr/bin/env python3
"""reset_admin_password.py — set an existing user's password in the live DB.

`auth.service.seed_admin` only creates the admin when the DB is empty, so editing
ADMIN_PASSWORD in .env has NO effect once the admin account already exists. Use
this to (re)set the password of an account that is already in the database.

The new password is read from the NEW_ADMIN_PASSWORD environment variable so
shell-special characters (& # $ ...) never have to be quoted on a command line.
The target username defaults to ADMIN_USERNAME (or "admin").

Run inside the running container (DB lives in the docker volume at /data/storage):
    docker cp reset_admin_password.py printme:/tmp/reset_admin_password.py
    docker exec -e NEW_ADMIN_PASSWORD='...' printme python /tmp/reset_admin_password.py

Or against a native checkout from the project root:
    NEW_ADMIN_PASSWORD='...' python reset_admin_password.py
"""
from __future__ import annotations

import os
import sys

from core.config import settings
from core.database import SessionLocal
from auth import service


def main() -> None:
    new_password = os.environ.get("NEW_ADMIN_PASSWORD")
    if not new_password:
        print("reset_admin_password: set NEW_ADMIN_PASSWORD in the environment.",
              file=sys.stderr)
        raise SystemExit(1)

    username = os.environ.get("RESET_USERNAME", settings.admin_username)

    db = SessionLocal()
    try:
        user = service.get_by_username(db, username)
        if user is None:
            print(f"reset_admin_password: no user '{username}' in {settings.db_path}",
                  file=sys.stderr)
            raise SystemExit(1)
        user.password_hash = service.hash_password(new_password)
        db.commit()
        print(f"reset_admin_password: password updated for '{username}' "
              f"in {settings.db_path}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
