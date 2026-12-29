# Data Pipeline Reliability & Quality — who owns what

Sixteen tools that work as one system, one rule: **every capability has exactly one owner.** Other tools
may *read* an owner's output (through PAIF), but they do not compute the same
thing again. When two tools touch the same artifact (a dbt `manifest.json`, an
Airflow DAG file), they ask different questions of it, and this page says which.

Each tool runs on its own and writes PAIF. PyTaskWireCheck runs them as a team,
in any order, and merges what they write. No tool imports another.

## Which phase of the pipeline each tool covers

A data pipeline goes through the same phases whatever it runs on. Each tool
answers the question of one phase, and every phase has an owner.

| Phase | The question | Tool(s) | When it runs |
|---|---|---|---|
| 1. Code and design | Is the pipeline code structured the way we think, and what did this PR change? | CodeAtlas | On every PR |
| 2. Build and deploy | Will this DAG, dbt project or streaming job behave once deployed? | PyAirflowTester, PyDBTGuard, PyBeamGuard | In CI, before deploy |
| 3. Dependencies and exposure | Are the libraries, hosts and APIs the pipeline relies on safe? | PyDependencyCheck, PyDeepMesh, PyNetworkIntel, PyAPICheck | In CI and on a schedule |
| 4. Ingest | Did the data that arrived match its contract, on time, with consent? | StatGuardian (`validate`, `stream`, `consent`), PyStreamXL and PyWeatherEnriched as sources | On every load or window |
| 5. Transform | Are incremental loads, SCD2 history and batch/stream merges correct? | PyDBTGuard (configuration), StatGuardian (`scd2`, `unify`, data checks) | After every build |
| 6. Serve and activate | Is what reaches dashboards, exposures and reverse-ETL fresh, typed and allowed, and did every row reach its destination? | StatGuardian (freshness, types), PyDBTGuard (exposures, PII to exposures), PyReverseETL (rows sent, refused and held back at export) | Before data is used, and on every sync |
| 7. Operate | Is it fast enough, and what breaks if this fails? | PyPerfGuard, PyBlastRadius | On a schedule and after incidents |
| 8. Assure (across all phases) | Taken together, can we ship and trust this run? | PyTaskWireCheck | After any tool runs |
| Test data (supports 2 and 5) | Can we test without production data? | PySynthData | When fixtures are built |

Privacy runs through every phase rather than being one of them: PII in code
and logs (phase 2), consent on ingest (4), history and retention (5),
exposures (6), and erasure scope across all of them (8).

## How the family is structured

```mermaid
flowchart LR
  subgraph Tools["Each tool: one job, runs alone, writes PAIF"]
    direction TB
    CA[CodeAtlas] & AF[PyAirflowTester] & DG[PyDBTGuard] & BG[PyBeamGuard]
    API[PyAPICheck] & DEP[PyDependencyCheck] & DM[PyDeepMesh] & NI[PyNetworkIntel]
    SG[StatGuardian] & PG[PyPerfGuard] & BR[PyBlastRadius]
  end
  Tools -- "PAIF file, any time\n(PAIF_OUTPUT_DIR inbox)" --> INBOX[(Findings inbox)]
  Tools -- "run as tasks\n(assure run)" --> TW
  INBOX -- "assure collect" --> TW[PyTaskWireCheck]
  TW --> R[One report: JSON, SARIF, HTML]
  TW --> G{Gate: exit 0 / 1 / 2}
  TW --> O[OpenTelemetry trace]
  TW --> W[Webhooks, history, schedules]
```

Three rules hold the structure together:

1. **One contract.** Tools share no code and import nothing from each other.
   They agree only on PAIF (`schemas/paif-1.0.schema.json`), which each tool's
   tests validate against.
2. **Any order, any time.** A tool may run in CI, on a schedule or by hand;
   it drops its document in the inbox or is run by `assure run`. Nothing
   depends on another tool having run first. Merge is deterministic.
3. **Failure stays local.** A tool that crashes, writes nothing, or writes an
   unreadable file becomes a `TASKWIRE.TASK.NOT_SUCCEEDED`, `.PAIF.MISSING` or
   `.PAIF.INVALID` finding. Every other tool's findings are still merged, and
   the gate fails rather than passing on partial evidence.

What flows between them, so findings join up in one view:

- **Resource ids** name the same thing the same way (`dataset:orders`,
  `dbt.model:orders`, `airflow.dag:orders_daily`), and `same_as` relations
  link a tool's name to the shared `dataset:` name.
