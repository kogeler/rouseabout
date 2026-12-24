# TODO

Open items only.

- [ ] Enable private vulnerability reporting on GitHub (Settings, Code security). It is
  off, so the reporting link in `SECURITY.md` and `.github/ISSUE_TEMPLATE/config.yml`
  leads nowhere, and issues are disabled too.
- [ ] Check in the Claude app how a `{parent}/{name}` environment name is shown, and the
  memory of an idle server with and without `create_session`.
- [ ] On the GitHub environment `pypi`, restrict the deployment branches to `main` (PyPI
  trusts the workflow file and the environment, whatever the branch), and consider
  required reviewers.

- [ ] Check in the Claude app what `resume_chats` leads to: how a conversation that rouseabout
  never ran is shown, whether one brought back under another name (`chat_name`) gets that
  name there, and whether one left with `/exit` is the same chat again. (Checked: a chat
  whose project closed for being idle comes back as the same one.)

## Optional: architectural changes (only if the tool proves useful)

Each item here means a large rewrite.

### Move the config and the install out of the user's reach

- [ ] Design a root-owned layout: the config in `/etc/rouseabout/`, a system unit with
  `User=`, and the executable outside the home folder (e.g. `/usr/local/bin`).

Why: everything rouseabout trusts (config, user unit, executable) lives in the home
folder, so anything running as the user can change it, for example a session after a
prompt injection. The config can run commands (`on_failure`, `claude_bin`, `settings`
hooks); `doctor` only makes them visible. Making the files owned by root is not enough
while they stay in the home folder: the user can rename the parent folder and create a
new one.

What has to change:

- `service.py` writes a user unit and calls `systemctl --user`, and `inside_unit`
  detects a user-unit cgroup;
- `install.py` installs into `~/.local` and never uses `sudo`;
- a system unit has no `XDG_RUNTIME_DIR`, so the CLI and the supervisor would disagree
  on the state path (`default_state_file` in `config.py`);
- the hub's folder and login (`~/.local/state/rouseabout`) would move with it.
