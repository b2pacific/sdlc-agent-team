# bank

A small in-memory bank. `bank.service.Bank` is the public API.

## Rules every operation follows

1. **Money is an `int` in minor units** (cents). Validate amounts with
   `money.check_amount`. Rates are decimal strings, applied with
   `money.apply_rate` (rounds half to even). Never use floats.
2. **Operations are atomic.** If an operation raises, balances, accounts, the
   journal and every other piece of state are exactly as they were before.
3. **The journal is the source of truth.** Every state change is recorded as an
   event, and `replay.replay(events)` must rebuild an equivalent `Bank` from the
   events alone: one whose `to_dict()` equals the original's and which behaves
   the same from then on.
4. **Persistence round-trips.** `Bank.from_dict(json.loads(json.dumps(bank.to_dict())))`
   behaves the same as the original bank. Data saved by an older version of the
   package must still load.
5. **Callers can't reach internal state.** Anything returned to a caller is an
   immutable value or a copy.
6. **Errors** are subclasses of `errors.BankError`.

A frozen account can't send or receive money. An account's balance may go down
to `-overdraft`, never below it.
