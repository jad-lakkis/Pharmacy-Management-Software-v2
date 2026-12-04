# Pharmacy Management Software

Sprint 1 implementation of the Jira backlog **USER** ("Pharmacy Management
Software"), following the Figma prototype *Prototype-1 → assignment 3 extended
prototype*. See [SPRINT.md](SPRINT.md) for the ranked backlog, the acceptance
criteria the code enforces, and deviations from the prototype.

- **Pure Python standard library** (developed and checked on Python 3.14; needs 3.10+). No packages to install: `sqlite3`
  for storage, `http.server` for the API, and a static HTML/JS front end. The one exception is the optional
  [AI assistant](#ai-assistant), which needs the `openai` package; without it the app runs exactly as before.
- **Repository pattern.** Services never touch storage directly. The same
  repositories run over an in-memory store (tests) or SQLite (the app).
- **Server-side authorisation.** Every service method takes the acting user
  and checks permissions itself; the UI only hides what is not allowed.

## Run it

```bash
python3 -m pharmacy
```

Open http://127.0.0.1:8000. The first run creates `data/pharmacy.db` and
loads about 40 days of demo activity, so every queue has work in it. The
login screen has one-click buttons for each demo account:

| Username | Password | Role |
|---|---|---|
| owner | owner-demo-1 | Owner |
| manager | manager-demo-1 | Manager |
| leila | pharmacist-demo-1 | Pharmacist |
| karim | technician-demo-1 | Technician |
| cashier | cashier-demo-1 | Cashier |
| maya | patient-demo-1 | Patient (Maya Haddad) |

These are local demo credentials only. Other options:

```bash
python3 -m pharmacy --memory          # throwaway in-memory database
python3 -m pharmacy --reset           # delete data/pharmacy.db and reseed
python3 -m pharmacy --no-seed --db x.db --port 9000
```

## Project layout

```
pharmacy/
  domain/        enums.py, models.py      entities as dataclasses (no I/O)
  repositories/  stores.py                MemoryStore, SqliteStore, transactions
                 base.py                  Repository[T], AppendOnlyRepository[T]
                 domain.py                one repository per aggregate + its queries
                 codec.py                 dataclass <-> JSON via type hints
  services/      access.py                US1.1 roles/permissions, US1.2 dashboard
                 patients.py              US2.1 profiles, US2.2 clinical view
                 prescriptions.py         US3.1 workflow, US3.2 verification gate
                 clinical_alerts.py       US4.1 screening evidence, US4.2 resolution
                 barcode.py, inventory.py US5.1 GS1 lot scanner, US5.2 stock alerts
                 purchasing.py            US6.1 explained suggestions, US6.2 PO decisions
                 refills.py               US7.1 refill request + order tracking
                 notifications.py         US7.2 channel and consent
                 sales.py                 US8.1 payments and receipts
                 reports.py, audit.py     US8.2 reports, hash-chained audit log
                 __init__.py              PharmacyApp: wires everything together
  api/           routes.py                transport-independent JSON API (Api.handle)
                 server.py                http.server adapter + static files
  agent/         agent.py                 AI assistant loop (OpenAI), one conversation per login
                 tools.py                 the assistant's tools, each tagged with who may use it
                 config.py                model name, .env reader
                 __main__.py              terminal chat: python -m pharmacy.agent
  web/           index.html, app.js, styles.css
  seed.py        demo data, created through the real services
tests/           test_agent.py            tests for the assistant (no API key needed)
```

## AI assistant

Every signed-in user has an **Assistant** tile: a chat that answers questions and
makes changes in plain words ("what is running low?", "what is blocking the
amoxicillin prescription?", "add Metformin 850 mg at $0.25", "change the price of
paracetamol to 0.12", "remove 3 damaged warfarin", "request a refill of my
lisinopril"). Changes go into the same database as the screens, so they show on
every screen straight away. It is built
like the [ai-agent](https://github.com/jad-lakkis/ai-agent) project: an OpenAI
model calls Python **tools** (`pharmacy/agent/tools.py`) in a loop
(`pharmacy/agent/agent.py`) until it can answer.

### Set it up

```bash
pip install -r requirements.txt     # installs the openai package
cp .env.example .env                # Windows: copy .env.example .env
# open .env and put your OpenAI key after OPENAI_API_KEY=
python3 -m pharmacy
```

The key is read from `.env` (ignored by git, never committed) or from the
`OPENAI_API_KEY` environment variable. `OPENAI_MODEL` changes the model (default
`gpt-5.5`). Without the package or the key the app runs exactly as before, and
the Assistant screen says what is missing. The startup log shows whether it is ready.

### What it can do depends on who is signed in

The assistant works **as the signed-in user**. Its tools call the same service
methods as the screens, with that user as the actor, so it can never see or do
more than the person using it, and everything it does is in the audit log under
their name.

| Signed in as | It can look up | It can change (after a "yes") |
|---|---|---|
| Manager, Owner | stock and stock alerts; reorder suggestions; purchase orders; suppliers; sales and operations reports | add products; change any product detail (prices, purchase cost, reorder settings...); add or remove stock; draft purchase orders; add suppliers and set supplier prices |
| Pharmacist | stock and products; prescriptions with their clinical alerts and what blocks verification; the verification and refill-review queues; patient search; allergies and medication history (each view is audited) | add patients and edit their contact details; fill in empty product details |
| Technician | stock and products; patient search; prescriptions | receive a delivery; add or remove stock; add patients and edit their contact details; fill in empty product details |
| Cashier | dispensed orders waiting for payment; receipts; prescription status; product prices | fill in empty product details |
| Patient | their own refillable prescriptions, refill requests and order tracking | request and cancel their own refills |

Individual permission changes apply at once (revoke a permission and that tool
disappears). Ask the assistant "what can I do?" to see the list for your account.

### How it is kept safe

- **Same permissions as the user.** The model is only offered the tools that user
  may use, and each tool call is checked again by the service layer. A cashier's
  assistant cannot read allergies, a patient's cannot see another patient's data.
- **Writes go through the screens' own service methods.** Adding a product,
  changing a price, adding or removing stock, receiving a delivery, adding a
  patient or supplier: each tool calls the method the matching screen calls, so
  validation and permission rules are identical (for example, staff who do not
  manage products may only fill in empty product details, and expired stock is
  refused). The assistant must say what it will change (old and new value) and
  wait for a "yes". It never invents a price, lot number or expiry date: it asks.
  Each write is audited twice: the normal entry (`PRODUCT_UPDATED`,
  `STOCK_REMOVED`...) and `ASSISTANT_ACTION`, both under the user's name.
- **Only what the user names is changed.** Product changes are sent as a list
  of `{detail, value}` pairs, so the model cannot overwrite other details with
  default values.
- **It never verifies or dispenses prescriptions, resolves clinical alerts,
  approves orders, takes payments, changes users, records allergies, or creates
  patient logins or passwords.** People do that on the screens. It gives no medical advice; it reports alerts exactly as
  stored.
- **Conversations stay on the server**, one per login, and end when the user signs
  out. The browser never holds the conversation id, so nobody can continue
  someone else's chat. Messages are limited to 2,000 characters and 40 per user
  per hour.
- **No database lock while the model thinks.** The chat route skips the
  request-wide transaction; each tool call opens its own short one.
- **Money and maths.** Prices come back from tools as ready-made text such as
  `$12.00`; the model is told never to calculate.

What the assistant reads (patient names, allergies, prescriptions) is sent to
OpenAI, which keeps stored conversations for a limited time. That is fine for the
demo data; review it before using real patient records.

### Try it without the browser

```bash
python3 -m pharmacy.agent --user leila     # or maya, cashier, manager ...
```

It uses a throwaway copy of the demo data and prints every tool the assistant calls.

### Tests

```bash
python3 -m unittest discover -v
```

No API key is needed: a fake client plays the model, like the tool tests in the
ai-agent repo. The 103 tests cover who gets which tools, every tool on the demo
data, every write tool (its effect on the screens' data, refused input, audit
entries), the loop, and the HTTP API (separate conversations, limits, no lock
held while waiting, no chat before a forced password change).

### Docker and CI/CD

```bash
docker build -t pharmacy .
docker run -d --name pharmacy -p 127.0.0.1:8001:8000 -v pharmacy-data:/app/data -e OPENAI_API_KEY=your-key-here pharmacy
```

Open http://localhost:8001. The volume keeps the database when the container is
replaced; the first start loads the demo data.

`.github/workflows/ci-cd.yml` has the same three jobs as the ai-agent repo, each
starting only if the one before passed:

| Job | Runs on | What it does |
|---|---|---|
| `test` | GitHub-hosted Ubuntu | Python 3.11 and 3.13: runs `python -m unittest discover` and starts the app to check that it answers |
| `build` | GitHub-hosted Ubuntu | Builds the image and pushes it to `ghcr.io/jad-lakkis/pharmacy-management-software-v2:latest` |
| `deploy` | Self-hosted runner (label `pharmacy-deploy`) | Pulls the image and replaces the `pharmacy` container on port 8001 |

One-time setup for `deploy`: add a repository secret named `OPENAI_API_KEY`
(Settings > Secrets and variables > Actions), and register a self-hosted runner
with the extra label `pharmacy-deploy`. Without the runner the `deploy` job waits
for one. Port 8001 (not 8000) leaves 8000 free for the ai-agent container on the same machine.

## Testing notes

The test suite in `tests/` covers the AI assistant; tests for the rest of the app
are being written separately. The code is set up for them:

```python
from datetime import datetime, timezone
from pharmacy.clock import FixedClock
from pharmacy.repositories import Repositories
from pharmacy.services import PharmacyApp
from pharmacy.api import Api

repos = Repositories.in_memory()                    # or Repositories.sqlite(":memory:")
clock = FixedClock(datetime(2026, 11, 10, 12, tzinfo=timezone.utc))
app = PharmacyApp(repos, clock)                      # service layer
api = Api(app)                                       # HTTP-free API layer

status, body = api.handle("POST", "/api/login", body={"username": "...", "password": "..."})
```

- **Bootstrap without seed data.** `app.access.create_user(None, ...)` and
  `app.inventory.add_product(None, ...)` accept `actor=None` for set-up.
  Every other call needs a user.
- **Time.** `FixedClock.advance(days=..)` moves time. Expiry, validity,
  active-medication and usage-window rules all read the injected clock.
- **Seeded fixtures.** `pharmacy.seed.seed(repos, now)` builds the full demo
  state relative to `now`; `DEMO_ACCOUNTS` holds the credentials.
- **Errors.** Services raise `pharmacy.errors.*`. The API maps them to
  400 / 401 / 403 / 404 / 409.
- **Transactions.** `Api.handle` runs each request in
  `repos.transaction()`. A failing request leaves no partial writes or
  audit entries, on both backends.
- **Audit integrity.** `app.audit.verify_chain(owner)` recomputes the hash
  chain and reports the first altered or missing entry.

## API overview

Every endpoint except login, policy, branches and demo-accounts needs
`Authorization: Bearer <token>` from `POST /api/login`.

| Area | Endpoints |
|---|---|
| Session | `POST /api/login`, `POST /api/logout`, `GET /api/me` |
| Access | `GET/POST /api/users`, `POST /api/users/{id}/role\|permissions\|deactivate\|reactivate\|password`, `GET /api/permissions` |
| Patients | `GET/POST /api/patients`, `GET/PATCH /api/patients/{id}`, `POST /api/patients/{id}/allergies`, `DELETE /api/patients/{id}/allergies/{substance}`, `GET /api/patients/{id}/clinical`, `GET/POST /api/prescribers`, `PATCH /api/prescribers/{id}` |
| Prescriptions | `GET/POST /api/prescriptions`, `GET/PATCH /api/prescriptions/{id}`, `POST /api/prescriptions/{id}/transition`, `GET /api/verification-queue` |
| Alerts | `GET /api/alerts`, `POST /api/alerts/{id}/resolve`, `GET /api/alerts/guidance`, `GET /api/interaction-rules` |
| Inventory | `GET/POST /api/products`, `PATCH /api/products/{id}/reorder`, `GET /api/inventory`, `POST /api/inventory/scan/preview\|receive-scan\|receive`, `GET /api/inventory/alerts` |
| Purchasing | `GET /api/reorder-suggestions`, `GET/POST /api/purchase-orders`, `POST /api/purchase-orders/{id}/approve\|reject\|received` |
| Patient | `GET /api/me/refillable\|refills\|orders\|notifications\|notification-preferences`, `POST /api/me/refills`, `POST /api/me/refills/{id}/cancel`, `POST /api/me/notification-preferences/channel`, `POST /api/me/consent`, `POST /api/me/consent/withdraw` |
| Refill review | `GET /api/refills/queue`, `POST /api/refills/{id}/start-review\|approve\|reject` |
| Sales | `GET /api/sales/payable`, `POST /api/sales/prescription\|otc`, `GET /api/sales`, `GET /api/receipts/{number}` |
| Reports | `GET /api/reports/sales\|operations\|alert-overrides`, `GET /api/audit`, `GET /api/audit/verify` |
| Assistant | `GET /api/agent/status\|history`, `POST /api/agent/chat\|reset` |

## Known limits

- Queries scan whole tables. That is fine at pharmacy scale; indexed queries
  would be the next step for SQLite.
- Sessions live in server memory, so a restart signs everyone out.
- SMS and email delivery are simulated: messages are stored as sent or
  suppressed.
- Seeded interaction rules are demo data, not a clinical reference.
