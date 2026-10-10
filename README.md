# Sweeper Eval (desktop)

Two apps, sibling of Cinder Tools, serving the Post-Moderation Sweeper Evaluation test plan.

- `sweeper_eval.py` — **Leigh.** Pull sample (Snowflake, SSO) → Assign (blind reviewer sets per plan §6).
- `sweeper_review.py` — **reviewers.** One comment at a time, plan §7–8 coding scheme, three modes. No Snowflake, no credentials, no network.

Analysis stays in Google Sheets (§11): Claude imports the feedback CSVs plus the blind key.

## Setup (Mac)
```
pip3 install snowflake-connector-python pandas      # eval app only; the review app needs nothing
python3 sweeper_eval.py
python3 sweeper_review.py
```
Eval app: Credentials… → account identifier, Snowflake user, optional warehouse/role; login is browser SSO; settings in `~/.sweeper_eval.json`. If `tkinter` is missing, install Python from python.org or `brew install python-tk`.

## Pull sample (per client, per group)
Manifest (`content_uuid, stratum`) → client → group → window → Run. Writes:
- `<client>_group<X>_meta.csv` — row count checked against the manifest; missing ids listed.
- `<client>_group<X>_text.csv` — full text (title, url, original/final/parent + MD5s), verified in-app and again after re-reading the file.
- `<client>_group<X>_thread.csv` — every comment in the sampled threads (staged reveal stage 3, thread walk, agent context).

Group mapping: edit `GROUPS` at the top of `sweeper_eval.py`. A = S1, S7, D_APP · B = S2–S5, D_REJ · C = S6, S8, S9.
Re-run after the Oct 13 decision-field refresh (plan §4).

## Assign (per client — not DPG)
All groups' text + meta + thread files → reviewers → sizes (plan defaults: shared 100+50 enriched, unique 240 each, staged 50 each, 10 threads each) → Build. Writes, all under blind ids with strata interleaved:
- `<client>_shared.csv` (everyone) · `<client>_unique_<Dave|JP>.csv` · `<client>_staged_<Dave|JP>.csv` · `<client>_threads_<Dave|JP>.csv`
- `<client>_blind_key.csv` — Leigh only; the only link back to `content_uuid` and stratum.
- Calibration: set N > 0 to write `<client>_calibration.csv` for everyone instead (week 1, 50 dev-set items).

Same seed + same files = same blind ids.

## Review
Open an assignment file, enter your name, code. Per item: violating Y/N → category (keys 1–0) → tier (defaulted from category; a one-line reason is required to override) → borderline (B) → derailment role / misinformation sub-code when those categories apply → note → Enter.
- **Standard**: comment + title + parent, article link.
- **Staged reveal**: three locked passes per item — +title, +parent, +thread & article. A changed label requires a one-line reason.
- **Thread walk**: whole thread in order; earlier comments shown above the one being coded.
Client rules (plan §8 overrides) show in the side panel; drop a `sweeper_overrides.json` beside the file to extend them.
Saves after every item to `<file>_feedback_<name>.csv`; resumable. Send that file back.

## Column definitions (meta)
- `deferred_by` — `PROVIDER_SERVICE` of the latest automod assessment (cinder / custom_filter)
- `human_decision`, `human_ts`, `moderator_id` — latest assessment with `PROVIDER IN ('human','console')`
- `disabled_ts` — first `disabled` or `spammed`; `reactions` = likes − unlikes + dislikes − undislikes
- `parent_text` — parent's `created` payload; null for top-level comments. Parent/thread lookback defaults to 90 days before the window.

## Privacy
Logs print ids, counts and hashes only. Reviewer files carry no status, stratum, uuid or console link.
