# Outside timer setup (cron-job.org)

GitHub's own schedule never started our scans, so a free outside timer does it instead.
**You only need ONE timer.** Every 10 minutes it starts the games scan, and the first games scan of each hour
also starts the full scan by itself.

What you'll do: **(A)** make a GitHub token → **(B)** make a cron-job.org account → **(C)** create one cronjob → **(D)** tell Claude.
Total: about 10 minutes.

---

## A. Create a GitHub token (about 3 minutes)
The token is a password that only lets the timer start your scans. It can't read or change anything else.

1. Go to **https://github.com/settings/personal-access-tokens/new** (log in if asked).
2. **Token name:** `arb timer`
3. **Expiration:** open the menu → **Custom** → pick a date about **1 year** away (the longest allowed).
   *Put a reminder in your calendar a few days before that date to make a new token.*
4. **Repository access:** pick **Only select repositories** → in the menu, pick **arb-scanner**.
5. **Permissions:** click **Add permissions** (or open **Repository permissions**) → find **Actions** →
   set it to **Read and write**. Leave everything else as is. ("Metadata: Read-only" turns on by itself; that's fine.)
6. Click **Generate token** at the bottom, and confirm if asked.
7. **Copy the token** (it starts with `github_pat_`). GitHub only shows it once.
   Keep the tab open until step C is done. **Don't send it to anyone, including Claude.**

## B. Create a cron-job.org account (about 2 minutes)
1. Go to **https://cron-job.org** → **Sign up** (it's free).
2. Confirm your email, then log in. You'll land on the **Dashboard**.

## C. Create the cronjob (about 5 minutes)
1. Click **Cronjobs** → **Create cronjob**.
2. On the first tab (**Common**):
   - **Title:** `Arb scanner`
   - **URL:** copy this exactly:
     ```
     https://api.github.com/repos/jimmylecinski/arb-scanner/actions/workflows/scan-games.yml/dispatches
     ```
   - **Enable job:** on
   - **Execution schedule:** pick **Every 10 minutes**. (If you only see a custom option: minutes `*/10`,
     every hour, every day, every month, every weekday.)
   - **Notify me:** tick **when execution fails**, so you get an email if it ever breaks (for example when the token expires).
3. Open the **Advanced** tab:
   - **Request method:** `POST`
   - **Headers:** click **Add** 3 times and fill in:

     | Key | Value |
     |---|---|
     | `Accept` | `application/vnd.github+json` |
     | `Authorization` | `Bearer ` + your token. Type `Bearer`, one space, then paste the token: `Bearer github_pat_...` |
     | `Content-Type` | `application/json` |

   - **Request body:** copy this exactly:
     ```
     {"ref":"main"}
     ```
4. Click **Test run** (if there's a button for it) → **Start test run**. You want the response to be **204 No Content**.
   - **401** or **403** = the token is wrong or missing the Actions permission. Redo step A and paste it again (check `Bearer` + space).
   - **404** = the URL has a typo, or the token can't see arb-scanner.
   - **422** = the request body isn't exactly `{"ref":"main"}`.
5. Click **Create** (or **Save**).

## D. Tell Claude "timer done"
Claude checks that runs are starting every 10 minutes and that the full scan runs once an hour.

---

### Later
- **Pause the alerts:** on cron-job.org, switch the job's **Enabled** toggle off.
- **Token expired** (you'll get a failure email): repeat step A, then on cron-job.org edit the job → Advanced →
  replace the `Authorization` value with `Bearer` + the new token.
- **See each run:** https://github.com/jimmylecinski/arb-scanner/actions
