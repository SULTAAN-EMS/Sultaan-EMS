"""Add auditable student-payment refunds to the finance ledger."""

import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import FinancePaymentRefund, FinancePaymentRefundAllocation


VERSION = "phase_36_student_finance_refunds_v1"
TABLES = (FinancePaymentRefund.__table__, FinancePaymentRefundAllocation.__table__)


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.exec_driver_sql(
                    "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                    (VERSION,),
                )
            db.metadata.create_all(connection, tables=list(TABLES), checkfirst=True)
            connection.exec_driver_sql(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            )
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql(
                    "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, CURRENT_TIMESTAMP)",
                    (VERSION,),
                )
            elif connection.dialect.name == "postgresql":
                connection.exec_driver_sql(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (%s, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (version) DO NOTHING",
                    (VERSION,),
                )
            else:
                connection.exec_driver_sql(
                    "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (%s, CURRENT_TIMESTAMP)",
                    (VERSION,),
                )
    return {"status": "applied", "version": VERSION}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"{VERSION}: {result['status']}")


if __name__ == "__main__":
    main()
