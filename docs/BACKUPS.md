# Nightly backups

Neon's free plan can undo only the last 6 hours. This page sets up a copy of the
whole database every night, kept for 30 days in a private Google Cloud folder (a
*bucket*). Allow about 45 minutes, once.

Each night a small program:

1. copies the database and encrypts the copy with a passphrase that you keep,
2. opens the encrypted file again and restores it into a throwaway database,
3. stores the file only if that worked. Otherwise it stores nothing and says so.

**What is in a backup:** everything ARGUS has saved. Your portfolio, keys you
issued, and your customers' names, emails and holdings, so treat a file as
private. **What is not:** the settings in Cloud Run, such as `AGENT_SECRET` and
your provider keys. Keep those in your password manager.

## 1. Get ready

Open <https://shell.cloud.google.com>, a terminal in your browser that is already
signed in to Google Cloud. Paste one box at a time.

The first two boxes need your own values. The project ID is at the top of the Google Cloud
console, and the region is the one your ARGUS service has in the Cloud Run list,
such as `us-central1`.

```bash
export PROJECT=YOUR-PROJECT-ID
```

```bash
export REGION=YOUR-REGION
```

```bash
gcloud config set project "$PROJECT"
```

If the window closes before you are done, open it again and repeat these three,
and `export DB_SECRET` from step 3. If you were in the middle of step 3, start that
step again: what you pasted is gone.

You can repeat any step. If a command says that something *already exists*, or that
you already own it, it is there from an earlier try: go on with the next box. Only
the secrets in step 3 and the timer in step 7 need care, because the **old** value
stays in them. Both steps say what to do.

Switch on the services this needs, and get the ARGUS files:

```bash
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com cloudscheduler.googleapis.com
```

```bash
if [ -d ~/argus ]; then git -C ~/argus pull; else git clone https://github.com/DevQuantML/Argus_Stock_Agent.git ~/argus; fi
```

## 2. Make the bucket

A rule that deletes files after 30 days:

```bash
echo '{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 30}}]}' > ~/argus-lifecycle.json
```

The bucket, which can never be made public by accident:

```bash
gcloud storage buckets create "gs://$PROJECT-argus-backups" --location="$REGION" --uniform-bucket-level-access --public-access-prevention --lifecycle-file="$HOME/argus-lifecycle.json"
```

## 3. Save the two secrets

**The passphrase.** In your password manager, make a new entry called *ARGUS
backup passphrase* and let it generate 40 letters and digits. Without this
passphrase no backup can be opened, by you or by anyone else, and nobody can reset
it.

The next command waits for you to paste it and press Enter. Nothing appears as you
paste.

```bash
read -rs BACKUP_PASSPHRASE
```

```bash
printf '%s' "$BACKUP_PASSPHRASE" | gcloud secrets create argus-backup-passphrase --data-file=-
```

If it says that the secret **already exists**, an older passphrase is still in it, and
yours was not saved. This saves it. If you have backups from before, keep the older
passphrase too: they still need it.

```bash
printf '%s' "$BACKUP_PASSPHRASE" | gcloud secrets versions add argus-backup-passphrase --data-file=-
```

**The database address.** Find `DATABASE_URL` in Cloud Run: your service → **Edit
& deploy new revision** → **Variables & Secrets**.

- If it is a secret there, the backup can use the same one. Give its name:

  ```bash
  export DB_SECRET=NAME-OF-THAT-SECRET
  ```

- If it is a plain variable, copy its value and make a secret from it. After the
  second command, paste the value and press Enter.

  ```bash
  export DB_SECRET=argus-database-url
  ```

  ```bash
  read -rs LIVE_DATABASE_URL
  ```

  ```bash
  printf '%s' "$LIVE_DATABASE_URL" | gcloud secrets create "$DB_SECRET" --data-file=-
  ```

  If it says that the secret **already exists**, an older address is still in it, and
  yours was not saved. The job would back up that other database and report success
  every night. So do not skip this box, which saves yours:

  ```bash
  printf '%s' "$LIVE_DATABASE_URL" | gcloud secrets versions add "$DB_SECRET" --data-file=-
  ```

  Check it. This must say `SAME`:

  ```bash
  if [ -n "$LIVE_DATABASE_URL" ] && [ "$(gcloud secrets versions access latest --secret="$DB_SECRET")" = "$LIVE_DATABASE_URL" ]; then echo SAME; else echo DIFFERENT; fi
  ```

  If it says `DIFFERENT`, repeat the box that starts with `read` and the one under
  *already exists*, then check again.

