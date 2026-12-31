---
title: "Giving AI agents tools without giving them your secrets"
author: "James"
date: "2026-12-31"
summary: "The architecture of EnclAI: tools and their credentials run inside a hardware enclave, behind a gateway that checks each call against a policy and signs what happened."
hideBackToTop: true
tags: ["security", "privacy", "tee", "ai"]
draft: false
hideHeader: true
math: false
---

An AI agent is only useful once it can do things: read a customer record, raise a refund, query a database. Each of those needs a credential, and somebody has to hold it.

If the agent holds it, one prompt injection can leak it. If the platform running the agent holds it, every customer has to trust that platform, its administrators and its cloud provider. The usual answer to "can your staff read our API key?" is a contract that says they won't.

EnclAI is a system I built to give a better answer. This article covers how it fits together, what it proves, and where the proof stops.

---

## The problem

Take an agent that calls a payments tool. The **customer** owns the payments API key. The **platform** runs the tool on its own machines. The **agent** decides which calls to make, and can be steered by whatever text it reads.

The customer wants four things:

1. The agent never sees the key.
2. The platform never sees it either, even with root on the host.
3. The tool only does what the customer's policy allows.
4. There is a record of every call that they can check without relying on the platform's word.

The first is about more than the agent. Most agents run on a model hosted by someone else, such as Anthropic or OpenAI, and whatever the agent can see is sent to that provider as context. A key in a prompt, a tool definition or an error message has left the building, and may sit in logs the customer doesn't control. The simplest way not to leak a key to a model provider is for the agent never to have it.

The second is the hard one. Encryption at rest and in transit doesn't help, because the tool has to decrypt the key to use it. At that point the key is in memory, on a machine the platform controls.

---

## Who is trusted

| Party | Trusted? |
|---|---|
| The CPU maker (AMD) | Yes: everything rests on the hardware |
| The customer's own key service and secret store | Yes |
| The tool's code, once the customer has approved it | Yes |
| The platform: its hosts, administrators and control plane | **No** |
| The agent | **No** |

