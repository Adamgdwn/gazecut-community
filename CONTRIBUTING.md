# Contributing to GazeCut

Start with a reproducible report, documentation improvement or a small change
discussed in an issue. Describe the expected and observed result, GazeCut
version, operating system and relevant device setup. Share synthetic examples
where possible. Review logs and screenshots before attaching them. Keep
recordings, transcripts, device identifiers, credentials and other private
material out of public issues and pull requests.

Keep each pull request focused. Explain its purpose, changes, validation and
known limits. Match the existing style. Changes affecting recording, recovery,
media timing, privacy or provider sign-in need maintainer review and relevant
platform evidence. State which of Windows, Linux and macOS you actually tested.
Passing synthetic tests does not establish physical device compatibility.

Use the [source setup guide](docs/getting-started.md) and its native check
commands. See the [platform evidence](docs/platform-status.md). Run the
project's tests and Ruff checks. Report skipped tests and environment limits
honestly. Do not include generated packages, model binaries, `.env` files,
provider components or credentials in a contribution. Maintainers review
contributions before accepting them. A submitted change is not a promise of
acceptance, support or a release date.

## Licence and provenance

You retain copyright in your contributions. Submit original project code,
resources, tests, build scripts and documentation under `GPL-3.0-only`, consistently with
[COPYRIGHT.md](COPYRIGHT.md) and [LICENSE](LICENSE). No copyright assignment or
additional contributor licence agreement is required by this contribution
policy. The project does not acquire unilateral permission to relicense your
work under a proprietary or incompatible licence.

For existing third-party work, identify its original author, source URL, exact
revision, licence and required notices. Keep those notices intact. Explain
changes and compatibility. Never replace a third-party licence with the
project's notice. Obtain review before adding a dependency or externally
created asset. Paid work and employer-owned work need the actual rights
holder's permission; payment alone does not establish those rights.

Disclose material AI or generative-tool assistance, the tool used and any
external inputs relevant to provenance. Review the output and its rights
before submission. Tool use does not waive the provenance requirements.

## Developer Certificate of Origin

Read [DCO.txt](DCO.txt), the Developer Certificate of Origin version 1.1.
Certify each submitted commit with a `Signed-off-by` trailer using an identity
and email address you are entitled to use:

```text
Signed-off-by: Your Name <your-public-email@example.com>
```

`git commit -s` adds the trailer. It certifies provenance under the DCO; it is
not copyright assignment. Commit identity and the sign-off become public and
may be retained indefinitely. Choose the public email address deliberately.
Do not sign for another contributor without the certification permitted by
the DCO. Maintainers check the certification during review; this policy does
not claim an automated DCO check is installed.

## Review workflow

Use this repository's issue templates for a bug, compatibility report or small
documentation correction. See [Support](docs/support.md) and
[Security](SECURITY.md) for private reports. Start with one bounded improvement;
maintainers confirm scope before a substantial implementation. Small wording
corrections can be proposed directly.

Keep reports respectful and focused on observed behavior. Explain the exact
revision, validation, skipped checks and recovery/rollback where relevant. State
which native platforms are verified and which are unverified. Maintainers review
provenance, tests, privacy, compatibility and user impact before merging. Changes
to dependencies, media behavior, provider sign-in, payments, CI permissions or
release infrastructure need separately agreed scope. This source transition
itself makes no application functionality changes.

No automated DCO gate, branch protection or CI workflow is claimed by these
instructions. Repository settings and any future automation need explicit review.
