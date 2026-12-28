import json
import re
import struct
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

GLB_MAGIC = 0x46546C67  # "glTF"
CHUNK_JSON = 0x4E4F534A  # "JSON"
CHUNK_BIN = 0x004E4942   # "BIN\0"


def normalize_token(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def match_whitelist_name(raw_name: str, whitelist: list[str]) -> str | None:
    if not raw_name:
        return None

    # 1. Skini tipicne Blender/CAD numericke sufikse (.001, .002, _001, -002 itd.)
    cleaned = re.sub(r"[.\-_]\d+$", "", raw_name.strip())
    norm_cleaned = normalize_token(cleaned)
    norm_full = normalize_token(raw_name)

    if not norm_cleaned and not norm_full:
        return None

    # 2. Prvo tacno poklapanje (bez .001/.002)
    for target in whitelist:
        norm_target = normalize_token(target)
        if norm_target and (norm_cleaned == norm_target or norm_full == norm_target):
            return target

    # 3. Najduza rec sa spiska koja se nalazi bilo gde u imenu
    best_match = None
    best_len = -1
    for target in whitelist:
        norm_target = normalize_token(target)
        if norm_target and (norm_target in norm_cleaned or norm_target in norm_full):
            if len(norm_target) > best_len:
                best_len = len(norm_target)
                best_match = target
    return best_match


def flatten_empty_nodes(data: dict, whitelist_norm: set[str], report: list[str]) -> None:
    """Opcioni korak: uklanja prazne Blender wrapper/Empty cvorove koji nisu na spisku
    i prebacuje njihovu djecu direktno kod roditelja (ili u scene.nodes)."""
    nodes = data.get("nodes")
    scenes = data.get("scenes")
    if not isinstance(nodes, list):
        return

    def is_removable_wrapper(node: dict) -> bool:
        if not isinstance(node, dict):
            return False
        name = node.get("name", "")
        if name and normalize_token(name) in whitelist_norm:
            return False
        has_payload = any(k in node for k in ("mesh", "camera", "skin", "extensions"))
        has_transform = any(k in node for k in ("matrix", "translation", "rotation", "scale"))
        has_children = isinstance(node.get("children"), list) and len(node["children"]) > 0
        return (not has_payload) and (not has_transform) and has_children

    changed = True
    passes = 0
    while changed and passes < 10:
        changed = False
        passes += 1

        for idx, node in enumerate(nodes):
            children = node.get("children")
            if not isinstance(children, list):
                continue
            new_children = []
            for c_idx in children:
                if 0 <= c_idx < len(nodes) and is_removable_wrapper(nodes[c_idx]):
                    wrapper_name = nodes[c_idx].get("name", f"node_{c_idx}")
                    new_children.extend(nodes[c_idx].get("children", []))
                    nodes[c_idx]["children"] = []
                    report.append(f"hierarchy: uklonjen prazan wrapper '{wrapper_name}'")
                    changed = True
                else:
                    new_children.append(c_idx)
            seen = set()
            node["children"] = [x for x in new_children if not (x in seen or seen.add(x))]

        if isinstance(scenes, list):
            for scene in scenes:
                s_nodes = scene.get("nodes")
                if not isinstance(s_nodes, list):
                    continue
                new_roots = []
                for r_idx in s_nodes:
                    if 0 <= r_idx < len(nodes) and is_removable_wrapper(nodes[r_idx]):
                        wrapper_name = nodes[r_idx].get("name", f"node_{r_idx}")
                        new_roots.extend(nodes[r_idx].get("children", []))
                        nodes[r_idx]["children"] = []
                        report.append(f"hierarchy(root): uklonjen prazan wrapper '{wrapper_name}'")
                        changed = True
                    else:
                        new_roots.append(r_idx)
                seen = set()
                scene["nodes"] = [x for x in new_roots if not (x in seen or seen.add(x))]


def clean_gltf_dict(
    data: dict, whitelist: list[str], report: list[str], clean_wrappers: bool = False
) -> dict:
    sections = ["nodes", "meshes", "materials", "textures", "images", "animations", "skins"]
    seen_names: list[str] = []

    for section in sections:
        items = data.get(section)
        if not isinstance(items, list):
            continue
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            old_name = item.get("name")
            if old_name:
                seen_names.append(f"{section}:{old_name}")
            matched = match_whitelist_name(old_name, whitelist)
            if matched and old_name != matched:
                item["name"] = matched
                report.append(f"{section}[{idx}]: '{old_name}' -> '{matched}'")

    if clean_wrappers:
        wl_norm = {normalize_token(x) for x in whitelist if normalize_token(x)}
        flatten_empty_nodes(data, wl_norm, report)

    nodes = data.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if isinstance(node, dict) and isinstance(node.get("children"), list):
                seen = set()
                node["children"] = [x for x in node["children"] if not (x in seen or seen.add(x))]

    if not report and seen_names:
        report.append("info: pronađena imena u fajlu -> " + ", ".join(sorted(set(seen_names))[:40]))

    return data


def process_gltf(
    src: Path, dst: Path, whitelist: list[str], report: list[str], clean_wrappers: bool
) -> None:
    data = json.loads(src.read_text(encoding="utf-8"))
    data = clean_gltf_dict(data, whitelist, report, clean_wrappers)
    dst.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def process_glb(
    src: Path, dst: Path, whitelist: list[str], report: list[str], clean_wrappers: bool
) -> None:
    raw = src.read_bytes()
    if len(raw) < 12:
        raise ValueError(f"Neispravan GLB fajl: {src}")

    magic, version, _ = struct.unpack_from("<III", raw, 0)
    if magic != GLB_MAGIC or version != 2:
        raise ValueError(f"Nepodrzan GLB header u fajlu: {src}")

    offset = 12
    json_data = None
    bin_chunk = None

    while offset + 8 <= len(raw):
        chunk_len, chunk_type = struct.unpack_from("<II", raw, offset)
        offset += 8
        chunk_bytes = raw[offset : offset + chunk_len]
        offset += chunk_len

        if chunk_type == CHUNK_JSON:
            json_data = json.loads(chunk_bytes.decode("utf-8").rstrip(" \t\r\n\x00"))
        elif chunk_type == CHUNK_BIN:
            bin_chunk = chunk_bytes

    if json_data is None:
        raise ValueError(f"GLB nema JSON chunk: {src}")

    json_data = clean_gltf_dict(json_data, whitelist, report, clean_wrappers)
    new_json_bytes = json.dumps(json_data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pad_json = (-len(new_json_bytes)) % 4
    new_json_bytes += b" " * pad_json

    out_chunks = bytearray()
    out_chunks += struct.pack("<II", len(new_json_bytes), CHUNK_JSON)
    out_chunks += new_json_bytes

    if bin_chunk is not None:
        pad_bin = (-len(bin_chunk)) % 4
        padded_bin = bin_chunk + (b"\x00" * pad_bin)
        out_chunks += struct.pack("<II", len(padded_bin), CHUNK_BIN)
        out_chunks += padded_bin

    total_length = 12 + len(out_chunks)
    header = struct.pack("<III", GLB_MAGIC, version, total_length)
    dst.write_bytes(header + out_chunks)


class FairfieldRenamerApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Fairfield Renamer (Win11)")
        self.geometry("680x560")
        self.minsize(600, 480)

        self.in_var = tk.StringVar()
        self.out_var = tk.StringVar()
        self.clean_wrappers_var = tk.BooleanVar(value=False)

        self._build_ui()

    def _build_ui(self) -> None:
        frame = ttk.Frame(self)
        frame.pack(fill="both", expand=True, padx=10, pady=10)

        ttk.Label(frame, text="Input folder (.glb / .gltf):").grid(row=0, column=0, sticky="w")
        in_row = ttk.Frame(frame)
        in_row.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        in_row.columnconfigure(0, weight=1)
        ttk.Entry(in_row, textvariable=self.in_var).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ttk.Button(in_row, text="Browse...", command=self._pick_input).grid(row=0, column=1)

        ttk.Label(frame, text="Output folder:").grid(row=2, column=0, sticky="w")
        out_row = ttk.Frame(frame)
        out_row.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        out_row.columnconfigure(0, weight=1)
        ttk.Entry(out_row, textvariable=self.out_var).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ttk.Button(out_row, text="Browse...", command=self._pick_output).grid(row=0, column=1)

        list_header = ttk.Frame(frame)
        list_header.grid(row=4, column=0, sticky="ew")
        list_header.columnconfigure(0, weight=1)
        ttk.Label(list_header, text="Spisak čistih imena (jedno po redu):").grid(row=0, column=0, sticky="w")
        ttk.Button(list_header, text="Učitaj .txt...", command=self._load_list_file).grid(row=0, column=1)

        self.list_text = scrolledtext.ScrolledText(frame, height=9, wrap="word")
        self.list_text.grid(row=5, column=0, sticky="nsew", pady=(4, 8))

        ttk.Checkbutton(
            frame,
            text="Očisti prazne Blender wrapper/Empty čvorove (poravnaj hijerarhiju)",
            variable=self.clean_wrappers_var,
        ).grid(row=6, column=0, sticky="w", pady=(0, 8))

        action_row = ttk.Frame(frame)
        action_row.grid(row=7, column=0, sticky="ew", pady=(0, 6))
        action_row.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(action_row, mode="determinate")
        self.progress.grid(row=0, column=0, sticky="ew", padx=(0, 10))
        self.run_btn = ttk.Button(action_row, text="Rename", command=self._start_rename)
        self.run_btn.grid(row=0, column=1)

        ttk.Label(frame, text="Log:").grid(row=8, column=0, sticky="w")
        self.log_text = scrolledtext.ScrolledText(frame, height=9, state="disabled", wrap="word")
        self.log_text.grid(row=9, column=0, sticky="nsew", pady=(4, 0))

        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(5, weight=1)
        frame.rowconfigure(9, weight=1)

    def _pick_input(self) -> None:
        folder = filedialog.askdirectory(title="Izaberi Input folder")
        if folder:
            self.in_var.set(folder)

    def _pick_output(self) -> None:
        folder = filedialog.askdirectory(title="Izaberi Output folder")
        if folder:
            self.out_var.set(folder)

    def _load_list_file(self) -> None:
        path = filedialog.askopenfilename(
            title="Izaberi spisak (.txt)",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if path:
            content = Path(path).read_text(encoding="utf-8", errors="ignore")
            self.list_text.delete("1.0", "end")
            self.list_text.insert("1.0", content)

    def _log(self, msg: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _start_rename(self) -> None:
        in_str = self.in_var.get().strip()
        out_str = self.out_var.get().strip()
        if not in_str:
            messagebox.showwarning("Greška", "Input folder cannot be empty.")
            return
        if not out_str:
            messagebox.showwarning("Greška", "Output folder cannot be empty.")
            return

        whitelist = [
            line.strip()
            for line in self.list_text.get("1.0", "end").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        if not whitelist:
            messagebox.showwarning("Greška", "Spisak imena ne može biti prazan.")
            return

        in_dir = Path(in_str)
        out_dir = Path(out_str)
        if not in_dir.exists():
            messagebox.showerror("Greška", "Input folder ne postoji.")
            return

        self.run_btn.configure(state="disabled")
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

        thread = threading.Thread(
            target=self._run_worker,
            args=(in_dir, out_dir, whitelist, self.clean_wrappers_var.get()),
            daemon=True,
        )
        thread.start()

    def _run_worker(
        self, in_dir: Path, out_dir: Path, whitelist: list[str], clean_wrappers: bool
    ) -> None:
        files = sorted(list(in_dir.rglob("*.gltf")) + list(in_dir.rglob("*.glb")))
        total = len(files)
        self.after(0, lambda: self.progress.configure(maximum=max(total, 1), value=0))

        if total == 0:
            self.after(0, lambda: self._log("Nema pronađenih .glb/.gltf fajlova u Input folderu."))
            self.after(0, lambda: self.run_btn.configure(state="normal"))
            return

        out_dir.mkdir(parents=True, exist_ok=True)
        log_lines: list[str] = []

        for i, src in enumerate(files, start=1):
            rel = src.relative_to(in_dir)
            dst = out_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)

            file_report: list[str] = []
            try:
                if src.suffix.lower() == ".gltf":
                    process_gltf(src, dst, whitelist, file_report, clean_wrappers)
                elif src.suffix.lower() == ".glb":
                    process_glb(src, dst, whitelist, file_report, clean_wrappers)
                renamed_count = sum(1 for r in file_report if " -> " in r)
                msg = f"[OK] {rel} ({renamed_count} izmjena)"
                log_lines.append(msg)
                log_lines.extend(f"    {r}" for r in file_report)
                self.after(0, lambda m=msg: self._log(m))
            except Exception as exc:
                msg = f"[ERR] {rel}: {exc}"
                log_lines.append(msg)
                self.after(0, lambda m=msg: self._log(m))

            self.after(0, lambda val=i: self.progress.configure(value=val))

        report_path = out_dir / "rename_report.txt"
        report_path.write_text("\n".join(log_lines), encoding="utf-8")

        def finish() -> None:
            self._log(f"\nGotovo. Izvještaj sačuvan u: {report_path}")
            self.run_btn.configure(state="normal")
            messagebox.showinfo("Done", f"Obrađeno fajlova: {total}")

        self.after(0, finish)


if __name__ == "__main__":
    app = FairfieldRenamerApp()
    app.mainloop()
