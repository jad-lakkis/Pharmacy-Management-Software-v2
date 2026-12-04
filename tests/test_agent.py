"""Tests for the AI assistant. Like the ai-agent repo's tests, none of them call the AI service:
the tools are plain code over the demo data, and a fake client plays the model's part.

    python -m unittest discover -v
"""

import json
import os
import sys
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from pharmacy.agent import TOOLS, available_tools, run_agent, run_tool, tool_declarations
from pharmacy.agent import agent as agent_module
from pharmacy.agent import config
from pharmacy.agent.tools import PEOPLE_DO_ON_SCREENS
from pharmacy.api import Api
from pharmacy.clock import FixedClock
from pharmacy.repositories import Repositories
from pharmacy.seed import DEMO_ACCOUNTS, seed
from pharmacy.services import PharmacyApp

NOW = datetime(2026, 11, 10, 12, tzinfo=timezone.utc)


def changes(**details):
    """update_product's changes argument: one {"detail", "value"} pair per detail."""
    return [{"detail": k, "value": v} for k, v in details.items()]


# --------------------------------------------------------------------------
# A stand-in for the OpenAI client
# --------------------------------------------------------------------------

def text_reply(text, response_id="resp_text"):
    return SimpleNamespace(id=response_id, status="completed", output_text=text,
                           output=[SimpleNamespace(type="message")])


def tool_reply(*calls, response_id="resp_tools"):
    """calls: (tool name, arguments dict) pairs, asked for in one step."""
    items = [SimpleNamespace(type="function_call", name=name, arguments=json.dumps(args), call_id=f"call_{i}")
             for i, (name, args) in enumerate(calls)]
    return SimpleNamespace(id=response_id, status="completed", output_text="", output=items)


class FakeClient:
    """``client.responses.create(...)`` hands back scripted replies and remembers every request."""

    def __init__(self, *script, before=None):
        self.script = list(script)
        self.requests = []
        self.before = before
        self.responses = self

    def create(self, **kwargs):
        self.requests.append(kwargs)
        if self.before:
            self.before(kwargs)
        item = self.script.pop(0)
        return item(kwargs) if callable(item) else item


_SEEDED = None


def seeded_repositories():
    """A fresh in-memory database holding the demo data. The demo data is built once and copied,
    because seeding replays 40 days of activity and would otherwise dominate the test time."""
    global _SEEDED
    if _SEEDED is None:
        source = Repositories.in_memory()
        seed(source, NOW)
        _SEEDED = [store.snapshot() for store in source.transaction()._memory_stores]
    repos = Repositories.in_memory()
    for store, snapshot in zip(repos.transaction()._memory_stores, _SEEDED):
        store.restore(snapshot)
    return repos


class DemoCase(unittest.TestCase):
    """A fresh in-memory pharmacy with the demo data for every test."""

    def setUp(self):
        self.repos = seeded_repositories()
        self.clock = FixedClock(NOW)
        self.app = PharmacyApp(self.repos, self.clock)

    @property
    def users(self):
        """Users are read again on every access, as the API does on every request,
        so a test sees permission or account changes made after setUp."""
        return {name: self.repos.users.by_username(name) for name in DEMO_ACCOUNTS}

    def tool_names(self, username):
        return {t.name for t in available_tools(self.app, self.users[username])}

    def call(self, username, tool, /, **arguments):
        return run_tool(self.app, self.users[username], tool, arguments)

    def audit_actions(self, action):
        return [e for e in self.repos.audit.list() if e.action == action]

    def product(self, name):
        return next(p for p in self.repos.products.list() if p.name == name)

    def api_get(self, username, path):
        """Read through the same API the screens use."""
        api = Api(self.app)
        _, login = api.handle("POST", "/api/login", body={"username": username, "password": DEMO_ACCOUNTS[username][0]})
        return api.handle("GET", path, token=login["token"])


# --------------------------------------------------------------------------
# Who gets which tools
# --------------------------------------------------------------------------

class AccessTests(DemoCase):
    def test_pharmacist_gets_clinical_tools_but_no_money_tools(self):
        names = self.tool_names("leila")
        self.assertTrue({"patient_clinical_profile", "verification_queue", "list_clinical_alerts"} <= names)
        self.assertFalse(names & {"payable_orders", "sales_report", "draft_purchase_order", "reorder_suggestions"})

    def test_cashier_gets_payment_tools_and_nothing_clinical(self):
        names = self.tool_names("cashier")
        self.assertIn("payable_orders", names)
        self.assertFalse(names & {"patient_clinical_profile", "search_patients", "verification_queue",
                                  "check_stock", "reorder_suggestions", "add_product", "add_stock",
                                  "remove_stock", "add_patient", "set_supplier_price"})

    def test_write_tools_follow_the_screens_each_role_has(self):
        writes = {name for name, tool in TOOLS.items() if tool.writes}
        expected = {
            "owner": {"add_product", "update_product", "add_stock", "remove_stock", "draft_purchase_order",
                      "add_supplier", "set_supplier_price"},
            "leila": {"update_product", "add_patient", "update_patient"},
            "karim": {"update_product", "receive_stock", "add_stock", "remove_stock", "add_patient", "update_patient"},
            "cashier": {"update_product"},  # staff may fill in empty product details, as on the screens
            "maya": {"request_refill", "cancel_refill"},
        }
        expected["manager"] = expected["owner"]
        for username, tools in expected.items():
            self.assertEqual(self.tool_names(username) & writes, tools, username)

    def test_manager_and_owner_get_purchasing_but_not_patient_records(self):
        for username in ("manager", "owner"):
            names = self.tool_names(username)
            self.assertTrue({"reorder_suggestions", "draft_purchase_order", "sales_report"} <= names, username)
            self.assertFalse(names & {"patient_clinical_profile", "search_patients", "list_prescriptions"}, username)

    def test_patient_gets_only_their_own_tools(self):
        self.assertEqual(
            self.tool_names("maya"),
            {"what_can_i_do", "my_refillable_prescriptions", "my_refill_requests", "track_my_orders",
             "request_refill", "cancel_refill"})

    def test_a_revoked_permission_removes_the_tool(self):
        before = self.tool_names("leila")
        self.assertIn("patient_clinical_profile", before)
        self.app.access.revoke_permission(self.users["owner"], self.users["leila"].id, "patients.clinical_read")
        self.assertNotIn("patient_clinical_profile", self.tool_names("leila"))

    def test_a_deactivated_user_gets_nothing(self):
        self.app.access.deactivate_user(self.users["owner"], self.users["leila"].id)
        self.assertEqual(self.tool_names("leila"), set())

    def test_declarations_only_list_the_users_tools(self):
        declared = {d["name"] for d in tool_declarations(self.app, self.users["cashier"])}
        self.assertEqual(declared, self.tool_names("cashier"))

    def test_calling_a_tool_the_user_does_not_have_is_refused_and_does_nothing(self):
        result = self.call("cashier", "patient_clinical_profile", patient="Omar Khoury")
        self.assertIn("not available", result["error"])
        self.assertEqual(self.audit_actions("CLINICAL_PROFILE_VIEWED"), [])

    def test_a_patient_cannot_use_staff_tools(self):
        attempts = {"check_stock": {"name": "x"}, "search_patients": {"query": "x"}, "payable_orders": {},
                    "sales_report": {}, "draft_purchase_order": {}, "product_info": {"name": "x"},
                    "receive_stock": {"name": "x", "lot_number": "A", "expiry_date": "2030-01-01", "quantity": 1},
                    "update_product": {"name": "warfarin", "changes": changes(selling_price="0")},
                    "add_product": {"name": "x", "active_ingredients": ["x"], "strength": "1 mg", "selling_price": "1",
                                    "requires_prescription": True},
                    "remove_stock": {"name": "warfarin", "quantity": 1, "reason": "x"},
                    "add_patient": {"first_name": "A", "last_name": "B", "date_of_birth": "2000-01-01"}}
        for name, arguments in attempts.items():
            self.assertIn("not available", self.call("maya", name, **arguments)["error"], name)

    def test_the_service_layer_still_refuses_if_the_tool_check_were_bypassed(self):
        """Defence in depth: call the tool functions directly, skipping ``run_tool``'s availability check."""
        from pharmacy.errors import PermissionDeniedError
        cashier, maya, leila = self.users["cashier"], self.users["maya"], self.users["leila"]
        for user, name, arguments in [
            (cashier, "check_stock", {"name": "warfarin"}),
            (cashier, "patient_clinical_profile", {"patient": "Omar Khoury"}),
            (cashier, "draft_purchase_order", {}),
            (cashier, "receive_stock", {"name": "warfarin", "lot_number": "X1", "expiry_date": "2030-01-01", "quantity": 5}),
            (leila, "receive_stock", {"name": "warfarin", "lot_number": "X1", "expiry_date": "2030-01-01", "quantity": 5}),
            (leila, "add_product", {"name": "X", "active_ingredients": ["x"], "strength": "1 mg", "selling_price": "1",
                                     "requires_prescription": True}),
            (leila, "add_stock", {"name": "warfarin", "lot_number": "X1", "expiry_date": "2030-01-01", "quantity": 5}),
            (leila, "remove_stock", {"name": "warfarin", "quantity": 1, "reason": "Damaged"}),
            (leila, "set_supplier_price", {"supplier": "MedSupply", "name": "warfarin", "unit_cost": "1"}),
            (cashier, "add_patient", {"first_name": "A", "last_name": "B", "date_of_birth": "2000-01-01"}),
            (cashier, "update_patient", {"patient": "Omar Khoury", "phone": "+961 1 000 000"}),
            (maya, "update_product", {"name": "warfarin", "changes": changes(selling_price="0")}),
            (maya, "payable_orders", {}),
            (leila, "request_refill", {"prescription_id": "RX-1", "pickup_branch": "Main branch"}),
        ]:
            with self.assertRaises(PermissionDeniedError, msg=f"{user.username}/{name}"):
                with self.app.transaction():
                    TOOLS[name].func(self.app, user, **arguments)

    def test_what_can_i_do_matches_the_role(self):
        result = self.call("cashier", "what_can_i_do")
        self.assertEqual(result["role"], "CASHIER")
        self.assertEqual(set(result["assistant_tools"]), self.tool_names("cashier"))
        self.assertEqual(result["done_by_people_on_screens_never_by_the_assistant"], PEOPLE_DO_ON_SCREENS)


