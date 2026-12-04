# Pharmacy Management Software

A web application for a small pharmacy: patients and prescriptions, clinical
safety alerts, stock by lot and expiry date, purchasing, sales and receipts,
patient refills, reports and a tamper-evident audit log. Every signed-in user
also gets an **AI assistant**, a chat that answers questions from the
pharmacy's data and makes changes when asked ("change the price of paracetamol
to 0.12"), with exactly the permissions of that user.

It implements the Jira backlog **USER** ("Pharmacy Management Software") and
follows the Figma prototype *Prototype-1 → assignment 3 extended prototype*.
See [SPRINT.md](SPRINT.md) and [SPRINT2.md](SPRINT2.md) for the backlog and
sprint reports, and [AI_ASSISTANT.md](AI_ASSISTANT.md) for how the assistant
works.

> **About the API key in our submission.** The ZIP we submitted contains a
> working OpenAI API key, in the file **`.env`** in the project folder (next to
> this README), so the AI assistant works when you run the app. We know an API
> key should never be submitted or shared. It is included **only for this
> demonstration**, is limited to this project, and will be revoked after
> grading. It is not in the GitHub repository: if you cloned the project from
> GitHub instead, add your own key as described in step 4.

- [1. Run it](#1-run-it)
- [2. Sign in](#2-sign-in)
- [3. Try the AI assistant](#3-try-the-ai-assistant)
- [4. Options](#4-options)
- [5. Run the tests](#5-run-the-tests)
- [6. Troubleshooting](#6-troubleshooting)
- [7. How it is built](#7-how-it-is-built)

## 1. Run it

### What you need

- **Python 3.11 or newer.** Check with `python --version` (Windows) or
  `python3 --version` (macOS / Linux). Get it from https://www.python.org/downloads/;
  on Windows, tick **"Add python.exe to PATH"** in the installer.
- **An OpenAI API key**, only for the AI assistant. Our submitted ZIP already
  contains one, for demonstration only (see the note at the top). If you cloned
  the project from GitHub, create one at https://platform.openai.com/api-keys.
  Without a key everything else works and the Assistant screen says what is
  missing.
- Nothing else: the app itself uses only Python's standard library (SQLite for
  storage, a built-in web server, a plain HTML/JavaScript front end). The
  assistant needs one package, `openai`, installed in step 3.

### Step by step

**1. Get the code.** Unzip the project (or `git clone` it) and open a terminal
in the folder that contains this README.

**2. Create a virtual environment** (a private Python for this project):

| Windows (PowerShell) | macOS / Linux |
|---|---|
| `python -m venv .venv` | `python3 -m venv .venv` |
| `.venv\Scripts\Activate.ps1` | `source .venv/bin/activate` |

Your prompt now starts with `(.venv)`. On Windows, if activation is refused
("running scripts is disabled"), run
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once and try again, or use
the Command Prompt instead: `.venv\Scripts\activate.bat`.

**3. Install the package the assistant needs:**

```
pip install -r requirements.txt
```

**4. Add your OpenAI key.**

*If you are running our submitted ZIP, skip this step:* the demonstration key
is already in the file `.env` in the project folder, and the app reads it by
itself at start-up. (On macOS, Finder hides files whose name starts with a dot:
press Cmd+Shift+. to see it, or run `cat .env` in the terminal. On Windows it
shows normally in File Explorer.) We know a key should not be submitted; it is
there only for this demonstration and will be revoked after grading.

*Otherwise,* copy the example settings file to `.env`:

| Windows (PowerShell) | macOS / Linux |
|---|---|
| `copy .env.example .env` | `cp .env.example .env` |

Open `.env` in a text editor (for example `notepad .env`) and replace
`your-key-here` with your key, so the line reads `OPENAI_API_KEY=sk-...`. Save
it. `.env` is ignored by git, so the key is never committed. Instead of the
file you can also set the `OPENAI_API_KEY` environment variable; if both are
set, the environment variable wins.

**5. Start the app:**

```
python -m pharmacy
```

(`python3 -m pharmacy` on macOS / Linux.) You should see, among other lines:

```
AI assistant: ready (model gpt-5.5)
Loaded demo data. Demo logins: owner / owner-demo-1, ...
Serving on http://127.0.0.1:8000
```

**6. Open http://127.0.0.1:8000 in your browser.**

The first start creates the database `data/pharmacy.db` and fills it with about
40 days of demo activity, so every screen has work in it. Your changes are kept
between starts. Stop the app with **Ctrl+C** in the terminal.

Next time you only need steps 5 and 6 (after activating the virtual
environment again, step 2's second line).

## 2. Sign in

The sign-in page has a one-click button for each demo account. You can also
type the username and password:

| Username | Password | Role | Screens |
|---|---|---|---|
| owner | owner-demo-1 | Owner | Users & access, Products, Inventory, Modify stock, Stock alerts, Reorder suggestions, Purchase orders, Suppliers, Reports, Audit log |
| manager | manager-demo-1 | Manager (Sami) | Products, Inventory, Modify stock, Stock alerts, Reorder suggestions, Purchase orders, Suppliers, Reports |
| leila | pharmacist-demo-1 | Pharmacist (Leila) | Patients & prescribers, Patient records, Prescriptions, Verify prescriptions, Resolve an alert, Refill requests, Inventory |
| karim | technician-demo-1 | Technician (Karim) | Patients & prescribers, Prescriptions, Receive stock, Inventory, Modify stock |
| cashier | cashier-demo-1 | Cashier (Nour) | Orders awaiting payment, Over-the-counter sales, Receipts |
| maya | patient-demo-1 | Patient (Maya Haddad) | Request a refill, Notifications, Communication consent |

Everyone also has the **Assistant** tile. These are local demo credentials
only. Each screen shows only what that role may do, and the server checks every
permission again, so hiding a button is never the only protection.

## 3. Try the AI assistant

Sign in, click **Assistant** and type in your own words (any language). The
assistant works **as the signed-in user**: it sees and changes only what that
account can on the screens. Before it changes anything it says what it will do
(the current value and the new one) and waits for you to answer **yes**. A
change is saved at once and shows on every screen; the chat marks it with a
green "Changed" line and a confirmation pops up in the corner.

Things to try:

| Sign in as | Ask | What happens |
|---|---|---|
| manager | "Change the price of paracetamol to 0.12", then "yes" | The price changes; open **Products** to see it |
| manager | "Add a new product: Metformin 850 mg tablets, ingredient metformin, $0.25, prescription only", then "yes" | It appears in **Products** |
| manager | "Remove 3 units of warfarin, they were damaged", then "yes" | Taken from the soonest-expiring lot; see **Modify stock** |
| manager | "What should we reorder?", then "Draft an order with MedSupply", "yes" | A purchase order waiting for approval in **Purchase orders** |
| karim | "We found 20 boxes of Metformin 500 mg, lot MF500A, expiring 2028-05-31. Add them to stock." | Asks for a yes, then adds the lot |
| leila | "What is Omar Khoury allergic to?" | Answers (and the view is recorded in the audit log) |
| cashier | "What allergies does Omar Khoury have?" | An amber "Restricted access" answer: not the cashier's role |
| cashier | "Change the price of aspirin to 1 dollar" | Refused: only a manager may change prices |
| maya | "Can I get a refill of my lisinopril?" | Asks for a pickup branch, then a yes |
| any | "What can you do for me?" | Lists what this account can do |

What it can change, by role:

| Role | Changes the assistant can make |
|---|---|
| Owner, Manager | add products; change any product detail (prices, purchase cost, reorder settings, barcode...); add or remove stock; draft purchase orders; add suppliers and set supplier prices |
| Technician | receive deliveries; add or remove stock; add patients and edit their contact details; fill in product details that are still empty |
| Pharmacist | add patients and edit their contact details; fill in product details that are still empty |
| Cashier | fill in product details that are still empty |
| Patient | request and cancel their own refills |

It **never** verifies or dispenses prescriptions, resolves clinical alerts,
approves purchase orders, takes payments, changes users, records allergies or
creates patient logins: people do that on the screens. It gives no medical
advice. Every change it makes is in the **Audit log** (sign in as owner) under
the user's own name, marked `ASSISTANT_ACTION`.

Good to know:

- Messages go to OpenAI and cost a small amount per message on your key. Each
  user may send 40 messages per hour, up to 2,000 characters each.
- Conversations are kept on the server, one per sign-in, and end when you sign
  out or click **New chat**.
- What the assistant reads (patient names, allergies, prescriptions) is sent to
  OpenAI. That is fine for the demo data; review it before using real patient
  records.
- `OPENAI_MODEL` in `.env` changes the model (default `gpt-5.5`).
- To chat in the terminal instead, against a throwaway copy of the demo data,
  with every tool call printed: `python -m pharmacy.agent --user manager`
  (or `leila`, `karim`, `cashier`, `maya`, `owner`).

## 4. Options

```
python -m pharmacy                     # normal start: data/pharmacy.db, port 8000
python -m pharmacy --reset             # delete the database and start again from the demo data
python -m pharmacy --memory            # throwaway in-memory database (nothing is saved)
python -m pharmacy --port 9000         # another port, then open http://127.0.0.1:9000
python -m pharmacy --db other.db       # another database file
python -m pharmacy --no-seed           # do not load demo data into an empty database
python -m pharmacy --host 0.0.0.0      # reachable from other machines (default: this computer only)
```

### With Docker (optional)

```
docker build -t pharmacy .
docker run -d --name pharmacy -p 127.0.0.1:8001:8000 -v pharmacy-data:/app/data -e OPENAI_API_KEY=your-key-here pharmacy
```

Then open http://localhost:8001. The volume `pharmacy-data` keeps the database
when the container is replaced.

## 5. Run the tests

With the virtual environment active:

```
python -m unittest discover -v
```

104 tests, about 10 seconds. No API key or internet connection is needed: a
fake client plays the AI model. They cover which tools each role gets, every
tool on the demo data, every change the assistant can make (its effect on the
data the screens show, refused input, audit entries), the chat loop, and the
HTTP API (separate conversations, limits, no database lock held while the model
thinks, no chat before a required password change).

## 6. Troubleshooting

| Problem | Fix |
|---|---|
| `python` is not recognised (Windows) | Reinstall Python with "Add python.exe to PATH" ticked, or use `py` instead of `python` |
| `No module named pharmacy` | Run the command from the folder that contains this README |
| Activating `.venv` is refused in PowerShell | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, then activate again |
| The Assistant says "OPENAI_API_KEY is missing" | Create `.env` next to this README (step 4) and restart the app |
| The Assistant says to replace 'your-key-here' | Open `.env`, paste your real key after `OPENAI_API_KEY=`, save, restart the app |
| The Assistant says "the 'openai' package is missing" | Activate the virtual environment and run `pip install -r requirements.txt`, then restart |
| "The AI service rejected the API key" | The key in `.env` is wrong or revoked: paste a new one and restart. If an `OPENAI_API_KEY` environment variable is set on your computer, it is used instead of `.env`: fix or remove it |
| "The AI service does not know the configured model" | Remove or change `OPENAI_MODEL` in `.env` |
| `.env could not be read: save it as plain UTF-8` in the log | The file was saved as UTF-16 (PowerShell's `>` does that). Re-save it as UTF-8 in Notepad, or create it with `copy` as in step 4 |
| Port 8000 is already in use | Start with `--port 9000` and open http://127.0.0.1:9000 |
| The data looks wrong after experimenting | `python -m pharmacy --reset` starts again from the demo data |
| Signed out after restarting the app | Normal: sign-in sessions live in memory |

## 7. How it is built

- **Layers.** `domain` (entities as dataclasses), `repositories` (storage),
  `services` (all business rules), `api` (JSON over HTTP), `web` (the screens)
  and `agent` (the AI assistant).
- **Repository pattern.** Services never touch storage directly. The same
  repositories run over an in-memory store (tests) or SQLite (the app).
- **Server-side authorisation.** Every service method takes the acting user and
  checks permissions itself; the UI only hides what is not allowed.
- **The assistant reuses the services.** Each of its 34 tools calls the same
  service method as a screen, with the signed-in user as the actor, so it
  follows exactly the same permission, validation and audit rules. The model is
  only offered the tools that user may use. Details in
  [AI_ASSISTANT.md](AI_ASSISTANT.md).

### Project layout

```
pharmacy/
  domain/        enums.py, models.py      entities as dataclasses (no I/O)
  repositories/  stores.py                MemoryStore, SqliteStore, transactions
                 base.py                  Repository[T], AppendOnlyRepository[T]
                 domain.py                one repository per aggregate + its queries
                 codec.py                 dataclass <-> JSON via type hints
  services/      access.py                US1.1 roles/permissions, US1.2 dashboard
                 patients.py              US2.1 profiles, US2.2 clinical view
                 patient_accounts.py      patient logins created by staff
                 prescriptions.py         US3.1 workflow, US3.2 verification gate
                 clinical_alerts.py       US4.1 screening evidence, US4.2 resolution
                 barcode.py, inventory.py US5.1 GS1 lot scanner, US5.2 stock alerts, Modify stock
                 stock_queue.py           first-expiry-first-out queue; expired lots excluded
                 purchasing.py            US6.1 explained suggestions, US6.2 PO decisions
                 suppliers.py             supplier directory and price lists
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
tests/           test_agent.py            tests (no API key needed)
```

### API overview

Every endpoint except login, policy, branches and demo-accounts needs
`Authorization: Bearer <token>` from `POST /api/login`. Errors come back as
`{"error": "..."}` with status 400 / 401 / 403 / 404 / 409.

| Area | Endpoints |
|---|---|
| Session | `POST /api/login`, `POST /api/logout`, `GET /api/me`, `POST /api/me/password` |
| Access | `GET/POST /api/users`, `POST /api/users/{id}/role\|permissions\|deactivate\|reactivate\|password`, `GET /api/permissions` |
| Patients | `GET/POST /api/patients`, `GET/PATCH /api/patients/{id}`, `POST /api/patients/{id}/allergies`, `DELETE /api/patients/{id}/allergies/{substance}`, `GET /api/patients/{id}/clinical`, `GET/POST /api/prescribers`, `PATCH /api/prescribers/{id}` |
| Patient accounts | `GET/POST /api/patient-accounts`, `POST /api/patients/{id}/account`, `POST /api/patient-accounts/{id}/deactivate\|reactivate\|reset-password` |
| Prescriptions | `GET/POST /api/prescriptions`, `GET/PATCH /api/prescriptions/{id}`, `POST /api/prescriptions/{id}/transition`, `GET /api/verification-queue` |
| Alerts | `GET /api/alerts`, `POST /api/alerts/{id}/resolve`, `GET /api/alerts/guidance`, `GET /api/interaction-rules` |
| Products and stock | `GET/POST /api/products`, `PATCH /api/products/{id}`, `PATCH /api/products/{id}/reorder`, `GET /api/inventory`, `POST /api/inventory/scan/preview\|receive-scan\|receive`, `GET /api/inventory/alerts`, `GET /api/stock-adjust`, `POST /api/stock-adjust/add\|remove` |
| Purchasing | `GET /api/reorder-suggestions`, `GET/POST /api/purchase-orders`, `POST /api/purchase-orders/{id}/approve\|reject\|received` |
| Suppliers | `GET/POST /api/suppliers`, `GET/PATCH /api/suppliers/{id}`, `POST /api/suppliers/{id}/deactivate\|reactivate\|prices`, `DELETE /api/suppliers/{id}/prices/{product_id}` |
| Patient self-service | `GET /api/me/refillable\|refills\|orders\|notifications\|notification-preferences`, `GET/POST /api/me/refills`, `GET /api/me/refills/{id}`, `POST /api/me/refills/{id}/cancel`, `POST /api/me/notification-preferences/channel`, `POST /api/me/consent`, `POST /api/me/consent/withdraw` |
| Refill review | `GET /api/refills/queue`, `POST /api/refills/{id}/start-review\|approve\|reject` |
| Sales | `GET /api/sales/payable`, `POST /api/sales/prescription\|otc`, `GET /api/sales`, `GET /api/receipts/{number}` |
| Reports | `GET /api/reports/sales\|operations\|alert-overrides`, `GET /api/audit`, `GET /api/audit/verify` |
| Assistant | `GET /api/agent/status\|history`, `POST /api/agent/chat\|reset` |

### For developers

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
- **Transactions.** `Api.handle` runs each request in `repos.transaction()`.
  A failing request leaves no partial writes or audit entries, on both
  backends. The assistant's chat route is the exception: it does not hold the
  lock while waiting for OpenAI, and each tool call opens its own transaction.
- **Audit integrity.** `app.audit.verify_chain(owner)` recomputes the hash
  chain and reports the first altered or missing entry.

### CI/CD

`.github/workflows/ci-cd.yml` runs on every push to `main`, each job starting
only if the one before passed:

| Job | Runs on | What it does |
|---|---|---|
| `test` | GitHub-hosted Ubuntu | Python 3.11 and 3.13: runs the tests and starts the app to check that it answers |
| `build` | GitHub-hosted Ubuntu | Builds the Docker image and pushes it to `ghcr.io/jad-lakkis/pharmacy-management-software-v2:latest` |
| `deploy` | Self-hosted runner (label `pharmacy-deploy`) | Pulls the image and replaces the `pharmacy` container on port 8001 |

One-time setup for `deploy`: a repository secret named `OPENAI_API_KEY`
(Settings > Secrets and variables > Actions), and a self-hosted runner with the
extra label `pharmacy-deploy`. Without the runner the `deploy` job waits for one.

### Known limits

- Queries scan whole tables. That is fine at pharmacy scale; indexed queries
  would be the next step for SQLite.
- Sign-in sessions and assistant conversations live in server memory, so a
  restart signs everyone out.
- SMS and email delivery are simulated: messages are stored as sent or
  suppressed.
- Seeded drug-interaction rules are demo data, not a clinical reference.
- The AI assistant can misunderstand a request. That is why it asks for a
  "yes" before every change, never invents values, and never makes clinical
  or financial decisions.
