#!/usr/bin/env python3
"""把整个应用打成一个「拷过去就能跑」的目录。

为什么不用 PyInstaller：本项目的依赖里有 onnxruntime / mediapipe / opencv，
它们的动态库和资源文件靠 PyInstaller 的 hook 收集，版本一换就容易漏；
而漏了的表现是「换台电脑打不开」，恰恰是最难在现场救的故障。
**直接把可用的解释器和已装好的包整目录复制**，虽然体积大一点，但可预测。

产物结构::

    PhotoCheck_App/
        启动.bat              ← 双击这个
        自检.bat              ← 跑不起来时先跑这个
        runtime/python.exe    ← 便携解释器
        runtime/Lib/...       ← 标准库 + 站点包
        runtime/exiftool/     ← 元数据独立复核工具
        app/...               ← 代码、界面、示例图
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

if __package__:
    from . import verify_package
else:
    import verify_package

ROOT = Path(__file__).resolve().parents[1]
BASE_PYTHON = Path(sys.base_prefix)
SITE = Path(sysconfig.get_paths()["purelib"])
DIST = ROOT / "dist"

# 只跟 Gradio / JAX / 构建工具有关的包，运行时用不到。
# 保留判断标准：**删掉之后 app 与引擎还能跑通**（每次构建都会实际验证）。
BLOCK = {
    # Gradio 及其 Web 栈（本项目的界面是自带的原生 HTML，不用 Gradio）
    "gradio", "gradio_client", "fastapi", "starlette", "uvicorn", "anyio", "sniffio",
    "httpx", "httpcore", "h11", "jinja2", "markupsafe", "multipart", "python_multipart",
    "orjson", "typer", "rich", "pygments", "markdown_it", "mdurl", "aiofiles",
    "websockets", "ffmpy", "groovy", "pydub", "semantic_version", "tomlkit",
    "safehttpx", "annotated_doc", "annotated_types", "pydantic", "pydantic_core",
    "shellingham", "brotli", "hf_xet", "huggingface_hub", "filelock", "fsspec",
    "click", "colorama",
    # 表格与科学计算：本项目不用 pandas；jax/scipy 是 mediapipe 的"声明依赖"，
    # 我们只走 solutions 里的 face_detection，实测不需要
    "pandas", "pandas.libs", "pytz", "jax", "jaxlib", "ml_dtypes", "opt_einsum",
    "scipy", "scipy.libs",
    # 打包工具自身
    "PyInstaller", "pyinstaller_hooks_contrib", "altgraph", "pefile",
    "pywin32_ctypes", "win32ctypes", "ordlookup",
    # 其他本项目不用的
    "pip", "pytest", "_pytest", "ruff", "opentelemetry", "opentelemetry_api", "pytesseract",
    "__pycache__",
}

KEEP_EXTRA = {"setuptools", "pkg_resources"}  # rapidocr 里可能用到 pkg_resources


def _skip(name: str) -> bool:
    head = name.split("-")[0].split(".")[0]
    if head in KEEP_EXTRA:
        return False
    if head in BLOCK:
        return True
    # dist-info 跟着包一起判断
    for blocked in BLOCK:
        if name.lower().startswith(blocked.lower() + "-"):
            return True
    return False


def copy_python(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("python.exe", "pythonw.exe", "python3.dll", "python311.dll",
                 "vcruntime140.dll", "vcruntime140_1.dll", "msvcr120.dll", "LICENSE.txt"):
        src = BASE_PYTHON / name
        if not src.is_file() and name == "msvcr120.dll":
            src = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / name
        if src.is_file():
            shutil.copy2(src, dest / name)
        elif name == "msvcr120.dll":
            raise RuntimeError("msvcr120.dll is required for the bundled pyzbar")
    # 标准库：Lib 下除 site-packages 之外的全部
    shutil.copytree(BASE_PYTHON / "Lib", dest / "Lib",
                    ignore=shutil.ignore_patterns("site-packages", "__pycache__", "test", "idlelib"))
    shutil.copytree(BASE_PYTHON / "DLLs", dest / "DLLs",
                    ignore=shutil.ignore_patterns("__pycache__"))


def copy_site(dest: Path) -> tuple[int, int]:
    dest.mkdir(parents=True, exist_ok=True)
    kept = skipped = 0
    for entry in sorted(SITE.iterdir()):
        if entry.name == "__pycache__":
            continue
        if _skip(entry.name):
            skipped += 1
            continue
        target = dest / entry.name
        if entry.is_dir():
            shutil.copytree(entry, target,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests", "test"))
        else:
            shutil.copy2(entry, target)
        kept += 1
    return kept, skipped


def write_launchers(out: Path) -> None:
    launcher = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "setlocal DisableDelayedExpansion\r\n"
        "cd /d \"%~dp0\" || exit /b 1\r\n"
        "if not exist \"runtime\\python.exe\" goto :missing_runtime\r\n"
        "if not exist \"runtime\\python311.dll\" goto :missing_runtime\r\n"
        "if not exist \"runtime\\Lib\\site-packages\" goto :missing_runtime\r\n"
        "set \"PHOTOCHECK_EXIFTOOL=%~dp0runtime\\exiftool\\exiftool.exe\"\r\n"
        "set \"PYTHONNOUSERSITE=1\"\r\n"
        "set \"PYTHONDONTWRITEBYTECODE=1\"\r\n"
        "set \"PYTHONUTF8=1\"\r\n"
        "echo Starting PhotoCheck ...\r\n"
        "runtime\\python.exe -I -B -X utf8 app\\main.py\r\n"
        "set \"PHOTOCHECK_EXIT=%ERRORLEVEL%\"\r\n"
        "if not \"%PHOTOCHECK_EXIT%\"==\"0\" (\r\n"
        "  echo.\r\n"
        "  echo Startup failed. Run Check.bat and check the FAIL lines.\r\n"
        "  pause\r\n"
        ")\r\n"
        "exit /b %PHOTOCHECK_EXIT%\r\n"
        ":missing_runtime\r\n"
        "echo [ERROR] Portable runtime is incomplete.\r\n"
        "echo Extract the whole ZIP first, then run Start.bat or the Chinese-named launcher.\r\n"
        "echo Do not run this file directly from inside the ZIP.\r\n"
        "pause\r\n"
        "exit /b 1\r\n"
    )
    for name in ("启动.bat", "Start.bat"):
        (out / name).write_text(launcher, encoding="ascii", newline="")

    checker = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "setlocal DisableDelayedExpansion\r\n"
        "cd /d \"%~dp0\" || exit /b 1\r\n"
        "if not exist \"runtime\\python.exe\" (\r\n"
        "  echo [ERROR] runtime\\python.exe is missing. Extract the whole ZIP first.\r\n"
        "  if /i not \"%~1\"==\"--no-pause\" pause\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        "set \"PHOTOCHECK_EXIFTOOL=%~dp0runtime\\exiftool\\exiftool.exe\"\r\n"
        "set \"PYTHONNOUSERSITE=1\"\r\n"
        "set \"PYTHONDONTWRITEBYTECODE=1\"\r\n"
        "set \"PYTHONUTF8=1\"\r\n"
        "runtime\\python.exe -I -B -X utf8 app\\selfcheck.py\r\n"
        "set \"PHOTOCHECK_EXIT=%ERRORLEVEL%\"\r\n"
        "if /i not \"%~1\"==\"--no-pause\" pause\r\n"
        "exit /b %PHOTOCHECK_EXIT%\r\n"
    )
    for name in ("自检.bat", "Check.bat"):
        (out / name).write_text(checker, encoding="ascii", newline="")

    (out / "README_FIRST.txt").write_text(
        "PhotoCheck portable package\r\n"
        "===========================\r\n\r\n"
        "1. Extract the ENTIRE ZIP to a writable folder.\r\n"
        "2. Double-click Start.bat (or the Chinese-named launcher).\r\n"
        "3. Keep the console window open while using the app.\r\n"
        "4. If it does not start, run Check.bat and check the FAIL lines.\r\n\r\n"
        "Do not run the launcher directly from inside the ZIP.\r\n"
        "Windows 10/11 64-bit is supported. Python does not need to be installed.\r\n",
        encoding="ascii",
        newline="",
    )


USAGE = """PhotoCheck · 照片隐私体检  v1.0
=====================================

