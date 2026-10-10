#!/usr/bin/env python3
"""
Sweeper Eval — pull, verify and export evaluation samples from Snowflake.

Sibling of Cinder Tools. Run:  python3 sweeper_eval.py
Requires: pip3 install snowflake-connector-python pandas

Snowflake login is SSO via your browser (authenticator=externalbrowser).
Nothing is stored except account/user/warehouse/role in ~/.sweeper_eval.json.
"""

import csv
import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import pandas as pd

try:
    import snowflake.connector
except ImportError:  # keep the UI usable so the error is readable
    snowflake = None

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
ACTIONS = "ANALYTICS.MODELS.FCT_CONTENT_ACTIONS_PROD"
ASSESS = "ANALYTICS.MODELS.FCT_MODERATION_ASSESSMENTS_PROD"
CFG_PATH = Path.home() / ".sweeper_eval.json"

GROUPS = {
    "A": {"S1", "S7", "D_APP"},
    "B": {"S2", "S3", "S4", "S5", "D_REJ"},
    "C": {"S6", "S8", "S9"},
}
GROUP_DESC = {"A": "approve rows", "B": "reject rows", "C": "held-out rows"}
DEFAULT_CLIENTS = ["DPG Media", "Torstar Corporation", "The Globe and Mail", "The Associated Press"]
TEXT_COLS = [("original_md5", "original_text"), ("final_md5", "final_text"), ("parent_md5", "parent_text")]

DARK_BG, PANEL, FG, DIM, ACCENT, OK, ERR = "#2b2b2b", "#353535", "#e8e8e8", "#9a9a9a", "#4a90e2", "#5cb85c", "#e06c75"


# --------------------------------------------------------------------------- #
# SQL
# --------------------------------------------------------------------------- #
def sql_in(ids):
    return ",".join(f"('{i}')" for i in ids)


def meta_sql(client, ids, start, end):
    return f"""
WITH ids(content_uuid) AS (SELECT * FROM VALUES {sql_in(ids)}),
a AS (
  SELECT CONTENT_UUID, EVENT_ACTION, EVENT_TIMESTAMP_UTC, CONTENT_CONTAINER_UUID, PAYLOAD_PARENT_UUID, ACTOR_UUID
  FROM {ACTIONS}
  WHERE CLIENT_NAME = '{client}' AND CONTENT_UUID IN (SELECT content_uuid FROM ids)
    AND EVENT_DATE_UTC BETWEEN '{start}' AND CURRENT_DATE),
cr AS (SELECT * FROM a WHERE EVENT_ACTION='created' AND EVENT_TIMESTAMP_UTC < DATEADD(day,1,'{end}'::date)
       QUALIFY ROW_NUMBER() OVER (PARTITION BY CONTENT_UUID ORDER BY EVENT_TIMESTAMP_UTC)=1),
ev AS (
  SELECT CONTENT_UUID,
    MIN(IFF(EVENT_ACTION='visible',EVENT_TIMESTAMP_UTC,NULL)) visible_ts,
    MIN(IFF(EVENT_ACTION='flagged',EVENT_TIMESTAMP_UTC,NULL)) flagged_ts,
    MIN(IFF(EVENT_ACTION IN ('disabled','spammed'),EVENT_TIMESTAMP_UTC,NULL)) disabled_ts,
    SUM(IFF(EVENT_ACTION='liked',1,0))-SUM(IFF(EVENT_ACTION='unliked',1,0))
      +SUM(IFF(EVENT_ACTION='disliked',1,0))-SUM(IFF(EVENT_ACTION='undisliked',1,0)) reactions,
    SUM(IFF(EVENT_ACTION='flagged',1,0)) flag_count
  FROM a GROUP BY 1),
am AS (
  SELECT ENTITY_UUID, ASSESSMENT, PROVIDER_SERVICE FROM {ASSESS}
  WHERE ENTITY_UUID IN (SELECT content_uuid FROM ids) AND EVENT_DATE_UTC BETWEEN '{start}' AND CURRENT_DATE
    AND PROVIDER='automod_service'
  QUALIFY ROW_NUMBER() OVER (PARTITION BY ENTITY_UUID ORDER BY EVENT_TIMESTAMP_UTC DESC)=1),
hm AS (
  SELECT ENTITY_UUID, ASSESSMENT, EVENT_TIMESTAMP_UTC, MODERATOR_ID FROM {ASSESS}
  WHERE ENTITY_UUID IN (SELECT content_uuid FROM ids) AND EVENT_DATE_UTC BETWEEN '{start}' AND CURRENT_DATE
    AND PROVIDER IN ('human','console')
  QUALIFY ROW_NUMBER() OVER (PARTITION BY ENTITY_UUID ORDER BY EVENT_TIMESTAMP_UTC DESC)=1)
SELECT ids.content_uuid, cr.CONTENT_CONTAINER_UUID thread_uuid, cr.PAYLOAD_PARENT_UUID parent_uuid,
  SHA2(cr.ACTOR_UUID,256) author_hash, cr.EVENT_TIMESTAMP_UTC created_ts,
  ev.visible_ts, ev.flagged_ts, ev.disabled_ts,
  am.ASSESSMENT latest_automod_assessment, am.PROVIDER_SERVICE deferred_by,
  hm.ASSESSMENT human_decision, hm.EVENT_TIMESTAMP_UTC human_ts, hm.MODERATOR_ID moderator_id,
  COALESCE(ev.reactions,0) reactions, COALESCE(ev.flag_count,0) flag_count
FROM ids LEFT JOIN cr ON cr.CONTENT_UUID=ids.content_uuid LEFT JOIN ev ON ev.CONTENT_UUID=ids.content_uuid
LEFT JOIN am ON am.ENTITY_UUID=ids.content_uuid LEFT JOIN hm ON hm.ENTITY_UUID=ids.content_uuid
ORDER BY ids.content_uuid"""


