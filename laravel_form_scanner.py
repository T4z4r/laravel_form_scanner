#!/usr/bin/env python3
"""
laravel_form_scanner
Scans Laravel Blade forms → POST routes → simulates submissions
Author: T4z4r
Date: 2025-11-10
Version: 1.0.0
License: MIT
"""

import argparse
import json
import os
import re
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import List, Dict, Any, Optional

import requests
from bs4 import BeautifulSoup
from jinja2 import Template

# ----------------------------------------------------------------------
# METADATA
# ----------------------------------------------------------------------
APP_NAME = "laravel_form_scanner"
__author__ = "T4z4r"
__email__ = "t4z4r@proton.me"
__version__ = "1.0.0"
__date__ = "2025-11-10"
__description__ = "Scans Laravel forms, maps to POST routes, and simulates submissions."

# ----------------------------------------------------------------------
# CONFIG
# ----------------------------------------------------------------------
DEFAULT_URL = "http://127.0.0.1:8000"
VIEW_ROOT = "resources/views"
ROUTE_FILES = ["routes/web.php", "routes/api.php"]
REPORT_MD = f"{APP_NAME}_report.md"
REPORT_JSON = f"{APP_NAME}_report.json"
DUMMY_TEXT = "___DUMMY___"
CSRF_FIELD = "_token"

