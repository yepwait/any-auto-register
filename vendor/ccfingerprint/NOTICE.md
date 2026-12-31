Vendored from https://github.com/HoneyMeta/ccfingerprint

- Version: 2.7.0
- Commit: 4dac13d5c0a04523d31396bdbc9fe42593c5e0c7
- License: MIT (see LICENSE)
- Files copied: `src/` and `package.json`
- Local addition: `bridge.mjs`, a small wrapper around the upstream
  deterministic `buildSheet` / `gradeSheet` / `scoreIq` exports.

The account manager only uses the sheet build/grade path. It does not call a
shared relay or attribute a shared endpoint's result to a specific account.
