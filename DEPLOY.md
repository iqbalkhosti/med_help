# Putting Drug Navigator online (Fly.io)

The site gets the free address `https://<app name>.fly.dev`, with HTTPS. It can be deployed from this
computer (below) or by Fly.io from the GitHub repository. For GitHub, run `python build_release.py`
and commit `site_data/` whenever the monographs change.

## Once

1. `brew install flyctl`
2. `fly auth signup` (or `fly auth login`), and add a payment card on fly.io.
3. Pick the app name. It must be unique on Fly.io: `fly apps create med-help`.
   If you use another name, change `app = ` in `fly.toml` too.
4. Give it the Anthropic key without showing it:
   `grep '^ANTHROPIC_API_KEY=' .env | fly secrets import --app med-help`
5. Create the permanent disk for the spending log:
   `fly volumes create drugnav_data --region yyz --size 1 --app med-help`

## Every time

    python -m pytest tests -q
    python build_release.py
    cd release && fly deploy --ha=false

`--ha=false` matters: with two servers, each would count visitors and spending separately.

## Settings and safety

- Limits and budgets are in `fly.toml`. The live spending log starts from zero, so `MEDHELP_BUDGET_USD`
  there must be what is left of the total, not the total.
- The spend limit in the Anthropic console is the real backstop. Keep it on.
- To take the site offline: `fly scale count 0`. To bring it back: `fly scale count 1`.
- Before a demo, set `min_machines_running = 1` so the first visitor doesn't wait for it to wake up.
