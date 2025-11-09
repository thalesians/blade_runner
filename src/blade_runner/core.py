from __future__ import annotations
import json, os, platform, random, re, shlex, subprocess, sys, tarfile, uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

# -------- utilities

def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def mkdir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)

def run(cmd: List[str], cwd: Optional[Path] = None, env: Optional[Mapping[str, str]] = None) -> Tuple[int,str,str]:
    p = subprocess.Popen(cmd, cwd=str(cwd) if cwd else None, env=dict(os.environ, **(env or {})),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out, err = p.communicate()
    return p.returncode, out or "", err or ""

def sha256_file(path: Path) -> str:
    h = sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1<<20), b''):
            h.update(chunk)
    return h.hexdigest()

# -------- config dataclasses
@dataclass
class RepoSpec:
    url: str
    ref: str = "main"
    dest: Optional[str] = None

@dataclass
class PatternSpec:
    name: str
    regex: str
    group: int = 1
    type: str = "str"

@dataclass
class JsonFileSpec:
    name: str
    path: str
    json_path: str

@dataclass
class TextFileSpec:
    name: str
    path: str
    regex: str
    group: int = 1
    type: str = "str"

@dataclass
class ExtractSpec:
    stdout_patterns: List[PatternSpec] = field(default_factory=list)
    stderr_patterns: List[PatternSpec] = field(default_factory=list)
    json_files: List[JsonFileSpec] = field(default_factory=list)
    text_files: List[TextFileSpec] = field(default_factory=list)

@dataclass
class CaptureSpec:
    tee: bool = True
    stdout_file: str = "stdout.log"
    stderr_file: str = "stderr.log"

@dataclass
class ReportSpec:
    title: str = "Blade Runner Report"
    fields: List[str] = field(default_factory=list)
    images: List[str] = field(default_factory=list)

@dataclass
class ArtifactSpec:
    include: List[str] = field(default_factory=lambda: ["artifacts", "logs/stdout.log", "logs/stderr.log", "reports/report.md"])
    exclude_glob: List[str] = field(default_factory=lambda: ["**/__pycache__/**"])

INIT_CONFIG = {
    "run_root": "./blade_runs",
    "git_repos": [],
    "workdir": "./",
    "command": "python -m your.module --flag value",
    "env": {},
    "capture": {"tee": True, "stdout_file": "stdout.log", "stderr_file": "stderr.log"},
    "extract": {"stdout_patterns": [], "stderr_patterns": [], "json_files": [], "text_files": []},
    "report": {"title": "Blade Runner Report", "fields": ["status","return_code"], "images": []},
    "artifacts": {"include": ["artifacts","logs/stdout.log","logs/stderr.log"], "exclude_glob": ["**/__pycache__/**"]},
    "search": {"grid": None, "random": None, "cli_template": "{command}", "env_prefix": "BR_", "max_runs": None},
    "governance": {"run_owner": "", "change_ticket": "", "purpose": "", "risk_category": "R&D", "data_inputs": [], "policies": []},
    "signing": {"enable": False, "tool": "openssl", "files": ["manifest.json", "reports/report.md"]},
    "upload": {"s3": {"enable": False, "bucket": "", "prefix": "", "object_lock": False}}
}

# -------- search space

def grid_product(grid: Mapping[str, List[Any]]) -> List[Dict[str, Any]]:
    if not grid: return [{}]
    keys = list(grid)
    combos = [{}]
    for k in keys:
        combos = [dict(base, **{k:v}) for base in combos for v in grid[k]]
    return combos

def sample_random(specs: Mapping[str, Any], n: int, seed: Optional[int]) -> List[Dict[str, Any]]:
    rnd = random.Random(seed)
    out = []
    for _ in range(n):
        d = {}
        for name, s in specs.items():
            dist = s.get("dist")
            if dist == "uniform":
                d[name] = rnd.uniform(s["low"], s["high"])
            elif dist == "loguniform":
                low, high = float(s["low"]), float(s["high"])
                u = rnd.random(); d[name] = low * (high/low)**u
            elif dist == "choice":
                d[name] = rnd.choice(list(s["choices"]))
            elif dist == "int":
                d[name] = rnd.randint(int(s["low"]), int(s["high"]))
            else:
                raise ValueError(f"Unsupported dist: {dist}")
        out.append(d)
    return out

