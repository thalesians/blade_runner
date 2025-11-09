from __future__ import annotations
import shutil, subprocess, os
from pathlib import Path
from typing import Optional

# Prefer boto3 when available, otherwise fall back to AWS CLI if configured

def upload_directory_s3(local_dir: Path, bucket: str, prefix: str = "", object_lock: bool = False) -> None:
    try:
        import boto3  # type: ignore
        s3 = boto3.client('s3')
        for path in local_dir.rglob('*'):
            if path.is_file():
                key = f"{prefix.rstrip('/')}/{path.relative_to(local_dir).as_posix()}".lstrip('/')
                extra = {}
                if object_lock:
                    extra["ObjectLockMode"] = "GOVERNANCE"
                    extra["ObjectLockRetainUntilDate"] = None  # set via bucket policy/lifecycle
                s3.upload_file(str(path), bucket, key, ExtraArgs=extra or None)
    except Exception:
        if shutil.which("aws") is None:
            raise RuntimeError("Neither boto3 nor aws CLI available for S3 upload")
        cmd = ["aws","s3","sync", str(local_dir), f"s3://{bucket}/{prefix}"]
        if object_lock:
            cmd += ["--object-lock-mode","GOVERNANCE"]
        subprocess.check_call(cmd)
