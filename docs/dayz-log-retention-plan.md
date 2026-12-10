# Issue #1192 — log lifecycle, increment 1

This increment provides a read-only Linux DayZ planner, not a production cleanup
service. It does not change startup options or implement a scheduler.

Suggested retention defaults for verified closed files: LOG 7 days / 100,
RPT 7 days / 50, ADM 30 days / no count ceiling, MDMP 3 days / 5.
ADM stays protected unless an explicit administrative policy permits planning.
Investigation holds and uncertain closure always take precedence.
Count applies only to verified closed and otherwise eligible files.
No arbitrary recursive extension-based cleanup is allowed.

The initial allowlist is restricted to timestamped DayZServer filenames in
the direct profiles directory; additional observed log families must be
confirmed before adding them. Directory symlinks, nonregular files and
multiply linked files are excluded. A bounded scan fails rather than
returning a partial plan. The planner is not wired into customer APIs or
privileged maintenance.

Remaining: inspect actual file families and generation flags on the VPS;
establish reliable trusted closure evidence for each platform and adapter;
integrate approved policy and holds, scheduled dry-run, audit, bounded
retention execution with race-safe revalidation, tests and homologation.
Do not change native logging flags without evidence and authorization.

## Increment 2 — read-only generation diagnostics

The Linux diagnostics group direct profiles log files by normalized filename,
extension, bytes and UTC modification day, including unrecognized families.
Unknown files remain outside the retention allowlist. Only recognized log flag
names are returned, not the complete startup command or file contents.
Modification dates cannot be treated as creation or restart evidence.
The separate retention preview reports protection reasons and never accepts
closure claims or permits execution. Neither component is yet wired to a live
Agent or scheduler. The live audit is blocked by remote host availability.
