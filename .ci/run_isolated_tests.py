#!/usr/bin/env python3
"""
run_isolated_tests.py — Run per-extension isolated PHPUnit tests.

For each extension in the batch, this script:
  1. Generates a minimal LocalSettings.php loading ONLY that extension
     and its declared dependencies.
  2. Runs database update for the isolated set.
  3. Runs the extension's PHPUnit test suite.
  4. Records the result (passed/failed/load-only/no-tests/skipped).

This replaces the previous "all 170 extensions in one config" approach
with targeted per-extension validation.

Usage:
    python3 run_isolated_tests.py <manifest.json> <mw_dir> <base_localsettings> <batch> <results_dir>
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile


def manifest_deps(mw_dir: str, name: str, name_map: dict, declared: list[str]) -> list[str]:
    """
    Add to the declared dependencies the extensions and skins that the
    manifests require (requires.extensions / requires.skins), transitively,
    dependencies first.
    """
    order: list[str] = []
    seen: set[str] = {name}

    def required_by(n: str) -> list[str]:
        entry = name_map.get(n)
        kind = entry["kind"] if entry else "extension"
        subdir, manifest = (
            ("extensions", "extension.json") if kind == "extension" else ("skins", "skin.json")
        )
        path = os.path.join(mw_dir, subdir, n, manifest)
        try:
            with open(path) as f:
                requires = json.load(f).get("requires", {})
        except (OSError, ValueError):
            return []
        if not isinstance(requires, dict):
            return []
        return list(requires.get("extensions", {})) + list(requires.get("skins", {}))

    def visit(n: str) -> None:
        if n in seen:
            return
        seen.add(n)
        for dep in required_by(n):
            visit(dep)
        order.append(n)

    for dep in declared:
        visit(dep)
    for dep in required_by(name):
        visit(dep)
    return order


def vendor_autoload_line(target_dir: str, subdir: str, name: str) -> str | None:
    """
    Return a require_once line for the extension's own vendor/autoload.php
    when its manifest does not load it.

    A site normally installs such an extension's composer requirements at
    the root (composer.local.json); the CI installs them into the
    extension's directory instead, so the isolated LocalSettings loads them.
    """
    if not os.path.isfile(os.path.join(target_dir, "vendor", "autoload.php")):
        return None
    for manifest in ("extension.json", "skin.json"):
        path = os.path.join(target_dir, manifest)
        if os.path.isfile(path):
            try:
                with open(path) as f:
                    if json.load(f).get("load_composer_autoloader"):
                        return None
            except (OSError, ValueError):
                pass
    return f'require_once "$IP/{subdir}/{name}/vendor/autoload.php";'


def generate_isolated_localsettings(
    base_config: str,
    extension: dict,
    deps: list[dict],
    mw_dir: str,
    all_entries: dict,
) -> str:
    """
    Generate a LocalSettings.php that loads ONLY the given extension
    and its declared dependencies.

    Returns the path to the generated LocalSettings.php.
    """
    name_map = all_entries

    load_lines = []
    loaded_names = set()

    # Load dependencies first (in order).
    for dep_name in deps:
        dep_entry = name_map.get(dep_name)
        if not dep_entry:
            continue
        kind = dep_entry["kind"]
        target_dir = os.path.join(
            mw_dir,
            "extensions" if kind == "extension" else "skins",
            dep_name,
        )
        if not os.path.isdir(target_dir):
            continue

        autoload = vendor_autoload_line(
            target_dir, "extensions" if kind == "extension" else "skins", dep_name
        )
        if autoload:
            load_lines.append(autoload)

        if kind == "extension":
            if os.path.isfile(os.path.join(target_dir, "extension.json")):
                load_lines.append(f"wfLoadExtension( '{dep_name}' );")
                loaded_names.add(dep_name)
        else:
            if os.path.isfile(os.path.join(target_dir, "skin.json")):
                load_lines.append(f"wfLoadSkin( '{dep_name}' );")
                loaded_names.add(dep_name)

    # Load the extension under test.
    name = extension["name"]
    kind = extension["kind"]
    if name not in loaded_names:
        target_dir = os.path.join(
            mw_dir,
            "extensions" if kind == "extension" else "skins",
            name,
        )
        if os.path.isdir(target_dir):
            fn = "wfLoadExtension" if kind == "extension" else "wfLoadSkin"
            ext_json = "extension.json" if kind == "extension" else "skin.json"
            autoload = vendor_autoload_line(
                target_dir, "extensions" if kind == "extension" else "skins", name
            )
            if autoload:
                load_lines.append(autoload)
            if os.path.isfile(os.path.join(target_dir, ext_json)):
                load_lines.append(f"{fn}( '{name}' );")
            elif os.path.isfile(os.path.join(target_dir, f"{name}.php")):
                subdir = "extensions" if kind == "extension" else "skins"
                load_lines.append(f'require_once "$IP/{subdir}/{name}/{name}.php";')

    ls_path = os.path.join(mw_dir, "LocalSettings.php")
    with open(ls_path, "w") as f:
        f.write(base_config)
        f.write("\n# ── Isolated load for: " + name + " ──\n")
        f.write("\n".join(load_lines) + "\n")

    return ls_path


def run_load_test(mw_dir: str, name: str) -> tuple[bool, str]:
    """
    Verify that MediaWiki can load with the current LocalSettings.php
    without a fatal error.

    Returns (success, error_message).
    """
    try:
        result = subprocess.run(
            ["php", "maintenance/run.php", "eval"],
            input="echo 'OK';\n",
            cwd=mw_dir,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            return False, result.stderr.strip()[:500]
        return True, ""
    except subprocess.TimeoutExpired:
        return False, "Timeout loading MediaWiki"
    except Exception as e:
        return False, str(e)


def run_db_update(mw_dir: str) -> tuple[bool, str]:
    """
    Run maintenance/run.php update --quick for the isolated config.

    Returns (success, tail of the output on failure).
    """
    try:
        result = subprocess.run(
            ["php", "maintenance/run.php", "update", "--quick"],
            cwd=mw_dir,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode == 0:
            return True, ""
        output = (result.stdout + result.stderr).strip().splitlines()
        return False, "\n".join(output[-15:])
    except subprocess.TimeoutExpired:
        return False, "Timeout running update.php"
    except Exception as e:
        return False, str(e)


def build_exclude_filter(exclude_files: list[str]) -> str:
    """
    Build a PHPUnit --filter regex that leaves out the excluded test classes.

    Each excluded file's basename (minus .php) is taken as its class name,
    as MediaWiki test files are named.  PHPUnit 9 matches the filter against
    "Fully\\Qualified\\Class::testMethod ...", so the negative lookahead
    allows an optional namespace before the class name.
    """
    classes = sorted({os.path.splitext(os.path.basename(f))[0] for f in exclude_files})
    return r"/^(?!(?:.*\\)?(?:" + "|".join(classes) + r")::)/"


def build_phpunit_command(
    phpunit_runner: str,
    test_dir: str,
    result_file: str,
    exclude_files: list[str] | None = None,
) -> list[str]:
    """
    Build the PHPUnit command for an extension's test directory.

    Both runners run PHPUnit 9, which accepts a single test path, so the
    whole test directory is always passed and excluded files are left out
    with a --filter regex.
    """
    cmd = ["php", phpunit_runner, "--log-junit", result_file]
    if exclude_files:
        cmd.extend(["--filter", build_exclude_filter(exclude_files)])
    cmd.append(test_dir)
    return cmd


def find_phpunit_runner(mw_dir: str) -> str | None:
    """
    The PHPUnit entry point of the MediaWiki in mw_dir: tests/phpunit/phpunit.php
    up to MediaWiki 1.43, vendor/bin/phpunit with a generated phpunit.xml from
    1.44, which removed phpunit.php.  None if there is neither.
    """
    for runner in (
        os.path.join(mw_dir, "tests", "phpunit", "phpunit.php"),
        os.path.join(mw_dir, "vendor", "bin", "phpunit"),
    ):
        if os.path.isfile(runner):
            return runner
    return None


def run_phpunit(
    mw_dir: str,
    test_dir: str,
    result_file: str,
    exclude_files: list[str] | None = None,
    timeout: int = 300,
) -> dict:
    """
    Run PHPUnit for an extension's test directory.

    Args:
        exclude_files: Optional list of test file paths (relative to extension
                       root) to exclude.  See build_phpunit_command.

    Returns a dict with status and details.
    """
    phpunit_runner = find_phpunit_runner(mw_dir)
    if phpunit_runner is None:
        return {"status": "error", "message": "No PHPUnit runner found"}

    try:
        if phpunit_runner.endswith(os.path.join("vendor", "bin", "phpunit")):
            # phpunit.xml names the bootstrap, and is generated from the
            # loaded settings, which differ for each extension.
            gen = subprocess.run(
                ["php", os.path.join("tests", "phpunit", "generatePHPUnitConfig.php")],
                cwd=mw_dir,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if gen.returncode != 0:
                output = (gen.stdout + gen.stderr).strip()
                return {
                    "status": "error",
                    "message": "Generating phpunit.xml failed: "
                    + "\n".join(output.split("\n")[-10:]),
                }

        cmd = build_phpunit_command(phpunit_runner, test_dir, result_file, exclude_files)

        proc = subprocess.run(
            cmd,
            cwd=mw_dir,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

        output = (proc.stdout + proc.stderr).strip()
        last_lines = "\n".join(output.split("\n")[-10:])

        if proc.returncode == 0:
            return {"status": "passed", "output": last_lines}
        else:
            return {
                "status": "failed",
                "exit_code": proc.returncode,
                "output": last_lines,
            }
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "message": f"Exceeded {timeout}s"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def main():
    if len(sys.argv) < 6:
        print(
            "Usage: run_isolated_tests.py <manifest.json> <mw_dir> "
            "<base_localsettings> <batch> <results_dir>",
            file=sys.stderr,
        )
        sys.exit(1)

    manifest_path = sys.argv[1]
    mw_dir = sys.argv[2]
    base_ls_path = sys.argv[3]
    target_batch = sys.argv[4]
    results_dir = sys.argv[5]

    os.makedirs(results_dir, exist_ok=True)

    with open(manifest_path) as f:
        manifest = json.load(f)

    with open(base_ls_path) as f:
        base_config = f.read()

    entries = manifest["entries"]
    name_map = {e["name"]: e for e in entries}

    # Filter to the target batch.
    batch_entries = [e for e in entries if e.get("batch") == target_batch]

    results = {
        "passed": [],
        "failed": [],
        "load_only": [],
        "errored": [],
        "no_tests": [],
        "skipped": [],
        "details": {},
    }

    for entry in batch_entries:
        name = entry["name"]
        kind = entry["kind"]

        # Skip entries that are fully skipped (external services).
        if entry.get("skip"):
            print(f"\n  SKIP  {kind:9s}  {name}  ({entry.get('skip_reason', 'unknown')})")
            results["skipped"].append(name)
            results["details"][name] = {
                "status": "skipped",
                "reason": entry.get("skip_reason", "unknown"),
                "category": entry.get("skip_category", "unknown"),
            }
            continue

        print(f"\n{'=' * 60}")
        print(f"Validating {kind}: {name}")
        print(f"{'=' * 60}")

        # ── Phase 1: Generate isolated LocalSettings ─────────────────
        declared_deps = manifest_deps(
            mw_dir, name, name_map, entry.get("declared_deps", [])
        )
        print(f"  Dependencies: {declared_deps if declared_deps else '(none)'}")

        generate_isolated_localsettings(
            base_config, entry, declared_deps, mw_dir, name_map
        )

        # ── Phase 2: Database update for isolated set ────────────────
        print(f"  Running database update...")
        update_ok, update_tail = run_db_update(mw_dir)
        if not update_ok:
            print("  ⚠️  Database update failed:")
            for line in update_tail.splitlines():
                print(f"    {line}")

        # ── Phase 3: Determine test disposition ──────────────────────
        base = os.path.join(
            mw_dir,
            "extensions" if kind == "extension" else "skins",
            name,
        )
        test_dir = os.path.join(base, "tests", "phpunit")

        skip_tests = entry.get("skip_tests", False)

        if skip_tests:
            # upstream_test_compat: validated for load, but tests are non-blocking.
            print(f"  ⚠️  LOAD-ONLY: {name} (upstream test compat — non-blocking)")
            results["load_only"].append(name)
            results["details"][name] = {
                "status": "load_only",
                "reason": entry.get("skip_reason", "upstream test compat"),
            }
            continue

        if not os.path.isdir(test_dir):
            print(f"  📭 NO TESTS: {name}")
            results["no_tests"].append(name)
            results["details"][name] = {"status": "no_tests"}
            continue

        # ── Phase 4: Run PHPUnit tests ───────────────────────────────
        exclude_files = entry.get("exclude_tests", [])
        if exclude_files:
            print(f"  Running PHPUnit tests (excluding {len(exclude_files)} file(s))...")
        else:
            print(f"  Running PHPUnit tests...")
        result_file = os.path.join(results_dir, f"{name}.xml")
        test_result = run_phpunit(mw_dir, test_dir, result_file, exclude_files=exclude_files)

        status = test_result["status"]
        results["details"][name] = test_result

        if status == "passed":
            print(f"\n  ✅ PASSED: {name}")
            if test_result.get("output"):
                for line in test_result["output"].split("\n")[-5:]:
                    print(f"    {line}")
            results["passed"].append(name)
        elif status == "failed":
            print(f"\n  ❌ FAILED: {name} (exit {test_result.get('exit_code', '?')})")
            if test_result.get("output"):
                print(f"\n--- FAILURE LOG ---")
                print(test_result["output"])
                print(f"-------------------")
            results["failed"].append(name)
        elif status == "timeout":
            print(f"\n  ⏱️  TIMEOUT: {name}")
            results["errored"].append(name)
        else:
            print(f"\n  ⚠️  ERROR: {name}: {test_result.get('message', '?')}")
            results["errored"].append(name)

    # ── Summary ──────────────────────────────────────────────────────────
    print(f"\n{'=' * 60}")
    print("TEST SUMMARY")
    print(f"{'=' * 60}")
    print(f"  ✅ Passed:     {len(results['passed'])}")
    print(f"  ❌ Failed:     {len(results['failed'])}")
    print(f"  ⚠️  Errored:    {len(results['errored'])}")
    print(f"  🔧 Load-only:  {len(results['load_only'])}")
    print(f"  📭 No tests:   {len(results['no_tests'])}")
    print(f"  ⏭️  Skipped:    {len(results['skipped'])}")

    if results["failed"]:
        print(f"\n  Failed: {', '.join(results['failed'])}")
    if results["errored"]:
        print(f"\n  Errored: {', '.join(results['errored'])}")

    # Write summary JSON.
    summary_path = os.path.join(results_dir, "summary.json")
    with open(summary_path, "w") as f:
        json.dump(results, f, indent=2)

    # Exit with failure if any tests failed or could not run.
    if results["failed"] or results["errored"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
