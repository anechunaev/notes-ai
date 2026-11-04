# Incident 2025-03: Cache Stampede

Date: 2025-03-27, 14:05 to 14:50 UTC. Impact: product pages slow (p95 8 s).

## Timeline
- 14:00 deploy cleared the Redis cache for all product keys at once
- 14:05 thousands of requests recompute the same keys, database CPU at 100%
- 14:30 rate limiter on recompute enabled
- 14:50 latency back to normal

## Root cause
No request coalescing on cache misses.

## Actions
- Add single-flight locking around recompute
- Never flush the whole cache in a deploy