# --------------------------------------------------------------------------
# The tools themselves
# --------------------------------------------------------------------------

class ToolTests(DemoCase):
    def test_every_tool_is_described_properly(self):
        for tool in TOOLS.values():
            self.assertRegex(tool.name, r"^[a-z_]+$")
            self.assertTrue(tool.description.strip(), tool.name)
            self.assertEqual(tool.parameters["type"], "object")
            self.assertLessEqual(set(tool.parameters["required"]), set(tool.parameters["properties"]), tool.name)
            self.assertEqual(tool.description.startswith("WRITE"), tool.writes, tool.name)

    def test_every_read_tool_works_for_the_roles_that_have_it_and_returns_json(self):
        samples = {
            "check_stock": {"name": "amoxicillin"}, "product_info": {"name": "warfarin"},
            "search_patients": {"query": "omar"}, "patient_clinical_profile": {"patient": "Omar Khoury"},
            "list_prescriptions": {}, "find_receipt": {"receipt_number": "R-0"},
        }
        rx_id = self.call("leila", "list_prescriptions")["prescriptions"][0]["id"]
        samples["get_prescription"] = {"prescription_id": rx_id}
        for username in self.users:
            for tool in available_tools(self.app, self.users[username]):
                if tool.writes:
                    continue
                result = self.call(username, tool.name, **samples.get(tool.name, {}))
                json.dumps(result)  # must be plain JSON
                if tool.name == "find_receipt":
                    self.assertIn("error", result)  # unknown receipt: an error, not a crash
                else:
                    self.assertNotIn("error", result, f"{username}/{tool.name}: {result}")

    def test_check_stock_ignores_case_and_partial_names(self):
        result = self.call("karim", "check_stock", name="AMOX")
        self.assertEqual([m["medicine"] for m in result["medicines"]], ["Amoxicillin 500 mg"])
        self.assertTrue(result["medicines"][0]["lots"])

    def test_check_stock_lists_sellable_lots_first_and_flags_expired_ones(self):
        lots = self.call("karim", "check_stock", name="amoxicillin")["medicines"][0]["lots"]
        flags = [lot["expired"] for lot in lots]
        self.assertEqual(flags, sorted(flags))  # sellable (False) before expired (True)
        self.assertIn(True, flags)
        sellable = [lot["expiry_date"] for lot in lots if not lot["expired"]]
        self.assertEqual(sellable, sorted(sellable))  # soonest expiry leaves the shelf first

    def test_a_product_with_empty_details_is_described_not_a_crash(self):
        self.app.inventory.add_product(self.users["manager"], "Zinc", None, ["zinc"], "10 mg", None, 30)
        info = self.call("manager", "product_info", name="zinc")["medicines"][0]
        self.assertIn("reorder point", info["missing_details"])
        self.assertIsNone(info["barcode"])
        self.assertEqual(self.call("karim", "check_stock", name="zinc")["medicines"][0]["on_hand"], 0)
        rows = self.call("manager", "reorder_suggestions")["suggestions"]
        zinc = next(r for r in rows if r["medicine"] == "Zinc")
        self.assertIn("default purchase cost", zinc["missing_details"])
        self.assertNotIn("error", self.call("karim", "list_stock"))
        self.assertNotIn("error", self.call("manager", "stock_alerts"))
        self.assertNotIn("error", self.call("manager", "operations_summary"))

    def test_check_stock_unknown_medicine(self):
        self.assertIn("No medicine matches", self.call("karim", "check_stock", name="unobtainium")["error"])

    def test_list_stock_puts_low_stock_first(self):
        result = self.call("karim", "list_stock")
        flags = [m["below_reorder_point"] for m in result["medicines"]]
        self.assertEqual(flags, sorted(flags, reverse=True))
        self.assertEqual(result["below_reorder_point"], sum(flags))

    def test_purchase_cost_is_hidden_from_people_who_do_not_buy(self):
        self.assertNotIn("default_purchase_cost", self.call("cashier", "product_info", name="warfarin")["medicines"][0])
        self.assertIn("default_purchase_cost", self.call("manager", "product_info", name="warfarin")["medicines"][0])

    def test_prices_come_as_ready_made_text(self):
        medicine = self.call("cashier", "product_info", name="Paracetamol")["medicines"][0]
        self.assertEqual(medicine["selling_price"], "$0.08")

    def test_clinical_profile_shows_allergies_and_is_audited_under_the_pharmacist(self):
        result = self.call("leila", "patient_clinical_profile", patient="omar")
        self.assertEqual([a["substance"] for a in result["allergies"]], ["amoxicillin"])
        self.assertGreater(result["medication_history_total"], 0)
        viewed = self.audit_actions("CLINICAL_PROFILE_VIEWED")
        self.assertEqual([e.actor_id for e in viewed], [self.users["leila"].id])

    def test_a_name_matching_two_patients_asks_which_one(self):
        result = self.call("leila", "patient_clinical_profile", patient="a")  # Maya, Rania... all contain 'a'
        self.assertIn("matches several patients", result["error"])
        self.assertEqual(self.audit_actions("CLINICAL_PROFILE_VIEWED"), [])

    def test_a_cashier_cannot_use_patient_lookup_to_learn_birth_dates_or_contact_details(self):
        # Several patients match: the pharmacist may be told birth dates to tell them apart, the cashier only names.
        pharmacist = self.call("leila", "list_prescriptions", patient="a")["error"]
        cashier = self.call("cashier", "list_prescriptions", patient="a")["error"]
        self.assertIn("born", pharmacist)
        self.assertNotIn("born", cashier)
        self.assertNotIn("PAT-", cashier)
        self.assertIn("Omar Khoury", cashier)
        # A phone or email fragment finds a patient for the pharmacist but not for the cashier.
        self.assertNotIn("error", self.call("leila", "list_prescriptions", patient="+961 70 123"))
        self.assertIn("No patient matches", self.call("cashier", "list_prescriptions", patient="+961 70 123")["error"])
        self.assertIn("No patient matches", self.call("cashier", "list_prescriptions", patient="maya.haddad@")["error"])
        # but the cashier can still filter by a name they can already see on the screens
        self.assertNotIn("error", self.call("cashier", "list_prescriptions", patient="Omar Khoury"))

    def test_pharmacist_sees_alerts_and_blockers_but_a_technician_does_not(self):
        queue = self.call("leila", "verification_queue")
        self.assertGreater(queue["total"], 0)
        self.assertTrue(any(item["blockers"] and item["alerts"] for item in queue["queue"]))
        rx_id = queue["queue"][0]["id"]
        self.assertIn("clinical_alerts", self.call("leila", "get_prescription", prescription_id=rx_id))
        self.assertNotIn("clinical_alerts", self.call("karim", "get_prescription", prescription_id=rx_id))
        self.assertNotIn("verification_blockers", self.call("cashier", "get_prescription", prescription_id=rx_id))

    def test_prescription_ids_are_accepted_in_lower_case(self):
        rx_id = self.call("leila", "list_prescriptions")["prescriptions"][0]["id"]
        self.assertEqual(self.call("leila", "get_prescription", prescription_id=rx_id.lower())["id"], rx_id)

    def test_filtering_prescriptions_by_status_and_patient(self):
        waiting = self.call("leila", "list_prescriptions", status="awaiting_verification")
        self.assertTrue(all(r["status"] == "AWAITING_VERIFICATION" for r in waiting["prescriptions"]))
        omar = self.call("leila", "list_prescriptions", patient="Omar Khoury")
        self.assertTrue(all(r["patient"] == "Omar Khoury" for r in omar["prescriptions"]))
        self.assertIn("status must be one of", self.call("leila", "list_prescriptions", status="nonsense")["error"])

    def test_cashier_sees_amounts_due(self):
        orders = self.call("cashier", "payable_orders")["orders"]
        self.assertTrue(orders)
        self.assertTrue(orders[0]["amount_due"].startswith("$"))

    def test_sales_report_rejects_a_bad_date(self):
        self.assertIn("YYYY-MM-DD", self.call("manager", "sales_report", start_date="last week")["error"])
        self.assertGreater(self.call("manager", "sales_report", start_date="2026-01-01")["transactions"], 0)


