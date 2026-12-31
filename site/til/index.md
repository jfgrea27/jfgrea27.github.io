---
title: "Today I Learnt"
summary: "A running log of things I learn day to day."
date: 2025-11-29
draft: false
hideBackToTop: true
hideHeader: true
hidePagination: true
---

A running log of things I learn day to day, whatever the day.

---

## 2026-12-31

Data engineering has moved in three ways:

- **Storage and compute are separate.**
    - Before: Hadoop ran both on the same machines, so you scaled both together.
    - Now: data sits in object storage (e.g. S3) and compute runs on top, only when needed.
- **Formats are open.**
    - Before: data was locked in a warehouse's proprietary format, readable only by its own engine.
    - Now: Parquet files, served as Iceberg tables. Spark, Trino, DuckDB, etc. can all read the same copy.
- **ELT instead of ETL.**
    - Before: transform first, then load. If requirements changed, the raw data was often gone.
    - Now: load raw data first, transform later. If the logic changes, replay from raw.
    - This is the idea behind the **medallion architecture**: bronze (raw), silver (cleaned), gold (ready to use).

More on this in [Data engineering in 2026](/posts/10-data-engineering/).

---

## 2026-01-23

Notes taken from reading chapters 4/5 of [Deciphering Data Architectures](https://learning.oreilly.com/library/view/deciphering-data-architectures/9781098150754/) by James Serra.

### The Relational Data Warehouse

A relational data warehouse is a SQL database that has aggregate information from different sources.
It is not a dumping ground for data, since it is structured.
Usually constructed as a denormalised table (as opposed to database views, since these would impact the underlying tables).

An ETL may be used to hydrate the RDW.

Why use a RDW?

- Reduce stress on production system
- Optimize for read access.
- Integrate multiple data sources.
- Upgrade against application upgrades.
- Single source of truth for analytical data (don't have inconsistency in the analytical system, only a single analytics db).

Generally, you take a **top-down** approach when building the RDW:

- Determine what is the data you want to store
- Build the tables
- Get the data in via ETL.

Drawbacks:

- Complexity
- High costs
- Data latency
- Limited flexibility

How to determine what data to extract and add in the ETL?

- Timestamp
- Change Data Capture (INSERT, UPDATE in the application database).

### Data Lake

A data lake is a dumping ground for raw data.
It is schema-on-read (a.k.a. you determine the schema of the data when you look it up). This is a big contrast with RDW above.

Why use?

- No upfront cost, just dump
- RDW usually requires a batch, here we don't need any of this, can just dump whenever.

Generally you use a **bottom-up** approach when building data lakes:

- Ingest the data (just in case == **data stockpiling**).

See the difference between top-down and bottom-up in this picture

![alt text](til-2026-01-23-top-vs-down.png "Top-down vs Bottom-up approach")

Generally, you should organise your data lake in layers:

- Raw layer (raw events)
- Conformed layer - e.g transformed to JSON
- Cleansed layer - enriched (e.g. integrate with some other data input).
- Presentation layer - ready for use by business applications.
- Sandbox layer - copy of raw layer for experiments.

Create folder structure for each layer, helps with

- Data segregation
- Access control
- Performance optimization
- Backup and disaster recovery
- Data partitioning

---

## 2026-01-20

Notes taken from reading chapters 1/2 of [Deciphering Data Architectures](https://learning.oreilly.com/library/view/deciphering-data-architectures/9781098150754/) by James Serra.

### What is Big Data?

Big Data is **all the data** you can think of in your org. (Enterprise Resource Planning (ERP), Customer Relationship Management (CRM), etc.).

There are 6 characteristics of Big Data

- Volume - how much there is.
- Variety - type of data (XML, JSON, etc.).
- Velocity - how quickly is it generated.
- Veracity - how valid is it.
- Variability - how variable is it.
- Value - how much value does it have.

Each company is on a journey towards **data maturity**.

### Types of Data Architectures

1. Relational databases (SQL). Good for OLTP, bad for analytics.
2. Relational Data Warehouse (RDW)
    - Data processing + data storage
    - Relational, schema-on-write, the data is schematised when writing it.
    - Data in relational db is copied in RDW.
    - Not optimized for large amounts of data
3. **Data Lake**
    - Only a storage (objects, e.g. Hadoop's HDFS)
    - Think of it as a file system
    - Schema-on-read, data is unstructured in write
    - Limited scalability.
    - Ease of write (compared to RDW), but hard of use since no schema.
4. **Modern Data Warehouse**
    - Combination of 2 and 3.
5. **Data Fabric**
    - Think 4 but with more bells and whistles (APIs, metadata, etc.)
6. **Data Lakehouse**
    - Get rid of the relational part of a **Modern Data Warehouse**, but have Delta Lake (a wrapper on top of the unstructured data, so looks relational).
7. **Data Mesh**
    - Decentralised data application, more on these in later chapters.

---

## 2025-11-29

Generally, in a CI/CD pipeline, _it is better to make the CI do the heavy lifting (artifact creations) than the CD_.

Longer CD tasks will make rollbacks less easy, which isn't really desired.
