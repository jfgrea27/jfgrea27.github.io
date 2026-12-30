---
title: "06 - Orchestration"
author: "James"
date: "2026-12-30"
summary: "What an orchestrator does that cron does not, how to lay a pipeline out in Airflow 3 with assets, and how Dagster and Prefect would do the same job."
tags: ["data-engineering", "airflow", "dagster", "prefect", "orchestration"]
draft: false
hideHeader: true
---

At this point we have jobs that load a day of data into bronze and a function that builds a table for a given day. Something still has to call them every morning in the right order, call them again when they fail, and call them for last March when we decide that we would like some history.

The component that does this is the **orchestrator**. It is the oldest part of the stack and the part that has changed least over the years. I use Apache Airflow, which dates from 2014.

| Section | You'll learn |
|---|---|
| [What cron can't do](#what-cron-cant-do) | The five jobs of an orchestrator |
| [Airflow in one page](#airflow-in-one-page) | DAGs, tasks, the scheduler, logical dates |
| [One DAG per source](#one-dag-per-source) | A DAG factory for bronze |
| [Assets: scheduling on data](#assets-scheduling-on-data) | Gold tables that build when their inputs land |
| [Passing the day along](#passing-the-day-along) | How a late load rebuilds the right day |
| [Backfills](#backfills) | Why I don't use Airflow for them |
| [Keep the orchestrator thin](#keep-the-orchestrator-thin) | DAG files that know nothing |
| [Dagster and Prefect](#dagster-and-prefect) | The same pipeline in the other two |

## What cron can't do

The simplest scheduler available is a crontab:

```txt
0 3 * * *  python -m pipeline.ingest readings
30 3 * * * python -m pipeline.build half_hourly
```

For a single job this is perfectly adequate, and I would not reach for anything larger. It starts to break down as soon as jobs depend on one another, in five ways.

The first is dependencies. The build at 03:30 assumes that the load at 03:00 has finished, so if the load happens to be slow, the build runs on yesterday's data and reports success. The second is retries, because if the API returns a 503 at 03:00, cron will not try again until the following day. The third is state: cron has no record of which days have been loaded and which have failed, so you tend to find out from a gap in a chart. The fourth is backfilling, since running the job for each of 300 past days means writing a shell loop yourself. The fifth is visibility, because the logs are wherever you happened to redirect them, on whichever machine ran the job.

An orchestrator is essentially a scheduler combined with a database that remembers every run, and those five things are what you gain in return for operating one.

## Airflow in one page

The basic unit in Airflow is the **DAG**, which is a directed acyclic graph of **tasks** defined in a Python file. Each task is a function, a command or a container, and the edges between tasks say which ones have to finish before others can start.

Around the DAGs there are several long-running services. The **scheduler** decides which tasks are due and queues them, and the **DAG processor** parses the Python files in order to discover the DAGs. An **executor** runs the tasks, which in my case happens on Kubernetes with one pod for each task. A **metadata database**, usually Postgres, records every run of every task, and the **API server** provides the web interface.

The one concept that almost everybody finds confusing at first is the **logical date**. A DAG run has a date attached to it, and that date is the date the run is *for*, which is not necessarily the moment at which it executes. A daily run that starts at 03:00 on the 29th and loads the data for the 28th remains "the run for" that particular date no matter when it actually executes, so if you rerun it a week later it has the same logical date and must load the same day.

This is the orchestrator's contribution to idempotency. [Post 04](../04-medallion-layers/) made each job safe to repeat for a given day, and the logical date is how the orchestrator tells the job which day it is working on, in the same way every time. It follows that a task should never call `date.today()`, because if it does, rerunning last Tuesday's failed run will load today's data and then mark Tuesday as complete.

## One DAG per source

My pipeline loads eighteen feeds into bronze. They all do the same thing, which is to fetch one day and save it, so I have one function that creates a DAG and a list that it is applied to:

```python
class Source(NamedTuple):
    name: str  # the DAG is ingest_<name>, the asset raw_<name>
    schedule: str  # local time, staggered so the DAGs do not hit an API at once
    # How many days before the run the day to load is. None for reference data
    # that has no day: each run replaces the whole table.
    lag_days: int | None = 1


SOURCES = [
    Source("readings", "0 3 * * *"),
    Source("output", "0 3 * * *"),
    Source("prices", "15 4 * * *"),
    Source("sensors", "20 5 * * *"),
    ...
    # Published over a week after the day it is for.
    Source("metered", "30 5 * * *", lag_days=14),
    Source("sites", "0 6 * * 1", lag_days=None),
]
```

Adding a source means adding one line to this list and writing its ingest function. I think this is Airflow's main strength, because a DAG is ordinary Python and so a hundred similar DAGs can be produced by a loop.

The factory function, somewhat trimmed, looks like this:

```python
def ingest_dag(source: Source) -> DAG:
    @dag(
        dag_id=f"ingest_{source.name}",
        schedule=source.schedule,
        start_date=pendulum.datetime(2026, 12, 1, tz=LOCAL),
        catchup=False,
        max_active_runs=1,
    )
    def ingest() -> None:
        asset = Asset(f"raw_{source.name}")

        @task(retries=3, retry_delay=timedelta(minutes=5), outlets=[asset])
        def load(logical_date: Any = None, outlet_events: Any = None) -> str:
            # Imported here so parsing the DAG file does not need the pipeline.
            run = getattr(importlib.import_module("pipeline.ingest"), f"ingest_{source.name}")
            local = pendulum.instance(logical_date).in_timezone(LOCAL)
            day = local.subtract(days=source.lag_days).date()
            loaded: str = run(day)
            outlet_events[asset].extra = {"day": day.isoformat()}
            return loaded

        load()

    return ingest()
```

Several of the settings in this function are worth explaining. Setting `retries=3` with a `retry_delay` of five minutes deals with the case of a 503 at 03:00. Setting `max_active_runs=1` ensures that two runs of the same DAG never overlap. Setting `catchup=False` means that if the scheduler has been down for three days, it does not fire three runs at once when it comes back, since history is loaded by a different route that is described under [Backfills](#backfills). The day to load is taken from `logical_date`, converted to local time, with the source's lag subtracted from it.

The import statement is placed inside the task for a practical reason, which is that Airflow re-parses DAG files constantly, and a file that imports dbt and DuckDB at the top level takes several seconds to parse each time. Ideally, parsing a DAG file should require nothing beyond Airflow itself.

The schedules are staggered by a few minutes each, because public APIs are rate-limited, and having eighteen DAGs all fire at exactly 03:00 would be a good way to run into those limits.

## Assets: scheduling on data

Bronze runs on a clock, which raises the question of what the gold tables should run on.

The obvious answer is to use a later time on the clock, with bronze at 03:00 and gold at 06:00 in the hope that bronze has finished by then, but that is the cron problem all over again. A second answer is to put the load and the build into a single DAG with an edge between them. The difficulty with that is that one gold table can need four sources, each of which has its own DAG and schedule, and one of my feeds arrives two weeks later than all the others.

Airflow's answer is a feature called **assets**, which were called *datasets* before Airflow 3. An asset is a name for a piece of data. A task can declare that it updates an asset, and a DAG can be scheduled on assets instead of on a time, so that it runs when those assets have been updated.

This is what `outlets=[asset]` was doing in the code above: every bronze load updates an asset called `raw_<source>`. The whole of the gold layer can then be declared as a list of tables along with the assets that each one waits for:

```python
TABLES = [
    Table("half_hourly", raw("readings") & raw("prices") & raw("sensors")),
    # Built the morning after from the planned figures, then again two weeks
    # later when that day's metered figures are published.
    Table("site_half_hourly", raw("planned") | raw("metered")),
    Table("output_by_category", raw("output")),
    Table("features", built("half_hourly") & built("output_by_category") & raw("weather")),
    # What the dashboard reads.
    Table("dashboard_half_hourly", built("features"), layer="presentation"),
    Table("dashboard_daily", built("dashboard_half_hourly", "presentation"), layer="presentation"),
]
```

The expression `a & b` waits until both assets have been updated, and `a | b` runs when either one has been. There is no mention of a time anywhere in the file.

The `site_half_hourly` table is the case that best shows why this is worth having. It builds when the planned figures arrive, or when the metered ones do. It is therefore built on the following morning from the plans and built again two weeks later with the actual figures, and the two-week delay is not written down anywhere in the code, because it simply follows from when the data arrives.

This is the whole pipeline as Airflow sees it:

```mermaid
flowchart LR
    subgraph clock [On a clock]
        I1[ingest_readings] --> R1([raw_readings])
        I2[ingest_prices] --> R2([raw_prices])
        I3[ingest_output] --> R3([raw_output])
        I4[ingest_weather] --> R4([raw_weather])
    end
    subgraph data [On data]
        R1 & R2 --> B1[build_half_hourly] --> G1([gold_half_hourly])
        R3 --> B2[build_output_by_category] --> G2([gold_output_by_category])
        G1 & G2 & R4 --> B3[build_features] --> G3([gold_features])
        G3 --> B4[build_dashboard_half_hourly]
    end
```

There is no DAG for the silver layer, because building a gold table also builds the silver tables beneath it within the same dbt run, as described in [post 05](../05-dbt-and-duckdb/). This means there are two dependency graphs in play, and it is worth being clear about which one owns what: dbt orders the models within a single build, and Airflow orders the builds. I think that division is the right one. Mirroring every dbt model as an Airflow task is a popular alternative, and there are libraries that do it, and it gives a more detailed picture in the web interface, but the cost is having two graphs that need to be kept in step with each other.

## Passing the day along

An asset event says that `raw_readings` was updated, but it does not say which day was updated, and the build needs to know that. A scheduled DAG has a logical date to go on, whereas a DAG triggered by an asset has nothing equivalent.

My solution is to have the day travel with the event. The loader attaches it:

```python
outlet_events[asset].extra = {"day": day.isoformat()}
```

The build then collects the days from whichever events triggered it:

```python
@task
def days(triggering_asset_events: Any = None, dag_run: Any = None) -> list[str]:
    """The days to rebuild: those the loads and builds behind this run touched."""
    asked: list[str] = (dag_run.conf or {}).get("days", [])
    if asked:
        return sorted(set(asked))
    return sorted(
        {
            str(event.extra["day"])
            for events in triggering_asset_events.values()
            for event in events
            if "day" in event.extra
        }
    )

...
run.expand(day=days())
```

The call to `run.expand(day=days())` uses a feature called **dynamic task mapping**, which creates one task instance for each day, with the number decided at run time. If a run was triggered by loads for three different days, it becomes three tasks, and a failure in one of them does not block the other two.

The consequence of all this is that a late or repeated bronze load flows through the pipeline without any intervention. If 14 December is reloaded, every table that depends on that source rebuilds 14 December and nothing else.

I should say that this part involves more code than it ought to. Assets were designed to express "this table changed" and not "this slice of this table changed". Airflow has a proposal for partitioned assets (AIP-76), and I have not checked how much of it works in the version I am using, whereas Dagster has had partitions for years. The `extra` dictionary works, but it is a convention that I maintain myself and nothing in Airflow checks it.

## Backfills

Airflow is able to backfill, which means running a DAG for every logical date in a range. I do not use it for loading history, and have a plain command for that purpose:

```sh
python -m pipeline.backfill 2025-01-01 2026-11-30
```

There are three reasons for this. Loading 700 days through Airflow would mean 700 runs of each of eighteen DAGs, each of which is a Kubernetes pod that takes longer to start than it does to perform its work, and the asset events from those runs would then trigger thousands of single-day builds. A backfill also needs to be considerate towards the source in a way that a daily run does not, by backing off when it is rate-limited and carrying on with the other sources in the meantime. And the order can matter across days, because if a table for one day reads another table for the day before, then the tables have to be built one at a time across the whole range, in order.

The command loads bronze for the range, skipping any day that is already present, and then builds each table for every day. It can be stopped and started again without harm. It calls the same ingest and build functions that the DAGs call, so there is no second implementation of anything.

I think of the orchestrator as the thing that keeps the pipeline current. Loading bulk history is a different kind of workload with different ways of failing, and a loop in a script handles it well.

## Keep the orchestrator thin

It is worth looking at what the two DAG files import, which is Airflow, `pendulum` and `importlib`. The real work sits behind two entry points, namely `ingest_<name>(day)` for each source and the `build(table, day)` function from the last post.

That arrangement is deliberate, and it is the main piece of advice I would give about any orchestrator. Because the logic lives in ordinary functions, the same functions run from a test, from the backfill script and from a notebook, and nothing has to be mocked. Airflow is difficult to run locally and slow to test, and logic that lives outside it does not inherit those problems. And if I were to move to Dagster, I would only have to rewrite two short files.

The opposite style puts SQL and business logic inside operators and passes data between tasks using XComs, and it is where most Airflow horror stories come from. An orchestrator should know what to run, when to run it and whether it worked, and the question of how the work is done belongs somewhere else.

## Dagster and Prefect

**Dagster** approaches the problem from the other direction. In Airflow you define tasks, and assets are a label attached to them, whereas in Dagster you define **assets**, meaning the tables themselves, and the tasks are derived from those definitions. Roughly:

```python
@asset(partitions_def=DailyPartitionsDefinition(start_date="2026-12-01"))
def bronze_readings(context) -> None:
    ingest_readings(date.fromisoformat(context.partition_key))

@asset(deps=[bronze_readings], partitions_def=...)
def half_hourly(context) -> None:
    build("half_hourly", date.fromisoformat(context.partition_key))
```

Partitions are a first-class concept in Dagster, so it knows that `half_hourly` for the 14th depends on `bronze_readings` for the 14th. It can show which partitions are missing or stale, and backfilling a range is a button in the interface. None of the `extra={"day": ...}` plumbing from the earlier section would need to exist. It also has a proper integration with dbt, which reads the dbt graph and shows each model as an asset.

For a pipeline in which everything is "a table for a day", Dagster's model is the closer fit, and I think that describes most data pipelines. What Airflow has in its favour is twelve years of being the default choice: every managed cloud offers it, every data engineer has used it, and there is a provider package for every system you might need to talk to. Those are real advantages, particularly when you are hiring or when you would like somebody else to run it for you.

**Prefect** is the lightest of the three. You decorate ordinary Python functions with `@flow` and `@task`, and in return you get retries, logging and a web interface with very little structure imposed on your code. It is pleasant to use for workflows that are dynamic or that are not really about tables. It has less to say about data, in that it lacks an asset graph of the same depth, so lineage between tables is something you would have to track yourself.

As a rough guide:

| | Model | Strongest at |
|---|---|---|
| **Airflow** | Tasks in DAGs, on schedules or asset events | Being everywhere. Integrations, managed services, people who know it. |
| **Dagster** | Data assets with partitions | Table-shaped pipelines, dbt, backfills, knowing what is stale. |
| **Prefect** | Python functions with retries | Dynamic workflows, low ceremony. |
| **cron** | A time and a command | One job with no dependencies. |

There are also two newer directions that are worth knowing about. Durable-execution engines such as Temporal come from the world of application development and are gradually being adopted for data work. In addition, the tools surrounding the orchestrator have taken over parts of its job, since dbt orders its own models and warehouses now offer tables that refresh themselves from a query (materialised views and dynamic tables). In a stack built on those features the orchestrator has less to do each year, although it still has to exist because something has to fetch the data from the API.

To summarise, an orchestrator is a scheduler with a memory, which gives you dependencies, retries, history, backfills and logs. Every run is for a particular date, and tasks should take that date as an input instead of looking at the clock. In my pipeline bronze runs on a schedule and everything above it runs when its inputs arrive, using assets, while the DAG files are kept thin so that the pipeline itself consists of ordinary functions which the orchestrator calls. For pipelines made of one table per day, I think Dagster's partitioned assets are a better fit than what I built here on Airflow.

The next post is about getting the gold tables in front of a person, which is the subject of [serving](../07-serving/).
