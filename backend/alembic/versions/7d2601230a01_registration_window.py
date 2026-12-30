"""Replace permanent registration uniqueness with a rolling seven-day window.

Revision ID: 7d2601230a01
Revises: 13abfbf50c37
"""
import sqlalchemy as sa

from alembic import op

revision = "7d2601230a01"
down_revision = "13abfbf50c37"
branch_labels = None
depends_on = None

KEYS = (
    ("participant_id", "participant"),
    ("phone_snapshot", "phone"),
    ("number_plate", "plate"),
)


def limit_lock_wait() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def upgrade() -> None:
    limit_lock_wait()
    with op.batch_alter_table("registrations") as batch:
        for column, label in KEYS:
            batch.drop_constraint(f"uq_registration_activity_{label}", type_="unique")
            batch.create_index(f"ix_registration_activity_{label}_recent", ["activity_id", column, "created_at"], unique=False)


def downgrade() -> None:
    limit_lock_wait()
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE registrations IN ACCESS EXCLUSIVE MODE")
    for column, _ in KEYS:
        duplicate = connection.execute(sa.text(
            f"SELECT 1 FROM registrations GROUP BY activity_id, {column} HAVING count(*) > 1 LIMIT 1"
        )).scalar()
        if duplicate:
            raise RuntimeError("存在重复历史报名，不能恢复永久唯一约束；请保留当前结构并从已核对的备份制定回退方案。")
    with op.batch_alter_table("registrations") as batch:
        for column, label in KEYS:
            batch.create_unique_constraint(f"uq_registration_activity_{label}", ["activity_id", column])
            batch.drop_index(f"ix_registration_activity_{label}_recent")
