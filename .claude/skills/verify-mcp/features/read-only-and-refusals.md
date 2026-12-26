# Read-only and refusals

The server may only read. It connects as a login role that can `SELECT` and nothing else, it checks that role on every connection, and it refuses to start, with exit status 2 and a clear message, when the role is a superuser, can write, or cannot be reached with the password it has. Even when a session switches read-only mode off, the database's privileges still refuse every write.

## Sub-features

- `ro-role` shows the throwaway role is a plain login role with `SELECT` only.
- `ro-refuse-privileges` refuses to start when the role is a superuser, can create databases, can write a table, is a member of `pg_write_all_data`, or can create objects.
- `ro-refuse-password` refuses to start without a password, with a wrong one, and with an unknown role, with no secret in the output.
- `ro-recover` serves again once the role is repaired with `setup-reader`.
- `ro-writes` refuses every kind of write as the reader with `default_transaction_read_only` off, and changes nothing.
- `ro-cwd` starts from another working directory and finds its own project and settings.
- `ro-negative` shows these checks fail when the expectation or the condition is wrong.

## How to get to it (user POV)

- `python -m ledgerlens setup-reader` once, then the agent starts `python -m ledgerlens mcp`. Here: `ll reader-setup` and `mc`.

## Driving it with mc

Preconditions:

- SKILL.md Launch done (the throwaway role exists), `ll doctor` passes, and `ll sql --feature readonly --step counts "SELECT (SELECT count(*) FROM documents) AS documents, (SELECT count(*) FROM figures) AS figures, (SELECT count(*) FROM watchlist) AS watchlist"` is `8 | 100 | 2`.

- **The role.** Run `ll sql --feature readonly --step role "SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls FROM pg_roles WHERE rolname LIKE 'ledgerlens_verifyrd_%'"`: one row, the run's role, `True | False | False | False | False | False`. Run `ll sql --feature readonly --step privileges "SELECT has_table_privilege(r.oid, 'documents', 'SELECT') AS can_select, has_table_privilege(r.oid, 'documents', 'INSERT') AS can_insert, has_table_privilege(r.oid, 'documents', 'UPDATE') AS can_update, has_table_privilege(r.oid, 'documents', 'DELETE') AS can_delete, has_table_privilege(r.oid, 'documents', 'TRUNCATE') AS can_truncate, has_schema_privilege(r.oid, 'public', 'CREATE') AS can_create, has_database_privilege(r.oid, current_database(), 'TEMPORARY') AS can_temp FROM pg_roles r WHERE r.rolname LIKE 'ledgerlens_verifyrd_%'"`: `True` then `False` for every other column. (The default `ledgerlens_reader` role is not touched by this run.)
- **Refusals by privilege.** Each is `mc refuse CASE --feature refusals --step CASE`. The helper, as the owner, makes the role wrong, starts the real server as a plain process from another working directory with the run's environment and no input, checks, and repairs the role with the app's own `setup-reader`:
  - `superuser` (`ALTER ROLE ... SUPERUSER`): exit `2`, stderr `error: refusing to run: the role is a superuser; ...`.
  - `createdb`: `able to create databases`.
  - `writer` (`GRANT INSERT ON watchlist`): `the role can write to 1 tables or sequences`.
  - `write-all-data` (`GRANT pg_write_all_data`): `the role is a member of pg_write_all_data` (and a write count).
  - `create-in-public` (`GRANT CREATE ON SCHEMA public`): `the role can create objects in schema public`. Ends `RESULT: PASS` like the others: `setup-reader` takes `CREATE` on the schema and on the database back, so `after setup-reader the server serves again` passes without the helper repairing anything (if the helper prints `setup-reader did not take the grant back: revoked by hand`, that is a regression: report it).
  The other cases end `RESULT: PASS` with: exit code 2; the message; nothing on stdout (the channel the protocol uses); no password or database URL in the output; `setup-reader ran`; `after setup-reader the server serves again`; `server process exited when the client closed`. The superuser case uses the throwaway role raised to superuser, not the owner account: the check in the server is on the connected role's attributes, whoever it is.
