# Customer accounts: sign in with Google

Off until you set three values. With them, the first screen shows **Continue
with Google**, and each person who signs in gets their own empty portfolio,
watchlist, profile and saved research. Your owner key keeps working as before.

| Who | Portfolio they see | AI research |
|---|---|---|
| You (owner key) | Yours | Your provider keys |
| Customer (Google) | Their own | Their own AI key, pasted in CONFIG, kept in their tab only |
| Guest key | Yours, read-only | One dive on your key |
| No account | None | Their own key, if `ALLOW_BYOK_VISITORS=1` |

## 1. Get the sign-in credential from Google (free)

1. Open <https://console.cloud.google.com/auth/overview> and pick your project.
2. **Branding**: enter the app name and a support email, and add your site under
   authorised domains if asked. Save.
3. **Audience**: choose **External**. Then press **Publish app** and confirm, so
   the status reads **In production**. ARGUS only asks for name and email, so
   Google does not need to review it.
4. **Clients** → **Create client** → **Web application**. Under **Authorised
   redirect URIs** add exactly this, with your own site address:

   ```
   https://YOUR-SITE/auth/google/callback
   ```

5. Copy the **client ID** and **client secret**. The secret is a password: keep
   it out of the code, chat and screenshots.

## 2. Give the values to the server

| Setting | Value |
|---|---|
| `GOOGLE_CLIENT_ID` | the client ID |
| `GOOGLE_CLIENT_SECRET` | the client secret |
| `PUBLIC_BASE_URL` | `https://YOUR-SITE`, with nothing after the name |
| `ACCOUNTS_OPEN` | leave blank: you approve each person. `1` lets anyone in |

On Cloud Run: open the service → **Edit & deploy new revision** → **Variables &
secrets**. Add the client secret as a *secret*, the rest as plain variables. For
a local run, put them in `.env`, use `PUBLIC_BASE_URL=http://localhost:8000`, and
add `http://localhost:8000/auth/google/callback` as a second redirect address.

If the button does not appear, one of the three values is missing or
`PUBLIC_BASE_URL` is not a plain `https://` address.

## 3. Letting people in

A new person signs in, is told to wait, and shows up under **PROFILE →
ACCESS://REQUESTS** marked *Signed in with Google* (and on Telegram, if set up).
Approve them, then tell them yourself: no email is sent.

**ACCESS://ACCOUNTS** lists everyone who has joined. **SUSPEND** signs a person
out everywhere at once and keeps their data; **RESTORE** lets them back in. You
see their name, email and last sign-in, never their holdings.

The owner can also delete a request (`DELETE /api/admin/access-requests/{id}`),
whatever its status. It changes no account, session or guest key, and the same
address can ask again. To keep someone out, use DENY or SUSPEND instead.

Limits: 1,000 accounts, and for each one 50 holdings, 50 watchlist tickers and
the last 100 research runs.

## 4. Before you open it to everyone

- Every sign-in needs the database, so with `DB_AUTOSLEEP=1` a customer can wait
  ten minutes for their first page. Move to Neon first, which wakes in under a
  second: [`DATABASE.md`](DATABASE.md).
- Arrange database backups (Neon's free plan keeps only six hours), and decide how
  long they are kept. DELETE MY ACCOUNT erases the live copy at once; backups lose
  it when they expire.
- Publish terms and a privacy page. The in-app wording is in
  `static/js/copy.js`; if you store or send anything new, update it there.

## Check it

`python scripts/verify_accounts.py` signs people in through a stand-in Google and
tries every route as every kind of caller. Free, no network. With `DATABASE_URL`
set it runs the same checks on that Postgres; use an empty test database, never
the live one.
