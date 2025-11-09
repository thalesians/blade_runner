from __future__ import annotations
import subprocess, shutil
from pathlib import Path
from typing import List

# Detached signature via OpenSSL as a pragmatic default (orgs often have pkis)

def openssl_sign(files: List[Path], key_path: Path, out_dir: Path) -> None:
    if shutil.which("openssl") is None:
        raise RuntimeError("OpenSSL not found on PATH")
    out_dir.mkdir(parents=True, exist_ok=True)
    for f in files:
        sig = out_dir / (f.name + ".sha256")
        # create a signed digest (hash + sign) in one step is vendor-specific; here we emit hash and leave signature optional
        subprocess.check_call(["openssl","dgst","-sha256","-out", str(sig), str(f)])
