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
2. Press **Get started** and fill in the app name, a support email, **External**
   and a contact email. Agree to Google's policy and press **Create**. If there is
   no such button, check the same things under **Branding** and **Audience**.
3. **Audience** → **Publish app**, and confirm, so the status reads **In
   production**. ARGUS only asks for name and email, so Google does not need to
   review it. People see your site's address on Google's page, not the app name:
   showing the name needs a brand check, with a domain you own, a home page and a
   privacy page. Yours is `https://YOUR-SITE/privacy`.
4. **Clients** → **Create client** → **Web application**. Under **Authorised
   redirect URIs** add exactly this, with your own site address:

   ```
   https://YOUR-SITE/auth/google/callback
   ```

5. Copy the **client ID** and **client secret**. Google shows the secret only this
   once; if you lose it, add a new one on the client's page. It is a password: keep
   it out of the code, chat and screenshots. Google deletes a client that nobody
   uses for six months.

**Your site address:** Cloud Run can give one site two addresses. Use the one you
open and share, here and in `PUBLIC_BASE_URL`. Someone who starts on the other one
is sent to this one to sign in.

## 2. Give the values to the server

| Setting | Value |
|---|---|
| `GOOGLE_CLIENT_ID` | the client ID |
| `GOOGLE_CLIENT_SECRET` | the client secret |
| `PUBLIC_BASE_URL` | `https://YOUR-SITE`, with nothing after the name |
| `TRUST_PROXY` | `1` on Cloud Run. Without it all visitors share one limit, so one stranger's wrong keys can lock everybody out for 15 minutes |
| `ACCOUNTS_OPEN` | leave blank: you approve each person. `1` lets anyone in |
| `CONTACT_EMAIL` | the email address your privacy page shows. Everybody can read it. Leave it blank to show none |

On Cloud Run: open the service → **Edit & deploy new revision** → **Variables &
secrets**. Add the client secret as a *secret*, the rest as plain variables. The
account the service runs as needs the role **Secret Manager Secret Accessor** on
that secret, or the new revision fails and the old one keeps running. For a local
run, put them in `.env`, use `PUBLIC_BASE_URL=http://localhost:8000`, and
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

To delete a request, whatever its status, press **DELETE** beside it in
**ACCESS://REQUESTS**. Accounts, sessions and guest keys keep working, and the same
address can ask again. A guest key made for that request no longer shows the email:
the key list says *someone (request removed)*. To keep someone out, use DENY or
SUSPEND instead.

Limits: 1,000 accounts, and for each one 50 holdings, 50 watchlist tickers and
the last 100 research runs.

**To turn it off,** remove `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and
`PUBLIC_BASE_URL`. That stops new sign-ins only: whoever is already signed in stays
so for up to 30 days, unless you SUSPEND them.

## 4. Before you open it to everyone

- Every sign-in needs the database, so with `DB_AUTOSLEEP=1` a customer can wait
  ten minutes for their first page. Move to Neon first, which wakes in under a
  second: [`DATABASE.md`](DATABASE.md).
- Arrange database backups (Neon's free plan keeps only six hours). DELETE MY
  ACCOUNT erases the live copy at once; backups lose it when they expire. The
  privacy page promises that this takes about 40 days, so do not keep a backup
  longer than that, or change the sentence in `static/js/copy.js`.
- Keep the notes about deleted accounts. Each deletion puts one line in the server
  log, and sends it to you on Telegram if that is set up: the account number and
  the time, not who it was. Without Telegram that line is the only record, and
  Cloud Run keeps its log for 30 days unless you change that. So set up Telegram
  (`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, explained in `.env.example`), or
  copy each line somewhere safe within the 30 days.

  You need the notes because a backup from before the deletion brings the account
  back. After restoring one, delete the account again: put the number in all three
  places below and run this in the restored database (at Neon: **SQL Editor**).
  Step 6 of [Restoring](BACKUPS.md#restoring) says what else to repeat.

  ```sql
  UPDATE guest_keys SET label = 'someone (request removed)' WHERE lower(label) IN
    (SELECT unnest(ARRAY[email_norm, lower(email)]) FROM users WHERE id = 'ACCOUNT-NUMBER');
  DELETE FROM access_requests WHERE email_norm IN
    (SELECT unnest(ARRAY[email_norm, lower(email)]) FROM users WHERE id = 'ACCOUNT-NUMBER');
  DELETE FROM users WHERE id = 'ACCOUNT-NUMBER';
  ```
- Read your privacy page, `https://YOUR-SITE/privacy`, and check that it is true
  for your site. Its wording is in `static/js/copy.js`, which the sign-in screen
  and PROFILE use too; if you store or send anything new, update it there. Set
  `CONTACT_EMAIL`, so that people can reach you.
- Publish terms of use. ARGUS has none.

## Check it

`python scripts/verify_accounts.py` signs people in through a stand-in Google and
tries every route as every kind of caller. Free, no network. With `DATABASE_URL`
set it runs the same checks on that Postgres; use an empty test database, never
the live one.
