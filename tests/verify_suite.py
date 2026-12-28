"""Install and verify the Vitest suite on disposable verification checkouts."""
from measure_preflight import quick_app, quick_tests, require


def expanded(suite_files):
    require(type(suite_files) is int and suite_files in (2, 12), "Expected 2 or 12 Vitest files")
    return suite_files == 12


def install(project, suite_files):
    if not expanded(suite_files):
        return {}
    require(not project.samefile(quick_app.fixture.FIXTURE), "Expected a disposable checkout")
    generated = quick_tests.expanded_files(module_graph=True, price_modules=True)
    quick_tests.generated_files(project, generated)
    return generated


def check(tests, suite_files):
    if not expanded(suite_files):
        return quick_app.check_fixture_tests(tests)
    total, _, _, passing = quick_tests.EXPANDED_SUITES[suite_files]
    expected = dict(total=total, passed=total, skipped=0, failed=0, todo=0, files=suite_files,
                    pending_suites=0, skipped_files=0, identity_sha256=passing)
    quick_app.check_vitest_results(expected, tests)
