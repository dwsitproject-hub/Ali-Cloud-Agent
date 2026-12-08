"""Apply migrations once, even if two containers start at the same moment.

R7 asks for "migrations as a one-off step before the containers", and the
release script does run it that way. This is the backstop for the case the rule
exists to prevent: two backend containers coming up together, both running
``flask db upgrade``, both deciding the same revision is pending, and racing
inside Alembic. Today that cannot happen because there is one container — which
is exactly why it would go unnoticed until the day there are two.

A BLOCKING Postgres advisory lock, not a try-lock: the second container should
wait for the first to finish and then find there is nothing to do, not skip the
upgrade and start serving against an old schema.

    python Backend/scripts/db_upgrade.py
"""
from __future__ import annotations

import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("db-upgrade")

# A different key from the scan lock: a node waiting to migrate must not be
# confused with a node that is scanning.
MIGRATION_LOCK_KEY = int(os.getenv("MIGRATION_LOCK_KEY", "7310012"))


def main() -> int:
    from flask_migrate import upgrade

    from app import create_app
    from db import db

    app = create_app()
    with app.app_context():
        conn = db.engine.connect()
        try:
            log.info("waiting for the migration lock (%s)", MIGRATION_LOCK_KEY)
            conn.exec_driver_sql("SELECT pg_advisory_lock(%s)",
                                 (MIGRATION_LOCK_KEY,))
            log.info("migration lock held; applying migrations")
            upgrade()
            log.info("migrations applied")
        finally:
            try:
                conn.exec_driver_sql("SELECT pg_advisory_unlock(%s)",
                                     (MIGRATION_LOCK_KEY,))
            except Exception:
                log.debug("advisory unlock failed; closing the connection "
                          "releases it", exc_info=True)
            conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
