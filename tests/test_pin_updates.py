"""Unit tests for scripts/pin_updates.py.

These cover the pure logic — noise classification, MediaWiki constraint
checks, version comparison, issue-body rendering and parsing, and YAML
rewriting — without cloning any repositories.
"""

import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import pin_updates  # noqa: E402


SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
WEB = "https://github.com/example/ext"


# ── is_noise ─────────────────────────────────────────────────────────────────

def test_translation_updates_are_noise():
    assert pin_updates.is_noise(
        "Localisation updates from https://translatewiki.net.", ["i18n/de.json"])


def test_test_and_ci_only_changes_are_noise():
    assert pin_updates.is_noise("Fix flaky test", ["tests/phpunit/FooTest.php"])
    assert pin_updates.is_noise("Update workflow", [".github/workflows/ci.yml"])


def test_library_upgrader_commits_are_noise():
    assert pin_updates.is_noise("build: Updating mediawiki/mediawiki-codesniffer to 47.0.0",
                                ["composer.json"])


def test_code_changes_are_significant():
    assert not pin_updates.is_noise("SECURITY: Sanitize links", ["includes/Hooks.php"])


def test_mixed_noise_and_code_is_significant():
    assert not pin_updates.is_noise("Fix bug", ["i18n/en.json", "includes/Foo.php"])


def manifest(mw=">= 1.43.0", version="1.0", **extra):
    return {"name": "X", "version": version,
            "requires": {"MediaWiki": mw, "platform": {"php": ">= 8.1"},
                         "extensions": {"Y": "*"}}, **extra}


def composer(php=">=8.1", **extra):
    return {"name": "x/x", "require": {"php": php, "composer/installers": "~2.0"},
            "require-dev": {"mediawiki/mediawiki-codesniffer": "46.0.0"},
            "scripts": {"test": "phpunit"}, **extra}


def test_requirement_and_version_changes_are_housekeeping():
    after = manifest(">= 1.47.0", version="1.1-alpha")
    after["requires"]["platform"]["php"] = ">= 8.2"
    assert pin_updates.only_housekeeping_changed("extension.json", manifest(), after)


def test_other_manifest_changes_are_not_housekeeping():
    assert not pin_updates.only_housekeeping_changed(
        "extension.json", manifest(), manifest(Hooks={"BeforePageDisplay": "x"}))
    after = manifest()
    after["requires"]["extensions"] = {"Y": ">= 2.0"}
    assert not pin_updates.only_housekeeping_changed("skin.json", manifest(), after)


def test_composer_development_settings_are_housekeeping():
    after = composer(">=8.2", extra={"branch-alias": {"dev-master": "6.x-dev"}})
    after["require-dev"] = {"mediawiki/mediawiki-codesniffer": "47.0.0"}
    after["scripts"] = {"test": ["phpunit", "phpcs"]}
    assert pin_updates.only_housekeeping_changed("composer.json", composer(), after)


def test_composer_runtime_dependencies_are_not_housekeeping():
    after = composer()
    after["require"]["psr/simple-cache"] = "^1 || ^2 || ^3"
    assert not pin_updates.only_housekeeping_changed("composer.json", composer(), after)


class FakeRepo:
    """Answers commits_between's log and file lookups from fixed data."""

    def __init__(self, commits, files):
        self.commits = commits
        self.files = files

    def out(self, *args):
        return "".join(f"\x00{sha}\x012026-12-01\x01{subject}\n" + "\n".join(files) + "\n"
                       for sha, subject, files in self.commits)

    def json(self, rev, path):
        return self.files.get((rev, path), {})


def test_commits_that_only_change_housekeeping_are_noise():
    repo = FakeRepo(
        [(SHA_B, "Bump MediaWiki version requirement to 1.47", ["extension.json"]),
         (SHA_A, "Add MW 1.45 to CI", [".github/workflows/ci.yml", "README.md",
                                      "composer.json", "extension.json"]),
         (SHA_C, "Register a hook", ["extension.json", "includes/Hooks.php"])],
        {(f"{SHA_B}^", "extension.json"): manifest(),
         (SHA_B, "extension.json"): manifest(">= 1.47.0"),
         (f"{SHA_A}^", "extension.json"): manifest(),
         (SHA_A, "extension.json"): manifest(version="6.1.0-alpha"),
         (f"{SHA_A}^", "composer.json"): composer(),
         (SHA_A, "composer.json"): composer(">=8.2")})
    commits = pin_updates.commits_between(repo, SHA_A, SHA_C)
    assert [c["significant"] for c in commits] == [False, False, True]


