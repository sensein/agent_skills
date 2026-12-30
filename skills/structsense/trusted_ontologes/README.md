# Trusted ontologies

These are the ontologies, which we call the "trusted ontologies", that are loaded
in our graph database for connecting assertion-evidence and materialization, and
that structsense uses **first** for concept mapping.

The ontology files (`.owl` RDF/XML and `.ttl` Turtle) are **not stored in git**. They
total ~400 MB, and claude.ai caps a plugin at 200 MB, so they are downloaded on demand
into a local cache; this directory keeps only `priority.md`, `sources.json` (the
acquisition log: source, submission, release, outcome) and this README.

## Getting the files (cache)

The files come from their publishers. They are not stored in git or as GitHub release assets, because a
growing list of ontologies does not belong in version control. [`../ontologies.json`](../ontologies.json)
lists, for every file, where its publisher serves it, and for a pinned file the sha256 its bytes must have.
Sources are tried in order:

| kind | what | needs |
|---|---|---|
| `obo_purl` | OBO Foundry PURL: a versioned release path for a pinned file, the latest otherwise | nothing |
| `github_release` / `github_raw` | the publisher's own GitHub release, or a file at a pinned commit or tag | nothing |
| `aberowl` | AberOWL's keyless mirror of BioPortal-hosted ontologies | nothing; `convert: robot` entries need ROBOT |
| `url` | another publisher URL (neuinfo.org, w3id.org, ...) | nothing |
| `bioportal` | the BioPortal submission | `BIOPORTAL_API_KEY` (sent as a header, never stored) |
| `linkml` | OWL generated from a LinkML schema at a pinned commit (the BICAN `cell_taxonomy` model) | LinkML `gen-owl` |

Coverage without a BioPortal key, as checked on 2026-12-15:
- **97 of the 111 earlier files** have a keyless source that serves the pinned bytes, or does after the
  recorded ROBOT 1.9.10 conversion (18 of them).
- **`cell_taxonomy.ttl` is generated.** It comes from the BICAN model at its pinned commit.
- **Five are other versions.** NPDX, EPIO, PROMOT, HNS and NEUDIGS are served only at another version.
  BioPortal comes first for them, and the keyless copy is used only with `STRUCTSENSE_ONTOLOGY_ACCEPT_NEW=1`.
- **Five are only on BioPortal:** COGMEMO, ECDO, LDA, MHIO and ONL-TASKS.
- **The three basal-ganglia taxonomies have no published copy.** `Human_BG.ttl`, `Macaque_BG.ttl` and
  `Marmoset_BG.ttl` are bkbit output. They can be regenerated from the HMBA final-release h5ad, or loaded with
  `import-local`. They are not enabled.
- **The four genome annotations have no published copy.** `annotation-*.ttl` are bkbit `gff2jsonld` output;
  `ontologies.json` names the source GFF of each. Generate them, or load them with `import-local`. They are
  unpinned and not enabled. `scripts/ait_nodes.py` reads them and the three taxonomies for the AIT mode.

How the cache works:
- **Location.** `${STRUCTSENSE_ONTOLOGY_CACHE:-${XDG_CACHE_HOME:-~/.cache}/structsense/ontologies}`, shared by
  all runs and projects.
