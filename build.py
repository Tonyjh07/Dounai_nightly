#!/usr/bin/env python3
"""Nightly 打包编排：清单驱动、按上游 commit sha 增量、K3 签包 / K4 签 catalog。

由 .github/workflows/nightly.yml 调用，也可在 CI 外手工跑（需 pack / sign_catalog
两个可执行文件和两把私钥）。本脚本只写产物仓里的文件，不改任何上游模块仓。

设计要点见根目录 contracts.md。模块 manifest 由 modules.json 的模板现场生成，
上游仓里没有可作为真源的 v2 manifest。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Windows runner 的 stdout 默认 cp1252，中文提示会在 print 时抛
# UnicodeEncodeError（CI 实测）。脚本自己切到 UTF-8，不依赖调用方设环境变量。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent
MODULES_FILE = ROOT / "modules.json"
STATE_FILE = ROOT / "state" / "last-built.json"
PACKAGES_DIR = ROOT / "packages"
CATALOG_FILE = ROOT / "catalog.json"
RAW_BASE = "https://raw.githubusercontent.com/Tonyjh07/Dounai_nightly/main"
CATALOG_URL = f"{RAW_BASE}/catalog.json"
EXPIRES_DAYS = 1
REFRESH_AHEAD = timedelta(hours=12)

IGNORE = [
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "*.egg-info",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "build",
    "dist",
    "target",
    "node_modules",
    ".github",
    ".vscode",
    "*.pyc",
]


def die(message: str) -> None:
    print(f"中止：{message}", file=sys.stderr)
    sys.exit(1)


def resolve_cmd(prog: str) -> str:
    """Windows 下给无扩展名的命令补 .cmd，否则 subprocess 找不到 npm/npx。

    Python 在 Windows 用 CreateProcess 直接执行，不查 PATHEXT，npm/npx 实际是
    npm.cmd/npx.cmd；只有 shell=True 才会补后缀，但那会引入命令注入面。这里只
    在 PATH 中确实存在同名 .cmd 时补，保持清单命令跨平台可读。
    """
    if os.name != "nt" or "." in prog:
        return prog
    # 直接查 .cmd：CreateProcess 不认无扩展名的 npm/npx（那是给 POSIX shell 的），
    # 先 which(prog) 会在 Git Bash 环境误命中无扩展名文件，反而漏补后缀。
    cmd_path = shutil.which(f"{prog}.cmd")
    return cmd_path if cmd_path else prog


def run(cmd: list[str], cwd: Path | None = None) -> str:
    args = [resolve_cmd(str(c)) if i == 0 else str(c) for i, c in enumerate(cmd)]
    print(f"  $ {' '.join(args)}", flush=True)
    result = subprocess.run(
        args,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        print(result.stdout[-4000:])
        print(result.stderr[-4000:], file=sys.stderr)
        die(f"命令失败（退出码 {result.returncode}）：{args[0]}")
    return result.stdout


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def catalog_needs_refresh(doc: dict, now: datetime) -> bool:
    """目录为空、时间非法或距到期不足 12 小时时续签，不重打包。"""
    raw = doc.get("expires")
    if not raw:
        return True
    try:
        expiry = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return expiry <= now + REFRESH_AHEAD


def normalize_catalog_entry(entry: dict, ctx: dict) -> dict:
    """把目录条目规范成当前契约：空字段省略，包序列与到期时间显式写入。"""
    out = dict(entry)
    for key in ("min_version", "min_launcher"):
        if out.get(key) is None:
            out.pop(key, None)
    out["package_seq"] = int(out.get("package_seq") or 1)
    out["expires"] = ctx["expires_stamp"]
    return out


def spec_fingerprint(spec: dict) -> str:
    """模板指纹：清单模板或 Dockerfile 模板变化时也能触发重打包。

    只取影响包内容的字段，避免 zip_name 这类改名误伤；Dockerfile 模板按内容
    取哈希，改一行模板就会进下一轮打包。
    """
    parts = {
        "manifest": spec["manifest"],
        "dockerfile_template": spec.get("dockerfile_template"),
    }
    template = spec.get("dockerfile_template")
    if template:
        parts["dockerfile_sha256"] = sha256_of(ROOT / template)
    blob = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def date_version(moment: datetime) -> str:
    """点分日期版本号 YYYY.M.D，恰好是三段 SemVer，按数值比较即日期递增。"""
    return f"{moment.year}.{moment.month}.{moment.day}"


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as error:
        die(f"无法解析 {path}：{error}")


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def fetch_text(url: str, timeout: int = 30) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "dounai-nightly/1"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8")


def api_json(url: str, token: str | None, timeout: int = 30) -> object:
    """调用 GitHub API，Token 仅用于提高限流额度。"""
    headers = {"User-Agent": "dounai-nightly/1", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def upstream_sha(repo: str, token: str | None) -> str:
    """取上游仓库所有分支中提交时间最新的 commit sha。

    分支列表接口不返回提交时间，逐分支取 commit 详情后按 committer 时间排序。
    时间相同则按 sha 字典序取较大者，保证结果稳定。
    """
    try:
        branches = api_json(
            f"https://api.github.com/repos/{repo}/branches?per_page=100", token
        )
    except Exception as error:  # noqa: BLE001
        die(f"读取 {repo} 的分支列表失败：{error}")
    if not isinstance(branches, list) or not branches:
        die(f"{repo} 没有可用分支")

    candidates: list[tuple[str, str, str]] = []
    for branch in branches:
        name = branch.get("name") if isinstance(branch, dict) else None
        if not name:
            continue
        encoded = urllib.parse.quote(name, safe="")
        try:
            detail = api_json(f"https://api.github.com/repos/{repo}/commits/{encoded}", token)
            when = detail["commit"]["committer"]["date"]
            sha = detail["sha"]
        except Exception as error:  # noqa: BLE001
            die(f"读取 {repo}@{name} 的最新提交失败：{error}")
        candidates.append((when, sha, name))

    if not candidates:
        die(f"{repo} 没有可解析提交的分支")
    when, sha, name = max(candidates)
    print(f"-- {repo} 取最新分支 {name}（{when}，{sha[:12]}）", flush=True)
    return sha


def checkout(repo: str, sha: str, dest: Path, token: str | None) -> None:
    """按精确 sha 浅拉取。上游仓是公开仓，clone/fetch 不注入 token，避免 URL 带凭据。

    不用 ``git clone --depth 1``：它只取默认分支 tip，而目标 sha 可能来自非默认
    分支，且分支在取 sha 与拉取之间可能前进，两种情况下目标 sha 都不落在浅克隆
    里。按 sha 直接 fetch 则与分支名、竞态无关。
    """
    clone_url = f"https://github.com/{repo}.git"
    run(["git", "init", str(dest)])
    run(["git", "remote", "add", "origin", clone_url], cwd=dest)
    run(["git", "fetch", "--depth", "1", "origin", sha], cwd=dest)
    run(["git", "checkout", sha], cwd=dest)


def build_manifest(spec: dict, version: str) -> dict:
    """从清单模板生成完整 v2 manifest。version/variant/files/signature 由本函数填入。"""
    manifest = dict(spec["manifest"])
    manifest["version"] = version
    manifest["variant"] = "nightly"
    manifest["package_seq"] = 1
    manifest["files"] = {}
    manifest["signature"] = None
    return manifest


def _force_rmtree(path: Path) -> None:
    """删目录树；Windows 上 git objects 带只读位，需清权限后重试。"""
    def onerror(func, target, _exc):
        os.chmod(target, 0o777)
        func(target)

    shutil.rmtree(path, onerror=onerror)


def scrub(stage: Path) -> None:
    """按 IGNORE 清掉不该进包的文件；编译后再调一次，清掉新生成的中间产物。

    自顶向下遍历，命中目录时从 dirnames 剔除，避免 rglob 对已删目录继续迭代
    漏删（实测 .git 会残留进包）。
    """
    for dirpath, dirnames, filenames in os.walk(stage, topdown=True):
        kept = []
        for name in dirnames:
            if any(fnmatch.fnmatch(name, p) for p in IGNORE):
                _force_rmtree(Path(dirpath) / name)
            else:
                kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            if any(fnmatch.fnmatch(name, p) for p in IGNORE):
                target = Path(dirpath) / name
                os.chmod(target, 0o777)
                target.unlink(missing_ok=True)


def build_one(
    spec: dict,
    version: str,
    sha: str,
    ctx: dict,
    work: Path,
) -> dict:
    """打一个模块包，返回 catalog 条目（未签名部分）。"""
    module_id = spec["manifest"]["module_id"]
    print(f"== {module_id}  version={version}  sha={sha[:12]}", flush=True)
    slug = module_id.split("/")[-1]
    stage = work / slug
    if stage.exists():
        shutil.rmtree(stage)
    checkout(spec["repo"], sha, stage, ctx["token"])
    scrub(stage)

    if spec["kind"] == "python":
        run([ctx["uv"], "lock"], cwd=stage)
        if not (stage / "uv.lock").is_file():
            die(f"{module_id} 的 uv lock 未产出 uv.lock")
    else:
        # shell 类：可选 build_steps 从源码编出 exe（Tauri 仓没有预编译产物），
        # 未声明时退回"上游仓根已有单文件 exe"的旧约定。
        for step in spec.get("build_steps", []):
            run(step, cwd=stage)
        exe_name = spec.get("exe_name")
        if not exe_name:
            die(f"{module_id} 是 shell 类但缺 exe_name")
        exe = stage / exe_name
        if not exe.is_file():
            die(f"{module_id} 的 exe 不在仓库根：{exe}")
        # build_steps 生成了 target/ 与 node_modules/，不清理会把编译中间产物
        # 打进 zip（实测 476 MB，其中几乎全是 rlib/dll）。
        scrub(stage)

    # 模板随包受签：写进 stage 后再由 pack 计入 files，避免上游仓没有
    # Dockerfile 时无法切容器引擎（MoodVoice 上游就没有这个文件）。
    template = spec.get("dockerfile_template")
    if template:
        target = stage / "Dockerfile"
        shutil.copy2(ROOT / template, target)
        if not target.is_file():
            die(f"{module_id} 的 Dockerfile 模板没写进包：{template}")
        declared = (spec["manifest"].get("container") or {}).get("dockerfile")
        if declared != "Dockerfile":
            die(f"{module_id} 的 container.dockerfile 与注入路径不一致：{declared}")

    save_json(stage / "manifest.json", build_manifest(spec, version))
    zip_name = spec["zip_name"].replace("{version}", version)
    zip_path = PACKAGES_DIR / zip_name
    PACKAGES_DIR.mkdir(parents=True, exist_ok=True)
    if zip_path.exists():
        zip_path.unlink()
    run(
        [
            ctx["pack"],
            "pack",
            "--dir",
            str(stage),
            "--key",
            ctx["k3_key"],
            "--out",
            str(zip_path),
            "--key-id",
            ctx["pack_key_id"],
        ]
    )
    size = zip_path.stat().st_size
    digest = sha256_of(zip_path)
    print(f"  包 {zip_name}  {size} 字节  sha256:{digest[:12]}…", flush=True)
    return normalize_catalog_entry({
        "module_id": module_id,
        "variant": "nightly",
        "version": version,
        "package_seq": 1,
        "role": spec["manifest"]["role"],
        "name": spec["manifest"]["name"],
        "publisher_fp": ctx["k3_fp"],
        "sha256": f"sha256:{digest}",
        "size": size,
        "sources": [{"source_id": ctx["source_id"], "url": f"{RAW_BASE}/packages/{zip_name}"}],
        "signature_required": True,
        "expected_signer_fp": ctx["k3_fp"],
        "min_launcher": "0.4.1" if "container" in spec["manifest"] else None,
        "revoked": [],
    }, ctx)


def prune_packages(doc: dict) -> None:
    """只保留 catalog 当前引用的包，删掉 packages/ 下的旧版本。

    在 catalog 签名并写盘后调用，保留清单以新 catalog 的 sources URL 为准。
    保留集合为空时拒绝清理，避免 catalog 异常把包全删掉。
    """
    keep = set()
    for entry in doc.get("modules", []):
        for source in entry.get("sources", []):
            url = source.get("url", "")
            if "/packages/" in url:
                keep.add(url.rsplit("/", 1)[-1])
    if not keep:
        die("catalog 没有引用任何包，拒绝清理 packages/")
    for path in sorted(PACKAGES_DIR.glob("*.zip")):
        if path.name not in keep:
            path.unlink()
            print(f"清理旧包：{path.name}", flush=True)


def sign_catalog(doc: dict, ctx: dict) -> None:
    """写未签名 catalog 并调用 sign_catalog；工具内含 source_id 预检与签后自验。"""
    unsigned = ROOT / "catalog.unsigned.json"
    save_json(unsigned, doc)
    run(
        [
            ctx["sign_catalog"],
            "sign",
            "--key",
            ctx["k4_key"],
            "--catalog",
            str(unsigned),
            "--key-id",
            ctx["catalog_key_id"],
            "--allow-source",
            ctx["source_id"],
        ]
    )
    # sign_catalog 的 sign 子命令已内嵌签后自验（用签名钥自身公钥验一遍），
    # 足以保证写出的索引验得过。这里不再单独调 verify：verify 子命令的
    # source_id 白名单来自启动器内置常量，会把 nightly 源当非法 id 拒绝。
    CATALOG_FILE.write_text(unsigned.read_text(encoding="utf-8"), encoding="utf-8")
    unsigned.unlink(missing_ok=True)


def build_catalog(entries: list[dict], sequence: int, ctx: dict) -> dict:
    return {
        "schema_version": 2,
        "sequence": sequence,
        "generated_at": ctx["generated_at"],
        "expires": ctx["expires_stamp"],
        "sources": [
            {
                "id": ctx["source_id"],
                "kind": "github",
                "base_url": RAW_BASE,
                "priority": 1,
                "enabled": True,
            }
        ],
        "modules": entries,
        "revoked": [],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", required=True, help="pack 可执行文件路径")
    parser.add_argument("--sign-catalog", required=True, help="sign_catalog 可执行文件路径")
    parser.add_argument("--k3-key", required=True, help="K3 私钥（签包）")
    parser.add_argument("--k4-key", required=True, help="K4 私钥（签 catalog）")
    parser.add_argument("--k4-pub", default="", help="K4 公钥文件（可选，供人工复验）")
    parser.add_argument("--k3-fp", required=True, help="K3 指纹（写 catalog 条目）")
    parser.add_argument("--uv", default="uv", help="uv 可执行文件")
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""), help="GitHub Token")
    parser.add_argument("--dry-run", action="store_true", help="只筛出待打包模块，不落产物")
    args = parser.parse_args()

    manifest = load_json(MODULES_FILE)
    specs = manifest.get("modules", [])
    if not specs:
        die("modules.json 没有模块")
    state = load_json(STATE_FILE)
    built: dict = state.get("modules", {})
    token = args.token or None

    ctx = {
        "pack": args.pack,
        "sign_catalog": args.sign_catalog,
        "k3_key": args.k3_key,
        "k4_key": args.k4_key,
        "k4_pub": args.k4_pub,
        "k3_fp": args.k3_fp,
        "uv": args.uv,
        "token": token,
        "source_id": manifest["catalog_source_id"],
        "pack_key_id": manifest["package_key_id"],
        "catalog_key_id": manifest["catalog_key_id"],
    }

    old_catalog = load_json(CATALOG_FILE)

    now = now_utc()
    version = date_version(now)
    ctx["generated_at"] = stamp(now)
    ctx["expires_stamp"] = stamp(now + timedelta(days=EXPIRES_DAYS))

    changed: list[tuple[dict, str, str]] = []
    for spec in specs:
        module_id = spec["manifest"]["module_id"]
        sha = upstream_sha(spec["repo"], token)
        previous = built.get(module_id) or {}
        fp = spec_fingerprint(spec)
        if previous.get("sha") == sha and previous.get("template_fp") == fp:
            print(f"-- {module_id} 无更新（{sha[:12]}），跳过", flush=True)
            continue
        # 同一天已有构建时跳过发布：日期版本号不变，重复构建会被判非更新。
        if previous.get("version") == version:
            print(f"-- {module_id} 当天已构建（{version}），跳过", flush=True)
            continue
        changed.append((spec, sha, fp))

    if not changed:
        if catalog_needs_refresh(old_catalog, now):
            entries = [normalize_catalog_entry(e, ctx) for e in old_catalog.get("modules", [])]
            entries.sort(key=lambda e: e["module_id"])
            doc = build_catalog(entries, int(old_catalog.get("sequence", 0)) + 1, ctx)
            sign_catalog(doc, ctx)
            print(f"目录续签：sequence={doc['sequence']}，expires={ctx['expires_stamp']}；包未变。")
        else:
            print("没有模块更新，catalog 保持不变。")
        # 续签与无更新两条出口都要清旧包：清理只依赖 catalog 引用集合，
        # 不依赖本轮是否重打包，否则首次启用时旧包会永远留在仓里。
        prune_packages(load_json(CATALOG_FILE))
        return
    print(f"待打包 {len(changed)} 个模块，版本 {version}", flush=True)
    if args.dry_run:
        for spec, sha, _fp in changed:
            print(f"  {spec['manifest']['module_id']}  {sha}")
        return

    with tempfile.TemporaryDirectory(prefix="dounai-nightly-") as tmp:
        work = Path(tmp)
        entries: list[dict] = []
        # 未变化的模块也要带进 catalog，否则用户会看到模块列表缺项。
        old_entries = {e["module_id"]: e for e in old_catalog.get("modules", [])}
        rebuilt_ids = set()
        for spec, sha, fp in changed:
            module_id = spec["manifest"]["module_id"]
            rebuilt_ids.add(module_id)
            entry = build_one(spec, version, sha, ctx, work)
            entries.append(entry)
            built[module_id] = {"sha": sha, "version": version, "template_fp": fp}
        for module_id, entry in old_entries.items():
            if module_id not in rebuilt_ids:
                entries.append(normalize_catalog_entry(entry, ctx))
        entries.sort(key=lambda e: e["module_id"])

        old_sequence = int(old_catalog.get("sequence", 0))
        doc = build_catalog(entries, old_sequence + 1, ctx)
        sign_catalog(doc, ctx)

    state["modules"] = built
    save_json(STATE_FILE, state)
    prune_packages(doc)
    print(f"完成：catalog sequence={doc['sequence']}，expires={ctx['expires_stamp']}")


if __name__ == "__main__":
    main()
