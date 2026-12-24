MG Smart Access RC2 — upgrade of RC1.1
=====================================
- Existing nine-section UI, both Russian and requested Uzbek Latin orthography.
- Simplified device inventory with explicit IP/port and entry, exit, or other
  position. Device type/state, archival, and TCP diagnostics are not tracked.
- Device credentials are optional and admin-managed. A blank password keeps the
  existing value; credentials are not used to contact hardware.
- Manual permit and event filters, report
  exports, audit filters and pagination, account reactivation.
- Device schema migration preserves people, users, events, event metadata, and
  device details while removing obsolete device fields and check history.
- Selftests use disposable databases; no real terminal is contacted.
- No physical access commands, recognition, camera streams, hardware event
  collection, card or biometric synchronization. No production acceptance.
- Back up the database before deployment. On failure, preserve the current
  database and do not overwrite it with a dump without explicit authorization.
