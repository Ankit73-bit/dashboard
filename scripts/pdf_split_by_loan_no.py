"""
Tool: Split PDF by Loan Account No.
Splits a multi-notice PDF (variable pages per notice) into one PDF per notice.
Each notice starts on a REF: page; the Loan Account No. is read from the
SCHEDULE-1 table and used as the output filename.
"""

from __future__ import annotations

import csv
import os
import re
import threading
import subprocess
from datetime import datetime

import customtkinter as ctk
from tkinter import filedialog, messagebox
from pypdf import PdfReader, PdfWriter
from window_fit import fit_to_screen, add_run_footer, add_primary_run_button

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

DESKTOP = os.path.join(os.path.expanduser("~"), "Desktop")
BASE_OUT = os.path.join(DESKTOP, "OUTPUT", "PDF_Split_By_Loan_No")

C = {
    "bg": "#0a0a0f", "card": "#16161f", "hover": "#1e1e2e",
    "border": "#2a2a3d", "text": "#e8e8f0", "muted": "#8888aa",
    "faint": "#44445a", "accent": "#bf5af2", "green": "#30d158",
    "red": "#ff375f", "orange": "#ff9f0a",
}
TINT = {"bg": "#2a1040", "mid": "#3d1860", "bdr": "#5a2580"}

_REF_RE = re.compile(r"\bREF\s*:", re.I)
_SCHED_RE = re.compile(
    r"SCHEDULE\s*-?\s*1\s*\n\s*DETAILS OF CREDIT FACILITIES(.*?)(?:SCHEDULE\s*-?\s*2|$)",
    re.I | re.S,
)
_SCHED_LOOSE_RE = re.compile(
    r"DETAILS OF CREDIT FACILITIES GRANTED TO BORROWER(.*?)(?:SCHEDULE\s*-?\s*2|DETAILS OF SECURED|BOUNDED BY|$)",
    re.I | re.S,
)
# Data row: loan account (whole number) then amount columns (often with decimals)
_LOAN_ROW_RE = re.compile(
    r"(?m)^\s*(\d{5,12})\s+(\d[\d,]*(?:\.\d+)?)\s+(\d[\d,]*(?:\.\d+)?)",
)
_DATE_RE = re.compile(r"\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b")
# Address pin: "Maharashtra -431204" / "PIN 431204"
_PIN_CONTEXT_RE = re.compile(
    r"(?:-|–|—|pin(?:code)?\s*[:\-]?\s*)(\d{6})\b",
    re.I,
)


def get_output_dir():
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    path = os.path.join(BASE_OUT, ts)
    os.makedirs(path, exist_ok=True)
    return path


def unique_path(folder, filename):
    dest = os.path.join(folder, filename)
    if not os.path.exists(dest):
        return dest
    base, ext = os.path.splitext(filename)
    n = 1
    while True:
        cand = os.path.join(folder, f"{base}_{n}{ext}")
        if not os.path.exists(cand):
            return cand
        n += 1


def extract_text(page) -> str:
    try:
        return page.extract_text() or ""
    except Exception:
        return ""


def is_schedule_page(text: str) -> bool:
    """True for SCHEDULE-1 / credit-facilities table pages (annex, not a new letter)."""
    t = text or ""
    if re.search(r"DETAILS OF CREDIT FACILITIES", t, re.I):
        return True
    if re.search(r"SCHEDULE\s*-?\s*1", t, re.I) and re.search(r"Loan\s*Account", t, re.I):
        return True
    return False


def is_notice_start(text: str) -> bool:
    """
    Real demand-notice first page: REF: near the top plus letter markers.
    Schedule/annex pages must NOT count as a new notice (that was dropping the table).
    """
    t = text or ""
    if is_schedule_page(t) and not re.search(r"WITHOUT\s+PREJUDICE", t[:2500], re.I):
        return False
    head = t[:1200]
    if not _REF_RE.search(head):
        return False
    window = t[:3000]
    markers = (
        r"WITHOUT\s+PREJUDICE",
        r"VIA\s+REGISTERED\s+POST",
        r"DEMAND\s+NOTICE\s+UNDER",
        r"\(Applicant\)",
    )
    return any(re.search(m, window, re.I) for m in markers)


