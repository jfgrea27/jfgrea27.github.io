---
title: "02 - Parquet"
author: "James"
date: "2026-12-30"
summary: "What is inside a Parquet file: row groups, column chunks, encodings and the footer, measured on four weeks of sensor readings."
tags: ["data-engineering", "parquet", "duckdb", "pyarrow"]
draft: false
hideHeader: true
---

Every table in a lake is, at the lowest level, a set of Parquet files. Iceberg, DuckDB and dbt all depend on what this format can do, so it is worth looking inside one before moving up the stack.

Parquet came out of Twitter and Cloudera in 2013, and its design follows Google's Dremel paper, which describes the system behind BigQuery.

| Section | You'll learn |
|---|---|
| [Rows vs columns](#rows-vs-columns) | Why analytics wants data stored by column |
| [The same data, five ways](#the-same-data-five-ways) | JSON, CSV and Parquet sizes for one real table |
| [Inside the file](#inside-the-file) | Row groups, column chunks, pages, and the footer |
| [Encodings](#encodings) | Dictionary, run-length and delta |
| [Reading less](#reading-less) | Projection and predicate pushdown, counted in bytes |
| [Why this suits S3](#why-this-suits-s3) | Range requests |
| [Sort order matters](#sort-order-matters) | The same rows, shuffled, are six times bigger |
| [What Parquet is bad at](#what-parquet-is-bad-at) | Updates, small files, and wide rows |
| [Best practices](#best-practices) | File and row group sizes, sorting, compression, types, partitioning |

## Rows vs columns

A CSV file, a JSON file and a Postgres table all store data **by row**, with every field of the first record written before any field of the second. That suits an application, which usually wants one whole record at a time.

Analytics asks a different kind of question. *What was the average reading last week?* needs one column out of many across millions of rows, and in a row layout the reader has to step past every other field to reach it.

A **columnar** format stores all the values of one column together. A query then reads only the columns it names, and because neighbouring values have the same type and are often similar, they compress much better.

## The same data, five ways

The table I use in this post is a plain time series with a sensor reading every 15 seconds. (It happens to be the frequency of a power grid, which stays close to 50 Hz.) Four weeks of it is 160,472 rows:

```txt
  measurement_date dataset          measurement_time  frequency
0       2026-12-01    FREQ 2026-12-01 00:00:00+00:00     50.135
1       2026-12-01    FREQ 2026-12-01 00:00:15+00:00     50.105
2       2026-12-01    FREQ 2026-12-01 00:00:30+00:00     50.063
3       2026-12-01    FREQ 2026-12-01 00:00:45+00:00     49.992
4       2026-12-01    FREQ 2026-12-01 00:01:00+00:00     49.971
```

I exported it from DuckDB in each format:

```sql
COPY f TO 'freq.json' (FORMAT json);
COPY f TO 'freq.csv' (FORMAT csv, HEADER);
COPY f TO 'freq_snappy.parquet' (FORMAT parquet, COMPRESSION snappy);
```

| Format | Size (bytes) | Smaller than JSON |
|---|---:|---:|
| JSON lines | 18,276,153 | 1x |
| CSV | 7,364,109 | 2.5x |
| CSV, gzipped | 740,296 | 25x |
| Parquet, default settings | 1,295,778 | 14x |
| Parquet, v2 encodings and Zstandard | 187,611 | 97x |

> **Note:** How well data compresses depends heavily on the data. A regular time series with few distinct values is close to the best case for Parquet, so treat these numbers as an illustration and not as ratios to expect on your own data.

Parquet with default settings is more than five times smaller than CSV, and very little of that comes from compression, since with compression switched off the file is still only 1,474,285 bytes. The gzipped CSV is smaller still, but it has to be decompressed from the first byte before anything can be read, whereas Parquet can return one column for one week without touching the rest. The last row is the interesting one, and we will come back to it.

## Inside the file

A Parquet file is laid out like this:

```txt
PAR1                              4-byte magic number
┌ Row group 0 ──────────────────┐
│  column chunk: measurement_date
│  column chunk: dataset
│  column chunk: measurement_time
│  column chunk: frequency
└───────────────────────────────┘
┌ Row group 1 ──────────────────┐
│  ... the same four columns
└───────────────────────────────┘
Footer                            schema, where every chunk is, statistics
<footer length>                   4 bytes
PAR1                              magic number again
```

A **row group** is a horizontal slice of the table (122,880 rows by default in DuckDB). Within it, each column is stored separately as a **column chunk**, which is divided into **pages** that are encoded and compressed. The **footer** holds the schema and, for every column chunk, its byte offset, size and statistics (minimum, maximum and null count).

The footer is at the end so that a writer can stream the data out and record afterwards where everything landed. A reader works from the back: it reads the last 8 bytes to get the footer's length, then the footer, and then knows where every column lives without having read any data.

```python
with open("freq_snappy.parquet", "rb") as f:
    head = f.read(4)
    f.seek(-8, 2)
    tail = f.read(8)
print(head, struct.unpack("<I", tail[:4])[0], tail[4:])
```

```txt
b'PAR1' 1047 b'PAR1'
```

The footer for 160,472 rows is 1,047 bytes. DuckDB's `parquet_metadata` function shows what is in it:

```sql
SELECT row_group_id, path_in_schema, num_values,
       stats_min_value, stats_max_value, total_compressed_size
FROM parquet_metadata('freq_snappy.parquet');
```

```txt
   row_group_id    path_in_schema  num_values         stats_min_value         stats_max_value  total_compressed_size
0             0  measurement_date      122880              2026-12-01              2026-12-22                    197
1             0           dataset      122880                    FREQ                    FREQ                     49
2             0  measurement_time      122880  2026-12-01 00:00:00+00  2026-12-22 11:21:45+00                 847656
3             0         frequency      122880                     0.0                  50.225                 141158
4             1  measurement_date       37592              2026-12-22              2026-12-28                     86
5             1           dataset       37592                    FREQ                    FREQ                     49
6             1  measurement_time       37592  2026-12-22 11:22:00+00  2026-12-28 23:59:45+00                 259342
7             1         frequency       37592                  49.768                  50.214                  44938
```

The compressed sizes in the last column explain most of the file. `dataset` holds the string `FREQ` 122,880 times in 49 bytes, and `measurement_date` holds 22 dates in 197 bytes. `frequency` takes 141 KB, and `measurement_time` takes 848 KB, which is about two thirds of the file.

The statistics also show a minimum of `0.0` in a column that should stay between about 49 and 51. The source has two readings of exactly zero that nothing upstream removed, and the footer turns out to be a cheap place to spot that kind of problem.

## Encodings

Before compressing, Parquet **encodes** each column in a way that suits its values, which is why even the uncompressed file was much smaller than the CSV.

- **Dictionary encoding** writes each distinct value once and replaces the column with small integers pointing into that dictionary. `frequency` has only 424 distinct values, so each one is stored as a 9-bit index in place of an 8-byte number.
- **Run-length encoding** stores a repeated value once with a count. The `dataset` column is a single run of `FREQ`, and the date column is 22 runs.
- **Delta encoding** stores the differences between neighbouring values, which suits numbers that change by small amounts.

PyArrow shows which encoding each chunk used:

```python
rg = pq.ParquetFile("freq_snappy.parquet").metadata.row_group(0)
for i in range(rg.num_columns):
    c = rg.column(i)
    print(c.path_in_schema, c.physical_type, c.encodings,
          c.total_uncompressed_size, c.total_compressed_size)
```

```txt
measurement_date INT32 ('PLAIN_DICTIONARY',) 191 197
dataset BYTE_ARRAY ('PLAIN_DICTIONARY',) 45 49
measurement_time INT64 ('PLAIN',) 983063 847656
frequency DOUBLE ('PLAIN_DICTIONARY',) 142008 141158
```

`measurement_time` is `PLAIN`, meaning every timestamp is written in full as 8 bytes. A dictionary would not help because every value is different, but the values rise by exactly 15 seconds each row, which is the ideal case for delta encoding. DuckDB does not use it by default because older readers may not understand it, so it has to be requested:

```sql
COPY f TO 'freq_v2_zstd.parquet'
    (FORMAT parquet, COMPRESSION zstd, PARQUET_VERSION v2);
```

```txt
0 measurement_date INT32 ('RLE_DICTIONARY',) 190 164
0 dataset BYTE_ARRAY ('RLE_DICTIONARY',) 45 63
0 measurement_time INT64 ('DELTA_BINARY_PACKED',) 1842 81
0 frequency DOUBLE ('RLE_DICTIONARY',) 142008 140510
```

The timestamp column went from 847,656 bytes to 81, and the file from 1.3 MB to 188 KB. The encoding does most of the work here and the codec very little: with v2 encodings, the gap between no compression (192,547 bytes) and Zstandard (187,611) is under 3%.

## Reading less

The other half of Parquet's value is the data a query never reads. **Projection pushdown** means reading only the columns a query names, and **predicate pushdown** means using the footer's statistics to skip row groups that cannot contain a match.

To measure both, I wrapped the file in an object that records every read and passed it to PyArrow:

```python
class Counting(io.FileIO):
    def read(self, n=-1):
        pos = self.tell()
        data = super().read(n)
        self.reads.append((pos, len(data)))
        return data
```

```txt
file size                                             1,295,778 bytes

open (footer only)                              1 reads     65,536 bytes
select *                                        2 reads  1,359,011 bytes
select frequency                                3 reads    251,632 bytes
select measurement_date                         3 reads     65,819 bytes
frequency where time >= 25 Dec                  2 reads    369,816 bytes
```

Opening the file is one read of the last 64 KB, because the reader does not know the footer's length in advance and fetches a chunk large enough to contain it. Selecting `frequency` adds only the two `frequency` chunks, and the 1.1 MB of timestamps is never touched. Selecting `measurement_date` reads 283 bytes of data on top of the footer.

The filtered query asks for readings from 25 December. The footer says row group 0 ends on 22 December, so it is skipped entirely, including its 141 KB of `frequency` values, on the strength of a statistic about a different column.

Parquet also has a **page index**, which records statistics per page, and **bloom filters**, which answer whether an exact value appears in a chunk at all. I won't go through them here.

## Why this suits S3

Object storage has no `seek`, but it does support the HTTP `Range` header, and each read above maps to one range request using the offsets in the footer:

```txt
GET /bucket/freq.parquet   Range: bytes=-65536           the footer
GET /bucket/freq.parquet   Range: bytes=847906-989063    frequency, row group 0
GET /bucket/freq.parquet   Range: bytes=1248541-1293478  frequency, row group 1
```

This is why an engine on a laptop can query files it has never downloaded. A 10 GB file in S3 costs a few kilobytes to open, and a query pays only for the columns and row groups it needs.

## Sort order matters

Everything so far depended on the rows being in time order. Here are the same rows written in random order with the same settings:

| | Size |
|---|---:|
| Sorted by `measurement_time` | 187,611 |
| Shuffled | 1,125,412 |

The file is six times larger, because the deltas between timestamps are now random and the dates no longer come in runs. The statistics stop being useful too:

```txt
0 2026-12-01 00:00:15+00:00 2026-12-28 23:59:45+00:00
1 2026-12-01 00:00:00+00:00 2026-12-28 23:58:15+00:00
```

Both row groups span the whole month, so no filter on time can skip either. Parquet does not sort anything itself. It records statistics about whatever order it was given, so the order has to come from the writer.

## What Parquet is bad at

- **Changing data.** A file cannot be edited in place, so changing one row means rewriting the file. Updates in a lakehouse are new files plus a note of which old rows to ignore, which is the table format's job and the subject of the next post.
- **Small files.** Every file costs at least one request for its footer, which a file of 48 rows cannot justify. The next post shows how this builds up.
- **Fetching one row.** Parquet has to decode a page from every column to return a single record, and a database does that far better ([post 07](../07-serving/)).
- **Very wide data.** A table with thousands of columns has a footer of megabytes that every reader must parse first. New formats such as Lance and Vortex are aimed at this, though I would still choose Parquet today.

## Best practices

- **Aim for files of 128 MB to 1 GB.** This is the nearest thing to a standard size. Iceberg's default target is 512 MB and Delta Lake's is about 1 GB. Smaller files cost more in requests and metadata than they hold in data, so when data arrives in small pieces, compact it periodically.
- **Leave the row group size near its default.** Smaller groups allow more skipping but add overhead. A file should hold several, because a file with one row group cannot be partly skipped.
- **Sort by the column you filter on** before writing. It makes files smaller and statistics useful at the same time.
- **Use Zstandard.** It gives smaller files than Snappy at a similar speed, and every current reader supports it.
- **Turn on the newer encodings** if all of your readers support them.
- **Give columns their real types.** A timestamp stored as a string cannot be delta-encoded, and its statistics sort alphabetically.
- **Do not over-partition.** A partition that holds less than a file's worth of data guarantees small files. Each one should hold at least a few hundred megabytes.
- **Keep the schema consistent across files.** Parquet does not enforce this, and a table format does.
- **Select only the columns you need,** since `SELECT *` gives up most of the benefit.

The files themselves are immutable, so the next post is about building a table that changes out of files that cannot, using [Iceberg](../03-iceberg/).

## Further reading

- The [Parquet format specification](https://parquet.apache.org/docs/file-format/)
- Melnik et al., [*Dremel: Interactive Analysis of Web-Scale Datasets*](https://research.google/pubs/dremel-interactive-analysis-of-web-scale-datasets-2/) (2010)
- DuckDB's [Parquet documentation](https://duckdb.org/docs/stable/data/parquet/overview), for `parquet_metadata` and the write options
