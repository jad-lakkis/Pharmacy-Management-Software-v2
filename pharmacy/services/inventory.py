"""Products, receiving by scan (US5.1) and stock alerts (US5.2)."""

from dataclasses import asdict
from datetime import date
from typing import Any, Optional

from ..domain.enums import MovementReason, Permission
from ..domain.models import InventoryLot, LotAllocation, Product, StockMovement, User
from ..errors import ConflictError, IncompleteProductError, NotFoundError, PermissionDeniedError, ValidationError
from . import barcode
from .context import Service, new_id
from .stock_queue import StockQueue
from .validation import optional_text, require_date, require_int, require_text

P = Permission
DEFAULT_NEAR_EXPIRY_DAYS = 90

REQUIRED_PRODUCT_FIELDS = ("name", "ingredients", "strength", "unit_price_cents")
OPTIONAL_PRODUCT_FIELDS = ("gtin", "dosage_form", "unit_cost_cents", "requires_prescription", "reorder_point",
                           "safety_stock", "lead_time_days", "max_daily_quantity")
PRODUCT_FIELD_LABELS = {
    "name": "name", "ingredients": "active ingredients", "strength": "strength",
    "unit_price_cents": "customer price", "gtin": "barcode (GTIN)", "dosage_form": "dosage form",
    "unit_cost_cents": "default purchase cost", "requires_prescription": "prescription requirement",
    "reorder_point": "reorder point", "safety_stock": "safety stock", "lead_time_days": "supplier lead time",
    "max_daily_quantity": "max units per day",
}
# Details each workflow needs before it can use a product.
NEEDED_FOR_PURCHASING = ("unit_cost_cents", "reorder_point", "safety_stock", "lead_time_days")
NEEDED_FOR_PRESCRIBING = ("dosage_form",)


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


