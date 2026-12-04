# Lead finder

Finds YouTube creators in any niche and collects the contact emails they publish, then saves them to a CSV you can load into a CRM or outreach tool. It uses only the Python standard library.

## Setup

1. Get a YouTube Data API v3 key: Google Cloud Console → APIs & Services → enable **YouTube Data API v3** → Credentials → Create API key. Restrict the key to that API.
2. Put it in `.env.local` at the repo root (gitignored):

   ```
   YOUTUBE_API_KEY=your-key
   ```

## Website (easiest)

```bash
python3 -m leadfinder.web
```

Open http://127.0.0.1:8000. It's one small Python file and one HTML page: no installs, no database, and it idles at a few MB of memory.

- **Find leads:** type a niche, set subscriber range and activity, and watch results appear live. You can stop at any time and keep what's found.
- **My lists:** every search is saved. Filter, copy all emails, download a CSV, and mark each lead new / contacted / replied / client / not interested.
- **Opt-outs:** anyone listed here is never returned again.
- **Settings:** paste or replace your API key; it's checked against Google before saving.
- **Quota meter:** shows today's YouTube API usage, so you don't run out mid-search.

### Putting it online

Anyone who reaches the site can spend your API quota and read your lists, so **always set `LEADFINDER_PASSWORD`** when it's public. The browser will ask for it (any username).

Any host that runs Python or Docker works. On Render, Railway or Fly.io, create a service from this repo using the `Dockerfile`, then set these environment variables:

```
YOUTUBE_API_KEY=your-key
LEADFINDER_PASSWORD=a-long-password
```

Lists are saved to `/data`. Attach a persistent disk/volume there, or they're wiped on redeploy. A small always-on VPS works the same way:

```bash
docker build -t leadfinder .
```

```bash
docker run -d -p 8000:8000 -v leadfinder-data:/data -e YOUTUBE_API_KEY=your-key -e LEADFINDER_PASSWORD=a-long-password leadfinder
```

Put it behind HTTPS (the hosts above do this for you) so the password isn't sent in the clear.

## Command line

```bash
python3 -m leadfinder "real estate investing" --min-subs 2000 --max-subs 200000 --require-email --region US --language en --max-channels 50 --out leads/real-estate.csv
```

Pass several niche terms at once to cover synonyms: `"home workout" "calisthenics" "fitness coach"`. Running again with the same `--out` appends new channels and skips ones already in the file, so you can build a list over several days.

| Option | What it does |
| --- | --- |
| `--min-subs` / `--max-subs` | Subscriber range (channels with hidden counts are excluded when set) |
| `--active-days 90` | Only channels that uploaded in the last N days (0 = any) |
| `--country US,CA` | Only channels whose listed country matches |
| `--require-email` | Only write channels where an email was found |
| `--via videos` / `channels` | Search recent videos (default: finds active, smaller creators) or channels directly (bigger, established ones) |
| `--max-search-pages 4` | Search pages per term; each is 50 results and 100 quota units |
| `--video-descriptions 5` | Recent video descriptions to scan (business emails are often there) |
| `--no-website` | Don't visit creators' linked websites |
| `--suppress file.txt` | Emails or `@domains` to never output: put unsubscribes here |

## Where emails come from

1. The channel description.
2. Recent video descriptions ("business inquiries: …").
3. The creator's own website or link-in-bio page (home page plus up to 3 contact/about pages). It follows robots.txt and identifies itself.

The tool handles obfuscated forms like `name [at] site [dot] com` and Cloudflare-protected addresses. Each row records exactly where the email was found (`email_source`).

**What it doesn't do:** the "View email address" button on a channel's About tab isn't in the API and sits behind a CAPTCHA. Automating around it breaks YouTube's Terms of Service and can get your key and Google account banned, so the tool doesn't try. For those channels, click the button by hand.

## Quota

Default quota is 10,000 units per day, and it resets at midnight Pacific. A search page costs 100 units and the per-channel lookups cost 1–2 each, so 50 searched channels take about 160 units. That's roughly 2,000–3,000 channels screened per day. If the quota runs out mid-run, everything found so far is already saved.

## Before you email anyone

These are cold business emails, so follow the law where you and the recipients are: CAN-SPAM (US), CASL (Canada), GDPR/PECR (UK/EU). In practice:

- Use your real name and business, a physical address, and a working opt-out.
- Honour opt-outs fast by adding them to your `--suppress` file.
- Send personal, relevant emails at a low volume rather than bulk blasts. Don't resell the list.

## Tests

```bash
python3 -m unittest discover -s leadfinder/tests -t .
```
