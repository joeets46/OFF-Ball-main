.PHONY: up down test logs seed install sim-up sim-down sim-logs help

# Start PostgreSQL and the API, and wait until both are healthy.
up:
	docker compose up -d --build --wait

# Stop everything, the simulator included. The data volume is kept.
down:
	docker compose --profile sim down

test:
	uv run --extra test pytest

# Follow the PostgreSQL and API logs. Ctrl+C to stop.
logs:
	docker compose logs -f

# WARNING: --reset drops and recreates offball_sim, or the database named in
# OFFSIM_DATABASE_URL. Everything in it is lost. The prompt shows only the
# name, never the URL, which can hold a password.
# One shell line on purpose: as two, `make -i` would carry on after a "no".
seed:
	@db=$$(uv run python -c "from offsim.backfill import reset_target; print(reset_target(), end='')") || exit 1; \
	printf 'This DELETES everything in the database %s and rebuilds it.\nType yes to continue: ' "$$db"; \
	read answer; \
	if [ "$$answer" != yes ]; then echo 'Cancelled. Nothing was deleted.'; exit 1; fi; \
	uv run offsim backfill --profile small --reset

install:
	uv sync --extra test

# Runs a fixed number of events, then stops: make sim-up TICKS=20 INTERVAL=10
sim-up:
	docker compose --profile sim up -d --build offsim

# Stop and remove the simulator only. PostgreSQL, the API and the data stay.
sim-down:
	docker compose --profile sim rm --stop --force offsim

sim-logs:
	docker compose --profile sim logs -f offsim

help:
	@echo "make install    Install the Python tooling and test dependencies"
	@echo "make up         Start PostgreSQL and the API"
	@echo "make down       Stop everything, simulator included; data is kept"
	@echo "make logs       Follow the PostgreSQL and API logs"
	@echo "make test       Run every test"
	@echo "make sim-up     Run the simulator: 6 events, 5 s apart, then it stops"
	@echo "                Change with TICKS=20 INTERVAL=10. Writes to offball_sim"
	@echo "make sim-down   Stop the simulator only"
	@echo "make sim-logs   Follow the simulator log"
	@echo "make seed       DELETE everything in offball_sim and rebuild it; asks first"
	@echo "make help       Show this list"
