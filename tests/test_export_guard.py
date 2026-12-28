"""Ordinary words of a config are not private, and every real private value still is. Values are put together at run time: the export reads this file too."""
import json

import pytest

from swarm.addons import export_guard

plain = lambda text: text.replace("|", "")   # the bar keeps this file itself clean


def found(cfg, line):
    """The kinds the guard reports for one line of a public file under this config."""
    return {kind for kind, _ in export_guard.Scanner(export_guard.private_values(cfg)).lines(line)}


@pytest.mark.parametrize("label", ["free", "flat plan", "my key"])
def test_a_lane_cost_label_is_an_ordinary_word(label):
    cfg = {"lanes": {"a": {"cost": label, "billing": "free"}}}
    assert not found(cfg, f"a job here is {label}, billed as free")


def test_the_public_remote_repo_name_is_plain_but_another_deps_repo_is_not():
    cfg = {"export": {"remote": "git@example.test:org/public-repo.git"}, "ops": {"deps_refresh": ["public-repo", "private-repo"]}}
    assert not found(cfg, "x = 'public-repo'")
    assert found(cfg, "x = 'private-repo'") == {"private value (ops.deps_refresh)"}


def test_the_example_project_of_the_docs_is_plain():
    cfg = {"landing": {"auto": ["~/workspace/project"]}}
    assert not found(cfg, '"auto": ["~/workspace/project"], cd ~/workspace/project, tmp / "home/workspace/project"')


def test_a_preflight_mode_is_an_ordinary_word_but_its_repo_list_is_private():
    cfg = {"verify": {"preflight": "shadow", "preflight_repos": ["acme-holdings"]}}
    assert not found(cfg, 'mode = "shadow"')
    assert found(cfg, "x = 'acme-holdings'") == {"private value (verify.preflight_repos)"}


@pytest.mark.parametrize("path", ["~/workspace/project-x1", "~/workspace/billing_portal", "~/workspace/project/client_keys"])
def test_a_real_project_path_is_still_private(path):
    assert found({"landing": {"auto": [path]}}, f"cd {path}") == {"private value (landing.auto)"}


CFG = json.loads(plain(json.dumps({
    "lanes": {"a": {"cost": "free", "key": "~/secrets/vendor_nine.key", "base_url": "https://api.example.com/v1/accounts/acct9f8e7d6c5b/x"}},
    "site": {"box_host": "ops@boxhost7", "org": "acme-holdings", "status": "owner@acme|-mail.test", "ledger": "/ho|me/someone/notes"},
    "sandbox": {"ssh": {"host": "192.0.2.7"}},
})))


@pytest.mark.parametrize("leak", ["192.0.2.7", "ip-192-0-2-7", "boxhost7", "ops@boxhost7", "acme-holdings", "owner@acme|-mail.test", "/ho|me/someone/notes",
                                  "secrets/vendor_nine.key", "acct9f8e7d6c5b"])
def test_private_values_are_still_refused_beside_a_cost_label(leak):
    assert any(kind.startswith("private value") for kind in found(CFG, f"x = '{plain(leak)}'"))


@pytest.mark.parametrize("leak", ["8.8|.4.4", "db1.office.|internal", "someone|@mail.test", "/ho|me/someone/workspace/project", "~/.ssh/|corp_key"])
def test_what_looks_private_is_refused_even_as_a_cost_label_or_beside_the_example_path(leak):
    value = plain(leak)
    assert found({"lanes": {"a": {"cost": value}}, "landing": {"auto": ["~/workspace/project"]}}, f"x = '{value}'")
