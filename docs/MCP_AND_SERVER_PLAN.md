# MCP and server plan

Proposal, 2026-12-30. Nothing here is built. `API_PLAN.md` is kept for later: REST and OpenAPI wait until a customer needs to connect their own software.

## 1. Goal

People the owner chooses add LedgerLens to their own AI with an address and a personal key. They can query the main SEC filings of up to 25 US companies at any time, even when the owner's Mac is off. If a company is missing they can add it from their AI, but nobody can delete one.

Done when:

1. A fresh Claude, given only the address, a key and the instructions, answers at least 7 of the 8 test questions in `API_PLAN.md` with sources.
2. A cancelled key stops working on the next request, and going over a limit is refused with a time to try again.
3. The owner's starting companies are loaded and checked, and a user can add another from their AI.
4. An agent can rebuild the server from the repo by following a guide.

## 2. Recommendation

**Run everything on one small server, not on several cloud services.**

- **Trial (3 people, a few companies):** Oracle's free server, $0.
- **If Oracle has no space or proves unreliable:** OVHcloud VPS-1, about $5 a month.
- **25 companies with regular users:** OVHcloud VPS-2, about $10 a month.

The same package runs on all three, so moving means setting up the new server and copying the databases and original files.

This replaces the Google Cloud Run and Neon design in `API_PLAN.md`. That design was chosen when the target was to fit in 1 GB for free. Twenty-five companies need about 3 GB, plus enough memory to search them quickly, and there a single server with a fixed price is cheaper and simpler.

**The trade-off:** we look after the server ourselves (updates, security, restarts). Automatic updates and a rebuild script keep that small, but it is not zero.

## 3. How big 25 companies are

Measured on 2026-12-30:

| | Passages |
|---|---|
| Johnson & Johnson | 21,515 |
| Eli Lilly | 18,423 |
| SpaceX (recent filer) | 6,033 |
| Anthropic (recent filer) | 5,509 |

The database is 383 MB, of which 97 MB is a search index nothing uses.

Estimated for 25 established companies:

| | Estimate |
|---|---|
| Passages | about 500,000 |
| Database | about 3 GB |
| Memory for comfortable search | 4 GB at least, 8 GB preferred |

Large banks file longer reports and could push this higher.

### Search speed

- At 100,000 passages, on the Mac: about 0.12 s across all companies and 0.05 to 0.07 s within one.
- At 500,000: about 0.6 s across all companies if it grows in proportion. A cheap server will be slower. **Not measured yet.**
- Asking about one company is much faster, so the MCP instructions should tell the AI to name the company whenever it can.

This is the main technical risk. It is settled by the search work in `STATUS.md` and a test on the real server.

## 4. Prices

Checked on 2026-12-30, before tax.

### One server

| Option | Memory / disk | Per month | Notes |
|---|---|---|---|
| **Oracle Always Free** | 12 GB / up to 200 GB, 2 Arm cores | **$0** | Often short of space. May take back servers it considers idle |
| **OVHcloud VPS-1** | 4 GB / 40 GB, 2 cores | **$5.35**, or $4.54 paid yearly | Weekly backup and 99.9 % availability commitment |
| **OVHcloud VPS-2** | 8 GB / 75 GB, 4 cores | **$10.00**, or $8.50 paid yearly | Same |
| Hetzner CX23 / CX33 | 4 GB / 8 GB | €5.99 / €8.99 | Good price, but shown as unavailable |
| Contabo, smallest plan | 8 GB / 100 GB | about €6 | Not confirmed; tied to a 24-month price |
| DigitalOcean | 4 GB / 80 GB | $24 | |
| AWS Lightsail | 4 GB / 80 GB | $24 | |

The OVHcloud yearly prices are from its site, which does not state the commitment. The monthly prices come from independent reviews, so confirm them at checkout.

### Separate services

| Option | Per month for 3 GB | Notes |
|---|---|---|
| Neon + Google Cloud Run | about $12 for 100 hours of use; about $78 if the database never sleeps | Price rises with use. Assumes 4 GB of database memory and Cloud Run within its free allowance |
| Supabase Pro | from $25 | Includes only 1 GB of memory. The MCP still needs somewhere to run |

