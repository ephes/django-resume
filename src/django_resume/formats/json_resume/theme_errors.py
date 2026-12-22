"""What can go wrong with JSON Resume themes."""


class JsonResumeThemeError(RuntimeError):
    """Raised when theme discovery, installation, or rendering fails."""


class ThemePublicationUncertain(JsonResumeThemeError):
    """The new generation is visible, but its publication could not be synced."""


class ThemeOwnershipChanged(JsonResumeThemeError):
    """Raised when the selecting owner no longer owns the current resume."""


class UnknownThemeCatalogKey(JsonResumeThemeError):
    """Raised when a requested catalog key is unknown or disabled."""


class CatalogThemeNotInstalled(JsonResumeThemeError):
    """Raised when a catalog theme is not installed and installs are disabled."""