def test_housekeeping_files_with_other_changes_are_significant():
    repo = FakeRepo(
        [(SHA_B, "Add a config setting", ["extension.json", "i18n/en.json"]),
         (SHA_C, "Allow psr/simple-cache 3", ["composer.json"])],
        {(f"{SHA_B}^", "extension.json"): manifest(),
         (SHA_B, "extension.json"): manifest(config={"XFoo": {"value": 1}}),
         (f"{SHA_C}^", "composer.json"): composer(),
         (SHA_C, "composer.json"): {**composer(), "require": {
             "php": ">=8.1", "composer/installers": "~2.0", "psr/simple-cache": "^3"}}})
    commits = pin_updates.commits_between(repo, SHA_A, SHA_C)
    assert [c["significant"] for c in commits] == [True, True]


# ── satisfies ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("constraint, expected", [
    (None, True),
    ("*", True),
    (">= 1.43.0", True),
    (">=1.43", True),
    (">= 1.43.9", True),
    (">= 1.43.12", False),
    (">= 1.46.0", False),
    (">= 1.39 < 1.45", True),
    (">= 1.39, < 1.43", False),
    ("^1.43", True),
    ("1.43", True),
    ("1.44", False),
    (">= 1.46 || >= 1.43", True),
])
def test_satisfies(constraint, expected):
    assert pin_updates.satisfies("1.43.11", constraint) is expected


# ── versions ─────────────────────────────────────────────────────────────────

def test_version_label_strips_leading_v():
    assert pin_updates.version_label("v0.14.0") == "0.14.0"
    assert pin_updates.version_label("2.4.3") == "2.4.3"
    assert pin_updates.version_label(None) is None


@pytest.mark.parametrize("old, new, expected", [
    ("6.0.0", "7.3.1", True),
    ("0.9", "1.0", True),
    ("2.3.1", "2.4.3", False),
    ("5.0.0-dev", "6.0.2", True),
    (None, "2.0", False),
])
def test_is_major_bump(old, new, expected):
    assert pin_updates.is_major_bump(old, new) is expected


def test_web_url_uses_github_mirror_for_gerrit():
    entry = {"name": "Cargo", "kind": "extension",
             "repository": "https://gerrit.wikimedia.org/r/mediawiki/extensions/Cargo"}
    assert pin_updates.web_url(entry) == \
        "https://github.com/wikimedia/mediawiki-extensions-Cargo"


def test_web_url_for_github_repo():
    entry = {"name": "AWS", "kind": "extension",
             "repository": "https://github.com/edwardspec/mediawiki-aws-s3.git"}
    assert pin_updates.web_url(entry) == "https://github.com/edwardspec/mediawiki-aws-s3"


def test_web_url_for_other_hosts_is_none():
    entry = {"name": "X", "kind": "extension", "repository": "https://example.com/x.git"}
    assert pin_updates.web_url(entry) is None


# ── rendering and parsing the issue body ─────────────────────────────────────

def candidate(name, category, new=SHA_B, tagged=True, kind="extension", branch="master"):
    return {
        "kind": kind, "name": name, "branch": branch, "old": SHA_A, "new": new,
        "old_version": "1.0", "new_version": "2.0" if category == "major" else "1.1",
        "tagged": tagged, "category": category, "web": WEB,
        "commits": [{"sha": SHA_B, "date": "2026-10-01", "subject": "Fix <thing>",
                     "significant": True}],
    }


def test_defaults_tick_releases_and_branch_updates_only():
    body = pin_updates.render_body(
        "1.43.yaml", [candidate("Minor", "release"), candidate("Big", "major"),
                      candidate("Backport", "maintenance", tagged=False, branch="REL1_43"),
                      candidate("Head", "untagged", tagged=False)],
        [], "1.43.11", SHA_C, today="2026-11-02")
    names = [u["name"] for u in pin_updates.ticked(body)]
    assert names == ["Minor", "Backport"]
    assert pin_updates.body_yaml_file(body) == "1.43.yaml"
    assert "Fix &lt;thing>" in body
    assert f"[`bbbbbbb`]({WEB}/commit/{SHA_B[:12]}) Fix" in body
    assert f"[compare]({WEB}/compare/{SHA_A[:12]}...{SHA_B[:12]})" in body


