# Sensein group conventions on ORCD

Group-specific layer over the generic skill: which data trees are ours, who
grants access, and where things go so twenty people do not each hold a copy of
the same 15 GB model. Machine-readable twin: [assets/sensein.json](../assets/sensein.json),
loaded by `orcd_storage.py` (other groups: `--group-config` / `ORCD_GROUP_CONFIG`).

## Use the symlinks, not resolved paths

Anything written for the group uses forms valid for every member:

```bash
~/orcd/scratch                          # 1 TB personal flash
~/orcd/pool                             # 1 TB personal capacity
SCRATCH=$(readlink -f ~/orcd/scratch)   # resolve at runtime when a real path is needed
```

Never commit `/orcd/scratch/orcd/013/<user>`: the shard differs per person.
Group trees (`/orcd/data/satra/...`) are identical for everyone and safe to
write literally.

## Our data trees

| Tree | Project | Purpose |
| --- | --- | --- |
| `/orcd/data/satra/001` | lab-wide | per-user dirs under `users/<username>` |
| `/orcd/data/satra/002` | lab-wide | shared `models/`, `huggingface/`, `datasets/`, `projects/`, `cache/` |
| `/orcd/data/dandi/001`, `002` | DANDI | archive mirrors, `dandi-compute/`, `environments/` |
| `/orcd/data/linc/001` | LINC | per-member and shared imaging trees |

`abcd`, `sails`, `kiva` have no `/orcd/data` tree; their groups grant subtrees
inside the shared capacity and bcs flash filesystems.

All trees are setgid (`drwxrws---`): files inherit the project group. Use
`rsync -a`; never strip the group bit.

## Consolidated storage

Capacity is shared and over 90% full; deduplicate.

**Hugging Face cache**: `/orcd/data/satra/002/huggingface` (standard `HF_HOME`
layout). Never let tools default to `~/.cache` (200 GB home quota, 1 M inodes).

```bash
export HF_HOME=/orcd/data/satra/002/huggingface
```

**A shared cache can hold an incomplete snapshot**: `refs/` and most blobs
present, one weight file missing, every check short of loading passes. Before a
long array uses a cache you did not populate, load one model from it in a
`mit_quicktest` job.

**Pin models by commit hash, never `main`.** Resolve, then fetch and load with
`revision=`; record the hash next to the results.

```bash
SHA=$(git ls-remote https://huggingface.co/<org>/<name> refs/heads/main | cut -f1)   # no token needed for public repos
```

```python
from huggingface_hub import HfApi, snapshot_download
sha = HfApi().model_info("org/name").sha
snapshot_download("org/name", revision=sha)
model = AutoModel.from_pretrained("org/name", revision=sha)
```

**A fetch made via `main` (or any branch/tag) is redone with the committish.**
It leaves `refs/main` in the cache, which later resolves to whatever `main`
meant then. `cat $HF_HOME/hub/models--<org>--<name>/refs/main` gives the commit
actually received; re-fetch with `revision=<sha>` (blobs dedupe), switch the
caller to the sha, delete the `refs/main` file. Audit for leftovers:

```bash
find "$HF_HOME/hub" -path '*/refs/*' -type f
```

**Non-HF weights**: `/orcd/data/satra/002/models/<name>`. Check before
downloading anything large.

**Tool caches**: `/orcd/data/satra/002/cache/<tool>`, group-writable. Create
one once with `mkdir -p /orcd/data/satra/002/cache/<tool> && chmod 2775
/orcd/data/satra/002/cache/<tool>`. The setgid parent gives it the group; the
2775 adds group write, which setgid alone does not. Check here before fetching
anything a tool caches.

| Cache | Tool | Use |
| --- | --- | --- |
| `/orcd/data/satra/002/cache/senselab` | senselab | intended shared cache, **not yet created**: create it as above on first use; models it pulls via HF follow the rules above |
| `/orcd/data/satra/002/cache/structsense-ontologies` | structsense | all trusted ontologies, verified, with `ontologies.lock.json` (URL, sha256, version IRI per file), including 13 that no keyless source serves (BioPortal-only, other versions upstream, or unpublished), imported from earlier verified copies. `export STRUCTSENSE_ONTOLOGY_CACHE=/orcd/data/satra/002/cache/structsense-ontologies` |

A new shared cache or dataset gets a row here (and a key in
`assets/sensein.json`), so every member's agent finds it instead of fetching
its own copy.

**Containers and test sets**: the group's ORCD storage also holds shared container images (with checksums) and
test sets, each with a README beside it. Check there before building or downloading your own; for example, the
GROBID container that paper-kg uses for PDF reference lists, and the paper-kg PDF test set.

**Projects**: `/orcd/data/satra/002/projects/<project>`, or the project's own
tree (`/orcd/data/dandi/...`, `/orcd/data/linc/...`).

**Users**: `/orcd/data/satra/001/users/<username>`, created on first use, for
work worth keeping. Active job IO belongs on flash scratch.

