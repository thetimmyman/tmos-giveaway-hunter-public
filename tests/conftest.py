import os

import psycopg
import pytest
from cryptography.fernet import Fernet

from giveaway_hunter.store import Store


@pytest.fixture
def store():
    url = os.getenv("GH_TEST_DATABASE_URL")
    if not url:
        pytest.skip("GH_TEST_DATABASE_URL must point to a disposable database")
    # Require an explicit test database to prevent accidental production cleanup.
    if "gh_test" not in psycopg.conninfo.conninfo_to_dict(url).get("dbname", ""):
        pytest.fail("The disposable test database name must contain gh_test")
    with psycopg.connect(url, autocommit=True) as db:
        db.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    s = Store(url, Fernet.generate_key().decode())
    s.migrate()
    s.save_profile({"country": "US", "region": "PA", "age": 30, "verified": True,
                    "fields": {"email": "synthetic@example.test", "name": "Synthetic Person"}})
    return s
