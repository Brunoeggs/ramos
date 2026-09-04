"""The Bloomberg workstation agent.

A small program that runs on the machine with Excel and the Bloomberg terminal.
It keeps the local master workbook in step with the security universe Ramos
holds, and returns the resolved values after a refresh -- so the operator's only
manual step is:

    Open Master Excel -> Refresh All -> wait -> Save

**The workbook never leaves this machine.** Only the universe travels down and
only the resolved values travel up; see docs/enrichment-handoff.md.

Nothing here automates Excel or Bloomberg. That boundary is deliberate and stays
until Bloomberg confirm a supported, licence-clean way to drive a BQL refresh.
"""
