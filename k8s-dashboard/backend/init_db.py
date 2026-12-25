#!/usr/bin/env python3
"""Create the database tables and the first admin user."""
import logging

from app.database import SessionLocal, create_default_admin, init_db

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    init_db()
    db = SessionLocal()
    try:
        admin, password = create_default_admin(db)
        print(f"Admin user: {admin.username}")
        if password is None:
            print("The account already existed, so its password was not changed.")
    finally:
        db.close()