def text_sql(client, ids, start, lookback_days):
    pstart = (date.fromisoformat(start) - timedelta(days=lookback_days)).isoformat()
    return f"""
WITH ids(content_uuid) AS (SELECT * FROM VALUES {sql_in(ids)}),
a AS (
  SELECT CONTENT_UUID, EVENT_ACTION, EVENT_TIMESTAMP_UTC, PAYLOAD_CONTENT, META_PAGE_TITLE, PAGE_FULL_URL,
         PAYLOAD_PARENT_UUID, CONTENT_CONTAINER_UUID
  FROM {ACTIONS}
  WHERE CLIENT_NAME = '{client}' AND CONTENT_UUID IN (SELECT content_uuid FROM ids)
    AND EVENT_DATE_UTC BETWEEN '{start}' AND CURRENT_DATE AND EVENT_ACTION IN ('created','updated')),
cr AS (SELECT * FROM a WHERE EVENT_ACTION='created'
       QUALIFY ROW_NUMBER() OVER (PARTITION BY CONTENT_UUID ORDER BY EVENT_TIMESTAMP_UTC)=1),
up AS (SELECT CONTENT_UUID, PAYLOAD_CONTENT FROM a WHERE EVENT_ACTION='updated'
       QUALIFY ROW_NUMBER() OVER (PARTITION BY CONTENT_UUID ORDER BY EVENT_TIMESTAMP_UTC DESC)=1),
par AS (
  SELECT CONTENT_UUID, PAYLOAD_CONTENT FROM {ACTIONS}
  WHERE CLIENT_NAME = '{client}' AND EVENT_ACTION='created'
    AND EVENT_DATE_UTC BETWEEN '{pstart}' AND CURRENT_DATE
    AND CONTENT_UUID IN (SELECT PAYLOAD_PARENT_UUID FROM cr WHERE PAYLOAD_PARENT_UUID<>CONTENT_CONTAINER_UUID)
  QUALIFY ROW_NUMBER() OVER (PARTITION BY CONTENT_UUID ORDER BY EVENT_TIMESTAMP_UTC)=1)
SELECT ids.content_uuid, cr.META_PAGE_TITLE title, cr.PAGE_FULL_URL url,
  MD5(cr.PAYLOAD_CONTENT)  original_md5, cr.PAYLOAD_CONTENT  original_text,
  MD5(up.PAYLOAD_CONTENT)  final_md5,    up.PAYLOAD_CONTENT  final_text,
  MD5(par.PAYLOAD_CONTENT) parent_md5,   par.PAYLOAD_CONTENT parent_text
FROM ids LEFT JOIN cr ON cr.CONTENT_UUID=ids.content_uuid
LEFT JOIN up ON up.CONTENT_UUID=ids.content_uuid
LEFT JOIN par ON par.CONTENT_UUID=cr.PAYLOAD_PARENT_UUID
ORDER BY ids.content_uuid"""


def thread_sql(client, thread_ids, start, lookback_days):
    """Every comment in the sampled threads (whole thread; the app filters to 'posted before' per item)."""
    pstart = (date.fromisoformat(start) - timedelta(days=lookback_days)).isoformat()
    return f"""
WITH th(thread_uuid) AS (SELECT * FROM VALUES {sql_in(thread_ids)}),
a AS (
  SELECT CONTENT_CONTAINER_UUID thread_uuid, CONTENT_UUID, PAYLOAD_PARENT_UUID parent_uuid, ACTOR_UUID,
         EVENT_TIMESTAMP_UTC created_ts, PAYLOAD_CONTENT
  FROM {ACTIONS}
  WHERE CLIENT_NAME = '{client}' AND EVENT_ACTION='created' AND CONTENT_TYPE='comment'
    AND CONTENT_CONTAINER_UUID IN (SELECT thread_uuid FROM th)
    AND EVENT_DATE_UTC BETWEEN '{pstart}' AND CURRENT_DATE
  QUALIFY ROW_NUMBER() OVER (PARTITION BY CONTENT_UUID ORDER BY EVENT_TIMESTAMP_UTC)=1)
SELECT thread_uuid, CONTENT_UUID content_uuid, parent_uuid, SHA2(ACTOR_UUID,256) author_hash, created_ts,
       MD5(PAYLOAD_CONTENT) text_md5, PAYLOAD_CONTENT text
FROM a ORDER BY thread_uuid, created_ts"""


# --------------------------------------------------------------------------- #
# Work (runs on a background thread; talks to the UI through a queue)
# --------------------------------------------------------------------------- #
class Stop(Exception):
    pass


def md5_utf8(s):
    if s is None or (isinstance(s, float) and pd.isna(s)):
        return None
    return hashlib.md5(str(s).encode("utf-8")).hexdigest()


def verify(df):
    """A NULL hash (no event) must pair with empty/NULL text; a real hash must match MD5 of the text."""
    bad = set()
    for hcol, tcol in TEXT_COLS:
        theirs = df[hcol].fillna("")
        text = df[tcol].fillna("")
        mine = text.map(lambda s: hashlib.md5(str(s).encode("utf-8")).hexdigest())
        mismatch = ((theirs == "") & (text != "")) | ((theirs != "") & (mine != theirs))
        bad |= set(df.loc[mismatch, "content_uuid"])
    return sorted(bad)


