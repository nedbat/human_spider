.PHONY: spider github quality test

CONFIG = default.toml

spider:
	uv run config.py $(CONFIG)
	@-test -e last_found.txt || grep '^Found' out.txt > last_found.txt
	-rm -rf data
	mkdir data
	uv run spider.py $(CONFIG) > out.txt
	@echo === last time ===
	@cat last_found.txt
	@rm last_found.txt
	@echo === this time ===
	@grep '^Found' out.txt

github:
	uv run github_sites.py

quality:
	uvx ruff check --fix *.py
	uvx mypy --ignore-missing-imports *.py

test:
	uv run --with pytest pytest tests
