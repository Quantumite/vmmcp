class VmError(Exception):
    """A failure that is safe to show to the LLM. Never put a token or password in one."""
