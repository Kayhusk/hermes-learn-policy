# Architecture

```mermaid
flowchart TD
    lane["Work type: foreground, automatic review, or Curator"]
    lane --> guidance["pre_llm_call adds guidance for this model request (not for automatic review from Hermes 0.21.2)"]
    guidance --> model["The model decides"]
    model -->|"no write"| done["Nothing is saved"]
    model -->|"write_file or patch"| check["pre_tool_call checks the call"]
    model -->|"memory or skill_manage"| check
    check -->|"edit to a learning file, private key, or retry not allowed"| blocked["Blocked with a learning-policy reason"]
    check -->|"allowed"| tool["Hermes runs its own checks and the tool"]
    tool -->|"accepted"| saved["Hermes saves the change"]
    tool -->|"error during autonomous work"| rejected["post_tool_call records the rejected write"]
    rejected -->|"memory"| closed["Learning writes are closed for this review"]
    rejected -->|"skill_manage"| read["skill_view reads each file again, and post_tool_call records it"]
    read -->|"one retry"| check
```

The diagram leaves out the Curator terminal check. An [HTML version](architecture.html) shows the same parts by layer.

## Responsibilities

| Responsibility | Owner | Lifetime |
|---|---|---|
| Select learning guidance for the current work type | Hermes Learn Policy | Current model request |
| Allow or block selected tool calls | Hermes Learn Policy, enforced by Hermes | Current tool call |
| Record exact skill reads and autonomous retry state | Hermes Learn Policy | Current process, for the 256 autonomous turns active most recently |
| Save USER and MEMORY facts | Hermes `memory` | Durable |
| Read skill files | Hermes `skill_view` | Current tool result |
| Update skill files | Hermes `skill_manage` | Durable |
| Validate and save skills, with history and rollback; file locking from Hermes 0.21.4 | Hermes | Durable operation |
| Validate, lock, and save memory; no history or rollback | Hermes | Durable operation |

## Hooks

### `pre_llm_call`

Hermes identifies the work as foreground, automatic review, or Curator maintenance. The hook returns the matching learning guidance for the current model request.

From 0.21.2 through 1.1.0, Hermes does not call this hook for an automatic review. That review gets no guidance from the plugin. The other two hooks still run there, and recognize the review by the write origin Hermes sets for it. This holds for plugins running inside Hermes, the default. I did not check `plugins.isolation: host`. Foreground work and Curator are not affected.

### `pre_tool_call`

Before selected tools run, the hook checks:

- `write_file` and `patch` edits to learning files;
- obvious private-key text in any field of a `memory` or `skill_manage` call, except the text it only searches for (`old_string` and `old_text`);
- Curator terminal commands, if Curator has a terminal;
- after a rejected autonomous skill write, whether a retry changes only the rejected files and each was read again.

A call either continues unchanged or receives a specific `learning-policy` block reason. Hermes then applies its normal checks to the calls that continue.

Hermes tells models to send changes as a list of `operations`, and still accepts the older format with one change in top-level fields. The plugin applies the same checks to both.

### `post_tool_call`

After a selected tool finishes, the hook records a successful read of one exact skill file. During autonomous work, it also records the first memory or skill write that Hermes returns as an error. Calls the plugin blocks are not recorded. The hook does not alter the tool result.

## Skill reads

Hermes has its own rule that an autonomous edit needs a fresh read of the skill file, and keeps its own read marks for it. The plugin does not change those marks. It records reads only as evidence for the retry rule below.

Hermes 0.21.0 through 0.21.3 can answer a repeat read with "unchanged" instead of the text, and the plugin counts that as a read. It does not prove that the model still has the whole text: Hermes may have trimmed old tool results, if that setting is on, or shown only a preview of a very large file.

Before Hermes 0.21.4, Curator did not share its read marks between tool calls, so Hermes could refuse a Curator edit even after `skill_view` succeeded. The plugin does not work around this. Hermes 0.21.4 fixed it.

The plugin does not store skill text or call a private Hermes writer.

## Autonomous retry

Automatic review and Curator may retry one rejected skill write:

1. Hermes returns the write as an error.
2. Every file the retry will change must be read again with `skill_view`, under the same skill name and file path.
3. One matching retry may continue.
4. After that retry, whether it succeeds or fails, learning writes are closed for that review.

A retry may change fewer files than the rejected call, but not a different skill or file. A `delete` removes the whole skill, so it is allowed as a retry only when the rejected call was a `delete` of the same skill. A rejected `create` cannot be retried as a `create`, because there is no file to read again.

A memory write that Hermes returns as an error closes learning writes for that review immediately. Foreground user-directed learning does not use this retry limit.

## Short-lived state

The plugin keeps one record for each automatic review or Curator turn, with:

- the work type;
- successful skill reads, at most 256;
- the rejected write and retry use.

It keeps at most 256 of these records. When a new one needs room, the turn that has been idle the longest is dropped, whatever session it belongs to. If that turn was still running, its retry limit starts again with its next rejected write. Foreground turns are not recorded, and a new user turn does not change the record of a running review.

The records store session and turn ids, lane names, hashes of skill names and file paths, and read order. They do not store prompts, memory text, skill text, full tool requests, credentials, or durable records.

## Hermes dependencies

`gate.py` uses Hermes's public `get_hermes_home()` function so checks follow the active profile, including profiles served by a shared gateway.

`compat.py` keeps three version-dependent Hermes adapters in one module:

| Hermes contract | Use |
|---|---|
| Current write origin | Recognize an automatic review, for its guidance and retry rule |
| File mutation targets | Detect `write_file` and `patch` edits to learning files |
| Native file-path resolution | Check the file Hermes would change |

The plugin checks all three contracts before registering. If any contract is unavailable, registration fails. The compatibility module does not import private learning writers, deleters, validators, or rollback functions.

## Limits

- The plugin is not a sandbox. It runs with the current user's permissions.
- It checks model-requested tool calls, not every internal or manual file write.
- Learning guidance can reduce unsupported USER facts where Hermes delivers it, but cannot prove the origin of every paraphrased statement. Natural-use testing still matters.
- If Curator has a terminal, its access uses a fixed list of read-only commands. Git commands are excluded because Git configuration and hooks can execute other programs.

Installation, verification, and removal instructions are in the main [README](../README.md).
