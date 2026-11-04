# Runbook: Database Failover

Use when the primary is down for more than 2 minutes.

1. Confirm the primary is really down (not a network split): check from two hosts
2. Promote the replica: `pg_ctl promote -D /var/lib/postgresql/data`
3. Update the service DNS record to the new primary
4. Restart the API pods so connection pools reconnect
5. Open an incident ticket and page the database owner

Never fail over during a running backup restore.

## After the failover
- Rebuild the old primary as a replica with `pg_basebackup`
- Check replication lag stays under 1 MB
- Write the incident timeline the same day
