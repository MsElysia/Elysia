# Reporting a security concern

Please keep exploit details, keys, private records and identifying logs out of public issues, pull requests and discussions.

1. Open the [repository Security page](https://github.com/MsElysia/Elysia/security). If GitHub offers **Report a vulnerability**, use that private form.
2. If private reporting is unavailable, request a confidential channel from the maintainer through an existing trusted contact. If necessary, post only “Please provide a private reporting channel” in [the tracker](https://github.com/MsElysia/Elysia/issues/338). Withhold all technical details until the channel is confirmed.
3. In private, describe the affected revision, expected boundary, observed impact and a minimal synthetic reproduction. Redact secrets and identifiers. Avoid live testing against other people’s systems.

The project is experimental. No revision is represented here as production-approved. A public invitation cannot authorize security testing, live access or disclosure.

## Maintainer response

Acknowledge privately, evaluate exposure, limit access to the report and arrange a reviewed fix with a regression test. If credentials were exposed, the authorized owner should revoke or rotate them. Agree on disclosure timing before posting a sanitized public summary. Keep sensitive material out of public automation logs.
