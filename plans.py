"""Workspace subscription plans and entitlement checks (BILL-001).

Plans are assigned manually for the private beta. No payment provider is
connected, so changing a plan never creates a charge and never deletes content.
"""

from datetime import datetime, timezone

DEFAULT_PLAN = "free"

PLANS = {
    "free": {
        "label": "Free",
        "price": "₹0",
        "accounts": 1,
        "members": 1,
        "posts_month": 30,
        "knowledge_sources": 5,
        "note": "One Page, one member, and 30 new posts a month.",
    },
    "creator": {
        "label": "Creator",
        "price": "₹499 / month",
        "accounts": 3,
        "members": 3,
        "posts_month": 300,
        "knowledge_sources": 25,
        "note": "Three Pages and a small team.",
    },
    "pro": {
        "label": "Pro",
        "price": "₹1,499 / month",
        "accounts": 10,
        "members": 10,
        "posts_month": 2000,
        "knowledge_sources": 100,
        "note": "For a busy creator or a small agency.",
    },
    "agency": {
        "label": "Agency",
        "price": "₹3,999 / month",
        "accounts": 50,
        "members": 50,
        "posts_month": 10000,
        "knowledge_sources": 500,
        "note": "Many clients, Pages, and teammates.",
    },
}

METRICS = ("accounts", "members", "posts_month", "knowledge_sources")
METRIC_LABELS = {
    "accounts": "connected accounts",
    "members": "workspace members",
    "posts_month": "new posts this month",
    "knowledge_sources": "brand knowledge sources",
}


def plan_key(value):
    text = str(value or "").strip().lower()
    return text if text in PLANS else DEFAULT_PLAN


def plan_spec(key):
    return PLANS[plan_key(key)]


def workspace_plan(db, workspace_id):
    row = db.execute(
        "SELECT plan FROM workspace WHERE id = ?", (int(workspace_id or 1),)
    ).fetchone()
    return plan_key(row["plan"] if row is not None else DEFAULT_PLAN)


def set_workspace_plan(db, workspace_id, key):
    key = plan_key(key)
    db.execute(
        "UPDATE workspace SET plan = ?, updated_at = ? WHERE id = ?",
        (key, datetime.now(timezone.utc).replace(microsecond=0).isoformat(), int(workspace_id or 1)),
    )
    db.commit()
    return key


def month_start():
    moment = datetime.now(timezone.utc)
    return moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def workspace_usage(db, workspace_id):
    workspace_id = int(workspace_id or 1)
    counts = {}
    for metric, sql, values in (
        ("accounts", "SELECT COUNT(*) FROM connection WHERE workspace_id = ?", (workspace_id,)),
        ("members", "SELECT COUNT(*) FROM workspace_member WHERE workspace_id = ?", (workspace_id,)),
        (
            "posts_month",
            "SELECT COUNT(*) FROM post WHERE workspace_id = ? AND created_at >= ?",
            (workspace_id, month_start()),
        ),
        ("knowledge_sources", "SELECT COUNT(*) FROM brand_source WHERE workspace_id = ?", (workspace_id,)),
    ):
        row = db.execute(sql, values).fetchone()
        counts[metric] = int(row[0] or 0)
    return counts


def remaining(db, workspace_id, metric):
    if metric not in METRICS:
        raise ValueError("Unknown plan metric.")
    spec = plan_spec(workspace_plan(db, workspace_id))
    used = workspace_usage(db, workspace_id).get(metric, 0)
    return max(0, int(spec[metric]) - used)


def limit_error(db, workspace_id, metric, adding=1):
    """Return a user-facing error when one more item would exceed the plan."""
    if metric not in METRICS:
        raise ValueError("Unknown plan metric.")
    key = workspace_plan(db, workspace_id)
    spec = plan_spec(key)
    used = workspace_usage(db, workspace_id).get(metric, 0)
    allowed = int(spec[metric])
    if used + max(1, int(adding)) <= allowed:
        return ""
    label = METRIC_LABELS[metric]
    if allowed == 1 and label.endswith("s"):
        label = label[:-1]
    return (
        f"The {spec['label']} plan allows {allowed} {label}. "
        "Choose a larger plan in Plan settings. Existing content stays."
    )
