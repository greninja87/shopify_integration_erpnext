"""
payment_entry.py — Create ERPNext Payment Entry from a Shopify order.

Trigger:
    Called from sales_order.py after the SO has been submitted, when
    Shopify Settings → Payment Entry → Enable Payment Entry Creation is on
    and the order's financial_status is 'paid' or 'partially_paid'.

Key Shopify payload fields we rely on:
    total_price               — the total amount owed for the order
    total_outstanding         — amount still unpaid (0 when fully paid)
    payment_gateway_names[]   — e.g. ["Cashfree Payments"], ["manual"]
    gateway                   — deprecated singular fallback
    processed_at / created_at — used as the Payment Entry reference_date

Amount paid = total_price − total_outstanding.

Gateway matching (first match wins):
  1. Tag Contains (higher priority): case-insensitive substring match of a row's
     tag_contains value against the order's 'tags' field. Needed because many
     Indian merchants' Cashfree / Razorpay / PayU integrations show
     payment_gateway_names == ["manual"] but tag the order "CASHFREE - UPI" etc.
  2. Shopify Gateway: case-insensitive exact match against payment_gateway_names[0].
  3. Fallback: default Mode of Payment + Bank Account from Shopify Settings.

After the PE is inserted (and optionally submitted), the payment gateway's own
transaction id is captured onto custom_gateway_reference — see
gateway_reference.py.  That is a separate concern with its own failure
containment: it can never affect the PE, and it no-ops entirely when the store
has no Shopify Admin API token configured.

Failures here NEVER block SO creation — the caller wraps this in try/except.
"""

import difflib

import frappe
from frappe.utils import flt, nowdate, getdate
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

_SIMILARITY_THRESHOLD = 0.6  # minimum ratio for fuzzy gateway name match


# ── Public entry point ─────────────────────────────────────────────────────────

