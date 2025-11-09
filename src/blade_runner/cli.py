from __future__ import annotations
import argparse, json
from pathlib import Path
from typing import Any, Dict

from .core import INIT_CONFIG, realize_variants, run_once, mkdir
from .report_html import render_html, render_pdf
from .signing import openssl_sign
from . import storage


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="blade-runner", description="Auditable experiment runner")
    sub = ap.add_subparsers(dest="cmd", required=True)

    ap_init = sub.add_parser("init-config", help="Emit an example JSON config to stdout")

    ap_run = sub.add_parser("run", help="Run with a config JSON file")
    ap_run.add_argument("--config", required=True)
    ap_run.add_argument("--out", default="./blade_runs", help="Root output directory")
    ap_run.add_argument("--html", action="store_true", help="Also render HTML report")
    ap_run.add_argument("--pdf", action="store_true", help="Also render PDF (requires weasyprint)")
    ap_run.add_argument("--sign", action="store_true", help="Sign manifest/report using OpenSSL sha256")
    ap_run.add_argument("--s3-bucket")
    ap_run.add_argument("--s3-prefix", default="")
    ap_run.add_argument("--s3-object-lock", action="store_true")

    args = ap.parse_args(argv)

    if args.cmd == "init-config":
        print(json.dumps(INIT_CONFIG, indent=2))
        return 0

    if args.cmd == "run":
        cfg = json.loads(Path(args.config).read_text(encoding='utf-8'))
        out_root = Path(args.out).resolve(); mkdir(out_root)

        # session
        import uuid, datetime
        session_id = str(uuid.uuid4())
        session_ts = datetime.datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')
        session_dir = out_root / f"session_{session_ts}_{session_id}"
        mkdir(session_dir)

        index = {"session_id": session_id, "session_timestamp": session_ts, "runs": []}
        for label, params in realize_variants(cfg):
            entry = run_once(cfg, session_dir, label, params)
            index["runs"].append(entry)

            if args.html or cfg.get("report", {}).get("html", False):
                # build a minimal context for HTML
                run_dir = Path(entry["run_dir"])  # absolute
                manifest = json.loads((run_dir/entry["manifest"]).read_text(encoding='utf-8'))
                md = run_dir / entry["report_md"]
                # fields dict for HTML summary
                fields = {f: (entry.get(f) or entry["metrics"].get(f)) for f in cfg.get("report", {}).get("fields", [])}
                html_path = run_dir / "reports" / "report.html"
                render_html(html_path, {
                    "title": cfg.get("report", {}).get("title", "Blade Runner Report"),
                    "status": entry["status"],
                    "return_code": entry["return_code"],
                    "run_id": entry["run_id"],
                    "timestamp": entry["timestamp"],
                    "fields": {k:v for k,v in fields.items() if v is not None},
                    "metrics": entry["metrics"],
                    "images": cfg.get("report", {}).get("images", []),
                })
                if args.pdf:
                    render_pdf(html_path, run_dir / "reports" / "report.pdf")

            if args.sign or cfg.get("signing", {}).get("enable", False):
                run_dir = Path(entry["run_dir"])  # absolute
                files = [run_dir/"manifest.json", run_dir/"reports"/"report.md"]
                openssl_sign(files, key_path=Path(""), out_dir=run_dir/"signatures")

        # write session index
        (session_dir / "index.json").write_text(json.dumps(index, indent=2), encoding='utf-8')

        if args.s3_bucket or cfg.get("upload", {}).get("s3", {}).get("enable", False):
            b = args.s3_bucket or cfg["upload"]["s3"]["bucket"]
            p = args.s3_prefix or cfg["upload"]["s3"].get("prefix", "")
            ol = args.s3_object_lock or cfg["upload"]["s3"].get("object_lock", False)
            storage.upload_directory_s3(session_dir, b, p, object_lock=ol)

        print(f"Session complete: {session_dir}")
        print(f"Index: {session_dir/'index.json'}")
        return 0

    return 0
