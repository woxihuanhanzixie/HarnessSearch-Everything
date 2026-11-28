"""实验记录持久化前屏蔽凭据，保留普通工具参数与判定依据。"""

import re


SENSITIVE = re.compile(r'api.?key|(?:auth|access|refresh|bearer)[_-]?token|secret|password|authorization|(?:^|_)token(?:_|$)', re.I)


def secret_values(env):
    return sorted({v for k, v in env.items() if v and SENSITIVE.search(k)}, key=len, reverse=True)


def redact(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, '[REDACTED]')
        value = re.sub(r'\b(?:sk-|gh[pousr]_)[A-Za-z0-9_-]{12,}', '[REDACTED]', value)
        return re.sub(r'(?i)(\bBearer\s+)[A-Za-z0-9_.+/=-]+', r'\1[REDACTED]', value)
    if isinstance(value, list):
        return [redact(v, secrets) for v in value]
    if isinstance(value, dict):
        return {redact(k, secrets): '[REDACTED]' if SENSITIVE.search(k) else redact(v, secrets)
                for k, v in value.items()}
    return value
