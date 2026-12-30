---
title: "08 - Testing and data quality"
author: "James"
date: "2026-12-30"
summary: "Testing a pipeline when both the code and the data can be wrong: unit tests, model tests without the infrastructure, and checks that run on every build."
tags: ["data-engineering", "testing", "dbt", "duckdb", "pytest"]
draft: false
hideHeader: true
---

In application code there is one thing that can be wrong, which is the code itself. A pipeline has two, because the code can be wrong, and the code can also be perfectly correct while the **data** is wrong on account of something the source changed overnight.

These two kinds of failure need different kinds of test, and the tests run at different times. Tests of the code run before you merge a change. Tests of the data have to run in production every day, because production is the only place where tomorrow's data will ever exist.

| Section | You'll learn |
|---|---|
| [Four kinds of test](#four-kinds-of-test) | What each one catches |
| [Testing code: fake the edges](#testing-code-fake-the-edges) | Sources and storage without a network |
| [Testing models: swap the lake](#testing-models-swap-the-lake) | Running real SQL against a file |
| [Fast and slow](#fast-and-slow) | 607 tests, and which run when |
| [Testing data: checks on every build](#testing-data-checks-on-every-build) | Queries that should return nothing |
| [Five checks worth stealing](#five-checks-worth-stealing) | Empty tables, vanished fields, ranges, gaps, references |
| [Check the day, not the table](#check-the-day-not-the-table) | Keeping checks fast as the table grows |
| [Fail or warn](#fail-or-warn) | Deciding what stops the pipeline |
| [What tests don't catch](#what-tests-dont-catch) | Plausible wrong numbers |

## Four kinds of test

| Kind | Tests | Runs | Catches |
|---|---|---|---|
| **Unit test** | Python code | before merge | a parser that mishandles a field, a date off by one |
| **Model test** | SQL, on hand-made input | before merge | a join that duplicates rows, a wrong aggregate |
| **Data test** | real data, after each build | in production | a field the source dropped, a gap, an impossible value |
| **Contract test** | the interface between two components | before merge | a renamed column a consumer still reads |

The first two kinds are ordinary software testing applied to a pipeline, and the third is the one that makes data engineering different from other kinds of software work. The fourth came up in [post 07](../07-serving/#a-contract-in-a-yaml-file).

## Testing code: fake the edges

The Python code in a pipeline talks to two things outside itself, namely the sources it fetches from and the storage it writes to, and neither of them should be required in order to run the tests.

For the sources, each API client is tested against canned HTTP responses. The cases that are most worth writing are the unhappy ones, such as a 503 response, a rate limit, a page that comes back empty and a record with a field missing.

For storage, the functions that write to bronze accept an Iceberg catalog as a parameter. In production that catalog is a REST catalog on the network with its files in S3, while in the tests it is PyIceberg's SQL catalog, which uses SQLite to hold the pointer and a temporary directory to hold the files:

```python
@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Catalog:
    """A real Iceberg catalog on local disk, swapped in for the REST one."""
    catalog = SqlCatalog(
        "test",
        uri=f"sqlite:///{tmp_path / 'catalog.db'}",
        warehouse=f"file://{tmp_path / 'warehouse'}",
    )
    monkeypatch.setattr("pipeline.storage.get_catalog", lambda: catalog)
    return catalog
```

This fixture is not a mock, because it writes real Iceberg metadata and real Parquet files and commits real snapshots. A test can load the same day twice and assert that the table contains only one copy of that day. It is the open format that makes this possible, since the catalog is an interface with several implementations and one of those implementations needs nothing more than a directory.

## Testing models: swap the lake

The SQL models are harder to test, because they run inside dbt, on DuckDB, against tables in the lake, and starting an object store and a catalog for every test would be both slow and fragile.

[Post 05](../05-dbt-and-duckdb/#wiring-them-to-the-lake) mentioned that the dbt profile has two targets. In the production target, the name `lake` refers to an attached Iceberg catalog, whereas in the `local` target, `lake` is a DuckDB file containing the same schema names:

```yaml
local:
  type: duckdb
  path: ":memory:"
  attach:
    - path: "{{ env_var('LOCAL_LAKE_PATH', 'target/lake.duckdb') }}"
      alias: lake
```

The models are unaware of the difference, since they refer to `lake.silver.readings` in both cases. A model test therefore consists of putting a few hand-written JSON records into `bronze` in a temporary DuckDB file, running the real build for a day, and then reading the result and making assertions about it:

```python
def test_a_row_of_the_next_day_is_dropped(lake: Lake) -> None:
    save_bronze("readings", [reading(DAY, period=1), reading(NEXT_DAY, period=1)], DAY)

    build("readings", DAY)

    assert [row["reading_date"] for row in lake.scan("silver.readings")] == [DAY]
```

The SQL being tested is the same SQL that runs in production, as opposed to a copy of it or a re-implementation of it in Python. Because the engine is a library, the test runs anywhere that `pytest` runs, without any services. I think this is the strongest practical argument for using an in-process engine, because with a cloud warehouse a test like this would need a real warehouse and a network connection.

There are a handful of cases that I find worth writing for nearly every model. One is to build the same day twice and check that the table is unchanged, which tests the idempotency from [post 04](../04-medallion-layers/#replace-dont-append) directly. Another is to build two different days and check that the first is still present afterwards. A third is to feed the model a duplicate row and a row from the wrong day and check that neither survives. A fourth is to leave out an optional input, since a table that is allowed to arrive late should produce nulls and not a failure. The last is to build a day on which the clocks change, so that the 46-period and 50-period cases are covered.

There is a gap in this approach which I should be clear about. The tests run against a DuckDB file, whereas production runs against Iceberg through DuckDB's Iceberg extension, so although the SQL is identical, the write path is not. The limitation that Iceberg tables cannot be renamed, described in [post 05](../05-dbt-and-duckdb/#rough-edges), could not have been found by these tests. A small number of tests against the real stack running in Docker would cover that gap, and I have not yet written them.

## Fast and slow

My pipeline has 607 tests, of which 141 build tables with dbt. Those are slow, at a few seconds each, because of the start-up cost that was measured in post 05. The division between fast and slow tests is made automatically, according to which fixture a test asks for:

```python
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "lake" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.slow)
```

A pre-push hook runs `pytest -m "not slow"`, which takes about a minute, and CI runs the entire suite, which takes over twenty minutes.

I would rather have the slow tests than not have them, but twenty minutes is long enough that people stop waiting for the result. Nearly all of that time is dbt overhead as opposed to time spent running queries, so it is the same complaint that I made in post 05, and it is felt more keenly here.

## Testing data: checks on every build

This brings us to the other half of the problem, in which the code is correct and has been merged, and then the following day the source renames a field.

A **data test** in dbt is a query that selects the rows which are wrong, so that if the query returns nothing the test passes. dbt comes with four of them (`not_null`, `unique`, `accepted_values` and `relationships`), and you write any others that you need. They are declared alongside the model:

```yaml
models:
  - name: readings
    data_tests: [has_rows]
    columns:
      - name: period
        data_tests: [not_null]
      - name: value
        data_tests: [not_all_null]
```

The `dbt build` command runs each model's tests immediately after building the model, and it skips everything downstream if one of them fails. We saw that ordering in the output shown in post 05, where the checks on bronze ran first, followed by silver, the checks on silver and then gold. A failed check on silver means that gold is not rebuilt for that day and yesterday's good version stays in place. In other words, the checks act as a gate within the pipeline, as opposed to being a report that somebody reads afterwards.

## Five checks worth stealing

These are the custom checks that I use, each of which is a few lines of SQL.

The first is `has_rows`, which checks that the table is not empty:

```sql
{% test has_rows(model) %}
select 1 as empty
where not exists (select 1 from {{ model }})
{% endtest %}
```

When applied to a bronze table, this amounts to asking whether the load happened. It runs before anything is built on top of bronze, so a missing load stops the run with a clear message, where otherwise it would produce an empty gold table that looks like an unusually quiet day.

The second is `not_all_null`, which checks that a field still exists:

```sql
{% test not_all_null(model, column_name) %}
select '{{ column_name }}' as all_null
where exists (select 1 from {{ model }})
    and not exists (select 1 from {{ model }} where {{ column_name }} is not null)
{% endtest %}
```

This is the guard against the silent-null problem described in [post 04](../04-medallion-layers/#what-it-costs). When bronze is raw JSON, a field that the source has renamed reads as null in every row, and nothing raises an error. A plain `not_null` test is too strict for most real fields, because sources leave values out of individual records all the time, so the more useful question is whether every row is null. A few nulls in a column are normal, whereas a column that is entirely null almost always means that the schema has changed.

The third is `in_range`, which checks that a value is physically possible:

```sql
{% test in_range(model, column_name, min=none, max=none) %}
select {{ column_name }} as out_of_range
from {{ model }}
where false
    {%- if min is not none %} or {{ column_name }} < {{ min }}{% endif %}
    {%- if max is not none %} or {{ column_name }} > {{ max }}{% endif %}
{% endtest %}
```

You may remember the two readings of exactly `0.0` in [post 02](../02-parquet/#inside-the-file), in a column that ought to stay close to 50. A range check with a minimum of 48 is what flags those. The bounds should be set generously, because the purpose of the check is to catch a change of unit or a sentinel value (such as 0, -1 or 9999) and not to second-guess a real extreme.

The fourth is `every_period`, which checks that nothing is missing. For a table that should have one row per half hour, it generates the periods that the day ought to have and fails if any of them are absent or if any exist that should not. It uses the same `periods_in_day()` macro as the models, so it expects 46 or 50 periods on the appropriate days. Gaps are the most common real fault in time-series data, and they are invisible to every check that only examines the rows which are present.

The fifth is `refers_to`, which checks that a key exists in another table, for example that every site ID in the half-hourly table appears in the table of sites. When this check fails it usually means that the reference data is out of date, and not that the fact itself is wrong.

## Check the day, not the table

By default a dbt test scans the entire table. On a table that grows every day, this means the tests become slower every day, and they also keep reporting the same bad row from last March.

Since each build covers a single day, the checks ought to look at that day only. dbt allows a test to carry a `where` clause:

```yaml
data_tests:
  my_project:
    +where: "reading_date = __day__"
```

The `__day__` token is not part of dbt's syntax. It is a placeholder which a small macro override replaces with the day being built. (dbt wraps the table under test in a macro called `get_where_subquery`, and its documentation suggests overriding that macro for exactly this purpose.) With this in place, every check runs against one day's rows in constant time, and it only reports on what the build has just produced.

## Fail or warn

Every test has a severity of either `error`, which stops the build along with everything downstream, or `warn`, which is only logged.

It is tempting to make everything an error, but I would advise against it, because if a hard failure blocks the pipeline over something that is simply true about the world, people learn to disable the test. The rule I follow is to raise an error when the *structure* is wrong (no rows, a null in a key column, a duplicate key or a field that has vanished), since in those cases the table cannot be trusted and nothing downstream should see it. I raise a warning when a *value* is surprising, such as a number out of range or a period missing from one source, because the world is sometimes surprising, and in those cases the data should continue to flow while a person takes a look.

```yaml
- name: value
  data_tests:
    - in_range:
        arguments: {min: 5000, max: 70000}
        config:
          severity: warn
```

A warning is only useful if somebody sees it. Mine currently go to the task log and nowhere else, which in practice means that nobody sees them, and routing them to a place where a person will look (a chat channel or a daily digest) is the part of this that I have not finished.

## What tests don't catch

Everything described above checks for things that I thought of in advance. The failure that does the most damage is the one that nobody thought of, which is typically a number that is wrong but plausible. A source might silently switch from megawatts to kilowatts in a column where both are within range, or a feed might start double-counting one category, and in both cases every check would pass.

There are tools aimed at this problem, and they are worth knowing about even though my pipeline does not use any of them. Freshness checks report when the newest row is older than it should be, and dbt has this built in for sources. Anomaly detection tracks row counts, null rates and distributions for each day and raises an alert when one of them moves, which is what *Elementary* does inside dbt and what *Monte Carlo* and others sell under the name "data observability". Expectation libraries such as *Great Expectations* and *Soda* offer larger catalogues of the kind of check shown above, together with reporting. Reconciliation compares a total in gold against a figure that the source publishes itself, and when a source provides a control total of that kind, it is the best check available.

There is also one inexpensive habit that is more effective than most tooling, which is to look at the data regularly. A chart of each gold column over time, glanced at once a week, will reveal problems that no assertion is going to find.

To summarise, the code should be tested before it is merged and the data should be tested on every build. The edges of the system can be replaced with real implementations, such as an Iceberg catalog on local disk and a DuckDB file standing in for the lake, so that model tests run the production SQL on hand-made input, and one of those tests should always build the same day twice. A data test is a query that looks for bad rows, and the five described above cover most of what goes wrong in practice. Checks should be limited to the unit being built, with errors reserved for structural problems and warnings used for surprising values.

The next and final post looks at where all of this runs, under the heading of [running it](../09-running-it/).