# --------------------------------------------------------------------------
# Writes
# --------------------------------------------------------------------------

class WriteToolTests(DemoCase):
    def test_a_drafted_order_waits_for_approval_and_is_audited(self):
        suggested = self.call("manager", "reorder_suggestions")["suggestions"]
        self.assertTrue(suggested, "the demo data should have something to reorder")
        result = self.call("manager", "draft_purchase_order", supplier_name="medsupply")
        self.assertEqual(result["purchase_order"]["status"], "PENDING_APPROVAL")
        self.assertIn("approve", result["note"])
        orders = self.repos.purchase_orders.list()
        self.assertEqual([o.status.value for o in orders], ["PENDING_APPROVAL"])
        self.assertEqual(orders[0].supplier, "MedSupply SARL")
        actions = self.audit_actions("ASSISTANT_ACTION")
        self.assertEqual([(e.actor_id, e.details["tool"]) for e in actions],
                         [(self.users["manager"].id, "draft_purchase_order")])
        self.assertTrue(self.app.audit.verify_chain(self.users["owner"])["valid"])

    def test_drafting_twice_is_refused_and_leaves_no_trace(self):
        self.call("manager", "draft_purchase_order")
        audit_before = self.repos.audit.count()
        again = self.call("manager", "draft_purchase_order")
        self.assertIn("nothing to order", again["error"])
        self.assertEqual(self.repos.audit.count(), audit_before)
        self.assertEqual(len(self.repos.purchase_orders.list()), 1)

    def test_unknown_supplier_lists_the_real_ones(self):
        result = self.call("manager", "draft_purchase_order", supplier_name="Acme")
        self.assertIn("MedSupply SARL", result["error"])
        self.assertEqual(self.repos.purchase_orders.list(), [])

    def test_nobody_but_buyers_can_draft(self):
        for username in ("leila", "karim", "cashier", "maya"):
            self.assertIn("not available", self.call(username, "draft_purchase_order")["error"], username)

    RECEIVE = {"name": "warfarin", "lot_number": "NEW-1", "expiry_date": "2030-06-30", "quantity": 25}

    def a_live_lot(self, name):
        """A lot of ``name`` that has not expired (the demo data also holds an expired one)."""
        lots = self.call("karim", "check_stock", name=name)["medicines"][0]["lots"]
        return next(lot for lot in lots if lot["expiry_date"] > NOW.date().isoformat())

    def test_a_technician_receives_stock_and_it_is_audited(self):
        received_before = len(self.audit_actions("STOCK_RECEIVED"))
        before = self.call("karim", "check_stock", name="warfarin")["medicines"][0]["on_hand"]
        result = self.call("karim", "receive_stock", **self.RECEIVE)["received"]
        self.assertEqual((result["lot_number"], result["units_added"], result["units_in_this_lot_now"]), ("NEW-1", 25, 25))
        after = self.call("karim", "check_stock", name="warfarin")["medicines"][0]
        self.assertEqual(after["on_hand"], before + 25)
        self.assertIn("NEW-1", [lot["lot_number"] for lot in after["lots"]])
        self.assertEqual([(e.actor_id, e.details["tool"]) for e in self.audit_actions("ASSISTANT_ACTION")],
                         [(self.users["karim"].id, "receive_stock")])
        self.assertEqual(len(self.audit_actions("STOCK_RECEIVED")), received_before + 1)  # the screen's own audit entry
        self.assertTrue(self.app.audit.verify_chain(self.users["owner"])["valid"])

    def test_receiving_into_an_existing_lot_adds_to_it(self):
        lot = self.a_live_lot("lisinopril")
        result = self.call("karim", "receive_stock", name="lisinopril", lot_number=lot["lot_number"],
                           expiry_date=lot["expiry_date"], quantity=10)["received"]
        self.assertEqual(result["units_in_this_lot_now"], lot["quantity"] + 10)

    def test_bad_deliveries_are_refused_and_change_nothing(self):
        lot = self.a_live_lot("lisinopril")
        movements, audit = len(self.repos.movements.list()), self.repos.audit.count()
        bad = {
            "expired": {**self.RECEIVE, "expiry_date": "2020-01-01"},
            "zero units": {**self.RECEIVE, "quantity": 0},
            "not a date": {**self.RECEIVE, "expiry_date": "soon"},
            "unknown medicine": {**self.RECEIVE, "name": "unobtainium"},
            "wrong expiry for a known lot": {"name": "lisinopril", "lot_number": lot["lot_number"],
                                             "expiry_date": "2031-01-01", "quantity": 5},
            "expired lot already on the shelf": {"name": "amoxicillin", "lot_number": "AMX2399",
                                                 "expiry_date": "2026-10-21", "quantity": 5},
        }
        for label, arguments in bad.items():
            self.assertIn("error", self.call("karim", "receive_stock", **arguments), label)
        self.assertEqual((len(self.repos.movements.list()), self.repos.audit.count()), (movements, audit))

    def test_only_people_who_may_receive_stock_get_the_tool(self):
        movements, received = len(self.repos.movements.list()), len(self.audit_actions("STOCK_RECEIVED"))
        for username in ("leila", "cashier", "manager", "owner", "maya"):
            self.assertIn("not available", self.call(username, "receive_stock", **self.RECEIVE)["error"], username)
        self.assertEqual(len(self.repos.movements.list()), movements)
        self.assertEqual(len(self.audit_actions("STOCK_RECEIVED")), received)

    def test_an_owner_can_grant_receiving_and_the_assistant_follows(self):
        self.assertNotIn("receive_stock", self.tool_names("leila"))
        self.app.access.grant_permission(self.users["owner"], self.users["leila"].id, "inventory.receive")
        self.assertIn("receive_stock", self.tool_names("leila"))
        self.assertNotIn("error", self.call("leila", "receive_stock", **self.RECEIVE))

    # ---- products --------------------------------------------------------
    NEW_PRODUCT = {"name": "Metformin", "active_ingredients": ["metformin"], "strength": "850 mg",
                   "selling_price": "$0.25", "requires_prescription": True,
                   "other_details": changes(dosage_form="tablet")}

    def test_a_manager_adds_a_product_and_it_is_in_the_catalogue(self):
        added = self.call("manager", "add_product", **self.NEW_PRODUCT)
        self.assertEqual((added["added"]["medicine"], added["added"]["selling_price"]), ("Metformin 850 mg", "$0.25"))
        self.assertIn("reorder point", added["missing_details"])
        product = next(p for p in self.app.inventory.list_products(self.users["manager"])
                       if (p.name, p.strength) == ("Metformin", "850 mg"))
        self.assertEqual((product.unit_price_cents, product.dosage_form, product.ingredients), (25, "tablet", ["metformin"]))
        # the Products screen reads the same list
        status, body = self.api_get("manager", "/api/products")
        self.assertIn(product.id, [p["id"] for p in body])
        self.assertEqual([e.details["tool"] for e in self.audit_actions("ASSISTANT_ACTION")], ["add_product"])
        self.assertEqual(self.audit_actions("PRODUCT_CREATED")[-1].actor_id, self.users["manager"].id)

    def test_the_same_product_is_not_added_twice(self):
        self.call("manager", "add_product", **self.NEW_PRODUCT)
        count = len(self.repos.products.list())
        again = self.call("manager", "add_product", **{**self.NEW_PRODUCT, "name": "metformin"})
        self.assertIn("already in the catalogue", again["error"])
        self.assertEqual(len(self.repos.products.list()), count)

    def test_a_bad_new_product_is_refused_and_changes_nothing(self):
        count, audit = len(self.repos.products.list()), self.repos.audit.count()
        for label, change in {"price in words": {"selling_price": "cheap"},
                              "negative price": {"selling_price": "-1"},
                              "fractions of a cent": {"selling_price": "0.255"},
                              "bad barcode": {"other_details": changes(barcode="12")},
                              "prescription neither yes nor no": {"requires_prescription": "maybe"},
                              "a detail that is not optional": {"other_details": changes(selling_price="1")},
                              "no ingredients": {"active_ingredients": []}}.items():
            self.assertIn("error", self.call("manager", "add_product", **{**self.NEW_PRODUCT, **change}), label)
        self.assertEqual((len(self.repos.products.list()), self.repos.audit.count()), (count, audit))

    def test_a_manager_changes_a_price_and_every_screen_sees_it(self):
        result = self.call("manager", "update_product", name="paracetamol", changes=changes(selling_price="0.10"))
        self.assertEqual(result["changed"], {"customer price": {"from": "$0.08", "to": "$0.10"}})
        self.assertEqual(self.call("cashier", "product_info", name="paracetamol")["medicines"][0]["selling_price"], "$0.10")
        _, products = self.api_get("cashier", "/api/products")
        self.assertEqual(next(p for p in products if p["name"] == "Paracetamol")["unit_price_cents"], 10)
        updated = self.audit_actions("PRODUCT_UPDATED")[-1]
        self.assertEqual((updated.actor_id, updated.details["changed"]["unit_price_cents"]),
                         (self.users["manager"].id, [8, 10]))
        self.assertTrue(self.app.audit.verify_chain(self.users["owner"])["valid"])

    def test_several_product_details_change_at_once(self):
        result = self.call("owner", "update_product", name="warfarin", changes=changes(purchase_cost="0.05", reorder_point=40,
                           lead_time_days=3, requires_prescription=True))
        self.assertEqual(set(result["changed"]), {"default purchase cost", "reorder point", "supplier lead time"})
        product = self.product("Warfarin")
        self.assertEqual((product.unit_cost_cents, product.reorder_point, product.lead_time_days), (5, 40, 3))

    def test_only_the_details_named_in_changes_are_touched(self):
        before = self.product("Paracetamol")
        kept = (before.requires_prescription, before.reorder_point, before.safety_stock, before.max_daily_quantity)
        self.call("manager", "update_product", name="paracetamol", changes=changes(selling_price="0.12"))
        after = self.product("Paracetamol")
        self.assertEqual(after.unit_price_cents, 12)
        self.assertEqual((after.requires_prescription, after.reorder_point, after.safety_stock, after.max_daily_quantity), kept)

    def test_bad_changes_are_refused_and_change_nothing(self):
        audit = self.repos.audit.count()
        for label, pairs in {"unknown detail": changes(colour="red"),
                             "same detail twice": changes(selling_price="1") + changes(selling_price="2"),
                             "not a list": {"selling_price": "1"},
                             "yes or no": changes(requires_prescription="perhaps"),
                             "not a number": changes(reorder_point="lots")}.items():
            self.assertIn("error", self.call("manager", "update_product", name="paracetamol", changes=pairs), label)
        self.assertEqual(self.repos.audit.count(), audit)
        self.assertEqual(self.product("Paracetamol").unit_price_cents, 8)

    def test_staff_who_do_not_manage_products_may_only_fill_in_empty_details(self):
        self.app.inventory.add_product(self.users["manager"], "Zinc", None, ["zinc"], "10 mg", None, 30)
        refused = self.call("karim", "update_product", name="paracetamol", changes=changes(selling_price="1"))
        self.assertIn("only fill in missing details", refused["error"])
        filled = self.call("karim", "update_product", name="zinc", changes=changes(dosage_form="tablet"))
        self.assertEqual(filled["changed"], {"dosage form": {"from": None, "to": "tablet"}})
        self.assertIn("only fill in missing details", self.call("cashier", "update_product", name="zinc", changes=changes(dosage_form="syrup"))["error"])

    def test_product_info_says_what_this_user_may_change(self):
        self.assertEqual(self.call("manager", "product_info", name="aspirin")["medicines"][0]["this_user_may_change"],
                         "any detail")
        self.assertIn("only details that are still empty",
                      self.call("cashier", "product_info", name="aspirin")["medicines"][0]["this_user_may_change"])

    def test_setting_a_value_it_already_has_says_nothing_changed(self):
        result = self.call("manager", "update_product", name="paracetamol", changes=changes(selling_price="0.08"))
        self.assertEqual(result["changed"], {})
        self.assertIn("already had these values", result["note"])

    def test_an_update_without_changes_is_refused(self):
        self.assertIn("say what to change", self.call("manager", "update_product", name="warfarin", changes=[])["error"])
        self.assertIn("Missing required", self.call("manager", "update_product", name="warfarin")["error"])
        self.assertEqual(self.audit_actions("ASSISTANT_ACTION"), [])

    def test_a_task_blocked_by_missing_details_says_which_and_offers_to_fill_them(self):
        self.app.inventory.add_product(self.users["manager"], "Zinc", None, ["zinc"], "10 mg", None, 30)
        result = self.call("manager", "draft_purchase_order", product_names=["zinc"])
        self.assertIn("missing", result["error"])
        self.assertIn("reorder point", result["missing_details"])
        self.assertIn("update_product", result["next_step"])
        filled = self.call("manager", "update_product", name="zinc", changes=changes(purchase_cost="0.10", reorder_point=20,
                           safety_stock=5, lead_time_days=4))
        self.assertEqual(filled["missing_details"], ["barcode (GTIN)", "dosage form"])
        self.assertNotIn("missing_details", self.call("manager", "draft_purchase_order", product_names=["zinc"]))

    # ---- stock (Modify stock) ------------------------------------------------
    def test_adding_and_removing_stock_matches_the_modify_stock_screen(self):
        before = self.call("manager", "check_stock", name="warfarin")["medicines"][0]["on_hand"]
        added = self.call("manager", "add_stock", name="warfarin", lot_number="FOUND-1", expiry_date="2029-03-31",
                          quantity=12, note="found in the back room")
        self.assertEqual(added["units_on_hand_now"], before + 12)
        removed = self.call("manager", "remove_stock", name="warfarin", quantity=3, reason="Damaged", lot_number="found-1")
        self.assertEqual(removed["removed"]["from_lots"], [{"lot_number": "FOUND-1", "units": 3}])
        self.assertEqual(removed["sellable_units_left"], before + 9)
        self.assertEqual([a.action for a in self.repos.audit.list()[-4:]],
                         ["STOCK_ADDED", "ASSISTANT_ACTION", "STOCK_REMOVED", "ASSISTANT_ACTION"])
        _, rows = self.api_get("manager", "/api/stock-adjust")
        lot = next(l for r in rows if r["product"]["name"] == "Warfarin" for l in r["lots"] if l["lot_number"] == "FOUND-1")
        self.assertEqual(lot["quantity_on_hand"], 9)

    def test_removing_without_a_lot_takes_the_soonest_expiry_first(self):
        lots = [l for l in self.call("karim", "check_stock", name="lisinopril")["medicines"][0]["lots"] if not l["expired"]]
        removed = self.call("karim", "remove_stock", name="lisinopril", quantity=1, reason="Count correction")
        self.assertEqual(removed["removed"]["from_lots"][0]["lot_number"], lots[0]["lot_number"])

    def test_expired_stock_can_be_removed_from_its_lot(self):
        result = self.call("manager", "remove_stock", name="amoxicillin", quantity=1, reason="Expired", lot_number="AMX2399")
        self.assertEqual(result["removed"]["from_lots"], [{"lot_number": "AMX2399", "units": 1}])

    def test_bad_stock_changes_are_refused_and_change_nothing(self):
        movements, audit = len(self.repos.movements.list()), self.repos.audit.count()
        for label, (tool, arguments) in {
            "more than on hand": ("remove_stock", {"name": "warfarin", "quantity": 100000, "reason": "x"}),
            "unknown lot": ("remove_stock", {"name": "warfarin", "quantity": 1, "reason": "x", "lot_number": "NOPE"}),
            "no reason": ("remove_stock", {"name": "warfarin", "quantity": 1, "reason": "  "}),
            "expired stock added": ("add_stock", {"name": "warfarin", "lot_number": "OLD", "expiry_date": "2020-01-01", "quantity": 1}),
            "zero units": ("add_stock", {"name": "warfarin", "lot_number": "Z", "expiry_date": "2030-01-01", "quantity": 0}),
        }.items():
            self.assertIn("error", self.call("manager", tool, **arguments), label)
        self.assertEqual((len(self.repos.movements.list()), self.repos.audit.count()), (movements, audit))

    # ---- suppliers ---------------------------------------------------------
    def test_a_manager_adds_a_supplier_and_sets_its_price(self):
        self.call("manager", "add_supplier", name="PharmaLink", phone="+961 1 222 333")
        result = self.call("manager", "set_supplier_price", supplier="pharmalink", name="warfarin", unit_cost="0.04")
        self.assertEqual(result["unit_cost"], {"from": None, "to": "$0.04"})
        listed = self.call("manager", "list_suppliers")["suppliers"]
        link = next(s for s in listed if s["name"] == "PharmaLink")
        self.assertEqual(link["price_list"], [{"medicine": "Warfarin", "unit_cost": "$0.04"}])
        changed = self.call("manager", "set_supplier_price", supplier="PharmaLink", name="warfarin", unit_cost="0.05")
        self.assertEqual(changed["unit_cost"], {"from": "$0.04", "to": "$0.05"})

    def test_a_supplier_name_is_not_added_twice(self):
        self.assertIn("already exists", self.call("manager", "add_supplier", name="MedSupply SARL")["error"])

    # ---- patients ----------------------------------------------------------
    def test_a_pharmacist_adds_a_patient_and_a_technician_updates_their_phone(self):
        added = self.call("leila", "add_patient", first_name="Sara", last_name="Nasser", date_of_birth="1990-04-02")["added"]
        self.assertEqual(self.call("karim", "search_patients", query="nasser")["patients"][0]["id"], added["id"])
        changed = self.call("karim", "update_patient", patient=added["id"], phone="+961 3 999 888")
        self.assertEqual(changed["changed"], {"phone": {"from": None, "to": "+961 3 999 888"}})
        self.assertEqual(self.repos.patients.get(added["id"]).phone, "+961 3 999 888")
        self.assertIn("already exists", self.call("leila", "add_patient", first_name="Sara", last_name="Nasser",
                                                   date_of_birth="1990-04-02")["error"])

    def test_writes_happen_only_once_the_tool_is_called_and_are_undone_on_error(self):
        """A write that fails half way leaves nothing behind (each tool runs in its own transaction)."""
        audit = self.repos.audit.count()
        with mock.patch.object(self.app.audit, "record", side_effect=[None, RuntimeError("disk full")]), \
                self.assertLogs("pharmacy.agent", level="ERROR"):
            result = self.call("manager", "update_product", name="paracetamol", changes=changes(selling_price="0.50"))
        self.assertIn("went wrong", result["error"])
        self.assertEqual(self.product("Paracetamol").unit_price_cents, 8)
        self.assertEqual(self.repos.audit.count(), audit)

    def test_a_patient_requests_and_cancels_their_own_refill(self):
        options = self.call("maya", "my_refillable_prescriptions")["prescriptions"]
        rx = next(o for o in options if o["can_request"])
        made = self.call("maya", "request_refill", prescription_id=rx["prescription_id"].lower(),
                        pickup_branch="Hamra branch")["refill_request"]
        self.assertEqual((made["status"], made["pickup_branch"]), ("SUBMITTED", "Hamra branch"))
        self.assertEqual([e.details["tool"] for e in self.audit_actions("ASSISTANT_ACTION")], ["request_refill"])
        cancelled = self.call("maya", "cancel_refill", refill_id=made["id"])["refill_request"]
        self.assertEqual(cancelled["status"], "CANCELLED")

    def test_a_patient_cannot_refill_someone_elses_prescription(self):
        others = [rx for rx in self.repos.prescriptions.list() if rx.patient_id != self.users["maya"].patient_id]
        result = self.call("maya", "request_refill", prescription_id=others[0].id, pickup_branch="Main branch")
        self.assertIn("not found", result["error"])
        self.assertEqual(self.repos.refills.list(), [])

    def test_a_patient_sees_only_their_own_orders(self):
        mine = {rx.id for rx in self.repos.prescriptions.list() if rx.patient_id == self.users["maya"].patient_id}
        shown = {o["prescription_id"] for o in self.call("maya", "track_my_orders")["orders"]}
        self.assertEqual(shown, mine)

    def test_a_refill_for_an_unknown_branch_is_rejected_by_the_service(self):
        rx = next(o for o in self.call("maya", "my_refillable_prescriptions")["prescriptions"] if o["can_request"])
        result = self.call("maya", "request_refill", prescription_id=rx["prescription_id"], pickup_branch="Moon base")
        self.assertIn("pickup branch must be one of", result["error"])


