# AI Daily Digest

A morning email with what's new from the AI researchers and newsletters I follow.
Each post gets a short summary, a link to the original, and a tag if it's worth a full read.

Runs on GitHub Actions every day at 06:47 IST. Summaries come from GitHub Models, so it doesn't cost anything.

## How it works

1. Reads every feed in `feeds.opml` (Substack, blogs, YouTube)
2. Keeps only posts I haven't been sent yet (tracked in `state/seen.json`)
3. Summarizes each post in 1–2 lines and marks the important ones
4. Sends one email through Gmail

At most 5 posts per source; anything beyond that shows as "+N more".

## Run it locally

```bash
git clone https://github.com/<your-username>/ai-daily-digest.git
cd ai-daily-digest

python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env             # Windows: copy .env.example .env
# fill in .env

python digest.py --dry-run       # writes digest_preview.html, sends nothing
python digest.py                 # sends the email
```

`.env` is in `.gitignore`, so your password never gets pushed.

For AI summaries on your own machine, create a fine-grained token at
https://github.com/settings/personal-access-tokens with **Models: Read** access and put it in
`GITHUB_TOKEN`. Without it, the script still works and uses the first lines of each post.

Note: local runs update `state/seen.json` too. Commit and push it, or the Action will resend the same posts.

## Push to GitHub

Create an empty **private** repo called `ai-daily-digest` on GitHub (no README), then:

```bash
git init
git add .
git commit -m "Initial commit"
git branch -M main
git remote add origin https://github.com/<your-username>/ai-daily-digest.git
git push -u origin main
```

## GitHub setup

**Gmail app password:** turn on 2-Step Verification, then create one at
https://myaccount.google.com/apppasswords.

**Secrets:** in the repo, go to Settings → Secrets and variables → Actions → New repository secret:

| Secret | Value |
|---|---|
| `GMAIL_ADDRESS` | your Gmail address |
| `GMAIL_APP_PASSWORD` | the 16-character app password |
| `TO_EMAIL` | optional, if the digest should go to another inbox |

**Test:** Actions → Daily AI Digest → Run workflow. The first email only covers the last 2 days.

## Customizing

- **Feeds:** edit `feeds.opml`. Feed URL formats:
  - Substack: `https://NAME.substack.com/feed`
  - YouTube: `https://www.youtube.com/feeds/videos.xml?channel_id=UC...`
  - Bluesky: `https://bsky.app/profile/HANDLE/rss`
- **Time:** the `cron` line in `.github/workflows/daily-digest.yml` uses UTC (IST minus 5:30).
- **Posts per source:** `MAX_PER_FEED` in `digest.py`.

## Troubleshooting

- `Username and Password not accepted`: the Gmail secrets are wrong, or 2-Step Verification is off.
- "AI summaries were unavailable": GitHub Models hit its daily limit. It falls back to excerpts and usually works the next day.
- "Couldn't load: X": that feed was down or has moved.
- GitHub pauses scheduled workflows after 60 days without repo activity. The daily state commit
  normally prevents this; if it happens, re-enable the workflow from the Actions tab.