- **Lineage relations** (`upstream`, `downstream`, `exposure`) let the report
  show what a problem reaches, and compute erasure scope for personal data.
- **Trace context** (`TRACEPARENT`) puts every tool's findings on one trace.
- **Scope** (window, watermark, partition) keeps an incremental or streaming
  run's findings apart from the next window's.
- **Checks, counts and freshness** let PyTaskWireCheck enforce that required
  checks ran, reconcile row counts across tools, and score freshness.

## The tools, by layer

| Layer | Tool | Owns (one line) |
|---|---|---|
| Design time | PyAirflowTester | Airflow DAG and `airflow.cfg` static checks |
| Design time | PyDBTGuard | dbt project static analysis |
| Design time | PyBeamGuard | Beam / Flink / Spark job static analysis |
| Design time | CodeAtlas | Code architecture: components, call graph, PR architecture diff |
| Design time | PyAPICheck | Security of the APIs a pipeline exposes or calls |
| Runtime | StatGuardian | Quality of the data itself |
| Runtime | PyPerfGuard | Measured performance and regressions |
| Runtime | PyTaskWireCheck | Execution, and the team: merge, gate, score, history, triggers, telemetry |
| Impact | PyBlastRadius | Cross-system dependency graph and failure-cascade blast radius |
| Supply chain | PyDependencyCheck | Why each Python dependency exists, and whether it is used, licensed and healthy |
| Supply chain | PyDeepMesh | Vulnerability matching and SBOMs, all ecosystems |
| Supply chain | PyNetworkIntel | Hosts and services on the network, and their CVEs |
| Data | PySynthData | Synthetic test data |
| Data | PyStreamXL | Large Excel input and output |
| Data | PyWeatherEnriched | Weather and climate enrichment |
| Activation | PyReverseETL | Syncing warehouse tables to CRMs, marketing tools and webhooks, with consent re-checked per row |

Privacy decisions sit outside the family, in the privacy tools the family
calls: PyPrivacyCore classifies fields and holds declarations, PyConsent decides
consent, PyDSR executes data-subject requests. Family tools only *check against*
them; none keeps its own classifier, consent store or erasure logic.

## Capability map