class InventoryService(Service):
    # ---- products --------------------------------------------------------
    def add_product(
        self,
        actor: Optional[User],
        name: str,
        gtin: Optional[str] = None,
        ingredients: Optional[list[str]] = None,
        strength: Optional[str] = None,
        dosage_form: Optional[str] = None,
        unit_price_cents: Optional[int] = None,
        unit_cost_cents: Optional[int] = None,
        requires_prescription: bool = True,
        reorder_point: Optional[int] = None,
        safety_stock: Optional[int] = None,
        lead_time_days: Optional[int] = None,
        max_daily_quantity: Optional[int] = None,
    ) -> Product:
        """Add a medicine. Only name, active ingredients, strength and
        customer price are required; other details may stay empty.
        ``actor=None`` is only for bootstrap seeding."""
        if actor is not None:
            self.access.require(actor, P.PRODUCT_MANAGE)
        raw = {
            "name": name, "gtin": gtin, "ingredients": ingredients, "strength": strength,
            "dosage_form": dosage_form, "unit_price_cents": unit_price_cents, "unit_cost_cents": unit_cost_cents,
            "requires_prescription": requires_prescription, "reorder_point": reorder_point,
            "safety_stock": safety_stock, "lead_time_days": lead_time_days, "max_daily_quantity": max_daily_quantity,
        }
        for key in REQUIRED_PRODUCT_FIELDS:
            if _blank(raw[key]) or raw[key] == []:
                raise ValidationError(f"{PRODUCT_FIELD_LABELS[key]} is required")
        fields = self._clean_product_fields({k: v for k, v in raw.items() if not _blank(v)})
        product = Product(id=new_id("PRD"), **fields)
        self.repos.products.add(product)
        self.audit.record(actor, "PRODUCT_CREATED", "Product", product.id,
                          {"name": product.name, "gtin": product.gtin,
                           "missing": self.missing_fields(product, OPTIONAL_PRODUCT_FIELDS)})
        return product

    def update_product(self, actor: User, product_id: str, **changes: Any) -> Product:
        """Edit product details. Product managers may change any field.
        Other staff may only fill in details that are still empty, so a
        workflow that needs them is not blocked."""
        self.access.require_staff(actor)
        product = self.repos.products.get(product_id)
        unknown = set(changes) - set(REQUIRED_PRODUCT_FIELDS) - set(OPTIONAL_PRODUCT_FIELDS)
        if unknown:
            raise ValidationError(f"cannot update: {', '.join(sorted(unknown))}")
        manager = self.access.has(actor, P.PRODUCT_MANAGE)
        if not manager:
            changes = {k: v for k, v in changes.items() if not _blank(v)}
            locked = [k for k in changes if getattr(product, k) is not None]
            if locked:
                raise PermissionDeniedError(
                    "you can only fill in missing details; ask a manager to change "
                    + ", ".join(PRODUCT_FIELD_LABELS[k] for k in locked))
        for key in REQUIRED_PRODUCT_FIELDS:
            if key in changes and (_blank(changes[key]) or changes[key] == []):
                raise ValidationError(f"{PRODUCT_FIELD_LABELS[key]} is required")
        cleaned = self._clean_product_fields(changes, product.id)
        before = {k: getattr(product, k) for k in cleaned}
        for key, value in cleaned.items():
            setattr(product, key, value)
        self.repos.products.update(product)
        self.audit.record(actor, "PRODUCT_UPDATED", "Product", product.id, {
            "changed": {k: [before[k], v] for k, v in cleaned.items() if before[k] != v}})
        return product

    def _clean_product_fields(self, data: dict[str, Any], product_id: Optional[str] = None) -> dict[str, Any]:
        """Validate the given product fields; blanks become ``None``."""
        out: dict[str, Any] = {}
        for key, value in data.items():
            if _blank(value) and key not in REQUIRED_PRODUCT_FIELDS:
                out[key] = None
                continue
            if key == "name":
                out[key] = require_text(value, "name", 100)
            elif key == "strength":
                out[key] = require_text(value, "strength", 40)
            elif key == "dosage_form":
                out[key] = require_text(value, "dosage form", 40)
            elif key == "ingredients":
                if isinstance(value, str):
                    value = [v for v in value.split(",") if v.strip()]
                if not isinstance(value, list) or not value:
                    raise ValidationError("at least one active ingredient is required")
                out[key] = [require_text(i, "ingredient", 60).lower() for i in value]
            elif key == "gtin":
                normalized = barcode.normalize_gtin(str(value))
                existing = self.repos.products.by_gtin(normalized)
                if existing and existing.id != product_id:
                    raise ConflictError(f"a product with GTIN {normalized} already exists")
                out[key] = normalized
            elif key == "unit_price_cents":
                out[key] = require_int(value, "unit price", 0)
            elif key == "unit_cost_cents":
                out[key] = require_int(value, "unit cost", 0)
            elif key == "requires_prescription":
                out[key] = bool(value)
            elif key in ("reorder_point", "safety_stock"):
                out[key] = require_int(value, PRODUCT_FIELD_LABELS[key], 0)
            elif key == "lead_time_days":
                out[key] = require_int(value, "lead time", 0, 365)
            elif key == "max_daily_quantity":
                out[key] = require_int(value, "max daily quantity", 1)
        return out

    # ---- completeness ------------------------------------------------------
    @staticmethod
    def missing_fields(product: Product, needed: tuple[str, ...]) -> list[str]:
        return [f for f in needed if getattr(product, f) is None]

    def require_complete(self, product_id: str, needed: tuple[str, ...]) -> Product:
        """Raise ``IncompleteProductError`` if any ``needed`` detail is empty."""
        product = self.repos.products.get(product_id)
        missing = self.missing_fields(product, needed)
        if missing:
            raise IncompleteProductError(product, missing, PRODUCT_FIELD_LABELS)
        return product

    def update_reorder_settings(
        self, actor: User, product_id: str, reorder_point: Any, safety_stock: Any, lead_time_days: Any
    ) -> Product:
        self.access.require(actor, P.PRODUCT_MANAGE)
        product = self.repos.products.get(product_id)
        before = [product.reorder_point, product.safety_stock, product.lead_time_days]
        product.reorder_point = require_int(reorder_point, "reorder point", 0)
        product.safety_stock = require_int(safety_stock, "safety stock", 0)
        product.lead_time_days = require_int(lead_time_days, "lead time", 0, 365)
        self.repos.products.update(product)
        self.audit.record(actor, "REORDER_SETTINGS_CHANGED", "Product", product.id,
                          {"before": before, "after": [product.reorder_point, product.safety_stock, product.lead_time_days]})
        return product

    def list_products(self, actor: User) -> list[Product]:
        self.access.require_staff(actor)
        return self.repos.products.list()

    # ---- receiving (US5.1) ----------------------------------------------
    def preview_scan(self, actor: User, raw_scan: str) -> dict[str, Any]:
        """Decode a scan and resolve its product without changing stock."""
        self.access.require(actor, P.INVENTORY_RECEIVE)
        result = barcode.parse_scan(raw_scan)
        product = self.repos.products.by_gtin(result.gtin)
        if product is None:
            raise NotFoundError(f"no product is registered for GTIN {result.gtin}")
        return {
            "gtin": result.gtin,
            "product": product,
            "lot_number": result.lot_number,
            "expiry_date": result.expiry_date,
            "needs_manual_lot": result.lot_number is None,
            "needs_manual_expiry": result.expiry_date is None,
        }

    def receive_scan(
        self,
        actor: User,
        raw_scan: str,
        quantity: Any,
        lot_number: Optional[str] = None,
        expiry_date: Any = None,
        supplier: Optional[str] = None,
    ) -> InventoryLot:
        """Receive stock from a scan. Lot/expiry typed by hand are used only
        when the barcode does not carry them; a conflicting value is refused
        so a typo cannot override what the pack says."""
        self.access.require(actor, P.INVENTORY_RECEIVE)
        result = barcode.parse_scan(raw_scan)
        product = self.repos.products.by_gtin(result.gtin)
        if product is None:
            raise NotFoundError(f"no product is registered for GTIN {result.gtin}")
        lot = result.lot_number
        if lot_number:
            manual = barcode.validate_lot(lot_number)
            if lot and manual != lot:
                raise ValidationError(f"typed lot {manual} does not match scanned lot {lot}")
            lot = lot or manual
        expiry = result.expiry_date
        if expiry_date:
            manual_expiry = require_date(expiry_date, "expiry date")
            if expiry and manual_expiry != expiry:
                raise ValidationError("typed expiry does not match the scanned expiry")
            expiry = expiry or manual_expiry
        if not lot:
            raise ValidationError("lot number is required (not in the barcode)")
        if not expiry:
            raise ValidationError("expiry date is required (not in the barcode)")
        return self.receive(actor, product.id, lot, expiry, quantity, supplier, source="scan")

    def receive(
        self,
        actor: User,
        product_id: str,
        lot_number: str,
        expiry_date: Any,
        quantity: Any,
        supplier: Optional[str] = None,
        source: str = "manual",
    ) -> InventoryLot:
        self.access.require(actor, P.INVENTORY_RECEIVE)
        product, lot, qty = self._add_to_lot(
            actor, product_id, lot_number, expiry_date, quantity, supplier,
            MovementReason.RECEIVE, f"{source}:{lot_number}")
        self.audit.record(actor, "STOCK_RECEIVED", "InventoryLot", lot.id, {
            "product": product.name, "lot": lot.lot_number, "expiry": lot.expiry_date.isoformat(),
            "quantity": qty, "source": source,
        })
        return lot

    def _add_to_lot(
        self, actor: User, product_id: str, lot_number: str, expiry_date: Any, quantity: Any,
        supplier: Optional[str], reason: MovementReason, reference: str,
    ) -> tuple[Product, InventoryLot, int]:
        """Add units to a new or existing lot and record the movement.
        Callers check permissions and write their own audit entry."""
        product = self.repos.products.get(product_id)
        lot_number = barcode.validate_lot(require_text(lot_number, "lot number", 20))
        expiry = require_date(expiry_date, "expiry date")
        qty = require_int(quantity, "quantity", 1, 100_000)
        if expiry <= self.clock.today():
            raise ValidationError("expired stock cannot be added")
        now = self.clock.now()
        lot = self.repos.lots.by_product_and_lot(product.id, lot_number)
        if lot is not None:
            if lot.expiry_date != expiry:
                raise ValidationError(
                    f"lot {lot_number} is already recorded with expiry {lot.expiry_date.isoformat()}"
                )
            lot.quantity_received += qty
            lot.quantity_on_hand += qty
            self.repos.lots.update(lot)
        else:
            lot = InventoryLot(
                id=new_id("LOT"), product_id=product.id, lot_number=lot_number, expiry_date=expiry,
                quantity_received=qty, quantity_on_hand=qty, received_at=now, received_by=actor.id,
                supplier=optional_text(supplier, "supplier", 80),
            )
            self.repos.lots.add(lot)
        self.repos.movements.add(StockMovement(
            id=new_id("MOV"), product_id=product.id, lot_id=lot.id, delta=qty,
            reason=reason, reference=reference, at=now, by=actor.id,
        ))
        return product, lot, qty

    # ---- direct stock adjustments ("Modify stock") ------------------------
    def adjust_view(self, actor: User) -> list[dict[str, Any]]:
        """Every product with all its lots that still hold units, including
        expired ones, so they can be removed."""
        self.access.require(actor, P.INVENTORY_ADJUST)
        return [self._stock_row(product) for product in self.repos.products.list()]

    def add_stock(self, actor: User, product_id: str, lot_number: str, expiry_date: Any,
                  quantity: Any, note: Optional[str] = None) -> InventoryLot:
        """Add units straight to stock, without a scan or purchase order."""
        self.access.require(actor, P.INVENTORY_ADJUST)
        note = optional_text(note, "note", 200)
        product, lot, qty = self._add_to_lot(
            actor, product_id, lot_number, expiry_date, quantity, None,
            MovementReason.ADJUST_IN, f"adjust:{note or 'added'}"[:220])
        self.audit.record(actor, "STOCK_ADDED", "InventoryLot", lot.id, {
            "product": product.name, "lot": lot.lot_number, "expiry": lot.expiry_date.isoformat(),
            "quantity": qty, "note": note,
        })
        return lot

    def remove_stock(self, actor: User, product_id: str, quantity: Any, reason: Any,
                     lot_id: Optional[str] = None) -> dict[str, Any]:
        """Take units out of stock. With ``lot_id`` the units come from that
        lot (expired lots allowed); otherwise soonest-expiring lots go first."""
        self.access.require(actor, P.INVENTORY_ADJUST)
        product = self.repos.products.get(product_id)
        reason = require_text(reason, "reason", 120)
        qty = require_int(quantity, "quantity", 1, 100_000)
        reference = f"adjust:{reason}"
        if lot_id:
            lot = self.repos.lots.get(lot_id)
            if lot.product_id != product.id:
                raise ValidationError("that lot belongs to a different product")
            if lot.quantity_on_hand < qty:
                raise ConflictError(f"lot {lot.lot_number} only has {lot.quantity_on_hand} units")
            lot.quantity_on_hand -= qty
            self.repos.lots.update(lot)
            self.repos.movements.add(StockMovement(
                id=new_id("MOV"), product_id=product.id, lot_id=lot.id, delta=-qty,
                reason=MovementReason.ADJUST_OUT, reference=reference, at=self.clock.now(), by=actor.id,
            ))
            allocations = [LotAllocation(lot.id, lot.lot_number, lot.expiry_date, qty)]
        else:
            allocations = self.allocate(actor, product.id, qty, MovementReason.ADJUST_OUT, reference)
        self.audit.record(actor, "STOCK_REMOVED", "Product", product.id, {
            "product": product.name, "quantity": qty, "reason": reason,
            "lots": [[a.lot_number, a.quantity] for a in allocations],
        })
        return {"product": product.name, "quantity": qty, "allocations": allocations,
                "on_hand": self.on_hand(product.id)}

    # ---- stock queue and levels -------------------------------------------
    def queue(self, product_id: str, today: Optional[date] = None) -> StockQueue:
        """The product's stock queue (FEFO; expired lots pushed out)."""
        return StockQueue(self.repos.lots.for_product(product_id), today or self.clock.today())

    def on_hand(self, product_id: str, today: Optional[date] = None) -> int:
        """Sellable quantity: what is still in the queue."""
        return self.queue(product_id, today).available()

    def _stock_row(self, product: Product) -> dict[str, Any]:
        queue = self.queue(product.id)
        queued, excluded = list(queue), queue.excluded()
        sellable = sum(l.quantity_on_hand for l in queued)
        lots = [{**asdict(l), "queue_position": i, "expired": False} for i, l in enumerate(queued, start=1)]
        lots += [{**asdict(l), "queue_position": None, "expired": True} for l in excluded]
        return {
            "product": product,
            "on_hand": sellable,
            "expired_on_shelf": sum(l.quantity_on_hand for l in excluded),
            "reorder_point": product.reorder_point,
            "below_reorder_point": product.reorder_point is not None and sellable <= product.reorder_point,
            "lots": lots,
        }

    def stock_levels(self, actor: User) -> list[dict[str, Any]]:
        self.access.require(actor, P.INVENTORY_VIEW)
        return [self._stock_row(product) for product in self.repos.products.list()]

    def allocate(self, actor: User, product_id: str, quantity: int, reason: MovementReason, reference: str) -> list[LotAllocation]:
        """Pop ``quantity`` units off the product's stock queue: soonest
        expiry first, expired lots never. Used by dispensing, sales and
        stock removal (callers check their own permission). Raises before
        writing anything if stock is insufficient.
        """
        lots = {lot.id: lot for lot in self.repos.lots.for_product(product_id)}
        queue = StockQueue(list(lots.values()), self.clock.today())
        try:
            allocations = queue.pop(quantity)  # mutates the lots in ``lots``
        except ConflictError as exc:
            product = self.repos.products.get(product_id)
            raise ConflictError(f"insufficient stock of {product.name}: {exc.message}") from None
        now = self.clock.now()
        for allocation in allocations:
            lot = lots[allocation.lot_id]
            self.repos.lots.update(lot)
            self.repos.movements.add(StockMovement(
                id=new_id("MOV"), product_id=product_id, lot_id=lot.id, delta=-allocation.quantity,
                reason=reason, reference=reference, at=now, by=actor.id,
            ))
        return allocations

    # ---- alerts (US5.2) --------------------------------------------------
    def inventory_alerts(self, actor: User, near_expiry_days: Any = DEFAULT_NEAR_EXPIRY_DAYS) -> list[dict[str, Any]]:
        self.access.require(actor, P.INVENTORY_ALERTS)
        window = require_int(near_expiry_days, "near-expiry window", 1, 730)
        today = self.clock.today()
        alerts: list[dict[str, Any]] = []
        for product in self.repos.products.list():
            queue = self.queue(product.id, today)
            lots = list(queue) + queue.excluded()
            on_hand = queue.available()
            if on_hand == 0:
                alerts.append({
                    "type": "OUT_OF_STOCK", "severity": "HIGH", "product_id": product.id,
                    "product": product.name, "on_hand": 0, "reorder_point": product.reorder_point,
                    "message": f"{product.name} is out of stock",
                })
            elif product.reorder_point is not None and on_hand <= product.reorder_point:
                alerts.append({
                    "type": "LOW_STOCK", "severity": "MODERATE", "product_id": product.id,
                    "product": product.name, "on_hand": on_hand, "reorder_point": product.reorder_point,
                    "message": f"{product.name}: {on_hand} on hand, at or below reorder point {product.reorder_point}",
                })
            for lot in lots:
                if lot.quantity_on_hand <= 0:
                    continue
                days_left = (lot.expiry_date - today).days
                base = {
                    "product_id": product.id, "product": product.name, "lot_id": lot.id,
                    "lot_number": lot.lot_number, "expiry_date": lot.expiry_date.isoformat(),
                    "quantity": lot.quantity_on_hand, "days_left": days_left,
                }
                if days_left <= 0:
                    alerts.append({**base, "type": "EXPIRED", "severity": "HIGH",
                                   "message": f"Lot {lot.lot_number} of {product.name} has expired; remove {lot.quantity_on_hand} units"})
                elif days_left <= window:
                    alerts.append({**base, "type": "NEAR_EXPIRY", "severity": "MODERATE" if days_left <= 30 else "LOW",
                                   "message": f"Lot {lot.lot_number} of {product.name} expires in {days_left} days"})
        order = {"HIGH": 0, "MODERATE": 1, "LOW": 2}
        alerts.sort(key=lambda a: (order[a["severity"]], a["product"]))
        return alerts
