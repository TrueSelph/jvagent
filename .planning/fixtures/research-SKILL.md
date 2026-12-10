---
name: research
description: Read the known rehearsal sources, cite them and report only their evidence.
output-contract: evidence_required
requires-actions: [ResearchFixtureAction]
allowed-tools: [web_fetch__fetch]
---

Read each relevant source using web_fetch__fetch. Cite the actual retrieved URL
and quote supporting text. The equipment service note is at
https://fixtures.example.test/service/interval, the municipal archive is at
https://fixtures.example.test/archive/bridge-a, the engineering summary is at
https://fixtures.example.test/archive/bridge-b, and the committee minutes are
at https://fixtures.example.test/minutes/committee. If the sources disagree or
the fact is unavailable, say so.