| Capability | Owner | Others (read only) |
|---|---|---|
| DAG structure, operators, sensors, catchup, retries, idempotency of task code | PyAirflowTester | — |
| Airflow SLA *configuration* | PyAirflowTester | PyTaskWireCheck scores it |
| A DAG task that runs dbt points at models that exist | PyAirflowTester | — |
| dbt tests, coverage, test risk, failure prediction | PyDBTGuard | — |
| dbt incremental, snapshot, contract and freshness *configuration* | PyDBTGuard | — |
| Within-dbt lineage (which models, tests, exposures are downstream) | PyDBTGuard | PyBlastRadius ingests it as edges |
| Manifest drift between two dbt versions | PyDBTGuard | — |
| dbt / Beam query cost *forecasts* | PyDBTGuard, PyBeamGuard (each for its own engine) | — |
| Beam, Flink, Spark: hot keys, shuffle, state, windowing, checkpoints | PyBeamGuard | — |
| Code components, call graph, architecture diff in a PR | CodeAtlas | — |
| OpenAPI lint, active API tests, spec drift, observed-vs-declared traffic | PyAPICheck | — |
| Authorization reach: what an agent, token or MCP server can access | PyAPICheck | PyBlastRadius may show it; does not compute it |
| Datatypes, nullability, uniqueness, ranges, enums on real data | StatGuardian | PyTaskWireCheck enforces that it ran |
| Distribution drift and anomalies in data | StatGuardian | — |
| PII *found in data values* | StatGuardian (with PyPrivacyCore's classifier) | — |
| PII *declared or undeclared in a dbt project* | PyDBTGuard (with PyPrivacyCore's classifier) | — |
| PII written to logs or XCom by task code | PyAirflowTester | — |
| Consent coverage of rows | StatGuardian (with PyConsent's decisions) | — |
| DSR coverage of declared systems | StatGuardian (with PyPrivacyCore and PyDSR) | — |
| Erasure scope across tools | PyTaskWireCheck (from tools' lineage relations) | — |
| Late events, watermark lag, behind-watermark rows | StatGuardian | PyTaskWireCheck marks results provisional |
| SCD type-2 integrity in data | StatGuardian | — |
| SCD/snapshot *configuration* in dbt | PyDBTGuard | — |
| Merging batch and stream into one dataset | StatGuardian (`unify`) | — |
| Freshness *measured* from event times | StatGuardian | — |
| Freshness *declared* (dbt source freshness, run results) | PyDBTGuard | — |
| Freshness *score* and SLA gate across tools | PyTaskWireCheck | — |
| Row counts per stage | Each tool reports its own | PyTaskWireCheck reconciles them |
| Measured runtime, memory, regressions vs a baseline or Git revision | PyPerfGuard | — |
| Running tasks, cache, retries, history | PyTaskWireCheck | — |
| Merge, dedupe, gate, baseline, SARIF/HTML of the whole run | PyTaskWireCheck | Each tool may also write its own SARIF |
| Scheduling and webhooks (in and out) | PyTaskWireCheck | — |
| OpenTelemetry export of the run | PyTaskWireCheck | Each tool emits its own span when OTel is installed |
| Cross-system dependency graph (Terraform, Kubernetes, Airflow, OTLP, OpenLineage) | PyBlastRadius | — |
| The family's outputs joined into that graph (dbt manifest, PyAirflowTester's task-to-model wiring, PyDependencyCheck's `used_by`, CodeAtlas components, PyAPICheck's inventory, PyPerfGuard's benchmark resources), one node per PAIF id | PyBlastRadius | Each tool owns what its file says; PyBlastRadius only maps it |
| OpenLineage ingestion | PyBlastRadius | — |
| Failure-cascade simulation, criticality scoring | PyBlastRadius | — |
| Python dependency provenance (`why`, `trace`), unused packages, licences, health | PyDependencyCheck | — |
| Vulnerability matching (OSV), SBOMs | PyDeepMesh | — |
| Network hosts, services and their CVEs | PyNetworkIntel | — |
| Synthetic data generation and its fidelity score | PySynthData | — |
| Excel streaming read/write | PyStreamXL | — |
| An Excel file's columns, types and rows checked before it is loaded | PyStreamXL | StatGuardian checks the table after the load |
| Geocoding, historical weather, climate features | PyWeatherEnriched | — |
| Rows the enrichment could not fill, and why | PyWeatherEnriched | — |
| Rows a sync sent, refused, dead-lettered or held back by consent, erasure or restriction | PyReverseETL | — |
| Consent re-checked per row at export | PyReverseETL (with PyConsent's decisions) | StatGuardian measures consent coverage in the table |

## How each tool hands over its findings

Every tool below writes PAIF itself and, when `PAIF_OUTPUT_DIR` is set, drops
a copy in the inbox. The scope key is what a newer report from the same tool
and command replaces, so two commands, or two projects, never overwrite each
other's findings.

| Tool | Command | Rules | Categories | Scope key | Links to other tools through |
|---|---|---|---|---|---|
| StatGuardian | `validate --format paif` (also `scd2`, `consent`, `unify`, `privacy`) | `SG.*` | data_quality, data_drift, freshness, late_data, scd_integrity, schema_evolution, privacy, consent, dsr | partition, else `dataset:<name>` | `dataset:` ids |
| PyDBTGuard | `check --format paif` | `DBT.*` | test_reliability, test_coverage, data_quality, schema_evolution, freshness, late_data, scd_integrity, idempotency, privacy, consent, retention, cost, execution | `dbt.project:<path>` | `same_as dataset:`, `downstream`, `exposure` |
| PyAirflowTester | `scan --format paif` | `AIRFLOW.*` | orchestration, idempotency, performance, configuration, security, privacy, retention | `airflow.dags:<folder>` | `airflow.dag:` ids |
| PyAPICheck | `discover`, `diff`, `report`, `lint`, `active` with `--paif` | `API.*` | security, privacy, schema_evolution, configuration, execution | the input specs | `part_of api:<title>` |
| CodeAtlas | `diff --format paif`, `full --paif` | `ATLAS.*` | deployment_risk | source tree hash | `part_of file:<path>` |
| PyPerfGuard | `check --paif PATH` | `PERF.*` | performance, execution | the commit | `part_of` the resource in the benchmark's `resource =` |
| PyBlastRadius | `assess --findings DIR` | `BLAST.*` | blast_radius | — | reads every other tool's PAIF |
| PyBeamGuard | `analyze --paif` | `BEAM.*` | performance, cost, execution, configuration, security, idempotency, late_data | `beam.pipelines:<path>` | `upstream`/`downstream` to the BigQuery, Pub/Sub, Kafka or file ids its reads and writes name; `--resource` adds `same_as` |
| PyDependencyCheck | `check --format paif` | `DEPCHECK.*` | supply_chain | `python.project:<path>` | `pypi.package:` ids, `part_of python.project:`, `downstream` to the `airflow.dag:` ids and files that import the package, and to `--used-by` ids |
| PyDeepMesh | `audit --format paif`, `report --format paif` | `MESH.*` | supply_chain | `deps:<root>` | `pypi.package:` (and npm, cargo) ids shared with PyDependencyCheck, `part_of` the project |
| PyNetworkIntel | `scan --output paif`, `analyze --output paif` | `NETINTEL.*` | security, performance | `network:<target>` | `host:<ip>` ids; `--same-as HOST=ID` names the host as other tools know it |
| PySynthData | `generate --paif PATH` | `SYNTH.*` | data_quality, privacy | `synthetic.world:<schema>` | `synthetic.dataset:<entity>`, `part_of` the world |
| PyStreamXL | `check FILE` | `STREAMXL.*` | data_quality, schema_evolution, security, execution | `excel:<path>` | `excel.sheet:<file>!<sheet>`; `--dataset` adds `same_as dataset:` |
| PyWeatherEnriched | `enrich --paif PATH` | `WEATHER.*` | data_quality, freshness, execution | `weather:<path>` | `--dataset` makes the resource `dataset:<name>` |
| PyReverseETL | `execute --paif PATH` | `REVERSE_ETL.*` | execution, data_quality, privacy, consent, schema_evolution | `reverse_etl.activation:<id>` | `upstream dataset:<source table>`, `downstream reverse_etl.destination:<type>` |
| PyTaskWireCheck | `assure run`, `assure collect` | `TASKWIRE.*` | execution, data_quality, consent, freshness | — | merges everything |

All sixteen tools write PAIF. A tool or command that does not (an older
version, a tool outside the family) can still run as an `assure run` task,
where a failing exit code becomes a `TASKWIRE.TASK.NOT_SUCCEEDED` finding.
Every tool uses the same exit codes: 0 ok, 1 a finding at `--fail-on` or worse
(default `high`), 2 bad input or usage. In the gate tools, 2 also covers any run that
could not finish its check.

### The inbox

`pytaskwirecheck assure collect --inbox DIR` keeps the newest report per
tool, command and scope key. Older ones are counted as superseded. A report older than
`--max-age` is merged and flagged `TASKWIRE.INBOX.STALE`; a tool named with
`--expect` that never reported is `TASKWIRE.INBOX.MISSING`; an unreadable
file is `TASKWIRE.PAIF.INVALID` and everything else still merges.

### Fix-first order

PyBlastRadius reads the inbox (`pyblastradius assess --findings DIR`) and
writes one `BLAST.IMPACT` per graph node that other tools reported on: how far
a failure there reaches, its criticality, and which nodes it is the only input
of. The merged report then ranks every finding by severity, then by that
impact. A finding takes the impact of its own resource, a `same_as` name, or
the resource it is `part_of`, so a PyPerfGuard benchmark that measures a DAG
ranks with that DAG. Severity is never changed: impact only orders findings of
equal severity. PyBlastRadius does not count as a second tool in
correlations, because it reports on every node it knows.

### How the tools find each other

Every tool answers `<tool> family` (for example `statguardian family`,
`pyperfguard family --json`). From what is on the machine it shows which
family tools are installed, their versions and what each covers; which
pipeline phases none of them covers, and which tool would; and each tool's
newest report in the inbox, with its age, command and findings by severity.
The same view, without running anything, goes into every PAIF report as
`provenance.family`; `PAIF_FAMILY=0` leaves it out. `--json` prints the
`family-report/1` document; the command exits 2 only when `--inbox` names a
directory that does not exist.

How a tool counts as installed: its distribution is installed in the same
Python environment, or its command is on `PATH` and runs. With probing on
(the default for the command, never for the PAIF block), a command found
only on `PATH` is run with `--version`; one that cannot run (a stale install
whose interpreter is gone) is listed as broken with the reason and does not
cover anything. PyPerfGuard is a compiled binary and looks on `PATH` and next
to its own binary instead of in package metadata.

The tool list is data: `family/registry.json` here, shipped in each tool's
package as `_family.json`. The code that reads it is `family/_family.py`,
shipped as `_family.py` in every Python tool except PyDeepMesh, whose
repository rules forbid copying another repository's code: it has its own
reader for the same file and the same output format. PyPerfGuard compiles the
file in. `python family/sync.py` copies the list and the module into every
checkout; `python family/sync.py --check` fails when any copy differs. To add
a tool, add it to `registry.json` and to `TARGETS` in `sync.py`, then sync.

## Overlaps found, and how each is resolved

These were found by reading the code of the repos, not their READMEs (PyReverseETL's export path was read when it joined).

| Overlap | Where | Resolution |
|---|---|---|
| dbt test rules (missing tests, redundant tests, untested models) | PyAirflowTester `rules/dbt.py` and PyDBTGuard | PyDBTGuard owns them. PyAirflowTester deprecates the three rules and keeps only the DAG-to-dbt wiring check. |
| Unified dependency graph, blast-radius engine, graph drift, risk/health/failure prediction | PyAirflowTester `dependency_intelligence/` and PyBlastRadius | PyBlastRadius owns the cross-system graph. PyAirflowTester deprecates `dependency_intelligence` and stops emitting those results as PAIF. |
| OpenLineage run-event ingestion | PyAirflowTester `openlineage.py` and PyBlastRadius `openlineage.py` | PyBlastRadius owns it. PyAirflowTester deprecates its copy. |
| Blast radius in dbt | PyDBTGuard and PyBlastRadius | Different questions. PyDBTGuard lists dbt downstream nodes as PAIF relations and does not score them; PyBlastRadius owns scoring and cascade simulation. |
| "Blast radius" in API security graphs | PyAPICheck and PyBlastRadius | Different questions: PyAPICheck answers what a credential can *reach* (security), PyBlastRadius what *fails* when a node fails. PyAPICheck's security-graph results are not part of its PAIF output, so the two never meet in the merged report; if they are added, they should be named *access reach*. |
| OSV vulnerability scanning and SBOMs | PyDependencyCheck and PyDeepMesh | PyDeepMesh owns them for every ecosystem, Python included. PyDependencyCheck keeps `export` and `vex` for compatibility; they print a deprecation notice, and its `check` emits no vulnerability findings. Both use `pypi.package:<name>` ids, so a package that is vulnerable (PyDeepMesh) and unused (PyDependencyCheck) is one resource in the merged report. |
| Drift | StatGuardian (data), PyDBTGuard (manifest), PyAPICheck (spec), PyAirflowTester (graph) | Only StatGuardian uses the PAIF category `data_drift`. Manifest and spec drift use `schema_evolution`. Graph drift moves to PyBlastRadius with the graph. |
| Freshness | StatGuardian, PyDBTGuard, PyTaskWireCheck, PyWeatherEnriched | Measured, declared and scored are three different jobs; see the map. PyWeatherEnriched's `freshness` findings are about its source (rows newer than the weather archive), not the dataset's SLA. |
| Column types and nulls | StatGuardian, PyStreamXL | PyStreamXL checks an Excel file before it is loaded; StatGuardian checks the data in the table. Same check kinds, different input. |
| Cost | PyDBTGuard, PyBeamGuard, PyPerfGuard | Forecasts for their own engine (PyDBTGuard, PyBeamGuard) versus measurements (PyPerfGuard). |
| dbt `manifest.json` parsing | PyDBTGuard, PyBlastRadius | Both read it: PyDBTGuard to analyse dbt, PyBlastRadius to add dbt nodes to its graph. Reading the same file is not the same capability. |
| Airflow DAG parsing | PyAirflowTester, PyBlastRadius | Same as above: checks versus graph discovery. |
| Consent | StatGuardian, PyReverseETL | StatGuardian reports how many rows in a table have usable consent; PyReverseETL drops the rows that do not, at export. Measuring and enforcing are different jobs. |
| Validation before a sync | StatGuardian, PyReverseETL | StatGuardian owns the checks; PyReverseETL only calls it (`--statguardian-url`, `--validation-report`) and reports a block as `REVERSE_ETL.ACTIVATION.BLOCKED`. |

## How the boundary is kept

- **Categories say what kind of concern, not who owns it.** Several tools
  share a category on purpose when they look from different angles:
  PyDBTGuard flags `late_data` when a microbatch model has no lookback
  (declared), StatGuardian when rows actually arrive late (measured). What one
  tool alone owns is its rule prefix and the capability in the map above. The
  categories each tool emits are listed in the hand-over table; an automatic
  check that a tool stays within its list is planned, not built.
- **Rule id prefixes are unique**: `AIRFLOW.`, `DBT.`, `BEAM.`, `ATLAS.`, `API.`,
  `SG.`, `PERF.`, `TASKWIRE.`, `BLAST.`, `DEPCHECK.`, `MESH.`, `NETINTEL.`,
  `SYNTH.`, `STREAMXL.`, `WEATHER.`, `REVERSE_ETL.`.
- **Deprecated duplicates keep working** for existing users and print a notice
  that names the owner, so nobody loses a command, but the family has one answer
  per question.