def looks_like_letter(texts: list[str]) -> bool:
    blob = "\n".join(texts or [])[:3500]
    return bool(
        re.search(r"WITHOUT\s+PREJUDICE", blob, re.I)
        or re.search(r"VIA\s+REGISTERED\s+POST", blob, re.I)
        or re.search(r"\(Applicant\)", blob, re.I)
    )


def has_schedule_table(texts: list[str]) -> bool:
    return bool(_schedule_chunks(texts))


def _schedule_chunks(texts: list[str]) -> list[str]:
    """Only real SCHEDULE-1 credit-facility tables — never the whole notice."""
    blob = "\n".join(texts or [])
    chunks = []
    for rx in (_SCHED_RE, _SCHED_LOOSE_RE):
        for m in rx.finditer(blob):
            chunks.append(m.group(1))
    if chunks:
        return chunks
    for t in texts or []:
        if re.search(r"DETAILS OF CREDIT FACILITIES", t or "", re.I) and re.search(
            r"Loan\s*Account", t or "", re.I
        ):
            chunks.append(t)
    return chunks


def _pincodes_in_notice(texts: list[str]) -> set[str]:
    blob = "\n".join(texts or [])
    return {m.group(1) for m in _PIN_CONTEXT_RE.finditer(blob)}


def extract_loan_account_no(texts: list[str]) -> str | None:
    """
    Loan Account No. from SCHEDULE-1 table data row only.
    Does not fall back to address text (avoids PIN codes like 431204).
    """
    pins = _pincodes_in_notice(texts)
    for chunk in _schedule_chunks(texts):
        cleaned = _DATE_RE.sub(" ", chunk)
        hit = _LOAN_ROW_RE.search(cleaned)
        if not hit:
            continue
        loan = hit.group(1)
        if loan in pins and not re.search(
            rf"(?m)^\s*{re.escape(loan)}\s+\d[\d,]*(?:\.\d+)?\s+\d",
            cleaned,
        ):
            continue
        return loan
    return None