**If the address changes later:** when the job uses the site's own secret, there is
nothing to do here, because it follows the site. Otherwise repeat the boxes for a plain
variable. The secret exists by then, so the one under *already exists* saves the new
address.

## 4. Make an account for the job

It can read these two secrets and use this one bucket, and nothing else.

```bash
gcloud iam service-accounts create argus-backup --display-name="ARGUS nightly backup"
```

If the next command says the account does not exist, wait a minute and paste it
again.

```bash
gcloud secrets add-iam-policy-binding "$DB_SECRET" --member="serviceAccount:argus-backup@$PROJECT.iam.gserviceaccount.com" --role=roles/secretmanager.secretAccessor
```

```bash
gcloud secrets add-iam-policy-binding argus-backup-passphrase --member="serviceAccount:argus-backup@$PROJECT.iam.gserviceaccount.com" --role=roles/secretmanager.secretAccessor
```

```bash
gcloud storage buckets add-iam-policy-binding "gs://$PROJECT-argus-backups" --member="serviceAccount:argus-backup@$PROJECT.iam.gserviceaccount.com" --role=roles/storage.objectUser
```

## 5. Install the job

This takes a few minutes. If it asks to continue, press **Y**.

```bash
gcloud run jobs deploy argus-backup \
  --source="$HOME/argus/ops/backup" \
  --region="$REGION" \
  --service-account="argus-backup@$PROJECT.iam.gserviceaccount.com" \
  --set-secrets="DATABASE_URL=$DB_SECRET:latest,BACKUP_PASSPHRASE=argus-backup-passphrase:latest" \
  --add-volume="name=backups,type=cloud-storage,bucket=$PROJECT-argus-backups" \
  --add-volume-mount="volume=backups,mount-path=/backups" \
  --memory=1Gi --max-retries=1 --task-timeout=10m
```

If the build is refused because an account lacks permission, allow Google's
builder to build, wait two minutes, and repeat the command above:

```bash
gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')-compute@developer.gserviceaccount.com" --role=roles/run.builder
```

## 6. Make the first backup

```bash
gcloud run jobs execute argus-backup --region="$REGION" --wait
```

```bash
gcloud run jobs logs read argus-backup --region="$REGION" --limit=50
```

A good run ends like this, with your own numbers, all the tables, and the time in
front of each line. If nothing shows up yet, wait a minute and ask again.

```
Copied and encrypted. Trying the file out on a throwaway server.
The file opens and restores. It holds:
  ...
  positions                  12 rows
  ...
  users                       3 rows
  watchlist                   8 rows
Stored argus-2026-12-27T021702Z.dump.gpg (48211 bytes).
```

`positions` is your own portfolio and `users` is your customers. If those numbers
look wrong, the job has the address of another database: save the right one as in
step 3, under *If the address changes later*, and start this step again.

A run that fails ends with a line that starts with `argus-backup:` and says which
step failed. The usual causes:

| It says | Look at |
|---|---|
| `pg_dump could not read the database` | The address changed: save the new one as in step 3, under *If the address changes later*. Or Neon's free hours are used up, or the database is newer than Postgres 16 |
| `BACKUP_DIR (/backups) is not a folder` | The two `--add-volume` lines in step 5 were left out |
| `could not write to /backups` | The last command of step 4 |

**Now prove that you can open it.** The job can only test the passphrase it was
given. This tests the one in your password manager. Copy the newest backup here:

```bash
mkdir -p ~/argus-restore && gcloud storage cp "$(gcloud storage ls "gs://$PROJECT-argus-backups" | tail -n 1)" ~/argus-restore/backup.dump.gpg
```

```bash
docker build -t argus-backup ~/argus/ops/backup
```

Paste the passphrase again, **from the password manager**, and press Enter:

```bash
read -rs BACKUP_PASSPHRASE && export BACKUP_PASSPHRASE
```

```bash
docker run --rm -e BACKUP_PASSPHRASE -v ~/argus-restore:/files argus-backup rehearse /files/backup.dump.gpg
```

You should see the same list. If it says that the passphrase is wrong, what you
pasted now is not what you pasted in step 3. Give the job this one, and start step 6
again:

```bash
printf '%s' "$BACKUP_PASSPHRASE" | gcloud secrets versions add argus-backup-passphrase --data-file=-
```

When it works, remove the copy:

```bash
rm -r ~/argus-restore
```

## 7. Run it every night

Allow the account to start this job:

```bash
gcloud run jobs add-iam-policy-binding argus-backup --region="$REGION" --member="serviceAccount:argus-backup@$PROJECT.iam.gserviceaccount.com" --role=roles/run.invoker
```

