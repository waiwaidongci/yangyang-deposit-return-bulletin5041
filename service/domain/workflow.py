"""Operator actions and transaction-owned schema setup."""
from . import morning_plan, notices, receipts, records, revisions, semantics


def configure(db):
    revisions.configure(db)
    records.configure(db)
    notices.configure(db)
    receipts.configure(db)


ACTIONS = {
    'stage-packaging-bulletin': records.stage,
    'publish-packaging-bulletin': revisions.set_live,
    'rollback-packaging-bulletin': lambda db, data: revisions.set_live(db, data, restore=True),
    'check-deposit-barcode': receipts.run,
    'issue-packaging-return-slip': receipts.issue,
    'compare-deposit-bulletins': semantics.bulletin_compare,
    'find-bulletin-conflicts': semantics.overlapping_bulletins,
    'edition-history': revisions.history,
    'trace-edition': revisions.lineage,
    'browse-edition': records.browse,
    'review-quarantine': records.quarantine,
    'edition-changes': records.changes,
    'post-notice': notices.add,
    'close-notice': notices.close,
    'list-notices': notices.listing,
    'recheck-handoff': receipts.recheck,
    'show-handoff': receipts.details,
    'list-handoffs': receipts.recently_issued,
    'plan-morning-allocation': morning_plan.dispatch,
}

# Result handoffs and control-plane actions validate current versions before acting.
REPLAY_ACTIONS = set()
