"""
Tool: Smart PDF Merger
Two modes:
  1) Normal  — merge PDF files / folders (sort, reverse, bookmarks)
  2) Excel   — merge in Excel column order; cell value must match the PDF name

Also writes a merge log and a missing list when Excel rows have no PDF.
"""

from __future__ import annotations

import csv
import os
import re
import threading
import subprocess
from datetime import datetime
from pathlib import Path

import pandas as pd
import customtkinter as ctk
from tkinter import filedialog, messagebox

try:
    from pypdf import PdfReader, PdfWriter
except ImportError:
    from PyPDF2 import PdfReader, PdfWriter  # type: ignore

from window_fit import fit_to_screen, add_run_footer, add_primary_run_button

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

DESKTOP = os.path.join(os.path.expanduser("~"), "Desktop")
BASE_OUT = os.path.join(DESKTOP, "OUTPUT", "PDF_Merge_Smart")

C = {
    "bg": "#0a0a0f", "card": "#16161f", "hover": "#1e1e2e",
    "border": "#2a2a3d", "text": "#e8e8f0", "muted": "#8888aa",
    "faint": "#44445a", "accent": "#bf5af2", "green": "#30d158",
    "red": "#ff375f", "orange": "#ff9f0a",
}
TINT = {"bg": "#2a1040", "mid": "#3d1860", "bdr": "#5a2580"}

_SCI_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?[eE][+-]?\d+$")


def get_output_dir() -> str:
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    path = os.path.join(BASE_OUT, ts)
    os.makedirs(path, exist_ok=True)
    return path


def safe_filename(name: str) -> str:
    name = (name or "merged").strip()
    if name.lower().endswith(".pdf"):
        name = name[:-4]
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return (name or "merged") + ".pdf"


def clean_id(value) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    s = str(value).strip()
    if not s or s.lower() in ("nan", "none", "nat"):
        return ""
    if _SCI_RE.match(s):
        try:
            f = float(s)
            if f.is_integer() and abs(f) < 1e16:
                return str(int(f))
        except ValueError:
            pass
    if s.endswith(".0") and s[:-2].lstrip("-").isdigit():
        return s[:-2]
    if s.lower().endswith(".pdf"):
        s = s[:-4]
    return s.strip()


def list_sheets(path: str):
    xl = pd.ExcelFile(path)
    names = list(xl.sheet_names)
    xl.close()
    return names


def peek_columns(path: str, sheet) -> list[str]:
    df = pd.read_excel(path, sheet_name=sheet, nrows=0, dtype=str)
    return [str(c).strip() for c in df.columns]


def collect_pdfs_from_items(items, include_subfolders=True) -> list[str]:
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


def sort_pdfs(pdfs: list[str], how: str) -> list[str]:
    if how == "Name (A→Z)":
        return sorted(pdfs, key=lambda p: os.path.basename(p).lower())
    if how == "Name (Z→A)":
        return sorted(pdfs, key=lambda p: os.path.basename(p).lower(), reverse=True)
    if how == "Date (newest first)":
        return sorted(pdfs, key=lambda p: os.path.getmtime(p), reverse=True)
    if how == "Date (oldest first)":
        return sorted(pdfs, key=lambda p: os.path.getmtime(p))
    return list(pdfs)  # As added


def index_pdf_folder(folder: str, include_subfolders=True) -> dict[str, str]:
    """Map lowercase stem → full path (first wins). Also map full lowercase filename."""
    index: dict[str, str] = {}
    if not folder or not os.path.isdir(folder):
        return index
    paths = []
    if include_subfolders:
        for root, _, files in os.walk(folder):
            for name in files:
                if name.lower().endswith(".pdf") and not name.startswith("~$"):
                    paths.append(os.path.join(root, name))
    else:
        for name in os.listdir(folder):
            full = os.path.join(folder, name)
            if os.path.isfile(full) and name.lower().endswith(".pdf"):
                paths.append(full)
    for path in sorted(paths):
        stem = Path(path).stem.lower()
        fname = Path(path).name.lower()
        index.setdefault(stem, path)
        index.setdefault(fname, path)
    return index