def connect(cfg):
    if snowflake is None:
        raise RuntimeError("snowflake-connector-python is not installed. Run: pip3 install snowflake-connector-python")
    return snowflake.connector.connect(
        account=cfg["account"], user=cfg["user"], authenticator="externalbrowser",
        warehouse=cfg.get("warehouse") or None, role=cfg.get("role") or None,
        client_session_keep_alive=True,
    )


def query(conn, sql):
    cur = conn.cursor()
    try:
        cur.execute(sql)
        cols = [c[0].lower() for c in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)
    finally:
        cur.close()


def run_pull(job, log, stop_flag):
    """job: dict(cfg, client, group, manifest, start, end, lookback, outdir)"""
    def check():
        if stop_flag.is_set():
            raise Stop()

    man = pd.read_csv(job["manifest"], dtype=str)
    if not {"content_uuid", "stratum"} <= set(man.columns):
        raise RuntimeError("Manifest needs columns content_uuid and stratum.")
    man["content_uuid"] = man["content_uuid"].str.strip()
    man["stratum"] = man["stratum"].str.strip()
    unknown = sorted(set(man["stratum"]) - set().union(*GROUPS.values()))
    if unknown:
        raise RuntimeError(f"Manifest has stratum labels not in GROUPS: {unknown}. Add them to GROUPS at the top of this file.")
    sel = man[man["stratum"].isin(GROUPS[job["group"]])].drop_duplicates("content_uuid")
    ids = sel["content_uuid"].tolist()
    if not ids:
        raise RuntimeError(f"No manifest rows in Group {job['group']}.")
    tag = f"{job['client'].replace(' ', '_')}_group{job['group']}"
    log(f"Manifest: {len(man)} rows; Group {job['group']} ({', '.join(sorted(set(sel['stratum'])))}): {len(ids)} ids")

    log("Connecting to Snowflake (your browser will open for SSO)…")
    conn = connect(job["cfg"])
    try:
        check()
        # ---- Step 1: metadata
        log("Step 1 — pulling metadata…")
        meta = query(conn, meta_sql(job["client"], ids, job["start"], job["end"]))
        meta = sel[["content_uuid", "stratum"]].merge(meta, on="content_uuid", how="left")
        missing = meta.loc[meta["created_ts"].isna(), "content_uuid"].tolist()
        meta_path = Path(job["outdir"]) / f"{tag}_meta.csv"
        meta.to_csv(meta_path, index=False)
        if len(meta) == len(ids) and not missing:
            log(f"  {len(meta)} rows = manifest count. No missing ids.", OK)
        else:
            log(f"  {len(meta)} rows for {len(ids)} ids; {len(missing)} with no created event in window:", ERR)
            for m in missing:
                log(f"    {m}", ERR)
        log(f"  wrote {meta_path.name}")
        check()

        # ---- Step 2 + 3: text + verify
        log("Step 2 — pulling full text…")
        text = query(conn, text_sql(job["client"], ids, job["start"], job["lookback"]))
        log(f"  {len(text)} rows")
        repulled = 0
        bad = verify(text)
        attempt = 0
        while bad and attempt < 3:
            check()
            attempt += 1
            log(f"Step 3 — {len(bad)} hash mismatches, re-pull #{attempt}…", ERR)
            fix = query(conn, text_sql(job["client"], bad, job["start"], job["lookback"]))
            text = pd.concat([text[~text["content_uuid"].isin(bad)], fix]).sort_values("content_uuid")
            repulled += len(bad)
            bad = verify(text)
        for _, tcol in TEXT_COLS:
            text[f"{tcol.split('_')[0]}_truncated"] = 0
        text_path = Path(job["outdir"]) / f"{tag}_text.csv"
        text.to_csv(text_path, index=False, quoting=csv.QUOTE_ALL)
        log(f"  wrote {text_path.name}")
        log(f"Step 3 — rows pulled {len(text)}, truncated 0, re-pulled {repulled}, remaining mismatches {len(bad)}",
            OK if not bad else ERR)
        if bad:
            for b in bad:
                log(f"    {b}", ERR)

        # ---- Thread file: whole sampled threads (needed for staged reveal stage 3, thread walk, and the agent)
        threads = sorted(set(meta["thread_uuid"].dropna()))
        log(f"Step 2b — pulling {len(threads)} sampled threads…")
        tdf = pd.DataFrame()
        for i in range(0, len(threads), 200):
            part = query(conn, thread_sql(job["client"], threads[i:i + 200], job["start"], job["lookback"]))
            tdf = pd.concat([tdf, part])
            check()
        tbad = tdf[tdf["text"].fillna("").map(lambda t: hashlib.md5(str(t).encode("utf-8")).hexdigest()) != tdf["text_md5"].fillna("")]
        thread_path = Path(job["outdir"]) / f"{tag}_thread.csv"
        tdf.to_csv(thread_path, index=False, quoting=csv.QUOTE_ALL)
        log(f"  {len(tdf)} comments across {tdf['thread_uuid'].nunique()} threads, hash mismatches {len(tbad)} — wrote {thread_path.name}", OK if not len(tbad) else ERR)

        # ---- Round-trip check: re-read the CSV and verify again, so the file on disk is what gets shipped
        back = pd.read_csv(text_path, dtype=str, keep_default_na=False)
        bad2 = verify(back)
        log(f"Round-trip check on {text_path.name}: {'OK — zero mismatches after re-read' if not bad2 else f'{len(bad2)} mismatches after re-read'}",
            OK if not bad2 else ERR)
        return tag, [meta_path, text_path, thread_path]
    finally:
        conn.close()