# --------------------------------------------------------------------------
# Bad calls from the model
# --------------------------------------------------------------------------

class BadCallTests(DemoCase):
    def test_unknown_tool(self):
        self.assertIn("no tool called", self.call("leila", "launch_rockets")["error"])

    def test_missing_and_unknown_arguments(self):
        self.assertIn("Missing required", self.call("leila", "search_patients")["error"])
        self.assertIn("Unknown argument", self.call("leila", "list_prescriptions", colour="red")["error"])

    def test_arguments_must_be_an_object(self):
        self.assertIn("JSON object", run_tool(self.app, self.users["leila"], "list_stock", ["x"])["error"])

    def test_a_bug_inside_a_tool_becomes_an_error_not_a_crash(self):
        with mock.patch.object(self.app.inventory, "stock_levels", side_effect=RuntimeError("boom")), \
                self.assertLogs("pharmacy.agent", level="ERROR"):
            result = self.call("karim", "list_stock")
        self.assertIn("went wrong", result["error"])
        self.assertNotIn("boom", json.dumps(result))


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------

class LoopTests(DemoCase):
    def test_runs_tools_then_answers_and_chains_the_conversation(self):
        client = FakeClient(
            tool_reply(("check_stock", {"name": "warfarin"}), response_id="resp_1"),
            text_reply("We have 500 warfarin.", response_id="resp_2"))
        reply = run_agent(self.app, self.users["karim"], "How much warfarin?", client=client)
        self.assertEqual(reply.answer, "We have 500 warfarin.")
        self.assertEqual(reply.response_id, "resp_2")
        self.assertEqual(reply.tools_used, [{"name": "check_stock", "ok": True, "writes": False}])

        first, second = client.requests
        self.assertNotIn("previous_response_id", first)
        self.assertEqual(second["previous_response_id"], "resp_1")
        output = second["input"][0]
        self.assertEqual((output["type"], output["call_id"]), ("function_call_output", "call_0"))
        self.assertIn("Warfarin 5 mg", output["output"])

    def test_the_model_is_only_offered_this_users_tools_and_told_who_they_are(self):
        client = FakeClient(text_reply("ok"))
        run_agent(self.app, self.users["cashier"], "hi", client=client)
        request = client.requests[0]
        self.assertEqual({t["name"] for t in request["tools"]}, self.tool_names("cashier"))
        self.assertIn("Cashier Nour", request["instructions"])
        self.assertIn("cashier", request["instructions"])
        self.assertIn("2026-11-10", request["instructions"])

    def test_refusals_use_the_restricted_access_wording(self):
        client = FakeClient(text_reply("ok"))
        run_agent(self.app, self.users["cashier"], "hi", client=client)
        self.assertIn('Start your reply with the words "Restricted access:"', client.requests[0]["instructions"])
        refused = self.call("cashier", "patient_clinical_profile", patient="Omar Khoury")["error"]
        self.assertTrue(refused.startswith("Restricted access:"))
        self.assertIn("not available", refused)

    def test_patients_get_the_patient_rules(self):
        client = FakeClient(text_reply("ok"))
        run_agent(self.app, self.users["maya"], "hi", client=client)
        self.assertIn("This user is a patient", client.requests[0]["instructions"])
        client = FakeClient(text_reply("ok"))
        run_agent(self.app, self.users["leila"], "hi", client=client)
        self.assertNotIn("This user is a patient", client.requests[0]["instructions"])

    def test_only_the_final_answer_is_shown_not_the_commentary_before_it(self):
        def message(text, phase):
            return SimpleNamespace(type="message", phase=phase,
                                   content=[SimpleNamespace(type="output_text", text=text)])
        response = SimpleNamespace(id="r", status="completed", output_text="preamble final", output=[
            SimpleNamespace(type="reasoning"), message("Let me check.", "commentary"),
            message("The answer is 42.", "final_answer")])
        reply = run_agent(self.app, self.users["karim"], "x", client=FakeClient(response))
        self.assertEqual(reply.answer, "The answer is 42.")

    def test_the_same_sentence_is_never_shown_twice(self):
        def message(text):
            return SimpleNamespace(type="message", phase="final_answer",
                                   content=[SimpleNamespace(type="output_text", text=text)])
        sentence = "I'm about to request a refill. Please reply yes to confirm."
        response = SimpleNamespace(id="r", status="completed", output_text=sentence + sentence,
                                   output=[message(sentence), message(sentence)])
        reply = run_agent(self.app, self.users["maya"], "x", client=FakeClient(response))
        self.assertEqual(reply.answer, sentence)

    def test_previous_response_id_is_passed_on(self):
        client = FakeClient(text_reply("ok"))
        run_agent(self.app, self.users["leila"], "hi", previous_response_id="resp_old", client=client)
        self.assertEqual(client.requests[0]["previous_response_id"], "resp_old")

    def test_several_tool_calls_in_one_step_are_all_answered(self):
        client = FakeClient(
            tool_reply(("list_stock", {}), ("check_stock", {"name": "aspirin"})),
            text_reply("done"))
        run_agent(self.app, self.users["karim"], "overview", client=client)
        results = client.requests[1]["input"]
        self.assertEqual([r["call_id"] for r in results], ["call_0", "call_1"])

    def test_a_tool_the_model_invents_comes_back_as_an_error_the_model_can_read(self):
        client = FakeClient(tool_reply(("payable_orders", {})), text_reply("You cannot see that."))
        reply = run_agent(self.app, self.users["leila"], "what is unpaid?", client=client)
        self.assertIn("not available", client.requests[1]["input"][0]["output"])
        self.assertEqual(reply.tools_used[0]["ok"], False)
        self.assertEqual(reply.answer, "You cannot see that.")

    def test_invalid_json_arguments_are_reported_to_the_model(self):
        broken = SimpleNamespace(id="r1", status="completed", output_text="", output=[
            SimpleNamespace(type="function_call", name="list_stock", arguments="{oops", call_id="c1")])
        client = FakeClient(broken, text_reply("sorry"))
        run_agent(self.app, self.users["karim"], "x", client=client)
        self.assertIn("not valid JSON", client.requests[1]["input"][0]["output"])

    def test_a_model_that_never_stops_calling_tools_is_cut_off(self):
        endless = [tool_reply(("list_stock", {}), response_id=f"r{i}") for i in range(agent_module.MAX_STEPS + 1)]
        reply = run_agent(self.app, self.users["karim"], "loop", previous_response_id="resp_before",
                          client=FakeClient(*endless))
        self.assertIn("got stuck", reply.answer)
        # The last response has unanswered tool calls, so the conversation must go on from where it was.
        self.assertEqual(reply.response_id, "resp_before")

    def test_an_empty_answer_gets_a_polite_fallback(self):
        reply = run_agent(self.app, self.users["karim"], "x", client=FakeClient(text_reply("  ")))
        self.assertIn("Please try again", reply.answer)

    def test_no_database_lock_is_held_while_the_model_thinks(self):
        manager = self.app.repos.transaction()
        probe = {}

        def while_model_is_thinking(_request):
            probe["depth"] = manager._depth
            other = threading.Thread(target=lambda: self._enter_transaction(probe))
            other.start()
            other.join(2)
            probe["blocked"] = other.is_alive()

        client = FakeClient(text_reply("ok"), before=while_model_is_thinking)
        run_agent(self.app, self.users["karim"], "hi", client=client)
        self.assertEqual(probe["depth"], 0)
        self.assertFalse(probe["blocked"])

    def _enter_transaction(self, probe):
        with self.app.transaction():
            probe["entered"] = True


