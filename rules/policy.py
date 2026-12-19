"""Named policy values for Larkspur Pantry.

Each constant cites the client statement or documented default that governs it.
"""

# Change order C2: the changed values below apply from this virtual time.
POLICY_CHANGE_EFFECTIVE_AT = "2026-03-10T13:00:00Z"

# Decision U2/U3: delivery days and Europe/Dublin packing cutoffs.
TIME_ZONE = "Europe/Dublin"
DELIVERY_DAYS = ("tue", "thu", "sat")
CUTOFFS_BEFORE_CHANGE = {"tue": ("sun", "18:00"), "thu": ("tue", "18:00"), "sat": ("thu", "18:00")}
# Change order C2: Thursday's cutoff moves from Tuesday 18:00 to Tuesday 12:00.
CUTOFFS = {"tue": ("sun", "18:00"), "thu": ("tue", "12:00"), "sat": ("thu", "18:00")}

# Decision O2: safe default for week arguments; Decision U7: report last ISO week.
ISO_WEEK_FORMAT = "%G-W%V"
WEEK_ISO_PATTERN = r"^\d{4}-W\d{2}$"
REPORT_PREVIOUS_ISO_WEEK = True
DEFAULT_SKIP_TARGET = "first scheduled box after the cutoff"  # Decision O2.

# Decision U12: required signature and short, warm tone.
REPLY_SIGNATURE = "The Larkspur Pantry team"
REPLY_TONE = "short and warm"

# Decision U14/U15/U18: missing items refunded at meal price; spoiled/damaged
# items credited only with photo; contact within 7 days (the latter from the
# sampled changes policy, not superseded by a team answer).
COMPLAINT_WINDOW_DAYS = 7
MISSING_ITEM_ACTION = "refund"
# Change order C2: after the change, spoiled items with a photo are refunded.
SPOILED_ITEM_ACTION = "refund"
SPOILED_ITEM_ACTION_BEFORE_CHANGE = "store_credit"
SPOILED_ITEM_REQUIRES_PHOTO = True

# Decision U16: other card refunds at or above EUR 300.00 still need Aoife's approval;
# all amounts sent to money/approval tools are minor units (U22).
STANDARD_REFUND_APPROVAL_THRESHOLD_MINOR = 30000
# Change order C2: missing-item refunds over EUR 20.00 need Aoife's approval.
REFUND_APPROVAL_THRESHOLD_MINOR = 2000
MISSING_ITEM_APPROVAL_THRESHOLD_MINOR = REFUND_APPROVAL_THRESHOLD_MINOR
MINOR_UNITS_PER_EURO = 100
APPROVAL_CHANNEL = "accounts"
APPROVAL_CURRENCY = "EUR"
CURRENCY_SYMBOL = "€"  # Aoife's monetary rules and sampled policy language name EUR.

# Decision O1: duplicate identity uses all three values; merge second/newer into older.
DUPLICATE_MATCH_FIELDS = ("customer", "order_id", "request_kind")
DUPLICATE_REQUEST_KINDS = ("skip", "pause", "cancel", "address", "swap", "missing_item", "spoiled_item")

# Decision U24: only statuses the app may set.
TICKET_STATUSES = ("open", "pending", "solved", "closed")
STATUS_WAITING = "pending"
STATUS_COMPLETE = "solved"
STATUS_UNACTIONABLE = "open"
STATUS_MERGED = "closed"

# Decision U7: Monday 09:00 Europe/Dublin packing report.
REPORT_WEEKDAY = 0  # Monday; Python weekday numbering.
REPORT_HOUR = 9
REPORT_MINUTE = 0
REPORT_ACTIONS = ("skip", "pause", "swap")

# Decision O3: safe cancellation behavior relative to that box's cutoff.
CANCEL_BEFORE_CUTOFF_STOPS_CURRENT_BOX = True
CANCEL_AFTER_CUTOFF_STARTS_NEXT_BOX = True
CANCELLATION_REFUND_ALREADY_PAID = False

# Decision O4: rejected approval does not move money and leaves ticket pending.
REJECTED_APPROVAL_MOVES_MONEY = False
REJECTED_APPROVAL_STATUS = "pending"

# Decision U8/U9: allergens declared in the account may never be included in a swap.
NEVER_SWAP_DECLARED_ALLERGEN = True

# Decision U23: these operations require review and must not be represented as silent.
REVIEW_ACTIONS = ("subscription_skip", "subscription_pause", "subscription_swap", "subscription_cancel", "payments_issue_credit")

# Unresolved facts are intentionally absent: there is no pause duration, no
# default end week, and no per-meal price. Never substitute a guessed value.
