# Lead finder

Describe the YouTube creators you want as clients in plain English. The lead finder searches YouTube until it has that many matching channels. For each one it finds the contact email they publish and writes a short profile: what the channel is about, why it fits, what they sell, and an angle for your pitch.

## Setup (Windows, Mac or Linux)

1. Install Python 3.10+ from python.org.
2. Download this repo and open a terminal **in its folder**: the one that contains the `leadfinder` folder.
3. Optional but recommended, for AI matching:

   ```bash
   python -m pip install anthropic
   ```

4. Start the website:

   ```bash
   python -m leadfinder.web
   ```

5. Open http://127.0.0.1:8000, go to **Settings**, and paste:
   - **YouTube Data API key:** Google Cloud Console → APIs & Services → enable *YouTube Data API v3* → Credentials → Create API key.
   - **Anthropic API key** (for AI matching): console.anthropic.com → API keys.

   Both are checked before saving and kept in `.env.local` in the project folder, which git ignores.

## Using it

**Find leads.** Write a brief like:

> Solo real estate investors and house flippers in the US who teach on YouTube. 2k–100k subscribers, posting at least weekly. Ideally they sell coaching, a course or a community. Not brokerages, news channels or big media brands.

Optionally add what you sell, so the pitch notes are tailored to it. Then pick how many leads you want.

What happens with AI matching on:

1. Claude turns the brief into 12–20 YouTube searches and picks up any size, country or recency limits it states. You can override these under **Filters**.
2. Each search is paged to YouTube's limit (about 500 results). Channels outside your filters are dropped. The rest get their last 10 uploads checked for activity, views, engagement, upload rate and short-form share.
3. Claude scores each channel 0–100 against your brief. Only clear fits are kept (70+ by default; *Strict* is 85+, *Loose* is 55+). Each kept channel gets a summary, the reason it fits, its audience, what it sells, and a pitch angle.
4. Fits then get an email search (below). Leads appear live as they're confirmed.
5. When the searches run out before your number is reached, Claude writes new search angles, up to 6 times. The run stops at your number, at YouTube's daily quota, or when you press Stop. Results are saved as they're found.

Without AI matching it still works, but channels are matched on the words in your description, with no scores or summaries.

**My lists.** Every search is saved as a list. Sort by fit, subscribers or views. Mark each lead *new / contacted / replied / client / not interested*, add notes, or paste an email you found yourself. Copy all emails or download a CSV that includes your statuses and notes.

**Opt-outs.** Emails or `@domains` here are never returned again.

## Where emails come from

1. The channel description.
2. The 10 most recent video descriptions ("business inquiries: …").
3. The creator's own website: the page they link to, its home page, and its contact/about/work-with-me pages. It follows robots.txt and identifies itself.

Only emails on the creator's own domain or link-in-bio page are trusted. A link that redirects to Skool, Amazon, a course platform or a website builder can't hand back that platform's support address. JSON-escaped page text (`>help@…`) and obfuscated forms (`name [at] site [dot] com`) are handled.

**YouTube's "View email address" button** is behind a CAPTCHA and isn't in the API. Automating around it breaks YouTube's Terms of Service and gets keys and accounts banned, so the tool doesn't try. Every lead without an email links straight to its About page, so you can click the button, solve the CAPTCHA yourself, and paste the email into the lead.

## Limits and costs

- **YouTube:** 10,000 free units a day per Google Cloud project, set by YouTube; it resets at midnight Pacific. A search page costs 100 units and each channel checked about 3. That's roughly 1,500–2,500 channels screened a day. The tool adds no limits of its own. For more, ask Google for a quota increase in Cloud Console.
- **Anthropic:** pay-as-you-go. One planning call per run, plus one call per batch of 10 channels that pass your filters: roughly 5–15 cents per batch, so about $1–3 for 50 good leads. Uses `claude-opus-5-5`; set `LEADFINDER_MODEL` to change it. Server-side fallback is on, so if the model declines a request the API retries it on another model instead of failing.

## Opening it from your Mac, phone or another computer

Keep it running on one computer and open it from any other device on the same Wi-Fi:

```bash
python -m leadfinder.web --share
```

It prints the address to type on the other device (like `http://192.168.1.23:8000`) and a password. Any username works. The password is created the first time and saved in `.env.local`, so it stays the same. Your lists and keys live on the computer running the site, so every device sees the same data.

- On Windows, the first time, allow Python through the firewall for **Private networks**.
- The computer running it must stay on and awake, with the terminal window open.
- This works on your home network only. To reach it from anywhere, put it online (below).

## Putting it online

Anyone who reaches the site can spend your quota and read your lists, so **always set `LEADFINDER_PASSWORD`** when it's public. The browser asks for it (any username).

On Render, Railway or Fly.io, create a service from this repo using the `Dockerfile`, then set these environment variables:

```
YOUTUBE_API_KEY=...
ANTHROPIC_API_KEY=...
LEADFINDER_PASSWORD=a-long-password
```

Attach a persistent disk at `/data`, or your lists are wiped on every redeploy. On your own server:

```bash
docker build -t leadfinder .
```

```bash
docker run -d -p 8000:8000 -v leadfinder-data:/data -e YOUTUBE_API_KEY=... -e ANTHROPIC_API_KEY=... -e LEADFINDER_PASSWORD=a-long-password leadfinder
```

Serve it over HTTPS (those hosts do this for you) so the password isn't sent in the clear.

## Command line

```bash
python -m leadfinder --describe "Solo US house flippers who teach on YouTube, 2k-100k subs, sell coaching" --offer "video editing" --max-channels 100 --require-email --out leads/flippers.csv
```

Plain search terms still work without AI: `python -m leadfinder "home workout" "calisthenics" --min-subs 5000`. Run `python -m leadfinder --help` for every option (`--min-fit`, `--country`, `--active-days`, `--suppress`, …).

## Before you email anyone

These are cold business emails, so follow the law where you and the recipients are: CAN-SPAM (US), CASL (Canada), GDPR/PECR (UK/EU).

- Use your real name and business, a physical address, and a working opt-out.
- Honour opt-outs fast by adding them on the Opt-outs tab.
- Send personal, relevant emails at a low volume. Don't resell the list.

## Tests

```bash
python -m unittest discover -s leadfinder/tests -t .
```