# --------------------------------------------------------------------------
# The HTTP-free API
# --------------------------------------------------------------------------

class ApiTests(DemoCase):
    def login(self, api, username):
        status, body = api.handle("POST", "/api/login", body={"username": username, "password": DEMO_ACCOUNTS[username][0]})
        self.assertEqual(status, 200)
        return body["token"]

    def chat(self, api, token, message="hello"):
        return api.handle("POST", "/api/agent/chat", body={"message": message}, token=token)

    def test_chat_needs_a_login(self):
        api = Api(self.app, agent_client=FakeClient(text_reply("hi")))
        status, body = self.chat(api, None)
        self.assertEqual(status, 401)

    def test_a_chat_round_trip_keeps_the_conversation_on_the_server(self):
        client = FakeClient(text_reply("Hello Leila", response_id="resp_a"), text_reply("Again", response_id="resp_b"))
        api = Api(self.app, agent_client=client)
        token = self.login(api, "leila")
        self.assertEqual(self.chat(api, token, "hi"), (200, {"answer": "Hello Leila", "tools_used": []}))
        self.chat(api, token, "and again")
        self.assertEqual(client.requests[1]["previous_response_id"], "resp_a")
        status, history = api.handle("GET", "/api/agent/history", token=token)
        self.assertEqual([m["text"] for m in history["messages"]], ["hi", "Hello Leila", "and again", "Again"])

    def test_the_browser_cannot_choose_the_conversation_to_continue(self):
        client = FakeClient(text_reply("x"))
        api = Api(self.app, agent_client=client)
        token = self.login(api, "leila")
        api.handle("POST", "/api/agent/chat", body={"message": "hi", "previous_response_id": "resp_of_someone_else"}, token=token)
        self.assertNotIn("previous_response_id", client.requests[0])

    def test_two_users_have_separate_conversations(self):
        client = FakeClient(text_reply("for leila", response_id="resp_l"), text_reply("for maya", response_id="resp_m"))
        api = Api(self.app, agent_client=client)
        leila, maya = self.login(api, "leila"), self.login(api, "maya")
        self.chat(api, leila, "secret clinical question")
        self.chat(api, maya, "my question")
        self.assertNotIn("previous_response_id", client.requests[1])  # maya did not continue leila's chat
        _, history = api.handle("GET", "/api/agent/history", token=maya)
        self.assertEqual([m["text"] for m in history["messages"]], ["my question", "for maya"])

    def test_the_chat_acts_as_the_logged_in_user(self):
        client = FakeClient(tool_reply(("search_patients", {"query": "omar"})), text_reply("Not allowed."))
        api = Api(self.app, agent_client=client)
        status, body = self.chat(api, self.login(api, "cashier"), "find omar")
        self.assertEqual(status, 200)
        self.assertEqual(body["tools_used"], [{"name": "search_patients", "ok": False, "writes": False}])
        self.assertIn("not available", client.requests[1]["input"][0]["output"])

    def test_someone_who_must_change_their_password_cannot_use_the_assistant_first(self):
        self.app.access.reset_password(self.users["owner"], self.users["leila"].id, "temporary-pass-1")
        client = FakeClient(text_reply("hi"))
        api = Api(self.app, agent_client=client)
        _, login = api.handle("POST", "/api/login", body={"username": "leila", "password": "temporary-pass-1"})
        token = login["token"]
        for method, path in (("POST", "/api/agent/chat"), ("GET", "/api/agent/history"), ("GET", "/api/agent/status")):
            status, body = api.handle(method, path, body={"message": "hi"}, token=token)
            self.assertEqual((status, body["type"]), (403, "PasswordChangeRequired"), path)
        self.assertEqual(client.requests, [])  # nothing reached the model
        api.handle("POST", "/api/me/password", body={"current_password": "temporary-pass-1",
                                                       "new_password": "my-own-pass-2"}, token=token)
        self.assertEqual(self.chat(api, token)[0], 200)

    def test_a_change_made_in_the_chat_is_saved_and_marked_in_the_history(self):
        client = FakeClient(
            tool_reply(("update_product", {"name": "paracetamol", "changes": changes(selling_price="0.12")})),
            text_reply("Done: paracetamol now costs $0.12."))
        api = Api(self.app, agent_client=client)
        token = self.login(api, "manager")
        status, body = self.chat(api, token, "yes")
        self.assertEqual(body["tools_used"], [{"name": "update_product", "ok": True, "writes": True}])
        _, history = api.handle("GET", "/api/agent/history", token=token)
        self.assertEqual(history["messages"][-1]["tools"], [{"name": "update_product", "ok": True, "writes": True}])
        _, products = api.handle("GET", "/api/products", token=token)  # what the Products screen shows
        self.assertEqual(next(p for p in products if p["name"] == "Paracetamol")["unit_price_cents"], 12)

    def test_logout_ends_the_conversation(self):
        api = Api(self.app, agent_client=FakeClient(text_reply("a", response_id="r1"), text_reply("b", response_id="r2")))
        token = self.login(api, "leila")
        self.chat(api, token)
        api.handle("POST", "/api/logout", token=token)
        self.assertEqual(api._threads, {})
        status, _ = api.handle("GET", "/api/agent/history", token=token)
        self.assertEqual(status, 401)

    def test_reset_starts_a_new_conversation(self):
        client = FakeClient(text_reply("a", response_id="r1"), text_reply("b", response_id="r2"))
        api = Api(self.app, agent_client=client)
        token = self.login(api, "leila")
        self.chat(api, token)
        api.handle("POST", "/api/agent/reset", token=token)
        self.chat(api, token)
        self.assertNotIn("previous_response_id", client.requests[1])
        self.assertEqual(len(api.handle("GET", "/api/agent/history", token=token)[1]["messages"]), 2)

    def test_message_checks(self):
        api = Api(self.app, agent_client=FakeClient())
        token = self.login(api, "leila")
        self.assertEqual(self.chat(api, token, "   ")[0], 400)
        self.assertEqual(self.chat(api, token, "x" * 2001)[0], 400)
        status, _ = api.handle("POST", "/api/agent/chat", body={"message": None}, token=token)
        self.assertEqual(status, 400)

    def test_hourly_limit(self):
        api = Api(self.app, agent_client=FakeClient(*[text_reply("ok") for _ in range(3)]))
        api.agent_max_per_hour = 2
        token = self.login(api, "leila")
        self.assertEqual(self.chat(api, token)[0], 200)
        self.assertEqual(self.chat(api, token)[0], 200)
        status, body = self.chat(api, token)
        self.assertEqual(status, 429)
        self.assertIn("limit", body["error"])
        self.clock.advance(minutes=61)  # the hour is up
        api._agent_client.script.append(text_reply("ok"))
        self.assertEqual(self.chat(api, token)[0], 200)

    def test_not_configured_gives_a_clear_503_not_a_crash(self):
        api = Api(self.app)  # no client, and no key in the environment
        token = self.login(api, "leila")
        with mock.patch.dict(os.environ), mock.patch.dict(sys.modules, {"openai": mock.MagicMock()}):
            os.environ.pop("OPENAI_API_KEY", None)
            status, body = self.chat(api, token)
            _, info = api.handle("GET", "/api/agent/status", token=token)
        self.assertEqual(status, 503)
        self.assertIn("OPENAI_API_KEY", body["error"])
        self.assertFalse(info["available"])

    def test_the_placeholder_key_from_env_example_is_explained(self):
        api = Api(self.app)
        token = self.login(api, "leila")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "your-key-here"}),                 mock.patch.dict(sys.modules, {"openai": mock.MagicMock()}):
            status, body = self.chat(api, token)
        self.assertEqual(status, 503)
        self.assertIn("replace 'your-key-here'", body["error"])

    def test_a_missing_openai_package_is_explained(self):
        api = Api(self.app)
        token = self.login(api, "leila")
        with mock.patch.dict(sys.modules, {"openai": None}):  # makes "import openai" fail
            status, body = self.chat(api, token)
        self.assertEqual(status, 503)
        self.assertIn("'openai' package", body["error"])

    def test_status_when_ready(self):
        api = Api(self.app, agent_client=FakeClient())
        _, info = api.handle("GET", "/api/agent/status", token=self.login(api, "leila"))
        self.assertTrue(info["available"])
        self.assertEqual(info["model"], config.model_name())

    def test_an_ai_service_failure_is_reported_without_leaking_details(self):
        class AuthenticationError(Exception):  # same class name the OpenAI library uses
            pass

        def explode(_request):
            raise AuthenticationError("Incorrect API key provided: sk-secret-1234")

        client = FakeClient(text_reply("fine now"), before=explode)
        api = Api(self.app, agent_client=client)
        token = self.login(api, "leila")
        with self.assertLogs("pharmacy.api", level="ERROR"):
            status, body = self.chat(api, token)
        self.assertEqual(status, 502)
        self.assertIn("rejected the API key", body["error"])
        self.assertNotIn("sk-secret", json.dumps(body))
        # the failed turn must not leave the conversation stuck as "busy"
        client.before = None
        self.assertEqual(self.chat(api, token), (200, {"answer": "fine now", "tools_used": []}))

    def test_a_second_message_while_one_is_running_is_refused(self):
        started, release = threading.Event(), threading.Event()

        def wait(_request):
            started.set()
            release.wait(5)

        api = Api(self.app, agent_client=FakeClient(text_reply("slow"), before=wait))
        token = self.login(api, "leila")
        first = {}
        worker = threading.Thread(target=lambda: first.update(result=self.chat(api, token, "first")))
        worker.start()
        self.assertTrue(started.wait(5))
        status, body = self.chat(api, token, "second")
        release.set()
        worker.join(5)
        self.assertEqual(status, 409)
        self.assertEqual(first["result"][0], 200)

    def test_other_users_keep_working_while_a_chat_waits_for_the_model(self):
        started, release = threading.Event(), threading.Event()

        def wait(_request):
            started.set()
            release.wait(5)

        api = Api(self.app, agent_client=FakeClient(text_reply("slow"), before=wait))
        leila, karim = self.login(api, "leila"), self.login(api, "karim")
        worker = threading.Thread(target=lambda: self.chat(api, leila))
        worker.start()
        self.assertTrue(started.wait(5))
        other = {}
        probe = threading.Thread(target=lambda: other.update(result=api.handle("GET", "/api/inventory", token=karim)))
        probe.start()
        probe.join(3)
        still_blocked = probe.is_alive()
        release.set()
        worker.join(5)
        probe.join(5)
        self.assertFalse(still_blocked, "a chat waiting for the model must not freeze other requests")
        self.assertEqual(other["result"][0], 200)


