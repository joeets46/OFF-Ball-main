.PHONY: up down test logs seed

# Start PostgreSQL and the API, and wait until both are healthy.
up:
	docker compose up -d --build --wait

# Stop both. The data volume is kept.
down:
	docker compose down

test:
	uv run --extra test pytest

# Follow both logs. Ctrl+C to stop.
logs:
	docker compose logs -f

# WARNING: --reset drops and recreates offball_sim. Everything in it is lost.
seed:
	uv run offsim backfill --profile small --reset
