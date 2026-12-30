---
title: "04 - Bronze, silver and gold"
author: "James"
date: "2026-12-30"
summary: "What each layer of a medallion lake is for, why bronze should be raw, and how replacing a day at a time keeps a pipeline safe to rerun."
tags: ["data-engineering", "medallion", "idempotency", "dbt"]
draft: false
hideHeader: true
---

The previous two posts covered files ([Parquet](../02-parquet/)) and tables ([Iceberg](../03-iceberg/)), and this one is about what to put in those tables.

The usual answer is the **medallion architecture**, in which there are three layers of tables called bronze, silver and gold, and each layer is built from the one before it. The name comes from Databricks' marketing, although the idea is older than the name, and earlier generations of data engineers called the same layers *raw / cleaned / curated* or *staging / intermediate / marts*. What the layers are called matters much less than each of them having exactly one job.

I got this wrong the first time I built a pipeline on this stack, so that is where the post starts.

| Section | You'll learn |
|---|---|
| [How to get it wrong](#how-to-get-it-wrong) | Typed bronze, and what it costs |
| [Bronze](#bronze) | What the source sent, and nothing else |
| [Silver](#silver) | The same records, typed and de-duplicated |
| [Gold](#gold) | Tables shaped for the people who read them |
| [Replace, don't append](#replace-dont-append) | Idempotent loads, one day at a time |
| [What is a day?](#what-is-a-day) | Time zones, in one place |
| [Late and revised data](#late-and-revised-data) | Why "yesterday" is not one load |
| [What it costs](#what-it-costs) | Storage, speed, and silent nulls |

## How to get it wrong

My first version had two layers. An ingestion job called the source API, parsed each record into a typed Python model and wrote the typed columns to a table that I called bronze, and then a second layer joined and aggregated those tables into what I called silver.

That design did not last long, for three reasons. The first was that I had no copy of what the source had actually sent, so if the parser had a bug or misread a field, the only way to repair the data was to fetch all of it again. The second was that invalid records simply vanished, because a record that failed validation was never stored anywhere, and I could not even count how many there had been. The third was that a change of format at the source would have caused an outage: if the source renamed a field, the parser in the ingestion path would fail the load, and the data for that day would not be captured at all until somebody fixed the code.

This is the old ETL problem from [post 01](../01-where-we-are/), where the transformation happens before the load and the original is lost as a result. I had given my tables the layer names of a modern lake while keeping the behaviour of a warehouse from 2005.

## Bronze

The rule I follow now is that **bronze is what the source sent**. Every bronze table has the same three columns regardless of which source it holds:

```python
SCHEMA = pa.schema(
    [
        pa.field("load_day", pa.date32()),       # the day the load was for
        pa.field("ingested_at", pa.timestamp("us", tz="UTC")),
        pa.field("payload", pa.large_string()),  # one record, as the JSON the source sent
    ]
)
```

A row in one of these tables looks like this:

```txt
load_day     2026-12-28
ingested_at  2026-12-30 01:22:49+00:00
payload      {"publishTime":"2026-12-28T00:30:00Z","startTime":"2026-12-28T00:00:00Z",
              "date":"2026-12-28","period":1,"value":22041}
```

Nothing is parsed, renamed, filtered or de-duplicated at this stage, which means the ingestion job for a source can be very short, since all it has to do is call the API for a given day and save whatever comes back:

```python
def ingest_readings(day: date) -> str:
    records = client.fetch_readings(day)
    return save_bronze("readings", records, day)
```

This arrangement has several benefits. Ingestion becomes very unlikely to fail because of the content of the data: it will still fail if the API is down, but it will not fail because a field has changed its type. Everything above bronze can be rebuilt without calling the source again, which matters more than it might sound, because APIs impose rate limits and not all of them keep their history indefinitely. And adding a new source is easy, because bronze has no schema that needs to be designed for it.

One reasonable objection is that keeping JSON in a string column gives up much of what Parquet is good at, since the payload column has no useful statistics and does not benefit from column pruning. That is true, and it is the price of this design, but bronze is only ever read by the silver build, one day at a time, so it does not need to be fast. (Iceberg's newer `variant` type is designed for exactly this kind of column and will be the natural choice once all the engines you use support it.)

Bronze does not have to be JSON, either. If a source hands you CSV files or database rows then those are what you should keep, because the principle is to store what arrived in the form closest to how it arrived, together with a record of when you received it.

## Silver

Silver contains **one table for each bronze table, holding the same records after they have been typed and cleaned**. There are no joins, no aggregations and no derived values, so if you were to put a silver row next to its bronze payload you would see the same facts in both.

A silver model is short. The one below is written for dbt, which the next post covers, but for the moment it can be read as SQL with a couple of helper macros:

```sql
WITH typed AS (
    SELECT
        {{ field('date', 'date') }} AS reading_date,
        {{ field('period', 'bigint') }} AS period,
        {{ field('startTime', 'timestamptz') }} AS start_time,
        {{ field('publishTime', 'timestamptz') }} AS publish_time,
        {{ field('value', 'bigint') }} AS value
    FROM {{ landed('readings') }}
)

SELECT DISTINCT * FROM typed
WHERE reading_date = {{ day() }}
```

The `field` macro pulls one key out of the JSON and casts it to a type:

```sql
{% macro field(name, type='varchar') -%}
    cast(json_extract_string(payload, '$.{{ name }}') as {{ type }})
{%- endmacro %}
```

The `landed` macro selects the payloads that were loaded for the day being built. The last two lines of the model are the cleaning step, and they are there because of how APIs behave in practice, which is that a request for one day can come back with rows from the neighbouring day and with the same row more than once. The table below shows the row counts for one day of three real sources:

| Source | Rows in bronze | Rows in silver |
|---|---:|---:|
| A half-hourly series | 48 | 48 |
| A price feed | 98 | 96 |
| A 15-second series | 5,761 | 5,760 |

The 15-second series returns one reading too many, which turns out to be the first reading of the following day, and the price feed returns two extra rows. Silver drops them, and because bronze has kept them I can go back and look at exactly what was dropped whenever I have doubts about the rule.

Silver is also the layer in which nested structure is unpacked. One of the sources returns a single record for each location and day, with 24 hourly values held in arrays, so its bronze table contains 644 records while its silver table contains 15,456 rows, one for each location and hour.

What silver deliberately avoids is anything that a reader could disagree with. Grouping categories together, averaging a fine-grained series into coarser buckets and choosing one of two providers are all matters of opinion, and opinions belong in gold.

## Gold

Gold contains **the tables that people actually read**, which are silver tables that have been joined, aggregated and enriched so that they suit a particular use. Examples would be a table with one row per half hour that combines every source, a wide table of features for training a model, or a daily summary.

Two techniques come up in nearly every gold model, and the first of them is the **spine**. Suppose a table is meant to have one row per half hour and is built by joining four sources. If one of those sources is missing its value for 14:30, an inner join will drop that row altogether, and a chart drawn from the table will show a straight line across the gap with nothing to indicate that anything is missing. The way to avoid this is to generate the rows you expect to have first, and then left-join everything else onto them:

```sql
-- Every period of the day, so a period missing from a source is a null, not a
-- missing row.
periods AS (
    SELECT
        {{ day() }} AS reading_date,
        cast(generated_number AS bigint) AS period,
        {{ period_start('generated_number') }} AS period_start
    FROM ({{ dbt.generate_series(50) }}) AS numbers
    WHERE generated_number <= {{ periods_in_day() }}
)

SELECT ...
FROM periods AS p
LEFT JOIN readings AS r ON r.period = p.period
LEFT JOIN prices AS m ON m.period = p.period
LEFT JOIN sensors AS f ON f.period = p.period
```

With the spine in place the row exists and its value is null, which is an accurate description of what happened.

The second technique is to make **choices that are written down**. In my data there are two providers that each report a price for every half hour, and gold produces a single price from them by weighting each one by its volume:

```sql
-- Two providers report; weight by traded volume and ignore one that traded nothing.
SELECT
    period,
    sum(price * volume) / nullif(sum(volume), 0) AS price
FROM prices
GROUP BY period
```

Somebody else could reasonably make a different choice here. Because the choice is made in gold, silver still holds both providers' figures untouched, and the decision can be revisited later without loading anything again.

For readers who know Kimball's work, it is worth noting that gold tables in a lake tend to be wide and flat, as opposed to being arranged as a star schema of facts and dimensions. Star schemas save space and make it cheap to update a dimension, but columnar storage makes both of those advantages less important, because a repeated value costs almost nothing to store (as the 49-byte column in [post 02](../02-parquet/) showed) and a query only reads the columns it asks for. Dimension tables are still worth having when an attribute changes over time and you need to keep its history, but otherwise a flat table is usually fine.

## Replace, don't append

Every table in every layer is built **one day at a time, by replacing that day**. In bronze this means overwriting the rows whose `load_day` matches the day, using the Iceberg overwrite described in [post 03](../03-iceberg/#what-you-get), and in silver and gold it means deleting the day's rows and inserting the new ones within a single transaction.

Building tables this way makes every step **idempotent**, which means that running a step twice leaves the same result as running it once. I think this is the most useful single property that a batch pipeline can have, because it reduces every kind of failure to the same remedy. If a task dies halfway through, or if you are not sure whether last night's load finished, or if the source has revised a day, the answer in each case is to run the step again. The same is true when backfilling a year of history, where each day can be run in any order and as many times as necessary.

The alternative is to append new rows and de-duplicate them later, which works until the first time something is retried, after which every count is slightly too high and it is difficult to tell by how much.

A day is not the only possible unit, since hourly pipelines replace an hour at a time and some pipelines replace a month. What matters is that the unit is fixed, that every build states which unit it is for, and that a build touches nothing outside that unit.

## What is a day?

Replacing data by day requires a precise definition of what "a day" is, and this is the place where pipelines most often go wrong.

Most businesses report by local day. A shop's Tuesday, a trading day and a billing day all run from midnight to midnight in some particular time zone, and that zone usually observes daylight saving. As a result, a local day is not the same as a UTC day for half of the year, and on two days a year it is not 24 hours long. A table with one row per half hour therefore has 48 rows on most days, 46 on one day and 50 on another.

The best defence I know of is to define local midnight in exactly one place and to build everything else on top of that definition. In my models it is a single macro:

```sql
{% macro local_midnight(date) -%}
    (cast({{ date }} as timestamp) at time zone 'Europe/London')
{%- endmacro %}
```

The start of the day, the end of the day, the test for whether a timestamp falls within the day and the number of periods the day contains are all derived from that macro, and no model compares a timestamp to a date directly. The spine shown earlier calls `periods_in_day()` to find out how many rows to generate, and receives 46, 48 or 50 depending on the day.

It also helps to store every instant in UTC, and to convert to local time only when deciding which day something belongs to or when displaying it to a person.

## Late and revised data

The phrase "load yesterday's data" conceals two separate questions, which are when yesterday's data becomes available and when it becomes final.

For most real sources, the answer to the first is that it depends on the feed, and the answer to the second is later than you would expect. Among the feeds I load, most are published by the following morning, but one arrives more than a week after the day it describes, and nearly all of them can be revised afterwards as measurements are corrected.

The combination of layers and replacement by day copes with this without any special cases. Each source has its own lag, so the loader for the slow feed runs every day and fetches the day from 14 days earlier. A gold table that uses the slow feed is built twice for every day, once on the following morning from whatever is available and again two weeks later when the rest arrives, with the second build replacing the first. And a revision is treated as just another load of the same day, in which bronze is overwritten and silver and gold are rebuilt for that day, so that nothing downstream needs to know that a revision took place.

How that second build gets triggered is the orchestrator's responsibility, and it is covered in [post 06](../06-orchestration/).

## What it costs

Having three layers is not free, and there are three costs worth knowing about.

The first is **storage**, because the same data exists three times and one of those copies is JSON. At a small scale this is negligible, but at a large scale it becomes a noticeable part of the bill, and people often control it by setting a retention period on bronze (keeping 90 days, for example). Doing so gives up the ability to rebuild older data from bronze, so it is a decision to make carefully.

The second is **latency**, because data has to pass through two builds before anyone sees it. For a daily batch that delay is irrelevant, but if you need data within seconds of it being produced then the medallion layout is the wrong shape for the problem, and a streaming design would suit it better.

The third is **silent nulls**, which is the subtlest of the three. In my first design, a renamed field caused the parser to fail loudly. In the current design, calling `json_extract_string(payload, '$.period')` on a payload that no longer contains that key returns null, the cast succeeds, and silver fills up with nulls without anything failing. Keeping bronze raw moves the problem of format changes from ingestion to silver, which is where I would prefer it to be, but that is only acceptable if something is watching for it. For that reason, every silver column that matters has a check which fails when all of its values are null, and [post 08](../08-testing/) describes those checks.

To summarise, bronze holds what the source sent without any changes and uses one schema for every source, silver holds the same records after typing and de-duplication without adding any opinions, and gold holds the tables that people read, which is where all the opinions go. Each table is built one day at a time by replacing that day, so that every failure has the same remedy, and "a day" is defined in a single place with all instants kept in UTC.

The next post covers the tools that build silver and gold, which are [dbt and DuckDB](../05-dbt-and-duckdb/).
