# Bonito regression harness (v0.1)

Compare a running production NoSketch Engine instance with a parallel candidate
through their **local Bonito CGI APIs**. Python 3.9+, standard library only.
This is a pilot compatibility harness, not a cutover authorization, replacement,
index compiler, load test, or backup-restore verifier.

## First run on the server

1. Confirm the current container names, immutable image IDs, ports and corpus
   mounts via the read-only [inventory procedure](../README.md). Independently
   verify that the candidate uses an isolated corpus and application-state copy.
   The two loopback endpoints must reach different containers; different ports
   alone do not prove this. Do not start/restart a container to run this test.
2. Run during low activity. Confirm no corpus updates or compilation are in
   progress; both instances should see the same corpus snapshot. Use a seed
   corpus known to be available in both and to contain the sample queries.
3. On the host, using its current checkout:

   ~~~bash
   cd /home/valdiss/github/HowTo_NoSketch
   git pull --ff-only
   python3 -m unittest discover -s upgrade/tests -v

   # Set these only after verifying the actual Docker port mappings.
   PROD=http://127.0.0.1:PORT_A/bonito/run.cgi
   CAND=http://127.0.0.1:PORT_B/bonito/run.cgi
   SEED=YOUR_TEST_CORPUS

   # Plan: validates parameters/configuration; NO network requests or report.
   python3 upgrade/validation/compare_instances.py \
     --production "$PROD" --candidate "$CAND" --seed-corpus "$SEED"

   # Execute the small smoke suite, after reviewing the plan.
   python3 upgrade/validation/compare_instances.py \
     --production "$PROD" --candidate "$CAND" --seed-corpus "$SEED" \
     --execute
   echo "Exit: $?"
   ~~~

   Replace **all** placeholders. Keep the existing HTTPS proxy untouched.
   It is not necessary to publish a candidate port or modify Nginx.

4. Inspect the private report, resolve schema/transport errors and differences,
   and record the real API versions and corpus snapshot details separately
   (using the inventory). If `first` or `corp_info` returns a different JSON
   dialect, capture only reviewed and redacted field/type information locally
   and adapt the parser. Never change production to satisfy the script.

## Wider suite

After smoke tests succeed, extend the private query matrix. Copy the example
outside the checkout and edit it to match actual attributes and corpus
content. Run the following in a terminal multiplexer if many corpora exist:

~~~bash
umask 077
cp upgrade/validation/query_cases.extended.example.json "$HOME/noske-query-cases.json"
# Edit privately; the example doc.title, lemma, and frequency query are
# illustrative, not verified attributes/queries for any particular LNB corpus.

python3 upgrade/validation/compare_instances.py \
  --production "$PROD" --candidate "$CAND" --seed-corpus "$SEED" \
  --scope full --cases "$HOME/noske-query-cases.json" --execute
~~~

`--scope full` enumerates the union of **API-visible** corpus IDs from both
instances, checks each common corpus's positional and structural attribute
names and reported sizes, and detects missing/extra corpora. It is not a
filesystem registry comparison: independently reconcile the API inventories
with the actual registry and access policy. All configured cases are checked
against the discovered IDs; no unverified corpus is queried. Smoke opens
only the seed plus explicitly configured case corpora. Full mode does **not**
automatically run concordances or frequency requests against every corpus;
assign explicit cases per corpus to obtain that coverage.

Default cap: 100 selected corpora, hard bound 300; maximum 100 configured
cases with at most 50 requested results per query. No parallel requests.
Default timeout: 30 seconds socket timeout (not a hard total deadline);
default 1-second minimum gap after each request to the same instance.
`--timeout` accepts 1–120 seconds, `--delay` 0.5–60 seconds. Up to 8 MiB
per response. A network/HTTP error stops the suite; no retries. A timeout
does not necessarily cancel CGI work already running. Queries may create
normal transient server caches/session state and consume CPU/I/O; server-side
corpus scanning is not bounded by the response-size limit. Avoid expensive
unbounded patterns and broad CQL. Do not execute live while the engine is busy.

## Case format

The JSON is an array of cases. Common keys:

