"""A non-interactive client for the Comfy3D gateway."""

import re

VERSION = "1.15.0"
JOB_ID = re.compile(r"[a-f0-9]{32}")


class BridgeError(Exception):
    def __init__(
        self,
        code,
        message,
        *,
        exit_code=2,
        retry=False,
        next_command=None,
        job_id=None,
        field=None,
    ):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.retry = retry
        self.next_command = next_command
        self.job_id = job_id
        self.field = field
        self.submitted = None

    def details(self):
        result = {
            "code": self.code,
            "message": str(self),
            "retryable": self.retry,
            "next_command": self.next_command,
        }
        if self.field:
            result["field"] = self.field
        return result


def invalid(message, field=None):
    raise BridgeError("INVALID_INPUT", message, field=field)


def check_id(value):
    if not isinstance(value, str) or not JOB_ID.fullmatch(value):
        raise BridgeError(
            "INVALID_ID", "Expected a job ID of 32 lowercase hexadecimal characters."
        )
    return value
