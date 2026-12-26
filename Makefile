.PHONY: up down test logs seed install sim-up sim-down sim-logs lake-up lake-down lake-logs \
	lake-build lake-load lake-verify lake-ready etl-image \
	star-build star-verify star-ready hive-up hive-sql hive-down help

# The lake images are large, so lake-up never downloads them by itself. On a
# machine without them, run: make lake-up PULL=missing
PULL ?= never

# Start PostgreSQL and the API, and wait until both are healthy.
up:
	docker compose up -d --build --wait

# Stop everything, the simulator and the lake included. The data volumes are kept.
down:
	docker compose --profile sim --profile lake --profile lake-etl --profile hive down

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

# Start HDFS and the Hive Metastore, and wait until they are ready. The
# services are named so that PostgreSQL and the API are not started too.
lake-up:
	docker compose --profile lake up -d --pull $(PULL) --wait namenode datanode metastore

# Stop and remove the lake containers only. The files and tables are kept.
# HiveServer2 goes too: it cannot answer without them.
lake-down:
	$(HIVE) rm --stop --force hiveserver2 metastore datanode namenode

lake-logs:
	docker compose --profile lake logs -f namenode datanode metastore

# The ETL needs the lake and PostgreSQL. Both profiles, because compose refuses
# a service whose dependencies are in a profile that is switched off.
ETL = docker compose --profile lake --profile lake-etl

# Build the ETL image. Needed once, and again when its dependencies change. The
# source code is mounted, so a code change needs no build.
lake-build:
	$(ETL) build offlake

# Replace the lake tables with what offball_sim holds now. Only reads offball_sim.
lake-load: lake-ready
	$(ETL) run --rm --no-deps offlake load

# Compare the lake with offball_sim, row by row. Fails if anything differs.
lake-verify: lake-ready
	$(ETL) run --rm --no-deps offlake verify

lake-ready: etl-image
	$(ETL) up -d --pull $(PULL) --wait postgres namenode datanode metastore

# Build the star schema from the lake tables. PostgreSQL is not needed. Do not
# run it twice at once, or together with lake-load: nothing locks them apart.
star-build: star-ready
	$(ETL) run --rm --no-deps offlake star-build

# Compare the star schema with the lake tables. Fails if anything differs.
star-verify: star-ready
	$(ETL) run --rm --no-deps offlake star-verify

star-ready: etl-image
	$(ETL) up -d --pull $(PULL) --wait namenode datanode metastore

# Checks the image first: without it, `run` would build it without asking.
# Written for both shells: from PowerShell, make runs its lines with cmd.exe.
etl-image:
	@docker image inspect --format "ETL image found" offball-offlake:latest || (echo ETL image not found. If Docker is running, run: make lake-build && exit 1)

# Optional: SQL over the lake tables. Both profiles, for the same reason.
HIVE = docker compose --profile lake --profile hive

# Start HiveServer2, and the lake if it is not running. PostgreSQL is not needed.
hive-up:
	$(HIVE) up -d --pull $(PULL) --wait namenode datanode metastore hiveserver2

# Open a SQL prompt. Leave it with !quit
hive-sql:
	$(HIVE) exec hiveserver2 beeline -u jdbc:hive2://localhost:10000/raw_tracking

# Stop and remove HiveServer2 only. The lake keeps running.
hive-down:
	$(HIVE) rm --stop --force hiveserver2

help:
	@echo "make install    Install the Python tooling and test dependencies"
	@echo "make up         Start PostgreSQL and the API"
	@echo "make down       Stop everything, simulator and lake included; data is kept"
	@echo "make logs       Follow the PostgreSQL and API logs"
	@echo "make test       Run every test"
	@echo "make sim-up     Run the simulator: 6 events, 5 s apart, then it stops"
	@echo "                Change with TICKS=20 INTERVAL=10. Writes to offball_sim"
	@echo "make sim-down   Stop the simulator only"
	@echo "make sim-logs   Follow the simulator log"
	@echo "make seed       DELETE everything in offball_sim and rebuild it; asks first"
	@echo "make lake-up    Start HDFS and the Hive Metastore"
	@echo "                First time, to download the images: PULL=missing"
	@echo "make lake-down  Stop HDFS, the metastore and HiveServer2; data is kept"
	@echo "make lake-logs  Follow the HDFS and Hive Metastore logs"
	@echo "make lake-build Build the ETL image: once, or when its dependencies change"
	@echo "make lake-load  Copy offball_sim to the lake; it is only read"
	@echo "make lake-verify Compare the lake with offball_sim, row by row"
	@echo "make star-build Build the star schema from the lake tables"
	@echo "make star-verify Compare the star schema with the lake tables"
	@echo "make hive-up    Start HiveServer2, for SQL over the lake; optional"
	@echo "                First time, to download the image: PULL=missing"
	@echo "make hive-sql   Open a SQL prompt; leave it with !quit"
	@echo "make hive-down  Stop HiveServer2 only"
	@echo "make help       Show this list"
