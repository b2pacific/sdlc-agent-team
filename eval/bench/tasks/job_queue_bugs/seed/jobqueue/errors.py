class LeaseLost(Exception):
    """The lease has expired or is no longer the job's current one."""


class UnknownJob(KeyError):
    pass
