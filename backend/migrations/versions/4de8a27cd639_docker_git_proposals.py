"""Alte Freigabetexte bereinigen und offene Git-Einspielvorschläge verwerfen."""

from alembic import op
from sqlalchemy import text

revision = "4de8a27cd639"
down_revision = "7a42e6f1b903"
branch_labels = None
depends_on = None


def upgrade() -> None:
    hint = "Die Sicherheitshinweise wurden geändert. Bitte erneut aus Git einspielen."
    removed = "Der ursprüngliche Freigabetext wurde aus Sicherheitsgründen entfernt."
    op.execute(text("""
        UPDATE audit_log
        SET reason = CASE WHEN actions.status = 'proposed' THEN :hint ELSE :removed END
        FROM actions
        WHERE audit_log.target_type = 'action' AND audit_log.target_id = actions.id
          AND actions.ext_id = 'docker' AND actions.action_type = 'docker.stack_git_apply'
          AND audit_log.reason = actions.reason
          AND (
            audit_log.action IN ('action.proposed', 'action.approved', 'action.executed', 'action.expired')
            OR (audit_log.action = 'action.denied'
                AND coalesce(json_extract(actions.gate_decision, '$.rule'), '') != 'user:reject')
          )
    """).bindparams(hint=hint, removed=removed))
    op.execute(text("""
        UPDATE actions
        SET reason = :removed,
            payload = json_replace(payload, '$.risky', json('[]'))
        WHERE ext_id = 'docker' AND action_type = 'docker.stack_git_apply' AND status != 'proposed'
    """).bindparams(removed=removed))
    op.execute(text("""
        UPDATE actions
        SET status = 'dismissed',
            reason = :hint,
            payload = json_replace(payload, '$.risky', json('[]')),
            gate_decision = json_set(gate_decision, '$.dismiss_reason', :hint),
            result = json_object('success', json('false'), 'error', :hint)
        WHERE ext_id = 'docker' AND action_type = 'docker.stack_git_apply' AND status = 'proposed'
    """).bindparams(hint=hint))


def downgrade() -> None:
    # Bereinigte Freigabetexte und verworfene Vorschläge sind nicht wiederherstellbar.
    pass
