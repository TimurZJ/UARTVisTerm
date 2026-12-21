# serial_plotter_i18n.py
# Minimal translation layer backed by lang.json.
#
# All on-screen strings are looked up by a stable key. The JSON file holds
# one table per language ("ru" and "en"). The default language is Russian.

import json

DEFAULT_LANG = "ru"
LANG_FILE = "lang.json"


class Translator:
    """Loads lang.json and resolves translation keys for the active language."""

    def __init__(self, path=LANG_FILE, default=DEFAULT_LANG):
        self.path = path
        self.default = default
        self.lang = default
        self.strings = {}
        self.load()

    def load(self):
        """(Re)load the translation tables from the JSON file."""
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.strings = data
        except (OSError, ValueError):
            self.strings = {}
        # Keep the active language valid
        if self.lang not in self.strings:
            self.lang = self.default if self.default in self.strings else next(
                iter(self.strings), self.default)

    def set_lang(self, lang):
        """Switch the active language (ignored if not present in the file)."""
        if lang in self.strings:
            self.lang = lang

    def get(self, key, **kwargs):
        """Return the translation for key in the active language.

        Falls back to the default language, then to the raw key. Format
        placeholders ({name}) are substituted when kwargs are supplied.
        """
        table = self.strings.get(self.lang) or {}
        text = table.get(key)
        if text is None:
            fallback = self.strings.get(self.default) or {}
            text = fallback.get(key, key)
        if kwargs:
            try:
                text = text.format(**kwargs)
            except (KeyError, IndexError, ValueError):
                pass
        return text


# Module-level singleton used across the application.
translator = Translator()


def tr(key, **kwargs):
    """Translate key using the shared translator."""
    return translator.get(key, **kwargs)