def resolve_excel_pdf(key: str, index: dict[str, str], match_mode: str) -> str | None:
    """Find PDF for an Excel cell value."""
    key = clean_id(key)
    if not key:
        return None
    k = key.lower()
    k_pdf = k if k.endswith(".pdf") else f"{k}.pdf"

    if match_mode == "Exact name":
        return index.get(k) or index.get(k_pdf)

    if match_mode == "Starts with":
        for stem, path in index.items():
            if stem.endswith(".pdf"):
                continue
            if stem.startswith(k):
                return path
        return None

    # Contains (default flexible)
    if k in index:
        return index[k]
    if k_pdf in index:
        return index[k_pdf]
    for stem, path in index.items():
        if stem.endswith(".pdf"):
            continue
        if k in stem or stem in k:
            return path
    return None


def merge_pdf_list(
    pdf_paths: list[str],
    out_path: str,
    log_fn,
    progress_fn,
    bookmarks: bool = True,
) -> dict:
    if not pdf_paths:
        raise ValueError("No PDF files to merge.")

    writer = PdfWriter()
    errors = []
    used = []
    total = len(pdf_paths)

    for i, pdf in enumerate(pdf_paths, 1):
        try:
            reader = PdfReader(pdf)
            if reader.is_encrypted:
                try:
                    reader.decrypt("")
                except Exception:
                    raise RuntimeError("password protected")
            start_page = len(writer.pages)
            for page in reader.pages:
                writer.add_page(page)
            if bookmarks:
                label = Path(pdf).stem
                try:
                    writer.add_outline_item(label, start_page)
                except Exception:
                    pass
            used.append(pdf)
            log_fn(f"  + [{i}/{total}] {os.path.basename(pdf)}  ({len(reader.pages)}p)")
        except Exception as e:
            errors.append((pdf, str(e)))
            log_fn(f"  ✗ Skip {os.path.basename(pdf)}: {e}")
        progress_fn(i / total * 0.92)

    if not used:
        raise ValueError("All PDFs failed to open — nothing to merge.")

    with open(out_path, "wb") as f:
        writer.write(f)
    progress_fn(1.0)
    return {
        "merged_from": len(used),
        "skipped": len(errors),
        "pages": len(writer.pages),
        "errors": errors,
        "used": used,
    }


