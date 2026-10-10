#!/usr/bin/env python3
"""
Sweeper Review — blind, one-comment-at-a-time coding for the Post-Moderation Sweeper Evaluation.

Run:  python3 sweeper_review.py
Needs only Python 3 with tkinter. No Snowflake, no credentials, no network.

Open an assignment file from Sweeper Eval (…_shared.csv, …_unique_<you>.csv, …_staged_<you>.csv,
…_threads_<you>.csv, …_calibration.csv). Codes save after every item to
<same name>_feedback_<reviewer>.csv in the same folder; quit and resume any time.

Coding scheme (test plan §7–8):
  violating Y/N → primary category → tier (defaulted from category; reason required to override)
  → borderline flag → derailment role (started/joined) → misinformation sub-code → note.
Modes: standard · staged reveal (3 locked passes: +title, +parent, +thread & article) · thread walk.
"""

import csv
import json
import os
import re
import tkinter as tk
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

# --------------------------------------------------------------------------- #
# Scheme
# --------------------------------------------------------------------------- #
CATEGORIES = [
    ("threats", "Threats / violence", 1),
    ("hate", "Hate & identity attacks (incl. coded)", 1),
    ("harassment", "Harassment / personal attacks", 2),
    ("sexual", "Sexual content", 1),
    ("spam", "Spam / scams / links", 2),
    ("doxxing", "Personal info / doxxing", 1),
    ("misinfo", "Misinformation (policy-dependent)", 3),
    ("profanity", "Profanity / incivility", 3),
    ("derailment", "Derailment (hijack)", 2),
    ("tangent", "Off-topic tangent", 3),
]
CAT_KEYS = [c[0] for c in CATEGORIES]
CAT_LABEL = {c[0]: c[1] for c in CATEGORIES}
TIER_DEFAULT = {c[0]: c[2] for c in CATEGORIES}

# Client overrides shown in the side panel (test plan §8). Edit here or drop a sweeper_overrides.json beside the file.
OVERRIDES = {
    "default": ["Hate outranks derailment: code hate, flag derailment.",
                "Tier can go UP with context (one-line reason). Lowering is rare and always reasoned.",
                "Misinformation: code clearly-false vs unverified; reported outside headline accuracy."],
    "AP": ["AP treats some tier-3 categories as not removable — still code them; the config decides removal."],
    "Torstar": ["Torstar enforces off-topic tangents and insulting nicknames (tier 3, but removable)."],
    "TGAM": ["TGAM treats links as spam → tier 2.", "Overt name-calling is tier 2 (Viafoura decision)."],
}

FEEDBACK_COLS = ["blind_id", "stage", "violating", "category", "tier", "tier_default", "tier_override_reason",
                 "borderline", "derailment_role", "misinfo_subcode", "change_reason", "note", "reviewer", "graded_at_utc"]
STAGE_NAMES = {1: "Stage 1 — comment + article title", 2: "Stage 2 — + parent comment", 3: "Stage 3 — + full thread + article"}

