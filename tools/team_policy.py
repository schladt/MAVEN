"""Only a registered leader can supervise a plain Fleet worker."""
import os


def is_worker():
    return os.environ.get('MAVEN_ROLE') not in (None, '', 'leader')
