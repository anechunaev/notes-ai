# Incident: database outage, 2024-11-03

## Timeline
- 02:10 disk usage alert on the primary
- 02:25 primary stops accepting writes
- 03:40 service restored after failover

## Root cause
WAL files piled up because a replication slot for a decommissioned replica was never
dropped. The disk filled and Postgres stopped accepting writes.

## Follow-ups
- Alert on replication slot lag.
- Runbook for dropping stale slots.
