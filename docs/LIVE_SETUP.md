# Live setup (v3): Telegram approvals, a Cloudflare tunnel, Gmail

How to run L.E.O. so that approving happens in Telegram and approved emails go out through Gmail. No terminal or Supabase is needed day to day. Until you choose to go live, every email goes to your own inbox.

```
your phone ── Telegram ──► n8n (localhost:5678, public through cloudflared)
                            │  form, approvals, Gmail
                            ▼
                         L.E.O. (127.0.0.1:8000, NOT public) ──► Supabase
```

- **n8n** is the only thing the tunnel exposes. Telegram has to reach it to deliver your button taps, and leads have to reach its form.
- **L.E.O.** stays on `127.0.0.1`: only n8n, on the same machine, calls it, with the `X-API-Key` secret.

## 0. Before you start

- Run `sql/v3.sql` in Supabase (SQL Editor → New query → Run). It's safe to run twice.
- Set these in `.env`:
  ```
  SEND_MODE=n8n
  TEST_RECIPIENT=you@gmail.com     # every email goes here while testing
  LEO_ALLOW_REAL_SEND=             # leave empty until you go live
  ```
  `SEND_MODE=n8n` with an empty `TEST_RECIPIENT` is refused (HTTP 503) unless `LEO_ALLOW_REAL_SEND=1`. A forgotten line can't email a real lead.
- L.E.O. reads `.env` when it starts, so **restart the server after editing it**.

## 1. Start L.E.O.

```powershell
py -m uvicorn server:app --host 127.0.0.1 --port 8000
```

## 2. A Telegram bot

1. In Telegram, message **@BotFather**, send `/newbot` and follow the steps. Copy the **token**.
2. Open a chat with your new bot and send it `/start`.
3. Get your IDs by opening this in a browser, with your token in it:
   `https://api.telegram.org/bot<TOKEN>/getUpdates`
   - `message.chat.id` is your **chat ID**, where the bot posts.
   - `message.from.id` is your **user ID**, the only person allowed to approve.

   In a private chat with the bot, the two are the same number.

   Do this **before** the first approval. In-chat approval registers a webhook for the bot, and after that `getUpdates` returns nothing.

## 3. The tunnel and `WEBHOOK_URL`

1. Start a tunnel to n8n:
   ```powershell
   cloudflared tunnel --url http://localhost:5678
   ```
   It prints a URL like `https://random-words.trycloudflare.com`.
2. Start n8n so it knows its public address. Use the exact URL, ending in `/`:
   ```powershell
   $env:WEBHOOK_URL = "https://random-words.trycloudflare.com/"
   npx n8n
   ```

Things to know:
- **A quick-tunnel URL changes every time cloudflared restarts.** After a restart, set the new `WEBHOOK_URL` and restart n8n. An approval prompt sent under the old URL may not resume. In that case decide it from the terminal: `py approve.py <lead_id>`, or `py approve.py --outbox <id>` for a follow-up. `GET /outbox/pending` lists follow-ups still waiting.
  - For a fixed URL, use a [named tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/), which needs a Cloudflare account and a domain.
- **The tunnel makes your n8n editor public too.** Use a strong password on your n8n owner account.
- **Approval buttons:** with `WEBHOOK_URL` on public HTTPS, Approve/Reject are one-tap buttons in the chat, and only your user ID can use them.
  - Without it, n8n falls back to **link buttons** (it logs a warning). Link buttons work, but anyone who gets hold of a link could open it. Don't forward approval messages.

## 4. Credentials in n8n

Create these under **Credentials** in n8n:

| Credential | Type | Values |
|---|---|---|
| Header Auth account | Header Auth | Name `X-API-Key`, Value = your `LEO_API_KEY` (the v2 one is reused) |
| Telegram | Telegram API | the bot token |
| Gmail | Gmail OAuth2 | see below |

