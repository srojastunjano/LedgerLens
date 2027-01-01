# LedgerLens: lessons

Mistakes already made. Do not repeat them. After a new mistake, add one short rule here with its reason.

- **No planted-bug tests.** Do not put fake bugs in the code to see if the tests catch them. Took hours, while errors on real reports got through.
- **Real reports first.** If real data is available, try the change on all of it (read only) before inventing test cases.
- **Do not over-test rare made-up cases.** Test what real filings and real users can cause. Heavy attack tests only for online access, keys, the server and the owner's data.
- **A small feature must not block everything else.** One reviewer and normal tests per issue. Fix what gives wrong answers on real reports; write the rest down as an issue and move on.
- **Few agents at once.** At most 2, and only 1 if it is heavy. Running 3 or 4 slowed the Mac, used up the 5-hour limit and lost their work.