**Runs vs environments**: Python environments and `UV_CACHE_DIR` on personal
`~/orcd/scratch` (1 M inodes: a few envs); runs on group flash scratch
`/orcd/scratch/bcs/<NNN>/<username>`, group-readable and closed to others
(`orcd_storage.py --setup` applies `chmod o-rwx`; job scripts `umask 027`).
Build environments in a `mit_quicktest` job, never on a login node.

**Datasets**: `/orcd/data/satra/002/datasets`, as archives or tar/WebDataset
shards, not loose files.

## Partitions open to satra's account (snapshot 2026-10-27)

Run `orcd_resources.py --gpus --idle` for today's answer; this table is the
shape it had, with the caps that decide placement.

| Partition | MaxTime | GPU nodes | Caps (group `GrpTRES` / yours `MaxTRESPU`) | Preempt |
| --- | --- | --- | --- | --- |
| `pi_satra` | 2 days | 1 x 4 H100, 1 x 8 A100 | group: 192 CPU, 2 H100, 4 A100, 6 GPU, 1500G | no |
| `ou_bcs_high` | 4 h | 2 x 4 H100 | you: 1 GPU, 32 CPU, 1 node | no |
| `ou_bcs_normal` | 1 day | 5 x 4 H100, 14 x 7-8 A100 | you: 8 H100, 8 A100, 16 GPU, 448 CPU | no |
| `ou_bcs_low` | 1 day | 9 x 4 H100, 19 x 6-8 A100 | you: 32 H100, 32 A100, 64 GPU | REQUEUE |
| `mit_normal_gpu` | 6 h | 13 x 8 H200, 10 x 8 B200 (containers fail), 53 x 4 L40S, 1 x 4 H100 | you: 2 GPU, 32 CPU, 515G | no |
| `mit_preemptable` | 2 days | most of the cluster (H200, B200 (containers fail), H100, A100, L40S, RTX Pro 6000, ...) | you: 4 GPU, 1024 CPU | REQUEUE |

Observed (2026-10-26/27):

- **`--test-only` dates are unreliable here.** pi_satra was predicted for
  December and started in 90 s.
- **pi_satra's GPU cap is per group.** Two of the lab's queued H100 jobs fill
  it even when the partition's H100 node has free GPUs.
- **ou_bcs_high starts fast but allows one GPU per user.** A second job queues
  behind your first.
- **mit_normal_gpu B200s were free when every H100/H200 queue was days deep,
  but containers fail on them** (`can't mount proc filesystem to /proc`; see
  [slurm.md](slurm.md#node-capabilities)). Use them for non-container work only.
  H200 nodes there are often `mix-` (planned) or under user reservations.
- **ou_bcs_normal H100 nodes are often `mix-`.** They look free and are not.

Order that worked for a 1-GPU container service: pi_satra -> ou_bcs_high
(H100, 4 h) -> mit_normal_gpu (H200 only, 6 h; exclude B200 nodes) ->
ou_bcs_normal; preemptable partitions only for work that survives a requeue.

## Getting access

WebMoira group membership, managed by the sensein admin team (not orcd-help).
`_mgrs` lists hold each project's managers.

| WebMoira group | Grants |
| --- | --- |
| [orcd_ug_pi_satra_all](https://groups.mit.edu/webmoira/list/orcd_ug_pi_satra_all) | lab-wide `/orcd/data/satra` trees |
| [orcd_ug_pg_dandi_all](https://groups.mit.edu/webmoira/list/orcd_ug_pg_dandi_all) | `/orcd/data/dandi` trees |
| [orcd_ug_pg_dandi_mgrs](https://groups.mit.edu/webmoira/list/orcd_ug_pg_dandi_mgrs) | DANDI managers |
| [orcd_ug_pg_linc_all](https://groups.mit.edu/webmoira/list/orcd_ug_pg_linc_all) | `/orcd/data/linc` tree |
| [orcd_ug_pg_linc_mgrs](https://groups.mit.edu/webmoira/list/orcd_ug_pg_linc_mgrs) | LINC managers |
| [orcd_ug_pg_abcd_all](https://groups.mit.edu/webmoira/list/orcd_ug_pg_abcd_all) | ABCD subtrees (capacity + fstor003 flash) |
| [orcd_ug_pg_sails_all](https://groups.mit.edu/webmoira/list/orcd_ug_pg_sails_all) | SAILS subtrees (capacity + fstor002 flash) |
| [orcd_ug_pg_kiva_all](https://groups.mit.edu/webmoira/list/orcd_ug_pg_kiva_all) | KIVA subtrees (capacity) |

WebMoira `orcd_ug_(pg|pi)_<owner>_<role>` feeds the on-cluster
`orcd_rg_<server>_(pg|pi)_<owner>` Unix groups that gate the mounts; `id -Gn`
on a login node is the ground truth for what has propagated. `orcd_storage.py`
prints which projects you can reach and the WebMoira list to ask about for the
rest.
