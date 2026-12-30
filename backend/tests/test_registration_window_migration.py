from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, select, text

from app.core.config import get_settings
from app.models import Activity, ChallengeScore, ChallengeScoreDetail, DrawResult, Participant, Registration, ScoreItem

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def migration(filename):
    spec = spec_from_file_location(filename.split(".")[0], VERSIONS / filename)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INITIAL = migration("13abfbf50c37_initial_schema.py")
WINDOW = migration("7d2601230a01_registration_window.py")
UNIQUE_NAMES = {f"uq_registration_activity_{label}" for _, label in WINDOW.KEYS}
INDEX_NAMES = {f"ix_registration_activity_{label}_recent" for _, label in WINDOW.KEYS}


@pytest.fixture
def migration_engine():
    settings = get_settings()
    if settings.app_env != "test" or not settings.database_url.startswith("postgresql"):
        pytest.skip("迁移在独立PostgreSQL测试库的临时schema验证")
    schema = f"window_migration_{uuid4().hex}"
    engine = create_engine(settings.database_url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            with Operations.context(MigrationContext.configure(connection)):
                INITIAL.upgrade()
            connection.execute(Activity.__table__.insert().values(id=1, slug="migration-local", title="迁移测试"))
            connection.execute(Participant.__table__.insert().values(id=1, name="历史选手", phone="13000000001"))
            connection.execute(Participant.__table__.insert().values(id=2, name="新选手", phone="13000000002"))
            connection.execute(Registration.__table__.insert().values(
                id=1, activity_id=1, participant_id=1, name_snapshot="历史选手",
                phone_snapshot="13000000001", number_plate="old-001",
            ))
            connection.execute(ScoreItem.__table__.insert().values(id=1, activity_id=1, code="local", name="道具", points=6))
            connection.execute(ChallengeScore.__table__.insert().values(id=1, registration_id=1, total_score=6))
            connection.execute(ChallengeScoreDetail.__table__.insert().values(
                id=1, challenge_score_id=1, score_item_id=1, item_name_snapshot="道具", points_snapshot=6, quantity=1, subtotal=6,
            ))
            connection.execute(DrawResult.__table__.insert().values(
                id=1, activity_id=1, registration_id=1, prize_rank=1, prize_name="历史奖品",
            ))
        yield engine
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def snapshot(connection):
    return {
        model.__tablename__: [dict(row) for row in connection.execute(select(model.__table__)).mappings()]
        for model in (Registration, ChallengeScore, ChallengeScoreDetail, DrawResult)
    }


def test_upgrade_preserves_records_relations_and_replaces_unique_constraints(migration_engine):
    assert WINDOW.down_revision == INITIAL.revision
    with migration_engine.begin() as connection:
        before = snapshot(connection)
        assert UNIQUE_NAMES <= {item["name"] for item in inspect(connection).get_unique_constraints("registrations")}
        with Operations.context(MigrationContext.configure(connection)):
            WINDOW.upgrade()
        assert snapshot(connection) == before
        assert not UNIQUE_NAMES & {item["name"] for item in inspect(connection).get_unique_constraints("registrations")}
        indexes = {item["name"]: item for item in inspect(connection).get_indexes("registrations")}
        assert INDEX_NAMES <= indexes.keys()
        assert all(not indexes[name]["unique"] for name in INDEX_NAMES)
        # All three historical values can be used by a new registration without replacing its predecessor.
        connection.execute(Registration.__table__.insert().values(
            id=2, activity_id=1, participant_id=1, name_snapshot="再次参赛",
            phone_snapshot="13000000001", number_plate="old-001",
        ))
        assert connection.scalar(select(ChallengeScore.registration_id)) == 1
        assert connection.scalar(select(DrawResult.registration_id)) == 1
        assert connection.scalar(select(ChallengeScoreDetail.subtotal)) == 6


def test_downgrade_without_duplicates_preserves_all_data(migration_engine):
    with migration_engine.begin() as connection:
        before = snapshot(connection)
        with Operations.context(MigrationContext.configure(connection)):
            WINDOW.upgrade()
            WINDOW.downgrade()
        assert snapshot(connection) == before
        assert UNIQUE_NAMES <= {item["name"] for item in inspect(connection).get_unique_constraints("registrations")}
        assert not INDEX_NAMES & {item["name"] for item in inspect(connection).get_indexes("registrations")}


@pytest.mark.parametrize("field", ["participant_id", "phone_snapshot", "number_plate"])
def test_downgrade_refuses_each_duplicate_without_deleting_data(migration_engine, field):
    with migration_engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            WINDOW.upgrade()
        values = dict(
            id=2, activity_id=1, participant_id=2, name_snapshot="新报名", phone_snapshot="13000000002", number_plate="new-002",
        )
        values[field] = {"participant_id": 1, "phone_snapshot": "13000000001", "number_plate": "old-001"}[field]
        connection.execute(Registration.__table__.insert().values(**values))
    with migration_engine.connect() as connection:
        before = snapshot(connection)
        connection.rollback()
    with pytest.raises(RuntimeError, match="存在重复历史报名"), migration_engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            WINDOW.downgrade()
    with migration_engine.connect() as connection:
        assert snapshot(connection) == before
        assert INDEX_NAMES <= {item["name"] for item in inspect(connection).get_indexes("registrations")}
        assert not UNIQUE_NAMES & {item["name"] for item in inspect(connection).get_unique_constraints("registrations")}
