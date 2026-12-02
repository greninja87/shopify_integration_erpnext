"""
test_balance_payment.py — a partially paid Shopify order whose balance is paid
later must (a) get a second Payment Entry for the DELTA only and (b) have its
Sales Order payment terms switched to the "paid" template.

Run WITHOUT a bench, from the app root:

    python -m unittest shopify_integration.tests.test_balance_payment -v
"""

import sys
import types
import unittest
from unittest import mock

from shopify_integration.tests import frappe_stub

frappe_stub.install()

import frappe  # noqa: E402

# erpnext is not installed here; payment_entry.py imports get_payment_entry at
# module level, so give it a stand-in before balance_payment pulls it in.
for _n in ("erpnext", "erpnext.accounts", "erpnext.accounts.doctype",
           "erpnext.accounts.doctype.payment_entry"):
    sys.modules.setdefault(_n, types.ModuleType(_n))
_pe_mod = types.ModuleType("erpnext.accounts.doctype.payment_entry.payment_entry")
_pe_mod.get_payment_entry = lambda *a, **k: None
sys.modules.setdefault(_pe_mod.__name__, _pe_mod)

from shopify_integration.tests.frappe_stub import FakeSettings  # noqa: E402
from shopify_integration.utils import balance_payment as bp  # noqa: E402


class FakeSO:
    def __init__(self, **kw):
        self.__dict__.update(dict(
            name="SO-0001", docstatus=1, grand_total=1000.0, rounded_total=1000.0,
            base_grand_total=1000.0, base_rounded_total=1000.0,
            advance_paid=400.0, transaction_date="2026-09-01",
            payment_terms_template="Partial Terms",
        ))
        self.__dict__.update(kw)

    def get(self, k, d=None):
        return self.__dict__.get(k, d)

    def reload(self):
        return self


def _settings(**over):
    s = FakeSettings()
    s._values.update({
        "payment_terms_paid": "Paid Terms",
        "payment_terms_partial": "Partial Terms",
        "enable_payment_entry": 1,
    })
    s._values.update(over)
    return s


def _order(status="paid", total="1000.00", outstanding="0.00"):
    return {"id": 99, "name": "#1042", "financial_status": status,
            "total_price": total, "total_outstanding": outstanding}


class BalanceDue(unittest.TestCase):
    def test_delta_is_cumulative_paid_minus_already_allocated(self):
        self.assertEqual(bp.balance_due(_order(), 400.0), 600.0)

    def test_nothing_due_when_fully_allocated(self):
        self.assertEqual(bp.balance_due(_order(), 1000.0), 0.0)

    def test_never_negative(self):
        self.assertEqual(bp.balance_due(_order(), 1200.0), 0.0)