def create_payment_entry_from_shopify(so, order: dict, settings, amount_paid=None,
                                      target=None, gateway_txn=None) -> str:
    """
    :param so:          Submitted ERPNext Sales Order document
    :param order:       Shopify order payload (dict)
    :param settings:    Shopify Settings document
    :param amount_paid: Override for the amount this PE collects.  Used by the
                        balance-payment flow (balance_payment.py), where Shopify's
                        cumulative paid total minus what earlier PEs already
                        allocated is the only part still to record.
    :param target:      Document the payment is allocated against — the Sales
                        Invoice when one already exists.  Defaults to `so`.
    :param gateway_txn: The Shopify transaction that funded THIS payment (balance
                        flow).  Its gateway — not the order's first one — picks
                        the account, and its timestamp dates the entry.
    :return:            Payment Entry name, or "" if nothing was created
    """
    # 1. Amount paid (paisa-exact, derived from Shopify totals)
    if amount_paid is None:
        amount_paid = _get_amount_paid(order)
    if amount_paid <= 0:
        return ""

    # Guard: skip PE creation if the SO is already fully settled (another PE
    # was submitted and linked to this SO, advancing advance_paid to grand_total).
    # Does NOT cap amount_paid — Shopify's total_price is the source of truth.
    #
    # When `target` is a Sales Invoice (balance-payment flow, invoice already
    # raised) the payment is allocated against it, so its own outstanding_amount
    # is the headroom.
    target = target or so
    if target.doctype == "Sales Invoice":
        so_outstanding = flt(target.outstanding_amount)
    else:
        so_total = flt(so.get("rounded_total")) or flt(so.grand_total)
        so_outstanding = so_total - flt(so.advance_paid or 0)
    if so_outstanding <= 0:
        return ""

    # 2. Resolve gateway → Mode of Payment + Bank Account
    if gateway_txn:
        from shopify_integration.utils.gateway_reference import extract_gateway_name
        mode_of_payment, bank_account, gateway = _resolve_gateway_for_transaction(
            extract_gateway_name(gateway_txn, order), settings)
    else:
        mode_of_payment, bank_account, gateway = _resolve_gateway_mapping(order, settings)

    # Bank account is mandatory — MOP is optional.
    if not bank_account:
        frappe.log_error(
            f"Shopify Payment Entry skipped for {so.name}: "
            f"no Bank / Cash Account configured for gateway '{gateway}'. "
            f"Add a row in Shopify Settings → Payment Entry → Gateway Mapping, "
            f"or set the Default Bank / Cash Account.",
            "Shopify: Payment Entry Skipped (No Account)"
        )
        return ""

    # Safety guard — refuse group accounts and non-Bank/Cash account types.
    # A Payment Entry posted to a group account is a disaster to reverse.
    acc = frappe.db.get_value(
        "Account",
        bank_account,
        ["is_group", "account_type", "disabled"],
        as_dict=True,
    )
    if not acc:
        frappe.log_error(
            f"Shopify Payment Entry skipped for {so.name}: "
            f"configured Bank / Cash Account '{bank_account}' does not exist. "
            f"Fix Shopify Settings → Payment Entry mapping for gateway '{gateway}'.",
            "Shopify: Payment Entry Skipped (Invalid Account)"
        )
        return ""
    if acc.is_group:
        frappe.log_error(
            f"Shopify Payment Entry skipped for {so.name}: "
            f"'{bank_account}' is a GROUP account (gateway '{gateway}'). "
            f"Group accounts cannot receive payments. Pick a leaf Bank / Cash account "
            f"in Shopify Settings → Payment Entry → Gateway Mapping.",
            "Shopify: Payment Entry Skipped (Group Account)"
        )
        return ""
    if acc.disabled:
        frappe.log_error(
            f"Shopify Payment Entry skipped for {so.name}: "
            f"'{bank_account}' is disabled (gateway '{gateway}').",
            "Shopify: Payment Entry Skipped (Disabled Account)"
        )
        return ""
    if (acc.account_type or "") not in ("Bank", "Cash"):
        frappe.log_error(
            f"Shopify Payment Entry skipped for {so.name}: "
            f"'{bank_account}' has account_type '{acc.account_type or 'blank'}' — "
            f"must be Bank or Cash (gateway '{gateway}').",
            "Shopify: Payment Entry Skipped (Wrong Account Type)"
        )
        return ""

    # 3. Build base PE via ERPNext helper (handles party, party_account, etc.)
    #
    #    IMPORTANT: we do NOT pass party_amount so that ERPNext uses
    #    rounded_total (not grand_total) for reference allocation — exactly
    #    what happens when a user clicks "Create > Payment" from the SO form.
    #    Passing party_amount forces ERPNext to skip the rounded_total lookup
    #    (set_grand_total_and_outstanding_amount line 3279-3280) which can
    #    produce a ₹0.01 mismatch when GST split rounding creates a gap
    #    between grand_total and rounded_total.
    #
    #    get_payment_entry() internally calls get_balance_on() which resolves
    #    permissions from frappe.session.user — the global frappe.flags.ignore_permissions
    #    flag is NOT checked on that code path.  In a webhook context the session
    #    user is "Guest", causing a PermissionError on the bank Account read.
    #
    #    Safe fix: swap frappe.session.user to "Administrator" for the duration of
    #    this call.  frappe.session is a plain thread-local Python object — assigning
    #    .user has zero Redis / session side effects.  We restore in a finally block.
    _prev_session_user = frappe.session.user
    try:
        if frappe.session.user in ("Guest", None, ""):
            frappe.session.user = "Administrator"
        pe = get_payment_entry(
            dt=target.doctype,
            dn=target.name,
            bank_account=bank_account,
        )
    finally:
        frappe.session.user = _prev_session_user

    # 4. Override paid-to + mode of payment + reference from Shopify data
    if mode_of_payment:
        pe.mode_of_payment = mode_of_payment
    pe.paid_to         = bank_account

    # ── Trim instalment rows from get_payment_entry() to match amount_paid ─────
    #
    # get_payment_entry() creates one reference row per payment-schedule
    # instalment, and each row carries the correct `payment_term` field.
    # That field is mandatory when the SO has
    # allocate_payment_based_on_payment_terms enabled — so we must NOT replace
    # the rows with a hand-built row (which would lack payment_term).
    #
    # Instead we keep the rows ERPNext produced and walk through them in order,
    # consuming `allocated` rupees until the payment is fully accounted for:
    #   • rows whose instalment fits within remaining → kept as-is
    #   • the first row that exceeds remaining → trimmed to remaining, kept
    #   • any rows after that → dropped (not yet paid)
    #
    # This ensures:
    #   total_allocated = paid_amount → difference_amount = 0  (submit passes)
    #   payment_term is present on every kept row              (validation passes)
    #   SO is referenced                                       (advance_paid updated)
    #   SI finds this PE via the SO-reference lookup in get_advance_payment_entries

    # Shopify collected more than the SO is worth → the excess becomes an
    # unallocated advance on this PE (by design, see the note below).  That is
    # never allowed to be silent: log it so it is visible even when this PE is
    # created outside the normal webhook flow.
    # sales_order._check_total_and_payment_mismatch() also emails the admin.
    shortfall = round(flt(amount_paid) - flt(so_outstanding), 2)
    if shortfall > 0.05:
        frappe.log_error(
            "\n".join([
                f"Shopify order {order.get('name')} collected "
                f"{flt(amount_paid):.2f} but Sales Order {so.name} has only "
                f"{flt(so_outstanding):.2f} outstanding "
                f"(grand_total {flt(so.grand_total):.2f}).",
                "",
                f"{shortfall:.2f} will sit as an UNALLOCATED advance on the "
                f"Payment Entry rather than against this order.",
                "",
                "Root cause is almost always a Sales Order total that does not "
                "match Shopify's total_price. Check whether this item was "
                "supposed to be taxable in Shopify.",
            ]),
            "Shopify: Payment Exceeds Sales Order Total",
        )

    # We only allocate up to what's outstanding on the SO for the reference rows.
    remaining  = min(flt(amount_paid), flt(so_outstanding))
    kept_refs  = []
    for ref in (pe.get("references") or []):
        if remaining <= 0:
            break
        row_amt = flt(ref.allocated_amount)
        if row_amt <= remaining:
            remaining -= row_amt
            kept_refs.append(ref)
        else:
            ref.allocated_amount = remaining
            remaining = 0
            kept_refs.append(ref)

    pe.set("references", kept_refs)
    pe.set("deductions", [])    # clear any write-off / bridge rows ERPNext injected

    # ── Set paid_amount from Shopify (source of truth) ──────────────────────
    #
    # Shopify's amount_paid (total_price − total_outstanding) is the real
    # amount collected from the customer.  The PE must reflect that, not the
    # SO total — so the PE stays Shopify-dependent, not SO-dependent.
    #
    # Since we no longer pass party_amount, ERPNext's get_payment_entry()
    # builds references from rounded_total — which should match amount_paid
    # for a fully-paid order.  The trimming above already caps allocation at
    # min(amount_paid, so_outstanding), so total_allocated ≤ paid_amount.
    #
    # Sub-paisa safety net: if float drift causes total_allocated to differ
    # from amount_paid by ≤ ₹0.01 (one paisa), align paid_amount to
    # total_allocated so that difference_amount = 0 and submission passes.
    # Gaps > ₹0.01 (genuine partial payments or ₹1 overages) are left
    # as-is — the excess becomes an unallocated advance on the PE.
    total_allocated = sum(flt(r.allocated_amount) for r in kept_refs)
    pe.paid_amount     = flt(amount_paid)
    pe.received_amount = flt(amount_paid)
    if 0 < abs(flt(amount_paid) - total_allocated) <= 0.01:
        pe.paid_amount     = total_allocated
        pe.received_amount = total_allocated

    pe.set_amounts()
    pe.difference_amount = 0

    pe.reference_no   = (order.get("name") or order.get("order_number") or str(order.get("id", "")))[:140]
    pe.reference_date = _txn_date(gateway_txn) or _get_order_date(order)
    if gateway_txn:
        posting = _payment_posting_date(gateway_txn, target)
        if posting:
            pe.posting_date = posting

    # Carry Shopify context forward in remarks for audit
    pe.remarks = (
        f"Shopify payment via {gateway or 'Shopify'} — order {pe.reference_no}. "
        f"Auto-created from webhook."
    )

    # 5. Apply cost center from Shopify Settings if configured
    if settings.get("cost_center"):
        pe.cost_center = settings.cost_center
        # deductions were cleared above; apply cost_center to any surviving rows
        for d in (pe.get("deductions") or []):
            d.cost_center = settings.cost_center

    # Make sure the PE lands in the same company as the SO
    pe.company = so.company

    # Apply store-specific naming series if configured
    if settings.get("pe_naming_series"):
        pe.naming_series = settings.pe_naming_series

    # 6. Insert + (optionally) submit
    #    pe.submit() calls check_permission() on the session user — same Guest
    #    problem as step 3.  Apply the session user swap here too.
    pe.flags.ignore_permissions = True
    _prev_session_user = frappe.session.user
    try:
        if frappe.session.user in ("Guest", None, ""):
            frappe.session.user = "Administrator"
        pe.insert()
        if settings.get("auto_submit_payment_entry"):
            pe.submit()
    finally:
        frappe.session.user = _prev_session_user

    frappe.db.commit()  # nosemgrep: frappe-manual-commit — runs in background job; PE must persist before SI creation

    # 7. Gateway payment reference (custom_gateway_reference)
    #
    #    The gateway's own transaction id (PayU txnid etc.) is not in the
    #    webhook payload — it lives on the Shopify order's TRANSACTION records
    #    and has to be pulled from the Admin API.  Doing it here rather than in
    #    sales_order.py is deliberate: the caller there treats any exception
    #    from this function as "Payment Entry failed" and emails the admin, so a
    #    reference lookup must never be able to escape past a PE that exists.
    #
    #    capture_for_order() is documented never to raise; the try/except is a
    #    second belt on top of that, including the import itself.
    #
    #    No-ops when the store has no Admin API access token configured.
    try:
        from shopify_integration.utils.gateway_reference import capture_for_order

        capture_for_order(pe.name, order, settings)
    except Exception:
        frappe.log_error(
            frappe.get_traceback(),
            f"Shopify: Gateway Reference Capture Failed — {pe.name}",
        )

    return pe.name