def build_excel_order(
    excel_path: str,
    sheet,
    column: str,
    pdf_folder: str,
    match_mode: str,
    include_subfolders: bool,
    skip_missing: bool,
    log_fn,
) -> tuple[list[str], list[dict]]:
    df = pd.read_excel(excel_path, sheet_name=sheet, dtype=str)
    df.columns = [str(c).strip() for c in df.columns]
    if column not in df.columns:
        raise ValueError(
            f"Column '{column}' not found. Available: {', '.join(df.columns)}"
        )
    index = index_pdf_folder(pdf_folder, include_subfolders=include_subfolders)
    if not index:
        raise ValueError(f"No PDFs found in folder:\n{pdf_folder}")

    log_fn(f"  Excel rows → {len(df):,}")
    log_fn(f"  PDFs indexed → {sum(1 for k in index if not k.endswith('.pdf')):,}")
    log_fn(f"  Match mode → {match_mode}")

    ordered = []
    rows_log = []
    seen_paths = set()

    for i, raw in enumerate(df[column].tolist(), 1):
        key = clean_id(raw)
        if not key:
            rows_log.append({"row": i, "key": "", "pdf": "", "status": "blank"})
            continue
        path = resolve_excel_pdf(key, index, match_mode)
        if not path:
            rows_log.append({"row": i, "key": key, "pdf": "", "status": "missing"})
            log_fn(f"  ⚠ Row {i}: no PDF for '{key}'")
            if not skip_missing:
                raise ValueError(
                    f"Missing PDF for Excel row {i}: '{key}'\n"
                    f"Checked folder: {pdf_folder}\n"
                    "Turn on 'Skip missing' to continue without it."
                )
            continue
        key_path = os.path.normcase(os.path.abspath(path))
        if key_path in seen_paths:
            rows_log.append({
                "row": i, "key": key, "pdf": os.path.basename(path),
                "status": "duplicate_skip",
            })
            log_fn(f"  · Row {i}: duplicate '{os.path.basename(path)}' — skipped")
            continue
        seen_paths.add(key_path)
        ordered.append(path)
        rows_log.append({
            "row": i, "key": key, "pdf": os.path.basename(path), "status": "ok",
        })

    if not ordered:
        raise ValueError("No matching PDFs found for the Excel column values.")
    return ordered, rows_log


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Smart PDF Merger")
        self.configure(fg_color=C["bg"])
        fit_to_screen(self, 820, 780, min_w=700, min_h=580)
        self._items: list[tuple[str, str]] = []
        self._excel = None
        self._pdf_folder = None
        self._sheets: list[str] = []
        self._cols: list[str] = []
        self._build()

    def _build(self):
        hdr = ctk.CTkFrame(self, fg_color=TINT["bg"], corner_radius=0)
        hdr.pack(fill="x")
        inn = ctk.CTkFrame(hdr, fg_color="transparent")
        inn.pack(padx=28, pady=14)
        ctk.CTkLabel(
            inn, text="📎  Smart PDF Merger",
            font=ctk.CTkFont("Segoe UI", 18, "bold"), text_color=C["text"],
        ).pack(anchor="w")
        ctk.CTkLabel(
            inn,
            text="Normal merge (files/folders)  ·  Excel column order (match name to cell)",
            font=ctk.CTkFont("Segoe UI", 11), text_color=C["muted"],
        ).pack(anchor="w")

        _, fi, self._prog, self._stat = add_run_footer(self, C, TINT)
        self._run_btn = add_primary_run_button(fi, "▶  Merge PDFs", self._start, C, TINT)

        body = ctk.CTkScrollableFrame(
            self, fg_color="transparent", scrollbar_button_color=C["border"],
        )
        body.pack(fill="both", expand=True, padx=24, pady=(12, 8))
        self._body = body

        banner = ctk.CTkFrame(
            body, fg_color=TINT["bg"], corner_radius=10,
            border_width=1, border_color=C["accent"],
        )
        banner.pack(fill="x", pady=(0, 12))
        ctk.CTkLabel(
            banner,
            text="📁  Output → Desktop\\OUTPUT\\PDF_Merge_Smart\\<timestamp>\\",
            font=ctk.CTkFont("Segoe UI", 11), text_color=C["accent"],
        ).pack(anchor="w", padx=14, pady=8)

        self._sec(body, "Mode")
        mode_fr = ctk.CTkFrame(
            body, fg_color=C["card"], corner_radius=12,
            border_width=1, border_color=C["border"],
        )
        mode_fr.pack(fill="x", pady=(0, 10))
        self._mode = ctk.StringVar(value="Normal")
        row = ctk.CTkFrame(mode_fr, fg_color="transparent")
        row.pack(fill="x", padx=14, pady=12)
        for label, val in (
            ("Normal — files / folders", "Normal"),
            ("Excel order — match column to filename", "Excel"),
        ):
            ctk.CTkRadioButton(
                row, text=label, variable=self._mode, value=val,
                font=ctk.CTkFont("Segoe UI", 12), text_color=C["text"],
                fg_color=C["accent"], hover_color=TINT["bdr"],
                command=self._on_mode,
            ).pack(side="left", padx=(0, 24))

        # Host for mode-specific panels (swap without reordering the whole form)
        self._mode_host = ctk.CTkFrame(body, fg_color="transparent")
        self._mode_host.pack(fill="x", pady=(0, 4))

        # ── Normal panel ──
        self._normal_panel = ctk.CTkFrame(self._mode_host, fg_color="transparent")
        self._sec(self._normal_panel, "Add PDFs")
        btn_row = ctk.CTkFrame(self._normal_panel, fg_color="transparent")
        btn_row.pack(fill="x", pady=(0, 6))
        ctk.CTkButton(
            btn_row, text="＋ Files…", width=100, height=34,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            fg_color=TINT["mid"], hover_color=TINT["bdr"],
            text_color=C["accent"], border_color=C["accent"], border_width=1,
            command=self._add_files,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            btn_row, text="＋ Folder…", width=100, height=34,
            font=ctk.CTkFont("Segoe UI", 12, "bold"),
            fg_color=TINT["mid"], hover_color=TINT["bdr"],
            text_color=C["accent"], border_color=C["accent"], border_width=1,
            command=self._add_folder,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            btn_row, text="Clear", width=70, height=34,
            fg_color="transparent", hover_color=C["hover"],
            text_color=C["muted"], command=self._clear_items,
        ).pack(side="right")

        self._list_card = ctk.CTkFrame(
            self._normal_panel, fg_color=C["card"], corner_radius=12,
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
            self._normal_panel, text="", font=ctk.CTkFont("Segoe UI", 11, "bold"),
            text_color=C["muted"], anchor="w",
        )
        self._count_lbl.pack(fill="x", pady=(0, 8))

        self._sec(self._normal_panel, "Sort")
        sort_fr = ctk.CTkFrame(
            self._normal_panel, fg_color=C["card"], corner_radius=12,
            border_width=1, border_color=C["border"],
        )
        sort_fr.pack(fill="x", pady=(0, 8))
        srow = ctk.CTkFrame(sort_fr, fg_color="transparent")
        srow.pack(fill="x", padx=14, pady=10)
        ctk.CTkLabel(
            srow, text="Order", font=ctk.CTkFont("Segoe UI", 11),
            text_color=C["muted"], width=80,
        ).pack(side="left")
        self._sort_var = ctk.StringVar(value="As added")
        ctk.CTkOptionMenu(
            srow, variable=self._sort_var,
            values=["As added", "Name (A→Z)", "Name (Z→A)",
                    "Date (newest first)", "Date (oldest first)"],
            height=32, fg_color=C["hover"], button_color=C["border"],
            button_hover_color=TINT["bdr"], text_color=C["text"],
            dropdown_fg_color=C["card"], dropdown_text_color=C["text"],
            width=200,
        ).pack(side="left")
        self._reverse_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            srow, text="Reverse", variable=self._reverse_var,
            font=ctk.CTkFont("Segoe UI", 12), text_color=C["text"],
            fg_color=C["accent"], hover_color=TINT["bdr"],
        ).pack(side="left", padx=(16, 0))
        self._sub_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            sort_fr, text="Include PDFs in subfolders",
            variable=self._sub_var,
            font=ctk.CTkFont("Segoe UI", 12), text_color=C["text"],
            fg_color=C["accent"], hover_color=TINT["bdr"],
            command=self._refresh_count,
        ).pack(anchor="w", padx=14, pady=(0, 12))

        # ── Excel panel ──
        self._excel_panel = ctk.CTkFrame(self._mode_host, fg_color="transparent")
        self._sec(self._excel_panel, "Excel file")
        er = ctk.CTkFrame(self._excel_panel, fg_color="transparent")
        er.pack(fill="x", pady=(0, 6))
        self._excel_lbl = ctk.CTkLabel(
            er, text="No Excel selected", font=ctk.CTkFont("Segoe UI", 12),
            text_color=C["muted"], anchor="w",
        )
        self._excel_lbl.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(
            er, text="Browse…", width=90, height=34,
            fg_color=C["card"], hover_color=C["hover"],
            border_color=C["border"], border_width=1, text_color=C["text"],
            command=self._pick_excel,
        ).pack(side="right")

        self._sec(self._excel_panel, "Sheet & column (merge order = row order)")
        ec = ctk.CTkFrame(
            self._excel_panel, fg_color=C["card"], corner_radius=12,
            border_width=1, border_color=C["border"],
        )
        ec.pack(fill="x", pady=(0, 8))
        ec.columnconfigure(1, weight=1)
        ctk.CTkLabel(
            ec, text="Sheet", font=ctk.CTkFont("Segoe UI", 11),
            text_color=C["muted"], width=100,
        ).grid(row=0, column=0, padx=14, pady=(12, 6), sticky="w")
        self._sheet_var = ctk.StringVar(value="(load Excel)")
        self._sheet_om = ctk.CTkOptionMenu(
            ec, variable=self._sheet_var, values=["(load Excel)"],
            height=32, fg_color=C["hover"], button_color=C["border"],
            button_hover_color=TINT["bdr"], text_color=C["text"],
            dropdown_fg_color=C["card"], dropdown_text_color=C["text"],
            command=self._on_sheet,
        )
        self._sheet_om.grid(row=0, column=1, padx=14, pady=(12, 6), sticky="ew")

        ctk.CTkLabel(
            ec, text="Match column", font=ctk.CTkFont("Segoe UI", 11),
            text_color=C["muted"], width=100,
        ).grid(row=1, column=0, padx=14, pady=(0, 6), sticky="w")
        self._col_var = ctk.StringVar(value="(load Excel)")
        self._col_om = ctk.CTkOptionMenu(
            ec, variable=self._col_var, values=["(load Excel)"],
            height=32, fg_color=C["hover"], button_color=C["border"],
            button_hover_color=TINT["bdr"], text_color=C["text"],
            dropdown_fg_color=C["card"], dropdown_text_color=C["text"],
        )
        self._col_om.grid(row=1, column=1, padx=14, pady=(0, 6), sticky="ew")

        ctk.CTkLabel(
            ec, text="Match mode", font=ctk.CTkFont("Segoe UI", 11),
            text_color=C["muted"], width=100,
        ).grid(row=2, column=0, padx=14, pady=(0, 12), sticky="w")
        self._match_var = ctk.StringVar(value="Exact name")
        ctk.CTkOptionMenu(
            ec, variable=self._match_var,
            values=["Exact name", "Contains", "Starts with"],
            height=32, fg_color=C["hover"], button_color=C["border"],
            button_hover_color=TINT["bdr"], text_color=C["text"],
            dropdown_fg_color=C["card"], dropdown_text_color=C["text"],
            width=160,
        ).grid(row=2, column=1, padx=14, pady=(0, 12), sticky="w")

        self._sec(self._excel_panel, "PDF folder (files named like the column values)")
        fr = ctk.CTkFrame(self._excel_panel, fg_color="transparent")
        fr.pack(fill="x", pady=(0, 6))
        self._folder_lbl = ctk.CTkLabel(
            fr, text="No folder selected", font=ctk.CTkFont("Segoe UI", 12),
            text_color=C["muted"], anchor="w",
        )
        self._folder_lbl.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(
            fr, text="Browse…", width=90, height=34,
            fg_color=C["card"], hover_color=C["hover"],
            border_color=C["border"], border_width=1, text_color=C["text"],
            command=self._pick_folder,
        ).pack(side="right")

        ex_opt = ctk.CTkFrame(
            self._excel_panel, fg_color=C["card"], corner_radius=12,
            border_width=1, border_color=C["border"],
        )
        ex_opt.pack(fill="x", pady=(0, 8))
        self._excel_sub_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            ex_opt, text="Search PDFs in subfolders",
            variable=self._excel_sub_var,
            font=ctk.CTkFont("Segoe UI", 12), text_color=C["text"],
            fg_color=C["accent"], hover_color=TINT["bdr"],
        ).pack(anchor="w", padx=14, pady=(12, 4))
        self._skip_missing = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            ex_opt, text="Skip missing PDFs (log them; don’t stop the merge)",
            variable=self._skip_missing,
            font=ctk.CTkFont("Segoe UI", 12), text_color=C["text"],
            fg_color=C["accent"], hover_color=TINT["bdr"],
        ).pack(anchor="w", padx=14, pady=(0, 4))
        ctk.CTkLabel(
            ex_opt,
            text="Cell value should match the PDF file name (e.g. 1123605 → 1123605.pdf). "
                 "Duplicate matches are used only once.",
            font=ctk.CTkFont("Segoe UI", 11), text_color=C["muted"],
            wraplength=700, justify="left",
        ).pack(anchor="w", padx=14, pady=(0, 12))

        # ── Shared options ──
        self._sec(body, "Output options")
        out = ctk.CTkFrame(
            body, fg_color=C["card"], corner_radius=12,
            border_width=1, border_color=C["border"],
        )
        out.pack(fill="x", pady=(0, 10))
        orow = ctk.CTkFrame(out, fg_color="transparent")
        orow.pack(fill="x", padx=14, pady=(12, 6))
        ctk.CTkLabel(
            orow, text="Filename", font=ctk.CTkFont("Segoe UI", 11),
            text_color=C["muted"], width=80,
        ).pack(side="left")
        self._name_e = ctk.CTkEntry(
            orow, height=32, fg_color=C["hover"],
            border_color=C["border"], text_color=C["text"],
        )
        self._name_e.pack(side="left", fill="x", expand=True)
        self._name_e.insert(0, "merged.pdf")

        self._bookmarks = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            out, text="Add bookmarks (one outline entry per source PDF)",
            variable=self._bookmarks,
            font=ctk.CTkFont("Segoe UI", 12), text_color=C["text"],
            fg_color=C["accent"], hover_color=TINT["bdr"],
        ).pack(anchor="w", padx=14, pady=(0, 12))

        self._sec(body, "Log")
        self._log = ctk.CTkTextbox(
            body, height=180, font=ctk.CTkFont("Courier New", 11),
            fg_color=C["card"], border_color=C["border"],
            border_width=1, text_color=C["muted"], state="disabled",
        )
        self._log.pack(fill="x", pady=(0, 12))

        self._on_mode()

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

    def _on_mode(self):
        self._normal_panel.pack_forget()
        self._excel_panel.pack_forget()
        if self._mode.get() == "Excel":
            self._excel_panel.pack(fill="x")
        else:
            self._normal_panel.pack(fill="x")

    def _add_files(self):
        paths = filedialog.askopenfilenames(
            title="Select PDF files",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if not paths:
            return
        for p in paths:
            self._items.append(("file", p))
        self._rebuild_list()

    def _add_folder(self):
        folder = filedialog.askdirectory(title="Select folder of PDFs")
        if not folder:
            return
        self._items.append(("folder", folder))
        self._rebuild_list()

    def _clear_items(self):
        self._items.clear()
        self._rebuild_list()

    def _remove_item(self, idx):
        if 0 <= idx < len(self._items):
            self._items.pop(idx)
            self._rebuild_list()

    def _rebuild_list(self):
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
        n = len(collect_pdfs_from_items(self._items, self._sub_var.get()))
        self._count_lbl.configure(text=f"{n} PDF{'s' if n != 1 else ''} ready" if n else "")

    def _pick_excel(self):
        path = filedialog.askopenfilename(
            title="Select Excel",
            filetypes=[("Excel", "*.xlsx *.xlsm *.xls"), ("All", "*.*")],
        )
        if not path:
            return
        try:
            sheets = list_sheets(path)
        except Exception as e:
            messagebox.showerror("Excel", str(e))
            return
        self._excel = path
        self._sheets = sheets
        self._excel_lbl.configure(text=os.path.basename(path), text_color=C["accent"])
        self._sheet_om.configure(values=sheets)
        self._sheet_var.set(sheets[0])
        self._load_columns(sheets[0])

    def _on_sheet(self, _=None):
        if self._excel:
            self._load_columns(self._sheet_var.get())

    def _load_columns(self, sheet):
        try:
            cols = peek_columns(self._excel, sheet)
        except Exception as e:
            messagebox.showerror("Excel", str(e))
            return
        self._cols = cols or ["(none)"]
        self._col_om.configure(values=self._cols)
        # Prefer loan / barcode-like columns
        preferred = None
        for cand in ("loan_no", "loan no", "loan_account_no", "barcode", "awb", "ref_no", "srno"):
            for c in self._cols:
                if cand.replace("_", " ") in str(c).lower().replace("_", " "):
                    preferred = c
                    break
            if preferred:
                break
        self._col_var.set(preferred or self._cols[0])

    def _pick_folder(self):
        folder = filedialog.askdirectory(title="PDF folder")
        if not folder:
            return
        self._pdf_folder = folder
        self._folder_lbl.configure(text=folder, text_color=C["accent"])

    def _start(self):
        mode = self._mode.get()
        if mode == "Normal":
            pdfs = collect_pdfs_from_items(self._items, self._sub_var.get())
            if not pdfs:
                messagebox.showwarning("Missing", "Add PDF files or folders.")
                return
        else:
            if not self._excel:
                messagebox.showwarning("Missing", "Select an Excel file.")
                return
            if not self._pdf_folder:
                messagebox.showwarning("Missing", "Select the PDF folder.")
                return
            col = self._col_var.get()
            if not col or col.startswith("("):
                messagebox.showwarning("Missing", "Select the match column.")
                return

        self._run_btn.configure(state="disabled", text="Merging…")
        self._prog.set(0)
        self._log.configure(state="normal")
        self._log.delete("1.0", "end")
        self._log.configure(state="disabled")
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        out_dir = get_output_dir()
        out_name = safe_filename(self._name_e.get())
        out_path = os.path.join(out_dir, out_name)
        bookmarks = bool(self._bookmarks.get())

        def log(m):
            self.after(0, lambda x=m: self._write(x))

        def prog(p):
            self.after(0, lambda v=p: self._prog.set(v))

        try:
            mode = self._mode.get()
            log(f"Mode   → {mode}")
            log(f"Output → {out_path}\n")

            rows_log = None
            if mode == "Normal":
                pdfs = collect_pdfs_from_items(self._items, self._sub_var.get())
                pdfs = sort_pdfs(pdfs, self._sort_var.get())
                if self._reverse_var.get():
                    pdfs = list(reversed(pdfs))
                log(f"PDFs   → {len(pdfs)}")
                log(f"Sort   → {self._sort_var.get()}"
                    + (" (reversed)" if self._reverse_var.get() else ""))
            else:
                pdfs, rows_log = build_excel_order(
                    self._excel,
                    self._sheet_var.get(),
                    self._col_var.get(),
                    self._pdf_folder,
                    self._match_var.get(),
                    self._excel_sub_var.get(),
                    self._skip_missing.get(),
                    log,
                )
                log(f"\nMatched → {len(pdfs)} PDFs in Excel order")

            log("")
            stats = merge_pdf_list(pdfs, out_path, log, prog, bookmarks=bookmarks)

            # Write logs
            log_csv = os.path.join(out_dir, "merge_log.csv")
            with open(log_csv, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if rows_log is not None:
                    w.writerow(["Row", "Key", "PDF", "Status"])
                    for r in rows_log:
                        w.writerow([r["row"], r["key"], r["pdf"], r["status"]])
                else:
                    w.writerow(["Order", "PDF", "Status"])
                    used_set = {os.path.normcase(os.path.abspath(p)) for p in stats["used"]}
                    for i, p in enumerate(pdfs, 1):
                        st = "ok" if os.path.normcase(os.path.abspath(p)) in used_set else "skipped"
                        w.writerow([i, p, st])

            missing_n = 0
            if rows_log is not None:
                missing_n = sum(1 for r in rows_log if r["status"] == "missing")
                if missing_n:
                    miss_path = os.path.join(out_dir, "missing.txt")
                    with open(miss_path, "w", encoding="utf-8") as f:
                        for r in rows_log:
                            if r["status"] == "missing":
                                f.write(f"Row {r['row']}: {r['key']}\n")
                    log(f"Missing → {miss_path}")

            log("\n========== SUMMARY ==========")
            log(f"Merged from : {stats['merged_from']}")
            log(f"Skipped     : {stats['skipped']}")
            if missing_n:
                log(f"Excel miss  : {missing_n}")
            log(f"Pages       : {stats['pages']}")
            log(f"File        : {out_path}")

            self.after(0, lambda: self._stat.configure(
                text=f"Done — {stats['merged_from']} PDFs → {stats['pages']} pages.",
                text_color=C["green"],
            ))
            self.after(0, lambda: subprocess.Popen(["explorer", "/select,", out_path]))
            self.after(0, lambda: messagebox.showinfo(
                "Complete",
                f"Merged: {stats['merged_from']}\n"
                f"Pages: {stats['pages']}\n"
                f"Skipped: {stats['skipped']}"
                + (f"\nExcel missing: {missing_n}" if missing_n else "")
                + f"\n\n{out_path}",
            ))
        except Exception as e:
            log(f"\nError: {e}")
            self.after(0, lambda: self._stat.configure(text=str(e), text_color=C["red"]))
            self.after(0, lambda err=str(e): messagebox.showerror("Error", err))
        finally:
            self.after(0, lambda: self._run_btn.configure(
                state="normal", text="▶  Merge PDFs",
            ))


if __name__ == "__main__":
    App().mainloop()
