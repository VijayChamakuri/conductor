Webhook payloads for `test/github.test.ts`, trimmed to the fields GitHub
documents for each event and the App reads. They are written to match
GitHub's documented payload shapes (`issues`, `issue_comment`); no real
App was registered to record them. Repository, user, and installation
values are placeholders, and the tests replace `repository.full_name` with a
per-run name so reruns do not share a daily limit.
