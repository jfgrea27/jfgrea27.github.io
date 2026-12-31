---
title: "Projects"
summary: "Projects I have built and my open source contributions."
draft: false
---

## My projects

Things I started and built myself.

### EnclAI

April to August 2026, founder. No longer active.

A trust layer for AI agents. Agents call tools through a gateway, written in Rust, that runs inside an attested AMD SEV-SNP enclave:

- the agent never sees the API keys;
- policies can block a call before it happens;
- every call is signed into a tamper-evident audit log.

[enclai.co](https://enclai.co) | [How it works](/posts/10-enclai-architecture/)

### osiview

A command line tool, written in Rust, that makes a web request and prints every packet it caused, decoded layer by layer from the Ethernet frame up to the HTTP response:

- the packet decoders are written by hand from the RFCs, with no packet libraries;
- for HTTPS, it decrypts the TLS itself.

[Code](https://github.com/jfgrea27/osiview) | [Down the OSI stack](/posts/09-down-the-osi-stack/)

## Open source contributions

Changes I have made to other people's projects.

### Confidential Containers

[Trustee](https://github.com/confidential-containers/trustee) checks that an enclave is genuine before handing it secrets. It is written in Rust.

- Added Google Cloud Secret Manager as a place to store those secrets ([#1469](https://github.com/confidential-containers/trustee/pull/1469)), with the [documentation](https://github.com/confidential-containers/confidentialcontainers.org/pull/190).
- Added build flags for the GCP and AWS backends ([#1495](https://github.com/confidential-containers/trustee/pull/1495), [#1496](https://github.com/confidential-containers/trustee/pull/1496)).

### Kargo

[Kargo](https://github.com/akuity/kargo) promotes changes between environments with GitOps. It is written in Go.

- Added regex filters to choose which image and commit tags to allow or ignore ([#5142](https://github.com/akuity/kargo/pull/5142)).