# ----------------------------------------------------------------------
# Core Scanner
# ----------------------------------------------------------------------
class LaravelScanner:
    def __init__(self, root_folder: Path, base_url: str, dummy_files: bool,
                 log_callback, progress_callback, done_callback):
        self.root = root_folder
        self.base_url = base_url.rstrip("/")
        self.dummy_files = dummy_files
        self.log = log_callback
        self.progress = progress_callback
        self.done = done_callback
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": f"{APP_NAME}/{__version__}"})

    def run(self):
        try:
            self.validate_project()
            routes = self.scan_routes()
            forms = self.scan_forms()
            matches = self.match_forms_to_routes(forms, routes)
            simulations = self.simulate_posts(matches)
            self.generate_reports(matches, simulations)
            self.done(success=True)
        except Exception as e:
            self.log(f"ERROR: {e}")
            self.done(success=False)

    def validate_project(self):
        if not (self.root / "artisan").exists():
            raise ValueError("Not a Laravel project (missing 'artisan' file)")

    # ------------------- 1. Routes -------------------
    def scan_routes(self) -> List[Dict]:
        self.log("Scanning routes...")
        routes = []
        for rel in ROUTE_FILES:
            file = self.root / rel
            if not file.exists():
                continue
            content = file.read_text(encoding="utf-8", errors="ignore")
            for line in content.splitlines():
                if "Route::post" not in line:
                    continue
                path = self.extract_route_path(line)
                name = self.extract_route_name(line)
                if path:
                    routes.append({
                        "file": str(file.relative_to(self.root)),
                        "path": path,
                        "name": name or "(anonymous)",
                        "url": self.normalize_url(path),
                    })
        self.log(f"Found {len(routes)} POST routes")
        return routes

    def extract_route_path(self, line: str) -> Optional[str]:
        m = re.search(r"Route::post\([\"']([^\"']+)[\"']", line)
        return m.group(1) if m else None

    def extract_route_name(self, line: str) -> Optional[str]:
        m = re.search(r"\-\>name\([\"']([^\"']+)[\"']\)", line)
        return m.group(1) if m else None

    # ------------------- 2. Forms -------------------
    def scan_forms(self) -> List[Dict]:
        self.log("Rendering Blade views...")
        view_dir = self.root / VIEW_ROOT
        blade_files = list(view_dir.rglob("*.blade.php"))
        self.progress(0, len(blade_files))
        forms = []

        for i, blade_file in enumerate(blade_files):
            try:
                html = self.blade_to_html(blade_file)
                soup = BeautifulSoup(html, "lxml")
                for form_tag in soup.find_all("form", method=lambda x: x and x.lower() == "post"):
                    action = form_tag.get("action", "").strip()
                    if not action:
                        continue

                    action = self.resolve_action(action)

                    inputs = []
                    for inp in form_tag.find_all(["input", "textarea", "select"]):
                        name = inp.get("name")
                        if not name:
                            continue
                        inputs.append({
                            "tag": inp.name,
                            "name": name,
                            "type": inp.get("type", "text"),
                            "required": inp.has_attr("required"),
                            "value": inp.get("value", ""),
                        })

                    forms.append({
                        "view": str(blade_file.relative_to(self.root)),
                        "action_raw": form_tag.get("action"),
                        "action_resolved": action,
                        "inputs": inputs,
                        "csrf": any(i["name"] == CSRF_FIELD for i in inputs),
                    })
            except Exception as e:
                self.log(f"[WARN] Failed to render {blade_file.name}: {e}")
            self.progress(i + 1, len(blade_files))

        self.log(f"Found {len(forms)} POST forms")
        return forms

    def blade_to_html(self, blade_path: Path) -> str:
        php_bridge = self.root / ".scanner_bridge.php"
        view_rel = blade_path.relative_to(self.root / VIEW_ROOT).as_posix()
        view_rel = view_rel.replace(".blade.php", "").replace("/", ".")

        php_bridge.write_text(f"""<?php
require __DIR__.'/vendor/autoload.php';
$app = require_once __DIR__.'/bootstrap/app.php';
$kernel = $app->make(Illuminate\\Contracts\\Console\\Kernel::class);
$kernel->bootstrap();
echo view('{view_rel}')->render();
?>""", encoding="utf-8")

        import subprocess, shlex
        cmd = f"php {php_bridge}"
        result = subprocess.run(shlex.split(cmd), capture_output=True, text=True, cwd=self.root, timeout=15)
        php_bridge.unlink(missing_ok=True)

        if result.returncode != 0:
            raise RuntimeError(f"PHP error: {result.stderr.strip()}")
        return result.stdout

    def resolve_action(self, action: str) -> str:
        if "{{" in action or "route(" in action or "url(" in action:
            try:
                tmpl = Template(action)
                class Helper:
                    @staticmethod
                    def route(name, params=None):
                        return f"__ROUTE__{name}__"
                    @staticmethod
                    def url(path):
                        return self.normalize_url(path)
                action = tmpl.render(route=Helper.route, url=Helper.url)
            except:
                pass
        return action

    # ------------------- 3. Match -------------------
    def match_forms_to_routes(self, forms: List[Dict], routes: List[Dict]) -> List[Dict]:
        self.log("Matching forms to routes...")
        matched = []
        for form in forms:
            resolved = form["action_resolved"]
            m = re.search(r"__ROUTE__([^_]+)__", resolved)
            if m:
                name = m.group(1)
                route = next((r for r in routes if r["name"] == name), None)
                if route:
                    resolved = route["url"]
            else:
                resolved = self.normalize_url(resolved)

            route = next((r for r in routes if r["url"] == resolved), None)
            matched.append({
                "form": form,
                "route": route,
                "post_url": resolved,
            })
        self.log(f"Matched {len(matched)} form→route pairs")
        return matched

    # ------------------- 4. Simulate -------------------
    def simulate_posts(self, matches: List[Dict]) -> List[Dict]:
        self.log(f"Simulating {len(matches)} POST requests...")
        self.progress(0, len(matches))
        results = []

        for i, entry in enumerate(matches):
            url = entry["post_url"]
            form = entry["form"]
            data = {}
            files = {}

            # CSRF
            if not form["csrf"]:
                try:
                    resp = self.session.get(url, timeout=10)
                    soup = BeautifulSoup(resp.text, "lxml")
                    token = soup.find("input", {"name": CSRF_FIELD})
                    data[CSRF_FIELD] = token["value"] if token and token.get("value") else "NO_CSRF"
                except:
                    data[CSRF_FIELD] = "FETCH_FAILED"
            else:
                data[CSRF_FIELD] = next((i["value"] for i in form["inputs"] if i["name"] == CSRF_FIELD), "")

            # Payload
            for inp in form["inputs"]:
                if inp["name"] == CSRF_FIELD:
                    continue
                if inp["type"] == "file" and self.dummy_files:
                    files[inp["name"]] = ("dummy.txt", b"x", "text/plain")
                else:
                    data[inp["name"]] = DUMMY_TEXT

            # POST
            try:
                resp = self.session.post(url, data=data, files=files or None, timeout=15, allow_redirects=True)
                body = resp.text[:500]
                if len(resp.text) > 500:
                    body += "\n… (truncated)"
                status = resp.status_code
            except Exception as e:
                status = None
                body = f"Exception: {e}"

            results.append({
                "url": url,
                "status": status,
                "payload": data,
                "files": bool(files),
                "body_snippet": body,
            })
            self.progress(i + 1, len(matches))

        return results

    # ------------------- 5. Reports -------------------
    def generate_reports(self, matches: List[Dict], simulations: List[Dict]):
        self.log("Generating reports...")
        md_path = self.root / REPORT_MD
        json_path = self.root / REPORT_JSON

        # Markdown
        now = datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')
        lines = [
            f"# {APP_NAME.title().replace('_', ' ')} Report",
            f"*Generated by:* **{__author__}**",
            f"*Date:* {now}",
            f"*Version:* {__version__}",
            f"*Project:* `{self.root.name}`\n"
        ]
        for i, (m, s) in enumerate(zip(matches, simulations)):
            lines.append(f"## {i+1}. POST → `{s['url']}`")
            if m["route"]:
                lines.append(f"- **Route:** `{m['route']['name']}` (`{m['route']['file']}`)")
            lines.append(f"- **View:** `{m['form']['view']}`")
            lines.append("### Fields")
            for inp in m["form"]["inputs"]:
                req = " (required)" if inp["required"] else ""
                lines.append(f"  - `{inp['name']}` **{inp['type']}**{req}")
            lines.append("### Request")
            lines.append("```json\n" + json.dumps(s["payload"], indent=2) + "\n```")
            if s["files"]:
                lines.append("- *Dummy file uploaded*")
            lines.append("### Response")
            lines.append(f"**Status:** `{s['status']}`\n```html\n{s['body_snippet']}\n```")
            lines.append("\n---\n")
        md_path.write_text("\n".join(lines), encoding="utf-8")

        # JSON
        payload = [{
            "url": s["url"],
            "route": m["route"]["name"] if m["route"] else None,
            "view": m["form"]["view"],
            "fields": [i["name"] for i in m["form"]["inputs"]],
            "status": s["status"],
            "payload": s["payload"],
            "response": s["body_snippet"],
        } for m, s in zip(matches, simulations)]
        json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

        self.log(f"Reports saved:\n  {REPORT_MD}\n  {REPORT_JSON}")

    def normalize_url(self, url: str) -> str:
        if url.startswith(("http://", "https://")):
            return url
        if url.startswith("/"):
            return f"{self.base_url}{url}"
        return f"{self.base_url}/{url.lstrip('/')}"

