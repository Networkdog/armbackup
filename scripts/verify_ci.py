"""Local pre-commit / pre-push CI gate matching .github/workflows/appservice.yml."""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _resolve_node() -> str:
    found = shutil.which("node")
    if not found:
        raise RuntimeError("Node.js ('node') is required for UI tests (node --test tests/*.test.mjs).")
    return found


def _staged_files() -> list[str]:
    res = subprocess.run(
        ["git", "--no-pager", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return []
    return [line.strip().replace("\\", "/") for line in res.stdout.splitlines() if line.strip()]


def _targeted_pytest_files(staged: list[str]) -> list[str]:
    all_tests = {p.name: f"tests/{p.name}" for p in (ROOT / "tests").glob("test_*.py")}
    chosen: set[str] = set()
    for rel in staged:
        if rel.startswith("tests/test_") and rel.endswith(".py") and Path(rel).name in all_tests:
            chosen.add(all_tests[Path(rel).name])
        elif rel == "tests/conftest.py":
            if "test_config.py" in all_tests:
                chosen.add(all_tests["test_config.py"])
        elif rel == "scripts/deploy-customer.ps1" and "test_deploy_customer_script.py" in all_tests:
            chosen.add(all_tests["test_deploy_customer_script.py"])
        elif rel == "scripts/package_appservice.py" and "test_hosted_package.py" in all_tests:
            chosen.add(all_tests["test_hosted_package.py"])
        elif rel.startswith("src/armbackup/") and rel.endswith(".py"):
            stem = Path(rel).stem
            for test_name, test_rel in all_tests.items():
                if test_name == "test_deploy_customer_script.py":
                    continue
                if stem in test_name:
                    chosen.add(test_rel)
            if stem in {"bundle_console", "resource_bundles", "azure_semantics", "resource_profiles"}:
                if "test_resource_bundles.py" in all_tests:
                    chosen.add(all_tests["test_resource_bundles.py"])
            if stem in {"foundry_agent", "agent_harness", "plan_store", "learn_mcp", "procedure_store", "feedback_store", "resource_profiles"} and "test_foundry_agent_and_resources.py" in all_tests:
                chosen.add(all_tests["test_foundry_agent_and_resources.py"])
            if stem in {"pack_format", "catalog", "storage_manager"}:
                if "test_storage_pack_and_manager.py" in all_tests:
                    chosen.add(all_tests["test_storage_pack_and_manager.py"])
    return sorted(chosen)


def _run_step(label: str, cmd: list[str]) -> int:
    started = time.monotonic()
    print(f"==> {label}", flush=True)
    res = subprocess.run(cmd, cwd=ROOT, check=False)
    elapsed = time.monotonic() - started
    status = "OK" if res.returncode == 0 else f"FAILED (exit {res.returncode})"
    print(f"    {status} ({elapsed:.1f}s)", flush=True)
    return res.returncode


def install_hooks() -> int:
    hooks_dir = ROOT / ".githooks"
    if not hooks_dir.is_dir():
        print(f"Missing hooks directory: {hooks_dir}", file=sys.stderr)
        return 1
    for hook in sorted(hooks_dir.iterdir()):
        if hook.is_file():
            raw = hook.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            hook.write_bytes(raw)
            if os.name != "nt":
                hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    res = subprocess.run(
        ["git", "config", "core.hooksPath", ".githooks"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        print(res.stderr.strip() or "Failed to set git config core.hooksPath", file=sys.stderr)
        return res.returncode
    print("Configured Git hooks: core.hooksPath = .githooks")
    print("  - pre-commit : ruff + mypy + node UI tests (fast check)")
    print("  - pre-push   : full GitHub Actions suite (ruff + mypy + node UI + full pytest)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run GitHub Actions CI checks locally before commit/push.")
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Fast pre-commit mode: ruff + mypy + node UI tests only (completes in a few seconds)",
    )
    parser.add_argument(
        "--with-pytest",
        action="store_true",
        help="When used with --quick, also run targeted pytest files for staged changes",
    )
    parser.add_argument(
        "--install-hooks",
        action="store_true",
        help="Configure git core.hooksPath to .githooks for automatic pre-commit & pre-push checks",
    )
    args = parser.parse_args(argv)

    if args.install_hooks:
        return install_hooks()

    mjs_tests = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("*.test.mjs"))
    node_bin = _resolve_node()

    steps: list[tuple[str, list[str]]] = [
        ("Ruff lint (src tests scripts)", [sys.executable, "-m", "ruff", "check", "src", "tests", "scripts"]),
        ("Mypy strict type check (src)", [sys.executable, "-m", "mypy", "src"]),
        (f"Node UI tests ({len(mjs_tests)} files)", [node_bin, "--test", *mjs_tests]),
    ]

    if args.quick:
        if args.with_pytest:
            staged = _staged_files()
            targeted = _targeted_pytest_files(staged)
            if targeted:
                steps.append((f"Pytest targeted ({', '.join(targeted)})", [sys.executable, "-m", "pytest", "-q", *targeted]))
    else:
        steps.append(("Pytest full suite", [sys.executable, "-m", "pytest", "-q"]))

    total_start = time.monotonic()
    for idx, (label, cmd) in enumerate(steps, start=1):
        rc = _run_step(f"[{idx}/{len(steps)}] {label}", cmd)
        if rc != 0:
            print("\n[BLOCKED] Local CI check failed. Fix the error above before committing/pushing.", file=sys.stderr)
            return rc

    print(f"\nAll local CI checks passed in {time.monotonic() - total_start:.1f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
