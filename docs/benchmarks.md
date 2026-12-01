# Benchmarks

```bash
uv run python scripts/benchmark.py --events 20000 --repeats 5
```

The command reports median async engine throughput, stored-state count, and traced peak
memory as JSON. It measures a repeated-tool-call policy ladder, not model latency.

A local Windows/Python 3.14 run with 5,000 events and three repeats measured about 115,000
events/second and 0.02 MB traced peak memory for the unique-argument stream. This is a
machine-specific observation, not an SLA. Run it on your deployment hardware and backend.

Consecutive patterns use one history per scope. Frequency patterns use one counter per
identity, capped at `max_identities` per scope, and sliding windows keep at most
`max_entries` events, so per-scope memory stays bounded however many distinct arguments
arrive. Release finished scopes, or give durable stores a `ttl`, so that the number of
scopes stays bounded too.
