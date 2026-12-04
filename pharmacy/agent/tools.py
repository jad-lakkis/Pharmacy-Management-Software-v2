"""Tools the assistant can call (the counterpart of ``chat/tools.py`` in the ai-agent repo).

Each tool is a plain Python function plus a JSON description. Two rules keep
this safe in a pharmacy, where different people may see different things:

1. **Every tool runs as the signed-in user.** Tools call the same service
   methods as the screens, with that user as the actor, so the permission
   checks, validation and audit log are exactly the ones a click would hit.
   The assistant can never do more than the person using it.
2. **The model only sees the tools that user may use** (``tool_declarations``).
   That keeps it from trying things that would fail. It is not the security
   boundary: ``run_tool`` re-checks, and the services check again.

Write tools (marked ``writes=True``) change the database exactly as the
matching screen does: adding or editing a product, adding or removing stock,
receiving a delivery, adding a patient or a supplier, and so on. The change is
visible on every screen straight away, and it is audited twice: once by the
service, as if the user had clicked, and once as ``ASSISTANT_ACTION``.

Tools never decide anything clinical or financial. Verifying or dispensing a
prescription, resolving an alert, approving an order and taking a payment
stay with the people and screens built for them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional

from ..domain.enums import (
    AlertStatus,
    Permission as P,
    PrescriptionStatus,
    PurchaseOrderStatus,
    Role,
)
from ..domain.models import Patient, Prescription, Product, PurchaseOrder, User
from ..errors import ConflictError, IncompleteProductError, NotFoundError, PharmacyError, ValidationError
from ..services import PharmacyApp
from ..services.inventory import OPTIONAL_PRODUCT_FIELDS, PRODUCT_FIELD_LABELS
from ..services.refills import BRANCHES
from ..services.validation import require_int

log = logging.getLogger("pharmacy.agent")

# Long lists are cut so one answer stays small; the tool says how many exist.
MAX_ROWS = 25
MAX_PATIENT_ROWS = 10

# Shown by ``what_can_i_do`` so the assistant answers "can you approve this?" correctly.
# These are steps a person does on a screen if their role allows it; the assistant never does them.
PEOPLE_DO_ON_SCREENS = [
    "verify or dispense prescriptions",
    "resolve clinical alerts",
    "approve or reject purchase orders",
    "record payments or sales",
    "create or change users, roles or permissions",
    "create patient logins or reset passwords",
]


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict
    func: Callable[..., dict]
    needs: tuple[P, ...] = ()      # the user needs ANY of these permissions (empty: nobody in particular)
    staff_only: bool = False       # patient accounts never get it
    writes: bool = False           # changes data (recorded in the audit log as ASSISTANT_ACTION)


TOOLS: dict[str, Tool] = {}


def _str(description: str, **extra: Any) -> dict:
    return {"type": "string", "description": description, **extra}


def _int(description: str) -> dict:
    return {"type": "integer", "description": description}


def _bool(description: str) -> dict:
    return {"type": "boolean", "description": description}


def _schema(required: tuple[str, ...] | list[str] = (), **properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(required)}


def _tool(name: str, description: str, parameters: Optional[dict] = None, *,
          needs: tuple[P, ...] = (), staff_only: bool = False, writes: bool = False):
    def register(func: Callable[..., dict]) -> Callable[..., dict]:
        TOOLS[name] = Tool(name, description, parameters or _schema(), func, tuple(needs), staff_only, writes)
        return func
    return register


def is_available(app: PharmacyApp, user: User, tool: Tool) -> bool:
    if not user.active:
        return False
    if tool.staff_only and user.role == Role.PATIENT:
        return False
    if tool.needs and not any(app.access.has(user, permission) for permission in tool.needs):
        return False
    return True


def available_tools(app: PharmacyApp, user: User) -> list[Tool]:
    """The tools this particular user may use."""
    return [t for t in TOOLS.values() if is_available(app, user, t)]


def declaration(tool: Tool) -> dict:
    """The tool in the format the OpenAI Responses API expects."""
    return {"type": "function", "name": tool.name, "description": tool.description, "parameters": tool.parameters}


def tool_declarations(app: PharmacyApp, user: User) -> list[dict]:
    return [declaration(t) for t in available_tools(app, user)]


def run_tool(app: PharmacyApp, user: User, name: str, arguments: Any) -> dict:
    """Run one tool call for ``user`` and return a JSON-friendly dict.

    Never raises for expected problems: a refused permission, bad input or a
    business-rule error comes back as ``{"error": ...}`` so the model can
    explain it, as in ai-agent. Each call gets its own short transaction, so a
    failed tool leaves nothing half-written (and no lock is held while the
    model is thinking).
    """
    tool = TOOLS.get(name)
    if tool is None:
        return {"error": f"There is no tool called '{name}'."}
    if not is_available(app, user, tool):
        return {"error": f"Restricted access: '{name}' is not available to this user ({user.role.value.lower()}). "
                         "Start your reply with 'Restricted access:' and tell them plainly that their role cannot see or do this."}
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return {"error": "The tool arguments must be a JSON object."}
    properties = tool.parameters["properties"]
    unknown = sorted(set(arguments) - set(properties))
    if unknown:
        return {"error": f"Unknown argument(s) for {name}: {', '.join(unknown)}. Allowed: {', '.join(properties) or 'none'}."}
    missing = [key for key in tool.parameters["required"] if arguments.get(key) in (None, "")]
    if missing:
        return {"error": f"Missing required argument(s) for {name}: {', '.join(missing)}."}
    try:
        with app.transaction():
            result = tool.func(app, user, **arguments)
            if tool.writes:
                app.audit.record(user, "ASSISTANT_ACTION", "Assistant", None, {"tool": name, "arguments": arguments})
        return result
    except IncompleteProductError as exc:
        # The screens send the user to a form to fill these in; the assistant can offer the same.
        missing = [PRODUCT_FIELD_LABELS.get(f, f) for f in exc.extra["missing"]]
        hint = ("Tell the user which details are missing and offer to fill them in with update_product "
                "once they give you the values." if is_available(app, user, TOOLS["update_product"])
                else "Tell the user which details are missing and who can fill them in (a manager).")
        return {"error": exc.message, "medicine": exc.extra["product_name"], "missing_details": missing, "next_step": hint}
    except PharmacyError as exc:
        return {"error": exc.message}
    except Exception:  # a bug in a tool must not end the whole chat
        log.exception("assistant tool %s failed", name)
        return {"error": "Something went wrong while running this tool. Tell the user and suggest trying again."}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _money(cents: Optional[int]) -> Optional[str]:
    """Amounts are stored in cents; the model gets ready-made text so it never does the maths."""
    return None if cents is None else f"${cents / 100:.2f}"


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _date(value: Any, label: str) -> Optional[date]:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ValidationError(f"{label} must be a date written YYYY-MM-DD") from None


def _enum_value(enum_cls, value: Any, label: str) -> Optional[str]:
    if value in (None, ""):
        return None
    wanted = str(value).strip().upper()
    if wanted not in {e.value for e in enum_cls}:
        raise ValidationError(f"{label} must be one of: {', '.join(e.value for e in enum_cls)}")
    return wanted


def _cents(value: Any, label: str) -> Optional[int]:
    """A price the user typed ("12.50", "$12.5", 12) as whole cents, so the model never converts money itself."""
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValidationError(f"{label} must be an amount such as 12.50")
    text = str(value).strip().replace("$", "").replace(",", "").strip()
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise ValidationError(f"{label} must be an amount such as 12.50") from None
    if not amount.is_finite() or amount < 0:
        raise ValidationError(f"{label} must be zero or more")
    if amount != amount.quantize(Decimal("0.01")):
        raise ValidationError(f"{label} can have at most two decimals (cents)")
    return int(amount * 100)


def _cut(rows: list, limit: int = MAX_ROWS) -> dict:
    return {"total": len(rows), "shown": min(len(rows), limit)}


def _find_products(app: PharmacyApp, text: Any) -> list[Product]:
    """Match a medicine by name, ingredient, id or barcode (case-insensitive).

    Only used to turn what the user typed into ids; the data itself always
    comes back through a permission-checked service call.
    """
    query = str(text or "").strip().lower()
    if not query:
        raise ValidationError("a medicine name is required")
    products = app.repos.products.list()
    exact = [p for p in products if query in (p.name.lower(), f"{p.name} {p.strength}".lower(), p.id.lower(), p.gtin)]
    if exact:
        return exact
    return [p for p in products if query in p.name.lower() or any(query in i.lower() for i in p.ingredients)]


def _one_product(app: PharmacyApp, text: Any) -> Product:
    found = _find_products(app, text)
    if not found:
        raise NotFoundError(f"No medicine matches '{text}'.")
    if len(found) > 1:
        names = ", ".join(f"{p.name} {p.strength}" for p in found[:8])
        raise ValidationError(f"'{text}' matches several medicines: {names}. Ask the user which one they mean.")
    return found[0]


def _one_patient(app: PharmacyApp, user: User, text: Any) -> Patient:
    """Turn a typed name or id into one patient, without revealing more than the user's screens would.

    People with patient-read permission may search by name, phone, email or id and see birth dates
    to tell two patients apart. Everyone else (for example a cashier, who sees patient names on
    prescriptions) can only match on name or id, and gets names back: matching on phone or email
    would let them look up contact details they are not allowed to see.
    """
    query = str(text or "").strip()
    if not query:
        raise ValidationError("a patient name or id is required")
    may_search = app.access.has(user, P.PATIENT_READ)
    if may_search:
        found = app.patients.search_patients(user, query)
    else:
        lowered = query.lower()
        found = [p for p in app.repos.patients.list() if lowered in p.full_name.lower() or lowered == p.id.lower()]
    if not found:
        raise NotFoundError(f"No patient matches '{query}'.")
    if len(found) > 1:
        names = ", ".join((f"{p.full_name} (born {p.date_of_birth.isoformat()}, {p.id})" if may_search else p.full_name)
                          for p in found[:8])
        raise ValidationError(f"'{query}' matches several patients: {names}. Ask which one is meant"
                              + (", then use the id." if may_search else "."))
    return found[0]


def _product_label(product: Optional[Product], fallback: str = "") -> str:
    return f"{product.name} {product.strength}" if product else fallback


def _missing_details(product: Product) -> list[str]:
    """Product details left empty (the screens mark such a product 'Incomplete')."""
    return [PRODUCT_FIELD_LABELS[f] for f in OPTIONAL_PRODUCT_FIELDS
            if f != "max_daily_quantity" and getattr(product, f) is None]


def _one_supplier(app: PharmacyApp, user: User, text: Any):
    """One active supplier by (part of) its name; the list comes through the permission-checked service."""
    listed = app.suppliers.list_suppliers(user)
    query = str(text or "").strip().lower()
    if not query:
        raise ValidationError("a supplier name is required")
    matches = [s for s in listed if s.name.lower() == query] or [s for s in listed if query in s.name.lower()]
    if len(matches) != 1:
        names = ", ".join(s.name for s in listed) or "none"
        raise NotFoundError(f"'{text}' does not match exactly one listed supplier. Listed suppliers: {names}.")
    return matches[0]


def _patient_view(patient: Patient) -> dict:
    return {"id": patient.id, "name": patient.full_name, "date_of_birth": patient.date_of_birth.isoformat(),
            "phone": patient.phone, "email": patient.email, "address": patient.address}


def _rx_row(app: PharmacyApp, rx: Prescription) -> dict:
    patient = app.repos.patients.find(rx.patient_id)
    return {
        "id": rx.id,
        "patient": patient.full_name if patient else rx.patient_id,
        "medication": _product_label(app.repos.products.find(rx.product_id), rx.product_id),
        "quantity": rx.quantity,
        "status": rx.status.value,
        "written_date": rx.written_date.isoformat(),
        "refills_remaining": rx.refills_remaining,
    }


def _alert_view(alert) -> dict:
    view = {
        "id": alert.id,
        "prescription_id": alert.prescription_id,
        "type": alert.alert_type.value,
        "severity": alert.severity.value,
        "status": alert.status.value,
        "message": alert.message,
        "triggering_data": alert.triggering_data,
        "reference_basis": alert.reference_basis,
        "resolution": None,
    }
    if alert.resolution:
        view["resolution"] = {"outcome": alert.resolution.outcome.value, "rationale": alert.resolution.rationale,
                              "resolved_at": _iso(alert.resolution.resolved_at)}
    return view


def _po_view(po: PurchaseOrder) -> dict:
    return {
        "id": po.id,
        "supplier": po.supplier,
        "status": po.status.value,
        "created_at": _iso(po.created_at),
        "total": _money(po.total_cost_cents),
        "lines": [{
            "product": line.product_name,
            "suggested_quantity": line.suggested_quantity,
            "quantity": line.quantity,
            "unit_cost": _money(line.unit_cost_cents),
            "line_total": _money(line.quantity * line.unit_cost_cents),
        } for line in po.lines],
        "decision": ({"decision": po.decision.decision.value, "reason": po.decision.reason}
                     if po.decision else None),
    }


# --------------------------------------------------------------------------
# Everyone
# --------------------------------------------------------------------------

@_tool("what_can_i_do",
       "Describe the signed-in user: their role, the screens they can open and the tools you have for them. "
       "Use it when the user asks what they or you can do, or why something is not available.")
def what_can_i_do(app: PharmacyApp, user: User) -> dict:
    return {
        "name": user.display_name,
        "role": user.role.value,
        "screens": [{"name": t.label, "description": t.description} for t in app.access.dashboard(user)],
        "assistant_tools": [t.name for t in available_tools(app, user)],
        "done_by_people_on_screens_never_by_the_assistant": PEOPLE_DO_ON_SCREENS,
    }


# --------------------------------------------------------------------------
# Stock and products (inventory.view, inventory.alerts, staff)
# --------------------------------------------------------------------------

@_tool("check_stock",
       "Stock of one medicine: quantity on hand (non-expired), expired units still on the shelf, the reorder point "
       "and every lot with its expiry date. Use it for 'do we have X', 'how many X', 'when does X expire'.",
       _schema(["name"], name=_str("Medicine name or part of it, e.g. 'Amoxicillin'.")),
       needs=(P.INVENTORY_VIEW,))
def check_stock(app: PharmacyApp, user: User, name: str) -> dict:
    wanted = {p.id for p in _find_products(app, name)}
    if not wanted:
        raise NotFoundError(f"No medicine matches '{name}'.")
    rows = [r for r in app.inventory.stock_levels(user) if r["product"].id in wanted]
    return {"medicines": [{
        "medicine": _product_label(r["product"]),
        "on_hand": r["on_hand"],
        "expired_on_shelf": r["expired_on_shelf"],
        "reorder_point": r["reorder_point"],
        "below_reorder_point": r["below_reorder_point"],
        # Sellable lots first, in the order they leave the shelf (soonest expiry first); expired ones last.
        "lots": [{"lot_number": lot["lot_number"], "expiry_date": _iso(lot["expiry_date"]),
                  "quantity": lot["quantity_on_hand"], "expired": lot["expired"]}
                 for lot in r["lots"] if lot["quantity_on_hand"] > 0],
    } for r in rows[:MAX_ROWS]]}


@_tool("list_stock",
       "Every medicine with its quantity on hand and reorder point, lowest stock first. "
       "Use it for overviews such as 'what is running low'.",
       needs=(P.INVENTORY_VIEW,))
def list_stock(app: PharmacyApp, user: User) -> dict:
    rows = sorted(app.inventory.stock_levels(user), key=lambda r: (not r["below_reorder_point"], r["on_hand"]))
    return {
        **_cut(rows),
        "below_reorder_point": sum(1 for r in rows if r["below_reorder_point"]),
        "medicines": [{
            "medicine": _product_label(r["product"]),
            "on_hand": r["on_hand"],
            "reorder_point": r["reorder_point"],
            "below_reorder_point": r["below_reorder_point"],
        } for r in rows[:MAX_ROWS]],
    }


@_tool("product_info",
       "Catalogue details of a medicine: strength, form, active ingredients, selling price, whether it needs a "
       "prescription, its barcode and any details still missing. Use it for questions about price or what a product "
       "is, and to see the current values before changing a product.",
       _schema(["name"], name=_str("Medicine name or part of it.")),
       staff_only=True)
def product_info(app: PharmacyApp, user: User, name: str) -> dict:
    wanted = {p.id for p in _find_products(app, name)}
    if not wanted:
        raise NotFoundError(f"No medicine matches '{name}'.")
    # The purchase cost is commercial information: only people who buy or manage products see it.
    sees_cost = app.access.has(user, P.PURCHASE_VIEW) or app.access.has(user, P.PRODUCT_MANAGE)
    # Same rule as InventoryService.update_product: others may only fill in what is still empty.
    may_change = ("any detail" if app.access.has(user, P.PRODUCT_MANAGE)
                  else "only details that are still empty (missing_details); a manager changes the rest")
    medicines = []
    for p in app.inventory.list_products(user):
        if p.id not in wanted:
            continue
        info = {
            "medicine": _product_label(p),
            "dosage_form": p.dosage_form,
            "active_ingredients": p.ingredients,
            "selling_price": _money(p.unit_price_cents),
            "requires_prescription": p.requires_prescription,
            "barcode": p.gtin,
        }
        if sees_cost:
            info["default_purchase_cost"] = _money(p.unit_cost_cents)
            info["reorder_point"] = p.reorder_point
            info["safety_stock"] = p.safety_stock
            info["supplier_lead_time_days"] = p.lead_time_days
        info["max_units_per_day"] = p.max_daily_quantity
        info["missing_details"] = _missing_details(p)
        info["this_user_may_change"] = may_change
        medicines.append(info)
    return {"medicines": medicines[:MAX_ROWS]}


@_tool("stock_alerts",
       "Stock problems right now: out of stock, low stock, lots that are near expiry or already expired.",
       _schema(near_expiry_days=_int("Count a lot as near expiry when it expires within this many days. Default 90.")),
       needs=(P.INVENTORY_ALERTS,))
def stock_alerts(app: PharmacyApp, user: User, near_expiry_days: int = 90) -> dict:
    alerts = app.inventory.inventory_alerts(user, near_expiry_days)
    keep = ("type", "severity", "message", "product", "lot_number", "expiry_date", "days_left", "quantity", "on_hand")
    return {**_cut(alerts), "alerts": [{k: a[k] for k in keep if k in a} for a in alerts[:MAX_ROWS]]}


@_tool("receive_stock",
       "WRITE. Receive a delivery of one medicine into stock: the quantity is added to the lot (a new lot, or more "
       "units of a lot already recorded with the same expiry date). It needs the medicine, the lot number printed on "
       "the pack, the expiry date and the quantity. Ask the user for anything they did not give: never invent a lot "
       "number, an expiry date or a quantity. Only call it after the user has said yes.",
       _schema(
           ["name", "lot_number", "expiry_date", "quantity"],
           name=_str("Medicine name or part of it, e.g. 'Amoxicillin'."),
           lot_number=_str("Lot (batch) number printed on the pack, e.g. 'AB1234'."),
           expiry_date=_str("Expiry date printed on the pack, written YYYY-MM-DD."),
           quantity=_int("Number of units received."),
           supplier=_str("Who delivered it. Optional.")),
       needs=(P.INVENTORY_RECEIVE,), writes=True)
def receive_stock(app: PharmacyApp, user: User, name: str, lot_number: str, expiry_date: str, quantity: int,
                  supplier: Optional[str] = None) -> dict:
    app.access.require(user, P.INVENTORY_RECEIVE)  # same check as the screen, before anything is looked up
    product = _one_product(app, name)
    units = require_int(quantity, "quantity", 1, 100_000)
    lot = app.inventory.receive(user, product.id, lot_number, expiry_date, units, supplier, source="assistant")
    return {"received": {
        "medicine": _product_label(product),
        "lot_number": lot.lot_number,
        "expiry_date": lot.expiry_date.isoformat(),
        "units_added": units,
        "units_in_this_lot_now": lot.quantity_on_hand,
    }, "units_on_hand_now": app.inventory.on_hand(product.id)}



# --------------------------------------------------------------------------
# Changing the catalogue (Products screen) and stock (Modify stock screen)
# --------------------------------------------------------------------------

# Product details the assistant can set, by the name the model uses -> (Product field, kind of value).
# The model sends a list of {"detail", "value"} pairs rather than one argument per detail: given many
# optional arguments, models tend to fill every one with a default (0, false, ""), which would silently
# overwrite real values. With pairs, only the details it names can change.
_PRODUCT_DETAILS = {
    "selling_price": ("unit_price_cents", "money"),
    "purchase_cost": ("unit_cost_cents", "money"),
    "name": ("name", "text"),
    "strength": ("strength", "text"),
    "dosage_form": ("dosage_form", "text"),
    "active_ingredients": ("ingredients", "list"),
    "barcode": ("gtin", "text"),
    "requires_prescription": ("requires_prescription", "yes_no"),
    "reorder_point": ("reorder_point", "int"),
    "safety_stock": ("safety_stock", "int"),
    "lead_time_days": ("lead_time_days", "int"),
    "max_units_per_day": ("max_daily_quantity", "int"),
}
_MONEY_FIELDS = {"unit_price_cents", "unit_cost_cents"}
_YES, _NO = ("yes", "true", "y", "1"), ("no", "false", "n", "0")


def _detail_value(detail: str, value: Any) -> Any:
    field_name, kind = _PRODUCT_DETAILS[detail]
    label = detail.replace("_", " ")
    if kind == "money":
        return _cents(value, label)
    if kind == "int":
        return require_int(value, label)  # the service checks the allowed range
    if kind == "list":
        return value if isinstance(value, list) else [v for v in str(value).split(",") if v.strip()]
    if kind == "yes_no":
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text not in _YES + _NO:
            raise ValidationError(f"{label} must be yes or no")
        return text in _YES
    return value


def _product_changes(pairs: Any, allowed: tuple[str, ...]) -> dict:
    """[{"detail": ..., "value": ...}] -> {Product field: value}."""
    if pairs in (None, ""):
        return {}
    if not isinstance(pairs, list) or not all(isinstance(p, dict) for p in pairs):
        raise ValidationError('changes must be a list of {"detail": ..., "value": ...}')
    changes: dict[str, Any] = {}
    for pair in pairs:
        detail = str(pair.get("detail", "")).strip().lower()
        if detail not in allowed:
            raise ValidationError(f"unknown detail '{detail}'. Allowed: {', '.join(allowed)}")
        field_name = _PRODUCT_DETAILS[detail][0]
        if field_name in changes:
            raise ValidationError(f"{detail} is given twice")
        changes[field_name] = _detail_value(detail, pair.get("value"))
    return changes


def _details_schema(allowed: tuple[str, ...], description: str) -> dict:
    return {"type": "array", "description": description, "items": {
        "type": "object",
        "properties": {
            "detail": _str("Which detail.", enum=list(allowed)),
            "value": _str("The new value, as the user said it. Prices in dollars such as '12.50'; "
                          "requires_prescription 'yes' or 'no'; several active ingredients separated by commas."),
        },
        "required": ["detail", "value"],
    }}


def _shown(field_name: str, value: Any) -> Any:
    return _money(value) if field_name in _MONEY_FIELDS else value


_ADD_EXTRA_DETAILS = ("dosage_form", "barcode", "purchase_cost", "reorder_point", "safety_stock", "lead_time_days",
                      "max_units_per_day")


@_tool("add_product",
       "WRITE. Add a new medicine to the catalogue (the Products screen). Name, active ingredients, strength, "
       "selling price and whether it needs a prescription are required: ask for any the user did not give. "
       "Other details are optional; put in other_details only the ones the user gave. Never invent a value. "
       "Only call it after the user has said yes.",
       _schema(["name", "active_ingredients", "strength", "selling_price", "requires_prescription"],
               name=_str("Medicine name without the strength, e.g. 'Metformin'."),
               active_ingredients={"type": "array", "items": {"type": "string"},
                                   "description": "Active ingredients, e.g. ['metformin']."},
               strength=_str("Strength, e.g. '850 mg'."),
               selling_price=_str("Customer price per unit in dollars, as the user said it, e.g. '0.25'."),
               requires_prescription=_bool("true if it may only be sold on a prescription, false for over the counter."),
               other_details=_details_schema(_ADD_EXTRA_DETAILS, "Only details the user gave. Leave out otherwise.")),
       needs=(P.PRODUCT_MANAGE,), writes=True)
def add_product(app: PharmacyApp, user: User, name: str, active_ingredients: Any, strength: str, selling_price: Any,
                requires_prescription: Any, other_details: Optional[list] = None) -> dict:
    app.access.require(user, P.PRODUCT_MANAGE)
    fields = _product_changes(other_details, _ADD_EXTRA_DETAILS)
    fields.update(_product_changes([
        {"detail": "active_ingredients", "value": active_ingredients},
        {"detail": "selling_price", "value": selling_price},
        {"detail": "requires_prescription", "value": requires_prescription},
    ], ("active_ingredients", "selling_price", "requires_prescription")))
    wanted = f"{str(name).strip()} {str(strength).strip()}".lower()
    twin = next((p for p in app.repos.products.list() if _product_label(p).lower() == wanted), None)
    if twin:
        raise ConflictError(f"{_product_label(twin)} is already in the catalogue. Use update_product to change it.")
    product = app.inventory.add_product(
        user, name, fields.get("gtin"), fields["ingredients"], strength, fields.get("dosage_form"),
        fields["unit_price_cents"], fields.get("unit_cost_cents"), fields["requires_prescription"],
        fields.get("reorder_point"), fields.get("safety_stock"), fields.get("lead_time_days"),
        fields.get("max_daily_quantity"))
    return {"added": {
        "medicine": _product_label(product),
        "active_ingredients": product.ingredients,
        "selling_price": _money(product.unit_price_cents),
        "requires_prescription": product.requires_prescription,
        "dosage_form": product.dosage_form,
        "barcode": product.gtin,
    }, "missing_details": _missing_details(product),
        "note": "It has no stock yet. Stock is added by receiving a delivery or on the Modify stock screen."}


@_tool("update_product",
       "WRITE. Change details of a medicine already in the catalogue, such as its selling price, purchase cost, "
       "reorder point or barcode. List in changes only the details the user asked to change. People who do not "
       "manage products may only fill in details that are still empty: look the product up with product_info "
       "first, which says what this user may change and the current values, and do not offer a change they may "
       "not make. Tell the user the current value and the new one. Only call it after the user has said yes.",
       _schema(["name", "changes"],
               name=_str("The medicine to change, by its current name and strength, e.g. 'Amoxicillin 500 mg'."),
               changes=_details_schema(tuple(_PRODUCT_DETAILS),
                                       "One entry per detail to change. 'name' renames the medicine.")),
       staff_only=True, writes=True)
def update_product(app: PharmacyApp, user: User, name: str, changes: Any) -> dict:
    app.access.require_staff(user)
    product = _one_product(app, name)
    fields = _product_changes(changes, tuple(_PRODUCT_DETAILS))
    if not fields:
        raise ValidationError("say what to change (for example the selling price)")
    before = {k: getattr(product, k) for k in fields}
    updated = app.inventory.update_product(user, product.id, **fields)
    changed = {PRODUCT_FIELD_LABELS[k]: {"from": _shown(k, before[k]), "to": _shown(k, getattr(updated, k))}
               for k in fields if before[k] != getattr(updated, k)}
    result = {"medicine": _product_label(updated), "changed": changed, "missing_details": _missing_details(updated)}
    if not changed:
        result["note"] = "Nothing changed: these details already had these values."
    return result


@_tool("add_stock",
       "WRITE. Add units straight to stock without a delivery or purchase order (the Modify stock screen), for "
       "example stock found in the back room or a count correction. For a delivery from a supplier use "
       "receive_stock instead if you have it. Needs the medicine, lot number, expiry date and quantity: ask for "
       "anything missing and never invent them. Only call it after the user has said yes.",
       _schema(["name", "lot_number", "expiry_date", "quantity"],
               name=_str("Medicine name or part of it."),
               lot_number=_str("Lot (batch) number printed on the pack."),
               expiry_date=_str("Expiry date printed on the pack, written YYYY-MM-DD."),
               quantity=_int("Number of units to add."),
               note=_str("Why the stock is added. Optional.")),
       needs=(P.INVENTORY_ADJUST,), writes=True)
def add_stock(app: PharmacyApp, user: User, name: str, lot_number: str, expiry_date: str, quantity: int,
              note: Optional[str] = None) -> dict:
    app.access.require(user, P.INVENTORY_ADJUST)
    product = _one_product(app, name)
    lot = app.inventory.add_stock(user, product.id, lot_number, expiry_date, quantity, note)
    return {"added": {"medicine": _product_label(product), "lot_number": lot.lot_number,
                      "expiry_date": lot.expiry_date.isoformat(), "units_added": require_int(quantity, "quantity", 1, 100_000),
                      "units_in_this_lot_now": lot.quantity_on_hand},
            "units_on_hand_now": app.inventory.on_hand(product.id)}


@_tool("remove_stock",
       "WRITE. Take units out of stock (the Modify stock screen), for example damaged, expired or returned stock, "
       "or a count correction. With a lot number the units come from that lot (expired lots too); without one "
       "they come from the sellable lots that expire soonest. A reason is required: ask for it. "
       "Only call it after the user has said yes.",
       _schema(["name", "quantity", "reason"],
               name=_str("Medicine name or part of it."),
               quantity=_int("Number of units to remove."),
               reason=_str("Why, e.g. 'Damaged', 'Expired', 'Count correction', 'Returned to supplier'."),
               lot_number=_str("Only from this lot. Optional.")),
       needs=(P.INVENTORY_ADJUST,), writes=True)
def remove_stock(app: PharmacyApp, user: User, name: str, quantity: int, reason: str,
                 lot_number: Optional[str] = None) -> dict:
    app.access.require(user, P.INVENTORY_ADJUST)
    product = _one_product(app, name)
    lot_id = None
    if lot_number:
        wanted = str(lot_number).strip().upper()
        lot = next((l for l in app.repos.lots.for_product(product.id) if l.lot_number.upper() == wanted), None)
        if lot is None:
            raise NotFoundError(f"{_product_label(product)} has no lot {lot_number}.")
        lot_id = lot.id
    result = app.inventory.remove_stock(user, product.id, quantity, reason, lot_id)
    return {"removed": {"medicine": _product_label(product), "units": result["quantity"], "reason": reason,
                        "from_lots": [{"lot_number": a.lot_number, "units": a.quantity} for a in result["allocations"]]},
            "sellable_units_left": result["on_hand"]}

# --------------------------------------------------------------------------
# Purchasing (purchasing.view)
# --------------------------------------------------------------------------

@_tool("reorder_suggestions",
       "Medicines that should be reordered, with the numbers behind each suggestion (usage, on hand, on order, "
       "target) and an explanation. Products with missing purchasing details are listed with what is missing. "
       "Use it for 'what should we order'.",
       _schema(include_all=_bool("true to list every medicine, not only the ones that need reordering.")),
       needs=(P.PURCHASE_VIEW,))
def reorder_suggestions(app: PharmacyApp, user: User, include_all: bool = False) -> dict:
    rows = app.purchasing.suggestions(user, bool(include_all))
    suggestions = []
    for r in rows[:MAX_ROWS]:
        if r["incomplete"]:  # no calculation until someone fills in the product's purchasing details
            suggestions.append({"medicine": r["product"], "needs_reorder": False, "on_hand": r["on_hand"],
                                "missing_details": [PRODUCT_FIELD_LABELS[f] for f in r["missing"]],
                                "explanation": r["explanation"]})
            continue
        suggestions.append({
            "medicine": r["product"],
            "needs_reorder": r["triggered"],
            "on_hand": r["on_hand"],
            "on_order": r["on_order"],
            "already_in_pending_orders": r["pending_approval"],
            "reorder_point": r["reorder_point"],
            "suggested_quantity": r["suggested_quantity"],
            "estimated_cost_at_default_cost": _money(r["estimated_cost_cents"]),
            "explanation": r["explanation"],
        })
    return {**_cut(rows), "suggestions": suggestions}


@_tool("list_purchase_orders",
       "Purchase orders with their lines, totals and decision. Optionally only one status.",
       _schema(status=_str("Only orders in this status.", enum=[s.value for s in PurchaseOrderStatus])),
       needs=(P.PURCHASE_VIEW,))
def list_purchase_orders(app: PharmacyApp, user: User, status: Optional[str] = None) -> dict:
    orders = app.purchasing.list_purchase_orders(user, _enum_value(PurchaseOrderStatus, status, "status"))
    return {**_cut(orders), "orders": [_po_view(po) for po in orders[:MAX_ROWS]]}


@_tool("list_suppliers",
       "Active suppliers with contact details and the price list of each.",
       needs=(P.PURCHASE_VIEW,))
def list_suppliers(app: PharmacyApp, user: User) -> dict:
    suppliers = app.suppliers.list_suppliers(user)
    return {**_cut(suppliers), "suppliers": [{
        "name": s.name,
        "contact": s.contact_name,
        "phone": s.phone,
        "email": s.email,
        "address": s.address,
        "price_list": [{"medicine": p.product_name, "unit_cost": _money(p.unit_cost_cents)} for p in s.prices],
    } for s in suppliers[:MAX_ROWS]]}


@_tool("draft_purchase_order",
       "WRITE. Draft a purchase order from the current reorder suggestions. The order is created as 'Pending approval': "
       "nothing is ordered until a manager or owner approves it. With a supplier, medicines on its price list use its "
       "price and the others use their default cost. Only call it after the user has said yes.",
       _schema(
           product_names={"type": "array", "items": {"type": "string"},
                          "description": "Medicines to order. Leave out to include everything that needs reordering."},
           supplier_name=_str("A listed supplier. Leave out to use the default supplier and default costs.")),
       needs=(P.PURCHASE_VIEW,), writes=True)
def draft_purchase_order(app: PharmacyApp, user: User, product_names: Optional[list] = None,
                         supplier_name: Optional[str] = None) -> dict:
    if product_names is not None and not isinstance(product_names, list):
        raise ValidationError("product_names must be a list of medicine names")
    product_ids = [_one_product(app, n).id for n in (product_names or [])]
    supplier = _one_supplier(app, user, supplier_name) if supplier_name else None
    po = app.purchasing.create_purchase_order(
        user, product_ids or None, supplier.name if supplier else "Default supplier", supplier.id if supplier else None)
    return {"purchase_order": _po_view(po),
            "note": "Drafted and waiting for approval. A manager or owner must approve it on the Purchase orders screen."}



@_tool("add_supplier",
       "WRITE. Add a supplier to the supplier directory. Only the name is required. Only call it after the user "
       "has said yes.",
       _schema(["name"], name=_str("Supplier (company) name."), contact_name=_str("Contact person. Optional."),
               phone=_str("Phone. Optional."), email=_str("Email. Optional."), address=_str("Address. Optional.")),
       needs=(P.PURCHASE_DECIDE,), writes=True)
def add_supplier(app: PharmacyApp, user: User, name: str, contact_name: Optional[str] = None,
                 phone: Optional[str] = None, email: Optional[str] = None, address: Optional[str] = None) -> dict:
    supplier = app.suppliers.create_supplier(user, name, contact_name, phone, email, address)
    return {"added": {"name": supplier.name, "contact": supplier.contact_name, "phone": supplier.phone,
                      "email": supplier.email, "address": supplier.address}}


@_tool("set_supplier_price",
       "WRITE. Set what a supplier charges per unit of a medicine (its price list), adding the medicine to the "
       "list if needed. This is the supplier's cost, not the customer price: for the customer price use "
       "update_product. Only call it after the user has said yes.",
       _schema(["supplier", "name", "unit_cost"],
               supplier=_str("A listed supplier, by name."),
               name=_str("Medicine name or part of it."),
               unit_cost=_str("Cost per unit in dollars, exactly as the user said it, e.g. '0.35'.")),
       needs=(P.PURCHASE_DECIDE,), writes=True)
def set_supplier_price(app: PharmacyApp, user: User, supplier: str, name: str, unit_cost: Any) -> dict:
    app.access.require(user, P.PURCHASE_DECIDE)
    found = _one_supplier(app, user, supplier)
    product = _one_product(app, name)
    previous = app.suppliers.price_for(found, product.id)
    cents = _cents(unit_cost, "unit cost")
    if cents is None:
        raise ValidationError("unit cost is required")
    updated = app.suppliers.set_price(user, found.id, product.id, cents)
    return {"supplier": updated.name, "medicine": _product_label(product),
            "unit_cost": {"from": _money(previous), "to": _money(cents)}}

# --------------------------------------------------------------------------
# Patients and prescriptions
# --------------------------------------------------------------------------

@_tool("search_patients",
       "Find patients by name, phone, email or id. Returns contact details only, no clinical data.",
       _schema(["query"], query=_str("Part of the name, phone, email, or the patient id.")),
       needs=(P.PATIENT_READ,))
def search_patients(app: PharmacyApp, user: User, query: str) -> dict:
    found = app.patients.search_patients(user, query)
    return {**_cut(found, MAX_PATIENT_ROWS), "patients": [{
        "id": p.id, "name": p.full_name, "date_of_birth": p.date_of_birth.isoformat(),
        "phone": p.phone, "email": p.email,
    } for p in found[:MAX_PATIENT_ROWS]]}



@_tool("add_patient",
       "WRITE. Register a new patient (first name, last name and date of birth required; phone, email and address "
       "optional). Allergies are recorded by staff on the patient screen, not by you. Only call it after the user "
       "has said yes.",
       _schema(["first_name", "last_name", "date_of_birth"],
               first_name=_str("First name."), last_name=_str("Last name."),
               date_of_birth=_str("Date of birth, written YYYY-MM-DD."),
               phone=_str("Phone. Optional."), email=_str("Email. Optional."), address=_str("Address. Optional.")),
       needs=(P.PATIENT_WRITE,), writes=True)
def add_patient(app: PharmacyApp, user: User, first_name: str, last_name: str, date_of_birth: str,
                phone: Optional[str] = None, email: Optional[str] = None, address: Optional[str] = None) -> dict:
    patient = app.patients.create_patient(user, first_name, last_name, date_of_birth, phone, email, address)
    return {"added": _patient_view(patient)}


@_tool("update_patient",
       "WRITE. Change a patient's details: name, date of birth, phone, email or address. Give only the details to "
       "change. Only call it after the user has said yes.",
       _schema(["patient"],
               patient=_str("The patient's current name or id."),
               first_name=_str("New first name."), last_name=_str("New last name."),
               date_of_birth=_str("New date of birth, YYYY-MM-DD."),
               phone=_str("New phone."), email=_str("New email."), address=_str("New address.")),
       needs=(P.PATIENT_WRITE,), writes=True)
def update_patient(app: PharmacyApp, user: User, patient: str, **details: Any) -> dict:
    app.access.require(user, P.PATIENT_WRITE)
    target = _one_patient(app, user, patient)
    changes = {k: v for k, v in details.items() if v not in (None, "")}
    if not changes:
        raise ValidationError("say which details to change")
    before = _patient_view(target)
    updated = _patient_view(app.patients.update_patient(user, target.id, **changes))
    changed = {k: {"from": before[k], "to": updated[k]}
               for k in ("name", "date_of_birth", "phone", "email", "address") if before[k] != updated[k]}
    result = {"patient": updated["name"], "id": updated["id"], "changed": changed}
    if not changed:
        result["note"] = "Nothing changed: these details already had these values."
    return result

@_tool("patient_clinical_profile",
       "A patient's allergies and medication history. Viewing it is written to the audit log. "
       "Use it before talking about what a patient is allergic to or takes.",
       _schema(["patient"], patient=_str("The patient's name or id.")),
       needs=(P.CLINICAL_READ,))
def patient_clinical_profile(app: PharmacyApp, user: User, patient: str) -> dict:
    target = _one_patient(app, user, patient)
    profile = app.patients.clinical_profile(user, target.id)
    history = profile["medication_history"]
    return {
        "patient": {"id": target.id, "name": target.full_name, "date_of_birth": target.date_of_birth.isoformat()},
        "allergies": [{"substance": a.substance, "reaction": a.reaction, "severity": a.severity.value}
                      for a in profile["allergies"]],
        "medication_history": history[:15],
        "medication_history_total": len(history),
    }


@_tool("list_prescriptions",
       "Prescriptions, newest first, optionally only one status or one patient.",
       _schema(
           status=_str("Only prescriptions in this status.", enum=[s.value for s in PrescriptionStatus]),
           patient=_str("Only this patient's prescriptions (name or id).")),
       needs=(P.RX_VIEW,))
def list_prescriptions(app: PharmacyApp, user: User, status: Optional[str] = None,
                       patient: Optional[str] = None) -> dict:
    patient_id = _one_patient(app, user, patient).id if patient else None
    rows = app.prescriptions.list(user, _enum_value(PrescriptionStatus, status, "status"), patient_id)
    return {**_cut(rows), "prescriptions": [_rx_row(app, rx) for rx in rows[:MAX_ROWS]]}


@_tool("get_prescription",
       "One prescription in detail: directions, status history, what the signed-in user may do next with it and, "
       "for pharmacists, its clinical alerts and anything blocking verification.",
       _schema(["prescription_id"], prescription_id=_str("The prescription id, e.g. RX-1042.")),
       needs=(P.RX_VIEW,))
def get_prescription(app: PharmacyApp, user: User, prescription_id: str) -> dict:
    rx = app.prescriptions.get(user, str(prescription_id).strip().upper())
    prescriber = app.repos.prescribers.find(rx.prescriber_id)
    detail = {
        **_rx_row(app, rx),
        "prescriber": prescriber.name if prescriber else rx.prescriber_id,
        "directions": rx.directions,
        "quantity_per_day": rx.daily_quantity,
        "refills_authorized": rx.refills_authorized,
        "refills_used": rx.refills_used,
        "dispensed_at": _iso(rx.dispensed_at),
        "history": [{"to": c.to_status.value, "at": _iso(c.at), "note": c.note} for c in rx.status_history[-10:]],
        "user_can_move_to": [s.value for s in app.prescriptions.allowed_transitions(user, rx)],
    }
    if app.access.has(user, P.RX_VERIFY) or app.access.has(user, P.ALERT_RESOLVE):
        alerts = [a for a in app.repos.alerts.for_prescription(rx.id) if a.status != AlertStatus.SUPERSEDED]
        detail["clinical_alerts"] = [_alert_view(a) for a in alerts]
        detail["verification_blockers"] = app.prescriptions.verification_blockers(rx)
    return detail


@_tool("verification_queue",
       "Prescriptions waiting for pharmacist verification, oldest first, with their open alerts and what blocks verification.",
       needs=(P.RX_VERIFY,))
def verification_queue(app: PharmacyApp, user: User) -> dict:
    queue = app.prescriptions.verification_queue(user)
    return {**_cut(queue), "queue": [{
        **_rx_row(app, item["prescription"]),
        "open_alerts": item["open_alerts"],
        "can_be_verified_now": item["can_verify"],
        "blockers": item["blockers"],
        "alerts": [_alert_view(a) for a in item["alerts"]],
    } for item in queue[:MAX_ROWS]]}


@_tool("list_clinical_alerts",
       "Clinical alerts (allergy, interaction, duplicate therapy, dose limit) with the data that triggered each and its reference.",
       _schema(
           prescription_id=_str("Only alerts of this prescription."),
           status=_str("Only alerts in this status. Default OPEN.", enum=[s.value for s in AlertStatus])),
       needs=(P.ALERT_RESOLVE, P.RX_VERIFY))
def list_clinical_alerts(app: PharmacyApp, user: User, prescription_id: Optional[str] = None,
                         status: Optional[str] = "OPEN") -> dict:
    rx_id = str(prescription_id).strip().upper() if prescription_id else None
    alerts = app.alerts.list_alerts(user, rx_id, _enum_value(AlertStatus, status, "status"))
    return {**_cut(alerts), "alerts": [_alert_view(a) for a in alerts[:MAX_ROWS]]}


@_tool("refill_review_queue",
       "Refill requests from patients waiting for pharmacist review.",
       needs=(P.REFILL_REVIEW,))
def refill_review_queue(app: PharmacyApp, user: User) -> dict:
    queue = app.refills.review_queue(user)
    return {**_cut(queue), "requests": [{
        "id": r["id"], "patient": r["patient"], "medication": r["medication"],
        "pickup_branch": r["pickup_branch"], "status": r["status"], "created_at": r["created_at"],
        "refills_remaining": r["refills_remaining"], "patient_note": r["patient_note"],
    } for r in queue[:MAX_ROWS]]}


# --------------------------------------------------------------------------
# Cashier (sales.record) and reports (reports.view)
# --------------------------------------------------------------------------

@_tool("payable_orders",
       "Dispensed prescriptions that have not been paid for yet, with the amount due.",
       needs=(P.SALES_RECORD,))
def payable_orders(app: PharmacyApp, user: User) -> dict:
    rows = app.sales.payable_orders(user)
    return {**_cut(rows), "orders": [{
        "prescription_id": r["prescription_id"], "patient": r["patient"], "medication": r["medication"],
        "quantity": r["quantity"], "unit_price": _money(r["unit_price_cents"]), "amount_due": _money(r["total_cents"]),
        "dispensed_at": r["dispensed_at"],
    } for r in rows[:MAX_ROWS]]}


@_tool("find_receipt",
       "Look up a receipt by its number, e.g. R-20261101-00007.",
       _schema(["receipt_number"], receipt_number=_str("The receipt number.")),
       needs=(P.SALES_RECORD, P.REPORTS_VIEW))
def find_receipt(app: PharmacyApp, user: User, receipt_number: str) -> dict:
    r = app.sales.receipt(user, str(receipt_number).strip())
    return {
        "receipt_number": r["receipt_number"], "issued_at": r["issued_at"], "cashier": r["cashier"],
        "patient": r["patient"], "prescription_ids": r["prescription_ids"],
        "lines": [{"description": l["description"], "quantity": l["quantity"],
                   "unit_price": _money(l["unit_price_cents"]), "total": _money(l["total_cents"])} for l in r["lines"]],
        "total": _money(r["total_cents"]), "payment_method": r["method"],
        "amount_tendered": _money(r["amount_tendered_cents"]), "change": _money(r["change_cents"]),
    }


@_tool("sales_report",
       "Sales totals for a date range: number of sales, total, split by payment method and by day, and top products. "
       "Defaults to the current month.",
       _schema(start_date=_str("First day, YYYY-MM-DD."), end_date=_str("Last day, YYYY-MM-DD.")),
       needs=(P.REPORTS_VIEW,))
def sales_report(app: PharmacyApp, user: User, start_date: Optional[str] = None, end_date: Optional[str] = None) -> dict:
    r = app.reports.sales_report(user, _date(start_date, "start_date"), _date(end_date, "end_date"))
    return {
        "from": r["start"], "to": r["end"], "transactions": r["transactions"], "total": _money(r["total_cents"]),
        "prescription_sales": r["prescription_sales"], "over_the_counter_sales": r["otc_sales"],
        "by_payment_method": {k: _money(v) for k, v in r["by_method_cents"].items()},
        "by_day": {k: _money(v) for k, v in list(r["by_day_cents"].items())[-31:]},
        "top_products": r["top_products"],
    }


@_tool("operations_summary",
       "Pharmacy-wide snapshot: prescriptions by status, average hours to dispense, open alerts, stock problems, "
       "pending purchase orders and open refill requests.",
       needs=(P.REPORTS_VIEW,))
def operations_summary(app: PharmacyApp, user: User) -> dict:
    return app.reports.operations_summary(user)


# --------------------------------------------------------------------------
# Patient self-service (refills.request): a patient sees only their own records
# --------------------------------------------------------------------------

@_tool("my_refillable_prescriptions",
       "The signed-in patient's own prescriptions that can be refilled, with refills left and, if not, why not.",
       needs=(P.REFILL_REQUEST,))
def my_refillable_prescriptions(app: PharmacyApp, user: User) -> dict:
    return {"prescriptions": app.refills.refillable_prescriptions(user)}


@_tool("my_refill_requests",
       "The signed-in patient's refill requests with their current stage and timeline.",
       needs=(P.REFILL_REQUEST,))
def my_refill_requests(app: PharmacyApp, user: User) -> dict:
    return {"refill_requests": app.refills.my_refills(user)}


@_tool("track_my_orders",
       "The signed-in patient's prescription orders with the stage each one has reached (received, being prepared, "
       "ready for pickup...).",
       needs=(P.REFILL_REQUEST,))
def track_my_orders(app: PharmacyApp, user: User) -> dict:
    return {"orders": app.refills.track_orders(user)}


@_tool("request_refill",
       "WRITE. Request a refill of one of the signed-in patient's own prescriptions. Ask which pickup branch they "
       "want and only call it after they have said yes.",
       _schema(["prescription_id", "pickup_branch"],
               prescription_id=_str("The prescription id, e.g. RX-1042."),
               pickup_branch=_str("Where the patient will collect it.", enum=list(BRANCHES)),
               note=_str("Optional note for the pharmacist.")),
       needs=(P.REFILL_REQUEST,), writes=True)
def request_refill(app: PharmacyApp, user: User, prescription_id: str, pickup_branch: str,
                   note: Optional[str] = None) -> dict:
    refill = app.refills.request_refill(user, str(prescription_id).strip().upper(), pickup_branch, note)
    return {"refill_request": app.refills.get_refill(user, refill.id)}


@_tool("cancel_refill",
       "WRITE. Cancel one of the signed-in patient's refill requests. Only possible before the pharmacy starts reviewing "
       "it. Only call it after the patient has said yes.",
       _schema(["refill_id"], refill_id=_str("The refill request id, e.g. RF-003.")),
       needs=(P.REFILL_REQUEST,), writes=True)
def cancel_refill(app: PharmacyApp, user: User, refill_id: str) -> dict:
    refill = app.refills.cancel_refill(user, str(refill_id).strip().upper())
    return {"refill_request": app.refills.get_refill(user, refill.id)}


# --------------------------------------------------------------------------
# Same names as ai-agent, for anyone reading both repositories side by side
# --------------------------------------------------------------------------

TOOL_DECLARATIONS = [declaration(t) for t in TOOLS.values()]
TOOL_FUNCTIONS = {name: t.func for name, t in TOOLS.items()}