class ProcessBalancePayment(unittest.TestCase):
    def setUp(self):
        frappe_stub.reset()
        self.so = FakeSO()
        patches = [
            mock.patch.object(bp, "_find_sales_order", return_value=self.so),
            mock.patch.object(bp, "_allocated_to_so", return_value=400.0),
            mock.patch.object(bp, "create_payment_entry_from_shopify",
                              return_value="ACC-PAY-1"),
            mock.patch.object(bp, "apply_paid_terms", return_value=True),
            mock.patch.object(bp, "_find_sales_invoice", return_value=None),
            mock.patch.object(bp, "_allocated_to_si", return_value=0.0),
        ]
        started = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        (self.find, self.alloc, self.create_pe, self.terms,
         self.find_si, self.alloc_si) = started

    def test_creates_delta_pe_then_switches_terms(self):
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "processed")
        self.assertEqual(r["payment_entry"], "ACC-PAY-1")
        self.assertEqual(self.create_pe.call_args.kwargs["amount_paid"], 600.0)
        self.terms.assert_called_once()

    def test_invoice_exists_pe_targets_invoice_and_both_get_paid_terms(self):
        si = FakeSO(name="SINV-1", doctype="Sales Invoice",
                    outstanding_amount=600.0)
        self.find_si.return_value = si
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "processed")
        self.assertEqual(r["sales_invoice"], "SINV-1")
        kw = self.create_pe.call_args.kwargs
        self.assertIs(kw["target"], si)
        self.assertEqual(kw["amount_paid"], 600.0)
        self.assertEqual(self.terms.call_count, 2)

    def test_live_shape_first_pe_on_invoice_is_not_double_counted(self):
        # Seen live (#7742): 8,000 collected, PE references the SI (not the SO),
        # SO.advance_paid is also 8,000.  Balance must be 32,000, not 24,000.
        self.so.advance_paid = 8000.0
        self.alloc.return_value = 0.0
        self.alloc_si.return_value = 8000.0
        self.find_si.return_value = FakeSO(
            name="NG2627-3637", doctype="Sales Invoice", outstanding_amount=32000.0)
        bp.process_balance_payment(
            _order(total="40000.00"), _settings())
        self.assertEqual(self.create_pe.call_args.kwargs["amount_paid"], 32000.0)

    def test_invoice_outstanding_caps_the_payment(self):
        self.find_si.return_value = FakeSO(
            name="SINV-1", doctype="Sales Invoice", outstanding_amount=250.0)
        bp.process_balance_payment(_order(), _settings())
        self.assertEqual(self.create_pe.call_args.kwargs["amount_paid"], 250.0)

    def test_invoice_already_settled_no_pe_but_terms_fixed(self):
        self.find_si.return_value = FakeSO(
            name="SINV-1", doctype="Sales Invoice", outstanding_amount=0.0)
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "processed")
        self.create_pe.assert_not_called()
        self.assertEqual(self.terms.call_count, 2)

    def test_no_invoice_pe_targets_sales_order(self):
        bp.process_balance_payment(_order(), _settings())
        self.assertIs(self.create_pe.call_args.kwargs["target"], self.so)

    def test_skips_when_order_not_fully_paid(self):
        r = bp.process_balance_payment(
            _order("partially_paid", outstanding="300"), _settings())
        self.assertEqual(r["status"], "skipped")
        self.create_pe.assert_not_called()
        self.terms.assert_not_called()

    def test_skips_when_no_sales_order(self):
        self.find.return_value = None
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "skipped")
        self.create_pe.assert_not_called()

    def test_skips_draft_sales_order(self):
        self.find.return_value = FakeSO(docstatus=0)
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "skipped")
        self.create_pe.assert_not_called()

    def test_replay_is_idempotent_no_second_pe(self):
        self.alloc.return_value = 1000.0
        self.find.return_value = FakeSO(payment_terms_template="Paid Terms")
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "skipped")
        self.create_pe.assert_not_called()

    def test_terms_still_fixed_if_pe_exists_but_terms_stale(self):
        # crash between PE and terms update: the retry must finish the job
        self.alloc.return_value = 1000.0
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "processed")
        self.create_pe.assert_not_called()
        self.terms.assert_called_once()

    def test_pe_disabled_does_nothing(self):
        r = bp.process_balance_payment(_order(), _settings(enable_payment_entry=0))
        self.assertEqual(r["status"], "skipped")
        self.create_pe.assert_not_called()
        self.terms.assert_not_called()

    def test_pe_failure_does_not_switch_terms(self):
        self.create_pe.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            bp.process_balance_payment(_order(), _settings())
        self.terms.assert_not_called()

    def test_pe_skipped_returns_empty_does_not_switch_terms(self):
        self.create_pe.return_value = ""
        r = bp.process_balance_payment(_order(), _settings())
        self.assertEqual(r["status"], "skipped")
        self.terms.assert_not_called()


class ApplyPaidTerms(unittest.TestCase):
    def setUp(self):
        frappe_stub.reset()
        mod = types.ModuleType("erpnext.controllers.accounts_controller")
        mod.get_payment_terms = (
            lambda template, posting_date=None, grand_total=None,
            base_grand_total=None, **k: [
                {"payment_term": "Immediate", "invoice_portion": 100,
                 "payment_amount": grand_total,
                 "base_payment_amount": base_grand_total,
                 "due_date": posting_date}
            ]
        )
        for n in ("erpnext", "erpnext.controllers"):
            sys.modules.setdefault(n, types.ModuleType(n))
        sys.modules["erpnext.controllers.accounts_controller"] = mod
        self.addCleanup(sys.modules.pop,
                        "erpnext.controllers.accounts_controller", None)
        frappe_stub.set_doc("Sales Order", "SO-0001",
                            {"payment_terms_template": "Partial Terms"})

    def test_rewrites_template_and_schedule_without_permission_checks(self):
        so = FakeSO(advance_paid=1000.0)
        self.assertTrue(bp.apply_paid_terms(so, _settings()))
        self.assertIn(
            ("Payment Schedule",
             {"parent": "SO-0001", "parenttype": "Sales Order"}),
            frappe_stub.DELETES)
        self.assertEqual(
            frappe_stub.get_doc_values("Sales Order", "SO-0001")
            ["payment_terms_template"], "Paid Terms")
        row = frappe_stub.INSERTS[-1]
        self.assertEqual(row["doctype"], "Payment Schedule")
        self.assertEqual(row["parent"], "SO-0001")
        self.assertEqual(row["parentfield"], "payment_schedule")
        self.assertEqual(row["payment_amount"], 1000.0)

    def test_invoice_schedule_rebuilt_on_sales_invoice(self):
        si = FakeSO(name="SINV-1", doctype="Sales Invoice",
                    posting_date="2026-09-02", outstanding_amount=0.0,
                    payment_terms_template="Partial Terms")
        frappe_stub.set_doc("Sales Invoice", "SINV-1",
                            {"payment_terms_template": "Partial Terms"})
        self.assertTrue(bp.apply_paid_terms(si, _settings()))
        self.assertIn(("Payment Schedule",
                       {"parent": "SINV-1", "parenttype": "Sales Invoice"}),
                      frappe_stub.DELETES)
        row = frappe_stub.INSERTS[-1]
        self.assertEqual(row["parenttype"], "Sales Invoice")
        self.assertEqual(
            frappe_stub.get_doc_values("Sales Invoice", "SINV-1")
            ["payment_terms_template"], "Paid Terms")

    def test_noop_when_already_on_paid_terms(self):
        so = FakeSO(payment_terms_template="Paid Terms")
        self.assertFalse(bp.apply_paid_terms(so, _settings()))
        self.assertEqual(frappe_stub.DELETES, [])

    def test_noop_when_no_paid_template_configured(self):
        self.assertFalse(
            bp.apply_paid_terms(FakeSO(), _settings(payment_terms_paid="")))
        self.assertEqual(frappe_stub.DELETES, [])


