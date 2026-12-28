# VC Finder

Dashboard and pipeline for finding fresh venture capital fund signals from SEC Form D filings.

The current product focus is newest firms and newest funds, not website/email enrichment. The pipeline prioritizes:

- original Form D filings
- Fund I and Fund II signals
- recent filing dates
- recent or not-yet-occurred first-sale dates
- recently formed issuers
- SEC filings marked as Venture Capital Fund

Each run preserves the master CSV and marks newly discovered rows with `is_new_since_last_run=yes`. It also stores `first_seen_at` and `last_seen_at`, so the dashboard can show a focused “New This Run” view instead of making you review the whole list again.

For every fresh candidate, the pipeline also searches older SEC Form D filings back to 2001 using the manager name, related entities and people, phone, and address. It verifies matching filings as pooled investment funds before assigning one of three manager verdicts:

- `likely_new`: Fund I or a recently formed issuer with a completed search and no prior manager match
- `existing_manager`: a strong identity match to an older fund, or an explicit Fund II
- `needs_review`: incomplete searches, weak phone/address-only evidence, series/SPV structures, or ambiguous filings

The dashboard automatically focuses on `likely_new` firms when history-checked results are available. Each row retains the matched identity, explanation, earliest prior filing date, and a direct link to the older SEC filing.

## Run

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python server.py
```

Open `http://localhost:5001`.

The dashboard has two browser views: `Master leads` for the raw SEC pipeline and
`VC research` for an inclusive, deduplicated VC candidate universe. The VC view
keeps explicit SEC VC filings and strong VC-name signals, labels evidence strength,
and retains vehicle-only filings in a separate identity-resolution filter instead
of silently discarding them. It does not mark unverified SEC names as verified
firms or people. Running the pipeline refreshes this data automatically.

## Pipeline CLI

```bash
python pipeline.py --type vc --days 30 --min-size 0 --output ALL_VC_LEADS.csv
python pipeline.py --type fund2 --days 90 --output ALL_VC_LEADS.csv
```

`--type vc` finds fresh VC fund signals. `--type fund2` narrows to fresh Fund II signals. `--min-size` filters by offering amount when the filing provides a numeric amount.

## Tests

```bash
python -m unittest discover -s tests -v
```

## Startups that just raised money

`startup_leads.py` reads each new Form D, drops funds, property and banks, looks for the company's website from its name and records faults a script can see: a page that isn't live, an almost empty page, template links, missing search basics. Results are in `STARTUP_LEADS.csv` and on `/startups`. The "Startup leads" workflow runs it every weekday with free public data and no API key.

A website is `confirmed` when the page names a person or the city from the filing. `name` means only the company name matched, so check it before writing. Design still needs a person's eye.

## VC firms worldwide, and solo GPs

`vc_leads.py` takes every venture adviser in the daily SEC feed, in any country and of any size, reads the firm's own filing for its web addresses, owners and fund sizes, then opens the website and records what a visitor would hit: an expired or broken address, an "under construction" page, template contact details, social icons that open the site builder's pages, an email link with a typo. When the listed address fails it looks for a newer one before calling the site broken. Results are in `VC_LEADS.csv` and on `/vcs`.

A firm is marked as a solo GP when its filing names one person in charge, apart from a compliance or finance officer. First funds from a single new manager are added from `ALL_VC_LEADS.csv`, because they often file for a fund before they register as an adviser.

`vc_news.py` adds new firms from the news, mostly ones abroad that never file with the SEC. It uses treg's free daily searches only (11 of 30) and never makes a paid call. Firm names are read from headlines, so those rows are marked "From the news, check first".

The "VC firms" workflow runs daily: new firms first, then the ones checked longest ago. It contacts nobody. The news step needs `TREG_TOKEN`; without it the rest still runs. "No website found" means the filing lists none and the likely addresses are empty, so ask rather than state it.

## Reading the SEC filing itself

The daily adviser feed shows only the first web address a firm lists, often its LinkedIn page.
`adv_filing.py` reads the firm's own Form ADV (free, public) and returns every address plus the
owners and executives. `daily_research.py` uses it for each adviser lead. It needs `pdftotext`
(`poppler-utils`); without it, or when a firm has no PDF, the lead keeps what the feed says.