Start it at 02:17 every night. That is UTC; for your own time, change `Etc/UTC` to
a name such as `Europe/London`.

```bash
gcloud scheduler jobs create http argus-backup-nightly \
  --location="$REGION" \
  --schedule="17 2 * * *" --time-zone="Etc/UTC" \
  --uri="https://run.googleapis.com/v2/projects/$PROJECT/locations/$REGION/jobs/argus-backup:run" \
  --http-method=POST \
  --oauth-service-account-email="argus-backup@$PROJECT.iam.gserviceaccount.com"
```

If it says that the location is not supported, use a nearby one in the
`--location` line, and leave the `--uri` line as it is.

If it says that the job **already exists**, the timer from an earlier try is still
there, with its old settings. This gives it the new ones:

```bash
gcloud scheduler jobs update http argus-backup-nightly \
  --location="$REGION" \
  --schedule="17 2 * * *" --time-zone="Etc/UTC" \
  --uri="https://run.googleapis.com/v2/projects/$PROJECT/locations/$REGION/jobs/argus-backup:run" \
  --http-method=POST \
  --oauth-service-account-email="argus-backup@$PROJECT.iam.gserviceaccount.com"
```

Try the timer once. Two minutes later the list should show one more file.

```bash
gcloud scheduler jobs run argus-backup-nightly --location="$REGION"
```

```bash
gcloud storage ls "gs://$PROJECT-argus-backups"
```

## 8. Get an email when a backup fails (recommended)

Files are deleted after 30 days whether or not new ones arrive. If the job broke
and nobody noticed, a month later there would be no backup left.

Healthchecks.io is free for this. It expects a signal every night, and emails you
when it gets a bad one or none at all.

1. Sign up at <https://healthchecks.io> and add a check. **Period:** 1 day.
   **Grace time:** 2 hours.
2. Copy its ping address, which starts with `https://hc-ping.com/`, and put it in
   this command:

```bash
gcloud run jobs update argus-backup --region="$REGION" --update-env-vars=HEALTHCHECK_URL=YOUR-PING-ADDRESS
```

3. Run the first command of step 6 again. The check should turn green.

It is told only that a run worked or failed, never anything from the database.

## Once a month: a copy outside Google

If you ever lose this Google account, the copy on your own computer is the only
one left. In the console, open **Cloud Storage** → **Buckets** → the bucket whose
name ends in `-argus-backups`. Tick the newest file and press **Download**.

Then delete last month's file from your computer. Keep only one: old copies still
hold people who have since deleted their account.

## Restoring

You restore into a **new, empty** database, never over the one in use. The live
one stays as it is until you switch.

1. Make a new Neon project: step 1 of [`DATABASE.md`](DATABASE.md). Copy its
   address.
2. Open <https://shell.cloud.google.com> and repeat step 1 above. Then see which
   backups there are. The name holds the date and time, in UTC.

   ```bash
   gcloud storage ls "gs://$PROJECT-argus-backups"
   ```

3. Copy the one you want, and build the program:

   ```bash
   mkdir -p ~/argus-restore && gcloud storage cp "gs://$PROJECT-argus-backups/NAME-OF-THE-FILE" ~/argus-restore/backup.dump.gpg
   ```

   ```bash
   docker build -t argus-backup ~/argus/ops/backup
   ```

4. Paste the passphrase from your password manager after the first command, and the
   **new** database's address after the second:

   ```bash
   read -rs BACKUP_PASSPHRASE && export BACKUP_PASSPHRASE
   ```

   ```bash
   read -rs TARGET_DATABASE_URL && export TARGET_DATABASE_URL
   ```

5. Restore:

   ```bash
   docker run --rm -e BACKUP_PASSPHRASE -e TARGET_DATABASE_URL -v ~/argus-restore:/files argus-backup restore /files/backup.dump.gpg
   ```

   It lists every table with its number of rows. If it says that `the data IS
   restored` and only the counting failed, go on with 6. If you stopped it yourself,
   delete the new project, make another one and start again at step 4. After any other
   message nothing was written: solve what it says and run it again.

   **Only want to look at the old data? Stop here.** Look around in the new project's
   **SQL Editor**, then delete the **new** project and the folder (step 9). Leave out
   steps 6, 7, 8 and 10: they put the old data live and delete the database you use now.