# -------- run context
@dataclass
class RunContext:
    session_dir: Path
    run_id: str
    timestamp: str
    run_dir: Path
    sources_dir: Path
    logs_dir: Path
    artifacts_dir: Path
    reports_dir: Path

def init_run(session_dir: Path) -> RunContext:
    run_id = str(uuid.uuid4())
    ts = datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')
    run_dir = session_dir / f"run_{ts}_{run_id}"
    sources = run_dir / "sources"; logs = run_dir / "logs"; artifacts = run_dir / "artifacts"; reports = run_dir / "reports"
    for d in (run_dir, sources, logs, artifacts, reports): mkdir(d)
    return RunContext(session_dir, run_id, ts, run_dir, sources, logs, artifacts, reports)

# -------- git ops

def clone_repos(repos: List[RepoSpec], dest_root: Path, logf: Path) -> List[Dict[str, Any]]:
    results = []
    with logf.open('a', encoding='utf-8') as lf:
        for r in repos:
            name = r.dest or Path(r.url).stem.replace('.git','')
            target = dest_root / name
            cmd = ["git","clone","--depth","1","--branch", r.ref, r.url, str(target)]
            rc,out,err = run(cmd)
            lf.write(f"$ {' '.join(cmd)}
RC={rc}
{out}{err}

")
            if rc != 0: raise RuntimeError(f"Clone failed: {r.url}@{r.ref}: {err}")
            rc2,out2,_ = run(["git","rev-parse","HEAD"], cwd=target)
            results.append({"repo": name, "url": r.url, "ref": r.ref, "commit": out2.strip() if rc2==0 else "unknown"})
    return results

# -------- execution

def _tee(proc: subprocess.Popen, out_path: Path, err_path: Path, tee: bool) -> Tuple[int,str,str]:
    out_acc, err_acc = [], []
    with out_path.open('w', encoding='utf-8') as fo, err_path.open('w', encoding='utf-8') as fe:
        while True:
            rc = proc.poll()
            o = proc.stdout.readline() if proc.stdout else ''
            e = proc.stderr.readline() if proc.stderr else ''
            if o:
                fo.write(o); out_acc.append(o); 
                if tee: sys.stdout.write(o)
            if e:
                fe.write(e); err_acc.append(e);
                if tee: sys.stderr.write(e)
            if rc is not None and not o and not e:
                break
    rem_o, rem_e = proc.communicate()
    if rem_o: out_acc.append(rem_o); out_path.write_text(''.join(out_acc), encoding='utf-8')
    if rem_e: err_acc.append(rem_e); err_path.write_text(''.join(err_acc), encoding='utf-8')
    return proc.returncode or 0, ''.join(out_acc), ''.join(err_acc)

def execute(command: str, workdir: Path, env: Mapping[str,str], cap: CaptureSpec, logs_dir: Path) -> Dict[str, Any]:
    outp = logs_dir / cap.stdout_file; errp = logs_dir / cap.stderr_file
    proc = subprocess.Popen(shlex.split(command), cwd=str(workdir), env=dict(os.environ, **env),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    rc, _, _ = _tee(proc, outp, errp, cap.tee)
    return {"return_code": rc, "stdout_file": str(outp), "stderr_file": str(errp)}

# -------- extraction

def _coerce(v: str, t: str):
    return int(v) if t=="int" else float(v) if t=="float" else v

def extract_stream(file_path: Path, patterns: List[PatternSpec]) -> Dict[str, Any]:
    txt = file_path.read_text(encoding='utf-8', errors='replace') if file_path.exists() else ""
    out: Dict[str, Any] = {}
    for p in patterns:
        m = re.search(p.regex, txt, re.MULTILINE)
        if m: out[p.name] = _coerce(m.group(p.group), p.type)
    return out

def extract_json(base: Path, specs: List[JsonFileSpec]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for s in specs:
        fp = base / s.path
        if not fp.exists(): continue
        try:
            data = json.loads(fp.read_text(encoding='utf-8'))
        except Exception:
            continue
        node: Any = data
        for part in s.json_path.split('.'):
            node = node.get(part) if isinstance(node, Mapping) else None
            if node is None: break
        if node is not None: out[s.name] = node
    return out

def extract_text(base: Path, specs: List[TextFileSpec]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for s in specs:
        fp = base / s.path
        if not fp.exists(): continue
        m = re.search(s.regex, fp.read_text(encoding='utf-8', errors='replace'), re.MULTILINE)
        if m: out[s.name] = _coerce(m.group(s.group), s.type)
    return out

# -------- reporting & audit

def build_manifest(ctx, config: Dict[str, Any], repos_info: List[Dict[str, Any]]) -> Dict[str, Any]:
    env = {
        "python": sys.version,
        "platform": platform.platform(),
        "executable": sys.executable,
        "user": os.getenv('USER') or os.getenv('USERNAME'),
        "hostname": platform.node(),
        "cwd": str(Path.cwd()),
        "env_whitelist": {k: os.environ.get(k) for k in ["PATH","PYTHONPATH","VIRTUAL_ENV"]}
    }
    manifest = {
        "run_id": ctx.run_id,
        "timestamp": ctx.timestamp,
        "created_at": utcnow_iso(),
        "directories": {"run_dir": str(ctx.run_dir), "sources": str(ctx.sources_dir), "logs": str(ctx.logs_dir), "artifacts": str(ctx.artifacts_dir), "reports": str(ctx.reports_dir)},
        "config": config,
        "repos": repos_info,
        "environment": env,
        "files": {}
    }
    for path in ctx.run_dir.rglob('*'):
        if path.is_file():
            rel = str(path.relative_to(ctx.run_dir))
            try:
                h = sha256_file(path)
            except Exception:
                h = "unavailable"
            manifest["files"][rel] = {"sha256": h, "size": path.stat().st_size}
    return manifest

def write_markdown(ctx, spec: ReportSpec, status: str, rc: int, metrics: Dict[str, Any], artifacts: List[str]) -> Path:
    lines = [f"# {spec.title}", "", f"- **Status:** {status}", f"- **Return code:** {rc}", f"- **Run ID:** `{ctx.run_id}`", f"- **Timestamp (UTC):** {ctx.timestamp}", ""]
    if spec.fields:
        lines.append("## Summary Fields")
        for f in spec.fields:
            val = status if f=="status" else rc if f=="return_code" else metrics.get(f, "")
            lines.append(f"- **{f}:** {val}")
        lines.append("")
    if metrics:
        lines.append("## All Extracted Metrics")
        for k, v in sorted(metrics.items()):
            lines.append(f"- **{k}:** {v}")
        lines.append("")
    if spec.images:
        lines.append("## Figures")
        for img in spec.images:
            p = Path(img)
            lines.append(f"![{p.name}]({p.as_posix()})")
        lines.append("")
    lines.append("---
_Generated by Blade Runner. See manifest.json for audit trail._
")
    md = ctx.reports_dir / "report.md"
    md.write_text("
".join(lines), encoding='utf-8')
    return md

def tar_artifacts(ctx, include: List[str]) -> Path:
    tar = ctx.run_dir / "artifacts.tar.gz"
    with tarfile.open(tar, "w:gz") as tf:
        for inc in include:
            p = ctx.run_dir / inc
            if not p.exists(): continue
            tf.add(str(p), arcname=str(p.relative_to(ctx.run_dir)))
    return tar

# -------- orchestration entry used by CLI

def realize_variants(cfg: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    s = cfg.get("search", {})
    grid = s.get("grid")
    rnd = s.get("random")
    if grid and rnd:
        raise ValueError("Provide either search.grid or search.random, not both")
    variants = [("base", {})]
    if grid:
        variants = [(f"grid_{i}", p) for i,p in enumerate(grid_product(grid))]
    elif rnd:
        specs, n, seed = rnd.get("specs", {}), int(rnd.get("n_samples", 1)), rnd.get("seed")
        variants = [(f"rand_{i}", p) for i,p in enumerate(sample_random(specs, n, seed))]
    m = s.get("max_runs")
    if m is not None: variants = variants[:int(m)]
    return variants

def format_command(template: Optional[str], base: str, params: Dict[str, Any]) -> str:
    if template:
        vals = dict(params); vals["command"] = base
        return template.format(**vals)
    parts = [base]
    for k,v in params.items(): parts += [f"--{k.lower()}", str(v)]
    return " ".join(parts)

def run_once(cfg: Dict[str, Any], session_dir: Path, label: str, params: Dict[str, Any]) -> Dict[str, Any]:
    ctx = init_run(session_dir)
    git_log = ctx.logs_dir / "git.log"

    repos = [RepoSpec(**r) for r in cfg.get("git_repos", [])]
    repos_info = clone_repos(repos, ctx.sources_dir, git_log)

    workdir = cfg.get("workdir", "./")
    if workdir == "./" and repos:
        workdir_path = ctx.sources_dir / (repos[0].dest or Path(repos[0].url).stem.replace('.git',''))
    else:
        workdir_path = (ctx.run_dir / workdir) if not os.path.isabs(workdir) else Path(workdir)

    env = dict(cfg.get("env", {}))
    env_prefix = cfg.get("search", {}).get("env_prefix", "BR_")
    for k,v in params.items(): env[f"{env_prefix}{k}"] = str(v)

    base_cmd = cfg.get("command", "")
    cmd = format_command(cfg.get("search", {}).get("cli_template"), base_cmd, params)

    cap = CaptureSpec(**cfg.get("capture", {}))
    exec_info = execute(cmd, workdir_path, env, cap, ctx.logs_dir)

    es = ExtractSpec(
        stdout_patterns=[PatternSpec(**d) for d in cfg.get("extract", {}).get("stdout_patterns", [])],
        stderr_patterns=[PatternSpec(**d) for d in cfg.get("extract", {}).get("stderr_patterns", [])],
        json_files=[JsonFileSpec(**d) for d in cfg.get("extract", {}).get("json_files", [])],
        text_files=[TextFileSpec(**d) for d in cfg.get("extract", {}).get("text_files", [])],
    )
    metrics: Dict[str, Any] = {}
    metrics.update(extract_stream(Path(exec_info["stdout_file"]), es.stdout_patterns))
    metrics.update(extract_stream(Path(exec_info["stderr_file"]), es.stderr_patterns))
    metrics.update(extract_json(ctx.run_dir, es.json_files))
    metrics.update(extract_text(ctx.run_dir, es.text_files))

    art_spec = ArtifactSpec(**cfg.get("artifacts", {}))
    tar_path = tar_artifacts(ctx, art_spec.include)

    status = "SUCCESS" if exec_info["return_code"] == 0 else "FAILURE"
    rep_spec = ReportSpec(**cfg.get("report", {}))
    report_md = write_markdown(ctx, rep_spec, status, exec_info["return_code"], metrics, [str(tar_path.name)])

    manifest = build_manifest(ctx, cfg, repos_info)
    manifest["status"] = status; manifest["return_code"] = exec_info["return_code"]; manifest["parameters"] = params
    (ctx.run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding='utf-8')

    return {
        "label": label, "run_id": ctx.run_id, "timestamp": ctx.timestamp,
        "status": status, "return_code": exec_info["return_code"],
        "metrics": metrics, "run_dir": str(ctx.run_dir),
        "report_md": str(report_md.relative_to(ctx.run_dir)),
        "manifest": "manifest.json", "artifacts_tar": str(Path(tar_path).relative_to(ctx.run_dir))
    }

