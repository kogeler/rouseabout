# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT
import shutil
import subprocess

import pytest

from rouseabout import cli, completion

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def complete(tmp_path, *words, names="alpha\nbeta"):
    """Runs the generated function in bash and returns COMPREPLY."""
    script = tmp_path / "rc.bash"
    script.write_text(completion.script("bash", cli.build_parser()))
    fake = tmp_path / "rouseabout"
    fake.write_text(f"#!/bin/sh\n[ \"$1 $2\" = 'completion --names' ] || exit 0\n"
                    f"if [ \"$3\" = --available ]; then printf 'work/api\\nweb\\n'; else printf '{names}\\n'; fi\n")
    fake.chmod(0o755)
    (tmp_path / "dir-a").mkdir(exist_ok=True)
    quoted = " ".join("'" + w + "'" for w in (str(fake), *words))
    body = (f"source {script}; COMP_WORDS=({quoted}); COMP_CWORD=$((${{#COMP_WORDS[@]}}-1)); "
            "_rouseabout; printf '%s\\n' \"${COMPREPLY[@]}\"")
    result = subprocess.run(["bash", "-c", body], cwd=tmp_path, capture_output=True, text=True, check=True)
    return [line for line in result.stdout.splitlines() if line]


def test_bash_script_is_valid_for_both_shells(tmp_path):
    for shell in completion.SHELLS:
        path = tmp_path / f"rc.{shell}"
        path.write_text(completion.script(shell, cli.build_parser()))
        subprocess.run(["bash", "-n", str(path)], check=True)
    assert completion.script("zsh", cli.build_parser()).startswith(completion.ZSH_PREFIX)


def test_commands_options_and_choices(tmp_path):
    assert complete(tmp_path, "se") == ["service"]
    assert complete(tmp_path, "--config", "x.toml", "re") == ["restart", "reload"]
    assert complete(tmp_path, "service", "un") == ["uninstall"]
    assert complete(tmp_path, "service", "uninstall", "--p") == ["--purge"]
    assert complete(tmp_path, "config", "c") == ["check"]
    assert complete(tmp_path, "completion", "z") == ["zsh"]
    assert "--names" not in complete(tmp_path, "completion", "--")


def test_project_names_are_never_expanded(tmp_path):
    marker = tmp_path / "PWNED"
    evil = f"$(touch {marker})"
    offered = complete(tmp_path, "restart", "", names=f"alpha\n{evil}")
    assert [w for w in offered if not w.startswith("-")] == ["alpha", evil]
    assert complete(tmp_path, "restart", "$", names=f"alpha\n{evil}") == [evil]
    assert not marker.exists()


def test_values_paths_and_projects(tmp_path):
    assert complete(tmp_path, "restart", "a") == ["alpha"]
    assert complete(tmp_path, "close", "b") == ["beta"]
    assert complete(tmp_path, "open", "w") == complete(tmp_path, "chats", "w") == ["work/api", "web"]
    assert complete(tmp_path, "open", "--n") == ["--no-keep-open", "--new-chat", "--no-wait"]
    assert complete(tmp_path, "trust", "dir") == ["dir-a"]
    assert complete(tmp_path, "login", "--s") == ["--sso"]
    assert sorted(complete(tmp_path, "--config", "r")) == ["rc.bash", "rouseabout"]
    assert complete(tmp_path, "service", "install", "--path", "") == []


def test_names_come_from_the_configuration_given(tmp_path):
    script = tmp_path / "rc.bash"
    script.write_text(completion.script("bash", cli.build_parser()))
    fake = tmp_path / "rouseabout"
    fake.write_text("#!/bin/sh\n[ \"$1 $3 $4\" = '--config completion --names' ] && echo \"from-$2\"\n")
    fake.chmod(0o755)
    words = " ".join("'" + w + "'" for w in (str(fake), "--config", "~/other.toml", "close", "f"))
    body = (f"source {script}; COMP_WORDS=({words}); COMP_CWORD=$((${{#COMP_WORDS[@]}}-1)); "
            "_rouseabout; printf '%s\\n' \"${COMPREPLY[@]}\"")
    result = subprocess.run(["bash", "-c", body], cwd=tmp_path, capture_output=True, text=True, check=True)
    assert result.stdout.split() == ["from-~/other.toml"]
