"""
balance_payment.py — handle the balance of a partially paid Shopify order.

Scenario: the customer places an order with a partial payment, the Sales Order
is created with the "partially paid" payment terms and one Payment Entry for the
part collected.  Later the customer pays the rest.  Shopify fires orders/paid
(and orders/updated) with financial_status == "paid".  This module then:

  1. creates a second Payment Entry for the DELTA only
       delta = Shopify cumulative paid (total_price - total_outstanding)
               - what Payment Entries already allocate to the Sales Order
  2. switches the Sales Order to the "paid" payment terms template.

Payment terms on a submitted Sales Order are read-only, so step 2 writes the
template and rebuilds the Payment Schedule directly (frappe.db / db_insert)
instead of going through save(); amounts are unchanged, only the terms are.

Idempotent: a replayed webhook finds nothing left to collect and terms already
switched, and does nothing.  If a previous run created the PE but died before
switching terms, the replay finishes the terms only.
"""

import frappe
from frappe.utils import flt

from shopify_integration.utils.payment_entry import (
    _get_amount_paid,
    create_payment_entry_from_shopify,
)

_PAISA = 0.01


def balance_due(order: dict, allocated: float) -> float:
    """Amount Shopify has collected that no Payment Entry covers yet."""
    return max(round(_get_amount_paid(order) - flt(allocated), 2), 0.0)


def process_balance_payment(order: dict, settings) -> dict:
    """
    :return: {"status": "processed"|"skipped", "reason"?, "sales_order"?,
              "payment_entry"?, "terms_changed"?}
    """
    if not settings.get("enable_payment_entry"):
        return _skip("Payment Entry creation is disabled in Shopify Settings")
    if (order.get("financial_status") or "").lower() != "paid":
        return _skip("order is not fully paid")

    so = _find_sales_order(str(order.get("id", "")))
    if not so:
        return _skip("no Sales Order for this Shopify order")
    if so.docstatus != 1:
        return _skip(f"Sales Order {so.name} is not submitted")

    # If the invoice is already raised the balance is allocated against it
    # (the Sales Order is then only a terms-and-history carrier).
    si = _find_sales_invoice(so.name)

    paid_template = settings.get("payment_terms_paid") or ""
    # Once an invoice exists ERPNext re-points the first payment's reference from
    # the SO to the SI, while the SO's advance_paid still counts it — so the two
    # sources overlap and must be compared with max(), never added.
    allocated = _allocated_to_so(so.name) + (_allocated_to_si(si.name) if si else 0.0)
    allocated = max(allocated, flt(so.get("advance_paid")))
    due = balance_due(order, allocated)
    if si:
        # Never allocate more than the invoice can still take.
        due = min(due, flt(si.get("outstanding_amount")))

    docs = [so] + ([si] if si else [])
    terms_current = (not paid_template) or all(
        d.get("payment_terms_template") == paid_template for d in docs
    )

    if due <= _PAISA and terms_current:
        return _skip(f"nothing to do for {so.name}: balance already recorded, terms already paid")

    pe_name = ""
    if due > _PAISA:
        pe_name = create_payment_entry_from_shopify(
            so, order, settings, amount_paid=due, target=si or so,
        )
        if not pe_name:
            return _skip(f"Payment Entry for {so.name} was not created (see Error Log)")
        for d in docs:
            d.reload()

    terms_changed = False
    for d in docs:
        terms_changed = apply_paid_terms(d, settings) or terms_changed
    return {
        "status": "processed",
        "sales_order": so.name,
        "sales_invoice": si.name if si else "",
        "payment_entry": pe_name,
        "terms_changed": terms_changed,
    }


