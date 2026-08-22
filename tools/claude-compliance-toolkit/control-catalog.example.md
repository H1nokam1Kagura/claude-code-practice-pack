# Control catalog — generic starter

**This is a shape, not a catalog.** Every control below is a placeholder. Replace them with your
own organisation's, drawn from the documents you pinned in `source-map.json`, and keep this file's
rules: they are what stop a compliance tool from inventing authority.

`freshness.py` is what tells you this file is still trustworthy. Run it first.

---

## The three rules that make a catalog worth having

**1. A finding may cite only a control in this file, and only against the document named in its
family header.** Anything you notice with no control behind it goes in an `Unsourced observations`
block, never in the verdict table. A confident sentence with no source is the failure this whole
structure exists to prevent — and it is the one a language model produces most fluently.

**2. Verdicts describe the force of the RULE, not the confidence of the tool.**

| Verdict | Means |
|---|---|
| `MUST` | the written document states this as a requirement. Worth knowing about; still the owner's call. |
| `SHOULD` | misses a standard or a stated best practice. |
| `PASS` | control observed — and say *what* was observed. "The shape is present" is not "the control is correct". |
| **N/A** | out of scope, **with the reason stated**. An unexplained N/A is itself a finding. |
| `SKIPPED` | the check could not run. Unknown. **Never a pass.** |
| `INCONCLUSIVE` | the check *ran* and measured nothing. A failure, not a skip — see `findings.py`. |

**3. A non-binding source cannot produce a MUST.** Mark such families `binding: false` in
`source-map.json`; `cap_verdict()` in `findings.py` enforces the cap in code so it does not rest on
each check remembering. Label those findings as guidance rather than requirement.

---

## Max verdict, and why the column exists

Each control carries the strongest verdict it may ever return. A control whose underlying question
is genuinely unsettled is capped below `MUST` **by design**: asserting a requirement on an
unresolved definitional question is the tool inventing policy, which is exactly what a sourced
catalog is for. Write the cap down next to the control, with the reason, so nobody later reads the
cap as an oversight and "fixes" it.

---

## A — Example family: approved technology and access path

*Source: Example Acceptable Use Policy §Approved Tools · pinned as `example-binding-policy`*

State the definition in force here, quoted or closely paraphrased from the pinned document, so a
reader can see what the controls below are interpreting rather than trusting your reading of it.

| ID | Control | Max verdict |
|---|---|---|
| **A1** | The build authenticates through an approved organisational identity rather than a personal credential. A script that assumes a personal key is non-compliant, not merely fragile. | MUST |
| **A2** | Every external service, connector or plugin the build depends on appears on your approved list. **Unresolved for locally-authored components — see below; until that is settled this reports `SHOULD (unresolved scope)`, never a silent PASS and never an invented MUST.** | SHOULD¹ |
| **A3** | Published permission tiers are respected. A build coding a write path against a read-only integration fails here. | MUST |

¹ Capped by design. See *Max verdict* above.

---

## B — Example family: agentic controls

*Source: Example Secure Coding Standard §Automation · pinned as `example-binding-standard`*

| ID | Control | Max verdict |
|---|---|---|
| **B1** | Least privilege is demonstrable from grants, not from intentions. Read what the build's credential can actually reach. | MUST |
| **B2** | No path exists by which content the build did not author can cause it to act beyond the caller's own authorization. | MUST |
| **B3** | An affirmative approval step precedes multi-step execution, and a human can stop it mid-flight. | SHOULD |

---

## D — Example family: guidance only

*Source: Example Implementation Patterns guide · pinned as `example-guidance`,
`binding: false`*

| ID | Control | Max verdict |
|---|---|---|
| **D1** | Follows the recommended pattern for the integration in use. | SHOULD² |

² The whole family is capped: its source is not binding. `cap_verdict()` rewrites any `MUST` a
check produces here and appends the reason to the finding, so the cap is visible in output rather
than only in this footnote.

---

## Unresolved — surface these, do not answer them

List the questions your documents do not settle, and route each one. The tool's job is to put them
in front of the owner, not to resolve them: answering them would be inventing policy, which is the
one thing a sourced catalog must never do.

| Question | Route to |
|---|---|
| Does the approved-tools list cover components authored in-house? | your security function |
| Which tier applies to an integration not on the published table? | the owner of that integration |
