#!/usr/bin/env python3
"""Daily regression on development data. Only an approved run may open the seal."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_configured_python = os.environ.get("PHOTOCHECK_PYTHON")
PY = Path(_configured_python) if _configured_python else Path(sys.executable)


def _env() -> dict:
    """Isolate imports and ignore local pytest selection overrides."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.pop("PYTEST_ADDOPTS", None)
    env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
               GRADIO_ANALYTICS_ENABLED="False", HF_HUB_OFFLINE="1")
    return env


def _run(args: list[str], cwd: Path | None = None) -> tuple[int, str]:
    proc = subprocess.run(
        [str(a) for a in args], cwd=str(cwd or ROOT), capture_output=True,
        text=True, encoding="utf-8", errors="replace", env=_env(),
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _audit_c_only() -> tuple[bool, str]:
    """审计里 A / B 的缺口不该让 C 的冒烟变红——那是催人，不是自己坏了。

    读 `--json-stdout` 的结构化结果，不再用正则去猜那一行「C 38/38」：
    正则版本一旦审计的输出格式微调（加个括号、换个空格）就会静默匹配不上，
    然后 `match` 失败走到"看退出码"分支，冒烟又变回"跟着 A/B 一起红"。
    """
    code, out = _run([PY, "audit/run.py", "--json-stdout"])
    line = next((ln for ln in reversed(out.splitlines()) if ln.strip().startswith("{")), "")
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return False, "No valid audit output"
    if code not in (0, 1):
        return False, f"Audit exit={code}"

    checks = payload.get("checks") or []
    mine = [c for c in checks if c.get("owner") == "C"]
    passed = [c for c in mine if c.get("status") == "PASS"]
    skipped = [c for c in mine if c.get("status") == "SKIP"]
    if not mine:
        return False, "审计里没有 C 名下的检查项（归属字段被改过？）"
    if len(passed) + len(skipped) != len(mine):
        bad = [
            f"{c['id']} {c['title']}"
            for c in mine
            if c.get("status") not in {"PASS", "SKIP"}
        ]
        return False, f"C 侧 {len(passed)}/{len(mine)}；未通过：{' / '.join(bad)[:150]}"
    suffix = f"，{len(skipped)} 项明确跳过" if skipped else ""
    return True, f"C 侧 {len(passed)}/{len(mine)} PASS{suffix}（A/B 缺口不计入）"


# Synthetic lock/seal fixtures still run every day.
DEV_ONLY = [
    "--ignore=dataset/tools/tests/test_lock_risk_policy_exception.py",
    "--deselect=dataset/tools/tests/test_dataset_integrity.py::LockSet",
    "--deselect=dataset/tools/tests/test_dataset_integrity.py::NearDuplicate",
    "--deselect=dataset/tools/tests/test_s6_idcard_three_state.py::S6IdCardThreeState::test_lock_014",
    "--deselect=dataset/tools/tests/test_s6_idcard_three_state.py::S6IdCardThreeState::test_csv_verdicts",
    "--deselect=eval/tests/test_eval.py::RealDataset::test_lock_perfect",
]


def steps(tmp: Path, *, sealed: bool, quick: bool):
    yield "vendor", [PY, "scripts/sync_app_vendor.py", "--check"]
    yield "environment", [PY, "tools/check_env.py"]
    if not quick:
        pytest = [PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short"]
        yield "core", [*pytest, "photocheck/tests", "photocheck/contract/tests"]
        yield "detectors", [*pytest, "photocheck/detectors/a_engine/tests",
                            "photocheck/tests_integration"]
        yield "tools", [*pytest, "contract/tests", "dataset/tools/tests", "ui/tests",
                        "eval/tests", "tools/tests", *([] if sealed else DEV_ONLY)]
        yield "app", [*pytest, "app/tests"]
        yield "web", ["node", "--test", "--test-reporter=tap", "app/tests/review.test.cjs"]
        yield "dev-eval", [PY, "eval/eval.py", "--set", "dev", "--perfect",
                           "--ci", "200", "--out", str(tmp)]
    yield "samples", [PY, "-I", "-B", "-X", "utf8", "app/selfcheck.py"]
    if sealed:
        yield "seal", [PY, "dataset/tools/seal_lock.py", "verify"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--quick", action="store_true", help="Only vendor, environment and samples")
    mode.add_argument("--approved-sealed", action="store_true",
                      help="Include lock tests, seal and C audit ONLY for approved acceptance")
    args = ap.parse_args(argv)
    if not PY.is_file():
        print("[FAIL] Set PHOTOCHECK_PYTHON to the team Python 3.11 executable.")
        return 2
    if not args.approved_sealed:
        print("[EXCLUDED] Sealed dataset tests, seal verification and C audit.")
    if args.quick:
        print("[SKIP] Regression suites and dev evaluation (--quick).")

    failed = []
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="photocheck-smoke-") as tmp:
        for name, cmd in steps(Path(tmp), sealed=args.approved_sealed, quick=args.quick):
            print(f"[RUN] {name}", flush=True)
            try:
                code, output = _run(cmd)
            except OSError:
                code, output = 2, ""
            # Never replay child log text, paths, image contents or reports.
            summary = ""
            if "pytest" in cmd:
                counts = re.findall(r"\b\d+ (?:passed|failed|deselected|skipped|xfailed|errors?)\b",
                                    output)
                summary = ", ".join(counts)
                if not any(re.fullmatch(r"[1-9]\d* passed", item) for item in counts):
                    code = code or 1
            if name == "web":
                results = re.findall(r"(?m)^# (pass|fail|skipped) (\d+)\s*$", output)
                summary = ", ".join(f"{count} {label}" for label, count in results)
                if int(dict(results).get("pass", 0)) == 0:
                    code = code or 1
            if name == "samples" and "[WARN]" in output:
                print("[WARN] Check work directory permissions with app/selfcheck.py.")
            if code:
                failed.append(name)
                command = "node" if name == "web" else "python"
                print(f"[FAIL] {name} exit={code} {summary}. Run directly: "
                      + command + " " + " ".join(str(arg) for arg in cmd[1:]
                                                if str(arg) != tmp and arg != "--out"))
            else:
                print(f"[OK] {name} {summary}".rstrip())
    if args.approved_sealed:
        ok, detail = _audit_c_only()
        print("[OK] C audit" if ok else "[FAIL] C audit")
        if ok and "明确跳过" in detail:
            print("[SKIP] Some C checks were skipped. See audit/run.py --json-stdout.")
        if not ok:
            failed.append("C audit")
    if failed:
        print("[FAIL] " + ", ".join(failed))
        return 1
    print(f"[OK] Selected checks finished in {time.monotonic() - started:.1f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
