# Title Policy Tests
.PHONY: test-title-policy
test-title-policy:
	python3 -m pytest tests/test_title_policy.py -v

# Publish Prepare Tests (includes title_platform derivation)
.PHONY: test-prepare
test-prepare:
	python3 -m pytest tests/test_publish_prepare.py -v

# Publish Create Tests (title_platform > title priority)
.PHONY: test-create
test-create:
	python3 -m pytest tests/test_publish_create.py -v

# All title-related tests
.PHONY: test-title-all
test-title-all:
	python3 -m pytest tests/test_title_policy.py tests/test_publish_prepare.py tests/test_publish_create.py -v

# Quick check (title policy + prepare, no slow tests)
.PHONY: quick
quick:
	python3 -m pytest tests/test_title_policy.py tests/test_publish_prepare.py -q