# ── Helpers ────────────────────────────────────────────────────────────────────

def _get_amount_paid(order: dict) -> float:
    """
    How much has been paid, per Shopify.

        amount_paid = total_price − total_outstanding

    Notes on Shopify fields:
      * total_outstanding is a top-level string (e.g. "0.00") in modern webhooks.
      * When financial_status == 'paid', total_outstanding is "0.00".
      * When financial_status == 'partially_paid', total_outstanding is the
        unpaid balance.
    """
    financial_status = (order.get("financial_status") or "").lower()
    total_price      = flt(order.get("total_price"))
    outstanding      = flt(order.get("total_outstanding"))

    # Primary path — read directly from Shopify's own fields.
    if total_price > 0:
        paid = round(total_price - outstanding, 2)
        if paid > 0:
            return paid

    # Fallback — total_price or total_outstanding missing/zero:
    # sum the successful capture/sale transactions from the payload
    if financial_status in ("paid", "partially_paid"):
        txns = order.get("transactions") or []
        paid = round(sum(
            flt(t.get("amount"))
            for t in txns
            if (t.get("kind") in ("sale", "capture")
                and (t.get("status") or "").lower() == "success")
        ), 2)
        if paid > 0:
            return paid

    return 0.0


def _resolve_gateway_for_transaction(txn_gateway: str, settings):
    """
    Mode of Payment + Bank Account for the gateway that actually took ONE payment.

    The balance of a part-paid order is often collected on a different portal
    from the deposit (Cashfree deposit, PayU balance) while the order's own
    payment_gateway_names still lists the first one first.  Matching on the
    transaction's gateway keeps each Payment Entry in the account that received
    its money.

    Matches by coarse gateway family ("Cards, UPI, NB by PayU India" and "PAYu"
    are both payu).  An unrecognised gateway returns an EMPTY account rather than
    a default: the caller then refuses to create the entry, which is better than
    posting real money to the wrong bank account.

    Returns (mode_of_payment, bank_account, gateway_name_seen).
    """
    from shopify_integration.utils.gateway_reference import _gateway_family

    family = _gateway_family(txn_gateway)
    if family:
        for row in settings.get("payment_gateway_mapping") or []:
            if family in (_gateway_family(row.get("shopify_gateway")),
                          _gateway_family(row.get("tag_contains"))):
                return (row.get("mode_of_payment") or "",
                        row.get("bank_account") or "",
                        txn_gateway)
    return ("", "", txn_gateway or "")


