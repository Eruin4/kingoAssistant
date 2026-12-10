from abc import ABC, abstractmethod
from typing import Protocol

class Service(ABC):
    @abstractmethod
    def execute(self):
        raise NotImplementedError

class Writer(Protocol):
    def write(self, data):
        ...
