"""Per-product stock queue: the order in which lots leave the shelf.

Lots are queued first-expiry-first-out (FEFO): the lot that expires
soonest is at the head, with the oldest delivery first when two lots
share an expiry date. A lot whose expiry date has been reached is pushed
out of the queue immediately. It keeps its record and units (shown as
"expired on shelf") but can never be popped for a sale, dispense or
adjustment.

The queue is a min-heap keyed ``(expiry_date, received_at, lot_id)``. It
is built from the repository for each operation, so the stored lots stay
the single source of truth. Popping only plans the allocation; the
inventory service writes the lot updates and stock movements.
"""

import heapq
from datetime import date
from typing import Iterator

from ..domain.models import InventoryLot, LotAllocation
from ..errors import ConflictError


def queue_key(lot: InventoryLot) -> tuple:
    return (lot.expiry_date, lot.received_at, lot.id)


class StockQueue:
    def __init__(self, lots: list[InventoryLot], today: date):
        self._today = today
        self._heap: list[tuple[tuple, InventoryLot]] = []
        self._excluded: list[InventoryLot] = []
        for lot in lots:
            if lot.quantity_on_hand > 0:
                self.push(lot)

    # ---- queue operations ------------------------------------------------
    def push(self, lot: InventoryLot) -> None:
        """Queue a lot; an expired lot is excluded straight away."""
        if lot.expiry_date <= self._today:
            self._excluded.append(lot)
        else:
            heapq.heappush(self._heap, (queue_key(lot), lot))

    def evict_expired(self) -> list[InventoryLot]:
        """Push out every lot at the head whose expiry date has been reached.
        Expired lots always sit at the head because the heap is ordered by
        expiry date, so this stops at the first lot that is still good."""
        evicted = []
        while self._heap and self._heap[0][1].expiry_date <= self._today:
            evicted.append(heapq.heappop(self._heap)[1])
        self._excluded.extend(evicted)
        return evicted

    def peek(self) -> InventoryLot | None:
        self.evict_expired()
        return self._heap[0][1] if self._heap else None

    def available(self) -> int:
        self.evict_expired()
        return sum(lot.quantity_on_hand for _, lot in self._heap)

    def pop(self, quantity: int) -> list[LotAllocation]:
        """Take ``quantity`` units from the head of the queue, moving to the
        next lot only when the current one is empty. Lots are mutated in
        place; nothing changes if there is not enough stock."""
        self.evict_expired()
        available = self.available()
        if available < quantity:
            raise ConflictError(f"{available} available, {quantity} needed")
        remaining, allocations = quantity, []
        while remaining:
            lot = self._heap[0][1]
            take = min(remaining, lot.quantity_on_hand)
            lot.quantity_on_hand -= take
            remaining -= take
            allocations.append(LotAllocation(lot.id, lot.lot_number, lot.expiry_date, take))
            if lot.quantity_on_hand == 0:
                heapq.heappop(self._heap)
        return allocations

    # ---- views -------------------------------------------------------------
    def __iter__(self) -> Iterator[InventoryLot]:
        """Lots in the order they will leave the shelf."""
        self.evict_expired()
        return iter(lot for _, lot in sorted(self._heap, key=lambda item: item[0]))

    def __len__(self) -> int:
        self.evict_expired()
        return len(self._heap)

    def excluded(self) -> list[InventoryLot]:
        """Expired lots that still hold units (pushed out of the queue)."""
        self.evict_expired()
        return sorted(self._excluded, key=queue_key)
