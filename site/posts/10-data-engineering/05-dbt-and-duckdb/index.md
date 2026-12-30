---
title: "05 - Transformation: dbt on DuckDB"
author: "James"
date: "2026-12-30"
summary: "Building silver and gold with SQL files and an in-process engine: what dbt does, what DuckDB does, and where the pair is still rough against Iceberg."
tags: ["data-engineering", "dbt", "duckdb", "iceberg", "sql"]
draft: false
hideHeader: true
---

The silver and gold tables described in the [last post](../04-medallion-layers/) are built by two tools that are often mentioned in the same breath but do entirely different jobs. **DuckDB** is the engine, which is to say the thing that executes SQL. **dbt** is the build tool, which decides which SQL should be run and in what order, and then checks the result.

It helps to keep in mind that dbt never touches any data itself, because all it does is generate SQL and hand it to an engine. Once that distinction is clear, both tools become easier to understand.

| Section | You'll learn |
|---|---|
| [DuckDB](#duckdb) | An analytical database as a library |
| [Why not Spark](#why-not-spark) | The single-node argument |
| [dbt](#dbt) | Models, `ref`, materialisations, tests |
| [Wiring them to the lake](#wiring-them-to-the-lake) | `profiles.yml`: one in-memory DuckDB, two things attached |
| [Replacing a day](#replacing-a-day) | `delete+insert`, and a variable for the day |
| [A run](#a-run) | What `dbt build` prints, and where the time goes |
| [Calling dbt from Python](#calling-dbt-from-python) | One function for the orchestrator |
| [Rough edges](#rough-edges) | What does not work yet |
| [Alternatives](#alternatives) | SQLMesh, plain Python, Spark |

## DuckDB

DuckDB is an analytical SQL database that runs **inside your own process**, so there is no server to start and nothing to connect to. In Python, using it is a matter of importing a module:

```python
import duckdb

duckdb.sql("SELECT avg(frequency) FROM 'freq.parquet'")
```

People often describe it as "SQLite for analytics", which is a fair description of how it is deployed, although internally it is quite different from SQLite: it is a columnar, vectorised engine that uses every available core and spills to disk when a query does not fit in memory.

There are three properties that make it a good fit for a lake. The first is that it reads the lake's formats directly, with Parquet, CSV and JSON built in and extensions that add S3 (`httpfs`), Iceberg and Postgres. The second is that it can attach other systems as though they were databases, so that an Iceberg catalog or a Postgres server appears as a schema which you can select from and insert into within the same query. The third is that there is nothing to operate, because it starts in milliseconds inside whatever process is already running, whether that is a notebook, a test or an Airflow task.

That third property changes how a pipeline is built. With a warehouse or a Spark cluster, compute is a place that you send work to, whereas with DuckDB, compute is a dependency listed in `pyproject.toml`.

## Why not Spark

Spark is the engine that Iceberg was originally designed around, and it still has the most complete support for the format. For most pipelines, however, it involves far more machinery than the volume of data calls for.

The largest table in my example pipeline receives a few hundred thousand rows a day, and Spark would spend longer starting its JVM than DuckDB spends on the entire build. A cluster does not offer any advantage until a single machine is no longer able to do the work, and a single machine can do a great deal more than it could ten years ago, to the point where DuckDB will aggregate a billion rows on a laptop.

The single-node approach does have real limits, and it is worth being clear about them. If one day of one table amounts to terabytes of data, then it will not fit on one machine and a distributed engine is needed. DuckDB is also a single process, so although Iceberg allows several such processes to commit to the same table safely, there is no shared scheduler or cache between them when many writers are active at once. And if a three-hour Spark job loses a node it carries on, whereas if a DuckDB process dies the work has to start again, although when the work is divided into day-sized units this hardly matters.

Because the data is stored in Iceberg, choosing DuckDB now does not rule out Spark or Trino later, since a different engine can read the same tables tomorrow. I think this is the most practical benefit of the open formats, because it makes the choice of engine a reversible one.

## dbt

dbt's central idea is that **every table is defined by a `SELECT` statement in a file of its own**.

You never write `CREATE TABLE` or `INSERT` when using dbt. What you write is the query that produces the contents of the table, and dbt wraps that query in whatever DDL is needed. Here is a gold model, `models/gold/output_by_category.sql`:

```sql
WITH output AS (
    SELECT * FROM {{ ref('output') }}
    WHERE reading_date = {{ day() }}
)

SELECT
    {{ day() }} AS reading_date,
    period,
    {{ period_start() }} AS period_start,
    source_type,
    {{ category() }} AS category,
    cast(sum(output_mw) AS bigint) AS output_mw
FROM output
GROUP BY period, source_type
ORDER BY period, source_type
```

The parts enclosed in `{{ }}` are written in Jinja, which is a templating language, and dbt renders the template into plain SQL before running it. Four ideas account for most of what dbt does.

The first is that **`ref()` builds the dependency graph**. The expression `{{ ref('output') }}` is replaced with the real name of the silver `output` table, and it also tells dbt that this model depends on that one. From all the `ref` calls in the project dbt builds a graph of dependencies, which is how it knows to build the silver `output` table before the gold `output_by_category` table without being told the order explicitly.

The second is that **macros act as functions for SQL**. The expression `{{ category() }}` expands into a `CASE` expression that folds a dozen source types into five categories, and it is defined once and used wherever that grouping is needed. The `{{ day() }}` and `{{ period_start() }}` macros are the local-day helpers from the last post.

The third is that **materialisations decide how the result is stored**. A model can be materialised as a view, as a table that is rebuilt from scratch on every run, or as an **incremental** table in which each run changes only part of the contents. Every model in my pipeline is incremental.

The fourth is that **tests are queries which should return no rows**, and these are covered in more detail in [post 08](../08-testing/).

Those four ideas are most of what there is to dbt. It does not contain a sophisticated execution engine. What it did was take the habits of software engineering (files kept in git, declared dependencies, tests and reusable functions) and apply them to SQL, which before 2016 mostly lived in stored procedures and scheduled scripts.

## Wiring them to the lake

dbt finds its engine through a file called `profiles.yml`, and this is the most interesting part of the setup. Here it is, slightly trimmed:

```yaml
lake:
  outputs:
    lake:
      type: duckdb
      path: ":memory:"
      database: lake
      threads: 1
      extensions: [httpfs, iceberg, postgres]
      secrets:
        - type: s3
          key_id: "{{ env_var('S3_ACCESS_KEY_ID') }}"
          secret: "{{ env_var('S3_SECRET_ACCESS_KEY') }}"
          endpoint: "..."
      attach:
        - path: "{{ env_var('CATALOG_WAREHOUSE') }}"
          alias: lake
          type: iceberg
          options:
            endpoint: "{{ env_var('CATALOG_URI') }}"
            access_delegation_mode: none
        - path: "{{ env_var('SERVING_DB_URL') }}"
          alias: serving
          type: postgres
```

Reading from the top, the database path is `:memory:`, which means a DuckDB instance that exists only for the duration of the run and stores nothing itself. Two things are then attached to it. One is the Iceberg catalog, under the name `lake`, so that `lake.silver.readings` refers to an Iceberg table in S3. The other is a Postgres database, under the name `serving`, which holds the tables that an application reads and is the subject of [post 07](../07-serving/).

The engine is therefore a stateless process that starts up, reads from S3, writes to S3 and Postgres, and then exits, with all of the state living in the lake. There is no warehouse that has to be kept running, and two runs on two different machines cannot interfere with one another except through Iceberg's commits, which are designed to handle exactly that situation.

The same file contains a second target called `local`, in which `lake` is a plain DuckDB file on disk containing the same schemas. The tests use this target so that they need neither S3 nor a catalog, and the models consist of the same SQL in both cases.

## Replacing a day

The settings in `dbt_project.yml`, which apply across the whole project (a dbt *project* being the directory of models), determine how every model is built:

```yaml
models:
  my_project:
    # Replace the day being built: delete the rows with its date, insert the new ones.
    +materialized: incremental
    +incremental_strategy: delete+insert
    +unique_key: reading_date
    +partitioned_by: month(reading_date)
```

With the `delete+insert` strategy and `unique_key: reading_date`, dbt runs each model's query into a temporary table, deletes every row of the target table whose `reading_date` appears in that temporary table, and then inserts the new rows. Since each model selects exactly one day, the overall effect is to replace that day.

The day is passed in as a variable:

```sh
dbt build --select +half_hourly --vars 'day: 2026-12-28'
```

The `day()` macro refuses to run if the variable is missing:

```sql
{% macro day() -%}
    {%- if execute and not var('day', none) -%}
        {{ exceptions.raise_compiler_error("This model builds one day: pass --vars 'day: YYYY-MM-DD'") }}
    {%- endif -%}
    cast('{{ var('day', none) }}' as date)
{%- endmacro %}
```

This is somewhat different from how dbt's tutorials present incremental models. The usual pattern is to select the rows that are newer than the newest row already in the table, which makes each run depend on what the table currently contains. Passing the day in from outside makes a run a pure function of bronze and the day, so any day can be rebuilt at any time and will give the same answer, and this is the idempotency that the last post argued for.

The `+` in `--select +half_hourly` means "and everything that it depends on", so this single command builds the silver tables that the gold table reads, followed by the gold table itself, all for the same day.

## A run

The output of that command is shown below with some lines removed. This particular run was made against the `local` target, with one day of bronze copied into a DuckDB file:

```txt
7 of 36 START sql incremental model silver.sensors ............................ [RUN]
7 of 36 OK created sql incremental model silver.sensors ....................... [OK 5760 in 0.34s]
8 of 36 START sql incremental model silver.prices ............................. [RUN]
8 of 36 OK created sql incremental model silver.prices ........................ [OK 48 in 0.37s]
9 of 36 START test has_rows_readings_ ......................................... [RUN]
9 of 36 PASS has_rows_readings_ ............................................... [PASS in 0.26s]
10 of 36 START test not_all_null_readings_value ............................... [RUN]
10 of 36 PASS not_all_null_readings_value ..................................... [PASS in 0.31s]
...
25 of 36 START sql incremental model gold.half_hourly ......................... [RUN]
25 of 36 OK created sql incremental model gold.half_hourly .................... [OK 48 in 0.30s]
26 of 36 START test in_range_half_hourly_value__70000__5000 ................... [RUN]
26 of 36 PASS in_range_half_hourly_value__70000__5000 ......................... [PASS in 0.07s]
...
Finished running 5 incremental models, 31 data tests in 0 hours 0 minutes and 11.22 seconds (11.22s).

Completed successfully

Done. PASS=36 WARN=0 ERROR=0 SKIP=0 NO-OP=0 REUSED=0 TOTAL=36
```

The run consists of five models and 31 tests, executed in dependency order, and the order is the useful part. The checks on bronze run first, followed by the silver models, then the checks on silver, then the gold model and finally the checks on gold. If any check fails, everything downstream of it is skipped, which means that a bad silver table never gets turned into a bad gold table.

The timings are also worth looking at. Each model takes about a third of a second, so DuckDB is clearly not the slow part. The command as a whole took 49 seconds by the clock, of which dbt reported 11 seconds for the actual work, and the remainder was spent on dbt starting up and parsing the project. For a table of 48 rows that overhead is out of all proportion, and it is the main thing I would change about the tool.

## Calling dbt from Python

dbt is normally run from the command line, but it also has a Python entry point called `dbtRunner`, and I wrap that in a single function which the orchestrator calls:

```python
def build(model: str, day: date | None = None) -> str:
    """Build one table and run its checks. Returns its name, such as gold.half_hourly."""
    manifest = _manifest()
    args = ["build", "--select", f"+{model}"]
    if read := _built_tables_read_by(model, manifest):
        args += ["--exclude", *(f"+{table}" for table in read)]
    if day:
        args += ["--vars", json.dumps({"day": day.isoformat()})]
    results = _dbt(args, manifest).results
    ...
```

There are two details in this function that deserve an explanation. The first is that the parsed project, which dbt calls the *manifest*, is cached for the lifetime of the process, because parsing accounts for most of the time a run takes. This is my workaround for the overhead described in the previous section.

The second is the `--exclude` argument, which deals with gold tables that read other gold tables. Suppose a `features` table reads `half_hourly`. Building `+features` would rebuild `half_hourly` as well, for the same day, which is wasteful and is actually wrong whenever a model needs an upstream table for a different day, such as yesterday's forecast or last week's value. The function therefore reads the dependency graph and excludes any upstream table that sits above silver, so that each gold table is built by its own run and read by other runs as it stands.

This function is the entire interface between orchestration and transformation. Airflow knows the name of a table and a day, and it knows nothing at all about SQL.

## Rough edges

DuckDB's ability to write to Iceberg is recent, having arrived in 2025, and there are several places where that newness is apparent.

The first is that **tables cannot be renamed or atomically replaced**. The `profiles.yml` file has to tell the dbt adapter what the Iceberg extension is unable to do:

```yaml
capabilities:
  native_partitioned_by: true
  supports_rename: false
  supports_drop_cascade: false
```

dbt's ordinary `table` materialisation builds a new table alongside the old one and then swaps them with a rename, which is not possible here, and that is one of the reasons every model is incremental. For reference tables that are not tied to a day (such as a list of sites or a calendar of holidays), I use a macro that empties and refills the table within one transaction:

```sql
{% macro whole_table() -%}
    {{ config(
        incremental_strategy='append',
        unique_key=none,
        partitioned_by=none,
        pre_hook="{% if is_incremental() %}delete from {{ this }}{% endif %}"
    ) }}
{%- endmacro %}
```

The second is that **deletes leave debris behind**. Using `delete+insert` on Iceberg writes delete files instead of rewriting the data, which is how the `silver.readings` table came to hold twice as many rows as it shows, as described in [post 03](../03-iceberg/#what-57-commits-did-to-a-table). There is no compaction anywhere in this stack yet.

The third is that everything runs on **one thread**. With `threads: 1`, dbt builds one model at a time, even though it is capable of running models in parallel with each on its own connection. With models this small there is little to be gained from parallelism, and I have not tested how concurrent commits from a single run behave against the catalog.

The fourth is **dependency conflicts with Airflow**. dbt and Airflow are both large Python applications with firm requirements about their dependencies, and they disagree about a few packages that they share. Arriving at one environment that satisfies both of them required a long comment in my Dockerfile, and many teams avoid the problem altogether by running dbt in a container of its own. It is also the reason I pin `dbt-core` below version 2, since the new major version changes the Python API that the `build` function relies on.

None of these problems stopped me, but all of them are things that a mature warehouse does not require you to think about, and that is the trade-off involved in running the stack yourself.

## Alternatives

**SQLMesh** is dbt's main rival. It parses SQL properly, whereas dbt treats SQL as text to be templated, and it has first-class support for exactly the pattern of building by time interval that I added on top of dbt with `--vars`. It can also work out which models are affected by a change. I have not used it on this project, so this should be taken as a pointer and not as a review.

**dbt itself is changing.** dbt Labs rewrote the engine in Rust under the name *Fusion* in 2025, partly in order to fix the parsing overhead that I complained about earlier, and afterwards announced a merger with Fivetran. Where that leaves the open-source project is a reasonable question to ask before committing to it.

**Plain Python**, using Polars or PyIceberg, is what my first version used, in the form of functions that built SQL strings. That approach is fine for five tables, but beyond that point you find yourself writing your own dependency ordering, your own logic for replacing a day and your own checks, which amounts to writing a less capable version of dbt.

**Spark** remains the right choice once the data is too large for one machine, although I would wait until that is actually the case before adopting it.

To summarise, DuckDB is the engine, which runs in-process and reads the lake directly, while dbt is the build tool, which provides a `SELECT` for each table, a dependency graph derived from `ref()`, and tests. The engine is stateless, in that it starts, attaches the catalog, does a day's work and exits. Passing the day in as a variable means that a build depends only on its inputs and not on what the table already holds. The pairing with Iceberg works, but with gaps, including the lack of renames and compaction and a slow start-up.

Something has to run all of this every morning, and that is the subject of the next post on [orchestration](../06-orchestration/).