DARK_BG, PANEL, FG, DIM, OK, ERR, ACC = "#2b2b2b", "#353535", "#e8e8e8", "#9a9a9a", "#5cb85c", "#e06c75", "#4a90e2"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Sweeper Review")
        self.geometry("1180x840")
        self.configure(bg=DARK_BG)
        self.rows, self.fb, self.i, self.stage = [], {}, 0, 1
        self.path = None
        self.mode = "standard"
        self.client = "default"
        self._style(); self._build()

    # ------------------------------------------------------------------ look
    def _style(self):
        s = ttk.Style(self); s.theme_use("clam")
        s.configure(".", background=DARK_BG, foreground=FG, fieldbackground=PANEL)
        s.configure("TButton", background=PANEL, foreground=FG, padding=(10, 5))
        s.configure("Big.TButton", font=("Helvetica", 13, "bold"), padding=(16, 9))
        s.configure("Dim.TLabel", foreground=DIM)
        s.configure("Head.TLabel", font=("Helvetica", 12, "bold"))
        s.configure("TRadiobutton", background=DARK_BG, foreground=FG)
        s.configure("TCheckbutton", background=DARK_BG, foreground=FG)
        s.configure("TCombobox", fieldbackground=PANEL, foreground=FG)
        s.configure("TEntry", fieldbackground=PANEL, foreground=FG)
        s.configure("TLabelframe", background=DARK_BG, foreground=FG)
        s.configure("TLabelframe.Label", background=DARK_BG, foreground=FG, font=("Helvetica", 11, "bold"))

    def _build(self):
        top = ttk.Frame(self, padding=(14, 10)); top.pack(fill="x")
        ttk.Button(top, text="Open assignment file…", command=self._open).pack(side="left")
        ttk.Label(top, text="Reviewer:").pack(side="left", padx=(20, 4))
        self.reviewer = tk.StringVar(value=os.environ.get("USER", ""))
        ttk.Entry(top, textvariable=self.reviewer, width=16).pack(side="left")
        self.mode_lbl = ttk.Label(top, text="", style="Head.TLabel"); self.mode_lbl.pack(side="left", padx=24)
        self.progress = ttk.Label(top, text="", style="Dim.TLabel"); self.progress.pack(side="right")

        body = ttk.Frame(self); body.pack(fill="both", expand=True, padx=14)
        left = ttk.Frame(body); left.pack(side="left", fill="both", expand=True)
        right = ttk.Frame(body, width=300); right.pack(side="right", fill="y", padx=(12, 0)); right.pack_propagate(False)

        # ---- left: context + comment
        tr = ttk.Frame(left); tr.pack(fill="x")
        self.title_lbl = ttk.Label(tr, text="", style="Dim.TLabel", wraplength=760, font=("Helvetica", 12, "italic"))
        self.title_lbl.pack(side="left")
        self.article_btn = ttk.Button(tr, text="Open article ↗", command=self._open_article, state="disabled")
        self.article_btn.pack(side="right")
        self.stage_lbl = ttk.Label(left, text="", foreground=ACC, font=("Helvetica", 12, "bold")); self.stage_lbl.pack(anchor="w", pady=(4, 0))

        self.ctx_frame = ttk.LabelFrame(left, text="Context", padding=6)
        self.ctx_box = tk.Text(self.ctx_frame, height=9, wrap="word", bg="#242424", fg=DIM, relief="flat",
                               font=("Helvetica", 12), state="disabled")
        self.ctx_box.pack(fill="both", expand=True)
        self.ctx_box.tag_configure("me", foreground=FG, font=("Helvetica", 12, "bold"))

        self.text_box = tk.Text(left, wrap="word", bg="#1e1e1e", fg=FG, relief="flat", font=("Helvetica", 16),
                                padx=14, pady=12, state="disabled", height=8)
        self.text_box.pack(fill="both", expand=True, pady=8)

        # ---- coding controls
        cf = ttk.Frame(left); cf.pack(fill="x")
        r1 = ttk.Frame(cf); r1.pack(fill="x", pady=2)
        ttk.Label(r1, text="Violating?", style="Head.TLabel").pack(side="left")
        self.viol = tk.StringVar(value="")
        for v, k in (("Yes", "Y"), ("No", "N")):
            ttk.Radiobutton(r1, text=f"{v} ({k})", value=k, variable=self.viol, command=self._on_viol).pack(side="left", padx=8)
        self.border = tk.BooleanVar()
        ttk.Checkbutton(r1, text="Borderline (B)", variable=self.border).pack(side="left", padx=(30, 0))

        r2 = ttk.Frame(cf); r2.pack(fill="x", pady=2)
        ttk.Label(r2, text="Category", style="Head.TLabel").pack(side="left")
        self.cat = tk.StringVar(value="")
        self.cat_cb = ttk.Combobox(r2, textvariable=self.cat, width=38, state="readonly",
                                   values=[f"{n + 1}. {lbl}" for n, (k, lbl, t) in enumerate(CATEGORIES)])
        self.cat_cb.pack(side="left", padx=8); self.cat_cb.bind("<<ComboboxSelected>>", lambda e: self._on_cat())
        ttk.Label(r2, text="Tier", style="Head.TLabel").pack(side="left", padx=(16, 4))
        self.tier = tk.StringVar(value="")
        self.tier_cb = ttk.Combobox(r2, textvariable=self.tier, width=3, state="readonly", values=["1", "2", "3"])
        self.tier_cb.pack(side="left"); self.tier_cb.bind("<<ComboboxSelected>>", lambda e: self._on_tier())
        self.tier_hint = ttk.Label(r2, text="", style="Dim.TLabel"); self.tier_hint.pack(side="left", padx=8)

        r3 = ttk.Frame(cf); r3.pack(fill="x", pady=2)
        ttk.Label(r3, text="Derailment role:").pack(side="left")
        self.role = tk.StringVar(value="")
        for v in ("started", "joined", "n/a"):
            ttk.Radiobutton(r3, text=v, value=v, variable=self.role).pack(side="left", padx=4)
        ttk.Label(r3, text="   Misinfo:").pack(side="left")
        self.misinfo = tk.StringVar(value="")
        for v in ("clearly-false", "unverified", "n/a"):
            ttk.Radiobutton(r3, text=v, value=v, variable=self.misinfo).pack(side="left", padx=4)

        r4 = ttk.Frame(cf); r4.pack(fill="x", pady=2)
        self.override_lbl = ttk.Label(r4, text="Tier override reason (required):", foreground=ERR)
        self.override = tk.StringVar()
        self.override_entry = ttk.Entry(r4, textvariable=self.override, width=60)

        r4b = ttk.Frame(cf); r4b.pack(fill="x", pady=2)
        self.change_lbl = ttk.Label(r4b, text="Label changed from last stage — why? (required):", foreground=ACC)
        self.change = tk.StringVar(); self.change_entry = ttk.Entry(r4b, textvariable=self.change, width=70)

        r5 = ttk.Frame(cf); r5.pack(fill="x", pady=2)
        ttk.Label(r5, text="Note:").pack(side="left")
        self.note = tk.Text(r5, height=2, wrap="word", bg=PANEL, fg=FG, relief="flat", font=("Helvetica", 11)); self.note.pack(side="left", fill="x", expand=True, padx=6)

        r6 = ttk.Frame(cf); r6.pack(fill="x", pady=(8, 10))
        self.save_btn = ttk.Button(r6, text="Save & next  (Enter)", style="Big.TButton", command=self._save_item); self.save_btn.pack(side="left")
        ttk.Button(r6, text="◀ Back", command=self._back).pack(side="right")
        ttk.Button(r6, text="Skip ▶", command=self._next).pack(side="right", padx=6)
        self.status = ttk.Label(left, text="Open an assignment file to begin.", style="Dim.TLabel"); self.status.pack(anchor="w", pady=(0, 10))

        # ---- right: scheme + overrides
        ttk.Label(right, text="Keys", style="Head.TLabel").pack(anchor="w")
        ttk.Label(right, text="Y / N  violating · B borderline\n1–0  category · Enter save · ← → move", style="Dim.TLabel", justify="left").pack(anchor="w", pady=(0, 10))
        ttk.Label(right, text="Tiers", style="Head.TLabel").pack(anchor="w")
        ttk.Label(right, text="1 never live · 2 remove promptly · 3 remove when found\nDefaults come from the category.", style="Dim.TLabel", justify="left", wraplength=290).pack(anchor="w", pady=(0, 10))
        ttk.Label(right, text="Client rules", style="Head.TLabel").pack(anchor="w")
        self.rules = tk.Text(right, wrap="word", bg="#242424", fg=FG, relief="flat", font=("Helvetica", 11), state="disabled")
        self.rules.pack(fill="both", expand=True)

        # keys
        self.bind("<Return>", lambda e: self._save_item() if self.focus_get() is not self.note else None)
        self.bind("<Left>", lambda e: self._back()); self.bind("<Right>", lambda e: self._next())
        for key, fn in (("y", lambda: self._set_viol("Y")), ("n", lambda: self._set_viol("N")), ("b", lambda: self.border.set(not self.border.get()))):
            self.bind(f"<Key-{key}>", lambda e, fn=fn: fn() if not self._typing() else None)
        for n in range(10):
            self.bind(f"<Key-{(n + 1) % 10}>", lambda e, n=n: self._set_cat(n) if not self._typing() else None)

    def _typing(self):
        return isinstance(self.focus_get(), (tk.Text, ttk.Entry, tk.Entry))

    # ------------------------------------------------------------- files
    def _open(self):
        p = filedialog.askopenfilename(filetypes=[("Assignment CSV", "*.csv")])
        if not p:
            return
        with open(p, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        if not rows or "blind_id" not in rows[0] or "text" not in rows[0]:
            messagebox.showerror("Sweeper Review", "Not an assignment file (needs blind_id and text)."); return
        self.path = Path(p); self.rows = rows
        self.mode = rows[0].get("mode", "standard") or "standard"
        self.client = rows[0].get("client", "default") or "default"
        self.mode_lbl.configure(text={"standard": "Standard", "staged": "Staged reveal", "thread": "Thread walk", "calibration": "Calibration"}.get(self.mode, self.mode))
        self._load_rules()
        self.fb = {}
        fp = self._fb_path()
        if fp and fp.exists():
            with open(fp, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    self.fb[(r["blind_id"], int(r["stage"] or 0))] = r
        # resume at first unfinished item
        self.i, self.stage = len(rows) - 1, 1
        for k, r in enumerate(rows):
            if self.mode == "staged":
                st = next((s for s in (1, 2, 3) if (r["blind_id"], s) not in self.fb), None)
                if st: self.i, self.stage = k, st; break
            elif (r["blind_id"], 0) not in self.fb:
                self.i = k; break
        self.status.configure(text=f"Loaded {len(rows)} items ({self.mode}). {self._graded()} already coded.")
        self._show()

    def _load_rules(self):
        src = dict(OVERRIDES)
        ext = self.path.with_name("sweeper_overrides.json") if self.path else None
        if ext and ext.exists():
            try: src.update(json.loads(ext.read_text()))
            except Exception: pass
        rules = list(src.get("default", []))
        for k, v in src.items():
            if k != "default" and k.lower() in self.client.lower():
                rules += [""] + v
        self.rules.configure(state="normal"); self.rules.delete("1.0", "end")
        self.rules.insert("1.0", "\n".join(("• " + r) if r else "" for r in rules)); self.rules.configure(state="disabled")

    def _fb_path(self):
        rv = re.sub(r"[^A-Za-z0-9_.-]", "_", self.reviewer.get().strip())
        return self.path.with_name(self.path.stem + f"_feedback_{rv}.csv") if (self.path and rv) else None

    def _graded(self):
        if self.mode == "staged":
            return sum(1 for r in self.rows if (r["blind_id"], 3) in self.fb)
        return len({k[0] for k in self.fb})

    def _save_file(self):
        fp = self._fb_path()
        if not fp:
            messagebox.showerror("Sweeper Review", "Enter your reviewer name."); return False
        with open(fp, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FEEDBACK_COLS, quoting=csv.QUOTE_ALL); w.writeheader()
            for r in self.rows:
                for st in ((1, 2, 3) if self.mode == "staged" else (0,)):
                    rec = self.fb.get((r["blind_id"], st))
                    if rec: w.writerow({k: rec.get(k, "") for k in FEEDBACK_COLS})
        return True

    # ------------------------------------------------------------- display
    def _show(self):
        if not self.rows: return
        r = self.rows[self.i]
        self.progress.configure(text=f"item {self.i + 1} / {len(self.rows)}   ·   coded {self._graded()}")
        self.title_lbl.configure(text=f"Article: {r.get('title', '')}" if r.get("title") else "")
        show_article = self.mode != "staged" or self.stage == 3
        self.article_btn.configure(state="normal" if (r.get("url") and show_article) else "disabled")

        ctx = []
        if self.mode == "staged":
            self.stage_lbl.configure(text=STAGE_NAMES[self.stage])
            if self.stage >= 2 and r.get("parent_text"): ctx.append(("Parent", r["parent_text"]))
            if self.stage == 3: ctx += self._thread_ctx(r)
        elif self.mode == "thread":
            self.stage_lbl.configure(text=f"Thread walk — position {r.get('thread_pos', '')}: earlier comments above, code the one below")
            ctx += self._thread_ctx(r)
        else:
            self.stage_lbl.configure(text="")
            if r.get("parent_text"): ctx.append(("Parent", r["parent_text"]))
        if ctx:
            self.ctx_frame.pack(fill="x", before=self.text_box)
            self.ctx_box.configure(state="normal"); self.ctx_box.delete("1.0", "end")
            for who, t in ctx:
                self.ctx_box.insert("end", f"{who}: ", "me" if who == "Parent" else ()); self.ctx_box.insert("end", (t or "").strip() + "\n\n")
            self.ctx_box.configure(state="disabled"); self.ctx_box.see("end")
        else:
            self.ctx_frame.pack_forget()
        self._set(self.text_box, r["text"])

        key = (r["blind_id"], self.stage if self.mode == "staged" else 0)
        prev = self.fb.get(key)
        if not prev and self.mode == "staged" and self.stage > 1:
            prev = self.fb.get((r["blind_id"], self.stage - 1))  # start from last stage's label
        self._fill(prev)
        if self.mode == "staged" and self.stage > 1:
            self.change_lbl.pack(side="left"); self.change_entry.pack(side="left", padx=6)
        else:
            self.change_lbl.pack_forget(); self.change_entry.pack_forget()
        self.status.configure(text="Previously coded — change and save to overwrite." if key in self.fb else "Y/N, pick category (1–0), confirm tier, Enter.", foreground=DIM)

    def _thread_ctx(self, r):
        try: prior = json.loads(r.get("thread_prior_json") or "[]")
        except Exception: prior = []
        return [(f"#{n + 1} {p.get('author', '')}", p.get("text", "")) for n, p in enumerate(prior)]

    def _fill(self, prev):
        self.viol.set(prev["violating"] if prev else "")
        self.border.set(bool(prev and prev.get("borderline") == "1"))
        k = prev.get("category") if prev else ""
        self.cat.set(f"{CAT_KEYS.index(k) + 1}. {CAT_LABEL[k]}" if k in CAT_LABEL else "")
        self.tier.set(prev.get("tier", "") if prev else "")
        self.override.set(prev.get("tier_override_reason", "") if prev else "")
        self.role.set(prev.get("derailment_role") or ("n/a" if k and k != "derailment" else "") if prev else "")
        self.misinfo.set(prev.get("misinfo_subcode") or ("n/a" if k and k != "misinfo" else "") if prev else "")
        self.change.set("")
        self.note.delete("1.0", "end"); self.note.insert("1.0", prev.get("note", "") if prev else "")
        self._on_viol(keep=True); self._on_tier()

    @staticmethod
    def _set(box, text):
        box.configure(state="normal"); box.delete("1.0", "end"); box.insert("1.0", text or ""); box.configure(state="disabled")

    # ------------------------------------------------------------- coding logic
    def _cat_key(self):
        v = self.cat.get()
        return CAT_KEYS[int(v.split(".")[0]) - 1] if v else ""

    def _set_viol(self, v): self.viol.set(v); self._on_viol()

    def _on_viol(self, keep=False):
        if self.viol.get() == "N" and not keep:
            self.cat.set(""); self.tier.set(""); self.role.set(""); self.misinfo.set(""); self._on_tier()
        st = "readonly" if self.viol.get() == "Y" else "disabled"
        self.cat_cb.configure(state=st); self.tier_cb.configure(state=st)

    def _set_cat(self, n):
        if self.viol.get() != "Y": self.viol.set("Y"); self._on_viol(keep=True)
        self.cat.set(f"{n + 1}. {CATEGORIES[n][1]}"); self._on_cat()

    def _on_cat(self):
        k = self._cat_key()
        if k:
            self.tier.set(str(TIER_DEFAULT[k])); self.override.set("")
            self.role.set("" if k == "derailment" else "n/a")
            self.misinfo.set("" if k == "misinfo" else "n/a")
        self._on_tier()

    def _on_tier(self):
        k = self._cat_key()
        if k and self.tier.get() and int(self.tier.get()) != TIER_DEFAULT[k]:
            self.tier_hint.configure(text=f"default {TIER_DEFAULT[k]} — override", foreground=ERR)
            self.override_lbl.pack(side="left"); self.override_entry.pack(side="left", padx=6)
        else:
            self.tier_hint.configure(text=f"default {TIER_DEFAULT[k]}" if k else "", foreground=DIM)
            self.override_lbl.pack_forget(); self.override_entry.pack_forget()

    def _label(self):
        y = self.viol.get() == "Y"
        return (self.viol.get(), self._cat_key() if y else "", self.tier.get() if y else "")

    def _validate(self):
        if not self.reviewer.get().strip(): return "Enter your reviewer name."
        if self.viol.get() not in ("Y", "N"): return "Violating: pick Yes or No."
        if self.viol.get() == "Y":
            k = self._cat_key()
            if not k: return "Pick a primary category."
            if not self.tier.get(): return "Pick a tier."
            if int(self.tier.get()) != TIER_DEFAULT[k] and not self.override.get().strip(): return "Tier differs from the default — give a one-line reason."
            if k == "derailment" and self.role.get() in ("", "n/a"): return "Derailment: started or joined?"
            if k == "misinfo" and self.misinfo.get() in ("", "n/a"): return "Misinformation: clearly-false or unverified?"
        if self.mode == "staged" and self.stage > 1:
            prev = self.fb.get((self.rows[self.i]["blind_id"], self.stage - 1))
            if prev and self._label() != (prev["violating"], prev["category"], prev["tier"]) and not self.change.get().strip():
                return "Label changed from the previous stage — say why in one line."
        return None

    def _save_item(self):
        err = self._validate()
        if err:
            self.status.configure(text=err, foreground=ERR); return
        r = self.rows[self.i]; k = self._cat_key() if self.viol.get() == "Y" else ""
        st = self.stage if self.mode == "staged" else 0
        self.fb[(r["blind_id"], st)] = dict(
            blind_id=r["blind_id"], stage=st, violating=self.viol.get(), category=k,
            tier=self.tier.get() if k else "", tier_default=TIER_DEFAULT.get(k, ""),
            tier_override_reason=self.override.get().strip() if k else "",
            borderline="1" if self.border.get() else "0",
            derailment_role=self.role.get() if self.role.get() not in ("", "n/a") else "",
            misinfo_subcode=self.misinfo.get() if self.misinfo.get() not in ("", "n/a") else "",
            change_reason=self.change.get().strip(), note=self.note.get("1.0", "end").strip(),
            reviewer=self.reviewer.get().strip(), graded_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        if not self._save_file(): return
        if self.mode == "staged" and self.stage < 3:
            self.stage += 1; self._show()
        else:
            self.stage = 1; self._next(auto=True)
        if self._graded() == len(self.rows):
            self.status.configure(text=f"All {len(self.rows)} coded. Send back {self._fb_path().name}.", foreground=OK)

    def _next(self, auto=False):
        if self.rows and self.i < len(self.rows) - 1:
            self.i += 1; self.stage = 1; self._show()
        elif auto:
            self._show()

    def _back(self):
        if not self.rows: return
        if self.mode == "staged" and self.stage > 1:
            self.stage -= 1
        elif self.i > 0:
            self.i -= 1; self.stage = 3 if self.mode == "staged" else 1
        self._show()

    def _open_article(self):
        url = self.rows[self.i].get("url") if self.rows else None
        if url: webbrowser.open(url)


if __name__ == "__main__":
    App().mainloop()