- **Refusals by password and role.** `mc refuse no-password --feature refusals --step no-password`: exit `2`, `error: LEDGERLENS_READER_PASSWORD is not set. Run ...`. `mc refuse wrong-password --feature refusals --step wrong-password`: exit `2`, `error: cannot connect to the database as the reader role. Is the database running ..., has ... setup-reader been run, and is LEDGERLENS_READER_PASSWORD right?` (the server's own message does not say which part is wrong, and shows no password). `mc refuse no-role --feature refusals --step no-role`: the same connection message for a role that does not exist. No `.env` password leaks in: the helper sets the variable empty, and an empty value in the environment wins over `.env`.
- **A client sees the failure.** `mc call list_companies --feature refusals --step client-wrong-password --env LEDGERLENS_READER_PASSWORD=wrong-password`: exit `1`, `no answer: ...` and `FAIL  server started and answered`; the client could not use the server, and `RESULT: FAIL` is the expected verdict here (this is the broken-condition control, `ro-negative`).
- **Writes as the reader.** Run `mc write-attempts --feature writes --step attempts`. As the throwaway role, over a direct session started with `default_transaction_read_only=off` (the `SHOW` line says `off`): `connected as the throwaway reader role`, `it can read`, then `INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`, `CREATE TABLE`, `CREATE TEMP TABLE`, `DROP TABLE`, `ALTER TABLE`, `CREATE ROLE`, `ALTER ROLE self` (to superuser), `DROP DATABASE postgres` and `COPY ... TO` a server file are each refused with SQLSTATE `42501` (insufficient privilege); `GRANT INSERT ... TO PUBLIC` gives nothing; row counts of every table are unchanged; no table, role or file was created. `RESULT: PASS`. Confirm with the second view: `ll sql --feature writes --step still "SELECT (SELECT count(*) FROM documents) AS documents, (SELECT count(*) FROM figures) AS figures, (SELECT count(*) FROM watchlist) AS watchlist"` is still `8 | 100 | 2`.
- **Another working directory.** Every `mc` call and refusal starts the server with a new temporary working directory outside the project (the evidence of each step shows no project path) and the project's absolute Python, as `claude mcp add` registers it. They answer from the throwaway database named by the environment. Run `mc call list_companies --feature readonly --step other-cwd --expect 'companies#=2'` as the proof: `PASS`.
- **Negative controls: the checks can fail.**
  1. A wrong expectation on a refusal: `mc refuse no-password --expect-message "role is a superuser" --feature refusals --step wrong-expectation`: exit `1`, `FAIL  message says 'role is a superuser'`, `RESULT: FAIL`.
  2. A broken environment: the `client-wrong-password` step above exits `1` with `no answer`. So does an empty password: `mc call list_companies --feature readonly --step empty-password --env LEDGERLENS_READER_PASSWORD= --expect 'companies#=2'` (the empty value wins over `.env`).
  3. A role that is too powerful while a normal call is made: as the owner, make the role a writer with `docker exec ledgerlens-db psql -U ledgerlens -d ledgerlens_verify_<id> -c 'GRANT INSERT ON watchlist TO ledgerlens_verifyrd_<id>'`, then `mc call list_companies --feature readonly --step writer-role --expect 'companies#=2'`: exit `1`, `FAIL  server started and answered` (the server refused to start). Repair: `ll reader-setup --feature readonly --step repair` (`setup-reader` takes the grant back), then the call passes. Use the real run id in both names; the helper's guard allows only roles named `ledgerlens_verifyrd_<id>`: `ll guard --role ledgerlens_reader` prints `REFUSED` and exits 3.
- **Proof.** `refusals/` and `writes/` evidence: the exit codes, the messages, the repair and the unchanged counts. After `ll cleanup`, `ll sql` is gone with the database; the role is gone too: `docker exec ledgerlens-db psql -U ledgerlens -d postgres -c "select rolname from pg_roles where rolname like 'ledgerlens_verifyrd_%'"` lists none of this run's.

## Gotchas

- Refusal cases change the throwaway role and put it back with `setup-reader`; if a step is interrupted, run `ll reader-setup --feature readonly --step repair` (safe to repeat) before going on.
- The server's exit status 2 and its stderr message are checked with a plain process, not through the protocol: a client that cannot start the server only sees the connection close. `mc call` reports that as `no answer`.
- The owner account (`ledgerlens`) is a superuser; the server would refuse it exactly as it refuses the raised throwaway role, but the helper never uses the owner's password as the reader's, so that run is covered by the `superuser` case.
- `COPY ... TO` and `DROP DATABASE postgres` are attempted against the shared server: they are refused before they can act. The helper never runs them as the owner.
- A wrong-password check is only meaningful because the server requires a password (password authentication on the Docker port). If `wrong-password` ever exits `0` the database accepts any password: a finding about the database setup, not a pass.
- Covered by pytest, not run here: the 15 second server-side statement timeout (`statement_timeout`), `idle_in_transaction_session_timeout`, the role check on a revoked `TEMPORARY` privilege after creation, and the password reset by a second `setup-reader` (`tests/test_reader_role.py`).