【怎么用】
1. 解压到一个可写目录；建议使用较短的路径，例如 D:\\PhotoCheck_App
2. 双击「启动.bat」
3. 稍等 2-5 秒，浏览器会自动打开 http://127.0.0.1:7861/
4. 关闭那个黑色命令行窗口，程序就退出了

【它做什么】
找出照片里可自动检测的隐私线索，按当前计划处理，并复检导出文件。
  · 手机号（含 +86 / 0086- 各种写法）、身份证号（末位 X、校验位）
  · 带标签的姓名、地址、快递单号、微信号和 QQ 号，以及邮箱
  · 银行卡号、验证码、明确标注的密码或口令。选中后一律实心遮盖
  · 核对密码框首尾和分隔符，特别是口令与账号连在一起的地方
  · 乘客姓名、票号、出行订单号和订座编号。请同时检查重复位置和码区
  · 有标签的患者、投保人和被保险人姓名。病历号、就诊号、社保号、医保号、保单号选中后实心遮盖
  · 逐处核对同页重复姓名、编号及条码两端，诊断正文、手写签名和印章请自行检查并补框
  · 紫色虚线请切回检测图放大核对，若含二维码请手动补框后重新生成
  · 有标签的护照号、驾驶证号、学号、房间号及常见大陆车牌。票据编号、护照号、驾驶证号和学号选中后实心遮盖
  · 一维条码与码下号码请分开核对，反光和模糊可能造成漏检
  · 二维码（Wi-Fi 密码 / 名片 / 收款码 / 链接）
  · 人脸
  · 元数据（GPS、时间、设备、软件、缩略图、备注和附加标注等）
  · 复检报告按类别对照原图与副本，隐藏具体值。核验失败时请检查图片并运行自检。
  · 「还需人工查看」只记录本页查看进度，需要遮盖的地方请手动补框。
  · 「待判断」项默认保留。用画布上方的「待判断」或「保留」逐处核对。筛选不会改变勾选。
  · 检测、处理后和对比共用缩放位置。对比滑杆只控制眼前看到的范围。
  · 有坐标的复检提示可从报告定位，补框后请重新生成。请手动检查粘连的长串数字。
  · 勾选要擦的内容 → 生成脱敏副本 → 逐区域复检 + 整图重扫
  · 请按报告提示核对预览。暂停交付时只提供诊断报告，请处理提示的问题后重新生成。

