# Google sign-in and separate customer accounts — design

Approved in chat on 2026-12-26.

## Why

ARGUS has one book, the owner's. Everyone else borrows a look at it through a
24-hour guest key. To have customers, each person needs their own way in and
their own data, without the owner paying for their AI research.

## Goals

- A "Continue with Google" button on the first screen. The owner key, guest
  keys and the preview key keep working unchanged.
- Only people the owner has approved get in, using the existing access-request
  list. One setting opens it to everyone later.
- Each customer has their own positions, watchlist, profile and saved research,
  starting empty. Nobody sees anybody else's, and nobody sees the owner's.
- Customers pay for AI research with their own provider key.
- A customer can delete their account and everything in it.
- One visitor's failed sign-ins cannot block sign-in for other visitors.

## Not in this change

Paid plans, saved customer AI keys, password or email-link sign-in, other
sign-in providers, data export.

## Must not happen

- A customer request that reads or writes the owner's book, on any route.
- A customer's research spending the owner's provider credit.
- A new package or an external script in the browser.
- Any change to the primary keys or CHECK constraints of live tables.

## Approaches considered

| | Trade-off |
|---|---|
| **Google sign-in built into ARGUS (chosen)** | No monthly fee, no new package, no passwords to keep. We own about 150 lines of sign-in code. |
| Login service (Clerk, Auth0) | Less code, but another account, another bill later, and its script would need the page's security policy loosened. |
| Emailed sign-in link | No Google account needed, but ARGUS sends no email today, so it needs a mail provider and deliverability work. |

## How it works

**Sign-in.** The button is a plain link to `/auth/google/start`. The server
sends the browser to Google with a one-time `state`, a `nonce` and a PKCE
challenge, remembered in a 10-minute HttpOnly cookie. Google returns to
`/auth/google/callback`; the server swaps the code for an ID token directly
with Google over HTTPS and checks issuer, audience, expiry, nonce and
`email_verified`. A person is identified by Google's `sub`, never by email.
No Google token is stored.

**Who gets in.** A known `sub` signs in. An unknown one needs an approved row
in `access_requests` for its verified email; otherwise a request is filed and
the owner is notified. Approving a request that came through Google does not
mint a guest key, because the person signs in with Google instead.
`ACCOUNTS_OPEN=1` admits anyone the owner has not denied. The owner can suspend
and restore an account; suspending ends its sessions.

**Separate data.** Customers get new tables (`users`, `user_sessions`,
`user_positions`, `user_watchlist`, `user_profiles`, `user_research_runs`), all
keyed by a random `user_id`. The owner's tables are not touched, so a query for
a customer cannot return an owner row by forgetting a filter. One portable SQL
file, `accounts.py`, serves SQLite and Postgres through a small `store.txn()`
that both backends provide.

**One door to a book.** Routes never call `store.positions()` and friends.
They ask for `_book(ctx)`, which returns the owner's book or that customer's,
with the same methods. A test fails the build if `api.py` reaches past it.

**Money.** Routes that spend the owner's provider key refuse customers. They
use the existing own-key routes, which now also admit a signed-in customer when
anonymous own-key research is off.

**Limits per customer.** 50 positions, 50 watchlist names, 20 saved runs per
ticker and 100 in all.

## Proof

`scripts/verify_accounts.py` signs in two customers against a fake Google,
plants marked data in the owner's book and in each customer's, then calls every
route in the app as each of them and fails if a marker crosses over. It runs
against SQLite and Postgres.

## Left to the builder

Screen wording and layout, error wording, file layout inside the above.
