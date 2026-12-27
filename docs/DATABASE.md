# Moving the database to Neon

ARGUS on Cloud Run needs a Postgres database. Neon's free plan is $0 a month and
wakes in under a second, where a stopped Cloud SQL database needs about ten
minutes. This page moves a live site from Cloud SQL to Neon. Allow about an hour,
most of it waiting.

Nothing here changes the old database, so until you delete it you can go back.

**You need:** the Google account that runs the site, and this version of ARGUS
already deployed. Older versions show an error on the first visit after Neon has
gone to sleep.

## 1. Make the Neon database

1. Sign up at <https://console.neon.tech> (no card needed) and press **New
   Project**. Name it `argus`.
2. **Region:** the one nearest your Cloud Run service. It cannot be changed
   later, and a distant one makes every page slow. Your service's region is shown
   in the Cloud Run list.

   | Cloud Run region | Neon region |
   |---|---|
   | `us-central1`, `us-east5` | US East (Ohio) |
   | `us-east1`, `us-east4` | US East (N. Virginia) |
   | `us-west1`, `us-west2` | US West (Oregon) |
   | `asia-south1`, `asia-southeast1` | Asia Pacific (Singapore) |
   | `europe-west1`, `europe-west3`, `europe-west4` | Europe (Frankfurt) |
   | `europe-west2` | Europe (London) |

3. **Postgres version:** 16, the one ARGUS is tested on. Leave the other services
   off. Press **Create project**.
4. **Computes** → **Edit**: set both the smallest and the largest size to
   **0.25**. This makes the free hours last longest.
5. Press **Connect**, turn **Connection pooling** off, and copy the address. It
   starts with `postgresql://` and contains a password, so keep it out of chat
   and screenshots.

Do not point ARGUS at it yet. It has to be empty for the next step.

## 2. Copy the data

Do this when nobody is using the site, and do not change your portfolio again
until step 3 is done: later changes would stay in the old database.

Open <https://shell.cloud.google.com>, a terminal in your browser that is already
signed in to Google Cloud. Pick your project:

```bash
gcloud config set project YOUR-PROJECT-ID
```

Start the old database if it is asleep. This can take ten minutes.

```bash
gcloud sql instances patch argus-db --activation-policy=ALWAYS
```

If you set up the idle check, pause it so it does not stop the database halfway.
The first command shows the job's name for the second:

```bash
gcloud scheduler jobs list --location=YOUR-REGION
```

```bash
gcloud scheduler jobs pause JOB-NAME --location=YOUR-REGION
```

Open a private line to the old database:

```bash
curl -o ~/cloud-sql-proxy https://storage.googleapis.com/cloud-sql-connectors/cloud-sql-proxy/v2.28.4/cloud-sql-proxy.linux.amd64
chmod +x ~/cloud-sql-proxy
sudo mkdir -p /cloudsql && sudo chmod 777 /cloudsql
~/cloud-sql-proxy --unix-socket /cloudsql "$(gcloud sql instances describe argus-db --format='value(connectionName)')" &
```

Wait until it says it is ready for new connections, then press Enter. Get ARGUS
and the one package the copy needs:

```bash
git clone https://github.com/DevQuantML/Argus_Stock_Agent.git ~/argus
python3 -m venv ~/argus-copy && ~/argus-copy/bin/pip install psycopg2-binary
```

Now the two addresses. Each command waits for you to paste one and press Enter.
Nothing appears as you paste.

The old address is the value of `DATABASE_URL` in Cloud Run: your service →
**Edit & deploy new revision** → **Variables & Secrets**. If it is a secret there,
open it in Secret Manager → **View secret value**.

```bash
read -rs OLD_DATABASE_URL && export OLD_DATABASE_URL
```

The new one is the Neon address from step 1:

```bash
read -rs NEW_DATABASE_URL && export NEW_DATABASE_URL
```

Copy:

```bash
~/argus-copy/bin/python ~/argus/scripts/copy_database.py
```

It lists every table, compares each with the original, and ends with **Done**.
Anything else means nothing was copied, and the message says why.

## 3. Switch ARGUS over

In Cloud Run: your service → **Edit & deploy new revision** → **Variables &
Secrets**.

- Change `DATABASE_URL` to the Neon address. If it is a secret, add a new version
  to that secret instead, and make sure the service uses the latest one.
- Remove `DB_AUTOSLEEP`, `DB_AUTOSLEEP_INSTANCE`, `DB_IDLE_MINUTES` and
  `IDLE_CHECK_TOKEN`. They control the old database.
- Add `DB_LAZY_START` with the value `1`. ARGUS then connects when somebody first
  needs the database, not when it starts. While Neon cannot be reached, the site
  stays up for visitors who are not signed in.

Press **Deploy**.

**What `DB_LAZY_START` costs you:** a wrong address no longer stops a deploy.
ARGUS still refuses to start when the address is not written like one, and the
site then keeps running on the old revision. But an address that only looks right,
such as one with an old password, goes live. So **sign in after every deploy to
check.** If ARGUS says that it cannot reach its database, or could not check
whether you are signed in, correct `DATABASE_URL` and deploy again.

**Check it:** open the site. You should still be signed in, with your holdings
there. Leave it alone for ten minutes, then reload. It should come up in a few
seconds.

## 4. Retire the old database

Stop it:

```bash
gcloud sql instances patch argus-db --activation-policy=NEVER
```

Keep it for a week or two in case you need to go back. A stopped database is not
free: Google charges for its storage, and $0.01 an hour for its public IP address,
which is about $7 a month.

Then delete it. **This cannot be undone.**

```bash
gcloud scheduler jobs delete JOB-NAME --location=YOUR-REGION
```

```bash
gcloud run services update YOUR-SERVICE --region=YOUR-REGION --clear-cloudsql-instances
```

```bash
gcloud sql instances delete argus-db
```

**To go back before then:** start the old database, and put its address back in
`DATABASE_URL`. Anything saved since the move stays in Neon.

## What the free plan gives you

Checked 26 December 2026 at <https://neon.com/docs/introduction/plans>.

| | Free plan | What it means for ARGUS |
|---|---|---|
| Storage | 1 GB | Far more than a portfolio and saved research need |
| Running time | 100 compute-hours a month | 400 hours awake at the smallest size, about 13 a day |
| Sleep | After 5 minutes without use | The next page takes a moment longer |
| Undo | Last 6 hours, and 1 snapshot | **No daily backup.** See below |

Only signed-in people use up running time. A visitor who has not signed in never
touches the database, even with the page open all day.

**If the hours run out**, the database stops until the next month. With
`DB_LAZY_START=1` the site stays up: prices, charts and news still work, but nobody
can sign in or see their portfolio. Without that setting ARGUS cannot start at
all, and every restart wakes the database and uses up some of the hours. Neon
shows your usage on the project page. The paid plan has no monthly fee: at the
smallest size it costs about $0.03 for each hour awake, or about $19 for a whole
month without a break.

**Backups:** Neon can undo only the last 6 hours, so set up the nightly copy in
[`BACKUPS.md`](BACKUPS.md). Before anything risky, `copy_database.py` also makes a
full copy into a second, empty Neon project: give it the live address as the old
one. Delete that second project within 30 days. It keeps everybody who deletes their
account from then on, and your privacy page promises that copies are gone within
about 40 days.
