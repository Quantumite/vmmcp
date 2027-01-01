class VmError(Exception):
    """A failure that is safe to show to the LLM. Never put a token or password in one."""


class AnswerTooLarge(VmError):
    """The agent sent more than the server accepts. The agent is in the guest, and the guest is not
    trusted: without a limit it could fill this machine's memory or disk."""

    def __init__(self, limit: int):
        super().__init__(f"the agent's answer is over the max_file_bytes limit of {limit} bytes")