def test_sections_list_new_releases_first_and_name_the_branch():
    candidates = [candidate("Head", "untagged", tagged=False),
                  candidate("Other", "untagged", tagged=False, branch="main"),
                  candidate("Backport", "maintenance", tagged=False, branch="REL1_47"),
                  candidate("Minor", "release"), candidate("Big", "major")]
    for text in (pin_updates.render_body("1.47.yaml", candidates, [], "1.47.0", SHA_C),
                 pin_updates.render_details("1.47.yaml", candidates, "1.47.0", SHA_C)):
        headings = [line for line in text.splitlines() if line.startswith("### ")]
        assert headings == ["### New releases (1)", "### `REL1_47` branch updates (1)",
                            "### Untagged `main`, `master` branch updates (2)",
                            "### Major version bumps (1)"]


def test_truncated_commit_lists_link_to_the_details_page():
    c = candidate("Busy", "release")
    c["commits"] *= 12
    run = "https://github.com/o/r/actions/runs/1"
    body = pin_updates.render_body("1.43.yaml", [c], [], "1.43.11", SHA_C, details_url=run)
    assert f"[… and 2 more]({run})" in body
    assert f"[summary page of the scan that wrote this issue]({run})" in body
    assert "up to 10 significant commits" in body


def test_truncated_commit_lists_fall_back_to_the_comparison():
    c = candidate("Busy", "release")
    c["commits"] *= 12
    body = pin_updates.render_body("1.43.yaml", [c], [], "1.43.11", SHA_C)
    assert f"[… and 2 more]({WEB}/compare/{SHA_A[:12]}...{SHA_B[:12]})" in body


def test_details_list_every_significant_commit_without_checkboxes():
    c = candidate("Busy", "release")
    noise = {"sha": SHA_C, "date": "2026-10-02", "subject": "Translations",
             "significant": False}
    c["commits"] = c["commits"] * 30 + [noise]
    details = pin_updates.render_details("1.43.yaml", [c], "1.43.11", SHA_C)
    assert details.count(f"/commit/{SHA_B[:12]}") == 30
    assert "Translations" not in details
    assert "- [" not in details.replace("- [`", "")
    assert "<!-- pin" not in details
    assert pin_updates.ticked(details) == []


def test_previous_ticks_are_kept_for_the_same_revision():
    first = pin_updates.render_body("1.43.yaml", [candidate("Big", "major")], [],
                                    "1.43.11", SHA_C)
    edited = first.replace("- [ ] **Big**", "- [x] **Big**")
    again = pin_updates.render_body("1.43.yaml", [candidate("Big", "major")], [],
                                    "1.43.11", SHA_C, previous=edited)
    assert [u["name"] for u in pin_updates.ticked(again)] == ["Big"]


def test_previous_ticks_are_dropped_when_the_revision_changes():
    first = pin_updates.render_body("1.43.yaml", [candidate("Minor", "release")], [],
                                    "1.43.11", SHA_C)
    edited = first.replace("- [x] **Minor**", "- [ ] **Minor**")
    again = pin_updates.render_body("1.43.yaml", [candidate("Minor", "release", new=SHA_C)],
                                    [], "1.43.11", SHA_C, previous=edited)
    assert [u["name"] for u in pin_updates.ticked(again)] == ["Minor"]


def test_body_stays_under_the_github_limit():
    many = [candidate(f"Ext{i}", "release") for i in range(400)]
    for c in many:
        c["commits"] *= 50
    body = pin_updates.render_body("1.43.yaml", many, [], "1.43.11", SHA_C)
    assert "<details>" not in body or len(body) <= pin_updates.MAX_BODY_CHARS


def test_ticked_rejects_a_malformed_commit():
    body = '- [x] **X** <!-- pin {"kind":"extension","name":"X","commit":"main"} -->\n'
    with pytest.raises(ValueError):
        pin_updates.ticked(body)


# ── apply_updates ────────────────────────────────────────────────────────────

YAML_TEXT = f"""\
extensions:
- Cargo:
    branch: master
    commit: {SHA_A} # v. 3.9.4
- CharInsert:
    commit: {SHA_A}
skins:
- Cargo:
    commit: {SHA_A}
"""


