# Safety

The page is a local tool that can delete data, so it must not be usable by anything but the person at the keyboard: other host names are refused, another website open in the same browser cannot add or delete, only JSON is accepted, it listens on 127.0.0.1 only, and a company name that contains HTML is shown as text.

## Sub-features

- `safe-host` a request with another `Host` name is refused (HTTP 400); `localhost` still works.
- `safe-content-type` a POST with content type `text/plain` is refused (HTTP 415) and stores or starts nothing.
- `safe-listen` the page listens on 127.0.0.1 only.
- `safe-origin` from a page on another origin, a JSON POST, a DELETE and a read of `/api/status` are blocked by the browser; a `text/plain` POST without CORS reaches the server but its answer stays opaque; nothing changes.
- `safe-html` a company name with HTML and script is shown as text, in the row and in the dialog, and nothing runs.

## How to get to it (user POV)

- A website the person has open in the same browser tries to call `http://127.0.0.1:8082/api/...`, or something else on the network reaches the port with another host name.
- A company whose name (from the SEC) contains characters such as `<` and `&` appears in the table and in the delete dialog.

## Driving it with web_check

Preconditions:

- SKILL.md Launch done, both doctors pass, and the run database has a company (run `add` first); the journey uses the company with the fewest documents.
- No SEC request is made.

- **Host and content type.** Run `wb --run <id> journey security`. `PASS  a request with another Host name is refused  [HTTP 400]` (a GET with `Host: evil.example`), `PASS  the host name localhost still works  [HTTP 200]`, `PASS  a POST with content type text/plain answers 415  [HTTP 415]` and `PASS  nothing was stored or started by the refused requests` (the run database view and the update state are the same as before).
- **Listening address.** `PASS  the page listens on 127.0.0.1 only (lsof)  [127.0.0.1:<port>]`.
- **Another origin.** The journey starts a second tiny web server on another local port, opens it in the browser and from there runs `fetch` against the isolated page: `PASS  the test page is on another origin`, `PASS  cross-origin POST json is blocked by the browser  [blocked (TypeError)]`, `PASS  cross-origin DELETE is blocked by the browser  [blocked (TypeError)]`, `PASS  cross-origin read the list is blocked by the browser  [blocked (TypeError)]`, `PASS  cross-origin text/plain POST reaches the server but its answer stays opaque  [answered 0, opaque]`. Console errors containing `CORS`, `ERR_FAILED`, `status of 415` or `Failed to fetch` are expected and tolerated; any other fails. `PASS  after the cross-origin attempts nothing changed in the run database or RAW_DIR`. Evidence `security/01-other-origin` lists each attempt's result.
- **HTML in a name.** The journey prints `INFO  SCAFFOLDING: the name of company <id> is changed by an UPDATE in the run database only, and restored afterwards`, sets the name to `<img src=x onerror="window.__pwned=1"><script>window.__pwned=2</script> &amp; "quoted"` and reloads: `PASS  a name with HTML is shown as text`, `PASS  no script of the name ran`, `PASS  no element was made from the name`; it opens the delete dialog: `PASS  the dialog also shows it as text` (heading `Delete <that text>?`), cancels, `PASS  no script ran after the dialog`. At the end `PASS  the name was restored`. Evidence `security/02-html-name-dialog`.
- **Proof.** `data/verify-evidence/<id>/web/security/`: the ARIA snapshot and screenshot of the other-origin page with the result of each attempt, and of the dialog with the HTML name.

## Gotchas

- The name change is verification scaffolding in the run database only; it is restored in a `finally` block even when a check fails. If the journey was killed, `ll --run <id> sql --feature web --step name "SELECT id, name FROM entities"` shows the odd name; cleanup drops the database anyway.
- The `text/plain` no-cors POST is expected to reach the server: only the answer is hidden from the other site, and the server answers 415 and stores nothing. That is why the check is "opaque", not "blocked".
- The server check is `Host`-based (`localhost` and `127.0.0.1` are allowed): a request to the page by another name must fail even though it comes from the same machine.
- The real page on 8082 is never driven. `tests/test_web.py::test_other_websites_cannot_use_it` covers the API side with a test client (not run by this skill).