6. Repeat what happened after the backup was made, because it is not in there. In
   Neon, open the **new** project → **SQL Editor**.

   **People who deleted their account** since then are back, and must be deleted
   again. ARGUS left you a note about each of them, with the account number and the
   time: `A customer deleted their account: ...`. Search for those words in Telegram.
   If you have not set that up, search the log of your ARGUS service in Cloud Run.
   [`ACCOUNTS.md`](ACCOUNTS.md#4-before-you-open-it-to-everyone) says more about these
   notes.

   For every note with a later time than the one in the backup's name, put the account
   number in all three places and run this in the **new** project. A note too many does
   no harm.

   ```sql
   UPDATE guest_keys SET label = 'someone (request removed)' WHERE lower(label) IN
     (SELECT unnest(ARRAY[email_norm, lower(email)]) FROM users WHERE id = 'ACCOUNT-NUMBER');
   DELETE FROM access_requests WHERE email_norm IN
     (SELECT unnest(ARRAY[email_norm, lower(email)]) FROM users WHERE id = 'ACCOUNT-NUMBER');
   DELETE FROM users WHERE id = 'ACCOUNT-NUMBER';
   ```

   If the old database still opens, check that you missed nobody. **Skip this check if
   you are restoring because the old database lost people:** they are missing there too,
   and you would delete customers who never left. Run this in both projects:

   ```sql
   SELECT id, suspended_at, email FROM users ORDER BY id;
   ```

   `id` is the account number. Whoever is in the new project and not in the old one has
   left: delete them in the same way. Go by the number and never by the email, which can
   change while the person stays. Somebody who left and came back has a new number, and
   has to ask for access again.

   **People you suspended** since then are active again. If the old database still opens,
   the list above shows who they are: they have a `suspended_at` only in the old project.
   (For this, the list is safe to use even if you had to skip the check.) In the new
   project:

   ```sql
   UPDATE users SET suspended_at = now()::text WHERE id = 'ACCOUNT-NUMBER';
   ```

   If the old database is gone, suspend them again on the site after step 7: **PROFILE**
   → **ACCESS://ACCOUNTS**.

   **Access requests** that you deleted since then are back too, and people you approved
   since then have to be approved again. Do both on the site after step 7: **PROFILE** →
   **ACCESS://REQUESTS**.

   **Keys you revoked** since then would work again. This cancels every guest key and
   the preview key. You can issue new ones afterwards.

   ```sql
   UPDATE guest_keys SET revoked_at = now()::text WHERE revoked_at IS NULL;
   ```

7. In Cloud Run, change `DATABASE_URL` to the new address: step 3 of
   [`DATABASE.md`](DATABASE.md). Everyone has to sign in again, you too.
8. Give the nightly job the new address as well, or it goes on copying the old
   database. If the job and the site share one secret, step 7 has done this.
   Otherwise:

   ```bash
   printf '%s' "$TARGET_DATABASE_URL" | gcloud secrets versions add argus-database-url --data-file=-
   ```

9. Make a backup and look at its numbers: the first two commands of step 6 above.
   Then remove the copy:

   ```bash
   rm -r ~/argus-restore
   ```

10. Once the new database works, delete the old Neon project, within 30 days. It keeps
    everybody who deletes their account from now on, and your privacy page promises
    that copies are gone within about 40 days.

This also works without Google, on any computer with Docker and the ARGUS files.
Save your monthly copy as `~/argus-restore/backup.dump.gpg` instead of copying it in
step 3.

## Changing something later

Start with step 1. **To get a newer version of the job:**

```bash
gcloud run jobs deploy argus-backup --source="$HOME/argus/ops/backup" --region="$REGION"
```

**To pause it.** Remember that the files it made still disappear after 30 days.

```bash
gcloud scheduler jobs pause argus-backup-nightly --location="$REGION"
```

**To change the passphrase,** make a new entry in the password manager, and keep the
old one: the files already stored still need it. Paste the new one after the first
command:

```bash
read -rs BACKUP_PASSPHRASE
```

```bash
printf '%s' "$BACKUP_PASSPHRASE" | gcloud secrets versions add argus-backup-passphrase --data-file=-
```

## What it costs

Usually nothing. Prices checked 27 December 2026.

| | Each month | Free each month |
|---|---|---|
| Cloud Run | 31 runs, billed as 1 minute each | About 4,000 such minutes |
| Cloud Scheduler | 1 job | 3 jobs per billing account, then $0.10 each |
| Cloud Storage | 30 files, usually well under 1 MB each | 5 GB in `us-central1`, `us-east1` and `us-west1`. Elsewhere, under a cent |
| Secret Manager | 2 secrets | 6 |
| Artifact Registry | The program, about 0.17 GB | 0.5 GB, then $0.10 per GB |
| Neon | About 3 hours awake | 400 hours at the smallest size |

The bucket keeps a deleted file for 7 more days in case you need it back, so a
backup is really gone after 37 days.
