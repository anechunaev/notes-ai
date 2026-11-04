---
tags: [postgres, database]
---
# Postgres Tuning Notes

## Memory
- `shared_buffers`: ~25% of RAM (8 GB on the 32 GB box).
- `effective_cache_size`: ~75% of RAM.
- `work_mem`: 32 MB; it is per sort/hash node, so watch concurrency.

## Autovacuum
Lower `autovacuum_vacuum_scale_factor` to 0.05 on large, hot tables.

## Indexes
Use `pg_stat_statements` to find slow queries; check for sequential scans on big
tables; prefer partial indexes for status columns.
