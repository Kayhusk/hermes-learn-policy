# Hermes Learn Policy

<p align="center">
  <img src="assets/logo-mark.svg" width="112" alt="Hermes Learn Policy logo">
</p>

Hermes Learn Policy guides when a Hermes agent should save USER facts, MEMORY facts, or skills, and blocks some unsafe attempts. It adds learning guidance before model calls and checks learning-related tool calls before Hermes runs them. The plugin never writes learning files itself.

## What it does

- Selects different guidance for foreground work, automatic learning review, and Curator maintenance. The automatic review gets it only on Hermes `0.21.0` and `0.21.1`.
- On those two releases, tells the automatic review to save a USER fact only when a real user message or an independently verified source supports it. This is guidance, not a check.
- Allows one retry after Hermes rejects an autonomous skill write, only for the same files and only after each one is read again.
- Blocks `write_file` and `patch` edits to USER, MEMORY, and the profile's skill files. It does not check terminal commands outside Curator.
- Rejects obvious private-key text in `memory` and `skill_manage` calls.
- Limits Curator to read-only terminal commands if it has a terminal. The Hermes releases I checked do not give it one.

Hermes validates and saves every change made through its learning tools. Skills have a history you can roll back, on by default. Memory does not. Hermes locks memory files while it changes them, and skills from version 0.21.4.

## Profile isolation

Install the plugin separately in each Hermes profile that needs the policy. Every profile keeps its own guidance, short-lived read and retry records, USER file, MEMORY file, and skills. A shared gateway does not change this boundary.

The plugin does not coordinate profiles or copy learning between them. Pin the same commit across profiles to apply the same policy while preserving isolation.

## How it works

The plugin registers three Hermes hooks and no model-callable tools:

| Hermes hook | Responsibility |
|---|---|
| `pre_llm_call` | Adds the guidance for the current work type, when Hermes calls it |
| `pre_tool_call` | Allows the proposed call or blocks it with a specific reason |
| `post_tool_call` | Records a successful skill read, or a learning write that Hermes returned as an error during autonomous work |

The model may choose not to save anything. When it proposes a write that the plugin does not block, Hermes's built-in `memory` and `skill_manage` tools make the final decision and perform the change.

Hook guidance applies only to the current model request. It does not alter the stored user message, earlier conversation, or Hermes system prompt.

See the [technical architecture](docs/architecture.md) for the runtime flow, retry rule, short-lived state, and Hermes dependencies.

## Install from source

Version `0.8.5` loads on Hermes Agent `0.21.0` through `1.1.0`. Not everything runs on every release:

| Behavior | Hermes releases |
|---|---|
| Guidance for foreground work and Curator | `0.21.0` through `1.1.0` |
| Guidance for the automatic review | `0.21.0` and `0.21.1` only |
| Retry rule for the automatic review and Curator | `0.21.0` through `1.1.0` |
| Private-key check and direct-edit block | `0.21.0` through `1.1.0` |

From `0.21.2`, Hermes does not call `pre_llm_call` for the automatic review, so the plugin cannot add guidance there. This table comes from reading the Hermes source, and holds for plugins running inside Hermes, the default. I did not check `plugins.isolation: host`. I have not run a real review on these releases.

CI runs the tests on three of those releases: `0.21.0` (tag `v2026.8.31`), `0.21.1` (tag `v2026.9.7`), and `1.1.0` (tag `v1.1.0`). For the other 30 stable releases in that range, I checked in the source that the Hermes functions `compat.py` imports are there, but did not run them.

I use the version in the Hermes release name. The `pyproject.toml` in the Hermes repository can lag behind it: at tag `v1.1.0` it still says `1.0.6`.

Version `0.8.4` does not load on Hermes `0.21.0`. Install a reviewed commit rather than the moving `main` branch:

```bash
hermes plugins install Kayhusk/hermes-learn-policy \
  --ref <40-character-commit-sha> \
  --no-enable

hermes plugins enable hermes-learn-policy
```

Restart the Hermes process or gateway after enabling the plugin.

The plugin needs no API key, environment variable, service, database, or extra Python package.

## Verify

Check the installed plugin:

```bash
hermes plugins list
hermes plugins doctor hermes-learn-policy --ci
```

Plugin Doctor should report version `0.8.5`, no tools, and the three hooks listed above.

From a source checkout, run:

```bash
python3 -m unittest -v test_plugin.py
python3 -m py_compile __init__.py compat.py gate.py test_plugin.py
hermes plugins doctor . --ci
git diff --check
```

The tests need PyYAML. Without Hermes installed they run against small stand-ins for the Hermes modules, so run them where Hermes is installed to check a real version. On Hermes `0.21.1` through `0.21.5`, also run `hermes plugins compat .`; other releases do not have that command.

Run the source checks after changing the plugin or updating Hermes. The plugin refuses to register when a required Hermes contract is unavailable.

## Disable or remove

```bash
hermes plugins disable hermes-learn-policy
hermes plugins remove hermes-learn-policy
```

Restart Hermes afterward. Removing the plugin does not delete learning that Hermes previously accepted.

## Security and scope

Hermes plugins run with the current user's permissions. The installer scans source, but that scan is not a sandbox or a code review. Review the source and pin a commit you trust.

The plugin does not:

- write learning files itself;
- call a model or network service;
- read credentials;
- add commands, dashboards, or services;
- control writes that do not pass through model-requested tools;
- guarantee that every accepted learning item is useful.

Report suspected vulnerabilities through the [security policy](SECURITY.md).

## Changelog

[CHANGELOG.md](CHANGELOG.md) records changes by source version.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development checks and compatibility rules.

## Author

Created and maintained by [Edward Anthony Escudero Bowie](https://portfolio.kydek.com) ([GitHub](https://github.com/Kayhusk)).

## License

Licensed under the MIT License. See [LICENSE](LICENSE).
