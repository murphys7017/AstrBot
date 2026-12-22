import locale
import os
import re
import threading
from logging import Logger


class LogPipe(threading.Thread):
    def __init__(
        self,
        level,
        logger: Logger,
        identifier=None,
        callback=None,
    ) -> None:
        threading.Thread.__init__(self)
        self.daemon = True
        self.level = level
        self.fd_read, self.fd_write = os.pipe()
        self.identifier = identifier
        self.logger = logger
        self.callback = callback
        self.reader = os.fdopen(self.fd_read, "rb")
        self.start()

    def fileno(self):
        return self.fd_write

    def run(self) -> None:
        with self.reader:
            for chunk in self.reader:
                for raw in re.split(rb"\r\n|\r|\n", chunk.rstrip(b"\r\n")):
                    try:
                        line = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        line = raw.decode(locale.getencoding(), errors="replace")
                    line = line.strip()
                    if self.callback:
                        try:
                            self.callback(line)
                        except Exception:
                            self.logger.exception(
                                "[%s] Failed to process a subprocess log line",
                                self.identifier,
                            )
                    self.logger.log(self.level, "[%s] %s", self.identifier, line)

    def close(self) -> None:
        fd, self.fd_write = self.fd_write, None
        if fd is not None:
            os.close(fd)
