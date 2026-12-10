# Known issues

This list records known issues and unverified risks; it is not an exhaustive
audit. Avoid launching or resuming sessions through `copilot-s` until the
remaining session-exit safety risks are resolved.

## Session identity and exit

- **Unverified resume target:** If the selected session disappears before its
  target is bound, the launcher can still attempt to resume it without a
  verified target. Native resume also accepts names and prefixes.
- **Conflicting CLI options:** Combining `--trust-folder` and `--session-id`
  can still launch Copilot rather than reject the conflict. One focused test
  fails for this case; avoid combining these options.
- **Interactive session switching:** In-process `/resume` can switch away
  from the launch target. The exit prompt identifies the launch target, not
  necessarily the last active session. This flow has not been verified with
  an interactive native CLI.
- **Concurrent filesystem changes:** Protection against all same-user
  filesystem races during session deletion has not been established.
- **Interrupted reporting:** Earlier review identified a risk of losing
  reports during interruption. See the 3.1.0 entry in `CHANGELOG.md`.
- **Report failures:** Report-save failures are warnings and do not block
  deletion. This is currently accepted behavior, not a confirmed bug.
- **Test evidence:** The tester reported one failing selector-conflict test;
  its raw output was unavailable to the test-quality reviewer.

The previous review also identified wrong-session deletion and stale
registry-entry risks. Target selection and registry revalidation were changed
in 3.3.1, but the remaining risks above and incomplete validation mean session
exit safety is not fully established.
