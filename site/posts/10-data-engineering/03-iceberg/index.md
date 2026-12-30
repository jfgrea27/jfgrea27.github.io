---
title: "03 - Tables and catalogs: Iceberg"
author: "James"
date: "2026-12-30"
summary: "Why a folder of Parquet files is not a table, how Iceberg makes it one, what the catalog is for, and what 57 small commits did to a real table."
tags: ["data-engineering", "iceberg", "catalog", "duckdb", "pyiceberg"]
draft: false
hideHeader: true
---

The [last post](../02-parquet/) ended on a limitation, which is that a Parquet file cannot be changed once it has been written. The tables in a pipeline, on the other hand, change every day: a day of data is loaded, then loaded again when the source revises it, and then perhaps loaded a third time during a backfill.

Something therefore has to turn a set of files that never change into a table that does. That something is called the **table format**, and the one that has become the standard is Apache Iceberg.

| Section | You'll learn |
|---|---|
| [A folder is not a table](#a-folder-is-not-a-table) | What goes wrong with plain Parquet in S3 |
| [How Iceberg works](#how-iceberg-works) | Metadata files, manifests, snapshots |
| [On disk](#on-disk) | The actual objects behind one table |
| [What you get](#what-you-get) | Atomic commits, time travel, hidden partitioning, schema changes |
| [The catalog](#the-catalog) | The one piece that is not a file |
| [Two writers, one table](#two-writers-one-table) | PyIceberg and DuckDB on the same catalog |
| [What 57 commits did to a table](#what-57-commits-did-to-a-table) | Delete files, small files, and maintenance I have not done |
| [The alternatives](#the-alternatives) | Delta Lake, Hudi, DuckLake, and the catalog options |

## A folder is not a table

The simplest kind of lake uses the Hive layout described in [post 01](../01-where-we-are/), in which there is a directory for each table, a subdirectory for each partition, and Parquet files inside those:

```txt
s3://lake/demand/day=2026-12-27/part-0.parquet
s3://lake/demand/day=2026-12-28/part-0.parquet
```

A reader lists the directory and reads whatever files it finds there. This is the simplest option available and plenty of lakes still work this way, but the trouble starts as soon as data has to be replaced. To replace 28 December, a job has to delete the old file and write a new one, and those are two separate requests to S3 with nothing connecting them. A reader that arrives between the delete and the write sees a table with a day missing, and if the job dies at that point the day stays missing. If the new data is spread across three files and a reader lists the directory after the first has landed, it sees a third of a day. Reversing the order so that the job writes first and deletes afterwards does not help either, because then a reader can see the day twice.

There are other problems with the layout as well, such as the fact that listing a large S3 prefix is slow, that every reader has to know how the directories are arranged, and that a column cannot be renamed without rewriting files. The missing atomicity is the one that matters most, though, because in a pipeline where every load is a replacement it would cause trouble daily.

## How Iceberg works

Iceberg's central idea is to stop listing directories altogether. It keeps an explicit list of the files that make up the table, and it makes changing that list the only way to change the table.

The list is stored as a small tree of metadata files:

```mermaid
flowchart TB
    C["Catalog<br>silver.readings → 00056.metadata.json"]
    M["Table metadata (JSON)<br>schema, partitioning, list of snapshots"]
    S1["Snapshot 85<br>manifest list (Avro)"]
    S2["Snapshot 86 (current)<br>manifest list (Avro)"]
    MF1["Manifest (Avro)<br>data files + their statistics"]
    MF2["Manifest (Avro)"]
    D1["data file .parquet"]
    D2["data file .parquet"]
    D3["data file .parquet"]
    C --> M
    M --> S1
    M --> S2
    S1 --> MF1
    S2 --> MF1
    S2 --> MF2
    MF1 --> D1
    MF1 --> D2
    MF2 --> D3
```

Working upwards from the bottom of that diagram, the **data files** are ordinary Parquet files that contain nothing specific to Iceberg. A **manifest** is a list of data files which records, for each one, its path, its partition, its row count and the minimum and maximum of every column. A **manifest list** represents one snapshot, in the sense that it is the set of manifests which together make up the table at a particular moment. The **table metadata** file contains the schema, the partitioning and the list of all snapshots, and says which snapshot is the current one. Finally, the **catalog** holds a single fact about each table, which is the location of its current metadata file.

A write proceeds in three steps. The writer first writes the new Parquet files, which no reader can see yet because nothing points at them. It then writes a new manifest for those files, a new manifest list that includes the old manifests together with the new one, and a new metadata file. Lastly it asks the catalog to move the table's pointer from the old metadata file to the new one.

That last step is the commit, and it is the only step that changes what readers see. It is implemented as a single compare-and-swap, meaning that the catalog is asked to move the pointer to the new file only if it is still pointing at the old one. If another writer got there first, the swap fails and the losing writer retries on top of the new state. Readers therefore see the table either as it was before the write or as it is after it, and never in an intermediate state.

Every file in the tree is immutable in the same way that the Parquet files are, so the only thing in the whole system that can be modified is the pointer held by the catalog.

## On disk

To make this concrete, here is a real table called `silver.readings`, which holds the 15-second sensor series from the last post and was written one day at a time. It lives under a single prefix that is named after the table's UUID and not after its name, which means that renaming the table does not require moving anything:

```txt
s3://lake/iceberg/01a2c486-5bf0-76b5-8c99-fa11f0d7ee6e/
    data/measurement_date_month=2026-12/01a2c486-5bff-710f-b27f-6cefb0578b6e.parquet
    data/measurement_date_month=2026-12/01a2c486-6180-7a57-b85a-cc79e19f844d.parquet
    data/measurement_date_month=2026-12/17f2b883-aa30-47e0-83c8-373208c84b24-deletes.parquet
    ...
    metadata/00056-01a2c48d-23d8-75ac-ab9d-20f67a7d33eb.gz.metadata.json
    metadata/snap-879106721893467368-ac9b97d8-68f6-448a-b052-1b67900bac6f.avro
    metadata/a740b130-d8f4-47a3-b3c6-d2a7d83abc8f-m0.avro
    ...
```

The file `00056-….metadata.json` is version 56 of the table metadata, the `snap-….avro` files are manifest lists with one for each snapshot, and the files ending in `-m0.avro` are manifests.

PyIceberg can show what these files contain, which saves us from parsing Avro by hand:

```python
table = catalog.load_table("silver.readings")
print(table.schema())
print(table.spec())
```

```txt
table {
  1: measurement_date: optional date
  2: dataset: optional string
  3: measurement_time: optional timestamptz
  4: frequency: optional double
}
[
  1000: measurement_date_month: month(1)
]
```

The numbers in this output are worth noticing. Every column has an **ID**, and the partition spec refers to column `1` and not to the name `measurement_date`. The data files store these IDs as well, and that is what makes renaming a column safe: the name changes in the metadata while the ID stays the same, so older files continue to be read correctly. In the Hive layout, a rename meant rewriting every file.

Calling `table.inspect.files()` gives the list of data files along with their statistics, which is the content of the manifests:

```txt
                                 file_path  record_count  file_size_in_bytes                        partition
 …/01a2c486-5bff-710f-b27f-6cefb0578b6e.parquet     5760               49500  {'measurement_date_month': 683}
 …/01a2c486-6180-7a57-b85a-cc79e19f844d.parquet     5760               49403  {'measurement_date_month': 683}
 …/01a2c486-670c-7dc4-ad74-ffaa1b333e77.parquet     4952               43114  {'measurement_date_month': 683}
```

There is one file for each day, with 5,760 readings in most of them (four readings a minute), and the partition value `683` is December 2026 expressed as a number of months since January 1970.

This is the same technique as the Parquet footer, applied one level higher. The footer records a minimum and maximum for each row group so that a reader can skip row groups, and the manifest records a minimum and maximum for each file so that a reader can skip whole files without opening them. A query for a single day reads the manifests, finds the one file whose range covers that day, and fetches only that file.

## What you get

The feature that matters most for a batch pipeline is **atomic replacement**. In PyIceberg, replacing one day of a table looks like this:

```python
table.overwrite(new_rows, overwrite_filter=EqualTo("load_day", day.isoformat()))
```

This deletes the rows for the given day and adds the new ones as a single commit, so a reader sees either the previous version of that day or the new one. It also means that running the same load twice produces the same table as running it once, which is a property that a whole pipeline can be built around, and [post 04](../04-medallion-layers/) explains why that is so valuable.

Iceberg also provides **time travel**, because old snapshots remain readable until they are expired. The table above has 86 snapshots, and this is what the first and the tenth of them contain:

```sql
SELECT count(*) FROM lake.silver.readings AT (VERSION => 2229366994693213911);
-- 5760
SELECT count(*) FROM lake.silver.readings AT (VERSION => 240941056532891654);
-- 56792
```

This is useful when a source revises its data, because if a number changes between two runs you can read the table as it was at each run and see what moved. It also serves as an undo mechanism after a bad write.

The next feature is **hidden partitioning**. The table is partitioned by `month(measurement_date)`, but no query needs to know that, because you filter on `measurement_date` and Iceberg works out which partitions to look at. With Hive you had to filter on the partition column itself (for example `WHERE month = '2026-12'`), and forgetting to do so meant scanning the whole table. Hidden partitioning also means the partitioning scheme can be changed later without rewriting any queries.

Finally there is **schema evolution**. Adding, dropping, renaming and reordering columns are all changes to the metadata only, and they are safe because of the column IDs described above.

## The catalog

Everything described so far consists of files in a bucket, with one exception, which is that something has to hold the pointer to the current metadata file and perform the atomic swap. For most of its life S3 was not able to do a compare-and-swap, so that job went to a separate service called the **catalog**.

A catalog has three responsibilities. It maps table names to their current metadata files (for example `silver.readings → …/00056-….metadata.json`), it performs commits atomically, and it lists the namespaces and tables that exist.

That is a fairly small job, and for years every engine had its own incompatible way of doing it, such as the Hive Metastore, AWS Glue or a JDBC database. What settled the matter was the **Iceberg REST catalog** specification, which defines a plain HTTP API that any engine can call and any server can implement. I think this matters as much as the table format itself, because it is what allows PyIceberg and DuckDB to share tables without sharing any code.

I use [Lakekeeper](https://lakekeeper.io/), which implements that API as a single Rust binary backed by Postgres. It was the smallest thing I could find to run, and it is configured with a memory request of 64 MB. Connecting to it from Python looks like this:

```python
load_catalog(
    "lakekeeper",
    **{
        "type": "rest",
        "uri": "http://localhost:8181/catalog",
        "warehouse": "warehouse",
        "s3.endpoint": os.environ["S3_ENDPOINT_URL"],
        ...
    },
)
```

DuckDB connects by attaching the catalog as though it were a database:

```sql
ATTACH 'warehouse' AS lake (
    TYPE iceberg,
    ENDPOINT 'http://localhost:8181/catalog'
);
SELECT count(*) FROM lake.silver.readings;
```

There was one thing here that tripped me up. A REST catalog is able to hand each client the storage settings together with the table, the idea being that clients then need no S3 configuration of their own. (Production catalogs go further and hand out short-lived credentials scoped to a single table, which is called *credential vending* and is how access control is enforced in a lakehouse.) Lakekeeper was sending its own S3 endpoint, `http://s3:9000`, which is a Docker network name that resolves inside the Compose network and nowhere else, so my Python process on the host received a table that it was unable to read.

The fix was to tell both clients to use their own S3 settings. In DuckDB that is done with `ACCESS_DELEGATION_MODE 'none'`, and in PyIceberg I replace the table's file IO with one built from my own settings after loading it. This is a problem specific to local development, but it does show where the boundary lies: the catalog knows where the files are, and each client still has to be able to reach them.

## Two writers, one table

In the pipeline I measured, the raw tables are written by PyIceberg and everything built from them is written by DuckDB. The two handle a replacement differently, and the difference is visible in the files.

A raw table written by PyIceberg has 28 snapshots and 28 data files, one for each day. When PyIceberg overwrites a day, it drops the old file from the table and adds the new one. This approach is called **copy-on-write**, and it means that the table only ever points at live data.

The `silver.readings` table, which is written by DuckDB, contains files whose names end in `-deletes.parquet`. When DuckDB deletes rows it does not rewrite the data file that contains them. It writes a small **delete file** that lists the positions of the dead rows, and readers subtract those rows when they scan the table. This approach is called **merge-on-read**, and it is cheaper to write but requires more work on every read.

Both approaches are permitted by the specification and each engine reads the other's output correctly, but the choice has consequences, as the next section shows.

## What 57 commits did to a table

The table holds 28 days of data. I loaded the history twice, so each day has been built at least twice, which comes to 57 inserts and 29 deletes, or 86 snapshots in all. This is the summary of the current snapshot:

```txt
total-data-files         57
total-records            326704
total-delete-files       29
total-position-deletes   166232
```

The table has 160,472 live rows but is storing 326,704. Half of the rows in its data files are dead, having been cancelled by the 29 delete files, and every reader has to fetch those delete files and apply them.

Counting the objects under the table's prefix gives this:

```txt
   86   3,526,152 bytes  data/*.parquet       57 data files + 29 delete files
   57     290,694 bytes  metadata.json
   86     308,670 bytes  manifests
   86     295,212 bytes  manifest lists
```

That is 315 objects for a table that would fit in a single 188 KB Parquet file, as measured in the last post. Reading the whole table through DuckDB took 173 GET requests to fetch 3.6 MB.

None of this is a bug. It is simply what an Iceberg table looks like when it is written a day at a time and nobody tidies it up, and a pipeline that had been running daily for two months would look the same. Each commit adds a metadata file, a manifest list, a manifest and a data file. The remedy is maintenance, which every real deployment schedules, and it consists of three jobs. **Compaction** rewrites many small data files as a few large ones and applies the deletes in the process. **Snapshot expiry** drops snapshots older than some age so that the files which only they refer to can be deleted. **Orphan file removal** deletes files that no snapshot points at, which are typically left behind by failed writes.

I have not set up any of these yet, and at 33 MB it has not caused a problem. It is, however, the least glamorous part of running a lakehouse and the part that architecture diagrams tend to leave out, so I would prefer to show the mess than to pretend it is not there. It is also exactly what the managed offerings (S3 Tables, Databricks, Snowflake) are selling, which is the same format with the tidying done on your behalf.

There is a design lesson here as well, which is that daily partitions of a small table are too fine. Partitioning by month, as this table is, keeps the number of partitions low, but each daily commit still adds a file of its own. If I were starting again, I would have the daily job compact the current month as its final step.

## The alternatives

**Delta Lake**, which Databricks released in 2019, solves the same problem with a different structure, which is an ordered log of JSON commit files kept in a `_delta_log/` directory beside the data. It is simpler than Iceberg and does not strictly need a catalog. It works very well inside Databricks and Spark, but support outside them has always trailed behind Iceberg's, and that is the reason I did not choose it.

**Apache Hudi**, which came out of Uber in 2017, was built for streaming upserts into a lake and is strongest in that role. It now has the smallest community of the three.

**DuckLake**, from 2025, is the newest idea, and after the object counts in the previous section its appeal should be clear. It starts from the observation that a database is needed for the catalog anyway, and asks why the rest of the metadata should then be kept as thousands of small files in S3. Its answer is to put all of the metadata (snapshots, file lists and statistics) into SQL tables and leave only the Parquet data in the bucket, so that a commit becomes a database transaction and planning a query becomes a SQL query. For a single team using one engine I think it is the better design. What it gives up is the broad engine support that led me to choose Iceberg, although that gap is closing.

For catalogs, these are the main options besides Lakekeeper:

| Catalog | Notes |
|---|---|
| **Apache Polaris** | Open-sourced by Snowflake in 2024. REST, with role-based access control. |
| **Unity Catalog** | Databricks. Covers Delta and Iceberg, plus models and files. |
| **Nessie** | Adds git-style branches and tags across tables. |
| **AWS Glue / S3 Tables** | The managed route on AWS. S3 Tables also runs compaction for you. |
| **A SQL database** | PyIceberg can use Postgres or SQLite directly. Good for tests, but DuckDB cannot read it. |

The catalog is where vendors now compete, because it is the one component that is difficult to swap, given that it knows about every table and is where permissions are enforced. The file format and the table format are open and settled, so the catalog you choose largely determines how much of that openness you actually keep.

To summarise, a table format is an explicit list of the files in a table, and changing that list in a single atomic step is the only way to change the table. Iceberg keeps the list as a tree of immutable metadata files with a catalog holding a pointer to the newest one, and the manifests in that tree carry statistics for each file so that engines can skip whole files in the way that Parquet footers let them skip row groups. In return you get atomic replacement, time travel, schema changes and partitioning that queries do not need to know about, along with a growing pile of small files and a maintenance job that somebody has to write.

The next post moves on to what goes in the tables, which is the subject of [bronze, silver and gold](../04-medallion-layers/).

## Further reading

- The [Iceberg table spec](https://iceberg.apache.org/spec/)
- The [REST catalog spec](https://iceberg.apache.org/rest-catalog-spec/)
- Ryan Blue's talks on why Netflix built Iceberg, if you would like the history
- The [DuckLake manifesto](https://ducklake.select/manifesto/), which is a good critique of the design described above even if you stay with Iceberg