if __name__ == "__main__":
    unittest.main()


class RetryOrderRoutesBalanceTopics(unittest.TestCase):
    """The Retry Order button on an orders/paid log must run the balance flow,
    not replay Sales Order creation (which would just report 'duplicate')."""

    def setUp(self):
        frappe_stub.reset()
        from shopify_integration.shopify_integration.doctype.shopify_log import (
            shopify_log as sl,
        )
        self.sl = sl
        settings_mod = types.ModuleType(
            "shopify_integration.shopify_integration.doctype.shopify_settings.shopify_settings")
        settings_mod.get_settings_for_store = lambda domain: _settings()
        patched = mock.patch.dict(sys.modules, {settings_mod.__name__: settings_mod})
        patched.start()
        self.addCleanup(patched.stop)

        import json
        self.order = _order()
        frappe_stub.set_doc("Shopify Log", "LOG-1", {
            "name": "LOG-1", "topic": "orders/paid", "status": "Skipped",
            "shop_domain": "notdrones.myshopify.com", "shopify_order_id": "99",
            "erpnext_sales_order": "", "payload": json.dumps(self.order),
            "corrected_payload": "",
        })
        self.get_doc = mock.patch.object(
            frappe, "get_doc",
            side_effect=lambda dt, n=None, **k: types.SimpleNamespace(
                **frappe_stub.get_doc_values(dt, n),
                get=lambda key, d=None: frappe_stub.get_doc_values(dt, n).get(key, d)),
        )
        self.get_doc.start()
        self.addCleanup(self.get_doc.stop)

    def test_balance_topic_runs_balance_flow_and_marks_log_processed(self):
        with mock.patch.object(bp, "process_balance_payment", return_value={
                "status": "processed", "sales_order": "SO-0001",
                "sales_invoice": "SINV-1", "payment_entry": "ACC-PAY-9",
                "terms_changed": True}) as run, \
             mock.patch.object(bp, "create_payment_entry_from_shopify") as pe:
            r = self.sl.retry_order("LOG-1")
        run.assert_called_once()
        self.assertEqual(r["status"], "balance_processed")
        self.assertEqual(r["payment_entry"], "ACC-PAY-9")
        log = frappe_stub.get_doc_values("Shopify Log", "LOG-1")
        self.assertEqual(log["status"], "Processed")
        self.assertEqual(log["erpnext_sales_order"], "SO-0001")

    def test_balance_skip_is_recorded_not_raised(self):
        with mock.patch.object(bp, "process_balance_payment", return_value={
                "status": "skipped", "reason": "nothing to do"}):
            r = self.sl.retry_order("LOG-1")
        self.assertEqual(r["status"], "balance_skipped")
        log = frappe_stub.get_doc_values("Shopify Log", "LOG-1")
        self.assertEqual(log["status"], "Skipped")
        self.assertIn("nothing to do", log["error_message"])

    def test_balance_failure_marks_log_failed_and_raises(self):
        with mock.patch.object(bp, "process_balance_payment",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(frappe.ValidationError):
                self.sl.retry_order("LOG-1")
        self.assertEqual(
            frappe_stub.get_doc_values("Shopify Log", "LOG-1")["status"], "Failed")