def _txn_date(txn):
    """Local calendar date (YYYY-MM-DD) in a Shopify transaction's timestamp."""
    created = ((txn or {}).get("created_at") or "").strip()
    return created[:10] if len(created) >= 10 else None


def _payment_posting_date(txn, target):
    """
    Posting date for a balance Payment Entry: the day the money arrived, but
    never earlier than the document it pays (a payment dated before its own
    order/invoice confuses the ledger).  None when the transaction carries no
    usable date — the caller then keeps ERPNext's default.
    """
    paid_on = _txn_date(txn)
    if not paid_on:
        return None
    floor = str(target.get("posting_date") or target.get("transaction_date") or "")[:10]
    return max(paid_on, floor) if floor else paid_on


def _resolve_gateway_mapping(order: dict, settings):
    """
    Walk the configured gateway mapping rows and match against the order's gateway.
    Falls back to settings.default_mode_of_payment / settings.default_bank_account.

    Matching runs in two passes — the first match wins:

      Pass 1 (higher priority) — Tag Contains match
        Some integrations (Cashfree, Razorpay, PayU via custom Shopify apps)
        register orders with payment_gateway_names == ["manual"] and put the
        actual gateway name in the order 'tags' field, e.g. "CASHFREE - UPI".
        For these merchants, tag-based matching is the only reliable signal.
        Case-insensitive substring match against order.tags.

      Pass 2 — Shopify Gateway exact match
        Case-insensitive exact match against payment_gateway_names[0]
        (with 'gateway' as a deprecated fallback).

      Pass 2.5 — Similarity-based gateway match (fallback when exact match fails)
        Uses difflib.SequenceMatcher (threshold 0.6) plus containment detection
        ("cashfree" ⊆ "cashfree payments").  Only reached when no tag OR exact
        gateway row matched — never modifies the tag-based logic.

      Fallback — settings.default_mode_of_payment / settings.default_bank_account.

    Returns (mode_of_payment, bank_account, gateway_name_seen).
    """
    gateway_names = order.get("payment_gateway_names") or []
    primary = gateway_names[0] if gateway_names else ""
    gateway = (primary or order.get("gateway") or "").strip()
    gateway_key = gateway.lower()

    tags_raw = order.get("tags") or ""
    tags_key = tags_raw.lower()

    rows = settings.get("payment_gateway_mapping") or []

    # ── Pass 1: tag-based matching (higher priority) ──────────────────────
    if tags_key:
        for row in rows:
            tag_needle = (row.get("tag_contains") or "").strip().lower()
            if tag_needle and tag_needle in tags_key:
                return (
                    row.get("mode_of_payment") or "",
                    row.get("bank_account") or "",
                    gateway or f"tag:{row.get('tag_contains')}",
                )

    # ── Pass 2: gateway-name exact match ──────────────────────────────────
    if gateway_key:
        for row in rows:
            row_gateway = (row.get("shopify_gateway") or "").strip().lower()
            if row_gateway and row_gateway == gateway_key:
                return (
                    row.get("mode_of_payment") or "",
                    row.get("bank_account") or "",
                    gateway,
                )

    # ── Pass 2.5: similarity-based fallback (tag AND exact both failed) ──────
    # Only runs when there was a gateway string to compare — never when
    # gateway_key is empty, so it cannot silently swallow unrelated orders.
    if gateway_key:
        best_ratio = 0.0
        best_row   = None
        for row in rows:
            row_gateway = (row.get("shopify_gateway") or "").strip().lower()
            if not row_gateway:
                continue
            ratio = _gateway_similarity(gateway_key, row_gateway)
            if ratio > best_ratio:
                best_ratio = ratio
                best_row   = row
        if best_row and best_ratio >= _SIMILARITY_THRESHOLD:
            return (
                best_row.get("mode_of_payment") or "",
                best_row.get("bank_account") or "",
                gateway,
            )

    # No explicit match — fall back to default
    return (
        settings.get("default_mode_of_payment") or "",
        settings.get("default_bank_account") or "",
        gateway,
    )



def _get_order_date(order: dict) -> str:
    """Pick a usable date for Payment Entry reference_date."""
    created_at = order.get("processed_at") or order.get("created_at") or ""
    if created_at:
        try:
            return getdate(created_at[:10]).strftime("%Y-%m-%d")
        except Exception:
            pass
    return nowdate()


def _gateway_similarity(a: str, b: str) -> float:
    """
    Similarity score [0, 1] between two lowercase gateway name strings.

    Containment shortcut: if either string is a substring of the other
    (e.g. "cashfree" ⊆ "cashfree payments") we return 0.9 so it comfortably
    clears the threshold without requiring a full sequence match.
    """
    if a in b or b in a:
        return 0.9
    return difflib.SequenceMatcher(None, a, b).ratio()
