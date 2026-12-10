# The solver shares a session, so concurrent commands must wait.
lock.acquire()
# /tmp may be mounted noexec; the fixture must be executable.
fixture = workspace / "fake-cli"
