from django.apps import AppConfig


class ResumeConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "django_resume"
    _builtins_registered = False

    @staticmethod
    def register_pages() -> None:
        from .pages import register_builtin_pages

        register_builtin_pages()

    @staticmethod
    def autodiscover_pages() -> None:
        from .pages import autodiscover_pages

        autodiscover_pages()

    @staticmethod
    def register_plugins() -> None:
        from . import plugins

        plugins.plugin_registry.register_plugin_list(
            [
                plugins.FreelanceTimelinePlugin,
                plugins.EmployedTimelinePlugin,
                plugins.EducationPlugin,
                plugins.PermissionDeniedPlugin,
                plugins.ProjectsPlugin,
                plugins.AboutPlugin,
                plugins.AwardsPlugin,
                plugins.LanguagesPlugin,
                plugins.SkillsPlugin,
                plugins.ThemePlugin,
                plugins.TokenPlugin,
                plugins.IdentityPlugin,
                plugins.CoverPlugin,
            ]
        )

    def register_builtins(self) -> None:
        """Register pages and built-in plugins once, whoever comes first.

        Called by ``ready()`` and by the plugin registry, because an app listed
        before ``django_resume`` registers its plugins before this ``ready()``.
        """
        if self._builtins_registered:
            return
        # Set first: registering the built-in plugins gets back here.
        self._builtins_registered = True
        try:
            self._register_builtins()
        except BaseException:
            self._builtins_registered = False
            raise

    def _register_builtins(self) -> None:
        # All pages must be registered before plugins: the first plugin
        # registration imports django_resume.urls, which calls
        # page_registry.get_urls() once. Anything registered after that import
        # would not get a route. So built-in pages are registered first, then
        # third-party pages are autodiscovered from each installed app's
        # ``resume_pages`` module, and only then are plugins registered.
        self.register_pages()
        self.autodiscover_pages()
        self.register_plugins()

    def ready(self) -> None:
        self.register_builtins()