### Other costs

- **Web address:** a free subdomain is enough for the trial. An own domain is usually $10 to $15 a year (not checked).
- **Security certificate:** free and automatic with Caddy.
- **AI use:** each user pays for their own AI. Search runs on our server at no extra cost.

### About Oracle's free server

- Oracle calls a server idle when processor, network **and** memory all stay below 20 % for 7 days. A database that keeps the data in memory should stay above the memory threshold, but this is not guaranteed.
- Oracle reduced the free allowance in 2026 and could do so again.
- Whether commercial use is allowed was not confirmed. Check the terms before charging anyone, or move to OVHcloud first.
- So: good for a trial, not for paying customers.

## 5. What we reuse

| Part of the current MCP | Action |
|---|---|
| The existing tools, their queries and sourced answers | Keep |
| Read-only database login, 15-second query limit, 40,000-character answers | Keep |
| Rule that filing text is data, never instructions | Keep |
| Rejection of unknown arguments | Keep. Limits can be added at the same point in the code |
| Runs only on the Mac (stdio) | Add online access. The installed library supports it, and a local prototype worked |
| New database connection per request | Change: share a small set of open connections |
| No cap on simultaneous work | Add a cap |
| Errors that mention setup commands | Change: simple messages for outsiders |
| `block_id`, which changes on reprocessing | Change: stable citations |
| Adding a company (`watch add`, download, process, index) | Keep the code; run it on the server in a separate loader |
| Keys, limits, usage records | Build |
| Tool to add a company | Build |

The local MCP keeps working as it does today.

## 6. Design

```
                 One server
                ┌───────────────────────────────────────────┐
users' AI ─────▶│ Caddy: secure address                     │
+ personal key  │   ↓                                       │
                │ MCP: keys, limits, tools                  │
                │   ↓ reads            ↓ adds a request     │
                │ Postgres: filings    Postgres: access     │
                │   ↑ writes           (keys, usage,        │
                │   │                   requests)           │
                │ Loader ◀─────────────┘                    │──▶ SEC
                │   + original files                        │
                └───────────────────────────────────────────┘
```

Four containers started with one Docker Compose file. The server holds everything: processed filings, original files, keys and usage. Only the secure web address is public. The database cannot be reached from the internet.

### Access

| Topic | Decision |
|---|---|
| Keys | One per person. Shown once; only a SHA-256 hash is stored |
| Managing them | `keys create NAME`, `keys list`, `keys revoke NAME` |
| Sending them | `Authorization: Bearer` header, never in the address |
| Without a valid key | Refused before any tool or search runs |
| Limits | 60 lookups a minute and 2,000 a day per key, to adjust after the trial |
| What counts | Each tool call. Connecting and listing tools are free |
| Over the limit | A clear message with the seconds to wait, so the AI can recover |
| Records | Key name, tool, time, duration and result size. Never the key or the question text |

Works with Claude Code and claude.ai. ChatGPT's website needs a login system (OAuth), so it comes later.

### Adding a company

1. The user asks for a company that is not there. Their AI calls `add_company` with the ticker.
2. The MCP saves the request and answers at once: loading has started, check again in a few minutes.
3. The loader confirms the ticker with the SEC, then downloads, processes and indexes the filings.
4. `list_companies` shows it as loading, ready or failed. Once ready, **every** user can query it.

| Topic | Decision |
|---|---|
| Time | Eli Lilly (812 documents) took about 8 minutes on the Mac. A cheap server will be slower; not measured |
| Already there, or being loaded | Nothing is loaded twice; the user gets its current status |
| Which companies | US companies that file 10-K and 10-Q reports. Others are refused with the reason |
| Limit per person | 2 new companies a day, to adjust after the trial |
| Total limit | 25. When full, new requests are refused and the owner is told |
| One at a time | Requests wait in line, so searches stay fast and the SEC limit is respected |

