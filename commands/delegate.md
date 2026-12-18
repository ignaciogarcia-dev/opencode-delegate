---
description: Implement a task by delegating the code to OpenCode while Claude plans and reviews
argument-hint: <task or path to a spec file>
---

Implement the task below. Delegate the implementation to OpenCode with the opencode-delegate tools;
you plan and review.

How to keep it cheap (this is where the savings come from):
- Use as few jobs as possible. Small or medium task: one `delegate` call. Split only when there are
  large, independent parts worth checking separately.
- Short briefs. The worker can read the repo and the spec on its own: point to the file, say which
  part the job covers, and add only the decisions, rules and edge cases you want fixed. Don't
  rewrite the spec.
- Pass `test_command`. Don't run tests before delegating, and don't rerun what the job already ran.
- Call `await_result` until the job is done. If a test fails or the summary shows a concrete
  problem, send it back with `follow_up`. Don't resend the task.
- Once at the end: run the tests and read `git diff` (skip vendored files). Open a file only if
  something in the diff calls for it.

If the tools are missing or the provider fails, say so; don't silently implement it yourself.
Don't commit, push or deploy. Finished is not approved until you've checked the tests and the diff.

Task: $ARGUMENTS
