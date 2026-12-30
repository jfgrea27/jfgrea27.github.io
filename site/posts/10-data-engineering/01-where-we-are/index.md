---
title: "01 - Where we are"
author: "James"
date: "2026-12-30"
summary: "From the nightly warehouse load to Parquet files in a bucket: what changed in data engineering, and the stack the rest of the series takes apart."
tags: ["data-engineering", "lakehouse", "iceberg", "duckdb"]
draft: false
hideHeader: true
---

Data engineering is the job of getting data from the place where it is produced to a place where someone can ask questions of it. That description has not changed in thirty years, although almost everything about how the job is done has.

This page goes through that history fairly quickly, because the modern stack is easiest to understand as a series of reactions to what came before it, and then it lays out the stack that the rest of the series takes apart.

| Section | You'll learn |
|---|---|
| [The warehouse](#the-warehouse) | ETL, star schemas, and why it was built that way |
| [Hadoop and the data lake](#hadoop-and-the-data-lake) | Cheap storage, and what was lost |
| [The cloud warehouse](#the-cloud-warehouse) | Storage split from compute, ELT |
| [The lakehouse](#the-lakehouse) | Open files, open tables, any engine |
| [What actually changed](#what-actually-changed) | The four shifts worth remembering |
| [The example](#the-example) | The small pipeline the later posts measure |

## The warehouse

In the 1990s and 2000s a company typically had a set of operational databases (orders, billing, stock) and a single **data warehouse**, which was a large and expensive database from Oracle, Teradata or IBM that existed only so that analysts could query it.

Data moved from the operational databases to the warehouse through a process called **ETL**, which stands for Extract, Transform, Load. Every night a tool such as Informatica or SSIS pulled the day's rows out of the operational systems, cleaned and reshaped them on a server of its own, and then loaded the result into the warehouse. The order of those three steps was a consequence of cost: the warehouse was the most expensive machine in the building, so nobody wanted to spend its capacity on cleaning, and only finished, modelled data was allowed in.

The modelling usually followed Ralph Kimball's *The Data Warehouse Toolkit* (1996), which describes **fact tables** of events, such as a sale or a shipment, surrounded by **dimension tables** that describe those events, such as the customer, the product and the date. This arrangement is called a star schema, and it remains a good way to shape a table that people are going to query.

The approach worked, and a great deal of it is still running today, but it had three problems that shaped everything that came afterwards. The first was cost and lock-in, because storage and compute were sold as one appliance, so storing more data meant buying more of both from the same vendor, in that vendor's format. The second was that the schema had to come first: a table had to be designed before anything could be loaded into it, which meant that a new source needed weeks of work before anyone could run the first query against it. The third was that nothing raw was kept. Because the transformation happened before the load, a bug in the transformation meant the original data was gone, and the only way to recover it was to go back to the source and hope the source still had it.

That third problem comes back in [post 04](../04-medallion-layers/), because it turns out to be an easy mistake to repeat with modern tools.

## Hadoop and the data lake

Google published its paper on the Google File System in 2003 and the one on MapReduce in 2004, and Hadoop, which appeared in 2006, was the open-source implementation of both ideas: a file system spread across many cheap machines (HDFS), and a way of running one computation across all of them.

The idea that Hadoop brought to data engineering was the **data lake**. Storage had become cheap enough to keep everything, so people did: they put the raw files in first and worked out the schema later, at the point where the files were read. This was called *schema on read*, and it was the opposite of how the warehouse worked.

Hive, which came out of Facebook in 2008, put SQL on top of this by treating a directory of files as a table and using the names of its subdirectories as partitions:

```txt
/warehouse/sales/year=2014/month=03/part-00000.csv
/warehouse/sales/year=2014/month=03/part-00001.csv
/warehouse/sales/year=2014/month=04/part-00000.csv
```

That layout is worth remembering, because it is the direct ancestor of what we use today, and so is the file format that came out of the same period, Parquet (2013, from Twitter and Cloudera), which is the subject of [post 02](../02-parquet/).

What the lake lost was everything that a database had been providing without anyone having to think about it. A directory of files has no transactions, so a reader that arrived in the middle of a job could see half of a write, and there was nothing to stop two files in the same "table" from having different columns. On HDFS, renaming a directory was atomic, which hid some of these problems, but the same layout on S3 does not have that property, and the result was years of jobs occasionally reading corrupt or partial data. Many lakes turned into what people started calling data swamps, and on top of all that, keeping a Hadoop cluster running was a full-time job for a team.

## The cloud warehouse

Redshift (2012), BigQuery and Snowflake (generally available in 2015) took the warehouse and rebuilt it for the cloud. The important design change, which is clearest in Snowflake, was the **separation of storage from compute**. The data sits in object storage such as S3, while the compute is a cluster that starts when a query arrives and stops when the query finishes, so that it becomes possible to store a petabyte and pay for only an hour of compute a day.

Once the warehouse was cheap and elastic, the original reason for transforming data before loading it no longer applied, and so ETL turned into **ELT**: the raw data is loaded first and then transformed inside the warehouse using SQL. Tools such as Fivetran and Airbyte handled the extract and load, and dbt, which appeared in 2016, handled the transform and brought software engineering habits with it, such as keeping SQL in git, writing tests and declaring dependencies between models. This combination came to be called the *modern data stack*.

It was a large improvement, and for many companies it is still the right answer. The complaints about it were mostly about the bill, and about the fact that the data was still held inside one vendor's product: your tables lived in Snowflake's format, could be read only by Snowflake's engine, and were charged at Snowflake's price per query.

## The lakehouse

The lakehouse joins the two previous ideas together by keeping the files in object storage, as the lake did, while adding the guarantees of a warehouse on top of them. The name comes from a [2021 paper](https://www.cidrdb.org/cidr2021/papers/cidr2021_paper17.pdf) written by the founders of Databricks.

The piece that had been missing was the **table format**. Netflix built Iceberg, Databricks built Delta Lake and Uber built Hudi, and all three were built for the same reason, which was to make a pile of Parquet files in S3 behave like a single table with atomic commits, a schema that can change over time and a history of previous versions. [Post 03](../03-iceberg/) explains how that works.

The resulting stack looks like this:

```mermaid
flowchart TB
    E["Engines: DuckDB, Spark, Trino, Snowflake, Polars..."]
    C["Catalog: which tables exist, and where each one's current metadata is"]
    T["Table format (Iceberg): which files make up a table, right now"]
    F["File format (Parquet): columns, compressed, with statistics"]
    S["Object storage (S3): bytes"]
    E --> C --> T --> F --> S
```

Every layer in that diagram is an open specification, which means that any one of them can be swapped without touching the others. A Python script can write a table with PyIceberg and DuckDB can read it a moment later, even though neither program knows that the other exists, because the only thing they need to agree on is the format.

For a few years there was a real contest between Iceberg and Delta Lake, and it effectively ended in the summer of 2024, when Databricks bought Tabular (the company founded by the people who created Iceberg) and Snowflake open-sourced an Iceberg catalog in the same week. Since then AWS has built Iceberg tables into S3 itself and every engine of any significance reads the format, so the competition has moved up a layer to the catalogs.

## What actually changed

If I had to reduce the history above to the changes that matter most, I would pick four.

The first is that **storage and compute came apart**, initially inside the cloud warehouses and later completely. The data is now a set of files in a bucket that you own, and the compute is whatever you choose to point at those files.

The second is that **the formats are open**, with Parquet for files and Iceberg for tables, which means the data outlives the tool that wrote it. Changing the engine has become a matter of configuration, whereas changing a warehouse used to be a migration project that took months.

The third is that **the engine became a library**, which is the most recent shift and the one I find most interesting. DuckDB is an analytical database that runs inside your own process in the way SQLite does, so there is no server to run: after `pip install duckdb` you can query Parquet files in S3 from a laptop, a CI job or an Airflow task. Polars and DataFusion follow the same idea.

> **Gotcha: when the data does not fit on one computer.** There are three cases, and an in-process engine only fails in the last one.
>
> 1. **The table is bigger than memory.** This is fine, because the engine streams data through in small batches, reads only the columns it needs from S3, and spills to disk when it has to.
> 2. **The total workload is big, but it splits into pieces.** This is also fine, because many small processes can run side by side, for example one build per day.
> 3. **A single query needs more than one machine,** such as a join between two multi-terabyte tables. This needs a distributed engine: **Spark** for long, heavy batch jobs, **Trino** for fast interactive SQL on a cluster you run yourself, or **Snowflake** and **BigQuery** if you would rather pay for a managed warehouse.
>
> Because the tables are Iceberg, all of these engines can read the same data, so you can keep the small engine for most jobs and use a distributed one only where it is needed. [Post 05](../05-dbt-and-duckdb/#why-not-spark) has more on the limits.

The fourth is the recognition that **most data is not big**. Jordan Tigani, who helped to build BigQuery, wrote [*Big Data is Dead*](https://motherduck.com/blog/big-data-is-dead/) in 2023 and backed it with numbers showing that most companies have less data than they think and that most queries only touch the recent part of it. A modern laptop has more memory than a Hadoop node had in 2012, so although the distributed systems we built for scale are still needed at the top end, they are more than nearly everyone else requires.

Taken together, the third and fourth changes give the thesis of this series, which is that the modern data stack now fits on a laptop. The architecture that a large company runs (object storage, Iceberg, a catalog, dbt and an orchestrator) works at small scale with nothing bigger than a few containers.

It is also worth saying what did not change. Kimball's modelling advice still holds, and pipelines still fail at three in the morning for the same reasons they always did, because a source changed its format, or a job ran twice, or a day was skipped. A large part of this series is about those problems, since the tools have improved a good deal more than the problems have.

## The example

A series like this needs something concrete to measure, so the numbers and output in the later posts come from a small pipeline that I built on this stack. It pulls time-series data from a handful of public APIs once a day and builds tables for a dashboard and for training models. What the data is about does not matter for our purposes, but it does matter that the data misbehaves in the same ways that real sources tend to:

- **Days are local.** The source reports by business day in its own time zone, which means that twice a year a "day" is 23 or 25 hours long.
- **Data is revised.** Whatever was loaded yesterday may be different tomorrow, and this can go on for weeks afterwards.
- **Some data is late.** One of the feeds is published more than a week after the day it describes.
- **The API repeats itself.** A request for one day will occasionally return the same row twice, or include a row that belongs to the neighbouring day.

Any pipeline that reads from systems it does not control will run into all four of these sooner or later.

The pipeline, from the sources through to the gold tables and the things that consume them, looks like this:

```mermaid
flowchart LR
    A[Source APIs] -->|Python, daily| B[(bronze<br>raw JSON)]
    B -->|dbt on DuckDB| S[(silver<br>typed, de-duplicated)]
    S -->|dbt on DuckDB| G[(gold<br>joined, aggregated)]
    G --> U
    subgraph U [Consumers]
        direction TB
        AN[Analytics]
        ML[Machine learning / AI]
    end
```

The table below shows what each part runs on, and it doubles as the plan for the rest of the series:

| Layer | Tool | Post |
|---|---|---|
| Files | Parquet | [02](../02-parquet/) |
| Tables and catalog | Iceberg, with a REST catalog | [03](../03-iceberg/) |
| Layers | Bronze, silver, gold | [04](../04-medallion-layers/) |
| Transformation | dbt on DuckDB | [05](../05-dbt-and-duckdb/) |
| Orchestration | Airflow | [06](../06-orchestration/) |
| Serving | Postgres | [07](../07-serving/) |
| Tests | pytest, dbt data tests | [08](../08-testing/) |
| Deployment | Kubernetes, GitOps, self-hosted S3 | [09](../09-running-it/) |

It is a small system, in which four weeks of data across every table comes to 33 MB in the bucket, and I chose that size deliberately. Nothing in the architecture would need to change at a thousand times the volume apart from replacing DuckDB with a distributed engine, and because the formats are open, that replacement would not involve touching the data.

The next post starts at the bottom of the stack with [Parquet](../02-parquet/), the file format that everything else sits on.
