---
title: "09 - Running it"
author: "James"
date: "2026-12-30"
summary: "What a lakehouse needs in order to run: the same five services on a laptop, on a small Kubernetes cluster and in the cloud, and what is still missing from mine."
tags: ["data-engineering", "kubernetes", "argocd", "docker", "s3"]
draft: false
hideHeader: true
---

The thesis of this series is that the modern data stack fits on a laptop, and this post provides the evidence for it by describing what actually has to be running, at three different sizes.

I should say at the outset that this is the least finished part of my own setup, and the final section lists what is missing from it.

| Section | You'll learn |
|---|---|
| [What has to run](#what-has-to-run) | Five services, and what holds state |
| [On a laptop](#on-a-laptop) | Docker Compose |
| [On a small cluster](#on-a-small-cluster) | Kubernetes on Raspberry Pis, with GitOps |
| [Things that bit](#things-that-bit) | Images, probes, logs, secrets |
| [In the cloud](#in-the-cloud) | The managed equivalent of each piece |
| [What is missing](#what-is-missing) | Backups, monitoring, auth, maintenance |

## What has to run

If you set the product names aside, a lakehouse consists of five things:

| Service | Job | Holds state? |
|---|---|---|
| **Object store** | Keeps the files | Yes. All the data. |
| **Catalog** | Knows which files are each table | Yes, in a database. Small and critical. |
| **Orchestrator** | Runs the jobs | Yes, in a database. Run history. |
| **Serving database** | Answers the application | Yes, but rebuildable from the lake |
| **A database for the above** | Postgres for the catalog and the orchestrator | Yes |

It is worth noticing what does not appear in that table, which is a query engine. There is no warehouse and no cluster of workers, because DuckDB runs inside the orchestrator's tasks and disappears when they finish. That absence is the main difference from a traditional setup, in which the engine is the largest and most expensive thing you have to operate.

The table also indicates what needs protecting. The object store and the catalog's database are, between them, the system. If you lose the orchestrator's history you lose some logs, but if you lose the catalog's database you are left with a bucket full of Parquet files and no record of which of them are current.

## On a laptop

For development, the whole stack is defined in a single Compose file:

```yaml
services:
  s3:              # S3-compatible object store
  create-bucket:   # one-shot: makes the bucket
  lk-db:           # Postgres for the catalog
  lk-migrate:      # one-shot: catalog schema
  lakekeeper:      # the Iceberg REST catalog
  serving-db:      # Postgres the dashboard reads
```

This gives four long-running containers, two of which are Postgres, and a short script then bootstraps the catalog and registers a warehouse that points at the bucket.

You may notice that there is no orchestrator in that list. When working locally I call the ingest and build functions directly, or run the backfill command. This is where keeping the DAG files thin, as recommended in [post 06](../06-orchestration/#keep-the-orchestrator-thin), pays off, because the pipeline does not need Airflow in order to run and so local development does not need Airflow either.

Every piece of configuration that differs between environments is an environment variable, including the S3 endpoint and keys, the catalog URL and the serving database URL, and the code itself is the same everywhere.

## On a small cluster

My "production" environment is a k3s cluster running on a few Raspberry Pis, consisting of a control node, a storage node with an SSD, and workers with 2 GB of memory each. It is a deliberately harsh environment, on the reasoning that if the stack runs there it will run anywhere.

This is what runs on it:

| Service | What I use | Notes |
|---|---|---|
| Object store | [Garage](https://garagehq.deuxfleurs.fr/) | S3-compatible, written in Rust, built for small self-hosted clusters. One node. |
| Catalog | Lakekeeper | One replica. 64 MB memory request. |
| Database | Postgres | One instance, with a database each for the catalog, Airflow and serving |
| Orchestrator | Airflow 3 | KubernetesExecutor: each task is its own short-lived pod |
| Deployment | ArgoCD | Everything above is installed from git |

### GitOps

Nothing on the cluster is installed by hand. The repository contains a directory for each application, and each directory holds an ArgoCD `Application` (which specifies the Helm chart and its version) together with a values file. A single root application points ArgoCD at that set of directories:

```yaml
# The app of apps: ArgoCD creates an Application from every infra/apps/<name>/application.yaml.
spec:
  source:
    path: infra/apps
    directory:
      recurse: true
      include: "*/application.yaml"
  syncPolicy:
    automated:
      prune: true
      selfHeal: true
```

After a one-time bootstrap, the cluster follows whatever is in git. Adding a service means adding a directory, and changing a memory limit means making a commit. If somebody edits the cluster by hand, the `selfHeal` setting puts it back the way git says it should be.

Deploying new pipeline code works in the same way. CI builds an image containing Airflow, the pipeline packages and the DAG files, and tags it with the commit hash, so that deploying consists of changing one line:

```yaml
images:
  airflow:
    repository: ghcr.io/.../airflow
    # A commit on the main branch that CI has published.
    tag: sha-f3a70e9a1c5c300241f86ee96070aeca475c11c3
```

This is slightly manual, and for a data pipeline I think that is a good thing, because the version that is running is written down in git and rolling back is a `git revert`.

### One pod per task

With the KubernetesExecutor, Airflow starts a fresh pod for every task and deletes it once the task has finished. On a small cluster this has a useful consequence, which is that when nothing is scheduled the pipeline uses no worker memory at all. The scheduler and the API server sit on the control node, and the workers remain idle until 03:00.

Parallelism is capped at two tasks, which works out at about one per worker, and each task pod is given a memory limit of 768 MB, which is the budget DuckDB has for building a day of data.

That figure is worth dwelling on for a moment, because it means that a transformation run which reads from object storage and commits Iceberg tables is budgeted at under 1 GB of memory on a Raspberry Pi, whereas ten years ago the same workload might well have been assigned to a Hadoop cluster.

## Things that bit

The first problem was **the Airflow image**. The official image with every provider included is about 2.5 GB. The slim image with the four providers that I need is much smaller, but using it means that Airflow and dbt have to be installed into a single Python environment, and they disagree about some of the dependencies they share. My fix was to resolve everything in a single `pip install` with constraints taken from both sides, and to run `pip check` afterwards so that the build fails if the result is inconsistent. The build also imports every DAG file, on the principle that a DAG which fails to import should break the build and should not appear as a missing DAG in the web interface the following morning.

The second was **health probes on slow hardware**. Airflow's health checks work by starting the Airflow command line, and on a Pi that takes longer than the 20-second timeout which the Helm chart uses by default. Kubernetes saw the timeout, concluded that the scheduler was dead and restarted it, and did so repeatedly even though the scheduler was perfectly healthy. Similarly, the API server takes over 80 seconds to start, while the chart allows 60. Both needed longer timeouts, and the general lesson is that default values are tuned for the hardware that the chart's authors happen to have.

The third was **task logs**. A task's pod is deleted when the task finishes, and its logs are deleted along with it, so the logs have to be written to the object store, from which the web interface reads them back. Without this, every failed task is a mystery. It is easy to overlook, because everything appears to work until the first time you actually need to read a log.

The fourth was **secrets**. GitOps wants everything to be in git, and secrets cannot be. I generate them once using a bootstrap script, which creates random passwords and keys inside the cluster and never writes them anywhere else, and the Helm values then refer to them by name. Several charts attempt to generate their own secrets using a Helm `lookup`, which ArgoCD is unable to run, so each of those charts has to be pointed at a secret that already exists. A proper setup would use Sealed Secrets or an external secrets manager, but for one person a script was sufficient.

The fifth was **the order of bootstrapping**. Airflow needs its database, which needs Postgres, which in turn needs a volume. ArgoCD applies everything at once and retries whatever fails, and that mostly works, provided that the retry limits are raised and a few jobs are moved from Helm hooks to ArgoCD sync hooks. The creation of buckets, keys, databases and roles is done by small idempotent jobs that run after every sync and leave alone anything that already exists. This is the lesson of [post 04](../04-medallion-layers/#replace-dont-append) applied to infrastructure, because once every step is safe to repeat, problems of ordering turn into retries.

## In the cloud

Nobody would run this on Raspberry Pis for a business. This is the same architecture with each piece replaced by a managed service:

| Piece | Self-hosted | Managed |
|---|---|---|
| Object store | Garage, MinIO | S3, GCS, Azure Blob |
| Catalog | Lakekeeper, Polaris, Nessie | AWS Glue, S3 Tables, Snowflake Open Catalog, Unity Catalog |
| Engine | DuckDB in a task | The same. Or MotherDuck, Athena, Snowflake, Databricks reading the same tables. |
| Orchestrator | Airflow, Dagster | MWAA, Cloud Composer, Astronomer, Dagster+ |
| Serving database | Postgres | RDS, Cloud SQL, Neon |
| Table maintenance | A job you write | S3 Tables and the big platforms do it for you |

The pipeline code does not change between the two columns, because it reads an S3 endpoint and a catalog URL from the environment. This is the practical benefit of the open formats discussed in [post 01](../01-where-we-are/), in that moving from a cupboard at home to AWS is a matter of configuration.

If I were doing this for a company, I would make the choices in roughly the following order. I would always use a managed object store, because I do not think anybody should be running their own storage for data that matters. I would use a managed catalog, because the catalog is small and critical and is where access control lives. I would use a managed orchestrator unless there was already a platform team in place to run one. For the engine, I would keep DuckDB inside tasks for as long as it coped, since it costs nothing when idle, and bring in something larger for whichever tables outgrew it.

What this leaves you running yourself is very little, and that is the change this series has been describing, because ten years ago the equivalent would have been a warehouse contract or a team of people looking after Hadoop.

## What is missing

The following are the things that stand between my setup and something I would be willing to call production.

- **Backups.** The object store is a single node with a single disk, and the catalog's Postgres is a single instance, so a failure of either would lose everything. At a minimum, the bucket should be replicated and a `pg_dump` of the catalog database should be taken and kept somewhere else.
- **Monitoring and alerting.** A failed task turns red in the Airflow interface and nobody is told about it, and metrics are switched off. This is the first thing a real deployment needs, ahead of everything else on this list.
- **Authentication on the catalog.** It accepts any request that comes from inside the cluster. That is tolerable on a private network, and it is the reason the dashboard was kept away from it in [post 07](../07-serving/).
- **Table maintenance.** There is no compaction and no snapshot expiry, and [post 03](../03-iceberg/#what-57-commits-did-to-a-table) showed where that leads.
- **Separate environments.** There is a local environment and there is the cluster, with no staging in between, so a bad model goes straight to the real tables, although Iceberg's snapshots do at least make that reversible.
- **Upgrades.** Every version is pinned, which is correct, but nothing reminds me to move them forward.

None of these is difficult, and together they are what "running it" really consists of. Drawing the architecture diagram takes an afternoon, whereas backups, alerts and upgrades take up the rest of the year.

To summarise, a lakehouse consists of an object store, a catalog, an orchestrator and one or two databases, with no query engine to operate. The same code runs on a laptop, on a cluster of Raspberry Pis and in a cloud account, with only the environment variables changing between them. GitOps suits a pipeline well because the version that is running is a line in git, and infrastructure steps benefit from being idempotent in the same way that pipeline steps do. The unglamorous work of backups, alerting and maintenance makes up most of the job, and it is the part that a demonstration tends to skip.

That brings the series to an end, and the [index](../) has a summary of the main ideas.