# --------------------------------------------------------------------------
# The .env file
# --------------------------------------------------------------------------

class EnvFileTests(unittest.TestCase):
    def test_parse(self):
        text = "# comment\n\nOPENAI_API_KEY=abc\nexport OPENAI_MODEL = \"gpt-x\"\nQUOTED='a b'\nnot a line\nEMPTY=\n"
        self.assertEqual(config.parse_env(text),
                         {"OPENAI_API_KEY": "abc", "OPENAI_MODEL": "gpt-x", "QUOTED": "a b", "EMPTY": ""})

    def test_load_env_does_not_override_the_real_environment(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("PHARMACY_TEST_A=from-file\nPHARMACY_TEST_B=from-file\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"PHARMACY_TEST_A": "from-env"}):
                os.environ.pop("PHARMACY_TEST_B", None)
                self.assertTrue(config.load_env(path))
                self.assertEqual(os.environ["PHARMACY_TEST_A"], "from-env")
                self.assertEqual(os.environ["PHARMACY_TEST_B"], "from-file")
                os.environ.pop("PHARMACY_TEST_B", None)

    def test_a_missing_file_is_fine(self):
        self.assertFalse(config.load_env(Path("definitely") / "not" / ".env"))

    def test_a_file_saved_with_a_byte_order_mark_still_works(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_bytes(b"\xef\xbb\xbfPHARMACY_TEST_BOM=ok\r\n")  # what Notepad can produce
            with mock.patch.dict(os.environ):
                os.environ.pop("PHARMACY_TEST_BOM", None)
                self.assertTrue(config.load_env(path))
                self.assertEqual(os.environ.get("PHARMACY_TEST_BOM"), "ok")

    def test_a_utf16_file_is_reported_instead_of_crashing(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("OPENAI_API_KEY=abc\n", encoding="utf-16")  # what PowerShell's ">" can produce
            with self.assertLogs("pharmacy.agent", level="WARNING") as logs:
                self.assertFalse(config.load_env(path))
            self.assertIn("UTF-8", logs.output[0])

    def test_service_errors_are_described_without_leaking_their_text(self):
        for name, expected in [("AuthenticationError", "API key"), ("RateLimitError", "usage limit"),
                               ("APIConnectionError", "could not be reached"), ("NotFoundError", "OPENAI_MODEL"),
                               ("SomethingElse", "could not get an answer")]:
            exc = type(name, (Exception,), {})("secret details sk-1234")
            message = agent_module.describe_error(exc)
            self.assertIn(expected, message)
            self.assertNotIn("sk-1234", message)

    def test_the_model_can_be_changed_without_code(self):
        with mock.patch.dict(os.environ, {"OPENAI_MODEL": "gpt-test"}):
            self.assertEqual(config.model_name(), "gpt-test")
        with mock.patch.dict(os.environ, {"OPENAI_MODEL": ""}):
            self.assertEqual(config.model_name(), config.DEFAULT_MODEL)


if __name__ == "__main__":
    unittest.main()