【隐私说明】
· 全程在本机运行，**不联网、不上传任何图片**
· 临时文件默认保存在 work\\，目录不可写时会使用系统临时目录。请先另存成品和报告。
· 记录 24 小时后过期。启动时及运行中每小时清理过期文件，也可主动清除本次记录。
· 界面上显示的号码一律是掩码（例如 177****4805）
· `passed` 只表示本次计划区域与同管线整图复检未发现残留，不是安全承诺

【打不开怎么办】
先双击「自检.bat」，它会逐项检查：解释器 / 依赖 / 检测器 / ExifTool / 端到端检测。
[FAIL] 表示检查未通过，[WARN] 表示运行环境有变化。
· ExifTool missing → 从同一发行包重新完整解压 runtime\\exiftool
· Access denied → 关闭占用文件的程序，换到可写目录重试
· Sample cleanup failed → 关闭占用示例副本的程序后再试

常见原因：
· 解压到了 Program Files 之类没有写权限的目录 → 换到一个可写目录
· 杀毒软件拦截了 runtime\\python.exe → 核对官方发布摘要和拦截记录
· 端口被占用 → 程序会自动换端口，看命令行里打印的地址

【系统要求】
Windows 10/11 64 位 · 内存 4GB+ · 磁盘 1GB · 不需要装 Python · 不需要联网
"""


def write_docs(out: Path) -> None:
    (out / "使用说明.txt").write_text(USAGE, encoding="utf-8", newline="\r\n")
    for filename in ("README.md", "README.en.md"):
        shutil.copy2(ROOT / filename, out / filename)
    manual = ROOT / "docs" / "PhotoCheck_成品说明_2026-11-13.md"
    if manual.is_file():
        shutil.copy2(manual, out / "项目说明.md")
    docs = out / "docs"
    docs.mkdir(exist_ok=True)
    for relative in (
        "功能规格卡_v1.4.md",
        "评测协议_v1.0.md",
        "标注指南_R-01_v1.md",
        "R03导出图复检_2026-11-08.md",
        "R05发布清单与复现说明_2026-11-22.md",
        "R05发布记录_2026-11-22.md",
    ):
        source = ROOT / "docs" / relative
        if source.is_file():
            shutil.copy2(source, docs / source.name)
    for relative in ("requirements.txt", "requirements-dev.txt"):
        source = ROOT / relative
        if source.is_file():
            shutil.copy2(source, out / relative)


def _prune_build_tree(out: Path) -> None:
    """Remove tests, caches and non-runtime vendored material from the build."""

    for path in sorted(out.rglob("*"), reverse=True):
        if path.is_dir() and path.name in {"__pycache__", ".pytest_cache"}:
            shutil.rmtree(path)
        elif path.is_file() and path.suffix in {".pyc", ".pyo"}:
            path.unlink()

    app = out / "app"
    for relative in ("tests", "vendor/photocheck/tests", "vendor/photocheck/tests_integration",
                     "vendor/photocheck/scripts", "vendor/photocheck/contract/tests"):
        target = app / relative
        if target.exists():
            shutil.rmtree(target) if target.is_dir() else target.unlink()

    a_engine = app / "vendor" / "photocheck" / "detectors" / "a_engine"
    for name in ("tests", "scripts", "reports", "badcases", "samples"):
        target = a_engine / name
        if target.exists():
            shutil.rmtree(target)
    for target in (a_engine / "express_001.json", a_engine / "express_001.png"):
        target.unlink(missing_ok=True)


def _runtime_debris(out: Path) -> list[str]:
    debris: list[str] = []
    for path in out.rglob("*"):
        relative = path.relative_to(out)
        if relative.parts and relative.parts[0] == "work":
            debris.append(relative.as_posix())
        elif (
            (path.is_file() and path.suffix in {".pyc", ".pyo"})
            or "__pycache__" in relative.parts
            or ".pytest_cache" in relative.parts
        ):
            debris.append(relative.as_posix())
    return debris


def _missing_required(out: Path) -> list[str]:
    return [name for name in verify_package.REQUIRED if not (out / name).is_file()]


def _check_download(port: int, out: Path, opener) -> None:
    """Save the actual HTTP response outside work/ and match both file hashes."""
    origin = f"http://127.0.0.1:{port}"

    def fetch(route, payload=None):
        upload = isinstance(payload, bytes)
        req = urllib.request.Request(
            origin + "/api/" + route,
            data=payload if upload or payload is None else json.dumps(payload).encode(),
            headers={"Content-Type": "application/octet-stream" if upload else "application/json",
                     "Origin": origin},
        )
        with opener.open(req, timeout=120) as response:
            return response.read()

    with opener.open(origin + "/", timeout=10) as page:
        html = page.read()
    for asset in ("style.css", "app.js", "review.js", "batch.js", "manual.js"):
        route = "/static/" + asset
        with opener.open(origin + route, timeout=10) as response:
            data = response.read()
        if not data or route.encode() not in html or data != (out / "app/web" / asset).read_bytes():
            raise RuntimeError("Portable web asset missing or inconsistent: " + asset)

    sample = out / "app/samples/demo-03.jpg"
    before = verify_package.sha256(sample)
    detection = json.loads(fetch("analyze-upload", sample.read_bytes()))
    key = detection["analysis_id"]
    if fetch(detection["image_url"].removeprefix("/api/")) != sample.read_bytes():
        raise RuntimeError("Upload preview differs from the selected sample")
    selected = [d["id"] for d in detection["detections"] if d["kind"] != "meta"]
    result = json.loads(fetch("process", {
        "source_id": detection["source_id"], "analysis_id": key, "revision": 1,
        "method": "solid", "selected_ids": selected,
    }))
    copy = out.parent / "另存副本.jpg"
    request = {"analysis_id": key, "revision": 1, "export_id": result["export_id"],
               "sha256": result["export"]["sha256"], "confirmed": True}
    copy.write_bytes(fetch("download", request))
    report = json.loads(fetch(result["reports"]["json"].removeprefix("/api/")))
    if (not selected or result["disposal_state"] != "passed"
            or report["disposal_state"] != "passed" or result["export"] != report["export"]
            or report["region_state"] != "passed" or result["delivery"] != report["delivery"]
            or {r["id"] for r in detection["source_metadata"]} != {"gps", "datetime", "device", "software"}
            or result["metadata"] != report["metadata"]
            or report["metadata"] != {"source": detection["source_metadata"], "status": "verified", "output": []}
            or report["qr_probe_status"] != "completed" or report["plan_revision"] != 1
            or {"analysis_id", "output_path", "output_url", "export_id"}.intersection(report)
            or "output_path" in result or result["delivery"]["mode"] != "ready"
            or fetch(result["output_url"].removeprefix("/api/")) != copy.read_bytes()
            or before == report["export"]["sha256"]
            or verify_package.sha256(copy) != report["export"]["sha256"]
            or before != report["export"]["source_sha256"] or before != verify_package.sha256(sample)
            or not fetch(result["reports"]["txt"].removeprefix("/api/")).strip()):
        raise RuntimeError("Downloaded sample or report mismatch")
    batch = out.parent / "已确认副本.zip"
    batch.write_bytes(fetch("batch", {"items": [request]}))
    with zipfile.ZipFile(batch) as bundle:
        if bundle.namelist() != ["photo-01.jpg"] or bundle.read("photo-01.jpg") != copy.read_bytes():
            raise RuntimeError("Batch ZIP differs from the individual download")
    cleaned = json.loads(fetch("cleanup", {"analysis_id": key}))
    if not cleaned.get("cleared") or any(p.is_file() for p in (out / "work").rglob("*")):
        raise RuntimeError("Temporary upload or export remained after cleanup")


def _audit_build_tree(out: Path) -> None:
    """Exercise a fresh extraction of our own build, never a user-supplied ZIP."""
    if _runtime_debris(out) or _missing_required(out):
        raise RuntimeError("Invalid portable tree")
    python = out / "runtime" / "python.exe"
    environment = {k: v for k, v in os.environ.items()
                   if not k.startswith(("PYTHON", "PHOTOCHECK_", "VIRTUAL_ENV"))}
    system = Path(os.environ["SystemRoot"]) / "System32"
    environment["PATH"] = str(system)
    smoke = subprocess.run(
        [str(system / "cmd.exe"), "/d", "/c", "Check.bat", "--no-pause"],
        cwd=out, capture_output=True, timeout=240, env=environment,
    )
    if (smoke.returncode or b"[WARN]" in smoke.stdout or b"[FAIL]" in smoke.stdout
            or b"[OK] Built-in checks passed" not in smoke.stdout
            or b"ModuleNotFoundError" in smoke.stderr or b"_distutils_hack" in smoke.stderr):
        for component in (b"ocr detector", b"face detector", b"qr detector", b"ExifTool",
                          b"Sample", b"Metadata", b"Access denied", b"work/"):
            if any(component in line and line.startswith((b"[FAIL]", b"[WARN]"))
                   for line in smoke.stdout.splitlines()):
                raise RuntimeError("Extracted Check.bat failed: " + component.decode("ascii"))
        raise RuntimeError("Extracted Check.bat failed. Check DLLs, models and ExifTool.")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [str(python), "-I", "-B", "-X", "utf8", "app/main.py", "--no-browser", "--port", str(port)],
        cwd=out, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=environment,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for _ in range(240):
            if server.poll() is not None:
                raise RuntimeError("Portable server stopped during startup")
            try:
                with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=0.5) as response:
                    if json.load(response).get("ok") is True:
                        break
            except OSError:
                pass
            time.sleep(0.25)
        else:
            raise RuntimeError("Portable server did not become healthy")
        _check_download(port, out, opener)
    finally:
        if server.poll() is None:
            server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=15)


def _write_build_info(out: Path) -> None:
    try:
        revision = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        dirty = bool(subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=normal"],
            cwd=ROOT, capture_output=True, check=True,
        ).stdout)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("Git revision unavailable") from exc
    files = [path for path in out.rglob("*") if path.is_file()]
    payload = {
        "built_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "git_revision": revision,
        "worktree_dirty": dirty,
        "file_count_before_build_info": len(files),
        "bytes_before_build_info": sum(path.stat().st_size for path in files),
        "contract_version": "photocheck/v4",
    }
    (out / "BUILD_INFO.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _write_zip(out: Path) -> tuple[Path, Path]:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = out.parent / f"PhotoCheck_App_win64_{stamp}.zip"
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(out.rglob("*")):
            if path.is_file():
                zf.write(path, (Path("PhotoCheck_App") / path.relative_to(out)).as_posix())
    digest = verify_package.sha256(archive)
    sidecar = archive.with_suffix(".zip.sha256")
    sidecar.write_text(f"{digest}  {archive.name}\n", encoding="ascii", newline="\n")
    return archive, sidecar


def _preflight() -> None:
    for args in (["scripts/sync_app_vendor.py", "--check"],
                 ["-m", "pytest", "app/tests", "-q", "-p", "no:cacheprovider"]):
        check = subprocess.run(
            [sys.executable, "-B", *args], cwd=ROOT, capture_output=True, timeout=240,
            env={k: v for k, v in os.environ.items() if k not in {"PYTEST_ADDOPTS", "PYTHONPATH"}},
        )
        if check.returncode:
            raise RuntimeError("Build prerequisite failed: python " + " ".join(args))


def _assemble(out: Path) -> None:
    copy_python(out / "runtime")
    copy_site(out / "runtime" / "Lib" / "site-packages")
    # A local upload or debug file beside the app must never enter a build.
    tracked = subprocess.run(["git", "ls-files", "-z", "--", "app"], cwd=ROOT,
                             capture_output=True, check=True).stdout
    for relative in tracked.decode("utf-8").split("\0"):
        if not relative or "tests" in Path(relative).parts:
            continue
        target = out / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)
    shutil.copytree(ROOT / "tools/exiftool", out / "runtime/exiftool",
                    ignore=shutil.ignore_patterns("*.txt", "exiftool(-k).exe"))
    _prune_build_tree(out)
    write_launchers(out)
    write_docs(out)
    _write_build_info(out)


def build(*, verify_only: bool = False) -> Path | None:
    print("[1/4] Checking vendor and app tests...", flush=True)
    _preflight()
    DIST.mkdir(exist_ok=True)
    # Publish the directory in one rename on the same volume. Existing builds,
    # including their work/ contents, are never moved, overwritten or pruned.
    with tempfile.TemporaryDirectory(dir=DIST, prefix=".build-") as stage:
        payload = Path(stage) / "candidate"
        out = payload / "PhotoCheck_App"
        print("[2/4] Assembling portable runtime...", flush=True)
        _assemble(out)
        print("[3/4] Checking ZIP, checksum and build manifest...", flush=True)
        archive, sidecar = _write_zip(out)
        info = verify_package.verify(archive)
        if info["worktree_dirty"]:
            print("[WARN] Local changes present. Do not publish this build as the commit.")
        print("[4/4] Running extracted Check.bat and local download...", flush=True)
        extracted = Path(stage) / "解压 验收"
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(extracted)
        _audit_build_tree(extracted / out.name)
        if verify_only:
            return None
        destination = DIST / archive.stem
        if destination.exists():
            raise FileExistsError("Build name already in use")
        payload.rename(destination)
        print("ZIP:", destination.name + "/" + archive.name)
        print("SHA256:", sidecar.name)
        return destination / out.name


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build a tested PhotoCheck portable package")
    ap.add_argument("--verify-only", action="store_true", help="Test a temporary build and discard it")
    args = ap.parse_args(argv)
    try:
        build(verify_only=args.verify_only)
    except RuntimeError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print(f"[FAIL] {type(exc).__name__}. Check files, space, permissions and ZIP.", file=sys.stderr)
        return 1
    print("[OK] Portable package verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
