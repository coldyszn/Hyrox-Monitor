class MonitorError(Exception):
    """A safe, user-facing error that never includes credentials."""

    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after
