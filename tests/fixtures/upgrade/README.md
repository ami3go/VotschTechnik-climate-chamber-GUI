# Upgrade fixtures: test data only

`d658332/` is a data directory written by an **older revision of this code**
(`main` d658332) with `generate_upgrade_fixture.py`, so a test can prove that a
new version opens data from the previous one.

Everything in it is throwaway and exists only here:

- `security/audit_hmac_key` is a random key generated for this fixture; it is
  needed so the test can verify the fixture's audit chain.
- `security/security.sqlite3` holds two accounts (`site_admin`, `lab_operator`)
  whose passwords are the literal test strings in `generate_upgrade_fixture.py`
  (public), and one expired session.
- None of these values has ever been used on a real installation.

Do not reuse them, and do not replace them with data from a real site.