ENRICH_STRATA = {"S2", "S3", "S4", "S5", "S7"}   # removed / Unknown / custom-filter / flagged


def _load_group_files(text_paths, meta_paths, thread_paths):
    text = pd.concat([pd.read_csv(p, dtype=str, keep_default_na=False) for p in text_paths], ignore_index=True).drop_duplicates("content_uuid")
    meta = pd.concat([pd.read_csv(p, dtype=str, keep_default_na=False) for p in meta_paths], ignore_index=True).drop_duplicates("content_uuid")
    thr = pd.concat([pd.read_csv(p, dtype=str, keep_default_na=False) for p in thread_paths], ignore_index=True).drop_duplicates("content_uuid") if thread_paths else pd.DataFrame(columns=["thread_uuid", "content_uuid", "author_hash", "created_ts", "text"])
    df = text.merge(meta[["content_uuid", "stratum", "thread_uuid", "created_ts"]], on="content_uuid", how="left")
    df["text"] = df["final_text"].where(df["final_text"] != "", df["original_text"])
    return df, thr


def _prior_json(thr, thread_uuid, created_ts):
    sub = thr[(thr["thread_uuid"] == thread_uuid) & (thr["created_ts"] < created_ts)].sort_values("created_ts")
    return json.dumps([{"author": a[:8], "text": t} for a, t in zip(sub["author_hash"], sub["text"])], ensure_ascii=False)


def run_pack(text_paths, meta_paths, thread_paths, client, outdir, reviewers, sizes, calibration_n, include_parent, seed, log):
    """Build the §6 assignment: shared (all), unique (each), staged-reveal (each), thread walk (each) — or a calibration set."""
    import random
    rng = random.Random(seed)
    df, thr = _load_group_files(text_paths, meta_paths, thread_paths)
    if df["stratum"].isna().any():
        log(f"  {df['stratum'].isna().sum()} text rows have no stratum in meta — check file pairing.", ERR)
    order = list(range(len(df))); rng.shuffle(order)
    df = df.iloc[order].reset_index(drop=True)
    width = len(str(len(df)))
    df["blind_id"] = [f"{client[:3].upper()}-{i + 1:0{width}d}" for i in range(len(df))]
    df["client"] = client
    base_cols = ["blind_id", "client", "mode", "title", "url", "text"] + (["parent_text"] if include_parent else [])
    written = []

    def write(name, sub, mode, extra_cols=()):
        sub = sub.copy(); sub["mode"] = mode
        pth = Path(outdir) / f"{client}_{name}.csv"
        sub[base_cols + list(extra_cols)].to_csv(pth, index=False, quoting=csv.QUOTE_ALL)
        log(f"  wrote {pth.name}: {len(sub)} items, strata {sub['stratum'].value_counts().to_dict()}")
        written.append(pth)

    if calibration_n:
        write("calibration", df.head(calibration_n), "calibration")
    else:
        pool = df.copy()
        enriched = pool[pool["stratum"].isin(ENRICH_STRATA)].head(sizes["shared_enriched"])
        rest = pool.drop(enriched.index)
        shared = pd.concat([rest.head(sizes["shared_random"]), enriched])
        pool = pool.drop(shared.index)
        write("shared", shared, "standard")
        coders = [r for r in reviewers if r.lower() != "leigh"] or reviewers
        for rv in coders:
            u = pool.head(sizes["unique"]); pool = pool.drop(u.index)
            write(f"unique_{rv}", u, "standard")
        # staged reveal: drawn from the shared+unique items so stage-3 labels double as ground truth
        staged_pool = df[df["blind_id"].isin(pd.concat([shared] + [pd.read_csv(p, dtype=str) for p in written[1:]])["blind_id"])] if len(written) > 1 else shared
        staged_pool = staged_pool[staged_pool["thread_uuid"].isin(set(thr["thread_uuid"]))] if len(thr) else staged_pool
        for rv in coders:
            st = staged_pool.head(sizes["staged"]); staged_pool = staged_pool.drop(st.index)
            st = st.copy(); st["thread_prior_json"] = [_prior_json(thr, t, c) for t, c in zip(st["thread_uuid"], st["created_ts"])]
            # stage 2 reveals the parent, so the staged file always carries it
            write(f"staged_{rv}", st, "staged", ([] if include_parent else ["parent_text"]) + ["thread_prior_json"])
        # thread walk: whole threads, weighted to the busiest sampled threads
        if len(thr):
            busiest = thr.groupby("thread_uuid").size().sort_values(ascending=False).index.tolist()
            per = sizes["threads"]
            for n, rv in enumerate(coders):
                mine = busiest[n * per:(n + 1) * per]
                rows = []
                for t in mine:
                    sub = thr[thr["thread_uuid"] == t].sort_values("created_ts").reset_index(drop=True)
                    meta_t = df[df["thread_uuid"] == t].head(1)
                    title, url = (meta_t["title"].iloc[0], meta_t["url"].iloc[0]) if len(meta_t) else ("", "")
                    for pos, row in sub.iterrows():
                        rows.append(dict(blind_id=f"{client[:3].upper()}-T{busiest.index(t) + 1:02d}-{pos + 1:03d}", client=client, mode="thread",
                                         title=title, url=url, text=row["text"], parent_text="", stratum="thread",
                                         thread_pos=f"{pos + 1}/{len(sub)}", content_uuid=row["content_uuid"],
                                         thread_prior_json=_prior_json(thr, t, row["created_ts"])))
                tw = pd.DataFrame(rows)
                if len(tw):
                    write(f"threads_{rv}", tw, "thread", ["thread_pos", "thread_prior_json"])
                    df = pd.concat([df, tw[["blind_id", "content_uuid", "stratum"]]], ignore_index=True)
        else:
            log("  no thread files given — thread-walk sets skipped and staged reveal stage 3 will show no thread.", ERR)

    key_path = Path(outdir) / f"{client}_blind_key.csv"
    df[["blind_id", "content_uuid", "stratum"]].drop_duplicates("blind_id").to_csv(key_path, index=False)
    log(f"  wrote {key_path.name} — keep this; it is the only link back to content_uuid.", ERR)
    return written + [key_path]


