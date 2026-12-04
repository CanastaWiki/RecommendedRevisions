"""Unit tests for the PHPUnit command built by .ci/run_isolated_tests.py."""

import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".ci"))

import run_isolated_tests  # noqa: E402

RUNNER = "/mw/tests/phpunit/phpunit.php"
TEST_DIR = "/mw/extensions/PageForms/tests/phpunit"
RESULT = "/results/PageForms.xml"


def test_command_without_exclusions_passes_test_dir():
    cmd = run_isolated_tests.build_phpunit_command(RUNNER, TEST_DIR, RESULT)
    assert cmd == ["php", RUNNER, "--log-junit", RESULT, TEST_DIR]


def test_command_with_exclusions_passes_test_dir_once_with_filter():
    excludes = [
        "tests/phpunit/integration/includes/PFFormLinkerTest.php",
        "tests/phpunit/integration/includes/PFHelperFormActionTest.php",
    ]
    cmd = run_isolated_tests.build_phpunit_command(RUNNER, TEST_DIR, RESULT, excludes)
    assert cmd == [
        "php", RUNNER, "--log-junit", RESULT,
        "--filter", r"/^(?!(?:.*\\)?(?:PFFormLinkerTest|PFHelperFormActionTest)::)/",
        TEST_DIR,
    ]
    # Exactly one test path, so PHPUnit 9 runs the whole directory.
    assert sum(1 for arg in cmd if arg.startswith("/mw/extensions/")) == 1


def _matches(pattern: str, name: str) -> bool:
    # Strip the PHP regex delimiters; the body is also valid Python regex.
    assert pattern.startswith("/") and pattern.endswith("/")
    return re.search(pattern[1:-1], name) is not None


def test_filter_skips_excluded_classes_and_keeps_others():
    pattern = run_isolated_tests.build_exclude_filter([
        "tests/phpunit/Media/AudioHandlerTest.php",
        "tests/phpunit/integration/formats/CargoFeedFormatTest.php",
    ])
    # Excluded: global and namespaced classes, with or without data sets.
    assert not _matches(pattern, "CargoFeedFormatTest::testFeed")
    assert not _matches(
        pattern,
        "MediaWiki\\Extension\\EmbedVideo\\Tests\\Media\\AudioHandlerTest::testParams"
        " with data set #0",
    )
    # Kept: other classes, including ones whose names merely contain or
    # extend an excluded name.
    assert _matches(pattern, "CargoUtilsTest::testSomething")
    assert _matches(
        pattern,
        "MediaWiki\\Extension\\EmbedVideo\\Tests\\Media\\VideoHandlerTest::testParams",
    )
    assert _matches(pattern, "OtherAudioHandlerTest::testX")
    assert _matches(pattern, "AudioHandlerTestCase::testX")
    assert _matches(pattern, "Foo::testAudioHandlerTest")


def _touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()


def test_runner_up_to_1_43_is_phpunit_php(tmp_path):
    _touch(str(tmp_path / "tests" / "phpunit" / "phpunit.php"))
    _touch(str(tmp_path / "vendor" / "bin" / "phpunit"))
    assert run_isolated_tests.find_phpunit_runner(str(tmp_path)) == str(
        tmp_path / "tests" / "phpunit" / "phpunit.php")


def test_runner_from_1_44_is_vendor_phpunit(tmp_path):
    _touch(str(tmp_path / "vendor" / "bin" / "phpunit"))
    assert run_isolated_tests.find_phpunit_runner(str(tmp_path)) == str(
        tmp_path / "vendor" / "bin" / "phpunit")


def test_no_runner(tmp_path):
    assert run_isolated_tests.find_phpunit_runner(str(tmp_path)) is None


def _manifest(path, data):
    import json
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f)


def test_vendor_autoload_loaded_when_manifest_does_not(tmp_path):
    _manifest(str(tmp_path / "extension.json"), {"name": "X"})
    _touch(str(tmp_path / "vendor" / "autoload.php"))
    assert run_isolated_tests.vendor_autoload_line(
        str(tmp_path), "extensions", "X"
    ) == 'require_once "$IP/extensions/X/vendor/autoload.php";'


def test_vendor_autoload_left_to_manifest(tmp_path):
    _manifest(str(tmp_path / "extension.json"),
              {"name": "X", "load_composer_autoloader": True})
    _touch(str(tmp_path / "vendor" / "autoload.php"))
    assert run_isolated_tests.vendor_autoload_line(
        str(tmp_path), "extensions", "X") is None


def test_no_vendor_no_autoload(tmp_path):
    _manifest(str(tmp_path / "extension.json"), {"name": "X"})
    assert run_isolated_tests.vendor_autoload_line(
        str(tmp_path), "extensions", "X") is None


def test_manifest_deps_adds_required_extensions(tmp_path):
    ext = tmp_path / "extensions"
    _manifest(str(ext / "Thanks" / "extension.json"),
              {"requires": {"extensions": {"Echo": "*"}}})
    _manifest(str(ext / "Echo" / "extension.json"), {})
    name_map = {"Thanks": {"name": "Thanks", "kind": "extension"},
                "Echo": {"name": "Echo", "kind": "extension"}}
    assert run_isolated_tests.manifest_deps(
        str(tmp_path), "Thanks", name_map, []) == ["Echo"]


def test_manifest_deps_transitive_and_declared(tmp_path):
    ext = tmp_path / "extensions"
    _manifest(str(ext / "DT" / "extension.json"),
              {"requires": {"extensions": {"Linter": "*"}}})
    _manifest(str(ext / "VE" / "extension.json"),
              {"requires": {"extensions": {"Base": "*"}}})
    _manifest(str(ext / "Linter" / "extension.json"), {})
    _manifest(str(ext / "Base" / "extension.json"), {})
    name_map = {n: {"name": n, "kind": "extension"}
                for n in ("DT", "VE", "Linter", "Base")}
    assert run_isolated_tests.manifest_deps(
        str(tmp_path), "DT", name_map, ["VE"]) == ["Base", "VE", "Linter"]


def test_manifest_deps_tolerates_missing_manifest(tmp_path):
    assert run_isolated_tests.manifest_deps(
        str(tmp_path), "X", {}, ["Y"]) == ["Y"]
