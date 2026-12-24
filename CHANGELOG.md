# Changelog

## Unreleased

## 0.8.5

What 0.8.4 got wrong:

- It did not load on Hermes 0.21.0, the version its README named. It imported a module that first shipped in Hermes 0.21.1. CI missed this because it ran on a Hermes development commit.
- It did not fully understand `operations`, the format Hermes tells models to use for skill edits. After one rejected skill write, it blocked every retry in that review, even after the right file was read again.
- Its private-key check did not cover every field of a skill edit, or PGP private key blocks.
- After a rejected edit of one skill file, it could allow a delete of the whole skill as the retry.
- On Hermes 0.21.2 and later, it gave the automatic review no guidance and never applied its retry rule there. Those releases do not call `pre_llm_call` for that review.
- After 256 sessions in one Hermes process, it blocked automatic learning in every new session until Hermes restarted.
- Its documentation claimed more than the plugin and Hermes do.

What changed:

- The plugin loads on Hermes 0.21.0 through 1.1.0, and CI runs on the released 0.21.0, 0.21.1, and 1.1.0.
- The retry rule works for `operations` calls as well as the older format. It covers every file in the call. A delete is allowed as a retry only after a rejected delete of the same skill.
- The retry rule now also covers the automatic review on Hermes 0.21.2 through 1.1.0. The guidance for that review is still missing on those releases, and the README says so.
- The private-key check reads every field that can be saved, in both formats, and knows PGP private key blocks.
- A broken character in a skill name or path no longer stops the check with an error.
- The plugin still keeps at most 256 records of automatic work, but a new one now replaces the one idle the longest, so learning never stops for lack of room. A new user turn no longer resets the retry limit of a review that is still running.
- Removed the skill-read restore. Automatic review never needed it, and it did not fix Curator on the older Hermes versions where the problem existed, unless the hook timeout was turned off.
- The file path resolver is imported from its current Hermes module.
- The README and architecture documents now say only what the plugin does, and that memory has no history or rollback in Hermes.
- Replaced the outdated architecture picture with a diagram in the text of the architecture document.

## 0.8.4

- Updated the background-review read marker to its current Hermes module.
- Added a compatibility check against deprecated Hermes import paths.
- Added the MIT License, author information, contribution guidance, repository CI, and private security reporting.

## 0.8.3

- Resolved the active profile home through Hermes, including profiles served by a shared gateway.
- Added per-profile installation guidance, a post-install verification message, and architecture documentation.
- Kept the plugin manifest compatible with the current Hermes installer.
- Replaced workspace-specific identifiers in portability tests.

## 0.8.2

- Rejected generated review content as the sole basis for a USER fact.
- Accepted autonomous USER learning only when a prior user message or independently verified source supports it.
- Preserved foreground learning and Curator ownership.

## 0.8.1

- Restored Hermes's native skill-read marker in the matching background tool context.
- Allowed one retry for the same skill owner and exact file.
- Blocked owner or file switching, MEMORY fallbacks, direct learning-file edits, and mutating Curator terminal commands.
- Stopped autonomous learning at state capacity instead of evicting active work.

## 0.8.0

- Registered guidance and policy checks before and after selected Hermes calls.
- Applied separate rules to foreground work, automatic review, and Curator maintenance.
- Kept Hermes's native tools as the only durable learning writers.