def test_apply_updates_rewrites_only_the_selected_entry():
    text, changes = pin_updates.apply_updates(YAML_TEXT, [
        {"kind": "extension", "name": "Cargo", "commit": SHA_B,
         "version": None, "declared": "3.9.5"},
    ])
    assert f"commit: {SHA_B} # v. 3.9.5" in text
    assert text.count(SHA_A) == 2
    assert changes == ["Cargo: aaaaaaa → bbbbbbb (3.9.5)"]


def test_apply_updates_keeps_skins_and_extensions_apart():
    text, _ = pin_updates.apply_updates(YAML_TEXT, [
        {"kind": "skin", "name": "Cargo", "commit": SHA_C, "version": None,
         "declared": "1.0"},
    ])
    assert text.endswith(f"commit: {SHA_C}\n")
    assert f"commit: {SHA_A} # v. 3.9.4" in text


def test_apply_updates_adds_a_comment_only_for_tags():
    text, _ = pin_updates.apply_updates(YAML_TEXT, [
        {"kind": "extension", "name": "CharInsert", "commit": SHA_B,
         "version": None, "declared": "1.0"},
    ])
    assert f"    commit: {SHA_B}\n" in text
    text, _ = pin_updates.apply_updates(YAML_TEXT, [
        {"kind": "extension", "name": "CharInsert", "commit": SHA_B,
         "version": "2.0", "declared": "2.0"},
    ])
    assert f"    commit: {SHA_B} # v. 2.0\n" in text


def test_apply_updates_fails_for_an_unknown_entry():
    with pytest.raises(ValueError):
        pin_updates.apply_updates(YAML_TEXT, [
            {"kind": "extension", "name": "Nope", "commit": SHA_B},
        ])


def test_pin_comments_reads_versions():
    assert pin_updates.pin_comments(YAML_TEXT) == {("extension", "Cargo"): "3.9.4"}


# ── scanning a release branch ────────────────────────────────────────────────

def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                           "-c", "init.defaultBranch=master", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, name):
    with open(os.path.join(repo, "includes", f"{name}.php"), "w") as f:
        f.write(f"<?php // {name}\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"Fix {name}")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def release_branch_repo(tmp_path):
    """An extension with REL1_47 cut from master after a master release."""
    repo = str(tmp_path / "src")
    os.makedirs(os.path.join(repo, "includes"))
    git(repo, "init", "-q")
    with open(os.path.join(repo, "extension.json"), "w") as f:
        f.write('{"name": "X", "requires": {"MediaWiki": ">= 1.43.0"}}\n')
    commit(repo, "a")
    git(repo, "tag", "1.0.0")
    git(repo, "checkout", "-q", "-b", "REL1_47")
    return repo


def scan_release_branch(repo, tmp_path, pin):
    entry = {"kind": "extension", "name": "X", "repository": repo,
             "branch": "REL1_47", "commit": pin}
    return pin_updates.scan_entry(entry, str(tmp_path / "cache"), "1.47", "1.47.0", None)


def test_release_branch_without_its_own_releases_offers_backports(release_branch_repo, tmp_path):
    pin = commit(release_branch_repo, "b")
    head = commit(release_branch_repo, "c")
    c = scan_release_branch(release_branch_repo, tmp_path, pin)
    assert (c["category"], c["new"], c["tagged"]) == ("maintenance", head, False)


def test_release_tag_on_the_release_branch_is_a_new_release(release_branch_repo, tmp_path):
    pin = commit(release_branch_repo, "b")
    git(release_branch_repo, "tag", "REL1_47")
    git(release_branch_repo, "tag", "2.0.0")
    tagged = commit(release_branch_repo, "c")
    git(release_branch_repo, "tag", "2.0.1")
    commit(release_branch_repo, "d")
    c = scan_release_branch(release_branch_repo, tmp_path, pin)
    assert (c["category"], c["new"], c["new_version"]) == ("release", tagged, "2.0.1")


def test_release_branch_past_a_tagged_pin_is_untagged(release_branch_repo, tmp_path):
    pin = commit(release_branch_repo, "b")
    git(release_branch_repo, "tag", "2.0.0")
    head = commit(release_branch_repo, "c")
    c = scan_release_branch(release_branch_repo, tmp_path, pin)
    assert (c["category"], c["new"], c["tagged"]) == ("untagged", head, False)


def test_branch_point_tags_are_not_releases():
    assert not pin_updates.is_release_tag("REL1_47")
    assert not pin_updates.is_release_tag("2.0.0-alpha.1")
    assert pin_updates.is_release_tag("v2.0.1")