- **Sensein on ORCD:** the lab cache is `/orcd/data/satra/002/cache/structsense-ontologies` (see the
  orcd-remote skill's `references/sensein.md`).
- **A lab-wide cache.** Point `STRUCTSENSE_ONTOLOGY_CACHE` at a group-writable directory so a lab fetches
  each ontology once. Set it up with `chgrp <lab group> DIR; chmod 2775 DIR`. Setgid is required, so new
  files keep the lab group. Do not set the sticky bit: refreshing a file replaces it, and the sticky bit
  forbids that for files another member owns. Lock files created before this change may be 644. If a member
  gets a lock error, run `chmod g+w DIR/.*.lock` once. Files, lock files and the lockfile are then written group-writable, so any member can use and
  refresh the cache.
- **Lockfile.** `ontologies.lock.json` in the cache records, per file:
  - the URL the file came from;
  - its sha256 and size, and its version IRI;
  - the conversion tool, if one was used, and the fetch time.

  Keep a copy of the lockfile with a result. `prefetch --lock <that file>` restores exactly those bytes, or fails.
  It replaces those files in the cache, so a project that needs its own versions should set its own
  `STRUCTSENSE_ONTOLOGY_CACHE`.
- **Integrity.** Pinned files are checked against their sha256. Unpinned files rely on HTTPS (OBO PURLs are
  fetched over https, but ChEBI's mirror redirects to plain http) and on the declared length. Pin a file
  (`pin NAME`) when its exact bytes matter.
- **Lazy.** `concept_mapping index` and `map` fetch only the enabled ontologies (priority.md) that are not
  cached yet. Each download goes to a temp file, then is hashed and moved into place atomically. Concurrent
  runs are serialized per file.
- **Pins.** A pinned file whose sources have all moved on fails with a message saying so. To take the new
  release, set `STRUCTSENSE_ONTOLOGY_ACCEPT_NEW=1` or pass `--accept-new`; the lockfile then marks the file
  `matches_pin: false`. A strict run, without the variable, fetches the pinned bytes again; `verify` lists such
  files as "another version than the pin". The same applies when a maintainer bumps a pin. A file marked `"pin": "none"` (e.g. `uberon.owl`, `pr.owl`) tracks its source's latest
  release.
- **Prefetch** (offline nodes, clusters, CI): `python -m scripts.ontology_cache prefetch --all`, or
  `prefetch cl.owl hp-base.owl`.
- **Seed from files you already have:** `python -m scripts.ontology_cache import-local <dir>`.
  - A pinned file is copied only when its sha256 matches; an unpinned one is copied as is.
  - Either way, the import is recorded in the lockfile.
  - This is also how the BioPortal-only files get into a cache without a key.
- **Inspect:** `python -m scripts.ontology_cache list | verify | lock | dir | path <file>`.
- **Precedence.** A file placed in this directory, or in the `directory` set in `concept_mapping.json`, takes
  precedence over the cache.
- **Offline with a cold cache.** The ontology is skipped with a warning that names `import-local`.
- **Maintainers:**
  - `discover` lists active OBO Foundry ontologies that are not in the manifest; `discover --ols` lists OLS4's.
  - `discover --add ID [--product FILE]` adds one, unpinned.
  - `pin NAME` pins a file at the bytes its lockfile records.
  - Add a priority.md row to use a new file.

## How structsense uses them

- [priority.md](priority.md) is the **only** place that says which files are used
  and in what order. Edit it to reorder, enable (`off` → a number) or add an
  ontology; no code or JSON change is needed.
- `python -m scripts.concept_mapping index` streams each enabled file once into
  `lexicon/<name>.tsv.gz` (key, IRI, prefix, match type, label) and one indexed
  `lexicon/lexicon.sqlite`. Only changed files are re-indexed; priority is applied
  at query time. `lexicon/` is regenerable and not committed.
- A term keeps the prefix of its namespace: OBO terms their OBO prefix, known
  namespaces the prefix registered in `default_ontology/ttl_config.json`, and a
  file's own terms the CURIE prefix of its row. Anything else is left
  unregistered and never mapped (`python -m scripts.prefixes check`).
- After changing priority.md or re-indexing, regenerate the list below with
  `python -m scripts.concept_mapping readme`.

## Ontologies

<!-- BEGIN generated: python -m scripts.concept_mapping readme -->

**43 enabled** for concept mapping, **73 disabled** (listed in priority.md as `off`). Priority, CURIE prefix and namespace come from [priority.md](priority.md); class counts from the last `index`.

| Priority | Name | File | Size | Prefix / namespace | Classes indexed |
|---:|---|---|---:|---|---:|
| 1 | `cell_taxonomy` | cell_taxonomy.ttl | 0.3 MB | BKE: `https://identifiers.org/brain-bican/vocab/` | 94 |
| 2 | `homba` | homba.owl | 15.7 MB | — | 5651 |
| 3 | `cl` | cl.owl | 66.0 MB | OBO prefixes | 18690 |
| 4 | `go_basic` | go-basic.owl | 118.1 MB | OBO prefixes | 38092 |
| 5 | `uberon` | uberon.owl | 95.9 MB | OBO prefixes | 25188 |
| 6 | `pcl` | pcl.owl | 167.6 MB | OBO prefixes | 36396 |
| 7 | `mondo` | mondo-simple.owl | 226.6 MB | OBO prefixes | 32109 |
| 8 | `hp` | hp-base.owl | 48.3 MB | OBO prefixes | 19944 |
| 9 | `chebi` | chebi-lite.owl | 183.4 MB | OBO prefixes | 218533 |
| 10 | `ncbitaxon` | ncbitaxon-taxslim.owl | 40.6 MB | OBO prefixes | 31798 |
| 11 | `nbo` | nbo.owl | 5.6 MB | OBO prefixes | 4542 |
| 12 | `mf` | mf.owl | 0.4 MB | OBO prefixes | 399 |
| 13 | `mfoem` | mfoem.owl | 0.6 MB | OBO prefixes | 622 |
| 14 | `mfomd` | mfomd.owl | 0.0 MB | OBO prefixes | 0 |
| 15 | `mp` | mp.owl | 101.2 MB | OBO prefixes | 34397 |
| 16 | `fbbt` | fbbt.owl | 120.3 MB | OBO prefixes | 28122 |
| 17 | `wbbt` | wbbt.owl | 9.4 MB | OBO prefixes | 6780 |
| 18 | `zfa` | zfa.owl | 7.4 MB | OBO prefixes | 3169 |
| 19 | `xao` | xao.owl | 3.9 MB | OBO prefixes | 1781 |
| 20 | `pr` | pr.owl | 1279.4 MB | OBO prefixes | 327402 |
| 21 | `nifstd` | nifstd-sub27.ttl | 0.0 MB | — | 0 |
| 22 | `npokb` | npokb-sub22.ttl | 0.9 MB | NPOKB: `http://uri.interlex.org/base/` | 2757 |
| 23 | `aba_amb` | aba-amb-sub1.owl | 0.7 MB | ABA-AMB: `http://mouse.brain-map.org/atlas/index.html#` | 913 |
| 24 | `nmobr` | nmobr-sub36.owl | 0.3 MB | NMOBR: `http://neuromorpho.org/ontologies/vertebrateH.owl#` | 272 |
| 25 | `brct` | brct-sub1.owl | 1.2 MB | BRCT: `http://www.semanticweb.org/ontologies/2009/9/Ontology1255357986125.owl#` | 1654 |
| 26 | `brain_cof` | brain-cof-sub2.owl | 0.1 MB | BRAIN-COF: `https://explaination.net/onto/tree-structure-brain-anatomy-FastSurfer#` | 125 |
| 27 | `cogat` | cogat-sub8.owl | 2.7 MB | COGAT: `http://www.cognitiveatlas.org/ontology/cogat.owl#` | 3786 |
| 28 | `cogpo` | cogpo-sub1.owl | 0.2 MB | COGPO: `http://www.cogpo.org/ontologies/CogPOver1.owl#` | 191 |
| 29 | `cno` | cno-sub8.owl | 0.2 MB | CNO: `http://purl.org/incf/ontology/Computational_Neurosciences/cno_alpha.owl#` | 219 |
| 30 | `nemo` | nemo-sub24.owl | 4.4 MB | NEMO: `http://purl.bioontology.org/NEMO/ontology/NEMO.owl#` | 1808 |
| 31 | `nidm_results` | nidm-results-sub2.ttl | 0.3 MB | NIDM-RESULTS: `http://purl.org/nidash/nidm#` | 150 |
| 32 | `neurobrg` | neurobrg-sub2.owl | 0.4 MB | NEUROBRG: `http://maven.renci.org/NeuroBridge/neurobridge#` | 667 |
| 33 | `onvoc` | onvoc-sub9.ttl | 0.4 MB | ONVOC: `https://w3id.org/onvoc/` | 754 |
| 34 | `bci_o` | bci-o-sub6.owl | 0.5 MB | BCI-O: `https://w3id.org/BCI-ontology#` | 71 |
| 35 | `ado` | ado-sub4.owl | 5.5 MB | ADO: `http://scai.fraunhofer.de/AlzheimerOntology#` | 1961 |
| 36 | `pdon` | pdon-sub1.owl | 0.8 MB | PDON: `http://www.semanticweb.org/ontologies/2011/1/Ontology1296772722296.owl#` | 631 |
| 37 | `pmdo` | pmdo-sub4.owl | 0.2 MB | PMDO: `http://www.case.edu/PMDO#` | 628 |
| 38 | `epso` | epso-sub8.owl | 1.4 MB | EPSO: `http://www.case.edu/EpilepsyOntology.owl#` | 2195 |
| 39 | `neo` | neo-sub90.owl | 1.3 MB | NEO: `http://www.semanticweb.org/danielhier/ontologies/2019/3/untitled-ontology-57/` | 1609 |
| 40 | `nddo` | nddo-sub10.owl | 0.2 MB | NDDO: `http://www.purl.org/NDDO/` | 184 |
| 41 | `nddrfo` | nddrfo-sub3.owl | 1.1 MB | NDDRFO: `http://www.semanticweb.org/NDDRFO#` | 855 |
| 42 | `nihss` | nihss-sub15.owl | 0.1 MB | NIHSS: `https://mre.zcu.cz/ontology/nihss.owl#` | 18 |
| 43 | `scio` | scio-sub2.owl | 0.3 MB | SCIO: `http://psink.de/scio/` | 298 |

<details><summary>Disabled rows</summary>

| Name | File | Why |
|---|---|---|
| `cl_basic` | cl-basic.owl | subset of cl.owl, which is enabled |
| `ad_cdo` | ad-cdo-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `ad_drop` | ad-drop-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `adar` | adar-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `admo` | admo-sub4.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `apaneurocluster` | apaneurocluster-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `asdpto` | asdpto-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `azdonto` | azdonto-sub1.owl | discovery candidate, not reviewed (BioPortal status: malformed) |
| `bcio` | bcio-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `bctt` | bctt-sub6.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `bt_ontology` | bt-ontology-sub3.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `bto_ontology` | bto_ontology-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `cabro` | cabro-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `cbo` | cbo-sub25.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `cogito` | cogito-sub3.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `cogmemo` | cogmemo-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `cto_ndd` | cto-ndd-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `ctx` | ctx-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `cxso` | cxso-sub2.ttl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `demlab` | demlab-sub1.ttl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `doid` | doid-sub675.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `dranpto` | dranpto-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `dreamdnpto` | dreamdnpto-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `drpsnpto` | drpsnpto-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `ecdo` | ecdo-sub1.ttl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `edem_connectonto` | edem-connectonto-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `emif_ad` | emif-ad-sub3.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `emro` | emro-sub12.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `ep` | ep-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `epilont` | epilont-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `epio` | epio-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `episem` | episem-sub8.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `eso_c` | eso_c-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `esso` | esso-sub5.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `fenics` | fenics-sub9.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `hns` | hns-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `lda` | lda-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `mdm` | mdm-sub5.owl | discovery candidate, not reviewed (BioPortal status: malformed) |
| `mepo` | mepo-sub6.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `mhio` | mhio-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `mhmo` | mhmo-sub9.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `mso` | mso-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `neio` | neio-sub3.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `nero` | nero-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `neudigs` | neudigs-sub1.ttl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `nifcell` | nifcell-sub15.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `nifdys` | nifdys-sub16.ttl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `nifsubcell` | nifsubcell-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `nio` | nio-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `nmosp` | nmosp-sub22.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `nnd_ch` | nnd_ch-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `nnd_nd` | nnd_nd-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `npdx` | npdx-sub8.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `nro` | nro-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `obi_iee` | obi_iee-sub1.owl | discovery candidate, not reviewed (BioPortal status: malformed) |
| `odnae` | odnae-sub3.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `onl_msa` | onl-msa-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `onl_tasks` | onl-tasks-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `ontoad` | ontoad-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `ontoparon` | ontoparon-sub9.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `ontoparon_social` | ontoparon_social-sub12.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `ontriscal` | ontriscal-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `partumdo` | partumdo-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `promot` | promot-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `sato` | sato-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `sdo` | sdo-sub4.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `sibo` | sibo-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `sl_dis` | sl_dis-sub2.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `sleep` | sleep-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `stmso` | stmso-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `sto_draft` | sto-draft-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `veo` | veo-sub1.owl | discovery candidate, not reviewed (BioPortal status: loaded) |
| `wweca` | wweca-sub4.owl | discovery candidate, not reviewed (BioPortal status: loaded) |

</details>

<!-- END generated -->
