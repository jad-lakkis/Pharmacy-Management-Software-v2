"""Chat with the assistant in the terminal as one of the demo users (a development tool).

    python -m pharmacy.agent --user leila        # pharmacist
    python -m pharmacy.agent --user maya         # patient
    python -m pharmacy.agent --user cashier --db data/pharmacy.db

By default it uses a throwaway in-memory copy of the demo data, so what you
try cannot touch ``data/pharmacy.db``. It skips the login screen: it is for
the person who already has the database file, like the CLI of any database.
"""

import argparse
import sys

from ..repositories import Repositories
from ..seed import DEMO_ACCOUNTS, seed
from ..services import PharmacyApp
from . import agent_status, load_env, run_agent
from .config import model_name
from .tools import available_tools


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pharmacy.agent", description="Chat with the pharmacy assistant")
    parser.add_argument("--user", default="leila", help=f"username ({', '.join(DEMO_ACCOUNTS)})")
    parser.add_argument("--db", help="use this SQLite file instead of a throwaway demo database")
    args = parser.parse_args(argv)

    load_env()
    ready, reason = agent_status()
    if not ready:
        print(reason, file=sys.stderr)
        return 1

    if args.db:
        repos = Repositories.sqlite(args.db)
    else:
        repos = Repositories.in_memory()
        seed(repos)
    app = PharmacyApp(repos)
    user = repos.users.by_username(args.user)
    if user is None:
        print(f"No user called '{args.user}'.", file=sys.stderr)
        return 1

    print(f"Signed in as {user.display_name} ({user.role.value.lower()}). Model: {model_name()}.")
    print("Tools: " + ", ".join(t.name for t in available_tools(app, user)))
    print("Type a message. 'quit' leaves.\n")
    previous = None
    while True:
        try:
            text = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if text.lower() in ("quit", "exit"):
            break
        if not text:
            continue
        reply = run_agent(app, user, text, previous, verbose=True)
        previous = reply.response_id
        print(f"\nassistant> {reply.answer}\n")
    repos.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