- `id`: unique short identifier (letters, digits, dot, underscore, hyphen)
- `kind`: one of the four kinds below
- `corpus`: literal corpus identifier or `"$seed"` (default)
- `limit`: returned rows requested (1–50, default 5)
- `min_results`: minimum expected result count (default 1). Set to 0
  **only** for intentional empty-result checks. For concordances this is the
  minimum total hit count; for other methods the minimum returned rows.

| Kind | CGI method | Additional keys | Compared fields |
|---|---|---|---|
| wordlist | wordlist | attribute, pattern | term and absolute frequency pairs |
| concordance | view | cql, optional refs | total hit count, token position, sampled left/KWIC/right text, optional references |
| frequency | freqs | cql, criterion | block order, labels and absolute counts |
| metadata | attr_vals | attribute, pattern | returned structural-attribute values; completion marker when present |

For CQL use a token constraint beginning with `[`, not the CGI `q` prefix.
The runner adds the prefix and requests synchronous mode using both historical
parameter spellings (`async=0`, `asyn=0`). No arbitrary endpoint, opaque
stored query, raw URL, subcorpus creation/deletion, file upload, POST, or
authentication material is accepted. Use known, selective patterns. If either
instance ignores synchronous or result-size parameters, investigate rather than
assuming the comparison is conclusive.

The canonicalization compares selected fields exactly, tolerates ordering and
integer-string representation changes, and concatenates concordance segment
text to ignore harmless segmentation or display-class changes. It does not
remove diacritics, change case, round counts, ignore differing token offsets,
or silently accept missing required fields. Top-k ties, differing default
context, API ordering when a sample boundary changes, and schema evolution may
produce mismatches requiring human review. Timing is recorded once per
request for diagnosis, **not** a performance benchmark or pass threshold.

## Reports and exit codes

A new private directory outside the repository is created only with
`--execute` (defaults to `~/noske-validation-YYYYMMDDTHHMMSSZ/`).
Use `--output-dir /approved/private/new-directory` to choose another one;
the parent must exist, the final directory must not. Directory and
report modes are restricted to 0700 and 0600. The report contains case IDs,
corpus IDs, outcomes, differing projection field names, elapsed milliseconds,
coverage, endpoints' port numbers and a normalized case-configuration digest.
It never stores raw response bodies, corpus excerpts, full URLs, query text,
or HTTP/API exception messages. It is still sensitive infrastructure metadata.
Do not commit either the private case matrix or report to this public repo.
Use a redacted status summary instead.

| Exit | Meaning |
|---|---|
| 0 | All checks matched (or configuration-only plan accepted) |
| 1 | At least one data/schema/inventory difference, no errors |
| 2 | Invalid configuration, HTTP/API/schema error, incomplete verification, or report I/O failure |

A match compares the two implementations; it is not proof that both are
correct. A positive-result expectation prevents matching empty responses for
routine tests. A schema error or missing required field is never a successful
comparison. Preserve the baseline corpus snapshot and review query validity.
An aborted run has partial coverage; never treat it as a pass. If a local
process is killed before writing the report, rerun with a fresh directory.

## Acceptance gates still outside v0.1

- Reconcile registry and compiled-index files, verify corpus mounts and
  independent backup restoration using [the restore drill](../backup/RESTORE.md).
- Add representative actual morphological, structural, references, metadata,
  and frequency cases for every relevant corpus; verify the locally installed
  response dialect. Test subcorpora, collocations, extended context, Crystal
  UI, public Bonito API, and access controls separately.
- Validate persistent Bonito state, restart/recovery of **candidate only**
  under separate authorization, and repeatable performance baselines.
- Review cutover/rollback plan with IT, refresh backup and synchronize corpus
  data before a production proxy change. A successful comparison alone cannot
  authorize that change.

## Reference basis

Historical Bonito CGI method and result conventions (not a guarantee about
the two locally installed NoSketch versions):

- https://www.sketchengine.eu/documentation/methods-documentation/
- https://www.sketchengine.eu/documentation/api-documentation/
- https://www.sketchengine.eu/documentation/local-installation/

The `first` response selector keys (`Corplist`, `AttrList`,
`StructAttrList`, `Globals`) are based on historical Bonito conventions.
The actual deployed response fields must be verified by the first pilot.
All fixtures in the test suite are synthetic; no production data is included.