**Nobody can delete through the MCP.** There is no tool for it, and the MCP's database logins cannot do it: one only reads filings, the other only handles keys, usage and requests. Only the loader can write filings. The owner deletes companies directly on the server.

The limits also protect against a filing whose text tries to trick an AI into adding companies.

### Keeping data up to date

The loader checks the SEC for new filings once a day. The server's database becomes the only real one: the Mac's data is copied there once at the start, and the Mac is then used only for development. Copying it again later would erase companies added by users.

### Looking after the server

- Automatic security updates, and SSH access by key only.
- A daily copy of the keys, usage and requests to the Mac, and a weekly copy of everything. Filings can also be downloaded from the SEC again.
- A free outside check that warns the owner when the service is down.
- Every answer shows the date of the last data update.

## 7. Steps

| # | Step | Finished when |
|---|---|---|
| 1 | Automatic tests on GitHub | Tests and lint pass on every change |
| 2 | Stable citations | Reprocessing an unchanged document keeps its citations |
| 3 | Search for 25 companies | Speed is measured at 300,000 and 700,000 passages |
| 4 | MCP online | Claude Code connects over the network; shared connections, work cap and safe errors are in place |
| 5 | Keys and limits | The rules in section 6 hold, including under simultaneous requests |
| 6 | Server package and guide | An agent sets up an empty server by following the guide |
| 7 | Loader on the server | The Mac's data is copied once, daily updates run alone, and searches stay fast while it loads |
| 8 | `add_company` tool | A user adds a missing company and queries it later; limits hold; no user can delete |
| 9 | Instructions for users | A person can connect Claude in a few minutes |
| 10 | Trial with 3 people | Two weeks of real use, with their questions and problems recorded |
| 11 | Fill and check up to 25 companies | Main figures match the original filings, and search is still fast enough |

Steps 1, 2 and 3 can start now. Step 3 can run alongside 4 to 10.

## 8. When to grow

| Sign | Next step | Cost |
|---|---|---|
| Searches often take over 1 second, or memory is full | Larger server | about $10 a month |
| First paying customer | Paid server, tested recovery, alerts, terms of use | about $10 a month plus legal advice |
| Users ask for ChatGPT or self-service sign-up | Login system (OAuth) | Mostly building time |
| A customer needs to connect their own software | REST and OpenAPI, from `API_PLAN.md` | Same server |
| One server is not enough, or downtime becomes expensive | Managed database and a second MCP server | from about $80 a month, estimate |

## 9. Decisions for the owner

1. **One server instead of Google Cloud and Neon?** Recommended: yes.
2. **Start the trial on Oracle's free server?** Recommended: yes, moving to OVHcloud if Oracle has no space. If you would rather avoid a second setup, start directly on OVHcloud VPS-1.
3. **How should the 25 places be shared?** Recommended: the owner chooses about 15 and leaves 10 for users to add. Loading 25 at the start would leave no room.
4. **Which companies does the owner choose?** Needed before step 11.

If 1 is approved, the GitHub map needs updating: the Neon test, Google Cloud account, REST API and Terraform tickets change or go away.

## 10. Sources

- OVHcloud: [plans](https://us.ovhcloud.com/vps/), [monthly prices, independent review](https://bestusavps.com/reviews/ovh/)
- Oracle: [free limits and idle rule](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm), [2026 reduction](https://infoq.com/news/2026/07/oracle-cloud-free-tier-limits/)
- [Hetzner](https://www.hetzner.com/cloud/cost-optimized/), [Contabo](https://contabo.com/en/vps/), [DigitalOcean](https://www.digitalocean.com/pricing/droplets), [AWS Lightsail](https://aws.amazon.com/lightsail/pricing/)
- [Neon](https://neon.com/pricing), [Supabase](https://supabase.com/pricing), [Cloud Run](https://cloud.google.com/run/pricing)
- [Caddy certificates](https://caddyserver.com/docs/automatic-https)
- Keys in MCP clients: [Claude Code](https://code.claude.com/docs/en/mcp), [claude.ai](https://claude.com/docs/connectors/custom/add-unlisted.md)
- Size and speed: the local database and `data/bench-search/` (git-ignored)
