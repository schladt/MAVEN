"""Test-only credential backend; never call an installed OS keyring."""


class MemoryKeys:
    def __init__(self):
        self.values = {}

    def get_password(self, service, account):
        return self.values.get((service, account))

    def set_password(self, service, account, password):
        self.values[service, account] = password
