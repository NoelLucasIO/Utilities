# hcp-mqe-search

Search Hitachi Content Platform (HCP) namespaces from the command line with the Metadata Query API:
find objects by name, folder, size, ingest time or custom metadata, list deleted objects, and summarize a
namespace by size, age and file type. Python 3.8+ standard library only, so it runs on air-gapped hosts
with nothing to install.

![Python 3.8+](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)
![No dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)
![Tested on HCP 10.1](https://img.shields.io/badge/tested_on-HCP_10.1-CC0000)

## Setup

1. **HCP side.**
   - System Management Console → Services → Search: enable the metadata query API and indexing (and
     indexing of custom metadata to search it).
   - Tenant: allow search.
   - Namespace → Services → Search: enable search and indexing. To search inside custom metadata, also
     enable **indexing of custom metadata** and **full custom metadata indexing**; without the last one,
     objects show as having custom metadata but its contents can't be searched.
   - User: **Read** and **Search** on the namespace.
2. **Settings file.** Copy the example and fill it in. It holds the password, so keep it private:

   ```bash
   install -Dm600 hcp.env.example ~/.config/hcp-mqe/hcp.env
   ```

   Set `HCP_HASH` to the account's password hash scheme in HCP: `md5` (HCP's default) or `sha256`
   (an option from HCP 10.1; earlier versions use MD5 only).
   **A wrong scheme fails exactly like a wrong password, and HCP disables an account after 5 failed
   logins.** If the first command fails with HTTP 403, check the settings before running it again.

Any setting can also come from an `HCP_*` environment variable or an option (`--tenant`, `--namespace`,
`--hash` …). Without `HCP_PASSWORD` you're prompted for it.

## Usage

```bash
# Find objects
hcp-mqe-search.py objects --name '*.pdf' --size-min 10MB
hcp-mqe-search.py objects --path /reports/2026 --ingested-after 7d --sort size --order desc
hcp-mqe-search.py objects --custom-metadata INV-4242 --format csv -o invoice.csv
hcp-mqe-search.py objects --custom-metadata-element department=finance
hcp-mqe-search.py objects --name '*.log' --count

# Deleted objects (and other operations)
hcp-mqe-search.py operations --type delete --since 30d

# One-pass summary of a namespace
hcp-mqe-search.py report
hcp-mqe-search.py report --format json -o report.json
```

Example report:

```
Namespace documents.finance: 7 objects, 17.48 MB

By size
  under 1 MB                  4 objects     494.82 KB
  1 MB - 10 MB                2 objects       5.00 MB
  10 MB - 100 MB              1 object       12.00 MB
  ...
Top 15 extensions by bytes
  gz                          1 object       12.00 MB
  jpg                         2 objects       3.48 MB
  ...
Deleted or purged in the last 30 days: 2 records, 200 B
```

### Criteria (`objects` and `report`)

Criteria are combined: an object must match all of them.

| Option | Matches | MQE criterion it sends |
|---|---|---|
| `--name PATTERN` | Object names, `*` wildcard (`*.pdf`, `report-*`) | `+objectPath:"*/PATTERN"` |
| `--path FOLDER` | Objects anywhere under a folder | `+objectPath:"/FOLDER/*"` |
| `--size-min`, `--size-max` | Size in bytes, or with K, M, G, T (binary units) | `+size:[min TO max]` |
| `--ingested-after`, `--ingested-before` | A date (`2026-12-01`, `2026-12-01T08:00:00Z`) or an age (`7d`, `12h`) | `+ingestTime:[from TO to]` |
| `--custom-metadata TEXT` | Words or a phrase anywhere in the custom metadata (`INV-4242`, `'Acme Test'`) | `+customMetadataContent:"TEXT"` |
| `--custom-metadata-element ELEMENT=VALUE` | `<ELEMENT>VALUE</ELEMENT>`, for one-word values | `+customMetadataContent:"ELEMENT.VALUE.ELEMENT"` |
| `--query 'RAW'` | Any MQE criteria, added as they are | `+(RAW)` |

With a namespace set, every query is limited to it (`+namespace:"namespace.tenant"`). Leave the namespace
out to search every namespace the user can search in the tenant.

### Output

`--format table` (default), `json`, `csv` or `ndjson`, to the screen or `-o FILE`. Results are written as
they arrive, so large result sets don't build up in memory. `--max N` stops early; `--page-size` (up to
10,000) sets how many results each request fetches.

`report` reads each matching object once and keeps only running totals, so it works on namespaces of
any size. It takes the same criteria, for example `report --path /archive`.

## Things HCP does that you should know

Found while testing against HCP 10.1:

- **No `AND` or `OR` keywords.** Mark each required criterion with `+` and each excluded one with `-`:
  `--query '+hold:true -size:[0 TO 1024]'`. A query written with `AND` runs but matches far too much.
  The script warns when it sees `AND` or `OR`.
- **No wildcard at the start of `utf8Name`.** `utf8Name:*.pdf` is rejected, which is why `--name`
  matches the end of `objectPath` instead.
- **Searching custom metadata by element works for one-word values only.** The API reference's
  `element.value.element` form (`department.finance.department`) matches `<department>finance</department>`,
  but values containing hyphens or spaces (`INV-4242`, `Acme Test`) are split in ways that don't match by
  element. Plain text search (`--custom-metadata`) finds them reliably; the script warns when an element
  value isn't a single word.
- **Operation queries leave out the last couple of minutes.** A deletion made just now shows up a few
  minutes later.
- **`disposition` isn't accepted as an operation type** (HTTP 400), so `--type` offers `create`,
  `delete`, `purge` and `prune`.
- **Recently written objects take a few minutes to become searchable**, while the index catches up.

## Security

- The password stays in the settings file, an environment variable or a prompt, never on the command
  line where `ps` would show it. The script warns if the settings file is readable by other users.
- HCP's certificate is verified against the system trust store, or `--ca-file` for a private CA.
  `--insecure` turns verification off and says so.
- Use an account with only Read and Search. Results contain object names and metadata, so protect the
  output files accordingly.

## Exit status

`0` success, `2` an HCP or connection error (the message says which), `130` interrupted.

## Tested on

HCP 10.1.1.14 behind an Ivanti vTM load balancer, with a test namespace of known objects: name, folder,
size, date, custom metadata (text and element), combined and raw criteria, sorting, paging of objects and operations, `--max`, CSV and JSON
output, the report totals, deleted-object records, and a wrong password (one clear error, one failed login).
