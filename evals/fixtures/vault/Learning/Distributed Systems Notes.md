# Distributed Systems Notes

Notes from the reading group, chapter by chapter.

## Consensus

Raft elects a leader per term; a candidate needs votes from a majority. Log entries are committed once a majority has stored them. Paxos is equivalent but harder to explain. Leader leases avoid stale reads.

## Replication

Leader-follower replication is simple but the leader is a bottleneck. Multi-leader setups need conflict resolution: last-writer-wins loses data, CRDTs merge it. Quorum reads and writes with R + W > N give read-your-writes.

## Clocks

Wall clocks drift and jump; never order events by them across machines. Lamport clocks give a total order consistent with causality. Vector clocks detect concurrency. Google Spanner uses TrueTime with bounded uncertainty.

## Failure detection

Heartbeats with timeouts cannot distinguish a slow node from a dead one. The phi accrual detector outputs a suspicion level instead of a boolean. Fencing tokens protect against a zombie leader writing after its lease expired.

## Glossary

- **Availability**: the share of requests that succeed within the SLO.
- **Backpressure**: a slow consumer signals producers to slow down instead of dropping data.
- **Byzantine fault**: a node that lies or sends conflicting messages.
- **CAP theorem**: under a partition choose consistency or availability.
- **CRDT**: a data type whose replicas merge without coordination.
- **Circuit breaker**: stop calling a failing dependency for a cool-down period.
- **Consistent hashing**: keys move minimally when nodes join or leave.
- **Exactly-once**: really at-least-once delivery plus idempotent processing.
- **Gossip**: nodes exchange state with random peers until it converges.
- **Hinted handoff**: a neighbour stores writes for a down node and replays them.
- **Idempotency key**: a client-chosen id so a retried request is applied once.
- **Linearizability**: every operation appears to take effect at one instant.
- **Merkle tree**: hashes of hashes that find differing ranges quickly.
- **Outbox pattern**: write events to a table in the same transaction, publish later.
- **Quorum**: a majority of replicas that must acknowledge an operation.
- **Read repair**: fix stale replicas when a read notices disagreement.
- **Saga**: a long transaction split into steps with compensating actions.
- **Sharding**: splitting data across nodes by key.
- **Snapshot isolation**: each transaction reads a consistent snapshot; write skew is possible.
- **Split brain**: two nodes both believe they are the leader.
- **Tail latency**: the slowest percentiles, which dominate fan-out requests.
- **Two-phase commit**: prepare then commit; blocks if the coordinator dies.
- **Vector clock**: a counter per node that captures causality.
- **Write-ahead log**: append the change durably before applying it.
