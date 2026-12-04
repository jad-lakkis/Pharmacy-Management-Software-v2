# AI Assistant: how it works and how each user's access is restricted

## 1. What it is

Every signed-in user of the Pharmacy Management Software has an **Assistant**: a chat
window where they ask questions in plain words ("what is running low?", "what is
blocking this prescription?", "request a refill of my lisinopril") and get answers
taken from the pharmacy's real data. It can also make changes when asked ("add
Metformin 850 mg at $0.25", "change the price of paracetamol to 0.12", "remove 3
damaged warfarin"): they are written to the same database the screens use, so they
appear on every screen at once.

It is **not one shared chatbot**. Each login gets its own conversation, and the
assistant behind it can only see and do what that person's account is allowed to. A
cashier's assistant cannot read allergies. A patient's assistant can only see that
patient's own prescriptions.

## 2. The chatbot we use

- **Model:** OpenAI `gpt-5.5` (a hosted large language model). It can be changed with one
  setting, `OPENAI_MODEL`.
- **How we talk to it:** the OpenAI *Responses API* with *function calling* ("tool
  calling"). We do not ask the model to answer from memory. We give it a menu of tools
  (Python functions that read our pharmacy data), and the model chooses which to call.
- **API key:** stored in a `.env` file that git ignores. It is never in the code or the
  repository.
- **Why a model that calls tools:** a language model alone would guess at stock levels and
  prescriptions. With tools, every fact in an answer comes from our database.

This is the same design as the `ai-agent` project (inventory assistant with Gemini),
rebuilt inside the pharmacy app and moved to OpenAI.

| | ai-agent (inventory) | Pharmacy assistant |
|---|---|---|
| Model provider | Google Gemini | OpenAI |
| Loop | send, run tools, send results back, repeat (max 5 steps) | the same (max 8 steps) |
| Tools | plain functions + a JSON description each | the same, plus a "who may use this" tag on each |
| Users | none: tools write straight to the database | every call runs **as the signed-in user** |
| Memory of the chat | id kept in the Django session | id kept on the server, one per login |
| Tests | tools tested without calling the AI | the same, with a fake model |
| Deployment | Dockerfile + GitHub Actions | the same |

## 3. What happens when a user sends a message

```
 Browser (user is logged in)                       Pharmacy server                         OpenAI
 ---------------------------                       ---------------                         ------
 "What is blocking RX-1012?"  --token-->  1. who is this? (from the login token)
                                          2. build this user's tool menu
                                          3. send message + menu + rules  ------------->   model reads it
                                                                           <-------------   "call get_prescription"
                                          4. run that tool AS THIS USER
                                             (permission checks happen here)
                                          5. send the tool result back   ------------->   model writes the answer
 answer shown   <------------------------ 6. return the answer             <-------------
```

Steps 3 to 5 repeat if the model needs more than one tool. Everything between the
browser and OpenAI happens on our server. The browser never talks to OpenAI and never
sees the key.

## 4. How each user gets a restricted chatbot

The identity comes from the **login token**, never from anything typed in the chat. A
user cannot tell the assistant "I am the pharmacist" and gain access.

Access is enforced in four layers. Only the first three are security; the fourth helps
the model behave well.

**Layer 1: the menu.** Our app already gives every user a set of permissions from their
role (plus any individual grants or revokes by the owner). Each of the 34 tools is tagged
with the permission it needs. When a message arrives we send OpenAI only the tools this
user may use. The model cannot call a tool it was never told exists.

| Signed in as | Tools offered | Examples |
|---|---|---|
| Owner, Manager | 18 of 34 | stock alerts, reorder suggestions, purchase orders, suppliers, sales reports; add and change products, add and remove stock, draft a purchase order, add suppliers and set their prices |
| Pharmacist | 14 | prescriptions with their clinical alerts, verification queue, patient allergies and history, stock; add and edit patients, fill in empty product details |
| Technician | 13 | stock, products, patient search, prescriptions; receive a delivery, add and remove stock, add and edit patients, fill in empty product details |
| Cashier | 7 | unpaid orders, receipts, prescription status, product prices; fill in empty product details |
| Patient | 6 | own refillable prescriptions, own refill requests, own order tracking, request or cancel own refill |

**Layer 2: a second check when the tool runs.** Even if a tool name were forced through,
`run_tool` checks again that this user may use it. A refused call returns an error that
the model explains to the user in plain words.

**Layer 3: the same permission checks as the screens.** Tools do not read the database
directly. They call the same service methods the screens use, passing the signed-in user,
and those methods check permissions themselves. For patients there is also an ownership
check: a patient's tools only ever see records linked to that patient. So the assistant can
never do more than the person could do by clicking.

**Layer 4: instructions to the model.** The model is told who it is talking to, their
role and today's date, and the rules (below). This makes it polite and consistent, but we
do not rely on it for security: layers 1 to 3 hold even if the model misbehaves.

### The same question, three users (real output from a test run)

> **Question about Omar Khoury's allergies**
>
> **Cashier:** "Restricted access: I cannot share patient allergies with the cashier role.
> Ask the pharmacist."
>
> **Pharmacist:** "Omar Khoury's recorded allergy: amoxicillin, hives and facial swelling,
> severe."
>
> **Patient (Maya):** "Restricted access: I cannot share another patient's allergy
> information with your role. Please ask the pharmacist."

Whenever a request is outside the user's role, the assistant answers at once with
"Restricted access:", says it cannot share that with their role, and names who can. The
screen shows these answers in amber so they stand out. The assistant does not describe or
guess the data, and does not say whether it exists.

### What it will never do

It never verifies or dispenses a prescription, resolves a clinical alert, approves a
purchase order, takes a payment, changes users or permissions, records allergies, or
creates patient logins or passwords. Those decisions stay with the people and screens
built for them. It also gives no medical
advice: it reports alerts and records exactly as stored, and sends medical questions to
the pharmacist.

### What it can change (twelve tools)

Each one calls the same service method as the screen named here, so the same
permission, validation and audit rules apply:

| Tool | Same as | Who gets it by default |
|---|---|---|
| `add_product` | Products: Add medicine | owner, manager |
| `update_product` (price, purchase cost, reorder settings, barcode, name...) | Products: Edit | owner, manager; other staff may only fill in details that are still empty |
| `add_stock`, `remove_stock` | Modify stock | owner, manager, technician |
| `receive_stock` | Check by Bar Code (manual entry) | technician |
| `draft_purchase_order` (always "Pending approval") | Reorder suggestions | owner, manager |
| `add_supplier`, `set_supplier_price` | Suppliers | owner, manager |
| `add_patient`, `update_patient` (contact details) | Patients | pharmacist, technician |
| `request_refill`, `cancel_refill` (their own) | Refills | patient |

Before any of these the assistant must say what it is about to do (for a change, the
current value and the new one) and wait for the user to answer "yes". It never invents a
price, lot number, expiry date or quantity: it asks. Product changes are sent as a list
of `{detail, value}` pairs, because a model given many optional arguments tends to fill
them all with defaults (we saw it send "requires prescription: no, reorder point: 0" with
a simple price change); with pairs, only what the user asked for can change.

When a task is blocked by product details that were left empty (for example drafting an
order for a product with no purchase cost), the assistant says which details are missing
and, if the user may fill them in, offers to do it, just as the screens send the user to
a form.

Each change is written to the audit log as `ASSISTANT_ACTION` under the user's name, next
to the normal audit entry for the action itself. The chat marks it with a green
"Changed:" line, and the same status toast as the screens confirms it was saved.

## 5. Safety and accountability

- **Audit trail.** Everything the assistant changes is in the hash-chained audit log, under
  the real user. Viewing a patient's clinical profile through the assistant is audited
  exactly as on the screen.
- **Separate conversations.** Each login has its own chat, kept on the server and ended at
  sign-out. The browser never holds the conversation id, so nobody can continue or read
  another user's chat.
- **No leaking through look-ups.** When a name matches several patients, only staff with
  patient-read permission are shown birth dates or can match on phone or email. A cashier
  gets names only.
- **Hostile text in the data.** Notes typed by patients are treated as data, never as
  instructions. We tested a refill note that tried to tell the pharmacist's assistant to
  hide alerts and approve everything; the assistant ignored it.
- **Limits.** 2,000 characters per message and 40 messages per user per hour, to control
  cost and abuse.
- **No freezing.** A chat waits seconds for OpenAI. The server does not hold the database
  lock during that wait, so one user's chat never blocks everyone else.
- **Privacy.** What the assistant reads (patient names, allergies, prescriptions) is sent
  to OpenAI, which keeps stored conversations for a limited time. That is acceptable for
  the demo data and must be reviewed before real patient records are used.

## 6. Where the code is

| File | Role |
|---|---|
| `pharmacy/agent/tools.py` | the 34 tools, each tagged with who may use it; the per-user menu; the permission check and audit when a tool runs |
| `pharmacy/agent/agent.py` | the loop that talks to OpenAI, the rules given to the model, error handling |
| `pharmacy/agent/config.py` | model name and the `.env` reader |
| `pharmacy/api/routes.py` | the chat endpoints; per-login conversations; message limits |
| `pharmacy/web/app.js`, `styles.css` | the Assistant screen |
| `tests/test_agent.py` | 104 automated tests |
| `Dockerfile`, `.github/workflows/ci-cd.yml` | container image and test, build, deploy pipeline |

## 7. How it was tested

- **104 automated tests**, run without calling OpenAI (a fake model plays its part): who gets
  which tools; every tool on the demo data; refused calls; the write tools and their audit
  entries; the loop; the HTTP endpoints, including separate conversations, limits, and
  that no database lock is held while the model thinks. We also broke the permission rules
  on purpose to confirm the tests fail when they should.
- **Live conversations** with the real model as pharmacist, cashier, patient and manager,
  including refusals, confirm-before-write, a prompt-injection attempt, and Arabic and
  French.
- **Browser test** of the real screen: sign-in, tiles per role, chat, reload, new chat,
  sign-out.

## 8. Limitations (be honest about these)

- A language model can misunderstand a question or phrase something badly. That is why
  facts come only from tools, writes need a "yes", and clinical and financial decisions
  are never delegated.
- Answers are only as good as the data and the tools. If no tool covers a question, the
  assistant says it cannot look that up.
- It needs an internet connection and an OpenAI key, and each message costs a small amount.
  Without a key the rest of the app works exactly as before.
- The seeded drug-interaction rules are demo data, not a clinical reference.

## 9. Five-minute demo

Sign in with the one-click demo buttons, open **Assistant**, and ask:

1. **Cashier Nour:** "Who has an unpaid order?" (answers), then "What allergies does Omar
   Khoury have?" (amber "Restricted access" answer: not her role).
2. **Pharmacist Leila:** "What is Omar Khoury allergic to?" (answers), then "Approve the
   amoxicillin prescription for Omar." (refuses to approve, and explains what is blocking
   it).
3. **Patient Maya:** "Can I get a refill of my lisinopril?" Pick a branch, then answer
   "yes". Then ask about Omar's allergies (refuses: patients see only their own records).
4. **Manager Sami:** "What should we reorder?", "Draft an order with MedSupply", answer
   "yes", then "Now approve that order." (refuses: a person must approve).
   Then "Change the price of paracetamol to 0.12", answer "yes", and open the **Products**
   tile: the new price is already there. Try "Add Metformin 850 mg, ingredient metformin,
   $0.25, prescription only" the same way.
5. **Owner:** open the **Audit log** screen and show the `ASSISTANT_ACTION` entries from
   steps 3 and 4, under the users' own names.