# ----------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------
class ScannerGUI:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title(f"{APP_NAME.replace('_', ' ').title()} v{__version__} — by {__author__}")
        self.root.geometry("840x680")
        self.root.minsize(700, 500)

        self.project_path = tk.StringVar()
        self.base_url = tk.StringVar(value=DEFAULT_URL)
        self.dummy_files = tk.BooleanVar(value=False)

        self.setup_ui()
        self.running = False

    def setup_ui(self):
        pad = {'padx': 12, 'pady': 6}

        # Header
        header = tk.Label(self.root, text=APP_NAME.replace("_", " ").title(), font=("Segoe UI", 19, "bold"), fg="#2c3e50")
        header.pack(pady=15)

        sub = tk.Label(self.root, text=f"by {__author__} — v{__version__} — {__date__}", font=("Segoe UI", 9), fg="#7f8c8d")
        sub.pack()

        # Project Folder
        frame_path = tk.Frame(self.root)
        frame_path.pack(fill=tk.X, **pad)
        tk.Label(frame_path, text="Project Folder:", width=15, anchor="w").pack(side=tk.LEFT)
        tk.Entry(frame_path, textvariable=self.project_path, width=50).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(5,0))
        tk.Button(frame_path, text="Browse", command=self.browse_folder, bg="#3498db", fg="white").pack(side=tk.RIGHT)

        # Base URL
        frame_url = tk.Frame(self.root)
        frame_url.pack(fill=tk.X, **pad)
        tk.Label(frame_url, text="Base URL:", width=15, anchor="w").pack(side=tk.LEFT)
        tk.Entry(frame_url, textvariable=self.base_url).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(5,0))

        # Options
        frame_opts = tk.Frame(self.root)
        frame_opts.pack(fill=tk.X, **pad)
        tk.Checkbutton(frame_opts, text="Send dummy file for <input type=file>", variable=self.dummy_files).pack(side=tk.LEFT)

        # Run Button
        self.btn_run = tk.Button(self.root, text="Run Scanner", bg="#27ae60", fg="white", font=("Arial", 11, "bold"), command=self.start_scan)
        self.btn_run.pack(pady=15)

        # Progress
        self.progress = ttk.Progressbar(self.root, mode='determinate')
        self.progress.pack(fill=tk.X, padx=20, pady=5)

        # Log
        log_frame = tk.Frame(self.root)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=20, pady=10)
        self.log_text = scrolledtext.ScrolledText(log_frame, height=15, state='disabled', font=("Consolas", 9), bg="#f8f9fa")
        self.log_text.pack(fill=tk.BOTH, expand=True)

        # Footer
        footer = tk.Frame(self.root)
        footer.pack(fill=tk.X, pady=12)
        self.btn_open = tk.Button(footer, text="Open Report", state='disabled', command=self.open_report, bg="#e67e22", fg="white")
        self.btn_open.pack(side=tk.RIGHT, padx=20)

    def browse_folder(self):
        folder = filedialog.askdirectory(title="Select Laravel Project Folder")
        if folder:
            self.project_path.set(folder)

    def log(self, msg: str):
        self.log_text.configure(state='normal')
        timestamp = datetime.now().astimezone().strftime("%H:%M:%S")
        self.log_text.insert(tk.END, f"[{timestamp}] {msg}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state='disabled')

    def start_scan(self):
        if self.running:
            return
        path = self.project_path.get().strip()
        if not path or not Path(path).exists():
            messagebox.showerror("Error", "Please select a valid Laravel project folder.")
            return

        self.running = True
        self.btn_run.config(text="Running...", state='disabled')
        self.btn_open.config(state='disabled')
        self.log_text.delete(1.0, tk.END)
        self.progress['value'] = 0

        thread = threading.Thread(target=self.run_scanner, daemon=True)
        thread.start()

    def run_scanner(self):
        scanner = LaravelScanner(
            root_folder=Path(self.project_path.get()),
            base_url=self.base_url.get(),
            dummy_files=self.dummy_files.get(),
            log_callback=self.log,
            progress_callback=self.update_progress,
            done_callback=self.scan_done
        )
        scanner.run()

    def update_progress(self, current: int, total: int):
        if total > 0:
            self.progress['value'] = (current / total) * 100
        self.root.update_idletasks()

    def scan_done(self, success: bool):
        self.running = False
        self.btn_run.config(text="Run Scanner", state='normal')
        if success:
            self.log("Scan completed successfully!")
            self.btn_open.config(state='normal')
        else:
            self.log("Scan failed. Check errors above.")

    def open_report(self):
        report_path = Path(self.project_path.get()) / REPORT_MD
        if report_path.exists():
            self.open_file(report_path)
        else:
            messagebox.showwarning("Not Found", f"Report not found: {REPORT_MD}")

    def open_file(self, path: Path):
        import platform, subprocess
        system = platform.system()
        try:
            if system == "Windows":
                os.startfile(path)
            elif system == "Darwin":
                subprocess.call(["open", path])
            else:
                subprocess.call(["xdg-open", path])
        except Exception as e:
            messagebox.showerror("Open Failed", f"Could not open file:\n{e}")

    def run(self):
        self.root.mainloop()

# ----------------------------------------------------------------------
# Entry Point
# ----------------------------------------------------------------------
if __name__ == "__main__":
    if len(sys.argv) > 1:
        print(f"{APP_NAME} v{__version__} by {__author__}")
        print("GUI mode only. Run without arguments to launch.")
    else:
        app = ScannerGUI()
        app.run()