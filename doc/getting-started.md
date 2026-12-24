# Getting started

Four steps, each done once. [The installer](installation.md#in-one-command) does the first and the last for you: it runs `rouseabout login` in your terminal, then installs and starts the service.

## 1. Log in

```bash
rouseabout login
```

It explains each step and skips the ones already done (`rouseabout login --check` tells what is missing, without a terminal):

1. **The hub.** The hub runs with a Claude configuration of its own (`~/.local/state/rouseabout/claude`), so `login` runs `claude auth login` for it, in your browser. Your own login is neither used nor changed. Claude Code then asks once whether to enable Remote Control in that configuration; it belongs to rouseabout, which answers yes.
2. **Your login.** Projects' servers run with your own Claude login. If you are not logged in, `login` runs `claude auth login` for you.
3. **Your configuration.** Projects' servers run with your own Claude configuration, where Claude Code asks the same question once, and they have no terminal to answer it. If you never did, `login` runs Claude Code once in an empty folder of its own (`~/.local/state/rouseabout/setup`): it asks whether you trust that folder, then whether to enable Remote Control. You answer both, and Claude Code is stopped as soon as your answer is recorded.

## 2. Choose where your projects are

By default, every folder of your home folder that Claude Code trusts is a project. To narrow it, write `~/.config/rouseabout/config.toml` (`rouseabout config init` writes a commented example). For projects kept as `~/projects/{work,personal}/<project>`:

```toml
[discovery]
roots = ["~/projects"]
depth = 2
min_depth = 2                      # "work" and "personal" are never projects
project_marker = ".git"            # only folders holding a .git entry

[defaults]
name_template = "{parent}/{name}"  # "work/api" and "personal/api" stay apart in the app
```

Whoever uses your Claude account can start any project the hub lists: keep the list to what you want reachable. See [Configuration](configuration.md).

## 3. Trust your projects

Claude Code runs only in folders you trusted, and a server has no terminal to ask. Trust each project once:

```bash
rouseabout trust ~/projects/work/api   # runs claude there: accept the prompt, quit with /exit
rouseabout list                        # every project, and whether it can be started
```

```
open   /home/me/projects/work/api  (started)
avail  /home/me/projects/personal/api  (available: rouseabout open personal/api)
skip   /home/me/projects/work/demo  (untrusted: run `rouseabout trust /home/me/projects/work/demo` in a terminal)
```

## 4. Start the service

The installer did. Installed another way:

```bash
rouseabout service install
rouseabout doctor        # claude, both logins, Remote Control, the service, the hub, projects, memory
```

## From the phone

Open the Claude app (or Claude desktop, or claude.ai/code): the chat **hub** is there. Open it and ask:

- "what can I start?" (`list_projects`)
- "start work/api" (`start_session`): a few seconds later its chat is in the app's session list; open it and write there
- "one more chat in work/api, called login bug" (`start_session` with `chat_name`; without a name, `new_chat`) ([Several sessions in one project](hub.md#several-sessions-in-one-project))
- "what is running?" (`list_sessions`)
- "what was closed overnight?", "bring back the chat about the login bug" (`list_chats`, then `start_session` with `resume_chats`): no need to remember its name ([Finding a chat again](hub.md#finding-a-chat-again))
- "keep work/api open" (`start_session` with `keep_open`): it no longer closes by itself
- "stop work/api" (`stop_session`)
- "restart yourself" (`restart_hub`), after you changed its settings; "restart rouseabout" (`restart_hub` with `service`), after you updated it

A started project closes by itself after `idle_stop` (4 hours) without activity, unless you asked to keep it open. Over SSH, `rouseabout open work/api` and `rouseabout close work/api` do the same. See [The hub](hub.md) for what the hub may do, and [Commands](commands.md) for the rest.
