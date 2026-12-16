def pytest_addoption(parser):
    parser.addoption("--demo", default=None, help="Optional private Demo/ZIP integration fixture")
    parser.addoption("--seed-csv", default=None)
    parser.addoption("--reference-csv", default=None)
    parser.addoption("--compat-demo", default=None, help="Private regression Demo with player entity IDs above 2047")
