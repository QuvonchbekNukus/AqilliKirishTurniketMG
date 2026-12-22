MG Smart Access RC2 — upgrade of RC1.1
=====================================
- Existing nine-section UI, both Russian and requested Uzbek Latin orthography.
- Expanded inventory, archived status, explicit IP/port, manual status separate
  from last TCP diagnostic, history, admin-only checks of a root-approved
  exact private IPv4 endpoint. TCP handshake only, no device payload.
- Record filters, archive restoration, manual permit and event filters, report
  exports, audit filters and pagination, account reactivation.
- Additive migration: existing tables/data remain; device_details/device_checks
  are added/backfilled. Old app remains compatible on rollback.
- Selftests use disposable DBs and mocked TCP; no real terminal is contacted.
- No physical access commands, recognition, camera streams, hardware event
  collection, card or biometric synchronization. No production acceptance.
- On failure after deployment, source files are restored; additive DB tables
  remain deliberately. A private pg_dump is retained; never overwrite a working
  database by restoring a dump without explicit authorization.
- To authorize one actual approved equipment endpoint only:
  sudo bash mgsa_rc2_upgrade.sh allow-device PRIVATE_IP TCP_PORT
  Then enter precisely that address on an equipment card as admin and click
  Verify connection. A reachable port does not validate the device, its API,
  credentials, actual presence, or physical lock operation.
