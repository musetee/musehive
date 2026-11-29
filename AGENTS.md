# musehive

Code only (repository layout: this publishable code repository plus a separate private log repository). Keep it publishable from the first commit.

- Plans, ledger, reviews, run records, machine names and private configuration go to a separate private log repository (never this code repo). Read its `AGENTS.md` before changing anything.
- Commits here use this repository's own noreply identity (`git config` in this folder), not a machine name.
- The page reaches the agents through what each machine already runs (herdr, its own agent CLIs). It replaces none of them, and it never installs external workflow tools its own way: it calls the released installers.
- It listens only on the private network address. Credentials stay on the machine they belong to; none in the page, its logs or this repository.
