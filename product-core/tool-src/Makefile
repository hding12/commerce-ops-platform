# Title Engine Tests
.PHONY: test-title
test-title:
	python3 -m pytest tests/test_title_engine.py -v

# Export Contract Tests
.PHONY: test-export
test-export:
	python3 -m pytest tests/test_export_channel_input.py -v

# Eval Assessment Tests
.PHONY: test-eval
test-eval:
	python3 -m pytest tests/test_eval_runner.py -v

# All title-related tests
.PHONY: test-all
test-all:
	python3 -m pytest tests/test_title_engine.py tests/test_export_channel_input.py tests/test_eval_runner.py -v

# Full project test suite
.PHONY: test
test:
	python3 -m pytest tests/ --tb=short

# Quick check (title only, no eval fixtures network dependency)
.PHONY: quick
quick:
	python3 -m pytest tests/test_title_engine.py tests/test_export_channel_input.py -q
