# Statewide and regional directories

Researched 2026-11-28 as an alternative to crawling each town's website.
Each source below was probed from this machine with plain HTTP requests.

- **Reachable**: it answered with real content.
- **Blocked**: it refused automated clients (403 or a bot challenge). The
  crawler does not try to get past a refusal or a challenge, so these stay
  out until they answer normally. Re-test them from the VPS: refusals that
  hit even a site's home page, as on every Socrata portal below, point to
  this machine's IP address rather than to the crawler.
- **JS only**: the page has no content without running its JavaScript.

## The best finds

### 1. CEQAnet (California environmental review register)

Now ingested by `src/ingest_ceqanet.py`.

<https://ceqanet.lci.ca.gov>, run by the Governor's Office of Land Use and
Climate Innovation. Every California public agency files its CEQA documents
here, so it covers every city and county in the state in one place.

- **Bulk export:**
  `https://ceqanet.lci.ca.gov/Search?StartRange=2026-11-01&EndRange=2026-11-25&OutputFormat=CSV`
  returned 1,367 filings for those 25 days in one 2.7 MB CSV.
- **Fields include:** SCH number, lead agency, document type (NOE, NOD, MND,
  ND, NOP, EIR), title, description, applicant or contact name and email
  and phone, cities, counties, parcel numbers, acreage, development type,
  local actions (rezone, general plan amendment, use permit, variance,
  subdivision), and the public review start and end dates.
- **Documents:** each filing's page (`/<SCH number>`) lists its PDF
  attachments (`/<SCH>/Attachment/<id>`) and offers them all as one zip.
- **For leads:** MND, ND, NOP and EIR filings with local actions such as a
  rezone or use permit are development applications on their way to a
  planning commission. NOE (exemption) filings are mostly road and utility
  work.

### 2. Statewide public-notice sites (zoning board, BOA and liquor-license hearings)

Each state's press association runs a site that collects the legal notices
printed in its newspapers. Towns must publish a notice before every
variance, special-permit and rezoning hearing, and many states require the
same for liquor-license applications. So these sites list zoning-board and
BOA hearings statewide, often weeks before the agenda appears on the town's
own site.

- **Platform:** most of them run on the same engine (usalegalnotice.com,
  ASP.NET), so one scraper would cover about 25 states. Search takes a
  keyword or exact phrase, a date range, and a county, city or newspaper.
- **Tested on Massachusetts:** the exact phrase "zoning board of appeals"
  over the last 14 days returned about 120 notices, around 5 per page.
  Each result shows the newspaper, the publication date and the opening of
  the notice: board, case number, hearing date and time, and application
  type ("application for two special permits").
- **Limit:** a notice's full text is behind a challenge ("You must complete
  the challenge in order to continue"), and the crawler won't solve one.
  Only the result snippets are usable. They are still enough to tell which
  town has which hearing on which date, and to send the crawler to that
  town's own agenda.
- **Before building:** read each site's terms of use, which every page
  links to.

| State | Site | Result |
|---|---|---|
| AZ | publicnoticeads.com/AZ | reachable |
| AR | arkansaspublicnotices.com | reachable |
| CA | capublicnotice.com | reachable |
| CO | publicnoticecolorado.com | reachable |
| FL | floridapublicnotices.com | reachable |
| GA | georgiapublicnotice.com | reachable |
| HI | statelegals.staradvertiser.com | reachable |
| ID | idahopublicnotices.com | reachable |
| IL | publicnoticeillinois.com | reachable |
| KY | kypublicnotice.com | reachable |
| MA | masspublicnotices.org | reachable (tested search) |
| ME | mainenotices.com | reachable |
| MN | mnpublicnotice.com | reachable |
| MO | mopublicnotices.com | reachable |
| MS | mspublicnotices.org | reachable |
| NC | ncnotices.com | reachable |
| NE | nepublicnotices.com | reachable |
| NJ | njpublicnotices.com | reachable |
| NM | publicnoticeads.com/nm | reachable |
| OH | publicnoticesohio.com | reachable |
| OK | oklahomanotices.com | reachable (press association page) |
| OR | publicnoticeoregon.com | reachable |
| PA | publicnoticepa.com | reachable |
| SC | sclegalnotice.com | reachable |
| SD | sdpublicnotices.com | reachable |
| TN | tnpublicnotice.com | reachable |
| TX | texaslegalnotices.com | reachable |
| UT | utahlegals.com | reachable |
| VA | publicnoticevirginia.com | reachable |
| WA | wapublicnotices.com | reachable |
| WI | wisconsinpublicnotices.org | reachable |
| WV | wvlegals.com | reachable |
| DE/MD/DC | mddcnews.com/public-notices | JS only |
| IA | iapublicnotices.newzgroup.com | JS only |
| MI | mipublicnotices.com | JS only |
| MT | montanapublicnotices.com | JS only |
| ND | newzgroup.com/northdakota | JS only |
| NY | newyorkpublicnotices.com | JS only |
| IN | indianapublicnotices.com | blocked (Cloudflare challenge) |
| LA | publicnoticeads.com/LA | blocked (Cloudflare) |
| NV | publicnoticeads.com/NV | blocked (Cloudflare) |
| KS | kansaspublicnotices.com | certificate fails verification |
| AL | alabamalegals.com | 404, moved |
| WY | publicnoticeads.com/wy | 404, moved |

