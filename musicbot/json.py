import json
import logging
import pathlib
from typing import Any, Dict

log = logging.getLogger(__name__)


class Json:
    def __init__(self, json_file: pathlib.Path) -> None:
        """
        Managed JSON data, where some structure is expected.
        A file with errors is renamed, so that it can be repaired by hand.

        :raises: OSError if the file cannot be read or renamed.
        """
        log.debug("Loading JSON file: %s", json_file)
        self.file = json_file
        self.data = self.parse()

    def parse(self) -> Dict[str, Any]:
        """Parse the file as JSON"""
        try:
            parsed = json.loads(self.file.read_text(encoding="utf-8-sig"))
            if not isinstance(parsed, dict):
                raise TypeError("Parsed information must be of type Dict[str, Any]")
            return parsed
        except (ValueError, TypeError):  # not valid JSON, or not UTF-8.
            broken_file = self.file.with_suffix(".json.broken")
            log.error(
                "Error parsing %s as JSON. It was renamed to %s",
                self.file,
                broken_file.name,
                exc_info=True,
            )
            self.file.replace(broken_file)
        return {}

    def get(self, item: str, fallback: Any = None) -> Any:
        """Gets an item from a JSON file"""
        try:
            data = self.data[item]
        except KeyError:
            log.warning("Could not grab data from JSON key: %s", item)
            data = fallback
        return data
