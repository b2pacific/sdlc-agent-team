# jobqueue

An in-memory job queue. `jobqueue.Queue` is the public API. Time comes from the
`clock` passed to the queue (seconds, as a float).

## Behaviour

**Order.** `claim()` returns the ready job with the highest `priority`; jobs of
equal priority come out in the order they were submitted, also after a retry.

**Leases.** `claim()` gives the worker a `Lease` (job id, token, payload,
attempt, expiry) for `lease_seconds`. The lease has expired once
`clock() >= expires_at`. `heartbeat(lease)` extends it to a full `lease_seconds`
from now. `complete`, `fail` and `heartbeat` raise `LeaseLost`, and change
nothing, unless the lease is the job's current one and hasn't expired, whether
or not another worker has claimed the job since.

**Attempts.** Every claim is an attempt; `Lease.attempt` starts at 1. An attempt
ends in failure if the worker calls `fail()` or lets the lease expire. After a
failed attempt the job is retried with backoff, until `max_attempts` attempts
have been made; then it becomes `dead`. Both kinds of failure are treated alike.
An expired lease counts as failed at the moment it expired, so that's when the
backoff starts.

**Backoff.** The wait after failed attempt *n* is `base_delay * 2 ** (n - 1)`
seconds, at most `max_delay`.

**Dedup.** While a job with a `dedup_key` is unfinished (`ready`, `waiting` or
`leased`), submitting the same key returns the existing job's id and adds
nothing. Once that job is finished (`done`, `dead` or `cancelled`) the key is
free again.

**Cancel.** `cancel(job_id)` cancels an unfinished job and returns True; for a
finished job it returns False. A worker holding its lease loses it.

**Payloads** belong to the queue. Changes the submitter or a worker makes to
their own object never affect the queue or later attempts.

**Queries.** `state(job_id)` and `stats()` (a count for each state, including
zeros) are correct as of the current clock time, even when nobody has called
`claim()` since a lease expired or a wait ended. `stats()` returns a new dict.