def apply_paid_terms(so, settings) -> bool:
    """
    Point a submitted Sales Order (or Sales Invoice) at the "paid" payment terms
    template and rebuild its Payment Schedule.  Bypasses the submitted-doc
    read-only rule.  The doctype is taken from the document itself.

    :return: True if anything was changed.
    """
    template = settings.get("payment_terms_paid") or ""
    if not template or so.get("payment_terms_template") == template:
        return False

    from erpnext.controllers.accounts_controller import get_payment_terms

    doctype = so.get("doctype") or "Sales Order"
    is_invoice = doctype == "Sales Invoice"
    total = flt(so.get("rounded_total")) or flt(so.grand_total)
    base_total = flt(so.get("base_rounded_total")) or flt(so.get("base_grand_total"))
    terms = get_payment_terms(
        template,
        posting_date=so.get("posting_date" if is_invoice else "transaction_date"),
        grand_total=total,
        base_grand_total=base_total,
    )

    frappe.db.delete("Payment Schedule", {"parent": so.name, "parenttype": doctype})

    # Whatever has been collected is spread over the new rows in order, so the
    # schedule agrees with advance_paid instead of showing everything unpaid.
    if is_invoice:
        remaining_paid = max(total - flt(so.get("outstanding_amount")), 0.0)
    else:
        remaining_paid = flt(so.get("advance_paid"))
    has_paid_fields = frappe.get_meta("Payment Schedule").has_field("paid_amount")
    for idx, term in enumerate(terms, start=1):
        row = {
            "doctype": "Payment Schedule",
            "parent": so.name,
            "parenttype": doctype,
            "parentfield": "payment_schedule",
            "idx": idx,
            **term,
        }
        if has_paid_fields:
            amount = flt(term.get("payment_amount"))
            paid = min(amount, remaining_paid)
            remaining_paid -= paid
            row["paid_amount"] = paid
            row["outstanding"] = round(amount - paid, 2)
        frappe.get_doc(row).db_insert()

    frappe.db.set_value(
        doctype, so.name, "payment_terms_template", template,
        update_modified=False,
    )
    return True


def run_balance_payment_job(log_name: str, order: dict, shop_domain: str):
    """Background-job entry point enqueued by the webhook."""
    from shopify_integration.shopify_integration.doctype.shopify_settings.shopify_settings import (
        get_settings_for_store,
    )
    from shopify_integration.utils.webhook import update_log_status

    order_id = str(order.get("id", ""))
    try:
        settings = get_settings_for_store(shop_domain)
        if not settings:
            update_log_status(log_name, order_id, "Skipped",
                              error="Store not configured or sync disabled")
            return
        result = process_balance_payment(order, settings)
        if result["status"] == "processed":
            update_log_status(
                log_name, order_id, "Processed", so_name=result["sales_order"],
                error=f"Balance payment: PE {result['payment_entry'] or '-'}, "
                      f"terms changed: {result['terms_changed']}",
            )
        else:
            update_log_status(log_name, order_id, "Skipped", error=result["reason"])
        frappe.db.commit()  # nosemgrep: frappe-manual-commit — background job; persist log + PE
    except Exception:
        tb = frappe.get_traceback()
        frappe.db.rollback()
        frappe.log_error(tb, f"Shopify: Balance Payment Failed — order {order_id}")
        update_log_status(log_name, order_id, "Failed", error=tb[-1500:])
        frappe.db.commit()  # nosemgrep: frappe-manual-commit — record the failure


def _skip(reason: str) -> dict:
    return {"status": "skipped", "reason": reason}


def _find_sales_order(shopify_order_id: str):
    if not shopify_order_id:
        return None
    name = frappe.db.get_value(
        "Sales Order",
        {"shopify_order_id": shopify_order_id, "docstatus": ["!=", 2]},
        "name",
    )
    return frappe.get_doc("Sales Order", name) if name else None


def _find_sales_invoice(so_name: str):
    """The live Sales Invoice raised from this Sales Order, if any."""
    rows = frappe.db.sql(
        """
        SELECT si.name
        FROM `tabSales Invoice` si
        JOIN `tabSales Invoice Item` sii ON sii.parent = si.name
        WHERE sii.sales_order = %s AND si.docstatus = 1
        GROUP BY si.name
        ORDER BY si.creation DESC
        LIMIT 1
        """,
        (so_name,),
    )
    return frappe.get_doc("Sales Invoice", rows[0][0]) if rows else None


def _allocated_to_si(si_name: str) -> float:
    """Total allocated straight to the invoice by live Payment Entries."""
    rows = frappe.db.sql(
        """
        SELECT COALESCE(SUM(per.allocated_amount), 0)
        FROM `tabPayment Entry Reference` per
        JOIN `tabPayment Entry` pe ON pe.name = per.parent
        WHERE per.reference_doctype = 'Sales Invoice'
          AND per.reference_name = %s
          AND pe.docstatus < 2
        """,
        (si_name,),
    )
    return flt(rows[0][0]) if rows else 0.0


def _allocated_to_so(so_name: str) -> float:
    """Total allocated to the SO by live (draft or submitted) Payment Entries."""
    rows = frappe.db.sql(
        """
        SELECT COALESCE(SUM(per.allocated_amount), 0)
        FROM `tabPayment Entry Reference` per
        JOIN `tabPayment Entry` pe ON pe.name = per.parent
        WHERE per.reference_doctype = 'Sales Order'
          AND per.reference_name = %s
          AND pe.docstatus < 2
        """,
        (so_name,),
    )
    return flt(rows[0][0]) if rows else 0.0
