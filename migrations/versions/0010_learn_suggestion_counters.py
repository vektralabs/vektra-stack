"""Add ``learn_suggestion_counters``: content-free counters of the study suggestions (FEAT-038).

One row per course and day: suggestions produced, none found, failed, and the thumbs up / down
students gave. No student identifier and no text (REQ-106): the table only says how often the
feature answers and whether the answers are liked, per course.

Revision ID: 0010
Revises: 0009
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE learn_suggestion_counters (
            course_id VARCHAR(255) NOT NULL,
            day DATE NOT NULL,
            produced INTEGER NOT NULL DEFAULT 0,
            none_found INTEGER NOT NULL DEFAULT 0,
            failed INTEGER NOT NULL DEFAULT 0,
            rated_up INTEGER NOT NULL DEFAULT 0,
            rated_down INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (course_id, day)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE learn_suggestion_counters")
