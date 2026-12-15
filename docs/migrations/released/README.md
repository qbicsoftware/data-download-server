# Released migration guides

This directory holds one operator-facing migration guide per released Data
Download Server version, named `v<major>.<minor>.<patch>.md` to match the Git
tag.

Each file is **immutable** once the release is published. Corrections go into the
next release's guide, not back into a released one.

## Current state

| Release | Guide |
|---|---|
| — | *(no released guides yet — the first release carrying a deployment change adds one)* |

For the upcoming (unreleased) version, see [`../NEXT.md`](../NEXT.md). For the
structure of the directory, see [`../README.md`](../README.md).

## Writing a released guide

At release cut, copy [`../NEXT.md`](../NEXT.md) here as `v<version>.md` and:

- set the header to `Previous version: <version>` / `Target release version:
  <version>` / `Status: released`;
- keep the per-change sections (what it does, who is affected, pre-flight,
  apply, verify, rollback, operator notes);
- add a release-wide pre-flight section at the top if the release needs one
  (maintenance window, announcement, backup);
- then reset `../NEXT.md` to a fresh template for the next release.

A released guide must be self-contained: every command, key name and URL example
an operator needs has to be in the file itself.