def _repair_ranges(texts: list[str], ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """
    Keep SCHEDULE-1 with its notice:
    - merge schedule-only fragments into the previous notice
    - if a notice is missing its table, pull leading schedule pages off the next range
    """
    if not ranges:
        return []
    repaired: list[list[int]] = [[ranges[0][0], ranges[0][1]]]

    for start, end in ranges[1:]:
        chunk = texts[start:end]
        prev_a, prev_b = repaired[-1]
        prev_chunk = texts[prev_a:prev_b]

        # Annex/table split off as its own "notice" → glue back
        if has_schedule_table(chunk) and not looks_like_letter(chunk):
            repaired[-1][1] = end
            continue

        # Previous letter missing table: take schedule pages from the front of this range
        if not has_schedule_table(prev_chunk):
            j = start
            while j < end and is_schedule_page(texts[j]) and not is_notice_start(texts[j]):
                j += 1
            if j > start:
                repaired[-1][1] = j
                if j < end:
                    repaired.append([j, end])
                continue
            # Next block is mostly table (misfired start) → merge all of it
            if has_schedule_table(chunk) and is_schedule_page(texts[start]) and not looks_like_letter([texts[start]]):
                repaired[-1][1] = end
                continue

        repaired.append([start, end])

    # Final pass: still-missing schedule → absorb following schedule-only pages
    # (handles table page sitting between notices without its own REF)
    out: list[tuple[int, int]] = []
    i = 0
    while i < len(repaired):
        a, b = repaired[i]
        while not has_schedule_table(texts[a:b]) and i + 1 < len(repaired):
            na, nb = repaired[i + 1]
            # Only absorb if the next range is schedule annex, not a real letter
            if has_schedule_table(texts[na:nb]) and not looks_like_letter(texts[na:nb]):
                b = nb
                i += 1
            else:
                # Pull only leading schedule pages from the next letter range
                j = na
                while j < nb and is_schedule_page(texts[j]) and not is_notice_start(texts[j]):
                    j += 1
                if j > na:
                    b = j
                    repaired[i + 1][0] = j
                    if repaired[i + 1][0] >= repaired[i + 1][1]:
                        i += 1  # next emptied
                break
        if b > a:
            out.append((a, b))
        i += 1
    return out


def find_notice_ranges(texts: list[str]) -> list[tuple[int, int]]:
    """Return list of (start, end) page indexes (end exclusive) for each notice."""
    starts = [i for i, t in enumerate(texts) if is_notice_start(t)]
    if not starts:
        return []
    ranges = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(texts)
        ranges.append((start, end))
    return _repair_ranges(texts, ranges)


def split_pdf_by_loan(pdf_path: str, out_dir: str, log_fn) -> dict:
    reader = PdfReader(pdf_path)
    texts = [extract_text(p) for p in reader.pages]
    total_pages = len(texts)
    ranges = find_notice_ranges(texts)

    if not ranges:
        raise ValueError(
            "No notice start pages found (looking for 'REF:' on the first page of each notice)."
        )

    log_fn(f"  Pages   → {total_pages}")
    log_fn(f"  Notices → {len(ranges)} (variable page counts OK)")

    used_names: set[str] = set()
    rows = []
    ok = fail = 0

    for n, (start, end) in enumerate(ranges, 1):
        notice_texts = texts[start:end]
        loan = extract_loan_account_no(notice_texts)
        page_label = f"{start + 1}-{end}" if end > start + 1 else str(start + 1)

        if loan:
            base = loan
        else:
            base = f"Unknown_{n}"
            log_fn(f"  ⚠ Notice {n} (pages {page_label}): Loan Account No. not found")

        fname = f"{base}.pdf"
        # uniqueness within this run
        stem = base
        k = 1
        while fname.lower() in used_names:
            fname = f"{stem}_{k}.pdf"
            k += 1
        used_names.add(fname.lower())

        out_path = unique_path(out_dir, fname)
        writer = PdfWriter()
        for i in range(start, end):
            writer.add_page(reader.pages[i])
        try:
            with open(out_path, "wb") as f:
                writer.write(f)
            ok += 1
            log_fn(
                f"  ✅ [{n}/{len(ranges)}] pages {page_label} → {os.path.basename(out_path)}"
                + ("" if loan else "  (no loan #)")
            )
            rows.append([
                n, page_label, end - start, loan or "", os.path.basename(out_path), "ok",
            ])
        except Exception as e:
            fail += 1
            log_fn(f"  ❌ [{n}/{len(ranges)}] pages {page_label}: {e}")
            rows.append([n, page_label, end - start, loan or "", "", str(e)])

    log_csv = os.path.join(out_dir, "split_by_loan_log.csv")
    with open(log_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Notice #", "Source pages", "Page count", "Loan Account No.", "Output file", "Status"])
        w.writerows(rows)

    return {
        "notices": len(ranges),
        "ok": ok,
        "fail": fail,
        "log_csv": log_csv,
    }


def collect_pdfs(items, include_subfolders=True):
    seen = set()
    pdfs = []

    def add(path):
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            return
        seen.add(key)
        pdfs.append(path)

    for kind, path in items:
        if kind == "file":
            if path.lower().endswith(".pdf") and os.path.isfile(path):
                add(path)
            continue
        if not os.path.isdir(path):
            continue
        if include_subfolders:
            for root, _, files in os.walk(path):
                for name in sorted(files):
                    if name.lower().endswith(".pdf") and not name.startswith("~$"):
                        add(os.path.join(root, name))
        else:
            for name in sorted(os.listdir(path)):
                full = os.path.join(path, name)
                if os.path.isfile(full) and name.lower().endswith(".pdf"):
                    add(full)
    return pdfs


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Split PDF by Loan Account No.")
        self.configure(fg_color=C["bg"])
        fit_to_screen(self, 760, 700)
        self._items = []
        self._build()

    def _build(self):
        hdr = ctk.CTkFrame(self, fg_color=TINT["bg"], corner_radius=0)
        hdr.pack(fill="x")
        inn = ctk.CTkFrame(hdr, fg_color="transparent")
        inn.pack(padx=28, pady=14)
        ctk.CTkLabel(
            inn, text="✂️  Split by Loan Account No.",
            font=ctk.CTkFont("Segoe UI", 18, "bold"), text_color=C["text"],
        ).pack(anchor="w")
        ctk.CTkLabel(
            inn,
            text="Split multi-notice PDFs · name each file from SCHEDULE-1 Loan Account No.",
            font=ctk.CTkFont("Segoe UI", 11), text_color=C["muted"],
        ).pack(anchor="w")

        _, fi, self._prog, self._stat = add_run_footer(self, C, TINT)
        self._run_btn = add_primary_run_button(
            fi, "▶  Split by Loan No.", self._start, C, TINT,
        )

        body = ctk.CTkScrollableFrame(
            self, fg_color="transparent", scrollbar_button_color=C["border"],
        )
        body.pack(fill="both", expand=True, padx=24, pady=(12, 8))

        banner = ctk.CTkFrame(
            body, fg_color=TINT["bg"], corner_radius=10,
            border_width=1, border_color=C["accent"],
        )
        banner.pack(fill="x", pady=(0, 12))
        ctk.CTkLabel(
            banner,
            text="📁  Output → Desktop\\OUTPUT\\PDF_Split_By_Loan_No\\<timestamp>\\",
            font=ctk.CTkFont("Segoe UI", 11), text_color=C["accent"],
        ).pack(anchor="w", padx=14, pady=8)

        self._sec(body, "Add PDFs")
        btn_row = ctk.CTkFrame(body, fg_color="transparent")
        btn_row.pack(fill="x", pady=(0, 6))
        ctk.CTkButton(
            btn_row, text="＋ File…", width=110, height=34,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            fg_color=TINT["mid"], hover_color=TINT["bdr"],
            text_color=C["accent"], border_color=C["accent"], border_width=1,
            command=self._add_files,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            btn_row, text="＋ Folder…", width=110, height=34,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            fg_color=TINT["mid"], hover_color=TINT["bdr"],
            text_color=C["accent"], border_color=C["accent"], border_width=1,
            command=self._add_folder,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            btn_row, text="Clear All", width=90, height=34,
            fg_color="transparent", hover_color=C["hover"],
            text_color=C["muted"], command=self._clear,
        ).pack(side="right")

        self._list_card = ctk.CTkFrame(
            body, fg_color=C["card"], corner_radius=12,
            border_width=1, border_color=C["border"],
        )
        self._list_card.pack(fill="x", pady=(0, 6))
        self._list_inner = ctk.CTkFrame(self._list_card, fg_color="transparent")
        self._list_inner.pack(fill="x", padx=8, pady=8)
        ctk.CTkLabel(
            self._list_inner, text="No files or folders added yet",
            font=ctk.CTkFont("Segoe UI", 11), text_color=C["faint"],
        ).pack(padx=8, pady=8)
        self._count_lbl = ctk.CTkLabel(
            body, text="", font=ctk.CTkFont("Segoe UI", 11, "bold"),
            text_color=C["muted"], anchor="w",
        )
        self._count_lbl.pack(fill="x", pady=(0, 8))

        self._sec(body, "Options")
        opt = ctk.CTkFrame(
            body, fg_color=C["card"], corner_radius=12,
            border_width=1, border_color=C["border"],
        )
        opt.pack(fill="x", pady=(0, 10))
        self._sub_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            opt, text="Include PDFs in subfolders",
            variable=self._sub_var,
            font=ctk.CTkFont("Segoe UI", 12),
            text_color=C["text"], fg_color=C["accent"],
            hover_color=TINT["bdr"], border_color=C["border"],
            command=self._refresh_count,
        ).pack(anchor="w", padx=16, pady=(12, 4))
        ctk.CTkLabel(
            opt,
            text="Detects each notice by REF: on the first page (page count can vary). "
                 "Reads Loan Account No. from the SCHEDULE-1 table and saves as <loan_no>.pdf.",
            font=ctk.CTkFont("Segoe UI", 11), text_color=C["muted"],
            wraplength=680, justify="left",
        ).pack(anchor="w", padx=16, pady=(0, 12))

        self._sec(body, "Log")
        self._log = ctk.CTkTextbox(
            body, height=200, font=ctk.CTkFont("Courier New", 11),
            fg_color=C["card"], border_color=C["border"],
            border_width=1, text_color=C["muted"], state="disabled",
        )
        self._log.pack(fill="x", pady=(0, 12))

    def _sec(self, p, t):
        ctk.CTkLabel(
            p, text=t, font=ctk.CTkFont("Segoe UI", 12, "bold"),
            text_color=C["text"], anchor="w",
        ).pack(fill="x", pady=(10, 2))

    def _write(self, msg):
        self._log.configure(state="normal")
        self._log.insert("end", msg + "\n")
        self._log.see("end")
        self._log.configure(state="disabled")

    def _add_files(self):
        paths = filedialog.askopenfilenames(
            title="Select PDF file(s)",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if not paths:
            return
        for p in paths:
            self._items.append(("file", p))
        self._refresh_list()

    def _add_folder(self):
        path = filedialog.askdirectory(title="Select folder of PDFs")
        if not path:
            return
        self._items.append(("folder", path))
        self._refresh_list()

    def _clear(self):
        self._items.clear()
        self._refresh_list()

    def _remove_item(self, idx):
        if 0 <= idx < len(self._items):
            self._items.pop(idx)
            self._refresh_list()

    def _refresh_list(self):
        for w in self._list_inner.winfo_children():
            w.destroy()
        if not self._items:
            ctk.CTkLabel(
                self._list_inner, text="No files or folders added yet",
                font=ctk.CTkFont("Segoe UI", 11), text_color=C["faint"],
            ).pack(padx=8, pady=8)
            self._refresh_count()
            return
        for i, (kind, path) in enumerate(self._items):
            row = ctk.CTkFrame(self._list_inner, fg_color="transparent")
            row.pack(fill="x", pady=2)
            icon = "📄" if kind == "file" else "📁"
            ctk.CTkLabel(
                row, text=f"{icon}  {os.path.basename(path)}",
                font=ctk.CTkFont("Segoe UI", 11), text_color=C["text"],
                anchor="w",
            ).pack(side="left", fill="x", expand=True, padx=6)
            ctk.CTkButton(
                row, text="✕", width=32, height=28,
                fg_color="transparent", hover_color=C["hover"],
                text_color=C["muted"],
                command=lambda idx=i: self._remove_item(idx),
            ).pack(side="right")
        self._refresh_count()

    def _refresh_count(self):
        pdfs = collect_pdfs(self._items, include_subfolders=self._sub_var.get())
        n = len(pdfs)
        self._count_lbl.configure(text=f"{n} PDF{'s' if n != 1 else ''} ready")

    def _start(self):
        pdfs = collect_pdfs(self._items, include_subfolders=self._sub_var.get())
        if not pdfs:
            messagebox.showwarning("Missing", "Add a PDF file or a folder of PDFs.")
            return
        self._run_btn.configure(state="disabled", text="Splitting…")
        self._prog.set(0)
        self._log.configure(state="normal")
        self._log.delete("1.0", "end")
        self._log.configure(state="disabled")
        threading.Thread(target=self._run, args=(pdfs,), daemon=True).start()

    def _run(self, pdfs):
        out_dir = get_output_dir()

        def log(m):
            self.after(0, lambda x=m: self._write(x))

        try:
            log(f"Files  → {len(pdfs)}")
            log(f"Output → {out_dir}\n")
            total_ok = total_fail = total_notices = 0
            n = len(pdfs)
            for i, pdf_path in enumerate(pdfs, 1):
                name = os.path.basename(pdf_path)
                log(f"\n[{i}/{n}] {name}")
                file_out = out_dir if n == 1 else os.path.join(
                    out_dir, os.path.splitext(name)[0],
                )
                os.makedirs(file_out, exist_ok=True)
                try:
                    stats = split_pdf_by_loan(pdf_path, file_out, log)
                    total_ok += stats["ok"]
                    total_fail += stats["fail"]
                    total_notices += stats["notices"]
                except Exception as e:
                    total_fail += 1
                    log(f"  Error: {e}")
                self.after(0, lambda v=i / n: self._prog.set(v))

            log("\n========== SUMMARY ==========")
            log(f"Source PDFs : {len(pdfs)}")
            log(f"Notices     : {total_notices}")
            log(f"Saved       : {total_ok}")
            log(f"Failed      : {total_fail}")
            log(f"Folder      : {out_dir}")

            self.after(0, lambda: self._prog.set(1))
            self.after(0, lambda: self._stat.configure(
                text=f"Done — {total_ok} notice PDF(s) from {total_notices} notices.",
                text_color=C["green"],
            ))
            self.after(0, lambda: subprocess.Popen(["explorer", out_dir]))
            self.after(0, lambda: messagebox.showinfo(
                "Complete",
                f"Notices: {total_notices}\nSaved: {total_ok}\nFailed: {total_fail}\n\n{out_dir}",
            ))
        except Exception as e:
            log(f"\nError: {e}")
            self.after(0, lambda: self._stat.configure(text=str(e), text_color=C["red"]))
            self.after(0, lambda err=str(e): messagebox.showerror("Error", err))
        finally:
            self.after(0, lambda: self._run_btn.configure(
                state="normal", text="▶  Split by Loan No.",
            ))


if __name__ == "__main__":
    App().mainloop()
