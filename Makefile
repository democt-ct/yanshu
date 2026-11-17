.PHONY: help build up down restart logs migrate test test-local lint format check js-check hooks backup restore clean

help:
	@echo "Available commands:"
	@echo "  make build     - Build Docker images"
	@echo "  make up        - Start all services"
	@echo "  make down      - Stop all services"
	@echo "  make restart   - Restart the app container (after code changes)"
	@echo "  make logs      - View app logs"
	@echo "  make migrate   - Run database migrations"
	@echo "  make check     - Full gate: ruff + JS syntax + pytest (Docker)"
	@echo "  make test      - Run tests (Docker; pass ARGS=-q tests/test_x.py)"
	@echo "  make test-local- Run tests with the local virtualenv"
	@echo "  make lint      - Run ruff check (Docker)"
	@echo "  make format    - Format code with ruff (Docker)"
	@echo "  make js-check  - Check frontend JS syntax with node"
	@echo "  make hooks     - Install git pre-commit hooks"
	@echo "  make backup    - Back up the database now"
	@echo "  make restore   - Restore drill: latest dump -> temp DB -> row-count diff"
	@echo "  make clean     - Remove build artifacts"

build:
	docker compose build

up:
	docker compose up -d

down:
	docker compose down

restart:
	docker compose restart app

logs:
	docker compose logs -f app

migrate:
	docker compose exec app alembic upgrade head

check:
	bash scripts/check.sh

test:
	bash scripts/pytest.sh $(ARGS)

test-local:
	pytest $(ARGS)

lint:
	bash scripts/lint.sh check app tests

format:
	bash scripts/lint.sh format app tests

js-check:
	bash scripts/check_js.sh

hooks:
	pre-commit install

backup:
	bash scripts/backup.sh

restore:
	bash scripts/restore.sh $(FILE)

clean:
	find . -type d -name __pycache__ -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
	rm -rf .pytest_cache .coverage htmlcov
