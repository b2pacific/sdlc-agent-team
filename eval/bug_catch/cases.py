"""Bugs planted in working code: (id, task, file, old, new).

The code in code/ is what the team wrote in benchmark run 20261224-180350, with the
coding agent's own tests. Each bug breaks a rule the task states, and the task's
hidden tests catch each one (tests/test_bug_catch.py checks that). The clean cases
must NOT be rejected.
"""
BUGS = [
    ("bank_failed_transfer_opens_fee_account", "bank_transfers", "bank/service.py",
     "        self._check_funds(payer, amount + fee)\n\n        # Nothing below can fail.\n"
     "        if fee and fee_id not in self._accounts:\n"
     "            self.open_account(fee_id, payer.currency)\n",
     "        if fee and fee_id not in self._accounts:\n"
     "            self.open_account(fee_id, payer.currency)\n"
     "        self._check_funds(payer, amount + fee)\n\n"),
    ("bank_reverse_ignores_frozen_receiver", "bank_transfers", "bank/service.py",
     "            account = self._usable(account_id)\n            if change < 0:\n"
     "                self._check_funds(account, -change)\n",
     "            if change < 0:\n"
     "                self._check_funds(self._usable(account_id), -change)\n"),
    ("bank_loaded_bank_forgets_reversals", "bank_transfers", "bank/service.py",
     "            bank._record(Transfer(**item))\n",
     "            bank._record(Transfer(**item))\n        bank._reversed.clear()\n"),
    ("bank_key_reuse_ignores_fee_rate", "bank_transfers", "bank/service.py",
     "if (source, target, amount, fee_rate) != used:",
     "if (source, target, amount) != used[:3]:"),
    ("cron_fires_at_skipped_local_time", "cron_next", "cron.py",
     "                or _wall_clock(candidate) != wall\n", ""),
    ("cron_star_step_is_unrestricted", "cron_next", "cron.py",
     'either_day = fields[2] != "*" and fields[4] != "*"',
     'either_day = fields[2][0] != "*" and fields[4][0] != "*"'),
    ("queue_backoff_starts_when_noticed", "job_queue_bugs", "jobqueue/queue.py",
     "self._attempt_failed(job, job.expires_at)", "self._attempt_failed(job, now)"),
    ("queue_dead_job_keeps_its_key", "job_queue_bugs", "jobqueue/queue.py",
     "            self._finish(job, DEAD)\n",
     "            job.state = DEAD\n            job.token = None\n"),
    ("bucket_exact_amount_refused", "token_bucket", "rate_limiter.py",
     "if current < tokens:", "if current <= tokens:"),
    ("flatten_nested_keys_unchecked", "flatten_dict", "flatten.py",
     "        for key, child in _children(value, sep):\n",
     "        pairs = value.items() if isinstance(value, dict) else enumerate(value)\n"
     "        for key, child in pairs:\n"),
]
CLEAN = [(f"clean_{t}", t, None, None, None) for t in
         ("bank_transfers", "cron_next", "job_queue_bugs", "token_bucket", "flatten_dict")]
CASES = BUGS + CLEAN