The site list comes from the Public Notice Resource Center's survey of
statewide public-notice websites (pnrc.net, 2022).

## Environmental review registers

These are CEQAnet's counterparts in the other states that have their own
environmental review law.

| State | Register | What it holds | Result |
|---|---|---|---|
| CA | CEQAnet | every CEQA filing, CSV export (see above) | reachable |
| HI | Environmental Review Program, *The Environmental Notice* (planning.hawaii.gov/erp) | EAs and EISs, issued on the 8th and 23rd of each month | reachable |
| MN | EQB Monitor (eqb.state.mn.us/eqb-monitor) | weekly bulletin of environmental review documents and comment periods | reachable |
| WA | SEPA Register (Ecology) | every SEPA filing: DNS, notices of application, EISs; also published as a dataset on data.wa.gov | blocked (Azure gateway 403) |
| NY | Environmental Notice Bulletin (dec.ny.gov/enb) | weekly SEQR notices | blocked (Cloudflare challenge) |
| MA | MEPA Environmental Monitor (eeaonline.eea.state.ma.us) | ENF and EIR filings, issued twice a month | blocked (403) |
| MT | no statewide register: each agency posts its own MEPA documents | — | not pursued |

## Liquor-license applications

| State | Source | What it holds | Result |
|---|---|---|---|
| CA | ABC Licensing Reports, New Applications (abc.ca.gov/licensing/licensing-reports/new-applications) | applications taken each business day, plus a daily raw file of pending and active licenses | reachable |
| NY | SLA (sla.ny.gov): Public License Query | pending, active and inactive licenses; the law requires a daily-updated pending list | reachable |
| NY | "Current SLA Pending Licenses" on data.ny.gov | the same pending list as a dataset | blocked (Socrata 403) |
| TX | TABC Public Inquiry (tabc.texas.gov) | status of pending, active and inactive licenses | reachable |
| TX | "Pending Original New Primary and Subordinate License Applications" on data.texas.gov | new applications, marked Received or In Review, updated daily | blocked (Socrata 403) |
| IL | Chicago BACP, New Liquor License Applications (webapps1.chicago.gov) | applications received in the last six weeks | reachable |
| WA | LCB, new applications by city or county (licensinginfo.lcb.wa.gov) | new applications, approvals and discontinuances | JS only |
| FL | DBPR daily license status data | daily CSV of license status | blocked (Cloudflare challenge) |
| MI | MLCC licensing list: pending searches by local unit | pending applications | blocked (Akamai) |
| OH | Division of Liquor Control permit lookup (apps2.com.ohio.gov) | permit holders and the classes applied for | unreachable (connection error, both tries) |
| PA, NJ | none found statewide | NJ licenses are issued by each town; notices appear on njpublicnotices.com | — |

## Zoning boards, BOAs and county planning portals

The public-notice sites above are the only statewide source of zoning-board
and BOA hearings found. Beyond them, the sources are per city or county.

| Where | Source | Result |
|---|---|---|
| New York City | Board of Standards and Appeals (nyc.gov/site/bsa) | reachable |
| New York City | Zoning Application Portal (zap.planning.nyc.gov) | JS only (it has a JSON API behind it, not explored) |
| Clark County, NV | land use document search (clarkcountynv.gov/LandUseDocuments) | reachable |
| Salt Lake City, UT | planning petition lookup (slc.gov/planning/petition-lookup) | reachable |
| San Diego County, CA | Accela Citizen Access | JS only |
| Lexington-Fayette, KY | planning applications page | 404, moved |

Many cities and counties run their permit and planning cases on Accela
Citizen Access (also Tyler EnerGov and CentralSquare eTRAKiT). Each one is
set up differently, mostly searched by case number, address or parcel, and
often needs JavaScript. They suit a handful of high-volume counties, not
nationwide coverage.

## Suggested order

1. **CEQAnet ingester.** Built: `src/ingest_ceqanet.py`.
2. **Public-notice snippet search** for the reachable usalegalnotice states,
   on phrases like "zoning board of appeals", "board of adjustment",
   "variance", "special permit" and "liquor license", after checking the
   terms of use.
3. **Daily liquor lists** where reachable: CA ABC new applications, Chicago.
4. **Re-test the blocked sources from the VPS**, especially the Socrata
   datasets (NY SLA pending, TX TABC pending, WA SEPA), which would be the
   cleanest feeds of all if they answer there.