The "yes" rows make up the **Trusted Computing Base** (TCB): everything that has to be sound for the security claims to hold. I covered it in [an earlier post on types of TEEs](/posts/01-genai-and-tee/01-types-of-tees/#trusted-computing-base). The smaller it is, the less there is to attack and the less a customer has to take on faith.

SEV-SNP isolates a whole virtual machine, so its TCB includes the guest's firmware, kernel and system software as well as the tool. That is larger than a process-level enclave such as Intel SGX. In return, an existing tool runs without being rewritten.

What matters most is who is *not* in it. The platform is left out, which is unusual: I was the operator, and the goal was to design myself out of the TCB.

---

## The architecture

```mermaid
flowchart LR
    Agent["AI agent"]
    subgraph Platform["Platform (untrusted)"]
        Hub["Hub: stores the audit log"]
        subgraph VM["Enclave (encrypted VM)"]
            Proxy["Gateway"]
            Tool["Tool"]
        end
    end
    subgraph Customer["Customer (trusted)"]
        KBS["Key service"]
        Vault["Secret store"]
    end
    Agent -->|"tool call over TLS"| Proxy
    Proxy --> Tool
    Proxy -->|"signed entry"| Hub
    VM <-->|"proof first, then secrets"| KBS
    KBS --> Vault
```

- **The enclave** is a small virtual machine whose memory is encrypted by the CPU (AMD SEV-SNP), so the host can run it without being able to read it. It holds the customer's tool, unchanged, with a gateway in front.
- **The key service** belongs to the customer. It decides whether a given enclave may have the secrets. I used [Trustee](https://github.com/confidential-containers/trustee), from the Confidential Containers project.
- **The hub** is the platform's control plane. It has the UI, the workload definitions and the audit log, but no secret values.

To the agent, all of this looks like a normal endpoint. It sends a call and gets a result, and no step hands it a credential.

---

## Secrets go to code, not to people

The platform deploys the tool with a **pointer** to the secret, never the secret itself. The value is fetched from inside the enclave, and only after the enclave has proved what it is:

```mermaid
sequenceDiagram
    participant E as Enclave
    participant K as Customer's key service
    E->>K: may I have this secret?
    K-->>E: prove what you are
    E->>K: report signed by the CPU
    K->>K: genuine hardware? known software? approved configuration?
    K-->>E: secret, encrypted so only this enclave can read it
```

This is [**remote attestation**](/posts/01-genai-and-tee/01-types-of-tees/#remote-attestation). It is how a customer checks the TCB instead of assuming it: the CPU signs a statement of what was started, and the customer's key service compares it with what they approved. If anything differs, nothing is released.

### What is in the report

These are the parts of the SEV-SNP report that matter here:

| Field | What it says | What it is checked against |
|---|---|---|
| `MEASUREMENT` | A hash of what the VM was launched with, such as its firmware and kernel | Values the customer has recorded as known good |
| `HOSTDATA` | 32 bytes fixed at launch. EnclAI puts the hash of the workload's configuration here | The configuration the customer approved |
| `REPORT_DATA` | 64 bytes chosen by the software inside the VM. It ties the report to a fresh key and to the key service's challenge | This request, so an old report can't be replayed |
| TCB version | The versions of AMD's own firmware and microcode | The versions the customer accepts |
| Signature | Made with a key unique to that CPU | AMD's certificate chain |

`MEASUREMENT` says which machine image booted, and is the same for every workload that uses it. `HOSTDATA` is what tells one workload from another.

Attestation also changes who controls access. To stop future releases, the customer removes their approval. They don't have to ask the platform, or trust that it complied.

---

## The policy is part of the identity

Genuine hardware isn't enough. The platform could start a genuine enclave with a different container in it, or with weaker rules.

So the configuration is part of what gets attested. It is bundled into one file, and the SHA-256 of that file becomes `HOSTDATA`:

| In the file | What it fixes |
|---|---|
| Guest configuration | Which key service the enclave talks to |
| Container policy | Which images, commands and mounts the host may start |
| API description | Which operations a REST tool exposes |
| Agent policy | The customer's rules for tool calls |

The customer approves that one hash. Change a rule and the hash changes, and the new version gets no secrets until the customer approves it. For this to hold, the gateway has to enforce the same copy of the rules that was measured. My prototype doesn't check this yet: the gateway should compare its copy with the attested hash at startup, and refuse to run if they differ.

The result is that a customer approves a *behaviour*, not just a program: this tool, with these operations, under these rules.

---

## The gateway

Most tools were never written with a hostile caller in mind, so a small Rust gateway sits in front and applies the customer's policy to each call. For REST tools, it also refuses any operation the tool hasn't declared.

The policy can look inside a call, and not only at which endpoint it hits. This one, for an MCP tool, allows refunds up to a limit:

```rego
default allow := false

allow if {
    input.body.method == "tools/call"
    input.body.params.name == "create_refund"
    input.body.params.arguments.amount <= 100
}
```

The agent's prompt has no say in this. An injected instruction can make the agent *ask* for a refund of 5,000, and the gateway will still refuse.

I think this is the right place to put the control. An agent is non-deterministic: the same prompt can lead to different calls, and no amount of prompting guarantees that it will never make a bad one. A tool call is the opposite. It is structured, with a name and typed arguments, and a rule applied to it gives the same answer every time. You can test that rule, review it and attest it. You can't do any of those with a model's good behaviour.

You can't guarantee what a language model will ask for, but you can decide what happens when it asks.

---

## TLS that ends inside the enclave

In a normal deployment, TLS ends at the platform's load balancer. Everything after that is readable by the platform: the arguments, the results, and any personal data in them. Protecting the memory of the tool would be pointless if its traffic could be read one hop earlier.

So the TLS private key lives inside the enclave, and the gateway uses it to end the connection there, right in front of the MCP server:

```mermaid
flowchart LR
    Agent["AI agent"]
    LB["Platform's load balancer"]
    subgraph VM["Enclave"]
        Proxy["Gateway: holds the TLS private key"]
        Tool["MCP server"]
    end
    Agent -->|"encrypted"| LB
    LB -->|"still encrypted"| Proxy
    Proxy -->|"plaintext"| Tool
```

The key gets there in one of two ways:

- **Released by the customer.** The certificate and private key are secrets like any other, handed over only after attestation. Any HTTPS client works, and this is what I deployed.
- **Created inside the enclave.** The gateway generates the key itself and puts the key's hash in `REPORT_DATA`, so the hardware report vouches for that exact key. The key never exists anywhere else, but the client has to know how to check the report.

Either way, the platform forwards bytes it can't decrypt. It can still see that a connection happened, how much data moved and when.

---

## An audit log you can check

The platform stores the audit log, and the platform isn't trusted. So the log has to be checkable without believing whoever stored it.

The gateway signs each entry with a key released only to the enclave, and each entry includes the hash of the one before it, so ordinary edits and gaps show up. Refused calls are recorded as well, since those are often the ones you want to see.

Request and response bodies can be encrypted *before* they are hashed and signed. That separates two jobs that usually get mixed up: an auditor can check the signatures and the chain without reading the contents, which stay encrypted to the customer's key.

A chain can't show that newer entries exist beyond the last one you were given, so each response carries its entry's number, which the caller can keep as a receipt.

---

## What makes this hard

### Every change needs approval

Tying secrets to an exact configuration has a cost: any change to that configuration is a new identity. A new version of the tool, an edited policy or a different startup command all change `HOSTDATA`, and the new version gets no secrets until the customer approves it. A guest kernel or firmware update changes `MEASUREMENT`, which needs the same treatment.

That is the point of the design, but it slows releases down, and it slows down security patches most of all. The customer also needs a way to see *what* changed, because approving a hash you can't interpret is just clicking yes. And old approvals have to be removed, or the platform could go back to a version with a known hole.

### A zero-day in the tool

The gateway checks what goes *into* the tool. It doesn't control what the tool does next. Suppose the MCP server has an unknown vulnerability, and an attacker reaches it through a call the policy allows. They are now running code inside the enclave, next to the credential. From there they can use the key directly, and those calls never pass through the policy or the audit log.

Attestation doesn't catch this. It proves which version of the code was started, not that the code has no bugs or that nobody has taken it over since. The report would look exactly the same before and after.

It does still help. You know exactly which version was approved to run, so when a vulnerability is announced you can tell which workloads are affected, and withdraw approval for that version so that no new enclave gets secrets with it. An enclave that is already running keeps what it has, so it has to be stopped and its credentials changed.

The rest is ordinary security work: give the tool a credential that can do very little and expires quickly, restrict where it can connect, and keep it small. An enclave protects the tool from the platform. It doesn't protect the tool from itself.

---

## Where the trust ends

Attestation is easy to oversell. It answers one question: *is this exact software, with this configuration, running on genuine hardware?* It leaves these open:

- **The hardware is trusted.** AMD's chips and signing keys have to be sound, and SEV-SNP has had its share of published attacks.
- **Side channels remain.** The host can't read memory, but it can still watch timing and traffic sizes.
- **The host controls availability.** It can always switch the machine off.
- **Approved code is trusted code.** If the tool writes its API key into a response, the enclave will faithfully encrypt, sign and deliver it. Someone still has to review what they approve.
- **Caller identity is a claim.** The log proves what the enclave was told about the caller, not that it was true.

What the design does is move the trust. Without it, a customer trusts the platform's staff, hosts and cloud provider not to look. With it, they trust the hardware, a key service they run themselves, and code they approved. Those are things they can check, or at least choose.
