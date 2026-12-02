# Benchmarks

```bash
uv run python scripts/benchmark.py --events 20000 --repeats 5
```

The command reports, as JSON:

- the median async engine throughput, stored-state count, and traced peak memory of a
  repeated-tool-call policy ladder;
- for a `FrequencyPattern` held at its identity limit (`--identities`, 256 by default) by a
  stream of four times as many distinct arguments: the p50 and p99 latency per event, the
  number of stored states, and the size of the serialized state.

It measures BehaviorWeave with the in-memory store, not model or network latency.

A local Windows/Python 3.15 run of the command above measured:

| Measurement | Result |
| --- | --- |
| Repeated-tool-call throughput | about 44,000 to 60,000 events/second |
| Unique-argument stream | 1 stored state, 0.02 MB traced peak memory |
| Frequency, 256 identities | p50 2.2 ms, p99 4 to 6 ms per event; 1 state of 37.6 KB |
| Frequency, 32 identities (`--identities 32`) | p50 0.25 ms, p99 0.5 ms per event; 1 state of 14.0 KB |

These are machine-specific observations, not an SLA. Run the benchmark on your deployment
hardware and backend; with a durable store, add its round trip and the transfer of the state.

Consecutive patterns use one history per scope. A bounded frequency pattern keeps all of a
scope's identities in one state, capped at `max_identities`, so its update cost and state
size grow with the limit; choose the limit near the number of identities a policy must
remember. Sliding windows keep at most `max_entries` events, so per-scope memory stays
bounded however many distinct arguments arrive. Release finished scopes, or give durable stores a `ttl`, so that the number of
scopes stays bounded too.