**Gmail OAuth2** needs a Google Cloud OAuth client, which is free:
1. In [console.cloud.google.com](https://console.cloud.google.com/), create a project and enable the **Gmail API**.
2. Set up the **OAuth consent screen**: External, and add your Gmail address as a **test user**.
3. Under **Credentials**, choose Create credentials → OAuth client ID → Web application. Add the **OAuth Redirect URL** that n8n's Gmail credential dialog shows you.
4. Paste the client ID and secret into n8n and click **Sign in with Google**.

## 5. Import the workflows

In n8n, choose **Workflows → Import from file** for each:
- `n8n/leo-intake.json`: form → evaluate → Telegram approval → approve/reject → Gmail → confirm → notice. It has the same ID as the v2 intake workflow, so it replaces it; the form URL stays the same.
- `n8n/leo-followups.json`: daily at 09:00 → run the follow-up agent → each draft through Telegram, one at a time → Gmail → confirm → notice.

Then in each workflow:
1. Choose your credentials on every **HTTP Request** node (Header Auth account), every **Telegram** node, and the **Send with Gmail** node.
2. Replace `YOUR_TELEGRAM_CHAT_ID` (every Telegram node) and `YOUR_TELEGRAM_USER_ID` (the **Ask in Telegram** node) with the IDs from step 2.
3. Save. Leave the workflow inactive until the smoke test passes.

The send-and-wait node always formats with Telegram Markdown. L.E.O. returns `telegram_text`, already escaped, and the notice nodes escape their own text, so the message doesn't need changing.

## 6. Smoke test

Simulated sends first:

1. Set `SEND_MODE=simulate` and restart L.E.O.
2. Open the form (the **On form submission** node shows its URL) and submit a lead with your own details.
3. Within about a minute, Telegram shows the lead, its score, the reasoning and the draft. Tap **Approve & send**.
4. The bot replies: "Approved … SEND_MODE=simulate: nothing was emailed."

Then real sends to your inbox:

5. Set `SEND_MODE=n8n` and `TEST_RECIPIENT=you@gmail.com`, then restart L.E.O.
6. Submit another lead using a **made-up lead address**, and approve it.
7. The email arrives in **your** inbox with the subject `[TEST → made-up@address] …`. The bot confirms "Sent … (test inbox; the lead is …)".
8. Check that approving twice is refused. This should return **409** and send nothing:
   ```powershell
   curl.exe -X POST localhost:8000/leads/<lead_id>/approve -H "X-API-Key: <key>"
   ```

Follow-ups:

9. Make a test lead's follow-up due now, in the Supabase SQL Editor:
   ```sql
   update leads set follow_up_at = now() - interval '1 minute' where id = '<lead_id>';
   ```
10. Open **L.E.O. follow-ups (v3)** and click **Execute workflow**. Approve the draft in Telegram; it arrives in your inbox.

## 7. Day to day

- **Activate** both workflows. The follow-up workflow then runs daily at 09:00, and the form takes leads whenever n8n and the tunnel are running.
- **The lead replied?** Record it so follow-ups stop:
  ```powershell
  curl.exe -X POST localhost:8000/leads/<lead_id>/replied -H "X-API-Key: <key>"
  ```
  The same works from the terminal with `py approve.py <lead_id> --replied`. Reply detection isn't automatic yet.
- **"Gmail failed" in Telegram:** the email was approved but **not sent**. It stays in `GET /outbox/pending` under `awaiting_send`. While it's there, `followup.py` drafts no follow-up for that lead.
  - To resolve it, send the email yourself.
  - Then record it with `POST /outbox/<id>/sent`, body `{"sent_to": "<address>"}`.

## 8. Going live (real leads)

Only when the test inbox runs have looked right:

1. In `.env`, empty `TEST_RECIPIENT` and set `LEO_ALLOW_REAL_SEND=1`. Restart L.E.O.
2. Prefer a named tunnel, so approvals never break on a URL change.
3. Your Google OAuth app is in "testing" mode. Google expires its sign-in after about 7 days, so re-sign the Gmail credential when n8n reports an auth error, or publish the app.
