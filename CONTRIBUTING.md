# Contributing

1. Install: `pip install -r requirements.txt`
2. Run the tests before and after your change: `python -m pytest`
3. Add a test for anything you fix or add.

**Adding an AI model:** one line in `payflow/providers.py`.
**Changing the 3D scene:** edit `web/landing.src.js`, then run `npm install` and `npm run build` in `web/`.
**Rules for the agent:** it never sends without approval, never marks an invoice as paid by itself, and never learns from a message that failed the safety check. Changes that break these won't be merged.
