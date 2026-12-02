from copy import copy
from urllib.parse import urlparse

import django
from behave.runner import Context, ModelRunner, Runner
from django.db import connections
from django.shortcuts import resolve_url


class PatchedContext(Context):
    """Provides methods for Behave's ``context`` variable."""

    @property
    def base_url(self):
        try:
            return self.test.live_server_url
        except AttributeError as err:
            msg = (
                'Web browser automation is not available. '
                'This scenario step can not be run with the --simple or -S flag.'
            )
            raise RuntimeError(msg) from err

    def get_url(self, to=None, *args, **kwargs):
        """Build a URL for the live test server.

        Without an argument (or with a falsy ``to``), return ``base_url``.
        Otherwise resolve ``to`` via Django's ``resolve_url`` shortcut and
        prepend ``base_url``.  If the resolved value is already absolute
        (e.g. a model's ``get_absolute_url()`` returning a full URL, or
        ``to`` being a full URL string), it is returned as-is to avoid
        producing a malformed double-host string like
        ``"http://localhost:8000http://example.com/"``.
        """
        if not to:
            return self.base_url
        url = resolve_url(to, *args, **kwargs)
        if urlparse(url).scheme:
            return url
        return self.base_url + url


def load_registered_fixtures(context):
    """
    Apply fixtures that are registered with the @fixtures decorator.
    """
    step_registry = context._runner.step_registry

    # -- SET UP SCENARIO FIXTURES:
    for step in context.scenario.all_steps:
        match = step_registry.find_match(step)
        if match and hasattr(match.func, 'registered_fixtures'):
            if django.VERSION >= (5, 2):
                if (
                    not hasattr(context.test.__class__, 'fixtures')
                    or not context.test.__class__.fixtures
                ):
                    context.test.__class__.fixtures = []
                context.test.__class__.fixtures.extend(match.func.registered_fixtures)
            else:
                if not context.test.fixtures:
                    context.test.fixtures = []
                context.test.fixtures.extend(match.func.registered_fixtures)


class BehaveHooksMixin:
    """
    Provides methods that run during test execution.

    These methods are attached to behave via monkey patching.
    """

    testcase_class = None

    def patch_context(self, context):
        """Patch the context to add utility functions.

        Sets up the base_url, and the get_url() utility function.
        """
        context.__class__ = PatchedContext
        # Simply setting __class__ directly doesn't work
        # because behave.runner.Context.__setattr__ is implemented wrongly.
        object.__setattr__(context, '__class__', PatchedContext)

    def setup_testclass(self, context):
        """Add the test instance to context."""
        context.test = self.testcase_class()

    def setup_fixtures(self, context):
        """Set up fixtures."""

        fixtures = getattr(context, 'fixtures', [])
        if django.VERSION >= (5, 2):
            context.test.__class__.fixtures = copy(fixtures)
        else:
            context.test.fixtures = copy(fixtures)

        reset_sequences = getattr(context, 'reset_sequences', None)
        if django.VERSION >= (5, 2):
            context.test.__class__.reset_sequences = reset_sequences
        else:
            context.test.reset_sequences = reset_sequences

        test_class = type(context.test)
        databases = getattr(context, 'databases', None) or test_class.databases
        # Fixtures are set up before Django expands '__all__' in setUpClass().
        if databases == '__all__':
            databases = frozenset(connections)
        if databases != test_class.databases:
            context.add_cleanup(setattr, test_class, 'databases', test_class.databases)
            test_class.databases = databases

        if hasattr(context, 'scenario'):
            load_registered_fixtures(context)

    def setup_test(self, context):
        """Set up the Django test.

        This method runs the code necessary to create the test database, start
        the live server, etc.
        """
        if django.VERSION >= (5, 2):
            context.test.__class__._pre_setup(run=True)
            context.test.__class__.setUpClass()
        else:
            context.test._pre_setup(run=True)
            context.test.setUpClass()
        context.test()

    def teardown_test(self, context):
        """Tear down the Django test."""
        context.test.tearDownClass()
        context.test.__class__.doClassCleanups()  # needed for Django 4.1+
        context.test._post_teardown(run=True)
        del context.test


def monkey_patch_behave(django_test_runner):
    """
    Integrate behave_django in behave via before/after scenario hooks.
    """
    behave_run_hook = ModelRunner.run_hook
    behave_load_hooks = Runner.load_hooks

    def load_hooks(self, filename=None):
        """
        Load hooks and ensure scope hooks are registered.

        Behave v1.3+ doesn't call run hooks that aren't defined, so we must
        do this explicitly to make sure we're called in any case (for the
        ``before_feature`` / ``before_rule`` snapshot and the
        ``before_scenario`` / ``after_scenario`` Django test setup).
        """
        behave_load_hooks(self, filename)

        for hook_name in (
            'before_feature',
            'before_rule',
            'before_scenario',
            'after_scenario',
        ):
            if hook_name not in self.hooks:
                self.hooks[hook_name] = lambda *_: None

    def run_hook(self, hook_name, *args):
        context = self.context

        if hook_name == 'before_all':
            django_test_runner.patch_context(context)

        if hook_name in (
            'before_all',
            'before_feature',
            'before_rule',
            'before_scenario',
        ):
            # Snapshot any fixture configuration set in a higher scope onto
            # the current behave layer (test run / feature / rule / scenario).
            # This confines mutations to the scope where they happen — both
            # assignment (``context.fixtures = [...]``) and in-place edits
            # (``context.fixtures.append(...)``) — so they are discarded
            # when behave pops the layer and never bleed into a sibling
            # feature, rule, or scenario.  Snapshotting on ``before_all``
            # also lets users call ``context.fixtures.append(...)`` there
            # without first assigning a list.
            # Use user mode so behave records the attribute as user-owned;
            # otherwise reassignment in a user hook (``context.fixtures =
            # [...]``) would emit a ``ContextMaskWarning``.
            with context.use_with_user_mode():
                context.fixtures = list(getattr(context, 'fixtures', []))

        behave_run_hook(self, hook_name, *args)

        if hook_name == 'before_scenario':
            django_test_runner.setup_testclass(context)
            django_test_runner.setup_fixtures(context)
            django_test_runner.setup_test(context)
            behave_run_hook(self, 'django_ready')

        if hook_name == 'after_scenario':
            django_test_runner.teardown_test(context)

    Runner.load_hooks = load_hooks
    ModelRunner.run_hook = run_hook
