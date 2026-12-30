---
title: "07 - Serving"
author: "James"
date: "2026-12-30"
summary: "Why a dashboard should read Postgres and not the lake: a serving layer shaped for the charts, a read-only role, and a contract between the pipeline and the page."
tags: ["data-engineering", "postgres", "streamlit", "duckdb", "dbt"]
draft: false
hideHeader: true
---

Six posts into this series, nobody has actually looked at the data yet. This post covers the final step, which takes the gold tables in the lake and turns them into a chart on a public web page.

It is a short post, and it contains the decision that is most likely to look like a contradiction, because after five posts arguing for open files in object storage, the dashboard ends up reading from a Postgres database.

| Section | You'll learn |
|---|---|
| [Why not read the lake](#why-not-read-the-lake) | Coupling, credentials, cold starts |
| [A fourth layer](#a-fourth-layer) | Serving tables, shaped for what is drawn |
| [One run, two stores](#one-run-two-stores) | DuckDB reading Iceberg and writing Postgres |
| [The numbers](#the-numbers) | Milliseconds against seconds |
| [Least privilege](#least-privilege) | A role that can only `SELECT` |
| [A contract in a YAML file](#a-contract-in-a-yaml-file) | Failing a test, not the page |
| [What I'd do differently](#what-id-do-differently) | The shortcut in this design |
| [The general pattern](#the-general-pattern) | Lake for analysis, database for serving |

## Why not read the lake

Suppose the application is a dashboard, meaning a web page with a few charts for a single day along with some trends across days. Mine is a [Streamlit](https://streamlit.io/) app. The obvious way to build it is to have the app open DuckDB, attach the catalog and query a gold table, which has the appeal of requiring nothing new to run.

I decided against that approach for three reasons. The first is coupling. Gold tables are shaped for analysis and they change whenever the analysis needs them to, for instance when a column is renamed or a feature is dropped, and a public page should not break because somebody was running a modelling experiment.

The second reason is credentials. In order to read the lake, the app needs an S3 key and a network path to the catalog, and in my deployment the catalog runs without any authentication. That is acceptable inside a cluster, but it is not something I would want to place behind a web page that anybody can load. As a general principle, a dashboard should hold the weakest credential that still allows it to do its job.

The third reason is cold starts. Each query against the lake involves a round trip to the catalog, followed by fetching manifest files and then reading Parquet from object storage. That is fine for a pipeline, but for a page that somebody is waiting on it is slow enough to be noticeable.

There is also a fourth reason, which concerns the future. If a real-time feed is ever added, it will deliver one message at a time, and [post 03](../03-iceberg/) showed what a commit per day does to an Iceberg table, so a commit per message would be considerably worse. Postgres, by contrast, handles single-row upserts all day without any difficulty.

## A fourth layer

The solution is one more layer on top of gold. I call it **presentation**, although *serving layer* is the more common name, and mine contains two tables:

| Table | One row per | Drawn as |
|---|---|---|
| `presentation.half_hourly` | half hour | the single-day view |
| `presentation.daily` | day | the trends view and headline figures |

The rule for these tables is that **they are shaped for what is drawn**. The dashboard selects columns and filters on a date, and it does not join, aggregate or compute anything, because whatever arithmetic a chart requires has already been done in SQL, where it can be tested.

This is part of the daily model:

```sql
SELECT
    reading_date,
    cast(avg(demand_mw) AS double) AS demand_mean_mw,
    cast(max(demand_mw) AS bigint) AS demand_peak_mw,
    max_by(period_start, demand_mw) AS demand_peak_at,

    -- A level in MW held for half an hour is half as many MWh.
    cast(sum(output_mw) / 2.0 AS double) AS output_mwh,
    -- Of the day's total, not the mean of the periods' shares.
    cast(sum(renewable_mw) / nullif(sum(output_mw), 0) AS double) AS renewable_share,
    ...
FROM periods
GROUP BY reading_date
```

Two of the comments in that model mark mistakes that are easy to make in dashboard code. Power in megawatts held for half an hour amounts to half as much energy in megawatt-hours, so simply summing the half-hourly megawatt figures overstates the day's total by a factor of two. And a share for the whole day is one total divided by another, which is not the same as the average of 48 half-hourly percentages. Both of these are the kind of calculation that tends to end up wrong inside a chart callback and never gets a test, whereas here they sit in a model that has tests around it.

As a result, the app's data access can be as plain as possible:

```python
def half_hourly(day: date) -> pl.DataFrame:
    """One row per half hour of `day`, in order."""
    return _read("half_hourly", HALF_HOURLY, day, day, "period")
```

```sql
SELECT <columns> FROM presentation.half_hourly
WHERE reading_date BETWEEN %s AND %s ORDER BY period
```

It is important to understand that a presentation table is a copy and not a record. Everything in it can be rebuilt from gold, and gold can be rebuilt from bronze, so if the Postgres volume were lost, no data would be lost along with it.

## One run, two stores

The data gets from Iceberg into Postgres in the same way that it gets from silver to gold, which is through a dbt model.

This works because of the DuckDB feature described in [post 05](../05-dbt-and-duckdb/). The run has the Iceberg catalog attached under the name `lake` and Postgres attached under the name `serving`, and a SQL statement can read from one and write to the other. The presentation models are directed to Postgres by a single setting:

```yaml
presentation:
  +database: "{{ 'serving' if target.name == 'lake' else 'lake' }}"
  +schema: presentation
```

The `half_hourly` model is therefore an ordinary model that selects from a gold table in Iceberg and is materialised in Postgres. The replacement of a day by `delete+insert` works in the same way as it does everywhere else, and in Airflow the two tables are simply two more entries in the list shown in [post 06](../06-orchestration/), scheduled on the gold asset that they read.

There is no export script, no synchronisation tool and no second scheduler involved. I find this to be the most persuasive demonstration of what an in-process engine can do, because DuckDB is performing a job here (moving data between two systems) that a few years ago was a category of product in its own right.

## The numbers

I timed the same read in both ways on my laptop, fetching one day of 48 rows. Both stores were running locally, so the network did not favour either of them.

| | Postgres | DuckDB on the lake |
|---|---:|---:|
| Set up (connect / load extensions and attach catalog) | 70 ms | 1,400 ms |
| First query | 20 ms | 380 ms |
| Same query again | 6 to 10 ms | 60 to 80 ms |

These figures do not mean that the lake is slow, since less than half a second for a cold analytical read from object storage is a good result. A dashboard, however, pays the set-up cost in every new process, and with real S3 in place of a container on localhost each of those requests would gain tens of milliseconds. Postgres with an index on the date column responds before a person has time to notice.

Streamlit also caches what it reads for ten minutes, given that the tables only change once a day, so Postgres receives only a handful of queries an hour regardless of how many people are looking at the page.

## Least privilege

The database has two roles. The `serving` role owns the `presentation` schema, and the pipeline connects as this role in order to write. The `dashboard` role can read that schema and is not permitted to do anything else.

These are the grants, taken from the Postgres setup on the cluster:

```sql
CREATE SCHEMA IF NOT EXISTS presentation AUTHORIZATION serving;
GRANT USAGE ON SCHEMA presentation TO dashboard;
GRANT SELECT ON ALL TABLES IN SCHEMA presentation TO dashboard;
ALTER DEFAULT PRIVILEGES FOR ROLE serving IN SCHEMA presentation
    GRANT SELECT ON TABLES TO dashboard;
```

The final statement is more important than it looks. `GRANT ... ON ALL TABLES` only covers the tables that exist at the moment it is run, whereas `ALTER DEFAULT PRIVILEGES` covers any tables that `serving` creates afterwards, so that the first time dbt builds a new presentation table, the dashboard is already able to read it.

The dashboard's container holds a single secret, which is a connection string for the `dashboard` role. If the app were compromised, the attacker would be able to read two tables whose contents are on the public page anyway. In the design where the app reads the lake, that same container would be holding an S3 key for the entire bucket.

## A contract in a YAML file

There are now two packages that depend on the same table, since the pipeline writes it and the dashboard reads it, and they are deployed separately. If somebody renames a column in the model, the dashboard will break at run time on the public page.

A small test closes that gap. The presentation models have a `schema.yml` file that lists every column, and the dashboard has a dictionary of the columns that it reads. The test checks that the second is a subset of the first:

```python
SCHEMA = (
    Path(__file__).parents[2]
    / "pipeline/dbt/models/presentation/schema.yml"
)

@pytest.mark.parametrize(
    ("table", "read"),
    [("half_hourly", data.HALF_HOURLY), ("daily", data.DAILY)],
)
def test_every_column_read_is_promised(table: str, read: dict[str, Any]) -> None:
    assert set(read) <= promised(table)
```

The pipeline's own tests check that the tables are built with exactly the columns listed in `schema.yml`. The YAML file therefore acts as a **contract**, with the producer tested against it on one side and the consumer tested against it on the other, so that a renamed column fails CI in whichever package has not kept up.

"Data contracts" have become a product category with platforms and conference talks devoted to them, but the underlying idea is as small as this: write the interface down and test both sides against it. Within a single repository, that comes to about twelve lines of pytest.

## What I'd do differently

The shortcut in this design is that dbt writes to Postgres directly, and that has a cost, which is that every dbt run against the lake now requires Postgres to be reachable. This includes runs that only build silver tables, because the attachment is made when the run starts. A Postgres outage therefore stops the whole pipeline, when it ought only to stop the dashboard from updating.

A cleaner design would build the presentation tables in the lake like any other layer and have a separate small job copy them into Postgres. The lake would then have no dependency on the serving store, and the copy could fail and be retried independently. Moving data out of an analytical store and into an operational one in this way has a name, *reverse ETL*, and there are tools sold for the purpose, although at this scale it amounts to a `COPY` statement.

I took the shortcut because it was a single line of YAML, and I would take it again for a first version, but it is the part of the design that I would fix first.

## The general pattern

Taking a step back, the arrangement described here is common enough that it is worth describing in general terms. The **lake** holds everything, including history, in open formats, and it is read by pipelines, notebooks and model training, with queries that are large and take seconds. A **serving store** holds a small, shaped and disposable copy of what a particular application needs, with queries that are tiny and take milliseconds.

Postgres is the serving store in my case. In other systems it might be Redis, Elasticsearch, a feature store for machine learning, or ClickHouse when the application is itself analytical. The lake format is chosen for its openness and the serving store for its access pattern, and neither is a replacement for the other.

This also does not undo the argument of [post 03](../03-iceberg/). A database makes a poor lake because it ties every reader and writer to a single engine, but these particular tables have exactly one writer and one reader.

There is one alternative that I should mention, because a good deal of effort is currently going into it, which is to skip the serving database altogether and have the browser query Parquet files directly using DuckDB compiled to WebAssembly. For public, read-only data of this kind it would work, and there would be no server at all, although I have not tried it here.

To summarise, the dashboard reads a small Postgres schema and not the lake, which gives it less coupling to the analytical tables, a weaker credential and faster cold reads. The presentation tables are shaped for the charts, so the app only selects and filters and does no arithmetic of its own, and DuckDB reads Iceberg and writes Postgres within a single dbt run. A read-only role and a column contract help to ensure that the public page is not the place where failures first show up.

The next post looks at how all of this is tested, under the heading of [testing and data quality](../08-testing/).