def list_clients(cfg):
    conn = connect(cfg)
    try:
        df = query(conn, f"SELECT DISTINCT CLIENT_NAME FROM {ACTIONS} WHERE EVENT_DATE_UTC >= DATEADD(day,-30,CURRENT_DATE) ORDER BY 1")
        return df["client_name"].tolist()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Sweeper Eval")
        self.geometry("1080x820")
        self.configure(bg=DARK_BG)
        self.cfg = json.loads(CFG_PATH.read_text()) if CFG_PATH.exists() else {}
        self.q = queue.Queue()
        self.stop_flag = threading.Event()
        self.worker = None
        self.last_files = []
        self._style()
        self._build()
        self.after(100, self._drain)

    # ---- look
    def _style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", background=DARK_BG, foreground=FG, fieldbackground=PANEL, bordercolor=PANEL)
        s.configure("TNotebook", background=DARK_BG, borderwidth=0)
        s.configure("TNotebook.Tab", background=PANEL, foreground=FG, padding=(14, 6))
        s.map("TNotebook.Tab", background=[("selected", "#4a4a4a")])
        s.configure("TLabelframe", background=DARK_BG, foreground=FG)
        s.configure("TLabelframe.Label", background=DARK_BG, foreground=FG, font=("Helvetica", 13, "bold"))
        s.configure("TButton", background=PANEL, foreground=FG, padding=(10, 4))
        s.configure("Primary.TButton", background="#555", foreground=FG, font=("Helvetica", 12, "bold"))
        s.configure("TRadiobutton", background=DARK_BG, foreground=FG)
        s.configure("TCheckbutton", background=DARK_BG, foreground=FG)
        s.configure("TEntry", fieldbackground=PANEL, foreground=FG)
        s.configure("TCombobox", fieldbackground=PANEL, foreground=FG)
        s.configure("Dim.TLabel", foreground=DIM)
        s.configure("Hint.TLabel", foreground=DIM, font=("Helvetica", 11))

    # ---- layout
    def _build(self):
        top = ttk.Frame(self, padding=(14, 10))
        top.pack(fill="x")
        ttk.Label(top, text="Snowflake:", font=("Helvetica", 15, "bold")).pack(side="left")
        self.conn_lbl = ttk.Label(top, text="", style="Dim.TLabel")
        self.conn_lbl.pack(side="left", padx=10)
        ttk.Button(top, text="Credentials…", command=self._creds).pack(side="right")
        self._refresh_conn_label()

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=14)
        self.tab_pull = ttk.Frame(nb, padding=16)
        self.tab_start = ttk.Frame(nb, padding=16)
        self.tab_pack = ttk.Frame(nb, padding=16)
        nb.add(self.tab_start, text="Start here")
        nb.add(self.tab_pull, text="Pull sample")
        nb.add(self.tab_pack, text="Assign")
        nb.select(self.tab_pull)
        self._build_start()
        self._build_pull()
        self._build_pack()

        # status + log
        bar = ttk.Frame(self, padding=(14, 8))
        bar.pack(fill="x")
        self.status = ttk.Label(bar, text="Pick a manifest and client, then Run.", style="Dim.TLabel")
        self.status.pack(side="left")
        ttk.Button(bar, text="Clear output", command=lambda: self.log_box.delete("1.0", "end")).pack(side="right")
        self.stop_btn = ttk.Button(bar, text="Stop", command=self._stop, state="disabled")
        self.stop_btn.pack(side="right", padx=6)
        self.log_box = tk.Text(self, height=12, bg="#1e1e1e", fg=FG, insertbackground=FG, relief="flat", font=("Menlo", 11))
        self.log_box.pack(fill="both", expand=False, padx=14, pady=(0, 14))
        for name, color in (("ok", OK), ("err", ERR), ("dim", DIM)):
            self.log_box.tag_configure(name, foreground=color)

    def _build_start(self):
        t = self.tab_start
        for line in (
            "Pulls the evaluation sample for one client and stratum group from Snowflake, verifies the text hashes, and writes two CSVs.",
            "",
            "1. Credentials… — account, user, warehouse, role. Login is SSO through your browser; nothing else is stored.",
            "2. Pull sample — choose the frozen manifest (content_uuid, stratum), the client, the group, the creation window, and an output folder.",
            "3. Run — writes <client>_group<X>_meta.csv and <client>_group<X>_text.csv (full text, verified). Repeat per group. Drop into Drive › Sweeper Eval › <client>.",
            "   Also writes <client>_group<X>_thread.csv: every comment in the sampled threads (staged reveal, thread walk, agent context).",
            "4. Assign — builds the §6 reviewer assignment under blind ids (shared / unique / staged / threads) or a calibration set.",
            "5. Reviewers open their file in sweeper_review.py and send back <file>_feedback_<name>.csv. You keep <client>_blind_key.csv.",
            "6. Analysis runs in Google Sheets (§11); Claude imports the feedback CSVs there.",
            "",
            "Group A = S1, S7 (D_APP)   Group B = S2–S5 (D_REJ)   Group C = S6, S8, S9. Edit GROUPS at the top of sweeper_eval.py to add labels.",
            "",
            "The log never prints comment text — only ids, counts and hashes.",
        ):
            ttk.Label(t, text=line, wraplength=1000, justify="left").pack(anchor="w")

    # ---- generic multi-file picker row
    def _files_row(self, parent, label, var, hint, multi=True, ftypes=(("CSV", "*.csv"),)):
        f = ttk.LabelFrame(parent, text=label, padding=10); f.pack(fill="x", pady=(0, 10))
        ttk.Entry(f, textvariable=var, width=90).pack(side="left", fill="x", expand=True)
        def pick():
            if multi:
                ps = filedialog.askopenfilenames(filetypes=list(ftypes))
                if ps: var.set(";".join(ps))
            else:
                p = filedialog.askopenfilename(filetypes=list(ftypes))
                if p: var.set(p)
        ttk.Button(f, text="Choose…", command=pick).pack(side="left", padx=8)
        ttk.Label(parent, text=hint, style="Hint.TLabel").pack(anchor="w", pady=(0, 8))
        return f

    def _build_pack(self):
        t = self.tab_pack
        ttk.Label(t, text="Builds the reviewer assignment from the test plan §6: shared set (all reviewers), unique sets, staged-reveal sets and thread walks, "
                          "all under blind ids with strata interleaved. Or a calibration set for week 1. DPG has no reviewer coding — don't pack it.",
                  wraplength=1000).pack(anchor="w", pady=(0, 10))
        self.pack_text = tk.StringVar(); self.pack_meta = tk.StringVar(); self.pack_thread = tk.StringVar()
        self._files_row(t, "1. Text files (all groups)", self.pack_text, "Every <client>_group<X>_text.csv for the client.")
        self._files_row(t, "2. Matching meta files", self.pack_meta, "Same groups — carries stratum, thread_uuid, created_ts.")
        self._files_row(t, "3. Thread files", self.pack_thread, "The <client>_group<X>_thread.csv files — needed for staged-reveal stage 3 and thread walks.")
        f = ttk.LabelFrame(t, text="4. Assignment", padding=10); f.pack(fill="x", pady=(0, 10))
        row = ttk.Frame(f); row.pack(fill="x")
        ttk.Label(row, text="Client tag:").pack(side="left")
        self.pack_client = tk.StringVar(value=self.cfg.get("last_client", "").split(" ")[0] if self.cfg.get("last_client") else "")
        ttk.Entry(row, textvariable=self.pack_client, width=14).pack(side="left", padx=(4, 16))
        ttk.Label(row, text="Reviewers:").pack(side="left")
        self.pack_reviewers = tk.StringVar(value="Leigh,Dave,JP")
        ttk.Entry(row, textvariable=self.pack_reviewers, width=22).pack(side="left", padx=(4, 16))
        ttk.Label(row, text="Seed:").pack(side="left"); self.pack_seed = tk.StringVar(value="20261009")
        ttk.Entry(row, textvariable=self.pack_seed, width=10).pack(side="left", padx=(4, 0))
        row2 = ttk.Frame(f); row2.pack(fill="x", pady=(6, 0))
        self.pack_sizes = {}
        for lbl, key, dflt in (("Shared random", "shared_random", 100), ("Shared enriched", "shared_enriched", 50), ("Unique each", "unique", 240), ("Staged each", "staged", 50), ("Threads each", "threads", 10)):
            ttk.Label(row2, text=lbl + ":").pack(side="left", padx=(0, 2))
            v = tk.StringVar(value=str(dflt)); self.pack_sizes[key] = v
            ttk.Entry(row2, textvariable=v, width=5).pack(side="left", padx=(0, 12))
        row3 = ttk.Frame(f); row3.pack(fill="x", pady=(6, 0))
        self.pack_parent = tk.BooleanVar(value=True)
        ttk.Checkbutton(row3, text="Include parent comment in standard sets", variable=self.pack_parent).pack(side="left")
        ttk.Label(row3, text="   Calibration set instead (N items to everyone, 0 = off):").pack(side="left")
        self.pack_calib = tk.StringVar(value="0"); ttk.Entry(row3, textvariable=self.pack_calib, width=5).pack(side="left", padx=4)
        ttk.Label(f, text="Unique/staged/thread sets go to reviewers other than Leigh (plan: Dave and JP). Same seed + same files = same blind ids.", style="Hint.TLabel").pack(anchor="w", pady=(6, 0))
        btns = ttk.Frame(t); btns.pack(fill="x", pady=(14, 0))
        self.pack_btn = ttk.Button(btns, text="Build assignment", style="Primary.TButton", command=self._pack); self.pack_btn.pack(side="left")

    def _build_pull(self):
        t = self.tab_pull
        self.manifest_var = tk.StringVar(value=self.cfg.get("last_manifest", ""))
        self._files_row(t, "1. Manifest", self.manifest_var, "Frozen sample manifest CSV with columns content_uuid, stratum.", multi=False)

        f = ttk.LabelFrame(t, text="2. Client and group", padding=10); f.pack(fill="x", pady=(0, 10))
        row = ttk.Frame(f); row.pack(fill="x")
        ttk.Label(row, text="Client:").pack(side="left")
        self.client_var = tk.StringVar(value=self.cfg.get("last_client", DEFAULT_CLIENTS[0]))
        self.client_cb = ttk.Combobox(row, textvariable=self.client_var, width=34, values=self.cfg.get("clients", DEFAULT_CLIENTS))
        self.client_cb.pack(side="left", padx=(4, 8))
        self.clients_btn = ttk.Button(row, text="Refresh list from Snowflake", command=self._refresh_clients)
        self.clients_btn.pack(side="left")
        row2 = ttk.Frame(f); row2.pack(fill="x", pady=(8, 0))
        ttk.Label(row2, text="Group:").pack(side="left")
        self.group_var = tk.StringVar(value=self.cfg.get("last_group", "A"))
        for g in GROUPS:
            ttk.Radiobutton(row2, text=f"{g} — {', '.join(sorted(GROUPS[g]))} ({GROUP_DESC.get(g, '')})", value=g,
                            variable=self.group_var).pack(side="left", padx=(6, 14))

        f = ttk.LabelFrame(t, text="3. Creation window", padding=10); f.pack(fill="x", pady=(0, 10))
        row = ttk.Frame(f); row.pack(fill="x")
        ttk.Label(row, text="Start (YYYY-MM-DD):").pack(side="left")
        self.start_var = tk.StringVar(value=self.cfg.get("last_start", ""))
        ttk.Entry(row, textvariable=self.start_var, width=12).pack(side="left", padx=(4, 16))
        ttk.Label(row, text="End (inclusive):").pack(side="left")
        self.end_var = tk.StringVar(value=self.cfg.get("last_end", ""))
        ttk.Entry(row, textvariable=self.end_var, width=12).pack(side="left", padx=(4, 16))
        ttk.Label(row, text="Parent/thread lookback (days):").pack(side="left")
        self.lookback_var = tk.StringVar(value=str(self.cfg.get("lookback", 90)))
        ttk.Entry(row, textvariable=self.lookback_var, width=5).pack(side="left", padx=4)

        self.out_var = tk.StringVar(value=self.cfg.get("outdir", str(Path.home() / "Desktop")))
        f = ttk.LabelFrame(t, text="4. Output folder (also used by Assign)", padding=10); f.pack(fill="x", pady=(0, 10))
        ttk.Entry(f, textvariable=self.out_var, width=90).pack(side="left", fill="x", expand=True)
        def pick_out():
            p = filedialog.askdirectory(initialdir=self.out_var.get() or str(Path.home()))
            if p: self.out_var.set(p)
        ttk.Button(f, text="Choose…", command=pick_out).pack(side="left", padx=8)

        btns = ttk.Frame(t); btns.pack(fill="x", pady=(14, 0))
        self.run_btn = ttk.Button(btns, text="Run", style="Primary.TButton", command=self._run); self.run_btn.pack(side="left")
        ttk.Button(btns, text="Open output folder", command=self._open_out).pack(side="left", padx=8)

    # ---- credentials
    def _refresh_conn_label(self):
        if self.cfg.get("account") and self.cfg.get("user"):
            extra = " · ".join(x for x in (self.cfg.get("warehouse"), self.cfg.get("role")) if x)
            self.conn_lbl.configure(text=f"{self.cfg['user']} @ {self.cfg['account']}" + (f"  ({extra})" if extra else "") + "  — SSO")
        else:
            self.conn_lbl.configure(text="not configured — click Credentials…")

    def _save_cfg(self):
        try:
            CFG_PATH.write_text(json.dumps(self.cfg, indent=2))
        except OSError as e:
            self._log(f"Could not save settings to {CFG_PATH}: {e}", "err")

    def _creds(self):
        d = tk.Toplevel(self); d.title("Snowflake credentials"); d.configure(bg=DARK_BG); d.transient(self); d.grab_set()
        fr = ttk.Frame(d, padding=16); fr.pack(fill="both", expand=True)
        fields = (("account", "Account identifier (e.g. abc12345.us-east-1 or org-account)"), ("user", "Snowflake user (your SSO email)"),
                  ("warehouse", "Warehouse (optional)"), ("role", "Role (optional)"))
        vars_ = {}
        for r, (key, lbl) in enumerate(fields):
            ttk.Label(fr, text=lbl).grid(row=r, column=0, sticky="w", pady=4)
            vars_[key] = tk.StringVar(value=self.cfg.get(key, ""))
            ttk.Entry(fr, textvariable=vars_[key], width=40).grid(row=r, column=1, padx=(10, 0), pady=4)
        ttk.Label(fr, text="Login is browser SSO (externalbrowser). No password is asked for or stored.", style="Hint.TLabel").grid(
            row=len(fields), column=0, columnspan=2, sticky="w", pady=(8, 0))
        def save():
            vals = {k: v.get().strip() for k, v in vars_.items()}
            if not vals["account"] or not vals["user"]:
                messagebox.showerror("Sweeper Eval", "Account and user are required.", parent=d); return
            self.cfg.update(vals); self._save_cfg(); self._refresh_conn_label(); d.destroy()
        b = ttk.Frame(fr); b.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(b, text="Cancel", command=d.destroy).pack(side="right")
        ttk.Button(b, text="Save", style="Primary.TButton", command=save).pack(side="right", padx=6)

    def _need_creds(self):
        if self.cfg.get("account") and self.cfg.get("user"):
            return False
        messagebox.showerror("Sweeper Eval", "Set Snowflake credentials first (Credentials…).")
        return True

    def _refresh_clients(self):
        if self._need_creds(): return
        self._log("Listing clients active in the last 30 days (your browser will open for SSO)…", "dim")
        self._set_running(True)
        def work():
            try:
                names = list_clients(self.cfg)
                self.q.put(("clients", names))
            except Exception as e:
                self.q.put(("log", f"Error: {e}", "err"))
            finally:
                self.q.put(("done", None))
        threading.Thread(target=work, daemon=True).start()

    # ---- pull
    def _run(self):
        if self._need_creds(): return
        manifest, client, group = self.manifest_var.get().strip(), self.client_var.get().strip(), self.group_var.get()
        start, end, outdir = self.start_var.get().strip(), self.end_var.get().strip(), self.out_var.get().strip()
        if not manifest or not Path(manifest).is_file():
            messagebox.showerror("Sweeper Eval", "Choose the manifest CSV."); return
        if not client:
            messagebox.showerror("Sweeper Eval", "Choose a client."); return
        if "'" in client:
            messagebox.showerror("Sweeper Eval", "Client name can't contain a quote."); return
        try:
            d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
            lookback = int(self.lookback_var.get())
        except ValueError:
            messagebox.showerror("Sweeper Eval", "Window dates must be YYYY-MM-DD and lookback an integer."); return
        if d1 < d0:
            messagebox.showerror("Sweeper Eval", "Window end is before start."); return
        if not outdir or not Path(outdir).is_dir():
            messagebox.showerror("Sweeper Eval", "Choose an existing output folder."); return
        self.cfg.update(last_manifest=manifest, last_client=client, last_group=group, last_start=start, last_end=end,
                        lookback=lookback, outdir=outdir)
        self._save_cfg()
        job = dict(cfg=self.cfg, client=client, group=group, manifest=manifest, start=start, end=end, lookback=lookback, outdir=outdir)
        self._log(f"— Pull: {client}, Group {group}, {start} → {end} —", "dim")
        self.stop_flag.clear()

        def pull(job, log):
            try:
                tag, files = run_pull(job, log, self.stop_flag)
            except Stop:
                log("Stopped.", ERR); return []
            log(f"Done — {tag}.", OK)
            return files
        self._bg(pull, job)

    def _stop(self):
        self.stop_flag.set()
        self._log("Stopping after the current query…", "dim")

    def _open_out(self):
        p = self.out_var.get()
        if not p or not Path(p).is_dir(): return
        if sys.platform == "darwin": subprocess.Popen(["open", p])
        elif os.name == "nt": os.startfile(p)
        else: subprocess.Popen(["xdg-open", p])

    # ---- plumbing
    def _log(self, msg, tag=None):
        self.log_box.insert("end", msg + "\n", (tag,) if tag else ())
        self.log_box.see("end")

    def _set_running(self, on):
        st = "disabled" if on else "normal"
        for b in (self.run_btn, self.pack_btn, self.clients_btn):
            b.configure(state=st)
        self.stop_btn.configure(state="normal" if on else "disabled")
        self.status.configure(text="Working…" if on else "Ready.")

    def _drain(self):
        try:
            while True:
                kind, *rest = self.q.get_nowait()
                if kind == "log":
                    self._log(rest[0], rest[1])
                elif kind == "files":
                    self.last_files = rest[0] or []
                    if self.last_files:
                        self._log(f"{len(self.last_files)} file(s) in {Path(self.last_files[0]).parent}", "ok")
                elif kind == "clients":
                    names = rest[0]
                    self.client_cb.configure(values=names); self.cfg["clients"] = names; self._save_cfg()
                    self._log(f"{len(names)} clients loaded.", "ok")
                elif kind == "done":
                    self._set_running(False)
        except queue.Empty:
            pass
        self.after(100, self._drain)

    def _bg(self, fn, *args):
        """Run fn(*args, log) on a thread; fn returns a list of written files."""
        self._set_running(True); self.last_files = []
        def work():
            try:
                files = fn(*args, lambda m, c=None: self.q.put(("log", m, {OK: "ok", ERR: "err"}.get(c))))
                self.q.put(("files", files))
            except Exception as e:
                self.q.put(("log", f"Error: {e}", "err"))
            finally:
                self.q.put(("done", None))
        threading.Thread(target=work, daemon=True).start()

    def _pack(self):
        texts = [p for p in self.pack_text.get().split(";") if p]; metas = [p for p in self.pack_meta.get().split(";") if p]
        threads = [p for p in self.pack_thread.get().split(";") if p]
        client = self.pack_client.get().strip().replace(" ", "_")
        reviewers = [r.strip() for r in self.pack_reviewers.get().split(",") if r.strip()]
        if not texts or not metas or not client or not reviewers:
            messagebox.showerror("Sweeper Eval", "Pick text files, meta files, a client tag and reviewers."); return
        try:
            sizes = {k: int(v.get()) for k, v in self.pack_sizes.items()}; calib = int(self.pack_calib.get()); seed = int(self.pack_seed.get())
        except ValueError:
            messagebox.showerror("Sweeper Eval", "Sizes, calibration N and seed must be integers."); return
        if len(texts) < 2 and not calib:
            if not messagebox.askyesno("Sweeper Eval", "Only one text file — the reviewer will know every row shares one outcome. Continue?"): return
        self._log(f"— Assign: {client}, {len(texts)} text file(s), {len(threads)} thread file(s), reviewers {reviewers} —", "dim")
        self._bg(run_pack, texts, metas, threads, client, self.out_var.get(), reviewers, sizes, calib, self.pack_parent.get(), seed)

if __name__ == "__main__":
    App().mainloop()
