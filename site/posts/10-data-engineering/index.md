---
title: "Data engineering in 2026"
author: "James"
date: "2026-12-30"
summary: "Where data engineering has got to: Parquet in object storage, Iceberg tables, medallion layers, dbt on DuckDB, orchestration, serving, testing and running it, in nine posts."
hideBackToTop: true
tags: ["data-engineering", "lakehouse", "parquet", "iceberg", "duckdb", "dbt", "airflow"]
draft: false
hideHeader: true
math: false
---

Ten years ago, doing data engineering properly meant signing a warehouse contract or running a Hadoop cluster, and in either case having a team whose job was to look after it. Today the same architecture can be built from a bucket of Parquet files, a small catalog service and a query engine that you install with `pip`, and this series is about how that change came about and what the result looks like when you take it apart.

The series goes through the modern data stack one layer at a time, and for each layer it tries to explain what the layer is for, how it works inside, what it replaced and where it is still awkward to use. The argument that connects the posts is that the modern data stack now fits on a laptop: the pieces a large company runs (object storage, an open table format, a catalog, a transformation tool and an orchestrator) behave the same way at small scale, with nothing larger than a few containers, which means you can learn them by building something with them. That was never possible with a Teradata appliance.

---

## The posts

| # | Post | What it covers |
|---|---|---|
| 01 | [Where we are](01-where-we-are/) | From the nightly warehouse load to the lakehouse, and what actually changed |
| 02 | [Parquet](02-parquet/) | Inside the file: row groups, encodings, the footer, and why it suits S3 |
| 03 | [Tables and catalogs: Iceberg](03-iceberg/) | Making files that cannot change into a table that can, and what the catalog does |
| 04 | [Bronze, silver and gold](04-medallion-layers/) | What goes in each layer, and why every load should be a replacement |
| 05 | [Transformation: dbt on DuckDB](05-dbt-and-duckdb/) | A `SELECT` per table, run by an engine that is a library |
| 06 | [Orchestration](06-orchestration/) | Airflow, scheduling on data rather than on the clock, Dagster and Prefect |
| 07 | [Serving](07-serving/) | Why the application reads a database and not the lake |
| 08 | [Testing and data quality](08-testing/) | Testing the code before merge and the data on every build |
| 09 | [Running it](09-running-it/) | The same five services on a laptop, a small cluster and in the cloud |

The posts build on each other, although each one should make sense by itself if you only care about its topic. The posts on [Parquet](02-parquet/) and [Iceberg](03-iceberg/) are the most technical, and the one on [bronze, silver and gold](04-medallion-layers/) is the one I would recommend if you only read one, because its advice applies whichever tools you end up using.

## How the series works

Each post takes one layer and starts with the problem that layer solves and what people did before it existed. It then opens the layer up, and wherever I can I show real output and measure things (file sizes, bytes read, request counts, timings) instead of describing them. Each post also spends some time on what is wrong with the tool in question, because all of them have sharp edges and tutorials tend to leave those out.

The measurements come from a small pipeline I built on this stack, which loads time-series data from a few public APIs every day into about thirty tables. It is small on purpose, to the point where four weeks of data comes to 33 MB, because small data shows the mechanics just as well as large data does and has the advantage that you can inspect all of it.

The stack I used is one choice among several at every layer, and each post covers the alternatives alongside the tool I picked:

| Layer | What I used | Also covered |
|---|---|---|
| File format | Parquet | CSV and JSON for comparison, Lance, Vortex |
| Table format | Iceberg | Delta Lake, Hudi, DuckLake |
| Catalog | Lakekeeper | Polaris, Unity, Nessie, Glue, S3 Tables |
| Engine | DuckDB | Spark, Polars, cloud warehouses |
| Transformation | dbt | SQLMesh, plain Python |
| Orchestrator | Airflow 3 | Dagster, Prefect, cron |
| Serving | Postgres | Reading the lake directly, DuckDB in the browser |

## The mental model to carry forward

If you take only a few ideas away from the series, these are the ones I would want them to be:

1. **Storage and compute are separate.** The data is files in a bucket that you own, and an engine is something you point at those files, which means you can change your mind about the engine later without moving the data.
2. **A table is a list of files.** The table format keeps that list, and changing the list is the only way to change the table. Most of what is good about Iceberg follows from that one decision.
3. **Keep what the source sent.** If you store the raw data before doing anything to it, every layer above can be rebuilt when you find a mistake.
4. **Replace rather than append.** If each build covers one day and overwrites it, then a retry, a revision from the source and a backfill all become the same operation.
5. **Keep the orchestrator thin.** It should know what to run and when, while the work itself lives in plain functions that you can call from a test.
6. **Most data is small.** One machine with an in-process engine handles more than you would expect, so it makes sense to reach for a cluster only once you have measured that you need one.

## Further reading

- Martin Kleppmann, [*Designing Data-Intensive Applications*](https://dataintensive.net/), which is still the best book on the foundations
- Joe Reis and Matt Housley, *Fundamentals of Data Engineering*, a good map of the whole field
- Ralph Kimball, *The Data Warehouse Toolkit*, which is old but whose modelling advice has aged well
- Armbrust et al., [*Lakehouse: A New Generation of Open Platforms*](https://www.cidrdb.org/cidr2021/papers/cidr2021_paper17.pdf) (2021)
- Jordan Tigani, [*Big Data is Dead*](https://motherduck.com/blog/big-data-is-dead/) (2023)
- The [Parquet](https://parquet.apache.org/docs/file-format/) and [Iceberg](https://iceberg.apache.org/spec/) specifications, both of which are more readable than you might expect
