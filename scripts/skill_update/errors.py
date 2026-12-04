class ToolError(Exception):
    """The command ran but could not finish."""


class Usage(ToolError):
    """The command line or the registry names something that is not there or not valid."""


class Refused(ToolError):
    """A safety check failed. Nothing was changed."""


class Busy(Refused):
    """Another writer holds the lock."""
